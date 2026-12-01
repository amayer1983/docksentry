#!/usr/bin/env python3
"""A fresh instance is claimed with the setup code from its start log.

An instance nobody has set up yet has no password. Its start prints a
setup code, and until a password is set or "no password" is ticked
every change through the Web UI asks for it (test_setup_code_gate
drives every route). The code is only in the container's log.

What holds:

  * the start of an unclaimed instance prints the code, once, and the
    code is new at every start; an instance with a password, a locked
    one or one open by choice prints none;
  * the wizard without the code, or with a wrong one, sets nothing and
    sends the person back to the wizard with the reason; with it, the
    password is set (or the tick stored) as before. Case, spaces and the
    dash do not matter;
  * a wrong code is a failed sign-in: five of them pause the address,
    and in the pause even the right code waits; an empty one is not
    counted;
  * Settings: a first password needs the code, and so does any other
    save there;
  * the Web import needs it for every bundle, whatever it brings,
    an empty list of allowed Discord users included;
  * Connections: changing the Discord bot's token, application, server
    or allowed users needs it, and so does any other save there, the
    Telegram allow-list included;
  * once a password is set, or the instance is open by choice, nothing
    asks for the code;
  * the wizard, Settings and Connections show a field for the code
    while it is needed, and never the code itself (Connections next to
    its one Save); the wizard's first step does not let the person on
    with the field empty; the import and the channel test in the
    browser send the field along;
  * only ASCII letters are folded for the comparison, so a letter that
    upper-cases to an ASCII one is not taken for it.

Driven through the real handler (`webprobe`), a real Config on a
throwaway data directory, the real `WebUI.start` for the log.
"""

import contextlib
import io
import json
import os
import re
import sys
import types
from urllib.parse import unquote, urlencode

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import webprobe as w  # noqa: E402
import web_ui  # noqa: E402
import webauth  # noqa: E402

# The half second after a failed sign-in is real time; the count is what
# is checked here, not the wait.
web_ui.FAILED_SIGNIN_DELAY = 0.0

APP_JS = os.path.join(os.path.dirname(__file__), "..", "app", "static",
                      "app.js")
EN = w.lang("en")
WRONG = EN.get("web_setup_code_wrong", "\0missing")
# The reason as the wizard shows it after a refusal. The same sentence
# also sits hidden in the field's own message for the first step, so the
# error line is what tells the two apart.
WRONG_LINE = '<p class="login-error">' + web_ui._e(WRONG) + "</p>"

checks = {}


def code_of(cfg):
    fn = getattr(web_ui, "setup_code", None)
    return fn(cfg) if fn else "\0no setup_code"


def startup_log(cfg, port=8765):
    class _Server:
        def __init__(self, *a, **k):
            pass

        def serve_forever(self):
            pass

    real = web_ui._QuietHTTPServer
    web_ui._QuietHTTPServer = _Server
    out = io.StringIO()
    try:
        ui = web_ui.WebUI(cfg, checker=None,
                          bot=types.SimpleNamespace(t=None), store=None,
                          port=port)
        with contextlib.redirect_stdout(out):
            ui.start()
    except Exception as e:                                  # noqa: BLE001
        return f"RAISED {type(e).__name__}: {e}"
    finally:
        web_ui._QuietHTTPServer = real
    return out.getvalue()


CODE_RE = re.compile(r"\b[A-Z2-9]{4}-[A-Z2-9]{4}\b")


def codes_in(log):
    return CODE_RE.findall(log)


