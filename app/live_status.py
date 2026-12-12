"""One Telegram message that runs along with a batch of updates (UX1).

"Update all", the queue drain and the scheduled batch used to talk in
separate messages: a start, a line per container as it began and as it
ended, a closing one. Nine containers on two hosts buzzed my phone
about fifteen times in the live test on 22.11.2026. Now a batch opens
one message (it notifies), edits that message as it goes (an edit
makes no sound), and closes with a short message of its own (it
notifies). While the status message is live, a failure is said at once
in a message of its own, so a broken update is not left waiting for the
end of the batch, unless it is the batch's last step. Then the line
rides on the closing message instead (`carried`), which follows when the
batch ends: at once for one host, and for the last host of a scheduled
pass. A host of a pass that another host follows says it at once
(`release`), because the closing message comes only after that next
host has been checked, and a check over SSH can take minutes. A status
that never got a message id, or was given
up because Telegram limits or is gone, says no failure on its own: the
closing message then is the whole result, as before UX1, and lists it.

A check across several hosts is the same kind of message (UX9,
`CheckStatus`): the opening lists the hosts, each one's line is edited
in as it finishes, the last edit is the summary.

The other channels are not touched by any of this: their plugins get a
card per container and the closing line, as before.

This module holds no sender and no words. The caller opens the message
the way it always sent one (`send_message`, the seam's `announce` or
`update_line`) and hands the result here; `LiveStatus` only edits it.
`BatchStatus` is guarded: a status that cannot be shown must never take
the update it reports on down with it.
"""

#: What a status message may hold. Telegram's limit is 4096; kept under
#: it like `telegram_bot.TELEGRAM_LIMIT` (3900), so a BOT_LABEL prefix
#: still fits: in an edit, and in a send, which does not count the
#: label against its limit. A label too long even for that is cut off
#: with the end of the status (`edit_message_text`, `single`) when the
#: status is edited or sent again, so neither is split: its id would be
#: the tail's. The opening is still an ordinary send, which does split:
#: in the review of 29.11.2026 a 190-character label and a 3900-character
#: opening went out as 4035 + 57 characters, and the status took the
#: tail's id. Still open.
LIMIT = 3900

#: The glyph of the container that is being updated right now, and of
#: those still waiting for their turn.
RUNNING = "⏳"
WAITING = "·"

#: The line a result names a host by, above that host's lines, when one
#: message covers several hosts (UX6).
HOST_LINE = "🖥 `{host}`"


def where(host):
    """The heading's ` · `host`` for a message about one host (UX2's
    form), or "" for none."""
    return f" · `{host}`" if host else ""


def strip_host(line, host):
    """`line` without the ` @host` that `_display_name` puts after a
    container's name: under a heading that names the host it is said
    twice. Only that marker — a ` @host` followed by the end, a space or
    punctuation — and only for `host`; local lines carry none."""
    if not host:
        return str(line)
    import re
    return re.sub(r" @" + re.escape(host) + r"(?=$|[\s:,.;)])", "",
                  str(line))


def shape(lines):
    """What a status shows for `lines`, and what it reports failures
    from: `(shown, raw)`.

    `lines` is a list of result lines, or a list of `(host, lines)`
    sections (UX6). One section: its lines without its `@host` (the
    heading names it). Several: each section that has lines, under a
    line naming its host, the lines without the marker. `raw` is every
    line as it came, marker and all: a failure said in a message of its
    own has no heading to name the host. As it came means the line
    itself, its `Result` with it (`failures` reads it): a host that did
    not answer is one failure line that starts with UX5's ⚠️, not ❌
    (F1)."""
    lines = list(lines or ())
    if not lines or not all(isinstance(x, tuple) and len(x) == 2
                            for x in lines):
        return [str(x) for x in lines], list(lines)
    raw = [x for _h, ls in lines for x in ls]
    if len(lines) == 1:
        host, ls = lines[0]
        return [strip_host(x, host) for x in ls], raw
    shown = []
    for host, ls in lines:
        if not ls:
            continue
        shown.append(HOST_LINE.format(host=host))
        shown.extend(strip_host(x, host) for x in ls)
    return shown, raw


def message_id_of(result):
    """The message id in a `sendMessage` answer, or None.

    `send_message` hands back the API answer of the last chunk it sent;
    a stand-in hands back True, a refused or held send False or None.
    Anything without an id is a message that cannot be edited."""
    if not isinstance(result, dict) or not result.get("ok"):
        return None
    inner = result.get("result")
    if not isinstance(inner, dict):
        return None
    mid = inner.get("message_id")
    return mid if isinstance(mid, int) and not isinstance(mid, bool) else None


