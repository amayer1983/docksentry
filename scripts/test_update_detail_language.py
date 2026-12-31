#!/usr/bin/env python3
"""An update's result line is in the instance's language, CLI words aside.

On 06.12.2026 a German instance reported a stop that got no answer as
"Couldn't stop container: the stop got no answer: … EOF Flag --time has
been deprecated, use --timeout instead — the host stopped answering …":
the frame of the report German, the line under it English, and the
docker CLI's own notice about our flag glued onto the error. The
checker built every update detail as a fixed English f-string; only the
copy for dependent containers went through the translations.

What is checked, in all 16 languages, with the real `_update_standalone`,
`update_container`, `result_render.telegram`, the engine's dependents
line and the weekly report:

  * the line each failure path returns is the translated sentence, the
    CLI's own words (stderr) inside it unchanged;
  * the weekly report counts "rolled back" in every language, and only
    the plain one ("rolled back, but …" and "not rolled back" are not);
  * a force-kill is still noted on a non-English instance (it was found
    by looking for the English word in the stop's detail);
  * no English sentence is left as a literal in the update paths of
    `update_checker.py` (a scan of the source);
  * stop and restart pass `-t`, the one spelling every CLI measured
    takes (docker 17.03–29.5, podman 4.9 — `--time` makes docker 29
    print a deprecation notice, `--timeout` is unknown to docker ≤ 23
    and to `podman restart`), and a "Flag --x has been deprecated" line
    the CLI prints never reaches a message.

What is stood in: the daemon (a dict of containers), the image reads,
the health wait. `--app DIR` runs it against another tree.

Exits non-zero on any failure.
"""

import ast
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def _app_dir():
    if "--app" in sys.argv:
        return os.path.abspath(sys.argv[sys.argv.index("--app") + 1])
    return os.path.join(ROOT, "app")


APP = _app_dir()
sys.path.insert(0, APP)

import container_backend                                    # noqa: E402
import errfmt                                               # noqa: E402
import lifecycle                                            # noqa: E402
import result_render                                        # noqa: E402
import single_instance                                      # noqa: E402
import update_checker                                       # noqa: E402
import update_result                                        # noqa: E402
import weekly_report                                        # noqa: E402
from i18n import get_translator                             # noqa: E402
from update_checker import UpdateChecker                    # noqa: E402
from update_engine import UpdateEngine                      # noqa: E402

LANGS = sorted(f[:-5] for f in os.listdir(os.path.join(APP, "lang"))
               if f.endswith(".json"))
checks = {}


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


def R(rc=0, out="", err=""):
    return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)


ORIG, NEW = "id-web-original", "id-web-new"
EOF_ = ('error during connect: Post "http://10.10.10.30:2375/v1.56/'
        'containers/web/stop?t=60": EOF')
# What docker 29.5.3 prints on STDOUT for `stop --time` (measured
# 06.12.2026 against a dead DOCKER_HOST, stdout and stderr apart).
DEPRECATED = "Flag --time has been deprecated, use --timeout instead\n"


