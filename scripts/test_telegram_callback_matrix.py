#!/usr/bin/env python3
"""Telegram callback matrix: what every button press does today, through the real `_handle_callback`.

The command matrix (test_telegram_dispatch_matrix.py) pins what a typed
command answers. A button press takes a second entry path, and the core
split moves what sits behind it too: the pending file gets one reader
(Q5), the queue drain gets its own checker (Q7b), a host that left the
registry is refused (Q11b), "Update all" splits a mixed batch by host
(Q12), and the already-used button gets an answer (D10). This drives
every `callback_data` family the bot hands out, plus `noop`, against a
real `TelegramBot` and compares the result with a table taken from main
before anything moved.

Same three set-ups and the same fixture as the command matrix (imported
from it, not copied): `multi` (local, nas, dead, refused, flaky), `none`
(no registry) and `one` (a registry holding only the local host).

A row is a short scenario, because most presses only mean something
after the message that offered the button: `/stop web` and then
`stop_go:<tok>`, a notification and then `update_one:nas/web`. Each
step is recorded on its own: the transport log (reply texts, toasts,
button removals and keyboard edits, each keyboard as label→data),
which host backends were called and with what, the environment events
(which checker `update_container` ran on, among others), and the
exception the step raised. Threads a step starts are joined before the
next step, and an exception inside one lands in the step's events
through `threading.excepthook`. After the last step the row records the
pending file, the update queue, the live stop and restore offers and
the deferred majors per host.

The one-time tokens of the stop and restore offers are random; they are
read off the offered keyboard, pressed as they are, and written as
`<tok>` in the record. Snapshot tokens are a counter and stay as they
are.

Stand-ins, on top of the command matrix's (its header lists them):

  * `bot._download_file` (Telegram's file download) returns a small
    backup bundle, so an uploaded `.json` goes through the real
    `_offer_restore`;
  * the checker's `_wait_healthy`, which `restart_deps:` calls directly
    and which polls every 10 s for up to 30 s; it records and answers
    "healthy";
  * the engine's `_sleep` and `_clock`: a cooldown or a group's pause
    is recorded as a `wait Ns` event instead of sat out, on a clock
    that stands still (Q11c);
  * holding the update lock from outside (`lock` / `unlock` steps)
    stands for another update running;
  * an `age` step moves the live stop and restore offers past their
    TTL by rewriting their `created` stamp, instead of waiting 15
    minutes.

`python3 scripts/test_telegram_callback_matrix.py --snapshot [--app DIR]`
prints a fresh expectation table from DIR's app code (default this
tree's). The committed table was generated from main (8a74ba7) and then
read row by row against the branch each press lands in.
"""

import contextlib
import io
import json
import os
import pprint
import re
import shutil
import sys
import tempfile
import time

import test_telegram_dispatch_matrix as m

CHAT, USER, OTHER = m.CHAT, m.USER, "8"

# ── the scenarios ──────────────────────────────────────────────────────
_CUT = "cut off mid-write"
#: Steps, in order:
#:   ("type", text[, user])     a typed message through _handle_message
#:   ("upload", user)           a backup .json dropped into the chat
#:   ("notify", hosts)          the real notify_updates over the pending
#:                              entries of those hosts (None = all)
#:   ("tap", data[, user[, chat]])  a press; "<tok>" in data is the token
#:                              of the newest offered button that fits
#:   ("lock",) / ("unlock",)    hold / release the shared update lock
#:   ("release",)               give it back through the engine's door,
#:                              which starts the drainer (Q16)
#:   ("hold", host) / ("let_go", host)  a claim on that host alone, as
#:                              an update of one of its containers holds
#:                              it (`m.hold_host`); `lock` is every host
#:   ("fill", n)                put `q0` … `q<n-1>` on the queue
#:   ("mark_updating", key)     the engine counts `key` as being updated
#:   ("age",)                   push live stop/restore offers past the TTL
#:   ("major", host, name)      a deferred major in that host's store
#:   ("group", host, gid, members)  a group with restart_dependents on
#:                              in that host's store
#:   ("cooldown", host, name, seconds)  an update cooldown in that
#:                              host's store
#:   ("add_pending", name, image, host)
#:   ("drop_pending",)          remove every pending entry (the real
#:                              _remove_from_pending)
#:   ("raw_pending", bytes)     overwrite the pending file with these bytes
#:                              (Q6: a file Docksentry cannot read)
#:   ("full", which) / ("free",)  no room left for the pending list
#:                              ("pending") or the deferred majors
#:                              ("major"): every write of that file
#:                              fails with ENOSPC (`m.fill_disk`) until
#:                              `free`
SCENARIOS = [
    ("unauthorised chat", [("tap", "update_all", USER, "999")]),
    # ── stop ────────────────────────────────────────────────────────
    ("stop_cancel", [("type", "/stop web"), ("tap", "stop_cancel:<tok>"),
                     ("tap", "stop_go:<tok>")]),
    ("stop_cancel foreign", [("type", "/stop web"),
                             ("tap", "stop_cancel:<tok>", OTHER),
                             ("tap", "stop_go:<tok>")]),
    ("stop_cancel bare", [("type", "/stop web"), ("tap", "stop_cancel")]),
    ("stop_cancel bare foreign", [("type", "/stop web"),
                                  ("tap", "stop_cancel", OTHER),
                                  ("tap", "stop_go:<tok>")]),
    ("stop_go owner", [("type", "/stop web"), ("tap", "stop_go:<tok>"),
                       ("tap", "stop_go:<tok>")]),
    ("stop_go @nas", [("type", "/stop web @nas"),
                      ("tap", "stop_go:<tok>")]),
    ("stop_go foreign", [("type", "/stop web"),
                         ("tap", "stop_go:<tok>", OTHER),
                         ("tap", "stop_go:<tok>")]),
    ("stop_go expired", [("type", "/stop web"), ("age",),
                         ("tap", "stop_go:<tok>")]),
    ("stop_go unknown token", [("tap", "stop_go:0123456789ab")]),
    # ── restore ─────────────────────────────────────────────────────
    ("restore_cancel:<tok>", [("upload", USER), ("tap", "restore_cancel:<tok>"),
                              ("tap", "restore_go:<tok>")]),
    ("restore_cancel bare", [("upload", USER), ("tap", "restore_cancel"),
                             ("tap", "restore_go:<tok>")]),
    ("restore_go owner", [("upload", USER), ("tap", "restore_go:<tok>"),
                          ("tap", "restore_go:<tok>")]),
    ("restore_go foreign", [("upload", USER),
                            ("tap", "restore_go:<tok>", OTHER),
                            ("tap", "restore_go:<tok>")]),
    ("restore_go expired", [("upload", USER), ("age",),
                            ("tap", "restore_go:<tok>")]),
    ("restart_self", [("tap", "restart_self")]),
    ("restart_self after restore", [("upload", USER),
                                    ("tap", "restore_go:<tok>"),
                                    ("tap", "restart_self")]),
    ("restart_self after restore foreign",
     [("upload", USER), ("tap", "restore_go:<tok>"),
      ("tap", "restart_self", OTHER), ("tap", "restart_self")]),
    # ── update all / skip ───────────────────────────────────────────
    ("update_all bare", [("tap", "update_all")]),
    ("update_all:<tok> local", [("notify", ["local"]),
                                ("tap", "update_all:<tok>")]),
    ("update_all:<tok> mixed", [("notify", None),
                                ("tap", "update_all:<tok>")]),
    ("update_all:<tok> mixed, nas group head",
     [("group", "nas", "g1", ["web", "media"]), ("notify", None),
      ("tap", "update_all:<tok>")]),
    ("update_all:<tok> mixed, dead host",
     [("add_pending", "web", "nginx:1.25", "dead"), ("notify", None),
      ("tap", "update_all:<tok>")]),
    ("update_all:<tok> mixed, gone host",
     [("add_pending", "web", "nginx:1.25", "gone"), ("notify", None),
      ("tap", "update_all:<tok>")]),
    ("update_all:<tok> stale", [("tap", "update_all:7")]),
    ("update_all lock held", [("notify", None), ("lock",),
                              ("tap", "update_all:<tok>"), ("unlock",)]),
    # Q16: busy, the snapshot goes on the queue and the drainer runs it
    # once the lock comes back through the door.
    ("update_all lock held, then released",
     [("notify", None), ("lock",), ("tap", "update_all:<tok>"),
      ("release",)]),
    ("update_all bare lock held", [("lock",), ("tap", "update_all"),
                                   ("unlock",)]),
    ("update_all lock held, web being updated",
     [("notify", None), ("lock",), ("mark_updating", "web"),
      ("tap", "update_all:<tok>"), ("unlock",)]),
    ("update_skip", [("notify", None), ("tap", "update_skip")]),
    # B3: the button carries the token of the message it sits under, and
    # the tap removes exactly that message's entries. The bare form above
    # is a message from before the token and keeps its old reading.
    # The reading before the token, measured on the old code: a tap under a
    # nas-only message removed the local entries and left nas's.
    ("update_skip bare, nas message", [("notify", ["nas"]),
                                       ("tap", "update_skip")]),
    ("update_skip token, whole queue", [("notify", None),
                                        ("tap", "update_skip:1")]),
    ("update_skip token, nas message", [("notify", ["nas"]),
                                        ("tap", "update_skip:1")]),
    ("update_skip token, local message", [("notify", ["local"]),
                                          ("tap", "update_skip:1")]),
    ("update_skip token, newer entry stays",
     [("notify", ["local"]), ("add_pending", "db", "postgres:16", "local"),
      ("tap", "update_skip:1")]),
    ("update_skip token, unknown", [("tap", "update_skip:7")]),
    # A message from before a restart: its token must not name the new
    # run's first message (the counter starts at 1 again).
    ("update_skip token, from before a restart",
     [("notify", ["nas"]), ("restart",), ("notify", ["local"]),
      ("tap", "update_skip:1")]),
    ("update_skip token, unreadable file",
     [("notify", None), ("raw_pending", m.Q6_FILES[_CUT]),
      ("tap", "update_skip:1")]),
    # ── update one ──────────────────────────────────────────────────
    ("update_one:web", [("notify", None), ("tap", "update_one:web")]),
    ("update_one:nas/web", [("notify", None), ("tap", "update_one:nas/web")]),
    ("update_one not pending", [("tap", "update_one:db")]),
    ("update_one gone host", [("add_pending", "web", "nginx:1.25", "gone"),
                              ("tap", "update_one:gone/web")]),
    ("update_one empty file", [("drop_pending",), ("tap", "update_one:web")]),
    # The file a single update leaves when it took the last entry is `[]`,
    # not gone; a tap on it says "not in the list", not "nothing pending".
    ("update_one after the last single update",
     [("notify", None), ("tap", "update_one:web"), ("tap", "update_one:web")]),
    # ── Q6: a pending file Docksentry cannot read ───────────────────
    ("update_one unreadable file", [("raw_pending", m.Q6_FILES[_CUT]),
                                    ("tap", "update_one:web")]),
    ("update_all bare unreadable file", [("raw_pending", m.Q6_FILES[_CUT]),
                                         ("tap", "update_all")]),
    ("update_all:<tok> unreadable file",
     [("notify", None), ("raw_pending", m.Q6_FILES[_CUT]),
      ("tap", "update_all:<tok>")]),
    ("update_skip unreadable file",
     [("notify", None), ("raw_pending", m.Q6_FILES[_CUT]),
      ("tap", "update_skip")]),
    ("queue drain after a remote tap",
     [("add_pending", "db", "postgres:16", "local"), ("lock",),
      ("tap", "update_one:db"), ("unlock",), ("tap", "update_one:nas/web")]),
    ("queue drain after a local tap",
     [("add_pending", "db", "postgres:16", "local"), ("lock",),
      ("tap", "update_one:nas/web"), ("unlock",), ("tap", "update_one:db")]),
    ("queue twice while locked",
     [("add_pending", "db", "postgres:16", "local"), ("lock",),
      ("tap", "update_one:db"), ("tap", "update_one:db"), ("unlock",)]),
    # Q11c: a tap runs through the shared batch. The cooldown of the
    # container just updated holds the queued one behind it, the queued
    # group-mate gets the group's wait, and the head's dependents are
    # restarted — as "Update all" does with the same containers.
    ("queue drain after a cooldown container",
     [("cooldown", "local", "web", 60),
      ("add_pending", "db", "postgres:16", "local"), ("lock",),
      ("tap", "update_one:db"), ("unlock",), ("tap", "update_one:web")]),
    ("update_one cooldown container, nothing queued",
     [("cooldown", "local", "web", 60), ("notify", None),
      ("tap", "update_one:web")]),
    # D5: "Update all" waits for the cooldown after the last recreate on
    # the host, as the tap above does; before it, it did not.
    # A single update in Telegram waits out the cooldown too: the tap and
    # the typed `/update <name>` (which goes through the same batch as
    # "Update all"). Discord's /update and the Web's single row do not
    # wait (pinned in their own matrices). Said in the changelog.
    ("tap update_one after a cooldown container",
     [("cooldown", "local", "web", 60), ("notify", None),
      ("tap", "update_one:web"),
      ("add_pending", "web", "nginx:1.25", "local"),
      ("tap", "update_one:web")]),
    ("typed /update after a cooldown container",
     [("cooldown", "local", "web", 60), ("notify", None),
      ("tap", "update_one:web"),
      ("add_pending", "web", "nginx:1.25", "local"),
      ("type", "/update web")]),
    ("update_all after a cooldown container",
     [("cooldown", "local", "web", 60), ("notify", None),
      ("tap", "update_one:web"),
      ("add_pending", "db", "postgres:16", "local"),
      ("tap", "update_all")]),
    # D8: a group's head that is rolled back, and a dependent that cannot
    # be restarted. The note about it counts as a failure: it is said in a
    # message of its own while the batch goes on (like any failure line),
    # under the closing message when it is the batch's last step, and the
    # closing count has one failure more than the head's own.
    ("update_all: head rolled back, a dependent not restarted, more follow",
     [("add_pending", "db", "postgres:16", "local"),
      ("notify", ["local"]), ("group", "local", "g1", ["web", "db"]),
      ("fails", "web"), ("restart_fails", "db"), ("tap", "update_all:<tok>")]),
    ("update_all: head rolled back, a dependent not restarted, last step",
     [("notify", ["local"]), ("group", "local", "g1", ["web", "db"]),
      ("fails", "web"), ("restart_fails", "db"), ("tap", "update_all:<tok>")]),
    ("queue drain after a group head",
     [("group", "local", "g1", ["web", "db"]),
      ("add_pending", "db", "postgres:16", "local"), ("lock",),
      ("tap", "update_one:db"), ("unlock",), ("tap", "update_one:web")]),
    # ── majors ──────────────────────────────────────────────────────
    ("confirm_major:web", [("major", "local", "web"),
                           ("tap", "confirm_major:web")]),
    ("confirm_major:nas/web", [("major", "nas", "web"),
                               ("tap", "confirm_major:nas/web")]),
    ("confirm_major gone host", [("major", "gone", "web"),
                                 ("tap", "confirm_major:gone/web")]),
    ("confirm_major gone host, nothing deferred",
     [("tap", "confirm_major:gone/web")]),
    ("confirm_major none pending", [("tap", "confirm_major:web")]),
    ("confirm_major lock held", [("major", "local", "web"), ("lock",),
                                 ("tap", "confirm_major:web"), ("unlock",)]),
    ("confirm_major lock held, confirmed again from its answer",
     [("major", "local", "web"), ("lock",), ("tap", "confirm_major:web"),
      ("unlock",), ("tap", "confirm_major:web")]),
    ("confirm_major:nas/web lock held",
     [("major", "nas", "web"), ("lock",), ("tap", "confirm_major:nas/web"),
      ("unlock",)]),
    # ── typed updates with the lock held (Q16) ──────────────────────
    ("/update web lock held", [("lock",), ("type", "/update web"),
                               ("unlock",)]),
    ("/update web* lock held, then released",
     [("lock",), ("type", "/update web*"), ("release",)]),
    ("/update db lock held", [("lock",), ("type", "/update db"),
                              ("unlock",)]),
    ("/update web @all lock held", [("lock",), ("type", "/update web @all"),
                                    ("unlock",)]),
    ("/updateall lock held", [("lock",), ("type", "/updateall"),
                              ("unlock",)]),
    ("/updateall @nas lock held", [("lock",), ("type", "/updateall @nas"),
                                   ("unlock",)]),
    ("/updateall @all lock held, then released",
     [("lock",), ("type", "/updateall @all"), ("release",)]),
    ("reject_major:web", [("major", "local", "web"),
                          ("tap", "reject_major:web")]),
    ("reject_major:nas/web", [("major", "nas", "web"),
                              ("tap", "reject_major:nas/web")]),
    ("reject_major gone host", [("major", "local", "web"),
                                ("tap", "reject_major:gone/web")]),
    # ── lifecycle / groups / leftovers ──────────────────────────────
    ("lifecycle:stop:web", [("tap", "lifecycle:stop:web")]),
    # B6: the button under /status asks like a typed /stop.
    ("lifecycle:stop:web confirmed", [("tap", "lifecycle:stop:web"),
                                      ("tap", "stop_go:<tok>")]),
    ("lifecycle:stop:web cancelled", [("tap", "lifecycle:stop:web"),
                                      ("tap", "stop_cancel:<tok>"),
                                      ("tap", "stop_go:<tok>")]),
    ("lifecycle:stop:web foreign", [("tap", "lifecycle:stop:web"),
                                    ("tap", "stop_go:<tok>", OTHER),
                                    ("tap", "stop_go:<tok>")]),
    ("lifecycle:stop:web protected", [("type", "/protect web"),
                                      ("tap", "lifecycle:stop:web")]),
    ("lifecycle:stop:nosuch", [("tap", "lifecycle:stop:nosuch")]),
    ("lifecycle:restart:web", [("tap", "lifecycle:restart:web")]),
    ("lifecycle:bad:web", [("tap", "lifecycle:bad:web")]),
    ("lifecycle:stop", [("tap", "lifecycle:stop")]),
    ("restart_deps:<gid>", [("group", "local", "g1", ["web", "db"]),
                            ("tap", "restart_deps:g1")]),
    ("restart_deps one member", [("group", "local", "g1", ["web"]),
                                 ("tap", "restart_deps:g1")]),
    ("restart_deps lock held", [("group", "local", "g1", ["web", "db"]),
                                ("lock",), ("tap", "restart_deps:g1")]),
    ("restart_deps unknown", [("tap", "restart_deps:nosuch")]),
    ("restart_deps typed foreign",
     [("group", "local", "g1", ["web", "db"]), ("type", "/groups g1"),
      ("tap", "restart_deps:g1", OTHER), ("tap", "restart_deps:g1")]),
    ("lifecycle typed", [("type", "/status web"),
                         ("tap", "lifecycle:restart:web")]),
    ("lifecycle typed foreign",
     [("type", "/status web"), ("tap", "lifecycle:restart:web", OTHER),
      ("tap", "lifecycle:restart:web")]),
    ("lifecycle stop typed foreign",
     [("type", "/status web"), ("tap", "lifecycle:stop:web", OTHER)]),
    ("noop", [("notify", None), ("tap", "update_one:web"), ("tap", "noop")]),
    ("unknown data", [("tap", "bogus")]),
    # ── a data directory with no room left ──────────────────────────
    # The update ran; only the list could not be rewritten after it.
    # `db` is added so that something stays in the list on a single
    # host too: a list that empties is deleted, which writes nothing.
    ("full disk: update_one:web",
     [("notify", None), ("full", "pending"), ("tap", "update_one:web")]),
    ("full disk: /update web",
     [("add_pending", "db", "postgres:16", "local"), ("full", "pending"),
      ("type", "/update web")]),
    ("full disk: update_all:<tok>",
     [("notify", ["local"]), ("add_pending", "db", "postgres:16", "local"),
      ("full", "pending"), ("tap", "update_all:<tok>")]),
    ("full disk: update_skip token",
     [("notify", ["local"]), ("add_pending", "db", "postgres:16", "local"),
      ("full", "pending"), ("tap", "update_skip:1")]),
    ("full disk: update_skip bare",
     [("notify", None), ("full", "pending"), ("tap", "update_skip")]),
    ("full disk: two queued taps drained",
     [("add_pending", "db", "postgres:16", "local"), ("lock",),
      ("tap", "update_one:web"), ("tap", "update_one:db"),
      ("full", "pending"), ("release",)]),
    # One entry of the drain fails, the other updates: the drain says
    # "the updates ran" whichever of them comes first.
    ("full disk: two queued taps drained, the first one fails",
     [("add_pending", "db", "postgres:16", "local"), ("lock",),
      ("tap", "update_one:web"), ("tap", "update_one:db"),
      ("fails", "web"), ("full", "pending"), ("release",)]),
    ("full disk: two queued taps drained, the second one fails",
     [("add_pending", "db", "postgres:16", "local"), ("lock",),
      ("tap", "update_one:web"), ("tap", "update_one:db"),
      ("fails", "db"), ("full", "pending"), ("release",)]),
    # The deferred majors: confirmed twice while their file cannot be
    # written, and twice more once it can.
    ("full disk: confirm_major:web, confirmed again",
     [("major", "local", "web"), ("full", "major"),
      ("tap", "confirm_major:web"), ("tap", "confirm_major:web"),
      ("free",), ("tap", "confirm_major:web"),
      ("tap", "confirm_major:web")]),
    ("full disk: reject_major:web",
     [("major", "local", "web"), ("full", "major"),
      ("tap", "reject_major:web")]),
    # The memory of a confirmed major belongs to its request: stored
    # again with the same payload, or skipped in between, the next
    # confirmation is a new one and runs.
    ("full disk: major confirmed, stored again, confirmed",
     [("major", "local", "web"), ("full", "major"),
      ("tap", "confirm_major:web"), ("free",),
      ("major", "local", "web"), ("tap", "confirm_major:web")]),
    ("full disk: major confirmed, skipped, stored again, confirmed",
     [("major", "local", "web"), ("full", "major"),
      ("tap", "confirm_major:web"), ("free",),
      ("tap", "reject_major:web"),
      ("major", "local", "web"), ("tap", "confirm_major:web")]),
    # ── an update on one host only ──────────────────────────────────
    ("per host: nas held, /stop web confirmed",
     [("hold", "nas"), ("type", "/stop web"), ("tap", "stop_go:<tok>"),
      ("let_go", "nas")]),
    ("per host: nas held, /stop web @nas",
     [("hold", "nas"), ("type", "/stop web @nas"), ("let_go", "nas")]),
    ("per host: local held, /stop web",
     [("hold", "local"), ("type", "/stop web"), ("let_go", "local")]),
    ("per host: local held, /stop web @nas confirmed",
     [("hold", "local"), ("type", "/stop web @nas"),
      ("tap", "stop_go:<tok>"), ("let_go", "local")]),
    ("per host: /stop web @nas, nas held before the press",
     [("type", "/stop web @nas"), ("hold", "nas"),
      ("tap", "stop_go:<tok>"), ("let_go", "nas")]),
    ("per host: /stop web, nas held before the press",
     [("type", "/stop web"), ("hold", "nas"), ("tap", "stop_go:<tok>"),
      ("let_go", "nas")]),
    ("per host: /stop web, lock held before the press",
     [("type", "/stop web"), ("lock",), ("tap", "stop_go:<tok>"),
      ("unlock",)]),
    ("per host: nas held, lifecycle:restart:web",
     [("hold", "nas"), ("tap", "lifecycle:restart:web"),
      ("let_go", "nas")]),
    ("per host: local held, lifecycle:restart:web",
     [("hold", "local"), ("tap", "lifecycle:restart:web"),
      ("let_go", "local")]),
    ("per host: lock held, lifecycle:restart:web",
     [("lock",), ("tap", "lifecycle:restart:web"), ("unlock",)]),
    ("per host: nas held, lifecycle:stop:web confirmed",
     [("hold", "nas"), ("tap", "lifecycle:stop:web"),
      ("tap", "stop_go:<tok>"), ("let_go", "nas")]),
    ("per host: local held, lifecycle:stop:web",
     [("hold", "local"), ("tap", "lifecycle:stop:web"),
      ("let_go", "local")]),
]

