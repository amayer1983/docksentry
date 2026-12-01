#!/usr/bin/env python3
"""Password hashing and browser sessions for the Web UI (#60, @NotRetarded).

What was here before: HTTP Basic Auth against `WEB_PASSWORD`, with the
password kept **in plaintext** in `settings.json` and hashed per request
only to compare it. Three things followed from that, all of which he
listed and all of which turned out to be true when measured:

* the browser's Basic Auth dialog is not a page of this application, so a
  password manager has nothing to fill in;
* there was no username. The header was split into user and password and
  the user half was then never looked at again, so any username got in;
* the password sat in cleartext in the settings file and in the compose
  file, and the settings file's 0600 was the whole of the protection.

This module fixes the first two of those. It does not do TLS, and that is
deliberate rather than pending: anyone exposing this beyond their own
network puts a reverse proxy in front of it, and Caddy or Traefik does
certificates, including renewal, far better than we would.

**Hashing.** scrypt from the standard library, which is the whole reason
this is a small file — no dependency for something a project with none
should not be taking one for. Parameters are stored *in* the string, so
raising them later does not lock anyone out: an old hash still verifies
with the numbers it was made with.

**Compatibility is the constraint.** `WEB_PASSWORD` is an environment
variable and an environment variable is plaintext by nature; there is no
hashing that away. So `verify()` accepts a stored value in either form,
and a plaintext one is compared in constant time exactly as before. What
changes is what gets *written*: a password set through the interface is
stored hashed, and a plaintext one already in `settings.json` is migrated
on first start.
"""

import base64
import hashlib
import hmac
import math
import os
import secrets
import threading
import time

#: Marker for our own format. Anything not starting with this is treated
#: as a plaintext password, which is what an env var necessarily is.
_PREFIX = "scrypt$"

#: scrypt cost parameters. n=16384 is roughly 100ms on this class of
#: hardware, which is the point: fast enough that a login does not feel
#: slow, slow enough that guessing at scale is unattractive. Stored in the
#: hash string, so these can be raised without invalidating old ones.
_N, _R, _P = 16384, 8, 1
_DKLEN = 32


def is_hashed(stored):
    """True if `stored` is one of our hashes rather than a plaintext one."""
    return isinstance(stored, str) and stored.startswith(_PREFIX)


def hash_password(password, salt=None):
    """`scrypt$n$r$p$salt$hash`, all base64, ready to put in settings.json."""
    salt = salt or os.urandom(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P,
                        dklen=_DKLEN, maxmem=64 * 1024 * 1024)
    b64 = lambda b: base64.b64encode(b).decode()
    return f"{_PREFIX}{_N}${_R}${_P}${b64(salt)}${b64(dk)}"


def utf8_bytes(value):
    """`value` as UTF-8 bytes, for `hmac.compare_digest`.

    On two `str` values compare_digest raises TypeError as soon as one
    of them has a character outside ASCII, so an umlaut in a password
    or a name ended the request instead of answering it (measured on
    1dacd8a). Bytes compare whatever they hold. `surrogatepass`
    encodes a lone surrogate as it is instead of raising, so nothing a
    client sends makes this throw.
    """
    return str(value).encode("utf-8", "surrogatepass")


def basic_text(encoded):
    """The `user:password` text of a Basic Auth header's base64 part.

    RFC 7617 leaves the encoding open unless the server asks for UTF-8,
    and a client may send latin-1: an umlaut password sent that way was
    refused and counted as a failure (measured on 12f15d3). UTF-8 first;
    bytes that are not UTF-8 are read as latin-1, which accepts any
    byte. Raises only for base64 that does not decode.
    """
    raw = base64.b64decode(encoded)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def verify(password, stored):
    """Does `password` match `stored`, in either form?

    Constant-time in both branches. The plaintext branch is not a
    fallback that should be removed later: `WEB_PASSWORD` in the
    environment can never be anything else.
    """
    if not stored:
        return False
    if not is_hashed(stored):
        return hmac.compare_digest(utf8_bytes(password), utf8_bytes(stored))
    try:
        _, n, r, p, salt_b64, hash_b64 = stored.split("$")
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        dk = hashlib.scrypt(password.encode(), salt=salt, n=int(n), r=int(r),
                            p=int(p), dklen=len(expected),
                            maxmem=64 * 1024 * 1024)
    except (ValueError, TypeError, MemoryError):
        # A malformed hash must not let anybody in, and must not take the
        # process down either.
        return False
    return hmac.compare_digest(dk, expected)


def username_matches(submitted, configured):
    """Is this username acceptable?

    An unset `WEB_USERNAME` accepts any name, which is exactly what the
    old code did — by accident, having parsed the name and thrown it
    away. Kept on purpose now: every existing setup has a password and no
    username, and making the name suddenly matter would lock those people
    out of their own dashboards on upgrade.
    """
    want = (configured or "").strip()
    if not want:
        return True
    return hmac.compare_digest(utf8_bytes(str(submitted or "").strip()),
                               utf8_bytes(want))