def settings_file(cfg):
    try:
        with open(cfg.settings_file, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def wizard(inst, code=None, pw="owner-pw", tick=False, addr="10.0.0.1"):
    fields = [("web_username", "admin")]
    if code is not None:
        fields.append(("setup_code", code))
    if tick:
        fields.append(("no_password", "1"))
    else:
        fields += [("web_password", pw), ("web_password_confirm", pw)]
    fields += [("language", "en"), ("cron_schedule", "0 18 * * *"),
               ("auto_mode", "manual")]
    return inst.post_form("/api/wizard", fields, addr=addr)


def unclaimed():
    return w.Instance(w.real_config(saved_once=False))


def has_password(cfg):
    return bool(getattr(cfg, "web_password", "") or "")


# ── the start log ────────────────────────────────────────────────────
inst = unclaimed()
log = startup_log(inst.cfg)
found = codes_in(log)
checks["an unclaimed instance prints a setup code at the start, once"] = (
    len(found) == 1)
checks["…and it is the code the wizard asks for"] = (
    found == [code_of(inst.cfg)])
checks["…in a line that says what it is for"] = any(
    "setup code" in ln.lower() and "wizard" in ln.lower()
    for ln in log.splitlines() if found and found[0] in ln)
if len(found) != 1:
    print(f"      → start printed: {log!r}")
starts = {code_of(w.real_config(saved_once=False)) for _ in range(12)}
checks["every start has a code of its own"] = len(starts) == 12
checks["a start with a password prints none"] = (
    codes_in(startup_log(w.real_config(password="hunter2"))) == [])
checks["a locked start prints none"] = (
    codes_in(startup_log(w.real_config(saved_once=True))) == [])
_inst = unclaimed()
wizard(_inst, tick=True, code=code_of(_inst.cfg))
_log = startup_log(_inst.cfg)
checks["a start that is open by choice prints none"] = (
    web_ui.open_by_choice(_inst.cfg) and "as chosen in the setup wizard"
    in _log and codes_in(_log) == [])

# ── the wizard ───────────────────────────────────────────────────────
inst = unclaimed()
r = wizard(inst)
checks["the wizard without the code sets no password"] = (
    not has_password(inst.cfg) and not settings_file(inst.cfg)
    and not inst.cfg.web_setup_done)
checks["…and sends the person back to the wizard with the reason"] = (
    r.status == 303 and r.headers.get("location", "").startswith("/setup?"))
page = inst.request("GET", r.headers.get("location", "/setup"))
checks["…where the reason is said in the configured language"] = (
    page.status == 200 and WRONG_LINE in page.text)
r = wizard(inst, code="ABCD-EFGH" if code_of(inst.cfg) != "ABCD-EFGH"
           else "HGFE-DCBA")
checks["a wrong code sets no password either"] = (
    r.status == 303 and r.headers.get("location", "").startswith("/setup?")
    and not has_password(inst.cfg) and not settings_file(inst.cfg))
r = wizard(inst, code=code_of(inst.cfg))
checks["the right code sets the password and finishes setup"] = (
    r.status == 303 and r.headers.get("location") == "/?saved=1"
    and has_password(inst.cfg) and inst.cfg.web_setup_done
    and settings_file(inst.cfg).get("web_password"))
checks["…and the password is what signs in afterwards"] = (
    inst.basic_get("admin", "owner-pw", path="/favicon.ico").status == 200
    and inst.basic_get("admin", "nope", path="/favicon.ico").status == 401)

inst = unclaimed()
messy = " " + code_of(inst.cfg).lower().replace("-", " ") + " "
r = wizard(inst, code=messy)
checks["case, spaces and the dash do not matter"] = (
    r.headers.get("location") == "/?saved=1" and has_password(inst.cfg))

inst = unclaimed()
r = wizard(inst, code="ÄÖÜ-ßäöü")
checks["a code with letters outside ASCII is refused, not a crash"] = (
    r.status == 303 and r.headers.get("location", "").startswith("/setup?")
    and not has_password(inst.cfg))

inst = unclaimed()
r = wizard(inst, tick=True)
checks["the \"no password\" tick without the code is refused too"] = (
    r.headers.get("location", "").startswith("/setup?")
    and not getattr(inst.cfg, "web_auth_disabled", False)
    and not settings_file(inst.cfg))
r = wizard(inst, tick=True, code=code_of(inst.cfg))
checks["…and with it the instance is open by choice"] = (
    r.headers.get("location") == "/?saved=1"
    and settings_file(inst.cfg).get("web_auth_disabled") is True
    and inst.request("GET", "/favicon.ico").status == 200)
r = wizard(inst, pw="later-pw")
checks["open by choice, a password needs no code any more"] = (
    r.headers.get("location") == "/?saved=1" and has_password(inst.cfg))

inst = w.Instance(w.real_config(password="hunter2", saved_once=False))
r = inst.post_form("/api/wizard",
                   [("web_username", "admin"), ("language", "de"),
                    ("auto_mode", "manual"), ("web_password", "env-pw2"),
                    ("web_password_confirm", "env-pw2")],
                   headers=w.basic("admin", "hunter2"))
checks["with WEB_PASSWORD set, the wizard asks for no code"] = (
    r.headers.get("location") == "/?saved=1")

# ── counting ─────────────────────────────────────────────────────────
def other_than(code):
    return "ABCD-EFGH" if code != "ABCD-EFGH" else "HGFE-DCBA"


inst = unclaimed()
right = code_of(inst.cfg)
for _ in range(5):
    wizard(inst, code=other_than(right), addr="10.0.0.7")
r = wizard(inst, code=right, addr="10.0.0.7")
checks["five wrong codes pause the address: the right one waits"] = (
    not has_password(inst.cfg)
    and r.headers.get("location", "").startswith("/setup?"))
page = inst.request("GET", r.headers.get("location", "/setup"),
                    addr="10.0.0.7")
_paused = EN.get("web_login_paused", "\0").split("{")[0].strip()
checks["…and the wizard says it is a pause"] = (
    bool(_paused) and web_ui._e(_paused) in page.text
    and WRONG_LINE not in page.text)
r = wizard(inst, code=right, addr="10.0.0.8")
checks["…for that address only"] = (
    r.headers.get("location") == "/?saved=1" and has_password(inst.cfg))

inst = unclaimed()
for _ in range(8):
    wizard(inst, code="", addr="10.0.0.9")
r = wizard(inst, code=code_of(inst.cfg), addr="10.0.0.9")
checks["an empty code is not counted"] = (
    r.headers.get("location") == "/?saved=1")

# Four wrong, then the right one: had it not cleared the count, the
# next failed sign-in from there would be the fifth and start a pause.
inst = unclaimed()
for _ in range(4):
    wizard(inst, code=other_than(code_of(inst.cfg)), addr="10.0.0.10")
r = wizard(inst, code=code_of(inst.cfg), addr="10.0.0.10")
inst.basic_get("admin", "not-it", addr="10.0.0.10", path="/favicon.ico")
checks["the right code clears the count"] = (
    r.headers.get("location") == "/?saved=1" and inst.guard is not None
    and not inst.guard.wait("10.0.0.10"))
inst = unclaimed()
for _ in range(4):
    wizard(inst, code=other_than(code_of(inst.cfg)), addr="10.0.0.11")
inst.cfg.web_password = webauth.hash_password("x")
inst.basic_get("admin", "not-it", addr="10.0.0.11", path="/favicon.ico")
checks["…while four wrong ones and one more failure do pause"] = (
    inst.guard is not None and bool(inst.guard.wait("10.0.0.11")))

# ── Settings ─────────────────────────────────────────────────────────
inst = unclaimed()
inst.cfg.web_setup_done = True        # env-configured, never saved
r = inst.post_form("/settings", [("web_password", "mine")])
checks["Settings: a first password without the code is refused"] = (
    r.status == 303 and "/settings?error=" in r.headers.get("location", "")
    and not has_password(inst.cfg) and not settings_file(inst.cfg))
r = inst.post_form("/settings", [("web_password", "mine"),
                                 ("setup_code", code_of(inst.cfg))])
checks["…with it the password is set"] = (
    r.status == 303 and "error" not in r.headers.get("location", "")
    and has_password(inst.cfg)
    and inst.basic_get("x", "mine", path="/favicon.ico").status == 200)
inst = unclaimed()
inst.cfg.web_setup_done = True
r = inst.post_form("/settings", [("language", "de")])
checks["…and so does a save that sets no password"] = (
    r.status == 303 and "/settings?error=" in r.headers.get("location", "")
    and inst.cfg.language != "de" and not settings_file(inst.cfg))
r = inst.post_form("/settings", [("language", "de"),
                                 ("setup_code", code_of(inst.cfg))])
checks["…which with the code is saved as before"] = (
    r.status == 303 and "error" not in r.headers.get("location", "")
    and settings_file(inst.cfg).get("language") == "de")

# ── the Web import ───────────────────────────────────────────────────
def bundle(**settings):
    return json.dumps({"schema_version": 1, "docksentry_version": "x",
                       "settings": settings}).encode()


def import_(inst, data, code=None):
    hdrs = {"Content-Type": "application/json"}
    if code is not None:
        hdrs["X-Setup-Code"] = code
    return inst.request("POST", "/api/backup_import", headers=hdrs,
                        body=data)


_hash = webauth.hash_password("from-backup")
inst = unclaimed()
r = import_(inst, bundle(web_password=_hash, language="de"))
checks["import: a bundle with a password needs the code"] = (
    r.status == 403 and not has_password(inst.cfg)
    and inst.cfg.language != "de" and not settings_file(inst.cfg))
try:
    _err = json.loads(r.text).get("error", "")
except ValueError:
    _err = ""
checks["…and says why, in the configured language"] = _err == WRONG
r = import_(inst, bundle(web_password=_hash, language="de"),
            code=code_of(inst.cfg))
checks["…with it the bundle is restored, password and all"] = (
    r.status == 200 and has_password(inst.cfg)
    and inst.basic_get("x", "from-backup", path="/favicon.ico").status == 200)
inst = unclaimed()
r = import_(inst, bundle(web_auth_disabled=True))
checks["import: the \"no password\" choice needs it too"] = (
    r.status == 403 and not settings_file(inst.cfg).get("web_auth_disabled"))
inst = unclaimed()
r = import_(inst, bundle(language="de"))
checks["import: a bundle with neither needs it as well"] = (
    r.status == 403 and inst.cfg.language != "de"
    and not settings_file(inst.cfg))
inst = unclaimed()
inst.cfg.discord_allowed_users = ["111"]
r = import_(inst, bundle(discord_allowed_users=[]))
checks["…and one that empties who may command the Discord bot"] = (
    r.status == 403 and inst.cfg.discord_allowed_users == ["111"])
# With the code, a bundle that also brings a password: one without would
# leave the first run locked, and is turned away (test_backup_secrets).
r = import_(inst, bundle(language="de", web_password=_hash),
            code=code_of(inst.cfg))
checks["…which with the code is restored as before"] = (
    r.status == 200 and inst.cfg.language == "de")
inst = unclaimed()
r = import_(inst, bundle(discord_bot_token="OTHER.TOKEN",
                         discord_allowed_users=["999"]))
checks["import: a bundle with Discord bot credentials needs the code"] = (
    r.status == 403 and not inst.cfg.discord_bot_token
    and not inst.cfg.discord_allowed_users and not settings_file(inst.cfg))
inst = unclaimed()
r = import_(inst, bundle(discord_allowed_users=["999"]))
checks["…and so does one with only who may command the bot"] = (
    r.status == 403 and not inst.cfg.discord_allowed_users)
inst = unclaimed()
r = import_(inst, bundle(discord_guild_id="4242"))
checks["…or only the server it answers in"] = (
    r.status == 403 and not inst.cfg.discord_guild_id)
r = import_(inst, bundle(discord_bot_token="OWNER.TOKEN",
                         discord_allowed_users=["111"], web_password=_hash),
            code=code_of(inst.cfg))
checks["…with the code the bundle brings them"] = (
    r.status == 200 and inst.cfg.discord_bot_token == "OWNER.TOKEN"
    and inst.cfg.discord_allowed_users == ["111"])


# ── the Discord bot under Connections ────────────────────────────────
# The bot takes commands from Discord, not from the Web UI, so whoever
# gives it a token and a list of allowed users reaches the instance
# past any password set later — a backup sent to the bot brings one.
# On a first run that is a claim, and it asks for the code.
def with_restarts(inst):
    """`inst` with a Discord restart that records the token it saw."""
    seen = []
    inst.cls = web_ui.create_handler(
        inst.cfg, checker=None,
        bot=types.SimpleNamespace(t=None, enabled=False), store=None,
        restart_discord=lambda *_a, **_k: (
            seen.append(inst.cfg.discord_bot_token) or (True, "", "")))
    inst.guard = getattr(inst.cls, "signin_guard", None)
    if inst.guard is not None:
        inst.guard._now = lambda: inst.clock[0]
    return inst, seen


BOT = [("conn_page", "1"), ("bot_label", "lab"),
       ("discord_bot_token", "OTHER.TOKEN"), ("discord_app_id", "123"),
       ("discord_guild_id", ""), ("discord_allowed_users", "999")]


def conn_error(r):
    loc = r.headers.get("location", "")
    return (unquote(loc[len("/connections?error="):])
            if loc.startswith("/connections?error=") else "")


inst, seen = with_restarts(unclaimed())
r = inst.post_form("/connections", BOT)
checks["Connections: Discord bot credentials on a first run need the code"] = (
    r.status == 303 and conn_error(r) == WRONG and not seen
    and not inst.cfg.discord_bot_token and not inst.cfg.discord_allowed_users
    and inst.cfg.bot_label != "lab" and not settings_file(inst.cfg)
    and web_ui.needs_setup_code(inst.cfg))
r = inst.post_form("/connections", BOT + [("setup_code", "ABCD-EFGH")])
checks["…a wrong one is refused as well, and counted"] = (
    r.status == 303 and conn_error(r) == WRONG and not seen
    and not inst.cfg.discord_bot_token
    and [e for e in inst.audit.entries
         if e["action"] == "/login" and e["target"] == "failed"
         and e["actor"] == "setup code"] != [])
r = inst.post_form("/connections",
                   [("discord_allowed_users", "999")])
checks["…and so is only who may command the bot"] = (
    conn_error(r) == WRONG and not inst.cfg.discord_allowed_users)
r = inst.post_form("/connections", [("discord_guild_id", "4242")])
checks["…or only the server it answers in, here too"] = (
    conn_error(r) == WRONG and not inst.cfg.discord_guild_id)
r = inst.post_form("/connections",
                   BOT + [("setup_code", code_of(inst.cfg).lower())])
checks["…with the code they are saved and the bot is started on them"] = (
    r.status == 303
    and r.headers.get("location", "").startswith("/connections?saved=1")
    and seen == ["OTHER.TOKEN"] and inst.cfg.discord_allowed_users == ["999"]
    and settings_file(inst.cfg).get("discord_bot_token") == "OTHER.TOKEN")
inst, seen = with_restarts(unclaimed())
r = inst.post_form("/connections", [
    ("conn_page", "1"), ("bot_label", "lab"), ("discord_bot_token", ""),
    ("discord_app_id", ""), ("discord_guild_id", ""),
    ("discord_allowed_users", "")])
checks["…and so does a save there that leaves the bot alone"] = (
    r.status == 303 and conn_error(r) == WRONG
    and inst.cfg.bot_label != "lab" and not seen)
r = inst.post_form("/connections", [
    ("conn_page", "1"), ("telegram_allowed_users", "111, 666")])
checks["…the Telegram allow-list among them"] = (
    conn_error(r) == WRONG and not inst.cfg.telegram_allowed_users
    and not settings_file(inst.cfg))
r = inst.post_form("/connections", [
    ("conn_page", "1"), ("bot_label", "lab"),
    ("setup_code", code_of(inst.cfg))])
checks["…which with the code is saved on Connections as before"] = (
    r.status == 303 and r.headers.get("location") == "/connections?saved=1"
    and inst.cfg.bot_label == "lab" and not seen)
inst, seen = with_restarts(w.Instance(w.real_config(password="hunter2")))
r = inst.post_form("/connections", BOT, headers=w.basic("x", "hunter2"))
checks["…and with a password set, nothing there asks for it"] = (
    r.status == 303 and seen == ["OTHER.TOKEN"]
    and "error" not in r.headers.get("location", ""))

# ── the pages ────────────────────────────────────────────────────────
def page_html(inst, method, path):
    h = inst.cls.__new__(inst.cls)
    out = {}
    h._send_html = lambda html, status=200: out.update(html=html)
    h._render_page = lambda content, active=None, **_k: content
    h._windows_html = lambda t: ""
    h._maint_mode_html = lambda t: ""
    h.headers = {}
    h.path = path
    try:
        getattr(h, method)()
    except Exception as e:                                  # noqa: BLE001
        return f"RAISED {type(e).__name__}: {e}"
    return out.get("html", "")


FIELD = 'name="setup_code"'
inst = unclaimed()
html = page_html(inst, "_page_setup", "/setup")
checks["the wizard has a field for the code while it is needed"] = (
    FIELD in html and html.find(FIELD) < html.find('name="web_password"'))
checks["…with its label in the configured language"] = (
    web_ui._e(EN.get("web_setup_code_label", "\0")) in html)
checks["…and never the code itself"] = code_of(inst.cfg) not in html
# The first step is the gate in the browser: with the field empty the
# person is told so there, instead of filling in five steps and losing
# them to the refusal at the end.
_gate = html[html.find("function passwordStepOK"):]
_gate = _gate[:_gate.find("\n    }")]
checks["…and the wizard's first step does not go on with it empty"] = (
    re.search(r"if \(code && !code\.value\.trim\(\)\) \{ "
              r"codeMsg\.style\.display = 'block'; code\.focus\(\); "
              r"return false; \}", _gate) is not None
    and _gate.find("code.value") < _gate.find("return true")
    and "const code = document.getElementById('setup-code');" in html
    and re.search(r'<p [^>]*id="wiz-code-msg"[^>]*display:none[^>]*>'
                  + re.escape(web_ui._e(WRONG)) + "</p>", html)
    is not None)
inst.cfg.web_setup_done = True
html = page_html(inst, "_page_settings", "/settings")
checks["Settings has the field as well"] = (
    FIELD in html and 'form="settings-form"' in
    html[html.rfind("<input", 0, html.find(FIELD)):][:300])
checks["…and never the code itself, there either"] = (
    code_of(inst.cfg) not in html)
html = page_html(w.Instance(w.real_config(password="hunter2")),
                 "_page_settings", "/settings")
checks["…and not once a password is set"] = (
    "<input" in html and FIELD not in html)
inst = unclaimed()
html = page_html(inst, "_page_connections", "/connections")
_at = html.find(FIELD)
_save = html.find('<button type="submit" class="btn" form="conn-form">')
checks["Connections has the field next to its one Save"] = (
    _at > html.find('name="discord_allowed_users"') > 0
    and html.count(FIELD) == 1
    and html.rfind("<!-- One Save for the whole page", 0, _at) > 0
    and 0 < _save - _at < 1200
    and 'form="conn-form"' in html[html.rfind("<input", 0, _at):][:300]
    and code_of(inst.cfg) not in html)
html = page_html(w.Instance(w.real_config(password="hunter2")),
                 "_page_connections", "/connections")
checks["…and not once a password is set, there either"] = (
    'name="discord_allowed_users"' in html and FIELD not in html)
html = page_html(w.Instance(w.real_config(password="hunter2",
                                          saved_once=False)),
                 "_page_setup", "/setup")
checks["…nor in a wizard behind WEB_PASSWORD"] = (
    "<input" in html and FIELD not in html)

# The browser's import: the code field goes along as X-Setup-Code.
with open(APP_JS, encoding="utf-8") as f:
    js = f.read()
js = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
js = "\n".join(ln.split("//", 1)[0] if "://" not in ln else ln
               for ln in js.splitlines())
def js_fn(name):
    body = js[js.find("function " + name + "("):]
    return body[:body.find("\nfunction ")] if body else ""


_helper = js_fn("dsSetupCode")
checks["the browser has one helper that adds the code field as a header"] = (
    "var code = document.getElementById('setup-code');" in _helper
    and re.search(r"if \(code && code\.value\) headers\['X-Setup-Code'\] "
                  r"= code\.value;", _helper) is not None
    and "return headers;" in _helper)
_fn = js_fn("dsBackupImport")
checks["the browser's import sends the code field along"] = (
    re.search(r"var opts = \{ method: 'POST', body: fd, "
              r"headers: dsSetupCode\(\{\}\) \};", _fn) is not None
    and re.search(r"fetch\('/api/backup_import',\s*opts\)", _fn)
    is not None)
_fn = js_fn("dsTestChannel")
checks["…and so does the channel test"] = (
    re.search(r"headers: dsSetupCode\(\{'Content-Type': "
              r"'application/x-www-form-urlencoded'\}\),", _fn) is not None
    and "fetch('/api/test_channel'" in _fn)

# Only ASCII is folded. `str.upper()` turns U+017F (long s) into "S".
_ns = types.SimpleNamespace(_setup_code="SSKT-ABCD")
checks["the comparison folds only ASCII letters"] = (
    web_ui.setup_code_matches(_ns, "sskt-abcd") is True
    and web_ui.setup_code_matches(_ns, "\u017f\u017fkt-abcd") is False
    and web_ui.setup_code_matches(_ns, "SSKT-ABCD") is True)

sys.exit(w.report(checks))