#: Rows that are wrong today and pinned as they are, with the slice
#: meant to change them. Read off the generated table by hand. Empty
#: since D10 answered the used button.
KNOWN_DEFECTS = {}

#: Rows another slice leans on as they are today (not wrong, but named).
PINNED_FOR = {
    ("multi", "update_one empty file"):
        "Q5: the emptied pending file is deleted, the tap says nothing pending",
    ("none", "update_one empty file"):
        "Q5: the emptied pending file is deleted, the tap says nothing pending",
    ("one", "update_one empty file"):
        "Q5: the emptied pending file is deleted, the tap says nothing pending",
}

#: Where each family lands in app/telegram_bot.py, first read against
#: main at 8a74ba7. Since D8 each family is its own `_cb_<family>`
#: method behind `_CALLBACK_ROUTES`, so the notes name methods rather
#: than line numbers, which move with every slice. Printed above its rows
#: by --snapshot, so a regenerated table keeps the review notes.
BRANCH_NOTES = {
    "unauthorised chat": "`_handle_callback`: `_check_auth` refuses before "
        "the audit seam and answers the toast only.",
    "stop_cancel": "`_cb_stop_cancel`: owner gate before the buttons come "
        "off, then drops only its own token; the bare legacy form only "
        "takes its buttons off and leaves the table to the live offers.",
    "stop_go": "`_cb_stop_go`: the owner gate (fail closed), the TTL and the "
        "pop come first, the buttons come off after; the press re-runs "
        "`lifecycle.act` with the offer's own @token.",
    "restore_cancel": "`_cb_restore_cancel` drops only its own token; the "
        "bare legacy form drops nothing, so the offer still restores.",
    "restore_go": "`_cb_restore_go`: owner gate before the buttons come off; "
        "the sweep at the top of `_handle_callback` has already dropped an "
        "expired offer.",
    "restart_self": "`_cb_restart_self`: `restart_self` with the caller's "
        "checker.",
    "update_all": "`_cb_update_all`: token → snapshot (stale answers and "
        "stops), bare → the whole pending file; `run_updates` on a thread "
        "with the caller's (local) checker. Since Q12 it runs one batch per "
        "host, in the order the hosts first appear, each with that host's "
        "checker: the netns snapshot (`inspect --format`) and a group head's "
        "cascade (wait_healthy, the dependents' restart) go to the entry's "
        "own host. A host that stops answering fails its own entry from the "
        "snapshot; a host the registry does not know keeps the caller's "
        "checker and the batch refuses it. Since Q16 a busy lock queues the "
        "whole set (snapshot, or the file for the bare form) through "
        "`claim_or_queue_many` instead of 'already in progress'; one key "
        "gets the tap's sentence, several a heading (naming what is being "
        "updated, if anything) and a line each. Released through the door, "
        "the drainer runs them.",
    "update_skip": "`_cb_update_skip`: a token removes exactly the entries "
        "of the message it sits under; the bare legacy form, on multi, "
        "keeps the other hosts' entries, on single deletes the file.",
    "update_one": "`_cb_update_one` rebuilds the keyboard without the tapped "
        "button (`noop`), `_run_single_update` on a thread; it reassigns "
        "`checker` to the tapped key's host (in `_run_single_update`). Until "
        "Q7b it handed that one to its own drain (`_drain_update_queue`, "
        "gone since Q13), and `_checker_for` returns the caller's checker "
        "for the local host, so a queued local key ran on nas's; now the "
        "drain gets the checker the tap was called with. A pending key whose "
        "host the registry does not know (`gone`) is refused in `run_keys` "
        "since Q11b: 'Unknown host', nothing runs, the entry stays. Since "
        "Q11c `run_keys` runs each key through the shared batch: the netns "
        "snapshot asks the tapped key's own host (the extra `inspect "
        "--format`), a group head's dependents are restarted, and a queued "
        "key waits the last recreate's cooldown and its group's pause first. "
        "Since UX8 a key that is not pending, on a managed host, has its "
        "labels read (the `inspect --format` in the not-pending rows): a "
        "pinned, excluded or labelled container is answered with that, "
        "only one held by nothing with 'not in update list'.",
    "queue": "`_run_single_update`: lock busy → enqueue (position, then "
        "'already in the queue'). Since Q13 the engine's drainer works it "
        "off once the tap that held the lock releases it, whatever that tap "
        "did: one that ran nothing (key not listed, so on a single host the "
        "remote tap) used to return before the drain, and the queued `db` "
        "waited for the next sweep. Now it runs right after.",
    "confirm_major": "`_cb_confirm_major`: on a thread, "
        "`_confirm_major_update`; busy lock still refuses and does not queue "
        "(my decision for Q16), with a sentence that says so and that the "
        "major still waits. A key whose host the registry does not know "
        "(`gone`, and `nas` on a single host) answers 'Unknown host' since "
        "Q11b, before anything is looked up; nothing runs and the deferred "
        "major stays.",
    "reject_major": "`_cb_reject_major` drops the deferred major in that "
        "host's store. A key whose host the registry does not know (`gone`, "
        "and `nas` on a single host) answers 'Unknown host' since Q11b, like "
        "confirm_major: before, `_store_for` handed it the local store, so "
        "the local `web`'s deferred major went and the chat said 'skipped'.",
    "lifecycle": "`_cb_lifecycle`: local only; a bad split or action is a "
        "toast.",
    "/update": "typed, with the lock held (Q16): no lookup on a host and "
        "no `check_all`; the pending entries the pattern names (exactly, "
        "or as a glob) on the targeted hosts go to `run_updates` on a "
        "thread, which queues them. A name the pending list does not hold "
        "answers 'already in progress' as before. Without `@host` it "
        "stays local, so nas's `web` is still pending after the release.",
    "/updateall": "typed, with the lock held (Q16): the same set as the "
        "free path (the file, or its `@host` part) goes through "
        "`_handle_callback` to `run_updates` and is queued. Without "
        "`@host` it is the local host on multi as well.",
    "restart_deps": "`_cb_restart_deps`: local group, needs two members; the "
        "cascade runs on a thread, under the host's update lock; a busy lock "
        "refuses it (toast, buttons stay).",
    "noop": "`_cb_noop`: an empty answer, so Telegram's spinner stops "
        "without a toast (D10). Nothing else happens.",
    "full disk": "the write of pending_updates.json or of "
        "major_confirmations.json fails with ENOSPC (the `full` step). "
        "`run_keys` (a tap, a drained entry) hands the error to its "
        "caller, `_remove_from_pending` (`run_updates`, the token form of "
        "'I'll do it manually') returns it: the update's own result goes "
        "out as it was, then one sentence about the list, the claim goes "
        "back, nothing raises in a thread. `pending_write_failed` when "
        "something was updated, `pending_list_unwritten` when nothing was. "
        "A confirmed major whose entry could not be taken out is "
        "remembered in memory: confirming it again runs nothing and says "
        "'No pending major update'. Before, measured on 5e88f9d: the "
        "thread of a tap and of `run_updates` died with OSError (no "
        "closing 'Update Result'), `update_skip` raised into the listener, "
        "a drained update that succeeded was said as failed, and the "
        "second confirmation ran `update_container` again.",
    "per host": "the lifecycle doors while one host updates: "
        "`_cmd_lifecycle`, `_cb_stop_go` and `_cb_lifecycle` hand "
        "`lifecycle` the engine's `host_busy`, and its guard asks it for "
        "the host of each target. A stop, start or restart is refused "
        "(`lifecycle_busy`) on the host that updates and runs on every "
        "other; the whole lock (`lock`: the scheduled pass, a "
        "self-update) refuses every host. Before, every door passed "
        "`update_running`, which is true while any host is held: the "
        "rows with `nas` held and a target on local were refused.",
    "unknown data": "no branch: nothing answers.",
}


def _family(name):
    for key in sorted(BRANCH_NOTES, key=len, reverse=True):
        if name.startswith(key):
            return key
    if name.startswith("queue"):
        return "queue"
    return name


# ── the restore bundle a dropped file holds ────────────────────────────
def _bundle():
    import backup
    return {"schema_version": backup.SCHEMA_VERSION, "instance": "matrix",
            "generated_at": "2026-11-19T10:00:00", "docksentry_version": "x",
            "pinned": ["db"]}


# ── one row ────────────────────────────────────────────────────────────
def _kb_str(markup):
    rows = (markup or {}).get("inline_keyboard") or []
    if not rows:
        return ""
    return " ".join("[" + " | ".join(
        f"{b.get('text', '')}→{b.get('callback_data', '')}" for b in r) + "]"
        for r in rows)


class Row:
    def __init__(self, setup):
        self.setup = setup
        (self.bot, self.checker, self.backends, self.log,
         self.data) = m.build(setup)
        # Tokens read `1`, `2`, … in the rows below; the real run prefix is
        # random per start (see the `restart` step).
        self.bot._snapshot_boot = ""
        self.markups = []           # every reply_markup sent, in order
        self.tokens = {}            # real token → "<tok>"
        bot, log = self.bot, self.log

        # Message ids and recorded edits as in the T2 fixture (UX1: a
        # batch's status message is edited).
        sent_ids = []

        def send_message(text, reply_markup=None, auto=False, _held=False,
                         silent=False, once=False, single=False):
            log.append(("silent" if silent else "send", text,
                        _kb_str(reply_markup)))
            self.markups.append(reply_markup)
            for r in (reply_markup or {}).get("inline_keyboard") or []:
                for b in r:
                    mt = re.match(r"(stop_go|stop_cancel|restore_go|"
                                  r"restore_cancel):"
                                  r"([0-9a-f]{12})$",
                                  b.get("callback_data") or "")
                    if mt:
                        self.tokens[mt.group(2)] = "<tok>"
            # The id a tap under this message carries (`tap` below): the
            # owner of a button is told by it (B5).
            sent_ids.append(100 + len(self.markups) - 1)
            return {"ok": True, "result": {"message_id": sent_ids[-1]}}

        def api_call(method, data=None, *a, **k):
            if method == "editMessageText":
                log.append(("edit", (data or {}).get("text", ""), ""))
                return {"ok": True, "result": {}}
            kb = ""
            if data and "reply_markup" in data:
                kb = _kb_str(json.loads(data["reply_markup"])) or "[]"
            log.append(("api", method, kb))
            return {"ok": True, "result": {}}

        bot.send_message = send_message
        bot.api_call = api_call
        bot._download_file = lambda file_id: (
            m.EVENTS.append(f"download_file({file_id!r})"),
            json.dumps(_bundle()).encode())[1]

        def wait_healthy(ch, name, max_starting=None, interval=10):
            m.EVENTS.append(f"wait_healthy@{ch.backend.name}:{name} "
                            f"max={max_starting}")
            return "healthy", "running", "healthy"
        type(self.checker)._wait_healthy = wait_healthy
        # The engine's waits (a cooldown, a group's pause) are recorded
        # instead of sat out, on a clock that stands still.
        bot.engine._sleep = lambda s: m.EVENTS.append(f"wait {s:g}s")
        bot.engine._clock = lambda: 1000.0
        self.n = 0

    # ── steps ──
    def _pending(self):
        from telegram_bot import read_pending
        return read_pending(self.bot.config.pending_file)

    def _resolve(self, data):
        if "<tok>" not in data:
            return data, None
        pat = re.compile("^" + re.escape(data).replace(
            re.escape("<tok>"), "([0-9a-f]+)") + "$")
        for i in range(len(self.markups) - 1, -1, -1):
            for r in (self.markups[i] or {}).get("inline_keyboard") or []:
                for b in r:
                    if pat.match(b.get("callback_data") or ""):
                        return b["callback_data"], i
        return data.replace("<tok>", "none-offered"), None

    def _markup_holding(self, data):
        for i in range(len(self.markups) - 1, -1, -1):
            for r in (self.markups[i] or {}).get("inline_keyboard") or []:
                if any(b.get("callback_data") == data for b in r):
                    return i
        return None

    def do(self, step):
        kind, args = step[0], step[1:]
        bot = self.bot
        if kind == "type":
            user = args[1] if len(args) > 1 else USER
            bot._handle_message({"message_id": 1, "text": args[0],
                                 "from": {"id": int(user)},
                                 "chat": {"id": int(CHAT)}},
                                self.checker, None)
        elif kind == "upload":
            bot._handle_message({"message_id": 1, "text": "",
                                 "document": {"file_name": "backup.json",
                                              "file_size": 200,
                                              "file_id": "F1"},
                                 "from": {"id": int(args[0])},
                                 "chat": {"id": int(CHAT)}},
                                self.checker, None)
        elif kind == "notify":
            from telegram_bot import pending_host
            rows = [u for u in self._pending()
                    if args[0] is None or pending_host(u) in args[0]]
            bot.notify_updates(rows)
        elif kind == "tap":
            data, idx = self._resolve(args[0])
            if idx is None:
                idx = self._markup_holding(data)
            user = args[1] if len(args) > 1 else USER
            chat = args[2] if len(args) > 2 else CHAT
            self.n += 1
            msg = {"message_id": 100 + (idx if idx is not None else 0),
                   "chat": {"id": int(chat)}}
            if idx is not None and self.markups[idx]:
                msg["reply_markup"] = self.markups[idx]
            bot._handle_callback({"id": f"cb{self.n}", "data": data,
                                  "from": {"id": int(user)},
                                  "message": msg}, self.checker)
        elif kind == "restart":
            # What a start does to the snapshot store: empty, counting from
            # 1 again. The run prefix is new each time.
            bot._update_snapshots = {}
            bot._snapshot_seq = 0
            if hasattr(bot, "_snapshot_boot"):
                bot._snapshot_boot = "r"
        elif kind == "lock":
            bot._update_lock.acquire()
        elif kind == "unlock":
            bot._update_lock.release()
        elif kind == "release":
            bot.engine.release_update()
        elif kind == "hold":
            m.hold_host(bot.engine, args[0])
        elif kind == "let_go":
            m.let_host_go(bot.engine, args[0])
        elif kind == "fill":
            bot.engine.enqueue_updates([f"q{i}" for i in range(args[0])])
        elif kind == "mark_updating":
            bot.engine.mark_updating(args[0])
        elif kind == "age":
            for table in ("_pending_stops", "_pending_restores"):
                for rec in (getattr(bot, table, None) or {}).values():
                    # On the bot's own clock (monotonic since F6).
                    rec["created"] = (getattr(bot, "_now", time.time)()
                                      - bot.STOP_CONFIRM_TTL - 1)
        elif kind == "major":
            bot._store_for(args[0]).add_pending_major(args[1], {
                "image": "nginx:1.25", "old_version": "1.25.0",
                "new_version": "2.0.0", "compose": {}})
        elif kind == "group":
            bot._store_for(args[0]).save_group(args[1], args[1], args[2],
                                               wait_seconds=5,
                                               restart_dependents=True)
        elif kind == "cooldown":
            bot._store_for(args[0]).set_cooldown(args[1], args[2])
        elif kind == "add_pending":
            from container_store import atomic_write_json
            rows = self._pending() + [{
                "name": args[0], "image": args[1], "host": args[2],
                "old_version": "1.0.0", "new_version": "1.1.0"}]
            atomic_write_json(bot.config.pending_file, rows)
        elif kind == "drop_pending":
            from telegram_bot import pending_key
            bot._remove_from_pending([pending_key(u)
                                      for u in self._pending()])
        elif kind == "raw_pending":
            with open(bot.config.pending_file, "wb") as f:
                f.write(args[0])
        elif kind == "full":
            m.fill_disk(bot.config, args[0])
        elif kind == "free":
            m.FULL.clear()
        elif kind == "fails":
            m.FAILING.add(args[0])
        elif kind == "restart_fails":
            m.RESTART_FAILS.add(args[0])
        else:
            raise ValueError(f"unknown step {kind!r}")

    def norm(self, s):
        from version import VERSION
        s = str(s).replace(self.data, "{DATA}").replace(VERSION, "{VERSION}")
        for tok, rep in self.tokens.items():
            s = s.replace(tok, rep)
        return m._short(s)

    def label(self, step):
        parts = [step[0]] + [
            x if isinstance(x, str) else repr(x) for x in step[1:]]
        return self.norm(" ".join(parts))

    def state(self):
        from telegram_bot import pending_host
        bot = self.bot
        pf = bot.config.pending_file
        pending = None
        if os.path.exists(pf):
            with open(pf, "rb") as f:
                raw = f.read()
            try:
                usable = isinstance(json.loads(raw.decode("utf-8")), list)
            except ValueError:
                usable = False
            # A file nothing can read is recorded as its bytes, so a row
            # shows whether a press left it alone, rewrote or deleted it.
            pending = [f"{u.get('name')}@{pending_host(u)}"
                       for u in self._pending()] if usable \
                else f"unreadable: {raw!r}"
        # `gone` only where it has a store of its own: on a single host
        # `_store_for` hands every host the raw store, so it would just
        # repeat what `local` shows.
        hosts = ["local"] + (["nas", "gone"] if self.setup == "multi"
                             else [])
        majors = {h: sorted(bot._store_for(h).get_pending_major())
                  for h in hosts}
        return {"pending": pending,
                "queue": [k for k, _ in bot.engine.queued_updates()],
                "stops": len(getattr(bot, "_pending_stops", None) or {}),
                "restores": len(getattr(bot, "_pending_restores", None)
                                or {}),
                "majors": {h: v for h, v in majors.items() if v},
                "locked": bot._update_lock.locked()}


def _join():
    hung, i = [], 0
    while i < len(m.STARTED):                       # threads may start threads
        m.STARTED[i].join(20)
        if m.STARTED[i].is_alive():
            hung.append(m.STARTED[i].name)
        i += 1
    del m.STARTED[:]
    return hung


def run_scenario(setup, steps):
    """Drive one scenario; return (record, escapes)."""
    import hosts as hostslib
    hostslib.forget_unreachable()
    m.EVENTS.clear()
    del m.ESCAPES[:]
    del m.STARTED[:]
    del m.THREAD_ERRORS[:]
    row = Row(setup)
    m.EVENTS.clear()                # build() leaves nothing worth pinning
    for b in row.backends.values():
        del b.calls[:]
    del row.log[:]
    out_steps = []
    sink = io.StringIO()
    for step in steps:
        mark_log = len(row.log)
        mark_calls = {n: len(b.calls) for n, b in row.backends.items()}
        m.EVENTS.clear()
        del m.THREAD_ERRORS[:]
        raised = None
        with contextlib.redirect_stdout(sink), \
                contextlib.redirect_stderr(sink):
            try:
                row.do(step)
            except Exception as e:                  # noqa: BLE001
                raised = type(e).__name__
            hung = _join()
        out = []
        for kind, body, kb in row.log[mark_log:]:
            line = row.norm(body) if kind == "send" \
                else f"<{kind}> {row.norm(body)}".rstrip()
            if kb:
                line += f"  {row.norm(kb)}"
            out.append(line)
        touched = {n: m._calls_summary(b.calls[mark_calls[n]:])
                   for n, b in row.backends.items()
                   if len(b.calls) > mark_calls[n]}
        events = [row.norm(e) for e in m.EVENTS] + list(m.THREAD_ERRORS) \
            + [f"thread did not finish: {h}" for h in hung]
        out_steps.append({"do": row.label(step), "out": out,
                          "hosts": touched, "events": events,
                          "raised": raised})
    state = row.state()
    if state["locked"]:
        try:
            row.bot._update_lock.release()
        except RuntimeError:
            # A claim of one host that nobody gave back (not the whole
            # lock this harness takes): the row's state already says
            # `locked`, which is the failure; the harness does not crash.
            pass
    escapes = list(m.ESCAPES)
    shutil.rmtree(row.data, ignore_errors=True)
    return {"steps": out_steps, "state": state}, escapes


def all_rows():
    return [(s, name) for s in m.SETUPS for name, _ in SCENARIOS]


_STEPS = dict(SCENARIOS)


def _expected_for(setup, name):
    if (setup, name) in EXPECTED:
        return EXPECTED[(setup, name)]
    if setup in ("none", "one"):
        return EXPECTED.get(("single", name))
    return None


# ── checks ─────────────────────────────────────────────────────────────
def trap_checks():
    """The trap, driven through this entry path: a call past the
    stand-ins made inside `_handle_callback` and swallowed there still
    lands in ESCAPES, and an exception inside a thread a press started
    still lands in the step's events."""
    import telegram_bot
    results = []
    real_sweep = telegram_bot.TelegramBot._sweep_restores

    def leaky(self):
        try:
            import subprocess
            subprocess.run(["docker", "info"])
        except Exception:                           # noqa: BLE001
            pass                                    # swallowed on purpose
        return real_sweep(self)
    telegram_bot.TelegramBot._sweep_restores = leaky
    try:
        rec, esc = run_scenario("none", [("tap", "bogus")])
    finally:
        telegram_bot.TelegramBot._sweep_restores = real_sweep
    results.append(("the trap catches a swallowed subprocess.run inside "
                    "_handle_callback",
                    len(esc) == 1 and esc[0].startswith("subprocess.run")))

    real_single = telegram_bot.TelegramBot._run_single_update

    def boom(self, *a, **k):
        raise RuntimeError("inside the update thread")
    telegram_bot.TelegramBot._run_single_update = boom
    try:
        rec, esc = run_scenario("none", [("tap", "update_one:web")])
    finally:
        telegram_bot.TelegramBot._run_single_update = real_single
    results.append(("an exception inside a press's thread is recorded",
                    rec["steps"][0]["events"] == ["RuntimeError in thread"]
                    and not esc))
    return results


#: Q6, written by hand before the change: the two presses that read the
#: pending file themselves (`_run_single_update` and the bare
#: "Update all" through `run_updates`) raised inside their thread on a
#: file they could not read, and the chat heard nothing after the toast.
#: Now they say what a missing file makes them say, update nothing, and
#: leave the file as they found it. The tap is the scenario's last step.
def _q6_spec():
    from i18n import get_translator
    en = get_translator("en")
    return {
        "update_one unreadable file": [
            "<toast> Update web...",            # literal in the bot
            "<api> editMessageReplyMarkup  []",
            en("no_pending_updates")],
        # The toast waits for the decision since Q16f: nothing ran.
        "update_all bare unreadable file": [
            "<unbutton>", "<toast> " + en("updates_not_started_cb"),
            en("no_pending_updates")],
    }


def q6_checks():
    results = []
    unreadable = "unreadable: " + repr(m.Q6_FILES[_CUT])
    for name, want in _q6_spec().items():
        for setup in m.SETUPS:
            rec, esc = run_scenario(setup, _STEPS[name])
            tap = rec["steps"][-1]
            results.append((
                f"Q6 [{setup}] {name}: the tap says nothing is pending, "
                f"raises nothing in its thread, updates nothing",
                tap["out"] == want and tap["events"] == []
                and tap["raised"] is None and not esc,
                f"got {tap['out']!r}, events {tap['events']!r}, "
                f"escapes {esc!r}"))
            results.append((
                f"Q6 [{setup}] {name}: the file is left as it was, the "
                f"lock is free",
                rec["state"]["pending"] == unreadable
                and not rec["state"]["locked"],
                f"state {rec['state']!r}"))
    return results


#: Q16, written by hand before the change. With the lock held, "Update
#: all" (the button, bare or with its snapshot), a typed /update and
#: /updateall put their containers on the engine's queue instead of
#: answering "already in progress"; the drainer runs them once the lock
#: comes back through the door. A typed /update asks nobody while it is
#: busy: no lookup on a host, no `check_all` (#26: a check during an
#: update sees the containers in flight as outdated), so only what the
#: pending list already holds is queued, and a name it does not hold
#: gets today's "busy, try again" (my decision of 18.11.2026). A major
#: confirmation is still refused, in words that say so (same decision).
_Q16_HEAD = ("🕒 Another update is running right now. These wait in the "
             "queue and run when their turn comes:")


def _q16_head_behind(name):
    return (f"🕒 `{name}` is being updated right now. These wait in the "
            "queue and run when their turn comes:")


