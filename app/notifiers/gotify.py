#!/usr/bin/env python3
"""Gotify channel — self-hosted push, one container on your own box.

`Gotify <https://gotify.net>`_ is a small self-hosted push server with
its own Android app: you run it, create an *application* in its UI, and
it hands you a token. Anything that POSTs to ``/message`` with that token
shows up as a push on every device logged into that Gotify.

It earns its place next to ntfy because it fills the same niche from the
other end: ntfy is trivially usable as a hosted service, Gotify is
account-based and firmly self-hosted. Homelab users tend to have strong
opinions about which they want, and supporting both is one file each —
which was the point of the plugin split.

Config (env-only; a token is a credential and has no business on the
data volume):

``GOTIFY_URL``
    Base URL of the server, e.g. ``https://gotify.example.com``. A full
    ``/message`` URL is accepted too and normalised.

``GOTIFY_TOKEN``
    The *application* token from Gotify's UI — not a client token. They
    look alike and only the application one may post; getting it wrong
    gives a 401 that says nothing useful, so the error is spelled out.
"""

import json
import os
import urllib.error
import urllib.request

import notify_retry

import link_guard
from .base import BaseNotifier, channel_setting, open_url, retryable_status

#: Gotify priorities. Its Android client treats ≥8 as loud (bypasses
#: quiet settings), which is right for a failed update and wrong for
#: "here are some updates".
PRIO_NORMAL = 5
PRIO_HIGH = 8


def _message_url(cfg):
    """Normalise whatever the user put in ``GOTIFY_URL`` to the message
    endpoint. Accepting both the base URL and the full endpoint is not
    politeness — both appear in Gotify's own docs and in every tutorial,
    so both will be pasted in."""
    url = (channel_setting(cfg, "gotify_url", "GOTIFY_URL") or "").strip().rstrip("/")
    if not url:
        return ""
    if url.endswith("/message"):
        return url
    return f"{url}/message"


def _token(cfg):
    return (channel_setting(cfg, "gotify_token", "GOTIFY_TOKEN") or "").strip()


class GotifyNotifier(BaseNotifier):
    name = "gotify"
    order = 45

    OWNS = ("gotify_url", "gotify_token")
    REQUIRES = (("gotify_url", "web_gotify_url"),
                ("gotify_token", "web_gotify_token"))

    def configured(self):
        return bool(_message_url(self.config) and _token(self.config))

    # ── transport ────────────────────────────────────────────────────
    def _post(self, title, message, priority=PRIO_NORMAL,
              on_network_failure=None):
        """POST one message. Best-effort: logs and returns on failure,
        never raises into the facade.

        `on_network_failure` is called, with no arguments, when the
        send died on the network — or on an HTTP status that means
        "not now" rather than "no" (`base.TEMPORARY_STATUS`). Never for
        a refusal: a rejected token is rejected again in fifteen
        minutes. A rejected
        token is rejected again in fifteen minutes; an unreachable server
        may well be back (#66)."""
        url = _message_url(self.config)
        token = _token(self.config)
        if not (url and token):
            return None
        payload = {"title": title, "message": message, "priority": priority}
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json",
                     # Header rather than the `?token=` query parameter:
                     # the query form ends up in the server's access log.
                     "X-Gotify-Key": token})
        try:
            with open_url(req) as r:
                return r.status
        except link_guard.LinkRefused as e:
            # A no, not a not-yet: nothing for the retry queue.
            print(f"Gotify notification failed: {e}")
            return None
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                print("Gotify rejected the token — GOTIFY_TOKEN must be an "
                      "APPLICATION token (Apps tab), not a client token")
            else:
                body = ""
                try:
                    body = e.read().decode("utf-8", "replace")[:200]
                except Exception:
                    pass
                print(f"Gotify notification failed: HTTP {e.code} {body}")
            # A "not now" answer belongs in the retry queue, not in the
            # bin. Measured before this: a 429 and a 503 were both
            # dropped outright, and ntfy.sh rate-limits free accounts —
            # so the alert that arrives during a burst is exactly the
            # one that went missing. Same distinction SMTP needed for
            # greylisting (#66).
            if retryable_status(e.code) and on_network_failure is not None:
                on_network_failure()
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            # Below the HTTPError clause on purpose, and it has to stay
            # there: HTTPError is a subclass of URLError, so swapping the
            # two would read every 401 as a dead network and have the
            # queue repeat it for fifteen minutes.
            print(f"Gotify notification failed: {e}")
            if on_network_failure is not None:
                on_network_failure()
        return None

    def _title(self, text):
        label = self._bot_label()
        return f"{label} · {text}" if label else text

    # ── payloads ─────────────────────────────────────────────────────
    def send_updates_available(self, updates):
        if not updates:
            return
        import notify_text
        title, body = notify_text.updates_available(
            updates, lang=notify_text.lang_of(self),
            version_of=self.version_str)
        self._post_held(self._title(title), body, PRIO_NORMAL,
                        "updates available")

    def send_update_result(self, name, image, success, detail="", source_url=""):
        import notify_text
        title, body = notify_text.update_result(
            name, image, success, detail, source_url,
            lang=notify_text.lang_of(self))
        # A failure is the one thing worth waking someone for.
        self._post_held(self._title(title), body,
                        PRIO_NORMAL if success else PRIO_HIGH,
                        "update result")

    def _post_held(self, title, message, priority, what):
        """One push with its own title; held when the network is why it
        did not arrive. A late one carries the delay line above its
        message, the title and the priority stay what they were."""
        def send(delay_line=""):
            reached = [True]
            got = self._post(
                title, self._late(delay_line, message), priority,
                on_network_failure=lambda: reached.__setitem__(0, False))
            return self._outcome(reached[0], got)

        self._try_or_hold(send, what)

    def _post_text(self, text):
        """Push `text`, False ONLY when the network was the reason it did
        not arrive (`STOP` for a no, `_outcome`).

        The queue's resend entry point — see `DiscordNotifier._post_text`
        for why it is this and not `send_message`.
        """
        reached = [True]
        got = self._post(
            self._title("Docksentry"), text, PRIO_NORMAL,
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
