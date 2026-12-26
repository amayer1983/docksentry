#!/usr/bin/env python3
"""Clicking Update in the Web UI says what happened.

The button POSTs to `/api/update`, which started a thread and redirected
to `/`. Everything the worker could report arrives long after that
redirect has gone — and what it does report goes to Telegram:

    if not engine.claim_update():
        if bot.enabled:
            bot.send_message(bot.t("update_already_running"))
        return

So on an install without Telegram — which the Web UI exists to serve —
a click during another update was answered with a 302 back to the same
page and nothing else. Same for a container that had dropped out of the
pending list: `if not targets: return`, silently. The user saw a page
that looked exactly as it had a moment earlier and no way to tell
whether anything had happened (audit, 07.11.2026).

The redirect now carries the answer and the status page renders it.

Since Q14 the handler does not look at the lock and guess any more: it
asks the engine's `claim_or_queue_many` once. A free lock is claimed for
the worker, which gives it back when it is done (`/?update=started`); a
held one queues the key, and the page says where it went
(`/?update=queued&pos=N`, `already_queued`, `same_running`,
`queue_full`). Until then a click during another update was answered
"not started, try again" and thrown away. The engine here is a real one
with a real queue, not a stand-in.

Driven against the real handler — what matters is where it redirects to
and whether a worker thread was started at all.
"""

import json
import os
import sys
import tempfile
import threading
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import web_ui  # noqa: E402
from update_engine import HostLocks, UpdateEngine  # noqa: E402

checks = {}


def _engine(per_host=False):
    """A real UpdateEngine with the lock and queue fields only, as in the
    Q0 fixtures: what the handler gets is the engine's own answer. With
    `per_host` the lock knows its hosts (a claim on one host leaves the
    others free); the plain lock is every host at once."""
    eng = UpdateEngine.__new__(UpdateEngine)
    eng._update_lock = (HostLocks() if per_host else threading.Lock())
    eng._queued_selfupdate = None
    eng._swap_in_flight = False
    eng._update_queue = []
    eng._update_queue_lock = threading.Lock()
    eng._queued_at = {}
    eng._updating = {}
    # No groups: a queued selection keeps the order it was asked in.
    eng.store = types.SimpleNamespace(get_groups=lambda: {})
    return eng


def _queued(engine):
    return [k for k, _w in engine.queued_updates()]


def _let_go(engine):
    """Give back whatever is held without starting a drainer: the queue
    is what the checks look at afterwards."""
    if engine._update_lock.locked():
        engine._update_lock.release()


_TMP = tempfile.mkdtemp(prefix="web-update-feedback-")


#: For `_pending_file`: no file at all.
_NO_FILE = object()


def _pending_file(entries):
    """A pending file holding `entries`, or (a string) those bytes, or —
    for `_NO_FILE` — the path of one that does not exist."""
    path = os.path.join(_TMP, f"pending-{len(os.listdir(_TMP))}.json")
    if entries is _NO_FILE:
        return path + ".missing"
    with open(path, "w", encoding="utf-8") as f:
        if isinstance(entries, str):
            f.write(entries)
        else:
            json.dump(entries, f)
    return path


#: What the page offered an Update button for: both local containers
#: the checks below click are pending.
_PENDING = [{"name": "db", "image": "postgres:16", "host": "local"},
            {"name": "web", "image": "nginx:1.25"}]


