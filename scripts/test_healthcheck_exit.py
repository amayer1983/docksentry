#!/usr/bin/env python3
"""The exit code Docker acts on, which nothing had ever run.

`Dockerfile:90` runs `python3 /app/healthcheck.py` every sixty seconds,
and its exit code is what makes the container healthy or unhealthy. On
06.10.2026 a sweep found no procedure loads the file at all — not one of
185 — so a syntax error in it would have shipped, and a container that
reports healthy while the bot is dead is worse than no healthcheck,
because it is the signal somebody built their restart policy on.

Three modes, from the module's own docstring, and the precedence
between them is a decision rather than an accident:

* **Web UI configured** → the local socket decides, and it decides
  alone. A TCP connect on 127.0.0.1 is deterministic and cheap, while
  the Telegram check talks to api.telegram.org and can fail on a
  network blip when the bot is perfectly fine. So a healthy Web UI is
  enough, and an unhealthy one is a definite failure — it was supposed
  to be listening.
* **Telegram only** → `getMe` answers or it does not. That covers an
  expired token, lost DNS, an outage.
* **Channel-only, headless** (a webhook, the Discord bot, SMTP, ntfy,
  Gotify, Matrix, Apprise, from the environment or settings.json) →
  there is nothing to probe locally, so being alive to be asked is the
  whole signal. Exit 0. Asked of `channels.py`, as the start gate asks.
* **Nothing configured** → exit 1. `main.py` would have refused to
  start, and saying so here too costs one line.

Run as a subprocess, with the environment it reads, because the exit
code IS the interface — importing `main()` and catching `SystemExit`
would test a different thing than Docker runs.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "app", "healthcheck.py")

checks = {}


#: Everything a channel reads, so what the machine running this has set
#: never leaks into a case.
_CHANNEL_ENV = ("BOT_TOKEN", "CHAT_ID", "WEB_UI", "WEB_PORT", "DATA_DIR",
                "DISCORD_", "WEBHOOK_", "SMTP_", "NTFY_", "MATRIX_",
                "APPRISE_", "GOTIFY_", "CHANNEL_")


def _run(env, timeout=30, want_output=False, settings=None, snapshot=None):
    """The exit code, with only the variables given set.

    `want_output` also returns what it printed, because the exit code
    alone cannot tell "exited 1 because the Web UI is down" from
    "exited 1 because the file does not parse" — and the first check
    below claimed to catch the second.
    """
    clean = {k: v for k, v in os.environ.items()
             if not k.startswith(_CHANNEL_ENV)}
    # C9: the data directory is the case's own, with the settings.json the
    # case brings (a dict, or raw text for a damaged one). `snapshot` gets
    # what the directory held afterwards: name -> bytes.
    data = tempfile.mkdtemp(prefix="hc_")
    clean["DATA_DIR"] = data
    if settings is not None:
        with open(os.path.join(data, "settings.json"), "w",
                  encoding="utf-8") as f:
            f.write(settings if isinstance(settings, str)
                    else json.dumps(settings))
    before = _files(data)
    clean.update({k: str(v) for k, v in env.items()})
    try:
        r = subprocess.run([sys.executable, SCRIPT], env=clean,
                           timeout=timeout, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT)
        out = (r.stdout or b"").decode("utf-8", "replace")
        if snapshot is not None:
            snapshot.append(before == _files(data))
        return (r.returncode, out) if want_output else r.returncode
    except subprocess.TimeoutExpired:
        return (None, "") if want_output else None
    finally:
        shutil.rmtree(data, ignore_errors=True)


def _files(path):
    """Every file under `path`, name -> bytes."""
    out = {}
    for root, _dirs, names in os.walk(path):
        for n in names:
            full = os.path.join(root, n)
            with open(full, "rb") as f:
                out[os.path.relpath(full, path)] = f.read()
    return out


def _listening():
    """A socket that accepts one connection, like the Web UI's would."""
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)

    def _accept():
        try:
            while True:
                c, _ = srv.accept()
                c.close()
        except OSError:
            pass

    threading.Thread(target=_accept, daemon=True).start()
    return srv, srv.getsockname()[1]


