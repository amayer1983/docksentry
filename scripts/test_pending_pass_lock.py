#!/usr/bin/env python3
"""The scheduled pass rewrites the pending list under its lock, and a full
disk in that rewrite is called a full disk.

Two things the scheduled pass (`handle_autoupdates`, one call per host
from `Scheduler._walk_hosts`) did not do:

* It read the pending list, dropped what it had just updated and wrote
  the rest back without `pending.LOCK`. A check that merged its result
  into the same file between that read and that write lost its entry:
  the pass wrote back what it had read. Every other writer of the file
  holds the lock across its read and its write.
* A write that raised (the data directory full) left through
  `_walk_hosts`' except and was posted as "Host `local` could not be
  checked: [Errno 28] No space left on device", for every host, though
  the updates had run and the hosts had answered.

The window of minutes (a check ending while the batch updates) and the
gap between the pass's read and write are both driven; the first is the
one a lock around the old read-modify-write does not close.

The race in the gap is forced by a stand-in around `pending.load`: after the pass
has read, a thread does what the checker's merge does (read, add an
entry, write, all under the lock) and the pass waits for it. Without the
lock the merge finishes first and the pass's write wipes its entry; with
the lock the merge waits for the pass and adds its entry to what the
pass wrote. What is counted is the file.

The disk is full the way a disk is: the atomic write raises ENOSPC for
the pending file. What is read is what the chat got.

Both directions: with no merge and no error the file is what the pass
always wrote (the other hosts' entries carried over, byte for byte), and
a host whose check raises is still posted as failed.

Exits non-zero on any failure.
"""
import contextlib
import errno
import io
import json
import os
import sys
import tempfile
import threading
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import i18n                                                  # noqa: E402
import pending                                               # noqa: E402
import scheduler                                             # noqa: E402
from container_store import HostScopedStore, LOCAL_HOST      # noqa: E402

sys.path.insert(0, os.path.dirname(__file__))
checks = {}
T = i18n.get_translator("en")


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


# The world of test_host_state_wiring.py: a real bot over a real store,
# stand-in backends and checkers. Cut out of that file's top rather than
# imported, because importing it runs its procedures.
_src = open(os.path.join(os.path.dirname(__file__),
                         "test_host_state_wiring.py"), encoding="utf-8").read()
_start = _src.index("from container_store import")
_end = _src.index("# ── 1.") if "# ── 1." in _src else _src.index("\n# ──")
_ns = {"__name__": "wiring_world", "sys": sys, "os": os, "json": json,
       "tempfile": tempfile, "types": types}
exec(compile(_src[_start:_end], "test_host_state_wiring.py", "exec"), _ns)
make_bot = _ns["make_bot"]

NAS_WEB = {"name": "web", "image": "reg/web:2", "host": "nas"}
LOCAL_WEB = {"name": "web", "image": "reg/web:1"}
LOCAL_DB = {"name": "db", "image": "reg/db:1"}
MERGED = {"name": "cache", "image": "reg/cache:1"}


def seeded(d, entries):
    bot, store, checkers = make_bot(d, ("local", "nas"))
    with open(bot.config.pending_file, "w", encoding="utf-8") as f:
        json.dump(entries, f)
    HostScopedStore(store, LOCAL_HOST).toggle_auto("web")
    HostScopedStore(store, "nas").toggle_auto("web")
    bot.config.bot_token, bot.config.chat_id = "token", "1"
    return bot, checkers


def left(bot):
    with open(bot.config.pending_file, encoding="utf-8") as f:
        return json.load(f)


def merge_like_check_all(path):
    """What `check_all` does with its result: under the lock, read the
    file and add an entry."""
    with pending.LOCK:
        cur = pending.read(path)
        pending.write(path, cur + [MERGED])


