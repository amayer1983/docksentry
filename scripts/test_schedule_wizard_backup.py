#!/usr/bin/env python3
"""The schedule, the setup wizard and the backup sentences hold what they say.

Five findings from the 3.0 audit, each measured before it changed
(the numbers below are from e66f01c):

- A13: `validate_cron("*/0 18 * * *")` said (True, None). Saved in
  Settings (or in settings.json, which the load checks with the same
  function), `cron_matches` raised ZeroDivisionError on the next round and
  `Scheduler._run` didn't catch it: the scheduler thread ended. No checks,
  no monitor, no disk check, no heartbeat after that, and the bots kept
  answering as if nothing were wrong.
- A21: the setup wizard saved any schedule, without the check the
  Settings page makes. `0 9 * * MON` was taken, never fired, and after
  the next start the load replaced it with CRON_SCHEDULE (daily 18:00).
- A08: the refusal for a backup without a Web UI password told a first
  run to "use an export with passwords and tokens". A password that came
  from WEB_PASSWORD is in no export, so that advice went in a circle.
- A09: the wizard's restore button promised "restore it and skip the
  rest of this", which a normal backup (no password in it) doesn't get.
- A01: a restore whose first write failed on a read-only data directory
  tried to put back every file it had read, failed at that too and said
  "Only partly undone … may still hold the backup's data", though not a
  byte had changed.

What runs is the real code: `validate_cron`, `Scheduler._run` on a
thread of its own (clock and sleep handed in), the real handler for the
wizard and the import, `backup.build` and `backup.restore` on real data
directories. A read-only directory is stood in for by `tempfile.mkstemp`
refusing that directory, the way it refuses on a ro volume, so it fails
the same for root and on a CI runner.
"""
import atexit
import base64
import contextlib
import errno
import html
import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import types
from datetime import datetime
from urllib.parse import urlencode

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import backup  # noqa: E402
import config as _config_mod  # noqa: E402
import container_store  # noqa: E402
import monitor  # noqa: E402
import notify_retry  # noqa: E402
import scheduler  # noqa: E402
import web_ui  # noqa: E402
import webauth  # noqa: E402
import weekly_report  # noqa: E402

checks = {}
_ENV = ("DATA_DIR", "WEB_PASSWORD", "LANGUAGE", "WEB_USERNAME",
        "CRON_SCHEDULE")
LANG_DIR = os.path.join(os.path.dirname(__file__), "..", "app", "lang")


def _lang(code):
    with open(os.path.join(LANG_DIR, code + ".json"), encoding="utf-8") as f:
        return json.load(f)


EN = _lang("en")
LANGS = sorted(n[:-5] for n in os.listdir(LANG_DIR) if n.endswith(".json"))


# Every directory this run makes sits under one root that goes when the
# run ends, pass or fail — the ratchet runs this file once per entry.
_ROOT = tempfile.mkdtemp(prefix="ds-f3-")
atexit.register(shutil.rmtree, _ROOT, True)


def _data_dir():
    return tempfile.mkdtemp(dir=_ROOT)


def _boot(work, password=None, log=None):
    keep = {k: os.environ.get(k) for k in _ENV}
    for k in _ENV:
        os.environ.pop(k, None)
    os.environ["DATA_DIR"] = work
    if password:
        os.environ["WEB_PASSWORD"] = password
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


def _server():
    return types.SimpleNamespace(
        sessions=webauth.SessionStore(idle_seconds=3600, max_seconds=86400),
        audit=None, token_seen={}, debug=False)


def _request(cfg, method, path, headers=None, body=b""):
    cls = web_ui.create_handler(cfg, checker=None,
                                bot=types.SimpleNamespace(t=None,
                                                          enabled=False),
                                store=container_store.ContainerStore(cfg),
                                restart_discord=lambda *_a, **_k: None)
    h = cls.__new__(cls)
    h.path = path
    h.command = method
    h.request_version = "HTTP/1.1"
    h.requestline = f"{method} {path} HTTP/1.1"
    h.client_address = ("127.0.0.1", 0)
    h.headers = dict({"Host": "x", "Content-Length": str(len(body))},
                     **(headers or {}))
    h.rfile = io.BytesIO(body)
    h.wfile = io.BytesIO()
    h.server = _server()
    with contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        try:
            (h.do_GET if method == "GET" else h.do_POST)()
        except Exception as e:                              # noqa: BLE001
            return 0, {}, f"RAISED {type(e).__name__}: {e}"
    raw = h.wfile.getvalue().decode("utf-8", "replace")
    head, _sep, text = raw.partition("\r\n\r\n")
    lines = head.split("\r\n")
    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError):
        status = 0
    hdrs = {}
    for ln in lines[1:]:
        k, _s, v = ln.partition(":")
        hdrs[k.strip().lower()] = v.strip()
    return status, hdrs, text


