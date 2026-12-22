#!/usr/bin/env python3
"""A helper that dies half-way no longer leaves Docksentry down for good (C7).

From the helper's `docker stop` of `<n>` until the new container runs,
nothing brought Docksentry back when the helper died there (a reboot, the
OOM killer, which brings it back only at the next daemon start): measured on Docker 29.10.2, Podman 4.9.4 and 5.8.9, only a
stopped `<n>_old` was left; with `unless-stopped` it stayed down after a
reboot, with `always` it ran on as `<n>_old` and said only "started".
Measured as well: `update --restart=unless-stopped` on a stopped container
does not bring it back at the next daemon start, `always` does; a
container that was created and never started does not come up at a
Docker daemon start, not even with `always`.

So the helper writes the old container's id and restart policy into its
log before it stops anything, lends `always` to an `unless-stopped`
install from before the stop until the new container runs, and puts the
owner's policy back on every way out. The start that comes up after a
helper died puts right what it left: the policy, the name, the history
row, one sentence.

The real script runs under `sh` against the stand-in `docker` of
test_selfupdate_alive.py, killed (SIGKILL) at each step: before and after
the stand-in's instant stop, never inside it; the start after
it through the real `main.main()` with the daemon of
test_selfupdate_one_instance.py stood in (only their definitions are run
here, none of their checks).
"""
import json
import os
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
P = os.path.join(HERE, "test_selfupdate_alive.py")
_src = open(P, encoding="utf-8").read().split(
    "# ── a new version that dies, measured")[0]
ga = {"__name__": "alive_defs", "__file__": P}
exec(compile(_src, P, "exec"), ga)
drive, back, kept = ga["drive"], ga["back"], ga["kept"]
selfupdate = ga["selfupdate"]

OI = os.path.join(HERE, "test_selfupdate_one_instance.py")
_oi = open(OI, encoding="utf-8").read().split(
    "# ── I am ds_old, ds runs: I step down")[0]
go = {"__name__": "oi_defs", "__file__": OI}
exec(compile(_oi, OI, "exec"), go)
start, NEW_ID, OLD_ID, LOG = go["start"], go["NEW_ID"], go["OLD_ID"], go["LOG"]
SOURCE = go["SOURCE"]
HELPER_ID = go["HELPER_ID"]
single_instance = go["single_instance"]

from i18n import get_translator  # noqa: E402
import version as _version  # noqa: E402

checks = {}
V = _version.VERSION
EN = get_translator("en")
PREP = getattr(selfupdate, "HELPER_PREP_LINE", "<no prep line>")
NOT_STARTED = getattr(selfupdate, "NOT_STARTED", "not_started")
CUT = EN("selfupdate_cut_short_start", version=V, name="ds")
CUT_R = EN("selfupdate_cut_short_unrenamed", version=V, name="ds",
           running="ds_old")
ROW = f"🗓️ a → b (selfupdate v{V} → ?)"


def safe(fn):
    try:
        return bool(fn())
    except Exception as e:                                  # noqa: BLE001
        print(f"      → {type(e).__name__}: {e}")
        return False


def idx(o, pred):
    return [i for i, a in enumerate(o.calls) if pred(a)]


def upd(o, pol, ref=OLD_ID):
    return idx(o, lambda a: a[:1] == ["update"]
               and f"--restart={pol}" in a and a[-1] == ref)


# ── the script: a good update, the ways back, the policy ─────────────
US = "unless-stopped"
o = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID)
checks["unless-stopped: the update goes through (new container, _old gone)"] = (
    kept(o) and o.rc == 0)
checks["…the log names the old container and its policy before the stop"] = (
    safe(lambda: f"{PREP} {OLD_ID} {US}" in o.log
         and o.log.index(PREP) < o.log.index(selfupdate.HELPER_WATCH_LINE)))
checks["…`always` is lent before the stop, by the old container's id"] = safe(
    lambda: upd(o, "always") and upd(o, "always")[0] < idx(
        o, lambda a: a[:1] == ["stop"])[0])
# Changed knowingly (live repeat, 21.12.2026): the owner's policy came
# back right after the new one started, and a reboot in the watch with a
# new version that dies before its start code left no Docksentry. It
# comes back once the watch kept the new one, before the old one's remove.
checks["…and the owner's policy is back once the watch kept the new one, "
       "before the remove of the old one"] = (
    safe(lambda: len(upd(o, US)) == 1
         and idx(o, lambda a: a[:1] == ["inspect"]
                 and "{{.RestartCount}}" in " ".join(a))[-1] < upd(o, US)[0]
         < idx(o, lambda a: a == ["rm", "ds_old"])[0]))
checks["…the new container is created with the owner's policy"] = (
    o.policies.get("ds") == US)
checks["…no `docker update` on anything but the old container"] = all(
    a[-1] == OLD_ID for a in o.calls if a[:1] == ["update"])
checks["…the policy lines leave no id the start would take for the new "
       "container's"] = safe(
    lambda: selfupdate._log_new_id(o.log) == NEW_ID)

o = drive("crash", policy=US, own_id=OLD_ID, run_id=NEW_ID)
checks["a verdict against the new version: the old one runs under the name "
       "again with its own policy"] = (
    back(o) and o.policies.get("ds") == US)
o = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
          refuse={"create": "Error response from daemon: bad flag"})
checks["a create the daemon refuses: back, with the owner's policy"] = (
    back(o) and o.policies.get("ds") == US)
o = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
          refuse={"start": "Error response from daemon: cannot start"})
checks["a start the daemon refuses: back, with the owner's policy"] = (
    back(o) and o.policies.get("ds") == US)
checks["…the policy goes back after the old one is started again"] = safe(
    lambda: idx(o, lambda a: a[:1] == ["start"])[-1] < upd(o, US)[-1])
