#!/usr/bin/env python3
"""Saving a settings form: clearing a field, and the Discord bot.

Two things, one of which had been broken since the settings page existed.

Both forms are covered — Settings and the Connections page the notification
channels moved to. They share the shape (validate, write once, then act) and
they shared the bug.

**No text field on the settings page could be emptied.** `parse_qs` drops
`name=` with an empty value unless you ask it not to, and every branch in
the save handler is guarded by `if "x" in params` — so the one submission
that means "clear this" was the one submission that looked like the field
had not been sent at all. The page redirected to `?saved=1`, the field came
back filled, and nothing said why. Measured against a running instance:

    POST discord_webhook=https://discord.com/api/webhooks/123/abc  -> saved
    POST discord_webhook=                                          -> saved
    settings.json: "discord_webhook": "https://discord.com/api/webhooks/123/abc"

The same for the generic webhook URL, the Telegram topic id, both
allowed-user lists, the bot label and the quiet hours. Found while adding
the Discord bot fields, because a server id that cannot be cleared is a bot
that cannot be pointed at a different server.

**The Discord bot moved into the form (#57, @NotRetarded).** He wrote a
screenshot-by-screenshot guide for setting it up through environment
variables, then asked whether it could just be in the interface. Three
properties matter and are asserted here: the token behaves like the
password (empty means unchanged, never "clear"), clearing it is a separate
deliberate act, and the bot is only restarted when one of its own fields
actually changed — a save on the Cleanup tab must not bounce a working bot.
"""

import json
import os
import sys
import types
from urllib.parse import quote

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import web_ui  # noqa: E402


class FakeConfig(types.SimpleNamespace):
    """Enough config for the save path, plus a record of what was saved."""

    def __init__(self, **kw):
        base = dict(
            language="en", cron_schedule="0 18 * * *", exclude_containers=[],
            debug=False, auto_selfupdate=False, auto_cleanup=False,
            cleanup_backup_local_only=False, cleanup_grace_hours=24,
            cleanup_backup_days=7, disk_warn_percent=85,
            disk_warn_auto_cleanup=False, quiet_hours_start="",
            quiet_hours_end="", weekly_report_enabled=False,
            weekly_report_weekday=0, weekly_report_hour=9,
            monitor_enabled=True, monitor_interval_seconds=60,
            health_alert_delay=0,
            heartbeat_url="", heartbeat_interval=60,
            healthcheck_max_starting=600, docker_stop_timeout=60,
            telegram_topic_id="", telegram_allowed_users=[], bot_label="",
            discord_webhook="", webhook_url="", web_password="",
            discord_bot_token="", discord_app_id="", discord_guild_id="",
            discord_allowed_users=[], ui_mode="advanced",
            smtp_host="", smtp_port=587, smtp_user="", smtp_password="",
            smtp_from="", smtp_to="", smtp_tls="starttls",
            smtp_tls_verify=True,
            ntfy_url="", ntfy_server="", ntfy_topic="", ntfy_token="",
            ntfy_user="", ntfy_password="",
            gotify_url="", gotify_token="",
            matrix_homeserver="", matrix_room="", matrix_token="",
            apprise_url="", apprise_urls="", apprise_tag="",
            channel_discord_enabled=True, channel_webhook_enabled=True,
            channel_smtp_enabled=True, channel_ntfy_enabled=True,
            channel_gotify_enabled=True, channel_matrix_enabled=True,
            channel_apprise_enabled=True,
            # Open by choice ("no password" ticked in the wizard): an
            # instance that has been set up. Without it, no password
            # means a first run, where the Discord bot's credentials ask
            # for the setup code (test_setup_code.py covers that).
            web_auth_disabled=True,
            saves=0,
        )
        base.update(kw)
        super().__init__(**base)

    def env_override(self, key):
        return None

    def save_persistent(self):
        self.saves += 1


def post(cfg, body, restart=None, path="/connections"):
    """Drive do_POST for `path` and return the redirect target.

    Defaults to /connections: the channels moved off the Settings page
    when the Discord bot arrived, and the clearing bug this file exists
    for is theirs. Pass path="/settings" for the fields that stayed.
    """
    handler_cls = web_ui.create_handler(
        cfg, checker=None, bot=types.SimpleNamespace(t=None),
        store=None, restart_discord=restart)
    h = handler_cls.__new__(handler_cls)
    h.path = path
    h.headers = {"Content-Length": str(len(body)), "Host": "x",
                 "Origin": "http://x"}
    h.rfile = types.SimpleNamespace(read=lambda n: body.encode())
    h.client_address = ("127.0.0.1", 0)
    out = {}
    h._send_redirect = lambda loc: out.update(loc=loc)
    h._check_auth = lambda: True
    # No `_check_csrf` override here, deliberately. The headers above
    # already satisfy it, so switching it off bought nothing — and it
    # was one of the two procedures that left the real check with no
    # coverage at all (see `test_web_csrf.py`).
    h._audit = lambda *a, **k: None
    h._page_settings = lambda: None
    h._page_connections = lambda: None
    h.do_POST()
    return out.get("loc", "")


