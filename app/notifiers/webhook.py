#!/usr/bin/env python3
"""Generic webhook channel — JSON POST, unchanged field contract.

Same envelope (`event`/`source`/`bot_label`) and same per-event fields
(`old_version`/`new_version`/`source_url`, …) downstream automations rely on.
"""

import notify_retry

from .base import BaseNotifier, post_json_with_retry


class WebhookNotifier(BaseNotifier):
    name = "webhook"
    order = 20

    OWNS = ("webhook_url",)
    REQUIRES = (("webhook_url", "web_webhook_url"),)

    def configured(self):
        return bool(self.config.webhook_url)

    # ── transport ────────────────────────────────────────────────────
    def send_raw(self, event, data, on_network_failure=None):
        """POST JSON to generic webhook URL."""
        payload = {
            "event": event,
            "source": "docksentry",
            **data,
        }
        # Add bot label to the payload when set so downstream automations
        # (Home Assistant, Ntfy, custom scripts) can route per-host.
        label = self._bot_label()
        if label:
            payload["bot_label"] = label
        # Same retry contract as Discord and Telegram — a transient blip after
        # a self-update restart shouldn't drop a notification. Note the
        # trade-off is slightly different for a generic webhook: it may point
        # at a user automation (Home Assistant, ntfy, custom script), so a
        # duplicate could double-trigger something. Documented in the README.
        return post_json_with_retry(
            self.config.webhook_url, payload, None, "Webhook",
            on_network_failure=on_network_failure)

    def _send_held(self, event, data, what):
        """Send one event; held when the network was the reason it did
        not arrive.

        The three events below used to go out without a word to the
        retry queue, so the network being down at that moment lost them,
        while a `message` event was held.

        A late event is the event it would have been, plus one field:
        `delayed`, the line a late text carries in front. The fields an
        automation reads are not touched, and a fresh event has no
        `delayed` at all.
        """
        def send(delay_line=""):
            body = dict(data)
            if delay_line:
                body["delayed"] = delay_line
            reached = [True]
            got = self.send_raw(
                event, body,
                on_network_failure=lambda: reached.__setitem__(0, False))
            return self._outcome(reached[0], got)

        if send() is False:
            print(f"{self.name} send failed — holding the message "
                  f"({what}) for redelivery")
            notify_retry.remember(self.name, what, send,
                                  still_wanted=lambda: self.enabled,
                                  payload=True)

    # ── payloads ─────────────────────────────────────────────────────
    def send_weekly_report(self, stats, text, embed=None):
        """The raw event, byte-for-byte what this channel already sent."""
        self._send_held("weekly_report", {"stats": stats, "text": text},
                        "weekly report")

    def send_updates_available(self, updates):
        self._send_held("updates_available", {
            "count": len(updates),
            "containers": [
                {"name": u["name"], "image": u["image"],
                 "size": u.get("size", "?"), "created": u.get("created", "?"),
                 "compose": bool(u.get("compose_project")),
                 # Version info (#44) — read from OCI image.version
                 # labels (old=local, new=remote). Empty when the image
                 # doesn't carry the label.
                 "old_version": u.get("old_version", ""),
                 "new_version": u.get("new_version", ""),
                 # Repo / changelog URL — auto-detected from OCI
                 # labels or manually overridden in the Web UI
                 # (#20). Empty string when no link is available.
                 "source_url": u.get("source_url", "")}
                for u in updates
            ],
        }, "updates available")

    def send_update_result(self, name, image, success, detail="", source_url=""):
        self._send_held("update_result", {
            "container": name,
            "image": image,
            "success": success,
            "detail": detail,
            "source_url": source_url,
        }, "update result")

    def _post_text(self, text):
        """The `message` event for `text`. False only on a network failure,
        `STOP` for a no (`_outcome`).

        The queue's resend entry point — see `DiscordNotifier._post_text`
        for why it is not `send_message`.
        """
        reached = [True]
        got = self.send_raw(
            "message", {"text": text},
            on_network_failure=lambda: reached.__setitem__(0, False))
        return self._outcome(reached[0], got)

    def send_message(self, text):
        if self._post_text(text) is False:
            # Not "no answer": since the "not now" statuses are held
            # too, this reaches a rate limit and a gateway error as
            # well, and both of those ARE answers. The line above has
            # already said which it was.
            print(f"{self.name} send failed — holding the message "
                  f"for redelivery")
            notify_retry.remember(self.name, text, self._post_text,
                                  still_wanted=lambda: self.enabled)