def render(head, lines, running=None, waiting=(), limit=LIMIT):
    """The status text: `head`, the finished lines, the one running and
    the ones waiting, kept under `limit`.

    Too long, the waiting list is cut to its first three plus a count,
    then the oldest finished lines go, replaced by `… N`, newest kept:
    what is happening now matters more than what finished a while ago.
    """
    return render_cut(head, lines, running, waiting, limit)[0]


def render_cut(head, lines, running=None, waiting=(), limit=LIMIT):
    """`render`, and how many of the oldest finished lines it left out.

    A host's heading (`HOST_LINE`) that was cut off with the oldest lines
    is put back above the lines of that host that are left: they carry
    no `@host` under a heading (`shape`), and without it nothing said
    whose they were (measured on f413747: 75 lines on `nas`, the status
    read "… 9" and then `app08`, `app09`…). Not counted in the number."""
    lines = [str(x) for x in lines]
    tail = []
    if running:
        tail.append(f"{RUNNING} {running}")
    waiting = [f"{WAITING} {w}" for w in waiting]
    _heading = HOST_LINE.split("{", 1)[0]

    def build(done, dropped, wait, carry=None):
        body = (([f"… {dropped}"] if dropped else [])
                + ([carry] if carry else []) + done + tail + wait)
        return head + ("\n\n" + "\n".join(body) if body else "")

    text = build(lines, 0, waiting)
    if len(text) <= limit:
        return text, 0
    if len(waiting) > 3:
        waiting = waiting[:3] + [f"{WAITING} … +{len(waiting) - 3}"]
        text = build(lines, 0, waiting)
    dropped = 0
    heading = None
    while len(text) > limit and lines:
        if lines[0].startswith(_heading):
            heading = lines[0]
        lines = lines[1:]
        dropped += 1
        carry = (heading if heading and lines
                 and not lines[0].startswith(_heading) else None)
        text = build(lines, dropped, waiting, carry)
    return text[:limit], dropped


def failures(lines, seen):
    """The lines from index `seen` on that report a failure: a batch's
    line by its `Result` (`update_result`), any other by its `❌`."""
    def failed(x):
        r = getattr(x, "result", None)
        if r is not None:
            return r.counted == "failed"
        return str(x).startswith("❌")
    return [x for x in list(lines)[seen:] if failed(x)]


class LiveStatus:
    """The message a batch opened, kept up to date by editing it.

    `sender` is the Telegram bot (anything with `edit_message_text` and
    `send_message`), or None when nobody is there to edit for. `opened`
    is what sending the first text answered, `text` that text.

    `show(text)` edits the message to `text`, without a sound. When the
    edit does not land — the message was deleted, is too old to edit,
    Telegram answers 429 — the same text goes out as a new message, also
    silent, and the next `show` edits that one. That send is one message,
    never split (`single`), and one attempt, never held for redelivery
    (`once`): a status is a snapshot,
    and one sent later would be stale and arrive with a sound. When it
    does not go out either, the status is given up: no further edit or
    send for it, so a Telegram that limits or is gone costs the batch two
    attempts, not two per step. A message that never got an id (a held
    send, a stand-in) is not edited at all. In both cases `show` answers
    False, and `BatchStatus.settle` with it, so the caller sends the
    whole result as it used to.
    """

    def __init__(self, sender, opened, text="", *, auto=False):
        self.sender = sender
        self.message_id = message_id_of(opened)
        self.shown = text
        self.auto = auto
        #: Lines already looked at for failures (`new_failures`).
        self.seen = 0

    @property
    def live(self):
        """True while there is a message to edit."""
        return self.sender is not None and self.message_id is not None

    def show(self, text):
        """Put `text` in the status message. True when it is there.
        A sender that raises raises here; `BatchStatus` is the guard."""
        if not self.live:
            return False
        if text == self.shown:
            return True
        edit = getattr(self.sender, "edit_message_text", None)
        if edit is not None and edit(self.message_id, text):
            self.shown = text
            return True
        # Not edited: a new message, silent, and the status lives there
        # from now on. Not there either: given up (see the class).
        mid = message_id_of(self.sender.send_message(
            text, auto=self.auto, silent=True, once=True,
            single=True))
        if mid is None:
            self.message_id = None
            return False
        self.message_id, self.shown = mid, text
        return True

    def new_failures(self, lines):
        """The failure lines among `lines` this status has not reported
        yet, and remember that it has now."""
        lines = list(lines)
        out = failures(lines, self.seen)
        self.seen = len(lines)
        return out