def _post_update(name="db", engine=None, thread_fails=False, pending=None,
                 hosts=None, bulk=False):
    """POST /api/update on `engine`; returns (redirect target, threads
    started). A started thread is recorded, not run. `pending` is what
    the pending file holds (default `_PENDING`)."""
    started = []
    engine = engine if engine is not None else _engine()
    bot = types.SimpleNamespace(
        t=None, enabled=False, engine=engine,
        _run_queued_selfupdate=lambda: None)
    handler_cls = web_ui.create_handler(
        types.SimpleNamespace(
            web_password="", web_username="", language="en",
            # Set up without a password; a first run asks every change
            # for the setup code (test_setup_code_gate).
            web_auth_disabled=True,
            pending_file=_pending_file(
                _PENDING if pending is None else pending)),
        checker=None, bot=bot, store=None, hosts=hosts)
    h = handler_cls.__new__(handler_cls)
    h.path = "/api/bulk" if bulk else "/api/update"
    body = (f"action=update&names={name}" if bulk else f"name={name}").encode()
    h.headers = {"Content-Length": str(len(body)), "Host": "x",
                 "Origin": "http://x"}
    h.client_address = ("127.0.0.1", 0)
    h.rfile = types.SimpleNamespace(read=lambda n: body)
    h._session_user = lambda: "admin"
    h._check_csrf = lambda: True
    h._audit = lambda *a, **k: None
    seen = {}
    h._send_redirect = lambda loc: seen.setdefault("to", loc)
    h._send_auth_required = lambda p="": seen.setdefault("to", "auth-required")

    real_thread = web_ui.threading.Thread

    class _Thread:
        def __init__(self, target=None, args=(), **kw):
            self._target, self._args = target, args

        def start(self):
            if thread_fails:
                raise RuntimeError("can't start new thread")
            started.append(self._args[0] if self._args else None)

    web_ui.threading.Thread = _Thread
    try:
        h.do_POST()
    except RuntimeError as e:
        seen.setdefault("to", f"raised {e}")
    finally:
        web_ui.threading.Thread = real_thread
    return seen.get("to", "nothing"), started


# ── the happy path still works ───────────────────────────────────────
# First, because everything below is about NOT starting work, and a
# handler that never starts anything would satisfy all of it.
_eng = _engine()
_to, _started = _post_update(engine=_eng)
checks["a free lock starts the update"] = _started == ["db"]
checks["…and the page is told it started"] = _to == "/?update=started"
# The claim is the handler's and goes to the worker with the thread: the
# worker gives it back when it is done (it is recorded here, not run).
checks["…with the claim taken for the worker"] = _eng.update_claimed
checks["…and nothing queued"] = _queued(_eng) == []
_let_go(_eng)

# A thread that cannot start must not strand the claim it was given.
_eng = _engine()
_to, _started = _post_update(engine=_eng, thread_fails=True)
checks["a worker that cannot start gives the claim back"] = (
    not _eng.update_claimed and _started == [])

# ── a busy lock queues the click instead of throwing it away (Q14) ────
_eng = _engine()
assert _eng.claim_update(), "the fresh engine's lock was taken"
_to, _started = _post_update(engine=_eng)
checks["a held lock does not start a second update"] = _started == []
checks["…the click is queued, with its place"] = (
    _to == "/?update=queued&pos=1" and _queued(_eng) == ["db"])
checks["…and the holder's claim is left alone"] = _eng.update_claimed

# The same click again while it waits: it keeps its one place.
_to, _started = _post_update(engine=_eng)
checks["clicking it again says it already waits"] = (
    _to.startswith("/?update=already_queued&since=")
    and _queued(_eng) == ["db"] and _started == [])

# A second container behind it gets the next place.
_to, _started = _post_update(name="web", engine=_eng)
checks["the next container is queued behind it"] = (
    _to == "/?update=queued&pos=2" and _queued(_eng) == ["db", "web"])
_let_go(_eng)

# A lock taken by hand, not through the door, is just as busy.
_eng = _engine()
_eng._update_lock.acquire()
_to, _started = _post_update(engine=_eng)
checks["a lock held without the door queues too"] = (
    _to == "/?update=queued&pos=1" and _started == [])
_let_go(_eng)

# The container that is being updated right now is not a second job.
_eng = _engine()
_eng.claim_update()
_eng._updating["db"] = "1.2"
_to, _started = _post_update(engine=_eng)
checks["clicking the container that is updating queues nothing"] = (
    _to == "/?update=same_running" and _queued(_eng) == [] and _started == [])
_let_go(_eng)

# A full queue is said, and nothing goes on it.
_eng = _engine()
_eng.claim_update()
_full = [f"c{i}" for i in range(UpdateEngine.UPDATE_QUEUE_MAX)]
_eng.enqueue_updates(_full)
_to, _started = _post_update(engine=_eng)
checks["a full queue is reported, with its size"] = (
    _to == f"/?update=queue_full&max={UpdateEngine.UPDATE_QUEUE_MAX}"
    and _queued(_eng) == _full and _started == [])
_let_go(_eng)

_eng = _engine()
_to, _started = _post_update(name="", engine=_eng)
checks["an empty container name starts nothing"] = _started == []
checks["…and says so rather than redirecting blank"] = _to == "/?update=gone"
checks["…and takes no claim"] = not _eng.update_claimed

