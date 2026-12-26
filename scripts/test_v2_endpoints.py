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

The bulk bar's Update (WB2) fired one `/api/update` POST per selected
container, all at once, and threw the answers away: on a free lock the
first claimed it and every other one was queued behind it as a run of
its own; on a held lock each got its own place and nobody saw a banner,
because the V2 page renders none. So:

  * the bulk Update branch of the click handler posts once, to the
    path `/api/bulk` with `action: 'update'` and the selection joined
    with commas (what the server's bulk branch splits), comes before
    the generic per-key bulk loop, and goes to the URL the answer was
    redirected to;
  * that request, with three pending keys and the update lock held,
    is answered with `?update=queued&n=3` and queues all three, on all
    three set-ups;
  * the V2 page at that URL shows the queued banner once, with the
    count, and without the query it shows none.

`--app DIR` runs it against another tree's app/ (that is how it was seen
red before the POST branch existed, and the bulk checks before WB2).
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


def do_post_routes():
    """The paths web_ui's do_POST compares `path` with — read off its
    code, so it does not share a regex with the reading of v2.js."""
    import ast
    with open(web_ui.__file__, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    routes = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "do_POST":
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Compare)
                        and isinstance(sub.left, ast.Name)
                        and sub.left.id == "path" and len(sub.ops) == 1
                        and isinstance(sub.ops[0], ast.Eq)
                        and isinstance(sub.comparators[0], ast.Constant)):
                    routes.add(sub.comparators[0].value)
    return routes


def posted_paths(src):
    return sorted(set(re.findall(r"\bpost\('(/[^']+)'", src)))


def bulk_update_branch(src):
    """The click handler's branch for the bulk bar's Update, or None:
    from `a === 'bulk-update'` up to its first `return;`."""
    start = src.find("a === 'bulk-update'")
    if start < 0:
        return None
    end = src.find("return;", start)
    return src[start:end if end > 0 else len(src)]


def bulk_update_request(branch):
    """(path, fields source) of the one `post(…)` in the branch."""
    hit = re.search(r"post\('([^']+)',\s*\{([\s\S]*?)\}\)", branch or "")
    return (hit.group(1), hit.group(2)) if hit else (None, "")


#: Pending on the local host of every set-up after the two add_pending
#: steps below (web is seeded), in the order the page would send them.
BULK_KEYS = ("web", "db", "webdav")


def _bulk_steps(path):
    return [("add_pending", "db", "postgres:16", "local"),
            ("add_pending", "webdav", "bytemark/webdav:2.4", "local"),
            ("lock",),
            w.P(path, ("action", "update"), ("names", ",".join(BULK_KEYS)))]


def _raw_last(setup, steps):
    """run_scenario, plus the last response's bytes as text: the table
    shortens a long body to a hash, and a page is long."""
    seen = []
    real = w.Row.response

    def keep(row, raw):
        seen.append(raw)
        return real(row, raw)
    w.Row.response = keep
    try:
        rec, escapes = w.run_scenario(setup, steps)
    finally:
        w.Row.response = real
    raw = seen[-1] if seen else None
    return rec, escapes, (raw or b"").decode("utf-8", "replace")


def bulk_checks(src):
    out = []
    branch = bulk_update_branch(src)
    out.append(("v2.js: the bulk Update has a branch of its own",
                branch is not None,
                "no `a === 'bulk-update'` in the click handler"))
    generic = src.find("a.indexOf('bulk-') === 0")
    out.append(("v2.js: …ahead of the per-key bulk loop",
                branch is not None and 0 <= src.find(branch) < generic,
                f"branch at {src.find(branch) if branch else None}, "
                f"loop at {generic}"))
    n_posts = len(re.findall(r"\bpost\(", branch or ""))
    out.append(("v2.js: …which posts once", n_posts == 1,
                f"{n_posts} post( calls in {branch!r}"))
    path, fields = bulk_update_request(branch)
    out.append(("v2.js: …to /api/bulk", path == "/api/bulk",
                f"posts {path!r}"))
    out.append(("v2.js: …with action=update",
                re.search(r"\baction:\s*'update'", fields) is not None,
                f"fields {fields!r}"))
    out.append(("v2.js: …and the selection joined with commas",
                re.search(r"\bnames:\s*Array\.from\(S\.selected\)"
                          r"\.join\(','\)", fields) is not None,
                f"fields {fields!r}"))
    out.append(("v2.js: …and goes to the URL the answer was redirected to",
                re.search(r"if \(r\.redirected\)\s*\{\s*location\.href = "
                          r"r\.url;", branch or "") is not None,
                f"branch {branch!r}"))
    # The server half, driven with what the page sends (or with the
    # path it should send, so this half is measured on its own).
    path = path or "/api/bulk"
    for setup in w.SETUPS:
        # With several hosts the answer names the host (D12).
        want = "/?update=queued&n=3" + ("&host=local" if setup == "multi"
                                        else "")
        rec, escapes = w.run_scenario(setup, _bulk_steps(path))
        http = rec["steps"][-1].get("http", "")
        out.append((f"[{setup}] bulk Update of 3, lock held: one answer, "
                    f"all three queued", http == f"303 | Location: {want}",
                    f"http {http!r}"))
        queued = rec["state"].get("queued")
        out.append((f"[{setup}] …and the queue holds the three",
                    sorted(queued or []) == sorted(BULK_KEYS),
                    f"queued {queued!r}"))
        out.append((f"[{setup}] …nothing escaped the stand-ins",
                    not escapes, f"escapes {escapes!r}"))
    import i18n
    t = i18n.get_translator("en")
    title = t("web_update_queued_title")
    text = t("web_update_queued_many", count=3)
    for setup in w.SETUPS:
        for url, n in ((want, 1), ("/", 0)):
            rec, escapes, http = _raw_last(setup, [
                ("lock",), ("config", "web_setup_done", True),
                ("config", "status_view", "list"), w.G(url)])
            out.append((f"[{setup}] the V2 page at {url}: the list view",
                        'id="v2"' in http, f"http {http[:200]!r}"))
            out.append((f"[{setup}] …shows the queued banner {n}x",
                        http.count(title) == n
                        and http.count(text) == n,
                        f"title {http.count(title)}x, text "
                        f"{http.count(text)}x"))
            out.append((f"[{setup}] …nothing escaped the stand-ins",
                        not escapes, f"escapes {escapes!r}"))
    return out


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
    # Not "among the page's posts": that was the same regex as the one
    # above and could not fail on its own (review of WB1). do_POST's own
    # comparisons are a second, independent reading.
    routes = do_post_routes()
    out.append(("v2.js: the Check button's path is a route do_POST names",
                button in routes, f"button {button!r}, routes "
                                  f"{sorted(routes)!r}"))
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
    return out + bulk_checks(src)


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
