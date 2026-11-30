#!/usr/bin/env python3
"""A dead host gets one short sentence in Telegram, not Docker's words (UX5).

What a host that did not answer looked like in Telegram until now
(the command matrix's five hosts, measured with --snapshot):

    ⚠️ `dead` unreachable — not counted above: Command '['docker', '-H',
    'ssh://dead', 'ps', '-q']' timed out after 10 seconds
    ⚠️ Host `refused` could not be checked: could not list containers
    (rc=255): ssh: connect to host 192.0.2.30 port 22: Connection refused

My decision of 22.11.2026: a short sentence instead ("srv30 nicht
erreichbar (Docker antwortet nicht) · nächster Versuch in 72 s"), the
raw text only in the log and behind /hosts check.

What this holds, on a real `TelegramBot` (the command matrix's fixture:
five hosts, a real store, the real i18n tables; only the transport
records), and on the scheduler's own message:

  * `hosts.dead_kind` names why, from the CLI's words, for the failures
    people actually meet — and says "other" rather than guessing;
  * /status, /check and a name lookup say the sentence, with the seconds
    until a read asks again when the dead-host memory holds the host,
    and without them when nothing skips it (a write, the local host);
  * a check that failed for another reason (the registry) keeps its own
    words: that host answered;
  * the SSH hint still stands under the sentence;
  * the raw words go to the log;
  * "other" points at `/hosts check <host>`, and that now takes a
    managed host's name;
  * the scheduled check's alert says it the same way;
  * German says it in German.
"""

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_telegram_dispatch_matrix as m  # noqa: E402

import hosts as hostslib  # noqa: E402
from i18n import get_translator  # noqa: E402

checks = {}
en = get_translator("en")
de = get_translator("de")

REFUSED = "ssh: connect to host 192.0.2.30 port 22: Connection refused"
NO_SSH_DIR = "/docksentry-test/no-ssh-here"


class _Frozen:
    @staticmethod
    def monotonic():
        return 4242.0


def drive(setup, texts, *, modes=None, refused=None, lang=None, prep=None):
    """`texts` one after the other on one bot, the dead-host memory left
    as each leaves it, on a frozen clock. One (messages, log) per text.
    `prep(bot)` runs once the bot is built."""
    real_time, real_err = hostslib.time, m.MatrixBackend.refused_stderr
    hostslib.time = _Frozen
    hostslib.forget_unreachable()
    m.MODE_OVERRIDE.update(modes or {})
    if refused is not None:
        m.MatrixBackend.refused_stderr = refused
    out = []
    try:
        bot, checker, _b, log, data = m.build(setup)
        if lang is not None:
            bot.t = get_translator(lang)
        if prep is not None:
            prep(bot)
        for text in texts:
            mark, started = len(log), len(m.STARTED)
            sink = io.StringIO()
            with contextlib.redirect_stdout(sink), \
                    contextlib.redirect_stderr(sink):
                try:
                    bot._handle_message(
                        {"message_id": 1, "text": text,
                         "from": {"id": int(m.USER)},
                         "chat": {"id": int(m.CHAT)}}, checker, None)
                except Exception as e:                      # noqa: BLE001
                    print(f"RAISED {type(e).__name__}: {e}")
                i = started
                while i < len(m.STARTED):
                    m.STARTED[i].join(20)
                    i += 1
            out.append(([str(body) for _k, body, _kb in log[mark:]],
                        sink.getvalue()))
        shutil.rmtree(data, ignore_errors=True)
    finally:
        m.MODE_OVERRIDE.clear()
        m.MatrixBackend.refused_stderr = real_err
        hostslib.time = real_time
        hostslib.forget_unreachable()
    return out


def line(t, host, kind, seconds=None, key="host_dead"):
    why = t(f"host_dead_{kind}", host=host)
    if seconds is None:
        return t(key, host=host, why=why)
    return t(key + "_retry", host=host, why=why, seconds=seconds)


def said(msgs, text):
    """`text` is whole lines of one of `msgs`: a message of its own, or
    lines in /check's status message on several hosts (UX9)."""
    return any(("\n" + str(x) + "\n").find("\n" + text + "\n") >= 0
               for x in msgs)