# ── nothing pending is said before anything is claimed (Q14b) ─────────
# Until Q14b the click was answered "started" and the worker then found
# nothing and returned without a word; a busy lock queued it for the
# drainer to call "already updated" later.
_eng = _engine()
_to, _started = _post_update(name="cache", engine=_eng)
checks["a container that is no longer pending is told so"] = (
    _to == "/?update=gone" and _started == [])
checks["…and takes no claim for it"] = not _eng.update_claimed
_eng = _engine()
_eng.claim_update()
_to, _started = _post_update(name="cache", engine=_eng)
checks["…nor goes on the queue behind a held lock"] = (
    _to == "/?update=gone" and _queued(_eng) == [] and _started == [])
_let_go(_eng)
# Another host's entry of the same name is not this one's.
_eng = _engine()
_to, _started = _post_update(name="db", engine=_eng, pending=[
    {"name": "db", "image": "postgres:16", "host": "nas"}])
checks["another host's entry of that name does not count"] = (
    _to == "/?update=gone" and _started == [] and not _eng.update_claimed)
# An unreadable file is not "updated already, or refreshed": it is the
# file, and the page says that (review of Q14b). No file at all is what
# an update that took the last entry can leave behind, so that stays
# `gone`.
_eng = _engine()
_to, _started = _post_update(name="db", engine=_eng, pending='[{"name"')
checks["an unreadable pending file is told as unreadable"] = (
    _to == "/?update=pending_unreadable" and _started == []
    and not _eng.update_claimed)
_eng = _engine()
_eng.claim_update()
_to, _started = _post_update(name="db", engine=_eng, pending='[{"name"')
checks["…and queues nothing behind a held lock"] = (
    _to == "/?update=pending_unreadable" and _queued(_eng) == []
    and _started == [])
_let_go(_eng)
_eng = _engine()
_to, _started = _post_update(name="db", engine=_eng, pending=_NO_FILE)
checks["no pending file at all is nothing to update"] = (
    _to == "/?update=gone" and _started == [] and not _eng.update_claimed)
_eng = _engine()
_to, _started = _post_update(name="db", engine=_eng, pending='{"name": 1}')
checks["a file that holds no list is unreadable too"] = (
    _to == "/?update=pending_unreadable" and _started == [])
# A host this instance does not manage: no registry here, so anything
# but the local host is one.
_eng = _engine()
_to, _started = _post_update(name="zzz/db", engine=_eng, pending=[
    {"name": "db", "image": "postgres:16", "host": "zzz"}])
checks["a host nobody manages is told so"] = (
    _to == "/?update=host_unknown" and _started == []
    and not _eng.update_claimed and _queued(_eng) == [])
# The host is the answer whatever the file holds: it would be dropped
# with a readable one as well.
_eng = _engine()
_to, _started = _post_update(name="zzz/db", engine=_eng, pending='[{"n')
checks["…even when the pending file is unreadable"] = (
    _to == "/?update=host_unknown" and _started == [])

# ── a queued selection keeps the order its batch would have run in ────
# The drainer runs one key per run, so the batch's group sort never sees
# two of them: the queue itself has to be in that order. A bulk of the
# group [web, db] named db first ran db before web whenever the lock was
# busy, and web before db when it was free (review of Q14).


class _Groups:
    """A store stand-in: only the groups are read here."""

    def __init__(self, groups, fail=False):
        self._groups, self._fail = groups, fail

    def get_groups(self):
        if self._fail:
            raise OSError("groups.json unreadable")
        return self._groups


def _order(keys, store=None, hosts=None):
    eng = _engine()
    eng.store = store if store is not None else _Groups({})
    if hosts is not None:
        eng.hosts = hosts
    eng.claim_update()
    try:
        claimed, outcomes = eng.claim_or_queue_many(keys)
    except Exception as e:                          # noqa: BLE001
        # A request refused by a crash is a failed check here, not a
        # traceback that ends the procedure.
        _let_go(eng)
        return None, f"raised {type(e).__name__}", _queued(eng)
    _let_go(eng)
    return claimed, [k for k, _a, _p in outcomes], _queued(eng)


