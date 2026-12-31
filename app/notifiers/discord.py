#!/usr/bin/env python3
"""Discord webhook channel — rich embeds, unchanged wire format.

Byte-for-byte the same embeds the facade produced before the plugin split
(same titles, colors, fields, footer, version badge, clickable source links).
"""

import notify_retry

from .base import BaseNotifier, post_json_with_retry

#: How much of a message goes into one post. Discord refuses `content`
#: over 2000 characters; 1900 as for the slash replies and the bot
#: channel, with room for the label in front.
CONTENT_MAX = 1900


def split_content(text, limit=CONTENT_MAX):
    """`text` in pieces of at most `limit` characters, cut where a line
    ends, and inside a line only where one line alone is longer.

    The startup notice joins one line per kept note: two hosts down
    with five notes each come to 2413 characters in German. The webhook
    posted that whole and Discord refused it, and the bot channel cut it
    at 1900 without a word, while Telegram split it (pre-tag audit of
    3.0, P18)."""
    pieces, lines, size = [], [], 0
    for line in text.split("\n"):
        while len(line) > limit:
            if lines:
                pieces.append("\n".join(lines))
                lines, size = [], 0
            pieces.append(line[:limit])
            line = line[limit:]
        add = len(line) + (1 if lines else 0)
        if lines and size + add > limit:
            pieces.append("\n".join(lines))
            lines, size, add = [], 0, len(line)
        lines.append(line)
        size += add
    if lines:
        pieces.append("\n".join(lines))
    # Never an empty piece: a line of exactly `limit` before an empty one
    # left one at the end, and Discord refuses a message with no content
    # (delta audit of 3.0). Nothing to say is no post at all.
    return [p for p in pieces if p.strip()]


