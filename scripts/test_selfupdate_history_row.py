#!/usr/bin/env python3
"""What the history and the start say about a self-update (C5, 3.0.0-beta.3).

The history row of a self-update is written as success `vX -> ?` before the
swap, and the next start of any version filled it in. A swap that never
happened became `vX -> vX, success`; a rollback marked an older success; a
version that read the rollback note about itself said it had gone back; a
rollback's start said "external stop signal". Driven through the real
`main.main()` with the daemon stood in (the definitions of
test_selfupdate_one_instance.py are executed, none of its checks).
"""
import json
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
P = os.path.join(HERE, "test_selfupdate_one_instance.py")
_src = open(P, encoding="utf-8").read().split(
    "# ── I am ds_old, ds runs: I step down")[0]
g = {"__name__": "one_instance_defs", "__file__": P}
exec(compile(_src, P, "exec"), g)
start, NEW_ID, OLD_ID, LOG = g["start"], g["NEW_ID"], g["OLD_ID"], g["LOG"]
cut_log = g["cut_log"]
APP = g["APP"]

import selfupdate  # noqa: E402
from i18n import get_translator  # noqa: E402
from version import VERSION as V  # noqa: E402

checks = {}
EN = get_translator("en")
H = "update_history.json"
NOTE = "selfupdate_rolled_back.json"


def w(name, obj):
    def prep(data):
        with open(os.path.join(data, name), "w", encoding="utf-8") as f:
            f.write(obj if isinstance(obj, str) else json.dumps(obj))
    return prep


def row(frm, to, cid=None, ok=True, text=None, container="ds"):
    r = {"timestamp": "2026-12-01 10:00:00", "container": container,
         "image": "i", "success": ok,
         "detail": text or f"🗓️ a → b (selfupdate v{frm} → {to})"}
    if cid:
        r["container_id"] = cid
    return r


def hist(*rows):
    return w(H, list(rows))


def other(text="x"):
    return {"timestamp": "2026-12-02 10:00:00", "container": "web",
            "image": "w", "success": True, "detail": "🗓️ a → b"}


sig = w("last_exit.json", {"reason": "signal", "signal": "SIGTERM",
                           "ts": time.time(), "done": True})
sig_cut = w("last_exit.json", {"reason": "signal", "signal": "SIGTERM",
                               "ts": time.time(), "done": False})
ver = lambda v: w("version_state.json", {"version": v})
note = lambda **k: w(NOTE, dict({"version": "9.9.9", "reason": "exited",
                                 "image": "ghcr.io/x/docksentry:latest",
                                 "image_id": "sha256:" + "9" * 64}, **k))
NOT_HAPPENED = EN("selfupdate_not_happened_start", version=V)
RECREATE = EN("selfupdate_recreate_failed", detail="")[:60]
ROLLED = EN("selfupdate_not_alive", new="X", old="Y")[:40]


def safe(fn):
    try:
        return bool(fn())
    except Exception as e:                                  # noqa: BLE001
        print(f"      → {type(e).__name__}: {e}")
        return False


def hear(r, *texts):
    return [m for m in r["told"] if any(t[:40] in m for t in texts)]


def sentences(r):
    """The self-update sentences of one start: how many different
    messages say what happened to the swap."""
    return hear(r, NOT_HAPPENED, RECREATE, ROLLED,
                EN("pair_rolled_back", name="n", new="x", old="y"))


def first(r):
    return (sentences(r) or [""])[0]


def run(title, prep, me="ds", **kw):
    r = start(me, full=True, prep=prep, **kw)
    r["title"] = title
    return r


def hrow(r, i=-1):
    return (r["history"] or [{}])[i]


# A: the rename of the old container was refused, the helper started the
# old one again; the log says so (measured: main only looked for
# "rolling back").
LOG_BACKUP = ("Error response from daemon: Conflict\n"
              "Selfupdate backup failed — restarting unchanged\n")
