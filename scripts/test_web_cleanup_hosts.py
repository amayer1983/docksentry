#!/usr/bin/env python3
"""The Web cleanup button covers the hosts /cleanup covers, asks first, and says what came of it (WB3).

`/api/cleanup` handed the LOCAL checker to `bot.cleanup_guarded` and
redirected to `/settings?saved=1`: on a multi-host install the button
pruned one machine out of five, and the page answered "Settings saved."
whatever had happened. /cleanup in the chats walks every managed host
(#2, @famewolf: the box that is full is rarely the local one). My
decision of 18.11. for this slice: a cleanup on hosts nobody named asks
first, as /cleanup does on core/catchup (f294056).

The Web action matrix (T5) holds what the server does with each POST.
This holds what the page around it does, which the matrix cannot see
(it shortens a page to a hash): through the same harness, the real
`do_GET`/`do_POST` against a real TelegramBot and UpdateEngine on the
Telegram matrices' hosts,

  * the Maintenance card's form on a multi-host install posts every
    managed host in `hosts`, and its question names them and their
    count; with one host managed the form and the question are what
    they were;
  * pressing it (the form's own fields, read off the page) prunes every
    host it names and lands on `?cleanup=started`, where the banner
    shows each host's answer, one line per host; on one host, one line
    without a host name;
  * without `hosts` on several hosts nothing is pruned and the page
    asks, with a form that posts the hosts its question names; a host
    we do not manage prunes nothing, the local host included;
  * one host named prunes that host only;
  * while the cleanup still runs the banner says so (with the hosts on
    a multi-host install), and once it is done it shows the result;
  * with the update lock held the banner says each host was skipped;
  * docker's words are escaped on the page.

`--app DIR` runs it against another tree's app/ (that is how it was seen
red before WB3).
"""

import contextlib
import html
import io
import os
import re
import shutil
import sys
import tempfile
import threading
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import test_telegram_dispatch_matrix as m  # noqa: E402  (puts --app on sys.path)
import test_web_action_matrix as w        # noqa: E402

#: The hosts each T5 set-up manages, in registry order.
HOSTS = {"multi": ["local", "nas", "dead", "refused", "flaky"],
         "one": ["local"], "headless": ["local"]}

_T = {}


def t(key, **kw):
    """The English sentence, from the app's own file."""
    if not _T:
        import json
        import web_ui
        p = os.path.join(os.path.dirname(os.path.abspath(web_ui.__file__)),
                         "lang", "en.json")
        with open(p, encoding="utf-8") as f:
            _T.update(json.load(f))
    s = _T.get(key, key)
    return s.format(**kw) if kw else s


def _scenario(setup, steps):
    """run_scenario, plus every response's bytes as text: the table
    shortens a long body to a hash, and a page is long."""
    seen = []
    real = w.Row.response

    def keep(row, raw):
        if raw is not None:
            seen.append(raw.decode("utf-8", "replace"))
        return real(row, raw)
    w.Row.response = keep
    try:
        # Past the first-run wizard, which every page redirects to.
        rec, escapes = w.run_scenario(
            setup, [("config", "web_setup_done", True)] + list(steps))
    finally:
        w.Row.response = real
    rec["steps"] = rec["steps"][1:]
    return rec, escapes, seen


def cleanup_form(page):
    """`(attrs, hidden fields)` of the Maintenance card's cleanup form,
    or None. The banner's confirm form has no `data-confirm`."""
    hit = re.search(r'<form method="POST" action="/api/cleanup"'
                    r'([^>]*data-confirm=[^>]*)>(.*?)</form>', page, re.S)
    if not hit:
        return None
    return hit.group(1), _hidden(hit.group(2))


def _hidden(inner):
    return [(k, html.unescape(v)) for k, v in re.findall(
        r'<input type="hidden" name="([^"]+)" value="([^"]*)">', inner)]


