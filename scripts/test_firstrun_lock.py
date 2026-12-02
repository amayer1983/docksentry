#!/usr/bin/env python3
"""A save that is not the setup wizard leaves an unclaimed instance open.

Measured on 4eaee6d with the real handler, a real `Config` on a fresh
data directory and the Web UI on, no password and no "no password"
tick: any save that is not the wizard locked the instance. That was
Telegram and Discord `/debug` and `/lang`, `POST /settings` and
`POST /api/ui_mode` with the setup code. The save wrote
`.settings_seen`, the lock reads that as "configured before, password
lost", and every page answered 401 from then on, after a restart too.
It has been like that since 2.19.0
(probe: scratchpad/probes/firstrun_lock.py).

The rule now: an instance counts as set up once a password or the
explicit "no password" choice has been saved, by the wizard, an import,
or Settings. Any other save writes its setting and leaves that state as
it was. The setup code keeps asking and nothing locks.

What holds:

  * each of the six saves above is written, and afterwards the Web UI
    is not locked and still asks for the setup code, after a restart
    too;
  * the other direction: after the wizard with a password, or with the
    tick, everything behaves as before. A lost settings.json locks
    such an instance, and a later chat save does not open it again.
    The same goes for a pre-3.0 data directory that lost its
    settings.json, and for a damaged one;
  * an instance that never saved a password or the choice and then
    loses its settings.json is not locked: nothing was lost that the
    lock would protect;
  * a pre-3.0 instance stuck in that lock (a settings.json without a
    password and without the choice, which is what 2.19.x's wizard tick
    and any of the saves above left behind) gets out with the code: the
    start shows it, the wizard takes it, and the password holds after a
    restart;
  * a pre-3.0 settings.json with a password counts as set up, so losing
    the file later still locks;
  * the advice the lock gives, "set WEB_PASSWORD, restart, sign in with
    it", is measured in every lock state above: it signs in;
  * the advice for a forgotten password, measured: a password saved in
    the UI beats WEB_PASSWORD (WEB_PASSWORD alone does not sign in),
    and removing `web_password` from settings.json, then WEB_PASSWORD
    and a restart, does. docs/web-ui.md says exactly that;
  * a settings.json with `"web_password": ""` (older versions wrote
    every key) beats WEB_PASSWORD as well. Pinned here as measured,
    not changed in this beta.

Restarts are a fresh `Config.from_env()` on the same data directory.
The telegram and Discord commands run their real methods with a
stand-in `self` that carries the config and records what is sent.
"""

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import webprobe as w  # noqa: E402
import config as _config_mod  # noqa: E402
import web_ui  # noqa: E402
import webauth  # noqa: E402

web_ui.FAILED_SIGNIN_DELAY = 0.0
EN = w.lang("en")
HINT = EN.get("web_locked_no_password", "\0missing hint")
DOCS = os.path.join(HERE, "..", "docs", "web-ui.md")
_ENV = ("DATA_DIR", "WEB_PASSWORD", "WEB_USERNAME", "LANGUAGE")
checks = {}


def boot(work, password=None, log=None, username=None):
    """One start on `work`: a fresh Config from the environment."""
    keep = {k: os.environ.get(k) for k in _ENV}
    for k in _ENV:
        os.environ.pop(k, None)
    os.environ["DATA_DIR"] = work
    if password:
        os.environ["WEB_PASSWORD"] = password
    if username:
        os.environ["WEB_USERNAME"] = username
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            return _config_mod.Config.from_env()
    finally:
        if log is not None:
            log.append(out.getvalue())
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def fresh():
    work = tempfile.mkdtemp(prefix="ds-firstrun-")
    return work, boot(work)


def is_open(cfg):
    """Not locked, the setup code still asks, and /setup answers."""
    r = w.Instance(cfg).request("GET", "/setup")
    return (not web_ui.locked_without_password(cfg)
            and web_ui.needs_setup_code(cfg) and r.status == 200)


def is_locked(cfg):
    r = w.Instance(cfg).request("GET", "/setup")
    return (web_ui.locked_without_password(cfg) and r.status == 401
            and web_ui._e(HINT) in r.text)


def settings_of(work):
    try:
        with open(os.path.join(work, "settings.json"),
                  encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def lose_settings(work):
    try:
        os.remove(os.path.join(work, "settings.json"))
    except OSError:
        pass


def signs_in(cfg, pw, user=""):
    r = w.Instance(cfg).login(user, pw)
    return (r.status in (302, 303)
            and r.headers.get("set-cookie", "").startswith(
                web_ui.SESSION_COOKIE + "="))


def quiet(fn, *a):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a)