def raw_free(msgs):
    """No Python argv and no ssh line in what the reader got."""
    text = "\n".join(msgs)
    return ("Command '[" not in text and "ssh: connect" not in text
            and "could not list containers" not in text)


m._TMP_ROOT = tempfile.mkdtemp(prefix="ux5-dead-")
try:
    # ── the kinds, from the CLI's own words ──────────────────────────
    kind = getattr(hostslib, "dead_kind", None)
    checks["hosts.dead_kind exists"] = callable(kind)
    # The first six measured on 28.11.2026 (OpenSSH 9.6p1, Docker CLI
    # 29.5.3): `ssh` to an unknown name and to a closed port, `docker -H`
    # to a TCP port with nothing behind it, to a missing socket, to a
    # socket without permission, `docker -H ssh://` to an unknown name.
    _kinds = [
        ("ssh: Could not resolve hostname nosuchhost.invalid: Name or "
         "service not known", "dns"),
        ("ssh: connect to host 127.0.0.1 port 1: Connection refused",
         "refused"),
        ("Cannot connect to the Docker daemon at tcp://127.0.0.1:1. Is the "
         "docker daemon running?", "docker_down"),
        ("failed to connect to the docker API at unix:///nonexistent.sock; "
         "check if the path is correct and if the daemon is running: dial "
         "unix /nonexistent.sock: connect: no such file or directory",
         "docker_down"),
        ("permission denied while trying to connect to the docker API at "
         "unix:///tmp/perm.sock", "docker_access"),
        ('error during connect: Get "http://docker.example.com/v1.54/'
         'containers/json": command [ssh -o ConnectTimeout=30 -T -- '
         'nosuchhost.invalid docker system dial-stdio] has exited with exit '
         'status 255, make sure the URL is valid, and Docker 18.09 or later '
         'is installed on the remote host: stderr=ssh: Could not resolve '
         'hostname nosuchhost.invalid: Name or service not known', "dns"),
        (subprocess.TimeoutExpired(["docker", "ps"], 10), "timeout"),
        ("Command '['docker', '-H', 'ssh://x', 'ps', '-q']' timed out "
         "after 10 seconds", "timeout"),
        ("ssh: connect to host 10.0.0.5 port 22: Connection timed out",
         "timeout"),
        ("no answer within 30 seconds", "timeout"),
        (REFUSED, "refused"),
        ("could not list containers (rc=255): " + REFUSED, "refused"),
        ('error during connect: Get "http://192.0.2.20:2375/v1.47/'
         'containers/json": dial tcp 192.0.2.20:2375: connect: connection '
         'refused', "refused"),
        ("root@192.0.2.30: Permission denied (publickey).", "ssh_login"),
        ("Received disconnect: No supported authentication methods "
         "available", "ssh_login"),
        ("Host key verification failed.", "ssh_hostkey"),
        ("@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@",
         "ssh_hostkey"),
        ("Bad owner or permissions on /root/.ssh/config", "ssh_config"),
        ("ssh: Could not resolve hostname srv30: Name or service not "
         "known", "dns"),
        ("ssh: Could not resolve hostname srv30: Temporary failure in name "
         "resolution", "dns"),
        ('dial tcp: lookup srv30 on 127.0.0.11:53: no such host', "dns"),
        ("ssh: connect to host 10.0.0.5 port 22: No route to host",
         "no_route"),
        ("connect: network is unreachable", "no_route"),
        ("Cannot connect to the Docker daemon at unix:///var/run/"
         "docker.sock. Is the docker daemon running?", "docker_down"),
        ("Cannot connect to the Docker daemon at tcp://192.0.2.20:2375. "
         "Is the docker daemon running?", "docker_down"),
        ("permission denied while trying to connect to the Docker daemon "
         "socket at unix:///var/run/docker.sock: Get ...: dial unix "
         "/var/run/docker.sock: connect: permission denied",
         "docker_access"),
        ("bash: line 1: docker: command not found", "no_docker"),
        ("kex_exchange_identification: read: Connection reset by peer",
         "other"),
        ("", "other"),
        (hostslib.StillUnreachable("x", "Command '['docker', 'ps']' timed "
                                   "out after 10 seconds", 42), "timeout"),
        (hostslib.StillUnreachable("x", REFUSED, 42), "refused"),
    ]
    _wrong = []
    for err, want in _kinds:
        got = kind(err) if callable(kind) else None
        if got != want:
            _wrong.append((str(err)[:50], got, want))
    checks["…and names the kind of every failure in the table"] = (
        callable(kind) and not _wrong)
    if _wrong:
        print(f"      → {_wrong}")

    # ── /status: the overview's line ─────────────────────────────────
    (msgs, log), = drive("multi", ["/status"])
    text = "\n".join(msgs)
    checks["/status: a dead host is one sentence, with the next try"] = (
        line(en, "dead", "timeout", 60, key="status_host_dead") in text)
    checks["…a refused one says it was refused"] = (
        line(en, "refused", "refused", 60, key="status_host_dead") in text)
    checks["…and neither argv nor ssh's line is in the message"] = (
        raw_free(msgs))
    checks["…but both raw lines are in the log"] = (
        "timed out after 10 seconds" in log and REFUSED in log)
    _lines = text.split("\n")
    _count = [x for x in _lines if x.startswith("📊")]
    checks["…and the counts stay on the 📊 line, not after a dead host"] = (
        len(_count) == 1 and "🟢 2" in _count[0]
        and not any("🟢" in x for x in _lines if x.startswith("⚠️")))

    # ── /check: the walk's line ──────────────────────────────────────
    (msgs, log), = drive("multi", ["/check"])
    checks["/check: dead and refused say the sentence, next try in 60 s"] = (
        said(msgs, line(en, "dead", "timeout", 60))
        and said(msgs, line(en, "refused", "refused", 60)))
    checks["…a host whose check failed otherwise keeps its words"] = (
        said(msgs, en("host_check_failed", host="flaky",
                      error="registry did not answer in 15s")))
    checks["…no raw text in the chat"] = raw_free(msgs)
    checks["…the raw text in the log"] = REFUSED in log

    # ── a lookup, then the same lookup with the host remembered ──────
    (first, _l1), (second, _l2) = drive("multi", ["/status web",
                                                  "/status web"])
    _want = (line(en, "dead", "timeout", 60) + "\n"
             + line(en, "refused", "refused", 60))
    checks["/status web: the closing lines are the sentences"] = (
        _want in first and raw_free(first))
    checks["…the lookup's own words in the log, argv and all"] = (
        "'ps', '-a'" in _l1 and REFUSED in _l1)
    checks["…and the second time, skipped, the same sentences"] = (
        _want in second and raw_free(second)
        and "from the last try" not in "\n".join(second))
    checks["…the remembered words in the log, not the reader's"] = (
        "timed out after 10 seconds" in _l2
        and "from the last try" not in _l2)
    (_a, _la), (_b, _lb) = drive("multi", ["/status", "/status"])
    checks["/status twice: the skipped hosts' remembered words are logged"] = (
        "timed out after 10 seconds" in _lb
        and "from the last try" not in _lb)

    # A write asks every host and marks nobody dead: no next try to say.
    (msgs, _log), = drive("multi", ["/update web @dead"])
    checks["a write's lookup: the sentence without a next try"] = (
        msgs == [line(en, "dead", "timeout")])
    # …even right after a read left the host in the memory: the write
    # asked anyway and answers like a fresh one (W7).
    (_r, _l), (msgs, _log) = drive("multi", ["/status", "/update web @dead"])
    checks["…also with the host remembered dead by a read just before"] = (
        msgs == [line(en, "dead", "timeout")])

    # ── a host that answered the lookup and then lost its listing ────
    # flaky's check_all raises ContainerListUnavailable instead of its
    # registry error: the scoped /check, the dry run and the /update
    # batch each meet a host that did not answer.
    from update_checker import ContainerListUnavailable

    def _flaky_lost(bot):
        ch = bot.hosts.get("flaky").checker

        def _gone(*a, **k):
            raise ContainerListUnavailable(
                "could not list containers (rc=255): " + REFUSED)
        ch.check_all = _gone
    for _text, _retry in (("/check web", 60), ("/check --dry-run", 60),
                          ("/update web @all", None)):
        (msgs, log), = drive("multi", [_text], prep=_flaky_lost)
        checks[f"{_text}: a host lost in its check is the sentence"] = (
            said(msgs, line(en, "flaky", "refused", _retry))
            and raw_free(msgs)
            and REFUSED in log)
    # The /update batch walks without the memory, so it names no next try
    # even when the memory holds the host (here kept there by hand: a
    # lookup that reached flaky would otherwise forget it).
    _real_reach = hostslib.mark_reachable

    def _flaky_remembered(bot):
        _flaky_lost(bot)
        hostslib.mark_unreachable("flaky", "no answer within 10 seconds")
        hostslib.mark_reachable = lambda name: None
    try:
        (msgs, _log), = drive("multi", ["/update web @all"],
                              prep=_flaky_remembered)
    finally:
        hostslib.mark_reachable = _real_reach
    checks["…the /update batch says no next try, memory or not"] = (
        line(en, "flaky", "refused") in msgs)

    # ── single host: the local daemon is never skipped ───────────────
    (msgs, _log), = drive("none", ["/status web"], modes={"local": "dead"})
    checks["single host, daemon dead: the sentence, no next try"] = (
        msgs == [line(en, "local", "timeout")])
    (msgs, _log), = drive("none", ["/status"], modes={"local": "refused"},
                          refused="Cannot connect to the Docker daemon at "
                                  "unix:///var/run/docker.sock. Is the "
                                  "docker daemon running?")
    checks["single host, /status: no daemon, said short"] = (
        line(en, "local", "docker_down", key="status_host_dead")
        in "\n".join(msgs) and "Is the docker daemon running" not in
        "\n".join(msgs))

    # A plain /check (and its dry run) on one host whose daemon is dead
    # or refuses: the sentence after "Checking…", nothing raised, and no
    # "all up to date" behind it. Measured on dc152ce: only "🔍 Checking
    # for updates...", then TimeoutExpired / ContainerListUnavailable out
    # of _handle_message.
    for _mode, _kind in (("dead", "timeout"), ("refused", "docker_down")):
        for _cmd in ("/check", "/check --dry-run"):
            (msgs, _log), = drive(
                "none", [_cmd], modes={"local": _mode},
                refused="Cannot connect to the Docker daemon at "
                        "unix:///var/run/docker.sock. Is the docker daemon "
                        "running?")
            checks[f"single host, daemon {_mode}: {_cmd} says the "
                   f"sentence"] = (
                msgs == [en("checking_updates"), line(en, "local", _kind)]
                and "RAISED" not in _log)

    # ── the SSH hint stays under the sentence ────────────────────────
    import hostdiag
    _real_home = hostdiag._home_ssh
    hostdiag._home_ssh = lambda: NO_SSH_DIR
    try:
        denied = "user@192.0.2.30: Permission denied (publickey)."
        (msgs, _log), = drive("multi", ["/status web @refused"],
                              refused=denied)
        (cmsgs, _clog), = drive("multi", ["/check"], refused=denied)
    finally:
        hostdiag._home_ssh = _real_home
    hint = en("hostdiag_ssh_no_dir", dir=NO_SSH_DIR)
    checks["a lookup: SSH login refused, the hint underneath"] = (
        msgs == [line(en, "refused", "ssh_login", 60) + "\n" + hint])
    # In /check's status on several hosts (UX9) the hint stands right
    # under its line; it came after a blank line as a message of its own.
    checks["/check: the same, the hint right under its line in the "
           "status"] = (
        said(cmsgs, line(en, "refused", "ssh_login", 60) + "\n" + hint))

    # ── an error nobody named: point at /hosts check ─────────────────
    odd = "kex_exchange_identification: read: Connection reset by peer"
    (msgs, log), = drive("multi", ["/status web @refused"], refused=odd)
    checks["an unnamed failure points at /hosts check <host>"] = (
        msgs == [line(en, "refused", "other", 60)]
        and "/hosts check refused" in msgs[0])
    checks["…and its words are in the log"] = odd in log
    (msgs, _log), = drive("none", ["/status web"], modes={"local": "refused"},
                          refused=odd)
    checks["…the local host points at the log instead"] = (
        msgs == [line(en, "local", "other_local")])

    # ── /hosts check takes a managed host's name ─────────────────────
    m.EVENTS.clear()
    drive("multi", ["/hosts check dead"])
    _ev = list(m.EVENTS)
    checks["/hosts check dead: the pre-flight asks dead's endpoint"] = (
        "hostcheck.preflight('ssh://dead')" in _ev)
    m.EVENTS.clear()
    drive("multi", ["/hosts check Dead"])
    checks["…whatever its case"] = (
        "hostcheck.preflight('ssh://dead')" in m.EVENTS)
    m.EVENTS.clear()
    drive("multi", ["/hosts check local"])
    checks["…but not the local host, which has no endpoint"] = (
        "hostcheck.preflight('local')" in m.EVENTS)
    m.EVENTS.clear()
    drive("multi", ["/hosts check ssh://x"])
    checks["…an endpoint is still taken as it is"] = (
        "hostcheck.preflight('ssh://x')" in m.EVENTS)
    m.EVENTS.clear()
    drive("multi", ["/hosts check nowhere"])
    checks["…and a word that is no host's name too"] = (
        "hostcheck.preflight('nowhere')" in m.EVENTS)

    # ── German ───────────────────────────────────────────────────────
    (msgs, _log), = drive("multi", ["/check"], lang="de")
    checks["German: /check says it in German"] = (
        said(msgs, line(de, "dead", "timeout", 60))
        and de("host_dead_timeout") != en("host_dead_timeout")
        and "nicht erreichbar" in line(de, "dead", "timeout", 60))

    # ── the scheduled check's alert ──────────────────────────────────
    # A real Broadcast, so both legs are seen: Telegram, and the notifier
    # that carries e-mail, ntfy, Gotify, Matrix, webhook, Apprise and the
    # Discord channel. The short sentence is Telegram's (UX1-UX5 are its
    # look); the others have no /hosts check to look the reason up with,
    # so they keep the old alert with the reason in it (#2).
    import scheduler as sched
    from broadcast import Broadcast
    from update_checker import ContainerListUnavailable

    _printed = []

    class _Rec:
        enabled = True

        def __init__(self):
            self.got = []

        def has_channels(self):
            return True

        def send_message(self, text, **_kw):
            self.got.append(text)

    def _alert(err, endpoint="ssh://nas", seam=True, host="nas", hosts=None):
        s = sched.Scheduler.__new__(sched.Scheduler)
        tg, others = _Rec(), _Rec()
        if seam:
            s.bot = types.SimpleNamespace(
                t=en, broadcast=Broadcast(telegram=tg, notifier=others))
        else:
            s.bot = types.SimpleNamespace(
                t=en, broadcast=None, enabled=True,
                send_message=tg.send_message, notifier=others)
        s.hosts = ([types.SimpleNamespace(name="nas", endpoint=endpoint,
                                          is_local=False)]
                   if hosts is None else hosts)
        sink = io.StringIO()
        with contextlib.redirect_stdout(sink):
            s._host_failed(host, err)
        _printed.append(sink.getvalue())
        return tg.got, others.got

    _refused_err = ("could not list containers (rc=255): " + REFUSED)
    told, others = _alert(ContainerListUnavailable(_refused_err))
    checks["scheduler: a refused host's alert is the sentence"] = (
        told == [line(en, "nas", "refused")])
    checks["…the other channels keep the reason (no /hosts check there)"] = (
        others == [en("host_check_failed", host="nas", error=_refused_err)])
    told, others = _alert(subprocess.TimeoutExpired(["docker", "ps"], 30))
    checks["…a dead one's says Docker is not answering"] = (
        told == [line(en, "nas", "timeout")])
    checks["…and the other channels how long it waited"] = (
        others == [en("host_check_failed", host="nas",
                      error=en("error_timed_out", seconds=30))])
    _other_err = ("could not list containers (rc=255): "
                  "kex_exchange_identification: read: Connection reset "
                  "by peer")
    told, others = _alert(ContainerListUnavailable(_other_err))
    checks["…'other' sends Telegram to /hosts check, nobody else"] = (
        told == [line(en, "nas", "other")]
        and others == [en("host_check_failed", host="nas",
                          error=_other_err)]
        and "/hosts" not in "".join(others))
    # A single-host install: no registry, the host has no name, and the
    # scheduler stands one in. It is the local host, so 'other' points at
    # the log, not at a /hosts check that has no host to check.
    told, others = _alert(ContainerListUnavailable(_other_err), host="",
                          hosts=())
    checks["…on a single host 'other' points at the log, not /hosts check"] = (
        told == [line(en, "local", "other_local")]
        and "/hosts" not in "".join(told))
    told, others = _alert(ContainerListUnavailable(_refused_err),
                          seam=False)
    checks["…the same two texts without the seam wired in"] = (
        told == [line(en, "nas", "refused")]
        and others == [en("host_check_failed", host="nas",
                          error=_refused_err)])
    checks["…and logs nothing twice: _run printed the words already"] = (
        "unreachable" not in "".join(_printed))
    hostdiag._home_ssh = lambda: NO_SSH_DIR
    _denied = ("could not list containers (rc=255): user@nas: Permission "
               "denied (publickey).")
    try:
        told, others = _alert(ContainerListUnavailable(_denied))
    finally:
        hostdiag._home_ssh = _real_home
    checks["…an SSH refusal keeps its hint underneath"] = (
        told == [line(en, "nas", "ssh_login") + "\n\n" + hint])
    checks["…on every channel"] = (
        others == [en("host_check_failed", host="nas",
                      error=_denied + "\n\n" + hint)])
    told, others = _alert(RuntimeError("registry did not answer in 15s"))
    checks["…a check that failed otherwise keeps its words"] = (
        told == others == [en("host_check_failed", host="nas",
                              error="registry did not answer in 15s")])

    # ── every language carries every word ────────────────────────────
    _kinds_all = ("timeout", "refused", "ssh_login", "ssh_hostkey",
                  "ssh_config", "dns", "no_route", "docker_down",
                  "docker_access", "no_docker", "other", "other_local")
    # Each sentence has English's placeholders, no more and no fewer
    # (a translation that drops {seconds} or {host} still renders, and
    # says less), none is left unfilled, and its backticks pair up.
    import json
    import re
    _ph = re.compile(r"\{(\w+)\}")
    _lang_dir = os.path.join(os.path.dirname(os.path.abspath(
        hostslib.__file__)), "lang")
    with open(os.path.join(_lang_dir, "en.json"), encoding="utf-8") as f:
        _en_raw = json.load(f)
    _missing = []
    for lang in "ar de en es fr hi it ja ko nl pl pt ru tr uk zh".split():
        t = get_translator(lang)
        with open(os.path.join(_lang_dir, f"{lang}.json"),
                  encoding="utf-8") as f:
            raw = json.load(f)
        for k in [f"host_dead_{x}" for x in _kinds_all] + [
                "host_dead", "host_dead_retry", "status_host_dead",
                "status_host_dead_retry"]:
            v = t(k, host="HOSTX", why="WHYX", seconds=987)
            if v == k or not v or k not in raw:
                _missing.append(f"{lang}:{k}")
                continue
            if sorted(_ph.findall(raw[k])) != sorted(_ph.findall(_en_raw[k])):
                _missing.append(f"{lang}:{k}: placeholders")
            if "{" in v or v.count("`") % 2:
                _missing.append(f"{lang}:{k}: placeholder left or odd `")
    checks["every language has every sentence and every kind"] = (
        not _missing)
    if _missing:
        print(f"      → {_missing[:10]}")
finally:
    shutil.rmtree(m._TMP_ROOT, ignore_errors=True)

# ── verdict ────────────────────────────────────────────────────────────
print("UX5 — a dead host is one short sentence")
failed = 0
for name, ok in checks.items():
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    failed += not ok
print(f"{len(checks) - failed}/{len(checks)} passed")
sys.exit(1 if failed else 0)
