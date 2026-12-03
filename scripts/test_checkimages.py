#!/usr/bin/env python3
"""/checkimages command + docksentry-selfupdate hint in /check (#2, @famewolf).

Two related additions:
1. /checkimages is a dry-run counterpart to /cleanup — how much space would
   `/cleanup` free right now, plus the AUTO_CLEANUP status.
2. /check's selfupdate hint was silently broken since the initial-release
   self-filter: get_running_containers skips docksentry, so `updates` never
   contained it, so the hint (`any(u.name == own_name for u in updates)`)
   never fired. Now asks the checker directly.

Pure logic. Exits non-zero on any failure.
"""
import sys, os, types

import srcslice

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from telegram_bot import TelegramBot
from i18n import get_translator


def main():
    checks = {}

    # ── _build_checkimages_msg ──
    bot = types.SimpleNamespace(t=get_translator("en"))
    build = lambda r, a: TelegramBot._build_checkimages_msg(bot, r, a)

    msg_nothing = build(0, False)
    checks["msg: nothing → 'Nothing to clean up'"] = "Nothing to clean up" in msg_nothing
    checks["msg: nothing → NO reclaimable line"] = "reclaimable" not in msg_nothing

    msg_gb_off = build(20 * 1024**3, False)
    # Decimal SI, one place for gigabytes, a space before the unit —
    # ours rather than the runtime's "21.47GB", because a dot is the
    # thousands separator wherever the reader is German (#63).
    checks["msg: 20 GiB shows as decimal GB"] = "21.5 GB" in msg_gb_off
    checks["msg: auto-cleanup OFF hint present"] = "OFF" in msg_gb_off

    msg_gb_on = build(20 * 1024**3, True)
    checks["msg: auto-cleanup ON hint present"] = "ON" in msg_gb_on
    checks["msg: no OFF hint when ON"] = "OFF" not in msg_gb_on

    msg_mb = build(150 * 1024**2, False)
    # Whole megabytes: a megabyte is not worth a decimal.
    checks["msg: small totals are whole megabytes"] = "157 MB" in msg_mb

    # ── /checkimages walks every host, like /cleanup (#2, @famewolf:
    # "take a pass across all the commands and ensure they act on the
    # appropriate host"). It used to answer for the local box only,
    # while its sibling /cleanup walked all of them — the quiet kind of
    # inconsistency that made a remote problem look local. ──
    block = srcslice.method_source(TelegramBot, "_cmd_checkimages",
                                   label="telegram_bot.py: _cmd_checkimages")
    # Stated as the intent, not as one spelling of it: the per-host walk
    # moved into `container_flags.reclaimable`, and a check that insisted
    # on the old lines would have failed the extraction rather than the
    # behaviour (#63).
    checks["/checkimages walks every managed host"] = block is not None and (
        "container_flags.reclaimable(" in block or "host_checkers" in block)
    # A whole message that belongs to one host names that host —
    # including the local one, which used to go unlabelled and left you
    # guessing which of two messages was which (#63, owner-reported).
    checks["…tags each answer with its host"] = block is not None and (
        "_host_message_tag(" in block or "_host_tag(" in block
        or "@{host_name}" in block)
    checks["…and measures on each host's own checker"] = block is not None and (
        "checker_for=" in block or "host_checker.reclaimable_bytes()" in block)

    # Behaviourally: three hosts, one unreachable, all three answer.
    class FakeChecker:
        def __init__(self, val, boom=False):
            self.val = val
            self.boom = boom
        def reclaimable_bytes(self):
            if self.boom:
                raise RuntimeError("host unreachable")
            return self.val

    # The walk over the hosts is `container_flags.reclaimable`, the one
    # every channel's /checkimages asks. These checks used to run a copy
    # of an older walk written out here, so the real one could drop an
    # unreachable host and they stayed green (audit A73, measured: the
    # `host_check_failed` reply replaced by `continue`, every check ✅).
    import container_flags
    walked = {"local": FakeChecker(20 * 1024**3),
              "dock8520": FakeChecker(0, boom=True),
              "docknas": FakeChecker(5 * 1024**3)}
    targets = [types.SimpleNamespace(name=n, is_local=(n == "local"))
               for n in walked]
    replies, total = container_flags.reclaimable(
        targets, checker_for=lambda h: walked[h.name])
    by_host = {getattr(r.host, "name", None): r for r in replies}
    checks["walk: every host produces a line"] = (
        sorted(by_host) == sorted(walked) and len(replies) == 3)
    checks["walk: the reachable hosts report their size"] = (
        (by_host.get("local") is not None
         and by_host["local"].values.get("bytes") == 20 * 1024**3)
        and (by_host.get("docknas") is not None
             and by_host["docknas"].values.get("bytes") == 5 * 1024**3)
        and total == 25 * 1024**3)
    checks["walk: the unreachable host is reported, not skipped"] = (
        by_host.get("dock8520") is not None
        and by_host["dock8520"].key == "host_check_failed"
        and by_host["dock8520"].ok is False)

    # The line for a host that could not be read kept its first 80
    # characters: with the CLI's real words for a refused SSH link that
    # is the preamble and a URL, and ssh's reason at the end was cut off;
    # a timeout quoted Python's argv (review of 1391caf, the T2/T3
    # goldens). Both ends now, through errfmt as in #2, and a timeout
    # says how long it waited, in the reader's language.
    import subprocess
    refused_words = (
        'error during connect: Post "http://docker.example.com/v1.54/'
        'containers/json": command [ssh -o ConnectTimeout=30 -T -- '
        '192.0.2.30 docker system dial-stdio] has exited with exit status '
        '255, make sure the URL is valid, and Docker 18.09 or later is '
        'installed on the remote host: stderr=ssh: connect to host '
        '192.0.2.30 port 22: Connection refused')

    class _Raises:
        def __init__(self, exc):
            self.exc = exc

        def reclaimable_breakdown(self):
            raise self.exc
    de = get_translator("de")
    raising = {"refused": _Raises(RuntimeError(refused_words)),
               "dead": _Raises(subprocess.TimeoutExpired(
                   ["docker", "-H", "ssh://dead", "system", "df"], 15))}
    targets2 = [types.SimpleNamespace(name=n, is_local=False)
                for n in raising]
    try:
        replies2, _ = container_flags.reclaimable(
            targets2, checker_for=lambda h: raising[h.name], t=de)
    except TypeError:
        replies2, _ = container_flags.reclaimable(
            targets2, checker_for=lambda h: raising[h.name])
    err2 = {getattr(r.host, "name", None): r.params.get("error", "")
            for r in replies2}
    checks["walk: a refused SSH link keeps ssh's reason at the end"] = (
        err2.get("refused", "").endswith("port 22: Connection refused")
        and err2["refused"].startswith("error during connect")
        and len(err2["refused"]) <= 200)
    checks["walk: a host that timed out says how long, in the reader's "
           "language, not Python's argv"] = (
        err2.get("dead") == de("error_timed_out", seconds="15"))

    # …and the chats hand it their reader's language: the matrices run
    # in English, where a missing `t` reads the same.
    import ast
    app_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "app")
    for fname in ("telegram_bot.py", "discord_bot.py"):
        with open(os.path.join(app_dir, fname), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and getattr(n.func, "attr", "") == "reclaimable"]
        checks[f"{fname}: /checkimages hands reclaimable its translator"] = (
            bool(calls) and all(
                any(k.arg == "t" and ast.unparse(k.value) == "self.t"
                    for k in n.keywords) for n in calls))

    # ── selfupdate hint via checker.has_selfupdate_available (not updates list) ──
    # Driven through the real /check (`TelegramBot._run_full_check`), the
    # one place the hint is said. The checks here used to run their own
    # copy of the `if` and count their own fake sends, so /check could
    # drop the hint and stay green (audit A26, measured: the line turned
    # into `if False:` and every check here passed).
    en = get_translator("en")
    hint_text = en("docksentry_update_hint")

    class _HintChecker:
        def __init__(self, newer, updates=()):
            self.newer = newer
            self.updates = list(updates)

        def check_all(self, bot=None):
            return list(self.updates)

        def has_selfupdate_available(self):
            return self.newer

    def _check(newer, updates=(), fail=False):
        b = TelegramBot.__new__(TelegramBot)
        sent = []
        b.send_message = lambda text, **kw: sent.append(text)
        b.notify_updates = lambda u: sent.append("UPDATES")
        b.notify_no_updates = lambda: sent.append("UPTODATE")
        b.t = en
        b._multi = lambda: False
        b.config = types.SimpleNamespace(debug=False)
        chk = _HintChecker(newer, updates)
        if fail:
            def _boom(bot=None):
                raise OSError("Cannot connect to the Docker daemon")
            chk.check_all = _boom
        run = srcslice.attr(b, "_run_full_check",
                            label="TelegramBot._run_full_check")
        if run is None:
            return None
        run(chk, None)
        return sent

    yes = _check(True)
    checks["hint: /check says it when the checker says yes"] = (
        yes is not None and yes.count(hint_text) == 1)
    checks["…after the answer about the containers"] = (
        yes is not None and hint_text in yes and "UPTODATE" in yes
        and yes.index("UPTODATE") < yes.index(hint_text))
    no = _check(False)
    checks["hint: silent when checker says no"] = (
        no is not None and "UPTODATE" in no and hint_text not in no)
    with_updates = _check(True, updates=[{"name": "web"}])
    checks["hint: also when other containers have updates"] = (
        with_updates is not None and "UPDATES" in with_updates
        and with_updates.count(hint_text) == 1)
    dead = _check(True, fail=True)
    checks["hint: not when the host did not answer (same daemon)"] = (
        dead is not None and hint_text not in dead)

    # ── Discord's /checkimages with many hosts it cannot read (F13) ──
    # A host's error keeps both ends since the review of 1391caf (160
    # characters), and Discord says every host in one reply clipped at
    # 1900: with ten refused SSH hosts the later hosts and the closing
    # cleanup hint were cut off (delta audit over F12, 2017 characters).
    import discord_bot as _db

    class _Host:
        def __init__(self, name, local=False):
            self.name, self.is_local = name, local

    _ssh = ('error during connect: Get "http://docker.example.com/v1.47/'
            'system/df": command [ssh -o ConnectTimeout=30 -T -- {h} docker '
            'system dial-stdio] has exited with exit status 255, make sure '
            'the URL is valid, and Docker 18.09 or later is installed on '
            'the remote host: stderr=ssh: connect to host {h} port 22: '
            'Connection refused')

    class _Dead:
        def __init__(self, h):
            self.h = h

        def reclaimable_breakdown(self):
            raise RuntimeError(_ssh.format(h=self.h))

    class _Full:
        def reclaimable_breakdown(self):
            return {"images": 2 * 10**9}

    _hosts = [_Host("local", True)] + [_Host(f"srv{i:02d}")
                                       for i in range(10)]
    _bot = _db.DiscordBot.__new__(_db.DiscordBot)
    _bot.config = types.SimpleNamespace(disk_warn_auto_cleanup=False,
                                        language="en")
    _bot.hosts = types.SimpleNamespace(is_multi=True,
                                       names=[h.name for h in _hosts])
    _bot._checker_for = lambda h: _Full() if h.is_local else _Dead(h.name)
    try:
        _out = _bot._cmd_checkimages({}, aim=types.SimpleNamespace(
            error=None, targets=_hosts))
    except Exception as e:                                  # noqa: BLE001
        _out = f"raised {type(e).__name__}: {e}"
    _hint = _bot.t("chan_run_cleanup_hint")
    checks["F13 Discord /checkimages, ten hosts it cannot read: within "
           "Discord's limit"] = len(_out) <= 1900
    checks["F13 …every host is named"] = all(
        f"`{h.name}`" in _out for h in _hosts[1:])
    checks["F13 …and the closing cleanup hint is still there"] = (
        _out.rstrip().endswith(_hint))
    # …and with so many that even short errors do not fit, the clip takes
    # host lines, never the hint.
    _many = [_Host("local", True)] + [_Host(f"srv{i:02d}")
                                      for i in range(60)]
    try:
        _out2 = _bot._cmd_checkimages({}, aim=types.SimpleNamespace(
            error=None, targets=_many))
    except Exception as e:                                  # noqa: BLE001
        _out2 = f"raised {type(e).__name__}: {e}"
    checks["F13 …sixty hosts: within the limit, and the hint is still the "
           "last line"] = (len(_out2) <= 1900
                           and _out2.rstrip().endswith(_hint))
    if not all(checks[k] for k in checks if k.startswith("F13")):
        print(f"      → {len(_out)} characters:\n{_out[-400:]}")

    for k, v in checks.items():
        print(("  ✅" if v else "  ❌"), k)
    if not all(checks.values()):
        print("FAIL")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
