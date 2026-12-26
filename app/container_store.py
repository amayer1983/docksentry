#!/usr/bin/env python3
"""Persistent state for per-container flags (pinned, auto-update).

Used by TelegramBot, the scheduler and the Web UI. Storing the lists in a
small dedicated module instead of the Telegram bot lets headless setups
(no Telegram) still pin containers and toggle auto-update via the Web UI.
"""

import functools
import json
import os
import tempfile
import threading
import urllib.parse


# ── Link safety (#20, #52) ─────────────────────────────────────────────
# Hard cap on stored/label link length. Long enough for any real
# changelog URL, short enough to keep notification payloads sane.
MAX_LINK_LENGTH = 500

# Characters that can break out of the contexts a link gets rendered in:
# HTML attributes (quotes, angle brackets), Markdown links (parentheses,
# brackets are handled by the parser but `(` `)` end the target), and
# shell/JS-ish escapes (backslash, backtick). `{}`, `|`, `^` are not
# legal in a URI unencoded anyway, so rejecting them costs nothing.
_UNSAFE_LINK_CHARS = frozenset('()<>"\'`\\{}|^')


def is_safe_link(url):
    """True when `url` is safe to render as an `href` / Markdown target.

    This is the ONLY thing standing between a user-controlled string and
    script execution in the Web UI. `html.escape()` does NOT help here:
    it encodes `<`, `>`, `&`, quotes — but it does not touch the URL
    *scheme*, so a `javascript:` URL survives escaping intact and runs
    on click. There is no CSP header, the UI is same-origin with every
    `/api/*` POST endpoint, and neither Basic-Auth nor the CSRF token
    protects against script running inside the page itself.

    Rules:
      - scheme must be exactly `http` or `https`, decided by
        `urllib.parse.urlparse` — NOT by `str.startswith()`. A
        startswith check is trivially defeated by `JavaScript:` (the
        scheme is case-insensitive) or by leading whitespace/control
        characters, both of which browsers strip before dispatching.
      - a hostname must be present, which also rejects scheme-relative
        values like `//evil.example` that inherit the current scheme.
      - no character that could terminate an HTML attribute or a
        Markdown link target, and no whitespace or control character.
      - at most MAX_LINK_LENGTH characters.

    Whitespace is rejected outright rather than stripped: a leading
    space (or tab, or newline) in front of `javascript:` is exactly the
    trick that defeats naive prefix checks, and no legitimate URL needs
    a literal space — that is what %20 is for.
    """
    if not isinstance(url, str) or not url:
        return False
    if len(url) > MAX_LINK_LENGTH:
        return False
    for ch in url:
        # Control characters (incl. the NUL/TAB/CR/LF that urlparse
        # silently strips but browsers act on), any kind of whitespace,
        # and the attribute/markdown breakers.
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            return False
        if ch.isspace() or ch in _UNSAFE_LINK_CHARS:
            return False
    try:
        parts = urllib.parse.urlparse(url)
    except ValueError:
        # e.g. malformed IPv6 literal — treat as unsafe, not as a crash
        return False
    if parts.scheme not in ("http", "https"):
        return False
    if not parts.hostname:
        return False
    return True


