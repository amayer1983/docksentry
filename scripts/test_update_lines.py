#!/usr/bin/env python3
"""The date on an update line says what it is (UX4).

Three things in the Telegram messages read wrong, from my live test on
22.11.2026:

  * "📦 20 MB | 🗓️ Current: 2026-11-18" under a container in "Updates
    Available". "Current" reads like "the newest is from …" or "checked
    today". The date is the build date of the image the container runs
    now, so the line says that: "Image from 2026-11-18".
  * A 🐳 after the image for a Compose container. It sits where the
    🔖 version would be and says nothing anyone acts on; it goes.
  * A result "🗓️ 2026-11-18 → 2026-11-18": a rebuild published the same
    day reads like "nothing happened". Then the line says it is a new
    build of that date instead of printing the same date twice.

And one older slip, measured in UX1 and left open for this slice: the
auto-update announcement quoted every name twice (``web``), because
`_display_name` already quotes it and the list quoted it again — and a
name with a source link came out as a link inside code, which Telegram
shows as raw `[web](…)`.

Driven, not searched for: a real `TelegramBot` (the command matrix's
fixture) for the notification and the dry run, the real
`UpdateChecker._update_standalone` / `_update_compose` for the result
lines — every one of the five places that builds the date part — with
only Docker's answers standing in.
"""

import json
import os
import shutil
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_telegram_dispatch_matrix as m  # noqa: E402

sys.path.insert(0, m.APP)

from i18n import get_translator  # noqa: E402
from update_checker import UpdateChecker  # noqa: E402

checks = {}
LANGS = "ar de en es fr hi it ja ko nl pl pt ru tr uk zh".split()
EN = get_translator("en")


def _bot(setup="multi"):
    bot = m.build(setup)[0]
    sent = []

    def send_message(text, reply_markup=None, auto=False, _held=False,
                     silent=False, once=False, single=False):
        sent.append((text, reply_markup))
        return {"ok": True, "result": {"message_id": len(sent)}}
    bot.send_message = send_message
    return bot, sent


def _u(name, created="2026-11-18", **kw):
    u = {"name": name, "image": f"{name}:latest", "host": "local",
         "size": "20 MB", "created": created}
    u.update(kw)
    return u


def _notify(bot, sent, updates):
    del sent[:]
    bot.notify_updates([dict(u) for u in updates])
    return sent[0][0] if len(sent) == 1 else ""


# ═════ 1. "Updates Available" and the dry run ═══════════════════════════
m._TMP_ROOT = tempfile.mkdtemp(prefix="ux4-lines-")
try:
    bot, sent = _bot()
    _compose = dict(compose_project="stack", compose_service="web",
                    compose_file="/does/not/exist")
    text = _notify(bot, sent, [_u("web", **_compose),
                               _u("db", created="2026-10-02",
                                  old_version="16.1", new_version="16.2")])
    _date = EN("update_image_from", date="2026-11-18")
    checks["Updates Available: the date line says whose date it is"] = (
        f"  📦 20 MB | 🗓️ {_date}" in text
        and f"🗓️ {EN('update_image_from', date='2026-10-02')}" in text)
    checks["…and no longer calls it \"Current\""] = (
        bool(text) and "Current" not in text)
    checks["…a Compose container's line carries no 🐳"] = (
        bool(text) and "🐳" not in text)
    checks["…the version stays where it was"] = (
        "(db:latest) 🔖 v16.1 → v16.2\n" in text)
    checks["…and a Compose line still ends on the image"] = (
        "(web:latest)\n" in text)

    dry = bot._build_dry_run([_u("web", **_compose)], checker=None)
    checks["the dry run: the same date line, no 🐳"] = (
        f"  📦 20 MB | 🗓️ {_date}" in dry and "🐳" not in dry
        and "Current" not in dry)
    checks["…and it still says how the Compose container is recreated"] = (
        EN("dryrun_path_standalone") in dry)

    # The real message in each language carries that language's words.
    wrong = []
    for lang in LANGS:
        bot.t = get_translator(lang)
        text = _notify(bot, sent, [_u("web")])
        if f"🗓️ {bot.t('update_image_from', date='2026-11-18')}" not in text:
            wrong.append(lang)
    checks["…and the message uses it in every language"] = wrong == []