# The policy goes back after the old container is RUNNING again, not after
# it was asked to start: a start the daemon refuses leaves it stopped on the
# `always` it was lent, which brings it back at the next daemon start
# (`unless-stopped` on a stopped container does not).
for _why, _refuse, _run in (
        ("create refused", {"create": "bad flag", "start_old": 1}, "up"),
        ("rename refused", {"rename": "refused", "start_old": 1}, "up"),
        ("verdict against the new one", {"start_old": 1}, "crash")):
    o = drive(_run, policy=US, own_id=OLD_ID, run_id=NEW_ID, refuse=_refuse)
    checks[f"{_why}, and the old one's start refused: it stays stopped on "
           "the `always` it was lent, the owner's policy is not put on a "
           "stopped container"] = safe(
        lambda: o.policies.get("ds") == "always"
        and idx(o, lambda a: a[:1] == ["start"])[-1] > (
            upd(o, US) or [-1])[-1]
        and o.rc != 0)
o = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
          refuse={"rename": "Error response from daemon: rename"})
checks["a rename the daemon refuses: started unchanged, with the owner's "
       "policy"] = (
    o.gens == {"ds": "old"} and not o.stopped.get("ds")
    and o.policies.get("ds") == US)
o = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
          refuse={"stop": "Error response from daemon: cannot stop"})
checks["a stop the daemon refuses: nothing renamed, the owner's policy back"] = (
    o.gens == {"ds": "old"} and o.policies.get("ds") == US
    and not idx(o, lambda a: a[:1] == ["rename"]) and o.rc != 0)
for pol in ("always", "no", "on-failure"):
    o = drive("up", policy=pol, own_id=OLD_ID, run_id=NEW_ID)
    checks[f"restart: {pol}: no `docker update` at all, the update goes "
           f"through with {pol} on the new one"] = (
        kept(o) and not idx(o, lambda a: a[:1] == ["update"])
        and o.policies.get("ds") == pol)
    checks[f"…the log still names the old container and {pol}"] = (
        f"{PREP} {OLD_ID} {pol}" in o.log)
o = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
          refuse={"update": "Error: unknown flag: --restart"})
POLICY_LINE = getattr(selfupdate, "HELPER_POLICY_LINE", "<no policy line>")
checks["update --restart refused (Podman 4.9): one log line, the update goes "
       "through as before"] = (
    kept(o) and o.rc == 0 and o.policies.get("ds") == US
    and POLICY_LINE in o.log and "unknown flag" in o.log)

# ── killed at each step: what is left ────────────────────────────────
K = {}
K["prep"] = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
                  kill_at=["stop", 1, "before"])
K["stop"] = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
                  kill_at=["stop", 1, "after"])
K["rename"] = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
                    kill_at=["rename", 1, "after"])
K["create"] = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
                    kill_at=["create", 1, "after"])
# Killed after the watch kept the new one, before the owner's policy and
# the remove of the old one (the second `update` is that policy since the
# live repeat of 21.12.2026; it came right after the new start before).
K["start"] = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
                   kill_at=["update", 2, "before"])
K["back"] = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
                  refuse={"start": "Error response from daemon: x"},
                  kill_at=["update", 2, "before"])
checks["killed after the prep line: the old one runs with `always` lent"] = (
    K["prep"].gens == {"ds": "old"} and not K["prep"].stopped["ds"]
    and K["prep"].policies.get("ds") == "always")
checks["killed in the stop: stopped, `always` lent (a reboot brings it "
       "back)"] = (
    K["stop"].gens == {"ds": "old"} and K["stop"].stopped["ds"]
    and K["stop"].policies.get("ds") == "always")
checks["killed after the rename: <n>_old stopped with `always`"] = (
    K["rename"].gens == {"ds_old": "old"} and K["rename"].stopped["ds_old"]
    and K["rename"].policies.get("ds_old") == "always")
checks["killed after the create: <n>_old with `always`, <n> created, never "
       "started, with the owner's policy"] = (
    K["create"].gens == {"ds_old": "old", "ds": "new"}
    and K["create"].policies == {"ds_old": "always", "ds": US}
    and K["create"].never_started.get("ds"))
# What a call printed before the helper died is in the log when I read
# it. It was not always: the stand-in wrote it out only as it left, after
# the kill, and under load the read came first (4 of 180 runs, 12 at a
# time, 22.12.2026). Every row below that reads this log for the id then
# ran the row without one.
checks["…and its log holds the id the create printed, whenever it is read"] = (
    NEW_ID in K["create"].log.split())
checks["killed between the kept watch and the policy: <n> runs, <n>_old "
       "keeps `always` for the start to put right"] = (
    K["start"].gens == {"ds_old": "old", "ds": "new"}
    and not K["start"].stopped["ds"]
    and K["start"].policies == {"ds_old": "always", "ds": US})
checks["killed on the way back, between the start of the old one and its "
       "policy: it runs as <n> with `always`"] = (
    K["back"].gens == {"ds": "old"} and not K["back"].stopped["ds"]
    and K["back"].policies.get("ds") == "always")


# ── the start after it ───────────────────────────────────────────────
def box(cid, running, policy, data, **extra):
    c = {"Id": cid, "running": running, "policy": policy, "data": data,
         "source": SOURCE, "looping": False, "health": "none",
         "restarts": 0}
    c.update(extra)
    return c


def lay(**names):
    """{name: (id, running, policy, extra)} as a `cs` for `start`."""
    def cs(data):
        return {n: box(v[0], v[1], v[2], data, **(v[3] if len(v) > 3 else {}))
                for n, v in names.items()}
    return cs


def log_text(text, age=0):
    def prep(data):
        with open(os.path.join(data, LOG), "w", encoding="utf-8") as f:
            f.write(text)
        if age:
            _t = time.time() - age
            os.utime(os.path.join(data, LOG), (_t, _t))
    return prep