class BatchStatus:
    """A batch's status message with its words: what "Update all", the
    queue drain and the scheduled batch share.

    `say(text)` sends a message that notifies and returns what the send
    answered: the opening and the closing. A failure goes to the
    status's own sender instead (`alert`). `t` is the translator,
    `progress_key` the i18n key of the running headline (`done`,
    `total`). The opening is the first `step`, unless the caller opened
    the message itself and handed it to `opened` (the scheduled batch
    opens with its announcement, which the other channels get too).
    `open_say(text)` sends the opening when it is not `say`: Telegram's
    goes out once and is never held, like every later edit of it. Held,
    a blip on the opening came back after the batch's result as a stale
    "0/3" with a sound (measured on f413747).
    """

    def __init__(self, sender, *, t, say, progress_key="update_progress",
                 auto=False, log=print, host=None, open_say=None):
        self.sender = sender
        self.t = t
        self.say = say
        self.open_say = open_say or say
        self.progress_key = progress_key
        self.auto = auto
        self.log = log
        self.live = None
        #: The one host this status is about, named in its running
        #: headline (UX6); None for several or for a single-host install.
        self.host = host
        #: Failure lines of a last step, not said on their own: the next
        #: step says them if one comes, the closing message carries them
        #: (`carried`) if none does.
        self.unsaid = []

    def opened(self, text, result):
        """The caller sent the opening `text` itself; `result` is what
        that send answered."""
        self.live = LiveStatus(self.sender, result, text, auto=self.auto)

    def step(self, lines, running, waiting, done, total):
        """Show the batch as it stands: `lines` finished (every result
        line so far, in order, or `(host, lines)` sections: `shape`),
        `running` the name of the container being updated or None,
        `waiting` the names after it. A failure line not seen before is
        said at once, in a message that notifies, while the status is
        live (`alert`), with its `@host`: that message has no heading."""
        try:
            shown, raw = shape(lines)
            text = render(self.t(self.progress_key, done=done, total=total)
                          + where(self.host), shown, running, waiting)
            if self.live is None:
                self.opened(text, self.open_say(text))
            else:
                self.live.show(text)
            # A failure on the batch's last step (nothing running, nobody
            # waiting) is not said in a message of its own: the closing
            # message that notifies follows at once and carries it, so
            # the push preview names the container. If another step
            # comes after all (the queue drain goes on in this message,
            # the next host), the line is said before that step runs; a host of a
            # scheduled pass that others follow says it at `release`.
            fresh = self.unsaid + self.live.new_failures(raw)
            self.unsaid = []
            if running is None and not waiting:
                self.unsaid = fresh
            else:
                for line in fresh:
                    self.alert(line)
        except Exception as e:                              # noqa: BLE001
            self.log(f"Update status could not be shown: {e}")

    def carried(self):
        """The failure lines a last step did not say on their own, as
        text to put after the closing message ("\n" and the lines), or
        "". Taken once. Only for a closing message that the status
        message just settled to: when it could not, the closing message
        is the whole result and lists them (`close`)."""
        lines, self.unsaid = self.unsaid, []
        # Under a heading that names the host (one host's status), the
        # line does not name it a second time, as in the status itself.
        lines = [strip_host(x, self.host) for x in lines]
        return "\n" + "\n".join(lines) if lines else ""

    def release(self, head=None):
        """Say the held failure lines now: the closing message is not
        about to follow (another host of the pass is still to be
        checked). With `head`, the host's own closing line, they go out
        under it in one message that notifies, as they would have under
        the pass's closing line; without, each in a message of its own.
        Nothing when no line is held, and nothing when the status is not
        live (the pass's closing result then lists them). True when the
        lines went out under `head`, so the caller knows that closing
        line is said."""
        try:
            lines, self.unsaid = self.unsaid, []
            if head and lines:
                if self.live is not None and self.live.live:
                    self.live.sender.send_message(
                        head + "\n" + "\n".join(lines),
                        auto=self.auto, once=True)
                    return True
                return False
            for line in lines:
                self.alert(line)
        except Exception as e:                              # noqa: BLE001
            self.log(f"Update status could not say the held lines: {e}")
        return False

    def alert(self, line):
        """A failure, said at once in a message that notifies, while the
        status is live. One attempt and never held (`once`), like the
        status's own send: it goes out on the update's thread, and under
        a 429 or an outage a normal send slept 10 s and more for every
        failed container and delivered the line later on top of the
        result (measured on 8eaa3c1). A status that is not live — never
        got an id, or was given up — says no failure on its own: `close`
        sends the whole result then, and that lists it."""
        if self.live is not None and self.live.live:
            self.live.sender.send_message(line, auto=self.auto, once=True)

    def settle(self, head, lines):
        """The last edit, with the whole result: `head`, a blank line,
        `lines` (as `step` takes them). True when the status message holds that now. False when
        it cannot (none was opened, it could not be edited or sent
        again, the result is too long): the caller sends the result
        itself. Too long, the status message still gets the end of it
        (`render`), so it does not stay at "running"."""
        try:
            lines = shape(lines)[0]
            text = head + "\n\n" + "\n".join(lines)
            if self.live is None:
                return False
            if len(text) <= LIMIT:
                return self.live.show(text)
            self.live.show(render(head, lines))
            return False
        except Exception as e:                              # noqa: BLE001
            self.log(f"Update status could not be closed: {e}")
            return False

    def close(self, head, lines, summary):
        """End the batch: the status message gets the whole result, and
        `summary` goes out as the short closing message that notifies.
        When the status message cannot hold the result, the result itself
        is the closing message, as the batch said it before UX1."""
        if self.settle(head, lines):
            self.say(summary + self.carried())
        else:
            self.unsaid = []
            self.say(head + "\n\n" + "\n".join(shape(lines)[0]))