def _q16_line(name, pos):
    return f"• `{name}` — position {pos}"


def _q16_one(name, pos):
    return f"🕒 `{name}` queued — position {pos}. It runs when its turn comes."


_Q16_BUSY = "⚠️ Update already in progress..."
_Q16_MAJOR = ("⚠️ Another update is running, so the major update of `web` "
              "did not start. It was not queued either and still waits for "
              "your confirmation — confirm it again once that update is "
              "done.  [✅ Confirm→confirm_major:web | ❌ Skip→reject_major:web]")
#: The confirm callback took the prompt's buttons away before it knew the
#: lock was held, and no command offers them again: the refusal carries
#: Confirm/Skip itself, for the same key (Q16 review).
_Q16_MAJOR_NAS = _Q16_MAJOR.replace("`web`", "`web` @nas").replace(
    "_major:web", "_major:nas/web")
#: A busy glob queues only what the pending list holds; the rest it matches
#: was not checked, and the answer says so (Q16 review).
_Q16_GLOB_NOTE = ("Only containers already known to have an update were "
                  "queued. Other matches for `web*` were not checked — send "
                  "`/update web*` again once the update is done to check "
                  "them too.")


#: The multi notification's keyboard, as `_kb_str` writes it (UX3: two
#: to a row, no size).
_Q16_MULTI_KB = ("[🔄 web→update_one:web | 🔄 web @nas→"
                 "update_one:nas/web] [🚀 Update all→update_all:1 | ✋ "
                 "Manual→update_skip:1]")


def _q16_spec():
    from update_engine import UpdateEngine
    mx = UpdateEngine.UPDATE_QUEUE_MAX
    # Each first on its own host's queue (P1): every host works its own
    # entries off.
    both = "\n".join([_Q16_HEAD, _q16_line("web", 1),
                      _q16_line("web @nas", 1)])
    full = (f"⚠️ The update queue is full ({mx}) — none of these 2 was "
            "queued; anything already waiting keeps its place. Try again "
            "once it has worked through.")
    one = _q16_one("web", 1)
    # (scenario, setups) → (index of the busy step, its last line,
    # the queue after the row)
    return {
        ("update_all lock held", ("multi",)): (2, both, ["web", "nas/web"]),
        ("update_all lock held", ("none", "one")): (2, one, ["web"]),
        ("update_all bare lock held", ("multi",)):
            (1, both, ["web", "nas/web"]),
        ("update_all bare lock held", ("none", "one")): (1, one, ["web"]),
        ("update_all lock held, web being updated", ("multi",)):
            (3, "\n".join([_q16_head_behind("web"),
                           "• `web` — that one is being updated right now",
                           _q16_line("web @nas", 1)]), ["nas/web"]),
        ("update_all lock held, web being updated", ("none", "one")):
            (3, "🕒 `web` is being updated right now — that is the same "
                "one, not a second job.", []),
        ("/update web lock held", m.SETUPS): (1, one, ["web"]),
        ("/update db lock held", m.SETUPS): (1, _Q16_BUSY, []),
        ("/update web @all lock held", ("multi",)):
            (1, both, ["web", "nas/web"]),
        ("/update web @all lock held", ("none", "one")): (1, _Q16_BUSY, []),
        ("/updateall lock held", m.SETUPS): (1, one, ["web"]),
        ("/updateall @nas lock held", ("multi",)):
            (1, _q16_one("web @nas", 1), ["nas/web"]),
        ("confirm_major lock held", m.SETUPS): (2, _Q16_MAJOR, []),
        ("confirm_major:nas/web lock held", ("multi",)):
            (2, _Q16_MAJOR_NAS, []),
        ("/update web* lock held, then released", m.SETUPS):
            (1, one + "\n" + _Q16_GLOB_NOTE, []),
        # Not in the table: a key already waiting inside a batch, and a
        # busy "Update all" with nothing pending at all.
        ("already queued", ("multi",)):
            (3, "\n".join([_Q16_HEAD,
                           "• `web` — already waiting for 0s",
                           _q16_line("web @nas", 1)]), ["web", "nas/web"]),
        ("nothing pending", m.SETUPS):
            (2, "⚠️ No pending updates found.", []),
        # Not in the table: 49 queued keys would fill a screen of it.
        # The tap took the notification's buttons away; "try again" comes
        # with them (Q16f).
        ("queue full", ("multi",)): (3, full + "  " + _Q16_MULTI_KB,
                                     [f"q{i}" for i in range(mx - 1)]),
        ("queue full", ("none", "one")):
            (3, _q16_one("web", mx), [f"q{i}" for i in range(mx - 1)]
             + ["web"]),
        # A busy glob whose match was not queued says why and nothing
        # more: "were queued" under "queue full" or "that is the same
        # one" reads as if part of it had gone through (Q16 review 2).
        ("glob, queue full", m.SETUPS):
            (2, f"⚠️ Queue is full ({mx}). Wait for it to work through, "
                "then tap again.", [f"q{i}" for i in range(mx)]),
        ("glob, web being updated", m.SETUPS):
            (2, "🕒 `web` is being updated right now — that is the same "
                "one, not a second job.", []),
        # Something waits — queued now or earlier: then the note is true
        # and stays.
        ("glob, web already queued", m.SETUPS):
            (2, "🕒 `web` has been in the queue for 0s — it runs when its "
                "turn comes.\n" + _Q16_GLOB_NOTE, ["web"]),
        ("glob @all, web being updated", ("multi",)):
            (2, "\n".join([_q16_head_behind("web"),
                           "• `web` — that one is being updated right now",
                           _q16_line("web @nas", 1),
                           _Q16_GLOB_NOTE.replace("web*", "web* @all")]),
             ["nas/web"]),
    }


def _q16_steps(name):
    if name == "already queued":
        return [("notify", None), ("lock",), ("tap", "update_one:web"),
                ("tap", "update_all:<tok>"), ("unlock",)]
    if name == "nothing pending":
        return [("drop_pending",), ("lock",), ("tap", "update_all"),
                ("unlock",)]
    if name == "glob, queue full":
        from update_engine import UpdateEngine
        return [("lock",), ("fill", UpdateEngine.UPDATE_QUEUE_MAX),
                ("type", "/update web*"), ("unlock",)]
    if name == "glob, web being updated":
        return [("lock",), ("mark_updating", "web"),
                ("type", "/update web*"), ("unlock",)]
    if name == "glob, web already queued":
        return [("lock",), ("type", "/update web"),
                ("type", "/update web*"), ("unlock",)]
    if name == "glob @all, web being updated":
        return [("lock",), ("mark_updating", "web"),
                ("type", "/update web* @all"), ("unlock",)]
    if name == "queue full":
        from update_engine import UpdateEngine
        return [("notify", None), ("lock",),
                ("fill", UpdateEngine.UPDATE_QUEUE_MAX - 1),
                ("tap", "update_all:<tok>"), ("unlock",)]
    return _STEPS[name]


#: Released through the door: the drainer ran what was queued. A typed
#: /update without `@host` stays on the local host, so nas's `web` is
#: still pending afterwards (`_Q16_LEFT`).
_Q16_LEFT = {("/update web* lock held, then released", "multi"): ["web@nas"]}
_Q16_RELEASED = {
    "update_all lock held, then released":
        {"multi": ["update_container@local:web", "update_container@nas:web"],
         "single": ["update_container@local:web"]},
    "/update web* lock held, then released":
        {"multi": ["update_container@local:web"],
         "single": ["update_container@local:web"]},
    "/updateall @all lock held, then released":
        {"multi": ["update_container@local:web", "update_container@nas:web"]},
}


def q16_checks():
    results = []
    for (name, setups), (idx, want, queue) in _q16_spec().items():
        for setup in setups:
            rec, esc = run_scenario(setup, _q16_steps(name))
            st = rec["steps"][idx]
            last = st["out"][-1] if st["out"] else None
            results.append((
                f"Q16 [{setup}] {name}: the answer",
                last == want and st["raised"] is None and not esc,
                f"got {st['out']!r}, raised {st['raised']!r}, "
                f"escapes {esc!r}"))
            results.append((
                f"Q16 [{setup}] {name}: nothing asked of a host, nothing "
                f"checked or updated while busy",
                st["hosts"] == {} and st["events"] == [],
                f"hosts {st['hosts']!r}, events {st['events']!r}"))
            results.append((
                f"Q16 [{setup}] {name}: the queue afterwards",
                rec["state"]["queue"] == queue,
                f"queue {rec['state']['queue']!r}"))
            if name == "confirm_major lock held":
                results.append((
                    f"Q16 [{setup}] {name}: the major still waits",
                    rec["state"]["majors"] == {"local": ["web"]},
                    f"majors {rec['state']['majors']!r}"))
    # The Confirm under the refusal works once the lock is free: it runs
    # the major update of that container on its host and clears it.
    for setup in m.SETUPS:
        name = "confirm_major lock held, confirmed again from its answer"
        rec, esc = run_scenario(setup, _STEPS[name])
        again = rec["steps"][-1]
        ran = [e for e in again["events"] if e.startswith("update_container@")]
        results.append((
            f"Q16 [{setup}] {name}: the second Confirm updates web and "
            f"clears the major",
            ran == ["update_container@local:web"]
            and rec["state"]["majors"] == {} and again["raised"] is None
            and not esc and not rec["state"]["locked"],
            f"ran {ran!r}, events {again['events']!r}, "
            f"state {rec['state']!r}, escapes {esc!r}"))
    for name, per in _Q16_RELEASED.items():
        for setup in m.SETUPS:
            want = per.get("multi" if setup == "multi" else "single")
            if want is None:
                continue
            rec, esc = run_scenario(setup, _STEPS[name])
            busy, rel = rec["steps"][-2], rec["steps"][-1]
            results.append((
                f"Q16 [{setup}] {name}: nothing ran while it was held",
                busy["events"] == [] and busy["hosts"] == {},
                f"events {busy['events']!r}, hosts {busy['hosts']!r}"))
            ran = [e for e in rel["events"]
                   if e.startswith("update_container@")]
            results.append((
                f"Q16 [{setup}] {name}: the release ran each of them once",
                ran == want and not esc and rel["raised"] is None,
                f"ran {ran!r}, events {rel['events']!r}, escapes {esc!r}"))
            left = _Q16_LEFT.get((name, setup), [])
            results.append((
                f"Q16 [{setup}] {name}: nothing left queued or locked, "
                f"pending only {left}",
                rec["state"]["queue"] == []
                and (rec["state"]["pending"] or []) == left
                and not rec["state"]["locked"],
                f"state {rec['state']!r}"))
    return results


#: B3 and B6, written by hand before the change. "I'll do it myself"
#: removes exactly the entries of the message it sits under (the token in
#: the button is that message's snapshot); the button under /status asks
#: like a typed /stop, refusals first, and only the answer stops.
def b3_checks():
    results = []
    want = {  # row → the pending file afterwards, on a multi host
        "update_skip token, whole queue": None,
        "update_skip token, nas message": ["web@local"],
        "update_skip token, local message": ["web@nas"],
        "update_skip token, newer entry stays": ["web@nas", "db@local"],
        "update_skip token, unknown": ["web@local", "web@nas"],
        "update_skip token, from before a restart": ["web@local", "web@nas"],
    }
    for name, pend in want.items():
        rec, esc = run_scenario("multi", _STEPS[name])
        results.append((
            f"B3 [multi] {name}: pending afterwards {pend!r}",
            rec["state"]["pending"] == pend and not esc
            and rec["steps"][-1]["raised"] is None,
            f"state {rec['state']['pending']!r}"))
    rec, esc = run_scenario("multi", _STEPS["update_skip token, nas message"])
    notice = rec["steps"][0]["out"][0]
    results.append((
        "B3 [multi] the button carries the message's token",
        "Manual→update_skip:1]" in notice, notice[-60:]))
    rec, esc = run_scenario("multi", _STEPS["update_skip token, unreadable file"])
    results.append((
        "B3 [multi] an unreadable pending file is left as it was",
        rec["state"]["pending"] == "unreadable: " + repr(m.Q6_FILES[_CUT]),
        f"state {rec['state']['pending']!r}"))
    rec, esc = run_scenario("multi", _STEPS["update_skip bare, nas message"])
    results.append((
        "B3 [multi] the bare button from an older message reads as before "
        "(local entries go)",
        rec["state"]["pending"] == ["web@nas"], f"{rec['state']['pending']!r}"))
    return results


def _stopped(hosts):
    """Did a stop go to the daemon? Any `stop` verb in what the host was
    asked, whatever flag spelling it carried (`stop -t` as recorded now,
    `stop --time` as beta.1 sent it): matching one spelling would stay
    green on a tree that sends the other (beta.1 audit, M18)."""
    return re.search(r"(?<![\w-])stop(?![\w-])", str(hosts)) is not None


def b6_checks():
    results = []
    for setup in m.SETUPS:
        rec, esc = run_scenario(setup, _STEPS["lifecycle:stop:web"])
        st = rec["steps"][0]
        results.append((
            f"B6 [{setup}] the Stop button asks and stops nothing",
            rec["state"]["stops"] == 1
            and not _stopped(st["hosts"]),
            f"hosts {st['hosts']!r}, stops {rec['state']['stops']}"))
        results.append((
            f"B6 [{setup}] the question has the typed /stop's buttons",
            "stop_go:<tok>" in " ".join(st["out"])
            and "stop_cancel" in " ".join(st["out"]), f"{st['out']!r}"))
        for name in ("lifecycle:stop:web protected",
                     "lifecycle:stop:nosuch"):
            rec, esc = run_scenario(setup, _STEPS[name])
            results.append((
                f"B6 [{setup}] {name}: refused before any question",
                rec["state"]["stops"] == 0
                and "stop_go" not in " ".join(rec["steps"][-1]["out"]),
                f"{rec['steps'][-1]['out']!r}"))
        rec, esc = run_scenario(setup, _STEPS["lifecycle:stop:web confirmed"])
        results.append((
            f"B6 [{setup}] the answer stops it, once",
            _stopped(rec["steps"][1]["hosts"].get("local"))
            and not _stopped(rec["steps"][0]["hosts"]),
            f"{rec['steps'][1]['hosts']!r}"))
        rec, esc = run_scenario(setup, _STEPS["lifecycle:stop:web confirmed"])
        # Only [multi] can go red here: the "Local host only" hint is said
        # only where several hosts are managed, so on [none] and [one]
        # this holds whatever the code does (ratchet mutation, M19).
        results.append((
            f"B6 [{setup}] the button's answer carries no typed-command hint",
            "Local host only" not in " ".join(rec["steps"][1]["out"])
            and "stopped" in " ".join(rec["steps"][1]["out"]),
            f"{rec['steps'][1]['out']!r}"))
        rec, esc = run_scenario(setup, _STEPS["lifecycle:stop:web cancelled"])
        results.append((
            f"B6 [{setup}] Cancel stops nothing",
            not any(_stopped(s["hosts"]) for s in rec["steps"]),
            f"{[s['hosts'] for s in rec['steps']]!r}"))
        rec, esc = run_scenario(setup, _STEPS["lifecycle:stop:web foreign"])
        results.append((
            f"B6 [{setup}] somebody else's answer stops nothing; the asker's does",
            not _stopped(rec["steps"][1]["hosts"])
            and _stopped(rec["steps"][2]["hosts"].get("local")),
            f"{[s['hosts'] for s in rec['steps']]!r}"))
        rec, esc = run_scenario(setup, _STEPS["lifecycle:restart:web"])
        results.append((
            f"B6 [{setup}] restart still goes at once",
            "restart -t" in str(rec["steps"][0]["hosts"].get("local")),
            f"{rec['steps'][0]['hosts']!r}"))
    return results


def per_host_checks():
    """An update on one host and a stop, start or restart on another,
    written by hand before the change: what is asked of the daemons and
    whether the busy sentence is said. `hold` takes one host, `lock`
    every host."""
    results = []
    busy = {v: m._en("lifecycle_busy", action=v) for v in ("stop", "restart")}

    def add(setup, name, what, ok, detail):
        results.append((f"per host [{setup}] {name[len('per host: '):]}: "
                        f"{what}", ok, detail))

    def said(step, verb):
        return any(busy[verb] in ln for ln in step["out"])

    def drive(setup, name):
        rec, esc = run_scenario(setup, _STEPS[name])
        acts = [st for st in rec["steps"]
                if st["do"].split()[0] in ("type", "tap")]
        clean = (not esc and not rec["state"]["locked"]
                 and all(st["raised"] is None for st in rec["steps"]))
        return rec, acts, clean

    # (row, host the stop must reach or None, setups)
    for name, on, setups in (
            ("per host: nas held, /stop web confirmed", "local", m.SETUPS),
            ("per host: /stop web, nas held before the press", "local",
             m.SETUPS),
            ("per host: nas held, lifecycle:stop:web confirmed", "local",
             m.SETUPS),
            ("per host: local held, /stop web @nas confirmed", "nas",
             ("multi",))):
        for setup in setups:
            rec, acts, clean = drive(setup, name)
            add(setup, name, f"asked, and the press stops web on {on}",
                clean and len(acts) == 2
                and "stop_go:<tok>" in " ".join(acts[0]["out"])
                and not _stopped(acts[0]["hosts"])
                and _stopped(acts[1]["hosts"].get(on))
                and not any(_stopped(v) for h, v in acts[1]["hosts"].items()
                            if h != on)
                and not any(said(st, "stop") for st in acts),
                f"{[(st['do'], st['out'], st['hosts']) for st in acts]!r}, "
                f"state {rec['state']!r}")
    for name, setups in (
            ("per host: nas held, /stop web @nas", ("multi",)),
            ("per host: local held, /stop web", m.SETUPS),
            ("per host: local held, lifecycle:stop:web", m.SETUPS)):
        for setup in setups:
            rec, acts, clean = drive(setup, name)
            add(setup, name, "refused before any question",
                clean and len(acts) == 1 and said(acts[0], "stop")
                and "stop_go" not in " ".join(acts[0]["out"])
                and not _stopped(acts[0]["hosts"])
                and rec["state"]["stops"] == 0,
                f"{acts[0]['out']!r}, hosts {acts[0]['hosts']!r}, "
                f"state {rec['state']!r}")
    for name, setups in (
            ("per host: /stop web @nas, nas held before the press",
             ("multi",)),
            ("per host: /stop web, lock held before the press", m.SETUPS)):
        for setup in setups:
            rec, acts, clean = drive(setup, name)
            add(setup, name, "asked while free, the press is refused",
                clean and len(acts) == 2
                and "stop_go:<tok>" in " ".join(acts[0]["out"])
                and said(acts[1], "stop")
                and not any(_stopped(st["hosts"]) for st in acts),
                f"{[(st['do'], st['out'], st['hosts']) for st in acts]!r}")
    for name, goes in (
            ("per host: nas held, lifecycle:restart:web", True),
            ("per host: local held, lifecycle:restart:web", False),
            ("per host: lock held, lifecycle:restart:web", False)):
        for setup in m.SETUPS:
            rec, acts, clean = drive(setup, name)
            restarted = "restart -t" in str(acts[0]["hosts"].get("local"))
            add(setup, name,
                "restarts web on local" if goes else "refused",
                clean and restarted == goes
                and said(acts[0], "restart") != goes,
                f"{acts[0]['out']!r}, hosts {acts[0]['hosts']!r}")
    return results


#: The data directory with no room left, written by hand before the
#: change. The update a press started ran; afterwards its entry could
#: not be taken out of pending_updates.json, or a confirmed major out
#: of major_confirmations.json. What each door has to do then: say the
#: update's own result as it was, say the list once, give the claim
#: back, raise nothing in its thread, and never run a container twice.
#: Each row is also driven with the `full` steps left out (the disk has
#: room): then no such sentence is said and the entry goes.
_DISK = "No space left on device"


def _disk_said(out):
    """How often a step said either sentence about the list."""
    from i18n import get_translator
    en = get_translator("en")
    ran = en("pending_write_failed", path="{DATA}", error=_DISK)
    idle = en("pending_list_unwritten", path="{DATA}", error=_DISK)
    return out.count(ran), out.count(idle)


def _disk_run(setup, name, full=True):
    steps = [s for s in _STEPS[name]
             if full or s[0] not in ("full", "free")]
    rec, esc = run_scenario(setup, steps)
    errors = [e for st in rec["steps"] for e in st["events"]
              if "in thread" in e or "did not finish" in e]
    raised = [st["raised"] for st in rec["steps"] if st["raised"]]
    return rec, esc or errors or raised