def row(cid=OLD_ID, detail=ROW):
    def prep(data):
        with open(os.path.join(data, "update_history.json"), "w",
                  encoding="utf-8") as f:
            json.dump([{"timestamp": "2026-12-20 10:00:00", "container": "ds",
                        "image": "ghcr.io/x/docksentry:latest",
                        "success": True, "detail": detail,
                        "container_id": cid}], f)
    return prep


def marker(reply_to):
    def prep(data):
        with open(os.path.join(data, "selfupdate_restart.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"image": "ghcr.io/x/docksentry:latest",
                       "ts": time.time() - 5, "reply_to": reply_to}, f)
    return prep


def ups(r, ref, pol):
    return [a for a in r["daemon"].calls
            if a[:1] == ["update"] and a[-1] in ref and f"--restart={pol}" in a]


def row_said(r):
    h = r["history"] or [{}]
    return h[-1].get("detail", "")


def cut_told(r, text=CUT):
    # The end of the sentence: both sentences begin alike.
    return [m for m in r["told"] if text[-50:] in m]


def one_told(r):
    """Exactly one self-update sentence on the channels."""
    keys = ("selfupdate_not_happened_start", "selfupdate_recreate_failed",
            "pair_rolled_back", "selfupdate_cut_short_start",
            "selfupdate_cut_short_unrenamed")
    heads = [EN(k, version=V, name="ds", running="ds_old", new="?", old="?",
                detail="")[:40] for k in keys]
    return sum(1 for m in r["told"] if any(h in m for h in heads))


# K1/K2: the helper died before the rename, a reboot brought `ds` back
# (`always`).
for k in ("prep", "stop"):
    r = start("ds", full=True, cs=lay(ds=(OLD_ID, True, "always")),
              prep=[log_text(K[k].log), row()])
    checks[f"killed {k}: the start as <n> gives itself the owner's policy "
           f"back"] = (r["error"] is None and ups(r, (OLD_ID, "ds"), US))
    checks[f"…the history row says the self-update did not happen ({k})"] = (
        "did not happen" in row_said(r) and r["history"][-1]["success"] is
        False)
    checks[f"…one sentence: cut off before the new version started ({k})"] = (
        len(cut_told(r)) == 1 and one_told(r) == 1)
    checks[f"…and the helper's log is gone, so the next start says nothing "
           f"({k})"] = LOG not in r["data"]

# K3: died after the rename; `ds_old` comes up alone at the reboot.
r = start("ds_old", full=True, cs=lay(ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K["rename"].log), row()])
d = r["daemon"]
checks["killed after the rename: the start as <n>_old takes its name back"] = (
    r["error"] is None and "ds" in d.c and "ds_old" not in d.c
    and d.c["ds"]["Id"] == OLD_ID)
checks["…and the owner's policy"] = d.c.get("ds", {}).get("policy") == US
checks["…the rename goes to my id, not to a name"] = (
    ["rename", OLD_ID, "ds"] in d.calls)
checks["…the history row says the self-update did not happen"] = (
    "did not happen" in row_said(r))
checks["…one sentence: cut off, I run the version under my name again"] = (
    len(cut_told(r)) == 1 and one_told(r) == 1)
checks["…the helper's log is gone"] = LOG not in r["data"]
_dk = tempfile.mkdtemp(prefix="c7k3-")
try:
    r1 = start("ds_old", full=True, dir=_dk,
               cs=lay(ds_old=(OLD_ID, True, "always")),
               prep=[log_text(K["rename"].log), row()])
    r2 = start("ds", full=True, dir=_dk, cs=lay(ds=(OLD_ID, True, US)))
    checks["…and the start after it (now <n>) says nothing again"] = (
        len(cut_told(r1)) == 1 and not cut_told(r2) and one_told(r2) == 0)
finally:
    import shutil
    shutil.rmtree(_dk, ignore_errors=True)
r = start("ds_old", full=True, cs=lay(ds_old=(OLD_ID, True, "always")),
          refuse=("rename",), prep=[log_text(K["rename"].log), row()])
checks["…a rename the daemon refuses: that is the sentence instead"] = (
    len(cut_told(r, CUT_R)) == 1 and not cut_told(r) and one_told(r) == 1)
checks["…the policy goes back all the same"] = ups(r, (OLD_ID,), US)
r = start("ds_old", full=True, cs=lay(ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K["rename"].log), row(),
                marker({"discord_user": "4242"})])
checks["…privately where the update was asked in private"] = (
    any(CUT[-50:] in t for _, t in r["private"])
    and all(s for t, s in r["skips"] if CUT[-50:] in t))

# without evidence: untouched
r = start("ds_old", full=True, cs=lay(ds_old=(OLD_ID, True, "always")))
d = r["daemon"]
checks["<n>_old alone without a helper line or a row of mine: untouched"] = (
    r["error"] is None and "ds_old" in d.c and not d.verbs("rename")
    and not d.verbs("update"))
r = start("ds_old", full=True, cs=lay(ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K["rename"].log.replace(OLD_ID, "77" * 32))])
checks["…a helper line about another container: untouched"] = (
    not r["daemon"].verbs("rename") and not r["daemon"].verbs("update"))
r = start("ds_old", full=True,
          cs=lay(ds_old=(OLD_ID, True, "always"),
                 ds_updater=(HELPER_ID, True, "no")),
          prep=[log_text(K["rename"].log), row()])
checks["…a helper that still runs: untouched"] = (
    not r["daemon"].verbs("rename") and not ups(r, (OLD_ID,), US))