# ── the saves that are not the wizard ────────────────────────────────
def tg_self(cfg, sent):
    return types.SimpleNamespace(
        config=cfg, t=lambda k, **kw: k,
        send_message=lambda m, **k: sent.append(m))


def via_tg_debug(cfg):
    import telegram_bot
    quiet(telegram_bot.TelegramBot._cmd_debug, tg_self(cfg, []),
          "/debug on", None, None, 1)


def via_tg_lang(cfg):
    import telegram_bot
    quiet(telegram_bot.TelegramBot._cmd_lang, tg_self(cfg, []),
          "/lang de", None, None, 1)


def via_dc_debug(cfg):
    import discord_bot
    quiet(discord_bot.DiscordBot._cmd_debug,
          types.SimpleNamespace(config=cfg, t=lambda k, **kw: k))


def via_dc_lang(cfg):
    import discord_bot
    quiet(discord_bot.DiscordBot._cmd_lang,
          types.SimpleNamespace(config=cfg, t=lambda k, **kw: k),
          {"code": "fr"})


def via_settings(cfg):
    w.Instance(cfg).post_form(
        "/settings", [("language", "de"),
                      ("setup_code", web_ui.setup_code(cfg))])


UI_MODE = {}


def via_ui_mode(cfg):
    # The opposite of what a fresh instance has, so the save is a change.
    UI_MODE["want"] = ("simple" if getattr(cfg, "ui_mode", "") != "simple"
                       else "advanced")
    w.Instance(cfg).post_form(
        "/api/ui_mode", [("mode", UI_MODE["want"]),
                         ("setup_code", web_ui.setup_code(cfg))])


WAYS = [
    ("Telegram /debug on", via_tg_debug, lambda c: c.debug is True),
    ("Telegram /lang de", via_tg_lang, lambda c: c.language == "de"),
    ("Discord /debug", via_dc_debug, lambda c: c.debug is True),
    ("Discord /lang fr", via_dc_lang, lambda c: c.language == "fr"),
    ("POST /settings with the code", via_settings,
     lambda c: c.language == "de"),
    ("POST /api/ui_mode with the code", via_ui_mode,
     lambda c: c.ui_mode == UI_MODE.get("want")),
]

for name, act, saved in WAYS:
    work, cfg = fresh()
    act(cfg)
    checks[f"{name}: the setting is saved (it holds after a restart)"] = (
        saved(boot(work)))
    checks[f"{name}: afterwards the Web UI is not locked and the setup "
           f"code still asks"] = is_open(cfg)
    checks[f"{name}: …after a restart too"] = is_open(boot(work))


# ── the other direction: a wizard that set something up ──────────────
def wizard(cfg, password=None):
    fields = [("web_username", ""), ("setup_code", web_ui.setup_code(cfg)),
              ("language", "en"), ("cron_schedule", "0 18 * * *"),
              ("auto_mode", "manual")]
    if password:
        fields += [("web_password", password),
                   ("web_password_confirm", password)]
    else:
        fields += [("no_password", "1")]
    return w.Instance(cfg).post_form("/api/wizard", fields)


work, cfg = fresh()
r = wizard(cfg, "hunter2")
c2 = boot(work)
checks["wizard with a password: saved, signs in, no setup code asked"] = (
    r.status == 303 and signs_in(c2, "hunter2")
    and not web_ui.needs_setup_code(c2))
via_tg_debug(c2)
c3 = boot(work)
checks["wizard with a password, then /debug: the password still holds"] = (
    signs_in(c3, "hunter2") and c3.debug is True)
lose_settings(work)
pw_lost = work
checks["wizard with a password, settings.json lost: locked"] = (
    is_locked(boot(work)))
via_tg_debug(boot(work))
checks["…and a /debug on the locked instance keeps it locked, after a "
       "restart"] = is_locked(boot(work))
checks["…the lock's advice, WEB_PASSWORD and a restart, signs in"] = (
    signs_in(boot(work, password="envpw"), "envpw"))

work, cfg = fresh()
r = wizard(cfg)
c2 = boot(work)
checks["wizard with the tick: open by choice, no setup code asked"] = (
    r.status == 303 and web_ui.open_by_choice(c2)
    and not web_ui.needs_setup_code(c2)
    and not web_ui.locked_without_password(c2))
via_dc_lang(c2)
c3 = boot(work)
checks["wizard with the tick, then Discord /lang: still open by "
       "choice"] = web_ui.open_by_choice(c3) and c3.language == "fr"
lose_settings(work)
checks["wizard with the tick, settings.json lost: locked"] = (
    is_locked(boot(work)))
