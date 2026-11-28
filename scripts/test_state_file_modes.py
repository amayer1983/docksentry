#!/usr/bin/env python3
"""State files are owner-only from the moment they exist, not just after.

`settings.json` carries the bot token, the Web UI password hash and
webhook URLs with their tokens in the path; `audit.json` sits next to it.
`test_secret_handling.py` holds that settings.json ends up 0600 — but it
reads the file after `_restrict_settings_perms` has run its `chmod`, so
it stays green even if the file was written world-readable first and
only tightened afterwards.

What actually keeps the file closed during the write is the temp file:
`atomic_write_json` creates it with `tempfile.mkstemp`, which opens it
0600 whatever the umask says, and `os.replace` carries that mode onto
the target. Nothing held that. I checked it on 28.11.2026 on 317b683
under umask 022: the temp file at the moment of the rename, the target,
settings.json through a real `Config.save_persistent()` and audit.json
through a real `AuditLog.record()` are all 0600. This file keeps it so.

The mode is read off the temp file inside `os.replace`, because that is
the only moment it exists — before the rename it is being written, after
it there is nothing left to look at.
"""

import contextlib
import io
import os
import shutil
import stat
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import config as _config_mod  # noqa: E402
import container_store  # noqa: E402
from audit import AuditLog  # noqa: E402

checks = {}

# 022 is what a container and most hosts run with, and it is the umask
# under which a plain `open(..., "w")` produces 0644.
os.umask(0o022)

_real_replace = os.replace
_seen = {}   # target basename -> mode of the temp file being renamed onto it


def _watching_replace(src, dst, *a, **kw):
    try:
        _seen[os.path.basename(dst)] = stat.S_IMODE(os.stat(src).st_mode)
    except OSError:
        pass
    return _real_replace(src, dst, *a, **kw)


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


work = tempfile.mkdtemp(prefix="ds-modes-")
os.replace = _watching_replace
try:
    # ── the helper itself ─────────────────────────────────────────────
    plain = os.path.join(work, "pinned_containers.json")
    container_store.atomic_write_json(plain, ["db"])
    checks["the temp file is 0600 while it is being renamed into place"] = (
        _seen.get("pinned_containers.json") == 0o600)
    checks["…and the file it becomes is 0600"] = _mode(plain) == 0o600

    # ── settings.json, through the real save ──────────────────────────
    _keep = {k: os.environ.get(k) for k in ("DATA_DIR", "WEB_PASSWORD")}
    os.environ["DATA_DIR"] = work
    os.environ.pop("WEB_PASSWORD", None)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            cfg = _config_mod.Config.from_env()
            cfg.ntfy_token = "not-a-real-token"
            cfg.save_persistent()
    finally:
        for _k, _v in _keep.items():
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v
    settings = os.path.join(work, "settings.json")
    checks["settings.json is 0600 before its chmod runs, not only after"] = (
        _seen.get("settings.json") == 0o600)
    checks["…and stays 0600 on disk"] = (
        os.path.exists(settings) and _mode(settings) == 0o600)

    # ── audit.json, through a real record ─────────────────────────────
    audit_path = os.path.join(work, "audit.json")
    AuditLog(types.SimpleNamespace(audit_file=audit_path)).record(
        "web", "someone", "/settings")
    checks["audit.json is 0600 while it is being renamed into place"] = (
        _seen.get("audit.json") == 0o600)
    checks["…and audit.json on disk is 0600"] = (
        os.path.exists(audit_path) and _mode(audit_path) == 0o600)
finally:
    os.replace = _real_replace
    shutil.rmtree(work, ignore_errors=True)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
