#!/usr/bin/env python3
"""Telegram Bot - handles messages, callbacks, and notifications."""

import collections
import errno
import json
import os
import re
import secrets
import shlex
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
import notify_retry
import retry_after as _ra
from notifiers.base import retryable_status
from errfmt import clip, human
import changelog
import container_info
import selfrestart
import selfupdate
import commands
import confirm
import readouts
from config import allow_list, allow_nobody_text
from broadcast import Broadcast


# ── All bot commands ───────────────────────────────────────────────────
# Declared once, in `commands.COMMANDS`, together with their Discord
# side. This is Telegram's view of it: `(name, picker_desc, help_key,
# detail_key)` per command, in the order the picker and `/help` render
# in. Telegram's `setMyCommands` and `/help` (and `/help <cmd>`, #15)
# both read it, so they update in lockstep.
_BOT_COMMANDS = commands.telegram_view()


#: Telegram rejects anything over 4096 characters. Kept well under it so a
#: BOT_LABEL prefix and a continuation marker still fit.
TELEGRAM_LIMIT = 3900

#: What one Telegram message holds at most.
TELEGRAM_MAX = 4096

#: What Telegram takes as `callback_data`: 1 to 64 bytes (Bot API).
CALLBACK_DATA_MAX = 64


def _fit_keyboard(markup):
    """`markup` without the buttons whose `callback_data` is longer than
    Telegram takes. Telegram's Bot API documents 64 bytes for it, and by
    that documentation one such button gets the message refused; a
    refused send is tried again without Markdown only, with the same
    buttons, so the whole message would be lost over one long container
    name. Read from the documentation and our retry, not seen against
    Telegram itself (pre-tag audit of 3.0, P29). The container stays in
    the text; `/update <name>` reaches it.
    Rows left empty go too. Anything that is not an inline keyboard is
    handed back as it is."""
    try:
        rows = markup.get("inline_keyboard")
        if not isinstance(rows, list):
            return markup
        kept, dropped = [], []
        for row in rows:
            if not isinstance(row, list):
                kept.append(row)
                continue
            fit = []
            for b in row:
                cd = b.get("callback_data") if isinstance(b, dict) else None
                if (isinstance(cd, str)
                        and len(cd.encode("utf-8")) > CALLBACK_DATA_MAX):
                    dropped.append(cd)
                else:
                    fit.append(b)
            if fit:
                kept.append(fit)
        if not dropped:
            return markup
        print(f"Telegram: {len(dropped)} button(s) left out, their data is "
              f"over {CALLBACK_DATA_MAX} bytes: "
              f"{', '.join(d[:80] for d in dropped)}")
        return dict(markup, inline_keyboard=kept)
    except Exception:                                       # noqa: BLE001
        return markup


def _escape_underscores(text):
    """`text` with every `_` outside a `code span` escaped for legacy
    Markdown (`\\_`), where a pair of them is italics."""
    parts = str(text).split("`")
    for i in range(0, len(parts), 2):
        parts[i] = parts[i].replace("_", "\\_")
    return "`".join(parts)


def _literal_settings(text):
    """`text` with the underscore of PULL_TIMEOUT escaped outside code
    spans. The sentence for a pull that timed out names that setting, and
    one unpaired `_` makes legacy Markdown unparsable: the message would
    go out again without any formatting, every link in it raw."""
    parts = str(text).split("`")
    for i in range(0, len(parts), 2):
        parts[i] = parts[i].replace("PULL_TIMEOUT", "PULL\\_TIMEOUT")
    return "`".join(parts)


# ── a batch's status message (UX1) ────────────────────────────────────
# "Update all" and the scheduled batch open one message, edit it as each
# container starts and ends, and close with a short line; see
# `live_status`. The queue drain does the same through the seam
# (`UpdateEngine._drain_on_thread`). Functions of the bot rather than
# methods, so that what drives `run_updates` or `handle_autoupdates` on
# a stand-in needs nothing beyond `t`, `send_message` and `_display_name`.

def batch_status(bot, *, auto=False, progress_key="update_progress",
                 host=None):
    """A `BatchStatus` that speaks in `bot`'s chat. `auto` marks every
    message of it unattended, so quiet hours drop them, as they dropped
    the batch's messages before (`quiet_hours`: dropped, not held for
    later). `host` is the one host it is about, named in its headings
    (UX6); None for several or a single-host install. The opening is one
    attempt and never held (`open_say`); the closing is an ordinary
    send."""
    from live_status import BatchStatus
    return BatchStatus(
        bot, t=bot.t, progress_key=progress_key, auto=auto, host=host,
        say=lambda text: bot.send_message(text, auto=auto),
        open_say=lambda text: bot.send_message(text, auto=auto, once=True))


def batch_step(bot, status, lines, current, waiting, total):
    """Show a batch's progress: `lines` the result lines so far (or
    `(host, lines)` sections, `live_status.shape`), `current` the
    pending entry being updated (or None), `waiting` the entries after
    it, `total` how many the batch has. Under a heading that names the
    host, the names carry no `@host`."""
    try:
        from live_status import strip_host
        host = getattr(status, "host", None)

        def name(u):
            return strip_host(bot._display_name(u), host)
        done = total - len(waiting) - (0 if current is None else 1)
        status.step(lines, None if current is None else name(current),
                    [name(u) for u in waiting], done, total)
    except Exception as e:                                  # noqa: BLE001
        # A status that cannot be shown is no reason to stop the update.
        print(f"Update status could not be shown: {clip(e)}")


def _all_held(bot, updates, checker_on):
    """True when every entry of a manual batch is pinned or excluded now
    (UX8): `held_back` on each, without labels (they need the host, and
    the batch reads them right before each update anyway), on the
    checker its batch will run on (`checker_on(host)`). A function, for
    the stand-in bots that borrow `run_updates`; a question it cannot
    ask, or one that raises, is False, and the batch opens as before."""
    held_back = getattr(getattr(bot, "engine", None), "held_back", None)
    if not updates or not callable(held_back):
        return False
    from container_store import host_key
    pins = {}
    try:
        return all(
            held_back(host_key(pending_host(u), u.get("name")), pins=pins,
                      checker=checker_on(pending_host(u))) is not None
            for u in updates)
    except Exception as e:                                  # noqa: BLE001
        print(f"Pin check before the batch failed: {clip(e)}")
        return False


#: Per thread: the scheduled pass running on it (`auto_pass_begin`,
#: UX6), keyed by bot like the engine's `_DRAIN`.
_AUTO_PASS = threading.local()

#: One scheduled pass over several hosts: its one status message, the
#: result lines of each host so far, how many containers they had.
_AutoPass = collections.namedtuple("_AutoPass", ("sections", "box"))


def _bot_multi(bot):
    """`TelegramBot._multi` for whatever drives the batch: the tests'
    stand-in bots borrow `run_updates` and `handle_autoupdates`."""
    hosts = getattr(bot, "hosts", None)
    return hosts is not None and bool(getattr(hosts, "is_multi", False))


def _job_line(bot, host):
    """"⏳ Running now · `local`: `web`, 1/6, then 5 more." for what a
    batch updates on `host` right now, or None (UX6). A function, for
    the stand-in bots that borrow the answers."""
    words = getattr(getattr(bot, "engine", None), "job_words", None)
    try:
        text = words(host, bot.t) if callable(words) else None
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not say what runs on {host}: {clip(e)}")
        text = None
    return f"⏳ {text}" if text else None


def _auto_pass_of(bot):
    """The scheduled pass `bot` runs on this thread, or None."""
    return (getattr(_AUTO_PASS, "by_bot", None) or {}).get(id(bot))


def _asked_majors(bot, entries, host_of):
    """Of `entries`, the `(host, name)` whose major update waits for its
    confirmation right now (the host's major-pending store). A store
    that cannot be read has none."""
    from update_engine import host_store
    out, names = set(), {}
    for u in entries:
        h = host_of(u)
        if h not in names:
            try:
                get = getattr(host_store(bot, h), "get_pending_major", None)
                names[h] = set(get() or ()) if get is not None else set()
            except Exception:                               # noqa: BLE001
                names[h] = set()
        if u.get("name") in names[h]:
            out.add((h, u["name"]))
    return out


def _still_pending(bot, auto_updates, host_of, asked=()):
    """Of a put-back batch, what is still to do at its second try.

    Between the host's check and this second try other hosts were
    checked, and whoever held the lock then may have updated one of
    these containers. I opened every door that updates: a tap and a
    drained entry (`run_keys`), Telegram's and Discord's "Update all",
    Discord's /update and the Web UI's batch each take what they ran off
    the pending list, so what is still on it is still to do. A confirmed
    major update does not: its entry stays on the list until the next
    check. `asked` is who had a confirmation waiting when the batch was
    put back; one of those whose request is gone was confirmed or
    declined meanwhile, and is left alone.

    A file that is gone says nothing is open: whoever held the lock
    updated everything and its door took the last entry off the list,
    which deletes the file (`pending.remove(..., delete_when_empty)`).
    Returns None when the file is there and gives no list (it cannot be
    read): then nothing says these are still open, and nothing is updated
    on a guess."""
    import pending as _pending
    with _pending.LOCK:
        fresh = _pending.load(bot.config.pending_file)
        gone = fresh is None and not os.path.exists(bot.config.pending_file)
    if gone:
        return []
    if fresh is None:
        return None
    still = {(host_of(e), e.get("name")) for e in fresh
             if isinstance(e, dict)}
    left = [u for u in auto_updates if (host_of(u), u["name"]) in still]
    if asked:
        waiting = _asked_majors(bot, left, host_of)
        left = [u for u in left if (host_of(u), u["name"]) not in asked
                or (host_of(u), u["name"]) in waiting]
    return left


def split_for_telegram(text, limit=TELEGRAM_LIMIT):
    """One message per chunk, each of which renders on its own.

    `send_message` used to hand Telegram whatever it was given. Over the
    limit, Telegram answers `ok: false`, the caller retried once WITHOUT
    Markdown — which does nothing about length — and the failed result was
    returned to nobody. The message simply vanished.

    @LeeNX hit it with three containers rolling back in one run: the
    updates happened, the rollbacks happened, and no notification arrived
    at all (#56). He guessed the cause himself. Splitting lives here rather
    than at the call site because there was already one hand-rolled split
    inside `/status` and the path that produces the LONGEST messages — an
    update report carrying rollback logs — did not have it. One seam, so
    the next caller cannot forget.

    Splits on line boundaries, and carries an open ``` fence across the
    break: a chunk that ends inside a code block would otherwise render as
    literal backticks in one message and swallow the next as code.
    """
    if len(text) <= limit:
        return [text]

    chunks, cur, fence = [], [], False

    def flush():
        if not cur:
            return
        body = "\n".join(cur)
        if fence:
            body += "\n```"
        chunks.append(body)
        cur.clear()

    for line in text.split("\n"):
        # A single line longer than the limit cannot be split on newlines;
        # cut it rather than sending something Telegram will reject.
        while len(line) > limit:
            flush()
            chunks.append(line[:limit])
            line = line[limit:]
        if cur and sum(len(x) + 1 for x in cur) + len(line) > limit:
            was_open = fence
            flush()
            if was_open:
                cur.append("```")
        cur.append(line)
        if line.lstrip().startswith("```"):
            fence = not fence
    flush()
    return [c for c in chunks if c.strip()]


def pending_host(entry):
    """The managed host a pending-update / update dict is about (#7).

    Delegates to `container_store.entry_host` — one definition of the rule
    for the store, the engine and the bot. Kept as a free function here
    (rather than a method) so the orchestration paths can call it with
    whatever kind of `self` they were handed: the bot, the engine, or one
    of the duck-typed stand-ins the tests drive them with.
    """
    from container_store import entry_host
    return entry_host(entry)


def pending_key(entry):
    """`(host, name)` — the identity of one pending-update entry.

    The pending file is a single flat list holding EVERY managed host's
    entries, so this pair, not the name alone, is what removals have to
    match on: two boxes may each run an `nginx`. The rule is
    `pending.key_of`; this name stays for the call sites."""
    import pending as _pending
    return _pending.key_of(entry)


def read_pending(path):
    """`pending_updates.json` as a list. Empty when missing or corrupt —
    the tolerance lives in `pending.read`, shared by every caller."""
    import pending as _pending
    return _pending.read(path)


def _route(method, *extra, falls_through=False):
    """One route of a word in `TelegramBot._TEXT_ROUTES`.

    `method` names the bot method that answers, called as
    `method(text, checker, scheduler, user_id, *values)`, where `extra`
    lists which of the dispatcher's own values follow: "status_targets"
    or "chat_id". A route that `falls_through` returns None once it has
    answered, or (text, status_targets) for the dispatcher to look up and
    answer next; every other route is the whole answer.
    """
    return (method, extra, falls_through)


def _word(bare, arg=None, exact=None):
    """One word of `TelegramBot._TEXT_ROUTES`: the route for the word on
    its own, the route for the word with an argument after it (the bare
    one's when None), and `exact` whole texts that override both. A
    method name stands for `_route(name)`."""
    def as_route(r):
        return _route(r) if isinstance(r, str) else r
    bare = as_route(bare)
    return {"bare": bare,
            "arg": bare if arg is None else as_route(arg),
            "exact": {t: as_route(r) for t, r in (exact or {}).items()}}


def _text_route(table, text):
    """`(word, route)` for a typed `text`: the one lookup `_handle_message`
    makes, and the one the tests ask (scripts/tgroutes.py).

    `word` is the command word (`commands.command_word`), None when the
    text is no command at all; `route` is None when the word is not in
    `table`. An argument is anything but whitespace after the word, so
    `/status ` is the bare `/status`. An `exact` text is matched with each
    run of whitespace read as one space, so `/check\n--dry-run` is
    `/check --dry-run`, and `/restart\n` stays `/restart `, not `/restart`.
    """
    word = commands.command_word(text)
    entry = None if word is None else table.get(word)
    if entry is None:
        return word, None
    text = re.sub(r"\s+", " ", text)
    if text in entry["exact"]:
        return word, entry["exact"][text]
    if len(text.split(maxsplit=1)) > 1:
        return word, entry["arg"]
    return word, entry["bare"]


#: What a command is aimed at, worked out once by the dispatcher from the
#: command's declared targeting (D12, `TelegramBot._word_aim`):
#:
#:   arg                 the argument text with the `@host` token taken
#:                       out — as typed on a single-host install
#:   targets             the ManagedHosts to act on; None on a single
#:                       host (the pseudo-host every command walks) and
#:                       when `error` is set
#:   defaulted_to_local  no host was named and the command stayed on the
#:                       local one; the local-only hint is said then
#:   error               the ready-to-send "unknown host" answer, or None.
#:                       The command sends it where it always did, which
#:                       is not always first: /check and /dryrun say "busy"
#:                       before it while an update holds the lock, /update
#:                       names the host first. That's why the dispatcher
#:                       only hands it over and never sends it itself —
#:                       doing so would turn "busy" into "unknown host".
Aim = collections.namedtuple(
    "Aim", ["arg", "targets", "defaulted_to_local", "error"])


def _waits_for_setup(config):
    """True while the Web UI still waits for its setup code.

    Until a password is set or "no password" is ticked there, no restore
    is taken from a chat: a backup carries the Web UI's password among
    its settings. With the Web UI off (`WEB_UI`, off by default) there
    is nothing to set up and nothing waits. `web_ui.needs_setup_code`
    is the one answer to "set up yet?"; imported at the call, the way
    `main` imports the Web UI only when it is on.
    """
    if not getattr(config, "web_ui", False):
        return False
    from web_ui import needs_setup_code
    return needs_setup_code(config)