class Daemon:
    """`web` on a host. `answers` maps a call — (verb, target), or a
    verb — to what it gives: a result, an exception to raise, or a list
    of those taken one per call (an empty list: the default again).
    Every other call does what a daemon does."""
    name = "nas"

    def __init__(self, answers=None, exit_code=0):
        self.answers = dict(answers or {})
        self.state = {"web": ["running", ORIG]}
        self.exit_code = exit_code
        self.calls = []

    def _do(self, verb, target, act):
        self.calls.append((verb, target))
        got = self.answers.get((verb, target), self.answers.get(verb))
        if isinstance(got, list):
            got = got.pop(0) if got else None
        if isinstance(got, BaseException):
            raise got
        if got is not None:
            return got
        return act()

    def _set(self, n, s):
        if n not in self.state:
            return R(1, "", f"Error: No such container: {n}")
        self.state[n][0] = s
        return R()

    def stop(self, n, **k):
        return self._do("stop", n, lambda: self._set(n, "exited"))

    def kill(self, n, **k):
        return self._do("kill", n, lambda: self._set(n, "exited"))

    def start(self, n, **k):
        return self._do("start", n, lambda: self._set(n, "running"))

    def pull(self, *a, **k):
        return self._do("pull", "", lambda: R())

    def rm(self, n, **k):
        def act():
            self.state.pop(n, None)
            return R()
        return self._do("rm", n, act)

    def rename(self, src, dst, **k):
        def act():
            if src not in self.state or dst in self.state:
                return R(1, "", "Error: name in use or missing")
            self.state[dst] = self.state.pop(src)
            return R()
        return self._do("rename", src, act)

    def run(self, args, timeout=None):
        verb = args[0] if args else "?"
        target = args[-1] if args else ""
        if verb == "run":
            def act():
                self.state[target] = ["running", NEW]
                return R()
            return self._do("run", target, act)
        if verb == "start":
            return self.start(target)
        if verb == "inspect" and "--format" in args:
            fmt = args[args.index("--format") + 1]

            def act():
                if target not in self.state:
                    return R(1, "", f"Error: No such object: {target}")
                s, cid = self.state[target]
                if fmt == "{{.State.Running}}":
                    return R(0, "true\n" if s == "running" else "false\n")
                if fmt == "{{.State.Status}}":
                    return R(0, s + "\n")
                if fmt == "{{.State.ExitCode}}":
                    return R(0, f"{self.exit_code}\n")
                if fmt == "{{.Id}}":
                    return R(0, cid + "\n")
                return R(0, "\n")
            return self._do("look", target, act)
        if verb == "inspect":
            def act():
                if target not in self.state:
                    return R(1, "", f"Error: No such object: {target}")
                s, cid = self.state[target]
                return R(0, json.dumps([{
                    "Id": cid, "Name": f"/{target}",
                    "State": {"Running": s == "running"},
                    "Config": {"Image": "nginx:1.25", "Env": [],
                               "Labels": {}},
                    "HostConfig": {"RestartPolicy": {"Name": "no"},
                                   "Binds": [], "PortBindings": {}},
                    "Mounts": []}]))
            return self._do("inspect-json", target, act)
        return self._do(verb, target, lambda: R())


def checker_on(d, data, lang, health="healthy"):
    """A real `UpdateChecker` on `d`, in `lang`, with the image reads
    and the health wait stood in."""
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(
        docker_stop_timeout=10, container_cli="docker", debug=False,
        language=lang,
        inflight_file=os.path.join(data, "update_inflight.json"))
    c._backend = d
    c.history = []
    for n in ("_debug", "_trace", "_attach_extra_networks"):
        setattr(c, n, lambda *a, **k: None)
    c._save_history = lambda *a, **k: c.history.append(a)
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
    c._wait_healthy = lambda name, **kw: (health, "running", health)
    c._format_version_arrow = lambda a, b: ""
    c._audit_inspect_coverage = lambda config: None
    return c


def update(d, lang, health="healthy"):
    data = tempfile.mkdtemp(prefix="b18-")
    sleep = update_checker.time.sleep
    update_checker.time.sleep = lambda s: None
    try:
        c = checker_on(d, data, lang, health)
        with contextlib.redirect_stdout(io.StringIO()):
            ok, msg = c._update_standalone("web", "nginx:1.26")
        return ok, str(msg), c.history
    except Exception as e:                          # noqa: BLE001
        return None, f"raised {type(e).__name__}: {e}", []
    finally:
        update_checker.time.sleep = sleep
        shutil.rmtree(data, ignore_errors=True)


def weekly(details):
    data = tempfile.mkdtemp(prefix="b18-weekly-")
    try:
        hist = os.path.join(data, "update_history.json")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(hist, "w", encoding="utf-8") as f:
            json.dump([{"timestamp": now, "container": "web",
                        "image": "nginx:1.26", "success": False,
                        "detail": t} for t in details], f)
        return weekly_report.collect_stats(types.SimpleNamespace(
            history_file=hist, data_dir=data))["rolled_back"]
    finally:
        shutil.rmtree(data, ignore_errors=True)


