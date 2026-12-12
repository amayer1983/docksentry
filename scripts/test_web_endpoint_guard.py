#!/usr/bin/env python3
"""A container that is only reported is shown as one in the Web UI.

The container that carries Docksentry's connection to its host
(`endpoint_guard`) is reported, never updated: Telegram leaves the update
button off and prints the line under it, Discord and the other channels
carry the line. The Web UI showed the yellow badge and the Update button,
and the click ended in a refusal nobody saw.

What holds:

  * the status table row, the narrow-screen card made from it, the
    container's own page and the V2 list payload carry the line of a
    pending entry that has one, escaped, and offer no Update button for
    it; the V2 client prints the line and no button;
  * a pending entry without the line is shown as before, button and all;
  * the bulk Update bar still takes the container along (the engine
    leaves it out and says so), so nothing here hides it from a selection.

No Docker, no sockets: the handler built the way test_web_update_badge
builds it.
"""
import json
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
sys.path.insert(0, HERE)

import web_ui  # noqa: E402
import web_v2  # noqa: E402
from container_store import host_key  # noqa: E402

MISSING = "/nonexistent/docksentry-test"
checks = {}

LINE = ("🔌 `socket-proxy` carries Docksentry's connection to its Docker "
        "host. Updating it from here would cut that connection, so "
        "Docksentry only reports the update. On that host: "
        "`cd /opt/sp && docker compose pull proxy && docker compose up -d "
        "proxy` <b>x</b>")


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
    def __init__(self): self.updating = {}


CONTAINERS = [
    {"name": "socket-proxy", "image": "tecnativa/docker-socket-proxy:latest",
     "health": "healthy", "labels": {}, "version": "", "short_id": "aaa"},
    {"name": "nginx", "image": "nginx:1.25", "health": "healthy",
     "labels": {}, "version": "", "short_id": "bbb"}]
PENDING = [
    {"name": "socket-proxy", "image": CONTAINERS[0]["image"],
     "host": "local", "endpoint_guard": LINE},
    {"name": "nginx", "image": "nginx:1.25", "host": "local"}]


def _handler(path, view="table"):
    cfg = types.SimpleNamespace(
        language="en", auto_selfupdate=False, ui_mode="advanced",
        debug=False, disk_warn_percent=85, status_view=view,
        pending_file=MISSING, history_file=MISSING, maintenance_file=MISSING,
        docker_hosts="", web_ui=True)
    bot = types.SimpleNamespace(engine=FakeEngine())
    cls = web_ui.create_handler(cfg, FakeChecker(), bot=bot, store=FakeStore())
    h = cls.__new__(cls)
    h.path = path
    h._get_containers = lambda: [dict(c) for c in CONTAINERS]
    h._get_pending = lambda host=None: [dict(u) for u in PENDING]
    return h


def status_html():
    h = _handler("/")
    out = {}
    h._send_html = lambda html, status=200: out.update(html=html)
    h._render_page = lambda content, active=None, wide=None: content
    h._page_status()
    return out.get("html", "")


def update_forms(html):
    """The container names the Update forms of `html` post."""
    import re
    return re.findall(r'action="/api/update" class="inline-form">'
                      r'<input type="hidden" name="name" value="([^"]*)">',
                      html)


html = status_html()
forms = update_forms(html)
checks["table: nginx keeps its Update button"] = "nginx" in forms
checks["table: socket-proxy has none"] = "socket-proxy" not in forms
checks["table: the line is on the page"] = (
    "carries Docksentry&#x27;s connection" in html
    or "carries Docksentry's connection" in html)
checks["table: …in the row and in the narrow-screen card"] = (
    html.count("only reports the update") == 2)
checks["table: …escaped, with the command in code"] = (
    "<b>x</b>" not in html and "&lt;b&gt;x&lt;/b&gt;" in html
    and "<code>cd /opt/sp &amp;&amp; docker compose pull proxy" in html)
checks["table: the line is not shown for nginx"] = (
    html.count("only reports the update") == 2)

# ── the container's own page ─────────────────────────────────────────
src = open(os.path.join(HERE, "test_link_render.py")).read()
ns = {"__name__": "link_render_fixtures",
      "__file__": os.path.join(HERE, "test_link_render.py")}
exec(compile(src.split("# ── Checks ──")[0], "test_link_render.py", "exec"), ns)
_create = web_ui.create_handler
_ENTRY = [None]


def _create_with_pending(*a, **k):
    cls = _create(*a, **k)
    cls._get_pending = lambda self, host=None: [dict(_ENTRY[0])]
    return cls


web_ui.create_handler = _create_with_pending
try:
    _ENTRY[0] = dict(PENDING[0], name="nginx")
    page = ns["render_detail"]()
    _ENTRY[0] = {"name": "nginx", "image": "nginx:latest", "host": "local"}
    page_plain = ns["render_detail"]()
finally:
    web_ui.create_handler = _create
checks["detail page: no Update button for it"] = (
    'action="/api/update"' not in page)
checks["detail page: the line is there"] = "only reports the update" in page
checks["detail page: a plain pending entry keeps its button"] = (
    'action="/api/update"' in page_plain
    and "only reports the update" not in page_plain)

