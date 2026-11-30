#!/usr/bin/env python3
"""/check across several hosts is one message that runs along (UX9).

My decision of 22.11.2026: "🔍 Checking for updates…" was a message of
its own, and after it every host said its own: "✅ `nas`: everything up
to date", "⚠️ `srv30` unreachable …", "⚠️ Host `flaky` could not be
checked: …", each one a notification. Now the opening is a status that
lists every host and is edited as each one finishes (an edit makes no
sound): "🔍 Checking for updates · 2/5", the finished hosts' lines, the
one being checked with ⏳, the rest waiting. Its last edit is the
summary, "🔍 *Check complete*" over a line per host. A host with updates
still gets its own message — that one carries the buttons. Up to date,
unreachable, failed or not checked is a line in the status and nothing
else.

The same for the dry run and for `/check <name>` on several hosts. A
single-host install keeps "🔍 Checking for updates..." and its one
answer: there is no host to count.

When the status cannot be edited (Telegram answered the opening without
a message id), every host says its own line as before; when an edit
does not land, the status goes on in a new silent message (UX1's
`LiveStatus`); when an edit raises, the line goes out on its own and the
walk goes on.

Driven on a real `TelegramBot` through `_handle_message`, with the real
`_run_full_check` / `_dry_run` / `_cmd_check_arg`, the real
`check_on_hosts`, the dead-host memory and the real i18n tables: the
command matrix's fixture (five hosts: local and nas with an update,
dead, refused, flaky). Stand-ins replace Telegram's transport only.
"""

import os
import sys
import shutil
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_telegram_dispatch_matrix as m  # noqa: E402

checks = {}
LANGS = "ar de en es fr hi it ja ko nl pl pt ru tr uk zh".split()

LOCAL_UPD = ("🔄 *1 update* · `local`\n\n• [web](https://github.com/example/"
             "web/releases/latest) (nginx:1.25) 🔖 v1.25.0 → v1.26.0\n"
             "  📦 10 MB | 🗓️ Image from 2026-01-01  [3 buttons]")
NAS_UPD = LOCAL_UPD.replace("`local`", "`nas`")
DEAD = "⚠️ `dead` unreachable (Docker is not answering) · next try in 60 s"
REFUSED = "⚠️ `refused` unreachable (connection refused) · next try in 60 s"
FLAKY = "⚠️ Host `flaky` could not be checked: registry did not answer in 15s"
HOSTS5 = ["local", "nas", "dead", "refused", "flaky"]


def run(setup, text, *, lang=None, outdated=None, modes=None, refused=None,
        send_answer=None, edit=None, prep=None):
    """One typed command on a fresh bot. Returns (record, bot).

    `send_answer` replaces what a send answers (the message is still
    recorded); `edit(text)` answers an editMessageText (it may raise);
    `prep(bot)` runs before the command."""
    import hosts as hostslib
    hostslib.forget_unreachable()
    m.EVENTS.clear()
    del m.ESCAPES[:]
    del m.STARTED[:]
    del m.THREAD_ERRORS[:]
    saved = {k: set(v) for k, v in m.OUTDATED.items()}
    real_refused = m.MatrixBackend.refused_stderr
    m.OUTDATED.update(outdated or {})
    m.MODE_OVERRIDE.update(modes or {})
    if refused is not None:
        m.MatrixBackend.refused_stderr = refused
    real_clock = hostslib.time
    hostslib.time = m._FrozenClock
    try:
        bot, checker, backends, log, data = m.build(setup)
        if lang:
            from i18n import get_translator
            bot.t = get_translator(lang)
        if send_answer is not None:
            real_send = bot.send_message

            def send(text, *a, **kw):
                real_send(text, *a, **kw)
                return send_answer
            bot.send_message = send
        if edit is not None:
            real_api = bot.api_call

            def api_call(method, data=None, *a, **k):
                if method == "editMessageText":
                    log.append(("edit", (data or {}).get("text", ""), 0))
                    return edit((data or {}).get("text", ""))
                return real_api(method, data, *a, **k)
            bot.api_call = api_call
        if prep is not None:
            prep(bot)
        rec = m._drive(bot, checker, backends, log, data, text, short=str)
        rec["escapes"] = list(m.ESCAPES)
        shutil.rmtree(data, ignore_errors=True)
        return rec, bot
    finally:
        hostslib.time = real_clock
        m.OUTDATED.clear()
        m.OUTDATED.update(saved)
        m.MODE_OVERRIDE.clear()
        m.MatrixBackend.refused_stderr = real_refused
        hostslib.forget_unreachable()