def confirm_text(attrs):
    hit = re.search(r'data-confirm="([^"]*)"', attrs)
    return html.unescape(hit.group(1)) if hit else None


def banners(page):
    """The cleanup cards at the top of /settings: `(class, title, body)`."""
    out = []
    for cls, title, body in re.findall(
            r'<div class="(card(?: card-warn)?)"><h2><span class="ic">'
            r'(?:🧹|⚠️)</span> ([^<]*)</h2>(.*?)</div>', page, re.S):
        if title in (t("web_maintenance_cleanup"),
                     t("web_update_host_unknown_title")):
            out.append((cls, title, body))
    return out


def lines(body):
    return [html.unescape(re.sub(r"<[^>]+>", "", li))
            for li in re.findall(r"<li>(.*?)</li>", body, re.S)]


def _pruned(step):
    return [h for h, v in (step.get("hosts") or {}).items()
            if "image prune" in v]


def _form_fields(setup):
    rec, esc, pages = _scenario(setup, [w.G("/settings")])
    form = cleanup_form(pages[-1]) if pages else None
    return form, esc


def page_checks():
    out = []
    for setup in w.SETUPS:
        form, esc = _form_fields(setup)
        out.append((f"[{setup}] /settings has the cleanup form",
                    form is not None, "no form posting /api/cleanup"))
        if form is None:
            continue
        attrs, fields = form
        if setup == "multi":
            want = [("hosts", ",".join(HOSTS[setup]))]
            out.append((f"[{setup}] the form posts every managed host",
                        fields == want, f"fields {fields!r}, want {want!r}"))
            q = t("web_confirm_cleanup_many", count=5,
                  hosts=", ".join(HOSTS[setup]))
            out.append((f"[{setup}] its question names the five hosts",
                        confirm_text(attrs) == q,
                        f"question {confirm_text(attrs)!r}"))
        else:
            out.append((f"[{setup}] the form posts nothing extra",
                        fields == [], f"fields {fields!r}"))
            out.append((f"[{setup}] its question is the one it was",
                        confirm_text(attrs) == t("web_confirm_cleanup"),
                        f"question {confirm_text(attrs)!r}"))
        rec, esc2, pages = _scenario(setup, [w.G("/settings")])
        out.append((f"[{setup}] /settings without a query shows no banner",
                    banners(pages[-1]) == [], f"{banners(pages[-1])!r}"))
        out.append((f"[{setup}] nothing escaped the stand-ins",
                    not esc and not esc2, f"{esc!r} {esc2!r}"))
    return out


def press_checks():
    out = []
    for setup in w.SETUPS:
        form, _ = _form_fields(setup)
        fields = form[1] if form else []
        rec, esc, pages = _scenario(setup, [
            w.P("/api/cleanup", *fields), w.G("/settings?cleanup=started")])
        step = rec["steps"][0]
        http = step.get("http", "")
        out.append((f"[{setup}] a press lands on ?cleanup=started",
                    http == "303 | Location: /settings?cleanup=started",
                    f"http {http!r}"))
        out.append((f"[{setup}] every host the form names is pruned",
                    _pruned(step) == HOSTS[setup],
                    f"pruned {_pruned(step)!r}, want {HOSTS[setup]!r}"))
        cards = banners(pages[-1]) if len(pages) > 1 else []
        out.append((f"[{setup}] the page shows one cleanup card",
                    len(cards) == 1, f"cards {cards!r}"))
        if len(cards) != 1:
            continue
        cls, _title, body = cards[0]
        got = lines(body)
        if setup == "multi":
            heads = [ln.split(":", 1)[0] for ln in got]
            out.append((f"[{setup}] one line per host, in order",
                        heads == HOSTS[setup], f"lines {got!r}"))
            ok_hosts = [ln for ln in got
                        if ln.split(":", 1)[0] in ("local", "nas", "flaky")]
            out.append((f"[{setup}] the hosts that answered say what it "
                        f"freed", len(ok_hosts) == 3 and all(
                            t("cleanup_reclaimed", size="0 B") in ln
                            for ln in ok_hosts), f"lines {got!r}"))
            bad = [ln for ln in got
                   if ln.split(":", 1)[0] in ("dead", "refused")]
            out.append((f"[{setup}] the two dead hosts say they failed",
                        len(bad) == 2 and all("❌" in ln for ln in bad),
                        f"lines {got!r}"))
            out.append((f"[{setup}] a failed host makes it a warning card",
                        cls == "card card-warn", f"class {cls!r}"))
        else:
            out.append((f"[{setup}] one line, no host name",
                        got == [t("cleanup_reclaimed", size="0 B")],
                        f"lines {got!r}"))
            out.append((f"[{setup}] all fine: a calm card",
                        cls == "card", f"class {cls!r}"))
        out.append((f"[{setup}] nothing escaped the stand-ins", not esc,
                    f"{esc!r}"))
    return out