checks["…WEB_PASSWORD and a restart signs in (tick, file lost)"] = (
    signs_in(boot(work, password="envpw"), "envpw"))

# A password saved under Settings on a first run (with the code) is a
# claim too.
work, cfg = fresh()
w.Instance(cfg).post_form(
    "/settings", [("web_password", "s3cret"),
                  ("setup_code", web_ui.setup_code(cfg))])
c2 = boot(work)
lose_settings(work)
checks["a password saved under Settings with the code, then the file "
       "lost: locked"] = (signs_in(c2, "s3cret") and is_locked(boot(work)))

# A Web import that brings a password onto a fresh instance.
work, cfg = fresh()
bundle = {"schema_version": 1, "docksentry_version": "3.0.0",
          "settings": {"web_password": webauth.hash_password("imported"),
                       "web_setup_done": True}}
r = w.Instance(cfg).request(
    "POST", "/api/backup_import",
    headers={"Content-Type": "application/json",
             "X-Setup-Code": web_ui.setup_code(cfg)},
    body=json.dumps(bundle).encode())
c2 = boot(work)
lose_settings(work)
checks["an import that brings a password, then the file lost: locked"] = (
    r.status == 200 and signs_in(c2, "imported") and is_locked(boot(work)))

# A restore that brings a password and then fails puts the setup state
# back with settings.json: the instance stays not set up, not locked.
import backup  # noqa: E402
import container_store  # noqa: E402
work, cfg = fresh()
store = container_store.ContainerStore(cfg)
real_write = container_store.atomic_write_json


def _full_disk(path, data, **kw):
    if os.path.abspath(path) == os.path.abspath(store.links_file):
        raise OSError(28, "No space left on device")
    return real_write(path, data, **kw)


container_store.atomic_write_json = _full_disk
try:
    with contextlib.redirect_stdout(io.StringIO()):
        backup.restore({"schema_version": 1,
                        "settings": {"web_password":
                                     webauth.hash_password("x")},
                        "links": {"web": "https://example.org"}},
                       cfg, store, _config_mod.PERSISTENT_KEYS)
    raised = False
except backup.RestoreFailed:
    raised = True
finally:
    container_store.atomic_write_json = real_write
checks["a restore with a password whose later write fails: rolled back, "
       "and the instance is not locked, after a restart either"] = (
    raised and not os.path.exists(cfg.settings_file)
    and is_open(boot(work)))

# Never claimed, then the file is lost: nothing to protect.
work, cfg = fresh()
via_tg_debug(cfg)
lose_settings(work)
checks["never claimed, /debug saved, then settings.json lost: not "
       "locked, the setup code asks"] = is_open(boot(work))


# ── data directories from before 3.0 ──────────────────────────────────
def legacy(files):
    work = tempfile.mkdtemp(prefix="ds-firstrun-old-")
    for fname, content in files.items():
        with open(os.path.join(work, fname), "w", encoding="utf-8") as f:
            f.write(content if isinstance(content, str)
                    else json.dumps(content))
    return work


SEEN = {".settings_seen": "settings.json has existed here\n"}

# What 2.19.x's wizard tick wrote, and what a /debug left behind.
for label, saved in (("the 2.19.x wizard tick",
                      {"web_setup_done": True, "ui_mode": "simple"}),
                     ("a /debug save", {"debug": True})):
    work = legacy(dict(SEEN, **{"settings.json": saved}))
    log = []
    cfg = boot(work, log=log)
    checks[f"pre-3.0 lock left by {label}: not locked now, the setup "
           f"code asks"] = is_open(cfg)
    code = web_ui.setup_code(cfg)
    # What `WebUI.start` prints about access, once the server runs.
    said = getattr(web_ui, "access_lines", None)
    said = "\n".join(said(cfg, 8080)) if callable(said) else ""
    checks[f"…the start log shows the code ({label})"] = (
        f"Setup code for this start: {code}" in said)
    page = w.Instance(cfg).request("GET", "/setup")
    checks[f"…the wizard asks for it ({label})"] = (
        page.status == 200 and 'name="setup_code"' in page.text)
    r = wizard(cfg, "outagain")
    c2 = boot(work)
    checks[f"…and with the code the wizard sets a password that holds "
           f"after a restart ({label})"] = (
        r.status == 303 and signs_in(c2, "outagain")
        and not web_ui.locked_without_password(c2))
    lose_settings(work)
    checks[f"…which counts as set up: the file lost later locks "
           f"({label})"] = is_locked(boot(work))

work = legacy(dict(SEEN))
checks["pre-3.0 data directory whose settings.json is gone: locked, as "
       "before"] = is_locked(boot(work))