class SessionStore:
    """Browser sessions, in memory.

    In memory rather than on disk, and the interface says so: a restart
    signs everyone out. Writing them down would mean a file of live
    credentials on disk, which is most of what this change is trying to
    get away from, in exchange for not having to log in again after an
    update you performed yourself.

    Two clocks, because they answer different questions. **Idle** ends a
    session left open on a machine somebody walked away from. **Absolute**
    ends one that is being kept alive by a browser tab polling in the
    background, which no amount of idle timeout would ever catch.

    Guarded by a lock because the Web UI is a `ThreadingHTTPServer`: each
    request runs on its own thread and they share one store. Most single
    dict operations are atomic under the GIL, but `create()`'s eviction
    does `min(self._sessions, …)`, which iterates the dict — and a
    concurrent write mid-iteration raises `RuntimeError: dictionary
    changed size`. Only reachable at the 200-session cap and only with
    valid logins, so low-risk, but a lock is a few lines and removes the
    question entirely (it also covers free-threaded builds, where the
    single-op atomicity guarantee does not hold).
    """

    def __init__(self, idle_seconds=8 * 3600, max_seconds=7 * 24 * 3600,
                 limit=200):
        self.idle = int(idle_seconds)
        self.max = int(max_seconds)
        #: Bound, so a script hammering the login form cannot grow this
        #: without limit. Oldest first out.
        self.limit = int(limit)
        self._sessions = {}
        self._lock = threading.Lock()

    def _now(self):
        return time.time()

    def create(self, username):
        """A new session token. 32 bytes from `secrets`, so it is not
        guessable and does not encode anything about the user."""
        token = secrets.token_urlsafe(32)
        now = self._now()
        with self._lock:
            self._sweep_locked(now)
            if len(self._sessions) >= self.limit:
                oldest = min(self._sessions, key=lambda k: self._sessions[k][1])
                self._sessions.pop(oldest, None)
            self._sessions[token] = (username or "", now, now)
        return token

    def validate(self, token):
        """The username for a live session, or None. Touches it on success
        so that using the interface keeps it alive."""
        if not token:
            return None
        now = self._now()
        with self._lock:
            entry = self._sessions.get(token)
            if not entry:
                return None
            username, created, seen = entry
            if now - created > self.max or now - seen > self.idle:
                self._sessions.pop(token, None)
                return None
            self._sessions[token] = (username, created, now)
            return username

    def destroy(self, token):
        with self._lock:
            self._sessions.pop(token or "", None)

    def clear(self):
        """Every session, gone. What a password change has to do: the old
        password's sessions must not outlive it."""
        with self._lock:
            self._sessions.clear()

    def sweep(self):
        with self._lock:
            self._sweep_locked(self._now())

    def _sweep_locked(self, now):
        """Drop expired sessions. Caller holds the lock."""
        for token, (_, created, seen) in list(self._sessions.items()):
            if now - created > self.max or now - seen > self.idle:
                self._sessions.pop(token, None)

    def __len__(self):
        with self._lock:
            return len(self._sessions)


