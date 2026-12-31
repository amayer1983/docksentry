#!/usr/bin/env python3
"""HEARTBEAT_URL: a ping to an outside monitor while the loop runs.

Nothing told anybody when Docksentry itself stopped: the alerts stop
with it, and silence reads as "all is well". The option is a GET to an
uptime monitor's push URL from the scheduler's loop, every
HEARTBEAT_INTERVAL seconds — off unless the URL is set.

Driven end to end: the real `Config.from_env`, the real loop
(`Scheduler._run`), the real `Heartbeat`, and a real HTTP server on
127.0.0.1 that counts what reaches it. Stood in: the loop's clock and
sleep (one fake clock, handed to both the loop and `heartbeat.time`),
and for the log wording a URL opener that fails on purpose.

What it holds: nothing is sent while the URL is unset; with it, a ping
on the first round and then one per interval, never faster; a monitor
that hangs does not hold the loop, and the next ping waits for the
stuck one instead of stacking; maintenance mode still pings (Docksentry
is alive, it is only not updating); a scheduled pass that takes long
does not stop the pings; a failing monitor is one log line
and its recovery another; the secret in the URL never reaches the log.

Exits non-zero on any failure.
"""
import contextlib
import http.server
import io
import os
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.parse
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import config as config_mod                                  # noqa: E402
import maintenance                                           # noqa: E402
import notify_retry                                          # noqa: E402
import scheduler                                             # noqa: E402
import weekly_report                                         # noqa: E402

try:
    import heartbeat                                         # noqa: E402
except ImportError:                                          # old tree
    heartbeat = None

checks = {}
SECRET = "s3cr3t-check-uuid"


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