LATER = "dependent_rename_noanswer_kept"
# The paths, as (label, daemon, health, the line it must give in `t`).
# The CLI's own words go in unchanged: stderr is not ours to translate.
PATHS = [
    ("a stop the link dropped, no answer to the look after it "
     "(06.12.2026)",
     lambda: Daemon({"stop": R(1, DEPRECATED, EOF_),
                     ("look", "web"): subprocess.TimeoutExpired(
                         ["docker", "inspect"], 30)}),
     "healthy",
     lambda t: t("dependent_stop_noanswer",
                 detail=t("upd_stop_noanswer",
                          detail=errfmt.clip(EOF_)[:200]),
                 name="web", after=t(LATER))),
    ("a stop and a kill the daemon refused",
     lambda: Daemon({"stop": R(1, "", "Error: could not stop web"),
                     "kill": R(1, "", "Error: could not kill web")}),
     "healthy",
     lambda t: t("dependent_stop_failed",
                 detail=t("upd_stop_kill_failed",
                          detail="Error: could not kill web"))),
    ("a pull that failed",
     lambda: Daemon({"pull": R(1, "", "manifest unknown")}),
     "healthy",
     lambda t: t("upd_pull_failed", err="manifest unknown")),
    ("a recreate the daemon refused, the original put back",
     lambda: Daemon({"run": R(125, "", "invalid reference format")}),
     "healthy",
     lambda t: t("upd_recreate_failed", err="invalid reference format")),
    ("a recreate the daemon refused, the original not put back",
     lambda: Daemon({"run": R(125, "", "invalid reference format"),
                     ("start", "web"): R(1, "", "Error: cannot start")}),
     "healthy",
     lambda t: t("upd_recreate_failed", err="invalid reference format")
     + t("upd_rb_not_started", name="web")),
    ("a new container that failed its health check, rolled back",
     lambda: Daemon(), "unhealthy",
     lambda t: t("upd_health_failed",
                 state="state=running, health=unhealthy",
                 undo=t("upd_rb_done"))),
    ("a new container in a crash-restart loop, rolled back",
     lambda: Daemon(), "crashloop",
     lambda t: t("upd_crashloop", state="state=running, health=crashloop",
                 undo=t("upd_rb_done"))),
    ("a rename the daemon refused, `web` started again",
     lambda: Daemon({"rename": R(1, "", "Error: rename refused")}),
     "healthy",
     lambda t: t("upd_backup_failed", err="Error: rename refused",
                 words=t("upd_unrenamed_runs", name="web"))),
]

en = get_translator("en")
for label, make, health, want in PATHS:
    off = []
    for lang in LANGS:
        t = get_translator(lang)
        ok, msg, hist = update(make(), lang, health)
        expect = want(t)
        if ok is not False or msg != expect:
            off.append(f"{lang}: {msg[:160]!r} (want {expect[:120]!r})")
        elif lang != "en" and msg == want(en):
            off.append(f"{lang}: still the English line")
        elif hist and not any(h[3] == msg for h in hist if len(h) > 3):
            # Where the path writes a history row, it is the same line.
            off.append(f"{lang}: the history row is not the line")
    check(f"{label}: the line is in the instance's language, in all "
          f"{len(LANGS)}", not off, "; ".join(off[:3]))

# The 06.12. form: the CLI's notice about our flag is not part of it.
_ok, _msg, _ = update(PATHS[0][1](), "de")
check("06.12. form, de: the line starts German and carries no "
      "'has been deprecated' line of the CLI",
      _msg.startswith("Container konnte nicht gestoppt werden")
      and "has been deprecated" not in _msg
      and "the stop got no answer" not in _msg, repr(_msg))

