#!/usr/bin/env python3
"""A German Web UI says its own small words in German too.

Found on the screenshots of 3.0.0-beta.1 (audit-reports/
screens-3.0.0-beta.1/), with LANGUAGE=de, English where the page
around it was German:

  * new in 3.0: the 405 page ("405 - Method Not Allowed"), the heading
    of the 429 page ("429 - Too many failed sign-ins", under a German
    sentence), the "Import failed: " in front of the import's German
    error, and the question before a restore ("Restore from …? This
    will overwrite …");
  * older, in the same files: the "Settings saved." toast, the
    Telegram row of the Settings info table ("disabled (headless)",
    "enabled"), the wizard's Telegram badge ("env-only", "enabled") and
    its "Generic Webhook" label.

Now each comes from the language files, in all 16 languages. app.js has
no translator: the page hands the words over as data-* attributes and
`dsMsg` fills in the blanks.

What holds:

  * every new key is in all 16 languages, not empty, with exactly the
    placeholders the English one has;
  * on a German instance: the 405 page, the 429 page, the Settings page
    and the wizard carry the German words and none of the English ones
    above;
  * the import's input carries the question, the failure, the success
    and "nothing" in German, and every page's <body> the toast;
  * `dsBackupImport` and the `?saved=1` toast, run in gjs (or node)
    with those attributes, ask and say exactly the German sentences,
    the file name and the server's error filled in. Without a JS engine
    those checks print a SKIP and only the text checks run.

Driven through the real handler with a real Config (`webprobe`).
"""

import json
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import webprobe as w  # noqa: E402
import web_ui  # noqa: E402
from i18n import available_languages  # noqa: E402

web_ui.FAILED_SIGNIN_DELAY = 0.0
STATIC = os.path.join(HERE, "..", "app", "static")
EN, DE = w.lang("en"), w.lang("de")

#: key → the placeholders it carries.
NEW_KEYS = {
    "web_post_only_title": set(),
    "web_login_paused_title": set(),
    "web_backup_import_confirm": {"name"},
    "web_backup_import_failed": {"error"},
    "web_backup_import_restored": {"keys"},
    "web_backup_import_nothing": set(),
    "web_telegram_on": set(),
    "web_telegram_headless": set(),
    "web_telegram_env_only": set(),
    "web_setup_generic_webhook": set(),
}
ENGLISH = ("Method Not Allowed", "Too many failed sign-ins",
           "Import failed", "This will overwrite", "Settings saved.",
           "disabled (headless)", "env-only", "Generic Webhook")
checks = {}


def holes(s):
    return set(re.findall(r"\{(\w+)\}", s or ""))


langs = sorted(available_languages())
checks["16 languages"] = len(langs) == 16
for key, want in NEW_KEYS.items():
    got = {code: w.lang(code).get(key) for code in langs}
    checks[f"{key}: in all 16 languages, not empty"] = all(
        isinstance(v, str) and v.strip() for v in got.values())
    checks[f"{key}: the same placeholders everywhere ({sorted(want)})"] = (
        all(holes(v) == want for v in got.values()))
    checks[f"{key}: German differs from English"] = (
        bool(got.get("de")) and got.get("de") != got.get("en"))


def de_or(key):
    return DE.get(key) or f"\0missing {key}"


def page(resp):
    return resp.text if resp else ""


def english_in(text):
    return [e for e in ENGLISH if e in text]


# ── 405 ───────────────────────────────────────────────────────────────
cfg = w.real_config(password="pw", language="de")
inst = w.Instance(cfg)
r = inst.basic_get("", "pw", path="/api/check")
checks["405 on a German instance: German title, no English"] = (
    r.status == 405 and web_ui._e(de_or("web_post_only_title")) in r.text
    and not english_in(r.text))

# ── 429 ───────────────────────────────────────────────────────────────
cfg = w.real_config(password="pw", language="de")
inst = w.Instance(cfg)
for _ in range(6):
    r = inst.basic_get("", "wrong")
r = inst.basic_get("", "wrong")
checks["429 on a German instance: German heading, no English"] = (
    r.status == 429
    and web_ui._e(de_or("web_login_paused_title")) in r.text
    and not english_in(r.text))
if r.status != 429:
    print(f"      → {r!r}")

# ── Settings ──────────────────────────────────────────────────────────
def with_store(cfg):
    """webprobe's instance has no store; the Settings page reads one."""
    import types
    import container_store
    inst = w.Instance(cfg)
    inst.cls = web_ui.create_handler(
        cfg, checker=None, bot=types.SimpleNamespace(t=None, enabled=False),
        store=container_store.ContainerStore(cfg),
        restart_discord=lambda *_a, **_k: (True, "", ""))
    return inst


cfg = w.real_config(password="pw", language="de")
r = with_store(cfg).basic_get("", "pw", path="/settings")
text = page(r)
checks["Settings (German, headless): the Telegram row is German"] = (
    r.status == 200
    and web_ui._e(de_or("web_telegram_headless")) in text
    and "disabled (headless)" not in text)