def disk_checks():
    results = []
    ok_line = ("✅ [web](https://github.com/example/web/releases/latest): "
               "updated (stand-in)")

    def add(label, ok, detail):
        results.append((f"full disk {label}", bool(ok), detail))

    for setup in m.SETUPS:
        # ── the doors that update: result, then the list, once ──────
        closing = {"full disk: update_one:web": ok_line,
                   "full disk: /update web": "1 updated",
                   "full disk: update_all:<tok>": "1 updated",
                   "full disk: two queued taps drained": "2 updated"}
        for name, last in closing.items():
            rec, bad = _disk_run(setup, name)
            out = rec["steps"][-1]["out"]
            ran, idle = _disk_said(out)
            said = [i for i, o in enumerate(out) if o.endswith(last)]
            add(f"[{setup}] {name}: the result is said as it was, nothing "
                f"raises, no container is said as failed",
                said and not bad and not any("❌" in o for o in out),
                f"out {out!r}, trouble {bad!r}")
            add(f"[{setup}] {name}: the list is said once, as 'the "
                f"updates ran'", (ran, idle) == (1, 0),
                f"said {ran} + {idle} times: {out!r}")
            add(f"[{setup}] {name}: the claim is back, nothing is queued, "
                f"the entry is still listed",
                not rec["state"]["locked"] and rec["state"]["queue"] == []
                and "web@local" in (rec["state"]["pending"] or []),
                f"state {rec['state']!r}")
            # …and with room on the disk none of it is said, and the
            # entry goes.
            rec, bad = _disk_run(setup, name, full=False)
            out = rec["steps"][-1]["out"]
            add(f"[{setup}] {name}, with room: no word about the list, "
                f"the entry is gone",
                _disk_said(out) == (0, 0) and not bad
                and "web@local" not in (rec["state"]["pending"] or []),
                f"out {out!r}, state {rec['state']!r}")
        # One entry of the drain fails, the other updates: "the updates
        # ran" is said once whichever comes first, the weaker sentence at
        # most once (measured on b5ace3e: failing first swallowed it).
        for name, first in (
                ("full disk: two queued taps drained, the first one fails",
                 True),
                ("full disk: two queued taps drained, the second one "
                 "fails", False)):
            rec, bad = _disk_run(setup, name)
            out = rec["steps"][-1]["out"]
            ran, idle = _disk_said(out)
            add(f"[{setup}] {name}: the drain says 'the updates ran' "
                f"once, and its weaker sentence "
                + ("once" if first else "not at all"),
                not bad and ran == 1 and idle == (1 if first else 0),
                f"said {ran} + {idle} times: {out!r}, trouble {bad!r}")
        # The single tap, as a tap: its list sentence comes after its
        # result, and "all done" is not said over a list that still
        # holds the entry.
        rec, bad = _disk_run(setup, "full disk: update_one:web")
        out = rec["steps"][-1]["out"]
        add(f"[{setup}] update_one: the list comes after the result, and "
            f"nothing calls the list done",
            ok_line in out and out.index(ok_line) == len(out) - 2
            and "✅ All updates completed." not in out, f"out {out!r}")
        # ── "I'll do it manually": nothing ran, so not "the updates
        # ran" ──
        for name, hits in (("full disk: update_skip token", True),
                           ("full disk: update_skip bare",
                            setup == "multi")):
            rec, bad = _disk_run(setup, name)
            out = rec["steps"][-1]["out"]
            add(f"[{setup}] {name}: answered, nothing raises into the "
                f"listener, the list is said "
                + ("once, without 'the updates ran'" if hits
                   else "not at all (the file is deleted, nothing is "
                        "written)"),
                not bad and _disk_said(out) == (0, 1 if hits else 0)
                and "👍 Updates will not be performed automatically."
                in out, f"out {out!r}, trouble {bad!r}")
            if hits:
                add(f"[{setup}] {name}: the entries are still listed",
                    "web@local" in (rec["state"]["pending"] or []),
                    f"state {rec['state']!r}")
                rec, bad = _disk_run(setup, name, full=False)
                add(f"[{setup}] {name}, with room: no word about the "
                    f"list, the entries are gone",
                    _disk_said(rec["steps"][-1]["out"]) == (0, 0)
                    and "web@local" not in (rec["state"]["pending"] or []),
                    f"out {rec['steps'][-1]['out']!r}, "
                    f"state {rec['state']!r}")
        # ── the confirmed major ─────────────────────────────────────
        name = "full disk: confirm_major:web, confirmed again"
        rec, bad = _disk_run(setup, name)
        taps = [st for st in rec["steps"] if st["do"].startswith("tap")]
        ran = [[e for e in st["events"] if e.startswith("update_container")]
               for st in taps]
        add(f"[{setup}] {name}: the update runs once, on the first tap, "
            f"and not again on the three after it",
            ran == [["update_container@local:web"], [], [], []] and not bad,
            f"ran {ran!r}, trouble {bad!r}")
        # The list in the words that promise nothing: no check takes a
        # request out of this file, so not "until the next check".
        add(f"[{setup}] {name}: the first tap says its result, then once "
            f"that the list stays as it was",
            ok_line in taps[0]["out"]
            and _disk_said(taps[0]["out"]) == (0, 1)
            and taps[0]["out"].index(ok_line) < len(taps[0]["out"]) - 1,
            f"out {taps[0]['out']!r}")
        add(f"[{setup}] {name}: each later tap answers that nothing is "
            f"deferred",
            all(st["out"][-1:] == ["⚠️ No pending major update for `web`."]
                for st in taps[1:]),
            f"out {[st['out'] for st in taps[1:]]!r}")
        add(f"[{setup}] {name}: the entry is gone once the file can be "
            f"written, the claim is back",
            rec["state"]["majors"] == {} and not rec["state"]["locked"],
            f"state {rec['state']!r}")
        # With room it is today's answer: one update, then "nothing
        # deferred" three times, and no word about the list.
        rec, bad = _disk_run(setup, name, full=False)
        taps = [st for st in rec["steps"] if st["do"].startswith("tap")]
        ran = [[e for e in st["events"] if e.startswith("update_container")]
               for st in taps]
        add(f"[{setup}] {name}, with room: one update, no word about "
            f"the list",
            ran == [["update_container@local:web"], [], [], []] and not bad
            and all(_disk_said(st["out"]) == (0, 0) for st in taps),
            f"ran {ran!r}, out {[st['out'] for st in taps]!r}")
        # ── a request that is asked for again ───────────────────────
        for name, again in (
                ("full disk: major confirmed, stored again, confirmed",
                 "stored again"),
                ("full disk: major confirmed, skipped, stored again, "
                 "confirmed", "skipped and stored again")):
            rec, bad = _disk_run(setup, name)
            taps = [st for st in rec["steps"]
                    if st["do"] == "tap confirm_major:web"]
            ran = [[e for e in st["events"]
                    if e.startswith("update_container")] for st in taps]
            add(f"[{setup}] {name}: the first confirmation updates; the "
                f"request {again} is a new one: its confirmation updates "
                f"too, and is not answered 'no pending major update'",
                not bad and ran == [["update_container@local:web"]] * 2
                and "⚠️ No pending major update for `web`."
                not in taps[1]["out"],
                f"ran {ran!r}, out {[st['out'] for st in taps]!r}")
        # ── the rejected major ──────────────────────────────────────
        name = "full disk: reject_major:web"
        rec, bad = _disk_run(setup, name)
        out = rec["steps"][-1]["out"]
        add(f"[{setup}] {name}: not said as skipped while it is still "
            f"deferred, the toast neither, and the prompt keeps its "
            f"buttons",
            not bad and _disk_said(out) == (0, 1)
            and not any("kipped" in o for o in out)
            and "<unbutton>" not in out
            and rec["state"]["majors"] == {"local": ["web"]},
            f"out {out!r}, state {rec['state']!r}")
        rec, bad = _disk_run(setup, name, full=False)
        out = rec["steps"][-1]["out"]
        add(f"[{setup}] {name}, with room: skipped, and gone",
            not bad and _disk_said(out) == (0, 0)
            and out[-1:] == ["⏭ Major update for `web` skipped."]
            and rec["state"]["majors"] == {},
            f"out {out!r}, state {rec['state']!r}")
    return results


def d5_checks():
    """Telegram's single updates wait out the cooldown after the last
    recreate on the host: the tap, and the typed `/update <name>`."""
    results = []
    for setup in ("multi", "single"):
        for name in ("tap update_one after a cooldown container",
                     "typed /update after a cooldown container"):
            rec, esc = run_scenario(setup, _STEPS[name])
            ev = rec["steps"][-1]["events"]
            results.append((
                f"D5 [{setup}] {name}: waits 60 s, then updates",
                not esc and "wait 60s" in ev
                and ev.index("wait 60s") < ev.index(
                    "update_container@local:web"), f"events {ev!r}"))
    return results


def d8_checks():
    """The rollback note of a head whose dependents could not be
    restarted is a failure line: its own notifying message while the
    batch goes on, under the closing message on the last step, and one
    failure more in the closing count (the head's own and the note)."""
    results = []
    note = "🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 FAILED"
    for setup in ("multi", "single"):
        rec, esc = run_scenario(setup, _STEPS[
            "update_all: head rolled back, a dependent not restarted, "
            "more follow"])
        out = rec["steps"][-1]["out"]
        own = [o for o in out if o.startswith(note) and "<edit>" not in o]
        results.append((
            f"D8 [{setup}] a rollback note with a failed dependent is said "
            "in a message of its own while the batch goes on",
            not esc and len(own) == 1, f"out {out!r}"))
        results.append((
            f"D8 [{setup}] …and the closing count has the note as a "
            "failure of its own",
            not esc and out[-1].endswith("2 failed · 1 skipped"),
            f"closing {out[-1:]!r}"))
        rec, esc = run_scenario(setup, _STEPS[
            "update_all: head rolled back, a dependent not restarted, "
            "last step"])
        out = rec["steps"][-1]["out"]
        own = [o for o in out if o.startswith(note) and "<edit>" not in o]
        results.append((
            f"D8 [{setup}] on the last step the note is not a message of "
            "its own: the closing message carries it",
            not esc and own == []
            and out[-1].startswith("*Update Result")
            and " 2 failed" in out[-1].split("\n")[0]
            and note in out[-1],
            f"out {out!r}"))
    return results


def check():
    failed = 0
    for label, ok in trap_checks():
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
        failed += not ok
    for label, ok, detail in q6_checks() + q16_checks() + b3_checks() \
            + b6_checks() + disk_checks() + per_host_checks() \
            + d8_checks() + d5_checks():
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
        if not ok:
            print(f"      → {detail}")
        failed += not ok
    for setup, name in all_rows():
        rec, esc = run_scenario(setup, _STEPS[name])
        want = _expected_for(setup, name)
        label = f"[{setup}] {name}"
        if (setup, name) in KNOWN_DEFECTS:
            label += f"  (known defect, {KNOWN_DEFECTS[(setup, name)]})"
        elif (setup, name) in PINNED_FOR:
            label += f"  (pinned for {PINNED_FOR[(setup, name)]})"
        ok = want is not None and rec == want and not esc
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
        if ok:
            continue
        failed += 1
        if want is None:
            print("      → no expectation for this row")
        if esc:
            print(f"      → escaped the stand-ins: {esc}")
        if want is None or rec == want:
            continue
        if rec["state"] != want["state"]:
            print(f"      → state: expected {want['state']!r}")
            print(f"      →   got      {rec['state']!r}")
        for i in range(max(len(rec["steps"]), len(want["steps"]))):
            got = rec["steps"][i] if i < len(rec["steps"]) else None
            exp = want["steps"][i] if i < len(want["steps"]) else None
            if got == exp:
                continue
            print(f"      → step {i + 1} ({(exp or got)['do']}):")
            for k in ("out", "hosts", "events", "raised"):
                if (got or {}).get(k) != (exp or {}).get(k):
                    print(f"      →   {k}: expected {(exp or {}).get(k)!r}")
                    print(f"      →   {k}: got      {(got or {}).get(k)!r}")
    rows = set(all_rows())
    for key in sorted(k for k in EXPECTED
                      if not ((k[0] == "single" and ("none", k[1]) in rows)
                              or k in rows)):
        print(f"  FAIL  expectation without a row: {key!r}")
        failed += 1
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


def snapshot():
    """Print the EXPECTED table for the code under --app."""
    recs, bad = {}, []
    for setup, name in all_rows():
        rec, esc = run_scenario(setup, _STEPS[name])
        if esc:
            bad.append((setup, name, esc))
        recs[(setup, name)] = rec
    for setup, name, esc in bad:
        print(f"# ESCAPED in {setup} {name!r}: {esc}")
    print("EXPECTED = {")
    seen = set()
    for name, _ in SCENARIOS:
        fam = _family(name)
        if fam not in seen:
            seen.add(fam)
            print(f"    # ── {fam} " + "─" * max(4, 60 - len(fam)))
            import textwrap
            for line in textwrap.wrap(BRANCH_NOTES.get(fam, ""), 70):
                print(f"    # {line}")
        keys = [("multi", name)]
        if recs[("none", name)] == recs[("one", name)]:
            keys.append(("single", name))
        else:
            keys += [("none", name), ("one", name)]
        for k in keys:
            src = recs[("none", name)] if k[0] == "single" else recs[k]
            body = pprint.pformat(src, width=88, sort_dicts=False)
            body = "\n".join("    " + ln if i else ln
                             for i, ln in enumerate(body.splitlines()))
            print(f"    ({k[0]!r}, {name!r}): {body},")
    print("}")
    return 1 if bad else 0


def main():
    m._TMP_ROOT = tempfile.mkdtemp(prefix="tg-cb-matrix-")
    try:
        if "--snapshot" in sys.argv:
            return snapshot()
        return check()
    finally:
        shutil.rmtree(m._TMP_ROOT, ignore_errors=True)