finally:
    shutil.rmtree(m._TMP_ROOT, ignore_errors=True)

# Every language has both new strings, in its own words, the date in it.
_en = json.load(open(os.path.join(m.APP, "lang", "en.json"),
                     encoding="utf-8"))
bad = []
for lang in LANGS:
    own = json.load(open(os.path.join(m.APP, "lang", f"{lang}.json"),
                         encoding="utf-8"))
    for key in ("update_image_from", "update_new_build"):
        v = own.get(key, "")
        if ("{date}" not in v or v.startswith("🗓")
                or (lang != "en" and v == _en.get(key))):
            bad.append(f"{lang}:{key}")
    if "current" in own:
        bad.append(f"{lang}:current left over")
checks["in all 16 languages: both strings, own words, the date in them"] = (
    bad == [])
if bad:
    print("      →", bad)


# ═════ 2. the result line ═══════════════════════════════════════════════
def _checker(old, new, *, outcome="healthy", vanished=False):
    """A real checker whose Docker says the image was built `old` before
    the pull and `new` after it. Returns (checker, history)."""
    history = []
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(docker_stop_timeout=10, language="en",
                                     container_cli="docker", debug=False)

    class _Backend:
        name = "local"

        def run(self, args, timeout=None):
            out = ""
            if args[:2] == ["image", "inspect"] and "--format" in args:
                fmt = args[args.index("--format") + 1]
                if fmt.startswith("{{.Created}}||{{.Size}}"):
                    out = f"{new}T10:00:00Z||20971520||"
                elif fmt.startswith("{{.Created}}||"):
                    out = f"{old}T09:00:00Z||"
            elif args[:1] == ["inspect"] and "--format" not in args:
                out = ('[{"Name": "/web", "Config": {"Image": "nginx:1.25",'
                       ' "Env": [], "Labels": {}}, "HostConfig":'
                       ' {"RestartPolicy": {"Name": "no"}, "Binds": [],'
                       ' "PortBindings": {}}, "Mounts": []}]')
            return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

        def __getattr__(self, verb):
            if verb.startswith("_"):
                raise AttributeError(verb)
            return lambda *a, **kw: types.SimpleNamespace(
                returncode=0, stdout="", stderr="")

    c._backend = _Backend()
    for fn in ("_debug", "_trace", "_clear_inflight"):
        setattr(c, fn, lambda *a, **kw: None)
    c._save_history = lambda n, i, ok, detail: history.append(detail)
    c._lifecycle_timeout = lambda: 30
    c._container_exists = lambda n: not vanished
    c._rename_container = lambda src, dst: True
    c._stop_container = lambda n, inspect_config=None: (True, "")
    c._get_image_defaults = lambda img: {}
    c._image_config = lambda img: {}
    c._cgroup_version = lambda backend: 2
    c._build_run_args = lambda *a, **kw: ["docker", "run", "-d", "web"]
    c._attach_extra_networks = lambda *a, **kw: None
    _dates = iter((old, new))
    # A third lookup is a fault in what is measured, not a reason to end
    # the procedure in a StopIteration: it gets a date no check expects.
    c._created_lookups = []

    def _created(img):
        c._created_lookups.append(img)
        return next(_dates, "1999-01-01")
    c._get_image_created = _created
    c._get_image_size = lambda img: "20 MB"
    c._get_image_version_label = lambda img: ""
    c._layer_farewell = lambda n: ""
    c._tail_logs = lambda n, lines=10: ""
    c._health_output = lambda n: ""
    c._verify_running_image = lambda n, i: (True, "")
    c._wait_healthy = lambda name, **kw: (outcome, "running", "")
    return c, history