def ask_checks():
    out = []
    # Several hosts, nothing posted: nothing runs, the page asks.
    rec, esc, pages = _scenario("multi", [
        w.P("/api/cleanup"), w.G("/settings?cleanup=confirm")])
    step = rec["steps"][0]
    out.append(("[multi] no hosts posted: answered ?cleanup=confirm",
                step.get("http") == "303 | Location: /settings?cleanup=confirm",
                f"http {step.get('http')!r}"))
    out.append(("[multi] no hosts posted: no host is pruned",
                _pruned(step) == [], f"pruned {_pruned(step)!r}"))
    cards = banners(pages[-1]) if len(pages) > 1 else []
    q = t("web_confirm_cleanup_many", count=5,
          hosts=", ".join(HOSTS["multi"]))
    asks = (len(cards) == 1 and html.unescape(re.sub(
        r"<[^>]+>", "", re.search(r'<p class="card-intro">(.*?)</p>',
                                  cards[0][2], re.S).group(1))) == q)
    out.append(("[multi] the page asks, naming the five hosts", asks,
                f"cards {cards!r}"))
    hit = re.search(r'<form method="POST" action="/api/cleanup">(.*?)</form>',
                    cards[0][2] if cards else "", re.S)
    fields = _hidden(hit.group(1)) if hit else []
    out.append(("[multi] …with a form that posts the hosts it names",
                fields == [("hosts", ",".join(HOSTS["multi"]))],
                f"fields {fields!r}"))
    rec2, esc2, _ = _scenario("multi", [w.P("/api/cleanup", *fields)])
    out.append(("[multi] pressing that form prunes all five",
                _pruned(rec2["steps"][0]) == HOSTS["multi"],
                f"pruned {_pruned(rec2['steps'][0])!r}"))
    # One host: there is nothing to ask about.
    rec3, esc3, pages3 = _scenario("one", [w.G("/settings?cleanup=confirm")])
    out.append(("[one] ?cleanup=confirm shows nothing (nothing to ask)",
                banners(pages3[-1]) == [], f"{banners(pages3[-1])!r}"))
    # A host we do not manage: nothing runs, not even on the local one.
    rec4, esc4, pages4 = _scenario("multi", [
        w.P("/api/cleanup", ("hosts", "local,zzz")),
        w.G("/settings?cleanup=host_unknown")])
    out.append(("[multi] local,zzz: no host is pruned",
                _pruned(rec4["steps"][0]) == [],
                f"pruned {_pruned(rec4['steps'][0])!r}"))
    cards4 = banners(pages4[-1]) if len(pages4) > 1 else []
    out.append(("[multi] local,zzz: the page says the host is not managed",
                len(cards4) == 1 and cards4[0][1] == t(
                    "web_update_host_unknown_title")
                and t("web_cleanup_host_unknown") in cards4[0][2],
                f"cards {cards4!r}"))
    # One host named: that host only.
    rec5, esc5, pages5 = _scenario("multi", [
        w.P("/api/cleanup", ("hosts", "nas")),
        w.G("/settings?cleanup=started")])
    out.append(("[multi] hosts=nas: only nas is pruned",
                _pruned(rec5["steps"][0]) == ["nas"],
                f"pruned {_pruned(rec5['steps'][0])!r}"))
    cards5 = banners(pages5[-1]) if len(pages5) > 1 else []
    out.append(("[multi] hosts=nas: one line, for nas",
                len(cards5) == 1 and lines(cards5[0][2]) == [
                    "nas: " + t("cleanup_reclaimed", size="0 B")],
                f"cards {cards5!r}"))
    # The update lock held: the cleanup is queued behind it (C1), and
    # the card says so instead of "skipped" per host.
    rec6, esc6, pages6 = _scenario("multi", [
        ("lock",), w.P("/api/cleanup", ("hosts", "local,nas")),
        ("unlock",), w.G("/settings?cleanup=started")])
    cards6 = banners(pages6[-1]) if pages6 else []
    want6 = f'<p class="card-intro">{t("web_cleanup_queued")}</p>'
    out.append(("[multi] lock held: the card says the cleanup is queued",
                len(cards6) == 1 and cards6[0][2] == want6
                and cards6[0][0] == "card", f"cards {cards6!r}"))
    out.append(("[multi] lock held: no host is pruned",
                _pruned(rec6["steps"][1]) == [],
                f"pruned {_pruned(rec6['steps'][1])!r}"))
    esc_all = esc + esc2 + esc3 + esc4 + esc5 + esc6
    out.append(("asking: nothing escaped the stand-ins", not esc_all,
                f"{esc_all!r}"))
    return out


