#!/usr/bin/env python3
"""The command a failed compose update tells the reader to run works
from where they stand.

`upd_compose_try` said "Try `docker compose -p {project} up -d
--force-recreate {service}` manually." A bare `compose -p` finds no
project outside the project's folder ("no configuration file
provided"), where Docksentry itself calls compose with `-f` for each
file. The line now carries the whole command, built by
`endpoint_guard.manual_up` the way `howto` builds the one for the proxy:
`cd <dir> && docker compose -f <file> -p <project> up -d
--force-recreate <service>`, quoted for a shell.

Driven: the real `_update_compose` up to the image check (a stand-in
daemon that answers every verb, a real compose file in a directory whose
name has a space), and the helper with two files, a comma between them,
and a name that needs quoting. Every language file carries the new
placeholder and none the old ones.

Exits non-zero on any failure.
"""
import contextlib
import glob
import io
import json
import os
import shutil
import sys
import tempfile
import types

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, APP)

import endpoint_guard                                        # noqa: E402
from update_checker import UpdateChecker                     # noqa: E402

checks = {}


class _Daemon:
    name = "local"
    cli_binary = "docker"

    def run(self, args, timeout=None, **kw):
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def pull(self, ref, timeout=None, **kw):
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def inspect(self, *a, **kw):
        return types.SimpleNamespace(returncode=1, stdout="", stderr="")


_base = tempfile.mkdtemp(prefix="ds-try-")
work = os.path.join(_base, "my stack")
os.makedirs(work)
compose_file = os.path.join(work, "docker-compose.yml")
with open(compose_file, "w", encoding="utf-8") as f:
    f.write("services:\n  app:\n    image: img:latest\n")

cfg = types.SimpleNamespace(debug=False, pull_timeout=240,
                            docker_stop_timeout=60, language="en")
chk = UpdateChecker(cfg, backend=_Daemon())
chk._get_image_created = lambda *a, **kw: "?"
chk._get_image_size = lambda *a, **kw: "?"
chk._get_image_version_label = lambda *a, **kw: None
chk._save_history = lambda *a, **kw: None
chk._layer_farewell = lambda *a, **kw: ""
chk._verify_running_image = lambda *a, **kw: (False, "still on the old image")
with contextlib.redirect_stdout(io.StringIO()):
    ok, msg = chk._update_compose("app", "img:latest", "stack", "app",
                                  compose_file, work)

_cmd = (f"cd '{work}' && docker compose -f '{compose_file}' -p stack "
        f"up -d --force-recreate app")
checks["a compose update that stays on the old image fails"] = ok is False
checks["…and its line gives the whole command: the directory, -f, -p"] = (
    f"`{_cmd}`" in msg)
checks["…after the mismatch, as before"] = msg.startswith(
    "still on the old image. Try ")

def _manual(*a):
    """The helper's answer; a tree without it is red, not a traceback."""
    fn = getattr(endpoint_guard, "manual_up", None)
    return fn(*a) if fn else None


_two = _manual("p q", "web", "/a/x.yml, /a/o.yml", "/a", "podman")
checks["several files each get -f, in order, and the name is quoted"] = (
    _two == "cd /a && podman compose -f /a/x.yml -f /a/o.yml -p 'p q' "
            "up -d --force-recreate web")
checks["without a directory there is no cd"] = (
    _manual("p", "web", "/a/x.yml", "")
    == "docker compose -f /a/x.yml -p p up -d --force-recreate web")

_langs = sorted(glob.glob(os.path.join(APP, "lang", "*.json")))
_bad = []
for _f in _langs:
    _s = json.load(open(_f, encoding="utf-8")).get("upd_compose_try", "")
    if "{cmd}" not in _s or "{project}" in _s or "{service}" in _s:
        _bad.append(os.path.basename(_f))
checks["all 16 languages take {cmd} and not {project}/{service}"] = (
    len(_langs) == 16 and _bad == [])

shutil.rmtree(_base, ignore_errors=True)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'}  {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