# A force-kill is noted in every language: the detail used to be found
# by looking for "force-killed" in the stop's (English) words.
off = []
for lang in LANGS:
    t = get_translator(lang)
    ok, msg, _ = update(Daemon(exit_code=137), lang)
    if ok is not True or t("upd_forcekilled_note") not in msg \
            or t("upd_forcekilled_note") == "upd_forcekilled_note":
        off.append(f"{lang}: {msg[:120]!r}")
check("a stop that had to SIGKILL the old container is noted on the "
      "update in every language", not off, "; ".join(off[:3]))


# ── a pull that runs past PULL_TIMEOUT ──────────────────────────────────
# Both pulls of an update: `docker pull` (standalone) and `compose pull`.
# It used to be raised, and the batch then quoted Python at the reader:
# "Command '['docker', 'pull', …]' timed out after 1800 seconds".
def pull_timeout_update(lang, compose, answer):
    data = tempfile.mkdtemp(prefix="d19b-")
    try:
        key = "compose" if compose else "pull"
        d = Daemon({key: answer})
        if compose:
            d.name = "local"
        c = checker_on(d, data, lang)
        with contextlib.redirect_stdout(io.StringIO()):
            if compose:
                path = os.path.join(data, "docker-compose.yml")
                with open(path, "w", encoding="utf-8") as f:
                    f.write("services: {}\n")
                c._get_image_created = lambda *a: "?"
                c._get_image_size = lambda *a: "?"
                c._get_image_version_label = lambda *a: ""
                ok, msg = c._update_compose("web", "nginx:1.26", "stack",
                                            "web", path, data)
            else:
                ok, msg = c._update_standalone("web", "nginx:1.26")
        return ok, str(msg), c.history, d.calls
    except Exception as e:                          # noqa: BLE001
        return None, f"raised {type(e).__name__}: {e}", [], []
    finally:
        shutil.rmtree(data, ignore_errors=True)


for compose, frame in ((False, "upd_pull_failed"),
                       (True, "upd_compose_pull_failed")):
    label = "compose pull" if compose else "pull"
    off, rows, moved = [], [], []
    for lang in LANGS:
        t = get_translator(lang)
        want = t(frame, err=f"{t('error_timed_out', seconds='1800')} "
                            f"(PULL_TIMEOUT)")
        ok, msg, history, calls = pull_timeout_update(
            lang, compose,
            subprocess.TimeoutExpired(["docker", "pull", "nginx"], 1800))
        if ok is not False or msg != want:
            off.append(f"{lang}: {msg[:140]!r}")
        if [(h[2], str(h[3])) for h in history] != [(False, want)]:
            rows.append(f"{lang}: {history!r}"[:160])
        moved += [c for c in calls if c[0] in ("stop", "rename", "rm", "run")]
    check(f"a {label} that times out says so in every language, with the "
          f"seconds and PULL_TIMEOUT", not off, "; ".join(off[:2]))
    check(f"…the {label}'s history row carries the same line", not rows,
          "; ".join(rows[:2]))
    check(f"…and the {label} that timed out touched no container",
          not moved and not off, str(moved[:3]))
    # The other direction: a registry's error keeps its own sentence.
    err = "Error response from daemon: unauthorized: authentication required"
    ok, msg, _h, _c = pull_timeout_update("de", compose, R(1, "", err))
    check(f"a {label} the registry refuses keeps the registry's words",
          ok is False and msg == get_translator("de")(frame, err=err), msg)


# ── update_container's refusals ─────────────────────────────────────────
def refusal(lang, self_=False, monitor=False):
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(language=lang, debug=False)
    c._debug = lambda *a, **k: None
    c._save_history = lambda *a, **k: None
    c._would_kill_self = lambda n: self_
    c.is_monitor_only = lambda n, labels=None: monitor
    c.get_container_labels = lambda n: {}
    try:
        return c.update_container("web", "nginx:1.26")
    except Exception as e:                          # noqa: BLE001
        return None, f"raised {type(e).__name__}: {e}"