via_tg_debug(boot(work))
checks["…a /debug save there keeps it locked after a restart"] = (
    is_locked(boot(work)))
checks["…WEB_PASSWORD and a restart signs in (pre-3.0, file gone)"] = (
    signs_in(boot(work, password="envpw"), "envpw"))

work = legacy(dict(SEEN, **{"settings.json": "{not json"}))
c1 = boot(work)
checks["pre-3.0 damaged settings.json: locked, and after the next start "
       "too"] = is_locked(c1) and is_locked(boot(work))
checks["…WEB_PASSWORD and a restart signs in (pre-3.0, damaged)"] = (
    signs_in(boot(work, password="envpw"), "envpw"))

work = legacy(dict(SEEN, **{"settings.json": {
    "web_password": webauth.hash_password("oldpw"),
    "web_setup_done": True}}))
c1 = boot(work)
lose_settings(work)
checks["pre-3.0 settings.json with a password counts as set up: lost "
       "later, locked"] = signs_in(c1, "oldpw") and is_locked(boot(work))

work = legacy(dict(SEEN, **{"settings.json": {
    "web_auth_disabled": True, "web_setup_done": True}}))
c1 = boot(work)
lose_settings(work)
checks["pre-3.0 settings.json with the \"no password\" choice (2.19.3 "
       "on) counts as set up: open by choice, lost later, locked"] = (
    web_ui.open_by_choice(c1) and is_locked(boot(work)))


# ── the forgotten-password advice, measured ───────────────────────────
work = legacy(dict(SEEN, **{"settings.json": {
    "web_password": webauth.hash_password("savedpw"),
    "web_setup_done": True}}))
c1 = boot(work, password="envpw")
checks["a password saved in the UI beats WEB_PASSWORD: the saved one "
       "signs in, WEB_PASSWORD does not"] = (
    signs_in(c1, "savedpw") and not signs_in(c1, "envpw"))
data = settings_of(work)
data.pop("web_password", None)
with open(os.path.join(work, "settings.json"), "w", encoding="utf-8") as f:
    json.dump(data, f)
checks["…web_password taken out of settings.json, WEB_PASSWORD and a "
       "restart sign in"] = signs_in(boot(work, password="envpw"), "envpw")
work = legacy(dict(SEEN, **{"settings.json": {
    "web_password": webauth.hash_password("savedpw"),
    "web_setup_done": True}}))
boot(work)                      # one start with the password on 3.0
data = settings_of(work)
data.pop("web_password", None)
with open(os.path.join(work, "settings.json"), "w", encoding="utf-8") as f:
    json.dump(data, f)
checks["…taken out without WEB_PASSWORD: locked, and the lock says "
       "WEB_PASSWORD"] = is_locked(boot(work))

# The username: one saved in the UI beats WEB_USERNAME the same way.
work = legacy(dict(SEEN, **{"settings.json": {
    "web_password": webauth.hash_password("savedpw"),
    "web_username": "bob", "web_setup_done": True}}))
c1 = boot(work, username="alice")
checks["a username saved in the UI beats WEB_USERNAME (bob signs in, "
       "alice doesn't)"] = (signs_in(c1, "savedpw", user="bob")
                            and not signs_in(c1, "savedpw", user="alice"))
data = settings_of(work)
data.pop("web_username", None)
with open(os.path.join(work, "settings.json"), "w", encoding="utf-8") as f:
    json.dump(data, f)
checks["…web_username taken out, WEB_USERNAME and a restart sign in"] = (
    signs_in(boot(work, username="alice"), "savedpw", user="alice"))

try:
    with open(DOCS, encoding="utf-8") as f:
        doc = f.read()
except OSError:
    doc = ""
para = re.search(r"Forgot the password\?(.*?)(?:\n\n|\Z)", doc, re.S)
para = para.group(1) if para else ""
checks["docs/web-ui.md says how to get back in without the password: "
       "settings.json, web_password, WEB_PASSWORD, restart"] = (
    all(s in para for s in ("settings.json", "`web_password`",
                            "`WEB_PASSWORD`", "start the container again",
                            "`web_username`")))
checks["…and that WEB_PASSWORD alone does not beat a saved password"] = (
    bool(re.search(r"WEB_PASSWORD`? (alone )?(doesn't|does not|won't)",
                   para)))

work = legacy(dict(SEEN, **{"settings.json": {"web_password": "",
                                              "debug": True}}))
c1 = boot(work, password="envpw")
checks["pinned: a saved empty web_password beats WEB_PASSWORD (older "
       "versions wrote every key)"] = (
    not (getattr(c1, "web_password", "") or "")
    and not signs_in(c1, "envpw"))

sys.exit(w.report(checks))