_dn = tempfile.mkdtemp(prefix="c7dark-")
try:
    r1 = start("ds_old", full=True, dir=_dn, dark_first={"ds": 1},
               cs=lay(ds_old=(OLD_ID, True, "always")),
               prep=[log_text(K["rename"].log), row()])
    checks["…no answer whether <n> is there: untouched"] = (
        r1["error"] is None and not r1["daemon"].verbs("rename")
        and not r1["daemon"].verbs("update"))
    r2 = start("ds_old", full=True, dir=_dn,
               cs=lay(ds_old=(OLD_ID, True, "always")))
    checks["…and looked at again at the next start, line and policy "
           "included"] = (
        "ds" in r2["daemon"].c and r2["daemon"].c["ds"]["Id"] == OLD_ID
        and r2["daemon"].c["ds"].get("policy") == US
        and len(cut_told(r2)) == 1)
finally:
    import shutil
    shutil.rmtree(_dn, ignore_errors=True)
r = start("ds_old", full=True, cs=lay(ds_old=(OLD_ID, True, US)),
          prep=[row()])
checks["the open history row with my id is evidence too (no helper log): "
       "name back, row, sentence"] = (
    "ds" in r["daemon"].c and r["daemon"].c["ds"]["Id"] == OLD_ID
    and "did not happen" in row_said(r) and len(cut_told(r)) == 1)
checks["…without the line nothing says which policy: none is changed"] = (
    not r["daemon"].verbs("update"))

# K4: died after the create; `ds_old` comes up (`always`), `ds` was never
# started (Docker does not start it at a boot).
for podman in (False, True):
    tag = "Podman" if podman else "Docker"
    r = start("ds_old", full=True, podman=podman,
              cs=lay(ds_old=(OLD_ID, True, "always"),
                     ds=(NEW_ID, False, US, {"created": True})),
              prep=[log_text(K["create"].log), row()])
    d = r["daemon"]
    checks[f"killed after the create ({tag}): <n>_old takes the version back, "
           f"under its name"] = (
        r["error"] is None and set(d.c) == {"ds"}
        and d.c["ds"]["Id"] == OLD_ID)
    checks[f"…the image that was never tried is not refused ({tag})"] = (
        r["refused"] is None)
    checks[f"…the row says the self-update did not happen ({tag})"] = (
        "did not happen" in row_said(r) and "rolled back" not in row_said(r))
    checks[f"…one sentence: cut off before the new version started ({tag})"] = (
        len(cut_told(r)) == 1 and one_told(r) == 1)
    checks[f"…and the owner's policy ({tag})"] = (
        d.c.get("ds", {}).get("policy") == US)
# C7 (should-fix batch): killed INSIDE `docker create`, after the daemon made
# <n> and before the CLI wrote its id into the log. No id, no proof; <n>
# exists, created and never started, and the prep line names me. It was the
# one state nothing repaired: <n>_old ran on under that name with the lent
# `always` and the generic sentence was said.
_noid = K["create"].log
_noid = "\n".join(ln for ln in _noid.splitlines()
                  if ln.strip() != NEW_ID) + "\n"
for podman in (False, True):
    tag = "Podman" if podman else "Docker"
    r = start("ds_old", full=True, podman=podman,
              cs=lay(ds_old=(OLD_ID, True, "always"),
                     ds=(NEW_ID, False, US, {"created": True})),
              prep=[log_text(_noid), row()])
    d = r["daemon"]
    checks[f"killed inside the create, no id in the log ({tag}): the "
           f"never-started <n> goes, <n>_old takes its name back"] = (
        r["error"] is None and set(d.c) == {"ds"}
        and d.c["ds"]["Id"] == OLD_ID and d.verbs("rm"))
    checks[f"…with the owner's policy and one sentence ({tag})"] = (
        d.c.get("ds", {}).get("policy") == US
        and len(cut_told(r)) == 1 and one_told(r) == 1)
    checks[f"…and the row says it did not happen ({tag})"] = (
        "did not happen" in row_said(r))
    checks[f"…the container was removed without -f ({tag})"] = (
        all("-f" not in a for a in d.calls if a[:1] == ["rm"]))
r = start("ds_old", full=True,
          cs=lay(ds_old=(OLD_ID, True, "always"),
                 ds=(NEW_ID, False, US, {"created": True,
                                         "start_after_inspects": 3})),
          prep=[log_text(_noid), row()])
checks["…one the boot starts seconds later is not removed"] = (
    r["error"] is None and "ds" in r["daemon"].c
    and r["daemon"].c["ds"]["Id"] == NEW_ID and not r["daemon"].verbs("rm"))
r = start("ds_old", full=True,
          cs=lay(ds_old=(OLD_ID, True, "always"),
                 ds=(NEW_ID, False, US, {"created": True})),
          prep=[log_text(_noid.replace(PREP + " " + OLD_ID, PREP + " "
                                       + "b" * 64)),
                row("b" * 64)])
checks["…without evidence that it is me (another id): nothing removed"] = (
    r["error"] is None and not r["daemon"].verbs("rm")
    and "ds" in r["daemon"].c and r["daemon"].c["ds"]["Id"] == NEW_ID)
r = start("ds_old", full=True,
          cs=lay(ds_old=(OLD_ID, True, "always"),
                 ds=(NEW_ID, False, US, {"created": True}),
                 ds_updater=(HELPER_ID, True, "no")),
          prep=[log_text(_noid), row()])
checks["…while the helper still runs: nothing removed"] = (
    r["error"] is None and not r["daemon"].verbs("rm"))
r = start("ds_old", full=True,
          cs=lay(ds_old=(OLD_ID, True, "always"),
                 ds=(NEW_ID, False, US, {"created": True})),
          prep=[log_text(_noid), row()], refuse={"rm"})
checks["…a remove the daemon refuses: nothing renamed, nothing else touched"] = (
    r["error"] is None and not r["daemon"].verbs("rename")
    and set(r["daemon"].c) == {"ds", "ds_old"})

