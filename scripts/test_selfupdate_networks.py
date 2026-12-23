#!/usr/bin/env python3
"""After a self-update Docksentry hangs in all its networks again (C6).

The helper script started the new container with `docker run -d <args>`:
only the primary network came back (Docker: the one `--network` names;
Podman 4.9.4 and 5.8.9: none of the named ones), the others were gone
and nothing said so. It is `docker create`, one `docker network connect`
per further network and `docker start` now, always in that form; a
connect that fails is a line in the helper log and no rollback, and the
new version's start says which network is missing and the command to add
it.

The real script runs under `sh` against the stand-in `docker` of
test_selfupdate_alive.py (only its definitions are executed here, none
of its checks), and the start through the real `main.main()` with the
daemon of test_selfupdate_one_instance.py stood in.
"""
import json
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
P = os.path.join(HERE, "test_selfupdate_alive.py")
_src = open(P, encoding="utf-8").read().split(
    "# ── a new version that dies, measured")[0]
ga = {"__name__": "alive_defs", "__file__": P}
exec(compile(_src, P, "exec"), ga)
drive, back, kept = ga["drive"], ga["back"], ga["kept"]
selfupdate = ga["selfupdate"]
OUR_HC = ga["OUR_HC"]

checks = {}


def safe(fn):
    try:
        return bool(fn())
    except Exception as e:                                  # noqa: BLE001
        print(f"      → {type(e).__name__}: {e}")
        return False


FRONT = {"Aliases": ["ds", "abc123def456"], "NetworkID": "n1"}
BACK = {"Aliases": ["ds-alias", "abc123def456"], "NetworkID": "n2",
        "IPAMConfig": {"IPv4Address": "10.9.0.5"}}
WORD = "Selfupdate recreate failed — rolling back"
NETLINE = getattr(selfupdate, "HELPER_NETWORK_LINE", "<no network line>")


def verbs(o, v):
    return [i for i, a in enumerate(o.calls) if a[:1] == [v]]


def conn(o):
    return [(i, a) for i, a in enumerate(o.calls) if a[:2] == ["network",
                                                               "connect"]]


# ── two networks, a fixed address and an alias: the order ────────────
o = drive("up", networks={"frontend": FRONT, "backend": BACK},
          mode="frontend", run_id="9f" * 32)
c, k = verbs(o, "create"), verbs(o, "start")
checks["two networks: the update goes through (new container, _old gone)"] = (
    kept(o) and o.rc == 0)
checks["…the new container is created, never `docker run`"] = (
    len(c) == 1 and not verbs(o, "run"))
checks["…then one connect for the other network, in front of the start of "
       "the new container"] = (
    len(conn(o)) == 1 and c and k and c[0] < conn(o)[0][0] < max(k))
checks["…with its alias and its fixed address, the network, the container"] = (
    len(conn(o)) == 1 and conn(o)[0][1] == [
        "network", "connect", "--alias", "ds-alias", "--ip", "10.9.0.5",
        "backend", "ds"])
checks["…the primary network is on the create, not connected again"] = (
    c and "--network" in o.calls[c[0]]
    and o.calls[c[0]][o.calls[c[0]].index("--network") + 1] == "frontend"
    and all(a[-2] != "frontend" for _, a in conn(o)))
checks["…and after the start both networks are there"] = (
    o.nets.get("ds") == ["backend"])
checks["…create carries no option that `run -d` did not (no -d, --rm, --pull)"] = (
    c and not any(x in o.calls[c[0]] for x in ("-d", "--rm", "--pull")))
_last_id = [ln for ln in o.log.splitlines()
            if len(ln) == 64 and all(ch in "0123456789abcdef" for ch in ln)]
checks["…the id is in the log (what `cut_off_watch` reads), and nothing "
       "that `docker start` prints lands after it"] = (
    _last_id == ["9f" * 32]
    and o.log.rstrip().splitlines()[-1] != "ds"
    and "ds" not in o.log.splitlines()[o.log.splitlines().index("9f" * 32):])

# ── one network: no connect line ─────────────────────────────────────
o = drive("up", networks={"frontend": FRONT}, mode="frontend")
checks["one network: create and start, no connect line"] = (
    kept(o) and not conn(o) and len(verbs(o, "create")) == 1
    and len(verbs(o, "start")) >= 1)
o = drive("up")
checks["no network information at all: the same, no connect"] = (
    kept(o) and not conn(o) and len(verbs(o, "create")) == 1)

# ── Podman-shaped inspect: NetworkMode bridge, only named networks ───
o = drive("up", networks={"zeta": FRONT, "app_net": BACK}, mode="bridge",
          shape="podman")
c = verbs(o, "create")
checks["Podman shape (bridge, named networks only): the first by name is the "
       "primary, the other one is connected"] = (
    kept(o) and c and o.calls[c[0]][o.calls[c[0]].index("--network") + 1]
    == "app_net" and len(conn(o)) == 1 and conn(o)[0][1][-2] == "zeta")

