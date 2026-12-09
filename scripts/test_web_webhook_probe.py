#!/usr/bin/env python3
"""The webhook "Send test" endpoint sends only where a saved webhook may go.

POST /api/test_webhook takes a typed URL and sends one test message to
it, without saving anything. Saving the same URL on the Connections page
runs it through the link check first (http/https only, no cloud metadata
host or address, no link-local address, and for Discord a Discord host).
The test endpoint answers by the same rule. What holds:

  * a URL the Connections page refuses is refused here as well, and
    nothing is sent: a metadata address, a metadata host name, a
    link-local IPv6 address, a file:// or ftp:// URL, a Discord test to
    a host that is not Discord;
  * the answer says why, in the same words the Connections page uses;
  * a LAN webhook (Home Assistant, ntfy on the same network) and a real
    Discord webhook are still sent, once, to exactly that URL;
  * and the two doors agree on every URL in the list: refused on one
    exactly when refused on the other.

Driven through the real handler (`webprobe`: real Config on a throwaway
data directory, real session store, Basic auth with WEB_PASSWORD); the
send runs the real Notifier and its plugins down to `urlopen`, which is
replaced by a recorder that answers 200 and keeps the URL it was given.
"""

import os
import sys
import urllib.request
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import webprobe as w  # noqa: E402
import web_ui  # noqa: E402

checks = {}
basic = w.basic("admin", "pw")


class _Answer:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *a):
        return b"{}"


SENT = []


def _recorder(req, *a, **k):
    SENT.append(getattr(req, "full_url", req))
    return _Answer()


urllib.request.urlopen = _recorder

inst = w.Instance(w.real_config(password="pw"))


def probe(kind, url):
    """POST /api/test_webhook; (json answer or None, URLs sent)."""
    import json
    del SENT[:]
    r = inst.post_form("/api/test_webhook", {"kind": kind, "url": url},
                       headers=basic)
    try:
        answer = json.loads(r.text)
    except ValueError:
        answer = None
    return answer, list(SENT), r


def saved_refusal(kind, url):
    """What the Connections page says to the same URL: the error text,
    or None when it takes it."""
    del SENT[:]
    field = "discord_webhook" if kind == "discord" else "webhook_url"
    r = inst.post_form("/connections", {field: url}, headers=basic)
    loc = r.headers.get("location", "")
    err = parse_qs(urlparse(loc).query).get("error", [None])[0]
    return err


REFUSED = [
    ("webhook", "http://169.254.169.254/latest/meta-data/",
     "a cloud metadata address"),
    ("webhook", "http://metadata.google.internal/computeMetadata/v1/",
     "a cloud metadata host name"),
    ("webhook", "http://[fe80::1]/hook", "a link-local IPv6 address"),
    # The same address written the other ways an IPv4 address can be:
    # the resolver reads each as 169.254.169.254 without asking DNS
    # (getaddrinfo on glibc; the review of S5 measured the image's musl
    # too, 29.11.2026).
    ("webhook", "http://2852039166/latest/meta-data/",
     "the metadata address as one number"),
    ("webhook", "http://0xa9fea9fe/latest/meta-data/",
     "the metadata address in hex"),
    ("webhook", "http://0251.0376.0251.0376/latest/meta-data/",
     "the metadata address in octal"),
    ("webhook", "http://169.254.43518/", "the metadata address shortened"),
    ("webhook", "http://169.254.1.1/", "a link-local IPv4 address"),
    ("webhook", "file:///etc/hostname", "a file:// URL"),
    ("webhook", "ftp://192.168.1.10/x", "an ftp:// URL"),
    ("discord", "https://hook.invalid/api/webhooks/1/x",
     "a Discord test to a host that is not Discord"),
]
TAKEN = [
    ("webhook", "http://192.168.1.10:8123/api/webhook/docksentry",
     "a LAN webhook"),
    ("discord", "https://discord.com/api/webhooks/1/abc",
     "a real Discord webhook"),
    ("webhook", "http://3232235786:8123/api/webhook/docksentry",
     "a LAN webhook with its address as one number"),
]