_stack = {"my-stack": {"containers": ["web", "db"]}}
_c, _asked, _q = _order(["db", "web"], _Groups(_stack))
checks["a queued group goes on the queue head first"] = (
    not _c and _q == ["web", "db"])
checks["…while the answers stay in the order asked"] = _asked == ["db", "web"]
_c, _asked, _q = _order(["solo", "db", "zeta", "web"], _Groups(_stack))
checks["…group members before the rest, the rest as selected"] = (
    _q == ["web", "db", "solo", "zeta"])
_c, _asked, _q = _order(["zeta", "alpha"], _Groups(_stack))
checks["containers in no group keep the order selected"] = (
    _q == ["zeta", "alpha"])
_c, _asked, _q = _order(["db", "web"], _Groups(_stack, fail=True))
checks["unreadable groups keep the selection as it is"] = (
    _c is False and _q == ["db", "web"])
# Two hosts: each host's keys stay together, the hosts in the order they
# first come up — how the Web worker splits a free-lock batch.


class _Hosts:
    is_multi = True

    def __init__(self, stores):
        self._stores = stores

    def get(self, name):
        st = self._stores.get(name)
        return types.SimpleNamespace(store=st) if st is not None else None

    def __iter__(self):
        # The registry iterates its hosts; these carry no checker, so
        # the pin question (Q16f) has nothing to ask and queues as before.
        return iter(())


_c, _asked, _q = _order(
    ["nas/db", "db", "nas/web", "web"], _Groups({}),
    _Hosts({"local": _Groups(_stack), "nas": _Groups(_stack)}))
checks["each host's group in order, the hosts as they come"] = (
    _q == ["nas/web", "nas/db", "web", "db"])

# ── the page can say it ──────────────────────────────────────────────
# A redirect target nobody renders is the same silence in a new place.
import json as _json  # noqa: E402

_lang = os.path.join(os.path.dirname(__file__), "..", "app", "lang", "en.json")
with open(_lang, encoding="utf-8") as _f:
    _keys = _json.load(_f)
for _what in ("started", "gone", "queued", "already_queued", "queue_full",
              "same_running", "host_unknown", "pending_unreadable", "held",
              "pinned"):
    checks[f"the '{_what}' answer has words to show"] = (
        bool(_keys.get(f"web_update_{_what}"))
        and bool(_keys.get(f"web_update_{_what}_title")))
checks["a request that queued several has words too"] = bool(
    _keys.get("web_update_queued_many"))


class _FakeStore:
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


class _PageChecker:
    def _own_container_name(self): return "docksentry"
    def get_disk_usage(self): return 42.0, 1, 2
    def read_advisories(self): return {}


def _status_page(path, hosts=None):
    """The status page for `path`, as the browser gets it after the
    redirect."""
    missing = "/nonexistent/docksentry-test"
    cfg = types.SimpleNamespace(
        language="en", auto_selfupdate=False, ui_mode="advanced",
        debug=False, disk_warn_percent=85, status_view="table",
        pending_file=missing, history_file=missing, maintenance_file=missing)
    bot = types.SimpleNamespace(engine=types.SimpleNamespace(updating={}))
    cls = web_ui.create_handler(cfg, _PageChecker(), bot=bot,
                                store=_FakeStore(), hosts=hosts)
    h = cls.__new__(cls)
    h.path = path
    out = {}
    h._send_html = lambda html, status=200: out.update(html=html)
    h._render_page = lambda content, active=None, wide=None: content
    h._get_containers = lambda: []
    h._get_pending = lambda host=None: []
    import contextlib
    import io
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            h._page_status()
    except Exception as e:                                  # noqa: BLE001
        return f"RAISED {type(e).__name__}: {e}"
    return out.get("html", "")


def _fmt(key, **kw):
    """The English sentence, or a marker no page contains when the key
    is missing (red, not a traceback)."""
    if key not in _keys:
        return "\0missing " + key
    return _keys[key].format(**kw)


_page = _status_page("/?update=queued&pos=3")
checks["the page says where the click went in the queue"] = (
    _fmt("web_update_queued", pos=3) in _page
    and _fmt("web_update_queued_title") in _page)
_page = _status_page("/?update=queued&n=4")
checks["…and how many of a selection are waiting"] = (
    _fmt("web_update_queued_many", count=4) in _page)