_tmp = tempfile.mkdtemp(prefix="ux4-compose-")
_yml = os.path.join(_tmp, "compose.yml")
with open(_yml, "w", encoding="utf-8") as fh:
    fh.write("services: {}\n")


def _standalone(c):
    return c._update_standalone("web", "nginx:1.26")


def _compose(c):
    c._compose_files = lambda cf, wd: [_yml]
    return c._update_compose("web", "nginx:1.26", "stack", "web", _yml, _tmp)


SITES = [
    ("standalone", _standalone, {}),
    ("standalone, slow start", _standalone, {"outcome": "starting"}),
    ("standalone, recreated after --rm", _standalone, {"vanished": True}),
    ("compose", _compose, {}),
    ("compose, slow start", _compose, {"outcome": "starting"}),
]
_same = "🗓️ " + EN("update_new_build", date="2026-11-18")
try:
    for what, drive, kw in SITES:
        c, history = _checker("2026-11-18", "2026-11-18", **kw)
        try:
            ok, msg = drive(c)
        except Exception as e:                           # noqa: BLE001
            ok, msg = None, f"{type(e).__name__}: {e}"
        checks[f"{what}: the same date before and after reads as a new "
               f"build"] = (
            ok is True and f"{_same}, 📦 20 MB" in msg
            and "2026-11-18 → 2026-11-18" not in msg)
        # Measured: the Compose path asks twice (before and after the
        # pull), the standalone path takes its dates from the inspect.
        checks[f"…({what}) and looks the image date up exactly as often "
               f"as the path does"] = (
            len(c._created_lookups) == (2 if drive is _compose else 0))
        checks[f"…({what}) and the history entry says the same"] = (
            len(history) == 1 and _same in history[0]
            and "→ 2026-11-18" not in history[0])
        if not checks[f"{what}: the same date before and after reads as a "
                      f"new build"]:
            print(f"      → {what}: {ok!r} {msg[:160]!r}")

        c, history = _checker("2026-11-01", "2026-11-18", **kw)
        ok, msg = drive(c)
        checks[f"…({what}) two different dates stay an arrow"] = (
            ok is True and "🗓️ 2026-11-01 → 2026-11-18, 📦 20 MB" in msg
            and len(history) == 1
            and "🗓️ 2026-11-01 → 2026-11-18" in history[0])
finally:
    shutil.rmtree(_tmp, ignore_errors=True)

# Nothing known is not "the same": with both dates unreadable the line
# claims no build it cannot see.
c, history = _checker("?", "?")
c._backend.run = lambda args, timeout=None: types.SimpleNamespace(
    returncode=1 if args[:2] == ["image", "inspect"] else 0,
    stdout=('[{"Name": "/web", "Config": {"Image": "nginx:1.25", "Env": [],'
            ' "Labels": {}}, "HostConfig": {"RestartPolicy": {"Name": "no"},'
            ' "Binds": [], "PortBindings": {}}, "Mounts": []}]'
            if args[:1] == ["inspect"] else ""), stderr="")
ok, msg = _standalone(c)
checks["two unknown dates are not called a new build"] = (
    ok is True and "🗓️ ? → ?" in msg and EN("update_new_build",
                                            date="?") not in msg)

# The words follow the configured language, like the checker's others.
c, history = _checker("2026-11-18", "2026-11-18")
c.config.language = "de"
ok, msg = _standalone(c)
checks["…and the new-build words are the configured language's"] = (
    ok is True and "🗓️ " + get_translator("de")(
        "update_new_build", date="2026-11-18") in msg)

# ── verdict ────────────────────────────────────────────────────────────
print("UX4 — the date on an update line says what it is")
failed = 0
for name, ok in checks.items():
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    failed += not ok
print(f"{len(checks) - failed}/{len(checks)} passed")
sys.exit(1 if failed else 0)