# ── 1. the merge that ends in the middle of the pass ──────────────────
def run_pass_with_merge(bot, checkers, merge):
    real_read = pending.load
    state = {"done": False}

    def read(path):
        got = real_read(path)
        if merge and not state["done"]:
            state["done"] = True
            t = threading.Thread(target=merge_like_check_all, args=(path,))
            t.start()
            t.join(0.5)          # without the lock it is finished at once
            state["thread"] = t
        return got

    pending.load = read
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            bot.handle_autoupdates([dict(LOCAL_WEB), dict(LOCAL_DB)],
                                   checkers[LOCAL_HOST])
    finally:
        pending.load = real_read
    t = state.get("thread")
    if t is not None:
        t.join(5)
    return t


with tempfile.TemporaryDirectory() as d:
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB, NAS_WEB])
    run_pass_with_merge(bot, checkers, merge=True)
    got = left(bot)
    check("a merge landing between the pass's read and write keeps its entry",
          MERGED in got, f"{got}")
    check("…and the pass still dropped what it updated",
          not any(e["name"] == "web" and e.get("host") in (None, "local")
                  for e in got), f"{got}")
    check("…and carried the other host's entry over",
          NAS_WEB in got, f"{got}")

with tempfile.TemporaryDirectory() as d:
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB, NAS_WEB])
    run_pass_with_merge(bot, checkers, merge=False)
    check("with no merge the file is what the pass always wrote",
          left(bot) == [NAS_WEB, LOCAL_DB], f"{left(bot)}")

with tempfile.TemporaryDirectory() as d:
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB])
    run_pass_with_merge(bot, checkers, merge=False)
    with open(bot.config.pending_file, "rb") as f:
        raw = f.read()
    check("a single host: the bytes written are the remaining entries",
          raw == json.dumps([LOCAL_DB]).encode(), f"{raw!r}")

# A file that cannot be read at the end (gone during the batch): the only
# thing left to write is what the batch did not process.
with tempfile.TemporaryDirectory() as d:
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB])
    chk = checkers[LOCAL_HOST]
    real_update = chk.update_container

    def update_and_lose_file(name, image, **kw):
        out = real_update(name, image, **kw)
        if os.path.exists(bot.config.pending_file):
            os.remove(bot.config.pending_file)
        return out

    chk.update_container = update_and_lose_file
    with contextlib.redirect_stdout(io.StringIO()):
        bot.handle_autoupdates([dict(LOCAL_WEB), dict(LOCAL_DB)], chk)
    chk.update_container = real_update
    check("a file gone during the batch: the pass writes what it did not "
          "process", os.path.exists(bot.config.pending_file)
          and left(bot) == [LOCAL_DB], f"{os.listdir(d)}")

# A major update held back stays in the list as the check wrote it. What
# the batch adds to its own copies in memory (the link, the network owner's
# name) is not written: this differs from what the pass wrote before, which
# was that enriched copy. Nothing reads those two keys from the list; they
# are asked again at the next batch.
with tempfile.TemporaryDirectory() as d:
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB])

    def batch(ups, chk, **kw):
        for u in ups:
            u["source_url"] = "https://example/" + u["name"]
            u["netns_name"] = "vpn"
        return [], 0, [("web", "1", "2", LOCAL_HOST)]

    bot._process_update_batch = batch
    with contextlib.redirect_stdout(io.StringIO()):
        bot.handle_autoupdates([dict(LOCAL_WEB), dict(LOCAL_DB)],
                               checkers[LOCAL_HOST])
    with open(bot.config.pending_file, "rb") as f:
        raw = f.read()
    check("an entry held back as major stays as the check wrote it, "
          "without what the batch added in memory",
          json.loads(raw) == [LOCAL_WEB, LOCAL_DB], f"{raw!r}")


