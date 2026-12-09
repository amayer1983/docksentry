#!/usr/bin/env python3
"""The small findings of the 3.0 audit that changed behaviour (F6).

One procedure for the findings A28–A84 that were measured and fixed in
F6, each driven through the code that carries it, with the counter-
direction beside it. The findings that only needed a sentence, a
comment or a check elsewhere live where they belong
(test_update_window_enforcement, test_changelog_versions,
test_cleanup_queue, test_single_update_report, test_web_signin_guard,
test_web_cleanup_hosts, test_checkimages, test_guard_mutations).

  A28  the webhook probe's address is no longer in the audit log in the
       clear (a Slack hook carries its secret in the path);
  A29  Telegram's restore answer escapes the underscores of the setting
       names it lists (legacy Markdown made `discord_bot_token` italic);
  A35  the allow-list sentence sends people to Connections, where those
       lists are, in every language; the start-log line too;
  A38  Discord's Cancel follows the owner rule;
  A39  the heartbeat's start line says the interval it really keeps;
  A40  a batch's and a check's opening is sent once and never held;
  A41  a status cut for length keeps the heading of the host whose lines
       are left;
  A42  a canonical Docker Hub key with credentials is not called
       anonymous because another spelling is there too;
  A43  an inspect that times out after a listing that answered does not
       mark the host unreachable;
  A46  a note an earlier version left in the local journal for a remote
       host is acted on against that host, not the local one (A47 too);
  A50  "all up to date" / "no pending updates" only when every host it
       covered could be checked;
  A51  a button whose data is too long for Telegram is left out, not the
       whole message;
  A52  Telegram's confirmations run on a monotonic clock;
  A53  a one-try message that did not go out is named in the log;
  A54  the Telegram audit seam reads the command word like the router,
       and records nothing for another bot;
  A55  /help for an alias (/dryrun) is the command's help;
  A56  `/help /` is the overview;
  A71  the release channel ranks an rc above a later-numbered beta;
  A84  no code span inside an italic paragraph in a chat string.

Measured red on f413747 (the tree before F6), no traceback.
"""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "app"))

checks = {}


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


def section(name, fn):
    """Run one finding's checks; one that raises is red, not a crash."""
    try:
        fn()
    except Exception as e:                                  # noqa: BLE001
        import traceback
        tb = traceback.extract_tb(e.__traceback__)[-1]
        checks[f"{name} ran"] = False
        print(f"      → {name}: {type(e).__name__}: {e} "
              f"({os.path.basename(tb.filename)}:{tb.lineno})")


def quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


def en(key, **kw):
    from i18n import get_translator
    return get_translator("en")(key, **kw)


def tg_bot(api=None):
    """A real TelegramBot without __init__: config, translator and the
    HTTP call stood in."""
    from telegram_bot import TelegramBot
    b = TelegramBot.__new__(TelegramBot)
    b.config = types.SimpleNamespace(
        bot_token="t", chat_id="-1", telegram_topic_id=None, bot_label="",
        channel_telegram_enabled=True, language="en")
    b._migrated_chat_id = None
    b._migration_notice_pending = False
    b.t = en
    b.hosts = None
    sent = []

    def _api(method, data, timeout=None, once=False, answer=None):
        sent.append((method, dict(data), once))
        return api(method, data) if api else {"ok": True, "result": {
            "message_id": len(sent)}}
    b.api_call = _api
    return b, sent


# ── A28 ──────────────────────────────────────────────────────────────
def a28():
    import webprobe as w
    from audit import AuditLog
    inst = w.Instance(w.real_config(password="pw"))
    path = os.path.join(tempfile.mkdtemp(prefix="f6-audit-"), "audit.json")
    inst.server.audit = AuditLog(types.SimpleNamespace(audit_file=path))
    hook = "https://hooks.slack.com/services/T0/B0/XXXXSECRET"
    r = inst.post_form("/api/test_webhook", {"kind": "bogus", "url": hook},
                       headers=w.basic("admin", "pw"))
    raw = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
    entries = json.loads(raw) if raw else []
    probe = [e for e in entries if e.get("action") == "/api/test_webhook"]
    check("A28 the webhook probe is audited",
          r.status == 200 and len(probe) == 1, f"{r!r} {entries!r}")
    check("A28 …without the webhook address in the file",
          probe and "XXXXSECRET" not in raw and "hooks.slack.com" not in raw,
          raw[:300])
    check("A28 …and with what was probed (kind) still there",
          probe and probe[0].get("detail", {}).get("kind") == "bogus",
          repr(probe))
    # The other way: a container's link (`/api/link` sends `url` too) is
    # no secret and stays readable — the same redaction, the same key.
    log2 = AuditLog(types.SimpleNamespace(audit_file=path + ".2"))
    log2.record("web", "admin", "/api/link", "web",
                {"name": ["web"], "url": ["https://example.org/x"]})
    got = json.load(open(path + ".2", encoding="utf-8"))
    check("A28 …while a container link's address stays readable",
          got and got[-1]["detail"].get("url") == "https://example.org/x",
          repr(got))


# ── A29 ──────────────────────────────────────────────────────────────
def _outside_code(text):
    return "".join(text.split("`")[0::2])