# ── odd names stay one word each ─────────────────────────────────────
ODD = {"Aliases": ["it's a $x;`y`"], "NetworkID": "n3"}
o = drive("up", networks={"frontend": FRONT, "my net;touch x": ODD},
          mode="frontend")
checks["odd network and alias names reach the daemon as they are"] = (
    kept(o) and len(conn(o)) == 1 and conn(o)[0][1] == [
        "network", "connect", "--alias", "it's a $x;`y`", "my net;touch x",
        "ds"])

# ── a connect the daemon refuses is no rollback ─────────────────────
o = drive("up", networks={"frontend": FRONT, "backend": BACK, "proxy": FRONT},
          mode="frontend",
          refuse={"connect:backend": "Error response from daemon: network "
                                     "backend not found"})
checks["a refused connect: the update stays, the helper does not fail"] = (
    kept(o) and o.rc == 0)
checks["…the other network is still tried"] = (
    [a[-2] for _, a in conn(o)] == ["backend", "proxy"])
checks["…one line in the helper log, with the network and the daemon's words"] = (
    f"{NETLINE} backend: Error response from daemon: network backend "
    f"not found" in o.log.splitlines())
checks["…and it is no 'rolling back' and no verdict"] = (
    "rolling back" not in o.log and o.note is None)
checks["…the reader finds exactly that network and the words"] = safe(
    lambda: selfupdate.network_lines(o.log) == [
        ("backend", "Error response from daemon: network backend not found")])

# ── create or start refused: today's rollback, the same words ───────
o = drive("up", networks={"frontend": FRONT, "backend": BACK},
          mode="frontend", refuse={"create": "docker: Error response from "
                                             "daemon: boom"})
checks["a refused create: rolled back, the old words in the log"] = (
    back(o) and o.rc == 1 and WORD in o.log and "boom" in o.log
    and not conn(o))
o = drive("up", networks={"frontend": FRONT, "backend": BACK},
          mode="frontend", refuse={"start": "Error response from daemon: "
                                            "driver failed programming"})
checks["a refused start: the created container is removed, rolled back, "
       "the same words"] = (
    back(o) and o.rc == 1 and WORD in o.log and "driver failed" in o.log)
checks["…the connect did come before it (create, connect, start)"] = safe(
    lambda: len(conn(o)) == 1 and verbs(o, "create")[0] < conn(o)[0][0]
    < verbs(o, "start")[0])

# ── killed between create and start: the id is in the log ───────────
o = drive("up", networks={"frontend": FRONT, "backend": BACK},
          mode="frontend", run_id="9f" * 32, kill_at_start=True)
tmp = tempfile.mkdtemp(prefix="c6cut-")
try:
    _p = os.path.join(tmp, "selfupdate_helper.log")
    open(_p, "w", encoding="utf-8").write(o.log)
    _cfg = type("C", (), {"selfupdate_helper_log": _p})()
    checks["killed between create and start: the log holds the id of the "
           "container that was created"] = (
        selfupdate.cut_off_watch(_cfg) == "9f" * 32)
finally:
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

# ── the sentence at the start ────────────────────────────────────────
for lang in sorted(f[:-5] for f in os.listdir(ga["os"].path.join(
        os.path.dirname(selfupdate.__file__), "lang")) if f.endswith(".json")):
    d = json.load(open(os.path.join(os.path.dirname(selfupdate.__file__),
                                    "lang", f"{lang}.json"), encoding="utf-8"))
    t = d.get("selfupdate_network_missing", "")
    checks[f"{lang}: selfupdate_network_missing has network, error, command"] = (
        all(x in t for x in ("{network}", "{error}", "{command}")))
    r = d.get("selfupdate_recreate_failed", "")
    checks[f"{lang}: selfupdate_recreate_failed keeps {{detail}}"] = (
        "{detail}" in r)
_en = json.load(open(os.path.join(os.path.dirname(selfupdate.__file__),
                                  "lang", "en.json"), encoding="utf-8"))
_de = json.load(open(os.path.join(os.path.dirname(selfupdate.__file__),
                                  "lang", "de.json"), encoding="utf-8"))
checks["en: selfupdate_recreate_failed says created or started"] = (
    "couldn't be created or started" in _en["selfupdate_recreate_failed"])
checks["de: …too"] = (
    "erstellt oder gestartet" in _de["selfupdate_recreate_failed"])

# the start itself, through main
OI = os.path.join(HERE, "test_selfupdate_one_instance.py")
_oi = open(OI, encoding="utf-8").read().split(
    "# ── I am ds_old, ds runs: I step down")[0]
go = {"__name__": "oi_defs", "__file__": OI}
exec(compile(_oi, OI, "exec"), go)
start, NEW_ID, OLD_ID, LOG = go["start"], go["NEW_ID"], go["OLD_ID"], go["LOG"]
WATCH = selfupdate.HELPER_WATCH_LINE
from i18n import get_translator  # noqa: E402
EN = get_translator("en")


def log_of(cid, *lines, watching=True):
    def prep(data):
        with open(os.path.join(data, LOG), "w", encoding="utf-8") as f:
            f.write(f"ds\n{WATCH}\n{cid}\n" + "".join(l + "\n" for l in lines))
    return prep


