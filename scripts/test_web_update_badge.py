#!/usr/bin/env python3
"""The yellow "update" badge names the version it is about (F-01, #2).

@LeeNX asked for the badge to say where the update goes. The pending
entry already carries `new_version` (the remote image's OCI version
label, when it has one), so this is rendering only.

What holds:

  * a pending container whose entry names a version reads "update to
    <version>" in the classic table row, in the narrow-screen card made
    from the same row, in the V2 list payload and on the container's own
    page; one without a version keeps the plain "update";
  * the version is escaped, and a very long one is cut;
  * a running update still says "updating to …", not this;
  * the key exists in all 16 languages, with its `{version}`.

No Docker, no sockets: the Web UI handler built the way
test_updating_label.py and test_link_render.py build it.
"""
import json
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
sys.path.insert(0, HERE)

import i18n  # noqa: E402
import web_ui  # noqa: E402
import web_v2  # noqa: E402
from container_store import host_key  # noqa: E402

MISSING = "/nonexistent/docksentry-test"
LANG_DIR = os.path.join(HERE, "..", "app", "lang")
checks = {}


class FakeStore:
    def get_pinned(self): return []
    def get_autoupdate(self): return []
    def get_ask_before_major(self): return []
    def get_groups(self): return {}
    def get_notes(self): return {}
    def get_links(self): return {}
    def get_pending_major(self): return {}
    def is_protect_stop(self, name): return False
    def is_trust_running(self, name): return False
    def get_cooldown(self, name): return 0


class FakeChecker:
    def _own_container_name(self): return "docksentry"
    def get_disk_usage(self): return 42.0, 1, 2
    def read_advisories(self): return {}


class FakeEngine:
    def __init__(self, updating): self.updating = dict(updating)


def render_status(pending, updating=None, language="en", view="table"):
    cfg = types.SimpleNamespace(
        language=language, auto_selfupdate=False, ui_mode="advanced",
        debug=False, disk_warn_percent=85, status_view=view,
        pending_file=MISSING, history_file=MISSING, maintenance_file=MISSING)
    bot = types.SimpleNamespace(engine=FakeEngine(updating or {}))
    cls = web_ui.create_handler(cfg, FakeChecker(), bot=bot, store=FakeStore())
    h = cls.__new__(cls)
    h.path = "/"
    out = {}
    h._send_html = lambda html, status=200: out.update(html=html)
    h._render_page = lambda content, active=None, wide=None: content
    h._get_containers = lambda: [
        {"name": "nginx", "image": "nginx:1.25", "health": "healthy",
         "labels": {}, "version": "", "short_id": "abc123456789"}]
    h._get_pending = lambda host=None: list(pending)
    h._page_status()
    return out.get("html", "")


def entry(version=None):
    e = {"name": "nginx", "image": "nginx:1.25", "host": "local"}
    if version is not None:
        e["new_version"] = version
    return e


t = i18n.get_translator("en")
plain = t("web_badge_update")
with_v = render_status([entry("1.26.1")])
without = render_status([entry()])
empty = render_status([entry("")])

checks["table row: names the target version"] = (
    ">update to 1.26.1</span>" in with_v)
checks["…once for the row and once for the narrow-screen card"] = (
    with_v.count(">update to 1.26.1</span>") == 2)
checks["no version in the entry: the plain badge"] = (
    f">{plain}</span>" in without and "update to" not in without)
checks["an empty version: the plain badge, no blank"] = (
    f">{plain}</span>" in empty and "update to" not in empty)
checks["a running update still says updating, not this"] = (
    "update to" not in render_status([entry("1.26.1")], {"nginx": "1.26.1"})
    and "updating to 1.26.1" in render_status(
        [entry("1.26.1")], {"nginx": "1.26.1"}))
evil = render_status([entry("<b>x</b>&\"")])
checks["the version is escaped"] = (
    "<b>x</b>" not in evil and "&lt;b&gt;x&lt;/b&gt;" in evil)
