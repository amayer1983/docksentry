#!/usr/bin/env python3
"""A notification never goes to a cloud metadata service, on any channel.

The Web UI refused such an address for the two webhooks when it was
saved. ntfy, Gotify, Matrix and Apprise had no check at all, a name that
resolves to 169.254.169.254 got through, and a redirect was followed to
wherever it pointed. The rule now sits where the connection is opened
(`link_guard.check`, called from `notifiers.base.open_url` and
`post_json_with_retry`) and on the redirect handler.

What is refused: the metadata names and addresses, 169.254.0.0/16,
fe80::/10 (also written as an IPv4-mapped address), and a name any of
whose addresses is one of those. What is not: the LAN, loopback, and a
name that does not resolve at all (the send fails on its own then).

A refusal is a "no": it is logged with the word "refused", never sent to
the retry queue. Nothing here touches the network; the resolver and
`urlopen` are faked, and the redirect test talks to a socket on
127.0.0.1 that answers with a Location.
"""

import http.server
import io
import os
import socket
import sys
import threading
import types
import urllib.error
import urllib.request
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import link_guard                                   # noqa: E402
import notifiers.base as base                       # noqa: E402
from notifiers.apprise import AppriseNotifier       # noqa: E402
from notifiers.gotify import GotifyNotifier         # noqa: E402
from notifiers.matrix import MatrixNotifier         # noqa: E402
from notifiers.ntfy import NtfyNotifier             # noqa: E402

checks = {}

# ── the resolver is a table ──────────────────────────────────────────
TABLE = {
    "meta.evil.example": "169.254.169.254",
    "linklocal6.example": "fe80::1",
    "lan.example": "192.168.1.5",
    "mapped.example": "::ffff:169.254.169.254",
}
asked = []
asked_flaky = []


def fake_resolve(host, port):
    asked.append(host)
    if host in TABLE:
        return [(0, 0, 0, "", (TABLE[host], port))]
    if host == "flaky.example":
        # A temporary failure first, the metadata address afterwards.
        asked_flaky.append(host)
        if len(asked_flaky) == 1:
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure")
        return [(0, 0, 0, "", ("169.254.169.254", port))]
    raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")


link_guard._resolve = fake_resolve


def quiet(fn, *a, **kw):
    out = io.StringIO()
    with redirect_stdout(out):
        r = fn(*a, **kw)
    return r, out.getvalue()


# ── 1. the rule itself ───────────────────────────────────────────────
R = link_guard.reason
for label, url in (
        ("the metadata address", "http://169.254.169.254/latest/meta-data/"),
        ("a link-local address", "http://169.254.7.7/"),
        ("the address written as one number", "http://2852039166/"),
        ("an IPv6 link-local address", "http://[fe80::1]/x"),
        ("the AWS IPv6 metadata address", "http://[fd00:ec2::254]/"),
        ("an IPv4-mapped metadata address", "http://[::ffff:169.254.169.254]/"),
        ("the GCP name", "http://metadata.google.internal/computeMetadata"),
        ("the GCP name with a trailing dot", "http://metadata.google.internal./x"),
        ("the short name", "http://metadata/"),
        ("the address with its dots written as percent escapes",
         "http://169%2e254%2e169%2e254/latest/meta-data/"),
        ("the GCP name with percent escapes",
         "http://metadata%2egoogle%2einternal/x"),
        ("the short name with a percent escape", "http://metad%61ta/"),
        ("a name that resolves to the metadata address",
         "https://meta.evil.example/hook"),
        ("a name that resolves to a link-local IPv6 address",
         "https://linklocal6.example/"),
        ("a name that resolves to a mapped metadata address",
         "https://mapped.example/"),
):
    checks[f"refused: {label}"] = bool(R(url))
for label, url in (
        ("a LAN address", "http://192.168.1.20:8080/topic"),
        ("loopback", "http://127.0.0.1:9000/"),
        ("a name on the LAN", "http://lan.example/"),
        ("a name that does not resolve", "http://nowhere.example/"),
        ("an ordinary public name", "https://ntfy.sh/alerts"),
):
    checks[f"allowed: {label}"] = R(url) is None
