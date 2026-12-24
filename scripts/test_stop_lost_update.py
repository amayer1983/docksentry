#!/usr/bin/env python3
"""An update whose stop got no answer says so, and keeps its note, even
when a /stop by hand ends on the same checker in between.

Driven through the real `_update_standalone` of `web` (stop and kill time
out) on thread A, and the real `lifecycle._run("stop", "db", ...)` on
thread B, same checker, B landing inside A's look at the container
(`_container_exists`), after A's stop and before A reads what the stop
lost. What is read: A's message and whether the kept note is on disk. The
control without thread B must read the same.

Exits non-zero on any failure.
"""
import os, sys, io, json, types, threading, subprocess, contextlib, tempfile, shutil
REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(REPO, "app"))
import update_checker
from update_checker import UpdateChecker
import lifecycle
R = lambda rc=0, out="", err="": types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)
def run(MODE):
    at_look, b_done = threading.Event(), threading.Event()
    calls = []
    class D:
        name = "nas"
        def __init__(self): self.state = {"web": "running", "db": "running"}
        def stop(self, n, **k):
            calls.append((threading.current_thread().name, "stop", n))
            if n == "web":
                raise subprocess.TimeoutExpired(["docker", "stop", n], 40)
            self.state[n] = "exited"; return R()
        def kill(self, n, **k):
            calls.append((threading.current_thread().name, "kill", n))
            if n == "web":
                raise subprocess.TimeoutExpired(["docker", "kill", n], 30)
            return R()
        def pull(self, *a, **k): return R()
        def rm(self, n, **k): return R()
        def rename(self, s, d, **k):
            calls.append((threading.current_thread().name, "rename", s)); return R()
        def start(self, n, **k):
            calls.append((threading.current_thread().name, "start", n)); return R()
        def ps(self, **k): return R(0, "web\ndb\n")
        def run(self, args, timeout=None):
            verb = args[0]
            if verb == "inspect" and "--format" in args:
                n, fmt = args[-1], args[args.index("--format") + 1]
                if fmt == "{{.Id}}" and n == "web" and threading.current_thread().name == "A" and MODE == "cross":
                    at_look.set(); b_done.wait(10)
                if fmt == "{{.State.Running}}":
                    return R(0, "true\n" if self.state[n] == "running" else "false\n")
                if fmt == "{{.State.ExitCode}}":
                    return R(0, "0\n")
                return R(0, "id\n")
            if verb == "inspect":
                return R(0, json.dumps([{"Name": "/web", "Id": "abc",
                    "State": {"Running": True},
                    "Config": {"Image": "nginx:1.25", "Env": [], "Labels": {}},
                    "HostConfig": {"RestartPolicy": {"Name": "no"}, "Binds": [], "PortBindings": {}},
                    "Mounts": []}]))
            return R()
    data = tempfile.mkdtemp(prefix="d3e2e-")
    d = D()
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(docker_stop_timeout=10, container_cli="docker", debug=False,
                                     language="en",
                                     inflight_file=os.path.join(data, "update_inflight.json"))
    c._backend = d
    for n in ("_debug", "_trace", "_save_history"):
        setattr(c, n, lambda *a, **k: None)
    c._lifecycle_timeout = lambda: 30
    c._get_image_defaults = lambda img: {}
    c._image_config = lambda img: {}
    c._cgroup_version = lambda backend: 2
    c._build_run_args = lambda *a, **k: ["docker", "run", "-d", "web"]
    c._before_ref = lambda n, i: i
    c._layer_farewell = lambda n: ""
    c._tail_logs = lambda n, lines=10: ""
    c._health_output = lambda n: ""
    c._verify_running_image = lambda n, i: (True, "")
    c._wait_healthy = lambda name, **kw: ("healthy", "running", "healthy")
    c._format_version_arrow = lambda a, b: ""
    c._audit_inspect_coverage = lambda config: None
    update_checker.time.sleep = lambda s: None
    out = {}
    def a():
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                out["a"] = c._update_standalone("web", "nginx:1.26")
        except Exception as e:
            out["a"] = (None, f"raised {type(e).__name__}: {e}")
    def b():
        at_look.wait(10)
        r = lifecycle._run("stop", "db", c, d)
        out["b"] = (r.key if hasattr(r, "key") else r, getattr(r, "ok", None))
        b_done.set()
    ta = threading.Thread(target=a, name="A"); ta.start()
    if MODE == "cross":
        tb = threading.Thread(target=b, name="B"); tb.start(); tb.join(20)
    ta.join(30)
    notes = [f for f in os.listdir(data)]
    kept = {}
    for f in notes:
        try: kept[f] = json.load(open(os.path.join(data, f)))
        except Exception as e: kept[f] = str(e)
    shutil.rmtree(data, ignore_errors=True)
    return out.get("a"), kept


checks = {}
for mode in ("alone", "cross"):
    res, kept = run(mode)
    text = res[1] if isinstance(res, tuple) and len(res) > 1 else str(res)
    note = any(f.startswith("update_inflight.kept") for f in kept)
    sentence = "may be stopped" in str(text)
    checks[f"{mode}: the message says the stop may not have happened"] = sentence
    checks[f"{mode}: the note is kept for the next start"] = note
    if not (sentence and note):
        print(f"      → {mode}: {text!r} notes={sorted(kept)}")


def main():
    for k, v in checks.items():
        print(("  ✅" if v else "  ❌"), k)
    if not all(checks.values()):
        print("FAIL")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
