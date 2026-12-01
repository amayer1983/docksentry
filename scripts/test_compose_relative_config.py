#!/usr/bin/env python3
"""A relative `config_files` label resolves against `working_dir` (#65).

`com.docker.compose.project.config_files` is an absolute path on modern
Compose. It is not always: a label written as plain `compose.yml` turns
up in the wild, and @LeeNX's is exactly that — his log says

    Compose file not found: compose.yml — falling back to standalone

with no path in front of it, where my own dev containers carry an
absolute `<repo>/docker-compose.dev.yml`.

Relative to what? Not to our own working directory — Docksentry runs in
a container, where that is `/app` — but to
`com.docker.compose.project.working_dir`, which Docker records absolute
beside it. Without resolving against that first, `os.path.isfile()` on
such a label fails every single time, and the stack drops silently into
the standalone `docker run` recreate. That is the path that rebuilds the
container from its inspect data and loses the healthcheck he came to
report: the fallback, not the compose path, is what broke his tunnel.
"""
import os
import sys
import tempfile

APP = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, APP)
from update_checker import UpdateChecker              # noqa: E402

checks = {}

# Against a build that predates this fix, `_compose_files` takes one
# argument and every call below would raise TypeError — an abort, not a
# result, and an abort tells a reader nothing about the behaviour. So
# the signature is the first check, and the rest only runs behind it.
import inspect                                        # noqa: E402

_params = list(inspect.signature(
    UpdateChecker._compose_files).parameters)
checks["_compose_files can be told the working directory"] = (
    "working_dir" in _params)
if not checks["_compose_files can be told the working directory"]:
    print("  ❌ _compose_files can be told the working directory")
    print("     (an older build: it cannot resolve a relative label at all)")
    print("FAIL")
    sys.exit(1)

f = UpdateChecker._compose_files

project = tempfile.mkdtemp()
single = os.path.join(project, "compose.yml")
override = os.path.join(project, "override.yml")
open(single, "w").close()
open(override, "w").close()

# ── the case that was broken ─────────────────────────────────────────
checks["a bare filename resolves against working_dir"] = (
    f("compose.yml", project) == [single])
checks["…and the file is then actually found"] = os.path.isfile(
    f("compose.yml", project)[0])

# Several files in one label, all relative — the same shape, comma-joined.
checks["comma-joined relative files resolve too"] = (
    f("compose.yml,override.yml", project) == [single, override])

# ── and nothing else changes ─────────────────────────────────────────
checks["an absolute path ignores working_dir"] = (
    f(single, project) == [single])
checks["absolute comma-joined paths are unchanged"] = (
    f(f"{single},{override}", project) == [single, override])
checks["no working_dir leaves a relative path alone"] = (
    f("compose.yml") == ["compose.yml"])
checks["an empty label is still nothing"] = f("", project) == []

# A path may legitimately contain a comma and the label format gives no
# way to tell that apart, so the split is only trusted when every piece
# is a real file. That rule predates this change and must survive it:
# resolving must not make a bad split look good.
comma_name = os.path.join(project, "we,ird.yml")
open(comma_name, "w").close()
checks["a comma inside a filename is not split blindly"] = (
    f(comma_name, project) == [comma_name])
checks["…and a split that does not resolve is left whole"] = (
    f("nope.yml,alsonope.yml", project) == [
        os.path.join(project, "nope.yml,alsonope.yml")])

# ── the call site passes it ──────────────────────────────────────────
# Driven, not grepped: the real `update_container` with a relative label
# and its working_dir, on a stand-in CLI that refuses the first Compose
# command. What it was asked to run says which file the update used.
import contextlib                                     # noqa: E402
import io                                             # noqa: E402
import types                                          # noqa: E402


def _compose_call(label, wd):
    calls = []

    class _Cli:
        name = "local"

        def run(self, args, timeout=None):
            calls.append(list(args))
            return types.SimpleNamespace(returncode=1, stdout="",
                                         stderr="refused by this test")

    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(debug=False, container_cli="docker",
                                     pull_timeout=60, docker_stop_timeout=10,
                                     monitor_only_containers=[],
                                     language="en")
    c._backend = _Cli()
    went = []
    c._would_kill_self = lambda n: False
    c.get_container_labels = lambda n: {}
    for _n in ("_save_history", "_debug", "_trace"):
        setattr(c, _n, lambda *a, **k: None)
    c._before_ref = lambda n, i: i
    c._get_image_created = lambda i: "?"
    c._get_image_version_label = lambda i: ""
    c._fallback_loss_note = lambda: ""
    c._update_standalone = (lambda n, i, netns_name=None:
                            went.append(n) or (True, "OK"))
    with contextlib.redirect_stdout(io.StringIO()):
        c.update_container("web", "nginx:1.27", compose_project="p",
                           compose_service="web", compose_file=label,
                           compose_dir=wd)
    pulls = [a for a in calls if a[:1] == ["compose"]]
    return (pulls[0] if pulls else None), went


_pull, _went = _compose_call("compose.yml", project)
checks["the compose update hands its working_dir over"] = (
    _pull is not None and not _went
    and _pull[_pull.index("-f") + 1] == single)

for k, v in checks.items():
    print(("  ✅" if v else "  ❌"), k)
if not all(checks.values()):
    print("FAIL")
    sys.exit(1)
print("PASS")