r = run("A", [w(LOG, LOG_BACKUP), sig, ver(V), hist(row(V, "?", NEW_ID))])
checks["A: rename refused: the row is marked, not a success vX -> vX"] = (
    r["error"] is None and hrow(r)["success"] is False
    and "did not happen" in hrow(r)["detail"])
checks["A: …and the channels hear one sentence, with the helper's words"] = (
    len(sentences(r)) == 1 and "Conflict" in first(r)
    and NOT_HAPPENED[:40] in first(r))
r = run("A2", [w(LOG, LOG_BACKUP), sig, ver(V), hist(row(V, "?"))])
checks["A2: …also for a row from before the rows had an id (the log says it)"] = (
    hrow(r)["success"] is False and len(sentences(r)) == 1)

# F: the launch timed out, nothing was swapped; a later ordinary start.
r = run("F", [sig, ver(V), hist(row(V, "?", NEW_ID))])
checks["F: a row with my own id and no helper: the swap did not happen"] = (
    hrow(r)["success"] is False and "did not happen" in hrow(r)["detail"]
    and f"from v{V} did not happen" in hrow(r)["detail"])
checks["F: …said once, in the words of the new key"] = (
    len(sentences(r)) == 1 and first(r).startswith(NOT_HAPPENED[:40]))
checks["F: …the version in the sentence is mine"] = (
    f"v{V}" in first(r))
r = run("Fp", [sig, ver(V), hist(row(V, "?", NEW_ID)),
               w("selfupdate_restart.json",
                 {"image": "i", "ts": time.time(),
                  "reply_to": {"discord_user": "4242"}})])
checks["F: …privately where it was asked in private"] = (
    len(sentences(r)) == 1 and any(
        NOT_HAPPENED[:40] in t for _, t in r["private"])
    and all(s for t, s in r["skips"] if NOT_HAPPENED[:40] in t))

# The helper still runs: the swap is about to happen.
r = run("F open", [sig, ver(V), hist(row(V, "?", NEW_ID))], helper=True)
checks["F open: my id and the helper still runs: the row stays open and "
       "nothing is said"] = (
    hrow(r)["success"] is True and hrow(r)["detail"].endswith("→ ?)")
    and not sentences(r))
r = run("F dark", [sig, ver(V), hist(row(V, "?", NEW_ID))],
        refuse={"inspect:ds_updater"})
checks["F dark: no answer about the helper: open and unsaid"] = (
    hrow(r)["success"] is True and hrow(r)["detail"].endswith("→ ?)")
    and not sentences(r))

# The swap happened: the new version fills in what the old wrote.
r = run("D", [sig, ver("3.0.0-beta.1"),
              hist(row("3.0.0-beta.1", "?", OLD_ID))])
checks["D: another id: filled in, success, nothing said"] = (
    hrow(r)["success"] is True
    and hrow(r)["detail"].endswith(f"v3.0.0-beta.1 → v{V})")
    and not sentences(r))
r = run("D2", [sig, ver("3.0.0-beta.1"),
               hist(row("3.0.0-beta.1", "?"))])
checks["D2: a row from before the rows had an id: filled in as always"] = (
    hrow(r)["success"] is True and hrow(r)["detail"].endswith(f"→ v{V})"))
r = run("D3", [sig, ver(V), hist(row(V, "?", OLD_ID))])
checks["D3: a re-tag or rebuild of the same version (another container): "
       "still a success"] = (
    hrow(r)["success"] is True and hrow(r)["detail"].endswith(f"→ v{V})")
    and not sentences(r))
r = run("D4", [sig, ver("3.0.0-beta.1"),
               hist(row("3.0.0-beta.1", "?", OLD_ID), other(), other())])
checks["D4: the `→ ?` row behind later container rows is found and filled"] = (
    r["history"][0]["detail"].endswith(f"→ v{V})")
    and r["history"][0]["success"] is True)