def a29():
    import webprobe as w
    from container_store import ContainerStore
    import backup
    import config as config_mod
    from telegram_bot import TelegramBot
    cfg = w.real_config()
    bundle = {"schema_version": 1, "docksentry_version": "x",
              "settings": {"language": "en"},
              "secrets_omitted": ["discord_bot_token", "gotify_token"],
              "update_windows": {"web": {"start": "02:00", "end": "04:00",
                                         "weekdays": []}},
              "ask_major": ["web"]}
    tb = TelegramBot.__new__(TelegramBot)
    tb.config, tb.store = cfg, ContainerStore(cfg)
    tb.t = en
    tb._pending_restores = {"tok": {"bundle": json.loads(json.dumps(bundle)),
                                    "created": 9e18, "user": "1"}}
    tb.STOP_CONFIRM_TTL = 9e18
    text, _applied = quiet(tb._do_restore, "tok")
    plain = _outside_code(text)
    bare = re.findall(r"(?<!\\)_", plain)
    check("A29 Telegram's restore answer has no bare underscore outside "
          "code (legacy Markdown reads a pair as italics)",
          not bare, repr(text))
    check("A29 …and still names the setting as it is typed",
          "discord\\_bot\\_token" in text
          and text.replace("\\_", "_").count("discord_bot_token") == 1,
          repr(text))
    # The other way: the Web import shows the same sentences as plain
    # text, and gets them without backslashes.
    cfg2 = w.real_config()
    restored, errors, _d = quiet(
        backup.restore, json.loads(json.dumps(bundle)), cfg2,
        ContainerStore(cfg2), config_mod.PERSISTENT_KEYS, t=en)
    check("A29 …while backup.restore's own words (the Web's) carry no "
          "escapes", not any("\\" in s for s in restored + errors)
          and any("discord_bot_token" in s for s in errors),
          repr(errors))


# ── A35 ──────────────────────────────────────────────────────────────
#: Where each language's sentence now sends people, and the words for
#: the Settings page it named before (F6).
A35_PAGE = {
    "ar": ("في الاتصالات", "في الإعدادات"),
    "de": ("unter Verbindungen", "unter Einstellungen"),
    "en": ("under Connections", "under Settings"),
    "es": ("en Conexiones", "en Ajustes"),
    "fr": ("dans les Connexions", "dans les Paramètres"),
    "hi": ("कनेक्शन में", "सेटिंग्स में"),
    "it": ("nelle Connessioni", "nelle Impostazioni"),
    "ja": ("接続で設定し直す", "設定で設定し直す"),
    "ko": ("연결에서", "설정에서"),
    "nl": ("onder Verbindingen", "onder Instellingen"),
    "pl": ("w Połączeniach", "w Ustawieniach"),
    "pt": ("em Ligações", "em Configurações"),
    "ru": ("в Подключениях", "в Настройках"),
    "tr": ("Bağlantılar'da", "Ayarlar'da"),
    "uk": ("в Підключеннях", "в Налаштуваннях"),
    "zh": ("在“连接”中", "在“设置”中"),
}


def a35():
    import glob
    lang_dir = os.path.join(HERE, "..", "app", "lang")
    files = sorted(glob.glob(os.path.join(lang_dir, "*.json")))
    wrong = []
    for f in files:
        code = os.path.basename(f)[:-5]
        d = json.load(open(f, encoding="utf-8"))
        s = d.get("restore_settings_as_is", "")
        new, old = A35_PAGE.get(code, ("?", "?"))
        if new not in s or old in s or not d.get(
                "web_nav_connections", "#")[:2] in s:
            wrong.append(code)
    check("A35 the allow-list sentence names Connections in every "
          "language", not wrong and len(files) == len(A35_PAGE),
          f"still Settings / no Connections: {wrong}")
    import config as config_mod
    check("A35 …and the start-log line too, for the allow lists and the "
          "guild id; the password stays under Settings",
          all(config_mod.page_of(k) == "Connections"
              for k in ("telegram_allowed_users", "discord_allowed_users",
                        "discord_guild_id"))
          and config_mod.page_of("web_password") == "Settings"
          and config_mod.page_of("api_tokens") != "Settings")


