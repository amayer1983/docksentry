#!/usr/bin/env python3
"""Passwords and tokens leave the instance only when someone asks for them.

One list says which settings are a secret (`secret_settings`), and the
backup export, the audit log and the forms that show settings back all
go by it.

What holds:

  * the list: every secret is a persistent key, and every persistent key
    whose name looks like a credential or an address is either on it or
    named here as looked at and not a secret;
  * the export the Settings page links to (GET), Telegram's and
    Discord's /backup all leave every secret out and say which they
    left out; plain settings and an address without a credential stay
    in;
  * the export with secrets is a POST and needs the box ticked and,
    while a password is set, the current password; a wrong one is a
    failed sign-in. Open by choice, the box is enough. On a first run
    the setup code stands in for the password (the gate in do_POST);
  * the copy written next to the data keeps everything — it is what a
    lost settings.json is restored from;
  * restoring a bundle without secrets keeps the ones set here and says
    which are missing; an older bundle with secrets restores them as
    before;
  * while a password is set, no restore changes the Web UI password or
    username — on any of the three doors; without one, it does;
  * the audit log hides an address that carries a credential, whatever
    the field is called;
  * Connections and the wizard never write a webhook or a credential in
    an address back into the page: the webhooks are masked fields (empty
    keeps them, a box removes them), an address shows its credential as
    a mask, and sending the mask back keeps the credential.

Driven through the real handler (`webprobe`), a real Config on a
throwaway data directory and a real ContainerStore.
"""

import json
import os
import sys
import types
from urllib.parse import unquote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import webprobe as w  # noqa: E402
import web_ui  # noqa: E402
import webauth  # noqa: E402
import audit  # noqa: E402
import backup  # noqa: E402
import config as config_mod  # noqa: E402
from container_store import ContainerStore  # noqa: E402

try:
    import secret_settings as ss  # noqa: E402
except ImportError:
    ss = None

web_ui.FAILED_SIGNIN_DELAY = 0.0

checks = {}

# Every secret a full install can have, each a value this test hunts for.
SECRETS = {
    "discord_webhook": "https://discord.com/api/webhooks/1/HOOKSECRET",
    "webhook_url": "https://hook.example/GENERICSECRET",
    "discord_bot_token": "BOTTOKENSECRET",
    "smtp_password": "SMTPSECRET",
    "ntfy_token": "NTFYTOKENSECRET",
    "ntfy_password": "NTFYPWSECRET",
    "matrix_token": "MATRIXSECRET",
    "apprise_urls": "pover://user@APPRISESECRET",
    "gotify_token": "GOTIFYSECRET",
    "api_tokens": [{"name": "ci", "token": "APITOKENSECRET"}],
    # Addresses with a credential in them.
    "ntfy_url": "https://alice:NTFYURLSECRET@ntfy.example/topic",
    "gotify_url": "https://gotify.example/?token=GOTIFYURLSECRET",
}
NEEDLES = ("HOOKSECRET", "GENERICSECRET", "BOTTOKENSECRET", "SMTPSECRET",
           "NTFYTOKENSECRET", "NTFYPWSECRET", "MATRIXSECRET",
           "APPRISESECRET", "GOTIFYSECRET", "APITOKENSECRET",
           "NTFYURLSECRET", "GOTIFYURLSECRET")
PLAIN = {"language": "de", "smtp_host": "mail.example", "ntfy_topic": "ds",
         "apprise_url": "http://apprise:8000/notify"}
PASSWORD = "owner-pw"


def leaks(text):
    return [n for n in NEEDLES if n in text]


def store_of(cfg):
    return ContainerStore(cfg)


def instance(cfg):
    inst = w.Instance(cfg)
    inst.cls = web_ui.create_handler(
        cfg, checker=None, bot=types.SimpleNamespace(t=None, enabled=False),
        store=store_of(cfg), restart_discord=lambda *_a, **_k: (True, "", ""))
    inst.guard = getattr(inst.cls, "signin_guard", None)
    if inst.guard is not None:
        inst.guard._now = lambda: inst.clock[0]
    return inst