r = run("D5", [sig, ver("3.0.0-beta.1"),
               hist(row("3.0.0-beta.0", "?", OLD_ID),
                    row("3.0.0-beta.1", f"v{V}", OLD_ID))])
checks["D5: an older `→ ?` row behind a complete self-update row is left"] = (
    r["history"][0]["detail"].endswith("→ ?)"))
r = run("D6", [sig, ver("3.0.0-beta.1"),
               hist(row("3.0.0-beta.1", "?", OLD_ID, container="other"))])
checks["D6: a row of another container is not mine"] = (
    r["history"][0]["detail"].endswith("→ ?)"))

# A run as ds_old finds the row by the id.
r = run("I", [sig, ver(V), hist(row(V, "?", OLD_ID))], me="ds_old")
checks["I: running as ds_old, the row of ds with my id is mine"] = (
    r["error"] is None and hrow(r)["success"] is False
    and "did not happen" in hrow(r)["detail"])

# …and the helper's name goes by the name the self-update was for.
r = run("I open", [sig, ver(V), hist(row(V, "?", OLD_ID))], me="ds_old",
        helper=True)
checks["I open: running as ds_old with the helper of ds still running: "
       "the row stays open"] = (
    hrow(r)["success"] is True and hrow(r)["detail"].endswith("→ ?)")
    and not sentences(r))
# Since a renamed old container leaves such a row alone in any case, the
# row no longer shows which helper was asked. The log does: with the
# helper of `ds` at work the row is the helper's, and the start has
# nothing to say about a swap that "went further".
BESIDE = "I run as the renamed old container"
checks["I open: …and the log says nothing about the row: it is the "
       "helper's while that one works (asked by the name the self-update "
       "was for)"] = BESIDE not in r["out"]
r = run("I beside", [sig, ver(V), hist(row(V, "?", OLD_ID))], me="ds_old",
        sibling=True, sibling_looping=True)
checks["I beside: …other way: as ds_old beside a ds, no helper: the row "
       "is left and the log says why"] = (
    r["error"] is None and hrow(r)["success"] is True
    and hrow(r)["detail"].endswith("→ ?)") and BESIDE in r["out"]
    and not hear(r, NOT_HAPPENED))

# The pair check did not get an answer about the helper: nothing is known
# about the swap, and the row is left to the start that gets one. A
# second question a moment later would be answered here ("no helper"),
# and the row would read "did not happen" on it.
PREP = f"{selfupdate.HELPER_PREP_LINE} {NEW_ID} unless-stopped\n"
r = run("P", [w(LOG, PREP), sig, ver(V), hist(row(V, "?", NEW_ID))],
        dark_nth={"ds_updater": {1}})
checks["P: the pair check got no answer about the helper: the row is left "
       "open, not settled on a second question"] = (
    r["error"] is None and hrow(r)["success"] is True
    and hrow(r)["detail"].endswith("→ ?)"))
checks["P: …and nothing says the swap never took place"] = (
    not hear(r, NOT_HAPPENED))
r = run("P2", [w(LOG, PREP), sig, ver(V), hist(row(V, "?", NEW_ID))])
checks["P2: …other way: every question answered, no helper: the swap was "
       "cut off, the row says it did not happen"] = (
    hrow(r)["success"] is False and "did not happen" in hrow(r)["detail"])

# The pair's take-back is the one that speaks and marks; this does not.
r = run("T", [cut_log(), sig, ver(V), hist(row(V, "?", OLD_ID))],
        me="ds_old", sibling=True, sibling_looping=True, refuse={"rm"})
checks["T: the daemon would not remove ds: the row stays open and only the "
       "pair's sentence is said"] = (
    r["error"] is None and hrow(r)["success"] is True
    and hrow(r)["detail"].endswith("→ ?)") and len(r["told"]) >= 1
    and not hear(r, NOT_HAPPENED))

# Recreate failed: the helper rolled back; one sentence, the row marked.
LOG_RB = ("docker: Error response from daemon: boom\n"
          "Selfupdate recreate failed — rolling back\n")
