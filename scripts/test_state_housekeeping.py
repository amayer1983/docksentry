#!/usr/bin/env python3
"""Three pieces of housekeeping around the state files, each measured
first on 29.11.2026 on e2844b8.

**The rename reaches the disk.** `atomic_write_json` flushed and fsynced
the temp file, then renamed it into place — and never synced the
directory, which is where a rename lives. After a power cut the old file
can come back. The local backup copy synced nothing at all.
Now both sync the file and, after the rename, the directory.

**Pruning keeps the newest copies, whatever they are called.** Backups
are named `docksentry-backup-<instance>-<timestamp>.json`, and the prune
sorted the names. With six copies from August named `zeus` and three
from October named `atlas` (BOT_LABEL changed in between),
`prune(keep=5)` deleted the three new ones and kept five old ones, and
"newest local copy" offered an August one. Now both go by the time in
the name.

**State for a host that left is said, not dropped.** A host removed from
DOCKER_HOSTS leaves its pins, groups and notes behind, and they apply
again the day a host by that name is added — possibly another machine.
Nothing said so. The start log names such hosts now; nothing is deleted.
"""

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import backup  # noqa: E402
import container_store  # noqa: E402
import srcslice  # noqa: E402
from container_store import ContainerStore  # noqa: E402

checks = {}
work = tempfile.mkdtemp(prefix="ds-house-")

# ── fsync of the directory, after the rename ─────────────────────────
events = []
_real_fsync, _real_replace = os.fsync, os.replace


def _fsync(fd):
    try:
        kind = "dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
    except OSError:
        kind = "?"
    events.append(kind)
    return _real_fsync(fd)


def _replace(src, dst, *a, **kw):
    events.append("replace")
    return _real_replace(src, dst, *a, **kw)


os.fsync, os.replace = _fsync, _replace
try:
    container_store.atomic_write_json(os.path.join(work, "x.json"), [1])
    state_events = list(events)
    events.clear()
    cfg = types.SimpleNamespace(data_dir=work, bot_label="nas")
    st = ContainerStore(types.SimpleNamespace(**{
        f"{s}_file": os.path.join(work, f"{s}.json") for s in (
            "pinned", "autoupdate", "update_windows", "ask_before_major",
            "trust_running", "cooldown", "protect_stop", "major_pending",
            "groups", "notes", "links")}))
    with contextlib.redirect_stdout(io.StringIO()):
        written = backup.write_local(cfg, st, "2.20.0")
    backup_events = list(events)
finally:
    os.fsync, os.replace = _real_fsync, _real_replace


def _synced_after_rename(seq):
    return ("replace" in seq and "dir" in seq[seq.index("replace"):])


checks["a state write syncs the file before the rename"] = (
    "replace" in state_events
    and "file" in state_events[:state_events.index("replace")])
checks["…and the directory after it"] = _synced_after_rename(state_events)
checks["the local backup copy syncs its file before the rename"] = (
    bool(written) and "replace" in backup_events
    and "file" in backup_events[:backup_events.index("replace")])
checks["…and its directory after the rename"] = _synced_after_rename(
    backup_events)

# A directory that cannot be synced (some filesystems refuse) is not a
# failed write.
os.fsync = lambda fd: (_ for _ in ()).throw(OSError(22, "Invalid argument")) \
    if stat.S_ISDIR(os.fstat(fd).st_mode) else _real_fsync(fd)
try:
    err = None
    try:
        container_store.atomic_write_json(os.path.join(work, "y.json"), [2])
    except OSError as e:
        err = e
finally:
    os.fsync = _real_fsync
checks["a directory that refuses fsync does not fail the write"] = (
    err is None and json.load(open(os.path.join(work, "y.json"))) == [2])

# ── prune and newest copy go by time, not by name ────────────────────
bdir = os.path.join(work, "prune")
os.makedirs(bdir)
old = [f"docksentry-backup-zeus-202608{10 + i}-120000.json" for i in range(6)]
new = [f"docksentry-backup-atlas-202610{10 + i}-120000.json" for i in range(3)]
plain = ["docksentry-backup-20260901-090000.json"]
for n in old + new + plain:
    open(os.path.join(bdir, n), "w").write("{}")
removed = backup.prune(bdir, keep=5)
left = sorted(os.listdir(bdir))
checks["prune keeps the newest copies after the instance name changed"] = (
    all(n in left for n in new))
checks["…five in all, the oldest removed"] = (
    len(left) == 5 and sorted(removed) == sorted(old[:5]))
checks["…a copy without an instance name is ordered by its time too"] = (
    plain[0] in left and old[5] in left)
ncfg = types.SimpleNamespace(data_dir=os.path.join(work, "n"))
os.makedirs(backup.local_dir(ncfg))
for n in old + new:
    open(os.path.join(backup.local_dir(ncfg), n), "w").write("{}")
checks["the newest local copy is the newest by time"] = (
    os.path.basename(backup.newest_local(ncfg)) == new[-1])

# ── state for a host that left ───────────────────────────────────────
note_of = getattr(container_store, "stale_host_note", None)
checks["there is one place that names hosts the state still keeps"] = (
    callable(note_of))
st = ContainerStore(types.SimpleNamespace(**{
    f"{s}_file": os.path.join(work, f"h_{s}.json") for s in (
        "pinned", "autoupdate", "update_windows", "ask_before_major",
        "trust_running", "cooldown", "protect_stop", "major_pending",
        "groups", "notes", "links")}))
with contextlib.redirect_stdout(io.StringIO()):
    st.save_pinned(["db", "nas/db", "old/web"])
    st.set_note("old/web", "the old box")
    st.save_group("g", "old stuff", ["old/cache", "old/web"])
    st.save_autoupdate(["nas/db"])
hcfg = types.SimpleNamespace(docker_hosts=[{"name": "nas",
                                            "endpoint": "ssh://nas"}])
if callable(note_of):
    text = note_of(hcfg, st) or ""
    checks["a host that is not configured any more is named"] = (
        "old" in text)
    checks["…with how many entries it still has"] = "4" in text
    checks["…and a configured host is not"] = "nas" not in text
    checks["…nothing was deleted"] = (
        "old/web" in st.get_pinned() and "old/web" in st.get_notes())
    hcfg.docker_hosts.append({"name": "old", "endpoint": "ssh://old"})
    checks["once every host is configured, nothing is said"] = (
        not note_of(hcfg, st))

main_src = open(os.path.join(HERE, "..", "app", "main.py"),
                encoding="utf-8").read()
cut = srcslice.section(main_src, "store = ContainerStore(config)",
                       "bot = TelegramBot(", label="main's start")
checks["main.py says it at the start"] = (
    cut is not None and "stale_host_note(config, store)" in cut)

sys.exit(__import__("webprobe").report(checks))