def full_install(password=True, open_choice=False):
    cfg = w.real_config()
    for k, v in dict(SECRETS, **PLAIN).items():
        setattr(cfg, k, v)
    if password:
        cfg.web_password = webauth.hash_password(PASSWORD)
        cfg.web_username = "admin"
    if open_choice:
        cfg.web_auth_disabled = True
    cfg.save_persistent()
    return instance(cfg)


def auth(inst):
    if getattr(inst.cfg, "web_password", ""):
        return w.basic("admin", PASSWORD)
    return {}


def get(inst, path):
    return inst.request("GET", path, headers=auth(inst))


def post(inst, path, fields, headers=None):
    from urllib.parse import urlencode
    hdrs = dict(auth(inst), **(headers or {}))
    return inst.request("POST", path, headers=hdrs,
                        body=urlencode(fields).encode())


def as_json(resp):
    try:
        return json.loads(resp.text)
    except ValueError:
        return None


def error_of(resp):
    return unquote(resp.headers.get("location", "").partition("error=")[2])


en = w.lang("en")
# The installs below run in German (PLAIN), so their answers are German.
de = w.lang("de")

# ── the list ─────────────────────────────────────────────────────────
PK = set(config_mod.PERSISTENT_KEYS)
checks["the list of secrets exists"] = ss is not None
_secret = set(getattr(ss, "SECRET_KEYS", ()))
_urls = set(getattr(ss, "SECRET_URL_KEYS", ()))
checks["…every secret on it is a persistent key"] = bool(_secret) and (
    _secret | _urls) <= PK
checks["…and it names every credential this test knows"] = (
    set(SECRETS) - {"ntfy_url", "gotify_url"} <= _secret
    and {"ntfy_url", "gotify_url", "apprise_url"} <= _urls
    and "web_password" in _secret)
# Looked at and not a secret: names the audit hints catch for other
# reasons (an id, a label, a switch, a tag).
REVIEWED = {"discord_bot_channel", "channel_discordbot_enabled", "bot_label",
            "apprise_tag", "channel_apprise_enabled", "channel_webhook_enabled"}
_looks = {k for k in PK
          if any(h in k.lower() for h in audit.SECRET_HINTS)
          or k.endswith("_url") or k.endswith("_urls")}
_unsorted = sorted(_looks - _secret - _urls - REVIEWED)
checks["…and every key that looks like one is sorted"] = not _unsorted
if _unsorted:
    print(f"    not on the list and not reviewed: {', '.join(_unsorted)}")
checks["…and nothing is on the reviewed list that needs no review"] = (
    REVIEWED <= _looks and not REVIEWED & (_secret | _urls))
if ss is not None:
    checks["an address with user:password carries a secret"] = (
        ss.url_has_secret("https://a:b@ntfy.example/t")
        and ss.url_has_secret("pover://user@token")
        and ss.url_has_secret("https://g.example/?token=x")
        and ss.url_has_secret("https://discord.com/api/webhooks/1/x"))
    checks["…and a plain one does not"] = not any(
        ss.url_has_secret(v) for v in (
            "https://ntfy.sh/topic", "https://gotify.example.com", "nginx",
            "a?b", "", None, 5))

# ── the export the page links to ─────────────────────────────────────
inst = full_install()
r = get(inst, "/api/backup_export")
b = as_json(r) or {}
_s = b.get("settings") or {}
checks["the export link leaves every secret out"] = (
    r.status == 200 and _s and not leaks(r.text)
    and not (set(SECRETS) & set(_s)) and "web_password" not in _s)
checks["…keeps the plain settings and a plain address"] = all(
    _s.get(k) == v for k, v in PLAIN.items())
checks["…and says what it left out"] = (
    set(b.get("secrets_omitted") or []) == set(SECRETS) | {"web_password"})
checks["…and is still a file to save"] = (
    "attachment" in r.headers.get("content-disposition", ""))