r = run("R", [w(LOG, LOG_RB), sig, ver(V), hist(row(V, "?", NEW_ID))])
checks["R: recreate failed: the row is marked"] = (
    hrow(r)["success"] is False and "did not happen" in hrow(r)["detail"])
checks["R: …and exactly one sentence, the recreate one"] = (
    len(sentences(r)) == 1 and RECREATE[:40] in first(r))
r = run("R2", [w(LOG, LOG_RB), sig, ver(V), hist(row(V, "?"))])
checks["R2: …also for a row without an id"] = (
    hrow(r)["success"] is False and len(sentences(r)) == 1)

# A rollback the helper left a note for: one sentence, the row of this
# swap marked, an older success left alone.
r = run("B", [note(), sig, ver(V),
              hist(row("3.0.0-beta.1", f"v{V}", OLD_ID),
                   row(V, "?", NEW_ID))])
checks["B: rollback note: the row of this swap is marked rolled back"] = (
    hrow(r)["success"] is False and hrow(r)["detail"].endswith("rolled back"))
checks["B: …one sentence"] = len(sentences(r)) == 1
checks["B: …the older success stays one"] = r["history"][0]["success"] is True
r = run("C1", [note(version="9.9.8"), sig, ver(V),
               hist(row("3.0.0-beta.1", f"v{V}", OLD_ID))])
checks["C1: rollback, the row of this swap is missing: an older success "
       "is not marked"] = r["history"][0]["success"] is True
r = run("C2", [note(), sig, ver(V),
               hist(row(V, "v9.9.9", OLD_ID),
                    row(V, "", ok=False, text=(
                        f"a → b (selfupdate from v{V} did not happen)")))])
checks["C2: rollback after a late stop: the row is already 'did not happen': "
       "the older success is not marked"] = (
    r["history"][0]["success"] is True)


# No name of mine (the inspect has an id and no name): nothing is marked.
_ins = g["Daemon"]._ins
g["Daemon"]._ins = staticmethod(
    lambda name, c: {k: v for k, v in _ins(name, c).items() if k != "Name"})
try:
    r = run("Bn", [note(), sig, ver(V), hist(row(V, "?", NEW_ID))])
finally:
    g["Daemon"]._ins = staticmethod(_ins)
checks["Bn: a rollback note and no name of mine: no row is marked"] = (
    hrow(r)["success"] is True and hrow(r)["detail"].endswith("→ ?)"))

# G: the label of the image is no version.
p = tempfile.mkdtemp(prefix="c5g_")
for label, ref, to, want in (
        ("3.0.0-beta.3", "r/ds:beta", "v3.0.0-beta.3", True),
        ("dev", "r/ds:dev", "v3.0.0-beta.3", True),
        ("", "r/ds:dev", "v3.0.0-beta.3", True),
        ("dev", "r/ds:dev", "?", True),
        ("3.0.0-beta.4", "r/ds:beta", "v3.0.0-beta.3", False)):
    path = os.path.join(p, "h.json")
    json.dump([row(V, to)], open(path, "w"))
    got = selfupdate.mark_rolled_back(
        path, {"version": label, "image": ref}, container="ds", old=V)
    checks[f"G: strict mark, label {label!r} row {to}: "
           f"{'marked' if want else 'left'}"] = (
        got is want and json.load(open(path))[0]["success"] is (not want))

path = os.path.join(p, "h2.json")
json.dump([row(V, "?", NEW_ID)], open(path, "w"))
checks["G: a row with my id is mine under any name (running as ds_old)"] = safe(
    lambda: selfupdate.mark_rolled_back(
        path, {"version": "9.9.9"}, container="ds_old", old=V,
        own_id=NEW_ID) is True
    and json.load(open(path))[0]["success"] is False)

# The note about myself.
r = run("N1", [note(image_id="sha256:" + NEW_ID), sig, ver("3.0.0-beta.1"),
               hist(row("3.0.0-beta.1", "?", OLD_ID))], helper=True)