def _basic(user, pw):
    raw = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


def _post(cfg, path, fields, headers=None):
    return _request(cfg, "POST", path,
                    dict({"Origin": "http://x",
                          "Content-Type": "application/x-www-form-urlencoded"},
                         **(headers or {})),
                    urlencode(fields).encode())


def _wizard(cfg, cron, pw=None):
    fields = [("setup_code", web_ui.setup_code(cfg)),
              ("web_username", "")]
    if pw:
        fields += [("web_password", pw), ("web_password_confirm", pw)]
    else:
        fields += [("no_password", "1")]
    fields += [("language", "en"), ("cron_schedule", cron),
               ("discord_webhook", ""), ("webhook_url", ""),
               ("auto_mode", "manual")]
    return _post(cfg, "/api/wizard", fields)


def _import(cfg, bundle, headers=None):
    st, _h, text = _request(cfg, "POST", "/api/backup_import",
                            dict({"Origin": "http://x",
                                  "Content-Type": "application/json",
                                  "X-Setup-Code": web_ui.setup_code(cfg)},
                                 **(headers or {})),
                            json.dumps(bundle).encode())
    try:
        return st, json.loads(text)
    except ValueError:
        return st, {"raw": text[:200]}


def _files(work):
    out = {}
    for name in sorted(os.listdir(work)):
        p = os.path.join(work, name)
        if os.path.isfile(p):
            with open(p, "rb") as f:
                out[name] = f.read()
    return out


# ── A13: a zero step is no schedule, and the loop outlives one anyway ──
ZERO_STEPS = ("*/0 18 * * *", "1-5/0 * * * *", "0 0-23/0 * * *",
              "0 18 * * */0", "0 18 */0 * *")
for expr in ZERO_STEPS:
    ok, why = scheduler.validate_cron(expr)
    checks[f"validate_cron turns away a zero step: {expr!r}"] = (
        ok is False and isinstance(why, str) and bool(why))
for expr in ("*/5 * * * *", "1-5/2 * * * *", "0 18 * * *", "0 9 * * 1",
             "*/1 * * * *"):
    checks[f"…and still takes {expr!r}"] = (
        scheduler.validate_cron(expr) == (True, None))

# The Settings page asks the same function: the schedule stays as it was.
s_dir = _data_dir()
sc = _boot(s_dir, password="pw")
s_st, s_hd, _t = _post(sc, "/settings", [("cron_schedule", "*/0 18 * * *")],
                       _basic("", "pw"))
checks["Settings refuses */0 with its error and keeps the schedule"] = (
    s_st in (302, 303) and "/settings?error=" in s_hd.get("location", "")
    and sc.cron_schedule == "0 18 * * *")

# settings.json holding one (a hand edit, or saved before this): the load
# turns it away with a start line, the environment's value stays.
l_dir = _data_dir()
with open(os.path.join(l_dir, "settings.json"), "w", encoding="utf-8") as f:
    json.dump({"cron_schedule": "*/0 18 * * *"}, f)
l_log = []
lc = _boot(l_dir, log=l_log)
checks["a zero step in settings.json is not applied at the start, and "
       "the start log says so"] = (
    lc.cron_schedule == "0 18 * * *" and "cron_schedule" in l_log[0]
    and "*/0 18 * * *" in l_log[0])

TICK = datetime(2026, 11, 18, 18, 0, 0)


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return TICK