# ── the export with secrets ──────────────────────────────────────────
inst = full_install()
r = post(inst, "/api/backup_export", [("web_password_current", PASSWORD)])
checks["with secrets: without the box ticked, nothing is exported"] = (
    r.status == 303 and "/settings?error=" in r.headers.get("location", "")
    and not leaks(r.text)
    and error_of(r) == de.get("web_backup_secrets_unconfirmed", "\0"))
r = post(inst, "/api/backup_export", [("confirm", "on")])
checks["…nor without the current password"] = (
    r.status == 303 and not leaks(r.text)
    and error_of(r) == de.get("web_backup_secrets_password", "\0"))
r = post(inst, "/api/backup_export", [("confirm", "on"),
                                      ("web_password_current", "wrong")])
checks["…nor with a wrong one"] = (
    r.status == 303 and not leaks(r.text)
    and error_of(r) == de.get("web_backup_secrets_password", "\0"))
for _ in range(4):
    post(inst, "/api/backup_export", [("confirm", "on"),
                                      ("web_password_current", "wrong")])
r = post(inst, "/api/backup_export", [("confirm", "on"),
                                      ("web_password_current", PASSWORD)])
# Basic Auth asks the same guard, so the paused address is turned away
# at the door, with the first pause's full minute.
checks["…a wrong one is a failed sign-in: five pause the address"] = (
    r.status == 429 and r.headers.get("retry-after") == "60"
    and not leaks(r.text)
    and de["web_login_paused"].split("{")[0] in r.text)
inst = full_install()
r = post(inst, "/api/backup_export", [("confirm", "on"),
                                      ("web_password_current", PASSWORD)])
b = as_json(r) or {}
checks["…with both, every secret is in it"] = (
    r.status == 200 and not set(NEEDLES) - set(n for n in NEEDLES
                                               if n in r.text)
    and (b.get("settings") or {}).get("web_password")
    == inst.cfg.web_password
    and b.get("secrets_omitted") == []
    and "attachment" in r.headers.get("content-disposition", ""))
inst = full_install(password=False, open_choice=True)
r = post(inst, "/api/backup_export", [])
checks["open by choice: the box is still needed"] = (
    r.status == 303 and not leaks(r.text))
r = post(inst, "/api/backup_export", [("confirm", "on")])
checks["…and is enough"] = r.status == 200 and len(leaks(r.text)) == len(
    NEEDLES)

# A first run: no password and no settings saved yet. A token from the
# environment is not in the export, and the export with secrets needs the
# setup code.
_keep = os.environ.get("DISCORD_BOT_TOKEN")
os.environ["DISCORD_BOT_TOKEN"] = "BOTTOKENSECRET"
try:
    inst = instance(w.real_config(saved_once=False))
finally:
    if _keep is None:
        os.environ.pop("DISCORD_BOT_TOKEN", None)
    else:
        os.environ["DISCORD_BOT_TOKEN"] = _keep
r = get(inst, "/api/backup_export")
checks["first run: the export link has no token from the environment"] = (
    r.status == 200 and not leaks(r.text))
r = post(inst, "/api/backup_export", [("confirm", "on")])
checks["…and the export with secrets needs the setup code"] = (
    r.status in (303, 403) and not leaks(r.text))
# The wizard skipped (set up, nothing saved yet): Settings is shown.
inst.cfg.web_setup_done = True
page = get(inst, "/settings").text
_f = page.find('action="/api/backup_export"')
_form = page[_f:page.find("</form>", _f)] if _f >= 0 else ""
checks["…which its form asks for"] = (
    'name="setup_code"' in _form and 'name="web_password_current"'
    not in _form)
r = post(inst, "/api/backup_export", [("confirm", "on"),
                                      ("setup_code", web_ui.setup_code(
                                          inst.cfg) if hasattr(
                                          web_ui, "setup_code") else "")])
checks["…and with it, the export goes out"] = r.status == 200