# ── the V2 list ──────────────────────────────────────────────────────
view = {
    "host": "local", "containers": [dict(c) for c in CONTAINERS],
    "pending": [dict(u) for u in PENDING],
    "pending_names": ["socket-proxy", "nginx"],
    "pending_versions": {}, "pending_reported": {"socket-proxy": LINE},
    "updating": {}, "pinned": [], "auto_list": [], "own_name": "docksentry",
    "groups": {}, "notes": {}, "links": {}, "advisories": {},
}
rows = {r["name"]: r for r in web_v2.container_rows([view], host_key)}
checks["V2 rows: socket-proxy carries the line"] = (
    rows["socket-proxy"].get("reported") == LINE
    and rows["socket-proxy"]["update"] is True)
checks["V2 rows: nginx carries none"] = rows["nginx"].get("reported") == ""
v2js = open(os.path.join(HERE, "..", "app", "static", "v2.js")).read()
checks["V2 client: reads the row's line"] = "r.reported" in v2js
# A source pin, not a run: the stand-in DOM cannot press a button. A
# refused Stop or Restart sends the list view to the page that says why.
checks["V2 client: a refused Stop/Restart goes to the page with the "
       "answer"] = ("res.redirected" in v2js
                    and "update=refused" in v2js)


def v2_document():
    import io
    h = _handler("/api/v2/status", view="list")
    h.headers = {"Host": "x"}
    h.wfile = io.BytesIO()
    h._check_auth = lambda: True
    h.send_response = lambda *a, **k: None
    h.send_header = lambda *a, **k: None
    h.end_headers = lambda *a, **k: None
    h.do_GET()
    return json.loads(h.wfile.getvalue().decode("utf-8"))


doc = v2_document()
got = {r["name"]: r.get("reported") for r in doc.get("containers", [])}
checks["V2 route: /api/v2/status carries the line on the row"] = (
    got == {"socket-proxy": LINE, "nginx": ""})


def v2_client_rows(document):
    import shutil
    import subprocess
    import tempfile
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
        lst = out.get("list")
        # gjs present but no list (v2.js threw, or never wrote it) is red,
        # not a skip; only a missing gjs skips.
        return lst if isinstance(lst, str) and not out.get("error") else ""
    except Exception:                                       # noqa: BLE001
        return ""
    finally:
        os.unlink(f.name)


_list = v2_client_rows(doc)
if _list is not None:
    _rows = _list.split('class="v2-row')
    _proxy = next((r for r in _rows if "socket-proxy" in r), "")
    _nginx = next((r for r in _rows if "nginx" in r
                   and "socket-proxy" not in r), "")
    checks["run in gjs: the list builds"] = bool(_list)
    checks["run in gjs: socket-proxy shows the line, no Update button"] = (
        "only reports the update" in _proxy
        and 'data-act="update"' not in _proxy)
    checks["run in gjs: the line is escaped"] = (
        "<b>x</b>" not in _proxy)
    checks["run in gjs: nginx keeps its Update button"] = (
        'data-act="update"' in _nginx)
    # The line is long: in the badge's cell it pushed name and image out
    # of the row and wrapped the badge over three lines. It sits in a
    # cell of its own, under name and image.
    _cell = _proxy.split('<span class="v2-update">')[-1].split(
        'class="v2-more"')[0]
    _before = _proxy.split('<span class="v2-update">')[0]
    checks["run in gjs: the line is not in the badge's cell"] = (
        'class="v2-update"' in _proxy
        and "only reports the update" not in _cell
        and "v2-hint" not in _cell)
    checks["run in gjs: the line has its own cell after the badge's"] = (
        'class="v2-note"' in _proxy
        and _proxy.index("only reports the update")
        > _proxy.index('class="v2-update"'))
    checks["run in gjs: name and image stay in the name cell, alone"] = (
        '<span class="v2-name"><b>socket-proxy</b>' in _proxy
        and "docker-socket-proxy:latest" in _before
        and "only reports" not in _before)
    checks["run in gjs: backticks in the line become <code>"] = (
        "<code>socket-proxy</code>" in _proxy
        and "<code>cd /opt/sp &amp;&amp; docker compose pull proxy"
        in _proxy and "`" not in _proxy)
    checks["run in gjs: the escape holds beside the <code>"] = (
        "&lt;b&gt;x&lt;/b&gt;" in _proxy)

    def v2_panel(document, key):
        import shutil as _sh
        import subprocess as _sp
        import tempfile as _tf
        with _tf.NamedTemporaryFile("w", suffix=".json",
                                    delete=False) as f:
            json.dump(document, f)
        try:
            r = _sp.run(
                [_sh.which("gjs"), os.path.join(HERE, "js_v2_panel_probe.js"),
                 os.path.join(HERE, "..", "app", "static", "v2.js"), f.name,
                 key], capture_output=True, text=True, timeout=60)
            out = json.loads(r.stdout.strip().splitlines()[-1])
            return out.get("sheet") if not out.get("error") else ""
        except Exception:                                   # noqa: BLE001
            return ""
        finally:
            os.unlink(f.name)

    _ppanel = v2_panel(doc, "socket-proxy")
    _npanel = v2_panel(doc, "nginx")
    checks["run in gjs: the panel opens"] = (
        "socket-proxy" in (_ppanel or "") and "nginx" in (_npanel or ""))
    checks["run in gjs: socket-proxy's panel shows the line, no Update "
           "button"] = ("only reports the update" in (_ppanel or "")
                        and 'data-act="update"' not in (_ppanel or ""))
    checks["run in gjs: nginx's panel keeps its Update button"] = (
        'data-act="update"' in (_npanel or ""))

import webprobe as w  # noqa: E402
sys.exit(w.report(checks))