checks["N1: a note that names me, helper still runs: no rollback said"] = (
    not hear(r, ROLLED, EN("selfupdate_not_alive_noanswer", new="X",
                           old="Y")))
checks["N1: …nothing refused"] = r["refused"] is None
checks["N1: …the note stays for the version the helper brings back"] = (
    NOTE in r["data"])
checks["N1: …and the row is filled in, not marked"] = (
    hrow(r)["success"] is True and hrow(r)["detail"].endswith(f"→ v{V})"))
r = run("N1b", [note(image_id="sha256:" + NEW_ID), sig, ver("3.0.0-beta.1"),
                hist(row("3.0.0-beta.1", "?", OLD_ID))],
        refuse={"inspect:ds_updater"})
checks["N1b: …no answer about the helper: the note stays as well"] = (
    NOTE in r["data"] and not hear(r, ROLLED))
r = run("N2", [note(image_id="sha256:" + NEW_ID), sig, ver("3.0.0-beta.1"),
               hist(row("3.0.0-beta.1", "?", OLD_ID))])
checks["N2: …no helper: the note is removed, nothing said or refused"] = (
    NOTE not in r["data"] and r["refused"] is None
    and not hear(r, ROLLED))
r = run("N3", [note(image_id="sha256:" + NEW_ID, reason="noanswer"), sig,
               ver("3.0.0-beta.1"),
               hist(row("3.0.0-beta.1", "?", OLD_ID))])
checks["N3: noanswer note about me: no rollback sentence"] = (
    not hear(r, EN("selfupdate_not_alive_noanswer", new="X", old="Y")))
r = run("N4", [note(image_id="sha256:" + NEW_ID, image="ghcr.io/x/other:1"),
               sig, ver(V), hist(row(V, "?", NEW_ID))])
checks["N4: same bits under another reference (re-tag, real rollback): "
       "acted on"] = (len(hear(r, ROLLED)) == 1 and NOTE not in r["data"])
r = run("N5", [note(image_id="", version=V), sig, ver(V),
               hist(row(V, "?", OLD_ID))])
checks["N5: no image id, same version: it names me"] = (
    not hear(r, ROLLED) and r["refused"] is None)
r = run("N6", [note(image_id=""), sig, ver(V), hist(row(V, "?", NEW_ID))])
checks["N6: no image id, another version: a rollback"] = (
    len(hear(r, ROLLED)) == 1)
def _names_me():
    n = selfupdate.note_names_me
    return all([
        n({"image_id": "a" * 64, "image": "r:b"}, "sha256:" + "a" * 64,
          "r:b", "1"),
        not n({"image_id": "sha256:" + "a" * 64, "image": "r:latest"},
              "sha256:" + "a" * 64, "r:2", "1"),
        not n({"image_id": "sha256:" + "a" * 64}, "sha256:" + "b" * 64,
              "r:2", "1"),
        not n({"version": "2"}, "", "", "1"),
        n({"version": "v2"}, "", "", "2"),
        not n({}, "", "", ""),
    ])


checks["N-unit: names_me"] = safe(_names_me)

# The stop marker of the version the helper removed.
SIGNAL_TEXT = EN("startup_reason_signal", signal="SIGTERM")[:40]
KILLED_TEXT = EN("startup_killed_stopping")[:40]
r = run("S0", [sig, ver(V)])
checks["S0: without a note, a SIGTERM marker is said (control)"] = bool(
    [m for m in r["told"] if SIGNAL_TEXT in m])
r = run("S1", [note(), sig, ver(V), hist(row(V, "?", NEW_ID))])
checks["S1: after a rollback note acted on: no 'external stop signal'"] = (
    not [m for m in r["told"] if SIGNAL_TEXT in m]
    and not [m for m in r["told"] if "external stop" in m])