for label, kw, key in (
        ("the running Docksentry container", {"self_": True},
         "upd_refused_self"),
        ("a monitor-only container", {"monitor": True},
         "upd_refused_monitor")):
    off = []
    for lang in LANGS:
        t = get_translator(lang)
        ok, msg = refusal(lang, **kw)
        if ok is not False or str(msg) != t(key) or (
                lang != "en" and str(msg) == en(key)) or t(key) == key:
            off.append(f"{lang}: {str(msg)[:100]!r}")
    check(f"update_container refuses {label} in the instance's language",
          not off, "; ".join(off[:3]))


# ── the renderer's own lines ────────────────────────────────────────────
ENTRY = {"name": "web", "host": None, "source_url": ""}
RENDERED = [
    ("a group member skipped",
     update_result.about(ENTRY, update_result.SKIPPED, "group_aborted",
                         group="media"),
     lambda t: "⏭ " + t("res_skipped", name="`web`", group="media")),
    ("a major bump held",
     update_result.about(ENTRY, update_result.HELD, "major",
                         old="1.0", new="2.0"),
     lambda t: "⏸ " + t("res_major_held", name="`web`", old="1.0",
                        new="2.0")),
    ("a host no longer managed",
     update_result.about(ENTRY, update_result.FAILED, "host_gone",
                         host="nas"),
     lambda t: "❌ " + t("res_host_gone", name="`web`", host="nas")),
    ("a head rollback that kicked its dependents",
     update_result.note("rollback", text="`a`, `b`"),
     lambda t: "🔁 " + t("res_head_rollback", names="`a`, `b`")),
]
for label, r, want in RENDERED:
    off = []
    for lang in LANGS:
        t = get_translator(lang)
        try:
            got = result_render.telegram(r, t)
        except Exception as e:                      # noqa: BLE001
            got = f"raised {type(e).__name__}: {e}"
        if got != want(t) or (lang != "en" and got == want(en)):
            off.append(f"{lang}: {got[:100]!r}")
    check(f"the result line for {label} is in the instance's language",
          not off, "; ".join(off[:3]))
    # Where `r.counted` is None (the rollback note) the right side of the
    # `or` makes this true whatever the line says: the check holds the
    # count only for the kinds that have one.
    check(f"…and still counts as {r.kind}",
          update_result.outcome(result_render.telegram(
              r, get_translator("ja"))) == r.counted or r.counted is None)


# ── the engine's dependents line ────────────────────────────────────────
class DepBackend:
    def inspect(self, dep, fmt=None, timeout=None):
        return R(0, "container:gluetun\n" if dep.startswith("side")
                 else "bridge\n")

    def restart(self, dep, timeout=None):
        return R(0 if dep != "plain-bad" else 1, "",
                 "" if dep != "plain-bad" else "no such container")


class DepChecker:
    backend = DepBackend()

    def _wait_healthy(self, name, wait):
        return ("healthy", "running", "healthy")

    def recreate_dependent(self, name, head):
        return (False, "") if name == "side-bad" else (True, "")


def deps(lang, names):
    eng = UpdateEngine.__new__(UpdateEngine)
    eng.config = types.SimpleNamespace(language=lang)
    with contextlib.redirect_stdout(io.StringIO()):
        return eng._restart_group_dependents("gluetun", names, DepChecker(),
                                             max_wait=1)


off = []
for lang in LANGS:
    t = get_translator(lang)
    want_bad = "\n".join([
        "❌ " + t("eng_deps_failed", head="`gluetun`", n=2),
        f"   • `side-bad`: {t('eng_deps_no_reason')}",
        "   • `plain-bad`: no such container",
        "🔁 " + t("eng_deps_ok", n=1, names="`plain`")])
    want_ok = "🔁 " + t("eng_deps_recreated", head="`gluetun`",
                        names="`side`, `plain`")
    want_restart = "🔁 " + t("eng_deps_restarted", head="`gluetun`",
                             names="`plain`")
    got = (deps(lang, ["side-bad", "plain-bad", "plain"]),
           deps(lang, ["side", "plain"]), deps(lang, ["plain"]))
    if got != (want_bad, want_ok, want_restart) or (
            lang != "en" and got[1] == "🔁 " + en(
                "eng_deps_recreated", head="`gluetun`",
                names="`side`, `plain`")):
        off.append(f"{lang}: {got!r}"[:200])