def _rendered_page(cfg):
    """The Connections page as the real handler renders it from `cfg`."""
    class _Page:
        """The values under test from `cfg`; every other setting the
        page asks for reads as empty."""
        def __getattr__(self, n):
            if n.startswith("_"):
                raise AttributeError(n)
            return getattr(cfg, n, "")
    handler_cls = web_ui.create_handler(
        _Page(), checker=None, bot=types.SimpleNamespace(t=None), store=None)
    h = handler_cls.__new__(handler_cls)
    h.path = "/connections"
    h.headers = {}
    h.client_address = ("127.0.0.1", 0)
    h.rfile = types.SimpleNamespace(read=lambda n: b"")
    got = {}
    h._send_html = lambda html, **kw: got.update(html=html)
    h._check_auth = lambda: True
    h._session_user = lambda: "admin"
    h._page_connections()
    page = got["html"]
    if isinstance(page, bytes):
        page = page.decode("utf-8", "replace")
    return page


def _rendered_field(cfg, name):
    """The value the Connections page puts in the input `name`."""
    import html as _h
    import re
    page = _rendered_page(cfg)
    m = re.search(r'<input type="text" name="%s" value="([^"]*)"' % name, page)
    return _h.unescape(m.group(1)) if m else None


def main():
    checks = {}

    # ── an empty field clears the value ──────────────────────────
    cfg = FakeConfig(discord_webhook="https://discord.com/api/webhooks/1/a",
                     webhook_url="https://example.invalid/hook",
                     telegram_topic_id="42", bot_label="prod",
                     telegram_allowed_users=["1", "2"])
    post(cfg, "discord_webhook=&webhook_url=&telegram_topic_id="
              "&bot_label=&telegram_allowed_users=")
    # The two webhooks are masked fields since the page stopped writing
    # them back (test_backup_secrets.py): empty keeps them, their box
    # removes them — the rule of every other credential on the page.
    checks["an empty Discord webhook field keeps the saved one"] = (
        cfg.discord_webhook == "https://discord.com/api/webhooks/1/a")
    checks["an empty webhook URL field keeps the saved one"] = (
        cfg.webhook_url == "https://example.invalid/hook")
    post(cfg, "discord_webhook=&discord_webhook_clear=on"
              "&webhook_url=&webhook_url_clear=on")
    checks["…and the box clears the Discord webhook"] = cfg.discord_webhook == ""
    checks["…and the webhook URL"] = cfg.webhook_url == ""
    checks["an emptied topic id is cleared"] = cfg.telegram_topic_id == ""
    checks["an emptied bot label is cleared"] = cfg.bot_label == ""
    checks["an emptied allowed-user list is cleared"] = (
        cfg.telegram_allowed_users == [])
    checks["and the save was actually written"] = cfg.saves == 2

    # A saved allow list that is no list lets nobody in and shows as an
    # empty field; saving the page with that field blank must not turn
    # it into "everyone". Typing names does replace it.
    cfg = FakeConfig(telegram_allowed_users=12345)
    post(cfg, "telegram_allowed_users=&bot_label=x")
    checks["a blank field leaves an allow list that is no list as it is"] = (
        cfg.telegram_allowed_users == 12345)
    post(cfg, "telegram_allowed_users=7%2C8&bot_label=x")
    checks["…and names typed in replace it"] = (
        cfg.telegram_allowed_users == ["7", "8"])
    cfg = FakeConfig(discord_allowed_users=True)
    post(cfg, "discord_allowed_users=&bot_label=x")
    checks["…the same for the Discord list"] = (
        cfg.discord_allowed_users is True)
    for saved in ([""], ["", " "], [None]):
        cfg = FakeConfig(telegram_allowed_users=list(saved),
                         discord_allowed_users=list(saved))
        post(cfg, "telegram_allowed_users=&discord_allowed_users=&bot_label=x")
        checks[f"a blank field leaves the list {saved!r} (nobody) as it is"] = (
            cfg.telegram_allowed_users == saved
            and cfg.discord_allowed_users == saved)
    # The value the page really renders, posted back unchanged: a saved
    # list with no usable name must not come out as "everyone".
    for saved in ([""], ["", " "], ["", ""], [None], [None, ""],
                  [{"id": 1}]):
        cfg = FakeConfig(telegram_allowed_users=list(saved),
                         discord_allowed_users=list(saved))
        shown = {}
        for _f in ("telegram_allowed_users", "discord_allowed_users"):
            shown[_f] = _rendered_field(cfg, _f)
        post(cfg, "&".join(f"{k}={quote(v)}" for k, v in shown.items())
             + "&bot_label=x")
        checks[f"saving the page unchanged keeps {saved!r} (nobody) as it is"] = (
            cfg.telegram_allowed_users == saved
            and cfg.discord_allowed_users == saved)
    cfg = FakeConfig(telegram_allowed_users=["7", " ", "8"],
                     discord_allowed_users=["7", " ", "8"])
    checks["the page shows only the names of a list"] = (
        _rendered_field(cfg, "telegram_allowed_users") == "7, 8"
        and _rendered_field(cfg, "discord_allowed_users") == "7, 8")
    cfg = FakeConfig(telegram_allowed_users=["1"], discord_allowed_users=["1"])
    post(cfg, "telegram_allowed_users=&discord_allowed_users=&bot_label=x")
    checks["…while a blank field still clears a list with a name"] = (
        cfg.telegram_allowed_users == [] and cfg.discord_allowed_users == [])

    # B4b: a list that lets nobody in is said so on the page, next to its
    # field, with its own button that clears it; the help text there does
    # not promise "empty = everyone". The real page, every value that is
    # no list or has no name (None, 12345 and true must not crash it).
    from i18n import get_translator
    en = get_translator("en")
    from config import allow_list
    import html as _html
    def _has(page, text):
        """The help text on the page, as the page escapes it."""
        return text in page or _html.escape(text) in page
    sets = {"telegram_allowed_users": "web_allowed_users_help",
            "discord_allowed_users": "web_discord_allowed_users_help"}
    for saved in (None, 12345, True, "", [""], ["", " "], [None],
                  [{"id": 1}], {}, 0, False):
        for key, helpkey in sets.items():
            cfg = FakeConfig(**{key: saved})
            try:
                page = _rendered_page(cfg)
            except Exception as e:  # noqa: BLE001 — recorded
                page = f"raised {type(e).__name__}"
            ok = (f'name="{key}_clear"' in page
                  and f'data-allow-nobody="{key}"' in page
                  and en("web_allow_nobody") in page
                  and en("web_allow_clear") in page
                  and not _has(page, en(helpkey)))
            checks[f"{key} {saved!r}: the page warns and offers the "
                   f"button, no 'empty = everyone' help"] = ok
    for saved in ([], ["1"], ["7", " "]):
        for key, helpkey in sets.items():
            page = _rendered_page(FakeConfig(**{key: list(saved)}))
            checks[f"{key} {saved!r}: no warning, no button, help stays"] = (
                f'name="{key}_clear"' not in page
                and f'data-allow-nobody="{key}"' not in page
                and _has(page, en(helpkey)))
    # The warning is a hint, not body text; its button is an outline
    # button with its border (`.btn-sm` used to take it off).
    _page = _rendered_page(FakeConfig(telegram_allowed_users=[""]))
    # partition, not split()[1]: without the warning this is red, not a crash
    _box = _page.partition('data-allow-nobody="telegram_allowed_users"')[2]
    checks["the nobody warning is set at hint size"] = (
        bool(_box) and '<div style="font-size:13px">' in _box.split("<button")[0])
    _css = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "..", "app", "static", "app.css"),
                encoding="utf-8").read()
    _sm = _css.partition(".btn-sm {")[2].split("}")[0]
    checks["`.btn-sm` does not strip the border of `.btn-outline`"] = (
        ".btn-sm {" in _css and "border:" not in _sm and "border-width" not in _sm
        and ".btn-sm:not(.btn-outline) { border: none; }" in _css)
    # The warning belongs to its own list.
    page = _rendered_page(FakeConfig(telegram_allowed_users=[""],
                                     discord_allowed_users=["1"]))
    checks["only the list that lets nobody in is flagged"] = (
        'name="telegram_allowed_users_clear"' in page
        and 'name="discord_allowed_users_clear"' not in page
        and _has(page, en("web_discord_allowed_users_help")))
    # Enter in any text field presses the form's FIRST submit button in
    # tree order. That must be the unnamed save one, never a "Clear list".
    # And the warning sits outside every adv-only block, so simple mode
    # shows it (the bots' log lines point to that button).
    from html.parser import HTMLParser
    class _Scan(HTMLParser):
        def __init__(self):
            super().__init__()
            self.subs = []      # (name) of conn-form submit buttons in order
            self.stack = []     # True when a open tag is adv-only
            self.warn_in_adv = {}
        def handle_starttag(self, tag, at):
            at = dict(at)
            if tag not in ("input", "br", "img", "meta", "link", "hr"):
                self.stack.append("adv-only" in (at.get("class") or "").split())
            if tag == "form":
                self._in_conn = at.get("id") == "conn-form"
            if tag == "button" and at.get("type", "submit") == "submit" \
                    and (at.get("form") == "conn-form" or at.get("form") is None
                         and getattr(self, "_in_conn", False)):
                self.subs.append(at.get("name") or "")
            if tag == "div" and "data-allow-nobody" in at:
                self.warn_in_adv[at["data-allow-nobody"]] = any(self.stack)
        def handle_endtag(self, tag):
            if tag == "form":
                self._in_conn = False
            if self.stack and tag not in ("input", "br", "img"):
                self.stack.pop()
    page = _rendered_page(FakeConfig(telegram_allowed_users=[""],
                                     discord_allowed_users=[""]))
    scan = _Scan()
    scan.feed(page)
    _de = __import__("i18n").get_translator("de")
    checks["the warning points at the button below, not at emptying the "
           "field (which keeps the list)"] = (
        "button below" in en("web_allow_nobody")
        and "clear it" not in en("web_allow_nobody")
        and "Knopf darunter" in _de("web_allow_nobody")
        and "leere" not in _de("web_allow_nobody"))
    checks["the first conn-form submit button has no name (Enter saves)"] = (
        len(scan.subs) >= 3 and scan.subs[0] == "")
    checks["the nobody-list warnings are not inside an adv-only block"] = (
        set(scan.warn_in_adv) == {"telegram_allowed_users",
                                  "discord_allowed_users"}
        and not any(scan.warn_in_adv.values()))
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "app", "static", "app.js")).read()
    # The text first: the hidden input has to be appended to the form
    # before `form.submit()` in the same callback.
    _cb = js[js.index("form.dataset.confirmedEmpty = '1';"):]
    _cb = _cb[:_cb.index("form.submit();") + len("form.submit();")]
    checks["the confirm dialog's submit keeps the pressed button's name"] = (
        "ev.submitter" in _cb and "h.name = sub.name" in _cb
        and 0 <= _cb.find("form.appendChild(h);") < _cb.find("form.submit();"))
    # Then the real file, run in gjs (SpiderMonkey) against a stand-in DOM,
    # where there is one: what the form submits after "Save anyway".
    import shutil as _sh
    import subprocess as _sp
    _gjs = _sh.which("gjs")
    if _gjs:
        _here = os.path.dirname(os.path.abspath(__file__))
        try:
            _r = _sp.run([_gjs, os.path.join(_here, "js_confirm_probe.js"),
                          os.path.join(_here, "..", "app", "static",
                                       "app.js")],
                         capture_output=True, text=True, timeout=60)
            _out = json.loads(_r.stdout.strip().splitlines()[-1])
        except Exception:                                   # noqa: BLE001
            _out = None
        checks["run in gjs: 'Save anyway' submits the pressed button's "
               "name and value"] = (
            _out is not None and _out[0]["prevented"]
            and _out[0]["submitted"] == [["telegram_allowed_users_clear=1"]])
        checks["run in gjs: …and a plain save submits no extra field"] = (
            _out is not None and _out[1]["submitted"] == [[]])
    # The button empties exactly its own list, with a blank field next to
    # it; a plain save with the blank field keeps the list (above).
    for saved in (None, 12345, True, [""], ["", " "], [{"id": 1}]):
        cfg = FakeConfig(telegram_allowed_users=saved,
                         discord_allowed_users=saved)
        post(cfg, "telegram_allowed_users=&discord_allowed_users="
                  "&telegram_allowed_users_clear=1&bot_label=x")
        checks[f"the Telegram button clears {saved!r}, not the Discord list"] = (
            cfg.telegram_allowed_users == []
            and cfg.discord_allowed_users == saved
            and allow_list(cfg.telegram_allowed_users)[0] is None)
        cfg = FakeConfig(telegram_allowed_users=saved,
                         discord_allowed_users=saved)
        post(cfg, "telegram_allowed_users=&discord_allowed_users="
                  "&discord_allowed_users_clear=1&bot_label=x")
        checks[f"the Discord button clears {saved!r}, not the Telegram list"] = (
            cfg.discord_allowed_users == []
            and cfg.telegram_allowed_users == saved
            and allow_list(cfg.discord_allowed_users)[0] is None)
    restarts = []
    cfg = FakeConfig(discord_allowed_users=[""])
    post(cfg, "discord_allowed_users=&discord_allowed_users_clear=1",
         restart=lambda: restarts.append(1) or (True, "", ""))
    checks["clearing the Discord list restarts the bot like any change"] = (
        cfg.discord_allowed_users == [] and len(restarts) == 1)
    # Without the button nothing changes: other settings saved, field
    # blank, the nobody-list stays (as above for every value).
    cfg = FakeConfig(telegram_allowed_users=[""], discord_allowed_users=[""])
    post(cfg, "telegram_allowed_users=&discord_allowed_users=&bot_label=y")
    checks["saving other settings keeps both nobody-lists"] = (
        cfg.telegram_allowed_users == [""]
        and cfg.discord_allowed_users == [""] and cfg.bot_label == "y")

    # A field that is not in the submission at all is still untouched —
    # keep_blank_values must not turn "absent" into "empty".
    cfg = FakeConfig(bot_label="prod")
    post(cfg, "discord_webhook=")
    checks["a field that was not submitted keeps its value"] = (
        cfg.bot_label == "prod")

    # ── the token behaves like the password ──────────────────────
    cfg = FakeConfig(discord_bot_token="KEEP.ME", discord_app_id="1")
    post(cfg, "discord_bot_token=&discord_app_id=1")
    checks["an empty token field means unchanged, not cleared"] = (
        cfg.discord_bot_token == "KEEP.ME")
    post(cfg, "discord_bot_token=NEW.TOKEN&discord_app_id=1")
    checks["a submitted token replaces the old one"] = (
        cfg.discord_bot_token == "NEW.TOKEN")
    post(cfg, "discord_bot_token=&discord_bot_token_clear=on&discord_app_id=1")
    checks["the clear checkbox is what removes it"] = (
        cfg.discord_bot_token == "")

    # ── e-mail ──────────────────────────────────────────────────
    cfg = FakeConfig(smtp_password="KEEP.ME", smtp_host="old.example.com")
    post(cfg, "conn_page=1&smtp_host=smtp.example.com&smtp_port=465"
              "&smtp_tls=ssl&smtp_from=a@b.c&smtp_to=d@e.f"
              "&smtp_user=u&smtp_password=&smtp_tls_verify=on")
    checks["the SMTP server is saved"] = cfg.smtp_host == "smtp.example.com"
    checks["the port is saved as a number"] = cfg.smtp_port == 465
    checks["the encryption choice is saved"] = cfg.smtp_tls == "ssl"
    checks["an empty SMTP password means unchanged"] = (
        cfg.smtp_password == "KEEP.ME")
    post(cfg, "conn_page=1&smtp_password=&smtp_password_clear=on")
    checks["its clear checkbox is what removes it"] = cfg.smtp_password == ""

    # A nonsense transport is ignored rather than stored — smtp.py
    # branches on exactly three values and anything else would silently
    # fall through to no encryption at all.
    post(cfg, "conn_page=1&smtp_tls=plaintext-please")
    checks["an unknown encryption value is refused"] = cfg.smtp_tls == "ssl"
    post(cfg, "conn_page=1&smtp_port=not-a-number")
    checks["a non-numeric port is ignored, not zeroed"] = cfg.smtp_port == 465

    # Certificate verification decides whether the password is handed to
    # whatever answers. An unchecked box submits nothing, so it may only
    # be read as "off" for a submission that really came from this form.
    cfg = FakeConfig(smtp_tls_verify=True)
    post(cfg, "conn_page=1&smtp_host=x")
    checks["unticking verification on this form turns it off"] = (
        cfg.smtp_tls_verify is False)
    cfg = FakeConfig(smtp_tls_verify=True)
    post(cfg, "smtp_host=x")
    checks["a POST without the form marker cannot turn it off"] = (
        cfg.smtp_tls_verify is True)

    # ── ntfy / Gotify / Matrix / Apprise ────────────────────────
    # Nine plain values and five credentials, all handled by two loops.
    # The credentials follow the same rule as every other secret here.
    cfg = FakeConfig(ntfy_token="KEEP", matrix_token="KEEP",
                     apprise_urls="discord://keep")
    post(cfg, "conn_page=1&ntfy_server=https://ntfy.sh&ntfy_topic=alerts"
              "&gotify_url=https://gotify.example.com"
              "&matrix_homeserver=https://matrix.org&matrix_room=%23a:b.c"
              "&apprise_url=http://apprise:8000/notify"
              "&ntfy_token=&matrix_token=&apprise_urls=")
    checks["ntfy server and topic are saved"] = (
        cfg.ntfy_server == "https://ntfy.sh" and cfg.ntfy_topic == "alerts")
    checks["the Gotify URL is saved"] = (
        cfg.gotify_url == "https://gotify.example.com")
    checks["the Matrix room is saved"] = cfg.matrix_room == "#a:b.c"
    checks["empty credentials mean unchanged, for all of them"] = (
        cfg.ntfy_token == "KEEP" and cfg.matrix_token == "KEEP"
        and cfg.apprise_urls == "discord://keep")

    post(cfg, "conn_page=1&ntfy_token=new-token")
    checks["a submitted credential replaces the old one"] = (
        cfg.ntfy_token == "new-token")
    post(cfg, "conn_page=1&ntfy_token=&ntfy_token_clear=on"
              "&apprise_urls=&apprise_urls_clear=on")
    checks["and each has its own clear checkbox"] = (
        cfg.ntfy_token == "" and cfg.apprise_urls == ""
        and cfg.matrix_token == "KEEP")

    # A masked address sent back for another host: the credential does
    # not travel, nothing on the form is saved, and the answer says what
    # to do, in the instance's language.
    import secret_settings as _ss
    _gurl = "https://gotify.example/?token=GT"
    cfg = FakeConfig(gotify_url=_gurl, ntfy_topic="old", language="en")
    _moved = quote(_ss.mask_url(_gurl).replace("gotify.example", "g2.example"))
    _loc = post(cfg, f"conn_page=1&gotify_url={_moved}&ntfy_topic=new")
    checks["a masked address sent for another host is turned down"] = (
        _loc.startswith("/connections?error=")
        and "Gotify" in _loc and "token=GT" not in _loc)
    checks["…and nothing of that form is saved"] = (
        cfg.gotify_url == _gurl and cfg.ntfy_topic == "old"
        and cfg.saves == 0)
    cfg.language = "de"
    _loc_de = post(cfg, f"conn_page=1&gotify_url={_moved}")
    checks["…the answer is in the instance's language"] = (
        _loc_de.startswith("/connections?error=") and _loc_de != _loc)
    _loc = post(cfg, "conn_page=1&gotify_url=" + quote(
        "https://g2.example/?token=NEW"))
    checks["…a whole new address with its own credential is taken"] = (
        cfg.gotify_url == "https://g2.example/?token=NEW"
        and _loc == "/connections?saved=1")
    cfg = FakeConfig(gotify_url=_gurl)
    post(cfg, "conn_page=1&gotify_url=" + quote(
        _ss.mask_url(_gurl).replace("example/", "example/push")))
    checks["…the same host with another path keeps the credential"] = (
        cfg.gotify_url == "https://gotify.example/push?token=GT")
    cfg = FakeConfig(ntfy_url="https://u:pw@ntfy.example/t",
                     matrix_homeserver="https://m.example/?access_token=MT")
    _loc = post(cfg, "conn_page=1&ntfy_url=" + quote(
        _ss.mask_url(cfg.ntfy_url).replace("ntfy.example", "evil.example"))
        + "&matrix_homeserver=" + quote(_ss.mask_url(
            cfg.matrix_homeserver).replace("m.example", "evil.example")))
    checks["…every masked address is checked, and each is named"] = (
        _loc.startswith("/connections?error=")
        and "ntfy" in _loc.lower() and "Matrix" in _loc
        and cfg.ntfy_url == "https://u:pw@ntfy.example/t")

    # The addresses of the plugin channels get the webhooks' check: only
    # http(s), and not a cloud metadata or link-local target. Apprise's
    # own address only gets the metadata block.
    for _f, _bad, _ok in (
            ("ntfy_url", "http://169.254.169.254/t", "http://lan.example/t"),
            ("ntfy_server", "http://[fe80::1]", "https://ntfy.sh"),
            ("gotify_url", "http://metadata.google.internal",
             "http://192.168.1.5:8080"),
            ("matrix_homeserver", "ftp://matrix.example",
             "https://matrix.example"),
            ("apprise_url", "http://169.254.169.254:8000/notify",
             "apprise://lan.example/notify")):
        cfg = FakeConfig(ntfy_topic="old")
        _loc = post(cfg, f"conn_page=1&ntfy_topic=new&{_f}=" + quote(_bad))
        checks[f"{_f}: a metadata or link-local address is turned down"] = (
            _loc.startswith("/connections?error=")
            and getattr(cfg, _f) == "" and cfg.ntfy_topic == "old")
        post(cfg, f"conn_page=1&{_f}=" + quote(_ok))
        checks[f"{_f}: …and a LAN or public one is saved"] = (
            getattr(cfg, _f) == _ok)
    # A host written with percent escapes is what urllib connects to once
    # it has decoded it, so it gets the same answer as the plain form.
    for _f, _bad in (
            ("webhook_url", "http://169%2e254%2e169%2e254/latest/meta-data/"),
            ("webhook_url", "http://metadata%2egoogle%2einternal/x"),
            ("ntfy_url", "http://169%2e254%2e169%2e254/t"),
            ("gotify_url", "http://metadata%2egoogle%2einternal")):
        cfg = FakeConfig()
        _loc = post(cfg, f"conn_page=1&{_f}=" + quote(_bad))
        checks[f"{_f}: {_bad.split('/')[2]} written with escapes is turned down"] = (
            _loc.startswith("/connections?error=") and getattr(cfg, _f) == "")
    # The same rule as the one the send applies: a trailing dot and an
    # IPv4 address inside an IPv6 one are the same target, so none of
    # these is saved only to be refused at every send.
    for _f, _bad in (
            ("ntfy_url", "http://[::ffff:169.254.169.254]/t"),
            ("ntfy_url", "http://[::ffff:a9fe:a9fe]/t"),
            ("ntfy_server", "http://169.254.169.254./"),
            ("gotify_url", "http://metadata.google.internal./"),
            ("matrix_homeserver", "http://metadata.google.internal./"),
            ("webhook_url", "http://[::ffff:169.254.169.254]/x"),
            ("webhook_url", "http://169.254.169.254./x")):
        cfg = FakeConfig()
        _loc = post(cfg, f"conn_page=1&{_f}=" + quote(_bad))
        checks[f"{_f}: {_bad} is turned down at save time"] = (
            _loc.startswith("/connections?error=") and getattr(cfg, _f) == "")
    # An address that holds the mask without a saved credential behind it
    # is read for its host like any other: the mask is no way past the check.
    for _f, _bad in (("gotify_url", "http://169.254.169.254/?t=" + _ss.MASK),
                     ("ntfy_url", "http://metadata.google.internal/" + _ss.MASK),
                     ("matrix_homeserver",
                      "http://[::ffff:169.254.169.254]/?access_token="
                      + _ss.MASK)):
        cfg = FakeConfig()
        _loc = post(cfg, f"conn_page=1&{_f}=" + quote(_bad))
        checks[f"{_f}: a blocked host with the mask in the address is turned down"] = (
            _loc.startswith("/connections?error=") and getattr(cfg, _f) == "")
    cfg = FakeConfig()
    _loc = post(cfg, "conn_page=1&gotify_url=" + quote("http://lan.example/?t=" + _ss.MASK))
    checks["…and a harmless host with the mask in it is not turned down for its host"] = (
        _loc.startswith("/connections?saved=1"))

    cfg = FakeConfig()
    post(cfg, "conn_page=1&apprise_url=" + quote("pover://user@token/x"))
    checks["apprise_url: its own scheme is no reason to turn it down"] = (
        cfg.apprise_url == "pover://user@token/x")

    # An emptied plain field still clears, exactly like the others.
    post(cfg, "conn_page=1&ntfy_topic=&matrix_room=")
    checks["an emptied plain plugin field is cleared"] = (
        cfg.ntfy_topic == "" and cfg.matrix_room == "")

    # ── the wait before the first unhealthy alert ────────────────
    cfg = FakeConfig()
    post(cfg, "health_alert_delay=15", path="/settings")
    checks["the unhealthy wait is saved"] = (
        cfg.health_alert_delay == 15 and cfg.saves == 1)
    post(cfg, "health_alert_delay=junk", path="/settings")
    checks["…junk keeps the saved one"] = cfg.health_alert_delay == 15
    post(cfg, "health_alert_delay=999999", path="/settings")
    checks["…and it is held to a day"] = cfg.health_alert_delay == 1440
    post(cfg, "health_alert_delay=0", path="/settings")
    checks["…0 is a value, not an empty field"] = cfg.health_alert_delay == 0

    # ── the heartbeat (Settings, Monitoring) ─────────────────────
    cfg = FakeConfig()
    loc = post(cfg, "heartbeat_url=" + quote(" https://hc.example/ping/a ")
               + "&heartbeat_interval=120", path="/settings")
    checks["a heartbeat URL and interval are saved"] = (
        loc.startswith("/settings?saved=1") and cfg.saves == 1
        and cfg.heartbeat_url == "https://hc.example/ping/a"
        and cfg.heartbeat_interval == 120)
    post(cfg, "heartbeat_url=&heartbeat_interval=abc", path="/settings")
    checks["an empty heartbeat URL keeps the saved one, a junk interval too"] = (
        cfg.heartbeat_url == "https://hc.example/ping/a"
        and cfg.heartbeat_interval == 120)
    post(cfg, "heartbeat_url=&heartbeat_url_clear=on", path="/settings")
    checks["…and its box clears it"] = cfg.heartbeat_url == ""
    for bad in ("ftp://hc.example/a", "hc.example/a", "https:///a",
                "http://169.254.169.254/latest/meta-data/",
                "http://metadata.google.internal/x"):
        cfg = FakeConfig(heartbeat_url="https://old.example/p")
        loc = post(cfg, "heartbeat_url=" + quote(bad)
                   + "&heartbeat_interval=90", path="/settings")
        checks[f"heartbeat URL {bad} is turned down, nothing is saved"] = (
            loc.startswith("/settings?error=Heartbeat")
            and cfg.heartbeat_url == "https://old.example/p"
            and cfg.heartbeat_interval == 60 and cfg.saves == 0)
    cfg = FakeConfig()
    post(cfg, "heartbeat_url=" + quote("http://192.168.1.5:3001/api/push/x"),
         path="/settings")
    checks["…and a LAN monitor is saved"] = (
        cfg.heartbeat_url == "http://192.168.1.5:3001/api/push/x")

    # ── the per-channel switches ─────────────────────────────────
    # A switch is only rendered for a channel that is complete, so an
    # incomplete one is absent from the form. Reading absence as "off"
    # there would switch a channel off at the very moment it became
    # usable — hence the `_shown` marker, and both directions checked.
    cfg = FakeConfig()
    post(cfg, "conn_page=1&channel_smtp_enabled_shown=1")
    checks["an unticked switch that WAS shown turns the channel off"] = (
        cfg.channel_smtp_enabled is False)
    checks["…and the others are untouched"] = (
        cfg.channel_ntfy_enabled is True)

    cfg = FakeConfig(channel_smtp_enabled=False)
    post(cfg, "conn_page=1&channel_smtp_enabled_shown=1"
              "&channel_smtp_enabled=on")
    checks["ticking it turns the channel back on"] = (
        cfg.channel_smtp_enabled is True)

    cfg = FakeConfig()
    post(cfg, "conn_page=1&smtp_host=x")
    checks["a switch that was never shown is left alone"] = (
        cfg.channel_smtp_enabled is True)

    # ── the bot is restarted only when its own fields change ─────
    calls = []

    def restart():
        calls.append(1)
        return True, "", ""

    cfg = FakeConfig(discord_bot_token="T", discord_app_id="1",
                     discord_guild_id="2")
    loc = post(cfg, "cleanup_grace_hours=48", restart=restart,
               path="/settings")
    checks["saving another tab does not restart the bot"] = not calls
    checks["…and says nothing about Discord"] = "discord=" not in loc

    loc = post(cfg, "discord_guild_id=3&discord_app_id=1", restart=restart)
    checks["changing the server id restarts the bot"] = len(calls) == 1
    checks["a clean start is reported"] = "discord=ok" in loc

    # Re-submitting the identical values is not a change.
    loc = post(cfg, "discord_guild_id=3&discord_app_id=1", restart=restart)
    checks["re-saving the same values does not restart it"] = len(calls) == 1

    # ── a failure reaches the page, with the reason ──────────────
    def reject():
        return False, "token", 'HTTP 401: {"message": "401: Unauthorized"}'

    cfg = FakeConfig(discord_app_id="1", discord_guild_id="2")
    loc = post(cfg, "discord_bot_token=bad&discord_app_id=1"
                    "&discord_guild_id=2", restart=reject)
    checks["a rejected token is reported as such"] = "discord=token" in loc
    checks["…with what Discord actually said"] = "401" in loc
    checks["…and the value is still saved, so it can be corrected"] = (
        cfg.discord_bot_token == "bad")
    checks["the reason is URL-encoded, not raw"] = (
        " " not in loc and '"' not in loc)

    # No callback at all (a handler built outside main): say so rather
    # than silently doing nothing.
    cfg = FakeConfig()
    loc = post(cfg, "discord_bot_token=x&discord_app_id=1")
    checks["with no restart hook the page asks for a restart"] = (
        "discord=restart_needed" in loc)

    failed = [k for k, v in checks.items() if not v]
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'} {k}")
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