_page = _status_page("/?update=already_queued&since=125")
checks["…how long it has waited when it was there already"] = (
    _fmt("web_update_already_queued", since="2m") in _page)
_page = _status_page("/?update=queue_full&max=10")
checks["…that the queue was full, and its size"] = (
    _fmt("web_update_queue_full", max=10) in _page)
# Pinned or excluded, kept off the queue (Q16f): alone, and under a
# queued answer for the rest of a selection.
_page = _status_page("/?update=held&n=2")
checks["…that pinned or excluded containers were not queued, and how many"] = (
    _fmt("web_update_held", count=2) in _page
    and _fmt("web_update_held_title") in _page)
_page = _status_page("/?update=queued&pos=1&held=1")
checks["…and the same under a queued answer for the rest"] = (
    _fmt("web_update_queued", pos=1) in _page
    and _fmt("web_update_held", count=1) in _page)
_page = _status_page("/?update=queued&pos=1")
checks["…but not when nothing was held back"] = (
    _fmt("web_update_queued", pos=1) in _page
    and "not queued: pinned" not in _page)
_page = _status_page("/?update=same_running")
checks["…that it is the one updating now"] = (
    _fmt("web_update_same_running") in _page)
# The one asked for is running and the rest was held back: both (Q16g).
_page = _status_page("/?update=same_running&held=1")
checks["…and that, with how many were held back, when both are so"] = (
    _fmt("web_update_same_running") in _page
    and _fmt("web_update_held", count=1) in _page)
# A free lock (Q16g): everything asked for pinned or excluded is "not
# updated", not "started"; part of it is counted under "started".
_page = _status_page("/?update=pinned&n=2")
checks["…that pinned or excluded containers were not updated, and how many"] = (
    _fmt("web_update_pinned", count=2) in _page
    and _fmt("web_update_pinned_title") in _page
    and _fmt("web_update_started_title") not in _page)
_page = _status_page("/?update=started&held=1")
checks["…and the same under a started answer for the rest"] = (
    _fmt("web_update_started") in _page
    and _fmt("web_update_pinned", count=1) in _page)
_page = _status_page("/?update=started")
checks["…but not under started when nothing was held back"] = (
    _fmt("web_update_started") in _page
    and _fmt("web_update_pinned", count=1) not in _page)
# A self-update is swapping (Q16h): nothing was queued, and the page
# says why, in words written here rather than read from the file.
_page = _status_page("/?update=restarting")
checks["…that Docksentry is updating itself and nothing was queued"] = (
    "Docksentry is updating itself right now and restarts in a moment — "
    "nothing was queued. Try again once it's back." in _page
    and "Updating itself" in _page and "card-warn" in _page)
# Docksentry is being stopped (fifth review of the self-update edge
# cases): nothing was started or queued, in words written here.
_page = _status_page("/?update=stopping")
checks["…that Docksentry is being stopped and nothing was queued"] = (
    "Docksentry is being stopped — no update was started, and nothing was "
    "queued either. Start it again once Docksentry is running again."
    in _page and "Being stopped" in _page and "card-warn" in _page)
_page = _status_page("/?update=host_unknown")
checks["…that the host is not one this instance manages"] = (
    _fmt("web_update_host_unknown") in _page
    and _fmt("web_update_host_unknown_title") in _page)
_page = _status_page("/?update=pending_unreadable")
checks["…that the pending list could not be read"] = (
    _fmt("web_update_pending_unreadable") in _page
    and _fmt("web_update_pending_unreadable_title") in _page)
# The numbers come from the URL, so a hand-made one must not break the
# page or put words on it that nobody sent.
_page = _status_page("/?update=queued&pos=%3Cb%3E")
checks["a position that is not a number is not shown"] = (
    not _page.startswith("RAISED") and "<b>" not in _page
    and _fmt("web_update_queued_title") in _page)
checks["no banner without an answer"] = (
    _fmt("web_update_queued_title") not in _status_page("/")
    and "web_update_queued_title" in _keys)

# ── the banner names the host the click was for (D12) ────────────────
# On an install with several hosts the three calm answers say which host
# they are about; the host rides in the URL as a NAME and is shown only
# when the registry has it (the URL is anybody's to type). A single-host
# install reads as before.
from hosts import HostRegistry, ManagedHost  # noqa: E402