class TelegramBot:
    def __init__(self, config, container_store, engine=None, hosts=None):
        self.config = config
        # Every managed host (#7). None on a single-host install — and for
        # every caller that doesn't pass one (tests, older embedders) — in
        # which case NOTHING below routes anywhere: `_multi()` stays False,
        # every command keeps its pre-#7 code path and no reply grows a
        # host label it never had.
        self.hosts = hosts
        # Container CLI seam — the bot's own container reads/lifecycle
        # commands go through it, same as the update core. Self-update is
        # deliberately NOT migrated yet (helper container + sh -c script).
        import container_backend as _cb
        self.backend = _cb.get_backend(config)
        self.store = container_store
        self.running = True
        # Update-orchestration state (the mutex guarding ALL update flows
        # plus the self-update queue and swap-in-flight flags) now lives on
        # a neutral UpdateEngine (v2 groundwork). The bot mirrors it through
        # the `_update_lock` / `update_running` / `_queued_selfupdate` /
        # `_swap_in_flight` properties below so every existing call site —
        # here, the Web UI, the scheduler — keeps working unchanged and,
        # critically, keeps seeing the SAME single Lock object. The
        # `engine=None` fallback builds one so callers/tests that still do
        # `TelegramBot(config, store)` don't break.
        from update_engine import UpdateEngine
        self.engine = engine or UpdateEngine(config, container_store,
                                             hosts=hosts)
        # The engine resolves per-host state the same way the bot does, so
        # it needs the same registry. main.py passes it at construction;
        # this covers embedders that built the engine before the registry
        # existed. Never overwrites a registry the engine already has.
        if hosts is not None and getattr(self.engine, "hosts", None) is None:
            self.engine.hosts = hosts
        # Per-notification snapshots of the "Updates Available" container
        # list, keyed by a short token carried in the "Update all"
        # button's callback_data (v1.23.3). Before this, "Update all"
        # carried no reference to WHICH notification it came from — it
        # just re-read the global pending_updates.json at click time. So
        # tapping "Update all" on yesterday's notification (which showed
        # one container) updated whatever the latest check had since
        # written to pending (e.g. five containers). Reported by
        # @famewolf in #2. Capped FIFO so the dict can't grow unbounded.
        self._reset_snapshots()
        self.notifier = None  # Set by main.py after init
        #: The all-channel seam (`broadcast.Broadcast`), set by
        #: main.py so both front ends share one. `announce()` builds
        #: a local one when nothing wired it up.
        self.broadcast = None
        #: The self-update context (`selfupdate.Context`), set by
        #: main.py so both front ends drive one machine.
        self.selfupdate_ctx = None
        # Container repo/changelog link resolution (#52) — a neutral,
        # Telegram-agnostic module so the Web UI (and, in v2, Discord)
        # resolve links through the same code instead of reaching into
        # the bot's privates. Store supplies the manual /setlink override;
        # config lets it lazily build a label reader when a call site has
        # no checker in scope.
        # Share the engine's single LinkResolver (built in UpdateEngine
        # __init__) instead of constructing a second one: the bot's direct
        # link calls and the engine's _enrich_with_source_url then resolve
        # through the SAME instance. It's the same `LinkResolver(store,
        # config)` shape as before, so this is behaviour-preserving.
        self.link_resolver = self.engine.link_resolver
        # Same reason as the engine's registry above: a resolver built
        # before the registry existed would read every container's labels
        # on the local machine (#7).
        if hosts is not None and getattr(self.link_resolver, "hosts", None) is None:
            self.link_resolver.hosts = hosts
        from i18n import get_translator
        self.t = get_translator(config.language)

    # ── Update-orchestration state, mirrored from the engine ───────────
    # These four properties keep every existing call site (this file, the
    # Web UI, the scheduler) working unchanged while the real state lives
    # on `self.engine`. The lock and `update_running` are read-only views;
    # the two flags need setters because the self-update paths assign them
    # (queued at :1681, cleared at :1730; swap flag set at :2074).
    @property
    def _update_lock(self):
        return self.engine._update_lock

    @property
    def update_running(self):
        """True while any update flow holds the lock. Read-only view kept
        for the /check race-guard and any external callers."""
        return self.engine.update_running

    @property
    def _queued_selfupdate(self):
        return self.engine._queued_selfupdate

    @_queued_selfupdate.setter
    def _queued_selfupdate(self, value):
        self.engine._queued_selfupdate = value

    @property
    def _swap_in_flight(self):
        return self.engine._swap_in_flight

    @_swap_in_flight.setter
    def _swap_in_flight(self, value):
        self.engine._swap_in_flight = value

    # Notifier lives on the engine now (the moved _process_update_batch reads
    # it there), but bot methods still standing (_run_single_update,
    # _confirm_major_update, …) and main.py's `bot.notifier = Notifier(config)`
    # keep using self.notifier — so mirror it both ways, same as the flags.
    @property
    def notifier(self):
        return self.engine.notifier

    @notifier.setter
    def notifier(self, value):
        self.engine.notifier = value

    @property
    def enabled(self):
        """True when both BOT_TOKEN and CHAT_ID are configured. When False,
        send_message / api_call / listen are no-ops — Docksentry runs
        headless (Web UI + Discord/Webhook only)."""
        return bool(self.config.bot_token and self.config.chat_id)

    # ── supergroup migration ────────────────────────────────────────────
    # When a Telegram group is upgraded to a supergroup, its id changes
    # from -123456 to -100123456 and the old one stops working — for
    # sending AND for receiving, because incoming messages then carry the
    # new id and no longer match CHAT_ID. Everything goes quiet at once:
    # notifications are refused, commands are ignored.
    #
    # Telegram tells us, and we were throwing it away. The 400 body is
    #
    #   {"ok": false, "error_code": 400,
    #    "description": "Bad Request: group chat was upgraded to a
    #                    supergroup chat",
    #    "parameters": {"migrate_to_chat_id": -1001234567890}}
    #
    # and we printed the description and dropped the `parameters`. So we
    # had the new id in hand, said nothing about it, and carried on
    # failing (@famewolf, #2 — four of these lines in his log, with the
    # answer sitting inside them).

    def _effective_chat_id(self):
        """The chat we actually talk to: the migrated id once we know it."""
        return getattr(self, "_migrated_chat_id", None) or self.config.chat_id

    def _note_migration(self, body):
        """Pick the new chat id out of a Telegram error body, once.

        Returns it when it is new to us, else None. Kept in memory only
        and deliberately not written to settings.json: a saved value
        outranks the environment, so persisting it would fix today's
        problem by planting the trap where a corrected `CHAT_ID` in the
        compose file is silently ignored (#53, and again with
        WEB_PASSWORD). Better to keep working and keep saying so.
        """
        # Followed at most once per process. A supergroup cannot be
        # upgraded again, so a second one would mean something we do not
        # understand — and `api_call` retries on the back of this, so
        # "at most once" is also what keeps that from recursing.
        if getattr(self, "_migrated_chat_id", None):
            return None
        try:
            new_id = (body or {}).get("parameters", {}).get("migrate_to_chat_id")
        except AttributeError:
            return None
        if not new_id:
            return None
        new_id = str(new_id)
        if new_id == str(self.config.chat_id):
            return None
        self._migrated_chat_id = new_id
        self._migration_notice_pending = True
        print(
            f"Telegram: this group was upgraded to a supergroup, so "
            f"CHAT_ID={self.config.chat_id} no longer exists. Its new id is "
            f"{new_id}. Using that for now, but nothing else will: set "
            f"CHAT_ID={new_id} (Settings › Telegram, or your compose file), "
            f"otherwise every restart has to rediscover this.")
        return new_id

    def stop(self):
        self.running = False


    def _own_container_meta(self):
        """Return (own_name, own_image) for the running Docksentry
        container, or (None, None) when we can't figure it out (HOSTNAME
        env unset, docker inspect fails, …). Cached after first call —
        the answer doesn't change at runtime."""
        if hasattr(self, "_cached_own_meta"):
            return self._cached_own_meta
        # Robust self-resolution (#41) — works where $HOSTNAME isn't a
        # directly inspect-resolvable reference (e.g. QNAP Container Station).
        from update_checker import UpdateChecker as _UC
        cfg = _UC.inspect_self()
        if not cfg:
            self._cached_own_meta = (None, None)
            return self._cached_own_meta
        name = (cfg.get("Name", "") or "").lstrip("/")
        image = cfg.get("Config", {}).get("Image", "") or ""
        self._cached_own_meta = (name, image)
        return self._cached_own_meta

    def _github_md_to_telegram(self, text):
        """Adapt GitHub-flavored Markdown for Telegram's classic Markdown
        parser. Mostly: GitHub `**bold**` collides with Telegram's
        `*bold*` (Telegram chokes on `**`), and Markdown headings aren't
        a Telegram concept. We also strip image-style `![alt](url)`
        embeds since Telegram won't inline them anyway."""
        import re
        # Heading levels → just bold (Telegram has no heading concept)
        text = re.sub(r"^#{1,6}\s+(.+)$", r"*\1*", text, flags=re.MULTILINE)
        # GitHub bold → Telegram bold
        text = re.sub(r"\*\*([^*\n]+)\*\*", r"*\1*", text)
        # Strip stray "![alt](url)" image embeds
        text = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text)
        return text

    def _probe_migration_once(self):
        """Ask Telegram whether our configured chat still exists. Once.

        `getChat` on a group that has been upgraded fails with the same
        400 that carries `migrate_to_chat_id`, so this reuses the whole
        detection path in `api_call` rather than duplicating it. Returns
        the new id if there was one, else None.

        Once per boot, and only ever from the rejection branch: on a
        correctly configured instance this never runs at all.
        """
        if getattr(self, "_migration_probed", False):
            return None
        self._migration_probed = True
        self.api_call("getChat", {"chat_id": self.config.chat_id})
        return getattr(self, "_migrated_chat_id", None)

    def _warn_rejected_once(self, reason, message):
        """Say WHY commands are being ignored — once per reason, per boot.

        Both rejections in `_check_auth` were silent unless debug was on,
        and silence there produces a very specific dead end: the bot
        starts, announces itself, registers its command list, and then
        answers nothing at all, with a clean log. @famewolf spent an
        evening on exactly that after an upgrade, and the only way to find
        out was a setting he had no reason to suspect.

        Once per reason, because the original silence was not arbitrary:
        in a shared group, drive-by messages from people who are not on
        the allow-list are normal and logging each one would bury the
        useful lines. One line per boot says the thing and then gets out
        of the way.

        Log only, never a reply into the chat. Answering an unauthorised
        chat would confirm the bot is there and say which server it
        watches, which is the whole point of refusing in the first place.
        """
        seen = getattr(self, "_rejection_warned", None)
        if seen is None:
            seen = self._rejection_warned = set()
        if reason in seen:
            return
        seen.add(reason)
        print(f"Telegram: {message}")

    def _check_auth(self, chat_id, user_id, kind="message"):
        """Authorize an incoming Telegram message or callback.

        Two layers, in order:

        1. **Chat-origin match.** The incoming `chat.id` must equal the
           configured `CHAT_ID`. This is the right field to compare —
           in a 1:1 chat `chat.id == user.id`, in a group `chat.id` is
           the (negative) group ID. Comparing `from.id` (the previous
           behaviour) silently broke every group / topic setup because
           `from.id` is the *clicker's* personal user ID, never the
           group ID. Reported by @jayjay3108 in #2.

        2. **Optional user whitelist.** If `TELEGRAM_ALLOWED_USERS` is
           set, the sender's `from.id` must be in that list. Lets you
           use a group chat while restricting control to a handful of
           members.

        Returns True on success. On failure, logs the reason when
        debug mode is on (so users can self-diagnose) and returns
        False — silent in non-debug to avoid log spam from drive-by
        messages in shared groups.
        """
        chat_id = str(chat_id) if chat_id is not None else ""
        user_id = str(user_id) if user_id is not None else ""

        if chat_id != str(self._effective_chat_id()):
            # Before refusing, find out whether the chat simply changed its
            # id under us. A bot that only listens never sends, so it would
            # otherwise never meet the 400 that carries the new id — and
            # would sit there ignoring its own group forever. One probe per
            # boot, on the first rejection only.
            if self._probe_migration_once() == chat_id:
                return self._check_auth(chat_id, user_id, kind)
            if self.config.debug:
                print(f"Auth fail ({kind}): chat.id={chat_id} ≠ CHAT_ID={self.config.chat_id} (from user {user_id})")
            self._warn_rejected_once(
                "chat",
                f"Ignoring commands from chat {chat_id}: it does not match "
                f"CHAT_ID={self.config.chat_id}. If the bot answers nothing, "
                f"this is why — set CHAT_ID to {chat_id} if that is the chat "
                f"you meant. (Said once; further ones are silent.)")
            return False

        # Normalize: env may give us a list, persistent storage may also
        # give us a list of strings or numbers depending on JSON-roundtrip.
        # A value without a usable entry lets nobody in (config.allow_list).
        allowed_strs, _why = allow_list(self.config.telegram_allowed_users)
        if _why:
            if self.config.debug:
                print(f"Auth fail ({kind}): user {user_id}: "
                      f"TELEGRAM_ALLOWED_USERS {_why}")
            self._warn_rejected_once(
                "allowlist",
                "Ignoring every command: "
                + allow_nobody_text("telegram_allowed_users", _why,
                                    self.config)
                + " (Said once; further ones are silent.)")
            return False
        if allowed_strs and user_id not in allowed_strs:
            if self.config.debug:
                print(f"Auth fail ({kind}): user {user_id} not in TELEGRAM_ALLOWED_USERS={allowed_strs}")
            self._warn_rejected_once(
                "user",
                f"Ignoring commands from user {user_id}: not in "
                f"TELEGRAM_ALLOWED_USERS ({len(allowed_strs)} entry/entries). "
                f"If the bot answers nothing, this is why — add {user_id}, or "
                f"clear the setting to allow everyone in the chat. Note it is "
                f"a persistent setting, so a value in /data/settings.json "
                f"overrules your compose file. (Said once; further ones are "
                f"silent.)")
            return False

        return True

    # Thin wrappers around ContainerStore — kept for backwards compatibility
    # with internal call sites in this file. They read the store WHOLE, i.e.
    # every managed host's keys at once, which is what the two remaining
    # callers want (the `/settings` dump and the `/status` counters, both of
    # which are about the instance rather than about one host). Anything
    # acting on a container must go through `self._store_for(host)` instead
    # — writing through these was the #7 state-collision bug.
    def _get_pinned(self):
        return self.store.get_pinned()

    def _save_pinned(self, pinned):
        self.store.save_pinned(pinned)

    def _get_autoupdate(self):
        return self.store.get_autoupdate()

    def _save_autoupdate(self, containers):
        self.store.save_autoupdate(containers)

    def _is_protected(self, name, checker, store=None):
        """True if `name` is protected from /stop — asked here only so a
        Stop button is never offered for a stop that would be refused.
        The rule itself is `lifecycle.is_protected`, shared with Discord.

        `store` is the state view of the host `name` lives on (#7);
        omitted it is this instance's own — i.e. the local host."""
        import lifecycle
        return lifecycle.is_protected(
            name, checker, store if store is not None else self.store)

    @staticmethod
    def _help_alias(text):
        """`/cmd -?` → `/help cmd` (#15, @LeeNX). Returns text unchanged
        unless `-?` is the sole argument to a slash command, so a single
        /help code path serves both forms."""
        if text.startswith("/") and text.split()[1:] == ["-?"]:
            return "/help " + text.split()[0].lstrip("/")
        return text

    # `_lifecycle_action` lived here. Discord had its own copy of the same
    # three refusals and the same two CLI calls, worded just differently
    # enough that a busy update refused a stop in two different sentences
    # depending on which app you had open. Both call `lifecycle.act` now.
    def _resolve_container(self, partial, include_stopped=True, backend=None):
        """Resolve a partial container name. Returns (full_name, error_msg).

        Looks at `docker ps -a` by default (running + stopped) — almost
        every partial-name lookup in the bot wants this. `/logs` of a
        stopped container shows you why it died; `/status` of a stopped
        container shows you its state; `/start` only makes sense for
        stopped ones. Originally we defaulted to running-only on the
        theory that surfacing dead containers in pickers would confuse
        users — but @famewolf's #25 made it clear that the opposite
        was true: confining the resolver to running containers was the
        thing that confused users, since "not found" doesn't
        distinguish absent from stopped.

        Filters out `_old`-suffix containers (our internal rollback
        leftovers from failed updates) so they never surface in the
        picker. Specific callers that genuinely need running-only can
        opt out via `include_stopped=False`.

        `backend` picks the host to look on (#7); default is the local one.

        Only `/changelog <name>` still comes here, and it only ever looks
        at the local host. Everything that looks across hosts goes through
        `container_flags.find_on_hosts`, which tells a host that did not
        answer from one that has no such container — this one cannot: a
        refused SSH exits non-zero with nothing on stdout and reads as
        "not found", and a dead host's timeout raises straight through.
        """
        # argv without the CLI name — the backend prepends it, so the
        # "-a" insert index shifts down by one accordingly.
        cmd = ["ps", "--format", "{{.Names}}"]
        if include_stopped:
            cmd.insert(1, "-a")
        result = (backend or self.backend).run(cmd)
        all_names = [
            n.strip() for n in result.stdout.strip().split("\n")
            if n.strip() and not n.strip().endswith("_old")
        ]

        # Exact match first
        if partial in all_names:
            return partial, None

        # Partial match (starts with)
        matches = [n for n in all_names if n.lower().startswith(partial.lower())]
        if len(matches) == 1:
            return matches[0], None
        elif len(matches) > 1:
            return None, self.t("resolve_multiple", names=", ".join(f"`{m}`" for m in matches))
        else:
            return None, self.t("resolve_not_found", name=partial)

    @staticmethod
    def _is_glob(s):
        """True if `s` looks like a glob pattern (vs. a plain/partial name)."""
        import lifecycle
        return lifecycle.is_glob(s)

    def _select_containers(self, arg, backend=None, host=None, read=False):
        """Resolve a /check or /update argument to a list of container names.
        Glob (`*?[`) → all matches; plain → single partial-resolved name.
        Returns (names, error_msg, unreachable): error_msg is None on
        success (#40); `unreachable` is the `container_flags.Unreachable`
        of a host that did not answer the lookup, else None.
        `host` is the host asked (None on a single-host install) and
        `backend` its backend; default is the local one (#7).

        A plain name and a glob both go through `find_on_hosts`, so a
        dead or refused host is said to be unreachable instead of raising
        its timeout through the dispatch or reading as "not found" or "no
        containers match" (W4).

        `read=True` is /check's lookup (W7): a remote host gets the short
        probe and a host found dead a moment ago is not asked again.
        /update leaves it False: a write always asks."""
        import container_flags
        found = container_flags.find_on_hosts(
            [host], backend_for=lambda _h: backend or self.backend,
            arg=arg, use_cache=read, remote_timeout=10 if read else None,
            t=self.t)
        if found.unreachable:
            return [], None, found.unreachable[0]
        if found.found:
            return list(found.found[0][1]), None, None
        err = found.first_error
        return [], self.t(err.key, **err.params), None

    def _pending_matching(self, arg, targets):
        """The pending entries a typed `/update <arg>` means, read off
        the pending file alone: no host is asked. `targets` as
        `aim.targets` carries them (None: the local host). A glob
        matches through `lifecycle.glob_filter`, as the lookups on a free
        lock do (case-insensitively); a plain name only exactly — the prefix match `_select_containers` does
        needs the host's container list, and a guess against the pending
        list alone could pick another container than the free path
        would."""
        import lifecycle
        import pending as _pending
        from container_store import LOCAL_HOST
        hosts = ([h.name for h in targets] if targets is not None
                 else [LOCAL_HOST])
        entries = _pending.entries_for(
            _pending.read(self.config.pending_file), hosts)
        if lifecycle.is_glob(arg):
            hit = set(lifecycle.glob_filter(
                arg, [e.get("name") or "" for e in entries]))
            return [e for e in entries if (e.get("name") or "") in hit]
        return [e for e in entries if e.get("name") == arg]

    def _dead_line(self, host, error, key="host_dead", retry_in=None):
        """The one sentence for a host that did not answer (UX5): its
        name, why in a few words, and when a read asks it again. A read
        that took the dead-host memory passes `retry_in` None and the
        memory says how long it still skips the host; a write passes 0,
        because it asked anyway and marked nobody — it answers like a
        fresh one (W7). The CLI's words go to the log
        (`hosts.dead_words`)."""
        import hosts as hostslib
        if retry_in is None:
            dead = hostslib.remembered_dead(host)
            retry_in = dead[1] if dead else 0
        return hostslib.dead_words(host, error, self.t, key=key,
                                   retry_in=retry_in)

    def _lookup_tail(self, found_any, first_err, unreachable):
        """The message that closes a name lookup across hosts, or None.

        Each host that did not answer gets its own line (its SSH hint
        underneath, when hostdiag has one). When nothing was found on
        the hosts that did answer, their "not found" leads, so a miss
        never stands alone while a host nobody could ask may have had
        the container all along."""
        lines = [] if found_any or not first_err else [first_err]
        for gone in unreachable:
            lines.append(self._dead_line(gone.host, gone.raw or gone.error,
                                         retry_in=gone.retry_in)
                         + ("\n" + gone.hint if gone.hint else ""))
        return "\n".join(lines) or None

    # ── Multi-host command targeting (#7) ──────────────────────────────
    # One instance, N hosts: a command may be aimed at one of them with a
    # trailing `@name`, at all of them with `@all`, or at neither — in
    # which case the DEFAULT depends on what the command does. Reads
    # (/check, /status, /updates) look at every managed host; writes
    # (/update, /start, /stop, /restart) act on the local one only.
    # Looking around everywhere is convenient; changing things everywhere
    # by accident is not.
    #
    # All of it is inert on a single-host install: `_multi()` is False
    # whenever no registry was handed to the bot or the registry holds
    # only the local host, and then `_aim` hands back an Aim with
    # `targets=None`, which every call site walks as the single pseudo-host
    # `None` → the bot's own backend/checker and an empty host tag. Same
    # calls, same order, same text as before #7.

    def _multi(self):
        """True once more than the local host is managed."""
        return self.hosts is not None and self.hosts.is_multi

    def _aim(self, mode, arg_text):
        """Which hosts a command with targeting `mode` (TARGET_MODES in
        container_flags) acts on, for its argument text. Returns an `Aim`:

          * `arg` — the arguments with the `@host` token removed,
          * `targets` — the `ManagedHost`s to act on, or **None** on a
            single-host install (nothing to route; callers keep their
            pre-#7 path and their output verbatim),
          * `defaulted_to_local` — no host named, and the mode keeps the
            command on the local host,
          * `error` — a ready-to-send message when the name is unknown.
            The caller sends it and does nothing else: silently falling
            back to "all" or to local would act on the wrong box.

        The rule is the core's (`container_flags.targets_for`); this
        method only parses the `@host` token and renders the answer.
        """
        # Single-host first, before any parsing: the `@host` token stays
        # in the text untouched, so these installs keep their pre-#7 path
        # and their output verbatim.
        if not self._multi():
            return Aim(arg_text, None, False, None)
        import container_flags
        from hosts import split_host_target
        cleaned, target = split_host_target(arg_text)
        listing = not cleaned.strip()
        targets, fatal = container_flags.targets_for(
            mode, self.hosts, target, listing=listing)
        if fatal is not None:
            return Aim(cleaned, None, False, self.t(fatal.key, **fatal.params))
        return Aim(cleaned, targets,
                   target is None and container_flags.stays_local(
                       mode, listing), None)

    def _resolve_targets(self, arg_text, *, write):
        """`(cleaned_text, targets, error)` of `_aim` for a plain read or
        write — for the callers outside the dispatcher (the stop button,
        which re-resolves what was typed when the question was asked)."""
        aim = self._aim("write" if write else "read", arg_text)
        return aim.arg, aim.targets, aim.error

    def _word_aim(self, word, text):
        """The `Aim` the dispatcher hands the command `word` typed as
        `text` (D12), by the command's declared targeting — None for a
        command that picks no host. The argument is everything after the
        word, stripped at both ends. Most commands read it that way
        before D12; /logs (`" ".join(parts[1:])`) and /audit (unstripped
        `parts[1]`) did not, but both only look at `arg.split()[0]` and
        `not arg`, and T2's tab and double-space rows came out byte-equal."""
        spec = commands.for_word(word)
        if spec is None or spec.targeting == "none":
            return None
        parts = text.split(maxsplit=1)
        return self._aim(spec.targeting,
                         parts[1].strip() if len(parts) > 1 else "")

    def _reset_snapshots(self):
        """Empty snapshot store with a fresh run prefix. The counter
        starts at 1 on every start, so the prefix is what keeps a token
        from a message sent before a restart from naming a different
        message after it. It is 16 bits: one chance in 65536 per restart
        that an old token still fits."""
        self._update_snapshots = {}
        self._snapshot_seq = 0
        self._snapshot_boot = secrets.token_hex(2)

    def _local_hint(self, aim):
        """The local-only hint (`_host_hint`) for an `Aim`: said when the
        command stayed on the local host because no host was named."""
        return ("\n\n" + self.t("host_local_only_hint")
                if aim.defaulted_to_local else "")

    def _host_hint(self, arg_text):
        """The line appended to a *write* command's reply when it defaulted
        to the local host — otherwise "act on everything" would be a rule
        people only discover by not finding it. Empty on a single-host
        install and whenever the user did aim explicitly, so the only
        people who ever see it are the ones it can help."""
        if not self._multi():
            return ""
        from hosts import split_host_target
        _, target = split_host_target(arg_text)
        return "" if target else "\n\n" + self.t("host_local_only_hint")

    def _emit(self, outcome, hint=""):
        """A core Outcome as Telegram messages — one per reply.

        The other half of the split: Discord joins the same Outcome into
        one clipped blob because an interaction is one editable answer,
        and Telegram sends them as they come because a chat is a stream.
        Same facts, same wording, different shape (#63).
        """
        if outcome.fatal is not None:
            self.send_message(self.t(outcome.fatal.key,
                                     **outcome.fatal.params) + hint)
            return
        import hosts as hostslib
        if getattr(outcome, "grouped", False):
            lines = []
            for r in outcome.replies:
                if getattr(r, "lost", None) is not None:
                    lines.append(hostslib.dead_words(r.host, r.lost, self.t))
                    continue
                tag = self._host_tag(r.host) if r.host is not None else ""
                lines.append((self.t(r.key, **r.params) if r.key
                              else r.text) + tag)
            if lines:
                self.send_message("\n".join(lines) + hint)
            return
        for r in outcome.replies:
            if getattr(r, "lost", None) is not None:
                # The host did not list its containers (UX5): the one
                # sentence, which names it; the CLI's words go to the log.
                self.send_message(
                    hostslib.dead_words(r.host, r.lost, self.t) + hint)
                continue
            tag = self._host_tag(r.host) if r.host is not None else ""
            body = self.t(r.key, **r.params) if r.key else r.text
            if r.items:
                import container_flags as _cf
                rows = [_cf.item_parts(i) for i in r.items]
                body += "\n" + "\n".join(
                    f"• `{n}`{tag}" + (f": {d}" if d else "")
                    for n, d in rows)
                self.send_message(body + hint)
                continue
            self.send_message(body + tag + hint)

    def _backend_for(self, host):
        """Backend to act through for `host`. The local host keeps the bot's
        own object, so nothing about the local code path changes."""
        return self.backend if (host is None or host.is_local) else host.backend

    def _checker_for(self, host, checker):
        """Checker for `host` — the caller's own for the local host."""
        return checker if (host is None or host.is_local) else host.checker

    def _host_by_name(self, name):
        """The `ManagedHost` called `name`, or None. Also None whenever a
        single host is managed — which is exactly the value `_backend_for`
        / `_checker_for` / `_store_for` treat as "the local, unchanged
        path", so callback payloads resolve to pre-#7 behaviour there."""
        if not self._multi():
            return None
        return self.hosts.get(name)

    def _store_for(self, host):
        """Container state (pins, auto-update, cooldowns, groups, notes,
        links, windows, deferred majors) scoped to `host` — the third
        member of the `_backend_for` / `_checker_for` family, and the one
        that was missing: without it every command wrote one host's flag
        into every host's list at once.

        `host` may be a `ManagedHost`, a host name, or None for the local
        one. On a single-host install this is the raw store, unchanged and
        unprefixed — see `update_engine.host_store`."""
        from update_engine import host_store
        return host_store(self, host)

    @staticmethod
    def _host_tag(host):
        """` @nas` for a remote host, empty for the local one — the same
        marker `UpdateEngine._display_name` puts on remote containers, so
        results from several hosts read the same way everywhere.

        Empty for local ON PURPOSE here: this goes next to a container
        name inside a listing, and marking every local line in a
        twenty-four-container overview is noise. When a WHOLE MESSAGE
        belongs to one host, use `_host_message_tag` instead."""
        return "" if (host is None or host.is_local) else f" @{host.name}"

    @staticmethod
    def _host_message_tag(host):
        """` @local` / ` @nas` — for a message that is entirely about one
        host, and only when several are managed.

        The local host is named here, unlike in `_host_tag`. `/checkimages`
        on two hosts sent one message tagged `@podman` and one tagged
        nothing at all, and the unlabelled one is exactly the one you have
        to guess about (I ran into it myself). `/check` already named it
        `local`; this makes the rest agree.
        """
        return "" if host is None else f" @{host.name}"

    def _check_status(self, targets, done=()):
        """Open a check's live status (UX9, `live_status.CheckStatus`)
        over `targets`, in the order the walk asks them, and return it.
        `done` are the lines of the first hosts in `targets` that are
        finished before the check starts (a lookup found them dead); the
        opening already shows them.

        On a single-host install there is no host to count (`_aim`
        gives it no targets): "🔍 Checking for updates..." goes out as it
        always did, and the answer is None."""
        if not targets:
            self.send_message(self.t("checking_updates"))
            return None
        from live_status import CheckStatus
        status = CheckStatus(
            self, t=self.t,
            hosts=[getattr(h, "name", "local") for h in targets])
        status.lines.extend(str(x) for x in done)
        status.begin()
        return status

    def _check_line(self, status, line, alone):
        """A finished host's `line` in the check's status; when there is
        none, or it cannot show it, `alone` as a message of its own, the
        way a check said it before UX9. `alone` None: nothing of its own
        (a host with updates has its own message anyway)."""
        if status is not None and status.host(line):
            return
        if alone:
            self.send_message(alone)

    def _held_line(self, status, held, line):
        """An up-to-date host's `line` in the check's status; when there
        is none, or it cannot show it, kept in `held` for
        `_close_check`."""
        if not (status is not None and status.host(line)):
            held.append(line)

    def _close_check(self, held, *, failed, said, closing):
        """The end of a dry run or a scoped /check. Nothing said yet
        (`said` False) and every host checked: `closing()`, the one line
        that covers them all, as before. With a host that failed that
        line is not said (F6), so the up-to-date hosts the status could
        not show (`held`: its opening went out once and was lost, A40)
        are named in one message instead — before this they were not
        named at all (measured on 9d39e7e)."""
        if said:
            return
        if not failed:
            closing()
        elif held:
            self.send_message("\n".join(held))

    def _check_found(self, name, updates):
        """A host's line in the check's status when it has updates."""
        count = len(updates)
        return self.t("check_host_one" if count == 1 else "check_host_many",
                      host=name, count=count)

    def _run_full_check(self, checker, targets):
        """The arg-less `/check`: a full scan of every targeted host.

        `targets=None` (single host) walks exactly one checker — the one
        the caller passed — in exactly the original order, so a one-host
        install sends precisely the messages it always did. With several
        hosts each one with updates gets its own "Updates Available"
        notification, and its heading names the host (UX2, see
        `notify_updates`); everything else a host says is a line in the
        check's status (UX9, `_check_status`).
        """
        import container_flags
        status = self._check_status(targets)
        found = False
        pins_said = False
        failed = False

        def _report(hc):
            nonlocal found, pins_said, failed
            host, updates = hc.host, hc.updates
            name = getattr(host, "name", "local")
            if hc.error is not None:
                # One unreachable host must not stop the others from being
                # reported — same rule the scheduler follows (#7). A
                # single-host install is told too (`raise_alone=False`):
                # the walk used to raise there, and after "Checking…" the
                # chat heard nothing at all.
                # A host that did not answer at all is one sentence (UX5);
                # one that answered and failed otherwise keeps its words.
                # In the status the hint goes right under the line; on its
                # own, as before, after a blank one.
                failed = True
                if container_flags.host_lost(hc.error):
                    _dead = self._dead_line(host, hc.error)
                    self._check_line(
                        status, _dead + ("\n" + hc.hint if hc.hint else ""),
                        _dead + ("\n\n" + hc.hint if hc.hint else ""))
                    return
                _detail = human(hc.error, self.t)
                self._check_line(
                    status,
                    self.t("host_check_failed", host=name,
                           error=_detail + ("\n" + hc.hint
                                            if hc.hint else "")),
                    self.t("host_check_failed", host=name,
                           error=_detail + ("\n\n" + hc.hint
                                            if hc.hint else "")))
                return
            # Nothing was checked, so neither "up to date" below may be
            # said. Once: the pin list is one file for every host.
            if getattr(updates, "pin_list_unreadable", False):
                if not pins_said:
                    self.send_message(self.t("check_pin_list_unreadable"))
                    pins_said = True
                self._check_line(status,
                                 self.t("check_host_pins", host=name), None)
                return
            if updates:
                found = True
                self._check_line(status, self._check_found(name, updates),
                                 None)
                self.notify_updates(updates)
            elif self._multi():
                # Say so NOW, per host, not at the end (#2, @famewolf):
                # "You currently wait until it's checked all hosts before
                # responding." A host with updates already answers the
                # moment it finishes; a host that is up to date was
                # silent until the slowest machine's SSH round-trip was
                # done — so the first feedback sat on the slowest
                # machine's clock. Its line in the status is the progress
                # indicator now (UX9); a message of its own only when
                # there is no status to edit. A single-host install keeps
                # its original single summary untouched.
                _fine = self.t("host_check_uptodate", host=name)
                self._check_line(status, _fine, _fine)

        # The only one of the four walks that puts hostdiag's hint under
        # a failed host; /check <name>, /update <name> and the dry run
        # never had it.
        # A read (W7): a host found dead a moment ago is not waited on.
        container_flags.check_on_hosts(
            targets, checker_for=lambda h: self._checker_for(h, checker),
            use_cache=True, raise_alone=False,
            debug_sink=self, hint=True, on_host=_report, t=self.t)
        if not self._multi() and failed:
            # The lone host did not answer: neither "up to date" nor the
            # self-update question (it asks the same daemon) can be said.
            return
        if not found and not self._multi() and not pins_said:
            self.notify_no_updates()
        # Docksentry-selfupdate hint (#2, @famewolf): the regular
        # `check_all` filters us out (get_running_containers → "Skipped
        # (self)") because auto-updating via the normal flow can't work
        # (PID 1 can't replace its own container). So checking the
        # updates list for our own name never matched — the hint hasn't
        # been surfacing since the self-filter existed. Ask the checker
        # directly (registry digest compare, no pull) and, if newer, tell
        # the user to run /selfupdate and hint at /changelog for preview.
        # Docksentry runs on the local host, so this stays the local
        # checker's question no matter which hosts were scanned.
        if checker.has_selfupdate_available():
            self.send_message(self.t("docksentry_update_hint"))

    #: A 429 asking us to wait longer than this is not a blip — it is
    #: usually a global limit earned by something else sharing the token,
    #: The in-line wait budget, from `retry_after` so that the three
    #: call sites share one number rather than three literals that
    #: happen to agree. An audit pointed out that nothing held them to
    #: each other, and it was right.
    MAX_RETRY_AFTER = _ra.MAX_TOTAL_WAIT

    @staticmethod
    def _retry_after(body, err):
        """Seconds Telegram asked us to wait, or None if it did not say.

        Both spellings: `parameters.retry_after` in the JSON body, which is
        where Telegram actually puts it, and the `Retry-After` header as a
        fallback. The body is already parsed by the caller — `HTTPError.read`
        can only be spent once.
        """
        try:
            value = (body or {}).get("parameters", {}).get("retry_after")
            if value is not None:
                return float(value)
        except (AttributeError, TypeError, ValueError):
            pass
        try:
            raw = err.headers.get("Retry-After")
            return float(raw) if raw is not None else None
        except (AttributeError, TypeError, ValueError):
            return None

    @staticmethod
    def _is_timeout(exc):
        """Return True if `exc` is a network timeout (vs. a real API error)."""
        if isinstance(exc, (socket.timeout, TimeoutError)):
            return True
        if isinstance(exc, urllib.error.URLError):
            reason = exc.reason
            if isinstance(reason, (socket.timeout, TimeoutError)):
                return True
            if "timed out" in str(reason).lower():
                return True
        return False

    @staticmethod
    def _is_poll_drop(exc):
        """True when a long poll ended the way idle long polls end.

        `quiet_timeout` was written for the timeout — the one every poll
        cycle produces — and `_is_timeout` answers exactly that. But a
        connection Telegram resets after sitting idle is just as ordinary
        and is NOT a timeout, so it came out as `Telegram API error:
        <urlopen error [Errno 104] Connection reset by peer>` and piled
        up in the log (#63, @NotRetarded). There is also no retry on the
        poll path — `attempts` is 1 while `quiet_timeout` is set — so the
        line appeared the moment it happened.

        Only the poll asks this. Everywhere else a reset is still worth
        saying out loud.
        """
        if TelegramBot._is_timeout(exc):
            return True
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (ConnectionResetError, ConnectionAbortedError)):
            return True
        return getattr(reason, "errno", None) == errno.ECONNRESET

    #: How long the long poll may keep failing quietly before it says so,
    #: and how often it repeats itself after that. Quiet is right for the
    #: ordinary reset; silent forever is not — a proxy that RSTs every
    #: `getUpdates` leaves the bot deaf, the container healthy and the log
    #: empty, and the noisy version of this was how #63 got noticed.
    POLL_QUIET_SECONDS = 180.0
    POLL_REPEAT_SECONDS = 600.0

    def _note_poll_drop(self, exc):
        """Count a swallowed poll failure, and speak up if they persist."""
        now = time.time()
        since = getattr(self, "_poll_drop_since", None) or now
        last = getattr(self, "_poll_drop_said", 0.0)
        setattr(self, "_poll_drop_since", since)
        if (now - since >= self.POLL_QUIET_SECONDS
                and now - last >= self.POLL_REPEAT_SECONDS):
            setattr(self, "_poll_drop_said", now)
            minutes = int((now - since) / 60)
            # A 502 is an answer, just not a useful one. Saying "no
            # answer" for it sends the reader to their own network when
            # Telegram's edge is the one having the bad minute.
            if isinstance(exc, urllib.error.HTTPError):
                print(f"Telegram: the poll has been failing for {minutes} "
                      f"minute(s) — Telegram answered {exc.code}")
            else:
                print(f"Telegram: no answer to the poll for "
                      f"{minutes} minute(s) — {exc}")

    def _clear_poll_drops(self):
        setattr(self, "_poll_drop_since", None)

    def api_call(self, method, data=None, timeout=60, quiet_timeout=False,
                 once=False, answer=None):
        """Call Telegram Bot API.

        timeout         HTTP socket timeout in seconds.
        quiet_timeout   If True, suppress logging when the request times out.
                        Used by the getUpdates long-poll loop where timeouts
                        are expected on flaky networks and don't indicate a
                        real problem.
        once            One HTTP attempt and no sleeping, whatever comes
                        back. For the retry queue: it runs on the scheduler
                        thread, and its next pass is the retry.
        answer          A dict to fill in. When the call returns None because
                        Telegram answered with a temporary status, its
                        `code` is put here; it stays empty when nothing
                        answered at all.

        Returns the parsed JSON response, the body of a refusal (a dict with
        ok=False, e.g. a 400 parse error), or None when it is worth trying
        again later: no answer at all, or a temporary status
        (`notifiers.base.TEMPORARY_STATUS`, 408/429/502/503/504). `answer`
        says which of those two it was.

        When the bot is disabled (no BOT_TOKEN/CHAT_ID), this is a no-op.
        """
        if not self.enabled:
            return None
        url = f"https://api.telegram.org/bot{self.config.bot_token}/{method}"
        # One seam for the supergroup rename: every caller builds its data
        # with `self.config.chat_id`, so swapping it here covers sending,
        # button edits and callback answers alike, rather than asking each
        # of them to remember.
        migrated = getattr(self, "_migrated_chat_id", None)
        if data and migrated and str(data.get("chat_id", "")) == str(self.config.chat_id):
            data = dict(data, chat_id=migrated)
        if data:
            req = urllib.request.Request(
                url,
                data=urllib.parse.urlencode(data).encode(),
                method="POST"
            )
        else:
            req = urllib.request.Request(url)
        # Bounded retry for transient network failures (timeout / connection
        # error). A single blip — e.g. the network still settling right after
        # a self-update restart — used to silently drop a notification while
        # Discord/webhook got through (#2, @NotRetarded). The long-poll
        # (quiet_timeout=True) is exempt: its timeouts are normal and it loops
        # anyway. Trade-off: a read-timeout AFTER Telegram already processed a
        # send can yield a duplicate message — accepted on purpose, a dropped
        # update/self-update notification is worse than a rare dupe. The
        # temporary statuses 408/429/502/503 are retried the same way (429
        # waits its Retry-After instead); 504 is not, see below. Every other
        # HTTP status is returned to the caller on the first answer.
        import time as _t
        attempts = 1 if (quiet_timeout or once) else 3
        _slept = 0.0
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    body = json.loads(resp.read())
                    if quiet_timeout:
                        self._clear_poll_drops()
                    return body
            except urllib.error.HTTPError as e:
                # Telegram returns 4xx with a JSON body for parse errors,
                # rate-limit hints etc. Pass the parsed body to the caller so
                # the markdown-retry path in send_message can act on it
                # instead of treating it as a network failure. A refusal is
                # not retried here; the temporary statuses below are.
                #
                # 429 says how long for; the rest of the gateway family
                # does not, but asks for the same thing — come back. They
                # are one table, `notifiers.base.TEMPORARY_STATUS`, the one
                # the Discord webhook, generic webhook, ntfy, Gotify, Matrix
                # and Apprise channels read. Telegram's own edge answers 502
                # in bursts (#63, @NotRetarded: dozens of `Bad Gateway`
                # lines in a row), and each one took the path meant for
                # "Telegram refused this" — so a bad minute at Telegram threw
                # an alert away, while a dead cable kept it and sent it
                # later. Exactly backwards.
                temporary = retryable_status(e.code)
                try:
                    body = json.loads(e.read())
                except Exception:
                    if not temporary:
                        print(f"Telegram API error: {e}")
                        return None
                    # A proxy or edge in front of Telegram answers with its
                    # own HTML page, not Telegram's JSON. The status is
                    # still the status: measured before this, a 502 page
                    # got one attempt instead of three, and on the long
                    # poll one log line per cycle.
                    body = {"ok": False, "error_code": e.code,
                            "description": str(e)}
                # The group was renamed under us. Learn the new id, say so,
                # and send the same thing again to where it now lives — the
                # message that triggered this was on its way to the user and
                # dropping it is how a whole evening goes missing.
                if self._note_migration(body) and data:
                    return self.api_call(method, data, timeout=timeout,
                                         quiet_timeout=quiet_timeout,
                                         once=once, answer=answer)
                # 504 is "maybe taken": the gateway gave up waiting, and
                # Telegram may have finished the request after it did. So
                # it is not retried here; it is held, and a redelivery that
                # is answered 504 as well is dropped (`_redeliver`) — the
                # rule SMTP follows for a line that died after the body
                # went out. 408/429/502/503 are "not now" and retried.
                if temporary and e.code != 504 and attempt < attempts - 1:
                    if e.code == 429:
                        # The budget is for the whole call. Two answers of
                        # `Retry-After: 60` used to mean two minutes here.
                        wait = _ra.usable_wait(self._retry_after(body, e), _slept)
                        if wait is not None:
                            print(f"Telegram rate limited, waiting {wait:.1f}s")
                            _t.sleep(wait)
                            _slept += wait
                            continue
                    else:
                        _t.sleep(2 * (attempt + 1))  # 2s, then 4s
                        continue
                if quiet_timeout and (self._is_timeout(e) or temporary):
                    # The long poll loops anyway and asks again with the
                    # same offset, so nothing is lost here — but a burst
                    # printed one line per cycle. Same treatment as the
                    # reset connection in the URLError branch below.
                    self._note_poll_drop(e)
                else:
                    print(f"Telegram API {e.code}: {body.get('description', body)}")
                if temporary:
                    # `None` means "try again later", and that is what the
                    # caller has to act on: `send_message` holds it for
                    # redelivery instead of filing it as refused. `answer`
                    # carries the status, so the caller can tell a 504 from
                    # silence and does not log a status as "no answer".
                    if answer is not None:
                        answer["code"] = e.code
                    return None
                return body
            except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
                if attempt < attempts - 1:
                    _t.sleep(2 * (attempt + 1))  # 2s, then 4s
                    continue
                if quiet_timeout and self._is_poll_drop(e):
                    self._note_poll_drop(e)
                else:
                    print(f"Telegram API error: {e}")
                return None
            except Exception as e:
                print(f"Telegram API error: {e}")
                return None

    def send_message(self, text, reply_markup=None, auto=False, _held=False,
                     silent=False, once=False, single=False, _notice=False):
        """Send a Telegram message.

        auto=False (default) — treats this as a direct response to the user
                  (e.g. answer to a /command, status output). Always sent.
        auto=True            — auto-notification (cron-triggered: updates,
                  cleanup, disk warning). Suppressed during quiet hours.
        silent=True — no sound (UX1: a status message sent again).
        once=True   — one HTTP attempt of at most 15 s, no sleeping, and
                  nothing held for redelivery when it does not go out
                  (UX1: a status message sent again; it is a snapshot, and
                  the batch's update runs on this thread).
        single=True — one message, never split: what does not fit is cut
                  off (UX1: a status sent again; the status lives on in
                  the message this sends, so it must be all of it).

        Three answers, three different questions:

        API result  it went out,
        `False`     it did not — refused, or "not now" (no answer, a
                    temporary status), so held for redelivery,
        `None`      nothing was sent on purpose: channel off, quiet hours,
                    maintenance.

        The middle one is new; it used to be `None` too — how a crash
        alert could fail to arrive with nothing saying so (#66).
        `_last_send_problem` says which: `"network"` (try again),
        `"rejected"`, `"taken"` (see `_redeliver`) or "".

        `_notice` is the supergroup notice going out on its own (with
        `once`): its log lines say so instead of the status message's,
        and a 504 is "taken" for it as for `_held` — it may be in the
        chat already, so the caller does not send it again.

        `_held` is the retry queue coming back with a message it kept —
        quiet hours, the label and the supergroup notice were settled when
        it was first raised, so they are not asked again, and a second
        failure is left to the queue.
        """
        self._last_send_problem = ""
        # What this thread's last send held with buttons on it, for
        # `_remember_owner`: none until the loop below says otherwise.
        self._held_here().box = None
        # The channel switch, before anything else. Off means off: no
        # notifications and no answers to commands either, because
        # half-off ("why is it still replying?") is the confusing state
        # rather than the useful one.
        #
        # There is no way to lock yourself out through it: the switch
        # lives on the Connections page, so anyone who can turn Telegram
        # off can turn it back on from the same screen. Setting
        # CHANNEL_TELEGRAM_ENABLED=false in compose alongside
        # WEB_UI=false is a deliberate act with the same recovery as any
        # other compose mistake.
        if not getattr(self.config, "channel_telegram_enabled", True):
            return None
        # No token, no chat: a headless install running on Discord alone.
        # `api_call` already refuses, but it refuses with the same `None`
        # a dead network returns, and the monitor now reports that as a
        # failed alert. Saying so is right; saying it about a channel
        # nobody configured is noise on every single alert.
        if not self.enabled:
            return None
        if auto and not _held:
            from quiet_hours import is_quiet_now
            if is_quiet_now(self.config):
                return None
            try:
                from maintenance import is_active as _maint_active
                if _maint_active(self.config):
                    return None
            except Exception:
                pass

        text = _literal_settings(text)

        # Prepend optional bot label (e.g. "🖥 pve1") to distinguish
        # multiple Docksentry instances posting into a shared Telegram
        # group. Empty by default — no-op on single-host setups.
        label = "" if _held else (self.config.bot_label or "").strip()
        room = 0
        if label:
            text = f"{label} · {text}"
            # TELEGRAM_LIMIT leaves room for the label, so the label does
            # not count against it — up to what still keeps a part with
            # its closing fence under 4096. Counted against it, a batch
            # status near the limit sent again went out in two parts and
            # the status lived on in the tiny second one (UX1 review).
            room = min(len(label) + 3, 4096 - 8 - TELEGRAM_LIMIT)

        # Say it where it will actually be read. The log line is for
        # whoever goes looking; this is for the person who only ever sees
        # Telegram, and who would otherwise never learn that their CHAT_ID
        # is dead — because from their side everything just works again.
        # Only ever once, as a message of its own, just before this one.
        # It used to ride on top of this one, and since UX1 that is often
        # a batch's status message, which the first edit replaces within a
        # second: the notice was gone before anyone could read it, on
        # every way a batch opens (measured on 5fbae27, test_live_status).
        # One attempt of at most 15 s, nothing held (`once`): while
        # Telegram cannot be reached it would otherwise be a full send of
        # its own in front of this one, two send cycles and two messages
        # held (measured on dc152ce, test_live_status). What gets no
        # answer or a temporary status other than 504 stays pending for
        # the next message. What Telegram refuses is dropped, as it was on
        # dc152ce: kept pending, it cost two refused calls in front of
        # every later message (measured on 2cc245d, test_live_status). A
        # 504 is dropped too: the notice may have landed, and kept pending
        # it went out again in front of every later message during a 504
        # burst (measured on 5430dfc, test_live_status) — the first
        # attempt that may have been taken is the last, as in `_redeliver`.
        if (not _held and not once
                and getattr(self, "_migration_notice_pending", False)):
            self._migration_notice_pending = False
            self.send_message(self.t("chat_migrated",
                                     old=self.config.chat_id,
                                     new=self._migrated_chat_id),
                              once=True, _notice=True)
            if self._last_send_problem == "network":
                self._migration_notice_pending = True

        # Over Telegram's limit the whole message is rejected and lost —
        # measured against @LeeNX's three-container rollback report, which
        # never arrived (#56). Split here rather than at the call sites, so
        # a caller cannot forget; short messages take the same path they
        # always did and are not touched.
        # A single message is cut instead: split, its id would be the
        # tail's (measured on 5fbae27 with a 190-character label: a status
        # sent again went out as 4083 + 9 characters and lived in the 9).
        parts = ([text[:TELEGRAM_MAX]] if single
                 else split_for_telegram(text, TELEGRAM_LIMIT + room))
        result = None
        unsent, rejected = [], []
        # A held message is retried inside the scheduler loop, so it gets a
        # shorter leash: a queue of them each waiting a full minute on a
        # network that is still down would stall the tick that drives the
        # monitor. For the same reason it is one HTTP attempt with no
        # sleeping (`once`): measured before that, a sustained 429 with
        # `retry_after: 30` slept 60 s on the scheduler thread every pass.
        timeout = 15 if (_held or once) else 60
        for i, part in enumerate(parts):
            data = {
                "chat_id": self.config.chat_id,
                "text": part,
                "parse_mode": "Markdown",
                "disable_web_page_preview": "true"
            }
            if self.config.telegram_topic_id:
                data["message_thread_id"] = self.config.telegram_topic_id
            if silent:
                data["disable_notification"] = "true"
            # Buttons belong to the LAST chunk: they act on the whole
            # report, and hanging them off a middle piece would put them
            # above text they do not cover.
            if reply_markup and i == len(parts) - 1:
                data["reply_markup"] = json.dumps(_fit_keyboard(reply_markup))
            answer = {}
            result = self.api_call("sendMessage", data, timeout=timeout,
                                   once=_held or once, answer=answer)
            # Only retry without Markdown when Telegram actively rejected
            # the message (ok=False, typically a parse error). Don't retry
            # when the request itself failed (None) — that's a network or
            # timeout issue and retrying immediately won't help.
            if result and not result.get("ok"):
                data.pop("parse_mode", None)
                result = self.api_call("sendMessage", data, timeout=timeout,
                                       once=_held or once, answer=answer)
            if result is None:
                unsent.append((part, answer.get("code"),
                               data.get("reply_markup") and reply_markup))
            elif not result.get("ok"):
                rejected.append(result.get("description") or result)

        # A refused send used to leave no trace whatsoever. `api_call` logs
        # an HTTP error and a network error, but a plain 200 carrying
        # `ok: false` returns quietly, and `monitor._notify` throws the
        # return value away — so afterwards there was no way to tell whether
        # an alert had gone out at all (#66, @NotRetarded).
        # A held message answered 504 a second time is not sent again: one
        # 504 may already be a copy in the chat, and the queue would keep
        # going for fifteen minutes. Measured before this: 93 sendMessage
        # attempts for one alert under 15 minutes of 504.
        taken = (_held or _notice) and any(code == 504
                                           for _p, code, _k in unsent)
        self._last_send_problem = ("taken" if taken
                                   else "network" if unsent
                                   else "rejected" if rejected else "")
        for why in rejected:
            print(f"Telegram send failed: {why}")
        if taken and _notice:
            print(f"Telegram: the supergroup notice was answered 504, so "
                  f"it may have arrived — it is not sent again; if it is "
                  f"not in the chat, set CHAT_ID="
                  f"{getattr(self, '_migrated_chat_id', '')} (Settings › "
                  f"Telegram, or your compose file)")
        elif taken:
            print("Telegram send failed: the redelivery was answered 504 "
                  "too — it may have arrived already, so it is dropped "
                  "rather than sent again")
        elif unsent and once and not _held and _notice:
            print("Telegram: the supergroup notice did not go out (no "
                  "answer or a temporary status) — it goes out with the "
                  "next message")
        elif unsent and once and not _held:
            # Said with the message's first line: `once` is a status
            # message, and also a failure said the moment it happens
            # (`BatchStatus.alert`) — the log has to say which was lost.
            # Not held either way: the batch's result follows and lists
            # it.
            _first = (str(text).strip().splitlines() or [""])[0][:80]
            print(f"Telegram: not sent, and not sent again (no answer or "
                  f"a temporary status): {_first!r} — the batch's result "
                  f"follows on its own")
        elif rejected and _notice:
            print(f"Telegram: the supergroup notice was refused, so it is "
                  f"not sent again — set CHAT_ID="
                  f"{getattr(self, '_migrated_chat_id', '')} (Settings › "
                  f"Telegram, or your compose file)")
        if unsent and not _held and not once:
            for part, code, keyboard in unsent:
                if code == 504:
                    print("Telegram send failed: Telegram answered 504 "
                          "(gateway timeout), so it may have arrived anyway "
                          "— holding the message; if the redelivery is "
                          "answered 504 too, it is dropped")
                elif code:
                    print(f"Telegram send failed: Telegram answered {code} "
                          f"— holding the message for redelivery")
                else:
                    print("Telegram send failed: no answer from Telegram — "
                          "holding the message for redelivery")
                # The buttons and the silence travel with the part that
                # had them, or the late copy is a card nobody can act on.
                # So does whose it is (`_remember_owner`): the message
                # has no id yet, and it gets one only on the resend.
                box = {} if keyboard else None
                if box is not None:
                    self._held_here().box = box
                notify_retry.remember(
                    "telegram", part,
                    lambda t, _k=keyboard, _s=silent, _b=box: self._redeliver(
                        t, reply_markup=_k, silent=_s, box=_b))
        if rejected or unsent:
            return False
        return result

    def _held_here(self):
        """Per thread: `box` is what that thread's last `send_message`
        held with buttons on it, or None."""
        here = getattr(self, "_held_local", None)
        if here is None:
            here = self.__dict__.setdefault("_held_local", threading.local())
        return here

    def _redeliver(self, text, reply_markup=None, silent=False, box=None):
        """Send a message the queue held: no answer, or a temporary status.

        True means it landed. False while there is still no answer or a
        "not now" status (408/429/502/503). `notify_retry.STOP` to give
        it up: Telegram refused it and will refuse it again next time,
        so nothing may say it was delivered; and for a 504 on this redelivery — the gateway gave up, Telegram may
        have finished, and another attempt could be a second or third
        copy. Same rule SMTP follows for a line that died after the body
        went out (`notifiers/smtp.py`, TAKEN): the queue keeps trying
        while nothing answers, and the first attempt that may have been
        taken is the last.
        """
        sent = self.send_message(text, reply_markup=reply_markup,
                                 silent=silent, _held=True)
        if box:
            self._remember_owner(sent, box.get("owner"))
        problem = getattr(self, "_last_send_problem", "")
        if problem in ("taken", "rejected"):
            return notify_retry.STOP
        return problem != "network"

    #: A backup bundle is small — a few dozen kB. Anything much larger is
    #: not one, and downloading it to find that out is somebody else's
    #: bandwidth.
    RESTORE_MAX_BYTES = 2 * 1024 * 1024
    #: How long a `/stop` or restore confirmation stays pressable:
    #: `confirm.TTL`, the 15 minutes Discord has had from the start. This
    #: side had none, so a question asked on Monday was still live on
    #: Friday.
    STOP_CONFIRM_TTL = confirm.TTL

    #: The clock the questions' deadline runs on: monotonic, as on
    #: Discord. On the wall clock an NTP step moved it — set back an hour,
    #: a 70-minute-old /stop still stopped; forward 20 minutes, a
    #: one-minute-old one was gone. The questions live in memory only,
    #: so nothing outside this process reads the stamp.
    _now = staticmethod(time.monotonic)

    def _offer_restore(self, doc, asker=None):
        """A file arrived. Say what it is and ask, do not act.

        Restoring overwrites settings, groups, pins, notes, links and
        update windows. A file landing in a chat is not a decision — it
        is an attachment somebody may well have dropped to show
        somebody else. So this fetches it, checks it is one of ours,
        reports what it would restore, and hands back a button. The
        press is the decision (#2, @NotRetarded).
        """
        name = str(doc.get("file_name") or "")
        size = int(doc.get("file_size") or 0)
        if not name.lower().endswith(".json"):
            return                                   # not for us, stay quiet
        if _waits_for_setup(self.config):
            self.send_message(self.t("restore_needs_setup"))
            return
        if size > self.RESTORE_MAX_BYTES:
            self.send_message(self.t(
                "restore_too_big", size=f"{size / 1024 / 1024:.1f}",
                limit=f"{self.RESTORE_MAX_BYTES / 1024 / 1024:.0f}"))
            return
        raw = self._download_file(doc.get("file_id"))
        if raw is None:
            self.send_message(self.t("restore_download_failed"))
            return
        try:
            bundle = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self.send_message(self.t("restore_not_json"))
            return
        if not isinstance(bundle, dict) or "schema_version" not in bundle:
            self.send_message(self.t("restore_not_a_backup"))
            return

        # Held in memory against a token, by the same rules as Discord's
        # (`confirm`): the button carries the token, not the payload, so
        # a 30 kB bundle never has to fit in a callback_data field.
        pending = getattr(self, "_pending_restores", None)
        if pending is None:
            pending = self._pending_restores = {}
        # One at a time; the newest wins (`single`). Who asked, and when —
        # the same record `_offer_stop` keeps, for the same reason and
        # more of it. A restore overwrites settings,
        # groups, pins, notes, links and update windows; a stop can be
        # taken back. This side kept neither, so in a group chat any
        # authorised user could press somebody else's button, and a file
        # dropped on Monday was still live on Friday when someone
        # scrolled up and tapped. An audit found the asymmetry on
        # 11.10.2026 and it was the wrong way round.
        token = confirm.offer(
            pending, {"bundle": bundle},
            str(asker) if asker is not None else "", self._now(),
            single=True, nbytes=6)

        parts = [k for k in ("settings", "groups", "pinned", "autoupdate",
                             "notes", "links", "update_windows", "ask_major")
                 if bundle.get(k)]
        self.send_message(
            self.t("restore_offer",
                   name=name,
                   instance=bundle.get("instance") or "?",
                   made=str(bundle.get("generated_at") or "?")[:16],
                   version=bundle.get("docksentry_version") or "?",
                   parts=", ".join(parts) or "—"),
            reply_markup={"inline_keyboard": [[
                {"text": self.t("restore_confirm_btn"),
                 "callback_data": f"restore_go:{token}"},
                {"text": self.t("restore_cancel_btn"),
                 "callback_data": f"restore_cancel:{token}"},
            ]]})

    def _offer_stop(self, arg, raw_arg, question, hint="", asker=None,
                    button=False):
        """Ask before stopping, then let the button be the decision.

        The same shape as `_offer_restore`: the token goes in the
        callback, never the payload, and the payload is re-derived on the
        press rather than captured here. Minutes can pass between the
        question and the answer, and in that time a container can vanish,
        an update can start, protection can be switched on — so the press
        runs `lifecycle.act` from scratch, guards and all.
        """
        pending = getattr(self, "_pending_stops", None)
        if pending is None:
            pending = self._pending_stops = {}
        # One at a time; the newest wins (`single`). Who asked, and when:
        # Discord recorded both from the start; this side recorded
        # neither, so any authorised user could press somebody else's
        # button and a question left unanswered on Monday was still live
        # on Friday when someone scrolled up and tapped.
        token = confirm.offer(
            pending, {"arg": arg, "raw": raw_arg, "button": button},
            str(asker) if asker is not None else "", self._now(),
            single=True, nbytes=6)
        self.send_message(
            self.t(question.key, **question.params) + hint,
            reply_markup={"inline_keyboard": [[
                {"text": self.t("confirm_stop_btn"),
                 "callback_data": f"stop_go:{token}"},
                {"text": self.t("restore_cancel_btn"),
                 "callback_data": f"stop_cancel:{token}"},
            ]]})

    def _download_file(self, file_id):
        """Fetch an attachment's bytes, or None."""
        if not file_id:
            return None
        info = self.api_call("getFile", {"file_id": file_id})
        path = ((info or {}).get("result") or {}).get("file_path")
        if not path:
            return None
        url = (f"https://api.telegram.org/file/bot{self.config.bot_token}"
               f"/{path}")
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return r.read(self.RESTORE_MAX_BYTES + 1)
        except Exception as e:
            print(f"Telegram: could not download the attachment: {e}")
            return None

    def restart_self(self, checker=None):
        """Go down, on purpose, and only if something will bring us back.

        The mechanism lives in `selfrestart.py` now (#63) — it is not
        Telegram's, and while it sat here the Discord side borrowed it and
        got a refusal every single time. This is the adapter: it says the
        two things Telegram says, in the order it said them.

        `checker` is passed straight through. It used to fall back to
        `self.checker` when omitted — an attribute this class does not
        have, which is precisely how the Discord bug stayed invisible.
        """
        if selfrestart.selfupdate_watching(self.config, self.backend,
                                           checker):
            self.send_message(self.t("restart_selfupdate_watching"))
            return False
        if selfrestart.update_in_progress(getattr(self, "engine", None)):
            self.send_message(self.t("lifecycle_busy", action="restart"))
            return False
        name, why = selfrestart.policy(
            self.backend, checker,
            lang=getattr(self.config, "language", "en"))
        if not name:
            self.send_message(self.t("restart_no_policy", detail=why))
            return False
        selfrestart.record_request(self.config, by="telegram")
        # The message first, then the beat: it is already on its way by
        # the time the timer is armed.
        self.send_message(self.t("restart_going_down", policy=name))
        selfrestart.go_down()
        return True

    def _do_restore(self, token):
        """Apply the bundle behind `token`.

        Returns `(reply text, applied anything)`. The second half is what
        decides whether to offer a restart — a restore that failed or had
        nothing to do should not.
        """
        rec = (getattr(self, "_pending_restores", {}) or {}).pop(token, None)
        if rec is None:
            return self.t("restore_expired"), False
        if confirm.expired(rec, self._now(), self.STOP_CONFIRM_TTL):
            return self.t("restore_expired"), False
        bundle = rec.get("bundle")
        if not isinstance(bundle, dict):
            return self.t("restore_expired"), False
        if _waits_for_setup(self.config):
            return self.t("restore_needs_setup"), False
        import backup as _backup
        from config import PERSISTENT_KEYS as _PK
        try:
            restored, errors, dropped = _backup.restore(
                bundle, self.config, self.store, _PK, t=self.t)
        except _backup.RestoreFailed as e:
            # Our own sentence, whole: its end says what to check.
            return self.t("restore_failed", error=str(e)), False
        except Exception as e:
            return self.t("restore_failed", error=str(e)[:150]), False
        # Setting and section names carry underscores (`discord_bot_token`,
        # `update_windows`), and this goes out in legacy Markdown, where a
        # pair of them is italics and the underscores vanish. Escaped
        # outside code spans, so the name reads as it is typed.
        return (self.t("restore_done",
                       parts=_escape_underscores(", ".join(restored)) or "—",
                       errors=("\n⚠️ " + _escape_underscores(
                           "; ".join(errors))) if errors else ""),
                bool(restored))

    def _hostcheck_text(self, endpoint):
        """`/hosts check <endpoint>` — the four questions, answered.

        The findings come from `hostcheck`, so both chats answer the
        same way about the same endpoint; only the wording is this
        connection's. The Web UI has no pre-flight yet.

        A backend is built for the endpoint alone and thrown away:
        nothing is added to the configuration by asking.
        """
        import hostcheck
        import hostdiag
        from container_backend import RemoteBackend, resolve_cli
        # Bounded here too, not only inside the findings: the header and
        # the closing line are the two places that used the raw value,
        # and they are what made the two chats disagree on a very long
        # endpoint.
        endpoint = hostcheck.short_endpoint(endpoint)
        lines = [self.t("hostcheck_header", endpoint=endpoint)]
        try:
            backend = RemoteBackend(
                endpoint, name="preflight",
                cli_binary=resolve_cli(getattr(self.config,
                                               "container_cli", "auto")))
        except Exception as e:                              # noqa: BLE001
            return "\n".join(lines + [
                self.t("hostcheck_unreachable", endpoint=endpoint,
                       error=str(e)[:300])])
        findings = hostcheck.preflight(
            endpoint, backend,
            hint=lambda ep, why: hostdiag.hint(ep, why, t=self.t))
        for kind, params in findings:
            extra = params.pop("hint", "")
            lines.append(self.t(f"hostcheck_{kind}", **params))
            if extra:
                lines.append("  " + extra)
        # The conclusion, when the findings do not already carry one.
        # Without it a host with no containers on it ended on three
        # observations and no answer to the question that was asked.
        closing = hostcheck.verdict(findings)
        if closing:
            lines.append(self.t(f"hostcheck_{closing}",
                                endpoint=endpoint or "local"))
        return "\n".join(lines)

    def _self_audit_text(self, checker):
        """`/audit` with no name: what Docksentry sees of itself.

        The findings come from the core so both chats say the same
        thing; only the wording is Telegram's.

        `checker` is passed in, like every other handler here. Reaching
        for `self.checker` — an attribute this class does not have — is
        what made this command answer with nothing at all for
        @NotRetarded, while `/audit <name>` worked: the AttributeError
        went up into the poll loop and the silence looked like a command
        that simply was not there (#63). Twice now in this file, and the
        comment on `restart_self` above already says why.
        """
        a = readouts.self_audit(checker)
        lines = [self.t("selfaudit_head", total=a.total, ok=a.ok,
                        wrong=a.wrong, missing=a.missing)]
        for kind, p in a.findings:
            lines.append(self.t(f"selfaudit_{kind}", **p))
        return "\n".join(lines)

    def announce_urgent(self, text, skip=()):
        """One unattended message that quiet hours may not swallow.

        `announce`'s counterpart: the seam's `tell`. A rollback, a host
        that stopped answering, "started on vX" — the class where losing
        the message is worse than a woken night. The bot had an adapter
        for the routine door and none for this one, so every caller that
        needed it wrote the two legs out by hand and had to keep them in
        step (#19, #57, #61).
        """
        seam = getattr(self, "broadcast", None)
        if seam is None:
            seam = Broadcast(telegram=self, notifier=self.notifier)
        seam.tell(text, skip=skip)

    #: The seam's `tell` under its own name, for the one place that asks
    #: for it by that name: this bot stands in as a self-update's context
    #: where main.py wired none (`_selfupdate_ctx`), and `selfupdate`'s
    #: contract has `tell`. The bot had every other name of it; without
    #: this one a self-update that did not happen told nobody.
    tell = announce_urgent

    def announce(self, text, reply_markup=None, detail="", others=None,
                 telegram=True):
        """One unattended message, to every channel that is switched on.

        The seam itself lives in `broadcast.py` now (#63) — it was never
        Telegram's: it hands one text to every channel, and the Discord
        bot had to reach into this instance to be heard at all. This is
        the adapter; the history of why the seam exists is in that module.
        `others` and `telegram` as there (UX6).
        """
        seam = getattr(self, "broadcast", None)
        if seam is None:
            # No main.py to wire one up (tests, and anything that builds a
            # bot on its own). Same two senders, same behaviour.
            seam = Broadcast(telegram=self, notifier=self.notifier)
        if others is None and telegram:
            return seam.announce(text, reply_markup=reply_markup,
                                 detail=detail)
        return seam.announce(text, reply_markup=reply_markup, detail=detail,
                             others=others, telegram=telegram)

    def auto_pass_begin(self):
        """A scheduled pass over several hosts starts on this thread
        (UX6): `handle_autoupdates` puts every host's batch of it in one
        status message, and `auto_pass_end` closes it. Returns the pass."""
        p = _AutoPass([], {})
        by = getattr(_AUTO_PASS, "by_bot", None)
        if by is None:
            by = _AUTO_PASS.by_bot = {}
        by[id(self)] = p
        return p

    def auto_pass_goes_on(self, more):
        """The scheduler tells the pass, before each host's batch, how to
        ask whether another host is still to be checked after it (a
        callable, asked when the batch ends)."""
        p = _auto_pass_of(self)
        if p is not None:
            p.box["more"] = more

    def auto_pass_end(self, p):
        """The pass `p` is over: its status message gets the result of
        every host, grouped by host, and one closing line goes to
        Telegram — the other channels had theirs per host. Nothing when
        no host of it auto-updated anything."""
        by = getattr(_AUTO_PASS, "by_bot", None) or {}
        if by.get(id(self)) is p:
            by.pop(id(self), None)
        status = p.box.get("status")
        if status is None:
            return
        from live_status import shape
        from update_engine import UpdateEngine as _UE
        raw = [x for _h, ls in p.sections for x in ls]
        if len(p.sections) == 1:
            _head = self.t("autoupdate_done_on", host=p.sections[0][0])
        else:
            _head = self.t("autoupdate_done")
        # The count in the heading, as each host's batch has it (#56).
        _head = _UE.summarize(self.t, _head, raw)
        if status.settle(_head, p.sections):
            # The same line as the one a host's failure went out under:
            # the status message has the whole result now, a second
            # message that notifies would only repeat it.
            if _head != p.box.get("said_closing"):
                self.announce(_head, detail=status.carried(), others=False)
        else:
            self.announce(_head, detail="\n\n" + "\n".join(
                shape(p.sections)[0]), others=False)

    def send_document(self, filename, data, caption=""):
        """Upload a file to the configured chat. True when it landed.

        `sendDocument` is the one Telegram call that will not go through
        `api_call`: it needs multipart/form-data, and everything else we
        send is urlencoded. Rather than teach that method a second body
        format — and risk the ordinary message path in the process — this
        builds the one request it needs and keeps the migration swap and
        the error reporting consistent with it.

        No retry. A dropped notification is worth resending; a dropped
        file the user asked for produces an error they can act on by
        typing the command again, and a duplicated 30 kB upload into a
        chat is worse than a second attempt they chose to make.
        """
        # The channel switch first, the same rule `send_message` has
        # had from the start and `DiscordBot.announce` just gained: off
        # means off. Without it a mass-stop log file and every /backup
        # still landed in a chat somebody had switched off.
        if not getattr(self.config, "channel_telegram_enabled", True):
            return False
        if not self.enabled:
            return False
        chat_id = str(self._effective_chat_id())
        # A boundary that cannot occur in the payload. Derived from the
        # content rather than random so the same call is reproducible in
        # a test; uniqueness is all multipart asks of it.
        import hashlib as _h
        boundary = "----docksentry" + _h.sha1(
            (filename + str(len(data))).encode()).hexdigest()[:16]
        parts = []

        def field(name, value):
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n".encode("utf-8"))

        field("chat_id", chat_id)
        if caption:
            field("caption", caption)
        if self.config.telegram_topic_id:
            field("message_thread_id", str(self.config.telegram_topic_id))
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="document"; '
            f'filename="{filename}"\r\n'
            f"Content-Type: application/json\r\n\r\n".encode("utf-8"))
        parts.append(data if isinstance(data, bytes) else data.encode("utf-8"))
        parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        url = (f"https://api.telegram.org/bot{self.config.bot_token}"
               f"/sendDocument")
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return bool(json.loads(resp.read()).get("ok"))
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read())
            except Exception:
                print(f"Telegram sendDocument error: {e}")
                return False
            # A group renamed to a supergroup fails here exactly as it
            # fails for a message, and the same one-time follow applies.
            if self._note_migration(body):
                return self.send_document(filename, data, caption)
            print(f"Telegram sendDocument {e.code}: "
                  f"{body.get('description', body)}")
            return False
        except Exception as e:
            print(f"Telegram sendDocument error: {e}")
            return False

    def answer_callback(self, callback_id, text):
        self.api_call("answerCallbackQuery", {
            "callback_query_id": callback_id,
            "text": text
        })

    def edit_message_text(self, message_id, text):
        """Replace the text of a message this bot sent. True when the
        message shows `text` now.

        For a batch's status message (UX1, `live_status`): an edit makes
        no sound, which is the point of it. One attempt and no sleeping
        (`once`): the update the status reports on runs on this thread,
        and a 429 that made it wait would hold that update up. A refused
        edit comes back False and the status goes out as a new message
        instead, one attempt as well (`send_message(once=True)`). The
        BOT_LABEL prefix goes on as `send_message` puts it on, or the
        edit would take it off, and what does not fit in one message
        then is cut off: a label of 300 characters made every edit of a
        full status 4203 characters long (measured on 5fbae27). "Not
        modified" is no failure: the message already says it.
        """
        if not getattr(self.config, "channel_telegram_enabled", True):
            return False
        if not self.enabled or message_id is None:
            return False
        label = (self.config.bot_label or "").strip()
        if label:
            text = f"{label} · {text}"
        text = _literal_settings(text)[:TELEGRAM_MAX]
        data = {
            "chat_id": self.config.chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "Markdown",
            "disable_web_page_preview": "true",
        }
        result = self.api_call("editMessageText", data, timeout=15, once=True)
        said = str((result or {}).get("description", "")).lower()
        if result and not result.get("ok") and "not modified" in said:
            return True
        if result and not result.get("ok") and "parse" in said:
            # A Markdown entity Telegram cannot parse: the same retry
            # without it that `send_message` makes. Anything else it
            # refuses (the message is gone, too old) is not retried.
            data.pop("parse_mode", None)
            result = self.api_call("editMessageText", data, timeout=15,
                                   once=True)
        return bool(result and result.get("ok"))

    def remove_buttons(self, chat_id, message_id):
        self.api_call("editMessageReplyMarkup", {
            "chat_id": chat_id,
            "message_id": message_id,
            "reply_markup": json.dumps({"inline_keyboard": []})
        })

    def _remove_single_button(self, chat_id, message_id, callback_data,
                              existing_keyboard):
        """Mark clicked button as done, keep remaining buttons."""
        keyboard = self._rebuild_keyboard_without(callback_data,
                                                  existing_keyboard)
        self.api_call("editMessageReplyMarkup", {
            "chat_id": chat_id,
            "message_id": message_id,
            "reply_markup": json.dumps(keyboard)
        })

    @staticmethod
    def _major_keyboard(key):
        """Confirm/Skip for the deferred major update `key` (a host key).
        The prompt carries it, and so does a confirmation refused because
        the lock was held: tapping Confirm takes the prompt's buttons
        away, and nothing else offers them again."""
        return {"inline_keyboard": [[
            {"text": "✅ Confirm", "callback_data": f"confirm_major:{key}"},
            {"text": "❌ Skip", "callback_data": f"reject_major:{key}"},
        ]]}

    def _major_stored(self, host_name, name):
        """Does a tap on Confirm find the deferred major of `name` on
        `host_name`? Read back from the store the tap reads: the batch
        does not hear whether its write got there. A store that cannot
        be asked counts as yes, which is what the card always assumed."""
        try:
            return bool(self._store_for(host_name)
                        .get_pending_major().get(name))
        except Exception:                           # noqa: BLE001
            return True

    def _major_ran_notes(self):
        """`(host, name)` → the deferred major that was confirmed and
        updated, but could not be taken out of the file afterwards (the
        data directory full). In memory only, there being no room to
        write it down: until the entry is gone a second confirmation
        finds it here and runs nothing. A restart forgets it, and a
        confirmation after that runs the update once more."""
        # The notes live in the store: it knows when the request they
        # belong to is stored again or taken out. A stand-in store
        # without them gets a dict of the bot's own.
        shared = getattr(getattr(self.engine, "store", None),
                         "major_ran_notes", None)
        if callable(shared):
            return shared()
        notes = getattr(self, "_major_ran", None)
        if notes is None:
            notes = self._major_ran = {}
        return notes

    def _update_one_key(self, entry):
        """The `update_one:` / `confirm_major:` payload identifying ONE
        container on ONE host (#7).

        Reuses `container_store.host_key`, so it is `nginx` for the local
        host and `nas/nginx` for a remote one — a `/` cannot occur in a
        container name, which is what makes the two unambiguous. Callback
        data on a single-host install is therefore the bare name it has
        always been, and every existing button keeps working."""
        from container_store import host_key
        return host_key(self._pending_host(entry), entry["name"])

    def _entry_host_tag(self, entry):
        """` @nas` for an entry from a remote host, empty for the local
        one — so two boxes' identically-named containers don't produce two
        identical-looking buttons. Empty on a single-host install."""
        from container_store import LOCAL_HOST
        host = self._pending_host(entry)
        return "" if host == LOCAL_HOST else f" @{host}"

    def _rebuild_keyboard_without(self, callback_data, existing_keyboard):
        """Rebuild the keyboard marking the clicked container as done.

        Rebuilds from the buttons ALREADY on the message — NOT from a
        fresh read of the global `pending_updates.json`. A host-scoped
        notification (`/check @srv30`) carries only that host's buttons;
        re-reading the global file here leaked every host's pending
        containers back into the reply and made each a live cross-host
        action — tapping a `gitlab` button (local) from a reply about
        srv30 recreated the LOCAL gitlab — and degraded the tokenised
        "Update all" to the bare global form that updates every host. The
        Web UI fixed the same class by host-filtering (`_get_pending`);
        here the message's own keyboard already IS the correct scope, so
        we rebuild from it and touch nothing global (#7).
        """
        keyboard = []
        control_row = None
        still_pending = False
        for row in existing_keyboard or []:
            # The all/manual control row is preserved verbatim — keeping
            # its `update_all:<token>` snapshot binding — and only re-added
            # if a container button is still actionable after this tap.
            if any((b.get("callback_data") or "").startswith("update_all")
                   for b in row):
                control_row = row
                continue
            new_row = []
            for btn in row:
                data = btn.get("callback_data") or ""
                if data == callback_data:
                    # The one just tapped → mark done and de-activate it.
                    # Its label already carries the name (and the host,
                    # in a message mixing hosts); keep all of that, only
                    # swap the leading 🔄 marker for ✅. Its row partner,
                    # if any, stays beside it.
                    label = btn.get("text", "")
                    label = label.split(" ", 1)[-1] if " " in label else label
                    new_row.append({"text": f"✅ {label}",
                                    "callback_data": "noop"})
                else:
                    if data.startswith("update_one:"):
                        still_pending = True
                    new_row.append(btn)
            if new_row:
                keyboard.append(new_row)
        if still_pending and control_row is not None:
            keyboard.append(control_row)

        return {"inline_keyboard": keyboard}

    def _run_single_update(self, checker, container_key):
        """Update a single container.

        `container_key` is the `update_one:` payload: a bare container name
        for the local host, `nas/nginx` for a remote one (#7). It has to
        carry the host — the pending file holds every host's entries and
        two of them may both list an `nginx`, so a name alone would update
        (and then delete) whichever happened to come first.

        What queued behind this update is the engine's drainer's once the
        lock goes back (Q13): `release_update` kicks it. This used to
        drain the queue itself, here, after the release — which made a
        Telegram tap the one thing besides the poll loop that ever worked
        the queue off."""
        from container_store import split_host_key
        host = self._host_by_name(split_host_key(container_key)[0])
        checker = self._checker_for(host, checker)
        # Before the lock and the queue: a tap that is refused must not
        # come back later off the queue, and must leave the pending
        # entry where it is (see `pin_list_unreadable`).
        from update_checker import pin_list_unreadable
        if pin_list_unreadable(checker):
            self.send_message(self.t("update_refused_pin_list"))
            return
        # Claim the shared update mutex — before v1.23.1 this path took
        # no lock at all, so tapping "update searxng" while an "Update
        # all" was running recreated containers concurrently.
        #
        # Busy, the engine decides what happens to the tap (Q7) and this
        # only says it: queued rather than dropped, because tapping four
        # containers in the notification used to run one and discard
        # three, with an "an update is already running" for each — so you
        # had to come back and tap them again, one at a time, and nothing
        # told you which ones had not run.
        claimed, busy, params = self.engine.claim_or_queue(container_key)
        if not claimed:
            self.send_message(
                self._claim_answer(container_key, busy, params))
            return
        try:
            # The engine runs it (Q11a): pending lookup, the in-flight
            # mark, `update_container`, the entry out of the file. What
            # is said about it stays here.
            results, _all_done = self.engine.run_keys(
                [container_key],
                checker_for=lambda key: checker,
                group_of=self._group_of,
                enrich=self._enrich_with_source_url,
                # The host here too: this line sits directly above a
                # result line that names it, and `portainer` alone is
                # ambiguous the moment two machines run one.
                starting=lambda key, target: self.send_message(self.t(
                    "update_single_starting", name=self._key_label(key))),
                report=self._report_single_update,
                # Said inside run_keys, while the container still counts
                # as in flight: a second tap during this line is "the
                # same one", not a job for the queue.
                done=lambda: self.send_message(self.t("update_all_done")),
                # What the batch says beside the result: the cascade of a
                # group head, the cleanup after a full disk.
                note=lambda key, line: self.send_message(line),
                # The entry could not be taken out of the file (the data
                # directory full): said here, after the result. It used
                # to end this thread with a traceback and no word.
                unwritten=lambda key, err, updated: self.send_message(
                    self._pending_unwritten(err, updated)),
                pending_file=self.config.pending_file)
            for key, target, success, msg, last_group in results:
                if target is None:
                    self.send_message(self._single_update_skipped(key, msg))
                    return
                if last_group:
                    # A failed container takes its queued group-mates
                    # with it. Done here, before the release: the drainer
                    # that release starts finds them gone. It used to be
                    # handed to Telegram's own drain after the release.
                    self.engine.drop_group_mates(last_group,
                                                 group_of=self._group_of)
        finally:
            # The host the tap claimed, and no other (P1).
            self.engine.release_update(after=self._run_queued_selfupdate,
                                       keys=[container_key])

    def _single_update_skipped(self, container_key, why):
        """The sentence for a tap the engine found nothing to run for:
        `why` is `run_keys`'s `msg` for a key that did not run. A queued
        key is the drainer's to say (`UpdateEngine._drain_skipped_text`)."""
        if why in ("pinned", "pinned_label", "excluded",
                   "pin_list_unreadable"):
            # Pinned or excluded since the notification (Q16g). Its entry
            # may still be pending, or a check has taken it off the list
            # since: then this is the reason it is not there (UX8).
            return self.t(f"update_held_{why}",
                          name=f"`{self._key_label(container_key)}`")
        if why == "no_pending_updates":
            # No file, or one nothing can read: it used to raise inside
            # the thread, and the chat heard nothing after the toast.
            return self.t("no_pending_updates")
        if why == "host_unknown":
            from container_store import split_host_key
            return self._unknown_host_text(split_host_key(container_key)[0])
        # A tap really names a container that is not pending. Off the
        # queue the same answer means the update already happened while
        # the entry waited; the drainer says that one.
        return self.t("container_not_in_list",
                      name=self._key_label(container_key))

    def _unknown_host_text(self, host_name):
        """The same sentence a command aimed at an unknown host gets,
        with the hosts there are now."""
        from container_store import LOCAL_HOST
        names = [h.name for h in self.hosts] if self.hosts else [LOCAL_HOST]
        return self.t("host_unknown", name=host_name,
                      hosts=", ".join(f"`{n}`" for n in names))

    def _report_single_update(self, container_key, target, success, msg):
        """One finished single update: the result line here.

        The card for the other channels is the batch's now (Q11c): the
        engine reports it through the broadcast seam before this is
        called, exactly as for "Update all". Sending it here as well is
        the double report test_single_update_report counts.

        Enriched with `source_url` before this is called, so the line
        carries the link (parity with the auto-update + bulk-update
        flows, fixed in v1.19.2/v1.19.3 after @NotRetarded surfaced the
        gap). The words are the batch's (`result_render.telegram`)."""
        import result_render
        import update_result
        self.send_message(result_render.telegram(
            update_result.of_update(target, success, msg),
            lambda key, **kw: self.t(key, **kw), self._display_name))

    def _claim_answer(self, container_key, key, params):
        """The sentence for a claim the engine answered with `key`.

        The engine's parameters, plus the container's name the way the
        buttons say it, and `since_seconds` rendered as "2m".
        """
        kw = dict(params)
        if "since_seconds" in kw:
            from notify_retry import _ago
            kw["since"] = _ago(kw.pop("since_seconds"))
        name = self._key_label(container_key)
        if key in ("update_queued", "update_already_queued"):
            # What it waits behind, first (UX6): "position 1" read as
            # "next" while five more of a running batch came before it.
            from container_store import split_host_key
            job = _job_line(self, split_host_key(container_key)[0])
            if job:
                return job + "\n" + self.t(
                    "update_queued_after" if key == "update_queued"
                    else key, name=name, **kw)
        return self.t(key, name=name, **kw)

    def _queued_answer(self, outcomes):
        """The message for a batch the engine queued instead of claiming:
        `claim_or_queue_many`'s outcomes, one `(key, i18n key, params)`
        per container.

        One container gets the sentence a tap gets. Several get a heading
        and a line each. The heading names the container the engine is
        updating right now; with none, `update_batch_queued` says
        "another update is running". That is not quite true when a
        cleanup or the scheduled self-update holds the lock
        (`claim_update` lists who takes it) — the old "Update already in
        progress" said the same, and I have not changed it here. A batch that did not fit was not queued at all and is
        answered once: the engine answers it as a whole (my decision of
        18.11.2026), so every outcome carries `update_queue_full`.
        """
        if any(a == "update_batch_running" for _k, a, _p in outcomes):
            # The same containers are in the batch that runs now: one
            # answer for the batch, not one line per container.
            return self.t("update_batch_running")
        if len(outcomes) == 1:
            return self._claim_answer(*outcomes[0])
        if any(a == "update_refused_pin_list" for _k, a, _p in outcomes):
            # Refused as a whole: nobody can tell what is pinned (Q16f).
            return self.t("update_refused_pin_list")
        if any(a == "update_refused_selfupdate" for _k, a, _p in outcomes):
            # Refused as a whole: the process is about to be replaced
            # (Q16h), and a queue would go with it.
            return self.t("update_refused_selfupdate")
        if any(a == "update_refused_stopping" for _k, a, _p in outcomes):
            # The same while the process is being stopped.
            return self.t("update_refused_stopping")
        full = next((p for _k, a, p in outcomes
                     if a == "update_queue_full"), None)
        if full is not None:
            return self.t("update_batch_queue_full", count=len(outcomes),
                          max=full.get("max", 0))
        running = [self._key_label(k) for k in self.engine.updating]
        waits = any(a in ("update_queued", "update_already_queued")
                    for _k, a, _p in outcomes)
        # What they wait behind, per host they wait on (UX6): the batch
        # running there, how far it is and what is left of it.
        from container_store import split_host_key
        jobs = [j for j in (_job_line(self, h) for h in dict.fromkeys(
            split_host_key(k)[0] for k, a, _p in outcomes
            if a in ("update_queued", "update_already_queued"))) if j]
        # The heading says "these wait in the queue"; with nothing
        # waiting (pinned, excluded or the one running) the lines say it
        # on their own.
        lines = [] if not waits else (
            jobs + [self.t("update_batch_queued_after")] if jobs else [
                self.t("update_batch_queued_behind",
                       name="`, `".join(running))
                if running else self.t("update_batch_queued")])
        for key, answer, params in outcomes:
            name = self._key_label(key)
            if answer == "update_not_queued_pinned":
                lines.append(self.t("update_batch_line_pinned", name=name))
            elif answer == "update_not_queued_excluded":
                lines.append(self.t("update_batch_line_excluded", name=name))
            elif answer == "update_queued":
                lines.append(self.t("update_batch_line_queued", name=name,
                                    pos=params.get("pos", 0)))
            elif answer == "update_already_queued":
                from notify_retry import _ago
                lines.append(self.t(
                    "update_batch_line_already_queued", name=name,
                    since=_ago(params.get("since_seconds", 0))))
            else:
                lines.append(self.t("update_batch_line_same_running", name=name))
        return "\n".join(lines)

    def _key_label(self, container_key):
        """`portainer` locally, `portainer @srv30` on a remote host.

        The same shape the buttons and the result lines use. A bare name
        is ambiguous the moment two hosts run a container of that name,
        which is the ordinary case for portainer, watchtower or a
        reverse proxy — and the messages that named only the container
        were the ones a reader had to guess at.
        """
        from container_store import LOCAL_HOST, split_host_key
        host, name = split_host_key(container_key)
        return name if host == LOCAL_HOST else f"{name} @{host}"

    def _group_of(self, container_key):
        """The id of the group a queued container belongs to on its own
        host, or None. The same id the batch names a group by.

        Until Q11c this was None for every container: the store's
        `get_group_for_container` returns `(gid, group)`, the lookup
        read it as a dict, raised on the tuple, and the `except` turned
        that into None — so the drain never dropped a failed
        container's queued group-mates through Telegram (measured
        20.11.2026, test_single_update_report)."""
        try:
            from container_store import split_host_key
            host_name, name = split_host_key(container_key)
            gid, _group = self._store_for(host_name).get_group_for_container(
                name)
            return gid or None
        except Exception:
            return None

    # ── Neutral orchestration helpers, delegated to the engine ─────────
    # These moved to UpdateEngine (v2 groundwork — Telegram-agnostic: no
    # send_message, no keyboards). The bot keeps a thin delegator for each
    # so the update paths still living here (_process_update_batch,
    # handle_autoupdates, notify_updates, _build_dry_run, …) keep calling
    # self._X, and so the tests that monkeypatch bot._X on an instance keep
    # shadowing them (an instance attribute wins over these). Where a helper
    # takes the registry `checker`, it's a passthrough parameter — the
    # engine holds no persistent checker. The two static helpers can't reach
    # self.engine, so they forward straight to the class.
    def _is_major_bump(self, *a, **k):
        return self.engine._is_major_bump(*a, **k)

    def _resolve_update_policy(self, *a, **k):
        return self.engine._resolve_update_policy(*a, **k)

    @staticmethod
    def _policy_allows_level(policy, level):
        from update_engine import UpdateEngine
        return UpdateEngine._policy_allows_level(policy, level)

    def _policy_decision(self, *a, **k):
        return self.engine._policy_decision(*a, **k)

    def _age_decision(self, *a, **k):
        return self.engine._age_decision(*a, **k)

    def _confirm_major_update(self, checker, container_key):
        """Resume an update that was held back by the major-confirmation gate.
        Reads metadata from the pending-major store, runs update_container,
        clears the pending entry on success.

        `container_key` is a host key (#7) — a bare name for the local host,
        `nas/plex` for a remote one. That is exactly how the entry is keyed
        in `major_confirmations.json`, so the Web UI (which iterates the raw
        keys) can pass one straight through."""
        from container_store import split_host_key
        host_name, name = split_host_key(container_key)
        # A key for a host that left DOCKER_HOSTS (or `nas/…` on a single
        # host) is refused before anything is looked up: `_checker_for`
        # would hand back the local checker and update a namesake there,
        # and on a single host `_store_for` reads the local entries.
        if not self.engine._manages_host(host_name):
            self.send_message(self._unknown_host_text(host_name))
            return
        host = self._host_by_name(host_name)
        checker = self._checker_for(host, checker)
        store = self._store_for(host_name)
        pending = store.get_pending_major().get(name)
        if not pending:
            self.send_message(self.t("major_none_pending", name=name))
            return
        from container_store import host_key
        from update_checker import pin_list_unreadable
        if pin_list_unreadable(checker):
            # The major stays deferred, and the tap took the prompt's
            # buttons away: they come back with the answer (Q16h), as
            # with the busy answer below.
            self.send_message(
                self.t("update_refused_pin_list"),
                reply_markup=self._major_keyboard(host_key(host_name, name)))
            return
        # Claim the shared update mutex (v1.23.1) — this path previously
        # took no lock, so confirming a major update could collide with
        # a concurrent "Update all" or scheduler auto-update pass.
        #
        # Busy, it is still refused and not queued — my decision of
        # 18.11.2026 (Q16): everything else that updates now waits its
        # turn, so the answer says that this one did not, and that the
        # major is still waiting for a yes. The callback has already
        # taken the prompt's buttons away, so the answer brings them back:
        # without them "confirm it again" had nothing to tap on Telegram
        # until the next auto pass prompted again.
        if not self.engine.claim_update(keys=[container_key]):
            self.send_message(self.t(
                "major_confirm_busy", name=name,
                tag=self._entry_host_tag({"host": host_name})),
                reply_markup=self._major_keyboard(host_key(host_name, name)))
            return
        def _say(text):
            # A message to the chat goes nowhere when Telegram is off,
            # and then this is the Web page's confirm of a headless
            # install: every channel that is on hears it instead, as
            # the page's own update does (`announce_urgent`).
            if getattr(self, "enabled", True):
                self.send_message(text)
            else:
                self.announce_urgent(text)

        try:
            # Confirmed and updated already, only the entry could not be
            # taken out of the file then: not a second time (measured:
            # the same tap ran `update_container` again). Asked under
            # the claim, so it cannot cross the first run. The removal
            # is tried again; the answer is the one a tap gets when
            # nothing is deferred, which is what is true.
            ran = self._major_ran_notes()
            if ran.get((host_name, name)) == pending:
                errs = []
                store.remove_pending_major(name, errors=errs)
                if not errs:
                    ran.pop((host_name, name), None)
                _say(self.t("major_none_pending", name=name))
                return
            # Pinned or excluded since the prompt (Q16g): the same
            # question the batch asks right before its update, labels
            # included. The major stays deferred.
            why = self.engine.held_back(container_key, labels=True,
                                        checker=checker)
            if why is not None:
                # Confirm/Skip come back with it (Q16h): the major is
                # still deferred, and once unpinned it can be confirmed
                # from here again.
                self.send_message(self.t(
                    f"update_held_{why}",
                    name=f"`{self._key_label(container_key)}`"),
                    reply_markup=self._major_keyboard(
                        host_key(host_name, name)))
                return
            image = pending.get("image", "")
            compose = pending.get("compose", {}) or {}
            # Resolve link once for both Telegram + Discord/webhook surfaces
            source_url = self.link_resolver.resolve_container_link(
                name, image, host=host_name)
            try:
                success, msg = checker.update_container(name, image, **compose)
            except Exception as e:
                success, msg = False, str(e)[:200]
            status = "✅" if success else "❌"
            display = f"[{name}]({source_url})" if source_url else f"`{name}`"
            display += self._entry_host_tag({"host": host_name})
            self.send_message(f"{status} {display}: {msg}")
            # Through the seam, as the engine reports a finished container:
            # the line above is Telegram's, the card is the plugins'.
            seam = getattr(self, "broadcast", None)
            if seam is None:
                seam = Broadcast(telegram=self, notifier=self.notifier)
            seam.update_result(name, image, success, msg,
                               source_url=source_url)
            if success:
                errs = []
                store.remove_pending_major(name, errors=errs)
                if errs:
                    # Still in the file. Remembered, so that the next
                    # tap on it does not update a second time, and said:
                    # with the sentence that only says the list stays as
                    # it was. The other one promises "until the next
                    # check", and no check takes a request out of this
                    # file; the result line above has said the update.
                    self._major_ran_notes()[(host_name, name)] = pending
                    from update_engine import pending_unwritten
                    _say(pending_unwritten(
                        self.t, self.config.major_pending_file, errs[0], 0))
                else:
                    self._major_ran_notes().pop((host_name, name), None)
        finally:
            self.engine.release_update(after=self._run_queued_selfupdate,
                                       keys=[container_key])

    def _restart_group_dependents(self, *a, **k):
        return self.engine._restart_group_dependents(*a, **k)

    def _maybe_cooldown(self, *a, **k):
        return self.engine._maybe_cooldown(*a, **k)

    # Moved to UpdateEngine (v2 groundwork — Scheibe 2). Neutral per-container
    # orchestration: no send_message, no keyboards, no self.t. The bot keeps a
    # thin delegator so handle_autoupdates / run_updates keep calling self._X
    # and instance-level monkeypatches in tests still shadow it.
    def _process_update_batch(self, *a, **k):
        return self.engine._process_update_batch(*a, **k)

    def handle_autoupdates(self, updates, checker, again=None):
        """Split updates into auto-update and manual, handle accordingly.

        Returns the number of containers that were successfully auto-updated
        (used by the scheduler to decide whether to follow up with cleanup).

        The actual per-container work runs in the shared `_process_update_batch`
        engine (#2), and which updates go in unattended is decided in
        `auto_select.select` (auto-list, labels, maintenance windows,
        policy, image age) — this method does the auto-specific
        scaffolding around them: the mutex claim, pending-file
        bookkeeping, and the notification framing.

        The scheduler calls this once per managed host with that host's
        `updates` (#7), so the auto-update list and the maintenance windows
        consulted are that host's — turning auto-update on for `nginx`
        on the NAS must not start auto-updating the local `nginx` too.

        A batch that finds the update lock held is put back when the
        scheduler's walk keeps a place for it (`_auto_put_back`), and the
        walk calls again once its other hosts are through, with itself
        as `again`. That second try waits for a cleanup's prune, updates
        only what is still on the pending list, and leaves out the
        "updates available" message the first call already sent. Still
        refused, it says "skipped", as a call outside a walk does at
        once.
        """
        from update_engine import host_store
        from container_store import LOCAL_HOST
        import auto_select

        _host_of = pending_host

        batch_hosts = {_host_of(u) for u in updates} or {LOCAL_HOST}

        # What goes in unattended, what waits for its window, what policy
        # or age holds back, what is only reported: decided in the core
        # (`auto_select.select`), said here.
        pick = auto_select.select(
            updates, checker=checker,
            store_for=lambda h: host_store(self, h), host_of=_host_of,
            all_auto=getattr(self.config, "auto_update_all", False),
            policy_of=lambda u: self._policy_decision(u, checker),
            age_of=lambda u: self._age_decision(u, checker))
        skipped_window = pick.window_closed
        policy_blocked = pick.policy_held
        age_blocked = pick.age_held
        auto_updates = pick.apply
        manual_updates = pick.manual
        success_count = 0
        major_pending_now = []

        # Claim the shared update mutex (v1.23.1): before, the scheduler's
        # auto-update loop ignored the lock entirely, so a cron tick could
        # recreate the very container a user was mid-updating from Telegram.
        # If a manual update holds the lock we skip auto this tick (next tick
        # retries); the manual flow handles those containers anyway. The
        # notification sections below run regardless — they don't touch
        # containers.
        #
        # Since beta.4 the first "no" inside the scheduler's walk is not
        # the last word: "next tick" is the next cron match, usually a
        # day later, and a cleanup's prune or a queued update that held
        # the lock at that moment cost every host of the pass its batch
        # (measured: two of two with a prune stood still, two of two with
        # a drainer inside its first entry). The batch is put back, and
        # the walk tries it once more after its other hosts.
        auto_lock_held = False
        _put = getattr(self, "_auto_put_back", None)
        if auto_updates:
            if self.engine.claim_update():
                auto_lock_held = True
            elif (again is not None
                  and self.engine.claim_update_behind_prune(again)):
                auto_lock_held = True
            elif _put is not None and again is None:
                _put.back(updates, checker,
                          _asked_majors(self, auto_updates, _host_of))
                print("Auto-update put back: another update flow is "
                      "running (trying again at the end of this pass)")
                auto_updates = []
            else:
                print("Auto-update skipped: another update flow is running "
                      "(will retry next tick)")
                auto_updates = []
        try:
            if again is not None and auto_updates:
                _left = _still_pending(self, auto_updates, _host_of,
                                       getattr(again, "asked", ()))
                if _left is None:
                    print("Auto-update skipped: the pending list could "
                          "not be read for the second try (will retry "
                          "next tick)")
                auto_updates = _left or []
            if auto_updates:
                # Name them, do not just count them (#56, @LeeNX): "I
                # prefer knowing what is about to change or upgrade at a
                # glance, so if something breaks and could be related, I
                # have an idea of where to look." A number tells you the
                # size of what is about to happen and nothing about what.
                #
                # Capped, because the point is a glance: past a dozen the
                # list stops being one, and the per-container results
                # follow in the same conversation anyway.
                _names = [self._display_name(u) for u in auto_updates]
                _shown = _names[:12]
                _rest = len(_names) - len(_shown)
                # `_display_name` quotes a name (or makes it a link)
                # already; quoting it again gave ``web`` and a link
                # inside code (UX4).
                _list = ", ".join(_shown)
                if _rest:
                    _list += self.t("and_n_more", n=_rest)
                # The announcement opens the batch's status message in
                # Telegram (UX1): edited as each container starts and
                # ends, closed by the short "complete" line below. The
                # other channels get the announcement, a card per
                # container and that line, as before.
                _opening = self.t("autoupdate_running_named",
                                  count=len(auto_updates), names=_list)
                # A scheduled pass over several hosts is one status
                # message in Telegram (UX6): the first host's
                # announcement opens it, a later host's goes to the other
                # channels alone and its lines join the same message, and
                # the end of the pass closes it (`auto_pass_end`). One
                # host of several names it in the headings, as UX2's do.
                _here = (next(iter(batch_hosts)) if len(batch_hosts) == 1
                         else None)
                _pass = _auto_pass_of(self) if _here is not None else None
                _one = (_here if _pass is None and _bot_multi(self)
                        else None)
                if _pass is not None and _pass.box.get("status"):
                    status = _pass.box["status"]
                    self.announce(_opening, telegram=False)
                else:
                    status = batch_status(
                        self, auto=True, progress_key="autoupdate_progress",
                        host=_one)
                    status.opened(_opening, self.announce(_opening))
                    if _pass is not None:
                        _pass.box["status"] = status
                _prior = list(_pass.sections) if _pass is not None else []
                _before = _pass.box.get("total", 0) if _pass else 0

                def _shown(lines):
                    """The lines so far, as the status shows them."""
                    if _pass is not None:
                        secs = _prior + [(_here, list(lines))]
                        status.host = (secs[0][0] if len(secs) == 1
                                       else None)
                        return secs
                    return [(_one, list(lines))] if _one else list(lines)
                # The scheduler leaves a trail too. The Connections page
                # says the log covers "the Web UI, Telegram, Discord and
                # the scheduler" and `audit.record` documents the source
                # `"schedule"` with the actor `"system"` — but every one
                # of the five call sites in the program was a front end,
                # so an unattended update, the only kind nobody watched
                # happen, was the one kind that left no record.
                #
                # Named rather than counted: "4 containers" answers
                # nothing anyone asks of an audit log afterwards.
                try:
                    _audit = getattr(self, "audit", None)
                    if _audit is not None:
                        _audit.record(
                            "schedule", "system", "auto-update",
                            ", ".join(self._display_name(u)
                                      for u in auto_updates[:12]),
                            {"count": len(auto_updates)})
                except Exception:
                    pass
                _total = len(auto_updates)
                results, success_count, major_pending_now = self._process_update_batch(
                    auto_updates, checker, auto=True,
                    progress=lambda lines, cur, rest: batch_step(
                        self, status, _shown(lines), cur, rest,
                        _before + _total))
                # Outcome in the first line. The lines below name every
                # container already, but a long report is split across
                # several messages — and then "how did it go?" is spread
                # over all of them (#56, @LeeNX).
                from update_engine import UpdateEngine as _UE
                _head = _UE.summarize(self.t, self.t("autoupdate_done"),
                                      results)
                # The list goes to Telegram only: every other channel is
                # a notifier plugin and already got each container's
                # result on its own, so repeating them here is the same
                # outcome twice (#63, @NotRetarded). In Telegram it is
                # the status message's last edit, and the closing line
                # is the count; a status message that cannot hold it
                # (never opened, too long) gets the list here, as before.
                if _pass is not None:
                    # Telegram's closing line comes with the end of the
                    # pass; the other channels get theirs now, as before.
                    _pass.sections.append((_here, list(results)))
                    _pass.box["total"] = _before + _total
                    _more = _pass.box.get("more")
                    if _more is not None and _more():
                        # The pass's closing line comes after the next
                        # host's check, which can take a long time: a
                        # failure held back for it is said now, under
                        # this host's own closing line.
                        # Said under that closing line, the pass's own
                        # one at the end must not say it again when it
                        # is the same words (no other host had anything
                        # to update).
                        _said = _UE.summarize(
                            self.t, self.t("autoupdate_done_on", host=_here),
                            results)
                        if status.release(_said):
                            _pass.box["said_closing"] = _said
                    self.announce(_head, telegram=False)
                elif _one:
                    from live_status import shape
                    _tg = _UE.summarize(
                        self.t, self.t("autoupdate_done_on", host=_one),
                        results)
                    if status.settle(_tg, _shown(results)):
                        self.announce(_tg, detail=status.carried(),
                                      others=_head)
                    else:
                        self.announce(_tg, detail="\n\n" + "\n".join(
                            shape(_shown(results))[0]), others=_head)
                elif status.settle(_head, results):
                    self.announce(_head, detail=status.carried())
                else:
                    self.announce(_head, detail="\n\n" + "\n".join(results))

                # Remove fully-processed auto-updates from pending. Major-pending
                # entries stay in pending so the user can also act on them via
                # the Web UI Update buttons; the dedicated confirm flow uses the
                # major-pending store independently.
                major_names = {(p[3], p[0]) for p in major_pending_now}
                processed = {(_host_of(a), a["name"]) for a in auto_updates
                             if (_host_of(a), a["name"]) not in major_names}
                remaining = [u for u in updates
                             if (_host_of(u), u["name"]) not in processed]
                # `updates` is ONE host's worth, so writing it as the whole
                # file used to delete every other host's pending entries —
                # and with them their Web UI badges and buttons (#7). Carry
                # the foreign entries over verbatim, exactly the way
                # UpdateChecker.check_all merges its own result in. On a
                # single-host install nothing is foreign; what is written is
                # the file's own entries. One difference from before, which
                # I measured with a stand-in batch: an entry held back as a
                # major update used to be written from the in-memory copy
                # the batch had added the link and the network owner's name
                # to, and is now written as the check left it. I found no
                # reader of either key in the list, and both are asked
                # again at the next batch.
                #
                # Read, filter and write are one step under
                # `pending.LOCK`, like every other writer of the file.
                # What goes out of the list read there is only what this
                # batch processed: `updates` is from before the batch,
                # minutes ago, and an entry a check merged in meanwhile
                # (or carried over for a container it could not
                # re-verify) is not in it. `remaining` is only for a file
                # that cannot be read. A write that fails (the data
                # directory full) is said as that. Left to rise it landed
                # in the scheduler's walk as a host that dropped out,
                # though the updates had run.
                import pending as _pending
                try:
                    with _pending.LOCK:
                        fresh = _pending.load(self.config.pending_file)
                        if fresh is None:
                            others = []
                            mine = remaining
                        else:
                            _own = [isinstance(e, dict)
                                    and _host_of(e) in batch_hosts
                                    for e in fresh]
                            others = [e for e, o in zip(fresh, _own)
                                      if not o]
                            mine = [e for e, o in zip(fresh, _own)
                                    if o and (_host_of(e), e.get("name"))
                                    not in processed]
                        _pending.write(self.config.pending_file,
                                       others + mine)
                except OSError as _e:
                    # Said once per scheduled pass, not once per host: the
                    # walk opens `_pending_full_said`, the same folder and
                    # error are the same sentence.
                    _said = getattr(self, "_pending_full_said", None)
                    _key = (self.config.pending_file, _e.errno)
                    from update_engine import unwritten_once
                    if unwritten_once(_said, _key, bool(success_count)):
                        # "The updates ran" only when one did; with
                        # none it is the sentence that only says the
                        # list stays as it was. A host that updated
                        # something says its own even when an earlier
                        # host that did not has said its weaker one.
                        self.announce(self._pending_unwritten(
                            _e, success_count))
        finally:
            # Release the update mutex if we claimed it for this batch.
            # try/finally guarantees release even if a send_message /
            # atomic_write above raised — otherwise the lock would leak and
            # block every future update.
            if auto_lock_held:
                self.engine.release_update(after=self._run_queued_selfupdate)

        # Said once per state, not once per run. `policy_blocked`,
        # `age_blocked` and `skipped_window` are recomputed from the
        # pending list on every scheduled check, so a closed window or a
        # capped policy repeated the same sentence every tick — harmless
        # while it was Telegram's alone, and ten containers × three
        # plugins × an hourly cron once these went through the seam.
        # The signature is in memory on purpose: after a restart you get
        # one reminder of what is still held, which is worth having.
        _held_seen = getattr(self, "_held_notices", None)
        if _held_seen is None:
            _held_seen = self._held_notices = {}

        def _say_once(kind, signature, text, **kw):
            if _held_seen.get(kind) == signature:
                return
            _held_seen[kind] = signature
            self.announce(text, **kw)

        # The second try of a put-back batch (`again`) said none of the
        # three held notices below: the first call of it did, before it
        # found the lock held (they touch no container, so they ran
        # anyway). Said again, a pass over several hosts repeated its
        # window sentence once per put-back batch.
        if again is not None:
            skipped_window, policy_blocked, age_blocked = [], [], []

        # Window-skipped: tell the user once so they're not surprised
        if skipped_window:
            names = ", ".join(f"`{u['name']}`" for u in skipped_window)
            # Through the seam, not the Telegram door. These containers
            # are held back and never enter `notify_list` below, so until
            # now no other channel learned the update existed at all.
            _say_once("window", names,
                      self.t("window_skipped", names=names))

        # Policy-held: tell the user once per container that a newer version
        # exists but was capped by the update policy. It stays in pending
        # (surfaced in the "Updates Available" list below), so /update or a
        # policy change can still apply it.
        for u, level, old, new in policy_blocked:
            # The container rides `notify_list` below, so other channels
            # already learn an update exists — but not that a policy held
            # it, nor which bump. That reason was Telegram's alone.
            _say_once(f"policy:{u['name']}", (level, old, new),
                      self.t("policy_held", name=u["name"], level=level,
                             old=old, new=new))

        # Age-held: the image exists but is younger than the operator is
        # willing to install unattended. Same treatment as a policy hold —
        # one message, and the update stays pending so it applies on a
        # later tick once the image has aged, with nobody doing anything.
        for u, days, required in age_blocked:
            _say_once(f"age:{u['name']}", (days, required),
                      self.t("age_held", name=u["name"], days=days,
                             required=required,
                             remaining=max(1, required - days)))

        # Major-confirm queue: send confirmation prompt(s). The callback
        # payload carries the host (#7) so confirming the NAS's `plex` can't
        # resolve to the local one; it stays the bare name for local
        # containers, which is every container on a single-host install.
        for name, old_ver, new_ver, host_name in major_pending_now:
            keyboard = self._major_keyboard(
                self._update_one_key({"name": name, "host": host_name}))
            unsaved = ""
            if not self._major_stored(host_name, name):
                # The batch could not store the request (the data
                # directory full): Confirm and Skip would both answer
                # "No pending major update", and the Web UI has nothing
                # to apply either. No buttons then, and why. The entry
                # stays in the pending list, so the next pass asks again.
                keyboard = None
                unsaved = "\n\n" + self.t(
                    "major_confirm_unsaved",
                    path=os.path.dirname(self.config.major_pending_file)
                    or self.config.major_pending_file)
            # The keyboard is Telegram's and stays Telegram's; the seam
            # hands the markup to that leg only. Everyone else at least
            # learns that a confirmation is waiting, which they could not
            # before — the Web UI can apply it.
            self.announce(
                self.t("major_confirm_prompt", name=name,
                       tag=self._entry_host_tag({"host": host_name}),
                       old=old_ver, new=new_ver) + unsaved,
                reply_markup=keyboard)

        # Notify about remaining updates (this is auto-triggered from the
        # scheduler — respect quiet hours). Policy-held updates ride along in
        # the "Updates Available" list so the user keeps seeing that a newer
        # version exists, alongside the dedicated "held back" note above.
        notify_list = (manual_updates + [b[0] for b in policy_blocked]
                       + [b[0] for b in age_blocked])
        # Not on the second try of a put-back batch: the first call said
        # these, and nothing in this list changes with the batch.
        if notify_list and again is None:
            self.notify_updates(notify_list, auto=True)

        return success_count

    def _enrich_with_source_url(self, *a, **k):
        return self.engine._enrich_with_source_url(*a, **k)

    def _display_name(self, *a, **k):
        return self.engine._display_name(*a, **k)

    @staticmethod
    def _version_badge(u):
        from update_engine import UpdateEngine
        return UpdateEngine._version_badge(u)

    def notify_updates(self, updates, auto=False):
        if not updates:
            return
        # Enrich each update with a `source_url` once so all downstream
        # surfaces (Telegram markdown link, Discord embed, notifier
        # webhook payload) share the same value. Resolved in priority
        # order: manual override → OCI source label → image.url label →
        # registry overview heuristic (#20).
        self._enrich_with_source_url(updates)

        # v1.22.0: sort by Container Group position so the HEAD of each
        # group appears first, followed by its members in order, then
        # orphan containers (= not in any group) at the end. Reported by
        # @famewolf in #2: with a Gluetun+dependents stack, gluetun was
        # showing up LAST in the notification, making cascade-debugging
        # harder. Mirrors the existing sort in handle_autoupdates.
        # Groups belong to a host (#7), so the position table is keyed by
        # (host, container): the NAS's `plex` must not inherit the local
        # `plex`'s group slot. One store read per host, cached.
        _groups_cache = {}

        def _groups_of(u):
            host = self._pending_host(u)
            if host not in _groups_cache:
                _groups_cache[host] = self._store_for(host).get_groups() or {}
            return _groups_cache[host]

        group_position = {}  # (host, container_name) → (group_id, position)
        for u in updates:
            host = self._pending_host(u)
            for gid, g in _groups_of(u).items():
                for pos, cname in enumerate(g.get("containers") or []):
                    group_position[(host, cname)] = (gid, pos)

        def _gp_of(u):
            return group_position.get((self._pending_host(u), u["name"]))

        def _sort_key(u):
            gp = _gp_of(u)
            if gp is None:
                return (1, "", 0)  # orphans after groups
            return (0, gp[0], gp[1])
        updates = sorted(updates, key=_sort_key)

        # One host of several (UX2): the heading names it, and the lines
        # and buttons drop their `@host`. A message mixing hosts (the Web
        # UI's check sends one) keeps the marker where it is — there it
        # is what tells two `web`s apart — and a single-host install
        # names no host at all.
        _hosts = {self._pending_host(u) for u in updates}
        one_host = next(iter(_hosts)) if (
            len(_hosts) == 1 and self._multi()) else None
        head = self.t("updates_head_one" if len(updates) == 1
                      else "updates_head_many", count=len(updates))
        if one_host is not None:
            head += f" · `{one_host}`"

        names = []
        for u in updates:
            size = u.get('size', '?')
            created = u.get('created', '?')
            # HEAD badge for the first member of a group (matches the
            # Web UI Groups page badge added in v1.21.0). Only emitted
            # when the user has at least two members in the group —
            # single-container groups have no HEAD semantics.
            head_badge = ""
            gp = _gp_of(u)
            if gp and gp[1] == 0:
                gid = gp[0]
                if len(((_groups_of(u).get(gid) or {}).get("containers") or [])) > 1:
                    head_badge = " 👑"
            # Container name becomes a markdown link when we have a
            # source URL — Telegram's parse_mode=Markdown renders
            # [text](url) as a tap-to-open hyperlink. Falls back to
            # plain `name` when no URL is available. Shared with the
            # result-message paths via _display_name().
            shown = (self._display_name(u, host=False) if one_host
                     else self._display_name(u))
            # The date is the build date of the image the container runs
            # now; "Current: …" read like "the newest is from …" (UX4).
            # No 🐳 for a Compose container: it sat where the 🔖 version
            # goes and told nobody anything they act on.
            names.append(f"• {shown}{head_badge} ({u['image']}){self._version_badge(u)}\n  📦 {size} | 🗓️ {self.t('update_image_from', date=created)}")
            # The container carrying our connection to its host: its line
            # says why it is only reported and how to do it there.
            if u.get("endpoint_guard"):
                names[-1] += f"\n  {u['endpoint_guard']}"
        text = head + "\n\n" + "\n".join(names)

        # Snapshot this notification's exact container set, keyed by a
        # short token carried in the "Update all" button. So tapping
        # "Update all" updates THESE containers, not whatever the latest
        # check has since written to pending_updates.json (#2, @famewolf).
        # We store a shallow copy of the dicts so a later pending-file
        # rewrite can't mutate the snapshot.
        self._snapshot_seq += 1
        token = f"{self._snapshot_boot}{self._snapshot_seq}"
        self._update_snapshots[token] = [dict(u) for u in updates]
        # Cap the snapshot store (FIFO) so it can't grow without bound.
        if len(self._update_snapshots) > 20:
            self._update_snapshots.pop(next(iter(self._update_snapshots)), None)

        # One button per container, two to a row (UX3), all/skip at the
        # bottom. No size on the button: the line above already says it.
        buttons = []
        for u in updates:
            # No button for an update this would refuse: the line above
            # says how to do it on the host.
            if u.get("endpoint_guard"):
                continue
            buttons.append(
                {"text": f"🔄 {u['name']}"
                         f"{'' if one_host else self._entry_host_tag(u)}",
                 "callback_data": f"update_one:{self._update_one_key(u)}"})
        keyboard = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        keyboard.append([
            {"text": self.t("update_all_btn"), "callback_data": f"update_all:{token}"},
            {"text": self.t("manual_btn"),
             "callback_data": f"update_skip:{token}"}
        ])

        reply_markup = {"inline_keyboard": keyboard}
        self.send_message(text, reply_markup, auto=auto)

        # Also notify external channels (notifier itself respects quiet hours)
        if self.notifier:
            self.notifier.send_updates_available(updates)

    def notify_no_updates(self):
        self.send_message(self.t("all_up_to_date"))

    def _build_events_msg(self, limit=15):
        """`/events` reply — the most recent monitor events from the
        persisted log, rendered through the same monitor_* keys as the
        live notifications (#2). Newest first. Read and picked by the
        core (`readouts`); this only lays out the lines.

        The file's shape is not checked here, unlike in Discord and the
        Web UI. A log that parses as an empty value (null, 0, {}, "",
        false) reads as no events (`read_events`); one that parses as
        any other non-list, or a list holding something that is not an
        object, raises out of this, as it always has (the ev_* rows of
        test_readouts_core)."""
        events = readouts.read_events(
            getattr(self.config, "monitor_events_file", None))
        if not events:
            return self.t("events_empty")
        lines = [self.t("events_header", count=min(limit, len(events)))]
        for ev in readouts.latest(events, limit):
            lines.append(f"`{ev.get('timestamp', '')}` "
                         f"{readouts.event_text(self.t, ev)}")
        return "\n".join(lines)

    @staticmethod
    def _human_gb(n):
        """Bytes as GB from ~1 GB up, MB below — the same rule the rest of
        the project uses, because 512 MB should not read as 0.5 GB."""
        gib = n / (1024 ** 3)
        return f"{gib:.1f} GB" if gib >= 1.0 else f"{n / (1024 ** 2):.0f} MB"

    def _build_checkimages_msg(self, reclaim_bytes, auto_cleanup,
                               breakdown=None, grace=None):
        """`/checkimages` reply — how much `/cleanup` would free right now.
        Nothing-to-clean and auto-cleanup states each get a clear line so
        the reply is answer-in-glance, not a puzzle."""
        v = readouts.reclaim(reclaim_bytes, auto_cleanup, grace)
        if v.empty:
            return self.t("checkimages_none")
        # One decimal and a space before the unit, the same as every
        # other size this project prints: Docker's own "8.534MB" reads as
        # 8534 MB wherever a dot is the thousands separator (#63).
        from update_checker import UpdateChecker as _UC
        size = _UC._human_bytes(v.bytes)
        msg = self.t("checkimages_reclaimable", size=size)
        if v.auto_cleanup:
            msg += "\n" + self.t("checkimages_auto_on")
        else:
            msg += "\n" + self.t("checkimages_auto_off")
        if v.held:
            held, total, hours = v.held
            msg += "\n" + self.t("checkimages_grace_held", held=held,
                                 total=total, hours=hours)
        return msg

    def _build_dry_run(self, updates, checker):
        """Read-only preview of what applying the pending updates WOULD do —
        the recreate path (compose vs standalone), dependents that would be
        restarted, and major-version jumps that would prompt confirmation.
        Performs no changes (roadmap dry-run, #2).

        What each update would do — the path, the dependents, the major
        jump — is the core's (`readouts.dry_run`); this lays it out."""
        self._enrich_with_source_url(updates)
        from update_engine import host_store
        steps = readouts.dry_run(
            updates, store_for=lambda h: host_store(self, h),
            is_major=lambda u: self._is_major_bump(u, checker))
        lines = [self.t("dryrun_title")]
        for step in steps:
            u = step.update
            size = u.get("size", "?")
            created = u.get("created", "?")
            # The same line as "Updates Available" (UX4); how a Compose
            # container is recreated is the path line below.
            block = [f"\n• {self._display_name(u)} ({u['image']})"
                     f"\n  📦 {size} | 🗓️ "
                     f"{self.t('update_image_from', date=created)}"]
            if step.compose_service:
                block.append("  " + self.t("dryrun_path_compose",
                                           service=step.compose_service))
            else:
                block.append("  " + self.t("dryrun_path_standalone"))
            if step.dependents:
                deps = ", ".join(f"`{d}`" for d in step.dependents)
                block.append("  " + self.t("dryrun_dependents", deps=deps))
            if step.major:
                block.append("  " + self.t("dryrun_major",
                                           old=step.major[0],
                                           new=step.major[1]))
            lines.append("\n".join(block))
        lines.append("\n" + self.t("dryrun_footer"))
        return "\n".join(lines)

    def _resolve_group(self, arg, store=None):
        """Resolve a /groups argument to (group_id, group_dict). Matches the
        opaque slug or the display name, case-insensitively, then falls back
        to a unique partial match. Returns (None, None) if nothing matches or
        the partial is ambiguous.

        `store` is the host's state view (#7) — groups belong to a host, so
        looking one up has to say which. Omitted it is this instance's own,
        i.e. the local host / the whole store on a single-host install.
        The matching itself is the core's (`readouts.resolve_group`)."""
        return readouts.resolve_group(
            store if store is not None else self.store, arg)

    def _running_names(self, backend=None):
        """Set of currently-running container names (one docker call).
        `backend` picks the host to ask (#7); default is the local one."""
        try:
            r = (backend or self.backend).run(
                ["ps", "--format", "{{.Names}}"], timeout=10)
            if r.returncode == 0:
                return set(r.stdout.split())
        except (subprocess.SubprocessError, OSError):
            pass
        return set()

    def _build_groups_list(self, store=None):
        """Read-only overview of all Container Groups (#2 roadmap /groups).
        `store` scopes it to one host (#7); default is this instance's."""
        rows = readouts.group_rows(
            store if store is not None else self.store)
        if not rows:
            return self.t("groups_none")
        lines = [self.t("groups_title")]
        for g in rows:
            rd = " 🔁" if g.restart_dependents else ""
            if len(g.members) > 1:
                body = "👑 `" + g.head + "` → " + ", ".join(
                    f"`{m}`" for m in g.followers)
            elif g.members:
                body = "`" + g.members[0] + "`"
            else:
                body = "—"
            lines.append(f"\n• `{g.name}` ({len(g.members)}){rd}\n  {body}")
        lines.append("\n" + self.t("groups_list_hint"))
        return "\n".join(lines)

    def _build_group_detail(self, arg, store=None, host=None):
        """Detail for one group + an optional restart-dependents button.
        Returns (text, reply_markup).

        `store`/`host` name the managed host the group belongs to (#7).
        Both default to the local one, which is the only one a single-host
        install has."""
        gid, g = self._resolve_group(arg, store)
        if not g:
            return self.t("groups_not_found", name=arg), None
        # Ask the group's own host which members are up. Resolved only for a
        # genuinely remote host so the local call stays the zero-argument one
        # it has always been.
        remote = readouts.is_remote(host)
        if remote:
            running = self._running_names(host.backend)
        else:
            running = self._running_names()
        d = readouts.group_detail(gid, g, running, remote=remote)
        lines = [self.t("group_detail_title", name=d.name)]
        lines.append(self.t("group_detail_rd_on") if d.restart_dependents
                     else self.t("group_detail_rd_off"))
        lines.append("")
        for mem in d.members:
            icon = "🟢" if mem.running else "⚪"
            crown = " 👑" if mem.head else ""
            lines.append(f"{icon} `{mem.name}`{crown}")
        markup = None
        # Which group gets the button is the core's call (local groups
        # only, see `readouts.group_detail`). Single-host installs are all
        # local, so it appears exactly where it always did.
        if d.offer_restart:
            markup = {"inline_keyboard": [[
                {"text": self.t("group_restart_deps_btn"),
                 "callback_data": f"restart_deps:{d.gid}"}]]}
        return "\n".join(lines), markup




    def _selfupdate_ctx(self):
        """The context a self-update runs in.

        main.py builds one and shares it with the Discord side, so both
        report through the same all-channel seam. Without one — a bare
        bot in a test, or anything constructing its own — this instance
        stands in, which is exactly what it did before the extraction.
        """
        return getattr(self, "selfupdate_ctx", None) or self

    def _handle_selfupdate(self, target=None, reply_to=None):
        """Start a self-update. The coordination lives in the core (#63).

        Kept as a method because the Web UI and the update flows call it
        by this name; it hands straight through to `selfupdate.start`.
        """
        # Replies go back here — the person asked in Telegram. The
        # events (found an update, restarting) still reach every channel
        # through the shared seam (#63).
        # `reply_to` rides along for a front end whose replies are
        # private: it is written into the self-update marker, the only
        # thing here that survives the restart, so the process that comes
        # back can answer by DM instead of announcing in the channel
        # (#63, @NotRetarded).
        selfupdate.start(self._selfupdate_ctx(), target,
                         reply=self.send_message, reply_to=reply_to)

    def cleanup_guarded(self, checker):
        """Image cleanup under the update lock — `UpdateEngine.cleanup_guarded`
        with Telegram's words and Telegram's self-update handoff.

        Kept here because the scheduler and the Web UI reach it through
        the bot. Returns (ok, msg) from cleanup_images, or (None,
        busy sentence) when an update flow holds the lock.
        """
        ok, msg = self.engine.cleanup_guarded(
            checker, after=self._run_queued_selfupdate)
        if ok is None:
            return None, self.t(msg)
        return ok, msg

    def _run_queued_selfupdate(self):
        """Run a self-update that queued behind a container batch.

        Called by every update flow right after it releases the lock. The
        rule about what may and may not run after a crashed batch lives
        in the core with the rest of the coordination (#63).
        """
        selfupdate.run_queued(self._selfupdate_ctx())








    def check_selfupdate_auto(self, defer_check=False):
        """Automatic selfupdate check — triggered by the scheduler when
        AUTO_SELFUPDATE=true. Skips the cycle (returns False) when any
        update flow holds the lock — killing a manual batch mid-flight is
        the same hazard as the manual /selfupdate case (#2, @famewolf);
        the next scheduled tick simply retries. Holds the lock through
        its own pull+swap so no batch can start mid-self-update.

        Only the scheduler comes here. The Web UI button and /selfupdate
        are one door (`selfupdate.start`), which takes an image a
        rollback left out and ignores MIN_IMAGE_AGE_DAYS; this one does
        neither.
        """
        if not self.engine.claim_update():
            if selfupdate.stopping.is_set():
                print("Selfupdate check: skipped — Docksentry is being "
                      "stopped.")
            else:
                print("Selfupdate check: skipped — another update flow is "
                      "running.")
            return False
        try:
            return self._check_selfupdate_auto_locked(defer_check)
        finally:
            # Kept held once the helper is swapping the container, and
            # nothing in the release may raise — both live in the door
            # now (see UpdateEngine.release_update for why). No `after`:
            # a /selfupdate queued during this check is handed on by the
            # release itself, which falls back to the engine's hand-over
            # when it is given none (F4, A02).
            self.engine.release_update()

    def _check_selfupdate_auto_locked(self, defer_check=False):
        """Body of check_selfupdate_auto; only ever called with the
        update lock held (see wrapper above).

        When `defer_check` is True (called from a cron tick that is about
        to also run a container-update check), we write a deferred-check
        marker before triggering the restart. The freshly-booted process
        picks up that marker and runs the container-update check
        immediately, so the user gets a single linear story:
            "self-updating…" → restart → "checking your containers…"
        instead of running the check on the *old* code first and then
        killing the bot mid-conversation with a self-update.

        Returns:
            True  — a self-update was applied; this process is about to
                    be replaced by the helper container (or is being
                    stopped anyway). Caller should return out of the
                    current cron tick.
            False — no update available, the inspect/pull failed, or
                    the swap did not happen (said on every channel, the
                    deferred-check marker removed). Caller continues
                    with the rest of the tick.
        """
        # Robust self-resolution (see _handle_selfupdate / #41) — works even
        # where $HOSTNAME isn't directly inspect-resolvable.
        # Every exit below PRINTS its reason. Until the Web UI button
        # went through `selfupdate.start` this was the ONLY self-update
        # path on headless installs (Web UI button with Telegram off), and
        # it is still the one whose only reader is the log: its silent
        # `return False`s made a failing podman pull indistinguishable
        # from "already up to date" — @LeeNX chased exactly that ghost in
        # #43/#46.
        from update_checker import UpdateChecker as _UC
        import container_backend
        # This one is what we are rebuilt from, so no replaced characters.
        with container_backend.strict_bytes():
            config = _UC.inspect_self()
        if not config:
            print("Selfupdate check: FAILED — can't inspect own container.")
            return False
        own_image = config["Config"]["Image"]
        old_id = config["Image"]
        old_created = config.get("Created", "")[:10]
        # A helper still watches the version the last self-update brought
        # (F8): this swap would remove it — no verdict, no rollback (F8
        # review). The next tick looks again. Asked through the local
        # backend, as /restart and /selfupdate ask.
        if selfupdate.helper_watching(
                self.config, config["Name"].lstrip("/"),
                getattr(getattr(self, "backend", None), "run", None)):
            print("Selfupdate check: skipped — a self-update helper is "
                  "still watching the new version.")
            return False
        if selfupdate.settling_now():
            print("Selfupdate check: skipped — this version still watches "
                  "itself after a self-update whose watch a restart cut "
                  "off.")
            return False
        if selfupdate.old_beside_running(
                getattr(getattr(self, "backend", None), "run", None)
                or selfupdate._local_run(), config["Name"].lstrip("/")):
            print(f"Selfupdate check: skipped — I run as "
                  f"{config['Name'].lstrip('/')} beside "
                  f"{config['Name'].lstrip('/')[:-4]}, which runs too.")
            return False
        # The image a rollback left out, running now with no watch on it:
        # a /selfupdate took it again and it stayed (F8 review).
        selfupdate.forget_refused(self.config, old_id)
        print(f"Selfupdate check: pulling {own_image} "
              f"(running {old_id[:19]}, created {old_created})...")

        pull_timeout = selfupdate.pull_timeout_of(self.config)
        try:
            pull = subprocess.run(
                ["docker", "pull", own_image],
                capture_output=True, text=True, errors="replace",
                timeout=pull_timeout
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            print(f"Selfupdate check: FAILED — pull of {own_image!r} "
                  f"did not finish ({type(e).__name__}, PULL_TIMEOUT "
                  f"{pull_timeout:g} s): {str(e)[:200]}")
            return False
        if pull.returncode != 0:
            print(f"Selfupdate check: FAILED — pull of {own_image!r} "
                  f"returned {pull.returncode}: {pull.stderr.strip()[:300]}")
            return False

        # Check if image changed
        try:
            new_inspect = subprocess.run(
                ["docker", "inspect", "--format", "{{.Id}}||{{.Created}}",
                 own_image],
                capture_output=True, text=True, errors="replace",
                timeout=selfupdate.INSPECT_TIMEOUT
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            print(f"Selfupdate check: FAILED — inspect of {own_image!r} "
                  f"after the pull gave no answer "
                  f"({type(e).__name__}): {str(e)[:200]}")
            return False
        parts = new_inspect.stdout.strip().split("||")
        new_id = parts[0]
        new_created = parts[1][:10] if len(parts) > 1 else "?"
        # No id is no answer, not a different image: without this an
        # inspect that failed read as "" != old_id and swapped.
        if new_inspect.returncode != 0 or not new_id:
            print(f"Selfupdate check: FAILED — inspect of {own_image!r} "
                  f"after the pull returned {new_inspect.returncode}: "
                  f"{(new_inspect.stderr or '').strip()[:300]}")
            return False

        if (selfupdate.canon_image_id(new_id)
                == selfupdate.canon_image_id(old_id)):
            print(f"Selfupdate check: already up to date ({new_id[:19]}).")
            return False
        # The image a self-update just rolled back from (F8): the tag
        # still points at it, and taking it again on every tick is
        # minutes on a failing version and a rollback message each time.
        # /selfupdate and the Web UI button are somebody asking and do
        # not come through here. The ids compared in one form: with the Podman CLI they come
        # bare, the refused one is kept as `sha256:…` (review of 1391caf).
        if selfupdate.canon_image_id(new_id) == selfupdate.refused_image(
                self.config):
            print(f"Selfupdate check: skipped — {new_id[:19]} was "
                  f"rolled back, it did not stay up. Waiting for a "
                  f"newer image; /selfupdate or the Web UI button "
                  f"still takes this one.")
            return False
        # Never backwards on its own: a 2.19.x hotfix tagged after 3.0.0
        # would otherwise have taken this install back to 2.19 overnight.
        # Going back stays possible, on purpose, with a version named.
        older = selfupdate.older_than_running(own_image)
        if older is None:
            print(f"Selfupdate check: held back — the version label of "
                  f"{own_image} could not be read (the daemon gave no "
                  f"answer), so it is not known whether it is older than "
                  f"the running version. Asking again at the next check.")
            return False
        if older:
            print(selfupdate.not_backwards_line(own_image, older, self.config))
            return False
        # MIN_IMAGE_AGE_DAYS counts for Docksentry too, and so does
        # `docksentry.min-age` on its own container: unattended, an image
        # that is only days old is not the one to be first on. Said in
        # the log and nowhere else, as the other automatic holds are not
        # said per tick; the pull above already has it on this host, so
        # the next tick finds it still different and asks again until
        # it has aged. A person pressing the button or typing
        # /selfupdate has decided and does not come through here.
        own_labels = (config.get("Config") or {}).get("Labels") or {}
        held = selfupdate.age_hold(
            self.config, config["Name"].lstrip("/"), own_labels,
            new_created)
        if held:
            import channels
            print(f"Selfupdate check: held back — {own_image} "
                  f"({new_id[:19]}) was built {held[0]} day(s) ago and "
                  f"MIN_IMAGE_AGE_DAYS / docksentry.min-age asks for "
                  f"{held[1]}. Asking again at the next check; "
                  + ("/selfupdate or the Web UI button takes it now."
                     if channels.has_chat_command(self.config) else
                     "the Web UI button takes it now."))
            return False
        print(f"Selfupdate check: update found {old_id[:19]} -> {new_id[:19]} "
              f"({old_created} -> {new_created}) — starting selfupdate.")

        # Notify and update
        own_name = config["Name"].lstrip("/")

        # Write deferred-check marker BEFORE triggering the restart so the
        # freshly-booted process can pick up where we left off. Best-effort
        # — if writing fails the worst case is the user has to wait until
        # the next cron tick for the container-update check.
        if defer_check:
            try:
                from datetime import datetime
                from container_store import atomic_write_json
                atomic_write_json(
                    self.config.deferred_check_file,
                    {
                        "trigger_time": datetime.now().isoformat(timespec="seconds"),
                        "reason": "post-selfupdate",
                    },
                )
            except OSError as e:
                print(f"Failed to write deferred-check marker: {e}")

        # Send a single combined notification when defer_check is on, so
        # the user sees one story instead of two unrelated messages.
        version_line = selfupdate.version_line(self, own_image)
        if defer_check:
            msg = (
                self.t("selfupdate_auto") + "\n"
                + version_line
                + self.t("selfupdate_dates", new=new_created, old=old_created) + "\n"
                + self.t("selfupdate_releases_link") + "\n"
                + self.t("selfupdate_restarting_then_check")
            )
        else:
            msg = (
                self.t("selfupdate_auto") + "\n"
                + version_line
                + self.t("selfupdate_dates", new=new_created, old=old_created) + "\n"
                + self.t("selfupdate_releases_link") + "\n"
                + self.t("selfupdate_restarting")
            )
        # One text, every channel, past the quiet gate on both legs —
        # which is `tell`. It was two calls that had to be kept in step
        # by hand (#19).
        self.announce_urgent(msg)

        # Record in history BEFORE _do_selfupdate kills us — otherwise the
        # entry never gets written (#13). Same data path as the manual
        # /selfupdate handler.
        selfupdate.save_history(self, own_name, own_image, old_created,
                                new_created, own_id=config.get("Id") or "",
                 no_helper_log=selfupdate.no_data_mount(self, config))

        # Reuse the selfupdate logic — this blocks for ~30s while the
        # helper container stops us. Caller should treat this as a
        # one-way call.
        # In the shared context, as a manual start runs in: what the swap
        # says when it does not happen goes where the announcement above
        # went. This passed the bot itself until the third review of the
        # self-update edge cases; the bot had no `tell`, and on this path
        # "did not happen", "could not be confirmed" and "is being stopped"
        # reached no channel (measured on 73505a7). With no asker the
        # context's replies go to the seam too, so a helper image that
        # cannot be pulled is no longer said in Telegram alone.
        ctx = self._selfupdate_ctx()
        selfupdate.swap(ctx, config, own_name, own_image)
        # `swap` returns either way. The flag still up: the helper has it
        # from here, or this process is being stopped. Down: the swap did
        # not happen, `swap` has said so on every channel, and the check
        # this tick came for runs now, here — so the marker that would
        # hand it to the next boot goes. Until the F4 review this said
        # "applied" whatever `swap` did, and the scheduler's loop ended
        # with that tick: no scheduled check, disk check or monitor until
        # a restart (measured on 5e04b2d, a `docker rm -f` of the helper
        # that timed out; a helper that failed to start did the same).
        if getattr(ctx, "_swap_in_flight", False):
            return True
        if defer_check:
            import os
            try:
                os.remove(self.config.deferred_check_file)
            except OSError:
                pass
        print("Selfupdate check: the self-update did not happen — going "
              "on with this run.")
        return False

    def run_updates(self, updater, updates=None, queued_note=None,
                    decided=None, keyboard=None):
        """Run a batch of container updates.

        When `updates` is provided (a list of update dicts from a
        notification snapshot, v1.23.3), exactly those containers are
        updated and only their names are removed from the pending file
        afterward — so "Update all" acts on the set the notification
        actually showed. When `updates` is None (legacy bare-"update_all"
        callback, or programmatic callers), the current pending file is
        read and the whole file is cleared on completion as before.

        `queued_note` is a line added under the answer when the batch is
        queued instead of run and at least one of it waits on the queue:
        a busy `/update <glob>` queues only what the pending list holds
        and says that the rest was not checked.

        `decided(how)` is called once, as soon as it is clear what
        happens, before anything is said: "started", "queued" (something
        of it waits on the queue), "refused" (nothing runs and nothing
        waits) or "held" (every entry is pinned or excluded, and only the
        result goes out). The "Update all" button answers its toast from it: the
        toast used to say "Updates are starting..." before any of this
        was known, also over "queued" and "queue full" (Q16 review).
        `keyboard` is the tapped message's own, sent back under "queue
        full": the tap took the buttons away, and "tap again" needs one.
        """
        told = []

        def decide(how):
            if decided is not None and not told:
                told.append(how)
                decided(how)

        # Atomic claim of the shared update mutex, or the queue. If any
        # other update flow (single-container, major-confirm, the
        # scheduler's auto-update pass, the Web UI, Discord) holds it,
        # the whole set goes on the engine's queue and the drainer runs
        # it once the lock is free (Q16). Until then this answered "an
        # update is already running" and dropped it: tapping "Update all"
        # under a second host's notification while the first host's
        # batch ran threw the second one away, where tapping its single
        # containers queued them (my own instance, 19.11.2026).
        # try/finally guarantees we always release — the old
        # `update_running = False` only ran at the end, so an exception
        # outside the inner loop would have left the flag stuck True
        # forever, blocking all future updates.
        #
        # The pin list first, before the lock and before the pending file
        # is read or cleared (see `pin_list_unreadable`).
        from update_checker import pin_list_unreadable
        if pin_list_unreadable(updater):
            decide("refused")
            self.send_message(self.t("update_refused_pin_list"))
            return
        import pending as _pending
        from container_store import LOCAL_HOST, host_key
        from_snapshot = updates is not None
        pending_file = self.config.pending_file
        # What would run: the snapshot, or the file as it is now. A free
        # lock reads the file again below, under the claim, as it did.
        asked = updates if from_snapshot else _pending.read(pending_file)
        keys = [host_key(pending_host(u), u.get("name")) for u in asked
                if isinstance(u, dict) and u.get("name")]
        claimed, outcomes = self.engine.claim_or_queue_many(keys)
        if not claimed:
            answer = (self._queued_answer(outcomes) if outcomes
                      else self.t("no_pending_updates"))
            waits = any(a in ("update_queued", "update_already_queued")
                        for _k, a, _p in outcomes)
            decide("queued" if waits else "refused")
            # Only under something that waits: a batch refused as a
            # whole (queue full) or a match that is the one running put
            # nothing on the queue, and "were queued" under that reads as
            # if part of it had gone through.
            if queued_note and waits:
                answer += "\n" + queued_note
            if keyboard and any(a == "update_queue_full"
                                for _k, a, _p in outcomes):
                self.send_message(answer, reply_markup=keyboard)
            else:
                self.send_message(answer)
            return
        # The closing words, while a drain may still take them (UX6).
        closing = hosts_in_order = None
        # The pending list's rewrite, when it failed, and how many
        # containers this run updated: said after the result.
        unwritten, updated = None, 0
        try:
            if not from_snapshot:
                # A missing file and one nothing can read both come back
                # empty and get the answer below; the unreadable one used
                # to raise inside the thread, after the toast.
                updates = _pending.read(pending_file)
                if keys:
                    # Only the hosts this claimed (P1). A check can write a
                    # host into the file between the look above and here,
                    # and that host is not ours: another update may be
                    # running on it. Its entries stay for the next run.
                    claimed_hosts = {pending_host(u) for u in asked
                                     if isinstance(u, dict)
                                     and u.get("name")}
                    updates = [u for u in updates if isinstance(u, dict)
                               and pending_host(u) in claimed_hosts]

            if not updates:
                decide("refused")
                self.send_message(self.t("no_pending_updates"))
                return

            # All per-container work (enrich, group-order sort, netns snapshot,
            # update, cascade, cooldown) runs in the shared engine (#2). The
            # manual path passes auto=False, which skips the maintenance-window
            # filter (already applied at candidate selection) and the
            # ask-before-major gate — tapping "Update all" is itself the
            # explicit "do it now / yes to majors".
            #
            # One batch per host, in the order the hosts first turn up,
            # each with that host's checker — as the Web UI and Discord do.
            # The batch takes ONE checker for its netns snapshot and for a
            # group head's cascade, and with the local one and a mixed list
            # it asked the local daemon about nas's containers and
            # restarted nas's dependents on this machine (T3, measured
            # before Q12). A host the registry does not know keeps the
            # caller's checker; the batch refuses its entries itself.
            #
            # `snapshot_fails_entry`: the snapshot now reaches the remote
            # host, and one that stops answering raises there. That is its
            # own entries' failure, not the end of "Update all" with no
            # summary and nothing taken off the list. The same holds for
            # the local daemon, so a single-host install changes too: a
            # daemon that hangs in the snapshot used to end "Update all"
            # silently with the list untouched; now each container gets
            # its failure line and the snapshot leaves pending, as every
            # other outcome of "Update all" does (batch_host_routing).
            # /update <pattern> runs through here as well, with one host's
            # checker and list: a host that hung in the snapshot ended it
            # the same way, and over several hosts the loop in
            # `_run_batches` never reached the hosts after it. Now that
            # host's entries fail and the next host runs (batch_host_routing).
            # `proactive_cleanup` only until one batch has pruned: it
            # reads the local disk, whichever host the batch is for, so
            # "once per batch" must stay once per "Update all".
            by_host = {}
            for u in updates:
                by_host.setdefault(pending_host(u), []).append(u)
            registry = getattr(self.engine, "hosts", None) or ()

            def checker_on(host_name):
                """The checker a host's batch runs on: the registry's,
                the caller's for local and for a host it does not know."""
                if host_name != LOCAL_HOST:
                    for host in registry:
                        if getattr(host, "name", None) == host_name:
                            return getattr(host, "checker", None) or updater
                return updater
            # Every entry pinned or excluded since the list was written
            # (UX8): nothing will run, so no status opens. It used to open
            # with all of them waiting and close with an empty count, two
            # messages that notify for nothing; now the result alone goes
            # out, one message (`BatchStatus.close` with no status open).
            # The batch still asks each entry itself, labels included.
            quiet_run = _all_held(self, updates, checker_on)
            # The button's toast, once that is known: over a batch where
            # every entry is held nothing starts, and "Updates are
            # starting..." said what the result then took back.
            decide("held" if quiet_run else "started")
            # One message for the whole run (UX1): it opens with every
            # container waiting, is edited as each one starts and ends,
            # and the closing line notifies. It used to be a "Starting
            # update for N containers" and the result at the end.
            # With several hosts managed (UX6): a run on one host names
            # it in its headings and its lines carry no `@host`; a run
            # over several groups its lines under each host. A
            # single-host install reads as before.
            multi = _bot_multi(self)
            one = (next(iter(by_host)) if multi and len(by_host) == 1
                   else None)
            status = batch_status(self, host=one)
            total = len(updates)
            hosts_in_order = list(by_host)
            done_on = {}

            def so_far(host_now=None, now=()):
                if not multi:
                    return results + list(now)
                return [(h, done_on.get(h, [])
                         + (list(now) if h == host_now else []))
                        for h in hosts_in_order]
            # What the batch held back right before its update (Q16g):
            # pinned or excluded since the list was written. Those stay
            # in the pending file.
            results, cleaned, held = [], False, {}
            if not quiet_run:
                batch_step(self, status, so_far(), None, updates, total)
            for i, (host_name, entries) in enumerate(by_host.items()):
                later = [u for h in hosts_in_order[i + 1:]
                         for u in by_host[h]]

                def progress(lines, current, rest, later=later,
                             host_name=host_name):
                    if quiet_run:
                        return
                    batch_step(self, status, so_far(host_name, lines),
                               current, rest + later, total)
                host_checker = checker_on(host_name)
                lines, _sc, _mp = self._process_update_batch(
                    entries, host_checker, auto=False, wait_cooldown=True,
                    proactive_cleanup=not cleaned, snapshot_fails_entry=True,
                    held=held, progress=progress)
                updated += _sc if isinstance(_sc, int) else 0
                results.extend(lines)
                done_on[host_name] = list(lines)
                cleaned = cleaned or bool(
                    getattr(self.engine, "_batch_cleaned", False))

            # Remove only the processed containers from pending — the
            # file may hold others the snapshot didn't include, including
            # same-named ones on other hosts (#7) — and none the batch held
            # back. The bare "Update all" too since P1: it used to clear the
            # file, and another host's update or check may have written it
            # while this ran. The file still goes once nothing is left.
            # A rewrite that fails is said below, after the result.
            unwritten = self._remove_from_pending(
                [pending_key(u) for u in updates
                 if pending_key(u) not in held])

            from update_engine import UpdateEngine as _UE
            head = (self.t("update_result_on", host=one) if one
                    else self.t("update_result"))
            closing = (head, so_far(),
                       _UE.summarize(self.t, head, results))
            # Entries queued behind this run on its one host go on in
            # this status message when the drain works them off (UX6),
            # and the drain closes it: a tap behind "Update all" was
            # four messages that notify and is two. Offered before the
            # release, taken by the drainer the release starts.
            offer = getattr(self.engine, "offer_status", None)
            if not (len(by_host) == 1 and callable(offer) and offer(
                    hosts_in_order[0], status=status, lines=results,
                    done=total)):
                status.close(*closing)
                closing = None
        finally:
            # The hosts it claimed (P1); none named is the whole lock,
            # as the claim was.
            self.engine.release_update(after=self._run_queued_selfupdate,
                                       keys=keys)
        if closing is not None and self.engine.take_status_back(
                hosts_in_order[0]):
            # No drainer took it (a stop, a pass holding the drain).
            status.close(*closing)
        if unwritten is not None:
            self.send_message(self._pending_unwritten(unwritten, updated))

    # ── pending_updates.json, keyed by (host, container) ───────────────
    # The file holds EVERY managed host's pending updates in one flat list
    # (#7), each entry carrying a `host` key. Anything that removes from it
    # must therefore match on the pair, not on the name alone: two boxes may
    # each run an `nginx`, and updating one of them must not make the other's
    # pending entry — its Web UI badge, its update button — disappear.
    # Entries written before #7 have no `host` key and mean the local host,
    # which is also why a single-host install matches exactly as it always
    # did: every entry is `("local", name)` on both sides of the comparison.

    # Both are module-level functions, aliased here for the call sites that
    # read better with a `self.`: the update orchestration runs with several
    # kinds of `self` (the bot, the engine, a test stand-in) and none of them
    # should need a method just to answer "which host is this entry about".
    _pending_host = staticmethod(pending_host)
    _pending_key = staticmethod(pending_key)

    def _remove_from_pending(self, keys):
        """Drop the given entries from pending_updates.json (atomic). No-op
        if the file is missing or unreadable.

        `keys` are `(host, name)` pairs; a bare string is accepted and read
        as the local host, so older/simple callers keep working. The file
        is deleted when nothing is left (the Web update worker removes
        through here too).

        Returns None, or the OSError of a rewrite that failed (the data
        directory full, the file not writable): the entries are still
        listed then, and the caller says so (`_pending_unwritten`) after
        its own result. Raised from here it took that result with it:
        "Update all" never sent its closing message, the Web UI's
        update never sent its result, and "I'll do it manually" raised
        into the listener (each measured with the write made to
        fail)."""
        import pending as _pending
        try:
            _pending.remove(self.config.pending_file, keys,
                            delete_when_empty=True)
        except OSError as e:
            print(f"Could not rewrite {self.config.pending_file}: {clip(e)}")
            return e
        return None

    def _pending_unwritten(self, err, updated):
        """The sentence for a pending list that could not be rewritten,
        in this chat's language (`update_engine.pending_unwritten`)."""
        from update_engine import pending_unwritten
        return pending_unwritten(self.t, self.config.pending_file, err,
                                 updated)

    # Long-polling timing for getUpdates. Telegram holds the request open
    # for LONG_POLL_TIMEOUT seconds; the HTTP socket gets a generous extra
    # buffer so it doesn't trip first on slow networks (TLS handshake, DNS,
    # etc.). HTTP > Long-poll is required by Telegram's docs.
    LONG_POLL_TIMEOUT = 25
    LONG_POLL_HTTP_TIMEOUT = LONG_POLL_TIMEOUT + 15  # = 40s

    def _register_commands_with_telegram(self):
        """Push the bot's command list to Telegram via `setMyCommands`.

        Result: typing `/` in any chat with this bot pops up a native
        Telegram autocomplete picker, with the per-command descriptions
        below. This is the canonical Telegram command-discovery UX and
        removes the need for users to remember command names.

        Descriptions are short (≤ ~80 chars each) because Telegram only
        shows them in a single line in the picker. We use English for
        the picker entries — Telegram's autocomplete is based on the
        user's Telegram client language, not the bot's configured
        language, so EN reaches everyone. Per-language picker entries
        are possible via the `language_code` parameter but it'd be a
        big i18n maintenance burden for marginal benefit; skipped.

        Idempotent and safe to call on every boot."""
        if not self.enabled:
            return
        # Single source of truth at module top — _BOT_COMMANDS — drives
        # both the picker registration here and the /help output below.
        commands = [
            {"command": name, "description": picker_desc}
            for (name, picker_desc, _help_key, _detail_key) in _BOT_COMMANDS
        ]
        try:
            r = self.api_call("setMyCommands", {"commands": json.dumps(commands)})
            if r and r.get("ok"):
                print(f"Telegram command picker registered ({len(commands)} commands)")
            elif r:
                print(f"Telegram command picker: setMyCommands returned not-ok: {r.get('description', r)}")
        except Exception as e:
            # Non-fatal — bot keeps working without the picker.
            print(f"Telegram command picker registration failed (non-fatal): {e}")

    def listen(self, checker, scheduler):
        import time as _time
        self.start_time = _time.time()

        # Headless mode: no Telegram credentials. Don't poll, just block here
        # so the scheduler thread (and Web UI, if enabled) keep running.
        if not self.enabled:
            print("Telegram disabled (no BOT_TOKEN/CHAT_ID). Running headless.")
            while self.running:
                _time.sleep(1)
            return

        # Send-only mode (#2, @famewolf): notifications yes, polling no.
        # Telegram allows one getUpdates consumer per token, so a second
        # app sharing the bot (Home Assistant) fights us for it. We skip
        # BOTH the poll loop AND the startup flush (itself a getUpdates
        # call) AND setMyCommands (which is global per bot and would clobber
        # the other app's command list). sendMessage never conflicts, so
        # notifications keep flowing. Interactive commands are off — the
        # user drives Docksentry from the Web UI instead.
        # Switched off entirely (Connections page) — no polling either,
        # for the same reason send_message returns early: a channel that
        # is off but still answers /status is the confusing state.
        # TELEGRAM_POLLING is a different thing and stays what it was:
        # send-only, for sharing a token with another app.
        if not getattr(self.config, "channel_telegram_enabled", True):
            print("Telegram is switched off (Connections page): no "
                  "notifications, no commands. Turn it back on there.")
            while self.running:
                _time.sleep(1)
            return
        if not getattr(self.config, "telegram_polling", True):
            print("Telegram in send-only mode (TELEGRAM_POLLING=false): "
                  "notifications on, interactive commands off. "
                  "Control Docksentry via the Web UI.")
            while self.running:
                _time.sleep(1)
            return

        # Register our command list with Telegram so users get the
        # native `/` autocomplete picker (with one-line descriptions per
        # command). Idempotent — Telegram just stores the latest set —
        # so calling on every boot is fine and means newly-added commands
        # surface without any setup step on the user's side.
        self._register_commands_with_telegram()

        # Query our own username via getMe and cache it. Needed for
        # `@botname` targeting in multi-bot groups (#25): if the user
        # writes `/check@dockmox-bot`, only the bot whose username is
        # `dockmox-bot` should respond — the v1.18.5 strip was too
        # aggressive and made *every* bot respond regardless.
        self.bot_username = ""
        try:
            r = self.api_call("getMe")
            if r and r.get("ok"):
                self.bot_username = (r.get("result") or {}).get("username", "") or ""
                if self.bot_username:
                    print(f"Bot identified as @{self.bot_username}")
        except Exception as e:
            print(f"getMe failed (non-fatal, @botname targeting disabled): {e}")

        # Flush old updates from queue to prevent replaying commands after restart
        flush = self.api_call("getUpdates", {"offset": -1, "timeout": 0})
        if flush and flush.get("ok") and flush.get("result"):
            offset = flush["result"][-1]["update_id"] + 1
            print(f"Flushed {len(flush['result'])} old updates from queue.")
        else:
            offset = 0

        print("Bot listener started. Waiting for Telegram messages...")

        while self.running:
            try:
                # Long-poll. Timeouts here are expected on flaky networks and
                # are NOT real errors — they're just "no new updates arrived
                # within the long-poll window". quiet_timeout=True suppresses
                # the noisy log line.
                result = self.api_call(
                    "getUpdates",
                    {
                        "offset": offset,
                        "timeout": self.LONG_POLL_TIMEOUT,
                        "allowed_updates": json.dumps(["callback_query", "message", "edited_message"]),
                    },
                    timeout=self.LONG_POLL_HTTP_TIMEOUT,
                    quiet_timeout=True,
                )

                if not result or not result.get("ok"):
                    import time
                    time.sleep(5)
                    continue

                for update in result.get("result", []):
                    offset = update["update_id"] + 1

                    # Callback buttons
                    callback = update.get("callback_query")
                    if callback:
                        self._handle_callback(callback, checker)
                        continue

                    # Text commands (incl. recalled-via-↑ edits, #15)
                    message = self._message_from_update(update)
                    if message:
                        self._handle_message(message, checker, scheduler)

                # Anything queued that no release has worked off yet gets
                # picked up here, by the engine's one drainer. See
                # `UpdateEngine.sweep_queue` for why that is not a rare case.
                self.engine.sweep_queue(self.engine.kick_drain)

            except Exception as e:
                print(f"Bot listener error: {e}")
                import time
                time.sleep(5)

        print("Bot listener stopped.")

    def _sweep_restores(self):
        """Drop restore offers past their deadline.

        The deadline was enforced on the way out only, so a bundle
        nobody answered sat in memory until the next upload — with its
        `settings` section, which carries the source instance's
        persistent keys. One bundle at a time, so this is tidiness
        rather than a leak, but an expired offer holding a copy of
        somebody's settings is not something to keep on purpose.
        """
        pending = getattr(self, "_pending_restores", None)
        if not pending:
            return
        confirm.sweep(pending, self._now(), self.STOP_CONFIRM_TTL)

    # Telegram's button presses, one method per family of callback
    # data (core split, D8). Each takes what `_handle_callback` has
    # already worked out — the press, its data, who pressed, the
    # message it sits under — plus the caller's checker and, for
    # "Update all", the snapshot `/updateall @host` hands in.

    def _cb_stop_cancel(self, callback, data, user_id, msg_id, chat_id, checker, snapshot):
        # Only the one who asked cancels the question, like the answer
        # (`stop_go`): refused before the buttons come off, so the asker
        # keeps them. A bare `stop_cancel` is from before the token and
        # names nobody and no offer from before the restart is left for
        # it to cancel, so it only takes its own buttons off and leaves
        # the table to the live offers of others.
        _stok = data.partition(":")[2]
        _pend = getattr(self, "_pending_stops", None)
        if _pend is None:
            _pend = self._pending_stops = {}
        if _stok and confirm.gate(_pend, _stok, user_id)[0] == \
                confirm.NOT_YOURS:
            self.answer_callback(callback["id"],
                                 self.t("chan_confirm_not_yours"))
            return
        self.answer_callback(callback["id"], self.t("chan_cancelled"))
        if msg_id and chat_id:
            self.remove_buttons(chat_id, msg_id)
        if _stok:
            _pend.pop(_stok, None)

    def _cb_stop_go(self, callback, data, user_id, msg_id, chat_id, checker, snapshot):
        # Everything is re-derived — `lifecycle.act` runs every guard
        # again, because minutes may have passed since the question was
        # asked.
        #
        # Fail closed, the way Discord does — the same `confirm.claim`:
        # no recorded asker, or a different one, and nothing happens. A
        # stop is not the place to be generous about who may answer. The
        # claim comes BEFORE the buttons come off: a refused press leaves
        # the record for its asker (the claim does not pop it), and the
        # asker still needs a button to press. The claim pops the token,
        # so a double tap cannot stop the same thing twice.
        verdict, rec = confirm.claim(
            getattr(self, "_pending_stops", {}), data.split(":", 1)[1],
            user_id, self._now(), ttl=self.STOP_CONFIRM_TTL)
        if verdict == confirm.NOT_YOURS:
            self.answer_callback(callback["id"],
                                 self.t("chan_confirm_not_yours"))
            return
        if msg_id and chat_id:
            self.remove_buttons(chat_id, msg_id)
        if verdict != confirm.CLAIMED:
            # The message keeps the answer; the toast only points at
            # it. Saying the same sentence twice in a row reads like
            # a glitch.
            self.answer_callback(callback["id"], "⏳")
            self.send_message(self.t("chan_confirm_expired"))
            return
        self.answer_callback(callback["id"],
                             self.t("lifecycle_running", action="stop"))
        import lifecycle
        _arg, _targets, _err = self._resolve_targets(rec["raw"],
                                                     write=True)
        if _err:
            self.send_message(_err)
            return
        self._emit(lifecycle.act(
            "stop", _targets or [None],
            backend_for=self._backend_for,
            checker_for=lambda h: self._checker_for(h, checker),
            store_for=self._store_for, partial=rec["arg"],
            busy=self.engine.host_busy),
            # A button under /status names its container, local only by
            # construction: the "add @host" advice is for typed commands.
            hint="" if rec.get("button") else self._host_hint(rec["raw"]))

    def _cb_restore_cancel(self, callback, data, user_id, msg_id, chat_id, checker, snapshot):
        # Only its owner cancels an offer, as Discord's Cancel since A38
        # and this channel's own Restore: someone else's press removed
        # the offer, and the owner's Restore then found it gone, with
        # the file to upload again (pre-tag audit of 3.0, P28). Refused
        # before the buttons come off, so the owner keeps them.
        _ctok = data.partition(":")[2]
        _pend = getattr(self, "_pending_restores", None) or {}
        if _ctok and confirm.gate(_pend, _ctok, user_id)[0] == \
                confirm.NOT_YOURS:
            self.answer_callback(callback["id"], self.t("restore_not_yours"))
            return
        self.answer_callback(callback["id"], self.t("restore_cancelled"))
        if msg_id and chat_id:
            self.remove_buttons(chat_id, msg_id)
        # Only this offer's record, not the whole table. A bare
        # `clear()` was the first fix — `stop_cancel` does that and
        # this did not — and it was wrong here for a reason the stop
        # path does not have: an older offer's message keeps its
        # buttons, so cancelling Monday's file wiped Tuesday's live
        # token and the newer upload answered "that offer is gone".
        # Measured on 17.10.2026. A token-less `restore_cancel` is
        # an old message from before this change; clearing nothing
        # is the safe reading of it.
        if _ctok:
            _pend.pop(_ctok, None)

    def _cb_restore_go(self, callback, data, user_id, msg_id, chat_id, checker, snapshot):
        # The press is the decision, not the file arriving.
        #
        # The ownership gate runs FIRST, and the order matters: the
        # buttons used to come off before it, so a bystander's
        # refused press took the owner's only way to confirm with
        # it and the file had to be uploaded again. Measured on
        # 17.10.2026 — Bob taps, the buttons vanish, the record
        # stays, Alice has nothing left to press. A `/stop` can be
        # re-typed; a restore needs the file back.
        _rtok = data.split(":", 1)[1]
        _verdict, _rrec = confirm.gate(
            getattr(self, "_pending_restores", {}) or {}, _rtok, user_id)
        if _verdict == confirm.NOT_YOURS:
            self.answer_callback(callback["id"],
                                 self.t("restore_not_yours"))
            return
        # Past the gate: buttons off, so a second tap cannot run it
        # twice — the token is popped as well, so even a race only
        # restores once.
        if msg_id and chat_id:
            self.remove_buttons(chat_id, msg_id)
        # "Restoring…" only once it is going to restore. The toast
        # went out before the record was looked at, so an expired
        # or superseded token answered "Restoring…" and then "that
        # offer is gone" — two sentences that contradict each
        # other. `stop_go:` has always checked first and answered
        # `⏳`; this now does the same.
        #
        # No deadline arithmetic here: `_sweep_restores()` at the
        # top of `_handle_callback` has already dropped anything past the
        # TTL, so an expired token simply is not in the table. A
        # second comparison was there for a day and was dead code —
        # and worse than dead, because it made the sweep and the
        # deadline cover each other, so neither could be falsified
        # on its own. One enforcement, one mutation that finds it.
        if _verdict == confirm.GONE:
            self.answer_callback(callback["id"], "⏳")
            self.send_message(self.t("restore_expired"))
            return
        self.answer_callback(callback["id"], self.t("restore_running"))
        text, ok = self._do_restore(_rtok)
        # "Some settings only take effect after a restart" is a thing
        # to *do*, not a thing to read — my own point when I
        # tested this. So offer the restart rather than describing
        # it. Only after a restore that actually applied something.
        self._remember_owner(self.send_message(
            text,
            reply_markup=({"inline_keyboard": [[
                {"text": self.t("restart_now_btn"),
                 "callback_data": "restart_self"},
            ]]} if ok else None)), user_id if ok else None)

    def _cb_restart_self(self, callback, data, user_id, msg_id, chat_id, checker, snapshot):
        # Asked before anything is said or taken away: while a self-update
        # helper still watches, "Restarting…" and the buttons gone came
        # first and "not now" after (F8 review). The buttons stay for a
        # second try. The toast stays empty: in five languages the
        # sentence is longer than the 200 characters Telegram takes for
        # one.
        if selfrestart.selfupdate_watching(self.config, self.backend,
                                           checker):
            self.answer_callback(callback["id"], "")
            self.send_message(self.t("restart_selfupdate_watching"))
            return
        # Same for a running update: asked before the buttons go, so the
        # tap can be repeated when it has ended.
        if selfrestart.update_in_progress(getattr(self, "engine", None)):
            self.answer_callback(callback["id"], "")
            self.send_message(self.t("lifecycle_busy", action="restart"))
            return
        if msg_id and chat_id:
            self.remove_buttons(chat_id, msg_id)
        self.answer_callback(callback["id"], self.t("restart_running"))
        self.restart_self(checker)

    def _cb_update_all(self, callback, data, user_id, msg_id, chat_id, checker, snapshot):
        # Tokenised form (v1.23.3): "update_all:<token>" updates the
        # exact container set that THIS notification showed, looked
        # up from the per-notification snapshot. Bare "update_all"
        # (no token) is the legacy form from notifications sent by
        # older versions still sitting in the chat — fall back to the
        # current pending file as before.
        # `snapshot` may arrive pre-filtered from `/updateall @host`;
        # the button path passes none and looks its own up by token.
        if data.startswith("update_all:"):
            token = data.split(":", 1)[1]
            snapshot = self._update_snapshots.get(token)
            if snapshot is None:
                # Snapshot evicted (FIFO) or lost to a bot restart —
                # the notification is stale. Tell the user rather
                # than silently updating the wrong (current) set.
                self.answer_callback(callback["id"],
                                     self.t("update_snapshot_stale"))
                if msg_id and chat_id:
                    self.remove_buttons(chat_id, msg_id)
                self.send_message(self.t("update_snapshot_stale_msg"))
                return
        if msg_id and chat_id:
            self.remove_buttons(chat_id, msg_id)
        # The toast once `run_updates` knows what happens, not
        # before (Q16 review): "starting" over "queued" or "queue
        # full" was the first thing the tap said, and wrong.
        toasts = {"started": "updates_starting_cb",
                  "queued": "updates_queued_cb"}

        def decided(how, cb_id=callback["id"]):
            self.answer_callback(cb_id, self.t(
                toasts.get(how, "updates_not_started_cb")))
        keyboard = (callback.get("message") or {}).get("reply_markup")
        t = threading.Thread(target=self.run_updates,
                             args=(checker,),
                             kwargs={"updates": snapshot,
                                     "decided": decided,
                                     "keyboard": keyboard})
        t.start()

    def _cb_update_skip(self, callback, data, user_id, msg_id, chat_id, checker, snapshot):
        if msg_id and chat_id:
            self.remove_buttons(chat_id, msg_id)
        self.answer_callback(callback["id"], self.t("ok_manual_cb"))
        self.send_message(self.t("manual_message"))
        # "I'll do it manually" dismisses the notification the user is
        # looking at — not every host's queue. Deleting the whole file
        # here silently cleared pending updates for boxes the user
        # never saw, and they only reappeared on that host's next scan
        # (#7). Without a registry there is exactly one host and this
        # is the old behaviour.
        import pending
        # The button carries the token of the message it sits under: it
        # dismisses exactly that message's entries, whichever host they
        # belong to. Under a message for nas the bare form removed the
        # local entries and left nas's (measured, B3). A token that is no
        # longer known (evicted, or lost to a restart) removes nothing:
        # which entries it stood for cannot be told any more.
        if data.startswith("update_skip:"):
            snap = self._update_snapshots.get(data.split(":", 1)[1])
            if snap:
                # `remove` takes the list's lock itself, and leaves a
                # file it cannot read as it is (Q6). A rewrite that
                # fails is said: nothing was updated here, so it is the
                # sentence that only says the list stays as it was.
                err = self._remove_from_pending(
                    [pending_key(u) for u in snap])
                if err is not None:
                    self.send_message(self._pending_unwritten(err, 0))
            return
        # Bare `update_skip`: a message from before the token still sits
        # in the chat. It reads as it always did.
        # Read and written under the pending list's lock, as every other
        # writer that merges (F4, A92): measured on a5b226e, a single
        # update's removal that landed between this read and this write
        # was undone, and the container it had just updated was listed
        # as pending again until its host's next check.
        try:
            with pending.LOCK:
                if self.hosts and getattr(self.hosts, "is_multi", False):
                    from container_store import LOCAL_HOST as _LOCAL
                    keep = [u for u in
                            pending.read(self.config.pending_file)
                            if pending_host(u) != _LOCAL]
                    if keep:
                        pending.write(self.config.pending_file, keep)
                    else:
                        pending.clear(self.config.pending_file)
                else:
                    pending.clear(self.config.pending_file)
        except OSError as e:
            # The same as under a token, above.
            print(f"Could not rewrite {self.config.pending_file}: {clip(e)}")
            self.send_message(self._pending_unwritten(e, 0))

    def _cb_update_one(self, callback, data, user_id, msg_id, chat_id, checker, snapshot):
        # The payload is a host key (#7): `nginx` locally, `nas/nginx`
        # for a remote host. `_run_single_update` splits it; only the
        # user-facing name is echoed back here.
        from container_store import split_host_key
        container_key = data.split(":", 1)[1]
        container_name = split_host_key(container_key)[1]
        self.answer_callback(callback["id"], f"Update {container_name}...")
        # Remove only this button, keep the rest — rebuilt from the
        # message's OWN keyboard so a host-scoped reply keeps its scope
        # (a global pending re-read leaked every host's buttons, #7).
        if msg_id and chat_id:
            existing_kb = (callback.get("message", {})
                           .get("reply_markup", {})
                           .get("inline_keyboard", []))
            self._remove_single_button(chat_id, msg_id, data, existing_kb)
        t = threading.Thread(target=self._run_single_update, args=(checker, container_key))
        t.start()

    def _cb_confirm_major(self, callback, data, user_id, msg_id, chat_id, checker, snapshot):
        from container_store import split_host_key
        key = data.split(":", 1)[1]
        name = split_host_key(key)[1]
        self.answer_callback(callback["id"],
                             self.t("major_confirming", name=name))
        if msg_id and chat_id:
            self.remove_buttons(chat_id, msg_id)
        t = threading.Thread(target=self._confirm_major_update,
                             args=(checker, key))
        t.start()

    def _cb_reject_major(self, callback, data, user_id, msg_id, chat_id, checker, snapshot):
        from container_store import split_host_key
        key = data.split(":", 1)[1]
        host_name, name = split_host_key(key)
        # Same refusal as confirm_major: for a host that left
        # DOCKER_HOSTS (or `nas/…` on a single host) `_store_for`
        # hands back the local store, and the local namesake's
        # deferred major would go.
        managed = self.engine._manages_host(host_name)
        errs = []
        if managed:
            self._store_for(host_name).remove_pending_major(
                name, errors=errs)
        if errs:
            # Still in the file (the data directory full): the major is
            # still deferred, so the toast does not say "skipped" and
            # the prompt keeps its buttons: it can be answered again.
            self.answer_callback(callback["id"], "")
            from update_engine import pending_unwritten
            self.send_message(pending_unwritten(
                self.t, self.config.major_pending_file, errs[0], 0))
            return
        self.answer_callback(callback["id"],
                             self.t("major_skipping", name=name))
        if msg_id and chat_id:
            self.remove_buttons(chat_id, msg_id)
        if not managed:
            self.send_message(self._unknown_host_text(host_name))
            return
        tag = self._entry_host_tag({"host": host_name})
        self.send_message(self.t("major_skipped", name=name, tag=tag))

    def _cb_lifecycle(self, callback, data, user_id, msg_id, chat_id, checker, snapshot):
        # Inline-button action under /status <name>. Format:
        # "lifecycle:<action>:<container_name>". Auth already
        # passed at the top of _handle_callback.
        try:
            _, action, target = data.split(":", 2)
        except ValueError:
            self.answer_callback(callback["id"], "Bad action")
            return
        if action not in ("start", "stop", "restart"):
            self.answer_callback(callback["id"], "Unknown action")
            return
        import lifecycle
        core = dict(backend_for=self._backend_for,
                    checker_for=lambda h: self._checker_for(h, checker),
                    store_for=self._store_for,
                    busy=self.engine.host_busy)
        if action == "stop":
            # A stop asks first, exactly as the typed /stop does (B6):
            # the refusals run before the question, and the press of the
            # answer re-derives everything (`stop_go:`). The button under
            # /status stopped on the first tap until now.
            self.answer_callback(callback["id"], "")
            outcome, work = lifecycle.plan("stop", [None], partial=target,
                                           **core)
            self._emit(outcome)
            if outcome.fatal is None and work:
                self._offer_stop(target, target,
                                 lifecycle.confirm_question(
                                     "stop", work, partial=target),
                                 asker=user_id, button=True)
            return
        # Drop the buttons so the user can't double-fire while the
        # action runs. (A stop only asks here: its buttons stay, so a
        # cancelled question leaves Restart and Stop where they were.)
        if msg_id and chat_id:
            self.remove_buttons(chat_id, msg_id)
        self.answer_callback(callback["id"], self.t("lifecycle_running", action=action))
        # Local host only, and deliberately: the callback carries a
        # bare container name, so a button under a remote container
        # would act on the wrong box. `_build_status_detail` offers
        # no buttons there for the same reason.
        self._emit(lifecycle.act(action, [None], partial=target, **core))

    def _cb_restart_deps(self, callback, data, user_id, msg_id, chat_id, checker, snapshot):
        # Manual restart-dependents cascade from /groups <name>.
        gid = data.split(":", 1)[1]
        # Local-host groups only — that is the only place the button is
        # offered (`readouts.group_detail`). The callback carries the
        # group id and no host, so the group is looked up in the local
        # store and the cascade runs on the local checker it is handed.
        g = self._store_for(None).get_group(gid)
        members = (g or {}).get("containers") or []
        if not g or len(members) < 2:
            self.answer_callback(callback["id"], "No dependents")
            return
        head, deps = members[0], members[1:]
        wait = int(g.get("wait_seconds", 30) or 30)
        # Everything that changes containers takes the host's update
        # lock, never waits for it and says "busy" (`claim_update`): the
        # cascade restarts containers of one host, and an update of the
        # same stack running beside it would recreate them under it.
        # Refused, not queued, as the other single actions are (lifecycle,
        # a confirmed major); the buttons stay, so it can be pressed again.
        if not self.engine.claim_update(keys=[head]):
            self.answer_callback(callback["id"], self.t(
                "lifecycle_busy", action="restart dependents"))
            return
        self.answer_callback(callback["id"], self.t("group_restarting_deps"))
        if msg_id and chat_id:
            self.remove_buttons(chat_id, msg_id)

        def _run():
            try:
                self.send_message(self._restart_group_dependents(head, deps, checker, max_wait=wait))
            finally:
                self.engine.release_update(after=self._run_queued_selfupdate,
                                           keys=[head])
        try:
            threading.Thread(target=_run).start()
        except Exception:
            self.engine.release_update(keys=[head])
            raise

    def _cb_noop(self, callback, data, user_id, msg_id, chat_id, checker, snapshot):
        # The ✅ button `_rebuild_keyboard_without` leaves behind for a
        # container that has been tapped already. Telegram keeps its
        # spinner on a press until the bot answers it, and nothing did:
        # an empty answer stops it without a toast. Nothing else happens.
        self.answer_callback(callback["id"], "")

    # In the order the if/elif chain asked, first match answers. No two
    # predicates match the same data today, so the order is kept for
    # the reader, not because a press depends on it. `noop` came last
    # (D10). Data no route answers is dropped without a reply, as before.
    _CALLBACK_ROUTES = [
        (lambda self, data: data == "stop_cancel"
                       or data.startswith("stop_cancel:"), "_cb_stop_cancel"),
        (lambda self, data: data.startswith("stop_go:"), "_cb_stop_go"),
        (lambda self, data: data.startswith("restore_cancel"), "_cb_restore_cancel"),
        (lambda self, data: data.startswith("restore_go:"), "_cb_restore_go"),
        (lambda self, data: data == "restart_self", "_cb_restart_self"),
        (lambda self, data: data == "update_all" or data.startswith("update_all:"), "_cb_update_all"),
        (lambda self, data: data == "update_skip"
                       or data.startswith("update_skip:"),
         "_cb_update_skip"),
        (lambda self, data: data.startswith("update_one:"), "_cb_update_one"),
        (lambda self, data: data.startswith("confirm_major:"), "_cb_confirm_major"),
        (lambda self, data: data.startswith("reject_major:"), "_cb_reject_major"),
        (lambda self, data: data.startswith("lifecycle:"), "_cb_lifecycle"),
        (lambda self, data: data.startswith("restart_deps:"), "_cb_restart_deps"),
        (lambda self, data: data == "noop", "_cb_noop"),
    ]

    #: Buttons under a reply to one person's typed command: only that
    #: person presses them. A broadcast (an update offer, an alert) has
    #: no such owner and belongs to every allowed user.
    _OWNED_BUTTONS = ("lifecycle:", "restart_deps:", "restart_self")
    _OWNERS_KEPT = 500

    def _remember_owner(self, result, user_id):
        """Note who asked for the message `result` (what `send_message`
        returned) carries buttons under. Nothing to note for a message
        that did not go out or that nobody asked for. One that is held
        for later is noted in the queue's entry, and recorded here under
        its id once it has gone out (`_redeliver`)."""
        if result is False and user_id:
            box = getattr(self._held_here(), "box", None)
            if box is not None:
                box["owner"] = str(user_id)
            return
        if not user_id or not isinstance(result, dict):
            return
        mid = (result.get("result") or {}).get("message_id")
        if not mid:
            return
        owners = getattr(self, "_button_owners", None)
        if owners is None:
            owners = self._button_owners = collections.OrderedDict()
        owners[mid] = str(user_id)
        while len(owners) > self._OWNERS_KEPT:
            owners.popitem(last=False)

    def _button_refused(self, callback, data, user_id, msg_id):
        """True (after telling the presser) when `data` sits under
        somebody else's reply. A message with no recorded asker — from
        before a restart — is open to every allowed user, as it was
        before there was an owner to ask."""
        if not data.startswith(self._OWNED_BUTTONS) or not msg_id:
            return False
        owner = (getattr(self, "_button_owners", None) or {}).get(msg_id)
        if owner is None or owner == user_id:
            return False
        self.answer_callback(callback["id"],
                             self.t("chan_confirm_not_yours"))
        return True

    def _handle_callback(self, callback, checker, snapshot=None):
        self._sweep_restores()
        data = callback.get("data", "")
        user_id = str(callback["from"]["id"])
        msg_id = callback.get("message", {}).get("message_id")
        chat_id = callback.get("message", {}).get("chat", {}).get("id")

        if not self._check_auth(chat_id, user_id, kind="callback"):
            self.answer_callback(callback["id"], self.t("not_authorized"))
            return

        # Telegram's second entry path, and it had no seam. "One seam per
        # front end" was one too few: a press of `restore_go:` overwrites
        # settings, groups, pins, notes, links and update windows, and
        # `stop_go:` stops a container — neither left a trace, while the
        # typed `/stop` that merely *asked* did. An audit found it on
        # 11.10.2026, and it is the same shape as the scheduler gap
        # closed the day before: the action nobody watched happen was
        # the one kind that went unrecorded.
        #
        # After the auth check, same as the command seam, and before the
        # dispatch, so a button added later cannot be added without one.
        # The token is not recorded — it is a one-time secret and says
        # nothing a week later; the button's name is what answers "who
        # pressed what".
        try:
            audit = getattr(self, "audit", None)
            if audit is not None:
                _btn, _, _ = data.partition(":")
                audit.record("telegram", user_id, f"button:{_btn}")
        except Exception:
            pass

        # Before any route takes the buttons off: a refused press leaves
        # them for the one who asked.
        if self._button_refused(callback, data, user_id, msg_id):
            return
        for match, method in self._CALLBACK_ROUTES:
            if match(self, data):
                getattr(self, method)(callback, data, user_id, msg_id,
                                      chat_id, checker, snapshot)
                return

    @staticmethod
    def _message_from_update(update, now=None):
        """Pick the message to handle from a Telegram update. A normal
        `message` passes through. An `edited_message` is honoured only when
        the edit is recent (≤120s) — pressing ↑ in Telegram (Desktop) edits
        the last message instead of sending a new one, so a recalled
        `/command` arrives as an edit (#15, @famewolf); the recency guard
        keeps an old message edited for unrelated reasons from re-running.
        Returns {} when there's nothing actionable."""
        msg = update.get("message")
        if msg:
            return msg
        edited = update.get("edited_message")
        if edited:
            import time as _t
            ref = now if now is not None else _t.time()
            if ref - float(edited.get("edit_date", 0) or 0) <= 120:
                return edited
        return {}

    def _send_glob_status(self, host, pattern, names):
        """`/status <glob>`: one line per match on `host`, in one message.

        Called per host while `find_on_hosts` is still walking, like
        `_send_status_detail`. A match whose inspect comes back empty
        (gone since the listing) is left out; the header still counts it,
        as it always has."""
        backend = self._backend_for(host)
        tag = self._host_tag(host)
        lines = [self.t("glob_status_header", count=len(names), pattern=pattern)]
        for nm in names:
            si = container_info.state(backend, nm)
            if not si:
                continue
            icon = "🟢" if si["running"] else ("⏸" if si["state"] == "paused" else "⏹")
            health = f" ({si['health']})" if si["health"] else ""
            lines.append(f"{icon} `{nm}`{tag} — {si['state']}{health}")
        self.send_message("\n".join(lines))

    def _send_status_detail(self, host, resolved, checker, asker=None):
        """`/status <name>`: send one container's detail on `host`.

        Returns None once sent, or the "not found" text when the container
        has gone between the lookup and the inspect. Called per host while
        `find_on_hosts` is still walking, so a host's detail goes out as
        soon as that host has answered."""
        backend = self._backend_for(host)
        tag = self._host_tag(host)
        info = container_info.state(backend, resolved)
        if not info:
            return self.t("resolve_not_found", name=resolved)
        # Assembled ONCE, rendered per front end (#2). I
        # assumed replies were generated once and sent
        # per connection — true for notifications since
        # announce(), and now true here: Discord's detail
        # calls this same collector and renderer, so the two
        # cannot drift apart field by field.
        import status_render
        hstore = self._store_for(host)
        probe = ""
        if info.get("health") == "unhealthy":
            try:
                probe = self._checker_for(host, checker)\
                    ._health_output(resolved, entries=1)
            except Exception:
                probe = ""
        detail = status_render.collect(
            resolved, info,
            stats=container_info.stats(backend, resolved)
            if info.get("running") else None,
            store=hstore,
            pending=resolved in [
                u.get("name") for u in
                read_pending(self.config.pending_file)],
            probe=probe,
            disk=container_info.disk_facts(backend, resolved))
        lines = status_render.lines(detail, bold="*",
                                    host_tag=tag)
        # Build inline keyboard based on current state. Only for
        # the local host: the lifecycle callbacks carry a bare
        # container name and act locally, so a Stop button under
        # a remote container would stop the wrong box's
        # container. Remote detail stays read-only until the
        # callbacks learn about hosts.
        if host is not None and not host.is_local:
            self.send_message("\n".join(lines))
            return None
        buttons = []
        if info["running"]:
            buttons.append({"text": self.t("lifecycle_btn_restart"),
                            "callback_data": f"lifecycle:restart:{resolved}"})
            # Stop hidden for protected containers (#38). The callback is
            # also guarded in lifecycle.act, so a stale button can't
            # slip a stop through either.
            if not self._is_protected(resolved,
                                      self._checker_for(host, checker),
                                      self._store_for(host)):
                buttons.append({"text": self.t("lifecycle_btn_stop"),
                                "callback_data": f"lifecycle:stop:{resolved}"})
        else:
            buttons.append({"text": self.t("lifecycle_btn_start"),
                            "callback_data": f"lifecycle:start:{resolved}"})

        self._remember_owner(self.send_message(
            "\n".join(lines),
            reply_markup={"inline_keyboard": [buttons]},
        ), asker)
        return None

    # The flag family, one method per command; the route table
    # (_TEXT_ROUTES) only picks which one. Every `_cmd_*` method takes
    # the same four arguments the dispatcher has, whether it reads them
    # or not, so the walk hands off to any of them the same way.

    def _cmd_pin(self, text, checker, scheduler, user_id, *, aim):
        import container_flags
        raw_arg, targets, host_err = aim.arg, aim.targets, aim.error
        hint = self._local_hint(aim)
        if host_err:
            self.send_message(host_err)
            return
        argv = raw_arg.split()
        self._emit(container_flags.apply_flag(
            container_flags.FLAGS["pin"], targets or [None],
            store_for=self._store_for, backend_for=self._backend_for,
            partial=argv[0] if argv else None),
            hint=hint)

    def _cmd_unpin(self, text, checker, scheduler, user_id, *, aim):
        import container_flags
        raw_arg, targets, host_err = aim.arg, aim.targets, aim.error
        if host_err:
            self.send_message(host_err)
            return
        argv = raw_arg.split()
        hint = self._local_hint(aim)
        if not argv:
            self.send_message(self.t("unpin_usage") + hint)
            return
        self._emit(container_flags.apply_flag(
            container_flags.FLAGS["unpin"], targets or [None],
            store_for=self._store_for, partial=argv[0]), hint=hint)

    def _cmd_autoupdate(self, text, checker, scheduler, user_id, *, aim):
        import container_flags
        raw_arg, targets, host_err = aim.arg, aim.targets, aim.error
        hint = self._local_hint(aim)
        if host_err:
            self.send_message(host_err)
            return
        argv = raw_arg.split()
        self._emit(container_flags.apply_flag(
            container_flags.FLAGS["autoupdate"], targets or [None],
            store_for=self._store_for, backend_for=self._backend_for,
            partial=argv[0] if argv else None),
            hint=hint)

    def _cmd_cooldown(self, text, checker, scheduler, user_id, *, aim):
        import container_flags
        raw_arg, targets, host_err = aim.arg, aim.targets, aim.error
        hint = self._local_hint(aim)
        if host_err:
            self.send_message(host_err)
            return
        argv = raw_arg.split()
        self._emit(container_flags.set_cooldown(
            targets or [None], store_for=self._store_for,
            backend_for=self._backend_for,
            partial=argv[0] if argv else None,
            seconds=argv[1] if len(argv) > 1 else None),
            hint=hint)

    def _cmd_protect(self, text, checker, scheduler, user_id, *, aim):
        import container_flags
        raw_arg, targets, host_err = aim.arg, aim.targets, aim.error
        hint = self._local_hint(aim)
        if host_err:
            self.send_message(host_err)
            return
        argv = raw_arg.split()
        self._emit(container_flags.apply_flag(
            container_flags.FLAGS["protect"], targets or [None],
            store_for=self._store_for, backend_for=self._backend_for,
            partial=argv[0] if argv else None),
            hint=hint)

    def _cmd_note(self, text, checker, scheduler, user_id, *, aim):
        import container_flags
        raw_arg, targets, host_err = aim.arg, aim.targets, aim.error
        if host_err:
            self.send_message(host_err)
            return
        argv = raw_arg.split(maxsplit=1)
        hint = self._local_hint(aim)
        if not argv:
            self.send_message(self.t("note_usage") + hint)
            return
        self._emit(container_flags.set_note(
            targets or [None], store_for=self._store_for,
            backend_for=self._backend_for, partial=argv[0],
            text=argv[1].strip() if len(argv) > 1 else ""), hint=hint)

    def _cmd_trustrunning(self, text, checker, scheduler, user_id, *, aim):
        import container_flags
        raw_arg, targets, host_err = aim.arg, aim.targets, aim.error
        hint = self._local_hint(aim)
        if host_err:
            self.send_message(host_err)
            return
        argv = raw_arg.split()
        self._emit(container_flags.apply_flag(
            container_flags.FLAGS["trustrunning"], targets or [None],
            store_for=self._store_for, backend_for=self._backend_for,
            partial=argv[0] if argv else None),
            hint=hint)

    def _cmd_askmajor(self, text, checker, scheduler, user_id, *, aim):
        import container_flags
        raw_arg, targets, host_err = aim.arg, aim.targets, aim.error
        hint = self._local_hint(aim)
        if host_err:
            self.send_message(host_err)
            return
        argv = raw_arg.split()
        self._emit(container_flags.apply_flag(
            container_flags.FLAGS["askmajor"], targets or [None],
            store_for=self._store_for, backend_for=self._backend_for,
            partial=argv[0] if argv else None),
            hint=hint)

    def _cmd_setlink(self, text, checker, scheduler, user_id, *, aim):
        import container_flags
        raw_arg, targets, host_err = aim.arg, aim.targets, aim.error
        if host_err:
            self.send_message(host_err)
            return
        argv = raw_arg.split(maxsplit=1)
        if not argv:
            self.send_message(self.t("setlink_usage"))
            return
        self._emit(container_flags.set_link(
            targets or [None], store_for=self._store_for,
            backend_for=self._backend_for, partial=argv[0].strip(),
            url=argv[1].strip() if len(argv) > 1 else ""),
            hint=self._local_hint(aim))

    # Lifecycle, self-restart, self-update, hosts, restore and backup,
    # one method per branch, same signature as the flag family above.

    def _cmd_restart_self(self, text, checker, scheduler, user_id,
                          aim=None):
        # `aim`: bare /restart is the restart command's word, which picks
        # hosts; restarting Docksentry has none to pick.
        # Something I asked for after the restore button shipped: a
        # restart you can only reach by restoring something first is
        # a restart you cannot reach.
        self.restart_self(checker)

    def _cmd_lifecycle(self, text, checker, scheduler, user_id, *, aim):
        import lifecycle
        parts = text.split(maxsplit=1)
        action = parts[0][1:]                       # strip the slash
        raw_arg = parts[1].strip() if len(parts) > 1 else ""
        # Lifecycle commands intervene, so with no `@host` token they
        # stay on the local machine (#7) — stopping the wrong box's
        # container because you forgot where you were is exactly the
        # accident this default prevents.
        arg, targets, host_err = aim.arg, aim.targets, aim.error
        if host_err:
            self.send_message(host_err)
            return
        if action == "restart" and raw_arg and not arg:
            # `/restart @nas`: a host and no name. The bare `/restart` never
            # gets here; this says the same as Discord's `host:` alone.
            self.send_message(self.t("restart_host_needs_container"))
            return
        hint = self._local_hint(aim)
        targets = targets or [None]
        core = dict(backend_for=self._backend_for,
                    checker_for=lambda h: self._checker_for(h, checker),
                    store_for=self._store_for,
                    busy=self.engine.host_busy)
        if action != "stop":
            self._emit(lifecycle.act(action, targets, partial=arg,
                                     **core), hint=hint)
            return
        # A stop asks first. Start and restart do not: a container
        # that comes back up is a decision you can take back, and a
        # stopped one stays stopped until somebody notices.
        outcome, work = lifecycle.plan("stop", targets, partial=arg,
                                       **core)
        if outcome.fatal is not None or not work:
            self._emit(outcome, hint=hint)          # nothing to ask about
            return
        self._emit(outcome, hint=hint)              # per-host refusals
        self._offer_stop(arg, raw_arg,
                         lifecycle.confirm_question("stop", work,
                                                    partial=arg),
                         hint=hint, asker=user_id)

    def _cmd_selfupdate(self, text, checker, scheduler, user_id):
        self._handle_selfupdate()

    def _cmd_selfupdate_to(self, text, checker, scheduler, user_id):
        # /selfupdate <version> — pin to a specific release.
        # /selfupdate previous — last released version older than current.
        # See #12. The handler validates the target and refuses
        # malformed input before triggering the helper container.
        parts = text.split(maxsplit=1)
        target = parts[1].strip() if len(parts) > 1 else None
        self._handle_selfupdate(target=target)

    def _cmd_hosts(self, text, checker, scheduler, user_id):
        # `/hosts check <endpoint>` — half of what @LeeNX asked for
        # in #7: "I feel like there should be a agent setup step and
        # tests that can be done before adding the hub dockSentry
        # pointing at the agent host."
        #
        # The tests, not the agent. He described an agent setup step
        # and there is no agent; calling this "the step he asked
        # for" would be claiming more than was built. What it does
        # do is answer on screen rather than in a log, and work
        # before the endpoint is in DOCKER_HOSTS at all — which is
        # the whole point of a pre-flight.
        _parts = text.split()
        # `lower()`, because `/hosts Check …` used to fall through to
        # the host list without a word — the reader then sees the
        # answer to a question he did not ask. Telegram's own
        # commands are case-sensitive, a typed sub-word is not.
        if len(_parts) > 1 and _parts[1].lower() == "check":
            if len(_parts) < 3:
                self.send_message(self.t("hostcheck_usage"))
                return
            if len(_parts) > 3:
                # An endpoint has no spaces in it. Silently using
                # the first word and dropping the rest answers about
                # something the reader did not type.
                self.send_message(self.t("hostcheck_usage"))
                return
            # On a thread, like every other command that waits on a
            # network. `_handle_message` runs inside the `getUpdates`
            # loop, and the pre-flight asks four questions with a
            # 30-second timeout each — so an endpoint behind a packet
            # filter used to stop the bot answering anything at all
            # for up to two minutes, repeatable by anyone allowed to
            # command it. Discord already did it right: it acks
            # first and works in a pool.
            # A managed host's name stands for its endpoint (UX5); which
            # one, the core decides.
            _ep = readouts.hostcheck_target(self.hosts, _parts[2])

            def _probe():
                self.send_message(self._hostcheck_text(_ep))

            threading.Thread(target=_probe, daemon=True).start()
            return
        rows = readouts.host_rows(self.hosts)
        if rows is None:
            self.send_message(self.t("hosts_single"))
            return
        lines = [self.t("hosts_header")]
        for h in rows:
            lines.append(f"• `{h.name}` — `{h.where}`")
        self.send_message("\n".join(lines))

    def _cmd_restore(self, text, checker, scheduler, user_id):
        # The file is what does the work; this exists so the command
        # picker offers it and says how. A document sent with the
        # command as its caption arrives here too — Telegram puts a
        # caption in `caption`, not `text`, so the attachment branch in
        # _handle_message has already handled it and we never get here.
        self.send_message(self.t("restore_how"))

    def _cmd_backup(self, text, checker, scheduler, user_id):
        # Hand the backup over in the one place he is already
        # standing (#2, @famewolf): "Can we get a /backup option in
        # telegram that sends the backup as a file VIA telegram?"
        # Restoring used to mean reaching a browser on the machine
        # you are trying to repair — which is exactly the machine you
        # cannot reach when it matters.
        #
        # The file stays in the chat's history, on every member's
        # devices, so it goes without passwords, tokens and webhook
        # addresses (`backup.payload` leaves them out unless asked), and
        # the caption says so. The export with them is the Web UI's,
        # behind the current password.
        try:
            import backup as _backup
            from version import VERSION as _V
            data = _backup.payload(self.config, self.store, _V)
            name = _backup.filename(self.config)
        except Exception as e:
            self.send_message(self.t("backup_failed", error=str(e)[:120]))
            return
        if self.send_document(name, data, self.t("backup_caption")):
            # Same bundle, written next to the data as well — a copy
            # in the volume is worth having and costs nothing here.
            try:
                _backup.write_local(self.config, self.store, _V)
            except Exception:
                pass
        else:
            self.send_message(self.t("backup_send_failed"))

    # /status (both forms), /changelog (both forms) and /updates. Same
    # signature as the families above; /status <arg> returns None once
    # it has answered, or ("/status", targets) for `/status @host`,
    # which _handle_message hands on to the overview.

    def _cmd_status_arg(self, text, checker, scheduler, user_id, *, aim):
        # `@host` narrows, `@all` widens; without a token a read like
        # this looks at every managed host (#7).
        partial, status_targets, host_err = aim.arg, aim.targets, aim.error
        if host_err:
            self.send_message(host_err)
            return
        if not partial:
            # `/status @nas` — a host was named but no container, so
            # this is the overview for that host. Hand the targets back;
            # _handle_message runs the overview with them.
            return "/status", status_targets
        else:
            # A container the user asks about lives on ONE host as a
            # rule, so a host that doesn't have it stays quiet and only
            # a sweep that found nothing anywhere answers "not found"
            # — otherwise every /status would drag a tail of misses
            # behind it (#7).
            shown = False
            first_err = None
            import container_flags
            # Glob → a compact one-line-per-match overview (#40, @LeeNX).
            # Read-only, so no action buttons; use /status <name> for the
            # full single-container detail.
            glob = self._is_glob(partial)

            def _show(one):
                nonlocal shown, first_err
                if one.error is not None:
                    first_err = first_err or self.t(
                        one.error.key, **one.error.params)
                if not one.names:
                    return
                if glob:
                    self._send_glob_status(one.host, partial, one.names)
                    shown = True
                    return
                gone = self._send_status_detail(
                    one.host, one.names[0], checker, asker=user_id)
                if gone:
                    first_err = first_err or gone
                else:
                    shown = True
            # A dead host's timeout and a refused SSH come back as
            # `unreachable` instead of raising out of here or reading
            # as "not found" / "no containers match" (W3, W4); the
            # walk goes on to the next host either way.
            # A read (W7): ten seconds for a remote host's listing, and
            # a host found dead a moment ago is named, not waited on.
            unreachable = container_flags.find_on_hosts(
                status_targets or [None],
                backend_for=self._backend_for, arg=partial,
                use_cache=True, remote_timeout=10,
                on_host=_show, t=self.t).unreachable
            tail = self._lookup_tail(shown, first_err, unreachable)
            if tail:
                self.send_message(tail)
            return

    def _cmd_status_overview(self, text, checker, scheduler, user_id,
                             status_targets=None, *, aim):
        if status_targets is None:
            # Bare `/status` — every managed host (#7); None on a
            # single-host install, i.e. just the local machine.
            status_targets = aim.targets
        # The walk is the core's (W5): one host after the other, `ps -q`
        # and `inspect` at ten seconds each, a dead or refused host
        # listed with its SSH hint instead of taking the overview down
        # (#2). `status_targets` None on a single-host install → one
        # pseudo-host through the bot's own backend, untagged. What
        # stays here is the answer: counts, summary, uptime, queue,
        # chunking.
        import status_render
        inspected, unreachable = status_render.collect_overview(
            status_targets, backend_for=self._backend_for, t=self.t,
            use_cache=True)
        total = len(inspected)
        healthy = 0
        unhealthy = 0
        running = 0
        containers = []

        from datetime import datetime as _dt, timezone as _tz

        for _host, cfg in inspected:
            name = (cfg.get("Name") or "?").lstrip("/")
            image = (cfg.get("Config") or {}).get("Image", "?")
            state = cfg.get("State") or {}
            health = (state.get("Health") or {}).get("Status", "")

            # Uptime from StartedAt — same logic as container_info.state
            started_at = state.get("StartedAt", "")
            uptime = "?"
            if state.get("Running") and started_at:
                try:
                    s = _dt.fromisoformat(started_at.replace("Z", "+00:00"))
                    delta = _dt.now(_tz.utc) - s
                    secs = int(delta.total_seconds())
                    if secs < 60:
                        uptime = f"{secs}s"
                    elif secs < 3600:
                        uptime = f"{secs // 60}m {secs % 60}s"
                    elif secs < 86400:
                        uptime = f"{secs // 3600}h {(secs % 3600) // 60}m"
                    else:
                        d = secs // 86400
                        h = (secs % 86400) // 3600
                        uptime = f"{d}d {h}h"
                except (ValueError, AttributeError):
                    pass

            # Determine health icon from State.Health.Status (Docker+Podman)
            if health == "healthy":
                icon = "🟢"
                healthy += 1
            elif health == "unhealthy":
                icon = "🔴"
                unhealthy += 1
            elif health == "starting":
                icon = "🟡"
                running += 1
            else:
                icon = "⚪"
                running += 1

            containers.append(f"{icon} `{name}`{self._host_tag(_host)}"
                              f"\n     ⏱ {uptime} · 📦 `{image}`")

        # Summary line
        summary = f"📊 *{total}* {self.t('status_containers')}"
        if healthy:
            summary += f" · 🟢 {healthy}"
        if unhealthy:
            summary += f" · 🔴 {unhealthy}"
        if running:
            summary += f" · ⚪ {running}"
        # One sentence per host that did not answer (UX5), its SSH hint
        # underneath; the CLI's words go to the log. After the counts:
        # they belong to the 📊 line, and with a host down they used to
        # land at the end of its line ("…Connection refused · 🟢 2").
        for _gone in unreachable:
            summary += "\n" + self._dead_line(
                getattr(_gone, "host", None),
                getattr(_gone, "raw", "") or _gone[1],
                key="status_host_dead") + (
                "\n" + _gone.hint if getattr(_gone, "hint", "") else "")

        # Bot uptime
        import time as _t
        bot_uptime_s = int(_t.time() - self.start_time)
        days = bot_uptime_s // 86400
        hours = (bot_uptime_s % 86400) // 3600
        mins = (bot_uptime_s % 3600) // 60
        if days > 0:
            bot_uptime = f"{days}d {hours}h {mins}m"
        elif hours > 0:
            bot_uptime = f"{hours}h {mins}m"
        else:
            bot_uptime = f"{mins}m"

        # Pinned & auto-update counts
        pinned_count = len(self._get_pinned())
        auto_count = len(self._get_autoupdate())

        header = (
            f"{self.t('container_status')}\n\n"
            f"{summary}\n"
            f"🤖 {self.t('status_bot_uptime')}: {bot_uptime}\n"
        )
        if pinned_count:
            header += f"📌 {self.t('status_pinned')}: {pinned_count}\n"
        if auto_count:
            header += f"⚡ {self.t('status_autoupdate')}: {auto_count}\n"

        # What is waiting to run. The queue lives in memory and was
        # reported nowhere at all, so the only way to learn that
        # something was in it was to press its button again and be
        # told "already in the queue" — which is how an entry
        # stranded from a previous day came to light on 23.10.2026.
        # Anything the program is holding on your behalf belongs on
        # the page that claims to say what it is doing.
        queued = self.engine.queued_updates()
        if queued:
            from notify_retry import _ago
            header += f"🕒 {self.t('status_queued')}: " + ", ".join(
                f"{self._key_label(k)} ({_ago(w)})" for k, w in queued
            ) + "\n"

        header += f"\n{'─' * 28}\n\n"

        # Split into chunks if message exceeds Telegram's 4096 char limit
        full_msg = header + "\n".join(containers)
        if len(full_msg) <= 4000:
            self.send_message(full_msg)
        else:
            # Send header first, then containers in chunks
            self.send_message(header.rstrip())
            chunk = ""
            for c in containers:
                if len(chunk) + len(c) + 1 > 3500:
                    self.send_message(chunk)
                    chunk = ""
                chunk += c + "\n"
            if chunk.strip():
                self.send_message(chunk)

    def _cmd_changelog(self, text, checker, scheduler, user_id):
        from version import VERSION
        self.send_message(self.t("changelog_fetching"))
        ok, content = changelog.fetch()
        if not ok:
            self.send_message(self.t("changelog_fetch_failed", error=content))
            return
        # The core decides which of the three things to say; this only
        # lays it out. Discord asks the same question and renders the
        # same three cases — they used to decide separately and drifted
        # (#63, @NotRetarded).
        rep = changelog.report(content, VERSION)
        if rep["kind"] == "unknown":
            self.send_message(self.t("changelog_up_to_date", version=VERSION))
            return
        if rep["kind"] == "current":
            # Up to date — but show what the version you're ON brought,
            # so a post-/selfupdate "what did I just get?" is answerable
            # (#2, @famewolf).
            v, d, body = rep["current"]
            self.send_message(
                self.t("changelog_current", version=v, date=d)
                + "\n" + changelog.render_body(body, bold="*"))
            return
        # Build the message entry-by-entry and stop at the cap so we
        # never truncate mid-`*bold*` (which would leave an unpaired
        # asterisk and force the Markdown-fallback retry path).
        new_entries = rep["entries"]
        header = self.t("changelog_title", count=len(new_entries), current=VERSION)
        parts = [header]
        total_len = len(header)
        truncated = False
        cap = 3800  # leaves headroom for truncation footer + BOT_LABEL
        for version, date, body in new_entries:
            chunk = f"\n*v{version}* — {date}\n{changelog.render_body(body, bold='*')}"
            if total_len + len(chunk) > cap:
                truncated = True
                break
            parts.append(chunk)
            total_len += len(chunk)
        msg = "\n".join(parts)
        if truncated:
            msg += "\n\n" + self.t(
                "changelog_truncated",
                url="https://github.com/amayer1983/docksentry/blob/main/CHANGELOG.md",
            )
        self.send_message(msg)

    def _cmd_changelog_container(self, text, checker, scheduler, user_id):
        # /changelog <container> — link-only (#14). We don't try to
        # fetch + parse arbitrary container changelogs because
        # projects use too many different formats (Keep-a-Changelog,
        # GitHub Releases, plain HISTORY.md, none at all) for the
        # result to be reliable. Instead, point the user at the
        # upstream source repo via OCI labels, or at the registry
        # overview page as a fallback. Honest > half-broken.
        parts = text.split(maxsplit=1)
        partial = parts[1].strip() if len(parts) > 1 else ""
        resolved, err = self._resolve_container(partial)
        if not resolved:
            self.send_message(err)
            return
        # Get the image ref for the registry fallback
        try:
            ir = self.backend.run(
                ["inspect", "--format", "{{.Config.Image}}", resolved], timeout=5)
            image_ref = ir.stdout.strip() if ir.returncode == 0 else ""
        except subprocess.SubprocessError:
            image_ref = ""
        # Go through the shared resolver, NOT straight to
        # container_source_url: this path used to skip both the
        # `docksentry.link` label and the stored /setlink override
        # entirely, so a user who set a link saw the OCI label here
        # while notifications showed their link. `help_detail_setlink`
        # promised the opposite ("drives BOTH the /changelog output
        # AND the repo link") — this makes the promise true.
        source_url, kind = self.link_resolver.resolve_link_with_kind(resolved, image_ref)
        if kind in ("label", "manual", "source"):
            # An explicitly configured link is at least as good as an
            # OCI source label, so it gets the same wording.
            self.send_message(self.t(
                "changelog_container_source",
                name=resolved, url=source_url,
            ))
        elif kind == "url":
            self.send_message(self.t(
                "changelog_container_url_only",
                name=resolved, url=source_url,
            ))
        elif kind == "registry":
            self.send_message(self.t(
                "changelog_container_registry_fallback",
                name=resolved, url=source_url,
            ))
        else:
            self.send_message(self.t(
                "changelog_container_none",
                name=resolved,
            ))

    def _cmd_updates(self, text, checker, scheduler, user_id, *, aim):
        targets, host_err = aim.targets, aim.error
        if host_err:
            self.send_message(host_err)
            return
        # A missing file and one nothing can read both list nothing;
        # the unreadable one used to raise out of here unanswered.
        import pending as _pending
        pending = _pending.read(self.config.pending_file)
        if targets is not None:
            # The pending file holds every host's entries (#7);
            # show the ones belonging to the targeted hosts, and
            # say which host each is on via _display_name.
            pending = _pending.entries_for(pending,
                                           [h.name for h in targets])
        if pending:
            if targets is None:
                names = [f"• `{u['name']}`" for u in pending]
            else:
                names = [f"• {self._display_name(u)}" for u in pending]
            self.send_message(self.t("pending_title") + "\n" + "\n".join(names))
            return
        self.send_message(self.t("no_pending"))

    # The remaining read and report commands: /debug, /maintenance,
    # /cleanup, /checkimages, /events, /lang, /history, /testchannel,
    # /audit, /groups (both forms), /settings, /logs and /help (both
    # forms). Same signature as the families above.

    def _cmd_debug(self, text, checker, scheduler, user_id):
        # `/debug on` and `/debug off` do what they say; `/debug` alone,
        # or with anything else, toggles as it always did. Before the
        # D9 review `/debug off` switched debug ON when it was off.
        said = [w.lower() for w in text.split()[1:]]
        if said in (["on"], ["off"]):
            self.config.debug = said == ["on"]
        else:
            self.config.debug = not self.config.debug
        self.config.save_persistent()
        status = self.t("debug_on") if self.config.debug else self.t("debug_off")
        self.send_message(self.t("debug_mode", status=status))

    def _cmd_maintenance(self, text, checker, scheduler, user_id):
        from maintenance import (
            enable as _maint_enable,
            disable as _maint_disable,
            parse_duration,
            get_state as _maint_state,
            format_remaining as _maint_remaining,
        )
        parts = text.split(maxsplit=1)
        if len(parts) == 1:
            # No arg → show current state
            st = _maint_state(self.config)
            if st.get("active"):
                if st.get("until_iso") == "forever":
                    self.send_message(self.t("maintenance_active_forever"))
                else:
                    self.send_message(self.t("maintenance_active_until",
                                              remaining=_maint_remaining(st)))
            else:
                self.send_message(self.t("maintenance_inactive"))
        else:
            arg = parts[1].strip()
            try:
                parsed = parse_duration(arg)
            except (ValueError, AttributeError):
                self.send_message(self.t("maintenance_usage"))
                return
            if parsed is False:
                _maint_disable(self.config)
                self.send_message(self.t("maintenance_disabled"))
            elif parsed is None:
                _maint_enable(self.config, hours=None)
                self.send_message(self.t("maintenance_enabled_forever"))
            else:
                until = _maint_enable(self.config, hours=parsed)
                self.send_message(self.t("maintenance_enabled",
                                          until=until.strftime("%H:%M")))

    def _cmd_cleanup(self, text, checker, scheduler, user_id, *, aim):
        import container_flags
        # Default is every managed host, not just the local one —
        # @famewolf ran it while dockmox was drowning in wrongly-
        # pulled images and it answered for one machine out of three
        # (#2). `@srv30` narrows it to one host, `@all` is the same as
        # the default. The walk, the queue behind a running update
        # and the wording are the core's now; Discord gets the same walk
        # for free.
        targets, host_err = aim.targets, aim.error
        if host_err:
            self.send_message(host_err)
            return
        self.send_message(self.t("cleanup_starting"))
        # Met by an update, it waits in the engine's queue and the chat
        # hears the result later, through the same `_emit` (C1).
        self._emit(container_flags.cleanup(
            targets or [None],
            checker_for=lambda h: self._checker_for(h, checker),
            guarded_run=self.cleanup_guarded,
            queue=lambda hs: self.engine.queue_cleanup(
                hs, checker_for=lambda h: self._checker_for(h, checker),
                deliver=self._emit, channel="telegram")))

    def _cmd_checkimages(self, text, checker, scheduler, user_id, *, aim):
        # Dry-run counterpart to /cleanup — how much would `/cleanup`
        # free right now, plus the AUTO_CLEANUP status (#2, @famewolf).
        # Every managed host by default, like /cleanup itself; `@srv30`
        # narrows it. The per-host measurement lives in the core, so
        # one dead host is reported rather than stopping the rest, in
        # both front ends (#63).
        import container_flags
        auto_on = readouts.auto_cleanup_on(self.config)
        targets, host_err = aim.targets, aim.error
        if host_err:
            self.send_message(host_err)
            return
        targets = targets or [None]
        replies, _total = container_flags.reclaimable(
            targets, checker_for=lambda h: self._checker_for(h, checker),
            t=self.t)
        for r in replies:
            tag = self._host_message_tag(r.host)
            if not r.ok:
                self.send_message(self.t(r.key, **r.params) + tag)
                continue
            self.send_message(
                self._build_checkimages_msg(
                    r.values["bytes"], auto_on,
                    breakdown=r.values.get("breakdown"),
                    grace=r.values.get("grace"))
                + tag)

    def _cmd_events(self, text, checker, scheduler, user_id):
        # Telegram parity for the Web UI's Container Events section
        # (#2): same persisted log, same monitor_* message keys.
        self.send_message(self._build_events_msg())

    def _cmd_lang(self, text, checker, scheduler, user_id):
        from i18n import available_languages, get_translator
        langs = available_languages()
        parts = text.split()
        if len(parts) == 2 and parts[1].lower() in langs:
            new_lang = parts[1].lower()
            self.config.language = new_lang
            self.config.save_persistent()
            self.t = get_translator(new_lang)
            self.send_message(self.t("lang_changed"))
        else:
            self.send_message(self.t("lang_usage") + f"\n\n📂 {', '.join(langs)}")

    def _cmd_history(self, text, checker, scheduler, user_id):
        # Instance-wide, not per host: an update on the NAS and one at
        # home go into the same log. Read by the core so both front
        # ends show the same rows, normalised the same way (#63).
        import container_flags
        rows, err = container_flags.update_history(
            getattr(self.config, "history_file", ""))
        if err is not None:
            self.send_message(self.t(err.key, **err.params))
            return
        lines = []
        for h in rows:
            icon = "✅" if h.get("success") else "❌"
            line = f"{icon} `{h.get('container', '?')}` — {h.get('timestamp', '')}"
            if h.get("detail"):
                line += f"\n    {h['detail']}"
            lines.append(line)
        self.send_message(self.t("history_title") + "\n\n"
                          + "\n".join(lines))

    def _cmd_testchannel(self, text, checker, scheduler, user_id):
        # The one command that is more useful from the chat than from
        # the Web UI: you are already standing where the message has
        # to arrive, so "did it work?" answers itself.
        self.send_message(self.t("testchannel_sending"))
        self.announce(self.t("testchannel_message"))

    def _cmd_audit(self, text, checker, scheduler, user_id, *, aim):
        # Which non-default inspect fields a recreate would NOT carry
        # over. The finding lives in the core, so Telegram and Discord
        # cannot disagree about what was found (#63).
        import container_flags
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            # No name: audit OURSELVES. Every Compose mount question
            # so far has ended with somebody pasting `docker exec …
            # ls` back at me, and twice on 20.09. I asked for it with
            # the wrong container name because I typed my own. None
            # of it was ever unknown to the program.
            self.send_message(self._self_audit_text(checker))
            return
        arg, audit_targets, host_err = aim.arg, aim.targets, aim.error
        if host_err:
            self.send_message(host_err)
            return
        if not arg:
            self.send_message(self.t("audit_usage"))
            return
        name, host, findings, err = container_flags.audit_container(
            audit_targets or [None], backend_for=self._backend_for,
            checker_for=lambda h: self._checker_for(h, checker),
            partial=arg.split()[0])
        if err is not None:
            self.send_message(self.t(err.key, **err.params)
                              + (self._host_tag(err.host)
                                 if err.host is not None else ""))
            return
        tag = self._host_tag(host)
        # Which sections, in which order, and whether "please open an
        # issue" belongs are the core's (`readouts.audit_report`). The
        # fields we skip on purpose come first, said out loud: that list
        # existed silently while my GPU container failed every update on
        # a field sitting in it (#62's neighbour). Telegram names the
        # inspect block in front of each field; Discord does not.
        report = readouts.audit_report(findings)
        if report.clean:
            self.send_message(self.t("audit_clean", name=name) + tag)
            return
        lines = [self.t("audit_findings_header", name=name) + tag]
        for section in report.sections:
            lines.append(self.t(section.key))
            lines.extend(f"  • `{section.block}.{k}`"
                         for k in section.fields)
        if report.unknown:
            lines.append(self.t("audit_footer"))
        self.send_message("\n".join(lines))

    def _cmd_groups_arg(self, text, checker, scheduler, user_id, *, aim):
        raw_arg, targets, host_err = aim.arg, aim.targets, aim.error
        if host_err:
            self.send_message(host_err)
            return
        arg = raw_arg.strip()
        if not arg:
            # `/groups @nas` — a host but no group name: that's the list.
            for host in (targets or [None]):
                self.send_message(self._build_groups_list(self._store_for(host))
                                  + self._host_tag(host))
            return
        found = False
        for host in (targets or [None]):
            store = self._store_for(host)
            if not self._resolve_group(arg, store)[1]:
                continue
            found = True
            body, markup = self._build_group_detail(arg, store, host=host)
            self._remember_owner(
                self.send_message(body + self._host_tag(host), markup),
                user_id if markup else None)
        if not found:
            self.send_message(self.t("groups_not_found", name=arg))

    def _cmd_groups(self, text, checker, scheduler, user_id, *, aim):
        targets = aim.targets
        for host in (targets or [None]):
            self.send_message(self._build_groups_list(self._store_for(host))
                              + self._host_tag(host))

    def _cmd_settings(self, text, checker, scheduler, user_id):
        # The values are the core's (`readouts.settings_view`); pins and
        # auto-updates as stored, the whole store — Discord sorts them,
        # this lists them in stored order, as each always has.
        v = readouts.settings_view(self.config, self._get_pinned(),
                                   self._get_autoupdate())
        debug_status = self.t("debug_on") if v.debug else self.t("debug_off")
        auto_su = "ON ✅" if v.auto_selfupdate else "OFF"
        self.send_message(
            self.t("settings_title") + "\n\n"
            + f"🗓️ Schedule: `{v.schedule}`\n"
            + f"🌍 {self.t('settings_language')}: `{v.language}`\n"
            + f"🔄 Auto-Selfupdate: {auto_su}\n"
            + f"🔍 Debug: {debug_status}\n"
            + f"🚫 Exclude: `{', '.join(v.exclude) or '-'}`\n"
            + f"📌 Pinned: `{', '.join(v.pinned) or '-'}`\n"
            + f"⚡ Auto-Update: `{', '.join(v.autoupdate) or '-'}`"
        )

    def _cmd_logs(self, text, checker, scheduler, user_id, *, aim):
        import container_flags
        parts = text.split()
        if len(parts) < 2:
            self.send_message(self.t("logs_usage"))
            return
        # `@host` narrows, `@all` widens; without a token this read
        # sweeps every managed host (#7).
        arg, log_targets, host_err = aim.arg, aim.targets, aim.error
        if host_err:
            self.send_message(host_err)
            return
        arg = arg.split()[0] if arg.split() else ""
        if not arg:
            self.send_message(self.t("logs_usage"))
            return
        name, host, body, reply = container_flags.read_logs(
            log_targets or [None], backend_for=self._backend_for,
            partial=arg, tail=30)
        if reply is not None:
            self.send_message(self.t(reply.key, **reply.params)
                              + (self._host_tag(reply.host)
                                 if reply.host is not None else ""))
            return
        # Telegram's own limit is 4096; keep the newest lines.
        if len(body) > 3500:
            body = body[-3500:]
        self.send_message(self.t("logs_title", name=name)
                          + self._host_tag(host)
                          + f"\n```\n{body}\n```")

    def _cmd_help_detail(self, text, checker, scheduler, user_id):
        # /help <command> — per-command detailed help (#15, @famewolf).
        # Looks up the command in _BOT_COMMANDS and sends the
        # `detail_key`-translated block. Strips a leading `/` from
        # the arg so both `/help pin` and `/help /pin` work.
        parts = text.split(maxsplit=1)
        requested = parts[1].strip().lstrip("/").lower() if len(parts) > 1 else ""
        if not requested:
            # `/help /`: nothing named, so the overview. It used to answer
            # "Unknown command `/None`".
            self._cmd_help("/help", checker, scheduler, user_id)
            return
        # A command's aliases are words Telegram answers (`/dryrun` is
        # check's), so their help is the command's.
        decl = commands.for_word(requested)
        match = None
        for cmd in _BOT_COMMANDS:
            if decl is not None and cmd[0] == decl.name:
                match = cmd
                break
        if match is None:
            # Unknown command — list valid ones briefly so the user
            # can recover without scrolling /help.
            valid = ", ".join(f"`/{c[0]}`" for c in _BOT_COMMANDS)
            self.send_message(self.t("help_detail_unknown",
                                     cmd=requested, valid=valid))
            return
        self.send_message(self.t(match[3]))

    def _cmd_help(self, text, checker, scheduler, user_id, aim=None):
        # `aim`: bare /start lands here with the start command's, unused.
        from version import VERSION
        # /help iterates the same _BOT_COMMANDS table that the
        # Telegram picker derives from — dedup'd by help_key so
        # commands that share a help line (start/stop/restart all
        # land under help_lifecycle) only show once.
        seen = set()
        command_lines = []
        for (_name, _picker_desc, help_key, _detail_key) in _BOT_COMMANDS:
            if help_key is None or help_key in seen:
                continue
            seen.add(help_key)
            command_lines.append(self.t(help_key))
        # Multi-host block (#7) — only with more than one host managed.
        # A single-host install has no `@host` to type and gets the
        # exact help text it got before.
        hosts_block = ""
        if self._multi():
            # `help_hosts_block`, not `help_hosts`: the latter is the
            # one-line summary of the `/hosts` command, and adding
            # that command silently took this key over — the whole
            # multi-host section vanished from /help and only a test
            # noticed. Command summaries follow `help_<name>`, so
            # anything else needs a name that cannot be claimed.
            hosts_block = self.t(
                "help_hosts_block",
                hosts=", ".join(f"`{n}`" for n in self.hosts.names)) + "\n\n"
        self.send_message(
            self.t("help_title", version=VERSION) + "\n\n"
            + self.t("help_autocomplete_hint") + "\n\n"
            + self.t("help_commands") + "\n"
            + "\n".join(command_lines) + "\n\n"
            + hosts_block
            + self.t("help_per_command_hint") + "\n\n"
            + self.t("help_docs_footer")
        )

    # The check and update family: /check --dry-run (and /dryrun),
    # /check <arg>, /update, bare /check and /updateall. Same signature
    # as the families above; /updateall also takes the chat id, because
    # the "Update all" press it puts together carries it.

    def _cmd_check_dry_run(self, text, checker, scheduler, user_id, *, aim):
        # Dry run: detect updates and show what applying them WOULD do
        # (path, dependents, major jumps) without changing anything.
        if self.engine.hosts_busy(aim.targets):
            self.send_message(self.t("update_already_running"))
            return
        # Every managed host, exactly like the arg-less `/check` (_cmd_check).
        # This used to be a bare `checker.check_all(bot=self)` — one
        # checker, no loop — so on a multi-host install the dry run
        # described what would happen on the local machine and said
        # nothing at all about the others. A dry run exists to be
        # trusted before an update; one that silently covers half an
        # estate is worse than none.
        self._dry_run(checker, aim.targets)

    def _cmd_check_dry_run_arg(self, text, checker, scheduler, user_id, *,
                               aim):
        # `/dryrun @nas`: the dry run on the named host(s), an unknown
        # one refused like everywhere else. It takes a host and nothing
        # more — a dry run for one container does not exist, so a name
        # gets /help check, which says what the dry run is, instead of a
        # report for everything that ignores the name.
        arg, targets, host_err = aim.arg, aim.targets, aim.error
        if host_err:
            self.send_message(host_err)
            return
        if self.engine.hosts_busy(targets):
            self.send_message(self.t("update_already_running"))
            return
        if arg:
            self._cmd_help_detail("/help check", checker, scheduler, user_id)
            return
        self._dry_run(checker, targets)

    def _dry_run(self, checker, targets):
        """The dry run on `targets` (None: the single host). On several
        hosts its "Checking…" is the check's live status, as for /check
        (UX9): a host's dry run is a message, the rest a status line."""
        status = self._check_status(targets)
        import container_flags
        found = False
        pins_said = False
        failed = False
        held = []

        def _dry(hc):
            nonlocal found, pins_said, failed
            updates = hc.updates
            name = getattr(hc.host, "name", "local")
            if hc.error is not None:
                # One unreachable host must not stop the others being
                # reported — same rule the scheduler follows (#7). A
                # single-host install is told too, as for /check.
                failed = True
                if container_flags.host_lost(hc.error):
                    _dead = self._dead_line(hc.host, hc.error)
                    self._check_line(status, _dead, _dead)
                    return
                _failed = self.t("host_check_failed", host=name,
                                 error=human(hc.error, self.t))
                self._check_line(status, _failed, _failed)
                return
            if getattr(updates, "pin_list_unreadable", False):
                if not pins_said:
                    self.send_message(
                        self.t("check_pin_list_unreadable"))
                    pins_said = True
                self._check_line(status,
                                 self.t("check_host_pins", host=name), None)
                return
            if updates:
                found = True
                self._check_line(status, self._check_found(name, updates),
                                 None)
                self.send_message(self._build_dry_run(updates,
                                                      hc.checker))
            else:
                # Up to date: a line in the status. Without one it waits
                # in `held`: the closing "all up to date" says it, unless
                # a host failed — see below.
                self._held_line(status, held,
                                self.t("host_check_uptodate", host=name))
        container_flags.check_on_hosts(
            targets, checker_for=lambda h: self._checker_for(h, checker),
            use_cache=True, raise_alone=False,
            debug_sink=self, on_host=_dry, t=self.t)
        # "All up to date" only when every host it covered was checked:
        # with one that could not be, nothing says it is. The status names
        # each host that answered as up to date. Until F6 only the
        # single-host case held back; `/dryrun @dead` on several hosts
        # said the images were up to date (measured on f413747).
        self._close_check(held, failed=failed,
                          said=found or pins_said,
                          closing=self.notify_no_updates)

    def _cmd_check_arg(self, text, checker, scheduler, user_id, *, aim):
        # /check <name|glob> — scope the check to selected containers (#40).
        # `@host` / `@all` targeting (#7). A read with no token looks at
        # every managed host; targets is None on a single-host install,
        # which walks the single pseudo-host below. The host comes first,
        # so a mistyped one is called that even during an update, and the
        # busy answer is for the hosts this check would touch.
        arg, targets, host_err = aim.arg, aim.targets, aim.error
        if host_err:
            self.send_message(host_err)
            return
        if self.engine.hosts_busy(targets):
            self.send_message(self.t("update_already_running"))
            return
        if not arg:
            # `/check @nas` — a host but no container: that's the
            # arg-less full check, aimed at the named host(s).
            self._run_full_check(checker, targets)
            return
        # Resolve the names on every targeted host BEFORE announcing the
        # check, so a name that matches nowhere still answers with the
        # plain "not found" and nothing else — exactly as before. A host
        # that did not answer is named along with it (W3).
        selections = []
        first_err = None
        unreachable = []
        for host in (targets or [None]):
            names, err, gone = self._select_containers(
                arg, backend=self._backend_for(host), host=host,
                read=True)
            if gone is not None:
                unreachable.append(gone)
                continue
            if err:
                first_err = first_err or err
                continue
            selections.append((host, names))
        # The lookup is over. On several hosts with something to check,
        # a host that did not answer is a line of the check's live status
        # (UX9), like in the arg-less /check: its first lines, the hosts
        # that answered after them. Otherwise (nothing found, or one
        # host) it is said now, as a message, as before.
        in_status = bool(selections) and bool(targets)
        tail = self._lookup_tail(bool(selections), first_err,
                                 [] if in_status else unreachable)
        if tail:
            self.send_message(tail)
        if not selections:
            return
        _dead = [self._dead_line(gone.host, gone.raw or gone.error,
                                 retry_in=gone.retry_in)
                 + ("\n" + gone.hint if gone.hint else "")
                 for gone in (unreachable if in_status else ())]
        status = self._check_status(
            [gone.host for gone in unreachable]
            + [host for host, _ in selections] if targets else None,
            done=_dead)
        if _dead and not (status is not None and status.live is not None
                          and status.live.live):
            # No status to show them in: said now, as before UX9.
            self.send_message("\n".join(_dead))
        import container_flags
        matched = sum(len(n) for _, n in selections)
        found = False
        pins_said = False
        # Scope the check to the matched containers via `only=` (#53,
        # @LeeNX) instead of checking everything and filtering after.
        # A glob that hits nothing never reaches here — _select_containers
        # already returned glob_no_match — so each host's set is non-empty.
        # Deliberate behaviour change: a scoped check no longer refreshes
        # the pending state of the *other* containers as a side effect.
        # That's intended — targeted means we only touch what was named —
        # and the scheduled full check updates the rest anyway. check_all
        # merges the scoped result into pending_updates.json rather than
        # overwriting it, so the untouched entries stay put.
        scoped = {host: set(names) for host, names in selections}

        failed = False
        held = []

        def _scoped_check(hc):
            nonlocal found, pins_said, failed
            updates = hc.updates
            name = getattr(hc.host, "name", "local")
            if hc.error is not None:
                # One unreachable host must not swallow the others'
                # results — same rule the scheduler follows.
                failed = True
                if container_flags.host_lost(hc.error):
                    _dead = self._dead_line(hc.host, hc.error)
                    self._check_line(status, _dead, _dead)
                    return
                _failed = self.t("host_check_failed", host=hc.host.name,
                                 error=human(hc.error, self.t))
                self._check_line(status, _failed, _failed)
                return
            if getattr(updates, "pin_list_unreadable", False):
                if not pins_said:
                    self.send_message(
                        self.t("check_pin_list_unreadable"))
                    pins_said = True
                self._check_line(status,
                                 self.t("check_host_pins", host=name), None)
                return
            if updates:
                found = True
                self._check_line(status, self._check_found(name, updates),
                                 None)
                self.notify_updates(updates)
            else:
                # Up to date: a line in the status, or held for the
                # closing line (`_close_check`).
                self._held_line(status, held,
                                self.t("host_check_uptodate", host=name))
        container_flags.check_on_hosts(
            [host for host, _ in selections],
            checker_for=lambda h: self._checker_for(h, checker),
            use_cache=True,
            only_for=scoped.__getitem__, debug_sink=self,
            on_host=_scoped_check, t=self.t)
        # Not with a host that could not be checked: its matches are in
        # `matched` and nothing says they are up to date (F6).
        self._close_check(
            held, failed=failed, said=found or pins_said,
            closing=lambda: self.send_message(self.t(
                "check_scoped_uptodate", count=matched, pattern=arg)))

    def _cmd_update(self, text, checker, scheduler, user_id, *, aim):
        # /update <name|glob> — check then update only the matching
        # containers that actually have a pending update (#40). Bulk by
        # design; the user typing the pattern is the explicit go-ahead,
        # and run_updates carries all the group/guard gates + the mutex.
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            self.send_message(self.t("update_usage"))
            return
        raw_arg = parts[1].strip()
        # `/update` changes things, so with no `@host` token it stays on
        # the local machine (#7) — and says so, see `_local_hint`.
        # `@<name>` / `@all` aim it elsewhere deliberately.
        arg, targets, host_err = aim.arg, aim.targets, aim.error
        if host_err:
            self.send_message(host_err)
            return
        if not arg:
            # `/update @nas` — a host but nothing to update. `/update`
            # has always required a name or glob; `/update * @nas` is
            # the "everything on nas" form.
            self.send_message(self.t("update_usage"))
            return
        if self.engine.hosts_busy(targets):
            # Busy (Q16): no lookup and no check now — a check while
            # an update runs sees the containers in flight as still
            # outdated (#26). What the pending list already holds
            # for the pattern goes to `run_updates`, which queues it
            # behind the running update. A name the list does not
            # hold gets "busy, try again" as before: nothing is
            # remembered to be checked later (my decision of
            # 18.11.2026). A glob may match more than the list holds;
            # those were not checked, and the answer says so.
            entries = self._pending_matching(arg, targets)
            if not entries:
                self.send_message(self.t("update_already_running"))
                return
            import lifecycle
            note = (self.t("update_busy_glob_unchecked",
                           pattern=raw_arg)
                    if lifecycle.is_glob(arg) else None)
            threading.Thread(target=self.run_updates, args=(checker,),
                             kwargs={"updates": entries,
                                     "queued_note": note}).start()
            return
        selections = []
        first_err = None
        unreachable = []
        for host in (targets or [None]):
            names, err, gone = self._select_containers(
                arg, backend=self._backend_for(host), host=host)
            if gone is not None:
                unreachable.append(gone)
                continue
            if err:
                first_err = first_err or err
                continue
            selections.append((host, names))
        # Same as /check: the hosts that did not answer are said when
        # the lookup ends, before anything is checked or updated.
        tail = self._lookup_tail(bool(selections), first_err, unreachable)
        if tail:
            self.send_message(tail)
        if not selections:
            return
        self.send_message(self.t("checking_updates"))
        import container_flags
        batches = []
        pins_unreadable = False
        check_failed = False
        # Scope the check to the matched containers via `only=` (#53,
        # @LeeNX) instead of checking everything and filtering after.
        # A glob that hits nothing never reaches here — _select_containers
        # already returned glob_no_match — so each host's set is non-empty.
        # Deliberate behaviour change: a scoped check no longer refreshes
        # the pending state of the *other* containers as a side effect.
        # That's intended — targeted means we only touch what was named —
        # and the scheduled full check updates the rest anyway. The
        # returned `updates` already contains only the matched containers
        # that have a pending update, so run_updates below acts on exactly
        # them, unchanged.
        scoped = {host: set(names) for host, names in selections}

        def _batch(hc):
            nonlocal pins_unreadable, check_failed
            updates = hc.updates
            if hc.error is not None:
                check_failed = True
                if container_flags.host_lost(hc.error):
                    # A write's walk: no cache, no next try (W7).
                    self.send_message(self._dead_line(hc.host, hc.error,
                                                      retry_in=0))
                    return
                self.send_message(self.t("host_check_failed",
                                         host=hc.host.name,
                                         error=human(hc.error, self.t)))
                return
            if getattr(updates, "pin_list_unreadable", False):
                pins_unreadable = True
                return
            if updates:
                batches.append((hc.checker, updates))
        container_flags.check_on_hosts(
            [host for host, _ in selections],
            checker_for=lambda h: self._checker_for(h, checker),
            only_for=scoped.__getitem__, debug_sink=self,
            on_host=_batch, t=self.t)
        if pins_unreadable:
            # Not "no update matches": nothing could be checked, and
            # nothing may run (see `pin_list_unreadable`).
            self.send_message(self.t("update_refused_pin_list"))
            return
        if not batches:
            # "No pending updates" only when every host was checked; a
            # host that could not be has said so above (F6).
            if not check_failed:
                self.send_message(self.t("update_scoped_none", pattern=arg)
                                  + self._local_hint(aim))
            return
        total = sum(len(u) for _, u in batches)
        self.send_message(self.t("update_scoped_starting",
                                 count=total, pattern=arg)
                          + self._local_hint(aim))
        if len(batches) == 1:
            host_checker, updates = batches[0]
            threading.Thread(target=self.run_updates,
                             args=(host_checker,),
                             kwargs={"updates": updates}).start()
        else:
            # Several hosts: one run over all of them (UX6), as "Update
            # all" is, so it is one status message with its lines under
            # each host. It used to be one `run_updates` per host, one
            # after the other: a status message and a closing line each.
            # The run takes each host's checker from the registry, the
            # local one from here; it claims every host at once (P1), so
            # one busy host queues the whole request, and the entries of
            # the free ones start at once on their own drainers.
            merged = [u for _hc, updates in batches for u in updates]
            threading.Thread(target=self.run_updates, args=(checker,),
                             kwargs={"updates": merged}).start()

    def _cmd_check(self, text, checker, scheduler, user_id, *, aim):
        # Don't run a check while a manual update is in progress —
        # `check_all` would still see in-flight containers as
        # "available" (they're on the pre-pull digest until the
        # recreate lands), producing a misleading second "Updates
        # Available" notification a few seconds after the user
        # already tapped "Update all". `run_updates` itself is
        # single-instance protected so no data harm, but the UX
        # confusion was real. Reported by @famewolf in #26.
        if self.engine.hosts_busy(aim.targets):
            self.send_message(self.t("update_already_running"))
            return
        # Every managed host (#7) — a look-around costs nothing but
        # time, so the wide default is the useful one here.
        self._run_full_check(checker, aim.targets)

    def _cmd_updateall(self, text, checker, scheduler, user_id, chat_id, *,
                       aim):
        # `/updateall @nas` used to drop the `@nas` on the floor and
        # update every host — the argument was never parsed at all,
        # and the answer to "just the NAS please" was "everything,
        # everywhere, no questions asked" (#2, three-host setup).
        _arg, _targets, _err = aim.arg, aim.targets, aim.error
        if _err:
            self.send_message(_err)
            return
        if _arg:
            # `/updateall` takes a host and nothing else. A container
            # name here means the user wanted `/update`, and quietly
            # updating everything instead is the worst reading.
            self.send_message(self.t("updateall_usage"))
            return
        _snapshot = None
        if _targets is not None:
            _names = {h.name for h in _targets}
            _snapshot = [u for u in read_pending(self.config.pending_file)
                         if (u.get("host") or self.hosts.local.name)
                         in _names]
            if not _snapshot:
                self.send_message(self.t("no_pending_updates")
                                  + self._local_hint(aim))
                return
        self._handle_callback({"data": "update_all",
                               "from": {"id": user_id},
                               "id": "cmd",
                               "message": {"message_id": None,
                                           "chat": {"id": chat_id}}},
                              checker, snapshot=_snapshot)

    # The typed commands, by word (D9). `_handle_message` looks the
    # command word up here (`_text_route`) and the route it finds answers;
    # the words are exactly the names in commands.COMMANDS plus their
    # aliases (T2 holds that). Before D9 this was an ordered list of
    # prefix tests, so `/ping` was a `/pin`, `/notes` a `/note`, and a
    # word nobody handled fell out of the bottom in silence; a word that
    # is not in here is now told so. Where a word means two things, its
    # entry says which is which: the word on its own, the word with an
    # argument, and whole texts that override both. A command that takes
    # no argument ignores one, as /backup and /testchannel always did.
    _TEXT_ROUTES = {
        # `/status <name>` — per-container detail with inline action
        # buttons. `/status @host` comes back as ("/status", targets) and
        # the overview answers with those. The arg-less `/status` keeps
        # the overview behaviour.
        "status": _word(_route("_cmd_status_overview", "status_targets"),
                        arg=_route("_cmd_status_arg", falls_through=True)),
        # The dry run's two spellings are whole texts: `/check --dry-run
        # @nas` is not one of them and resolves `--dry-run` as a name,
        # which T2 pins. `/dryrun` is check's alias in commands.py; it
        # takes a host (`/dryrun @nas`) and nothing else.
        "check": _word("_cmd_check", arg="_cmd_check_arg", exact={"/check --dry-run": "_cmd_check_dry_run", "/check dry-run": "_cmd_check_dry_run"}),
        "dryrun": _word("_cmd_check_dry_run", arg="_cmd_check_dry_run_arg"),
        "update": _word("_cmd_update"),
        "changelog": _word("_cmd_changelog", arg="_cmd_changelog_container"),
        # `/updates [@host]`. With one host an argument narrows nothing;
        # before D9 it fell through every branch and nothing answered.
        "updates": _word("_cmd_updates"),
        "debug": _word("_cmd_debug"),
        "maintenance": _word("_cmd_maintenance"),
        "cleanup": _word("_cmd_cleanup"),
        "checkimages": _word("_cmd_checkimages"),
        "events": _word("_cmd_events"),
        # Container lifecycle commands — start / stop / restart.
        # Same partial-name matching as /pin / /logs. Stop and restart
        # refuse on the Docksentry container itself (#16 / #17). Code
        # path is shared with the inline buttons in /status <name>.
        # Bare `/stop` lands here too, so it answers with the usage
        # line instead of the silence a trailing-space match left it
        # in — `/logs` and `/audit` already did.
        "stop": _word("_cmd_lifecycle"),
        # Exactly `/restart` restarts DOCKSENTRY; `/restart <name>` — and
        # `/restart ` with a stray space, which was the lifecycle usage
        # line before D9 too — is the lifecycle command. It used to be a
        # matter of order: a prefix test for `/restart` ahead of it
        # swallowed the bare form, and `/restart` answered with the usage
        # line instead of restarting anything (2f73b59 — in beta.20 and
        # beta.21; 2.17.1 is unaffected).
        "restart": _word("_cmd_lifecycle", exact={"/restart": "_cmd_restart_self"}),
        # Exactly `/start` is the Telegram greeting, i.e. /help, not
        # "start a container with no name"; `/start <name>` starts one.
        "start": _word("_cmd_lifecycle", exact={"/start": "_cmd_help"}),
        "selfupdate": _word("_cmd_selfupdate", arg="_cmd_selfupdate_to"),
        "lang": _word("_cmd_lang"),
        "history": _word("_cmd_history"),
        "pin": _word("_cmd_pin"),
        "unpin": _word("_cmd_unpin"),
        "autoupdate": _word("_cmd_autoupdate"),
        "cooldown": _word("_cmd_cooldown"),
        "protect": _word("_cmd_protect"),
        "note": _word("_cmd_note"),
        "trustrunning": _word("_cmd_trustrunning"),
        "askmajor": _word("_cmd_askmajor"),
        "testchannel": _word("_cmd_testchannel"),
        "hosts": _word("_cmd_hosts"),
        "restore": _word("_cmd_restore"),
        # The `Update all` press it synthesises carries the chat it was
        # typed in, so /updateall gets the chat id on top.
        "updateall": _word(_route("_cmd_updateall", "chat_id")),
        "backup": _word("_cmd_backup"),
        "audit": _word("_cmd_audit"),
        "setlink": _word("_cmd_setlink"),
        "groups": _word("_cmd_groups", arg="_cmd_groups_arg"),
        "settings": _word("_cmd_settings"),
        "logs": _word("_cmd_logs"),
        "help": _word("_cmd_help", arg="_cmd_help_detail"),
    }

    def _handle_message(self, message, checker, scheduler):
        text = message.get("text", "")
        user_id = str(message.get("from", {}).get("id", ""))
        chat_id = message.get("chat", {}).get("id")

        if not self._check_auth(chat_id, user_id, kind="message"):
            return

        # A backup dropped into the chat (#2, @NotRetarded): "I'd love to
        # see if it's possible to perform a /restore for Telegram by
        # attaching that file from the backup. That will keep you out of
        # the GUI even for restores." The other half of /backup, and the
        # half that matters on the day the Web UI is the thing you cannot
        # reach.
        #
        # It does not act on the file. Restoring overwrites settings,
        # groups, pins and links, and a file arriving in a chat is not a
        # decision — so this answers with what it found and a button, and
        # the press is what restores. Same reasoning as Discord's /stop.
        doc = message.get("document")
        if doc and not text.startswith("/"):
            self._offer_restore(doc, asker=user_id)
            return

        # Telegram's group-multi-bot-disambiguation: in a group with
        # ≥ 2 bots, tapping a registered command in the picker sends
        # `/check@dockmox-bot` rather than `/check`. Three cases to
        # handle correctly (#21 + #25):
        #   1. No `@` in the command token → handle as usual.
        #   2. `@<our-username>` → strip and handle (we're the target).
        #   3. `@<some-other-bot>` → silent ignore (not for us).
        # The old v1.18.5 implementation stripped any `@` blindly,
        # which made every bot in the group respond regardless of who
        # was being addressed — defeating the point of targeted
        # addressing. User mentions later in the payload (e.g.
        # `/notify @someone hello`) are still preserved because we
        # only touch the first token.
        addressed_to_us = False
        if text.startswith("/") and "@" in text.split(maxsplit=1)[0]:
            # Up to the first whitespace of any kind, as commands.command_word
            # reads the word: `/status\n@nas` is /status for host nas, not
            # a command for a bot called "nas".
            cmd = text.split(maxsplit=1)[0]
            target = cmd.split("@", 1)[1]
            own = (self.bot_username or "").lower()
            if own and target.lower() != own:
                # Addressed to a different bot — stay silent.
                return
            text = cmd.split("@", 1)[0] + text[len(cmd):]
            addressed_to_us = bool(own)

        # Audit trail (v2.1). One seam, after the auth check and after
        # the filter above, so only commands this bot takes are recorded
        # — same reasoning as the Web UI's single point in do_POST. It
        # sat before the filter, and `/stop@otherbot x` went into this
        # instance's trail. Read-only commands land here too; for a trail
        # "who looked" is as legitimate a question as "who changed". The
        # command word ends at any whitespace, as `commands.command_word`
        # reads it: `/stop\nweb` stops web and is recorded as /stop web.
        if text.startswith("/"):
            try:
                _words = text.split(maxsplit=1)
                cmd = _words[0]
                rest = _words[1].strip() if len(_words) > 1 else ""
                audit = getattr(self, "audit", None)
                if audit is not None:
                    audit.record("telegram", user_id, cmd,
                                 rest.split()[0] if rest else "",
                                 {"args": rest} if rest else None)
            except Exception:
                pass

        # `-?` as a per-command help alias (#15, @LeeNX): `/protect -?`
        # behaves exactly like `/help protect`, routed through the canonical
        # /help path.
        text = self._help_alias(text)

        # The hosts a /status is aimed at (#7). Stays None on a single-host
        # install and until the argument has been parsed, which is what the
        # overview (_cmd_status_overview) reads it as ("not resolved yet").
        status_targets = None
        # The command word's route answers; see _TEXT_ROUTES. At most two
        # steps: the second is the text a falling-through route handed back.
        for _step in range(2):
            word, route = _text_route(self._TEXT_ROUTES, text)
            if route is None:
                # Not a word we have. Said where it is certainly ours to
                # answer: a group may hold other bots, and a bare `/foo`
                # there can be theirs — talking over them would be worse
                # than the silence this replaces. Named (`/foo@us`), or in
                # any other chat, it is ours. Chatter (`word` None) gets
                # nothing, as always.
                in_group = message.get("chat", {}).get("type") in (
                    "group", "supergroup")
                if word is not None and (addressed_to_us or not in_group):
                    self.send_message(self.t("chan_unknown_command",
                                             name="/" + word))
                return
            method, extra, falls_through = route
            values = {"status_targets": status_targets, "chat_id": chat_id}
            # The hosts, picked here once by the command's declared
            # targeting (commands.py, D12) and handed on as `aim`; a
            # command that picks none is called without one.
            aim = self._word_aim(word, text)
            out = getattr(self, method)(text, checker, scheduler, user_id,
                                        *(values[name] for name in extra),
                                        **({} if aim is None
                                           else {"aim": aim}))
            if not falls_through or out is None:
                return
            # The two-step route (`/status @host`): the text and targets it
            # handed back are looked up and answered next.
            text, status_targets = out