def w(name, obj):
    def prep(data):
        with open(os.path.join(data, name), "w", encoding="utf-8") as f:
            f.write(json.dumps(obj))
    return prep


LINE = f"{NETLINE} backend: Error response from daemon: network backend not found"
SENT = EN("selfupdate_network_missing", network="backend", error="x",
          command="docker network connect backend ds")[:30]


def said(r):
    return [m for m in r["told"] if SENT in m]


r = start("ds", full=True, helper=True, prep=log_of(NEW_ID, LINE))
checks["the new version says which network is missing, once, on the "
       "channels, while the helper still watches"] = (
    r["error"] is None and len(said(r)) == 1
    and "backend" in said(r)[0] and "network connect" in said(r)[0]
    and "ds" in said(r)[0])
checks["…and leaves the helper's log where it is"] = LOG in r["data"]
checks["…the command names the network and my container"] = (
    "docker network connect backend ds" in (said(r) or [""])[0])
_d = tempfile.mkdtemp(prefix="c6two-")
try:
    r1 = start("ds", full=True, helper=True, dir=_d,
               prep=log_of(NEW_ID, LINE))
    r2 = start("ds", full=True, helper=True, dir=_d)
    checks["…a second start inside the same watch does not say it again"] = (
        len(said(r1)) == 1 and not said(r2))
finally:
    import shutil
    shutil.rmtree(_d, ignore_errors=True)
r = start("ds", full=True, helper=True, prep=[
    log_of(NEW_ID, LINE),
    w("selfupdate_restart.json", {"image": "i", "ts": time.time(),
                                  "reply_to": {"discord_user": "4242"}})])
checks["…privately where the update was asked in private"] = (
    len(said(r)) == 1 and any(SENT in t for _, t in r["private"])
    and all(s for t, s in r["skips"] if SENT in t))
r = start("ds", full=True, helper=True, prep=log_of(OLD_ID, LINE))
checks["a log about another container (the new one is somebody else) is "
       "not said by this one"] = not said(r)
r = start("ds", full=True, prep=log_of(NEW_ID, LINE))
checks["…the same without a helper: said once, and the log is taken as "
       "always"] = (len(said(r)) == 1 and LOG not in r["data"])
r = start("ds", full=True, helper=True, prep=log_of(NEW_ID))
checks["no network line, nothing said"] = not said(r)

# the command keeps what the helper had (alias, fixed address)
ARGS = ["network", "connect", "--alias", "web", "--ip", "10.0.0.5",
        "backend", "ds"]
CMDLINE = (f"{selfupdate.HELPER_NETWORK_CMD_LINE} backend: "
           + " ".join(ARGS))
r = start("ds", full=True, helper=True,
          prep=log_of(NEW_ID, LINE, CMDLINE))
checks["the command in the sentence carries the helper's own arguments"] = (
    len(said(r)) == 1 and "network connect --alias web --ip 10.0.0.5 "
    "backend ds" in said(r)[0])
_sc = selfupdate.build_script(
    "ds", "--name ds", "img", connects=[("backend", ARGS)])
checks["the helper's script logs those arguments next to the failed connect"] = (
    selfupdate.HELPER_NETWORK_CMD_LINE in _sc and "--alias web" in _sc
    and selfupdate.network_commands(
        CMDLINE + "\n") == {"backend": " ".join(ARGS)})
checks["the sentence does not claim the self-update went through (it is "
       "said before the verdict)"] = (
    "went through" not in _en["selfupdate_network_missing"]
    and "ist durch" not in _de["selfupdate_network_missing"])


# The log gets it too. With the Web UI as the only way in, or with the
# missing network being the way out, no channel takes the sentence, and
# it is said once: the container log then had no word about the network
# or the command, at that start or at any later one.
def log_lines(r):
    return [ln for ln in r["out"].splitlines()
            if ln.startswith("Self-update: the new container is not in "
                             "the network")]


r = start("ds", full=True, helper=True, prep=log_of(NEW_ID, LINE))
checks["the start prints the missing network and the command that adds it "
       "into the log, while the helper still watches"] = (
    r["error"] is None and len(log_lines(r)) == 1
    and "backend" in log_lines(r)[0]
    and "docker network connect backend ds" in log_lines(r)[0]
    and "network backend not found" in log_lines(r)[0])
r = start("ds", full=True, helper=True,
          prep=log_of(NEW_ID, LINE, CMDLINE))
checks["…with the helper's own arguments where its log has them"] = (
    len(log_lines(r)) == 1 and "docker network connect --alias web --ip "
    "10.0.0.5 backend ds" in log_lines(r)[0])
r = start("ds", full=True, helper=True, prep=log_of(OLD_ID, LINE))
checks["…other way: a log about another container: no such line"] = (
    not log_lines(r))
r = start("ds", full=True, helper=True, prep=log_of(NEW_ID))
checks["…other way: no network line in the helper's log: no such line"] = (
    not log_lines(r))

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
