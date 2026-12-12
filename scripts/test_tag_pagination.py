#!/usr/bin/env python3
"""Registry tag pagination (diun#43, #518, #653).

The tag list feeds the major-bump gate. Registries hand out the OLDEST tags
first, so reading only the first page truncates at exactly the end that
matters: `ghcr.io/home-assistant/home-assistant` returned 100 tags, all
from 2021, whose highest parseable version was 2021.7.1 while the project
was on 2026.7.4. Every major decision there was made against a four-year-old
view. Docker Hub answers with everything, which is why "the first page is
enough in practice" held for so long and was wrong everywhere else.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from update_checker import UpdateChecker


class _H:
    def __init__(self, link=None):
        self._link = link

    def get(self, key):
        return self._link if key == "Link" else None


def main():
    checks = {}
    nxt = UpdateChecker._next_tag_page

    # Registries send a PATH, not a URL, so it has to be joined onto the
    # host we asked — verbatim shape from GHCR.
    h = _H('</v2/home-assistant/home-assistant/tags/list?last=2021.8.0&n=100>; rel="next"')
    checks["a path is joined onto the host"] = nxt(h, "ghcr.io") == (
        "https://ghcr.io/v2/home-assistant/home-assistant/tags/list?last=2021.8.0&n=100")

    checks["no header, no next page"] = nxt(_H(None), "ghcr.io") is None
    checks["no rel=next, no next page"] = nxt(
        _H('</v2/x/tags/list>; rel="prev"'), "ghcr.io") is None
    # An odd Link header must END pagination, never send the crawl
    # somewhere else — a registry is not a redirector.
    checks["a malformed header stops rather than guesses"] = nxt(
        _H('rel="next"'), "ghcr.io") is None
    checks["a relative path without a slash is refused"] = nxt(
        _H('<v2/x>; rel="next"'), "ghcr.io") is None
    # An absolute URL is only followed if it stays on the same host.
    checks["same-host absolute url is followed"] = nxt(
        _H('<https://ghcr.io/v2/x/tags/list?last=a>; rel="next"'),
        "ghcr.io") == "https://ghcr.io/v2/x/tags/list?last=a"
    checks["a cross-host absolute url is refused"] = nxt(
        _H('<https://evil.example.com/v2/x>; rel="next"'), "ghcr.io") is None
    # Headers without a .get (None was passed) must not raise.
    checks["a missing header object is safe"] = nxt(None, "ghcr.io") is None

    # The crawl is bounded, and the cache exists — a compose stack with
    # five containers from one image must not walk 44 pages five times.
    import srcslice
    src = srcslice.method_source(UpdateChecker, "_list_remote_tags")
    checks["the crawl is bounded"] = src is not None and "pages < 60" in src
    checks["a repeated url breaks the loop"] = (
        src is not None and "seen_urls" in src)
    checks["results are cached per run"] = (
        src is not None and "_tag_list_cache" in src)
    # A failed continuation must keep the pages already fetched rather
    # than throwing the first one away too.
    checks["a failed page keeps what was fetched"] = (
        src is not None and "pagination stopped" in src)

    # ── the crawl itself, run ────────────────────────────────────
    # Everything above reads the source or tests the helper. A crawl that
    # never follows the link (`_next_tag_page(...)` replaced by `None`,
    # rolled back by hand on 974813e) kept this file green and brought
    # back the home-assistant truncation. So drive `_list_remote_tags`
    # over a stand-in registry: urlopen is the only thing replaced.
    import json
    import types
    import urllib.error
    import urllib.request
    import update_checker as uc

    class Resp:
        def __init__(self, body, link=None):
            self._b = json.dumps(body).encode()
            self.headers = _H(link)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self._b

    def make_checker():
        c = UpdateChecker.__new__(UpdateChecker)
        c.config = types.SimpleNamespace(
            insecure_registries=[], registry_mirrors={}, debug=False)
        return c

    def crawl(handler, repo="o/r", checker=None):
        seen = []

        def fake(req, timeout=None):
            seen.append((req.full_url, req.get_header("Authorization")))
            return handler(req)

        real = uc.urllib.request.urlopen
        uc.urllib.request.urlopen = fake
        try:
            c = checker or make_checker()
            return c._list_remote_tags("ghcr.io", repo), seen, c
        finally:
            uc.urllib.request.urlopen = real

    base = "https://ghcr.io/v2/o/r/tags/list"

    def three_pages(req):
        u = req.full_url
        if u == base:
            return Resp({"tags": ["2021.1", "2021.2"]},
                        '</v2/o/r/tags/list?last=2021.2&n=2>; rel="next"')
        if "last=2021.2" in u:
            return Resp({"tags": ["2023.1"]},
                        '</v2/o/r/tags/list?last=2023.1&n=2>; rel="next"')
        return Resp({"tags": ["2026.7.4"]})

    tags, seen, chk = crawl(three_pages)
    checks["the crawl follows the Link header to the last page"] = (
        tags == ["2021.1", "2021.2", "2023.1", "2026.7.4"] and len(seen) == 3)
    again = []
    real_open = uc.urllib.request.urlopen
    uc.urllib.request.urlopen = lambda *a, **k: again.append(a) or None
    try:
        cached = chk._list_remote_tags("ghcr.io", "o/r")
    finally:
        uc.urllib.request.urlopen = real_open
    checks["a second ask in the same run is answered from the cache"] = (
        cached == tags and again == [])

    def looping(req):
        return Resp({"tags": ["a"]}, '</v2/o/r/tags/list?last=a>; rel="next"')

    tags, seen, _ = crawl(looping)
    checks["a registry that points back at itself ends the crawl"] = (
        len(seen) == 2 and tags == ["a", "a"])

    counter = {"n": 0}

    def endless(req):
        counter["n"] += 1
        return Resp({"tags": [str(counter["n"])]},
                    f'</v2/o/r/tags/list?last={counter["n"]}>; rel="next"')

    tags, seen, _ = crawl(endless)
    checks["a registry that never stops is cut at 60 pages after the first"] = (
        len(seen) == 61)

    def breaks_on_two(req):
        if "last=" in req.full_url:
            raise urllib.error.URLError("reset")
        return Resp({"tags": ["x", "y"]},
                    '</v2/o/r/tags/list?last=y>; rel="next"')

    tags, _, _ = crawl(breaks_on_two)
    checks["a page that fails keeps the tags already read"] = tags == ["x", "y"]

    def with_auth(req):
        if req.get_header("Authorization") != "Bearer T":
            raise urllib.error.HTTPError(
                req.full_url, 401, "Unauthorized",
                {"WWW-Authenticate": 'Bearer realm="r"'}, None)
        if "last=" in req.full_url:
            return Resp({"tags": ["b"]})
        return Resp({"tags": ["a"]}, '</v2/o/r/tags/list?last=a>; rel="next"')

    c = make_checker()
    c._negotiate_token = lambda *a, **k: "Bearer T"
    tags, seen, _ = crawl(with_auth, checker=c)
    checks["the token from the 401 goes along to the later pages"] = (
        tags == ["a", "b"] and seen[-1][1] == "Bearer T")

    failed = [k for k, v in checks.items() if not v]
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'} {k}")
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