# The come-up wait is bounded by the clock as well as by its looks. On
# the real clock this check went red under load (2 of 12 parallel runs,
# on 11b2bd3 as well): the time ran out before the third look. The time
# is driven here, one sleep at a time.
_t = [0.0]
_clock, _sleep = single_instance.CLOCK, single_instance.SLEEP
single_instance.CLOCK = lambda: _t[0]
single_instance.SLEEP = lambda s: _t.__setitem__(0, _t[0] + s)
try:
    r = start("ds_old", full=True,
              cs=lay(ds_old=(OLD_ID, True, "always"),
                     ds=(NEW_ID, False, US, {"created": True,
                                             "up_after": 3})),
              prep=[log_text(K["create"].log), row()])
finally:
    single_instance.CLOCK, single_instance.SLEEP = _clock, _sleep
checks["…one the boot starts seconds later (Podman) is judged as always, "
       "not taken back as never started"] = (
    r["error"] is None and "ds" in r["daemon"].c
    and r["daemon"].c["ds"]["Id"] == NEW_ID)
_up, _why = selfupdate.stays_up(
    lambda a, timeout=None: go["CP"](0, "created 0 0001-01-01T00:00:00Z none"),
    "ds", sleep=lambda s: None, come_up=4)
checks["stays_up: a container still created, never started, at the end of "
       "the come-up wait has its own word, outside the verdicts"] = (
    _up is False and _why == NOT_STARTED
    and NOT_STARTED not in selfupdate.VERDICTS)
_up, _why = selfupdate.stays_up(
    lambda a, timeout=None: go["CP"](0, "exited 0 2026-12-20T10:00:00Z none"),
    "ds", sleep=lambda s: None, come_up=4)
checks["…one that ran and exited is still `exited`"] = (
    _up is False and _why == "exited")
_up, _why = selfupdate.stays_up(
    lambda a, timeout=None: go["CP"](0, "created 0 2026-12-20T10:00:00Z none"),
    "ds", sleep=lambda s: None, come_up=4)
checks["…`created` with a start time of its own is no never-started one"] = (
    _up is False and _why == "exited")

# K5: died after the watch kept the new one, before the policy (no watch
# is open then); a reboot brings both.
for running in (True, False):
    r = start("ds", full=True,
              cs=lay(ds=(NEW_ID, True, US),
                     ds_old=(OLD_ID, running, "always")),
              prep=[log_text(K["start"].log)])
    calls = r["daemon"].calls
    _us = [i for i, a in enumerate(calls) if a[:1] == ["update"]
           and a[-1] in (OLD_ID, "ds_old") and f"--restart={US}" in a]
    _no = [i for i, a in enumerate(calls) if a[:1] == ["update"]
           and "--restart=no" in a]
    w = "running" if running else "stopped"
    checks[f"killed between the kept watch and the policy, <n>_old {w}: the "
           f"new <n> puts the owner's policy back on it"] = (
        r["error"] is None and bool(_us)
        and (not running or r["daemon"].verbs("stop", "ds_old")))
    checks[f"…before anything else changes it ({w})"] = (
        bool(_us) and all(_us[0] < i for i in _no))
_al = K["start"].log.replace(f"{OLD_ID} {US}", f"{OLD_ID} always")
r = start("ds", full=True,
          cs=lay(ds=(NEW_ID, True, "always"), ds_old=(OLD_ID, True, "always")),
          prep=[log_text(_al)])
checks["…an install with `always` of its own: <n>_old's policy is not "
       "touched for it"] = not [
    a for a in r["daemon"].calls if a[:1] == ["update"]
    and a[-1] in (OLD_ID, "ds_old") and "--restart=no" not in a]
_other = K["start"].log.replace(f"{OLD_ID} {US}", f"{'77' * 32} {US}")
r = start("ds", full=True,
          cs=lay(ds=(NEW_ID, True, US), ds_old=(OLD_ID, False, "always")),
          prep=[log_text(_other)])
checks["…a prep line that names another container: <n>_old's policy is not "
       "touched"] = r["error"] is None and not [
    a for a in r["daemon"].calls if a[:1] == ["update"]
    and a[-1] in (OLD_ID, "ds_old") and "--restart=no" not in a]

# K6: died on the way back, the old one runs as <n> with `always`.
r = start("ds", full=True, cs=lay(ds=(OLD_ID, True, "always")),
          prep=[log_text(K["back"].log), row()])
checks["killed on the way back: the start puts the owner's policy back"] = (
    r["error"] is None and ups(r, (OLD_ID, "ds"), US))
checks["…and says one sentence, the helper's own (the create/start that "
       "failed)"] = (one_told(r) == 1 and not cut_told(r))

# 5a: the helper still runs
_prep_only = f"{PREP} {OLD_ID} {US}\n"
r = start("ds", full=True,
          cs=lay(ds=(OLD_ID, True, "always"),
                 ds_updater=(HELPER_ID, True, "no")),
          prep=[log_text(_prep_only), row()])
checks["a helper on its way to stop me (it runs, nothing after its line): "
       "my policy is left alone"] = (
    r["error"] is None and not ups(r, (OLD_ID, "ds"), US)
    and not cut_told(r))
r = start("ds", full=True,
          cs=lay(ds=(OLD_ID, True, "always"),
                 ds_updater=(HELPER_ID, True, "no")),
          prep=[log_text(K["back"].log), row()])
checks["…a helper that runs on its way back: my policy is put back"] = (
    ups(r, (OLD_ID, "ds"), US))
r = start("ds", full=True, cs=lay(ds=(NEW_ID, True, "always")),
          prep=[log_text(_prep_only)])
checks["…a line about another container: my policy is left alone"] = (
    not r["daemon"].verbs("update"))

# hand-back: <n> had `no`, <n>_old takes back with its own policy
_cut = (f"{PREP} {OLD_ID} {US}\nds\n{selfupdate.HELPER_WATCH_LINE}\n"
        f"{NEW_ID}\n")
