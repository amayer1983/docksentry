#!/usr/bin/env python3
"""A pull that worked and an inspect that did not is a failed update.

The image is on disk, the container was never touched, and it still runs
the old version. Reporting that as success is how @famewolf read "pulled"
as "updated" (#2). `test_batch_host_routing.py` held it with two greps on
the source, and with `return False, self._t("upd_inspect_failed", ...)`
turned into `return True` (rolled back by hand on 974813e) every
daemon-less procedure stayed green. This runs the real `_update_standalone`
with a stand-in for the Docker CLI whose pull succeeds and whose inspect
fails, and reads what comes back.
"""
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from update_checker import UpdateChecker  # noqa: E402

ERR = "Error: No such container: web"


class Backend:
    name = "local"

    def __init__(self):
        self.calls = []

    def run(self, args, timeout=None, **kw):
        self.calls.append(list(args))
        if list(args)[:2] == ["inspect", "web"]:
            return types.SimpleNamespace(returncode=1, stdout="", stderr=ERR)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def pull(self, ref, timeout=None, **kw):
        self.calls.append(["pull", ref])
        return types.SimpleNamespace(returncode=0, stdout="pulled", stderr="")

    def inspect(self, *a, **kw):
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")


def main():
    checks = {}
    cfg = types.SimpleNamespace(debug=False, pull_timeout=60,
                                docker_stop_timeout=60, language="en")
    be = Backend()
    chk = UpdateChecker(cfg, backend=be)
    chk._get_image_created = lambda *a, **kw: "?"
    chk._get_image_size = lambda *a, **kw: "?"
    chk._get_image_version_label = lambda *a, **kw: None
    chk._save_history = lambda *a, **kw: None
    chk._layer_farewell = lambda *a, **kw: ""
    ok, msg = chk._update_standalone("web", "nginx:1.27")
    checks["the pull ran, so the inspect is what failed"] = (
        ["pull", "nginx:1.27"] in be.calls
        and ["inspect", "web"] in be.calls)
    checks["a pull whose inspect failed is not a success"] = ok is False
    checks["…it says the container was NOT updated"] = (
        "NOT updated" in msg and "web" in msg)
    checks["…and carries what the CLI said"] = ERR in msg
    checks["…and touched nothing: no stop, no rename, no create"] = not any(
        c[:1] in (["stop"], ["rename"], ["create"], ["run"], ["rm"])
        for c in be.calls)

    failed = [k for k, v in checks.items() if not v]
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'} {k}")
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
