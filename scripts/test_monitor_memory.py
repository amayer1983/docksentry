#!/usr/bin/env python3
"""The monitor's alert history does not grow for the life of the process.

`_last_sent` and `_alert_streak` keep one entry per container name and
event kind that ever alerted. Nothing removed one, so renamed and
removed containers — a job started with a new name each night — stayed
for as long as the process ran. An entry quiet for longer than the
longest wait (`MAX_COOLDOWN_SECONDS`, six hours) decides nothing any
more: its cooldown is over, and the next alert starts a new incident at
one either way. Those are the ones that go.

Driven with the real `ContainerMonitor` and its `tick`, a backend whose
`docker ps`/`inspect` answers come from a dict, and the monitor's clock
(`monitor.time`) moved by hand. Both halves: what is quiet goes, and
the alert sequence for a container that keeps dying is the one the
cooldown rules give — 30 minutes, doubling, a fresh start after six
quiet hours — with the history being cleaned under it.

Exits non-zero on any failure.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import i18n                                                  # noqa: E402
import monitor                                               # noqa: E402

checks = {}
T = i18n.get_translator("en")


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


class Clock:
    t = 100000.0

    @classmethod
    def monotonic(cls):
        return cls.t


monitor.time = types.SimpleNamespace(monotonic=Clock.monotonic,
                                     time=lambda: Clock.t,
                                     sleep=lambda s: None)

STATE = {}


class Backend:
    def ps(self, all=True, fmt="", timeout=None):
        return types.SimpleNamespace(returncode=0, stderr="",
                                     stdout="".join(f"{n}\n" for n in STATE))

    def inspect(self, names, timeout=None):
        return types.SimpleNamespace(returncode=0, stderr="", stdout=json.dumps([
            {"Name": "/" + n, "RestartCount": 0, "Config": {"Labels": {}},
             "State": {"Status": STATE[n], "ExitCode": 0 if STATE[n] ==
                       "running" else 1, "OOMKilled": False,
                       "StartedAt": ""}} for n in names if n in STATE]))


class Checker:
    def _own_container_name(self):
        return "docksentry"

    def _tail_logs(self, name, lines=10, none_on_error=False):
        return ""

    @staticmethod
    def label_bool(labels, key):
        return None


class QuietMonitor(monitor.ContainerMonitor):
    def _resources_for(self, kind, name):
        return {}


sent = []
bot = types.SimpleNamespace(t=T, update_running=False, notifier=None,
                            send_message=lambda m, **k: sent.append(m) or True)
tmp = tempfile.mkdtemp()
cfg = types.SimpleNamespace(
    monitor_enabled=True, monitor_events_enabled=False,
    monitor_mass_stop_enabled=True, exclude_containers=[],
    monitor_events_file=os.path.join(tmp, "events.json"))
m = QuietMonitor(cfg, Checker(), bot, backend=Backend())


def at(minutes):
    """One tick at `minutes` after the start."""
    Clock.t = 100000.0 + minutes * 60
    with contextlib.redirect_stdout(io.StringIO()):
        return m.tick()


def dies(name, minutes):
    """`name` exits, is seen, comes back, is seen: True when it alerted."""
    STATE[name] = "exited"
    before = len(sent)
    at(minutes)
    STATE[name] = "running"
    at(minutes + 0.5)
    return len(sent) > before


# A nightly job under a new name each time: one alert each, then gone.
STATE.update({"web": "running", "job-1": "running"})
at(0)
dies("job-1", 1)
STATE.pop("job-1")
at(2)
check("the history holds the alert while it can still matter",
      ("job-1", "exited") in m._last_sent, f"{sorted(m._last_sent)!r}")
at(6 * 60 + 2)
check("…and it is gone once it has been quiet for longer than the "
      "longest wait", ("job-1", "exited") not in m._last_sent
      and ("job-1", "exited") not in m._alert_streak,
      f"_last_sent {sorted(m._last_sent)!r}, "
      f"_alert_streak {sorted(m._alert_streak)!r}")

for night in range(2, 12):
    name = f"job-{night}"
    STATE[name] = "running"
    at(night * 24 * 60)
    dies(name, night * 24 * 60 + 1)
    STATE.pop(name)
    at(night * 24 * 60 + 2)
kept = sorted(k for k in m._last_sent if k[0].startswith("job-"))
check("ten nights of jobs with new names leave the last one, not ten",
      kept == [("job-11", "exited")], f"kept {kept!r}")

# A container that keeps dying: the cooldown rules, with cleaning on.
sent.clear()
base = 20 * 24 * 60
got = []
for minute in (0, 10, 31, 60, 92, 150, 152, 152 + 6 * 60 + 1,
               152 + 6 * 60 + 20, 152 + 6 * 60 + 32):
    got.append(dies("web", base + minute))
want = [True,          # first
        False,         # 10 min: inside 30
        True,          # 31 min: second, next wait 60
        False,         # 60: 29 min after the second
        True,          # 92: third, next wait 120
        False,         # 150
        False,         # 152
        True,          # six quiet hours later: a new incident
        False,         # 19 min later: back to a 30 min wait
        True]          # 31 min later
check("a container that keeps dying alerts on the cooldown's schedule, "
      "fresh start after six quiet hours included",
      got == want, f"got {got!r}, want {want!r}")
check("…and its own history is kept while it matters",
      ("web", "exited") in m._last_sent, f"{sorted(m._last_sent)!r}")

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