def run_loop(cron, passes=4, throwing_checkers=False, flaky_hosts=False,
             no_worker=False):
    """Drive the real `Scheduler._run` on a thread of its own, `passes`
    rounds. Returns what happened, the log and what ended the thread.

    The cron minute's pass runs on a worker thread the loop starts
    (`_tick`); `no_worker` makes that start fail."""
    done = {"rounds": 0, "check_all": 0, "disk": 0, "monitor": 0,
            "died": []}
    tmp = tempfile.mkdtemp(dir=_ROOT)
    cfg = types.SimpleNamespace(
        cron_schedule=cron, auto_selfupdate=False, auto_cleanup=False,
        monitor_enabled=True, monitor_interval_seconds=30,
        disk_check_interval_seconds=30,
        maintenance_file=os.path.join(tmp, "maintenance.json"),
        deferred_check_file=os.path.join(tmp, "deferred.json"),
        language="en")

    class Checker:
        def check_all(self):
            done["check_all"] += 1
            return []

    class Bot:
        enabled = False
        notifier = None
        broadcast = None

        def t(self, key, **kw):
            return key

        def check_selfupdate_auto(self, defer_check=False):
            return False

        def handle_autoupdates(self, updates, checker):
            return 0

    class FakeMonitor:
        def __init__(self, *a, host_name="", **k):
            self.host_name = host_name

        def tick(self):
            done["monitor"] += 1

    s = scheduler.Scheduler(cfg, Checker(), Bot())
    s._check_disk_space = lambda: done.__setitem__("disk", done["disk"] + 1)
    done["after_tick"] = 0
    _real_after = s._after_tick

    def _count_after():
        done["after_tick"] += 1
        return _real_after()
    s._after_tick = _count_after
    if throwing_checkers:
        # The real `_tick` and the real pass on its worker, with the
        # host list throwing: it lies outside every try of the walk.
        def _boom():
            raise RuntimeError("host list gone")
        s._checkers = _boom
    elif not no_worker:
        s._tick = lambda minute: done.__setitem__(
            "check_all", done["check_all"] + 1) or scheduler.TICK_STARTED
    if flaky_hosts:
        # The monitors are built from the host list when the loop starts;
        # it throws once, then answers.
        _asked = []

        def _flaky():
            _asked.append(1)
            if len(_asked) == 1:
                raise RuntimeError("host list gone")
            return [(Checker(), "")]
        s._checkers = _flaky
    clk = {"t": 1000.0}

    def fake_sleep(sec):
        clk["t"] += sec
        done["rounds"] += 1
        if done["rounds"] >= passes:
            s.running = False

    saved = (scheduler.time, scheduler.datetime, monitor.ContainerMonitor,
             weekly_report.maybe_send_weekly_report, notify_retry.flush,
             threading.excepthook, scheduler.threading)
    if no_worker:
        class _NoThread:
            def __init__(self, *a, **k):
                raise RuntimeError("can't start new thread")
        scheduler.threading = types.SimpleNamespace(
            Thread=_NoThread, Event=threading.Event, Lock=threading.Lock)
    scheduler.time = types.SimpleNamespace(
        monotonic=lambda: clk["t"], sleep=fake_sleep, time=lambda: clk["t"])
    scheduler.datetime = FixedClock
    monitor.ContainerMonitor = FakeMonitor
    weekly_report.maybe_send_weekly_report = lambda *a, **k: False
    notify_retry.flush = lambda *a, **k: None
    # A thread that dies is recorded, not printed: a dead loop is the
    # failure here, and it shows as a red check.
    threading.excepthook = lambda a: done["died"].append(
        f"{a.exc_type.__name__}: {a.exc_value}")
    out = io.StringIO()
    s.running = True
    try:
        with contextlib.redirect_stdout(out):
            th = threading.Thread(target=s._run, daemon=True)
            th.start()
            th.join(20)
            # The pass the loop started, to its end: what it logs and
            # how its thread ends belong to this run.
            worker = getattr(s, "_worker", None)
            if worker is not None:
                worker.join(20)
                done["pass_alive_after"] = worker.is_alive()
    finally:
        (scheduler.time, scheduler.datetime, monitor.ContainerMonitor,
         weekly_report.maybe_send_weekly_report, notify_retry.flush,
         threading.excepthook, scheduler.threading) = saved
    s.running = False
    done["alive_after"] = th.is_alive()
    done["guard"] = s._pass.running()
    done["log"] = out.getvalue()
    return done


