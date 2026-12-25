"""What an update batch did to each container — as data, not as a chat line.

The batch (`UpdateEngine._process_update_batch`) used to hand out finished
Telegram Markdown: `✅ [web](…) @nas: OK (…)`. Discord printed it as it
was, the closing count read the outcome back off the first glyph, and the
drain, the tap and Telegram's single-update report each built the same
`✅ name: msg` on their own. Now the batch makes a `Result` for every line
it has to say, and the words come from a renderer per channel
(`result_render`). A line still reaches the old callers as a string: a
`Line` is the channel's text with its `Result` attached, so everything that
joins, compares or sends lines keeps working, and what needs the outcome
reads `line.result` instead of the glyph.

No Markdown, no HTML and no translations in here.
"""
from dataclasses import dataclass

UPDATED = "updated"
FAILED = "failed"
#: A major bump on the scheduled path, waiting for someone to confirm it.
HELD = "held"
#: The rest of a group after one of its members failed.
SKIPPED = "skipped"
#: Pinned or excluded (by the list, a label or the setting) right before
#: its update: nothing ran, and it is no outcome the closing line counts.
KEPT = "kept"
#: Something the batch did beside a container's update: a cleanup, a group
#: head's dependents. Not a container's outcome.
NOTE = "note"

#: The outcomes the closing line counts, in the order it names them.
COUNTED = (UPDATED, FAILED, HELD, SKIPPED)

#: First glyph → outcome, for a line that carries no `Result`: a note
#: (whose text its producer wrote) or a line built outside the batch. The
#: renderers start each counted outcome with exactly this glyph.
GLYPHS = {"✅": UPDATED, "❌": FAILED, "⏸": HELD, "⏭": SKIPPED}


@dataclass(frozen=True)
class Change:
    """What one update measured: the build dates of the image before and
    after (`"?"` when unknown), the new image's size as the checker words
    it (`"10 MB"`), and the version labels when the images carry them."""
    before: str
    after: str
    size: str
    old_version: str = ""
    new_version: str = ""


class Detail(str):
    """`update_container`'s message, with the `Change` it measured.

    A string, because that is what the message has always been — the
    history, the notifier cards and every caller treat it as one; the
    change rides along for whoever wants the numbers rather than the
    sentence. Anything built from it (`+`, an f-string) is a plain string
    again, without the change."""
    change = None

    def __new__(cls, text, change=None):
        obj = super().__new__(cls, text)
        obj.change = change
        return obj


class Reported(str):
    """`update_container`'s refusal of a container that is only reported:
    the one that carries Docksentry's connection to its host. The words
    say why and how to update it there. A string like every message;
    `reported` tells a batch that nothing went wrong, so it is not a
    failure in "Update all" on any channel."""
    reported = True


@dataclass(frozen=True)
class Result:
    """One thing a batch has to say.

    * `kind` — one of the constants above;
    * `name`, `host`, `link` — the container, its host as the pending
      entry names it (None for an entry from before #7) and its release
      link (`source_url`), for a renderer to name it the way the channel
      names containers;
    * `detail` — for an update that ran, what `update_container` said
      (before → after, the size, or what went wrong); for one that raised,
      the clipped error;
    * `change` — the numbers behind `detail`, when the checker measured
      them (a `Detail`'s change);
    * `why` and `params` — what the engine decided, for a renderer to
      word: `"raised"`; `"host_gone"` (host); `"host_dead"` (names: a
      host that did not answer, one `FAILED` for all of its entries,
      none of them tried — `detail` is the clipped error, `name` empty);
      `"group_aborted"` (group);
      `"major"` (old, new); for `KEPT` the answer `held_back` gave, or
      `"reported"` (the container carries Docksentry's connection to its
      host: `detail` is the line that says how to update it there); for a
      `NOTE` `"cleanup_enospc"` (host, message), `"cleanup_between_updates"`
      (pct, threshold, message), `"cleanup_attempt_failed"` (error),
      `"dependents"` or `"rollback"` (with `text`);
    * `text` — a note whose words its producer already chose (a group
      head's dependents line, `_restart_group_dependents`).
    """
    kind: str
    name: str = ""
    host: object = None
    link: str = ""
    detail: str = ""
    change: object = None
    why: str = ""
    params: tuple = ()
    text: str = ""

    def param(self, key):
        return dict(self.params).get(key)

    @property
    def weight(self):
        """How many containers this line is about in the closing count:
        every entry a host that did not answer stands for, one for any
        other line."""
        if self.why == "host_dead":
            return len(self.param("names") or ()) or 1
        return 1

    @property
    def counted(self):
        """The outcome the closing line counts this as, or None."""
        if self.kind in COUNTED:
            return self.kind
        if self.kind == NOTE:
            # A note counts as what its own words start with: a group
            # head's "❌ `h3` dependents: 1 FAILED" is one failure in
            # the closing count, and so is the rollback note's, when
            # the dependents could not be restarted after the head was
            # rolled back (the head's own failure counts as well).
            return GLYPHS.get((self.text or "").strip()[:1]) \
                if self.why in ("dependents", "rollback") else None
        return None


class Line(str):
    """A rendered line with the `Result` it was made from."""
    result = None

    def __new__(cls, text, result=None):
        obj = super().__new__(cls, text)
        obj.result = result
        return obj


def of_update(entry, success, msg, *, why=""):
    """The `Result` for a pending entry `update_container` answered with
    `(success, msg)` — or, with `why="raised"`, for one that raised and
    `msg` is the clipped error."""
    if not success and getattr(msg, "reported", False):
        # Refused by design, not failed: the line says how to do it by
        # hand and the closing line does not count it.
        return Result(kind=KEPT, name=entry["name"], host=entry.get("host"),
                      link=entry.get("source_url") or "",
                      detail=str(msg), why="reported")
    return Result(kind=UPDATED if success else FAILED,
                  name=entry["name"], host=entry.get("host"),
                  link=entry.get("source_url") or "",
                  detail=str(msg), change=getattr(msg, "change", None),
                  why=why)


def about(entry, kind, why, **params):
    """A `Result` about a pending entry that did not run, or did not run
    to an outcome of its own."""
    return Result(kind=kind, name=entry["name"], host=entry.get("host"),
                  link=entry.get("source_url") or "", why=why,
                  params=tuple(params.items()))


def note(why, text="", name="", **params):
    return Result(kind=NOTE, name=name, why=why, text=text,
                  params=tuple(params.items()))


def outcome(line):
    """What `line` counts as in the closing line, or None. A `Line` says
    it with its `Result`; any other line by its first glyph."""
    r = getattr(line, "result", None)
    if r is not None:
        return r.counted
    return GLYPHS.get(str(line).strip()[:1])


def count(lines):
    """`{outcome: n}` over `lines`, zeroes left out."""
    counts = {}
    for line in lines or ():
        key = outcome(line)
        if key:
            r = getattr(line, "result", None)
            counts[key] = counts.get(key, 0) + (
                r.weight if r is not None else 1)
    return counts
