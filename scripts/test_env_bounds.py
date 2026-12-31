#!/usr/bin/env python3
"""A typo in an environment variable must not be able to kill the boot.

`Config.from_env()` read every numeric variable with a bare `int()`.
`main()` calls it on its first line with nothing around it, so
`PULL_TIMEOUT=30m` raised `ValueError` out of the constructor, the
container exited with a traceback, and the restart read the same
variable and did it again. Measured on 07.11.2026 across four of the
eleven; all eleven had the same shape.

The second half is quieter and was the same cause. The Settings form
has always clamped these — `max(50, min(v, 100))` and friends — but the
environment went around the form, so `DISK_WARN_PERCENT=200` was
accepted and the warning could never fire. A bound that only one of two
doors enforces is not a bound.

So: the same range on both doors, and `_clamp_int` instead of `int` on
this one. The table below is the contract, driven through the real
`from_env()` — not read back out of the registry that declares it,
which is what the first version of this check did and why deleting the
line that reads `PULL_TIMEOUT` at all left it green.

Each variable is driven four ways, and the fourth is the one that makes
the other three mean something: a legitimate value has to survive
unchanged. Without it, a `from_env` that ignored the environment and
returned defaults would pass everything above.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import config as config_mod  # noqa: E402

checks = {}

# name, attribute, lo, hi, default, a legitimate in-range value
BOUNDS = [
    ("MONITOR_INTERVAL", "monitor_interval_seconds", 15, 86400, 60, 300),
    ("HEALTH_ALERT_DELAY", "health_alert_delay", 0, 1440, 0, 15),
    ("CLEANUP_GRACE_HOURS", "cleanup_grace_hours", 0, 8760, 24, 48),
    ("CLEANUP_BACKUP_DAYS", "cleanup_backup_days", 1, 365, 7, 30),
    ("DISK_WARN_PERCENT", "disk_warn_percent", 1, 100, 85, 90),
    ("WEEKLY_REPORT_WEEKDAY", "weekly_report_weekday", 0, 6, 0, 3),
    ("WEEKLY_REPORT_HOUR", "weekly_report_hour", 0, 23, 9, 18),
    ("WEB_PORT", "web_port", 1, 65535, 8080, 9000),
    ("HEALTHCHECK_MAX_STARTING", "healthcheck_max_starting", 30, 86400, 600, 900),
    ("DOCKER_STOP_TIMEOUT", "docker_stop_timeout", 1, 86400, 60, 120),
    ("PULL_TIMEOUT", "pull_timeout", 60, 86400, 1800, 7200),
    ("SMTP_PORT", "smtp_port", 1, 65535, 587, 465),
]

# Every name under test is cleared first, so a value in the developer's
# own shell cannot decide the outcome either way.
for name, *_ in BOUNDS:
    os.environ.pop(name, None)
os.environ.setdefault("DATA_DIR", "/tmp/ds-env-bounds")


def _value(name, raw, attr):
    """Build a real Config with `name=raw` and read `attr` back."""
    if raw is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = raw
    try:
        got = getattr(config_mod.Config.from_env(), attr)
    except Exception as e:
        got = e
    finally:
        os.environ.pop(name, None)
    return got


for name, attr, lo, hi, default, good in BOUNDS:
    # 1. Rubbish is not a crash. `int("30m")` is where the boot died.
    got = _value(name, "30m", attr)
    checks[f"{name}: a value that is not a number does not raise"] = (
        not isinstance(got, Exception))
    checks[f"{name}: …and falls back to the documented default"] = (
        got == default)

    # 2. Empty is the same thing — an unset-looking variable that is set.
    got = _value(name, "", attr)
    checks[f"{name}: an empty value falls back too"] = (got == default)

    # 3. Out of range in both directions, which the form already refused.
    checks[f"{name}: below the floor is lifted to it"] = (
        _value(name, str(lo - 1000), attr) == lo)
    checks[f"{name}: above the ceiling is cut to it"] = (
        _value(name, str(hi + 1000), attr) == hi)

    # 4. The counter-direction. Everything above is satisfied by a
    #    `from_env` that ignores the environment entirely.
    checks[f"{name}: a value inside the range is used as given"] = (
        _value(name, str(good), attr) == good)
    # …and the default really is what arrives with nothing set, so
    # check 1 and 2 cannot pass by accident on a wrong default.
    checks[f"{name}: unset means the default"] = (
        _value(name, None, attr) == default)

# ── a clamp that moves a value has to SAY so ────────────────────────
# The ranges arrived to stop a crash: `MONITOR_INTERVAL=30m` raised a
# ValueError during __init__, which is a boot loop. Enforcing policy
# came along for the ride, and it was silent — somebody who had set
# `DOCKER_STOP_TIMEOUT=5400` for a slow database got 3600 with nothing
# anywhere saying why (audit, 16.11.2026). The documentation did not
# ask for 5400: on v2.19.0 it said "Raise for slow-shutdown apps" and
# printed the range as (1–3600). Two ceilings, DOCKER_STOP_TIMEOUT and
# HEALTHCHECK_MAX_STARTING, have been raised to 86400; every clamp now
# announces itself.
import contextlib  # noqa: E402
import io as _io  # noqa: E402


def _load_saying(name, value):
    """(config, what it printed) for one environment variable."""
    for _n, *_ in BOUNDS:
        os.environ.pop(_n, None)
    os.environ[name] = str(value)
    buf = _io.StringIO()
    # A raise is an ANSWER here, not an accident: the whole reason the
    # ranges exist is that `int("30m")` threw during __init__ and turned
    # a typo into a boot loop. Letting it propagate would kill this
    # procedure instead: every check after it never runs, and
    # `test_guard_mutations.py` scores a procedure that dies without a
    # verdict as [unrunnable]. Both entries that mutate `_clamp_int`
    # back to `int()` scored [unrunnable] until this try was here.
    try:
        with contextlib.redirect_stdout(buf):
            cfg = config_mod.Config.from_env()
    except Exception as exc:                                  # noqa: BLE001
        cfg = None
        buf.write(f"RAISED {type(exc).__name__}")
    finally:
        os.environ.pop(name, None)
    return cfg, buf.getvalue()


for name, attr, lo, hi, default, good in BOUNDS:
    # Out of range at the top: clamped AND named.
    _cfg, _said = _load_saying(name, hi + 1)
    checks[f"{name}: a value above the range is reported, not swallowed"] = (
        _cfg is not None and name in _said and str(hi) in _said)
    # Not a number at all: the original crash, still no crash, still said.
    _cfg, _said = _load_saying(name, "30m")
    checks[f"{name}: …and so is a value that is not a number"] = (
        _cfg is not None and name in _said
        and getattr(_cfg, attr) == default)
    if _cfg is None:
        print(f"      → {name}=30m still takes the start down: {_said}")
    # The counter-direction, and the one that keeps the two above
    # honest: a legitimate value must go through in silence. Without
    # it, printing a warning unconditionally would pass everything.
    _cfg, _said = _load_saying(name, good)
    checks[f"{name}: …while a value inside it passes without a word"] = (
        _cfg is not None and _said.strip() == ""
        and getattr(_cfg, attr) == good)

# ── the two session bounds read back from settings.json ─────────────
# They are re-clamped on load, through the same `_clamp_int`, but the
# two calls passed no name, so a hand-edited `"web_session_hours":
# 100000` logged "WARNING: setting=100000 is outside…" and named
# nothing anybody could search for (measured 18.11.2026). Driven
# through a real settings.json in a scratch DATA_DIR.
import json as _json  # noqa: E402
import shutil as _shutil  # noqa: E402
import tempfile as _tempfile  # noqa: E402


def _session_saying(saved):
    d = _tempfile.mkdtemp(prefix="ds-env-session-")
    old = os.environ.get("DATA_DIR")
    try:
        with open(os.path.join(d, "settings.json"), "w") as f:
            _json.dump(saved, f)
        os.environ["DATA_DIR"] = d
        buf = _io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                cfg = config_mod.Config.from_env()
        except Exception as exc:                              # noqa: BLE001
            cfg = None
            buf.write(f"RAISED {type(exc).__name__}")
        return cfg, buf.getvalue()
    finally:
        if old is None:
            os.environ.pop("DATA_DIR", None)
        else:
            os.environ["DATA_DIR"] = old
        _shutil.rmtree(d, ignore_errors=True)


for _key, _env_name, _good in (
        ("web_session_hours", "WEB_SESSION_HOURS", 24),
        ("web_session_max_days", "WEB_SESSION_MAX_DAYS", 30)):
    _lo_hi = config_mod.INT_RANGES[_key]
    _cfg, _said = _session_saying({_key: _lo_hi[1] + 1000})
    checks[f"{_env_name} out of range in settings.json: the warning names it"] = (
        _cfg is not None and f"{_env_name}=" in _said
        and getattr(_cfg, _key) == _lo_hi[1])
    if f"{_env_name}=" not in _said:
        print(f"      → it said: {_said.strip()!r}")
    _cfg, _said = _session_saying({_key: "x"})
    checks[f"{_env_name} not a number in settings.json: named too"] = (
        _cfg is not None and f"{_env_name}=" in _said)
    # Counter-direction: a sane saved value loads in silence.
    _cfg, _said = _session_saying({_key: _good})
    checks[f"{_env_name}: a sane saved value loads without a word"] = (
        _cfg is not None and _said.strip() == ""
        and getattr(_cfg, _key) == _good)

# ── and the documented range has to be the enforced one ─────────────
# Three ranges changed in this commit. The table in docs/configuration.md
# is where people read them, and nothing tied the two together.
_doc = _io.open(os.path.join(os.path.dirname(__file__), "..", "docs",
                             "configuration.md"), encoding="utf-8").read()
_missing = []


def _doc_ranges(row):
    """Every (lo, hi) pair a table row prints, as integers."""
    import re
    pairs = re.findall(r"(?<![\d.])(\d+)\s*[–-]\s*(\d+)(?![\d.])", row)
    pairs += re.findall(r"(?<![\d.])(\d+)=[A-Za-z]+,\s*(\d+)=[A-Za-z]+", row)
    return {(int(a), int(b)) for a, b in pairs}


# The parser itself, so a parser that finds nothing cannot make the
# check below fail for the wrong reason or pass for one.
checks["the range parser reads the spellings the table uses"] = (
    _doc_ranges("| x (1–100). y") == {(1, 100)}
    and _doc_ranges("(0-23, local time)") == {(0, 23)}
    and _doc_ranges("(0=Mon, 6=Sun)") == {(0, 6)}
    and _doc_ranges("(0–8760h; 0 means)") == {(0, 8760)})
checks["…and does not find a floor of 1 inside a range of 50–100"] = (
    (1, 100) not in _doc_ranges("(50–100)"))
for name, attr, lo, hi, default, good in BOUNDS:
    _row = next((ln for ln in _doc.splitlines()
                 if ln.startswith(f"| `{name}`")), "")
    # Written variously as "(1–100)", "0-23", "1–65535", "0–8760h" or
    # "0=Mon, 6=Sun", so the row is parsed into the ranges it prints and
    # the enforced pair has to be one of them. The first version asked
    # `str(lo) in row`, which "1" satisfies inside "100": with the
    # DISK_WARN_PERCENT row put back to "(50–100)" it stayed green
    # (audit, 18.11.2026).
    if not _row or (lo, hi) not in _doc_ranges(_row):
        _missing.append(name)
checks["every range the code enforces is in the documentation"] = not _missing
if _missing:
    print(f"      → not documented with their bounds: {_missing}")

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