for expr in ("*/0 18 * * *", "0 18 * * */0"):
    r = run_loop(expr)
    checks[f"the scheduler loop outlives {expr!r}: every round runs"] = (
        not r["died"] and r["rounds"] == 4 and not r["alive_after"])
    checks[f"…the disk check and the monitor go on ({expr!r})"] = (
        r["disk"] >= 2 and r["monitor"] >= 2)
    checks[f"…no pass runs, as with any schedule it can't use ({expr!r})"] = (
        r["check_all"] == 0)
    _said = [ln for ln in r["log"].splitlines() if expr in ln
             and "Scheduler started" not in ln]
    checks[f"…and the log says it once, with the schedule ({expr!r})"] = (
        len(_said) == 1)
    if r["died"] or len(_said) != 1:
        print(f"      → {expr!r}: died {r['died']}, rounds {r['rounds']}, "
              f"said {_said}")
good = run_loop("0 18 * * *")
checks["…while a schedule it can use still runs its pass"] = (
    not good["died"] and good["check_all"] == 1)

# ── B11: a pass that throws ends the pass, not the thread ──────────────
thr = run_loop("0 18 * * *", throwing_checkers=True)
checks["a pass whose host list throws does not end the scheduler thread"] = (
    not thr["died"] and thr["rounds"] == 4 and not thr["alive_after"])
# The pass runs on its own worker thread; the throw ends the pass there,
# caught, and the guard is free for the next cron minute.
checks["…nor does its own thread die of it, and the next pass may run"] = (
    not thr["died"] and thr.get("pass_alive_after") is False
    and thr["guard"] is None)
checks["…the round still ends in `_after_tick`, every round"] = (
    thr["after_tick"] == 4)
_failed = [ln for ln in thr["log"].splitlines()
           if "failed" in ln and "host list gone" in ln]
checks["…and the log says which pass failed and why"] = (
    len(_failed) == 1 and "2026-11-18 18:00" in _failed[0])
if thr["died"] or thr["after_tick"] != 4:
    print(f"      → died {thr['died']}, rounds {thr['rounds']}, "
          f"after_tick {thr['after_tick']}")

# The pass's worker cannot be started: that minute has no pass, the loop
# goes on, and the guard `_tick` took for the pass is free again.
nw = run_loop("0 18 * * *", no_worker=True)
checks["a pass whose worker thread cannot be started does not end the "
       "scheduler thread"] = (
    not nw["died"] and nw["rounds"] == 4 and not nw["alive_after"]
    and nw["after_tick"] == 4)
_nw_failed = [ln for ln in nw["log"].splitlines() if "failed" in ln]
checks["…the log says which pass failed and why, once"] = (
    _nw_failed == ["Scheduled check at 2026-11-18 18:00 failed: "
                   "can't start new thread"])
checks["…and the next pass may run"] = nw["guard"] is None
if nw["died"] or len(_nw_failed) != 1:
    print(f"      → no worker: died {nw['died']}, rounds {nw['rounds']}, "
          f"log {_nw_failed}, guard {nw['guard']!r}")

# The monitors come from the same host list, built as the loop starts.
# That list throwing once must not end the thread either, and they come up
# in a later round, once it answers.
fl = run_loop("0 18 * * *", flaky_hosts=True)
checks["a host list that throws as the loop starts does not end the thread"] = (
    not fl["died"] and fl["rounds"] == 4 and not fl["alive_after"])
checks["…the monitors are built once it answers, and then run"] = (
    fl["monitor"] >= 1)
checks["…and the log says the monitors are not started yet"] = (
    "Monitors not started yet: host list gone" in fl["log"])
thr_mon = run_loop("0 18 * * *", throwing_checkers=True)
checks["a host list that never answers still leaves the loop running"] = (
    not thr_mon["died"] and thr_mon["rounds"] == 4 and thr_mon["monitor"] == 0)

# ── B11: a value outside its field's range is no schedule ──────────────
OUT_OF_RANGE = ("61 * * * *", "0 25 * * *", "0 0 0 * *", "0 0 32 * *",
                "0 0 * 0 *", "0 0 * 13 *", "0 0 * * 8", "60 * * * *",
                "0 24 * * *", "1,2,60 * * * *", "0-60 * * * *",
                "0 9-25 * * *", "5-1 * * * *", "1-70/2 * * * *",
                "10-5/2 * * * *")
for expr in OUT_OF_RANGE:
    ok, why = scheduler.validate_cron(expr)
    checks[f"validate_cron turns away {expr!r}"] = (
        ok is False and isinstance(why, str) and bool(why))