# ── the Settings page ────────────────────────────────────────────────
inst = full_install()
page = get(inst, "/settings").text
_f = page.find('action="/api/backup_export"')
_form = page[_f:page.find("</form>", _f)] if _f >= 0 else ""
checks["Settings: a form posts the export with secrets"] = (
    'method="POST"' in page[max(0, _f - 80):_f + 40] and _form != "")
checks["…with the box and the current password in it"] = (
    'name="confirm"' in _form and 'type="checkbox"' in _form
    and 'name="web_password_current"' in _form
    and 'type="password"' in _form)
checks["…and the plain export is still a link"] = (
    'href="/api/backup_export"' in page)
checks["…the page itself carries no secret"] = not leaks(page)
inst = full_install(password=False, open_choice=True)
page = get(inst, "/settings").text
_f = page.find('action="/api/backup_export"')
_form = page[_f:page.find("</form>", _f)] if _f >= 0 else ""
checks["…without a password set, no password field in it"] = (
    _form != "" and 'name="confirm"' in _form
    and 'name="web_password_current"' not in _form)

# ── the chats ────────────────────────────────────────────────────────
import telegram_bot  # noqa: E402
import discord_bot  # noqa: E402

inst = full_install()
tb = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
tb.config, tb.store = inst.cfg, store_of(inst.cfg)
tb.t = lambda key, **kw: en.get(key, key)
_docs = []
tb.send_document = lambda name, data, caption="": (
    _docs.append((name, data, caption)) or True)
tb.send_message = lambda *a, **k: None
tb._cmd_backup("/backup", None, None, 1)
_t = _docs[0][1].decode() if _docs else ""
checks["Telegram /backup leaves every secret out"] = (
    bool(_t) and not leaks(_t)
    and "smtp_host" in _t)
checks["…and its caption says so"] = bool(_docs) and _docs[0][2] == en["backup_caption"] \
    and "token" in en["backup_caption"].lower()
_local = backup.newest_local(inst.cfg)
_lt = open(_local, encoding="utf-8").read() if _local else ""
checks["…while the copy next to the data keeps them"] = (
    len(leaks(_lt)) == len(NEEDLES))

db = discord_bot.DiscordBot.__new__(discord_bot.DiscordBot)
db.config, db.store = inst.cfg, store_of(inst.cfg)
db.application_id = "app"
db.log = lambda *a, **k: None
_up = []
db.rest = types.SimpleNamespace(
    upload_followup=lambda app, tok, name, data, caption="": _up.append(
        (name, data, caption)))
db._cmd_backup({"token": "x"})
_d = _up[0][1].decode() if _up else ""
checks["Discord /backup leaves every secret out"] = (
    bool(_d) and not leaks(_d) and "smtp_host" in _d)
checks["…and the Discord caption says so"] = bool(_up) and _up[0][2] == db.t(
    "chan_backup_caption") and "token" in en["chan_backup_caption"].lower()

# ── restoring ────────────────────────────────────────────────────────
def bundle_from(inst, secrets):
    try:
        return backup.build(inst.cfg, store_of(inst.cfg), "x",
                            secrets=secrets)
    except TypeError:
        return backup.build(inst.cfg, store_of(inst.cfg), "x")


src = full_install()
plain_bundle = bundle_from(src, secrets=False)
plain_bundle["settings"]["language"] = "fr"
# Onto an instance that has every secret, under other values.
dst = full_install()
for k in SECRETS:
    if isinstance(SECRETS[k], str):
        setattr(dst.cfg, k, SECRETS[k].replace("SECRET", "MINE"))
dst.cfg.save_persistent()
_before = {k: getattr(dst.cfg, k) for k in SECRETS}
restored, errors, _ = backup.restore(plain_bundle, dst.cfg,
                                     store_of(dst.cfg),
                                     config_mod.PERSISTENT_KEYS)
checks["restore without secrets keeps the ones set here"] = (
    {k: getattr(dst.cfg, k) for k in SECRETS} == _before
    and dst.cfg.language == "fr")
checks["…and says the file had none"] = any(
    "not in this file" in r_ for r_ in restored)