def _two_hosts():
    return HostRegistry([
        ManagedHost("local", None, None, None, is_local=True),
        ManagedHost("nas", None, None, None, endpoint="ssh://nas")])


_PENDING2 = [{"name": "db", "image": "postgres:16", "host": "local"},
             {"name": "web", "image": "nginx:1.25", "host": "nas"},
             {"name": "app", "image": "app:1", "host": "nas"}]
_title = {w: _keys.get(f"web_update_{w}_title_on", "\0missing")
          for w in ("started", "queued", "already_queued")}


def _on(what, host):
    return _title[what].format(host=host)


_hosts = _two_hosts()
# A free lock: the click for nas/web starts, and says on which host.
_to, _started = _post_update(name="nas/web", pending=_PENDING2, hosts=_hosts,
                             engine=_engine())
checks["a click on host B starts and the redirect names B"] = (
    _to == "/?update=started&host=nas" and _started == ["nas/web"])
_page = _status_page(_to, hosts=_hosts)
checks["…the banner says 'started' on B"] = _on("started", "nas") in _page
# While host A updates, a click for host B queues: the banner names B.
_eng = _engine()
assert _eng.claim_update()
_to, _started = _post_update(name="nas/web", pending=_PENDING2, hosts=_hosts,
                             engine=_eng)
checks["a click on B while every host is held is queued with B in the "
       "redirect"] = (
    _to == "/?update=queued&pos=1&host=nas" and _queued(_eng) == ["nas/web"])
_page = _status_page(_to, hosts=_hosts)
checks["…the banner says 'queued' on B, not on A"] = (
    _on("queued", "nas") in _page and _on("queued", "local") not in _page)
_to, _started = _post_update(name="nas/web", pending=_PENDING2, hosts=_hosts,
                             engine=_eng)
checks["clicking it again names B in 'already queued'"] = (
    _to.startswith("/?update=already_queued&since=")
    and _to.endswith("&host=nas"))
_page = _status_page(_to, hosts=_hosts)
checks["…and the banner says so"] = _on("already_queued", "nas") in _page
# Only A updates: B is free and starts, A's own click queues.
_eng = _engine(per_host=True)
assert _eng._update_lock.try_hosts(["local"])
_to, _started = _post_update(name="nas/web", pending=_PENDING2, hosts=_hosts,
                             engine=_eng)
checks["per host: local updates, a click on nas starts and names nas"] = (
    _to == "/?update=started&host=nas" and _started == ["nas/web"]
    and _queued(_eng) == [])
_eng = _engine(per_host=True)
assert _eng._update_lock.try_hosts(["nas"])
_to, _started = _post_update(name="nas/web", pending=_PENDING2, hosts=_hosts,
                             engine=_eng)
checks["per host: nas updates, a click on nas is queued and names nas"] = (
    _to == "/?update=queued&pos=1&host=nas" and _queued(_eng) == ["nas/web"]
    and _started == [])
_page = _status_page(_to, hosts=_hosts)
checks["per host: …and the banner says 'queued' on nas"] = (
    _on("queued", "nas") in _page)
_eng = _engine(per_host=True)
assert _eng._update_lock.try_hosts(["nas"])
_to, _started = _post_update(name="db", pending=_PENDING2, hosts=_hosts,
                             engine=_eng)
checks["per host: nas updates, a click on the local host starts and names "
       "local"] = (_to == "/?update=started&host=local"
                   and _started == ["db"])
# The same selection names the same host whether it starts or queues: the
# host of what runs, not of what was held back.
_eng = _engine(per_host=True)
_eng.held_back = lambda k: "pinned" if k == "nas/web" else None
_to, _started = _post_update(name="db,nas/web", pending=_PENDING2,
                             hosts=_hosts, engine=_eng, bulk=True)
checks["a selection with one entry held back names the host of the one "
       "that runs"] = (_to == "/?update=started&held=1&host=local")
# The local host is a host too once there are two.
_eng = _engine()
assert _eng.claim_update()
_to, _started = _post_update(name="db", pending=_PENDING2, hosts=_hosts,
                             engine=_eng)
checks["the local host is named on a multi-host install"] = (
    _to == "/?update=queued&pos=1&host=local")