r = start("ds_old", full=True,
          cs=lay(ds_old=(OLD_ID, True, "always"),
                 ds=(NEW_ID, True, "no", {"looping": True})),
          prep=[log_text(_cut)])
checks["a take-back after a hand-back (<n> on `no`): <n>_old puts its own "
       "policy from the line back"] = (
    r["error"] is None and "ds" in r["daemon"].c
    and r["daemon"].c["ds"]["Id"] == OLD_ID
    and r["daemon"].c["ds"].get("policy") == US)
r = start("ds_old", full=True,
          cs=lay(ds_old=(OLD_ID, True, "always"),
                 ds=(NEW_ID, True, US, {"looping": True})),
          prep=[log_text(_cut)])
checks["…an ordinary take-back gets <n>'s policy as before"] = (
    r["daemon"].c.get("ds", {}).get("policy") == US)


# ── more of the start's rules ───────────────────────────────────────
def row_nolog(cid=OLD_ID):
    def prep(data):
        with open(os.path.join(data, "update_history.json"), "w",
                  encoding="utf-8") as f:
            json.dump([{"timestamp": "2026-12-20 10:00:00", "container": "ds",
                        "image": "ghcr.io/x/docksentry:latest",
                        "success": True, "detail": ROW, "container_id": cid,
                        "helper_log": False}], f)
    return prep


r = start("ds_old", full=True, cs=lay(ds_old=(OLD_ID, True, US)),
          prep=[row_nolog()])
checks["a row whose helper had no data mount: renamed back, and the row "
       "still says the swap did not happen"] = (
    "ds" in r["daemon"].c and "did not happen" in row_said(r))
_pl = (f"{PREP} {OLD_ID} {US}\n{POLICY_LINE} {OLD_ID} to "
       f"always: Error: unknown flag: --restart\n")
r = start("ds", full=True,
          cs=lay(ds=(OLD_ID, True, "always"),
                 ds_updater=(HELPER_ID, True, "no")),
          prep=[log_text(_pl), row()])
checks["…its own policy line is not a step past the stop: a running helper "
       "still leaves my policy alone"] = not ups(r, (OLD_ID, "ds"), US)
_kept = K["rename"].log + selfupdate.HELPER_KEPT_LINE + "\n"
r = start("ds_old", full=True, cs=lay(ds_old=(OLD_ID, True, "always")),
          prep=[log_text(_kept)])
checks["a <n>_old whose swap was kept (and <n> removed since): untouched"] = (
    not r["daemon"].verbs("rename") and not r["daemon"].verbs("update"))
r = start("ds", full=True, cs=lay(ds=(OLD_ID, True, "always")),
          dark_first={"ds_old": 1},
          prep=[log_text(K["stop"].log), row()])
checks["cut off, and no answer about <n>_old after it: still one sentence"] = (
    r["error"] is None and len(cut_told(r)) == 1)
checks["…and the row says it did not happen"] = (
    "did not happen" in row_said(r))
# killed on the way back between the remove of the new one and the rename
K["back2"] = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
                   refuse={"start": "Error response from daemon: x"},
                   kill_at=["rename", 2, "before"])
checks["killed in the rollback before the rename back: <n>_old stopped with "
       "`always`"] = (
    K["back2"].gens == {"ds_old": "old"}
    and K["back2"].policies.get("ds_old") == "always")
r = start("ds_old", full=True, cs=lay(ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K["back2"].log), row()])
checks["…its start takes the name back, with the owner's policy"] = (
    "ds" in r["daemon"].c and r["daemon"].c["ds"]["Id"] == OLD_ID
    and r["daemon"].c["ds"].get("policy") == US)
checks["…and says one sentence, the helper's own"] = (
    one_told(r) == 1 and not cut_told(r))
# killed in the rollback after a verdict: the old container still has the
# `always` it was lent (it keeps it through the watch since the live repeat
# of 21.12.2026), so it comes back at the next daemon start.
K["vback"] = drive("crash", policy=US, own_id=OLD_ID, run_id=NEW_ID,
                   kill_at=["rename", 2, "before"])
K["vstart"] = drive("crash", policy=US, own_id=OLD_ID, run_id=NEW_ID,
                    kill_at=["start", 2, "before"])
checks["killed in a verdict's rollback before the rename back: <n>_old "
       "stopped with `always`"] = (
    K["vback"].gens == {"ds_old": "old"} and K["vback"].stopped["ds_old"]
    and K["vback"].policies.get("ds_old") == "always")
checks["…before the old one's start: <n> stopped with `always`"] = (
    K["vstart"].gens == {"ds": "old"} and K["vstart"].stopped["ds"]
    and K["vstart"].policies.get("ds") == "always")
checks["…the `always` lent before the stop is the only policy it had on "
       "the way: nothing touched it in the watch"] = safe(
    lambda: [a[1] for a in K["vback"].calls if a[:1] == ["update"]]
    == ["--restart=always"])


def rb_told(r):
    """The verdict's rollback sentence once, nothing else about the swap."""
    return (sum(1 for m in r["told"] if "Self-update rolled back" in m) == 1
            and one_told(r) == 0)


def note_of(o):
    def prep(data):
        if o.note is not None:
            with open(os.path.join(data, "selfupdate_rolled_back.json"), "w",
                      encoding="utf-8") as f:
                json.dump(o.note, f)
    return prep


r = start("ds_old", full=True, cs=lay(ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K["vback"].log), row(), note_of(K["vback"])])
checks["…its start takes the name back, with the owner's policy (verdict)"] = (
    r["daemon"].c.get("ds", {}).get("Id") == OLD_ID
    and r["daemon"].c["ds"].get("policy") == US and rb_told(r))
r = start("ds", full=True, cs=lay(ds=(OLD_ID, True, "always")),
          prep=[log_text(K["vstart"].log), row(), note_of(K["vstart"])])