def _free_port():
    """A port number nobody is listening on."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ── it runs at all ───────────────────────────────────────────────────
# The cheapest and, until now, missing check: the file Docker executes
# every minute parses and runs.
# `is not None` was only false on a timeout, so this passed on a file
# with a syntax error in it — which is the one thing the docstring
# above says it exists to catch. The interpreter's own complaint is
# what distinguishes the two.
_rc, _out = _run({"DISCORD_WEBHOOK": "https://example.invalid/hook"},
                 want_output=True)
checks["the script Docker runs every minute parses and runs"] = (
    _rc is not None
    and "SyntaxError" not in _out
    and "Traceback (most recent call last)" not in _out)

# ── Web UI: the local socket decides ─────────────────────────────────
_srv, _port = _listening()
try:
    checks["a Web UI that is listening is healthy"] = (
        _run({"WEB_UI": "true", "WEB_PORT": _port}) == 0)
    # …and it decides ALONE. A bogus token must not make a healthy
    # container unhealthy: the whole reason the socket takes precedence
    # is that api.telegram.org can fail when nothing is wrong here.
    checks["…even with a bot token that would never answer"] = (
        _run({"WEB_UI": "true", "WEB_PORT": _port,
              "BOT_TOKEN": "0:nonexistent", "CHAT_ID": "1"}) == 0)
finally:
    _srv.close()

_dead = _free_port()
checks["a Web UI that was meant to listen and does not is unhealthy"] = (
    _run({"WEB_UI": "true", "WEB_PORT": _dead}) == 1)
checks["…and a working bot token does not paper over it"] = (
    _run({"WEB_UI": "true", "WEB_PORT": _dead,
          "BOT_TOKEN": "0:nonexistent", "CHAT_ID": "1"}) == 1)

# ── headless: alive is the signal ────────────────────────────────────
# Nothing to probe locally, and Docker only asked because the process
# is running, so saying "unhealthy" here would make every webhook-only
# install flap forever.
checks["a webhook-only install is healthy"] = (
    _run({"WEBHOOK_URL": "https://example.invalid/hook"}) == 0)
checks["…and so is a Discord-webhook-only one"] = (
    _run({"DISCORD_WEBHOOK": "https://example.invalid/hook"}) == 0)

# ── nothing configured ───────────────────────────────────────────────
checks["an install with nothing configured is unhealthy"] = _run({}) == 1
# A token without a chat id is not a configured Telegram surface, so it
# falls through to "nothing configured" rather than being probed.
checks["…and so is half a Telegram setup"] = (
    _run({"BOT_TOKEN": "0:nonexistent"}) == 1)

# ── Telegram only ────────────────────────────────────────────────────
# A token that cannot answer is the failure this mode exists to catch:
# an expired token, lost DNS, an outage. Not asserted as a network
# round-trip — the sandbox may have no route at all, and either way the
# answer is the same: it did not answer, so it is unhealthy.
checks["a Telegram-only install with an unanswerable token is unhealthy"] = (
    _run({"BOT_TOKEN": "0:nonexistent", "CHAT_ID": "1"}) == 1)

# ── a port that is not a number ──────────────────────────────────────
# `int(os.environ[...])` raises, and an exception out of a healthcheck
# is a non-zero exit — which is the right answer for a misconfigured
# port, but worth knowing rather than discovering.
checks["an unreadable WEB_PORT is unhealthy rather than silently healthy"] = (
    _run({"WEB_UI": "true", "WEB_PORT": "not-a-port"}) != 0)

# ── C9: one rule for "has a channel", start gate and healthcheck ─────
# The table measured on the old tree (no Web UI, no Telegram): the Discord
# bot, ntfy (URL, or server and topic), Gotify, Matrix and Apprise on
# their own were refused at the start and unhealthy; SMTP alone started
# and was unhealthy for ever; a webhook from settings.json alone started
# and was unhealthy for ever; only a webhook in the environment was fine.
# Both now ask `channels.py`, which asks the plugins.
_HOOK = "https://example.invalid/hook"
TABLE = [
    ("the Discord bot alone",
     {"DISCORD_BOT_TOKEN": "t", "DISCORD_BOT_CHANNEL": "1"}, None, True),
    ("ntfy by URL alone", {"NTFY_URL": "https://ntfy.invalid/t"}, None, True),
    ("ntfy by server and topic alone",
     {"NTFY_SERVER": "https://ntfy.invalid", "NTFY_TOPIC": "t"}, None, True),
    ("Gotify alone",
     {"GOTIFY_URL": "https://gotify.invalid", "GOTIFY_TOKEN": "t"}, None, True),
    ("Matrix alone",
     {"MATRIX_HOMESERVER": "https://m.invalid", "MATRIX_TOKEN": "t",
      "MATRIX_ROOM": "!r:m.invalid"}, None, True),
    ("Apprise alone", {"APPRISE_URL": "https://apprise.invalid/notify"},
     None, True),
    ("SMTP alone",
     {"SMTP_HOST": "mail.invalid", "SMTP_FROM": "a@b.invalid",
      "SMTP_TO": "c@d.invalid"}, None, True),
    ("a webhook in the environment", {"WEBHOOK_URL": _HOOK}, None, True),
    ("a Discord webhook in the environment",
     {"DISCORD_WEBHOOK": _HOOK}, None, True),
    ("a webhook only in settings.json", {}, {"webhook_url": _HOOK}, True),
    ("ntfy only in settings.json", {},
     {"ntfy_url": "https://ntfy.invalid/t"}, True),
    ("SMTP only in settings.json", {},
     {"smtp_host": "mail.invalid", "smtp_from": "a@b.invalid",
      "smtp_to": "c@d.invalid"}, True),
    ("nothing at all", {}, None, False),
    ("a Discord bot token without its channel",
     {"DISCORD_BOT_TOKEN": "t"}, None, False),
    ("SMTP without a recipient",
     {"SMTP_HOST": "mail.invalid", "SMTP_FROM": "a@b.invalid"}, None, False),
    ("Matrix without a room",
     {"MATRIX_HOMESERVER": "https://m.invalid", "MATRIX_TOKEN": "t"},
     None, False),
    ("a webhook switched off in the environment",
     {"WEBHOOK_URL": _HOOK, "CHANNEL_WEBHOOK_ENABLED": "false"}, None, False),
    ("a webhook switched off in settings.json", {},
     {"webhook_url": _HOOK, "channel_webhook_enabled": False}, False),
    ("a webhook in the environment that settings.json switches off",
     {"WEBHOOK_URL": _HOOK}, {"channel_webhook_enabled": False}, False),
    ("ntfy switched off", {"NTFY_URL": "https://ntfy.invalid/t",
                           "CHANNEL_NTFY_ENABLED": "false"}, None, False),
    ("a damaged settings.json and a webhook in the environment",
     {"WEBHOOK_URL": _HOOK}, "{trunc", True),
    ("a damaged settings.json and nothing else", {}, "{trunc", False),
    ("a settings.json that is not an object, a webhook in the environment",
     {"WEBHOOK_URL": _HOOK}, "[1]", True),
    ("a settings.json with an unusable value for a switch, the environment "
     "decides", {"WEBHOOK_URL": _HOOK},
     {"channel_webhook_enabled": []}, True),
    ("a webhook switched off in the environment, an unusable saved switch "
     "leaves it off", {"WEBHOOK_URL": _HOOK,
                       "CHANNEL_WEBHOOK_ENABLED": "false"},
     {"channel_webhook_enabled": []}, False),
]
for _label, _env, _saved, _want in TABLE:
    _snap = []
    _rc = _run(_env, settings=_saved, snapshot=_snap)
    checks[f"C9 healthcheck, {_label}: "
           f"{'healthy' if _want else 'unhealthy'}"] = (
        _rc == (0 if _want else 1))
    checks[f"C9 …and it wrote nothing to the data directory ({_label})"] = (
        _snap == [True])

# Web UI and Telegram come first, exactly as before.
checks["C9: a Web UI that is down is unhealthy with a channel configured "
       "too"] = _run({"WEB_UI": "true", "WEB_PORT": _dead,
                      "NTFY_URL": "https://ntfy.invalid/t"}) == 1
_srv2, _port2 = _listening()
try:
    checks["C9: a listening Web UI decides alone, with nothing else "
           "configured"] = _run({"WEB_UI": "true", "WEB_PORT": _port2}) == 0
finally:
    _srv2.close()
checks["C9: Telegram that does not answer is unhealthy with a channel "
       "configured too (no fallback to the channel)"] = (
    _run({"BOT_TOKEN": "0:nonexistent", "CHAT_ID": "1",
          "NTFY_URL": "https://ntfy.invalid/t"}) == 1)
# No network probe for a channel: the check does not go out at all (the
# address cannot resolve, and the answer comes at once).
import time as _time  # noqa: E402
_t0 = _time.time()
_rc = _run({"NTFY_URL": "http://10.255.255.1:9/t"})
checks["C9: a channel is not probed: healthy at once with an address "
       "nobody answers"] = _rc == 0 and _time.time() - _t0 < 5

# Should the rule itself not be loadable (a healthcheck.py with no
# channels.py beside it), the four variables the check always knew decide.
_lone = tempfile.mkdtemp(prefix="hclone_")
shutil.copy(SCRIPT, os.path.join(_lone, "healthcheck.py"))


def _run_lone(env):
    clean = {k: v for k, v in os.environ.items()
             if not k.startswith(_CHANNEL_ENV) and k != "PYTHONPATH"}
    clean.update(env)
    try:
        return subprocess.run(
            [sys.executable, os.path.join(_lone, "healthcheck.py")],
            env=clean, timeout=30, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT).returncode
    except subprocess.TimeoutExpired:
        return None


checks["C9: without channels.py beside it a webhook in the environment is "
       "still healthy"] = _run_lone({"WEBHOOK_URL": _HOOK}) == 0
checks["C9: …and nothing at all is unhealthy"] = _run_lone({}) == 1
shutil.rmtree(_lone, ignore_errors=True)

# The start gate asks the same rule. In-process with the real Config: the
# same table, on a data directory of its own.
sys.path.insert(0, os.path.join(HERE, "..", "app"))
import contextlib  # noqa: E402
import io  # noqa: E402
import config as _cfgmod  # noqa: E402
try:
    import channels  # noqa: E402
except ImportError:                       # a tree from before C9
    channels = None


def _gate(env, saved):
    data = tempfile.mkdtemp(prefix="hcg_")
    if saved is not None:
        with open(os.path.join(data, "settings.json"), "w",
                  encoding="utf-8") as f:
            f.write(saved if isinstance(saved, str) else json.dumps(saved))
    keep = {k: v for k, v in os.environ.items()}
    for k in list(os.environ):
        if k.startswith(_CHANNEL_ENV):
            del os.environ[k]
    os.environ.update({k: str(v) for k, v in env.items()})
    os.environ["DATA_DIR"] = data
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            cfg = _cfgmod.Config.from_env()
            return channels.has_channel(cfg) if channels else None
    finally:
        os.environ.clear()
        os.environ.update(keep)
        shutil.rmtree(data, ignore_errors=True)


for _label, _env, _saved, _want in TABLE:
    # (A damaged settings.json is moved aside by Config here; the gate's
    # answer is the environment's, which is what the table says too.)
    checks[f"C9 start gate, {_label}: "
           f"{'starts' if _want else 'refused'}"] = (
        _gate(_env, _saved) is _want)
checks["C9 start gate: Telegram that is switched off does not count"] = (
    _gate({"BOT_TOKEN": "0:x", "CHAT_ID": "1",
           "CHANNEL_TELEGRAM_ENABLED": "false"}, None) is False)
checks["C9 start gate: Telegram that is on counts"] = (
    _gate({"BOT_TOKEN": "0:x", "CHAT_ID": "1"}, None) is True)
checks["C9 start gate: the Web UI counts"] = (
    _gate({"WEB_UI": "true"}, None) is True)

# The real start, in a process of its own with no docker on the path: a
# refusal is exit 1 with the sentence naming every way; a channel that
# only the plugins know (ntfy in the environment, a webhook only in
# settings.json) gets past the gate and the program starts.
_empty_bin = tempfile.mkdtemp(prefix="hcbin_")
MAIN = os.path.join(HERE, "..", "app", "main.py")


def _start_main(env, saved=None, wait=20):
    """Run main.py until it refuses (exit) or says it has started, then
    stop it. (exit code or None, what it printed)."""
    data = tempfile.mkdtemp(prefix="hcm_")
    if saved is not None:
        with open(os.path.join(data, "settings.json"), "w",
                  encoding="utf-8") as f:
            f.write(json.dumps(saved))
    clean = {k: v for k, v in os.environ.items()
             if not k.startswith(_CHANNEL_ENV)}
    clean.update({"PATH": _empty_bin, "DATA_DIR": data, "HOME": data,
                  "PYTHONUNBUFFERED": "1"})
    clean.update({k: str(v) for k, v in env.items()})
    proc = subprocess.Popen([sys.executable, MAIN], env=clean,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    seen = []

    def _read():
        for raw in proc.stdout:
            seen.append(raw.decode("utf-8", "replace"))
    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    try:
        end = time.time() + wait
        while time.time() < end and proc.poll() is None:
            if any("Docksentry started" in x for x in seen):
                break
            time.sleep(0.1)
        rc = proc.poll()
        if rc is None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            rc = None
        reader.join(5)
        return rc, "".join(seen)
    finally:
        shutil.rmtree(data, ignore_errors=True)


_rc, _out = _start_main({})
checks["C9: a real start with no channel at all is refused, exit 1"] = (
    _rc == 1 and "ERROR: configure at least one channel" in _out)
checks["C9: …and the refusal names all the ways, not four"] = all(
    w in _out for w in ("BOT_TOKEN", "WEB_UI", "DISCORD_WEBHOOK",
                        "DISCORD_BOT_TOKEN", "WEBHOOK_URL", "SMTP_HOST",
                        "NTFY_URL", "GOTIFY_URL", "MATRIX_HOMESERVER",
                        "APPRISE_URL", "CHANNEL_"))
_rc, _out = _start_main({"NTFY_URL": "https://ntfy.invalid/t"})
checks["C9: a real start with ntfy alone gets past the gate"] = (
    "ERROR: configure at least one channel" not in _out
    and "Docksentry started" in _out)
_rc, _out = _start_main({}, {"webhook_url": "https://example.invalid/h"})
checks["C9: …and so does one whose only channel is a webhook in "
       "settings.json"] = (
    "ERROR: configure at least one channel" not in _out
    and "Docksentry started" in _out)
shutil.rmtree(_empty_bin, ignore_errors=True)

# The refusal names every way, and main.py asks this rule only.
_main_src = open(os.path.join(HERE, "..", "app", "main.py"),
                 encoding="utf-8").read()
checks["C9: main.py's start gate is the shared rule"] = (
    "channels.has_channel(config)" in _main_src
    and "has_any_channel" not in _main_src)
_refusal = _main_src[_main_src.index("ERROR: configure at least one"):][:900]
checks["C9: …and the text in the source names them all"] = all(
    w in _refusal for w in ("BOT_TOKEN", "WEB_UI", "DISCORD_WEBHOOK",
                            "DISCORD_BOT_TOKEN", "WEBHOOK_URL", "SMTP_HOST",
                            "NTFY_URL", "GOTIFY_URL", "MATRIX_HOMESERVER",
                            "APPRISE_URL", "CHANNEL_"))

# Importing the module has no side effects, and Config is not the way it
# reads: the healthcheck must not move a damaged settings.json aside.
_hc_src = open(SCRIPT, encoding="utf-8").read()
checks["C9: healthcheck.py reads settings through channels.py, never "
       "through Config"] = (
    "import channels" in _hc_src and "from_env" not in _hc_src
    and "import config" not in _hc_src and "Config(" not in _hc_src)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