@contextlib.contextmanager
def _row(setup):
    """A T5 row held open, for the checks that look in between."""
    import hosts as hostslib
    real = hostslib.time
    hostslib.time = w._FrozenClock
    hostslib.forget_unreachable()
    sink = io.StringIO()
    row = None
    try:
        with contextlib.redirect_stdout(sink), \
                contextlib.redirect_stderr(sink):
            row = w.Row(setup)
            row.cfg.web_setup_done = True
            w._join()
            yield row, sink
    finally:
        hostslib.time = real
        if row is not None:
            shutil.rmtree(row.data, ignore_errors=True)


def _body(raw):
    return raw.partition(b"\r\n\r\n")[2].decode("utf-8", "replace")


def running_checks():
    out = []
    for setup in ("multi", "one"):
        with _row(setup) as (row, _sink):
            gate = threading.Event()
            real = row.bot.cleanup_guarded

            def held(ck, _real=real, _gate=gate):
                _gate.wait(20)
                return _real(ck)
            row.bot.cleanup_guarded = held
            form = cleanup_form(_body(row.request("GET", "/settings")))
            fields = form[1] if form else []
            row.request("POST", "/api/cleanup",
                        urllib.parse.urlencode(fields).encode(), {})
            during = banners(_body(row.request(
                "GET", "/settings?cleanup=started")))
            gate.set()
            w._join()
            after = banners(_body(row.request(
                "GET", "/settings?cleanup=started")))
        want = (t("web_cleanup_running_hosts",
                  hosts=", ".join(HOSTS[setup])) if setup == "multi"
                else t("web_cleanup_running"))
        said = (html.unescape(re.sub(r"<[^>]+>", "", during[0][2]))
                if len(during) == 1 else None)
        out.append((f"[{setup}] while it runs the banner says so",
                    said == want, f"cards {during!r}, want {want!r}"))
        out.append((f"[{setup}] once done it shows each host's answer",
                    len(after) == 1
                    and len(lines(after[0][2])) == len(HOSTS[setup]),
                    f"cards {after!r}"))
    return out