def loud(rec):
    """The messages that notify: plain sends (not edits, not silent)."""
    return [x for x in rec["out"] if not x.startswith("<")]


def edits(rec):
    return [x[len("<edit> "):] for x in rec["out"] if x.startswith("<edit> ")]


def opening(done, total, lines, hosts, head="🔍 Checking for updates"):
    rest = [f"`{h}`" for h in hosts[len(lines):]]
    body = list(lines)
    if rest:
        body.append("⏳ " + rest[0])
        body.extend("· " + h for h in rest[1:])
    return f"{head} · {done}/{total}" + ("\n\n" + "\n".join(body)
                                          if body else "")


def summary(lines, head="🔍 *Check complete*"):
    return head + "\n\n" + "\n".join(lines)


def clean(rec):
    return rec["raised"] is None and not rec["escapes"]


m._TMP_ROOT = tempfile.mkdtemp(prefix="ux9-check-")
try:
    # ── /check on five hosts ──────────────────────────────────────────
    rec, bot = run("multi", "/check")
    lines = ["🔄 `local`: 1 update", "🔄 `nas`: 1 update", DEAD, REFUSED,
             FLAKY]
    checks["/check on five hosts: one message opens it, every host listed, "
           "the first one being checked"] = (
        clean(rec) and rec["out"][:1] == [opening(0, 5, [], HOSTS5)])
    checks["…what notifies is the opening and one message per host with "
           "updates (they carry the buttons)"] = (
        loud(rec) == [opening(0, 5, [], HOSTS5), LOCAL_UPD, NAS_UPD])
    checks["…the dead, the refused and the failed host are no message of "
           "their own"] = (
        not any(("unreachable" in x or "could not be checked" in x)
                for x in loud(rec)))
    want = [opening(i, 5, lines[:i], HOSTS5) for i in range(1, 5)] \
        + [summary(lines)]
    checks["…the status counts the hosts as they finish, the next one "
           "running, the rest waiting"] = edits(rec)[:4] == want[:4]
    checks["…its last edit is the summary: \"Check complete\" over every "
           "host's line"] = edits(rec) == want
    checks["…a host's status edit comes before its own message"] = (
        rec["out"][1:3] == ["<edit> " + want[0], LOCAL_UPD])
    checks["…and every host was checked"] = (
        rec["events"] == ["check_all@local", "check_all@nas",
                          "check_all@dead", "check_all@refused",
                          "check_all@flaky"])

    # ── a host that is up to date ─────────────────────────────────────
    rec, bot = run("multi", "/check", outdated={"nas": set()})
    _lines = ["🔄 `local`: 1 update", "✅ `nas`: everything up to date",
              DEAD, REFUSED, FLAKY]
    checks["an up-to-date host is a line in the status, not a message"] = (
        clean(rec) and loud(rec) == [opening(0, 5, [], HOSTS5), LOCAL_UPD]
        and edits(rec)[-1:] == [summary(_lines)])
    rec, bot = run("multi", "/check",
                   outdated={"local": set(), "nas": set(), "flaky": set()})
    checks["nothing to update anywhere: the opening is the only message "
           "that notifies"] = (
        clean(rec) and loud(rec) == [opening(0, 5, [], HOSTS5)]
        and (edits(rec) or [""])[-1].startswith(
            "🔍 *Check complete*\n\n✅ `local`: everything up to date\n"
            "✅ `nas`"))

    # ── /check @nas: one host of several ──────────────────────────────
    rec, bot = run("multi", "/check @nas")
    checks["/check @nas: a status about that one host"] = (
        clean(rec)
        and loud(rec) == [opening(0, 1, [], ["nas"]), NAS_UPD]
        and edits(rec) == [summary(["🔄 `nas`: 1 update"])])
    rec, bot = run("multi", "/check @nas", outdated={"nas": set()})
    checks["…up to date there: one message, edited to the summary"] = (
        clean(rec) and loud(rec) == [opening(0, 1, [], ["nas"])]
        and edits(rec) == [summary(["✅ `nas`: everything up to date"])])

    # ── single-host installs: as before ───────────────────────────────
    for setup, what in (("none", "no registry"),
                        ("one", "a registry with only the local host")):
        rec, bot = run(setup, "/check")
        single = LOCAL_UPD.replace(" · `local`", "")
        checks[f"single host ({what}): \"Checking for updates...\" and the "
               f"answer, nothing edited"] = (
            clean(rec)
            and rec["out"] == ["🔍 Checking for updates...", single])
        rec, bot = run(setup, "/check", outdated={"local": set()})
        checks[f"…({what}) up to date: the old \"all up to date\""] = (
            clean(rec) and rec["out"] == [
                "🔍 Checking for updates...",
                "✅ *Docker Update Check*\nAll images are up to date."])

    # ── the status cannot be edited: every host says its own ──────────
    rec, bot = run("multi", "/check", send_answer=True,
                   outdated={"nas": set()})
    checks["no message id for the status: each host's line is a message "
           "of its own, as before"] = (
        clean(rec) and edits(rec) == []
        and loud(rec)[1:] == [LOCAL_UPD, "✅ `nas`: everything up to date",
                              DEAD, REFUSED, FLAKY])

    # ── an edit that does not land: a new silent message ──────────────
    rec, bot = run("multi", "/check",
                   edit=lambda text: {"ok": False, "error_code": 400,
                                      "description": "Bad Request: message "
                                      "to edit not found"})
    silent = [x[len("<silent> "):] for x in rec["out"]
              if x.startswith("<silent> ")]
    checks["an edit that does not land: the status goes on in a silent "
           "message, nothing said loud"] = (
        clean(rec) and silent[-1:] == [summary(lines)]
        and loud(rec) == [opening(0, 5, [], HOSTS5), LOCAL_UPD, NAS_UPD])

    # ── an edit that raises: the line on its own, the walk goes on ────
    def _boom(text):
        raise RuntimeError("edit exploded")
    rec, bot = run("multi", "/check", edit=_boom, outdated={"nas": set()})
    checks["an edit that raises: nothing raised, every host checked, each "
           "line said on its own"] = (
        clean(rec) and len(rec["events"]) == 5
        and loud(rec)[1:] == [LOCAL_UPD, "✅ `nas`: everything up to date",
                              DEAD, REFUSED, FLAKY])

    # ── the dry run ───────────────────────────────────────────────────
    rec, bot = run("multi", "/dryrun")
    dry = [x for x in loud(rec) if x.startswith("🧪")]
    checks["/dryrun on five hosts: one status, the dry run of each host "
           "with updates, no dead line of its own"] = (
        clean(rec) and len(dry) == 2
        and loud(rec) == [opening(0, 5, [], HOSTS5)] + dry
        and edits(rec)[-1:] == [summary(lines)])
    rec, bot = run("multi", "/dryrun", outdated={"nas": set()})
    dry = [x for x in loud(rec) if x.startswith("🧪")]
    checks["…an up-to-date host there is a line in the status, nothing "
           "of its own"] = (
        clean(rec) and len(dry) == 1
        and loud(rec) == [opening(0, 5, [], HOSTS5)] + dry
        and edits(rec)[-1:] == [summary(["🔄 `local`: 1 update",
                                         "✅ `nas`: everything up to date",
                                         DEAD, REFUSED, FLAKY])])

    # ── /check <name> ─────────────────────────────────────────────────
    # The hosts the lookup found dead are the status's first lines, done
    # in the opening already: no message of their own (decision UX9; the
    # should-fix batch of 29.11.2026 — until then they went out first).
    rec, bot = run("multi", "/check web")
    gone = [DEAD, REFUSED]
    order = ["dead", "refused", "local", "nas", "flaky"]
    checks["/check web on several hosts: one status, the hosts the lookup "
           "found dead its first lines"] = (
        clean(rec)
        and loud(rec) == [opening(2, 5, gone, order), LOCAL_UPD, NAS_UPD]
        and edits(rec)[-1:] == [summary(gone + ["🔄 `local`: 1 update",
                                                "🔄 `nas`: 1 update",
                                                FLAKY])])
    rec, bot = run("multi", "/check web @nas", outdated={"nas": set()})
    checks["…up to date: the status, then \"up to date\" for the name, as "
           "before"] = (
        clean(rec)
        and loud(rec)[:1] == [opening(0, 1, [], ["nas"])]
        and edits(rec) == [summary(["✅ `nas`: everything up to date"])]
        and loud(rec)[1:] == [bot.t("check_scoped_uptodate", count=1,
                                    pattern="web")])

    # flaky answers the lookup and then loses its listing: a host that
    # did not answer, met inside the walk.
    from update_checker import ContainerListUnavailable

    def _flaky_lost(bot):
        def _gone(*a, **k):
            raise ContainerListUnavailable(
                "could not list containers (rc=255): "
                + m.MatrixBackend.refused_stderr)
        bot.hosts.get("flaky").checker.check_all = _gone
    rec, bot = run("multi", "/check web", prep=_flaky_lost)
    lost = "⚠️ `flaky` unreachable (connection refused) · next try in 60 s"
    checks["…a host lost inside its check is a line in the status, not a "
           "message"] = (
        clean(rec)
        and loud(rec) == [opening(2, 5, gone, order), LOCAL_UPD, NAS_UPD]
        and edits(rec)[-1:] == [summary(gone + ["🔄 `local`: 1 update",
                                                "🔄 `nas`: 1 update",
                                                lost])])

    # ── the opening cannot be sent ────────────────────────────────────
    def _no_opening(bot):
        real = bot.send_message

        def send(text, *a, **kw):
            if text.startswith("🔍 Checking for updates · "):
                raise RuntimeError("Telegram said no")
            return real(text, *a, **kw)
        bot.send_message = send
    rec, bot = run("multi", "/check", prep=_no_opening,
                   outdated={"nas": set()})
    checks["an opening that raises: nothing raised, each host says its own "
           "line as before"] = (
        clean(rec) and edits(rec) == []
        and loud(rec) == [LOCAL_UPD, "✅ `nas`: everything up to date",
                          DEAD, REFUSED, FLAKY])

    # /check web with no status to show them in: the lookup's dead hosts
    # are still said, as a message, before the hosts' own lines.
    rec, bot = run("multi", "/check web", prep=_no_opening)
    checks["…/check web too: the dead hosts of the lookup still said"] = (
        clean(rec) and edits(rec) == []
        and loud(rec)[:1] == [DEAD + "\n" + REFUSED]
        and FLAKY in loud(rec))

    # ── the pin list cannot be read ───────────────────────────────────
    def _bad_pins(bot):
        with open(bot.config.pinned_file, "w", encoding="utf-8") as f:
            f.write("{not json")
    rec, bot = run("multi", "/check", prep=_bad_pins)
    pins = bot.t("check_pin_list_unreadable")
    checks["pin list unreadable: said once, and the hosts are \"not "
           "checked\" in the status"] = (
        clean(rec) and loud(rec) == [opening(0, 5, [], HOSTS5), pins]
        and edits(rec)[-1:] == [summary(["📌 `local`: not checked",
                                         "📌 `nas`: not checked",
                                         DEAD, REFUSED, FLAKY])])
    rec, bot = run("multi", "/dryrun", prep=_bad_pins)
    checks["…the same in the dry run"] = (
        clean(rec) and loud(rec) == [opening(0, 5, [], HOSTS5), pins]
        and edits(rec)[-1:] == [summary(["📌 `local`: not checked",
                                         "📌 `nas`: not checked",
                                         DEAD, REFUSED, FLAKY])])
    rec, bot = run("multi", "/check web", prep=_bad_pins)
    checks["…and in /check web"] = (
        clean(rec)
        and loud(rec) == [opening(2, 5, gone, order), pins]
        and edits(rec)[-1:] == [summary(gone + ["📌 `local`: not checked",
                                                "📌 `nas`: not checked",
                                                FLAKY])])

    # ── the SSH hint under a refused host ─────────────────────────────
    import hostdiag
    real_home = hostdiag._home_ssh
    hostdiag._home_ssh = lambda: m._NO_SSH_DIR
    try:
        rec, bot = run("multi", "/check @refused",
                       refused="user@192.0.2.30: Permission denied "
                               "(publickey).")
    finally:
        hostdiag._home_ssh = real_home
    hint = bot.t("hostdiag_ssh_no_dir", dir=m._NO_SSH_DIR)
    checks["an SSH hint stands under its host's line in the status"] = (
        clean(rec) and bool(hint)
        and loud(rec) == [opening(0, 1, [], ["refused"])]
        and edits(rec) == [summary([
            "⚠️ `refused` unreachable (SSH login refused) · next try in "
            "60 s\n" + hint])])
    hostdiag._home_ssh = lambda: m._NO_SSH_DIR
    try:
        rec, bot = run("multi", "/check @refused", send_answer=True,
                       refused="user@192.0.2.30: Permission denied "
                               "(publickey).")
    finally:
        hostdiag._home_ssh = real_home
    checks["…and with no status to edit, its own message with the hint "
           "after a blank line, as before"] = (
        clean(rec) and edits(rec) == []
        and loud(rec)[1:] == [
            "⚠️ `refused` unreachable (SSH login refused) · next try in "
            "60 s\n\n" + hint])

    # ── languages ─────────────────────────────────────────────────────
    rec, bot = run("multi", "/check", lang="de", outdated={"nas": set()})
    t = bot.t
    checks["in German: the status's heading, its lines and the summary"] = (
        clean(rec)
        and (loud(rec) or [""])[0].startswith(
            t("check_progress", done=0, total=5) + "\n\n⏳ `local`")
        and (loud(rec) or [""])[0] != opening(0, 5, [], HOSTS5)
        and (edits(rec) or [""])[-1].startswith(
            t("check_done") + "\n\n" + t("check_host_one", host="local")
            + "\n" + t("host_check_uptodate", host="nas")))
    from i18n import get_translator
    en = get_translator("en")
    bad = []
    for lang in LANGS:
        tr = get_translator(lang)
        try:
            got = [tr("check_progress", done=2, total=5), tr("check_done"),
                   tr("check_host_one", host="nas"),
                   tr("check_host_many", host="nas", count=7),
                   tr("check_host_pins", host="nas")]
        except Exception:                                   # noqa: BLE001
            bad.append(lang)
            continue
        if (not got[0].startswith("🔍 ") or "2/5" not in got[0]
                or not got[1].startswith("🔍 *") or "`nas`" not in got[2]
                or "7" not in got[3] or "`nas`" not in got[4]
                or "{" in "".join(got)
                or (lang != "en" and got[1] == en("check_done"))
                or got[1] == "check_done"):
            bad.append(lang)
    checks["in all 16 languages: the five new lines, own words, the "
           "values in them"] = bad == []
    # ── a summary too long for one message loses no host ─────────────
    # The real CheckStatus, edits that land: fourteen hosts that each
    # say a long failure line. The summary keeps the newest under the
    # limit ("… 4"), and the ones it had to leave out go in a message
    # of their own. Measured on 5ec7886 (review of UX9): srv00 to srv03
    # were named nowhere.
    from live_status import CheckStatus

    class _Sender:
        def __init__(self):
            self.sent, self.edited, self.n = [], [], 100

        def send_message(self, text, **_k):
            self.n += 1
            self.sent.append(text)
            return {"ok": True, "result": {"message_id": self.n}}

        def edit_message_text(self, mid, text, **_k):
            self.edited.append(text)
            return True

    _hint = en("hostdiag_ssh_bad_owner", dir="/root/.ssh")
    _names = [f"srv{i:02d}" for i in range(14)]
    _snd = _Sender()
    _st = CheckStatus(_snd, t=en, hosts=_names, log=lambda *_a: None)
    _st.begin()
    _shown = [_st.host(f"⚠️ `{h}` unreachable (SSH login refused) · next "
                       f"try in 60 s\n{_hint}") for h in _names]
    _everywhere = "\n".join(_snd.sent[1:] + _snd.edited[-1:])
    checks["a summary over the limit: every host is named somewhere"] = (
        all(_shown) and all(f"`{h}`" in _everywhere for h in _names)
        and len(_snd.edited[-1]) <= 3900)
    checks["…the hosts the summary left out in one message of their own"] = (
        len(_snd.sent) == 2 and "`srv00`" in _snd.sent[1]
        and "`srv00`" not in _snd.edited[-1])
    _snd2 = _Sender()
    _st2 = CheckStatus(_snd2, t=en, hosts=_names[:3], log=lambda *_a: None)
    _st2.begin()
    [_st2.host(f"✅ `{h}`: everything up to date") for h in _names[:3]]
    checks["…and a summary that fits sends nothing more"] = (
        len(_snd2.sent) == 1)
finally:
    shutil.rmtree(m._TMP_ROOT, ignore_errors=True)

# ── verdict ────────────────────────────────────────────────────────────
print("UX9 — /check on several hosts is one message that runs along")
failed = 0
for name, ok in checks.items():
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    failed += not ok
print(f"{len(checks) - failed}/{len(checks)} passed")
sys.exit(1 if failed else 0)
