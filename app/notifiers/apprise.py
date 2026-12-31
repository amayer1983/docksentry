#!/usr/bin/env python3
"""Apprise channel — one integration, a hundred destinations.

`Apprise <https://github.com/caronc/apprise>`_ is a notification fan-out:
you run its small API container, tell *it* where your notifications should
go (Pushover, Signal, Rocket.Chat, Mattermost, Slack, SMS gateways, …),
and everything else just POSTs to it.

That makes it worth more than any single channel we could add. Adding
Pushover here buys Docksentry users Pushover; adding Apprise buys them
everything Apprise supports, and every service it gains later, without
another line here. It also costs nothing in dependencies: Apprise's own
Python library is irrelevant to us — we talk to its HTTP endpoint with
``urllib``, exactly like the other channels.

Config (env-only, like ntfy — a URL is deployment detail, not a setting
worth persisting to the data volume):

``APPRISE_URL``
    The full notify endpoint. Two shapes work, and which you use is an
    Apprise-side decision:

    * *stateful* — ``http://apprise:8000/notify/docksentry``, where the
      destination URLs live in Apprise's own config under the key
      ``docksentry``. Nothing sensitive reaches Docksentry.
    * *stateless* — ``http://apprise:8000/notify`` combined with
      ``APPRISE_URLS``, where the destinations are passed per request.

``APPRISE_URLS``
    Optional, comma-separated Apprise URLs (``pover://…``, ``mailto://…``).
    Only used by the stateless endpoint. Treat as a secret: these embed
    tokens.

``APPRISE_TAG``
    Optional tag filter for the stateful endpoint, so one Apprise config
    can route Docksentry elsewhere than its other senders.
"""

import json
import os
import urllib.error
import urllib.request

import notify_retry

import link_guard
from .base import BaseNotifier, channel_setting, open_url, retryable_status

#: Apprise's own severities. Mapping onto them (rather than sending
#: everything as "info") is what makes a failed update stand out on
#: destinations that colour or prioritise by type.
TYPE_INFO = "info"
TYPE_SUCCESS = "success"
TYPE_WARNING = "warning"
TYPE_FAILURE = "failure"


def _endpoint(cfg):
    return (channel_setting(cfg, "apprise_url", "APPRISE_URL") or "").strip()


def _targets(cfg):
    return (channel_setting(cfg, "apprise_urls", "APPRISE_URLS") or "").strip()


def _tag(cfg):
    return (channel_setting(cfg, "apprise_tag", "APPRISE_TAG") or "").strip()


class AppriseNotifier(BaseNotifier):
    name = "apprise"
    order = 50

    OWNS = ("apprise_url", "apprise_urls", "apprise_tag")
    REQUIRES = (("apprise_url", "web_apprise_url"),)

    def configured(self):
        return bool(_endpoint(self.config))

    # ── transport ────────────────────────────────────────────────────
    def _post(self, title, body, kind=TYPE_INFO, on_network_failure=None):
        """POST one notification. Best-effort: logs and returns on any
        failure rather than raising into the facade, same as every other
        channel — a broken notification must never take an update with it.

        `on_network_failure` is called, with no arguments, when the
        send died on the network — or on an HTTP status that means
        "not now" rather than "no" (`base.TEMPORARY_STATUS`). Never for
        a refusal: a rejected token is rejected again in fifteen
        minutes. Apprise
        answering 400 to a malformed URL answers 400 again fifteen
        minutes later; an Apprise container that is still booting does
        not (#66).
        """
        url = _endpoint(self.config)
        if not url:
            return None
        payload = {"title": title, "body": body, "type": kind, "format": "text"}
        targets = _targets(self.config)
        if targets:
            # The stateless endpoint requires the destinations inline.
            payload["urls"] = targets
        tag = _tag(self.config)
        if tag:
            payload["tag"] = tag
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json"})
        try:
            # Metadata block only: the address is Apprise's API, which
            # is not an ordinary link.
            with open_url(req, schemes=None) as r:
                return r.status
        except link_guard.LinkRefused as e:
            # A no, not a not-yet: nothing for the retry queue.
            print(f"Apprise notification failed: {e}")
            return None
        except urllib.error.HTTPError as e:
            # Deliberately NOT the response body. The request that
            # produced this error carried APPRISE_URLS, and Apprise echoes
            # the URLs it could not parse straight back in its error
            # message — those embed tokens (`pover://user@token`,
            # `mailto://user:password@host`). Printing them puts a
            # credential in `docker logs` and in every log aggregator
            # downstream of it. The status code says what went wrong;
            # Apprise's own log says the rest, on the box that owns them.
            #
            # The config hint is for a refusal only. 408 and 429 are 4xx
            # too, and they used to get it as well, which sent the reader
            # to their settings for an answer that means "later".
            print(f"Apprise notification failed: HTTP {e.code}"
                  + (" — a temporary answer, not a configuration problem"
                     if retryable_status(e.code)
                     else " — check APPRISE_URL and APPRISE_URLS"
                     if e.code < 500 else "")
                  + " (response body withheld: it can echo APPRISE_URLS)")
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
            # two would read every 4xx as a dead network — and would also
            # route it past the branch above, which is the one that keeps
            # APPRISE_URLS out of the log.
            print(f"Apprise notification failed: {e}")
            if on_network_failure is not None:
                on_network_failure()
        return None

    def _title(self, text):
        """Prefix with BOT_LABEL when set, so several Docksentry instances
        sharing one Apprise config stay distinguishable."""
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
        self._post_held(self._title(title), body, TYPE_INFO,
                        "updates available")

    def send_update_result(self, name, image, success, detail="", source_url=""):
        import notify_text
        title, body = notify_text.update_result(
            name, image, success, detail, source_url,
            lang=notify_text.lang_of(self))
        self._post_held(self._title(title), body,
                        TYPE_SUCCESS if success else TYPE_FAILURE,
                        "update result")

    def _post_held(self, title, body, kind, what):
        """One notification with its own title; held when the network is
        why it did not arrive. A late one carries the delay line above
        its body, the title and the type stay what they were."""
        def send(delay_line=""):
            reached = [True]
            got = self._post(
                title, self._late(delay_line, body), kind,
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
            self._title("Docksentry"), text, TYPE_INFO,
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