def queued_checks():
    """Met by an update, the click is queued (C1); once the update is
    done and the gate is green, the banner shows each host's answer."""
    out = []
    for setup in ("multi", "one"):
        with _row(setup) as (row, _sink):
            clk = [0.0]
            row.engine._gate_clock = lambda: clk[0]
            row.engine._gate_sleep = (
                lambda sec: clk.__setitem__(0, clk[0] + sec))
            form = cleanup_form(_body(row.request("GET", "/settings")))
            fields = form[1] if form else []
            row.engine._update_lock.acquire()
            row.request("POST", "/api/cleanup",
                        urllib.parse.urlencode(fields).encode(), {})
            w._join()
            during = banners(_body(row.request(
                "GET", "/settings?cleanup=started")))
            row.engine.release_update()
            w._join()
            t_ = getattr(row.engine, "_cleanup_thread", None)
            if t_ is not None:
                t_.join(20)
            after = banners(_body(row.request(
                "GET", "/settings?cleanup=started")))
        said = (html.unescape(re.sub(r"<[^>]+>", "", during[0][2]))
                if len(during) == 1 else None)
        out.append((f"[{setup}] update running: the banner says the "
                    f"cleanup is queued", said == t("web_cleanup_queued"),
                    f"cards {during!r}"))
        got = lines(after[0][2]) if len(after) == 1 else []
        out.append((f"[{setup}] once it ran, each host's answer, none of "
                    f"them 'queued'",
                    len(got) == len(HOSTS[setup])
                    and not any(t("web_cleanup_queued") in g for g in got),
                    f"cards {after!r}, gate at {clk[0]}"))
    return out


def stop_checks():
    """In a stop nothing may be queued (C1): each host says it was
    skipped, as before, and the skipped ones stay out of the plugins."""
    import selfupdate
    out = []
    with _row("multi") as (row, _sink):
        form = cleanup_form(_body(row.request("GET", "/settings")))
        fields = form[1] if form else []
        row.engine._update_lock.acquire()
        del w.LOG[:]
        selfupdate.stopping.set()
        try:
            row.request("POST", "/api/cleanup",
                        urllib.parse.urlencode(fields).encode(), {})
            w._join()
        finally:
            selfupdate.stopping.clear()
        hooks = [e for e in w.LOG if e[0] == "webhook"]
        cards = banners(_body(row.request(
            "GET", "/settings?cleanup=started")))
        queued = getattr(row.engine, "_queued_cleanup", None)
        row.engine._update_lock.release()
    got = lines(cards[0][2]) if len(cards) == 1 else []
    out.append(("[multi] in a stop: nothing queued, each host says it was "
                "skipped, on a warning card",
                queued is None and len(got) == len(HOSTS["multi"])
                and all(g.endswith(t("cleanup_busy")) for g in got)
                and cards[0][0] == "card card-warn", f"cards {cards!r}"))
    out.append(("[multi] in a stop: the skipped hosts stay out of the "
                "plugins", not hooks, f"webhooks {hooks!r}"))
    return out


def escape_checks():
    """Docker's words reach the page as text, never as markup."""
    out = []
    with _row("one") as (row, _sink):
        row.bot.cleanup_guarded = lambda ck: (False, "❌ <b>x</b> & y")
        row.request("POST", "/api/cleanup", b"", {})
        w._join()
        page = _body(row.request("GET", "/settings?cleanup=started"))
    out.append(("[one] docker's text is escaped in the banner",
                "❌ &lt;b&gt;x&lt;/b&gt; &amp; y" in page
                and "<b>x</b>" not in page, "raw markup on the page"))
    return out