# ── 1b. the merge that ends while the batch is updating ───────────────
# The window is the minutes of the batch, not the gap between the pass's
# read and its write: a check that ends while a container is being
# updated merges its entry in, and the pass's end must not take it out.
def run_pass_merging_during_update(bot, checkers, file_before_end=None):
    chk = checkers[LOCAL_HOST]
    real_update = chk.update_container

    def update_container(name, image, **kw):
        out = real_update(name, image, **kw)
        t = threading.Thread(target=merge_like_check_all,
                             args=(bot.config.pending_file,))
        t.start()
        t.join(5)
        return out

    chk.update_container = update_container
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            bot.handle_autoupdates([dict(LOCAL_WEB), dict(LOCAL_DB)], chk)
    finally:
        chk.update_container = real_update


with tempfile.TemporaryDirectory() as d:
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB, NAS_WEB])
    run_pass_merging_during_update(bot, checkers)
    got = left(bot)
    check("a new entry merged during the batch survives the batch's end",
          MERGED in got, f"{got}")
    check("…and the pass still dropped what it updated, kept the rest",
          LOCAL_WEB not in got and LOCAL_DB in got and NAS_WEB in got,
          f"{got}")

# An entry that is only in the file (what a check carries over when it
# could not re-verify it) is not the pass's to drop.
with tempfile.TemporaryDirectory() as d:
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB, MERGED])
    with contextlib.redirect_stdout(io.StringIO()):
        bot.handle_autoupdates([dict(LOCAL_WEB), dict(LOCAL_DB)],
                               checkers[LOCAL_HOST])
    got = left(bot)
    check("an entry only in the file survives the pass",
          MERGED in got and LOCAL_WEB not in got, f"{got}")


# ── 2. a full disk in the pass ────────────────────────────────────────
def walk(bot, checkers, full, check_raises=False, scheduled=True):
    """The scheduled walk over the local host, through the real
    `Scheduler._walk_hosts`; the pending file's write fails with ENOSPC
    when `full`."""
    s = scheduler.Scheduler.__new__(scheduler.Scheduler)
    s.bot = bot
    s.config = bot.config
    s._checkers = lambda: [(checkers[LOCAL_HOST], LOCAL_HOST)]

    def one(c, name):
        if check_raises:
            raise RuntimeError("daemon went away")
        return [dict(LOCAL_WEB), dict(LOCAL_DB)]

    real = pending.atomic_write_json

    def failing(path, data, *a, **kw):
        if os.path.basename(path) == os.path.basename(bot.config.pending_file):
            raise OSError(errno.ENOSPC, "No space left on device", path)
        return real(path, data, *a, **kw)

    if full:
        pending.atomic_write_json = failing
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            n = s._walk_hosts(one, what="Check", scheduled=scheduled)
    finally:
        pending.atomic_write_json = real
    return n


with tempfile.TemporaryDirectory() as d:
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB])
    n = walk(bot, checkers, full=True)
    said = "\n".join(bot.sent)
    words = T("pending_write_failed", path=d,
              error="No space left on device")
    check("the update ran and is counted", checkers[LOCAL_HOST].updated
          == [(LOCAL_HOST, "web")] and n == 1, f"{checkers[LOCAL_HOST].updated} {n}")
    check("the sentence for a pending list that could not be written exists",
          words != "pending_write_failed" and "{" not in words, words)
    check("a full disk is called a full disk, with the folder",
          words in said and d in said, said)
    check("…and no host is reported as dropped out",
          "could not be checked" not in said
          and "Errno 28" not in said.replace(words, ""), said)