# Onto a fresh instance: the missing ones are named.
dst = instance(w.real_config())
restored, errors, _ = backup.restore(plain_bundle, dst.cfg,
                                     store_of(dst.cfg),
                                     config_mod.PERSISTENT_KEYS)
_err = " ".join(errors)
checks["…onto an instance without them, it names what is missing"] = (
    "smtp_password" in _err and "discord_webhook" in _err
    and dst.cfg.language == "fr")
# An older bundle, written before secrets were left out.
old = bundle_from(src, secrets=True)
old.pop("secrets_omitted", None)
dst = instance(w.real_config())
restored, errors, _ = backup.restore(old, dst.cfg, store_of(dst.cfg),
                                     config_mod.PERSISTENT_KEYS)
checks["an older bundle with secrets restores them as before"] = all(
    getattr(dst.cfg, k) == v for k, v in SECRETS.items()) and not any(
    "not in this file" in r_ for r_ in restored)

# The sign-in, while a password is set: on all three doors.
other = webauth.hash_password("someone-else")
signin = {"schema_version": 1, "docksentry_version": "x",
          "settings": {"web_password": other, "web_username": "mallory",
                       "language": "fr"}}
dst = full_install()
_pw, _user = dst.cfg.web_password, dst.cfg.web_username
restored, errors, _ = backup.restore(json.loads(json.dumps(signin)),
                                     dst.cfg, store_of(dst.cfg),
                                     config_mod.PERSISTENT_KEYS)
checks["with a password set, a restore keeps the sign-in"] = (
    dst.cfg.web_password == _pw and dst.cfg.web_username == _user
    and dst.cfg.language == "fr")
checks["…and says it kept it"] = any("sign-in" in r_ for r_ in restored)
dst = full_install()
_pw = dst.cfg.web_password
r = dst.request("POST", "/api/backup_import",
                headers=dict(auth(dst), **{"Content-Type":
                                           "application/json"}),
                body=json.dumps(signin).encode())
checks["…the Web import too"] = (
    r.status == 200 and dst.cfg.web_password == _pw
    and dst.cfg.web_username == _user
    and any("sign-in" in r_ for r_ in (as_json(r) or {}).get(
        "restored", [])))
# Telegram and Discord go through the same backup.restore; their
# confirmation step is driven in test_backup_channels and
# test_restore_parity. Here: the bundle they apply.
dst = full_install()
_pw = dst.cfg.web_password
dst.cfg.web_ui = True
tb = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
tb.config, tb.store = dst.cfg, store_of(dst.cfg)
tb.t = lambda key, **kw: key
tb._pending_restores = {"tok": {"bundle": json.loads(json.dumps(signin)),
                                "created": 9e18, "user": 1}}
tb.STOP_CONFIRM_TTL = 9e18
tb._do_restore("tok")
checks["…and Telegram's restore"] = (
    dst.cfg.web_password == _pw and dst.cfg.web_username == _user
    and dst.cfg.language == "fr")
dst = full_install()
_pw = dst.cfg.web_password
db = discord_bot.DiscordBot.__new__(discord_bot.DiscordBot)
db.config, db.store = dst.cfg, store_of(dst.cfg)
db._run_restore({"bundle": json.loads(json.dumps(signin))})
checks["…and Discord's"] = (
    dst.cfg.web_password == _pw and dst.cfg.web_username == _user
    and dst.cfg.language == "fr")
# Without a password: the bundle's sign-in is applied, as before.
dst = instance(w.real_config())
dst.cfg.web_ui = False
restored, errors, _ = backup.restore(json.loads(json.dumps(signin)),
                                     dst.cfg, store_of(dst.cfg),
                                     config_mod.PERSISTENT_KEYS)
checks["without a password set, a restore brings the sign-in along"] = (
    dst.cfg.web_password == other and dst.cfg.web_username == "mallory")

# The round trip: the export with secrets, imported on another instance.
src = full_install()
r = post(src, "/api/backup_export", [("confirm", "on"),
                                     ("web_password_current", PASSWORD)])