for kind, url, what in REFUSED:
    answer, sent, r = probe(kind, url)
    checks[f"{what} is refused and nothing is sent"] = (
        r.status == 200 and isinstance(answer, dict)
        and answer.get("ok") is False and sent == [])
    if sent:
        print(f"      → sent to {sent}")
    expected = web_ui._validate_webhook_url(
        url, kind="discord" if kind == "discord" else "generic")[1]
    checks[f"…and the answer says why, as saving it would ({what})"] = (
        isinstance(answer, dict) and bool(expected)
        and answer.get("error") == expected)

for kind, url, what in TAKEN:
    answer, sent, r = probe(kind, url)
    checks[f"{what} is still sent, once, to exactly that URL"] = (
        isinstance(answer, dict) and answer.get("ok") is True
        and sent == [url])

for kind, url, what in REFUSED + TAKEN:
    answer, _sent, _r = probe(kind, url)
    refused_here = isinstance(answer, dict) and answer.get("ok") is False
    refused_on_save = saved_refusal(kind, url) is not None
    checks[f"the test and the Connections page agree on {what}"] = (
        refused_here == refused_on_save)

# ── the test goes through the channel test: one channel, a real verdict ─
# The endpoint is kept for scripts that call it; it answers by the same
# logic as /api/test_channel, so a test of a typed webhook reaches only
# that webhook (not ntfy, Gotify or the others) and reports what the
# send really said. Removal is planned for 3.1.
import io                                              # noqa: E402
import json                                            # noqa: E402
import urllib.error                                    # noqa: E402

for _attr, _val in (("ntfy_url", "http://ntfy.lan/alerts"),
                    ("gotify_url", "http://gotify.lan"),
                    ("gotify_token", "GT"),
                    ("apprise_url", "http://apprise.lan/notify"),
                    ("discord_webhook",
                     "https://discord.com/api/webhooks/9/saved"),
                    ("webhook_url", "http://saved.lan/hook")):
    setattr(inst.cfg, _attr, _val)

_ANSWERS = {}


def _answering(req, *a, **k):
    url = getattr(req, "full_url", req)
    SENT.append(url)
    code = _ANSWERS.get(url)
    if code:
        raise urllib.error.HTTPError(url, code, "x", {}, io.BytesIO(b"{}"))
    return _Answer()


urllib.request.urlopen = _answering
answer, sent, _r = probe("webhook", "http://192.168.1.10:8123/hook")
checks["a typed webhook is tested alone: nothing else configured is sent to"] = (
    sent == ["http://192.168.1.10:8123/hook"])
answer, sent, _r = probe("discord", "https://discord.com/api/webhooks/1/abc")
checks["…the same for a typed Discord webhook"] = (
    sent == ["https://discord.com/api/webhooks/1/abc"])
for _code in (404, 401):
    _u = f"http://192.168.1.10:8123/answers{_code}"
    _ANSWERS[_u] = _code
    answer, sent, _r = probe("webhook", _u)
    checks[f"a webhook that answers {_code} is not reported as sent"] = (
        isinstance(answer, dict) and answer.get("ok") is False
        and str(_code) in str(answer.get("error")))
_u = "http://192.168.1.10:8123/answers503"
_ANSWERS[_u] = 503
answer, sent, _r = probe("webhook", _u)
checks["…and one that is only busy says so, and holds nothing back"] = (
    isinstance(answer, dict) and answer.get("ok") is False
    and "retried" in str(answer.get("error")))
import notify_retry                                    # noqa: E402
checks["…the test leaves nothing in the retry queue"] = (
    not notify_retry.queue.snapshot())
_ANSWERS.clear()
answer, sent, _r = probe("webhook", "http://192.168.1.10:8123/fine")
checks["a webhook that answers is reported as sent"] = (
    isinstance(answer, dict) and answer.get("ok") is True)

sys.exit(w.report(checks))