for expr in ("59 23 31 12 *", "0 0 1 1 0", "0 0 * * 7", "0 0 * * 1-7",
             "0,30 8-18 * * 1-5", "*/15 * * * *", "0 0 1,15 * *",
             "0-59/5 0-23 1-31 1-12 0-7"):
    checks[f"…and takes {expr!r}, the edges of every field"] = (
        scheduler.validate_cron(expr) == (True, None))
r_dir = _data_dir()
rc = _boot(r_dir, password="pw")
r_st, r_hd, _t = _post(rc, "/settings", [("cron_schedule", "61 * * * *")],
                       _basic("", "pw"))
checks["Settings refuses minute 61 with its error and keeps the schedule"] = (
    r_st in (302, 303) and "/settings?error=" in r_hd.get("location", "")
    and rc.cron_schedule == "0 18 * * *")
n_dir = _data_dir()
with open(os.path.join(n_dir, "settings.json"), "w", encoding="utf-8") as f:
    json.dump({"cron_schedule": "0 25 * * *"}, f)
n_log = []
nc = _boot(n_dir, log=n_log)
checks["hour 25 in settings.json is not applied at the start, the start "
       "log says so"] = (
    nc.cron_schedule == "0 18 * * *" and "cron_schedule" in n_log[0]
    and "0 25 * * *" in n_log[0])

# ── A21: the wizard checks the schedule like Settings ─────────────────
CRON_BAD = EN.get("web_setup_cron_invalid", "\0missing")
for bad in ("0 9 * * MON", "*/0 18 * * *", "@daily", "0 9 * *"):
    w_dir = _data_dir()
    wc = _boot(w_dir)
    before = _files(w_dir)
    w_st, w_hd, _t = _wizard(wc, bad, pw="s3cret")
    loc = w_hd.get("location", "")
    checks[f"the wizard turns away {bad!r}: back to the wizard, "
           f"not saved"] = (w_st == 303 and loc == "/setup?cron=1")
    checks[f"…and applies nothing of the form ({bad!r})"] = (
        wc.cron_schedule == "0 18 * * *" and not wc.web_setup_done
        and not (wc.web_password or "") and _files(w_dir) == before)
    if w_st != 303 or loc != "/setup?cron=1":
        print(f"      → {bad!r}: {w_st} {loc!r}, cron now "
              f"{wc.cron_schedule!r}")
    if bad == "0 9 * * MON":
        p_st, _h, page = _request(wc, "GET", "/setup?cron=1",
                                  {"Accept": "text/html"})
        checks["…the wizard page then says why, in a sentence of ours"] = (
            p_st == 200 and CRON_BAD in html.unescape(page))
        _p0 = _request(wc, "GET", "/setup", {"Accept": "text/html"})[2]
        checks["…and says nothing of it without the bounce"] = (
            CRON_BAD not in html.unescape(_p0))
v_dir = _data_dir()
vc = _boot(v_dir)
v_st, v_hd, _t = _wizard(vc, "0 9 * * 1", pw="s3cret")
checks["a schedule Settings takes, the wizard takes too, and saves"] = (
    v_st == 303 and v_hd.get("location") == "/?saved=1"
    and vc.cron_schedule == "0 9 * * 1"
    and _boot(v_dir).cron_schedule == "0 9 * * 1")
e_dir = _data_dir()
ec = _boot(e_dir)
e_st, e_hd, _t = _wizard(ec, "", pw="s3cret")
checks["an empty schedule field still keeps the one in force"] = (
    e_hd.get("location") == "/?saved=1" and ec.cron_schedule == "0 18 * * *")
checks["the wizard's cron sentence is there in every language"] = all(
    bool(_lang(c).get("web_setup_cron_invalid")) for c in LANGS)
# The schedule help on the wizard and Settings shows its example as
# written: `0 18 * * *` came out as `0 18   *` (the Telegram bold markers
# were stripped from the stars).
for code in LANGS:
    _wt = web_ui._web_translator(code)
    _ok = all(
        "0 18 * * *" in _wt(k)
        for k in ("web_setup_cron_help", "web_cron_help")
        if "0 18 * * *" in (_lang(code).get(k) or ""))
    _ok = _ok and "0 9 * * 1" in _wt("web_setup_cron_invalid")
    checks[f"the schedule examples keep their stars on the page ({code})"] = (
        _ok)
checks["…while a bold word still loses its markers"] = (
    web_ui._strip_md("the first container is the *head*")
    == "the first container is the head")