checks["…as <n>: the owner's policy back, one sentence (verdict)"] = (
    r["error"] is None and ups(r, (OLD_ID, "ds"), US) and rb_told(r))
# the private ask, from a marker older than an hour that belongs to the log
_old = 7200
r = start("ds_old", full=True, cs=lay(ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K["rename"].log, age=_old - 60), row(),
                lambda d: json.dump(
                    {"image": "i", "ts": time.time() - _old,
                     "reply_to": {"discord_user": "4242"}},
                    open(os.path.join(d, "selfupdate_restart.json"), "w"))])
checks["…privately also after a host that was down for hours"] = (
    any(CUT[-50:] in t for _, t in r["private"])
    and all(s for t, s in r["skips"] if CUT[-50:] in t))


def stopped_marker(data):
    with open(os.path.join(data, "last_exit.json"), "w") as f:
        json.dump({"reason": "signal", "signal": "SIGTERM", "done": True,
                   "ts": time.time() - _old}, f)


_sig = EN("startup_reason_signal", signal="SIGTERM").strip()[:40]
for who, cs_ in (("ds_old", lay(ds_old=(OLD_ID, True, "always"))),
                 ("ds", lay(ds=(OLD_ID, True, "always")))):
    r = start(who, full=True, cs=cs_,
              prep=[log_text((K["rename"] if who == "ds_old" else K["stop"])
                             .log, age=_old - 60), row(), stopped_marker])
    checks[f"the helper's stop is no external stop signal ({who})"] = (
        r["error"] is None and len(cut_told(r)) == 1
        and not any(_sig in m for m in r["told"]))


# killed after its watch line, before the create: the log has the watch
# line and no id, and a start would keep such a log as a watch going on.
K["precreate"] = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
                       kill_at=["create", 1, "before"])
checks["killed before the create: the log has the watch line, <n>_old "
       "stopped with `always`"] = (
    selfupdate.HELPER_WATCH_LINE in K["precreate"].log
    and K["precreate"].gens == {"ds_old": "old"}
    and K["precreate"].policies.get("ds_old") == "always")
_dp = tempfile.mkdtemp(prefix="c7pre-")
try:
    r1 = start("ds_old", full=True, dir=_dp,
               cs=lay(ds_old=(OLD_ID, True, "always")),
               prep=[log_text(K["precreate"].log), row()])
    r2 = start("ds", full=True, dir=_dp, cs=lay(ds=(OLD_ID, True, US)))
    checks["…its start takes the name back and says it once; the start "
           "after it says nothing"] = (
        len(cut_told(r1)) == 1 and not cut_told(r2) and one_told(r2) == 0)
finally:
    import shutil
    shutil.rmtree(_dp, ignore_errors=True)
_dp = tempfile.mkdtemp(prefix="c7pre2-")
try:
    # Renamed back by hand and started as <n>: said once, not at every start.
    r1 = start("ds", full=True, dir=_dp, cs=lay(ds=(OLD_ID, True, "always")),
               prep=[log_text(K["precreate"].log), row()])
    r2 = start("ds", full=True, dir=_dp, cs=lay(ds=(OLD_ID, True, US)))
    checks["…the same log at a start as <n> (renamed back by hand): said "
           "once"] = (len(cut_told(r1)) == 1 and not cut_told(r2))
finally:
    import shutil
    shutil.rmtree(_dp, ignore_errors=True)


# ── no answer on whether the helper runs: looked at again next start ─
# The helper log is the only record of the owner's policy: a start that
# could not ask the daemon about the helper leaves it for the next one.
def _twice(first_cs, second_cs, log, age=0):
    _dn = tempfile.mkdtemp(prefix="c7na-")
    try:
        r1 = start(first_cs[0], full=True, dir=_dn, cs=first_cs[1],
                   refuse={"inspect:ds_updater"},
                   prep=[log_text(log, age=age), row()])
        kept_log = LOG in r1["data"]
        r2 = start(second_cs[0], full=True, dir=_dn, cs=second_cs[1])
        return r1, kept_log, r2
    finally:
        import shutil
        shutil.rmtree(_dn, ignore_errors=True)


r1, _kl, r2 = _twice(("ds", lay(ds=(OLD_ID, True, "always"))),
                     ("ds", lay(ds=(OLD_ID, True, "always"))), K["stop"].log)
checks["no answer about the helper (as <n>, killed in the stop): the log "
       "stays for the next start"] = r1["error"] is None and _kl
checks["…that start says nothing about the swap yet (<n>)"] = (
    not cut_told(r1) and one_told(r1) == 0)
checks["…the next start with an answer gives the owner's policy back (<n>)"] = (
    r2["error"] is None and ups(r2, (OLD_ID, "ds"), US))
checks["…and says it was cut off, once (<n>)"] = (
    len(cut_told(r2)) == 1 and one_told(r2) == 1)
checks["…and the row says it did not happen (<n>, next start)"] = (
    "did not happen" in row_said(r2))
r1, _kl, r2 = _twice(("ds_old", lay(ds_old=(OLD_ID, True, "always"))),
                     ("ds_old", lay(ds_old=(OLD_ID, True, "always"))),
                     K["rename"].log, age=3600)
checks["no answer about the helper (as <n>_old, log an hour old): the log "
       "stays, nothing renamed"] = (
    r1["error"] is None and _kl and not r1["daemon"].verbs("rename"))
checks["…the next start takes the name back with the owner's policy"] = (
    r2["daemon"].c.get("ds", {}).get("Id") == OLD_ID
    and r2["daemon"].c["ds"].get("policy") == US)
checks["…and says it was cut off, once (<n>_old)"] = (
    len(cut_told(r2)) == 1 and one_told(r2) == 1)