check("the dependents line under a group update is in the instance's "
      "language, the daemon's words in it unchanged", not off,
      "; ".join(off[:2]))


# ── the weekly report's "rolled back", in every language ───────────────
RB = {"upd_rb_done": 1, "upd_rb_not_started": 0, "upd_rb_none": 0,
      "upd_rb_start_unanswered": 0, "upd_rb_left": 0,
      "upd_rb_rename_unanswered": 0, "upd_rb_other": 0,
      "upd_rb_unknown": 0}
off = []
for lang in LANGS:
    t = get_translator(lang)
    for key, want in RB.items():
        words = t(key, name="web", old="web_old", later=t(LATER))
        for line in (f"{t('upd_recreate_failed', err='x')}{words}",
                     t("upd_health_failed", state="state=running",
                       undo=words) + "\n" + t("upd_last_logs", tail="boom")):
            got = weekly([line])
            if got != want or words == key:
                off.append(f"{lang} {key}: counted {got}")
check("the weekly report counts \"rolled back\" in every language, and "
      "only where the original runs again", not off, "; ".join(off[:4]))
check("…an English row from before still counts",
      weekly(["Health check failed (running, health=unhealthy) — rolled "
              "back\nLast logs:\n```\nboom\n```"]) == 1
      and weekly(["Recreate failed: x — rolled back, but `web` did not "
                  "start again; it needs a hand"]) == 0)


# ── no English sentence left in the update paths ───────────────────────
# Every string literal with two English words in a row, inside the
# functions an update's line is made in, that does not go to the log
# (`_debug`, `print`), into an argv, or through `_t`.
FUNCS = {"_kept_backup", "_unrenamed_words", "_rollback_words",
         "_layer_farewell", "_stop_container", "_stopped_how",
         "recreate_dependent", "update_container", "_update_compose",
         "_verify_running_image", "_update_standalone", "_health_output"}
QUIET = {"_debug", "print", "_t", "run", "stop", "kill", "rm", "get",
         "_mark_inflight", "_keep_inflight", "getattr"}
WORDS = re.compile(r"[A-Za-z]{2,} [A-Za-z]{2,}")


def _english_left(path):
    tree = ast.parse(open(path, encoding="utf-8").read())
    parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
    left = []
    for fn in ast.walk(tree):
        if not (isinstance(fn, ast.FunctionDef) and fn.name in FUNCS):
            continue
        for n in ast.walk(fn):
            if isinstance(n, ast.JoinedStr):
                s = "".join(v.value if isinstance(v, ast.Constant) else "{}"
                            for v in n.values)
            elif isinstance(n, ast.Constant) and isinstance(n.value, str):
                # A tuple is skipped (a list of words to compare with),
                # except the one a `return` hands back: `return False,
                # "sentence"` is exactly the shape of an update's detail
                # line, and the scan used to look past it (replacing
                # `_t("upd_dep_no_image")` by an English literal in
                # `recreate_dependent` stayed green, 974813e).
                _p = parents.get(n)
                _tuple_skipped = (isinstance(_p, ast.Tuple)
                                  and not isinstance(parents.get(_p),
                                                     ast.Return))
                if _tuple_skipped or isinstance(_p, (ast.JoinedStr, ast.Expr,
                                                     ast.Compare)):
                    continue      # part of an f-string; docstring; what
                    #               the CLI answered (`<no value>`)
                s = n.value
            else:
                continue
            if not WORDS.search(s):
                continue
            q, quiet = parents.get(n), False
            while q is not None and q is not fn:
                if isinstance(q, ast.Call):
                    f = q.func
                    name = f.attr if isinstance(f, ast.Attribute) else \
                        getattr(f, "id", "")
                    if name in QUIET:
                        quiet = True
                        break
                q = parents.get(q)
            if not quiet:
                left.append(f"{fn.name}:{n.lineno} {s[:60]!r}")
    return left