class SignInGuard:
    """Failed sign-ins per client address, and the pause they earn.

    Four failures in a row are free — people mistype. The fifth starts a
    pause of `first_pause` seconds (`free` is the count that starts it).
    During a pause no password is tried
    at all: refusing only the wrong guesses would still tell a guesser
    which one was right, and those tries neither count nor lengthen it.
    The pause ends on its own: once it is over the count starts again,
    four free failures and a fifth that starts a pause twice the one
    before, up to `max_pause`. An hour without a failure
    forgets the address, the length of its pauses with it.

    Counting again after a pause is what lets the right password in at
    an address where something keeps failing: a dashboard widget with
    an old password, every 30 s, kept the owner out for as long as it
    ran when each failure after a pause started the next one — the
    widget took the single try that opened and paused everybody again.
    Measured on 1dacd8a: 0 of 110 sign-ins of the owner got in.

    That helps a slow poller only. A fast one uses up the free
    tries within seconds after each pause, and the next pause can last
    15 minutes. Measured on this guard with a stepped clock, 4 h, the
    owner trying once a minute: 229 of 230 in with a widget every 60 s,
    227 every 30 s, 104 every 10 s, 56 every 5 s, 2 every second. Past
    that it is the widget's password that has to be fixed.

    Keyed by whatever the caller passes, which is the client's address.
    Behind a reverse proxy every visitor shares the proxy's address, so
    a stranger's failures pause everybody's sign-in there — the signed-in
    sessions keep working, and the pause ends on its own. That is the
    price of a pause that needs no configuration; the alternative of
    trusting X-Forwarded-For would let anyone pick their own address.

    In memory, like the sessions: a restart forgets it. Bounded, so a
    flood of addresses cannot grow it without limit; the entries whose
    pause is over go first, then the oldest.
    """

    def __init__(self, free=5, first_pause=60, max_pause=15 * 60,
                 forget=3600, limit=4096):
        self.free = int(free)
        self.first_pause = int(first_pause)
        self.max_pause = int(max_pause)
        self.forget = int(forget)
        self.limit = int(limit)
        #: {key: [failures since the last pause, last failure,
        #:        paused until, pauses so far]}
        self._seen = {}
        #: {key: tries reserved by `begin` and not yet decided}
        self._busy = {}
        self._lock = threading.Lock()
        self._turn = threading.Condition(self._lock)

    def _now(self):
        return time.monotonic()

    def _entry_locked(self, key, now):
        """`key`'s record as it stands at `now`, or None. Caller holds
        the lock. An hour without a failure forgets it; a pause that is
        over leaves only the number of pauses behind, so the count
        starts again."""
        entry = self._seen.get(key)
        if entry is None:
            return None
        if now - entry[1] > self.forget:
            self._seen.pop(key, None)
            return None
        if entry[2] and entry[2] <= now:
            entry[0] = 0
            entry[2] = 0.0
        return entry

    def wait(self, key):
        """Whole seconds `key` still has to wait; 0 when it may try."""
        now = self._now()
        with self._lock:
            entry = self._entry_locked(key, now)
            if entry is None:
                return 0
            left = entry[2] - now
        return max(0, math.ceil(left))

    def begin(self, key, patience=10.0):
        """Reserve one try for `key` before its password is checked.

        Returns the whole seconds `key` still has to wait, or 0 with a
        try reserved. A reserved try ends in exactly one of `failed`,
        `succeeded` or `release`.

        `wait()` before the check and `failed()` after it are not enough
        on a threaded server, where requests run side by side: a try in
        flight has to count against the free ones already. With four
        failures behind it only one try at a time is open, since its
        failure starts the pause.

        A request beyond that is not refused; it waits until the tries
        ahead of it are decided — a browser fires several requests at
        once with the same right password, and those must get in. If
        that takes longer than `patience` seconds (real ones, not the
        guard's clock), it is answered like a one-second pause.
        """
        deadline = time.monotonic() + patience
        with self._turn:
            while True:
                now = self._now()
                entry = self._entry_locked(key, now)
                if entry is not None and entry[2] > now:
                    return max(1, math.ceil(entry[2] - now))
                failures = entry[0] if entry is not None else 0
                busy = self._busy.get(key, 0)
                if busy < max(1, self.free - failures):
                    self._busy[key] = busy + 1
                    return 0
                left = deadline - time.monotonic()
                if left <= 0:
                    return 1
                self._turn.wait(left)

    def _settle_locked(self, key):
        """One reserved try of `key` is decided. Caller holds the lock."""
        busy = self._busy.get(key, 0)
        if busy > 1:
            self._busy[key] = busy - 1
        elif busy:
            self._busy.pop(key, None)
        self._turn.notify_all()

    def release(self, key):
        """A reserved try that neither failed nor should forget the
        failures before it: a right Basic Auth request, or a check that
        raised."""
        with self._lock:
            self._settle_locked(key)

    def failed(self, key):
        """Count one failure for `key`. Returns the pause it started, in
        seconds, or 0 while the free tries last.

        A try reserved before a pause started and decided while it runs
        is not counted: tries during a pause neither count nor lengthen
        it."""
        now = self._now()
        with self._lock:
            self._settle_locked(key)
            entry = self._entry_locked(key, now)
            if entry is not None and entry[2] > now:
                return 0
            if entry is None:
                entry = [0, now, 0.0, 0]
            entry[0] += 1
            entry[1] = now
            pause = 0
            if entry[0] >= self.free:
                over = min(entry[3], 20)
                pause = min(self.max_pause, self.first_pause * (2 ** over))
                entry[2] = now + pause
                entry[3] += 1
            self._seen[key] = entry
            if len(self._seen) > self.limit:
                self._trim_locked(now)
            return pause

    def succeeded(self, key):
        """A sign-in that worked: forget this key's failures."""
        with self._lock:
            self._seen.pop(key, None)
            self._settle_locked(key)

    def _trim_locked(self, now):
        """Back under the limit. Caller holds the lock."""
        for key, (_n, last, until, _pauses) in list(self._seen.items()):
            if until <= now or now - last > self.forget:
                self._seen.pop(key, None)
        if len(self._seen) > self.limit:
            for key in sorted(self._seen, key=lambda k: self._seen[k][1])[
                    :len(self._seen) - self.limit]:
                self._seen.pop(key, None)

    def __len__(self):
        with self._lock:
            return len(self._seen)