# ── F9: the pre-tag audit of 3.0.0-beta.1 ────────────────────────────
def f9_api_tokens():
    import config as config_mod
    # P11: the documented form, "name:token", was left out at the start:
    # only dicts were kept, and every scraper got 401.
    check("F9 P11 a saved api_tokens list in the documented form "
          "name:token is kept as it is",
          config_mod.check_setting("api_tokens", ["prom:abc", "graf:x"])
          == (["prom:abc", "graf:x"], None),
          repr(config_mod.check_setting("api_tokens", ["prom:abc"])))
    got, note = config_mod.check_setting(
        "api_tokens", ["prom:abc", {"name": "x"}, "no-token", "empty:", 7])
    # F12: a dict was kept, and the token reader takes strings only, so
    # every request that carried a token raised. Left out now, and said.
    check("F9 P11 / F12 …an entry without a token, a dict and a number are "
          "left out and said",
          got == ["prom:abc"] and note == "4 entries left out",
          f"{got!r} {note!r}")
    # P15/P27: a damaged value sent people to Settings, which has no
    # field for the tokens; only API_TOKENS sets them.
    c = config_mod.Config.__new__(config_mod.Config)
    c.settings_file = "/data/settings.json"
    c.api_tokens = []
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        c._apply_saved("api_tokens", 5)
    said = out.getvalue()
    check("F9 P15 a damaged api_tokens: the start log names API_TOKENS, "
          "not a page that cannot set it",
          "API_TOKENS environment variable" in said
          and "under Settings" not in said
          and c.api_tokens == 5, repr(said))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        c._apply_saved("web_password", {"not": "text"})
    check("F9 P15 …the password still under Settings",
          "set it again under Settings" in out.getvalue(),
          repr(out.getvalue()))
    # F12: that advice, followed. The saved value is left as it is and
    # outranks API_TOKENS, so "set API_TOKENS" changed nothing; the line
    # says to take the key out of settings.json, and that is what works.
    import tempfile as _tf
    import shutil as _sh
    data = _tf.mkdtemp(prefix="f12-m8-")
    keep = {k: os.environ.get(k) for k in ("DATA_DIR", "API_TOKENS",
                                           "WEB_UI")}
    try:
        os.environ.update({"DATA_DIR": data, "API_TOKENS": "prom:tok123",
                           "WEB_UI": "true"})
        path = os.path.join(data, "settings.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"api_tokens": 5}, f)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            before = config_mod.Config.from_env().api_tokens
        line = next((ln for ln in out.getvalue().splitlines()
                     if "api_tokens" in ln), "")
        says_out = ('take "api_tokens" out of settings.json' in line)
        if says_out:
            with open(path, encoding="utf-8") as f:
                saved = json.load(f)
            saved.pop("api_tokens", None)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(saved, f)
        with contextlib.redirect_stdout(io.StringIO()):
            after = config_mod.Config.from_env().api_tokens
        check("F12: a saved api_tokens that cannot be used, API_TOKENS set — "
              "the start log says to take the key out of settings.json, and "
              "done, API_TOKENS applies",
              before == 5 and says_out and after == ["prom:tok123"],
              f"before {before!r}, line {line!r}, after {after!r}")
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _sh.rmtree(data, ignore_errors=True)
    # F12: no request that carries a token may raise on what is saved.
    import webprobe as w
    for saved, label in (([{"name": "x"}, 7, "prom:abc"], "a list with a "
                          "dict and a number"), (5, "a number")):
        cfg = w.real_config(password="hunter2")
        cfg.api_tokens = saved
        inst = w.Instance(cfg)
        try:
            r1 = inst.request("GET", "/metrics?token=abc", addr="10.9.0.1")
            r2 = inst.request("GET", "/metrics?token=nope", addr="10.9.0.2")
            got = (r1.status, r2.status)
        except Exception as e:                              # noqa: BLE001
            got = repr(e)
        want = (200, 401) if isinstance(saved, list) else (401, 401)
        check(f"F12: api_tokens holding {label} — a token request does not "
              f"raise; the right string token gets in, any other is refused",
              got == want, f"got {got!r}")


def f9_docs():
    # P30: the "use the environment value" button switches the username
    # to WEB_USERNAME without the current password as well; the sentence
    # named the password alone.
    doc = open(os.path.join(HERE, "..", "docs", "web-ui.md"),
               encoding="utf-8").read()
    line = next((ln for ln in doc.splitlines()
                 if '"use the environment value" button' in ln), "")
    check("F9 P30 docs/web-ui.md: the environment button changes the "
          "username without the current password too, and says so",
          "WEB_USERNAME" in line and "username" in line.split("button")[1],
          repr(line))


def f9_restore_cancel():
    # P28: Telegram's restore Cancel had no owner check, so somebody
    # else's press removed the offer and the owner had to upload the
    # file again. Discord's Cancel and Telegram's own Restore check.
    import confirm
    b, sent = tg_bot()
    answered, removed = [], []
    b.answer_callback = lambda cid, text="": answered.append(text)
    b.remove_buttons = lambda chat, msg: removed.append(msg)
    b._pending_restores = {}
    tok = confirm.offer(b._pending_restores, {"bundle": {}}, 111,
                        time.monotonic(), single=True)
    quiet(b._cb_restore_cancel, {"id": "c"}, f"restore_cancel:{tok}", 222,
          9, -1, None, None)
    check("F9 P28 Telegram: somebody else's Cancel on a restore is refused "
          "as not theirs",
          answered == [en("restore_not_yours")], repr(answered))
    check("F9 P28 …the offer and its buttons stay for the owner",
          tok in b._pending_restores and removed == [],
          f"{b._pending_restores!r} {removed!r}")
    answered.clear()
    quiet(b._cb_restore_cancel, {"id": "c"}, f"restore_cancel:{tok}", 111,
          9, -1, None, None)
    check("F9 P28 …while the owner's Cancel cancels it",
          answered == [en("restore_cancelled")]
          and tok not in b._pending_restores and removed == [9],
          f"{answered!r} {b._pending_restores!r} {removed!r}")
    answered.clear()
    quiet(b._cb_restore_cancel, {"id": "c"}, "restore_cancel", 222, 9, -1,
          None, None)
    check("F9 P28 …and a Cancel from a message before tokens says "
          "cancelled, as before", answered == [en("restore_cancelled")],
          repr(answered))


# ── A38 ──────────────────────────────────────────────────────────────
def a38():
    from discord_bot import DiscordBot
    d = DiscordBot.__new__(DiscordBot)
    d.config = types.SimpleNamespace(language="en")
    d._confirmations = {}
    owner = {"member": {"user": {"id": "owner"}}, "token": "itok"}
    stranger = {"member": {"user": {"id": "other"}}, "token": "itok2"}
    tok = d._new_confirmation("stop", {"names": ["db"]}, owner)
    said = quiet(d._on_component, f"ds:cancel:{tok}", stranger)
    check("A38 Discord: somebody else's Cancel is refused as not theirs",
          said == en("chan_confirm_not_yours"), repr(said))
    check("A38 …and the question stays for its owner",
          tok in d._confirmations)
    said = quiet(d._on_component, f"ds:cancel:{tok}", owner)
    check("A38 …while the owner's Cancel cancels it",
          said == en("chan_cancelled") and tok not in d._confirmations,
          repr(said))
    said = quiet(d._on_component, "ds:cancel:gone", stranger)
    check("A38 …and a Cancel on a question that is gone says cancelled, "
          "as before", said == en("chan_cancelled"), repr(said))


# ── A39 ──────────────────────────────────────────────────────────────
def a39():
    import heartbeat

    def gaps(interval):
        now = [0.0]
        hb = heartbeat.Heartbeat(
            "https://hc.example/x", interval, clock=lambda: now[0],
            spawn=lambda f: types.SimpleNamespace(is_alive=lambda: False),
            log=lambda *a: None)
        at = []
        for _ in range(40):
            if hb.beat():
                at.append(now[0])
            now[0] += 30.05             # one loop round, as measured
        return [round(b - a) for a, b in zip(at, at[1:])]

    def line(interval):
        cfg = types.SimpleNamespace(heartbeat_url="https://hc.example/x",
                                    heartbeat_interval=interval)
        return heartbeat.startup_line(cfg)

    g61, g45, g60 = gaps(61), gaps(45), gaps(60)
    check("A39 HEARTBEAT_INTERVAL=61 pings every 90 s on 30-s rounds "
          "(measured)", set(g61) == {90}, repr(g61))
    check("A39 …and the start line says so",
          "about every 90 s" in line(61), line(61))
    check("A39 …45 → 60 s, said too", set(g45) == {60}
          and "about every 60 s" in line(45), f"{g45} {line(45)}")
    check("A39 …while 60 s is kept and said as it is",
          set(g60) == {60} and "in practice" not in line(60)
          and "every 60 s" in line(60), f"{g60} {line(60)}")


# ── A40 ──────────────────────────────────────────────────────────────
def a40():
    import notify_retry
    import live_status
    from telegram_bot import batch_status
    held = []
    real = notify_retry.remember
    notify_retry.remember = (lambda channel, text, send, still_wanted=None:
                             held.append(text))
    try:
        b, sent = tg_bot(api=lambda m, d: None)     # Telegram does not answer
        st = batch_status(b)
        quiet(st.step, [], "web", ["db"], 0, 2)
        check("A40 a batch's opening that gets no answer is not held for "
              "redelivery", held == [] and sent, f"held {held!r}")
        check("A40 …it was one attempt", [s[2] for s in sent] == [True],
              repr(sent))
        del held[:]
        del sent[:]
        cs = live_status.CheckStatus(b, t=en, hosts=["local", "nas"])
        quiet(cs.begin)
        check("A40 …nor a check's opening", held == [] and sent
              and all(s[2] for s in sent), f"held {held!r} {sent!r}")
        del held[:]
        quiet(st.say, "Update result")
        check("A40 …while the batch's result, sent the ordinary way, is "
              "still held", held == ["Update result"], repr(held))
    finally:
        notify_retry.remember = real


# ── A41 ──────────────────────────────────────────────────────────────
def a41():
    import live_status
    nas = [f"✅ `app{i:02d}`: updated to 1.2.3 — {'x' * 30}"
           for i in range(75)]
    pve = [f"✅ `vm{i}`: updated" for i in range(5)]
    shown, _raw = live_status.shape([("nas", nas), ("pve", pve)])
    text = live_status.render("⏳ Updating · 80/81", shown, "last", [])
    body = text.split("\n\n", 1)[1].split("\n")
    check("A41 a status cut for length: the line after '… N' names the "
          "host the lines below it belong to",
          body[0].startswith("… ") and body[1] == "🖥 `nas`"
          and body[2].startswith("✅ `app"), repr(body[:3]))
    check("A41 …and it still fits", len(text) <= live_status.LIMIT,
          len(text))
    short, _r = live_status.shape([("nas", nas[:3]), ("pve", pve)])
    t2 = live_status.render("⏳ Updating · 8/9", short, "last", [])
    check("A41 …while a status that fits shows each heading once",
          t2.count("🖥 `nas`") == 1 and t2.count("🖥 `pve`") == 1
          and "… " not in t2, t2)
    _t, cut = live_status.render_cut("h", [f"line {i} " + "y" * 60
                                           for i in range(80)])
    check("A41 …and a cut without headings counts as before",
          cut > 0 and "🖥" not in _t, repr(_t[:60]))


# ── A42 ──────────────────────────────────────────────────────────────
def a42():
    import main as _main
    d = tempfile.mkdtemp(prefix="f6-dcfg-")
    keep = os.environ.get("DOCKER_CONFIG")
    os.environ["DOCKER_CONFIG"] = d
    try:
        def notes(auths):
            with open(os.path.join(d, "config.json"), "w") as f:
                json.dump({"auths": auths}, f)
            return _main.docker_credentials_notes()
        both = notes({"https://index.docker.io/v1/": {"auth": "dTpw"},
                      "docker.io": {"auth": "dTpw"}})
        check("A42 Docker Hub under the canonical key and 'docker.io': no "
              "line calls the pulls anonymous",
              any("credentials for docker.io" in n for n in both)
              and not any("anonymous" in n for n in both), repr(both))
        alone = notes({"docker.io": {"auth": "dTpw"}})
        check("A42 …while 'docker.io' alone still says docker pull does "
              "not read it", any("anonymous" in n for n in alone),
              repr(alone))
    finally:
        if keep is None:
            os.environ.pop("DOCKER_CONFIG", None)
        else:
            os.environ["DOCKER_CONFIG"] = keep


# ── A43 ──────────────────────────────────────────────────────────────
def a43():
    import hosts
    import monitor
    host = types.SimpleNamespace(name="nas", is_local=False)

    class Slow:
        def __init__(self, where):
            self.where = where

        def ps(self, all=True, fmt="", timeout=None):
            if self.where == "ps":
                raise subprocess.TimeoutExpired(["docker", "ps"], 30)
            return types.SimpleNamespace(returncode=0, stdout="web\n",
                                         stderr="")

        def inspect(self, names, timeout=None):
            raise subprocess.TimeoutExpired(["docker", "inspect"], 30)

    cfg = types.SimpleNamespace(monitor_enabled=True,
                                monitor_events_enabled=False,
                                exclude_containers=[],
                                monitor_events_file="")
    bot = types.SimpleNamespace(t=en, notifier=None)

    def run(where):
        hosts.forget_unreachable()
        m = monitor.ContainerMonitor(cfg, object(), bot,
                                     backend=Slow(where), host=host)
        snap = m.snapshot()
        m._remember_host()
        return snap, hosts.remembered_dead(host)

    snap, dead = run("inspect")
    check("A43 an inspect that times out after a listing that answered "
          "does not mark the host unreachable", snap is None and dead is None,
          repr(dead))
    snap, dead = run("ps")
    check("A43 …while a listing that times out still does",
          snap is None and dead is not None, repr(dead))
    hosts.forget_unreachable()


# ── A46 / A47 ────────────────────────────────────────────────────────
def a46():
    import recovery

    class B:
        def __init__(self, names):
            self.names = list(names)
            self.calls = []

        def ps(self, **kw):
            return types.SimpleNamespace(returncode=0,
                                         stdout="\n".join(self.names))

        def rename(self, old, new, **kw):
            self.calls.append(("rename", old, new))
            self.names = [new if n == old else n for n in self.names]
            return types.SimpleNamespace(returncode=0, stderr="")

        def rm(self, name, **kw):
            self.calls.append(("rm", name))
            return types.SimpleNamespace(returncode=0, stderr="")

        def run(self, args, **kw):
            self.calls.append(tuple(args))
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def world(rec, local_names, nas_names):
        d = tempfile.mkdtemp(prefix="f6-rec-")
        cfg = types.SimpleNamespace(
            inflight_file=os.path.join(d, "update_inflight.json"))
        json.dump(dict(rec, ts=time.time()), open(cfg.inflight_file, "w"))
        loc, nas = B(local_names), B(nas_names)
        hs = [types.SimpleNamespace(name="local", backend=loc,
                                    is_local=True),
              types.SimpleNamespace(name="nas", backend=nas,
                                    is_local=False)]
        msg = quiet(recovery.recover_interrupted_updates, cfg, hs, en)
        return msg, loc, nas, cfg

    note = {"name": "web", "old_name": "web_old", "host": "nas",
            "image": "nginx:1", "rename_sent": True}
    msg, loc, nas, cfg = world(note, ["web_old", "db"], ["web_old"])
    check("A46 an earlier version's note for `web @nas` in the local "
          "journal is not acted on against the local host",
          loc.calls == [], repr(loc.calls))
    check("A46 …it brings `web` back on nas", "web" in nas.names
          and ("start", "web") in nas.calls, repr(nas.calls))
    check("A46 …and says so with the host", "web @nas" in msg, repr(msg))
    msg, loc, nas, cfg = world(note, ["web", "db"], ["web_old"])
    check("A47 …also when the local host runs a `web` of its own: nothing "
          "dropped without a word", "web" in nas.names and loc.calls == []
          and "web @nas" in msg, f"{msg!r} {nas.calls!r}")
    # nas has a note of its own already: the earlier version's stays where
    # it is, and is still not acted on against the local host.
    d = tempfile.mkdtemp(prefix="f6-rec-")
    cfg = types.SimpleNamespace(
        inflight_file=os.path.join(d, "update_inflight.json"))
    json.dump(dict(note, ts=time.time()), open(cfg.inflight_file, "w"))
    json.dump({"name": "db", "old_name": "db_old", "host": "nas",
               "ts": time.time(), "rename_sent": True},
              open(recovery.inflight_path(cfg, "nas"), "w"))
    loc, nas = B(["web_old", "db"]), B(["db_old", "web_old"])
    hs = [types.SimpleNamespace(name="local", backend=loc, is_local=True),
          types.SimpleNamespace(name="nas", backend=nas, is_local=False)]
    quiet(recovery.recover_interrupted_updates, cfg, hs, en)
    check("A46 …a note nas has already: the earlier one is left alone, not "
          "acted on locally", loc.calls == []
          and os.path.exists(cfg.inflight_file)
          and ("rename", "db_old", "db") in nas.calls,
          f"{loc.calls!r} {nas.calls!r}")
    # The other way: a note this version wrote for the local host.
    local_note = dict(note, host="local")
    msg, loc, nas, cfg = world(local_note, ["web_old", "db"], ["web_old"])
    check("A46 …while a local note is still acted on locally",
          ("rename", "web_old", "web") in loc.calls and nas.calls == [],
          f"{loc.calls!r} {nas.calls!r}")


# ── A50 ──────────────────────────────────────────────────────────────
def a50():
    import test_telegram_dispatch_matrix as m

    def out(setup, text):
        rec = m.run_row(setup, text)
        rec = rec[0] if isinstance(rec, tuple) else rec
        return rec["out"]

    up = en("all_up_to_date")
    o = quiet(out, "multi", "/dryrun @dead")
    check("A50 /dryrun on a dead host: no 'all images are up to date'",
          up not in o and any("`dead` unreachable" in x for x in o), repr(o))
    o = quiet(out, "multi", "/dryrun @flaky")
    check("A50 …nor on a host whose check failed", up not in o, repr(o))
    o = quiet(out, "multi", "/check web* @flaky")
    check("A50 /check <glob> on a host whose check failed: not 'up to "
          "date'", not any("are up to date" in x for x in o)
          and any("could not be checked" in x for x in o), repr(o))
    o = quiet(out, "multi", "/update web* @flaky")
    check("A50 /update <glob> there: not 'no pending updates'",
          not any("No pending updates among" in x for x in o)
          and any("could not be checked" in x for x in o), repr(o))
    want = en("check_scoped_uptodate", count=1, pattern="db*")
    for setup in ("multi", "single"):
        o = quiet(out, setup, "/check db*")
        check(f"A50 …while /check db* [{setup}] (every host it checked "
              f"answered) still says it", want in o, repr(o))
    o = quiet(out, "single", "/update db*")
    check("A50 …and /update db* still says there is nothing to update",
          any(x.startswith(en("update_scoped_none", pattern="db*"))
              for x in o), repr(o))

    # A40 + A50 together (review of F6): the check's opening is sent once
    # and never held, so it may be lost; then there is no status to name
    # the hosts in. Before F6 the closing "all up to date" covered the
    # hosts that answered; since A50 it is held back when one failed, and
    # those hosts must then be named on their own. Measured on 9d39e7e:
    # `/dryrun @all` said only the three failed hosts.
    def lost_opening(text, fine, lose=True):
        import hosts as hostslib
        hostslib.forget_unreachable()
        m.EVENTS.clear()
        saved = {n: m.OUTDATED[n] for n in fine}
        for n in fine:
            m.OUTDATED[n] = set()
        real_clock = hostslib.time
        hostslib.time = m._FrozenClock
        try:
            bot, checker, backends, log, data = m.build("multi")
            real_send = bot.send_message

            def send(text, *a, once=False, silent=False, **kw):
                if lose and once and not silent:
                    return None                     # the opening is lost
                return real_send(text, *a, once=once, silent=silent, **kw)
            bot.send_message = send
            return m._drive(bot, checker, backends, log, data, text)["out"]
        finally:
            hostslib.time = real_clock
            m.OUTDATED.update(saved)

    def named(o, host):
        return any(en("host_check_uptodate", host=host) in x for x in o)

    o = quiet(lost_opening, "/dryrun @all", ("local", "nas"))
    check("A50 /dryrun @all with its opening lost and a host failed: the "
          "hosts that are up to date are still named",
          named(o, "local") and named(o, "nas") and up not in o, repr(o))
    o = quiet(lost_opening, "/check web* @all", ("local", "nas"))
    check("A50 /check web* @all there too",
          named(o, "local") and named(o, "nas")
          and not any("are up to date" in x for x in o), repr(o))
    # The other way: every host answered, so the closing line still says
    # it, once, and no host is named on its own beside it.
    # With the opening there the status names them, and only there.
    o = quiet(lost_opening, "/dryrun @all", ("local", "nas"), lose=False)
    check("A50 …with the status there, the hosts are named in it and in "
          "no message of their own",
          any(named([x], "local") for x in o if x.startswith("<edit>"))
          and not any(named([x], "local") or named([x], "nas")
                      for x in o if not x.startswith("<")), repr(o))
    o = quiet(lost_opening, "/dryrun @local", ("local",))
    check("A50 …while /dryrun @local with nothing failed keeps the one "
          "closing line", up in o and not named(o, "local"), repr(o))


# ── A51 ──────────────────────────────────────────────────────────────
def a51():
    b, sent = tg_bot()
    long_name = "a" * 60
    kb = {"inline_keyboard": [
        [{"text": "web", "callback_data": "update_one:web"},
         {"text": long_name, "callback_data": f"update_one:nas/{long_name}"}],
        [{"text": "all", "callback_data": "update_all:x"}]]}
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        b.send_message("Updates available", reply_markup=kb)
    sent_kb = [json.loads(d["reply_markup"]) for _m, d, _o in sent
               if "reply_markup" in d]
    datas = [btn["callback_data"] for k in sent_kb
             for row in k["inline_keyboard"] for btn in row]
    check("A51 a button whose data is over 64 bytes is left out, the "
          "message goes out", len(sent) == 1 and sent_kb
          and all(len(x.encode()) <= 64 for x in datas), repr(datas))
    check("A51 …the other buttons stay",
          datas == ["update_one:web", "update_all:x"], repr(datas))
    check("A51 …and the log says which", long_name in log.getvalue(),
          log.getvalue())


# ── A52 ──────────────────────────────────────────────────────────────
def a52():
    import telegram_bot
    wall, mono = [1.0e9], [5000.0]
    real_time = telegram_bot.time
    telegram_bot.time = types.SimpleNamespace(
        time=lambda: wall[0], monotonic=lambda: mono[0],
        sleep=lambda s: None)
    try:
        b, _sent = tg_bot()
        b._now = lambda: mono[0]
        said, toasts = [], []
        b.send_message = lambda text, **kw: said.append(text)
        b.answer_callback = lambda cid, text="", **kw: toasts.append(text)
        b.remove_buttons = lambda *a, **kw: None
        b._resolve_targets = lambda raw, write=False: (raw, None, "REACHED")

        def offer_then_press(real_s, wall_s):
            del said[:]
            q = types.SimpleNamespace(key="confirm_stop", params={"name": "db"})
            b._offer_stop("db", "db", q, asker="7")
            tok = next(iter(b._pending_stops), None)
            if tok is None:
                check("A52 the /stop question was offered", False,
                      repr(b._pending_stops))
                return list(said)
            mono[0] += real_s
            wall[0] += wall_s
            del said[:]
            b._cb_stop_go({"id": "c"}, f"stop_go:{tok}", "7", 1, 1,
                          None, None)
            return list(said)

        late = offer_then_press(70 * 60, 70 * 60 - 3600)
        check("A52 a /stop question 70 minutes old is gone, even after the "
              "wall clock went back an hour",
              en("chan_confirm_expired") in late and "REACHED" not in late,
              repr(late))
        soon = offer_then_press(60, 60 + 20 * 60)
        check("A52 …and one a minute old still stops, after the wall clock "
              "jumped forward 20 minutes", "REACHED" in soon, repr(soon))
        plain = offer_then_press(16 * 60, 16 * 60)
        check("A52 …and with no jump, 16 minutes is gone as before",
              en("chan_confirm_expired") in plain, repr(plain))
    finally:
        telegram_bot.time = real_time


# ── A53 ──────────────────────────────────────────────────────────────
def a53():
    b, _sent = tg_bot(api=lambda m, d: None)
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        b.send_message("❌ `web`: failed", once=True)
    said = log.getvalue()
    check("A53 a one-try message that did not go out is named in the log",
          "❌ `web`: failed" in said, said)
    check("A53 …and not called a status message",
          "status message" not in said, said)


# ── A54 ──────────────────────────────────────────────────────────────
def a54():
    from telegram_bot import TelegramBot

    def entry(text):
        written = []

        class _Rec:
            def record(self, source, actor, action, target="", detail=None):
                written.append((action, target))

        class _Cfg:
            language = "en"
            bot_token = ""
            chat_id = "1"

            def __getattr__(self, name):
                return ""

        bot = TelegramBot.__new__(TelegramBot)
        bot.config = _Cfg()
        bot.t = en
        bot.audit = _Rec()
        bot._check_auth = lambda chat_id, uid, kind="message": True
        bot._help_alias = lambda t: t
        bot.bot_username = "dsbot"
        bot.hosts = None
        bot.send_message = lambda *a, **kw: None
        for n in ("log", "announce", "_say_once"):
            setattr(bot, n, lambda *a, **kw: None)
        try:
            quiet(bot._handle_message, {"text": text, "from": {"id": "4711"},
                                        "chat": {"id": 1}}, None, None)
        except Exception:                                   # noqa: BLE001
            pass        # the dispatch behind the seam, not measured here
        return written

    check("A54 '/stop\\nportainer' is recorded as /stop portainer",
          entry("/stop\nportainer") == [("/stop", "portainer")],
          repr(entry("/stop\nportainer")))
    check("A54 …a command for another bot is not recorded",
          entry("/stop@otherbot portainer") == [],
          repr(entry("/stop@otherbot portainer")))
    check("A54 …one for this bot is, without the bot's name",
          entry("/stop@dsbot portainer") == [("/stop", "portainer")],
          repr(entry("/stop@dsbot portainer")))
    check("A54 …and a plain one as before",
          entry("/stop portainer") == [("/stop", "portainer")])


# ── A55 / A56 ────────────────────────────────────────────────────────
def a55():
    b, _sent = tg_bot()
    said = []
    b.send_message = lambda text, **kw: said.append(text)
    import commands
    check_detail = commands.for_word("check").detail_key
    quiet(b._cmd_help_detail, "/help dryrun", None, None, 1)
    check("A55 /help dryrun is the help of /check, whose word it is",
          said == [en(check_detail)], repr(said)[:200])
    del said[:]
    quiet(b._cmd_help_detail, "/help /", None, None, 1)
    over = list(said)
    del said[:]
    quiet(b._cmd_help, "/help", None, None, 1)
    check("A56 `/help /` is the overview, not 'Unknown command `/None`'",
          over == said and said and "/None" not in over[0],
          repr(over)[:200])
    # Since `/help /` answers the overview, a bare /help sent to the
    # detail would answer it too, and T2 can no longer tell the two
    # routes apart. The route table is what keeps them apart: asked here.
    from telegram_bot import TelegramBot, _text_route

    def route(text):
        r = _text_route(TelegramBot._TEXT_ROUTES, text)[1]
        return r[0] if r else None
    check("A56 …and bare /help (with or without whitespace after it) is "
          "routed to the overview, `/help pin` to the detail",
          [route(x) for x in ("/help", "/help ", "/help\n", "/help pin")]
          == ["_cmd_help", "_cmd_help", "_cmd_help", "_cmd_help_detail"],
          repr([route(x) for x in ("/help", "/help ", "/help\n",
                                   "/help pin")]))
    del said[:]
    quiet(b._cmd_help_detail, "/help nosuch", None, None, 1)
    check("A55 …while an unknown word is still unknown",
          said and said[0].startswith(en("help_detail_unknown", cmd="nosuch",
                                         valid="")[:20]), repr(said)[:200])


# ── A71 ──────────────────────────────────────────────────────────────
def a71():
    import release_channel as rc
    tags = ["3.0.0-beta.1", "3.0.0-beta.5", "3.0.0-rc.1", "2.20.0"]
    check("A71 an rc after a later-numbered beta moves `beta`",
          rc.channel("3.0.0-rc.1", tags)[0] == "beta",
          repr(rc.channel("3.0.0-rc.1", tags)))
    check("A71 …while a beta after an rc of the same version does not",
          rc.channel("3.0.0-beta.6", tags + ["3.0.0-beta.6"])[0] == "",
          repr(rc.channel("3.0.0-beta.6", tags + ["3.0.0-beta.6"])))


# ── A84 ──────────────────────────────────────────────────────────────
def a84():
    import glob
    pat = re.compile(r"(?:^|(?<=[\s(]))_([^_\n]*`[^_\n]*)_"
                     r"(?=$|[\s.,;:!?)])", re.M)
    hits = []
    for f in sorted(glob.glob(os.path.join(HERE, "..", "app", "lang",
                                           "*.json"))):
        for k, v in json.load(open(f, encoding="utf-8")).items():
            if k.startswith("web_") or not isinstance(v, str):
                continue
            if pat.search(v):
                hits.append(f"{os.path.basename(f)}:{k}")
    check("A84 no chat string has a code span inside an italic span "
          "(legacy Markdown does not nest)", not hits, repr(hits[:8]))


def main():
    # One root for every probe's files (audit logs, journals,
    # DOCKER_CONFIG, webprobe's data directories), gone at exit: the
    # ratchet runs this once per entry, and each run left nine
    # directories in /tmp (measured).
    import atexit
    import shutil
    root = tempfile.mkdtemp(prefix="f6-small-")
    atexit.register(shutil.rmtree, root, True)
    tempfile.tempdir = root
    m_tmp = tempfile.mkdtemp(prefix="t2-")
    try:
        import test_telegram_dispatch_matrix as m
        m._TMP_ROOT = m_tmp
    except Exception:                                       # noqa: BLE001
        pass
    for name, fn in (("A28", a28), ("A29", a29), ("A35", a35),
                     ("A38", a38), ("A39", a39), ("A40", a40),
                     ("A41", a41), ("A42", a42), ("A43", a43),
                     ("A46", a46), ("A50", a50), ("A51", a51),
                     ("A52", a52), ("A53", a53), ("A54", a54),
                     ("A55", a55), ("A71", a71), ("A84", a84),
                     ("F9 api_tokens", f9_api_tokens),
                     ("F9 restore cancel", f9_restore_cancel),
                     ("F9 docs", f9_docs)):
        section(name, fn)
    import shutil
    shutil.rmtree(m_tmp, ignore_errors=True)
    bad = [k for k, v in checks.items() if not v]
    for k, v in checks.items():
        print(f"  {'✅' if v else '❌'} {k}")
    print("FAIL" if bad else "PASS")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