dst = instance(w.real_config())
dst.cfg.web_auth_disabled = True
dst.cfg.save_persistent()
r2 = dst.request("POST", "/api/backup_import",
                 headers={"Content-Type": "application/json"},
                 body=r.text.encode())
checks["the export with secrets restores all of them elsewhere"] = (
    r.status == 200 and r2.status == 200
    and all(getattr(dst.cfg, k) == v for k, v in SECRETS.items()))

# ── the audit log ────────────────────────────────────────────────────
_red = audit.redact({
    "ntfy_url": "https://alice:NTFYURLSECRET@ntfy.example/topic",
    "gotify_url": "https://gotify.example/?token=GOTIFYURLSECRET",
    "url": "https://discord.com/api/webhooks/1/HOOKSECRET",
    "registry_mirrors": "https://u:APPRISESECRET@mirror.example",
})
checks["audit: an address with a credential is hidden, whatever its name"] = (
    not leaks(json.dumps(_red))
    and all(str(v).startswith("<redacted") for v in _red.values()))
_red = audit.redact({"ntfy_url": "https://ntfy.sh/topic", "name": "nginx",
                     "gotify_url": "https://gotify.example.com"})
checks["…and a plain one is kept"] = _red == {
    "ntfy_url": "https://ntfy.sh/topic", "name": "nginx",
    "gotify_url": "https://gotify.example.com"}

# ── the forms ────────────────────────────────────────────────────────
inst = full_install()
page = get(inst, "/connections").text
checks["Connections: no webhook and no credential in an address on the page"] = (
    not leaks(page))
checks["…the webhooks are masked fields"] = all(
    f'type="password" name="{k}" value=""' in page
    for k in ("discord_webhook", "webhook_url"))
checks["…each with a box that removes it"] = all(
    f'name="{k}_clear"' in page for k in ("discord_webhook", "webhook_url"))
_mask = getattr(ss, "MASK", "\0")
checks["…an address shows its credential as a mask"] = (
    f'value="https://alice:{_mask}@ntfy.example/topic"' in page
    and f'value="https://gotify.example/?token={_mask}"' in page)
checks["…and a plain address as it is"] = (
    'value="http://apprise:8000/notify"' in page)
inst = instance(w.real_config(saved_once=False))
inst.cfg.discord_webhook = SECRETS["discord_webhook"]
inst.cfg.webhook_url = SECRETS["webhook_url"]
page = get(inst, "/setup").text
checks["the wizard does not show a saved webhook either"] = (
    "name=\"discord_webhook\"" in page and not leaks(page))

inst = full_install()
_ntfy, _hook = inst.cfg.ntfy_url, inst.cfg.discord_webhook
_shown = (ss.mask_url(_ntfy) if ss else "")
r = post(inst, "/connections", [("discord_webhook", ""), ("webhook_url", ""),
                                ("ntfy_url", _shown)])
checks["saving the page as shown keeps the webhooks and the address"] = (
    r.status == 303 and "error" not in r.headers.get("location", "")
    and inst.cfg.discord_webhook == _hook
    and inst.cfg.webhook_url == SECRETS["webhook_url"]
    and inst.cfg.ntfy_url == _ntfy)
r = post(inst, "/connections", [("ntfy_url", _shown.replace(
    "ntfy.example", "ntfy2.example"))])
checks["…a changed host keeps the masked password"] = (
    inst.cfg.ntfy_url == "https://alice:NTFYURLSECRET@ntfy2.example/topic")
r = post(inst, "/connections", [("ntfy_url", "https://ntfy.sh/new")])
checks["…a new address is taken as typed"] = (
    inst.cfg.ntfy_url == "https://ntfy.sh/new")
r = post(inst, "/connections", [
    ("discord_webhook", "https://discord.com/api/webhooks/2/NEW")])
checks["…a new webhook is taken"] = (
    inst.cfg.discord_webhook == "https://discord.com/api/webhooks/2/NEW")