# A zone index (`%1`, `%eth0`) is part of how an IPv6 address is written,
# and str() of the parsed address keeps it, so the metadata address with a
# zone no longer equalled its entry. Measured on 974813e, before this change: the first
# URL below was let through, the link-local one with a zone was not.
for label, url in (
        ("the AWS IPv6 metadata address with a zone index",
         "http://[fd00:ec2::254%251]/"),
        ("…with an interface name as the zone",
         "http://[fd00:ec2::254%25eth0]/"),
        ("…in capitals", "http://[FD00:EC2::254%251]/"),
        ("an IPv6 link-local address with a zone index",
         "http://[fe80::1%251]/"),
        ("a mapped metadata address with a zone index",
         "http://[::ffff:169.254.169.254%251]/"),
):
    checks[f"refused: {label}"] = bool(R(url, resolve=False)) and bool(R(url))
checks["allowed: an ordinary IPv6 address with a zone index"] = (
    R("http://[fd00::5%251]/") is None)
# A name that resolves to the AWS IPv6 address (not link-local, so only
# the entry in the list catches it); the resolver may give a zone too.
TABLE["aws6.example"] = "fd00:ec2::254"
TABLE["aws6zone.example"] = "fd00:ec2::254%2"
checks["refused: a name that resolves to the AWS IPv6 metadata address"] = (
    bool(R("https://aws6.example/")))
checks["refused: …also when the resolver hands the address back with a zone"] = (
    bool(R("https://aws6zone.example/")))
# Written as an IPv4-mapped address it is the same address, so it is
# refused as the metadata address, not only as some link-local one.
# Python from 3.12.4 on counts `::ffff:169.254.x.x` as link-local by
# itself, so "refused" alone held there without the unmapping: the
# ratchet's mutation survived on the ubuntu-26.04 runner (13.12.2026).
for label, url in (
        ("the mapped metadata address", "http://[::ffff:169.254.169.254]/"),
        ("…with a zone index", "http://[::ffff:169.254.169.254%251]/"),
        ("…behind a name", "https://mapped.example/"),
):
    checks[f"refused as the metadata address: {label}"] = (
        "metadata" in (R(url) or ""))
checks["a scheme other than http(s) is refused when asked to be"] = bool(
    R("ftp://lan.example/"))
checks["…and not when the address is Apprise's, which is no ordinary link"] = (
    R("apprise://lan.example/x", schemes=None) is None)
checks["…but the metadata block holds for it too"] = bool(
    R("apprise://169.254.169.254/x", schemes=None))
asked.clear()
R("http://meta.evil.example/", resolve=False)
checks["a check at save time (resolve=False) asks no resolver"] = not asked
link_guard._unresolvable.clear()
asked.clear()
R("http://nowhere2.example/")
R("http://nowhere2.example/")
checks["a name that did not resolve is not asked again at once"] = (
    asked == ["nowhere2.example"])
# A failure that may pass (a temporary one) is not remembered: the
# name could resolve to the metadata address a moment later.
link_guard._unresolvable.clear()
checks["a temporary lookup failure lets the first send through"] = (
    R("http://flaky.example/x") is None)
checks["…and the next one looks the name up again and refuses it"] = bool(
    R("http://flaky.example/x")) and len(asked_flaky) == 2
try:
    link_guard.check("http://169.254.169.254/")
    raised = None
except Exception as e:                           # noqa: BLE001
    raised = e
checks["check() raises LinkRefused, which is not a network error"] = (
    isinstance(raised, link_guard.LinkRefused)
    and not isinstance(raised, (OSError, ValueError)))

# ── 2. every channel, at the place it sends ──────────────────────────
opened = []


class Resp:
    status = 200

    def read(self):
        return b"{}"

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(req, timeout=None):
    opened.append(req.full_url)
    return Resp()