with tempfile.TemporaryDirectory() as d:
    # Two hosts, each with one auto-update, the disk full for both: the
    # sentence is said once for the pass, the updates all ran.
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB, NAS_WEB])
    s = scheduler.Scheduler.__new__(scheduler.Scheduler)
    s.bot, s.config = bot, bot.config
    s._checkers = lambda: [(checkers[LOCAL_HOST], LOCAL_HOST),
                           (checkers["nas"], "nas")]
    real = pending.atomic_write_json

    def failing(path, data, *a, **kw):
        if os.path.basename(path) == os.path.basename(bot.config.pending_file):
            raise OSError(errno.ENOSPC, "No space left on device", path)
        return real(path, data, *a, **kw)

    pending.atomic_write_json = failing
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            n2 = s._walk_hosts(
                lambda c, name: [dict(LOCAL_WEB if name == LOCAL_HOST
                                      else NAS_WEB)],
                what="Check", scheduled=True)
    finally:
        pending.atomic_write_json = real
    words = T("pending_write_failed", path=d, error="No space left on device")
    times = sum(m.count(words) for m in bot.sent)
    check("both hosts' updates ran", n2 == 2, f"{n2}")
    check("a full disk is said once per pass, not once per host",
          times == 1, f"{times} x in {bot.sent}")

# The disk full for both hosts, but only one of them updated something.
# Which sentence the pass says must not depend on which host comes first:
# "the updates ran" is said whenever one did, the weaker "the list stays
# as it was" only when nothing in the pass did (measured on b5ace3e: with
# the host that updated nothing first, the once-per-pass memory swallowed
# "the updates ran").
for first_fails in (True, False):
    with tempfile.TemporaryDirectory() as d:
        bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB, NAS_WEB])
        bad = checkers[LOCAL_HOST] if first_fails else checkers["nas"]
        bad.update_container = lambda name, image, **kw: (False, "pull failed")
        s = scheduler.Scheduler.__new__(scheduler.Scheduler)
        s.bot, s.config = bot, bot.config
        s._checkers = lambda: [(checkers[LOCAL_HOST], LOCAL_HOST),
                               (checkers["nas"], "nas")]
        real = pending.atomic_write_json

        def failing(path, data, *a, **kw):
            if os.path.basename(path) == os.path.basename(
                    bot.config.pending_file):
                raise OSError(errno.ENOSPC, "No space left on device", path)
            return real(path, data, *a, **kw)

        pending.atomic_write_json = failing
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                n3 = s._walk_hosts(
                    lambda c, name: [dict(LOCAL_WEB if name == LOCAL_HOST
                                          else NAS_WEB)],
                    what="Check", scheduled=True)
        finally:
            pending.atomic_write_json = real
        ran = T("pending_write_failed", path=d,
                error="No space left on device")
        idle = T("pending_list_unwritten", path=d,
                 error="No space left on device")
        said = "\n".join(bot.sent)
        where = "first" if first_fails else "second"
        check(f"one host updated, the other did not ({where} host fails): "
              "the pass says 'the updates ran' exactly once",
              n3 == 1 and said.count(ran) == 1, f"{n3} {bot.sent}")
        check(f"…and its weaker sentence at most once ({where} host fails)",
              said.count(idle) == (1 if first_fails else 0),
              f"{bot.sent}")

with tempfile.TemporaryDirectory() as d:
    # The pass that resumes after a restart (`scheduled=False`) goes through
    # the same walk: two hosts, the disk full for both, said once.
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB, NAS_WEB])
    s = scheduler.Scheduler.__new__(scheduler.Scheduler)
    s.bot, s.config = bot, bot.config
    s._checkers = lambda: [(checkers[LOCAL_HOST], LOCAL_HOST),
                           (checkers["nas"], "nas")]
    real = pending.atomic_write_json

    def failing(path, data, *a, **kw):
        if os.path.basename(path) == os.path.basename(bot.config.pending_file):
            raise OSError(errno.ENOSPC, "No space left on device", path)
        return real(path, data, *a, **kw)

    pending.atomic_write_json = failing
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            s._walk_hosts(
                lambda c, name: [dict(LOCAL_WEB if name == LOCAL_HOST
                                      else NAS_WEB)],
                what="Deferred check", scheduled=False)
    finally:
        pending.atomic_write_json = real
    words = T("pending_write_failed", path=d, error="No space left on device")
    said = "\n".join(bot.sent)
    check("a resumed pass: both updates ran, a full disk is said once and "
          "as a full disk",
          checkers[LOCAL_HOST].updated == [(LOCAL_HOST, "web")]
          and checkers["nas"].updated == [("nas", "web")]
          and said.count(words) == 1 and "could not be checked" not in said,
          f"{checkers[LOCAL_HOST].updated} {checkers['nas'].updated} {said}")