def atomic_write_json(path, data, **dump_kwargs):
    """Atomic JSON write — survive power-loss / OOM / mid-write kill
    without corrupting the target file.

    The naïve ``open(path, "w")`` truncates the target to 0 bytes
    immediately, before ``json.dump`` writes any content. A kill
    between truncate and close (host reboot, Docker daemon restart,
    OOM, power loss) leaves a 0-byte or partial-JSON file. Next boot
    parses it, fails with JSONDecodeError, and the loader falls back
    to empty defaults — silently wiping persistent state.

    Reported by @famewolf in #2 after three of his hosts simultaneously
    rebooted (likely unattended-upgrades) and all came back with empty
    config. Bug existed in this codebase since v1.7.0; v1.22.0 fixed
    settings.json + the _save_dict files; v1.22.1 extends coverage to
    every JSON write in the codebase (list-format files, history,
    pending updates, maintenance state, weekly-report state, post-
    selfupdate history fixup).

    Strategy: write to a unique temp file beside the target (see the
    note below on why the name must be unique), ``flush()`` + ``os.fsync()`` to
    push bytes through the kernel page cache to disk, then
    ``os.replace()`` which is POSIX-atomic — either the new file is
    fully visible or the old one is still there, never a partial state.

    ``dump_kwargs`` is forwarded to ``json.dump`` so call sites can
    pass ``indent=2`` etc. as before.

    Errors are propagated to the caller — wrap in try/except where
    that's the current behaviour (most call sites print a warning and
    continue rather than crash on failed save).
    """
    # The temp name must be UNIQUE per writer, not `<path>.tmp`.
    # With a fixed name two threads writing the same file open the same
    # temp file, interleave their `json.dump` output into it, and the
    # `os.replace` below publishes the mixture — which is the opposite
    # of what this function promises. Measured on 18.10.2026 with two
    # writers against one file: of 7309 reads, 262 got invalid JSON and
    # 75 got *valid* JSON containing fields from both writes. The second
    # kind is the dangerous one: nothing raises, and a `pinned.json`
    # that parses but lost an entry means that container is no longer
    # protected.
    #
    # `mkstemp` in the target directory keeps `os.replace` on the same
    # filesystem, which is what makes it atomic.
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=os.path.basename(path) + ".",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, **dump_kwargs)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        sync_dir(d)
    except BaseException:
        # Our own temp file, named by us — safe to remove, and nobody
        # else can be holding it. Leaving it behind would litter the
        # state directory with one file per failed write.
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def sync_dir(directory):
    """fsync a directory, so a rename in it reaches the disk.

    The rename is an entry in the directory, not in the file: syncing
    the temp file makes its bytes durable, but after a power cut the
    directory can still name the old file. Best effort — some
    filesystems refuse to sync a directory, and that is not a failed
    write.
    """
    try:
        fd = os.open(directory or ".", os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


# ── update_history.json ────────────────────────────────────────────────
#: How many entries update_history.json keeps. One number for every
#: writer: the update checker and the self-update each had their own
#: `[-100:]`, and the start's version fill-in wrote back whatever it read.
HISTORY_KEEP = 100


def read_history(path):
    """update_history.json as a list of entry dicts.

    `[]` when the file is missing (nothing said), and `[]` with one log
    line when it cannot be used: not readable, not UTF-8, not JSON, or
    not a list. Entries that are not objects are left out — every reader
    does `.get` on them. The pages and the reports read the file through
    here, so a stray byte or a wrong shape is the same answer for all of
    them instead of an exception in whichever happened to read it first.
    One reader keeps its own: the queue's "already updated" check
    (`UpdateEngine._updated_since`) opens the file itself and takes
    anything it cannot use as no evidence — a rule change here does not
    reach it.
    """
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (ValueError, OSError) as e:
        print(f"Failed to read {path}: {e}")
        return []
    if not isinstance(data, list):
        print(f"Failed to read {path}: expected a list, got "
              f"{type(data).__name__}")
        return []
    return [h for h in data if isinstance(h, dict)]


def append_history(path, entry):
    """Add one entry, keep the newest `HISTORY_KEEP`. Raises OSError.

    Read, appended and written under the file's lock (P1): two hosts
    finishing an update in the same moment each read the old list, and
    the later write lost the other's entry — its update was gone from the
    history and from "already updated" (Q16i). The self-update wrote
    without the lock until 29.11.2026.
    """
    with path_lock(path):
        history = read_history(path)
        history.append(entry)
        atomic_write_json(path, history[-HISTORY_KEEP:], indent=2)


# ── Checked on the way out ─────────────────────────────────────────────
# Every state file is one a person can edit and a backup can fill, so
# what the store hands out is checked entry by entry: a link that
# `is_safe_link` refuses, a note that is not text, a group that is not an
# object, a list entry that is not a name. Each one left out is said once per process, not on every read — these
# getters run on every page.
_SAID = set()
_SAID_GUARD = threading.Lock()


def _left_out(path, key, why):
    with _SAID_GUARD:
        if (path, key) in _SAID:
            return
        _SAID.add((path, key))
    print(f"{os.path.basename(path)}: entry {str(key)[:80]!r} left out "
          f"({why})")


def _names(path, items):
    """The entries of a list file that are names (strings)."""
    out = []
    for item in items:
        if isinstance(item, str):
            out.append(item)
        else:
            _left_out(path, repr(item), "not a container name")
    return out


# ── Serialising the writers ────────────────────────────────────────────
# `atomic_write_json` above makes a single write all-or-nothing. That is
# not enough for what this module actually does, which is read-modify-
# write: `pin()` loads the list, appends, saves. Two threads doing that
# at once both read the old list, and the second save overwrites the
# first — no corruption, no error, one pin silently gone.
#
# Four threads touch these files (scheduler, monitor, Telegram, Web UI)
# and before 18.10.2026 this module contained no lock of any kind.
#
# One reentrant lock per path, so a mutator can hold it across its whole
# load-modify-save while the `_load`/`_save` helpers inside take it
# again. Per path rather than one global lock so a slow write to one
# file does not block an unrelated one; reentrant because the mutators
# nest. Contention is a non-issue here — these files are a few hundred
# bytes and writes are rare.
_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


def path_lock(path):
    """The reentrant lock guarding `path`. Same object for the same path."""
    with _LOCKS_GUARD:
        lock = _LOCKS.get(path)
        if lock is None:
            lock = _LOCKS[path] = threading.RLock()
        return lock


def guarded(attr):
    """Hold the lock for `self.<attr>` across the whole method.

    For the read-modify-write methods below. The lock is reentrant, so
    the `_load`/`_save` calls inside the body take it again without
    deadlocking. Applied as a decorator rather than by wrapping each
    body in a `with` block so the diff stays one line per method and
    the indentation of 16 existing methods does not move.

    Every method using this touches exactly one state file (checked),
    so no method ever holds two of these locks and there is no lock
    ordering to get wrong.

    `attr` may be dotted (`"store.pinned_file"`) so the per-host view
    below can lock the same path as the store it wraps — it must be the
    SAME lock object, or the two classes serialise against each other
    not at all.
    """
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(self, *args, **kwargs):
            target = self
            for part in attr.split("."):
                target = getattr(target, part)
            with path_lock(target):
                return fn(self, *args, **kwargs)
        return wrapper
    return deco


class ContainerStore:
    def __init__(self, config):
        self.pinned_file = config.pinned_file
        self.autoupdate_file = config.autoupdate_file
        self.update_windows_file = config.update_windows_file
        self.ask_before_major_file = config.ask_before_major_file
        self.trust_running_file = config.trust_running_file
        self.cooldown_file = config.cooldown_file
        self.protect_stop_file = config.protect_stop_file
        self.major_pending_file = config.major_pending_file
        self.groups_file = config.groups_file
        self.notes_file = config.notes_file
        self.links_file = config.links_file

    # ── Pinned ────────────────────────────────────────────────

    def get_pinned(self):
        return self._load(self.pinned_file)

    def save_pinned(self, names):
        return self._save(self.pinned_file, names)

    def is_pinned(self, name):
        """Is `name` pinned? An unreadable pin list answers YES.

        The three `is_*` guards below all fail CLOSED, and this is a
        deliberate reversal. Until 18.10.2026 a `pinned.json` that could
        not be parsed came back as `[]`, which reads as "nothing is
        pinned" — so the one thing a pin exists to prevent, an
        unattended update, is exactly what a damaged pin file caused.
        The two lines below are what the code does NOW; the second one
        answered False until that date, and this block printed the old
        answer as a current measurement until 16.11.2026.
        Measured:

            healthy   : is_pinned('db') -> True
            truncated : is_pinned('db') -> True

        `update_checker.py` makes the same reversal on its own copy of
        the read — it has never owned a store, so it reads
        `pinned_containers.json` directly and returns `EVERYTHING_PINNED`
        where this returns True. Until 07.11.2026 it returned `[]`
        instead, so this guard protected the detail page while the code
        that recreates containers failed open; see
        `test_pin_fail_closed.py`.
        Treating "I cannot read the list" as "everything is protected"
        is the wrong answer in at most one direction: an update is
        delayed until somebody looks at the loud message `_load_checked`
        prints — and the checker's own copy of the read says so through
        `_pin_file_unreadable`, which it did not until 16.11.2026. The
        other direction loses a database.

        A *missing* file is not an error — nothing was ever pinned —
        and still answers no.
        """
        readable, pinned = self._load_checked(self.pinned_file)
        if not readable:
            return True
        return name in pinned

    @guarded("pinned_file")
    def pin(self, name):
        pinned = self.get_pinned()
        if name not in pinned:
            pinned.append(name)
            self.save_pinned(pinned)
            return True
        return False

    @guarded("pinned_file")
    def unpin(self, name):
        pinned = self.get_pinned()
        if name in pinned:
            pinned.remove(name)
            self.save_pinned(pinned)
            return True
        return False

    # ── Auto-update ───────────────────────────────────────────

    def get_autoupdate(self):
        return self._load(self.autoupdate_file)

    def save_autoupdate(self, names):
        return self._save(self.autoupdate_file, names)

    def is_auto(self, name):
        return name in self.get_autoupdate()

    @guarded("autoupdate_file")
    def toggle_auto(self, name):
        """Toggle auto-update for `name`. Returns the new state (True=on)."""
        current = self.get_autoupdate()
        if name in current:
            current.remove(name)
            self.save_autoupdate(current)
            return False
        else:
            current.append(name)
            self.save_autoupdate(current)
            return True

    # ── Update windows ────────────────────────────────────────
    # Stored as a dict { container_name: {"start": "HH:MM", "end": "HH:MM",
    # "weekdays": [0..6] } } where weekday 0 = Monday (Python convention).

    def get_update_windows(self):
        return self._load_dict(self.update_windows_file)

    def get_update_window(self, name):
        return self.get_update_windows().get(name)

    @guarded("update_windows_file")
    def set_update_window(self, name, start, end, weekdays):
        windows = self.get_update_windows()
        windows[name] = {
            "start": start,
            "end": end,
            "weekdays": sorted({int(d) for d in weekdays if 0 <= int(d) <= 6}),
        }
        self._save_dict(self.update_windows_file, windows)

    @guarded("update_windows_file")
    def clear_update_window(self, name):
        windows = self.get_update_windows()
        if name in windows:
            del windows[name]
            self._save_dict(self.update_windows_file, windows)

    # ── Ask-before-major ──────────────────────────────────────
    # List of container names that require confirmation for major
    # version bumps (semantic-version major component changes).

    def get_ask_before_major(self):
        return self._load(self.ask_before_major_file)

    def is_ask_before_major(self, name):
        """Fails closed — an unreadable list means ask, never update a major silently. See `is_pinned`."""
        readable, names = self._load_checked(self.ask_before_major_file)
        if not readable:
            return True
        return name in names

    @guarded("ask_before_major_file")
    def toggle_ask_before_major(self, name):
        names = self.get_ask_before_major()
        if name in names:
            names.remove(name)
        else:
            names.append(name)
        self._save(self.ask_before_major_file, names)
        return name in names

    # ── Trust running state over healthcheck (#9) ─────────────
    def get_trust_running(self):
        return self._load(self.trust_running_file)

    def is_trust_running(self, name):
        return name in self.get_trust_running()

    @guarded("trust_running_file")
    def toggle_trust_running(self, name):
        names = self.get_trust_running()
        if name in names:
            names.remove(name)
        else:
            names.append(name)
        self._save(self.trust_running_file, names)
        return name in names

    # ── Protect from stop (#38) ───────────────────────────────
    def get_protect_stop(self):
        return self._load(self.protect_stop_file)

    def is_protect_stop(self, name):
        """Fails closed — an unreadable list means protected, never stop it unasked. See `is_pinned`."""
        readable, names = self._load_checked(self.protect_stop_file)
        if not readable:
            return True
        return name in names

    @guarded("protect_stop_file")
    def toggle_protect_stop(self, name):
        names = self.get_protect_stop()
        if name in names:
            names.remove(name)
        else:
            names.append(name)
        self._save(self.protect_stop_file, names)
        return name in names

    # ── Per-container update cooldown (seconds) (#2) ──────────
    def get_cooldowns(self):
        return self._load_dict(self.cooldown_file)

    def get_cooldown(self, name):
        """Cooldown seconds for a container (0 = none). Clamped to [0, 600]."""
        try:
            return max(0, min(600, int(self.get_cooldowns().get(name, 0) or 0)))
        except (ValueError, TypeError):
            return 0

    @guarded("cooldown_file")
    def set_cooldown(self, name, seconds):
        """Set (or, when seconds<=0, clear) a container's update cooldown."""
        cds = self.get_cooldowns()
        try:
            seconds = max(0, min(600, int(seconds)))
        except (ValueError, TypeError):
            seconds = 0
        if seconds:
            cds[name] = seconds
        else:
            cds.pop(name, None)
        self._save_dict(self.cooldown_file, cds)
        return seconds

    # ── Pending major-version confirmations ───────────────────
    # Persisted across restarts — entries hold enough metadata for the
    # confirmation flow to resume the update on user click.

    def get_pending_major(self):
        return self._load_dict(self.major_pending_file)

    def major_ran_notes(self):
        """`(host, name)` → the deferred major that was confirmed and
        updated although its entry could not be taken out of the file
        (the data directory full); the confirmation reads it so it does
        not update a second time. In memory only. It belongs to the
        request it was made for: a request stored again ends it
        (`add_pending_major`), so a later request of the same payload is
        asked for as a new one. One that was skipped is gone from the
        file, and a confirmation finds no request before it looks here."""
        notes = getattr(self, "_major_ran", None)
        if notes is None:
            notes = self._major_ran = {}
        return notes

    def _forget_major_ran(self, key):
        try:
            self.major_ran_notes().pop(split_host_key(key), None)
        except Exception:                                   # noqa: BLE001
            pass

    @guarded("major_pending_file")
    def add_pending_major(self, name, payload):
        pending = self.get_pending_major()
        pending[name] = payload
        self._save_dict(self.major_pending_file, pending)
        self._forget_major_ran(name)

    @guarded("major_pending_file")
    def remove_pending_major(self, name, errors=None):
        """True when `name` was in the file. `errors`, when given, gets
        the OSError of a write that failed: then the entry is still in
        the file, whatever this returns, and the caller that ran the
        update behind it has to know (see `_confirm_major_update`)."""
        pending = self.get_pending_major()
        if name in pending:
            del pending[name]
            self._save_dict(self.major_pending_file, pending, errors=errors)
            return True
        return False

    # ── Container groups ──────────────────────────────────────
    # Stored as a dict keyed by an opaque slug:
    #   { "media-stack": {
    #       "name": "Media Stack",
    #       "containers": ["plex", "sonarr", "radarr"],
    #       "wait_seconds": 30,
    #     }, ... }
    # A container can be in at most ONE group — set_group() removes it from
    # any other group automatically.

    def get_groups(self):
        """Groups that are objects, each with a list of member names."""
        out = {}
        for gid, group in self._load_dict(self.groups_file).items():
            if not isinstance(group, dict):
                _left_out(self.groups_file, gid, "not a group")
                continue
            members = group.get("containers")
            if members is None:
                out[gid] = group
                continue
            if not isinstance(members, list):
                _left_out(self.groups_file, gid, "member list is not a list")
                members = []
            out[gid] = dict(group, containers=_names(self.groups_file,
                                                     members))
        return out

    def get_group(self, group_id):
        return self.get_groups().get(group_id)

    def get_group_for_container(self, container_name):
        """Return (group_id, group_dict) for the container, or (None, None)."""
        for gid, g in self.get_groups().items():
            if container_name in (g.get("containers") or []):
                return gid, g
        return None, None

    @guarded("groups_file")
    def save_group(self, group_id, name, containers, wait_seconds=30,
                   restart_dependents=False):
        """Create or update a group. Removes the listed containers from any
        other group (one-group-per-container invariant).

        Args:
            restart_dependents: When True, updating the FIRST container in
                the list (= the "head", e.g. Gluetun) triggers a restart
                of all other group members AFTER the head reports healthy.
                Use for VPN-sidecar / shared-network-namespace setups
                where dependents lose connectivity when the namespace
                owner restarts.
        """
        groups = self.get_groups()
        cleaned = [c.strip() for c in containers if c and c.strip()]
        # Remove these containers from every other group
        for other_id, other in list(groups.items()):
            if other_id == group_id:
                continue
            other["containers"] = [c for c in (other.get("containers") or []) if c not in cleaned]
            if not other["containers"]:
                del groups[other_id]
        try:
            wait = max(0, min(int(wait_seconds), 600))
        except (ValueError, TypeError):
            wait = 30
        groups[group_id] = {
            "name": name.strip() or group_id,
            "containers": cleaned,
            "wait_seconds": wait,
            "restart_dependents": bool(restart_dependents),
        }
        self._save_dict(self.groups_file, groups)

    @guarded("groups_file")
    def delete_group(self, group_id):
        groups = self.get_groups()
        if group_id in groups:
            del groups[group_id]
            self._save_dict(self.groups_file, groups)
            return True
        return False

    @guarded("groups_file")
    def reorder_group_container(self, group_id, container_name, direction):
        """Move a container up (direction='up') or down ('down') one slot
        within its group. No-op when already at the edge."""
        groups = self.get_groups()
        g = groups.get(group_id)
        if not g:
            return False
        names = list(g.get("containers") or [])
        try:
            idx = names.index(container_name)
        except ValueError:
            return False
        if direction == "up" and idx > 0:
            names[idx - 1], names[idx] = names[idx], names[idx - 1]
        elif direction == "down" and idx < len(names) - 1:
            names[idx], names[idx + 1] = names[idx + 1], names[idx]
        else:
            return False
        g["containers"] = names
        groups[group_id] = g
        self._save_dict(self.groups_file, groups)
        return True

    # ── Container notes ───────────────────────────────────────
    # { container_name: "free-text note" }

    def get_notes(self):
        """Notes that are text."""
        out = {}
        for name, note in self._load_dict(self.notes_file).items():
            if isinstance(note, str):
                out[name] = note
            else:
                _left_out(self.notes_file, name, "not text")
        return out

    def get_note(self, name):
        return self.get_notes().get(name, "")

    @guarded("notes_file")
    def set_note(self, name, text):
        notes = self.get_notes()
        text = (text or "").strip()
        if text:
            # Cap length so the file stays reasonable
            notes[name] = text[:2000]
        else:
            notes.pop(name, None)
        self._save_dict(self.notes_file, notes)

    # ── Container links (#20) ─────────────────────────────────
    # { container_name: "https://..." } — manual override of the
    # repo/changelog URL that appears as a markdown link wrapping
    # the container name in update notifications. Falls back to the
    # OCI `image.source` label auto-detection when not set.

    def get_links(self):
        """Links that `is_safe_link` accepts — the rule every write path
        applies, now on the read as well."""
        out = {}
        for name, url in self._load_dict(self.links_file).items():
            if isinstance(url, str) and is_safe_link(url):
                out[name] = url
            else:
                _left_out(self.links_file, name,
                          "not a safe http(s) link")
        return out

    def get_link(self, name):
        return self.get_links().get(name, "")

    @guarded("links_file")
    def set_link(self, name, url):
        links = self.get_links()
        url = (url or "").strip()
        # Validation lives in the shared `is_safe_link` helper so the
        # Telegram `/setlink`, the Web UI and the `docksentry.link`
        # label (#52) all agree on what a link may look like. The old
        # `startswith("http://")` check here was not enough once the
        # value gets rendered as an `<a href>`. Empty clears the entry.
        if url and not is_safe_link(url):
            return False
        if url:
            links[name] = url
        else:
            links.pop(name, None)
        self._save_dict(self.links_file, links)
        return True

    # ── helpers ───────────────────────────────────────────────

    @staticmethod
    def _load(path):
        return ContainerStore._load_checked(path)[1]

    @staticmethod
    def _load_checked(path):
        """`(readable, list)` — the two cases `_load` cannot tell apart.

        A missing file and an unparsable one both come back as `[]` from
        `_load`, and for a *protection* list those mean opposite things:
        "nothing was ever pinned" versus "we have no idea what was
        pinned". Callers that gate an action on this list need the
        difference; see `is_pinned`.

        `readable` is False only when the file exists and could not be
        turned into a list.
        """
        if not os.path.exists(path):
            return True, []
        with path_lock(path):
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            # ValueError, not JSONDecodeError: one stray non-UTF-8 byte
            # raises UnicodeDecodeError, which is neither that nor an
            # OSError, and `is_pinned` raised instead of failing closed
            # (measured 29.11.2026). Both are ValueErrors.
            except (ValueError, OSError) as e:
                print(f"Failed to read {path}: {e}")
                return False, []
        if not isinstance(data, list):
            print(f"Failed to read {path}: expected a list, got "
                  f"{type(data).__name__}")
            return False, []
        return True, _names(path, data)

    @staticmethod
    def _save(path, names):
        """Atomic list write — same rationale as _save_dict, but for
        list-shaped files (pinned, autoupdate, ask_before_major). The
        v1.22.0 fix patched the dict path but missed this one — fixed
        in v1.22.1 via the shared atomic_write_json helper.

        True when it was written, False when it was not (and said so).
        `backup.restore` reported files as restored that this had failed
        to write, because nothing told it.
        """
        with path_lock(path):
            try:
                atomic_write_json(path, names)
            except OSError as e:
                # atomic_write_json removes its own temp file now that
                # the name is unique to the writer — unlinking
                # `<path>.tmp` here would hit nothing, or somebody
                # else's leftover.
                print(f"Failed to save {path}: {e}")
                return False
        return True

    @staticmethod
    def _load_dict(path):
        if not os.path.exists(path):
            return {}
        with path_lock(path):
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            except (ValueError, OSError) as e:     # see _load_checked
                print(f"Failed to read {path}: {e}")
                return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _save_dict(path, data, errors=None):
        """Atomic dict write — see module-level atomic_write_json for
        the rationale. Refactored in v1.22.1 to share the helper with
        every other JSON write in the codebase. Returns what `_save`
        returns. `errors`, a list, gets the OSError of a failed write.
        """
        with path_lock(path):
            try:
                atomic_write_json(path, data, indent=2)
            except OSError as e:
                if errors is not None:
                    errors.append(e)
                # See `_save` — the temp file cleans itself up now.
                print(f"Failed to save {path}: {e}")
                return False
        return True


def hosts_in_state(store):
    """`{host: entries}` for every host the state files name, local
    included. Counts entries, not containers: a pin and a note on one
    container are two."""
    found = {}

    def _count(key):
        if isinstance(key, str):
            host = split_host_key(key)[0]
            found[host] = found.get(host, 0) + 1

    for getter in ("get_pinned", "get_autoupdate", "get_ask_before_major",
                   "get_trust_running", "get_protect_stop"):
        for key in getattr(store, getter)():
            _count(key)
    for getter in ("get_cooldowns", "get_pending_major", "get_notes",
                   "get_links", "get_update_windows"):
        for key in getattr(store, getter)():
            _count(key)
    for group in store.get_groups().values():
        for key in group.get("containers") or []:
            _count(key)
    return found


def stale_host_note(config, store):
    """The start log's line about hosts the state still keeps entries
    for but that are not configured any more, or "".

    Said, not cleaned up: the entries do nothing while the host is gone,
    and they apply again the day a host with that name is added back —
    which may be another machine. Deleting them would lose a setup over
    a typo in DOCKER_HOSTS.
    """
    managed = {LOCAL_HOST} | {
        str(h.get("name", "")).strip().lower()
        for h in (getattr(config, "docker_hosts", None) or [])
        if isinstance(h, dict)}
    stale = {h: n for h, n in hosts_in_state(store).items()
             if h.lower() not in managed}
    if not stale:
        return ""
    names = ", ".join(f"{h} ({n} entr{'y' if n == 1 else 'ies'})"
                      for h, n in sorted(stale.items()))
    return (f"Kept state for host(s) not in DOCKER_HOSTS: {names}. Nothing "
            f"is done with it; it applies again if a host with that name "
            f"is added back.")


# ── Multi-host: one store, container names keyed per host (#7) ─────────

#: Separator between host name and container name in stored keys.
#: `/` can't occur in a Docker container name, so it can't collide with a
#: real name — and an unprefixed key therefore unambiguously means "local".
HOST_KEY_SEP = "/"

#: The implicit host: the machine Docksentry itself runs on. Its containers
#: are stored UNPREFIXED, which is why every existing data file stays valid
#: with no migration — a single-host install's state is already "local".
LOCAL_HOST = "local"


def host_key(host, name):
    """Storage key for `name` on `host` — `nas/nginx`, or plain `nginx`
    for the local host. Two hosts can each run an `nginx`; the flat lists
    in this module key on the container name alone, so without this they
    would collide."""
    if not host or host == LOCAL_HOST:
        return name
    return f"{host}{HOST_KEY_SEP}{name}"


def split_host_key(key):
    """Inverse of `host_key`: `nas/nginx` → `("nas", "nginx")`, and a bare
    `nginx` → `("local", "nginx")`."""
    host, sep, name = key.partition(HOST_KEY_SEP)
    if not sep:
        return LOCAL_HOST, key
    return host, name


def entry_host(entry):
    """The managed host an update / pending-update dict is about.

    `UpdateChecker.check_all` stamps every entry it writes with a `host`
    key. Entries written by a version older than #7 have none, and those
    are the local host — the only host such a version knew about. That one
    rule is why the pending file needed no migration and why a single-host
    install resolves every entry to `local` and keeps behaving identically.

    Lives here, next to `host_key`/`split_host_key`, so the orchestration
    (`UpdateEngine`) and the front ends (`TelegramBot`) cannot drift apart
    on what "which host is this about" means.
    """
    return (entry.get("host") or LOCAL_HOST) if isinstance(entry, dict) else LOCAL_HOST


class HostScopedStore:
    """A `ContainerStore` view bound to one host.

    Every container name going in is prefixed with the host, and every name
    coming out has the prefix stripped — so callers keep passing and seeing
    plain container names and never think about hosts. The per-host update
    engine and checker each get one of these; the local host's view is a
    no-op wrapper, so its keys stay exactly what they've always been.

    Deliberately explicit rather than a magic __getattr__ proxy: which
    arguments are container names differs per method (some take a name,
    some a list, `save_group` takes an id AND a list), and getting that
    wrong would silently write to the wrong key. Anything not listed here
    is host-independent and reached straight through `.store`.
    """

    def __init__(self, store, host=LOCAL_HOST):
        self.store = store
        self.host = host or LOCAL_HOST

    # Every method here returns the SAME SHAPE as the ContainerStore
    # method it wraps — list where the store returns a list, dict where it
    # returns a dict. A view that quietly hands back a set instead works
    # for `in` and then breaks the first caller that indexes, sorts or
    # JSON-serialises it, on multi-host installs only.
    # ── key translation ───────────────────────────────────────
    def _k(self, name):
        return host_key(self.host, name)

    def _mine(self, keys):
        """Only this host's entries, with the prefix stripped."""
        out = []
        for key in keys:
            host, name = split_host_key(key)
            if host == self.host:
                out.append(name)
        return out

    def _mine_dict(self, data):
        out = {}
        for key, value in (data or {}).items():
            host, name = split_host_key(key)
            if host == self.host:
                out[name] = value
        return out

    def _foreign(self, keys):
        """Everything that is NOT this host's — preserved verbatim on save
        so writing one host's list can't wipe another's."""
        return [k for k in keys if split_host_key(k)[0] != self.host]

    # ── pinned ────────────────────────────────────────────────
    def get_pinned(self):
        return self._mine(self.store.get_pinned())

    @guarded("store.pinned_file")
    def save_pinned(self, names):
        return self.store.save_pinned(
            self._foreign(self.store.get_pinned())
            + [self._k(n) for n in names])

    def is_pinned(self, name):
        return self.store.is_pinned(self._k(name))

    def pin(self, name):
        return self.store.pin(self._k(name))

    def unpin(self, name):
        return self.store.unpin(self._k(name))

    # ── auto-update ───────────────────────────────────────────
    def get_autoupdate(self):
        return self._mine(self.store.get_autoupdate())

    @guarded("store.autoupdate_file")
    def save_autoupdate(self, names):
        return self.store.save_autoupdate(
            self._foreign(self.store.get_autoupdate())
            + [self._k(n) for n in names])

    def is_auto(self, name):
        return self.store.is_auto(self._k(name))

    def toggle_auto(self, name):
        return self.store.toggle_auto(self._k(name))

    # ── update windows ────────────────────────────────────────
    def get_update_windows(self):
        return self._mine_dict(self.store.get_update_windows())

    def get_update_window(self, name):
        return self.store.get_update_window(self._k(name))

    def set_update_window(self, name, start, end, weekdays):
        return self.store.set_update_window(self._k(name), start, end, weekdays)

    def clear_update_window(self, name):
        return self.store.clear_update_window(self._k(name))

    # ── per-container toggles ─────────────────────────────────
    def get_ask_before_major(self):
        return self._mine(self.store.get_ask_before_major())

    def is_ask_before_major(self, name):
        return self.store.is_ask_before_major(self._k(name))

    def toggle_ask_before_major(self, name):
        return self.store.toggle_ask_before_major(self._k(name))

    def get_trust_running(self):
        return self._mine(self.store.get_trust_running())

    def is_trust_running(self, name):
        return self.store.is_trust_running(self._k(name))

    def toggle_trust_running(self, name):
        return self.store.toggle_trust_running(self._k(name))

    def get_protect_stop(self):
        return self._mine(self.store.get_protect_stop())

    def is_protect_stop(self, name):
        return self.store.is_protect_stop(self._k(name))

    def toggle_protect_stop(self, name):
        return self.store.toggle_protect_stop(self._k(name))

    # ── cooldowns ─────────────────────────────────────────────
    def get_cooldowns(self):
        return self._mine_dict(self.store.get_cooldowns())

    def get_cooldown(self, name):
        return self.store.get_cooldown(self._k(name))

    def set_cooldown(self, name, seconds):
        return self.store.set_cooldown(self._k(name), seconds)

    # ── deferred major updates ────────────────────────────────
    def get_pending_major(self):
        return self._mine_dict(self.store.get_pending_major())

    def add_pending_major(self, name, payload):
        return self.store.add_pending_major(self._k(name), payload)

    def remove_pending_major(self, name, errors=None):
        return self.store.remove_pending_major(self._k(name), errors=errors)

    # ── notes and links ───────────────────────────────────────
    def get_notes(self):
        return self._mine_dict(self.store.get_notes())

    def get_note(self, name):
        return self.store.get_note(self._k(name))

    def set_note(self, name, text):
        return self.store.set_note(self._k(name), text)

    def get_links(self):
        return self._mine_dict(self.store.get_links())

    def get_link(self, name):
        return self.store.get_link(self._k(name))

    def set_link(self, name, url):
        return self.store.set_link(self._k(name), url)

    # ── groups ────────────────────────────────────────────────
    # A group's *members* are container names and get prefixed; the group
    # id and its label don't. Groups deliberately do NOT span hosts (#7,
    # design question 4) — a group belongs to the host its members live on.
    def get_groups(self):
        out = {}
        for gid, group in (self.store.get_groups() or {}).items():
            members = self._mine(group.get("containers") or [])
            if members:
                out[gid] = dict(group, containers=members)
        return out

    def get_group(self, group_id):
        return self.get_groups().get(group_id)

    def get_group_for_container(self, container_name):
        """(group_id, group) for this host's container, else (None, None) —
        same shape as the underlying store. The group comes back with plain
        member names, like `get_group` does."""
        gid, group = self.store.get_group_for_container(self._k(container_name))
        if not gid:
            return None, None
        return gid, dict(group, containers=self._mine(group.get("containers") or []))

    def save_group(self, group_id, name, containers, wait_seconds=30, **kw):
        return self.store.save_group(group_id, name,
                                     [self._k(c) for c in containers],
                                     wait_seconds, **kw)

    def delete_group(self, group_id):
        return self.store.delete_group(group_id)

    def reorder_group_container(self, group_id, container_name, direction):
        return self.store.reorder_group_container(
            group_id, self._k(container_name), direction)