r = run("S2", [note(), sig_cut, ver(V), hist(row(V, "?", NEW_ID))])
checks["S2: …and no 'killed while stopping' either"] = (
    not [m for m in r["told"] if KILLED_TEXT in m])
r = run("S3", [sig_cut, ver(V)])
checks["S3: …which a marker without a note still says (control)"] = bool(
    [m for m in r["told"] if KILLED_TEXT in m])
r = run("S4", [note(image_id="sha256:" + NEW_ID), sig, ver(V)])
checks["S4: a note that names me: the signal sentence as without a note"] = (
    bool([m for m in r["told"] if SIGNAL_TEXT in m]))

# The row gets the id of the container that writes it.
class _Ctx:
    class config:
        history_file = os.path.join(p, "own.json")
def _saved():
    selfupdate.save_history(_Ctx, "ds", "img", "2026-01-01", "2026-01-02",
                            own_id=NEW_ID)
    selfupdate.save_history(_Ctx, "ds", "img", "2026-01-01", "2026-01-02")
    _h = json.load(open(_Ctx.config.history_file))
    return _h[0].get("container_id") == NEW_ID and "container_id" not in _h[1]


checks["save_history writes my container id into the row"] = safe(_saved)


def _saved_nolog():
    selfupdate.save_history(_Ctx, "ds", "img", "2026-01-01", "2026-01-02",
                            own_id=NEW_ID, no_helper_log=True)
    return json.load(open(_Ctx.config.history_file))[-1].get(
        "helper_log") is False


checks["save_history marks a row whose helper gets no data mount"] = safe(
    _saved_nolog)


def _writers_pass_the_mount():
    import ast
    n = 0
    for rel in ("selfupdate.py", "telegram_bot.py"):
        tree = ast.parse(open(os.path.join(APP, rel), encoding="utf-8").read())
        for c in ast.walk(tree):
            if (isinstance(c, ast.Call)
                    and getattr(c.func, "attr", getattr(c.func, "id", ""))
                    == "save_history"):
                n += 1
                if not any(k.arg == "no_helper_log" for k in c.keywords):
                    return False
    return n == 3


checks["every writer of the row says whether the helper has a data mount"] = (
    safe(_writers_pass_the_mount))

def _writers_pass_the_id():
    import ast
    n = 0
    for rel in ("selfupdate.py", "telegram_bot.py"):
        tree = ast.parse(open(os.path.join(APP, rel), encoding="utf-8").read())
        for c in ast.walk(tree):
            if (isinstance(c, ast.Call)
                    and getattr(c.func, "attr", getattr(c.func, "id", ""))
                    == "save_history"):
                n += 1
                if not any(k.arg == "own_id" for k in c.keywords):
                    return False
    return n == 3


checks["every writer of the row (both /selfupdate doors, the automatic "
       "one) passes my id"] = safe(_writers_pass_the_id)

# V: the helper watched, the new container did not stay up, the old one is
# back (me, with my id in the row). A verdict with no note (it could not be
# written) is a rollback: no "did not happen", no loud sentence.
VERDICT = (f"ds\n{selfupdate.HELPER_WATCH_LINE}\n"
           f"{selfupdate.HELPER_H0_LINE} healthy\n{'f' * 64}\n"
           f"{selfupdate.HELPER_NOT_UP_LINE} (unhealthy) — reverting to the "
           "previous one\n")
r = run("V1", [w(LOG, VERDICT), ver(V), hist(row(V, "?", NEW_ID))])
checks["V1: a verdict log without a note: the row says rolled back, not "
       "'did not happen'"] = (
    r["error"] is None and hrow(r)["success"] is False
    and hrow(r)["detail"].endswith("— rolled back")
    and "did not happen" not in hrow(r)["detail"])
checks["V1: …and no sentence says the swap never took place"] = (
    not hear(r, NOT_HAPPENED))
r = run("V1b", [w(LOG, VERDICT), ver(V), hist(row(V, "?"))])
checks["V1b: …the same for a row from before the rows had an id: rolled "
       "back, not filled in as a success"] = (
    r["error"] is None and hrow(r)["success"] is False
    and hrow(r)["detail"].endswith("— rolled back"))
