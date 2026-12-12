#!/usr/bin/env python3
"""A saved empty allow list does not override the environment's names.

Versions up to 2.3.0 wrote every key on every save, so a settings.json can
hold `telegram_allowed_users: []` that nobody set on purpose. Measured on
a9f0de8: with TELEGRAM_ALLOWED_USERS=111 / DISCORD_ALLOWED_USERS=111 in
the environment and that file, Config.from_env() gave [] for both and both
gates let everyone in.

Now, for these two keys only: an empty saved list leaves the environment's
names in force; a saved list with names still wins; no environment names
and an empty list still means everyone. Asked of a real Config.from_env()
and the real gates, and the same rule on the other ways a value arrives:
a restore (live and at boot), the Connections page's save and "clear
list" button, and the page itself says which list is in force.
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import types
import atexit

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import backup  # noqa: E402
import config as cm  # noqa: E402
import web_ui  # noqa: E402
from container_store import ContainerStore  # noqa: E402
from discord_bot import DiscordBot  # noqa: E402
from i18n import get_translator  # noqa: E402
from telegram_bot import TelegramBot  # noqa: E402

checks = {}
en = get_translator("en")
KEYS = (("telegram_allowed_users", "TELEGRAM_ALLOWED_USERS"),
        ("discord_allowed_users", "DISCORD_ALLOWED_USERS"))
ENV_NAMES = ("DATA_DIR", "WEB_PASSWORD", "WEB_USERNAME") + tuple(
    v for _k, v in KEYS)
_WORK = tempfile.mkdtemp(prefix="ds-allowenv-")
atexit.register(shutil.rmtree, _WORK, True)


def load(saved, env):
    """Real Config.from_env() over a settings.json and an environment."""
    work = tempfile.mkdtemp(prefix="c-", dir=_WORK)
    if saved is not None:
        with open(os.path.join(work, "settings.json"), "w",
                  encoding="utf-8") as f:
            json.dump(saved, f)
    keep = {k: os.environ.get(k) for k in ENV_NAMES}
    for k in ENV_NAMES:
        os.environ.pop(k, None)
    os.environ["DATA_DIR"] = work
    for _k, var in KEYS:
        if env is not None:
            os.environ[var] = env
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            c = cm.Config.from_env()
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return c


def ask(gate, cfg, uid):
    try:
        if gate == "telegram":
            b = TelegramBot.__new__(TelegramBot)
            b.config = cfg
            cfg.chat_id, cfg.debug = "42", False
            with contextlib.redirect_stdout(io.StringIO()):
                return b._check_auth("42", uid)
        b = DiscordBot.__new__(DiscordBot)
        b.config, b.guild_id, b.log = cfg, "g1", (lambda *_a, **_k: None)
        return b._authorized({"guild_id": "g1", "type": 2,
                              "member": {"user": {"id": uid}}})
    except Exception as e:  # noqa: BLE001 — recorded as the answer
        return f"raises {type(e).__name__}"


def who(cfg, gate):
    """Which of 111, 222, 999 the gate lets in."""
    return tuple(ask(gate, cfg, u) for u in ("111", "222", "999"))


EVERYONE, ONLY_111, ONLY_222 = ((True, True, True), (True, False, False),
                                (False, True, False))
GATE = {"telegram_allowed_users": "telegram",
        "discord_allowed_users": "discord"}

# env x saved, both directions, both bots, the real gates
for key, _var in KEYS:
    gate = GATE[key]
    for env, saved, want, label in (
            ("", [], EVERYONE, "no env names + saved []: everyone"),
            ("111", [], ONLY_111, "env 111 + saved []: only 111"),
            ("111", ["222"], ONLY_222, "env 111 + saved [222]: only 222"),
            ("111", None, ONLY_111, "env 111 + nothing saved: only 111"),
            ("", ["222"], ONLY_222, "no env + saved [222]: only 222")):
        c = load(None if saved is None else {key: saved}, env or None)
        checks[f"{key}: {label}"] = who(c, gate) == want

# the other list does not move
c = load({"telegram_allowed_users": []}, "111")
checks["an empty telegram list leaves the discord gate alone"] = (
    who(c, "discord") == ONLY_111)

# the load says so in the start log
work = tempfile.mkdtemp(prefix="c-", dir=_WORK)
with open(os.path.join(work, "settings.json"), "w") as f:
    json.dump({"telegram_allowed_users": []}, f)
os.environ["DATA_DIR"], os.environ["TELEGRAM_ALLOWED_USERS"] = work, "111"
out = io.StringIO()
with contextlib.redirect_stdout(out):
    cm.Config.from_env()
os.environ.pop("TELEGRAM_ALLOWED_USERS")
checks["the start log says the environment's list stays in force"] = (
    "TELEGRAM_ALLOWED_USERS from the environment stays in force"
    in out.getvalue())


def store():
    work = tempfile.mkdtemp(prefix="s-", dir=_WORK)
    scfg = types.SimpleNamespace()
    for stem in ("pinned", "autoupdate", "update_windows",
                 "ask_before_major", "trust_running", "cooldown",
                 "protect_stop", "major_pending", "groups", "notes",
                 "links"):
        setattr(scfg, f"{stem}_file", os.path.join(work, f"{stem}.json"))
    return ContainerStore(scfg)


# a restore (live): a bundle's [] over the environment's names, and over a
# saved list with names (the environment is what [] falls back to)
for key, _var in KEYS:
    gate = GATE[key]
    c = load(None, "111")
    with contextlib.redirect_stdout(io.StringIO()):
        backup.restore({"settings": {key: []}}, c, store(),
                       cm.PERSISTENT_KEYS)
    checks[f"{key}: restoring [] keeps env 111 in force"] = (
        who(c, gate) == ONLY_111)
    c = load({key: ["222"]}, "111")
    with contextlib.redirect_stdout(io.StringIO()):
        backup.restore({"settings": {key: []}}, c, store(),
                       cm.PERSISTENT_KEYS)
    checks[f"{key}: restoring [] over [222] falls back to env 111"] = (
        who(c, gate) == ONLY_111)
    c = load(None, None)
    with contextlib.redirect_stdout(io.StringIO()):
        backup.restore({"settings": {key: []}}, c, store(),
                       cm.PERSISTENT_KEYS)
    checks[f"{key}: restoring [] without env names: everyone"] = (
        who(c, gate) == EVERYONE)
    # at boot, from a backup file
    c = load(None, "111")
    bf = os.path.join(_WORK, "boot.json")
    with open(bf, "w") as f:
        json.dump({"settings": {key: []}}, f)
    with contextlib.redirect_stdout(io.StringIO()):
        c.restore_settings_from(bf)
    checks[f"{key}: boot restore of [] keeps env 111 in force"] = (
        who(c, gate) == ONLY_111)


def post(cfg, body):
    cfg.web_password = "pw"   # the page's setup gate is not under test
    handler_cls = web_ui.create_handler(
        cfg, checker=None, bot=types.SimpleNamespace(t=None),
        store=None, restart_discord=lambda *a, **k: (True, 0, ""))
    h = handler_cls.__new__(handler_cls)
    h.path = "/connections"
    h.headers = {"Content-Length": str(len(body)), "Host": "x",
                 "Origin": "http://x"}
    h.rfile = types.SimpleNamespace(read=lambda n: body.encode())
    h.client_address = ("127.0.0.1", 0)
    h._send_redirect = lambda loc: None
    h._check_auth = lambda: True
    h._audit = lambda *a, **k: None
    h._page_settings = lambda: None
    h._page_connections = lambda: None
    with contextlib.redirect_stdout(io.StringIO()):
        h.do_POST()


def page(cfg):
    handler_cls = web_ui.create_handler(
        cfg, checker=None, bot=types.SimpleNamespace(t=None), store=None)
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
    p = got["html"]
    return p.decode("utf-8", "replace") if isinstance(p, bytes) else p


# the Connections page: a blank field and the clear button, with env 111
for key, _var in KEYS:
    gate = GATE[key]
    for body, label in ((f"{key}=&bot_label=x", "blank field"),
                        (f"{key}_clear=1&bot_label=x", "clear button")):
        c = load({key: ["222"]}, "111")
        post(c, body)
        checks[f"{key}: {label} with env 111 leaves 111 in force"] = (
            who(c, gate) == ONLY_111)
        c2 = load({key: ["222"]}, None)
        post(c2, body)
        checks[f"{key}: {label} without env names: everyone"] = (
            who(c2, gate) == EVERYONE)
    c = load({key: ["222"]}, "111")
    post(c, f"{key}=333&bot_label=x")
    checks[f"{key}: typed names still replace the list"] = (
        [str(u) for u in getattr(c, key)] == ["333"])

# the page says which list is in force
for key, var in KEYS:
    c = load({key: []}, "111")
    p = page(c)
    note = en("web_allow_env_in_force", var=var)
    checks[f"{key}: the page says the environment's list is in force"] = (
        f'data-allow-env="{key}"' in p
        and (note in p or note.replace("'", "&#x27;") in p))
    c = load({key: ["222"]}, "111")
    checks[f"{key}: a saved list with names: no such note"] = (
        f'data-allow-env="{key}"' not in page(c))
    c = load(None, None)
    checks[f"{key}: no env names: no such note"] = (
        f'data-allow-env="{key}"' not in page(c))

# What a save writes: the environment's names standing in for a saved []
# are not frozen into settings.json (a saved list outranks the environment,
# so they would stay after the variable is changed or removed).
def on_disk(cfg, key):
    with open(cfg.settings_file, encoding="utf-8") as f:
        return json.load(f).get(key, "absent")


for key, var in KEYS:
    c = load({key: [], "bot_label": "x"}, "111")
    c.bot_label = "y"
    c.save_persistent()
    checks[f"{key}: an unrelated save does not write the env's names"] = (
        on_disk(c, key) == "absent")
    # then the variable changes / goes away
    with open(c.settings_file, encoding="utf-8") as f:
        kept = json.load(f)
    c2 = load(kept, "222")
    checks[f"{key}: env changed 111 -> 222 after a save: only 222"] = (
        [str(u) for u in getattr(c2, key)] == ["222"])
    c3 = load(kept, None)
    checks[f"{key}: env removed after a save: everyone"] = (
        who(c3, GATE[key]) == EVERYONE)
    for body, label in ((f"{key}=&bot_label=x", "blank field"),
                        (f"{key}_clear=1&bot_label=x", "clear button")):
        c = load({key: ["222"]}, "111")
        post(c, body)
        checks[f"{key}: {label} does not write the env's names"] = (
            on_disk(c, key) == "absent")
    c = load({key: ["222"]}, "111")
    with contextlib.redirect_stdout(io.StringIO()):
        backup.restore({"settings": {key: []}}, c, store(),
                       cm.PERSISTENT_KEYS)
    checks[f"{key}: a restore of [] does not write the env's names"] = (
        on_disk(c, key) == "absent")
    # a list saved on purpose that matches the env stays saved, and the
    # page does not claim the environment is in force
    c = load({key: ["111"]}, "111")
    c.bot_label = "y"
    c.save_persistent()
    checks[f"{key}: a list saved on purpose that matches env stays saved"] = (
        on_disk(c, key) == ["111"])
    checks[f"{key}: ... and the page does not say the env's list is in force"] = (
        f'data-allow-env="{key}"' not in page(c))

# What is typed after a substitution is written, and is written as typed:
# only the environment's names standing in for the saved [] are left out.
for key, var in KEYS:
    c = load({key: []}, "111")
    post(c, f"{key}=222&bot_label=x")
    checks[f"{key}: names typed over a substituted [] are written"] = (
        on_disk(c, key) == ["222"])
    # ... and so is the environment's own name when it is typed later on
    post(c, f"{key}=111&bot_label=x")
    checks[f"{key}: the env's name typed after that is written too"] = (
        on_disk(c, key) == ["111"])
    # an unrelated save with the field untouched (it posts the list in
    # force) still does not freeze the environment's names
    c = load({key: []}, "111")
    post(c, f"{key}=111&bot_label=x")
    checks[f"{key}: the field posted untouched does not write the names"] = (
        on_disk(c, key) == "absent")

# A saved list that lets nobody in, with environment names: the button
# yields the environment's list, and the page says that instead of
# promising everyone.
for key, var in KEYS:
    for nobody in ([""], [{"id": 5}]):
        c = load({key: nobody}, "111")
        p = page(c)
        what = f"{key} nobody list {nobody!r} + env 111"
        warn = en("web_allow_nobody_env", var=var)
        btn = en("web_allow_clear_env")
        checks[f"{what}: the page names the environment's list"] = (
            warn in p and btn in p)
        checks[f"{what}: the page does not promise everyone"] = (
            en("web_allow_clear") not in p
            and en("web_allow_nobody") not in p)
    c = load({key: [""]}, None)
    p = page(c)
    checks[f"{key}: nobody list without env names: the old wording"] = (
        en("web_allow_clear") in p
        and en("web_allow_nobody_env", var=var) not in p)

# The field hint does not promise "empty = everyone" while the environment
# has names: a blank field then gives the environment's list.
for key, var in KEYS:
    helpkey = {"telegram_allowed_users": "web_allowed_users_help",
               "discord_allowed_users": "web_discord_allowed_users_help"}[key]
    for saved in ([], ["222"]):
        c = load({key: saved}, "111")
        p = page(c)
        def on_page(text, p=p):
            return text in p or text.replace("'", "&#x27;") in p
        checks[f"{key} {saved}: with env names the hint is not 'leave empty to allow anyone'"] = (
            not on_page(en(helpkey))
            and on_page(en(helpkey + "_env", var=var)))
    c = load({key: ["222"]}, None)
    p = page(c)
    checks[f"{key}: without env names the hint is the old one"] = (
        en(helpkey) in p or en(helpkey).replace("'", "&#x27;") in p)

# A save that is refused for another reason leaves no mark behind: the next
# unrelated save keeps the saved list in settings.json.
for key, var in KEYS:
    c = load({key: ["111"], "bot_label": "x"}, "111")
    post(c, f"{key}=&webhook_url=ftp://bad&discord_webhook=ftp://bad")
    checks[f"{key}: a refused save does not mark the list as the environment's"] = (
        key not in getattr(c, "_allow_from_env", set()))
    post(c, "bot_label=y")
    checks[f"{key}: ... so the next unrelated save keeps the saved list"] = (
        on_disk(c, key) == ["111"])
    # a restore that fails after the settings were applied is rolled back
    # with its mark
    c = load({key: ["111"], "bot_label": "x"}, "111")
    st = store()
    st.save_pinned = lambda names: False
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            backup.restore({"settings": {key: []}, "pinned": ["a"]}, c, st,
                           cm.PERSISTENT_KEYS)
    except backup.RestoreFailed:
        pass
    checks[f"{key}: a restore rolled back leaves no mark behind"] = (
        key not in getattr(c, "_allow_from_env", set()))
    c.bot_label = "y"
    c.save_persistent()
    checks[f"{key}: ... so the next save keeps the saved list"] = (
        on_disk(c, key) == ["111"])
    # a restore that goes through still marks (the names stand in for [])
    c = load({key: ["222"]}, "111")
    with contextlib.redirect_stdout(io.StringIO()):
        backup.restore({"settings": {key: []}}, c, store(),
                       cm.PERSISTENT_KEYS)
    checks[f"{key}: a restore that goes through marks the list"] = (
        key in getattr(c, "_allow_from_env", set()))

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