r = post(inst, "/connections", [("discord_webhook", "ftp://x")])
checks["…a bad one is still refused"] = (
    "error=" in r.headers.get("location", "")
    and inst.cfg.discord_webhook == "https://discord.com/api/webhooks/2/NEW")
r = post(inst, "/connections", [("discord_webhook", ""),
                                ("discord_webhook_clear", "on"),
                                ("webhook_url_clear", "on")])
checks["…and the box removes it"] = (
    inst.cfg.discord_webhook == "" and inst.cfg.webhook_url == "")

inst = instance(w.real_config(saved_once=False))
inst.cfg.discord_webhook = SECRETS["discord_webhook"]
code = web_ui.setup_code(inst.cfg) if hasattr(web_ui, "setup_code") else ""
r = post(inst, "/api/wizard", [("no_password", "1"), ("setup_code", code),
                               ("discord_webhook", ""), ("webhook_url", ""),
                               ("auto_mode", "manual")])
checks["the wizard with the webhook left empty keeps it"] = (
    r.headers.get("location") == "/?saved=1"
    and inst.cfg.discord_webhook == SECRETS["discord_webhook"])

# The audit goes by the shared list, not only by its own name hints: a
# key put on the list is hidden even when its name gives nothing away.
if ss is not None:
    _keep_list = ss.SECRET_KEYS
    ss.SECRET_KEYS = _keep_list + ("frobnicate",)
    try:
        checks["audit: a key on the shared list is hidden by its name alone"] = (
            audit.redact({"frobnicate": "plain words"})["frobnicate"]
            .startswith("<redacted"))
    finally:
        ss.SECRET_KEYS = _keep_list
    checks["…and the same value under another name is kept"] = audit.redact(
        {"frobnicated": "plain words"}) == {"frobnicated": "plain words"}

# An Apprise address with a credential is masked like the others.
inst = full_install()
inst.cfg.apprise_url = "http://u:APPRISESECRET@apprise:8000/notify"
page = get(inst, "/connections").text
checks["…an Apprise address with a credential is masked too"] = (
    not leaks(page) and f'value="http://u:{_mask}@apprise:8000/notify"'
    in page)

# The mask, sent back: exactly as shown keeps the address exactly, a
# changed part keeps the masked query value or the lone token.
if ss is not None:
    _u = "https://alice:pw@ntfy.example/topic#frag"
    checks["sending an address back as shown keeps it to the letter"] = (
        ss.unmask_url(ss.mask_url(_u), _u) == _u)
    _g = "https://gotify.example/?token=GT&x=1"
    checks["…a changed host keeps a masked query value"] = ss.unmask_url(
        ss.mask_url(_g).replace("gotify.example", "g2.example"), _g) == (
        "https://g2.example/?token=GT&x=1")
    _a = "http://TOKEN@apprise:8000/notify"
    checks["…and a masked lone token"] = ss.unmask_url(
        ss.mask_url(_a).replace("8000", "8001"), _a) == (
        "http://TOKEN@apprise:8001/notify")

# The browser's import shows what the bundle could not bring along.
_js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                        "app", "static", "app.js"), encoding="utf-8").read()
_fn = _js[_js.find("function dsBackupImport"):]
_fn = _fn[:_fn.find("\nfunction ", 10)]
checks["the browser's import shows the restore's warnings"] = (
    "data.errors.join(" in _fn and "dsToast('Restored: ' + keys" in _fn)

# ── the words ────────────────────────────────────────────────────────
NEW = ("web_backup_export_secrets", "web_backup_secrets_confirm",
       "web_backup_secrets_unconfirmed", "web_backup_secrets_password")
_missing = [f"{c}:{k}" for c in sorted(
    f[:-5] for f in os.listdir(w.LANG) if f.endswith(".json"))
    for k in NEW if not w.lang(c).get(k)]
checks["the new sentences exist in all sixteen languages"] = (
    len(os.listdir(w.LANG)) >= 16 and not _missing)
if _missing:
    print(f"    missing: {', '.join(_missing[:8])}")

sys.exit(w.report(checks))