cfg.bot_token, cfg.chat_id = "123456789:abcdefghijkl", "987654321"
text = page(with_store(cfg).basic_get("", "pw", path="/settings"))
checks["…with Telegram on, German too"] = (
    re.search(r"<td>Telegram</td><td><code>"
              + re.escape(web_ui._e(de_or("web_telegram_on")))
              + "</code>", text) is not None)


def data_attr(html_text, name, tag_re):
    m = re.search(tag_re, html_text, re.S)
    if not m:
        return None
    a = re.search(rf'\b{name}="([^"]*)"', m.group(0))
    import html as _h
    return _h.unescape(a.group(1)) if a else None


IMPORT_TAG = r'<input[^>]*id="backup-import-file"[^>]*>'
BODY_TAG = r"<body[^>]*>"
attrs = {
    "data-msg-confirm": ("web_backup_import_confirm", {"name": "{name}"}),
    "data-msg-failed": ("web_backup_import_failed", {"error": "{error}"}),
    "data-msg-restored": ("web_backup_import_restored", {"keys": "{keys}"}),
    "data-msg-nothing": ("web_backup_import_nothing", {}),
}
for name, (key, _v) in attrs.items():
    checks[f"Settings: the import input carries {name} in German"] = (
        data_attr(text, name, IMPORT_TAG) == de_or(key))
checks["…and <body> carries the saved toast in German"] = (
    data_attr(text, "data-msg-saved", BODY_TAG) == de_or("web_saved"))

# ── the wizard ────────────────────────────────────────────────────────
cfg = w.real_config(saved_once=False)
cfg.language = "de"
r = w.Instance(cfg).request("GET", "/setup")
# F12: the wizard's restore runs the same dsBackupImport as Settings, and
# its input had none of the words, so app.js asked in English.
WIZ_IMPORT_TAG = r'<input[^>]*id="wiz-restore-file"[^>]*>'
for name, (key, _v) in attrs.items():
    checks[f"F12: the wizard's restore input carries {name} in German"] = (
        r.status == 200 and data_attr(r.text, name, WIZ_IMPORT_TAG)
        == de_or(key))
checks["wizard (German): Telegram badge and webhook label German, no "
       "English"] = (
    r.status == 200
    and web_ui._e(de_or("web_telegram_env_only")) in r.text
    and web_ui._e(de_or("web_setup_generic_webhook")) in r.text
    and not english_in(r.text))
cfg.bot_token, cfg.chat_id = "123456789:abcdefghijkl", "987654321"
r = w.Instance(cfg).request("GET", "/setup")
checks["…with Telegram on, the badge German"] = (
    f'badge-green">{web_ui._e(de_or("web_telegram_on"))}</span>' in r.text)

# ── app.js run with those attributes ──────────────────────────────────
with open(os.path.join(STATIC, "app.js"), encoding="utf-8") as f:
    app = f.read()