real_urlopen = urllib.request.urlopen
urllib.request.urlopen = fake_urlopen
try:
    def cfg(**kw):
        return types.SimpleNamespace(language="en", bot_label="", **kw)

    def held():
        box = []
        return box, (lambda: box.append(1))

    def drive(label, send, bad, good):
        """`send(url, callback)` posts to `url`. A metadata target: not
        opened, "refused" in the log, the queue not told. A LAN target:
        opened."""
        opened.clear()
        box, cb = held()
        res, out = quiet(send, bad, cb)
        checks[f"{label}: a metadata target is not opened"] = not opened
        checks[f"{label}: …the log says refused"] = "refused" in out
        checks[f"{label}: …and it is not handed to the retry queue"] = not box
        opened.clear()
        box, cb = held()
        quiet(send, good, cb)
        checks[f"{label}: a LAN target is sent to"] = len(opened) >= 1

    drive("ntfy",
          lambda u, cb: NtfyNotifier(cfg(ntfy_url=u))._post(
              "t", "b", on_network_failure=cb),
          "http://meta.evil.example/topic", "http://lan.example/topic")
    drive("ntfy by server and topic",
          lambda u, cb: NtfyNotifier(cfg(
              ntfy_url="", ntfy_server=u, ntfy_topic="t"))._post(
              "t", "b", on_network_failure=cb),
          "http://169.254.169.254", "http://lan.example")
    drive("Gotify",
          lambda u, cb: GotifyNotifier(cfg(
              gotify_url=u, gotify_token="T"))._post(
              "t", "m", on_network_failure=cb),
          "http://[fe80::1]:80", "http://lan.example")
    drive("Matrix",
          lambda u, cb: MatrixNotifier(cfg(
              matrix_homeserver=u, matrix_token="T",
              matrix_room="!r:x"))._send("hi", on_network_failure=cb),
          "http://metadata.google.internal", "http://lan.example")
    drive("Apprise",
          lambda u, cb: AppriseNotifier(cfg(
              apprise_url=u, apprise_urls="", apprise_tag=""))._post(
              "t", "b", on_network_failure=cb),
          "http://169.254.169.254/notify", "http://lan.example/notify")
    drive("webhook",
          lambda u, cb: base.post_json_with_retry(
              u, {"a": 1}, {}, "Webhook", on_network_failure=cb),
          "http://169.254.169.254/hook", "http://lan.example/hook")
    drive("Discord webhook",
          lambda u, cb: base.post_json_with_retry(
              u, {"a": 1}, {}, "Discord webhook", on_network_failure=cb),
          "https://meta.evil.example/api/webhooks/1/x",
          "https://discord.com/api/webhooks/1/x")
    opened.clear()
    _, out = quiet(
        AppriseNotifier(cfg(apprise_url="apprise://lan.example/x",
                            apprise_urls="", apprise_tag=""))._post,
        "t", "b")
    checks["Apprise: its own scheme is not a reason to refuse"] = bool(opened)
    opened.clear()
    _, out = quiet(
        GotifyNotifier(cfg(gotify_url="ftp://lan.example", gotify_token="T"))
        ._post, "t", "m")
    checks["Gotify: a scheme other than http(s) is refused"] = (
        not opened and "refused" in out)
finally:
    urllib.request.urlopen = real_urlopen

# ── 3. a redirect to such a target is not followed ───────────────────
# Nobody calls link_guard.install() here: importing the channels did.
checks["importing the channels installs the redirect guard"] = (
    link_guard._installed)


# 302, because urllib follows a redirect of a POST only for 301/302/303
# (and then as a GET); a 307 or 308 of a POST is never followed at all.
class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        where = {"/meta": "http://169.254.169.254/latest/meta-data/",
                 "/name": "http://meta.evil.example/x",
                 "/lan": "/ok"}.get("/" + self.path.split("/")[1])
        if where:
            self.send_response(302)
            self.send_header("Location", where)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"{}"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base_url = f"http://127.0.0.1:{srv.server_address[1]}"
try:
    def post(path):
        req = urllib.request.Request(base_url + path, data=b"{}",
                                     method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status

    said = {}
    for path, label in (("/meta", "to the metadata address"),
                        ("/name", "to a name that resolves to it")):
        try:
            post(path)
            got = None
        except Exception as e:                   # noqa: BLE001
            got = e
        checks[f"a redirect {label} is refused"] = isinstance(
            got, link_guard.LinkRefused)
        said[path] = str(got)
    checks["…the log line names the host, not the whole address"] = (
        "169.254.169.254/latest" not in said["/meta"]
        and "169.254.169.254" in said["/meta"]
        and "/x" not in said["/name"]
        and "meta.evil.example" in said["/name"])
    checks["a redirect inside the LAN is followed"] = post("/lan") == 200
    box, cb = held()
    res, out = quiet(GotifyNotifier(cfg(
        gotify_url=base_url + "/meta", gotify_token="T"))._post,
        "t", "m", on_network_failure=cb)
    checks["a channel meeting such a redirect logs a refusal, no retry"] = (
        "refused" in out and not box and not res)
finally:
    srv.shutdown()

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