# History details carry raw container logs. A run of stars is not a
# pair around text: before F3 `***` and `********` came through as they
# were, and they still must (the first star fix took a star as the
# text and turned `***` into `*`).
_runs = {"***": "***", "********": "********",
         "=== *** WARNING *** ===": "=== *** WARNING *** ===",
         "a *b* and **": "a b and **"}
_runs_got = {s: web_ui._strip_md(s) for s in _runs}
checks["…and a run of stars in a log stays as it is"] = _runs_got == _runs
if _runs_got != _runs:
    print(f"      → star runs: {_runs_got!r}")


# ── A08/A09: what a normal export can do on a new machine ─────────────
def _source(password_env=None, password_saved=None, extra=None):
    """An instance with a pin, exported the normal way and the way with
    passwords and tokens."""
    src = _data_dir()
    s = dict({"web_setup_done": True}, **(extra or {}))
    if password_saved:
        s["web_password"] = webauth.hash_password(password_saved)
    with open(os.path.join(src, "settings.json"), "w", encoding="utf-8") as f:
        json.dump(s, f)
    c = _boot(src, password=password_env)
    st = container_store.ContainerStore(c)
    with contextlib.redirect_stdout(io.StringIO()):
        st.save_pinned(["nginx"])
        return (backup.build(c, st, "3.0.0"),
                backup.build(c, st, "3.0.0", secrets=True))


plain, full_env = _source(password_env="envpw")
checks["a password from WEB_PASSWORD is in no export, not even the one "
       "with passwords and tokens (what the sentences say)"] = (
    not (plain.get("settings") or {}).get("web_password")
    and not (full_env.get("settings") or {}).get("web_password"))
NEEDS = EN.get("web_backup_import_needs_password", "\0missing")
for label, bundle in (("a normal export", plain),
                      ("an export with secrets of a WEB_PASSWORD instance",
                       full_env)):
    f_dir = _data_dir()
    fc = _boot(f_dir)
    f_st, f_ans = _import(fc, bundle)
    checks[f"a first run turns away {label} with the sentence"] = (
        f_st == 409 and f_ans.get("error") == NEEDS)
# The sentence sends nobody to an export they may not be able to make.
checks["the refusal doesn't send you to an export with passwords and "
       "tokens"] = "export with passwords" not in NEEDS
checks["…it names WEB_PASSWORD as in no export, in every language"] = all(
    "WEB_PASSWORD" in (_lang(c).get("web_backup_import_needs_password")
                       or "") for c in LANGS)
INTRO = EN.get("web_setup_restore_intro", "")
checks["the wizard's restore button no longer promises the normal backup "
       "a skip"] = ("skip the rest" not in INTRO
                    or "normal backup" in INTRO)
checks["…the intro says what a normal backup needs, in every language"] = (
    all("WEB_PASSWORD" in (_lang(c).get("web_setup_restore_intro") or "")
        for c in LANGS))
# What both sentences advise has to work: finish the wizard (a password
# or the "no password" tick), then restore the same normal export under
# Settings. Everything in it comes back, the password set here holds.
a_dir = _data_dir()
ac = _boot(a_dir)
_wizard(ac, "0 18 * * *", pw="newpw")
a_st, a_ans = _import(ac, plain, _basic("", "newpw"))
checks["after the wizard with a password, the normal export restores "
       "under Settings"] = (
    a_st == 200 and a_ans.get("ok") is True
    and container_store.ContainerStore(ac).get_pinned() == ["nginx"])
checks["…and the password set in the wizard still holds"] = (
    webauth.verify("newpw", ac.web_password)
    and webauth.verify("newpw", _boot(a_dir).web_password))
n_dir = _data_dir()
nc = _boot(n_dir)
_wizard(nc, "0 18 * * *")
n_st, n_ans = _import(nc, plain)
checks["after the wizard with the tick, the same export restores and the "
       "instance stays open"] = (
    n_st == 200 and n_ans.get("ok") is True
    and n_ans.get("locked") is False
    and container_store.ContainerStore(nc).get_pinned() == ["nginx"]
    and web_ui.open_by_choice(_boot(n_dir)))
# docs/web-ui.md: the same WEB_PASSWORD on the new machine and the
# wizard's restore takes the normal export as it is.
g_dir = _data_dir()
gc = _boot(g_dir, password="envpw")
g_st, g_ans = _import(gc, plain, _basic("", "envpw"))
checks["with WEB_PASSWORD set on the new machine, the wizard's restore "
       "takes the normal export and finishes the setup"] = (
    g_st == 200 and g_ans.get("ok") is True and gc.web_setup_done is True
    and container_store.ContainerStore(gc).get_pinned() == ["nginx"])