# ── the server ───────────────────────────────────────────────────────
class Server:
    def __init__(self):
        self.hits = []
        self.hold = threading.Event()
        self.hold.set()
        srv = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                srv.hold.wait(15)
                srv.hits.append((self.command, self.path))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"OK")

            def log_message(self, *a):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = (f"http://127.0.0.1:{self.httpd.server_address[1]}"
                    f"/ping/{SECRET}")

    def wait_for(self, n, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end and len(self.hits) < n:
            time.sleep(0.02)
        return len(self.hits)

    def close(self):
        self.hold.set()
        self.httpd.shutdown()


# ── the environment ──────────────────────────────────────────────────
def from_env(**env):
    keep = {k: os.environ.get(k) for k in env}
    os.environ.update({k: v for k, v in env.items() if v is not None})
    for k, v in env.items():
        if v is None:
            os.environ.pop(k, None)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return config_mod.Config.from_env()
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


tmp = tempfile.mkdtemp()


def _config(url="", interval=60, **kw):
    base = dict(
        cron_schedule="0 0 31 2 *", auto_selfupdate=False, auto_cleanup=False,
        monitor_enabled=False, disk_check_interval_seconds=300,
        language="en", heartbeat_url=url, heartbeat_interval=interval,
        maintenance_file=os.path.join(tmp, "maintenance.json"),
        deferred_check_file=os.path.join(tmp, "deferred.json"))
    base.update(kw)
    return types.SimpleNamespace(**base)


class Clock(datetime):
    base = datetime(2026, 11, 29, 3, 0, 0)
    offset = 0.0

    @classmethod
    def now(cls, tz=None):
        return cls.base + timedelta(seconds=cls.offset)


def drive(cfg, passes, patience=3.0, pace=True, checker=None, at=None,
          hits=None, disk=None):
    """The real loop for `passes` rounds of 30 s on one fake clock.
    Returns whether it got through them within `patience` real seconds.

    `pace`: each sleep lets a ping that is out finish first, as the 30 s
    of a real sleep would; without it the rounds follow each other in
    microseconds. `checker` is the local host's, for a row whose cron
    minute runs a pass; `drive.s` is the scheduler of the last drive.

    `at[n]` runs at the end of round n (the first is 1); `hits` is a
    server's list, and `drive.seen[n]` how long it was at the end of
    round n. `disk` stands in for the round's disk check. `drive.out`
    is what the loop printed. The pass guard reads the same clock."""
    clk = {"t": 1000.0, "n": 0}
    Clock.offset = 0.0
    done = threading.Event()
    fake = types.SimpleNamespace(monotonic=lambda: clk["t"],
                                 time=lambda: clk["t"])

    def fake_sleep(sec):
        out = getattr(getattr(s, "_heartbeat", None), "_running", None)
        if pace and out is not None:
            out.join(5)
        clk["n"] += 1
        if hits is not None:
            drive.seen[clk["n"]] = len(hits)
        if at and clk["n"] in at:
            at[clk["n"]]()
        clk["t"] += sec
        Clock.offset += sec
        if clk["n"] >= passes:
            s.running = False
            done.set()

    fake.sleep = fake_sleep
    s = scheduler.Scheduler(
        cfg, object() if checker is None else checker,
        types.SimpleNamespace(
            enabled=False, t=lambda k, **kw: k, broadcast=None,
            notifier=None))
    s._check_disk_space = disk or (lambda: None)
    s._clock = lambda: clk["t"]
    drive.s = s
    drive.seen, drive.clk = {}, clk
    drive.out = io.StringIO()

    def run():
        saved = (scheduler.time, scheduler.datetime, notify_retry.flush,
                 weekly_report.maybe_send_weekly_report,
                 getattr(heartbeat, "time", None))
        scheduler.time, scheduler.datetime = fake, Clock
        notify_retry.flush = lambda: (0, 0)
        weekly_report.maybe_send_weekly_report = lambda *a, **k: False
        if heartbeat is not None:
            heartbeat.time = fake
        try:
            with contextlib.redirect_stdout(drive.out):
                s.running = True
                s._run()
        except Exception as e:                              # noqa: BLE001
            print(f"      → the loop raised: {type(e).__name__}: {e}")
            done.set()
        finally:
            (scheduler.time, scheduler.datetime, notify_retry.flush,
             weekly_report.maybe_send_weekly_report, _ht) = saved
            if heartbeat is not None:
                heartbeat.time = _ht

    th = threading.Thread(target=run, daemon=True)
    th.start()
    ok = done.wait(patience)
    return ok, th


# ── 1. the setting ───────────────────────────────────────────────────
cfg = from_env(HEARTBEAT_URL=None, HEARTBEAT_INTERVAL=None)
check("unset, there is no heartbeat",
      getattr(cfg, "heartbeat_url", None) == ""
      and heartbeat is not None and heartbeat.from_config(cfg) is None
      and heartbeat.startup_line(cfg) == "",
      f"url {getattr(cfg, 'heartbeat_url', None)!r}")
cfg = from_env(HEARTBEAT_URL=f"https://hc.example/ping/{SECRET}",
               HEARTBEAT_INTERVAL=None)
beat = heartbeat.from_config(cfg) if heartbeat else None
check("HEARTBEAT_URL alone pings every 60 s",
      beat is not None and beat.interval == 60,
      f"beat {beat!r}")
line = heartbeat.startup_line(cfg) if heartbeat else ""
check("…and the start-up line names the host, not the secret",
      "hc.example" in line and SECRET not in line and "60 s" in line,
      f"line {line!r}")
for raw, want in (("5", 30), ("90", 90), ("abc", 60), ("999999", 86400)):
    cfg = from_env(HEARTBEAT_URL="https://hc.example/x",
                   HEARTBEAT_INTERVAL=raw)
    beat = heartbeat.from_config(cfg) if heartbeat else None
    check(f"HEARTBEAT_INTERVAL={raw} becomes {want}",
          getattr(cfg, "heartbeat_interval", None) == want
          and beat is not None and beat.interval == want,
          f"config {getattr(cfg, 'heartbeat_interval', None)!r}, "
          f"heartbeat {getattr(beat, 'interval', None)!r}")
# A config that did not come through the environment's bounds (a
# stand-in, a later settings door) is held to the same ones.
for raw, want in ((5, 30), ("x", 60), (10 ** 9, 86400)):
    beat = heartbeat.from_config(types.SimpleNamespace(
        heartbeat_url="https://hc.example/x",
        heartbeat_interval=raw)) if heartbeat else None
    check(f"a heartbeat_interval of {raw!r} from anywhere else becomes {want}",
          beat is not None and beat.interval == want,
          f"got {getattr(beat, 'interval', None)!r}")
cfg = from_env(HEARTBEAT_URL=f"ftp://hc.example/{SECRET}",
               HEARTBEAT_INTERVAL=None)
line = heartbeat.startup_line(cfg) if heartbeat else ""
check("a URL that is not http(s) is not used, and the start-up line says so",
      heartbeat is not None and heartbeat.from_config(cfg) is None
      and "not an http" in line and SECRET not in line, f"line {line!r}")

# The start reads it out.
try:
    import main as main_mod                                  # noqa: E402
except Exception as e:                                       # noqa: BLE001
    print(f"      → import main: {e}")
    main_mod = None
announce = getattr(main_mod, "_announce_heartbeat", None)


def said_at_start(cfg):
    if announce is None:
        return None
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        announce(cfg)
    return buf.getvalue()


out = said_at_start(from_env(HEARTBEAT_URL=f"https://hc.example/ping/{SECRET}",
                             HEARTBEAT_INTERVAL="120"))
check("the start says where the heartbeat goes and how often",
      out is not None and "Heartbeat: pinging https://hc.example/" in out
      and "every 120 s" in out and SECRET not in out, f"said {out!r}")
out = said_at_start(from_env(HEARTBEAT_URL=None, HEARTBEAT_INTERVAL=None))
check("…and nothing while it is unset", out == "", f"said {out!r}")

# ── 2. through the loop ──────────────────────────────────────────────
srv = Server()
ok, th = drive(_config(), 4)
th.join(5)
time.sleep(0.3)
check("without HEARTBEAT_URL the loop sends nothing", ok and not srv.hits,
      f"hits {srv.hits!r}")

ok, th = drive(_config(srv.url, 60), 5)
th.join(5)
n = srv.wait_for(3)
time.sleep(0.3)
check("with it, a ping on the first round and one per interval: three in "
      "five rounds of 30 s at 60 s", ok and len(srv.hits) == 3,
      f"hits {srv.hits!r}")
check("…each a GET to the URL as given",
      srv.hits and all(h == ("GET", f"/ping/{SECRET}") for h in srv.hits),
      f"hits {srv.hits!r}")

srv.hits.clear()
srv.hold.clear()                       # the monitor stops answering
ok, th = drive(_config(srv.url, 30), 4, patience=2.0, pace=False)
check("a monitor that hangs does not hold the loop", ok,
      "the loop waited for the ping")
srv.hold.set()
th.join(5)
srv.wait_for(1)
time.sleep(0.3)
check("…and the pings due meanwhile wait for the stuck one, not stack: one",
      len(srv.hits) == 1, f"hits {srv.hits!r}")

srv.hits.clear()
mcfg = _config(srv.url, 30, cron_schedule="* * * * *")
maintenance.enable(mcfg)
try:
    ok, th = drive(mcfg, 2)
    th.join(5)
    srv.wait_for(2)
    time.sleep(0.3)
finally:
    maintenance.disable(mcfg)
check("maintenance mode still pings: Docksentry is alive, only not updating",
      ok and len(srv.hits) == 2, f"hits {srv.hits!r}")

# ── 2b. beside a scheduled pass ──────────────────────────────────────
# Until beta.4 the loop ran the scheduled pass itself, and a pass that
# took long (a host that answers slowly, an update that is held, a
# channel that hangs) stopped the pings for as long: the outside monitor
# read a long night of updates as a dead Docksentry. The pass runs on a
# worker thread now and the loop goes on. Here the pass stands in its
# host's check for all five rounds; the gate is opened afterwards.
srv.hits.clear()
in_check, let_go = threading.Event(), threading.Event()


class SlowHost:
    def check_all(self, **kw):
        in_check.set()
        let_go.wait(10)
        return []


ok, th = drive(_config(srv.url, 60, cron_schedule="* * * * *"), 5,
               checker=SlowHost())
srv.wait_for(3)
time.sleep(0.3)
during = (in_check.is_set(), not let_go.is_set(), len(srv.hits))
let_go.set()
th.join(15)
worker = getattr(drive.s, "_worker", None)
if worker is not None and worker.ident is not None:
    worker.join(5)
check("a scheduled pass that stands in a host's check does not hold the "
      "loop", ok and during[:2] == (True, True),
      f"the loop got through its rounds: {ok}, the pass was in its "
      f"check: {during[0]}")
check("…and the pings go on beside it: three in five rounds of 30 s at "
      "60 s", during == (True, True, 3), f"hits while it stood {during[2]}")

# ── 2c. set in the Web UI ────────────────────────────────────────────
# The URL and the interval are settings of the Web UI since beta.4, and
# the loop follows them at its next round. The real save handler on a
# real Config, posted between two rounds of the real loop.
import test_settings_post as post_mod                        # noqa: E402


def live_config(**env):
    data = tempfile.mkdtemp()
    cfg = from_env(DATA_DIR=data, MONITOR="false",
                   CRON_SCHEDULE="0 0 31 2 *",
                   HEARTBEAT_URL=env.get("HEARTBEAT_URL"),
                   HEARTBEAT_INTERVAL=None)
    # Set up without a password: a first run asks every change for the
    # setup code (test_setup_code_gate).
    cfg.web_auth_disabled = True
    return cfg


def save(cfg, **fields):
    body = urllib.parse.urlencode(fields)
    post_mod.post(cfg, body, path="/settings")


srv.hits.clear()
wcfg = live_config()
second = srv.url.replace("/ping/", "/second/")
ok, th = drive(wcfg, 12, patience=15, hits=srv.hits, at={
    2: lambda: save(wcfg, heartbeat_url=srv.url, heartbeat_interval="60"),
    5: lambda: save(wcfg, heartbeat_url=second),
    7: lambda: save(wcfg, heartbeat_url="", heartbeat_interval="30"),
    9: lambda: save(wcfg, heartbeat_url_clear="on"),
})
th.join(15)
time.sleep(0.3)
seen = drive.seen
check("a URL saved in the Web UI is pinged at the next round, no restart",
      ok and seen.get(2) == 0 and seen.get(3) == 1,
      f"hits after each round {seen!r}")
check("…a changed URL at the next round, not after the old interval",
      seen.get(5) == 2 and seen.get(6) == 3
      and srv.hits[2][1].startswith("/second/"),
      f"hits {seen!r} {srv.hits!r}")
check("…a changed interval at the next round, the empty field keeps the "
      "URL: one ping a round at 30 s", seen.get(8) == 4 and seen.get(9) == 5,
      f"hits {seen!r}")
check("…and a cleared URL ends the pings",
      seen.get(9) == 5 and seen.get(12) == 5 and wcfg.heartbeat_url == "",
      f"hits {seen!r}, url {getattr(wcfg, 'heartbeat_url', None)!r}")
said = drive.out.getvalue()
check("…the log says where the ping goes and that it stopped, never the URL",
      said.count("Heartbeat: pinging http://127.0.0.1/") == 3
      and "Heartbeat: off" in said and SECRET not in said,
      f"said {said!r}")

# What is saved is there at the next start.
again = from_env(DATA_DIR=wcfg.data_dir, HEARTBEAT_URL=None,
                 HEARTBEAT_INTERVAL=None)
check("a saved interval is read back at the next start",
      getattr(again, "heartbeat_interval", None) == 30,
      f"{getattr(again, 'heartbeat_interval', None)!r}")
kept = live_config()
save(kept, heartbeat_url=srv.url)
again = from_env(DATA_DIR=kept.data_dir,
                 HEARTBEAT_URL="https://env.example/x",
                 HEARTBEAT_INTERVAL=None)
check("a saved URL outranks HEARTBEAT_URL, as every saved setting does",
      getattr(again, "heartbeat_url", None) == srv.url,
      f"{getattr(again, 'heartbeat_url', None)!r}")

# ── 2d. a pass that runs long, and one that runs too long ────────────


class Held:
    """A host whose check stands until it is let go."""

    def __init__(self):
        self.inside, self.gate = threading.Event(), threading.Event()

    def check_all(self, **kw):
        self.inside.set()
        self.gate.wait(30)
        return []


def end_pass(host):
    host.gate.set()
    worker = getattr(drive.s, "_worker", None)
    if worker is not None and worker.ident is not None:
        worker.join(5)


srv.hits.clear()
host = Held()
# 30 driven minutes in one pass: 60 rounds of 30 s.
ok, th = drive(_config(srv.url, 60, cron_schedule="0 3 * * *"), 60,
               patience=30, checker=host, hits=srv.hits)
th.join(15)
during = (host.inside.is_set(), not host.gate.is_set())
end_pass(host)
check("a pass of 30 driven minutes: a ping every interval all through it",
      ok and during == (True, True)
      and [drive.seen.get(n) for n in (1, 21, 41, 59)] == [1, 11, 21, 30],
      f"in the check {during}, hits {drive.seen!r}")
check("…and no line about a pass that runs too long",
      "no pings" not in drive.out.getvalue(), drive.out.getvalue()[-300:])

# 2 h 1 min and more. The pass is taken in round 1 at 0 s; round n is at
# (n - 1) * 30 s, so round 241 is at 7200 s and round 242 past it.
srv.hits.clear()
host = Held()
ok, th = drive(_config(srv.url, 30, cron_schedule="0 3 * * *"), 300,
               patience=60, checker=host, hits=srv.hits,
               at={280: lambda: end_pass(host)})
th.join(15)
seen = drive.seen
said = drive.out.getvalue()
check("a pass of two hours is pinged through to the bound",
      ok and seen.get(1) == 1 and seen.get(241) == 241,
      f"hits at rounds 1/241: {seen.get(1)}/{seen.get(241)}")
check("…past two hours no ping until it ends",
      seen.get(242) == 241 and seen.get(280) == 241,
      f"hits at rounds 242/280: {seen.get(242)}/{seen.get(280)}")
check("…and the pings come back with the first round after it",
      seen.get(281) == 242 and seen.get(290) == 251,
      f"hits at rounds 281/290: {seen.get(281)}/{seen.get(290)}")
check("…one line when the silence begins, one when it ends",
      said.count("has been running for more than 2 hours") == 1
      and said.count("Heartbeat: that pass is over") == 1
      and said.index("more than 2 hours") < said.index("that pass is over"),
      "\n".join(l for l in said.splitlines() if "Heartbeat" in l))

# The check resumed after a self-update takes the same guard.
srv.hits.clear()
ok, th = drive(_config(srv.url, 30), 250, patience=60, hits=srv.hits,
               at={1: lambda: drive.s._pass.take("the deferred check",
                                                 drive.clk["t"]),
                   245: lambda: drive.s._pass.let_go()})
th.join(15)
check("…the resumed check counts as a pass",
      ok and drive.seen.get(241) == 241 and drive.seen.get(245) == 241
      and drive.seen.get(246) == 242,
      f"hits {[drive.seen.get(n) for n in (241, 245, 246)]}")

# Unset, a pass that runs too long says nothing about the heartbeat.
host = Held()
ok, th = drive(_config("", 30, cron_schedule="0 3 * * *"), 250,
               patience=60, checker=host)
th.join(15)
end_pass(host)
check("without a URL a long pass says nothing about a heartbeat",
      ok and "eartbeat" not in drive.out.getvalue(),
      drive.out.getvalue()[-300:])

# Counter-direction: a loop that really hangs sends nothing.
srv.hits.clear()
stuck, free, rounds = threading.Event(), threading.Event(), {"n": 0}


def disk():
    rounds["n"] += 1
    if rounds["n"] == 2:
        stuck.set()
        free.wait(20)


hcfg = _config(srv.url, 30, disk_check_interval_seconds=30)
ok, th = drive(hcfg, 5, patience=0.1, hits=srv.hits, disk=disk)
stuck.wait(5)
srv.wait_for(2)
drive.clk["t"] += 3600
time.sleep(0.3)
hung = len(srv.hits)
free.set()
th.join(15)
check("a loop that hangs sends nothing, however long it hangs",
      hung == 2, f"hits while it hung {hung}")
srv.close()

# ── 3. the log ───────────────────────────────────────────────────────
if heartbeat is None:
    check("a failing monitor is one log line, its recovery another", False,
          "no heartbeat module")
    check("…and the secret never reaches the log", False,
          "no heartbeat module")
else:
    logged, answers = [], ["down", "down", "up", "up"]
    now = {"t": 0.0}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(req, timeout=None):
        if answers.pop(0) == "down":
            raise urllib.error.URLError("[Errno 111] Connection refused")
        return Resp()

    b = heartbeat.Heartbeat(f"https://hc.example/ping/{SECRET}", 30,
                            clock=lambda: now["t"], open_url=opener,
                            spawn=lambda fn: fn() or types.SimpleNamespace(
                                is_alive=lambda: False),
                            log=logged.append)
    for _ in range(4):
        b.beat()
        now["t"] += 30
    check("a failing monitor is one log line, its recovery another",
          len(logged) == 2 and "failed" in logged[0]
          and "answers again" in logged[1], f"log {logged!r}")
    check("…and the secret never reaches the log",
          logged and all(SECRET not in m for m in logged), f"log {logged!r}")

    def now_ping(url, **kw):
        lines = []
        b = heartbeat.Heartbeat(
            url, 30, clock=lambda: 0.0, log=lines.append,
            spawn=lambda fn: fn() or types.SimpleNamespace(
                is_alive=lambda: False), **kw)
        b.beat()
        return "\n".join(lines)

    # http.client names the whole path in this refusal.
    said = now_ping(f"http://127.0.0.1:9/pi ng/{SECRET}")
    check("…not when the URL itself is what fails",
          "failed" in said and SECRET not in said, f"log {said!r}")
    opened = []

    def seen_opener(req, timeout=None):
        opened.append(req.full_url)
        return Resp()

    said = now_ping("http://169.254.169.254/latest/meta-data/",
                    open_url=seen_opener)
    check("a cloud metadata address is not pinged, wherever it came from",
          not opened and "refused" in said, f"opened {opened!r} {said!r}")
    said = now_ping("http://127.0.0.1:9/ping/x", open_url=seen_opener)
    check("…and a LAN one is", opened == ["http://127.0.0.1:9/ping/x"],
          f"opened {opened!r} {said!r}")

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