with tempfile.TemporaryDirectory() as d:
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB])
    n = walk(bot, checkers, full=False)
    said = "\n".join(bot.sent)
    check("without the error nothing is said about the list",
          T("pending_write_failed", path=d, error="x")[:20] not in said
          and checkers[LOCAL_HOST].updated == [(LOCAL_HOST, "web")],
          said)

with tempfile.TemporaryDirectory() as d:
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB])
    walk(bot, checkers, full=False, check_raises=True)
    said = "\n".join(bot.sent)
    check("a host whose check raises is still posted as failed",
          "could not be checked" in said and "daemon went away" in said, said)

# "The updates ran" is said when one did. A pass in which every update
# failed and whose list then cannot be written says the list alone.
with tempfile.TemporaryDirectory() as d:
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB])
    checkers[LOCAL_HOST].update_container = \
        lambda name, image, **kw: (False, "pull failed")
    n = walk(bot, checkers, full=True)
    said = "\n".join(bot.sent)
    ran = T("pending_write_failed", path=d, error="No space left on device")
    idle = T("pending_list_unwritten", path=d,
             error="No space left on device")
    check("the sentence for a list that could not be written when nothing "
          "was updated exists",
          idle != "pending_list_unwritten" and "{" not in idle
          and idle != ran, idle)
    check("a pass that updated nothing does not say 'the updates ran' over "
          "a list it could not write",
          n == 0 and said.count(idle) == 1 and ran not in said, said)
    check("…and still no host is reported as dropped out",
          "could not be checked" not in said, said)

# Two hosts whose updates both fail: the weaker sentence is said once for
# the pass too, as the stronger one is.
with tempfile.TemporaryDirectory() as d:
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB, NAS_WEB])
    tried = []
    for _host in (LOCAL_HOST, "nas"):
        checkers[_host].update_container = \
            lambda name, image, _h=_host, **kw: (
                tried.append((_h, name)), (False, "pull failed"))[1]
    s = scheduler.Scheduler.__new__(scheduler.Scheduler)
    s.bot, s.config = bot, bot.config
    s._checkers = lambda: [(checkers[LOCAL_HOST], LOCAL_HOST),
                           (checkers["nas"], "nas")]
    real = pending.atomic_write_json

    def failing(path, data, *a, **kw):
        if os.path.basename(path) == os.path.basename(bot.config.pending_file):
            raise OSError(errno.ENOSPC, "No space left on device", path)
        return real(path, data, *a, **kw)

    pending.atomic_write_json = failing
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            n = s._walk_hosts(
                lambda c, name: [dict(LOCAL_WEB if name == LOCAL_HOST
                                      else NAS_WEB)],
                what="Check", scheduled=True)
    finally:
        pending.atomic_write_json = real
    ran = T("pending_write_failed", path=d, error="No space left on device")
    idle = T("pending_list_unwritten", path=d,
             error="No space left on device")
    said = "\n".join(bot.sent)
    check("two hosts that updated nothing: the list sentence is said once "
          "per pass, not once per host",
          n == 0 and sorted(tried) == [(LOCAL_HOST, "web"), ("nas", "web")]
          and said.count(idle) == 1 and ran not in said,
          f"{n} {tried} {bot.sent}")


# ── 3. a major update that could not be stored for confirmation ───────
# The card's two buttons read major_confirmations.json. When the batch
# could not write the request there (the data directory full), both
# answer "No pending major update": the card then comes without them and
# says why, and the next pass, the file writable again, asks with them.
import container_store                                       # noqa: E402