# The one file that does skip the rest: an export with passwords and
# tokens of an instance that kept its password in its settings.
_p, full_saved = _source(password_saved="oldpw")
k_dir = _data_dir()
kc = _boot(k_dir)
k_st, k_ans = _import(kc, full_saved)
checks["an export with passwords and tokens (password set in the UI) "
       "restores in the wizard and finishes it"] = (
    k_st == 200 and kc.web_setup_done is True
    and webauth.verify("oldpw", kc.web_password))
# A normal export does skip the rest when the old instance ran with the
# "no password" tick: the tick travels in it (web_auth_disabled), and
# the first-run gate lets it through. Measured on acf12ac: 200, open,
# setup done. The sentences have to say so, not "finish the setup first".
o_src = _data_dir()
oc = _boot(o_src)
_wizard(oc, "0 18 * * *")
o_st_src = container_store.ContainerStore(oc)
with contextlib.redirect_stdout(io.StringIO()):
    o_st_src.save_pinned(["nginx"])
    open_plain = backup.build(oc, o_st_src, "3.0.0")
checks["a normal export of an instance with the tick carries the tick "
       "and no password"] = (
    (open_plain.get("settings") or {}).get("web_auth_disabled") is True
    and not (open_plain.get("settings") or {}).get("web_password"))
p_dir = _data_dir()
pc = _boot(p_dir)
p_st, p_ans = _import(pc, open_plain)
checks["…it restores in the wizard, finishes the setup and stays open"] = (
    p_st == 200 and p_ans.get("ok") is True
    and p_ans.get("locked") is False and pc.web_setup_done is True
    and container_store.ContainerStore(pc).get_pinned() == ["nginx"]
    and web_ui.open_by_choice(_boot(p_dir)))
# The name of the tick as the refusal already quotes it (pt quotes the
# label's own word, "palavra-passe").
TICK = {"ar": "«دون كلمة مرور»", "de": "„ohne Passwort“",
        "en": "“no password”", "es": "«sin contraseña»",
        "fr": "« sans mot de passe »", "hi": "“बिना पासवर्ड”",
        "it": "«senza password»", "ja": "「パスワードなし」",
        "ko": "'비밀번호 없이'", "nl": "„zonder wachtwoord”",
        "pl": "„bez hasła”", "pt": "«sem palavra-passe»",
        "ru": "«без пароля»", "tr": "“parolasız”", "uk": "«без пароля»",
        "zh": "“无密码”"}
checks["the wizard's restore intro says a normal backup of an instance "
       "with the tick skips the rest too"] = (
    "only if the old install ran with the “no password” tick" in INTRO)
checks["…naming the tick, in every language"] = (
    sorted(TICK) == LANGS
    and all(TICK[c] in (_lang(c).get("web_setup_restore_intro") or "")
            for c in LANGS))
with open(os.path.join(os.path.dirname(__file__), "..", "docs", "web-ui.md"),
          encoding="utf-8") as f:
    WEB_UI_MD = " ".join(f.read().split())
checks["docs/web-ui.md says the same about the normal backup and the tick"] = (
    "only does if the old instance ran with the tick" in WEB_UI_MD)


# ── A01: the rollback puts back what was written, and only that ───────
@contextlib.contextmanager
def _read_only(directory):
    """Nothing new can be made in `directory`, the way a ro volume (or a
    chmod 0500 directory) refuses it: atomic writes fail at `mkstemp`,
    a plain `open(…, "w")` of a new file fails too."""
    real_mkstemp = tempfile.mkstemp
    real_open = open
    d = os.path.realpath(directory)

    def _mk(*a, **k):
        where = os.path.realpath(k.get("dir") or (a[2] if len(a) > 2
                                                   else "") or ".")
        if where == d:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_mkstemp(*a, **k)

    def _op(file, mode="r", *a, **k):
        if (isinstance(file, str) and any(m in mode for m in "wax+")
                and os.path.realpath(os.path.dirname(file) or ".") == d):
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_open(file, mode, *a, **k)

    tempfile.mkstemp = _mk
    import builtins
    builtins.open = _op
    try:
        yield
    finally:
        tempfile.mkstemp = real_mkstemp
        builtins.open = real_open