class DiscordNotifier(BaseNotifier):
    name = "discord"
    order = 10

    OWNS = ("discord_webhook",)
    REQUIRES = (("discord_webhook", "web_discord_webhook"),)

    def configured(self):
        return bool(self.config.discord_webhook)

    # ── transport ────────────────────────────────────────────────────
    def post(self, payload, on_network_failure=None):
        """POST JSON to Discord webhook."""
        return post_json_with_retry(
            self.config.discord_webhook, payload,
            {"User-Agent": "Docksentry/1.0"}, "Discord webhook",
            on_network_failure=on_network_failure)

    def _post_text(self, text):
        """Render `text` the way this channel does, and post it.

        False ONLY when the network was the reason it did not arrive (`STOP`
        for a no, `_outcome`), so it
        can be handed to the retry queue as-is — the queue calls this again
        with the delay notice prepended, and never goes through
        `send_message`, which is what stops a resend from re-queueing
        itself.
        """
        # Strip Markdown bold (*text*) for Discord
        clean = text.replace("*", "**")
        label = self._bot_label()
        if label:
            clean = f"**{label}** · {clean}"
        # In pieces Discord takes (`split_content`). A piece that does not
        # arrive stops the rest; the retry queue then sends the whole
        # text again, so a reader may see the first pieces twice rather
        # than not see the last ones.
        reached = [True]
        answered = True
        for piece in split_content(clean):
            got = self.post({"content": piece},
                            on_network_failure=lambda: reached.__setitem__(
                                0, False))
            if not reached[0]:
                break
            answered = answered and bool(got)
        return self._outcome(reached[0], answered)

    def _post_held(self, payloads, what):
        """Post `payloads` in order; what the network kept back is held.

        For the embeds, which used to be posted without a word to the
        retry queue: "updates available", a result and the weekly report
        were gone when the network was down at that moment, while a text
        on the same channel was held.

        The closure keeps what has not arrived yet, so a resend starts
        there: of two parts, the one that did arrive is not posted a
        second time. A refusal is an answer and is not held; the parts
        behind it are still posted, as before.

        The delay line goes into `content`, which Discord shows as plain
        text above the embed. The embed stays what a fresh one is.
        """
        rest = list(payloads)
        refused = []

        def send(delay_line=""):
            for payload in list(rest):
                if delay_line:
                    payload = {**payload, "content": delay_line}
                reached = [True]
                got = self.post(
                    payload,
                    on_network_failure=lambda: reached.__setitem__(
                        0, False))
                if not reached[0]:
                    return False
                if not got:
                    refused.append(payload)
                rest.pop(0)
                # Once per resend: the parts behind it follow at once.
                delay_line = ""
            return self._outcome(True, not refused)

        first = send()
        # What was refused just now is answered and not held: a resend
        # judges only the parts it sends itself.
        refused.clear()
        if first is False:
            print(f"{self.name} send failed — holding the message "
                  f"({what}) for redelivery")
            notify_retry.remember(self.name, what, send,
                                  still_wanted=lambda: self.enabled,
                                  payload=True)

    def _footer_text(self):
        """Discord-embed footer text. Includes BOT_LABEL when set so
        multiple Docksentry instances posting into the same Discord
        channel can be told apart (e.g. 'Docksentry · pve1')."""
        label = self._bot_label()
        return f"Docksentry · {label}" if label else "Docksentry"

    # ── payloads ─────────────────────────────────────────────────────
    def send_updates_available(self, updates):
        """Send update notification as Discord embed."""
        fields = []
        for u in updates:
            compose_tag = " 🐳" if u.get("compose_project") else ""
            # Discord embed fields don't render links in `name`, but
            # `value` is full markdown — append a clickable
            # "[Source ↗](url)" line when we have a source URL (#20).
            link_line = ""
            if u.get("source_url"):
                link_line = f"\n[Source ↗]({u['source_url']})"
            ver = self.version_str(u)
            ver_line = f"\n🔖 {ver}" if ver else ""
            # Only reported: it carries Docksentry's connection to its host.
            guard_line = (f"\n{u['endpoint_guard']}"
                          if u.get("endpoint_guard") else "")
            # The host belongs in the name: `plex` on the NAS and `plex`
            # at home are two containers, and this embed used to leave
            # the difference out while other channels showed it (#63).
            _host = u.get("host") if isinstance(u, dict) else None
            _where = f" @{_host}" if _host and _host != "local" else ""
            fields.append({
                "name": f"📦 {u['name']}{_where}{compose_tag}",
                "value": f"`{u['image']}`{ver_line}\n📦 {u.get('size', '?')} · 🗓️ {u.get('created', '?')}{link_line}{guard_line}",
                "inline": True,
            })

        label = self._bot_label()
        title_prefix = f"{label} · " if label else ""
        # Discord rejects an embed with more than 25 fields — with a 400,
        # so the whole notification was lost rather than truncated. Anyone
        # coming back from a holiday to 30 pending updates got silence
        # (dc#255, dc#185). Split into messages of 25; the title carries
        # the part number so nobody has to wonder whether they saw it all.
        chunks = [fields[i:i + 25] for i in range(0, len(fields), 25)] or [[]]
        payloads = []
        for idx, chunk in enumerate(chunks, 1):
            part = f" ({idx}/{len(chunks)})" if len(chunks) > 1 else ""
            # The embed's shape is Discord's own; its WORDS are the
            # shared ones, so the same event does not read differently
            # here than on ntfy or in an e-mail (#63).
            import notify_text
            _title, _ = notify_text.updates_available(
                updates, lang=notify_text.lang_of(self))
            embed = {
                "title": f"{title_prefix}🔄 {_title}{part}",
                "color": 0x58a6ff,  # Blue
                "fields": chunk,
                "footer": {"text": self._footer_text()},
            }
            payloads.append({"embeds": [embed]})
        self._post_held(payloads, "updates available")

    def send_update_result(self, name, image, success, detail="", source_url=""):
        """Send update result as Discord embed."""
        label = self._bot_label()
        title_prefix = f"{label} · " if label else ""
        # Discord embed `description` is full markdown — render the
        # container name as a clickable [name](url) when we have a
        # source URL (matches the "Updates Available" embed already
        # does this for fields, and the Telegram side does it for
        # both pre/post-update message types since v1.19.2).
        name_md = f"[**{name}**]({source_url})" if source_url else f"**{name}**"
        import notify_text
        _title, _ = notify_text.update_result(
            name, image, success,
            lang=notify_text.lang_of(self))
        if success:
            embed = {
                "title": f"{title_prefix}✅ {_title}",
                "description": f"{name_md} (`{image}`)\n{detail}",
                "color": 0x3fb950,  # Green
                "footer": {"text": self._footer_text()},
            }
        else:
            embed = {
                "title": f"{title_prefix}❌ {_title}",
                "description": f"{name_md} (`{image}`)\n{detail}",
                "color": 0xf85149,  # Red
                "footer": {"text": self._footer_text()},
            }
        self._post_held([{"embeds": [embed]}], "update result")

    def send_weekly_report(self, stats, text, embed=None):
        """The report as its embed, which is what it has always been here.

        Inherited by the bot channel, which overrides only the transport —
        so the two Discord paths cannot drift apart on this either.
        """
        if embed:
            self._post_held([{"embeds": [embed]}], "weekly report")
        else:                                             # pragma: no cover
            self.send_message(text)

    def send_message(self, text):
        """Send plain text to Discord.

        Inherited unchanged by the bot channel, which only swaps the pipe.
        """
        if self._post_text(text) is False:
            # Not "no answer": since the "not now" statuses are held
            # too, this reaches a rate limit and a gateway error as
            # well, and both of those ARE answers. The line above has
            # already said which it was.
            print(f"{self.name} send failed — holding the message "
                  f"for redelivery")
            notify_retry.remember(self.name, text, self._post_text,
                                  still_wanted=lambda: self.enabled)