long_v = render_status([entry("1." + "9" * 60)])
checks["a very long version is cut"] = (
    "9" * 40 not in long_v and "…</span>" in long_v)
de = render_status([entry("1.26.1")], language="de")
checks["the wording follows the language"] = (
    ">Update auf 1.26.1</span>" in de)
_de = i18n.get_translator("de")
checks["German: the legend and the button say the same word"] = (
    _de("web_update") == _de("web_bulk_update") == "Aktualisieren")
checks["German: the badges are capitalised like 'Update verfügbar'"] = (
    _de("web_badge_update")[:1] == "U"
    and _de("web_badge_update_to")[:1] == "U"
    and _de("web_check_one_found", name="x") == "x: Update verfügbar")

# ── the V2 list ──────────────────────────────────────────────────────
view = {
    "host": "local",
    "containers": [{"name": "nginx", "image": "nginx:1.25",
                    "health": "healthy", "labels": {}}],
    "pending_names": ["nginx"], "pending_versions": {"nginx": "1.26.1"},
    "updating": {}, "pinned": [], "auto_list": [], "own_name": "docksentry",
    "groups": {}, "notes": {}, "links": {}, "advisories": {},
}
def v2row(v, *labellers):
    try:
        return web_v2.container_rows([v], host_key, *labellers)[0]
    except (TypeError, AttributeError):
        return {}          # the old code: no such parameter / helper


row = v2row(view, None, lambda v: web_ui._update_label(t, v))
checks["V2: the row carries 'update to 1.26.1'"] = (
    row.get("update_label") == "update to 1.26.1" and row.get("update") is True)
row = v2row(dict(view, pending_versions={"nginx": ""}), None,
            lambda v: web_ui._update_label(t, v))
checks["V2: no version, no label (the client keeps its own words)"] = (
    row.get("update_label") == "")
row = v2row(view)
checks["V2: called without a labeller, nothing changes"] = (
    row.get("update_label") == "")
def v2_document(pending):
    """/api/v2/status as the page polls it."""
    import io
    cfg = types.SimpleNamespace(
        language="en", auto_selfupdate=False, ui_mode="advanced",
        debug=False, disk_warn_percent=85, status_view="list",
        pending_file=MISSING, history_file=MISSING, maintenance_file=MISSING,
        docker_hosts="", web_ui=True)
    bot = types.SimpleNamespace(engine=FakeEngine({}))
    cls = web_ui.create_handler(cfg, FakeChecker(), bot=bot, store=FakeStore())
    h = cls.__new__(cls)
    h.path = "/api/v2/status"
    h.headers = {"Host": "x"}
    h.wfile = io.BytesIO()
    h._check_auth = lambda: True
    h.send_response = lambda *a, **k: None
    h.send_header = lambda *a, **k: None
    h.end_headers = lambda *a, **k: None
    h._get_containers = lambda: [
        {"name": "nginx", "image": "nginx:1.25", "health": "healthy",
         "labels": {}, "version": "", "short_id": "abc123456789"}]
    h._get_pending = lambda host=None: list(pending)
    h.do_GET()
    return json.loads(h.wfile.getvalue().decode("utf-8"))


doc = v2_document([entry("1.26.1")])
checks["V2 route: /api/v2/status words 'update to 1.26.1' on the row"] = (
    [r.get("update_label") for r in doc.get("containers", [])]
    == ["update to 1.26.1"])
doc = v2_document([entry()])
checks["V2 route: no version in the entry, no label"] = (
    [r.get("update_label") for r in doc.get("containers", [])] == [""])
v2js = open(os.path.join(HERE, "..", "app", "static", "v2.js")).read()
checks["V2: the client prints the server's label on the update row"] = (
    "esc(r.update_label || L.pending)" in v2js)


#: Why the last probe gave no list ("" when it did). A missing gjs is the
#: only silent skip; a probe that ran and said nothing is a red check.
_gjs_problem = ""