# a failure of another kind in the check after the cut-off was found
def _boom(*a, **k):
    raise RuntimeError("stand-in failure")


_real_as_new = single_instance._as_new
single_instance._as_new = _boom
try:
    r = start("ds", full=True, cs=lay(ds=(OLD_ID, True, "always")),
              prep=[log_text(K["stop"].log), row()])
finally:
    single_instance._as_new = _real_as_new
checks["the check fails another way after the cut-off was found: still one "
       "sentence"] = (r["error"] is None and len(cut_told(r)) == 1
                      and one_told(r) == 1)
checks["…and the row says it did not happen (another failure)"] = (
    "did not happen" in row_said(r))
_r = single_instance.check(types.SimpleNamespace(data_dir="/nonexistent"),
                           backend=types.SimpleNamespace(run=_boom),
                           inspect_self=_boom)
checks["a check that fails another way is an unknown pair"] = (
    _r.get("unknown") is True)

# ── a helper that ended without stopping us ─────────────────────────
def unstopped(log, helper=False, direct=False):
    tmp = tempfile.mkdtemp(prefix="c7ns-")
    calls = []
    try:
        lp = os.path.join(tmp, "selfupdate_helper.log")
        if log is not None:
            open(lp, "w", encoding="utf-8").write(log)
        ctx = types.SimpleNamespace(
            config=types.SimpleNamespace(
                docker_stop_timeout=60, data_dir=tmp,
                selfupdate_helper_log=lp,
                history_file=os.path.join(tmp, "update_history.json"),
                selfupdate_marker_file=os.path.join(tmp, "marker.json"),
                selfupdate_rollback_file=os.path.join(tmp, "rb.json")),
            t=lambda k, **kw: k, tell=lambda *a, **k: None,
            send_message=lambda *a, **k: None,
            _swap_in_flight=False)
        inspect = {"Name": "/ds", "Image": "sha256:old", "Id": OLD_ID,
                   "Config": {"Image": "repo/ds:latest", "Env": [],
                              "Labels": {}},
                   "HostConfig": {"RestartPolicy": {"Name": US}},
                   "Mounts": [{"Type": "bind", "Source": "/srv/d",
                               "Destination": tmp}]}

        def fake_run(args, **kw):
            calls.append(list(args))
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        saved = {k: getattr(selfupdate, k) for k in (
            "_prepare_helper", "HELPER_WAIT", "HELPER_HOLD_MAX",
            "helper_running", "_local_run", "_being_stopped",
            "write_marker")}
        real_run = selfupdate.subprocess.run
        selfupdate._prepare_helper = lambda *a, **k: (inspect, "ds_updater",
                                                       "true")
        selfupdate.HELPER_WAIT = 0
        # C8: a helper that still runs after the wait is asked again for
        # up to HELPER_HOLD_MAX s; here the cap is reached at once, so the
        # swap says it is not settled and leaves everything as it is.
        selfupdate.HELPER_HOLD_MAX = 0
        selfupdate.helper_running = lambda name, run=None: helper
        selfupdate._local_run = lambda: fake_run
        selfupdate._being_stopped = lambda: False
        selfupdate.write_marker = lambda *a, **k: None
        selfupdate.subprocess.run = lambda args, **kw: types.SimpleNamespace(
            returncode=0, stdout="", stderr="")
        try:
            if direct:
                selfupdate._policy_back_unstopped(ctx, inspect, "ds")
            else:
                selfupdate.swap(ctx, inspect, "ds", "repo/ds:latest")
        finally:
            for k, v in saved.items():
                setattr(selfupdate, k, v)
            selfupdate.subprocess.run = real_run
        return calls, os.path.exists(lp)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


_c, _left = unstopped(_prep_only)
checks["a helper that ended without stopping us: the owner's policy back"] = (
    any(a[:1] == ["update"] and f"--restart={US}" in a and a[-1] == OLD_ID
        for a in _c))
checks["…and its log goes, so no later start says it was cut off"] = not _left
_c, _left = unstopped(_prep_only, helper=True)
checks["…one that still runs is left to finish: nothing changed"] = (
    not any(a[:1] == ["update"] for a in _c) and _left)
# The swap itself no longer gets there while the helper runs (C8: it waits
# and then says it is not settled); `_policy_back_unstopped` keeps its own
# guard for any caller.
_c, _left = unstopped(_prep_only, helper=True, direct=True)
checks["…and the policy step itself leaves a helper that still runs alone"] = (
    not any(a[:1] == ["update"] for a in _c) and _left)
_c, _left = unstopped(_prep_only, helper=None, direct=True)
checks["…and one the daemon gave no answer about"] = (
    not any(a[:1] == ["update"] for a in _c) and _left)

# ── the words ────────────────────────────────────────────────────────
_lang = os.path.join(os.path.dirname(selfupdate.__file__), "lang")
for lang in sorted(f[:-5] for f in os.listdir(_lang) if f.endswith(".json")):
    dd = json.load(open(os.path.join(_lang, f"{lang}.json"), encoding="utf-8"))
    a = dd.get("selfupdate_cut_short_start", "")
    b = dd.get("selfupdate_cut_short_unrenamed", "")
    checks[f"{lang}: the cut-off sentence names the version and the name"] = (
        "{version}" in a and "{name}" in a)
    checks[f"{lang}: …and the refused rename names both names"] = (
        all(x in b for x in ("{version}", "{name}", "{running}")))
_en = json.load(open(os.path.join(_lang, "en.json"), encoding="utf-8"))
_de = json.load(open(os.path.join(_lang, "de.json"), encoding="utf-8"))
checks["en: cut off before the new version started"] = (
    "cut off before the new version started" in _en.get(
        "selfupdate_cut_short_start", ""))
checks["de: …too"] = "abgebrochen, bevor die neue Version" in _de.get(
    "selfupdate_cut_short_start", "")

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