def race_checks():
    """A queued cleanup's result that arrives while the "queued" line is
    still on its way (F6, A63): a stop drops the queue at once and tells
    the askers. Written over by the click's own end, the banner said
    "queued" for good and the result was lost."""
    import cleanup_queue
    out = []
    with _row("one") as (row, _sink):
        real = row.engine.queue_cleanup

        def queue_then_stop(hs, **kw):
            r = real(hs, **kw)
            cleanup_queue.drop(row.engine, "cleanup_queue_dropped_stopping")
            return r
        row.engine.queue_cleanup = queue_then_stop
        row.engine._update_lock.acquire()
        try:
            row.request("POST", "/api/cleanup", b"", {})
            w._join()
            cards = banners(_body(row.request(
                "GET", "/settings?cleanup=started")))
        finally:
            row.engine._update_lock.release()
    got = lines(cards[0][2]) if len(cards) == 1 else []
    out.append(("[one] a result that arrives before the click's own end "
                "stays on the banner, not 'queued'",
                any(t("cleanup_queue_dropped_stopping") in g for g in got)
                and not any(t("web_cleanup_queued") in g for g in got),
                f"cards {cards!r}"))
    # Partly queued: the first host prunes at once, the others are busy
    # and get queued, and the queue is dropped before the click's end.
    # The host that already ran keeps its line next to the late result.
    with _row("multi") as (row, _sink):
        real = row.engine.queue_cleanup
        calls = []

        def first_then_busy(ck):
            calls.append(ck)
            return ((True, "FREED-ON-FIRST-HOST") if len(calls) == 1
                    else (None, "busy"))

        def queue_then_stop(hs, **kw):
            r = real(hs, **kw)
            cleanup_queue.drop(row.engine, "cleanup_queue_dropped_stopping")
            return r
        row.bot.cleanup_guarded = first_then_busy
        row.engine.queue_cleanup = queue_then_stop
        form = cleanup_form(_body(row.request("GET", "/settings")))
        fields = form[1] if form else []
        row.engine._update_lock.acquire()
        try:
            row.request("POST", "/api/cleanup",
                        urllib.parse.urlencode(fields).encode(), {})
            w._join()
            cards = banners(_body(row.request(
                "GET", "/settings?cleanup=started")))
        finally:
            row.engine._update_lock.release()
    got = lines(cards[0][2]) if len(cards) == 1 else []
    out.append(("[multi] partly queued, the result before the click's end: "
                "the host that ran keeps its line beside the result",
                # Two lines: that host's, and the result. The queued
                # line (the chat's words, not the Web's) is gone.
                len(got) == 2
                and any("FREED-ON-FIRST-HOST" in g for g in got)
                and any(t("cleanup_queue_dropped_stopping") in g
                        for g in got)
                and not any(t("web_cleanup_queued") in g for g in got),
                f"cards {cards!r}"))
    return out


def markdown_checks():
    """The banner shows the chat's words without its Markdown (A64)."""
    out = []
    with _row("one") as (row, _sink):
        row.bot.cleanup_guarded = (
            lambda ck: (False, "❌ `web` is *not running*"))
        row.request("POST", "/api/cleanup", b"", {})
        w._join()
        cards = banners(_body(row.request("GET", "/settings?cleanup=started")))
    got = lines(cards[0][2]) if len(cards) == 1 else []
    out.append(("[one] the banner shows a line without backticks or stars",
                got == ["❌ web is not running"], f"lines {got!r}"))
    return out


def main():
    m._TMP_ROOT = tempfile.mkdtemp(prefix="web-cleanup-")
    failed = 0
    try:
        for part in (page_checks, press_checks, ask_checks, running_checks,
                     queued_checks, stop_checks, escape_checks,
                     race_checks, markdown_checks):
            try:
                results = part()
            except Exception as e:                  # noqa: BLE001
                # Red, not a crash: the old code has no banner to parse.
                results = [(f"{part.__name__} ran", False,
                            f"{type(e).__name__}: {e}")]
            for label, ok, detail in results:
                print(f"  {'PASS' if ok else 'FAIL'}  {label}")
                if not ok:
                    print(f"      → {detail}")
                    failed += 1
    finally:
        shutil.rmtree(m._TMP_ROOT, ignore_errors=True)
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