def v2_client_rows(document):
    """The list's HTML as the real v2.js builds it from `document`, run in
    gjs against a stand-in DOM. None where there is no gjs; "" with
    `_gjs_problem` set where gjs ran and v2.js gave no list."""
    global _gjs_problem
    import shutil
    import subprocess
    import tempfile
    _gjs_problem = ""
    gjs = shutil.which("gjs")
    if not gjs:
        return None
    with tempfile.NamedTemporaryFile("w", suffix=".json",
                                     delete=False) as f:
        json.dump(document, f)
    try:
        r = subprocess.run(
            [gjs, os.path.join(HERE, "js_v2_rows_probe.js"),
             os.path.join(HERE, "..", "app", "static", "v2.js"), f.name],
            capture_output=True, text=True, timeout=60)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        if out.get("error") or not isinstance(out.get("list"), str):
            _gjs_problem = str(out.get("error") or "no 'list' in output")
            return ""
        return out["list"]
    except Exception as e:                                  # noqa: BLE001
        _gjs_problem = f"{type(e).__name__}: {e}"[:200]
        return ""
    finally:
        os.unlink(f.name)


_with = v2_client_rows(v2_document([entry("1.26.1")]))
_held = dict(entry("0.3.0"), endpoint_guard="`nginx` carries the connection. "
             "On that host: `docker compose pull nginx`")
_held_list = v2_client_rows(v2_document([_held]))
_p1 = _gjs_problem
_without = v2_client_rows(v2_document([entry()]))
_p2 = _gjs_problem
if _with is not None:
    checks["run in gjs: v2.js builds the list without throwing"] = (
        not _p1 and not _p2)
    checks["run in gjs: the list shows 'update to 1.26.1' on the row"] = (
        '<span class="v2-pending">update to 1.26.1</span>' in _with)
    _cell = (_held_list or "").split('<span class="v2-update">')[-1].split(
        'class="v2-more"')[0]
    checks["run in gjs: a held-back row keeps its badge alone in the cell"] = (
        _cell.startswith('<span class="v2-pending">update to 0.3.0</span>')
        and "carries the connection" not in _cell)
    checks["run in gjs: the held-back line has `code` as <code>"] = (
        "<code>docker compose pull nginx</code>" in (_held_list or "")
        and "`" not in (_held_list or ""))
    checks["run in gjs: with no version the row keeps the client's words"] = (
        '<span class="v2-pending">update available</span>' in (_without or "")
        and "update to" not in (_without or ""))

# ── the container's own page ─────────────────────────────────────────
src = open(os.path.join(HERE, "test_link_render.py")).read()
ns = {"__name__": "link_render_fixtures", "__file__":
      os.path.join(HERE, "test_link_render.py")}
exec(compile(src.split("# ── Checks ──")[0], "test_link_render.py", "exec"), ns)
_create = web_ui.create_handler


def _create_with_pending(*a, **k):
    cls = _create(*a, **k)
    cls._get_pending = lambda self, host=None: [entry(PENDING_V[0])]
    return cls


PENDING_V = ["2.0.1"]
web_ui.create_handler = _create_with_pending
try:
    page = ns["render_detail"]()
    PENDING_V[0] = None
    page_plain = ns["render_detail"]()
finally:
    web_ui.create_handler = _create
checks["detail page: the badge names the version"] = (
    '<span class="badge badge-yellow">update to 2.0.1</span>' in page)
checks["detail page: no version, the plain badge"] = (
    f'<span class="badge badge-yellow">{plain}</span>' in page_plain)

# ── the wording comes from app/lang/ ─────────────────────────────────
bad = []
for fn in sorted(os.listdir(LANG_DIR)):
    if fn.endswith(".json"):
        with open(os.path.join(LANG_DIR, fn), encoding="utf-8") as f:
            v = json.load(f).get("web_badge_update_to", "")
        if "{version}" not in v:
            bad.append(fn)
checks["all 16 languages carry web_badge_update_to with {version}"] = (
    not bad and len([f for f in os.listdir(LANG_DIR)
                     if f.endswith(".json")]) == 16)

import webprobe as w  # noqa: E402
sys.exit(w.report(checks))