# ── expected, generated by --snapshot from main (8a74ba7), reviewed ──
# ── the Q6 rows (an unreadable pending file, the `[]` a single ──────
# ── update leaves) from core-split after Q6, against q6_checks ──────
# ── the 26 update_all, queue-drain and lock-release rows from ───────
# ── core-split after UX1 (one status message, edited as it runs) ────
# ── the 32 rows with an "Updates Available" message, after UX2 ──────
# ── (count and host in the heading; only that line changed) ─────────
# ── the host column of the four not-pending update_one taps, after ──
# ── UX8 (the tap reads the labels to tell a pin from "not listed") ──
# ── the host column of 39 stop, lifecycle, update_all, queue-drain ──
# ── and restart_deps rows, after the question whose network ────────
# ── Docksentry runs in (one more inspect; a dependent's recreate ───
# ── asks who I am first; only `hosts` changed) ─────────────────────
# ── the 24 `per host` rows (one host held, a stop or restart on it ──
# ── or on another) after the lifecycle look became one per host; ───
# ── no older row changed, against per_host_checks ──────────────────
EXPECTED = {
    # ── unauthorised chat ───────────────────────────────────────────
    # `_handle_callback`: `_check_auth` refuses before the audit seam and
    # answers the toast only.
    ('multi', 'unauthorised chat'): {'steps': [{'do': 'tap update_all 7 999',
                'out': ['<api> getChat', '<toast> Not authorized.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'unauthorised chat'): {'steps': [{'do': 'tap update_all 7 999',
                'out': ['<api> getChat', '<toast> Not authorized.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── stop_cancel ─────────────────────────────────────────────────
    # `_cb_stop_cancel`: owner gate before the buttons come off, then drops
    # only its own token; the bare legacy form only takes its buttons off
    # and leaves the table to the live offers (the `stop_cancel bare`
    # rows: `stops` stays 1).
    ('multi', 'stop_cancel'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_cancel:<tok>',
                'out': ['<toast> Cancelled — nothing was changed.', '<unbutton>'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        'That confirmation has expired or was already used — run the '
                        'command again if you still want it.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'stop_cancel'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_cancel:<tok>',
                'out': ['<toast> Cancelled — nothing was changed.', '<unbutton>'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        'That confirmation has expired or was already used — run the '
                        'command again if you still want it.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'stop_cancel foreign'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_cancel:<tok> 8',
                'out': ['<toast> Only the person who ran the command can confirm it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Running stop…',
                        '🟥 `web` stopped.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'stop_cancel foreign'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_cancel:<tok> 8',
                'out': ['<toast> Only the person who ran the command can confirm it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>', '<toast> Running stop…', '🟥 `web` stopped.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'stop_cancel bare'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_cancel',
                'out': ['<toast> Cancelled — nothing was changed.', '<unbutton>'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 1,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'stop_cancel bare'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_cancel',
                'out': ['<toast> Cancelled — nothing was changed.', '<unbutton>'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 1,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'stop_cancel bare foreign'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_cancel 8',
                'out': ['<toast> Cancelled — nothing was changed.', '<unbutton>'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Running stop…',
                        '🟥 `web` stopped.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'stop_cancel bare foreign'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_cancel 8',
                'out': ['<toast> Cancelled — nothing was changed.', '<unbutton>'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>', '<toast> Running stop…', '🟥 `web` stopped.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── stop_go ─────────────────────────────────────────────────────
    # `_cb_stop_go`: the owner gate (fail closed), the TTL and the pop come
    # first, the buttons come off after; the press re-runs `lifecycle.act`
    # with the offer's own @token.
    ('multi', 'stop_go owner'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Running stop…',
                        '🟥 `web` stopped.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        'That confirmation has expired or was already used — run the '
                        'command again if you still want it.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'stop_go owner'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>', '<toast> Running stop…', '🟥 `web` stopped.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        'That confirmation has expired or was already used — run the '
                        'command again if you still want it.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'stop_go @nas'): {'steps': [{'do': 'type /stop web @nas',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'inspect --format --type t=5, ps -q --no-trunc t=10, '
                                   'inspect --format t=20',
                          'nas': 'ps -a --format, inspect --format t=5 ×2, inspect '
                                 '--format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>', '<toast> Running stop…', '🟥 `web` stopped. @nas'],
                'hosts': {'nas': 'ps -a --format, inspect --format t=5, inspect --format '
                                 't=10, inspect --format t=5, stop -t t=90, inspect '
                                 '--format t=5'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'stop_go @nas'): {'steps': [{'do': 'type /stop web @nas',
                'out': ['Container `web @nas` not found.'],
                'hosts': {'local': 'ps -a --format'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        'That confirmation has expired or was already used — run the '
                        'command again if you still want it.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'stop_go foreign'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok> 8',
                'out': ['<toast> Only the person who ran the command can confirm it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Running stop…',
                        '🟥 `web` stopped.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'stop_go foreign'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok> 8',
                'out': ['<toast> Only the person who ran the command can confirm it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>', '<toast> Running stop…', '🟥 `web` stopped.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'stop_go expired'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'age', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        'That confirmation has expired or was already used — run the '
                        'command again if you still want it.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'stop_go expired'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'age', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        'That confirmation has expired or was already used — run the '
                        'command again if you still want it.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'stop_go unknown token'): {'steps': [{'do': 'tap stop_go:0123456789ab',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        'That confirmation has expired or was already used — run the '
                        'command again if you still want it.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'stop_go unknown token'): {'steps': [{'do': 'tap stop_go:0123456789ab',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        'That confirmation has expired or was already used — run the '
                        'command again if you still want it.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── restore_cancel ──────────────────────────────────────────────
    # `_cb_restore_cancel` drops only its own token; the bare legacy form
    # drops nothing, so the offer still restores.
    ('multi', 'restore_cancel:<tok>'): {'steps': [{'do': 'upload 7',
                'out': ['📥 *A backup arrived*\n'
                        '\n'
                        '`backup.json`\n'
                        'From: *matrix* · 2026-11-19T10:00 · vx\n'
                        'Contains: pinned\n'
                        '\n'
                        'Restoring overwrites the settings, groups, pins, notes, links and '
                        'update windows on *this* instance. Nothing has been changed yet.  '
                        '[♻️ Restore→restore_go:<tok> | ✋ Cancel→restore_cancel:<tok>]'],
                'hosts': {},
                'events': ["download_file('F1')"],
                'raised': None},
               {'do': 'tap restore_cancel:<tok>',
                'out': ['<toast> Left alone.', '<unbutton>'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        '⚠️ That offer is gone — send the file again.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'restore_cancel:<tok>'): {'steps': [{'do': 'upload 7',
                'out': ['📥 *A backup arrived*\n'
                        '\n'
                        '`backup.json`\n'
                        'From: *matrix* · 2026-11-19T10:00 · vx\n'
                        'Contains: pinned\n'
                        '\n'
                        'Restoring overwrites the settings, groups, pins, notes, links and '
                        'update windows on *this* instance. Nothing has been changed yet.  '
                        '[♻️ Restore→restore_go:<tok> | ✋ Cancel→restore_cancel:<tok>]'],
                'hosts': {},
                'events': ["download_file('F1')"],
                'raised': None},
               {'do': 'tap restore_cancel:<tok>',
                'out': ['<toast> Left alone.', '<unbutton>'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        '⚠️ That offer is gone — send the file again.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'restore_cancel bare'): {'steps': [{'do': 'upload 7',
                'out': ['📥 *A backup arrived*\n'
                        '\n'
                        '`backup.json`\n'
                        'From: *matrix* · 2026-11-19T10:00 · vx\n'
                        'Contains: pinned\n'
                        '\n'
                        'Restoring overwrites the settings, groups, pins, notes, links and '
                        'update windows on *this* instance. Nothing has been changed yet.  '
                        '[♻️ Restore→restore_go:<tok> | ✋ Cancel→restore_cancel:<tok>]'],
                'hosts': {},
                'events': ["download_file('F1')"],
                'raised': None},
               {'do': 'tap restore_cancel',
                'out': ['<toast> Left alone.', '<unbutton>'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Restoring…',
                        '✅ Restored: pinned  [🔄 Restart now→restart_self]'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'restore_cancel bare'): {'steps': [{'do': 'upload 7',
                'out': ['📥 *A backup arrived*\n'
                        '\n'
                        '`backup.json`\n'
                        'From: *matrix* · 2026-11-19T10:00 · vx\n'
                        'Contains: pinned\n'
                        '\n'
                        'Restoring overwrites the settings, groups, pins, notes, links and '
                        'update windows on *this* instance. Nothing has been changed yet.  '
                        '[♻️ Restore→restore_go:<tok> | ✋ Cancel→restore_cancel:<tok>]'],
                'hosts': {},
                'events': ["download_file('F1')"],
                'raised': None},
               {'do': 'tap restore_cancel',
                'out': ['<toast> Left alone.', '<unbutton>'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Restoring…',
                        '✅ Restored: pinned  [🔄 Restart now→restart_self]'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── restore_go ──────────────────────────────────────────────────
    # `_cb_restore_go`: owner gate before the buttons come off; the sweep at
    # the top of `_handle_callback` has already dropped an expired offer.
    ('multi', 'restore_go owner'): {'steps': [{'do': 'upload 7',
                'out': ['📥 *A backup arrived*\n'
                        '\n'
                        '`backup.json`\n'
                        'From: *matrix* · 2026-11-19T10:00 · vx\n'
                        'Contains: pinned\n'
                        '\n'
                        'Restoring overwrites the settings, groups, pins, notes, links and '
                        'update windows on *this* instance. Nothing has been changed yet.  '
                        '[♻️ Restore→restore_go:<tok> | ✋ Cancel→restore_cancel:<tok>]'],
                'hosts': {},
                'events': ["download_file('F1')"],
                'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Restoring…',
                        '✅ Restored: pinned  [🔄 Restart now→restart_self]'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        '⚠️ That offer is gone — send the file again.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'restore_go owner'): {'steps': [{'do': 'upload 7',
                'out': ['📥 *A backup arrived*\n'
                        '\n'
                        '`backup.json`\n'
                        'From: *matrix* · 2026-11-19T10:00 · vx\n'
                        'Contains: pinned\n'
                        '\n'
                        'Restoring overwrites the settings, groups, pins, notes, links and '
                        'update windows on *this* instance. Nothing has been changed yet.  '
                        '[♻️ Restore→restore_go:<tok> | ✋ Cancel→restore_cancel:<tok>]'],
                'hosts': {},
                'events': ["download_file('F1')"],
                'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Restoring…',
                        '✅ Restored: pinned  [🔄 Restart now→restart_self]'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        '⚠️ That offer is gone — send the file again.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'restore_go foreign'): {'steps': [{'do': 'upload 7',
                'out': ['📥 *A backup arrived*\n'
                        '\n'
                        '`backup.json`\n'
                        'From: *matrix* · 2026-11-19T10:00 · vx\n'
                        'Contains: pinned\n'
                        '\n'
                        'Restoring overwrites the settings, groups, pins, notes, links and '
                        'update windows on *this* instance. Nothing has been changed yet.  '
                        '[♻️ Restore→restore_go:<tok> | ✋ Cancel→restore_cancel:<tok>]'],
                'hosts': {},
                'events': ["download_file('F1')"],
                'raised': None},
               {'do': 'tap restore_go:<tok> 8',
                'out': ['<toast> Only the person who sent this file can restore it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Restoring…',
                        '✅ Restored: pinned  [🔄 Restart now→restart_self]'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'restore_go foreign'): {'steps': [{'do': 'upload 7',
                'out': ['📥 *A backup arrived*\n'
                        '\n'
                        '`backup.json`\n'
                        'From: *matrix* · 2026-11-19T10:00 · vx\n'
                        'Contains: pinned\n'
                        '\n'
                        'Restoring overwrites the settings, groups, pins, notes, links and '
                        'update windows on *this* instance. Nothing has been changed yet.  '
                        '[♻️ Restore→restore_go:<tok> | ✋ Cancel→restore_cancel:<tok>]'],
                'hosts': {},
                'events': ["download_file('F1')"],
                'raised': None},
               {'do': 'tap restore_go:<tok> 8',
                'out': ['<toast> Only the person who sent this file can restore it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Restoring…',
                        '✅ Restored: pinned  [🔄 Restart now→restart_self]'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'restore_go expired'): {'steps': [{'do': 'upload 7',
                'out': ['📥 *A backup arrived*\n'
                        '\n'
                        '`backup.json`\n'
                        'From: *matrix* · 2026-11-19T10:00 · vx\n'
                        'Contains: pinned\n'
                        '\n'
                        'Restoring overwrites the settings, groups, pins, notes, links and '
                        'update windows on *this* instance. Nothing has been changed yet.  '
                        '[♻️ Restore→restore_go:<tok> | ✋ Cancel→restore_cancel:<tok>]'],
                'hosts': {},
                'events': ["download_file('F1')"],
                'raised': None},
               {'do': 'age', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        '⚠️ That offer is gone — send the file again.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'restore_go expired'): {'steps': [{'do': 'upload 7',
                'out': ['📥 *A backup arrived*\n'
                        '\n'
                        '`backup.json`\n'
                        'From: *matrix* · 2026-11-19T10:00 · vx\n'
                        'Contains: pinned\n'
                        '\n'
                        'Restoring overwrites the settings, groups, pins, notes, links and '
                        'update windows on *this* instance. Nothing has been changed yet.  '
                        '[♻️ Restore→restore_go:<tok> | ✋ Cancel→restore_cancel:<tok>]'],
                'hosts': {},
                'events': ["download_file('F1')"],
                'raised': None},
               {'do': 'age', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        '⚠️ That offer is gone — send the file again.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── restart_self ────────────────────────────────────────────────
    # `_cb_restart_self`: `restart_self` with the caller's checker.
    ('multi', 'restart_self'): {'steps': [{'do': 'tap restart_self',
                'out': ['<unbutton>',
                        '<toast> Restarting…',
                        '🔄 Restarting — back in a moment. (restart policy: '
                        '`unless-stopped`)'],
                'hosts': {'local': 'inspect --format --type t=5, ps -q --no-trunc t=10, '
                                   'inspect --format t=20, inspect --format t=5, inspect '
                                   '--format --type t=10 ×2, inspect --format t=15'},
                'events': ['selfrestart.go_down'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'restart_self'): {'steps': [{'do': 'tap restart_self',
                'out': ['<unbutton>',
                        '<toast> Restarting…',
                        '🔄 Restarting — back in a moment. (restart policy: '
                        '`unless-stopped`)'],
                'hosts': {'local': 'inspect --format --type t=5, ps -q --no-trunc t=10, '
                                   'inspect --format t=20, inspect --format t=5, inspect '
                                   '--format --type t=10 ×2, inspect --format t=15'},
                'events': ['selfrestart.go_down'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'restart_self after restore'): {'steps': [{'do': 'upload 7',
                'out': ['📥 *A backup arrived*\n'
                        '\n'
                        '`backup.json`\n'
                        'From: *matrix* · 2026-11-19T10:00 · vx\n'
                        'Contains: pinned\n'
                        '\n'
                        'Restoring overwrites the settings, groups, pins, notes, links and '
                        'update windows on *this* instance. Nothing has been changed yet.  '
                        '[♻️ Restore→restore_go:<tok> | ✋ Cancel→restore_cancel:<tok>]'],
                'hosts': {},
                'events': ["download_file('F1')"],
                'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Restoring…',
                        '✅ Restored: pinned  [🔄 Restart now→restart_self]'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restart_self',
                'out': ['<unbutton>',
                        '<toast> Restarting…',
                        '🔄 Restarting — back in a moment. (restart policy: '
                        '`unless-stopped`)'],
                'hosts': {'local': 'inspect --format --type t=5, ps -q --no-trunc t=10, '
                                   'inspect --format t=20, inspect --format t=5, inspect '
                                   '--format --type t=10 ×2, inspect --format t=15'},
                'events': ['selfrestart.go_down'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'restart_self after restore'): {'steps': [{'do': 'upload 7',
                'out': ['📥 *A backup arrived*\n'
                        '\n'
                        '`backup.json`\n'
                        'From: *matrix* · 2026-11-19T10:00 · vx\n'
                        'Contains: pinned\n'
                        '\n'
                        'Restoring overwrites the settings, groups, pins, notes, links and '
                        'update windows on *this* instance. Nothing has been changed yet.  '
                        '[♻️ Restore→restore_go:<tok> | ✋ Cancel→restore_cancel:<tok>]'],
                'hosts': {},
                'events': ["download_file('F1')"],
                'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Restoring…',
                        '✅ Restored: pinned  [🔄 Restart now→restart_self]'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restart_self',
                'out': ['<unbutton>',
                        '<toast> Restarting…',
                        '🔄 Restarting — back in a moment. (restart policy: '
                        '`unless-stopped`)'],
                'hosts': {'local': 'inspect --format --type t=5, ps -q --no-trunc t=10, '
                                   'inspect --format t=20, inspect --format t=5, inspect '
                                   '--format --type t=10 ×2, inspect --format t=15'},
                'events': ['selfrestart.go_down'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'restart_self after restore foreign'): {'steps': [{'do': 'upload 7',
                'out': ['📥 *A backup arrived*\n'
                        '\n'
                        '`backup.json`\n'
                        'From: *matrix* · 2026-11-19T10:00 · vx\n'
                        'Contains: pinned\n'
                        '\n'
                        'Restoring overwrites the settings, groups, pins, notes, links and '
                        'update windows on *this* instance. Nothing has been changed yet.  '
                        '[♻️ Restore→restore_go:<tok> | ✋ Cancel→restore_cancel:<tok>]'],
                'hosts': {},
                'events': ["download_file('F1')"],
                'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Restoring…',
                        '✅ Restored: pinned  [🔄 Restart now→restart_self]'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restart_self 8',
                'out': ['<toast> Only the person who ran the command can confirm it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restart_self',
                'out': ['<unbutton>',
                        '<toast> Restarting…',
                        '🔄 Restarting — back in a moment. (restart policy: '
                        '`unless-stopped`)'],
                'hosts': {'local': 'inspect --format --type t=5, ps -q --no-trunc t=10, '
                                   'inspect --format t=20, inspect --format t=5, inspect '
                                   '--format --type t=10 ×2, inspect --format t=15'},
                'events': ['selfrestart.go_down'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'restart_self after restore foreign'): {'steps': [{'do': 'upload 7',
                'out': ['📥 *A backup arrived*\n'
                        '\n'
                        '`backup.json`\n'
                        'From: *matrix* · 2026-11-19T10:00 · vx\n'
                        'Contains: pinned\n'
                        '\n'
                        'Restoring overwrites the settings, groups, pins, notes, links and '
                        'update windows on *this* instance. Nothing has been changed yet.  '
                        '[♻️ Restore→restore_go:<tok> | ✋ Cancel→restore_cancel:<tok>]'],
                'hosts': {},
                'events': ["download_file('F1')"],
                'raised': None},
               {'do': 'tap restore_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Restoring…',
                        '✅ Restored: pinned  [🔄 Restart now→restart_self]'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restart_self 8',
                'out': ['<toast> Only the person who ran the command can confirm it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restart_self',
                'out': ['<unbutton>',
                        '<toast> Restarting…',
                        '🔄 Restarting — back in a moment. (restart policy: '
                        '`unless-stopped`)'],
                'hosts': {'local': 'inspect --format --type t=5, ps -q --no-trunc t=10, '
                                   'inspect --format t=20, inspect --format t=5, inspect '
                                   '--format --type t=10 ×2, inspect --format t=15'},
                'events': ['selfrestart.go_down'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── update_all ──────────────────────────────────────────────────
    # `_cb_update_all`: token → snapshot (stale answers and stops), bare →
    # the whole pending file; `run_updates` on a thread with the caller's
    # (local) checker. Since Q12 it runs one batch per host, in the order
    # the hosts first appear, each with that host's checker: the netns
    # snapshot (`inspect --format`) and a group head's cascade
    # (wait_healthy, the dependents' restart) go to the entry's own host. A
    # host that stops answering fails its own entry from the snapshot; a
    # host the registry does not know keeps the caller's checker and the
    # batch refuses it. Since Q16 a busy lock queues the whole set
    # (snapshot, or the file for the bare form) through
    # `claim_or_queue_many` instead of 'already in progress'; one key gets
    # the tap's sentence, several a heading (naming what is being updated,
    # if anything) and a line each. Released through the door, the drainer
    # runs them.
    ('multi', 'update_all bare'): {'steps': [{'do': 'tap update_all',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/2\n\n· `web`\n· `web` @nas',
                        '<edit> ⏳ Updating · 0/2\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)\n'
                        '· `web` @nas',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '· `web` @nas',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '⏳ [web](https://github.com/example/web/releases/latest) @nas',
                        '<edit> ⏳ Updating · 2/2\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result:* 2 updated'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10',
                          'nas': 'inspect --format, inspect --format t=10, inspect '
                                 '--format t=5, inspect --format t=10'},
                'events': ['update_container@local:web', 'update_container@nas:web'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all bare'): {'steps': [{'do': 'tap update_all',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/1\n\n· `web`',
                        '<edit> ⏳ Updating · 0/1\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result:* 1 updated'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all:<tok> local'): {'steps': [{'do': "notify ['local']",
                'out': ['🔄 *1 update* · `local`\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/1 · `local`\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 0/1 · `local`\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/1 · `local`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result* · `local`: 1 updated'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all:<tok> local'): {'steps': [{'do': "notify ['local']",
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/1\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 0/1\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result:* 1 updated'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all:<tok> mixed'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/2\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)\n'
                        '· [web](https://github.com/example/web/releases/latest) @nas',
                        '<edit> ⏳ Updating · 0/2\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)\n'
                        '· [web](https://github.com/example/web/releases/latest) @nas',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '· [web](https://github.com/example/web/releases/latest) @nas',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '⏳ [web](https://github.com/example/web/releases/latest) @nas',
                        '<edit> ⏳ Updating · 2/2\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result:* 2 updated'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10',
                          'nas': 'inspect --format, inspect --format t=10, inspect '
                                 '--format t=5, inspect --format t=10'},
                'events': ['update_container@local:web', 'update_container@nas:web'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all:<tok> mixed'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/1\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 0/1\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result:* 1 updated'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all:<tok> mixed, nas group head'): {'steps': [{'do': "group nas g1 ['web', 'media']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas 👑 '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web @nas→update_one:nas/web | 🔄 '
                        'web→update_one:web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/2\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest) @nas\n'
                        '· [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 0/2\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest) @nas\n'
                        '· [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🔁 `web` dependents restarted: `media`\n'
                        '· [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🔁 `web` dependents restarted: `media`\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 2/2\n'
                        '\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🔁 `web` dependents restarted: `media`\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🔁 `web` dependents restarted: `media`\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result:* 2 updated'],
                'hosts': {'local': 'inspect --format --type t=5, ps -q --no-trunc t=10, '
                                   'inspect --format t=20, inspect --format, inspect '
                                   '--format t=10, inspect --format t=5, inspect --format '
                                   't=10',
                          'nas': 'inspect --format, inspect --format t=10, inspect '
                                 '--format t=5, inspect --format t=10 ×2, inspect --format '
                                 't=5, restart t=30'},
                'events': ['update_container@nas:web',
                           'wait_healthy@nas:web max=30',
                           'update_container@local:web'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all:<tok> mixed, nas group head'): {'steps': [{'do': "group nas g1 ['web', 'media']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) 👑 '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/1\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 0/1\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '❌ `web` dependents: 1 FAILED\n'
                        '   • `media`: Error: No such container: media',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '❌ `web` dependents: 1 FAILED\n'
                        '   • `media`: Error: No such container: media',
                        '*Update Result:* 1 updated · 1 failed\n'
                        '❌ `web` dependents: 1 FAILED\n'
                        '   • `media`: Error: No such container: media'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10 ×4, inspect '
                                   '--format --type t=5, ps -q --no-trunc t=10, inspect '
                                   '--format t=20, inspect --format t=5, restart t=30'},
                'events': ['update_container@local:web', 'wait_healthy@local:web max=30'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all:<tok> mixed, dead host'): {'steps': [{'do': 'add_pending web nginx:1.25 dead',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'notify None',
                'out': ['🔄 *3 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://hub.docker.com/_/nginx) @dead (nginx:1.25) 🔖 '
                        'v1.0.0 → v1.1.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🔄 web @dead→update_one:dead/web] [🚀 '
                        'Update all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5',
                          'dead': 'inspect --format t=10, inspect --format t=5 ×2'},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/3\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)\n'
                        '· [web](https://github.com/example/web/releases/latest) @nas\n'
                        '· [web](https://hub.docker.com/_/nginx) @dead',
                        '<edit> ⏳ Updating · 0/3\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)\n'
                        '· [web](https://github.com/example/web/releases/latest) @nas\n'
                        '· [web](https://hub.docker.com/_/nginx) @dead',
                        '<edit> ⏳ Updating · 1/3\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '· [web](https://github.com/example/web/releases/latest) @nas\n'
                        '· [web](https://hub.docker.com/_/nginx) @dead',
                        '<edit> ⏳ Updating · 1/3\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '⏳ [web](https://github.com/example/web/releases/latest) @nas\n'
                        '· [web](https://hub.docker.com/_/nginx) @dead',
                        '<edit> ⏳ Updating · 2/3\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '· [web](https://hub.docker.com/_/nginx) @dead',
                        '<edit> ⏳ Updating · 3/3\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `dead`\n'
                        '⚠️ `dead` unreachable (Docker is not answering) — not tried: '
                        '`web`',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `dead`\n'
                        '⚠️ `dead` unreachable (Docker is not answering) — not tried: '
                        '`web`',
                        '*Update Result:* 2 updated · 1 failed\n'
                        '⚠️ `dead` unreachable (Docker is not answering) — not tried: '
                        '`web`'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10',
                          'nas': 'inspect --format, inspect --format t=10, inspect '
                                 '--format t=5, inspect --format t=10',
                          'dead': 'inspect --format'},
                'events': ['update_container@local:web', 'update_container@nas:web'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all:<tok> mixed, dead host'): {'steps': [{'do': 'add_pending web nginx:1.25 dead',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @dead '
                        '(nginx:1.25) 🔖 v1.0.0 → v1.1.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@dead→update_one:dead/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/2\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)\n'
                        '· [web](https://github.com/example/web/releases/latest) @dead',
                        '<edit> ⏳ Updating · 0/2\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)\n'
                        '· [web](https://github.com/example/web/releases/latest) @dead',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '· [web](https://github.com/example/web/releases/latest) @dead',
                        '<edit> ⏳ Updating · 2/2\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '❌ [web](https://github.com/example/web/releases/latest) @dead: '
                        'host `dead` is not managed any more — skipped rather than acting '
                        'on the wrong machine',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '❌ [web](https://github.com/example/web/releases/latest) @dead: '
                        'host `dead` is not managed any more — skipped rather than acting '
                        'on the wrong machine',
                        '*Update Result:* 1 updated · 1 failed\n'
                        '❌ [web](https://github.com/example/web/releases/latest) @dead: '
                        'host `dead` is not managed any more — skipped rather than acting '
                        'on the wrong machine'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10, inspect --format, '
                                   'inspect --format t=10, inspect --format t=5'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all:<tok> mixed, gone host'): {'steps': [{'do': 'add_pending web nginx:1.25 gone',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'notify None',
                'out': ['🔄 *3 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @gone '
                        '(nginx:1.25) 🔖 v1.0.0 → v1.1.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🔄 web @gone→update_one:gone/web] [🚀 '
                        'Update all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/3\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)\n'
                        '· [web](https://github.com/example/web/releases/latest) @nas\n'
                        '· [web](https://github.com/example/web/releases/latest) @gone',
                        '<edit> ⏳ Updating · 0/3\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)\n'
                        '· [web](https://github.com/example/web/releases/latest) @nas\n'
                        '· [web](https://github.com/example/web/releases/latest) @gone',
                        '<edit> ⏳ Updating · 1/3\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '· [web](https://github.com/example/web/releases/latest) @nas\n'
                        '· [web](https://github.com/example/web/releases/latest) @gone',
                        '<edit> ⏳ Updating · 1/3\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '⏳ [web](https://github.com/example/web/releases/latest) @nas\n'
                        '· [web](https://github.com/example/web/releases/latest) @gone',
                        '<edit> ⏳ Updating · 2/3\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '· [web](https://github.com/example/web/releases/latest) @gone',
                        '<edit> ⏳ Updating · 3/3\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `gone`\n'
                        '❌ [web](https://github.com/example/web/releases/latest): host '
                        '`gone` is not managed any more — skipped rather than acting on '
                        'the wrong machine',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `gone`\n'
                        '❌ [web](https://github.com/example/web/releases/latest): host '
                        '`gone` is not managed any more — skipped rather than acting on '
                        'the wrong machine',
                        '*Update Result:* 2 updated · 1 failed\n'
                        '❌ [web](https://github.com/example/web/releases/latest) @gone: '
                        'host `gone` is not managed any more — skipped rather than acting '
                        'on the wrong machine'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10, inspect --format, '
                                   'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format, inspect --format t=10, inspect '
                                 '--format t=5, inspect --format t=10'},
                'events': ['update_container@local:web', 'update_container@nas:web'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all:<tok> mixed, gone host'): {'steps': [{'do': 'add_pending web nginx:1.25 gone',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @gone '
                        '(nginx:1.25) 🔖 v1.0.0 → v1.1.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@gone→update_one:gone/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/2\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)\n'
                        '· [web](https://github.com/example/web/releases/latest) @gone',
                        '<edit> ⏳ Updating · 0/2\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)\n'
                        '· [web](https://github.com/example/web/releases/latest) @gone',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '· [web](https://github.com/example/web/releases/latest) @gone',
                        '<edit> ⏳ Updating · 2/2\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '❌ [web](https://github.com/example/web/releases/latest) @gone: '
                        'host `gone` is not managed any more — skipped rather than acting '
                        'on the wrong machine',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '❌ [web](https://github.com/example/web/releases/latest) @gone: '
                        'host `gone` is not managed any more — skipped rather than acting '
                        'on the wrong machine',
                        '*Update Result:* 1 updated · 1 failed\n'
                        '❌ [web](https://github.com/example/web/releases/latest) @gone: '
                        'host `gone` is not managed any more — skipped rather than acting '
                        'on the wrong machine'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10, inspect --format, '
                                   'inspect --format t=10, inspect --format t=5'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all:<tok> stale'): {'steps': [{'do': 'tap update_all:7',
                'out': ['<toast> This notification is stale',
                        '<unbutton>',
                        '⚠️ That "N updates" notification is too old to act on (a newer '
                        'check has replaced it, or the bot restarted). Run /check for a '
                        'fresh list.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all:<tok> stale'): {'steps': [{'do': 'tap update_all:7',
                'out': ['<toast> This notification is stale',
                        '<unbutton>',
                        '⚠️ That "N updates" notification is too old to act on (a newer '
                        'check has replaced it, or the bot restarted). Run /check for a '
                        'fresh list.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all lock held'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Queued — details in the chat.',
                        '🕒 Another update is running right now. These wait in the queue '
                        'and run when their turn comes:\n'
                        '• `web` — position 1\n'
                        '• `web @nas` — position 1'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': ['web', 'nas/web'],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all lock held'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Queued — details in the chat.',
                        '🕒 `web` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': ['web'],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all lock held, then released'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Queued — details in the chat.',
                        '🕒 Another update is running right now. These wait in the queue '
                        'and run when their turn comes:\n'
                        '• `web` — position 1\n'
                        '• `web @nas` — position 1'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'release',
                'out': ['⏳ Updating · 0/1 · `local`\n\n⏳ `web`',
                        '<edit> ⏳ Updating · 1/1 · `local`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result* · `local`: 1 updated',
                        '⏳ Updating · 0/1 · `nas`\n\n⏳ `web`',
                        '<edit> ⏳ Updating · 1/1 · `nas`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result* · `nas`:\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '✅ All updates completed.',
                        '*Update Result* · `nas`: 1 updated\n✅ All updates completed.'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5, '
                                   'inspect --format, inspect --format t=10',
                          'nas': 'inspect --format t=10 ×2, inspect --format t=5, inspect '
                                 '--format, inspect --format t=10'},
                'events': ['update_container@local:web', 'update_container@nas:web'],
                'raised': None}],
     'state': {'pending': [],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all lock held, then released'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Queued — details in the chat.',
                        '🕒 `web` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'release',
                'out': ['⏳ Updating · 0/1\n\n⏳ `web`',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '✅ All updates completed.',
                        '*Update Result:* 1 updated\n✅ All updates completed.'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5, '
                                   'inspect --format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': [],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all bare lock held'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_all',
                'out': ['<unbutton>',
                        '<toast> Queued — details in the chat.',
                        '🕒 Another update is running right now. These wait in the queue '
                        'and run when their turn comes:\n'
                        '• `web` — position 1\n'
                        '• `web @nas` — position 1'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': ['web', 'nas/web'],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all bare lock held'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_all',
                'out': ['<unbutton>',
                        '<toast> Queued — details in the chat.',
                        '🕒 `web` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': ['web'],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all lock held, web being updated'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'mark_updating web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Queued — details in the chat.',
                        '🕒 `web` is being updated right now. These wait in the queue and '
                        'run when their turn comes:\n'
                        '• `web` — that one is being updated right now\n'
                        '• `web @nas` — position 1'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': ['nas/web'],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all lock held, web being updated'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'mark_updating web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Not started — details in the chat.',
                        '🕒 `web` is being updated right now — that is the same one, not a '
                        'second job.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── update_skip ─────────────────────────────────────────────────
    # `_cb_update_skip`: a token removes exactly the entries of the
    # message it sits under (the `token` rows); the bare form, which this
    # block shows, keeps the other hosts' entries on multi and deletes the
    # file on single.
    ('multi', 'update_skip'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_skip'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_skip bare, nas message'): {'steps': [{'do': "notify ['nas']",
                'out': ['🔄 *1 update* · `nas`\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:nas/web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_skip bare, nas message'): {'steps': [{'do': "notify ['nas']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_skip token, whole queue'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip:1',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_skip token, whole queue'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip:1',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_skip token, nas message'): {'steps': [{'do': "notify ['nas']",
                'out': ['🔄 *1 update* · `nas`\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:nas/web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip:1',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_skip token, nas message'): {'steps': [{'do': "notify ['nas']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip:1',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_skip token, local message'): {'steps': [{'do': "notify ['local']",
                'out': ['🔄 *1 update* · `local`\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip:1',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_skip token, local message'): {'steps': [{'do': "notify ['local']",
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip:1',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_skip token, newer entry stays'): {'steps': [{'do': "notify ['local']",
                'out': ['🔄 *1 update* · `local`\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip:1',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@nas', 'db@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_skip token, newer entry stays'): {'steps': [{'do': "notify ['local']",
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip:1',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['db@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_skip token, unknown'): {'steps': [{'do': 'tap update_skip:7',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_skip token, unknown'): {'steps': [{'do': 'tap update_skip:7',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_skip token, from before a restart'): {'steps': [{'do': "notify ['nas']",
                'out': ['🔄 *1 update* · `nas`\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:nas/web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'restart', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': "notify ['local']",
                'out': ['🔄 *1 update* · `local`\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:r1 | ✋ Manual→update_skip:r1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip:1',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_skip token, from before a restart'): {'steps': [{'do': "notify ['nas']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'restart', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': "notify ['local']",
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:r1 | ✋ Manual→update_skip:r1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip:1',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_skip token, unreadable file'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'raw_pending b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip:1',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': 'unreadable: b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_skip token, unreadable file'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'raw_pending b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip:1',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': 'unreadable: b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── update_one ──────────────────────────────────────────────────
    # `_cb_update_one` rebuilds the keyboard without the tapped button
    # (`noop`), `_run_single_update` on a thread; it reassigns `checker` to
    # the tapped key's host (in `_run_single_update`). Until Q7b it handed
    # that one to its own drain (`_drain_update_queue`, gone since Q13), and
    # `_checker_for` returns the caller's checker for the local host, so a
    # queued local key ran on nas's; now the drain gets the checker the tap
    # was called with. A pending key whose host the registry does not know
    # (`gone`) is refused in `run_keys` since Q11b: 'Unknown host', nothing
    # runs, the entry stays. Since Q11c `run_keys` runs each key through the
    # shared batch: the netns snapshot asks the tapped key's own host (the
    # extra `inspect --format`), a group head's dependents are restarted,
    # and a queued key waits the last recreate's cooldown and its group's
    # pause first. Since UX8 a key that is not pending, on a managed host,
    # has its labels read (the `inspect --format` in the not-pending rows):
    # a pinned, excluded or labelled container is answered with that, only
    # one held by nothing with 'not in update list'.
    ('multi', 'update_one:web'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_one:web'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '✅ All updates completed.'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': [],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_one:nas/web'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:nas/web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [🔄 web→update_one:web | ✅ web '
                        '@nas→noop] [🚀 Update all→update_all:1 | ✋ Manual→update_skip:1]',
                        '⏳ Updating `web @nas`...',
                        '✅ [web](https://github.com/example/web/releases/latest) @nas: '
                        'updated (stand-in)'],
                'hosts': {'nas': 'inspect --format t=10, inspect --format t=5, inspect '
                                 '--format, inspect --format t=10'},
                'events': ['update_container@nas:web'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_one:nas/web'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:nas/web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '⚠️ Container `web @nas` not in update list.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_one not pending'): {'steps': [{'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '⚠️ Container `db` not in update list.'],
                'hosts': {'local': 'inspect --format t=10'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_one not pending'): {'steps': [{'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '⚠️ Container `db` not in update list.'],
                'hosts': {'local': 'inspect --format t=10'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_one gone host'): {'steps': [{'do': 'add_pending web nginx:1.25 gone',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:gone/web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '❌ Unknown host `gone`. Managed hosts: `local`, `nas`, `dead`, '
                        '`refused`, `flaky`'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas', 'web@gone'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_one gone host'): {'steps': [{'do': 'add_pending web nginx:1.25 gone',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:gone/web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '❌ Unknown host `gone`. Managed hosts: `local`'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@gone'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_one empty file'): {'steps': [{'do': 'drop_pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '⚠️ No pending updates found.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_one empty file'): {'steps': [{'do': 'drop_pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '⚠️ No pending updates found.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_one after the last single update'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]',
                        '⚠️ Container `web` not in update list.'],
                'hosts': {'local': 'inspect --format t=10'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_one after the last single update'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '✅ All updates completed.'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop]',
                        '⚠️ Container `web` not in update list.'],
                'hosts': {'local': 'inspect --format t=10'},
                'events': [],
                'raised': None}],
     'state': {'pending': [],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_one unreadable file'): {'steps': [{'do': 'raw_pending b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '⚠️ No pending updates found.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': 'unreadable: b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_one unreadable file'): {'steps': [{'do': 'raw_pending b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '⚠️ No pending updates found.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': 'unreadable: b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all bare unreadable file'): {'steps': [{'do': 'raw_pending b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_all',
                'out': ['<unbutton>',
                        '<toast> Not started — details in the chat.',
                        '⚠️ No pending updates found.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': 'unreadable: b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all bare unreadable file'): {'steps': [{'do': 'raw_pending b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_all',
                'out': ['<unbutton>',
                        '<toast> Not started — details in the chat.',
                        '⚠️ No pending updates found.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': 'unreadable: b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all:<tok> unreadable file'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'raw_pending b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/2\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)\n'
                        '· [web](https://github.com/example/web/releases/latest) @nas',
                        '<edit> ⏳ Updating · 0/2\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)\n'
                        '· [web](https://github.com/example/web/releases/latest) @nas',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '· [web](https://github.com/example/web/releases/latest) @nas',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '⏳ [web](https://github.com/example/web/releases/latest) @nas',
                        '<edit> ⏳ Updating · 2/2\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '🖥 `local`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result:* 2 updated'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10',
                          'nas': 'inspect --format, inspect --format t=10, inspect '
                                 '--format t=5, inspect --format t=10'},
                'events': ['update_container@local:web', 'update_container@nas:web'],
                'raised': None}],
     'state': {'pending': 'unreadable: b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all:<tok> unreadable file'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'raw_pending b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/1\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 0/1\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result:* 1 updated'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': 'unreadable: b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_skip unreadable file'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'raw_pending b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_skip unreadable file'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'raw_pending b\'[{"name": "web", "image": "nginx:1.25", "ho\'',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_skip',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── queue ───────────────────────────────────────────────────────
    # `_run_single_update`: lock busy → enqueue (position, then 'already in
    # the queue'). Since Q13 the engine's drainer works it off once the tap
    # that held the lock releases it, whatever that tap did: one that ran
    # nothing (key not listed, so on a single host the remote tap) used to
    # return before the drain, and the queued `db` waited for the next
    # sweep. Now it runs right after.
    ('multi', 'queue drain after a remote tap'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:nas/web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '⏳ Updating `web @nas`...',
                        '✅ [web](https://github.com/example/web/releases/latest) @nas: '
                        'updated (stand-in)',
                        '⏳ Updating · 0/1 · `local`\n\n⏳ `db`',
                        '<edit> ⏳ Updating · 1/1 · `local`\n'
                        '\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '*Update Result* · `local`: 1 updated'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5 ×2, '
                                   'inspect --format, inspect --format t=10',
                          'nas': 'inspect --format t=10, inspect --format t=5, inspect '
                                 '--format, inspect --format t=10'},
                'events': ['update_container@nas:web', 'update_container@local:db'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'queue drain after a remote tap'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:nas/web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '⚠️ Container `web @nas` not in update list.',
                        '⏳ Updating · 0/1\n\n⏳ `db`',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '*Update Result:* 1 updated'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5 ×2, '
                                   'inspect --format, inspect --format t=10'},
                'events': ['update_container@local:db'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'queue drain after a local tap'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:nas/web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `web @nas` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '⏳ Updating `db`...',
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '⏳ Updating · 0/1 · `nas`\n\n⏳ `web`',
                        '<edit> ⏳ Updating · 1/1 · `nas`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result* · `nas`:\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result* · `nas`: 1 updated'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5 ×2, '
                                   'inspect --format, inspect --format t=10',
                          'nas': 'inspect --format t=10 ×2, inspect --format t=5, inspect '
                                 '--format, inspect --format t=10'},
                'events': ['update_container@local:db', 'update_container@nas:web'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'queue drain after a local tap'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:nas/web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `web @nas` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '⏳ Updating `db`...',
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        'ℹ️ `web @nas` is no longer in the update list — nothing to do.'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5 ×2, '
                                   'inspect --format, inspect --format t=10'},
                'events': ['update_container@local:db'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'queue twice while locked'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` has been in the queue for 0s — it runs when its turn '
                        'comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas', 'db@local'],
               'queue': ['db'],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'queue twice while locked'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` has been in the queue for 0s — it runs when its turn '
                        'comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'db@local'],
               'queue': ['db'],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'queue drain after a cooldown container'): {'steps': [{'do': 'cooldown local web 60',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '⏳ Updating · 0/1 · `local`\n\n⏳ `db`',
                        '<edit> ⏳ Updating · 1/1 · `local`\n'
                        '\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '*Update Result* · `local`: 1 updated'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10 ×3, inspect --format '
                                   't=5 ×2, inspect --format, inspect --format t=10'},
                'events': ['update_container@local:web',
                           'wait 60s',
                           'update_container@local:db'],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'queue drain after a cooldown container'): {'steps': [{'do': 'cooldown local web 60',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '⏳ Updating · 0/1\n\n⏳ `db`',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)\n'
                        '✅ All updates completed.',
                        '*Update Result:* 1 updated\n✅ All updates completed.'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10 ×3, inspect --format '
                                   't=5 ×2, inspect --format, inspect --format t=10'},
                'events': ['update_container@local:web',
                           'wait 60s',
                           'update_container@local:db'],
                'raised': None}],
     'state': {'pending': [],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_one cooldown container, nothing queued'): {'steps': [{'do': 'cooldown local web 60',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_one cooldown container, nothing queued'): {'steps': [{'do': 'cooldown local web 60',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '✅ All updates completed.'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': [],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'tap update_one after a cooldown container'): {'steps': [{'do': 'cooldown local web 60',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None},
               {'do': 'add_pending web nginx:1.25 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['wait 60s', 'update_container@local:web'],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'tap update_one after a cooldown container'): {'steps': [{'do': 'cooldown local web 60',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '✅ All updates completed.'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None},
               {'do': 'add_pending web nginx:1.25 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '✅ All updates completed.'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['wait 60s', 'update_container@local:web'],
                'raised': None}],
     'state': {'pending': [],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'typed /update after a cooldown container'): {'steps': [{'do': 'cooldown local web 60',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None},
               {'do': 'add_pending web nginx:1.25 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'type /update web',
                'out': ['🔍 Checking for updates...',
                        '⏳ Updating 1 container(s) matching `web`…\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.',
                        '⏳ Updating · 0/1 · `local`\n\n· `web`',
                        '<edit> ⏳ Updating · 0/1 · `local`\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/1 · `local`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result* · `local`: 1 updated'],
                'hosts': {'local': 'ps -a --format, ps --format, inspect --format --type '
                                   't=5, ps -q --no-trunc t=10, inspect --format t=20, '
                                   'inspect --format t=5, inspect t=60, inspect --format '
                                   '×3, inspect --format t=10, inspect --format t=5, '
                                   'inspect --format t=10'},
                'events': ["check_all@local only=['web']",
                           'wait 60s',
                           'update_container@local:web'],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'typed /update after a cooldown container'): {'steps': [{'do': 'cooldown local web 60',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '✅ All updates completed.'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None},
               {'do': 'add_pending web nginx:1.25 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'type /update web',
                'out': ['🔍 Checking for updates...',
                        '⏳ Updating 1 container(s) matching `web`…',
                        '⏳ Updating · 0/1\n\n· `web`',
                        '<edit> ⏳ Updating · 0/1\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result:* 1 updated'],
                'hosts': {'local': 'ps -a --format, ps --format, inspect --format --type '
                                   't=5, ps -q --no-trunc t=10, inspect --format t=20, '
                                   'inspect --format t=5, inspect t=60, inspect --format '
                                   '×3, inspect --format t=10, inspect --format t=5, '
                                   'inspect --format t=10'},
                'events': ["check_all@local only=['web']",
                           'wait 60s',
                           'update_container@local:web'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all after a cooldown container'): {'steps': [{'do': 'cooldown local web 60',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None},
               {'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_all',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/2\n\n· `web` @nas\n· `db`',
                        '<edit> ⏳ Updating · 0/2\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest) @nas\n'
                        '· `db`',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '· `db`',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '⏳ [db](https://hub.docker.com/_/postgres)',
                        '<edit> ⏳ Updating · 2/2\n'
                        '\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `local`\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '🖥 `nas`\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '🖥 `local`\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '*Update Result:* 2 updated'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5 ×2, inspect --format t=10',
                          'nas': 'inspect --format, inspect --format t=10, inspect '
                                 '--format t=5, inspect --format t=10'},
                'events': ['update_container@nas:web',
                           'wait 60s',
                           'update_container@local:db'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all after a cooldown container'): {'steps': [{'do': 'cooldown local web 60',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '✅ All updates completed.'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None},
               {'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_all',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/1\n\n· `db`',
                        '<edit> ⏳ Updating · 0/1\n'
                        '\n'
                        '⏳ [db](https://hub.docker.com/_/postgres)',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '*Update Result:* 1 updated'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': ['wait 60s', 'update_container@local:db'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all: head rolled back, a dependent not restarted, more follow'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': "notify ['local']",
                'out': ['🔄 *2 updates* · `local`\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [db](https://hub.docker.com/_/postgres) (postgres:16) 🔖 v1.0.0 '
                        '→ v1.1.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 '
                        'db→update_one:db] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format t=10, inspect --format t=5 ×2'},
                'events': [],
                'raised': None},
               {'do': "group local g1 ['web', 'db']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'fails web', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'restart_fails db',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/2 · `local`\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)\n'
                        '· [db](https://hub.docker.com/_/postgres)',
                        '<edit> ⏳ Updating · 0/2 · `local`\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)\n'
                        '· [db](https://hub.docker.com/_/postgres)',
                        '<edit> ⏳ Updating · 1/2 · `local`\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 '
                        'FAILED\n'
                        '   • `db`: Error: restart of db failed\n'
                        '· [db](https://hub.docker.com/_/postgres)',
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)',
                        '🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 '
                        'FAILED\n'
                        '   • `db`: Error: restart of db failed',
                        '<edit> ⏳ Updating · 2/2 · `local`\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 '
                        'FAILED\n'
                        '   • `db`: Error: restart of db failed\n'
                        '⏭ [db](https://hub.docker.com/_/postgres): skipped (group `g1` '
                        'aborted earlier)',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 '
                        'FAILED\n'
                        '   • `db`: Error: restart of db failed\n'
                        '⏭ [db](https://hub.docker.com/_/postgres): skipped (group `g1` '
                        'aborted earlier)',
                        '*Update Result* · `local`: 2 failed · 1 skipped'],
                'hosts': {'local': 'inspect --format ×2, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10, inspect --format '
                                   't=5 ×2, inspect --format t=10 ×2, inspect --format '
                                   '--type t=5, ps -q --no-trunc t=10, inspect --format '
                                   't=20, inspect --format t=5, restart t=30'},
                'events': ['update_container@local:web', 'wait_healthy@local:web max=30'],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all: head rolled back, a dependent not restarted, more follow'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': "notify ['local']",
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [db](https://hub.docker.com/_/postgres) (postgres:16) 🔖 v1.0.0 '
                        '→ v1.1.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 '
                        'db→update_one:db] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format t=10, inspect --format t=5 ×2'},
                'events': [],
                'raised': None},
               {'do': "group local g1 ['web', 'db']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'fails web', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'restart_fails db',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/2\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)\n'
                        '· [db](https://hub.docker.com/_/postgres)',
                        '<edit> ⏳ Updating · 0/2\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)\n'
                        '· [db](https://hub.docker.com/_/postgres)',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 '
                        'FAILED\n'
                        '   • `db`: Error: restart of db failed\n'
                        '· [db](https://hub.docker.com/_/postgres)',
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)',
                        '🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 '
                        'FAILED\n'
                        '   • `db`: Error: restart of db failed',
                        '<edit> ⏳ Updating · 2/2\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 '
                        'FAILED\n'
                        '   • `db`: Error: restart of db failed\n'
                        '⏭ [db](https://hub.docker.com/_/postgres): skipped (group `g1` '
                        'aborted earlier)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 '
                        'FAILED\n'
                        '   • `db`: Error: restart of db failed\n'
                        '⏭ [db](https://hub.docker.com/_/postgres): skipped (group `g1` '
                        'aborted earlier)',
                        '*Update Result:* 2 failed · 1 skipped'],
                'hosts': {'local': 'inspect --format ×2, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10, inspect --format '
                                   't=5 ×2, inspect --format t=10 ×2, inspect --format '
                                   '--type t=5, ps -q --no-trunc t=10, inspect --format '
                                   't=20, inspect --format t=5, restart t=30'},
                'events': ['update_container@local:web', 'wait_healthy@local:web max=30'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'update_all: head rolled back, a dependent not restarted, last step'): {'steps': [{'do': "notify ['local']",
                'out': ['🔄 *1 update* · `local`\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': "group local g1 ['web', 'db']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'fails web', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'restart_fails db',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/1 · `local`\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 0/1 · `local`\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/1 · `local`\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 '
                        'FAILED\n'
                        '   • `db`: Error: restart of db failed',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 '
                        'FAILED\n'
                        '   • `db`: Error: restart of db failed',
                        '*Update Result* · `local`: 2 failed\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 '
                        'FAILED\n'
                        '   • `db`: Error: restart of db failed'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10 ×2, inspect '
                                   '--format --type t=5, ps -q --no-trunc t=10, inspect '
                                   '--format t=20, inspect --format t=5, restart t=30'},
                'events': ['update_container@local:web', 'wait_healthy@local:web max=30'],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'update_all: head rolled back, a dependent not restarted, last step'): {'steps': [{'do': "notify ['local']",
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': "group local g1 ['web', 'db']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'fails web', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'restart_fails db',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/1\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 0/1\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 '
                        'FAILED\n'
                        '   • `db`: Error: restart of db failed',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 '
                        'FAILED\n'
                        '   • `db`: Error: restart of db failed',
                        '*Update Result:* 2 failed\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '🔁 head rollback — dependents kicked: ❌ `web` dependents: 1 '
                        'FAILED\n'
                        '   • `db`: Error: restart of db failed'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10 ×2, inspect '
                                   '--format --type t=5, ps -q --no-trunc t=10, inspect '
                                   '--format t=20, inspect --format t=5, restart t=30'},
                'events': ['update_container@local:web', 'wait_healthy@local:web max=30'],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'queue drain after a group head'): {'steps': [{'do': "group local g1 ['web', 'db']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '🔁 `web` dependents restarted: `db`',
                        '⏳ Updating · 0/1 · `local`\n\n⏳ `db`',
                        '<edit> ⏳ Updating · 1/1 · `local`\n'
                        '\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '*Update Result* · `local`: 1 updated'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10 ×2, inspect --format '
                                   '--type t=5, ps -q --no-trunc t=10, inspect --format '
                                   't=20, inspect --format t=5, restart t=30, inspect '
                                   '--format t=10 ×2, inspect --format t=5 ×2, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web',
                           'wait_healthy@local:web max=30',
                           'wait 5s',
                           'update_container@local:db'],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'queue drain after a group head'): {'steps': [{'do': "group local g1 ['web', 'db']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '🔁 `web` dependents restarted: `db`',
                        '⏳ Updating · 0/1\n\n⏳ `db`',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)\n'
                        '✅ All updates completed.',
                        '*Update Result:* 1 updated\n✅ All updates completed.'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10 ×2, inspect --format '
                                   '--type t=5, ps -q --no-trunc t=10, inspect --format '
                                   't=20, inspect --format t=5, restart t=30, inspect '
                                   '--format t=10 ×2, inspect --format t=5 ×2, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web',
                           'wait_healthy@local:web max=30',
                           'wait 5s',
                           'update_container@local:db'],
                'raised': None}],
     'state': {'pending': [],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── confirm_major ───────────────────────────────────────────────
    # `_cb_confirm_major`: on a thread, `_confirm_major_update`; busy lock
    # still refuses and does not queue (my decision for Q16), with a
    # sentence that says so and that the major still waits. A key whose host
    # the registry does not know (`gone`, and `nas` on a single host)
    # answers 'Unknown host' since Q11b, before anything is looked up;
    # nothing runs and the deferred major stays.
    ('multi', 'confirm_major:web'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'confirm_major:web'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'confirm_major:nas/web'): {'steps': [{'do': 'major nas web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap confirm_major:nas/web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest) @nas: '
                        'updated (stand-in)'],
                'hosts': {'nas': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@nas:web'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'confirm_major:nas/web'): {'steps': [{'do': 'major nas web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap confirm_major:nas/web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '❌ Unknown host `nas`. Managed hosts: `local`'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {'local': ['web']},
               'locked': False}},
    ('multi', 'confirm_major gone host'): {'steps': [{'do': 'major gone web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap confirm_major:gone/web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '❌ Unknown host `gone`. Managed hosts: `local`, `nas`, `dead`, '
                        '`refused`, `flaky`'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {'gone': ['web']},
               'locked': False}},
    ('single', 'confirm_major gone host'): {'steps': [{'do': 'major gone web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap confirm_major:gone/web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '❌ Unknown host `gone`. Managed hosts: `local`'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {'local': ['web']},
               'locked': False}},
    ('multi', 'confirm_major gone host, nothing deferred'): {'steps': [{'do': 'tap confirm_major:gone/web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '❌ Unknown host `gone`. Managed hosts: `local`, `nas`, `dead`, '
                        '`refused`, `flaky`'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'confirm_major gone host, nothing deferred'): {'steps': [{'do': 'tap confirm_major:gone/web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '❌ Unknown host `gone`. Managed hosts: `local`'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'confirm_major none pending'): {'steps': [{'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '⚠️ No pending major update for `web`.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'confirm_major none pending'): {'steps': [{'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '⚠️ No pending major update for `web`.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'confirm_major lock held'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '⚠️ Another update is running, so the major update of `web` did '
                        'not start. It was not queued either and still waits for your '
                        'confirmation — confirm it again once that update is done.  [✅ '
                        'Confirm→confirm_major:web | ❌ Skip→reject_major:web]'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {'local': ['web']},
               'locked': False}},
    ('single', 'confirm_major lock held'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '⚠️ Another update is running, so the major update of `web` did '
                        'not start. It was not queued either and still waits for your '
                        'confirmation — confirm it again once that update is done.  [✅ '
                        'Confirm→confirm_major:web | ❌ Skip→reject_major:web]'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {'local': ['web']},
               'locked': False}},
    ('multi', 'confirm_major lock held, confirmed again from its answer'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '⚠️ Another update is running, so the major update of `web` did '
                        'not start. It was not queued either and still waits for your '
                        'confirmation — confirm it again once that update is done.  [✅ '
                        'Confirm→confirm_major:web | ❌ Skip→reject_major:web]'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'confirm_major lock held, confirmed again from its answer'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '⚠️ Another update is running, so the major update of `web` did '
                        'not start. It was not queued either and still waits for your '
                        'confirmation — confirm it again once that update is done.  [✅ '
                        'Confirm→confirm_major:web | ❌ Skip→reject_major:web]'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'confirm_major:nas/web lock held'): {'steps': [{'do': 'major nas web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:nas/web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '⚠️ Another update is running, so the major update of `web` @nas '
                        'did not start. It was not queued either and still waits for your '
                        'confirmation — confirm it again once that update is done.  [✅ '
                        'Confirm→confirm_major:nas/web | ❌ Skip→reject_major:nas/web]'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {'nas': ['web']},
               'locked': False}},
    ('single', 'confirm_major:nas/web lock held'): {'steps': [{'do': 'major nas web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:nas/web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '❌ Unknown host `nas`. Managed hosts: `local`'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {'local': ['web']},
               'locked': False}},
    # ── /update ─────────────────────────────────────────────────────
    # typed, with the lock held (Q16): no lookup on a host and no
    # `check_all`; the pending entries the pattern names (exactly, or as a
    # glob) on the targeted hosts go to `run_updates` on a thread, which
    # queues them. A name the pending list does not hold answers 'already in
    # progress' as before. Without `@host` it stays local, so nas's `web` is
    # still pending after the release.
    ('multi', '/update web lock held'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /update web',
                'out': ['🕒 `web` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': ['web'],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', '/update web lock held'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /update web',
                'out': ['🕒 `web` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': ['web'],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', '/update web* lock held, then released'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /update web*',
                'out': ['🕒 `web` queued — position 1. It runs when its turn comes.\n'
                        'Only containers already known to have an update were queued. '
                        'Other matches for `web*` were not checked — send `/update web*` '
                        'again once the update is done to check them too.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'release',
                'out': ['⏳ Updating · 0/1 · `local`\n\n⏳ `web`',
                        '<edit> ⏳ Updating · 1/1 · `local`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result* · `local`: 1 updated'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5, '
                                   'inspect --format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', '/update web* lock held, then released'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /update web*',
                'out': ['🕒 `web` queued — position 1. It runs when its turn comes.\n'
                        'Only containers already known to have an update were queued. '
                        'Other matches for `web*` were not checked — send `/update web*` '
                        'again once the update is done to check them too.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'release',
                'out': ['⏳ Updating · 0/1\n\n⏳ `web`',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '✅ All updates completed.',
                        '*Update Result:* 1 updated\n✅ All updates completed.'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5, '
                                   'inspect --format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': [],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', '/update db lock held'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /update db',
                'out': ['⚠️ Update already in progress...'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', '/update db lock held'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /update db',
                'out': ['⚠️ Update already in progress...'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', '/update web @all lock held'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /update web @all',
                'out': ['🕒 Another update is running right now. These wait in the queue '
                        'and run when their turn comes:\n'
                        '• `web` — position 1\n'
                        '• `web @nas` — position 1'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': ['web', 'nas/web'],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', '/update web @all lock held'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /update web @all',
                'out': ['⚠️ Update already in progress...'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── /updateall ──────────────────────────────────────────────────
    # typed, with the lock held (Q16): the same set as the free path (the
    # file, or its `@host` part) goes through `_handle_callback` to
    # `run_updates` and is queued. Without `@host` it is the local host on
    # multi as well.
    ('multi', '/updateall lock held'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /updateall',
                'out': ['<toast> Queued — details in the chat.',
                        '🕒 `web` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': ['web'],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', '/updateall lock held'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /updateall',
                'out': ['<toast> Queued — details in the chat.',
                        '🕒 `web` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': ['web'],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', '/updateall @nas lock held'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /updateall @nas',
                'out': ['<toast> Queued — details in the chat.',
                        '🕒 `web @nas` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': ['nas/web'],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', '/updateall @nas lock held'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /updateall @nas',
                'out': ['`/updateall` updates everything that has an update waiting. It '
                        'takes a host (`@nas`, `@all`) and nothing else — for one '
                        'container use `/update <name>`.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', '/updateall @all lock held, then released'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /updateall @all',
                'out': ['<toast> Queued — details in the chat.',
                        '🕒 Another update is running right now. These wait in the queue '
                        'and run when their turn comes:\n'
                        '• `web` — position 1\n'
                        '• `web @nas` — position 1'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'release',
                'out': ['⏳ Updating · 0/1 · `local`\n\n⏳ `web`',
                        '<edit> ⏳ Updating · 1/1 · `local`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result* · `local`: 1 updated',
                        '⏳ Updating · 0/1 · `nas`\n\n⏳ `web`',
                        '<edit> ⏳ Updating · 1/1 · `nas`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result* · `nas`:\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '✅ All updates completed.',
                        '*Update Result* · `nas`: 1 updated\n✅ All updates completed.'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5, '
                                   'inspect --format, inspect --format t=10',
                          'nas': 'inspect --format t=10 ×2, inspect --format t=5, inspect '
                                 '--format, inspect --format t=10'},
                'events': ['update_container@local:web', 'update_container@nas:web'],
                'raised': None}],
     'state': {'pending': [],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', '/updateall @all lock held, then released'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /updateall @all',
                'out': ['`/updateall` updates everything that has an update waiting. It '
                        'takes a host (`@nas`, `@all`) and nothing else — for one '
                        'container use `/update <name>`.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'release', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── reject_major ────────────────────────────────────────────────
    # `_cb_reject_major` drops the deferred major in that host's store. A
    # key whose host the registry does not know (`gone`, and `nas` on a
    # single host) answers 'Unknown host' since Q11b, like confirm_major:
    # before, `_store_for` handed it the local store, so the local `web`'s
    # deferred major went and the chat said 'skipped'.
    ('multi', 'reject_major:web'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap reject_major:web',
                'out': ['<toast> Skipped major update for web.',
                        '<unbutton>',
                        '⏭ Major update for `web` skipped.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'reject_major:web'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap reject_major:web',
                'out': ['<toast> Skipped major update for web.',
                        '<unbutton>',
                        '⏭ Major update for `web` skipped.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'reject_major:nas/web'): {'steps': [{'do': 'major nas web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap reject_major:nas/web',
                'out': ['<toast> Skipped major update for web.',
                        '<unbutton>',
                        '⏭ Major update for `web` @nas skipped.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'reject_major:nas/web'): {'steps': [{'do': 'major nas web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap reject_major:nas/web',
                'out': ['<toast> Skipped major update for web.',
                        '<unbutton>',
                        '❌ Unknown host `nas`. Managed hosts: `local`'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {'local': ['web']},
               'locked': False}},
    ('multi', 'reject_major gone host'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap reject_major:gone/web',
                'out': ['<toast> Skipped major update for web.',
                        '<unbutton>',
                        '❌ Unknown host `gone`. Managed hosts: `local`, `nas`, `dead`, '
                        '`refused`, `flaky`'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {'local': ['web']},
               'locked': False}},
    ('single', 'reject_major gone host'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap reject_major:gone/web',
                'out': ['<toast> Skipped major update for web.',
                        '<unbutton>',
                        '❌ Unknown host `gone`. Managed hosts: `local`'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {'local': ['web']},
               'locked': False}},
    # ── lifecycle ───────────────────────────────────────────────────
    # `_cb_lifecycle`: local only; a bad split or action is a toast.
    ('multi', 'lifecycle:stop:web'): {'steps': [{'do': 'tap lifecycle:stop:web',
                'out': ['<toast>',
                        '⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 1,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'lifecycle:stop:web'): {'steps': [{'do': 'tap lifecycle:stop:web',
                'out': ['<toast>',
                        '⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 1,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'lifecycle:stop:web confirmed'): {'steps': [{'do': 'tap lifecycle:stop:web',
                'out': ['<toast>',
                        '⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>', '<toast> Running stop…', '🟥 `web` stopped.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'lifecycle:stop:web confirmed'): {'steps': [{'do': 'tap lifecycle:stop:web',
                'out': ['<toast>',
                        '⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>', '<toast> Running stop…', '🟥 `web` stopped.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'lifecycle:stop:web cancelled'): {'steps': [{'do': 'tap lifecycle:stop:web',
                'out': ['<toast>',
                        '⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_cancel:<tok>',
                'out': ['<toast> Cancelled — nothing was changed.', '<unbutton>'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        'That confirmation has expired or was already used — run the '
                        'command again if you still want it.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'lifecycle:stop:web cancelled'): {'steps': [{'do': 'tap lifecycle:stop:web',
                'out': ['<toast>',
                        '⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_cancel:<tok>',
                'out': ['<toast> Cancelled — nothing was changed.', '<unbutton>'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        'That confirmation has expired or was already used — run the '
                        'command again if you still want it.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'lifecycle:stop:web foreign'): {'steps': [{'do': 'tap lifecycle:stop:web',
                'out': ['<toast>',
                        '⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok> 8',
                'out': ['<toast> Only the person who ran the command can confirm it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>', '<toast> Running stop…', '🟥 `web` stopped.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'lifecycle:stop:web foreign'): {'steps': [{'do': 'tap lifecycle:stop:web',
                'out': ['<toast>',
                        '⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok> 8',
                'out': ['<toast> Only the person who ran the command can confirm it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>', '<toast> Running stop…', '🟥 `web` stopped.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'lifecycle:stop:web protected'): {'steps': [{'do': 'type /protect web',
                'out': ['🛡 `web` is now protected from Stop. Restart still works.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.'],
                'hosts': {'local': 'ps -a --format'},
                'events': [],
                'raised': None},
               {'do': 'tap lifecycle:stop:web',
                'out': ['<toast>',
                        '🛡 `web` is protected from Stop. Remove the protection first '
                        '(container detail page in the Web UI, or `/protect web`). Restart '
                        'still works.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'lifecycle:stop:web protected'): {'steps': [{'do': 'type /protect web',
                'out': ['🛡 `web` is now protected from Stop. Restart still works.'],
                'hosts': {'local': 'ps -a --format'},
                'events': [],
                'raised': None},
               {'do': 'tap lifecycle:stop:web',
                'out': ['<toast>',
                        '🛡 `web` is protected from Stop. Remove the protection first '
                        '(container detail page in the Web UI, or `/protect web`). Restart '
                        'still works.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'lifecycle:stop:nosuch'): {'steps': [{'do': 'tap lifecycle:stop:nosuch',
                'out': ['<toast>', 'Container `nosuch` not found.'],
                'hosts': {'local': 'ps -a --format'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'lifecycle:stop:nosuch'): {'steps': [{'do': 'tap lifecycle:stop:nosuch',
                'out': ['<toast>', 'Container `nosuch` not found.'],
                'hosts': {'local': 'ps -a --format'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'lifecycle:restart:web'): {'steps': [{'do': 'tap lifecycle:restart:web',
                'out': ['<unbutton>', '<toast> Running restart…', '🔁 `web` restarted.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, restart -t t=120'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'lifecycle:restart:web'): {'steps': [{'do': 'tap lifecycle:restart:web',
                'out': ['<unbutton>', '<toast> Running restart…', '🔁 `web` restarted.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, restart -t t=120'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'lifecycle:bad:web'): {'steps': [{'do': 'tap lifecycle:bad:web',
                'out': ['<toast> Unknown action'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'lifecycle:bad:web'): {'steps': [{'do': 'tap lifecycle:bad:web',
                'out': ['<toast> Unknown action'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'lifecycle:stop'): {'steps': [{'do': 'tap lifecycle:stop',
                'out': ['<toast> Bad action'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'lifecycle:stop'): {'steps': [{'do': 'tap lifecycle:stop',
                'out': ['<toast> Bad action'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── restart_deps ────────────────────────────────────────────────
    # `_cb_restart_deps`: local group, needs two members; the cascade runs
    # on a thread, under the host's update lock (a busy lock refuses it).
    ('multi', 'restart_deps:<gid>'): {'steps': [{'do': "group local g1 ['web', 'db']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restart_deps:g1',
                'out': ['<toast> Restarting dependents…',
                        '<unbutton>',
                        '🔁 `web` dependents restarted: `db`'],
                'hosts': {'local': 'inspect --format t=10, inspect --format --type t=5, ps '
                                   '-q --no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5, restart t=30'},
                'events': ['wait_healthy@local:web max=5'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'restart_deps:<gid>'): {'steps': [{'do': "group local g1 ['web', 'db']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restart_deps:g1',
                'out': ['<toast> Restarting dependents…',
                        '<unbutton>',
                        '🔁 `web` dependents restarted: `db`'],
                'hosts': {'local': 'inspect --format t=10, inspect --format --type t=5, ps '
                                   '-q --no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5, restart t=30'},
                'events': ['wait_healthy@local:web max=5'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'restart_deps one member'): {'steps': [{'do': "group local g1 ['web']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restart_deps:g1',
                'out': ['<toast> No dependents'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'restart_deps one member'): {'steps': [{'do': "group local g1 ['web']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restart_deps:g1',
                'out': ['<toast> No dependents'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'restart_deps lock held'): {'steps': [{'do': "group local g1 ['web', 'db']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap restart_deps:g1',
                'out': ['<toast> ⏳ Updates in progress — restart dependents refused so it '
                        "can't interfere with a running update. Try again once they "
                        'finish.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': True}},
    ('single', 'restart_deps lock held'): {'steps': [{'do': "group local g1 ['web', 'db']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap restart_deps:g1',
                'out': ['<toast> ⏳ Updates in progress — restart dependents refused so it '
                        "can't interfere with a running update. Try again once they "
                        'finish.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': True}},
    ('multi', 'restart_deps unknown'): {'steps': [{'do': 'tap restart_deps:nosuch',
                'out': ['<toast> No dependents'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'restart_deps unknown'): {'steps': [{'do': 'tap restart_deps:nosuch',
                'out': ['<toast> No dependents'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'restart_deps typed foreign'): {'steps': [{'do': "group local g1 ['web', 'db']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'type /groups g1',
                'out': ['*Group: g1*\n'
                        '🔁 restart-dependents: *on* — updating the head restarts the '
                        'others\n'
                        '\n'
                        '🟢 `web` 👑\n'
                        '🟢 `db`  [🔁 Restart dependents now→restart_deps:g1]'],
                'hosts': {'local': 'ps --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap restart_deps:g1 8',
                'out': ['<toast> Only the person who ran the command can confirm it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restart_deps:g1',
                'out': ['<toast> Restarting dependents…',
                        '<unbutton>',
                        '🔁 `web` dependents restarted: `db`'],
                'hosts': {'local': 'inspect --format t=10, inspect --format --type t=5, ps '
                                   '-q --no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5, restart t=30'},
                'events': ['wait_healthy@local:web max=5'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'restart_deps typed foreign'): {'steps': [{'do': "group local g1 ['web', 'db']",
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'type /groups g1',
                'out': ['*Group: g1*\n'
                        '🔁 restart-dependents: *on* — updating the head restarts the '
                        'others\n'
                        '\n'
                        '🟢 `web` 👑\n'
                        '🟢 `db`  [🔁 Restart dependents now→restart_deps:g1]'],
                'hosts': {'local': 'ps --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap restart_deps:g1 8',
                'out': ['<toast> Only the person who ran the command can confirm it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap restart_deps:g1',
                'out': ['<toast> Restarting dependents…',
                        '<unbutton>',
                        '🔁 `web` dependents restarted: `db`'],
                'hosts': {'local': 'inspect --format t=10, inspect --format --type t=5, ps '
                                   '-q --no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5, restart t=30'},
                'events': ['wait_healthy@local:web max=5'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'lifecycle typed'): {'steps': [{'do': 'type /status web',
                'out': ['🔎 *web* — ✅ running (healthy) · ⏱ ?\n'
                        '\n'
                        '📦 `nginx:1.25`\n'
                        '     `251ad31786ba`\n'
                        '\n'
                        '🔁 unless-stopped\n'
                        '\n'
                        '🔄 *Update available*  [🔁 Restart→lifecycle:restart:web | 🟥 '
                        'Stop→lifecycle:stop:web]',
                        '🔎 *web* @nas — ✅ running (healthy) · ⏱ ?\n'
                        '\n'
                        '📦 `nginx:1.25`\n'
                        '     `251ad31786ba`\n'
                        '\n'
                        '🔁 unless-stopped\n'
                        '\n'
                        '🔄 *Update available*',
                        '🔎 *web* @flaky — ✅ running · ⏱ ?\n'
                        '\n'
                        '📦 `nginx:1.25`\n'
                        '     `251ad31786ba`\n'
                        '\n'
                        '🔁 unless-stopped\n'
                        '\n'
                        '🔄 *Update available*',
                        '⚠️ `dead` unreachable (Docker is not answering) · next try in 60 '
                        's\n'
                        '⚠️ `refused` unreachable (connection refused) · next try in 60 s'],
                'hosts': {'local': 'ps -a --format, inspect t=10, image inspect --format '
                                   't=10, stats --no-stream --format t=20, inspect --size '
                                   '--format t=15, image inspect --format t=15, inspect '
                                   '--format t=10',
                          'nas': 'ps -a --format t=10, inspect t=10, image inspect '
                                 '--format t=10, stats --no-stream --format t=20, inspect '
                                 '--size --format t=15, image inspect --format t=15',
                          'dead': 'ps -a --format t=10',
                          'refused': 'ps -a --format t=10',
                          'flaky': 'ps -a --format t=10, inspect t=10, image inspect '
                                   '--format t=10, stats --no-stream --format t=20, '
                                   'inspect --size --format t=15, image inspect --format '
                                   't=15'},
                'events': [],
                'raised': None},
               {'do': 'tap lifecycle:restart:web',
                'out': ['<unbutton>', '<toast> Running restart…', '🔁 `web` restarted.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, restart -t t=120'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'lifecycle typed'): {'steps': [{'do': 'type /status web',
                'out': ['🔎 *web* — ✅ running (healthy) · ⏱ ?\n'
                        '\n'
                        '📦 `nginx:1.25`\n'
                        '     `251ad31786ba`\n'
                        '\n'
                        '🔁 unless-stopped\n'
                        '\n'
                        '🔄 *Update available*  [🔁 Restart→lifecycle:restart:web | 🟥 '
                        'Stop→lifecycle:stop:web]'],
                'hosts': {'local': 'ps -a --format, inspect t=10, image inspect --format '
                                   't=10, stats --no-stream --format t=20, inspect --size '
                                   '--format t=15, image inspect --format t=15, inspect '
                                   '--format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap lifecycle:restart:web',
                'out': ['<unbutton>', '<toast> Running restart…', '🔁 `web` restarted.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, restart -t t=120'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'lifecycle typed foreign'): {'steps': [{'do': 'type /status web',
                'out': ['🔎 *web* — ✅ running (healthy) · ⏱ ?\n'
                        '\n'
                        '📦 `nginx:1.25`\n'
                        '     `251ad31786ba`\n'
                        '\n'
                        '🔁 unless-stopped\n'
                        '\n'
                        '🔄 *Update available*  [🔁 Restart→lifecycle:restart:web | 🟥 '
                        'Stop→lifecycle:stop:web]',
                        '🔎 *web* @nas — ✅ running (healthy) · ⏱ ?\n'
                        '\n'
                        '📦 `nginx:1.25`\n'
                        '     `251ad31786ba`\n'
                        '\n'
                        '🔁 unless-stopped\n'
                        '\n'
                        '🔄 *Update available*',
                        '🔎 *web* @flaky — ✅ running · ⏱ ?\n'
                        '\n'
                        '📦 `nginx:1.25`\n'
                        '     `251ad31786ba`\n'
                        '\n'
                        '🔁 unless-stopped\n'
                        '\n'
                        '🔄 *Update available*',
                        '⚠️ `dead` unreachable (Docker is not answering) · next try in 60 '
                        's\n'
                        '⚠️ `refused` unreachable (connection refused) · next try in 60 s'],
                'hosts': {'local': 'ps -a --format, inspect t=10, image inspect --format '
                                   't=10, stats --no-stream --format t=20, inspect --size '
                                   '--format t=15, image inspect --format t=15, inspect '
                                   '--format t=10',
                          'nas': 'ps -a --format t=10, inspect t=10, image inspect '
                                 '--format t=10, stats --no-stream --format t=20, inspect '
                                 '--size --format t=15, image inspect --format t=15',
                          'dead': 'ps -a --format t=10',
                          'refused': 'ps -a --format t=10',
                          'flaky': 'ps -a --format t=10, inspect t=10, image inspect '
                                   '--format t=10, stats --no-stream --format t=20, '
                                   'inspect --size --format t=15, image inspect --format '
                                   't=15'},
                'events': [],
                'raised': None},
               {'do': 'tap lifecycle:restart:web 8',
                'out': ['<toast> Only the person who ran the command can confirm it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap lifecycle:restart:web',
                'out': ['<unbutton>', '<toast> Running restart…', '🔁 `web` restarted.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, restart -t t=120'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'lifecycle typed foreign'): {'steps': [{'do': 'type /status web',
                'out': ['🔎 *web* — ✅ running (healthy) · ⏱ ?\n'
                        '\n'
                        '📦 `nginx:1.25`\n'
                        '     `251ad31786ba`\n'
                        '\n'
                        '🔁 unless-stopped\n'
                        '\n'
                        '🔄 *Update available*  [🔁 Restart→lifecycle:restart:web | 🟥 '
                        'Stop→lifecycle:stop:web]'],
                'hosts': {'local': 'ps -a --format, inspect t=10, image inspect --format '
                                   't=10, stats --no-stream --format t=20, inspect --size '
                                   '--format t=15, image inspect --format t=15, inspect '
                                   '--format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap lifecycle:restart:web 8',
                'out': ['<toast> Only the person who ran the command can confirm it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap lifecycle:restart:web',
                'out': ['<unbutton>', '<toast> Running restart…', '🔁 `web` restarted.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, restart -t t=120'},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'lifecycle stop typed foreign'): {'steps': [{'do': 'type /status web',
                'out': ['🔎 *web* — ✅ running (healthy) · ⏱ ?\n'
                        '\n'
                        '📦 `nginx:1.25`\n'
                        '     `251ad31786ba`\n'
                        '\n'
                        '🔁 unless-stopped\n'
                        '\n'
                        '🔄 *Update available*  [🔁 Restart→lifecycle:restart:web | 🟥 '
                        'Stop→lifecycle:stop:web]',
                        '🔎 *web* @nas — ✅ running (healthy) · ⏱ ?\n'
                        '\n'
                        '📦 `nginx:1.25`\n'
                        '     `251ad31786ba`\n'
                        '\n'
                        '🔁 unless-stopped\n'
                        '\n'
                        '🔄 *Update available*',
                        '🔎 *web* @flaky — ✅ running · ⏱ ?\n'
                        '\n'
                        '📦 `nginx:1.25`\n'
                        '     `251ad31786ba`\n'
                        '\n'
                        '🔁 unless-stopped\n'
                        '\n'
                        '🔄 *Update available*',
                        '⚠️ `dead` unreachable (Docker is not answering) · next try in 60 '
                        's\n'
                        '⚠️ `refused` unreachable (connection refused) · next try in 60 s'],
                'hosts': {'local': 'ps -a --format, inspect t=10, image inspect --format '
                                   't=10, stats --no-stream --format t=20, inspect --size '
                                   '--format t=15, image inspect --format t=15, inspect '
                                   '--format t=10',
                          'nas': 'ps -a --format t=10, inspect t=10, image inspect '
                                 '--format t=10, stats --no-stream --format t=20, inspect '
                                 '--size --format t=15, image inspect --format t=15',
                          'dead': 'ps -a --format t=10',
                          'refused': 'ps -a --format t=10',
                          'flaky': 'ps -a --format t=10, inspect t=10, image inspect '
                                   '--format t=10, stats --no-stream --format t=20, '
                                   'inspect --size --format t=15, image inspect --format '
                                   't=15'},
                'events': [],
                'raised': None},
               {'do': 'tap lifecycle:stop:web 8',
                'out': ['<toast> Only the person who ran the command can confirm it.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'lifecycle stop typed foreign'): {'steps': [{'do': 'type /status web',
                'out': ['🔎 *web* — ✅ running (healthy) · ⏱ ?\n'
                        '\n'
                        '📦 `nginx:1.25`\n'
                        '     `251ad31786ba`\n'
                        '\n'
                        '🔁 unless-stopped\n'
                        '\n'
                        '🔄 *Update available*  [🔁 Restart→lifecycle:restart:web | 🟥 '
                        'Stop→lifecycle:stop:web]'],
                'hosts': {'local': 'ps -a --format, inspect t=10, image inspect --format '
                                   't=10, stats --no-stream --format t=20, inspect --size '
                                   '--format t=15, image inspect --format t=15, inspect '
                                   '--format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap lifecycle:stop:web 8',
                'out': ['<toast> Only the person who ran the command can confirm it.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── noop ────────────────────────────────────────────────────────
    # `_cb_noop`: an empty answer, so Telegram's spinner stops without a
    # toast (D10). Nothing else happens.
    ('multi', 'noop'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None},
               {'do': 'tap noop',
                'out': ['<toast>'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'noop'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '✅ All updates completed.'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web'],
                'raised': None},
               {'do': 'tap noop',
                'out': ['<toast>'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': [],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── unknown data ────────────────────────────────────────────────
    # no branch: nothing answers.
    ('multi', 'unknown data'): {'steps': [{'do': 'tap bogus', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'unknown data'): {'steps': [{'do': 'tap bogus', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── full disk ───────────────────────────────────────────────────
    # the write of pending_updates.json or of major_confirmations.json fails
    # with ENOSPC (the `full` step). `run_keys` (a tap, a drained entry)
    # hands the error to its caller, `_remove_from_pending` (`run_updates`,
    # the token form of 'I'll do it manually') returns it: the update's own
    # result goes out as it was, then one sentence about the list, the claim
    # goes back, nothing raises in a thread. `pending_write_failed` when
    # something was updated, `pending_list_unwritten` when nothing was. A
    # confirmed major whose entry could not be taken out is remembered in
    # memory: confirming it again runs nothing and says 'No pending major
    # update'. Before, measured on 5e88f9d: the thread of a tap and of
    # `run_updates` died with OSError (no closing 'Update Result'),
    # `update_skip` raised into the listener, a drained update that
    # succeeded was said as failed, and the second confirmation ran
    # `update_container` again.
    ('multi', 'full disk: update_one:web'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        "⚠️ The updates ran, but I couldn't write my list of pending "
                        'updates in {DATA} (No space left on device). Containers that were '
                        'just updated may still show as pending until the next check. If '
                        'the disk is full, free up space there.'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web',
                           'ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'full disk: update_one:web'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  [✅ web→noop]',
                        '⏳ Updating `web`...',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        "⚠️ The updates ran, but I couldn't write my list of pending "
                        'updates in {DATA} (No space left on device). Containers that were '
                        'just updated may still show as pending until the next check. If '
                        'the disk is full, free up space there.'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5, inspect '
                                   '--format, inspect --format t=10'},
                'events': ['update_container@local:web',
                           'ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'full disk: /update web'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /update web',
                'out': ['🔍 Checking for updates...',
                        '⏳ Updating 1 container(s) matching `web`…\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.',
                        '⏳ Updating · 0/1 · `local`\n\n· `web`',
                        '<edit> ⏳ Updating · 0/1 · `local`\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/1 · `local`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result* · `local`: 1 updated',
                        "⚠️ The updates ran, but I couldn't write my list of pending "
                        'updates in {DATA} (No space left on device). Containers that were '
                        'just updated may still show as pending until the next check. If '
                        'the disk is full, free up space there.'],
                'hosts': {'local': 'ps -a --format, ps --format, inspect --format --type '
                                   't=5, ps -q --no-trunc t=10, inspect --format t=20, '
                                   'inspect --format t=5, inspect t=60, inspect --format '
                                   '×3, inspect --format t=10, inspect --format t=5, '
                                   'inspect --format t=10'},
                'events': ["check_all@local only=['web']",
                           'update_container@local:web',
                           'ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas', 'db@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'full disk: /update web'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /update web',
                'out': ['🔍 Checking for updates...',
                        '⏳ Updating 1 container(s) matching `web`…',
                        '⏳ Updating · 0/1\n\n· `web`',
                        '<edit> ⏳ Updating · 0/1\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result:* 1 updated',
                        "⚠️ The updates ran, but I couldn't write my list of pending "
                        'updates in {DATA} (No space left on device). Containers that were '
                        'just updated may still show as pending until the next check. If '
                        'the disk is full, free up space there.'],
                'hosts': {'local': 'ps -a --format, ps --format, inspect --format --type '
                                   't=5, ps -q --no-trunc t=10, inspect --format t=20, '
                                   'inspect --format t=5, inspect t=60, inspect --format '
                                   '×3, inspect --format t=10, inspect --format t=5, '
                                   'inspect --format t=10'},
                'events': ["check_all@local only=['web']",
                           'update_container@local:web',
                           'ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'db@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'full disk: update_all:<tok>'): {'steps': [{'do': "notify ['local']",
                'out': ['🔄 *1 update* · `local`\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/1 · `local`\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 0/1 · `local`\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/1 · `local`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result* · `local`: 1 updated',
                        "⚠️ The updates ran, but I couldn't write my list of pending "
                        'updates in {DATA} (No space left on device). Containers that were '
                        'just updated may still show as pending until the next check. If '
                        'the disk is full, free up space there.'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10'},
                'events': ['update_container@local:web',
                           'ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas', 'db@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'full disk: update_all:<tok>'): {'steps': [{'do': "notify ['local']",
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_all:<tok>',
                'out': ['<unbutton>',
                        '<toast> Updates are starting...',
                        '⏳ Updating · 0/1\n'
                        '\n'
                        '· [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 0/1\n'
                        '\n'
                        '⏳ [web](https://github.com/example/web/releases/latest)',
                        '<edit> ⏳ Updating · 1/1\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        '*Update Result:* 1 updated',
                        "⚠️ The updates ran, but I couldn't write my list of pending "
                        'updates in {DATA} (No space left on device). Containers that were '
                        'just updated may still show as pending until the next check. If '
                        'the disk is full, free up space there.'],
                'hosts': {'local': 'inspect --format, inspect --format t=10, inspect '
                                   '--format t=5, inspect --format t=10'},
                'events': ['update_container@local:web',
                           'ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'db@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'full disk: update_skip token'): {'steps': [{'do': "notify ['local']",
                'out': ['🔄 *1 update* · `local`\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_skip:1',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.',
                        "⚠️ I couldn't write my list of pending updates in {DATA} (No "
                        'space left on device), so the list stays as it was. If the disk '
                        'is full, free up space there.'],
                'hosts': {},
                'events': ['ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas', 'db@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'full disk: update_skip token'): {'steps': [{'do': "notify ['local']",
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_skip:1',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.',
                        "⚠️ I couldn't write my list of pending updates in {DATA} (No "
                        'space left on device), so the list stays as it was. If the disk '
                        'is full, free up space there.'],
                'hosts': {},
                'events': ['ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'db@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'full disk: update_skip bare'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *2 updates*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?\n'
                        '• [web](https://github.com/example/web/releases/latest) @nas '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web | 🔄 web '
                        '@nas→update_one:nas/web] [🚀 Update all→update_all:1 | ✋ '
                        'Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5',
                          'nas': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_skip',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.',
                        "⚠️ I couldn't write my list of pending updates in {DATA} (No "
                        'space left on device), so the list stays as it was. If the disk '
                        'is full, free up space there.'],
                'hosts': {},
                'events': ['ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'full disk: update_skip bare'): {'steps': [{'do': 'notify None',
                'out': ['🔄 *1 update*\n'
                        '\n'
                        '• [web](https://github.com/example/web/releases/latest) '
                        '(nginx:1.25) 🔖 v1.25.0 → v1.26.0\n'
                        '  📦 ? | 🗓️ Image from ?  [🔄 web→update_one:web] [🚀 Update '
                        'all→update_all:1 | ✋ Manual→update_skip:1]'],
                'hosts': {'local': 'inspect --format t=10, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_skip',
                'out': ['<unbutton>',
                        '<toast> OK, manual.',
                        '👍 Updates will not be performed automatically.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': None,
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'full disk: two queued taps drained'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `web` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` queued — position 2. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'release',
                'out': ['⏳ Updating · 0/2 · `local`\n\n⏳ `web`\n· `db`',
                        '<edit> ⏳ Updating · 1/2 · `local`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '· `db`',
                        "⚠️ The updates ran, but I couldn't write my list of pending "
                        'updates in {DATA} (No space left on device). Containers that were '
                        'just updated may still show as pending until the next check. If '
                        'the disk is full, free up space there.',
                        '<edit> ⏳ Updating · 1/2 · `local`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '⏳ `db`',
                        '<edit> ⏳ Updating · 2/2 · `local`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '*Update Result* · `local`: 2 updated'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5, '
                                   'inspect --format, inspect --format t=10 ×3, inspect '
                                   '--format t=5 ×2, inspect --format, inspect --format '
                                   't=10'},
                'events': ['update_container@local:web',
                           'ENOSPC writing pending_updates.json',
                           'update_container@local:db',
                           'ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas', 'db@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'full disk: two queued taps drained'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `web` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` queued — position 2. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'release',
                'out': ['⏳ Updating · 0/2\n\n⏳ `web`\n· `db`',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '· `db`',
                        "⚠️ The updates ran, but I couldn't write my list of pending "
                        'updates in {DATA} (No space left on device). Containers that were '
                        'just updated may still show as pending until the next check. If '
                        'the disk is full, free up space there.',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '⏳ `db`',
                        '<edit> ⏳ Updating · 2/2\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '*Update Result:* 2 updated'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5, '
                                   'inspect --format, inspect --format t=10 ×3, inspect '
                                   '--format t=5 ×2, inspect --format, inspect --format '
                                   't=10'},
                'events': ['update_container@local:web',
                           'ENOSPC writing pending_updates.json',
                           'update_container@local:db',
                           'ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'db@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'full disk: two queued taps drained, the first one fails'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `web` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` queued — position 2. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'fails web', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'release',
                'out': ['⏳ Updating · 0/2 · `local`\n\n⏳ `web`\n· `db`',
                        '<edit> ⏳ Updating · 1/2 · `local`\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '· `db`',
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)',
                        "⚠️ I couldn't write my list of pending updates in {DATA} (No "
                        'space left on device), so the list stays as it was. If the disk '
                        'is full, free up space there.',
                        '<edit> ⏳ Updating · 1/2 · `local`\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '⏳ `db`',
                        '<edit> ⏳ Updating · 2/2 · `local`\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        "⚠️ The updates ran, but I couldn't write my list of pending "
                        'updates in {DATA} (No space left on device). Containers that were '
                        'just updated may still show as pending until the next check. If '
                        'the disk is full, free up space there.',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '*Update Result* · `local`: 1 updated · 1 failed'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5, '
                                   'inspect --format, inspect --format t=10 ×3, inspect '
                                   '--format t=5 ×2, inspect --format, inspect --format '
                                   't=10'},
                'events': ['update_container@local:web',
                           'ENOSPC writing pending_updates.json',
                           'update_container@local:db',
                           'ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas', 'db@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'full disk: two queued taps drained, the first one fails'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `web` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` queued — position 2. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'fails web', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'release',
                'out': ['⏳ Updating · 0/2\n\n⏳ `web`\n· `db`',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '· `db`',
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)',
                        "⚠️ I couldn't write my list of pending updates in {DATA} (No "
                        'space left on device), so the list stays as it was. If the disk '
                        'is full, free up space there.',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '⏳ `db`',
                        '<edit> ⏳ Updating · 2/2\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        "⚠️ The updates ran, but I couldn't write my list of pending "
                        'updates in {DATA} (No space left on device). Containers that were '
                        'just updated may still show as pending until the next check. If '
                        'the disk is full, free up space there.',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '❌ [web](https://github.com/example/web/releases/latest): pull '
                        'failed (stand-in)\n'
                        '✅ [db](https://hub.docker.com/_/postgres): updated (stand-in)',
                        '*Update Result:* 1 updated · 1 failed'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5, '
                                   'inspect --format, inspect --format t=10 ×3, inspect '
                                   '--format t=5 ×2, inspect --format, inspect --format '
                                   't=10'},
                'events': ['update_container@local:web',
                           'ENOSPC writing pending_updates.json',
                           'update_container@local:db',
                           'ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'db@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'full disk: two queued taps drained, the second one fails'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `web` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` queued — position 2. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'fails db', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'release',
                'out': ['⏳ Updating · 0/2 · `local`\n\n⏳ `web`\n· `db`',
                        '<edit> ⏳ Updating · 1/2 · `local`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '· `db`',
                        "⚠️ The updates ran, but I couldn't write my list of pending "
                        'updates in {DATA} (No space left on device). Containers that were '
                        'just updated may still show as pending until the next check. If '
                        'the disk is full, free up space there.',
                        '<edit> ⏳ Updating · 1/2 · `local`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '⏳ `db`',
                        '<edit> ⏳ Updating · 2/2 · `local`\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '❌ [db](https://hub.docker.com/_/postgres): pull failed (stand-in)',
                        '<edit> *Update Result* · `local`:\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '❌ [db](https://hub.docker.com/_/postgres): pull failed (stand-in)',
                        '*Update Result* · `local`: 1 updated · 1 failed\n'
                        '❌ [db](https://hub.docker.com/_/postgres): pull failed '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5, '
                                   'inspect --format, inspect --format t=10 ×3, inspect '
                                   '--format t=5 ×2, inspect --format, inspect --format '
                                   't=10'},
                'events': ['update_container@local:web',
                           'ENOSPC writing pending_updates.json',
                           'update_container@local:db',
                           'ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas', 'db@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'full disk: two queued taps drained, the second one fails'): {'steps': [{'do': 'add_pending db postgres:16 local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap update_one:web',
                'out': ['<toast> Update web...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `web` queued — position 1. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap update_one:db',
                'out': ['<toast> Update db...',
                        '<api> editMessageReplyMarkup  []',
                        '🕒 `db` queued — position 2. It runs when its turn comes.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'fails db', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'full pending', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'release',
                'out': ['⏳ Updating · 0/2\n\n⏳ `web`\n· `db`',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '· `db`',
                        "⚠️ The updates ran, but I couldn't write my list of pending "
                        'updates in {DATA} (No space left on device). Containers that were '
                        'just updated may still show as pending until the next check. If '
                        'the disk is full, free up space there.',
                        '<edit> ⏳ Updating · 1/2\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '⏳ `db`',
                        '<edit> ⏳ Updating · 2/2\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '❌ [db](https://hub.docker.com/_/postgres): pull failed (stand-in)',
                        '<edit> *Update Result:*\n'
                        '\n'
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)\n'
                        '❌ [db](https://hub.docker.com/_/postgres): pull failed (stand-in)',
                        '*Update Result:* 1 updated · 1 failed\n'
                        '❌ [db](https://hub.docker.com/_/postgres): pull failed '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5, '
                                   'inspect --format, inspect --format t=10 ×3, inspect '
                                   '--format t=5 ×2, inspect --format, inspect --format '
                                   't=10'},
                'events': ['update_container@local:web',
                           'ENOSPC writing pending_updates.json',
                           'update_container@local:db',
                           'ENOSPC writing pending_updates.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'db@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'full disk: confirm_major:web, confirmed again'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full major', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        "⚠️ I couldn't write my list of pending updates in {DATA} (No "
                        'space left on device), so the list stays as it was. If the disk '
                        'is full, free up space there.'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@local:web',
                           'ENOSPC writing major_confirmations.json'],
                'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '⚠️ No pending major update for `web`.'],
                'hosts': {},
                'events': ['ENOSPC writing major_confirmations.json'],
                'raised': None},
               {'do': 'free', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '⚠️ No pending major update for `web`.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '⚠️ No pending major update for `web`.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'full disk: confirm_major:web, confirmed again'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full major', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        "⚠️ I couldn't write my list of pending updates in {DATA} (No "
                        'space left on device), so the list stays as it was. If the disk '
                        'is full, free up space there.'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@local:web',
                           'ENOSPC writing major_confirmations.json'],
                'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '⚠️ No pending major update for `web`.'],
                'hosts': {},
                'events': ['ENOSPC writing major_confirmations.json'],
                'raised': None},
               {'do': 'free', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '⚠️ No pending major update for `web`.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '⚠️ No pending major update for `web`.'],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'full disk: reject_major:web'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full major', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap reject_major:web',
                'out': ['<toast>',
                        "⚠️ I couldn't write my list of pending updates in {DATA} (No "
                        'space left on device), so the list stays as it was. If the disk '
                        'is full, free up space there.'],
                'hosts': {},
                'events': ['ENOSPC writing major_confirmations.json'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {'local': ['web']},
               'locked': False}},
    ('single', 'full disk: reject_major:web'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full major', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap reject_major:web',
                'out': ['<toast>',
                        "⚠️ I couldn't write my list of pending updates in {DATA} (No "
                        'space left on device), so the list stays as it was. If the disk '
                        'is full, free up space there.'],
                'hosts': {},
                'events': ['ENOSPC writing major_confirmations.json'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {'local': ['web']},
               'locked': False}},
    ('multi', 'full disk: major confirmed, stored again, confirmed'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full major', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        "⚠️ I couldn't write my list of pending updates in {DATA} (No "
                        'space left on device), so the list stays as it was. If the disk '
                        'is full, free up space there.'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@local:web',
                           'ENOSPC writing major_confirmations.json'],
                'raised': None},
               {'do': 'free', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'full disk: major confirmed, stored again, confirmed'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full major', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        "⚠️ I couldn't write my list of pending updates in {DATA} (No "
                        'space left on device), so the list stays as it was. If the disk '
                        'is full, free up space there.'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@local:web',
                           'ENOSPC writing major_confirmations.json'],
                'raised': None},
               {'do': 'free', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'full disk: major confirmed, skipped, stored again, confirmed'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full major', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        "⚠️ I couldn't write my list of pending updates in {DATA} (No "
                        'space left on device), so the list stays as it was. If the disk '
                        'is full, free up space there.'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@local:web',
                           'ENOSPC writing major_confirmations.json'],
                'raised': None},
               {'do': 'free', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap reject_major:web',
                'out': ['<toast> Skipped major update for web.',
                        '<unbutton>',
                        '⏭ Major update for `web` skipped.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'full disk: major confirmed, skipped, stored again, confirmed'): {'steps': [{'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'full major', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)',
                        "⚠️ I couldn't write my list of pending updates in {DATA} (No "
                        'space left on device), so the list stays as it was. If the disk '
                        'is full, free up space there.'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@local:web',
                           'ENOSPC writing major_confirmations.json'],
                'raised': None},
               {'do': 'free', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap reject_major:web',
                'out': ['<toast> Skipped major update for web.',
                        '<unbutton>',
                        '⏭ Major update for `web` skipped.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'major local web',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'tap confirm_major:web',
                'out': ['<toast> Confirming major update for web…',
                        '<unbutton>',
                        '✅ [web](https://github.com/example/web/releases/latest): updated '
                        '(stand-in)'],
                'hosts': {'local': 'inspect --format t=10 ×2, inspect --format t=5'},
                'events': ['update_container@local:web'],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    # ── per host ────────────────────────────────────────────────────
    # the lifecycle doors while one host updates: `_cmd_lifecycle`,
    # `_cb_stop_go` and `_cb_lifecycle` hand `lifecycle` the engine's
    # `host_busy`, and its guard asks it for the host of each target. A
    # stop, start or restart is refused (`lifecycle_busy`) on the host that
    # updates and runs on every other; the whole lock (`lock`: the scheduled
    # pass, a self-update) refuses every host. Before, every door passed
    # `update_running`, which is true while any host is held: the rows with
    # `nas` held and a target on local were refused.
    ('multi', 'per host: nas held, /stop web confirmed'): {'steps': [{'do': 'hold nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Running stop…',
                        '🟥 `web` stopped.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None},
               {'do': 'let_go nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'per host: nas held, /stop web confirmed'): {'steps': [{'do': 'hold nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>', '<toast> Running stop…', '🟥 `web` stopped.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None},
               {'do': 'let_go nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'per host: nas held, /stop web @nas'): {'steps': [{'do': 'hold nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /stop web @nas',
                'out': ["⏳ Updates in progress — stop refused so it can't interfere with a "
                        'running update. Try again once they finish. @nas'],
                'hosts': {'local': 'inspect --format --type t=5, ps -q --no-trunc t=10, '
                                   'inspect --format t=20',
                          'nas': 'ps -a --format, inspect --format t=5 ×2'},
                'events': [],
                'raised': None},
               {'do': 'let_go nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'per host: nas held, /stop web @nas'): {'steps': [{'do': 'hold nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /stop web @nas',
                'out': ['Container `web @nas` not found.'],
                'hosts': {'local': 'ps -a --format'},
                'events': [],
                'raised': None},
               {'do': 'let_go nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'per host: local held, /stop web'): {'steps': [{'do': 'hold local', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /stop web',
                'out': ["⏳ Updates in progress — stop refused so it can't interfere with a "
                        'running update. Try again once they finish.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2'},
                'events': [],
                'raised': None},
               {'do': 'let_go local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'per host: local held, /stop web'): {'steps': [{'do': 'hold local', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /stop web',
                'out': ["⏳ Updates in progress — stop refused so it can't interfere with a "
                        'running update. Try again once they finish.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2'},
                'events': [],
                'raised': None},
               {'do': 'let_go local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'per host: local held, /stop web @nas confirmed'): {'steps': [{'do': 'hold local', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /stop web @nas',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'inspect --format --type t=5, ps -q --no-trunc t=10, '
                                   'inspect --format t=20',
                          'nas': 'ps -a --format, inspect --format t=5 ×2, inspect '
                                 '--format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>', '<toast> Running stop…', '🟥 `web` stopped. @nas'],
                'hosts': {'nas': 'ps -a --format, inspect --format t=5, inspect --format '
                                 't=10, inspect --format t=5, stop -t t=90, inspect '
                                 '--format t=5'},
                'events': [],
                'raised': None},
               {'do': 'let_go local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'per host: local held, /stop web @nas confirmed'): {'steps': [{'do': 'hold local', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'type /stop web @nas',
                'out': ['Container `web @nas` not found.'],
                'hosts': {'local': 'ps -a --format'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        'That confirmation has expired or was already used — run the '
                        'command again if you still want it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'let_go local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'per host: /stop web @nas, nas held before the press'): {'steps': [{'do': 'type /stop web @nas',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'inspect --format --type t=5, ps -q --no-trunc t=10, '
                                   'inspect --format t=20',
                          'nas': 'ps -a --format, inspect --format t=5 ×2, inspect '
                                 '--format t=10'},
                'events': [],
                'raised': None},
               {'do': 'hold nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Running stop…',
                        "⏳ Updates in progress — stop refused so it can't interfere with a "
                        'running update. Try again once they finish. @nas'],
                'hosts': {'nas': 'ps -a --format, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'let_go nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'per host: /stop web @nas, nas held before the press'): {'steps': [{'do': 'type /stop web @nas',
                'out': ['Container `web @nas` not found.'],
                'hosts': {'local': 'ps -a --format'},
                'events': [],
                'raised': None},
               {'do': 'hold nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> ⏳',
                        'That confirmation has expired or was already used — run the '
                        'command again if you still want it.'],
                'hosts': {},
                'events': [],
                'raised': None},
               {'do': 'let_go nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'per host: /stop web, nas held before the press'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'hold nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Running stop…',
                        '🟥 `web` stopped.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None},
               {'do': 'let_go nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'per host: /stop web, nas held before the press'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'hold nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>', '<toast> Running stop…', '🟥 `web` stopped.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None},
               {'do': 'let_go nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'per host: /stop web, lock held before the press'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Running stop…',
                        "⏳ Updates in progress — stop refused so it can't interfere with a "
                        'running update. Try again once they finish.\n'
                        '\n'
                        'ℹ️ Local host only — add `@<host>` or `@all` for the others.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'per host: /stop web, lock held before the press'): {'steps': [{'do': 'type /stop web',
                'out': ['⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>',
                        '<toast> Running stop…',
                        "⏳ Updates in progress — stop refused so it can't interfere with a "
                        'running update. Try again once they finish.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5'},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'per host: nas held, lifecycle:restart:web'): {'steps': [{'do': 'hold nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap lifecycle:restart:web',
                'out': ['<unbutton>', '<toast> Running restart…', '🔁 `web` restarted.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, restart -t t=120'},
                'events': [],
                'raised': None},
               {'do': 'let_go nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'per host: nas held, lifecycle:restart:web'): {'steps': [{'do': 'hold nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap lifecycle:restart:web',
                'out': ['<unbutton>', '<toast> Running restart…', '🔁 `web` restarted.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, restart -t t=120'},
                'events': [],
                'raised': None},
               {'do': 'let_go nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'per host: local held, lifecycle:restart:web'): {'steps': [{'do': 'hold local', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap lifecycle:restart:web',
                'out': ['<unbutton>',
                        '<toast> Running restart…',
                        "⏳ Updates in progress — restart refused so it can't interfere "
                        'with a running update. Try again once they finish.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2'},
                'events': [],
                'raised': None},
               {'do': 'let_go local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'per host: local held, lifecycle:restart:web'): {'steps': [{'do': 'hold local', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap lifecycle:restart:web',
                'out': ['<unbutton>',
                        '<toast> Running restart…',
                        "⏳ Updates in progress — restart refused so it can't interfere "
                        'with a running update. Try again once they finish.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2'},
                'events': [],
                'raised': None},
               {'do': 'let_go local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'per host: lock held, lifecycle:restart:web'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap lifecycle:restart:web',
                'out': ['<unbutton>',
                        '<toast> Running restart…',
                        "⏳ Updates in progress — restart refused so it can't interfere "
                        'with a running update. Try again once they finish.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2'},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'per host: lock held, lifecycle:restart:web'): {'steps': [{'do': 'lock', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap lifecycle:restart:web',
                'out': ['<unbutton>',
                        '<toast> Running restart…',
                        "⏳ Updates in progress — restart refused so it can't interfere "
                        'with a running update. Try again once they finish.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2'},
                'events': [],
                'raised': None},
               {'do': 'unlock', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'per host: nas held, lifecycle:stop:web confirmed'): {'steps': [{'do': 'hold nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap lifecycle:stop:web',
                'out': ['<toast>',
                        '⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>', '<toast> Running stop…', '🟥 `web` stopped.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None},
               {'do': 'let_go nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'per host: nas held, lifecycle:stop:web confirmed'): {'steps': [{'do': 'hold nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap lifecycle:stop:web',
                'out': ['<toast>',
                        '⚠ Stop `web`? It stays down until something starts it again.  [🟥 '
                        'Stop→stop_go:<tok> | ✋ Cancel→stop_cancel:<tok>]'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2, inspect --format t=10'},
                'events': [],
                'raised': None},
               {'do': 'tap stop_go:<tok>',
                'out': ['<unbutton>', '<toast> Running stop…', '🟥 `web` stopped.'],
                'hosts': {'local': 'ps -a --format, inspect --format t=5, inspect --format '
                                   't=10, inspect --format t=5, stop -t t=90, inspect '
                                   '--format t=5'},
                'events': [],
                'raised': None},
               {'do': 'let_go nas', 'out': [], 'hosts': {}, 'events': [], 'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('multi', 'per host: local held, lifecycle:stop:web'): {'steps': [{'do': 'hold local', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap lifecycle:stop:web',
                'out': ['<toast>',
                        "⏳ Updates in progress — stop refused so it can't interfere with a "
                        'running update. Try again once they finish.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2'},
                'events': [],
                'raised': None},
               {'do': 'let_go local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local', 'web@nas'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
    ('single', 'per host: local held, lifecycle:stop:web'): {'steps': [{'do': 'hold local', 'out': [], 'hosts': {}, 'events': [], 'raised': None},
               {'do': 'tap lifecycle:stop:web',
                'out': ['<toast>',
                        "⏳ Updates in progress — stop refused so it can't interfere with a "
                        'running update. Try again once they finish.'],
                'hosts': {'local': 'ps -a --format, inspect --format --type t=5, ps -q '
                                   '--no-trunc t=10, inspect --format t=20, inspect '
                                   '--format t=5 ×2'},
                'events': [],
                'raised': None},
               {'do': 'let_go local',
                'out': [],
                'hosts': {},
                'events': [],
                'raised': None}],
     'state': {'pending': ['web@local'],
               'queue': [],
               'stops': 0,
               'restores': 0,
               'majors': {},
               'locked': False}},
}
# ── end of the generated table ──

if __name__ == "__main__":
    sys.exit(main())