WRITE_FAILED = EN.get("restore_write_failed", "\0missing {file}")
ROLLBACK_FAILED = EN.get("restore_rollback_failed",
                         "\0missing {file} {files}")


def _restore(cfg, bundle):
    raised = None
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            backup.restore(bundle, cfg, container_store.ContainerStore(cfg),
                           _config_mod.PERSISTENT_KEYS)
        except backup.RestoreFailed as e:
            raised = str(e)
        except Exception as e:                              # noqa: BLE001
            raised = f"{type(e).__name__}: {e}"
    return raised


# A label that differs from the instance's, so settings.json changes
# when it is written.
_p, rbundle = _source(password_saved="bundlepw",
                      extra={"bot_label": "from-backup"})
r_dir = _data_dir()
rc = _boot(r_dir)
_wizard(rc, "0 18 * * *", pw="here")
r_before = _files(r_dir)
checks["the read-only case starts with settings.json and .settings_seen "
       "on disk"] = {"settings.json", ".settings_seen"} <= set(r_before)
with _read_only(r_dir):
    r_raised = _restore(rc, rbundle)
checks["a restore on a read-only data directory says nothing was "
       "restored, naming settings.json"] = (
    r_raised == WRITE_FAILED.format(file="settings.json"))
checks["…not 'only partly undone': nothing was written to undo"] = (
    r_raised is not None and "partly" not in r_raised)
checks["…and every file is as it was"] = _files(r_dir) == r_before
if r_raised != WRITE_FAILED.format(file="settings.json"):
    print(f"      → read-only: {r_raised!r}")

# A real chmod 0500 too, where the user is not root (root writes anyway).
if hasattr(os, "geteuid") and os.geteuid() != 0:
    m_dir = _data_dir()
    mc = _boot(m_dir)
    _wizard(mc, "0 18 * * *", pw="here")
    m_before = _files(m_dir)
    os.chmod(m_dir, 0o500)
    try:
        m_raised = _restore(mc, rbundle)
    finally:
        os.chmod(m_dir, 0o700)
    m_ok = (m_raised == WRITE_FAILED.format(file="settings.json")
            and _files(m_dir) == m_before)
else:
    m_ok, m_raised = True, "(root: the stand-in above carries it)"
checks["…the same on a directory set to 0500 for real"] = m_ok
if not m_ok:
    print(f"      → chmod 0500: {m_raised!r}")

# settings.json written, the pinned list fails, putting settings.json back
# fails: "partly", naming settings.json only — .settings_seen was never
# touched and is not news.
p_dir = _data_dir()
pc = _boot(p_dir)
_wizard(pc, "0 18 * * *", pw="here")
PINNED = os.path.basename(container_store.ContainerStore(pc).pinned_file)
real_save_pinned = container_store.ContainerStore.save_pinned
real_put_back = backup._put_back


def _fail_pinned(self, *a, **k):
    print(f"Failed to save {PINNED}: [Errno 28] No space left on device")
    return False


def _no_put_back(path, data):
    raise OSError(errno.EIO, "Input/output error")


container_store.ContainerStore.save_pinned = _fail_pinned
backup._put_back = _no_put_back
try:
    p_raised = _restore(pc, rbundle)
finally:
    container_store.ContainerStore.save_pinned = real_save_pinned
    backup._put_back = real_put_back
checks["a file written and not put back is said as 'partly', naming only "
       "that file"] = (
    p_raised == ROLLBACK_FAILED.format(file=PINNED, files="settings.json"))
if p_raised != ROLLBACK_FAILED.format(file=PINNED, files="settings.json"):
    print(f"      → partly: {p_raised!r}")

# The same with the put-back working: settings.json is back, byte for
# byte, and the answer is "nothing restored".
q_dir = _data_dir()
qc = _boot(q_dir)
_wizard(qc, "0 18 * * *", pw="here")
q_before = _files(q_dir)
container_store.ContainerStore.save_pinned = _fail_pinned
try:
    q_raised = _restore(qc, rbundle)
finally:
    container_store.ContainerStore.save_pinned = real_save_pinned
checks["a file written before a failed one goes back, and the answer is "
       "'nothing restored'"] = (
    q_raised == WRITE_FAILED.format(file=PINNED)
    and _files(q_dir) == q_before
    and webauth.verify("here", qc.web_password))

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