def major_pass(d, full):
    """One scheduled pass over a local `web` whose update is a major one
    and asked about first; the major file's write fails when `full`.
    Returns (bot, [(text, reply_markup), …])."""
    bot, checkers = seeded(d, [LOCAL_WEB, LOCAL_DB])
    chk = checkers[LOCAL_HOST]
    chk._parse_image = lambda image: ("reg", "web", "1")
    chk._parse_semver = lambda tag: (int(tag), 0, 0)
    chk.get_highest_semver_tag = lambda reg, repo, tag: ("2", (2, 0, 0))
    HostScopedStore(bot.store, LOCAL_HOST).toggle_ask_before_major("web")
    cards = []
    bot.send_message = lambda text, reply_markup=None, auto=False: \
        cards.append((text, reply_markup))
    return bot, chk, cards


def run_major(bot, chk, full):
    real = container_store.atomic_write_json

    def failing(path, data, *a, **kw):
        if os.path.basename(path) == os.path.basename(
                bot.config.major_pending_file):
            raise OSError(errno.ENOSPC, "No space left on device", path)
        return real(path, data, *a, **kw)

    if full:
        container_store.atomic_write_json = failing
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            bot.handle_autoupdates([dict(LOCAL_WEB), dict(LOCAL_DB)], chk)
    finally:
        container_store.atomic_write_json = real


def major_cards(cards):
    head = T("major_confirm_prompt", name="web", tag="", old="1",
             new="2")
    return [(t, k) for t, k in cards if t.startswith(head)]


with tempfile.TemporaryDirectory() as d:
    bot, chk, cards = major_pass(d, full=True)
    run_major(bot, chk, full=True)
    got = major_cards(cards)
    why = T("major_confirm_unsaved", path=d)
    check("the sentence for a major request that could not be stored "
          "exists", why != "major_confirm_unsaved" and "{" not in why, why)
    check("the major update was held back, not run",
          chk.updated == [] and len(got) == 1, f"{chk.updated} {cards}")
    check("a request that could not be stored is asked without buttons",
          len(got) == 1 and got[0][1] is None, f"{got}")
    check("…and the card says why, with the folder",
          len(got) == 1 and got[0][0].endswith(why) and d in got[0][0],
          f"{got}")
    check("…and nothing is stored that a tap could find",
          HostScopedStore(bot.store, LOCAL_HOST).get_pending_major() == {},
          f"{HostScopedStore(bot.store, LOCAL_HOST).get_pending_major()}")
    check("…and the entry stays in the pending list for the next pass",
          LOCAL_WEB in left(bot), f"{left(bot)}")
    # The next pass, with room again: the same question, with its buttons.
    del cards[:]
    run_major(bot, chk, full=False)
    got = major_cards(cards)
    keys = [b["callback_data"] for t, k in got
            for row in (k or {}).get("inline_keyboard", []) for b in row]
    check("the next pass, the file writable again, asks with both buttons",
          len(got) == 1 and keys == ["confirm_major:web",
                                     "reject_major:web"]
          and why not in got[0][0], f"{got}")
    check("…and the request is stored now",
          "web" in HostScopedStore(bot.store, LOCAL_HOST)
          .get_pending_major(), "not stored")

with tempfile.TemporaryDirectory() as d:
    bot, chk, cards = major_pass(d, full=False)
    run_major(bot, chk, full=False)
    got = major_cards(cards)
    keys = [b["callback_data"] for t, k in got
            for row in (k or {}).get("inline_keyboard", []) for b in row]
    check("a request that was stored is asked with both buttons and no "
          "word about the disk",
          len(got) == 1 and keys == ["confirm_major:web",
                                     "reject_major:web"]
          and got[0][0] == T("major_confirm_prompt", name="web", tag="",
                             old="1", new="2"), f"{got}")


def main():
    for k, v in checks.items():
        print(("  ✅" if v else "  ❌"), k)
    if not all(checks.values()):
        print("FAIL")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
