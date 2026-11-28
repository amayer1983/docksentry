#!/usr/bin/env python3
"""Every request the V2 list view posts lands on a branch of `do_POST`.

The V2 page (app/static/v2.js) talks to the server through one helper,
`post(path, fields)`, a form-encoded `fetch` with method POST. Its
"Check" button posted `/api/check`, which only `do_GET` answered: the
request went through auth, CSRF and the audit seam and then hit the
404 at the end of `do_POST`. The button re-enabled itself and reloaded
the list, so a click looked like a check that found nothing. T5 (the
Web action matrix) had the row as a known defect: 404 on every set-up.

The Web matrix holds what the server does with `POST /api/check`. This
holds the other half, which no server-side table can see: that the path
the page actually posts is one the server answers. It reads the paths
out of v2.js (the Check button's own handler, and every `post('…')`
call) and sends each through the T5 harness, the real `do_POST` with a
same-origin form body and Basic auth:

  * the Check button's path answers a redirect (not 404, not 403) on
    all three T5 set-ups and starts a check on every host the set-up
    has (`check_all@<host>` in the events);
  * every other path the page posts answers something other than 404.

`--app DIR` runs it against another tree's app/ (that is how it was seen
red before the POST branch existed).
"""

import os
import re
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import test_telegram_dispatch_matrix as m  # noqa: E402  (puts --app on sys.path)
import test_web_action_matrix as w        # noqa: E402

import web_ui                              # noqa: E402

V2_JS = os.path.join(os.path.dirname(os.path.abspath(web_ui.__file__)),
                     "static", "v2.js")

#: The hosts each T5 set-up checks (multi: the dispatch matrix's five).
HOSTS = {"multi": ["local", "nas", "dead", "refused", "flaky"],
         "one": ["local"], "headless": ["local"]}


def _source():
    with open(V2_JS, encoding="utf-8") as f:
        return f.read()


def check_button_path(src):
    """The path the `v2-check` click handler posts, or None."""
    hit = re.search(r"el\('v2-check'\)\.addEventListener\('click',"
                    r"[\s\S]*?post\('([^']+)'", src)
    return hit.group(1) if hit else None


def posted_paths(src):
    return sorted(set(re.findall(r"\bpost\('(/[^']+)'", src)))


def _step(setup, path, *form):
    rec, escapes = w.run_scenario(setup, [w.P(path, *form)])
    return rec["steps"][0], escapes


def checks():
    out = []
    src = _source()
    button = check_button_path(src)
    out.append(("v2.js: the Check button's handler posts a path",
                bool(button), f"no post('…') found in the v2-check handler of "
                              f"{V2_JS}"))
    paths = posted_paths(src)
    out.append(("v2.js: the Check button's path is among the page's posts",
                button in paths, f"button {button!r}, posts {paths!r}"))
    if button:
        for setup in w.SETUPS:
            step, escapes = _step(setup, button)
            http = step.get("http", "")
            out.append((f"[{setup}] POST {button}: answered with a redirect",
                        http.startswith("303 "), f"http {http!r}"))
            events = step.get("events", [])
            want = [f"check_all@{h}" for h in HOSTS[setup]]
            out.append((f"[{setup}] POST {button}: every host is checked",
                        events == want, f"events {events!r}, want {want!r}"))
            out.append((f"[{setup}] POST {button}: nothing escaped the "
                        f"stand-ins", not escapes, f"escapes {escapes!r}"))
    for path in paths:
        if path == button:
            continue
        step, escapes = _step("one", path, ("name", "web"))
        http = step.get("http", "")
        out.append((f"[one] POST {path}: do_POST has a branch for it",
                    bool(http) and not http.startswith("404 "),
                    f"http {http!r}"))
        out.append((f"[one] POST {path}: nothing escaped the stand-ins",
                    not escapes, f"escapes {escapes!r}"))
    return out


def main():
    m._TMP_ROOT = tempfile.mkdtemp(prefix="v2-endpoints-")
    failed = 0
    try:
        for label, ok, detail in checks():
            print(f"  {'PASS' if ok else 'FAIL'}  {label}")
            if not ok:
                print(f"      → {detail}")
                failed += 1
    finally:
        shutil.rmtree(m._TMP_ROOT, ignore_errors=True)
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
