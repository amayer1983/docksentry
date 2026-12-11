"""The words for an update's `Result`, one renderer per channel.

`update_result` says what happened; this says it. Telegram's lines are the
ones the batch has always written, and they are also what the Web UI sends
(its update results go to Telegram, it shows none of its own) and what the
scheduled pass and the queue's drain post. Discord's are its own function,
so that the day it wants an embed instead of a line, the change is here
and nowhere else — today it shows the same Markdown, which Discord reads
the same way (backticked names, `[name](link)`).
"""
from container_store import LOCAL_HOST

import update_result as R


def name_md(name, host=None, link=""):
    """A container the way the chat lines name it: `[name](link)` with a
    release link, ``name`` without, and ` @host` after it for a host other
    than the local one — a single-host install reads exactly as it did
    before several hosts existed (#7)."""
    shown = f"[{name}]({link})" if link else f"`{name}`"
    if host and host != LOCAL_HOST:
        return f"{shown} @{host}"
    return shown


def entry_view(r):
    """The pending-entry fields a name is made from, for a `display`
    that takes an entry (`UpdateEngine._display_name`)."""
    return {"name": r.name, "host": r.host, "source_url": r.link or None}


def _named(r, display):
    if display is not None:
        return display(entry_view(r))
    return name_md(r.name, r.host, r.link)


def telegram(r, t, display=None):
    """`r` as a Telegram line. `t` words the translated ones; `display`
    names the container from its entry (the engine's `_display_name`,
    which the tests stand in for), `name_md` without one."""
    if r.kind == R.NOTE:
        if r.why in ("cleanup_enospc", "cleanup_between_updates",
                     "cleanup_attempt_failed"):
            return t(r.why, **dict(r.params))
        if r.why == "rollback":
            return "🔁 " + t("res_head_rollback", names=r.text)
        return r.text
    if r.why == "host_dead":
        # One line for a host that did not answer (F1): UX5's sentence
        # and the containers that were not tried. The CLI's words went to
        # the log when the batch found it.
        import types
        import hosts as _hosts
        host = types.SimpleNamespace(
            name=r.host or LOCAL_HOST,
            is_local=r.host in (None, "", LOCAL_HOST))
        return t("update_host_dead",
                 line=_hosts.dead_words(host, r.detail, t, log=False),
                 names=", ".join(f"`{n}`" for n in r.param("names") or ()))
    name = _named(r, display)
    if r.kind == R.KEPT:
        if r.why == "reported":
            # Named like a failure line was: with several hosts the same
            # proxy name can stand on each of them.
            return f"{name}: {r.detail}"
        return t(f"update_held_{r.why}", name=name)
    # The glyph stays out of the sentence: it is what the closing line
    # counts by (`update_result.outcome`), in every language.
    if r.kind == R.SKIPPED:
        return "⏭ " + t("res_skipped", name=name, group=r.param("group"))
    if r.kind == R.HELD:
        return "⏸ " + t("res_major_held", name=name, old=r.param("old"),
                        new=r.param("new"))
    if r.why == "host_gone":
        return "❌ " + t("res_host_gone", name=name, host=r.param("host"))
    return f"{'✅' if r.kind == R.UPDATED else '❌'} {name}: {r.detail}"


def discord(r, t):
    """`r` as a Discord line. The wording is Telegram's; the markup is
    whatever `t` makes of a translated sentence. Discord hands in
    `DiscordBot.t_sentence`, which converts the template's own bold and
    leaves the filled-in values alone — so with today's strings (no `*`
    outside code in any of the 16 languages for these keys) the line is
    the same text Telegram gets."""
    return telegram(r, t)