_left = _english_left(os.path.join(APP, "update_checker.py"))
check("no English sentence is left as a literal in the update paths of "
      "update_checker.py", not _left,
      f"{len(_left)} left: " + "; ".join(_left[:6]))


# ── -t, and no CLI deprecation line in a message ───────────────────────
def argv_of(b, call):
    seen = []
    b.run = lambda args, timeout=None, **k: seen.append(
        [b.cli_binary] + list(args)) or R()
    call(b)
    return seen[-1] if seen else None


for cls in (container_backend.DockerBackend, container_backend.PodmanBackend):
    b = cls()
    exe = b.cli_binary
    check(f"{cls.__name__}: stop passes -t",
          argv_of(b, lambda b: b.stop("web", time=60))
          == [exe, "stop", "-t", "60", "web"])
    check(f"{cls.__name__}: restart passes -t",
          argv_of(b, lambda b: b.restart("web", time=30))
          == [exe, "restart", "-t", "30", "web"])

_seen = []
lifecycle._run("restart", "plex", None, types.SimpleNamespace(
    run=lambda argv, timeout=None: _seen.append(argv) or R()))
check("/restart passes -t", _seen[:1] == [["restart", "-t", "30", "plex"]],
      repr(_seen))

_seen = []
with contextlib.redirect_stdout(io.StringIO()):
    try:
        single_instance._stop_old(
            types.SimpleNamespace(docker_stop_timeout=60, data_dir=tempfile.gettempdir()),
            lambda argv, timeout=None: _seen.append(list(argv)) or R(),
            "me", "old")
    except Exception as e:                          # noqa: BLE001
        _seen.append(f"raised {type(e).__name__}: {e}")
_stops = [a for a in _seen if isinstance(a, list) and a[:1] == ["stop"]]
check("the single-instance check stops the other one with -t",
      _stops[:1] == [["stop", "-t", "60", "old"]], repr(_seen))

_cli_said = getattr(errfmt, "cli_said", None)
check("cli_said drops the CLI's flag deprecation lines and keeps the rest",
      _cli_said is not None
      and errfmt.clip(_cli_said(EOF_, DEPRECATED)) == errfmt.clip(EOF_)
      and "has been deprecated" not in _cli_said(
          "Flag --kernel-memory has been deprecated, no longer supported\n"
          "Error: boom", "")
      and "Error: boom" in _cli_said(
          "Flag --kernel-memory has been deprecated, no longer supported\n"
          "Error: boom", "")
      and "the flag --time has been deprecated" in _cli_said(
          "Error: the flag --time has been deprecated here", ""))

off = []
for out in (DEPRECATED, "Flag --timeout has been deprecated, use -t\n"):
    for d in (Daemon({"stop": R(1, out, EOF_),
                      ("look", "web"): subprocess.TimeoutExpired(
                          ["docker"], 30)}),
              # the look says it runs, and the stop sent again is dropped
              Daemon({"stop": [R(1, "", EOF_), R(1, out, EOF_)]}),
              Daemon({"stop": R(1, "", "Error: x"),
                      "kill": R(1, out, EOF_)})):
        c = checker_on(d, tempfile.gettempdir(), "en")
        with contextlib.redirect_stdout(io.StringIO()):
            ok, said = c._stop_container("web")
        if ok is not False or "deprecated" in said or "EOF" not in said:
            off.append(repr(said))
check("a stop or kill the link dropped is reported without the CLI's "
      "flag notice", not off, "; ".join(off[:2]))

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'}  {k}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