r = run("V2", [ver(V), hist(row(V, "?", NEW_ID) | {"helper_log": False})])
checks["V2: a helper that had no data mount (no log at all): the row is not "
       "turned into 'did not happen'"] = (
    hrow(r)["success"] is True and hrow(r)["detail"].endswith("→ ?)")
    and not hear(r, NOT_HAPPENED))
r = run("V3", [ver(V), hist(row(V, "?", NEW_ID))])
checks["V3: …but a row without that mark and no helper still is (control)"] = (
    hrow(r)["success"] is False and "did not happen" in hrow(r)["detail"])


# The new version reached its start and filled the row in (`vX → vY`) long
# before the verdict (30 s to 15 min). The old one is back, a verdict in
# the log, no note: the row is a rollback all the same.
r = run("V4", [w(LOG, VERDICT), ver(V), hist(row(V, "v9.9.9", NEW_ID))])
checks["V4: a verdict log without a note, the row already filled in "
       "(vX → vY): rolled back"] = (
    r["error"] is None and hrow(r)["success"] is False
    and hrow(r)["detail"].endswith("→ v9.9.9) — rolled back")
    and "did not happen" not in hrow(r)["detail"])
r = run("V5", [ver(V), hist(row(V, "v9.9.9", NEW_ID))])
checks["V5: …no verdict in the log: a filled row stays a success"] = (
    hrow(r)["success"] is True and hrow(r)["detail"].endswith("→ v9.9.9)"))
r = run("V6", [w(LOG, VERDICT), ver(V), hist(row("0.0.1", "v9.9.9", NEW_ID))])
checks["V6: …a row that came from another version than the one I run: "
       "left alone"] = hrow(r)["success"] is True
r = run("V7", [w(LOG, VERDICT), ver(V), hist(row(V, f"v{V}", NEW_ID))])
checks["V7: …a row to the same version (a re-tag): left alone"] = (
    hrow(r)["success"] is True)
r = run("V8", [w(LOG, VERDICT), ver(V),
               hist(row(V, "v9.9.9", "e" * 64))])
checks["V8: …a row with another container's id: left alone"] = (
    hrow(r)["success"] is True)


def _unknown_self():
    out = []
    for log in ("Selfupdate recreate failed — rolling back", "", VERDICT):
        p2 = os.path.join(tempfile.mkdtemp(prefix="c5own-"), "h.json")
        json.dump([row(V, "?", "a" * 64)], open(p2, "w"))
        res = selfupdate.settle_history_row(
            p2, V, own_name="", own_id="", helper_runs=lambda: False,
            log_text=log)
        h = json.load(open(p2))[0]
        out.append(res == "open" and h["detail"].endswith("→ ?)")
                   and h["success"] is True)
    # a row from before the rows had an id is still the last row, as before
    p3 = os.path.join(tempfile.mkdtemp(prefix="c5own-"), "h.json")
    json.dump([row(V, "?")], open(p3, "w"))
    out.append(selfupdate.settle_history_row(p3, V) == "filled")
    return all(out)


checks["U: my name and id unknown: a row that has an id is left open, "
       "whatever the log says"] = safe(_unknown_self)

# The text: one new key, all languages.
langs = sorted(f[:-5] for f in os.listdir(os.path.join(APP, "lang"))
               if f.endswith(".json"))
en = json.load(open(os.path.join(APP, "lang", "en.json"), encoding="utf-8"))
for lang in langs:
    d = json.load(open(os.path.join(APP, "lang", f"{lang}.json"),
                       encoding="utf-8"))
    t = d.get("selfupdate_not_happened_start", "")
    checks[f"{lang}: selfupdate_not_happened_start has {{version}}"] = (
        "{version}" in t and (lang == "en" or t != en.get(
            "selfupdate_not_happened_start")))

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