# A selection on one host names it; one across hosts names none.
_eng = _engine()
assert _eng.claim_update()
_to, _started = _post_update(name="nas/web", pending=_PENDING2, hosts=_hosts,
                             engine=_eng)
_to2, _ = _post_update(name="nas/app", pending=_PENDING2, hosts=_hosts,
                       engine=_eng)
checks["a second one on the same host keeps the host"] = (
    _to2 == "/?update=queued&pos=2&host=nas")
_eng = _engine()
assert _eng.claim_update()
_to, _started = _post_update(name="db,nas/web", pending=_PENDING2,
                             hosts=_hosts, engine=_eng, bulk=True)
checks["a selection across hosts is queued and names none"] = (
    _to == "/?update=queued&n=2" and _queued(_eng) == ["db", "nas/web"])
_eng = _engine()
assert _eng.claim_update()
_to, _started = _post_update(name="nas/web,nas/app", pending=_PENDING2,
                             hosts=_hosts, engine=_eng, bulk=True)
checks["a selection on one host names it"] = (
    _to == "/?update=queued&n=2&host=nas")
# Single host: the redirect and the words are what they were.
_eng = _engine()
assert _eng.claim_update()
_to, _started = _post_update(engine=_eng)
checks["single host: the redirect carries no host"] = (
    _to == "/?update=queued&pos=1")
_page = _status_page(_to)
checks["…and the title is the old one"] = (
    _fmt("web_update_queued_title") in _page and "host=" not in _to)
_page = _status_page("/?update=queued&pos=1&host=nas")
checks["single host: a host in the URL is not shown"] = (
    _fmt("web_update_queued_title") in _page and "nas" not in _page)
# A registry of one host (the local one) is a single-host install too.
_one = HostRegistry([ManagedHost("local", None, None, None, is_local=True)])
_eng = _engine()
assert _eng.claim_update()
_to, _started = _post_update(pending=_PENDING2, hosts=_one, engine=_eng)
checks["a registry of one host adds no host to the redirect"] = (
    _to == "/?update=queued&pos=1")
_page = _status_page("/?update=queued&pos=1&host=local", hosts=_one)
checks["…and the banner shows none from the URL"] = (
    _fmt("web_update_queued_title") in _page
    and _on("queued", "local") not in _page)

# Typed URLs: only a host of the registry is shown, and nothing else.
_page = _status_page("/?update=started&host=nas", hosts=_hosts)
checks["a registry host from the URL is shown"] = (
    _on("started", "nas") in _page)
_page = _status_page("/?update=started&host=NAS%20", hosts=_hosts)
checks["…in the registry's own spelling"] = _on("started", "nas") in _page
for _bad in ("mars", "%3Cb%3Ex%3C%2Fb%3E", "%3Cscript%3Ealert(1)%3C%2Fscript%3E",
             "nas%22%3E%3Cimg", ""):
    _page = _status_page(f"/?update=started&host={_bad}", hosts=_hosts)
    checks[f"host={_bad or '(empty)'} shows no host and no markup"] = (
        not _page.startswith("RAISED")
        and _fmt("web_update_started_title") in _page
        and "mars" not in _page and "<b>x" not in _page
        and "<script>alert" not in _page and "<img" not in _page
        # "Update started" is the front of "Update started on {host}":
        # the fixed part of the long title is what must be missing.
        and _title["started"].split("{host}")[0].rstrip() not in _page)
# A registry name is escaped where it is shown, whatever config lets
# through today.
_odd = HostRegistry([
    ManagedHost("local", None, None, None, is_local=True),
    ManagedHost("x<i>y", None, None, None, endpoint="ssh://x")])
_page = _status_page("/?update=started&host=x%3Ci%3Ey", hosts=_odd)
checks["a host name with markup is shown escaped"] = (
    "x&lt;i&gt;y" in _page and "x<i>y" not in _page)
_page = _status_page("/?update=gone&host=nas", hosts=_hosts)
checks["the other states take no host"] = (
    _fmt("web_update_gone_title") in _page
    and not any(_on(w, "nas") in _page for w in _title))
for _l in ("started", "queued", "already_queued"):
    checks[f"the 'on host' title of '{_l}' has the host placeholder"] = (
        "{host}" in _keys.get(f"web_update_{_l}_title_on", ""))

import shutil  # noqa: E402

shutil.rmtree(_TMP, ignore_errors=True)
bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