def function_named(src, name):
    m = re.search(rf"\bfunction {name}\s*\([^)]*\)\s*\{{", src)
    if not m:
        return None
    depth, i = 0, m.end() - 1
    while i < len(src):
        ch = src[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[m.start():i + 1]
        i += 1
    return None


imp = function_named(app, "dsBackupImport")
msg = function_named(app, "dsMsg")
checks["app.js: dsBackupImport takes its words from dsMsg"] = bool(
    imp and msg and all(f"dsMsg(input, '{k}'" in imp for k in (
        "msgConfirm", "msgFailed", "msgRestored", "msgNothing"))
    and "'Import failed: ' +" not in imp
    and "confirm('Restore from" not in imp)
checks["app.js: the ?saved=1 toast takes its words from <body>"] = bool(
    re.search(r"saved'\) === '1'\)[^\n]*dsMsg\(document\.body, "
              r"'msgSaved'", app))

engine = shutil.which("gjs") or shutil.which("node")
# F13: without one this said SKIP and left the regexes above, which a
# trailing comment satisfies — the very hole F12's run was to close
# (delta audit over F12). Red instead: the runners this suite goes on
# (this machine has gjs, GitHub's ubuntu-latest has node) run it.
checks["F13: a JavaScript engine (gjs or node) is here to run app.js"] = (
    engine is not None)
if engine is None:
    print("      → no gjs or node here: app.js could only be read")
else:
    de_attrs = {
        "msgConfirm": DE.get("web_backup_import_confirm", ""),
        "msgFailed": DE.get("web_backup_import_failed", ""),
        "msgRestored": DE.get("web_backup_import_restored", ""),
        "msgNothing": DE.get("web_backup_import_nothing", ""),
    }
    script = (
        "if (typeof globalThis.print !== 'function') {"
        " globalThis.print = function (s) { console.log(s); }; }\n"
        "var said = {confirm: [], alert: [], toast: []};\n"
        "var answer = true, server = {};\n"
        "function confirm(m) { said.confirm.push(m); return answer; }\n"
        "function alert(m) { said.alert.push(m); }\n"
        "function dsToast(m) { said.toast.push(m); }\n"
        "function dsSetupCode(h) { return h; }\n"
        "function setTimeout(f) {}\n"
        "function FormData() { this.append = function () {}; }\n"
        "var location = {reload: function () {}};\n"
        "function fetch() { return Promise.resolve({json: function () {"
        " return Promise.resolve(server); }}); }\n"
        + (msg or "function dsMsg() { return ''; }") + "\n"
        + (imp or "function dsBackupImport() {}") + "\n"
        + "function input() { return {value: 'x', files: [{name: "
          "'backup-$&.json'}], dataset: " + json.dumps(de_attrs) + "}; }\n"
        + "answer = false; dsBackupImport(input());\n"
        + "answer = true; server = {ok: false, error: 'Kaputt $1'};"
          " dsBackupImport(input());\n"
        + "Promise.resolve().then(function () {}).then(function () {"
          " server = {ok: true, restored: [], notice: 'Gesperrt',"
          " errors: []}; dsBackupImport(input()); })\n"
        + "".join(".then(function () {})" for _ in range(8))
        + ".then(function () { print(JSON.stringify(said)); });\n")
    try:
        r = subprocess.run(
            [engine, "-c" if engine.endswith("gjs") else "-e", script],
            capture_output=True, text=True, timeout=60)
        said = json.loads(r.stdout.strip().splitlines()[-1])
    except (subprocess.SubprocessError, ValueError, IndexError) as e:
        print(f"      → js: {e!r} {getattr(r, 'stderr', '')[:300]}")
        said = {}
    name = "backup-$&.json"
    want_q = DE.get("web_backup_import_confirm", "\0").replace(
        "{name}", name)
    want_fail = DE.get("web_backup_import_failed", "\0").replace(
        "{error}", "Kaputt $1")
    want_ok = DE.get("web_backup_import_restored", "\0").replace(
        "{keys}", DE.get("web_backup_import_nothing", "\0"))
    checks["run: the question before a restore is the German one, with "
           "the file name"] = (said.get("confirm") or [None])[0] == want_q
    checks["run: a failed import says the German prefix and the server's "
           "error"] = said.get("alert", [None])[:1] == [want_fail]
    checks["run: a restore with a notice says the German \"restored\" "
           "and \"nothing\""] = (
        said.get("alert", [None, None])[1:2] == [want_ok + "\n\nGesperrt"])
    if not all(v for k, v in checks.items() if k.startswith("run:")):
        print(f"      → {said} {getattr(r, 'stderr', '')[:300]}")

    # F12: the ?saved=1 toast, run rather than read. A regex over the
    # source held it, and a trailing comment on the line satisfied that.
    # The lines from `var qs = …` to the saved toast run here against a
    # <body> that carries the German word, with and without ?saved=1.
    _lines = app.splitlines()
    _a = next((i for i, ln in enumerate(_lines)
               if "var qs = new URLSearchParams(window.location.search)"
               in ln), None)
    _b = next((i for i, ln in enumerate(_lines)
               if _a is not None and i >= _a and "'saved'" in ln), None)
    _block = "\n".join(_lines[_a:_b + 1]) if None not in (_a, _b) else ""

    def _run_saved(search):
        js = (
            "if (typeof globalThis.print !== 'function') {"
            " globalThis.print = function (s) { console.log(s); }; }\n"
            "var said = [];\n"
            "var window = {location: {search: " + json.dumps(search) + "},"
            " dsToast: function (m, k) { said.push([m, k]); }};\n"
            "function URLSearchParams(s) { this.get = function (k) {"
            " var m = new RegExp('[?&]' + k + '=([^&]*)').exec(s);"
            " return m ? decodeURIComponent(m[1]) : null; }; }\n"
            "var document = {body: {dataset: {msgSaved: "
            + json.dumps(DE.get("web_saved", "")) + "}}};\n"
            + (msg or "function dsMsg() { return ''; }") + "\n"
            + "(function () {\n" + _block + "\n})();\n"
            + "print(JSON.stringify(said));\n")
        try:
            out = subprocess.run(
                [engine, "-c" if engine.endswith("gjs") else "-e", js],
                capture_output=True, text=True, timeout=60)
            return json.loads(out.stdout.strip().splitlines()[-1])
        except (subprocess.SubprocessError, ValueError, IndexError) as e:
            print(f"      → js: {e!r}")
            return None
    checks["F12 run: ?saved=1 shows the toast in the word <body> carries "
           "(German)"] = bool(_block) and _run_saved("?saved=1") == [
        [DE.get("web_saved", "\0"), "success"]]
    checks["F12 run: …and without ?saved=1 no toast"] = (
        bool(_block) and _run_saved("?x=1") == [])

sys.exit(w.report(checks))