class CheckStatus:
    """A check across several hosts as one message that runs along (UX9).

    `/check` on five hosts said "🔍 Checking for updates..." and then a
    message per host: up to date, unreachable, failed — each one a
    notification, and only the hosts with updates need a message of
    their own (it carries the buttons). Now the opening lists every
    host and is edited as each one finishes, with the counter and the
    host being checked; the last edit is the summary, a line per host
    under "Check complete".

    `sender` is the Telegram bot, `hosts` the names in the order the
    walk asks them, `t` the translator. `host(line)` is a finished
    host's line, in that order; it answers True when the status shows
    it, False when the caller has to say it itself: the opening got no
    message id, the status was given up (`LiveStatus.show`), or showing
    it raised. That is how a check talked before UX9, so nothing a host
    says is lost when the status cannot be edited. Nor when the summary
    is too long for one message: it keeps the newest lines (`render`),
    and the ones it left out go in a message of their own, since the
    summary is the only place a host that failed is named.
    """

    def __init__(self, sender, *, t, hosts, log=print):
        self.sender = sender
        self.t = t
        self.hosts = [str(h) for h in hosts]
        self.lines = []
        self.log = log
        self.live = None

    def text(self):
        """The status as it stands: the counter, the finished hosts'
        lines, the next one running and the rest waiting; with every
        host done, the summary."""
        done, total = len(self.lines), len(self.hosts)
        if done >= total:
            return render(self.t("check_done"), self.lines)
        rest = [f"`{h}`" for h in self.hosts[done:]]
        return render(self.t("check_progress", done=done, total=total),
                      self.lines, rest[0], rest[1:])

    def begin(self):
        """Send the opening. It notifies: it is the answer to /check.
        One attempt, never held (`once`): held, it came back later as a
        stale "0/N" after the hosts' own lines. Not sent, each host says
        its line itself (`host`)."""
        try:
            text = self.text()
            self.live = LiveStatus(
                self.sender, self.sender.send_message(text, once=True),
                text)
        except Exception as e:                              # noqa: BLE001
            self.log(f"Check status could not be shown: {e}")

    def host(self, line):
        """The next host is done and `line` says how. True when the
        status shows it now (see the class)."""
        self.lines.append(str(line))
        try:
            if self.live is None or not self.live.show(self.text()):
                return False
            if len(self.lines) >= len(self.hosts):
                _text, cut = render_cut(self.t("check_done"), self.lines)
                if cut:
                    self.sender.send_message("\n".join(self.lines[:cut]))
            return True
        except Exception as e:                              # noqa: BLE001
            self.log(f"Check status could not be shown: {e}")
            return False
