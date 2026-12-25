#!/usr/bin/env python3
"""Update results: the engine says what happened, each channel words it (K3).

What a batch did to each container — updated, failed, raised, skipped
because its group was aborted, held for a major bump, left alone
because it is pinned, refused because its host is gone — and what it
did beside that (the cleanup after a full disk or between updates, a
group head's dependents restarted or kicked after a rollback) used to
leave the engine as finished Telegram Markdown. Discord printed it as
it was, the counts in the closing line were read back off the first
glyph, and the drain, the tap and Telegram's single-update report each
built their own `✅ name: msg`. Since K3 the engine hands out
`results.Result` data, and the words come from one renderer per
channel (`result_render.telegram`, `result_render.discord`).

This procedure holds that split to the words users read:

  * GOLDEN: every result line as the channels sent it before the split,
    byte for byte, through their real entry points: the engine's batch
    itself (manual and scheduled, local and remote, with its progress
    calls and the closing count in two languages), Discord's `/update`
    and `/updateall` through `_on_event`, Telegram's `/update` through
    `_handle_message`, a tap (`_run_single_update`), the queue's drain
    and the scheduled pass (`handle_autoupdates`). The world is the
    dispatch matrices' (imported, so their traps hold), seeded with one
    container per outcome. The table was generated from the tree before
    the split (`--snapshot`, 239090a).
  * the core: what `Result` carries for each outcome, checked against
    values written out by hand, the counting by kind, and that no
    channel builds a result line of its own beside the renderer.

Stand-ins on top of the matrices': each checker's `update_container`,
`cleanup_images` and `get_disk_usage` answer from a table (the outcome
of an update is the environment here; what the real checker says is
test_update_lines' and test_update_before's business), and the
engine's `_restart_group_dependents` answers a fixed line per head (its
own wording is not part of this split and test_group_rules drives it).

`python3 scripts/test_result_lines.py --snapshot [--app DIR]` prints
the golden table from DIR's app code (default this tree's).
"""
import contextlib
import io
import json
import os
import pprint
import shutil
import sys

import test_telegram_dispatch_matrix as m        # noqa: E402  (sets sys.path)
import test_discord_dispatch_matrix as dm        # noqa: E402


# ── the world ──────────────────────────────────────────────────────────
#: (host, name) → what `update_container` answers; an Exception is raised.
OUTCOME = {
    ("local", "web"): (True, "OK (🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB "
                             "(v1.25.0 → v1.26.0))"),
    ("local", "db"): (False, "Health check failed (state=running, "
                             "health=unhealthy) — rolled back"),
    ("local", "app"): (True, "OK (🗓️ 2026-02-02 → 2026-11-20, 📦 5 MB)"),
    ("local", "side"): (True, "OK (🗓️ 2026-02-02 → 2026-11-20, 📦 5 MB)"),
    ("local", "h2"): (True, "OK (🗓️ new build from 2026-11-20, 📦 7 MB)"),
    ("local", "h3"): (True, "OK (🗓️ 2026-03-03 → 2026-11-20, 📦 7 MB)"),
    ("local", "full"): (False, "Error: failed to register layer: write "
                               "/var/lib/docker/x: no space left on device"),
    ("local", "boom"): RuntimeError("daemon went away: " + "x" * 30
                                    + " the end"),
    ("local", "pg"): (True, "OK (🗓️ 2026-04-04 → 2026-11-20, 📦 90 MB)"),
    ("local", "lab1"): (True, "OK (should never run)"),
    ("local", "pinned1"): (True, "OK (should never run)"),
    ("local", "ghost"): (True, "OK (should never run)"),
    ("nas", "web"): (True, "⚠ Updated but still 'starting' after our wait "
                           "— left running. (🗓️ 2026-01-01 → 2026-11-20, "
                           "📦 10 MB)"),
    ("nas", "media"): RuntimeError("ssh: connection reset by peer"),
    ("nas", "full2"): (False, "Error: no space left on device"),
}

LOCAL_NEW = (("db", "postgres:16"), ("app", "example/app:1.0"),
             ("side", "example/side:1.0"), ("h2", "example/h2:2.0"),
             ("d2", "example/d2:2.0"), ("h3", "example/h3:3.0"),
             ("d3", "example/d3:3.0"), ("full", "example/full:1.0"),
             ("boom", "example/boom:1.0"), ("pinned1", "example/pin:1.0"),
             ("pg", "postgres:16.1.0"))
NAS_NEW = (("full2", "example/full:1.0"),)


def _entry(name, image, host):
    return {"name": name, "image": image, "host": host,
            "old_version": "1.0.0", "new_version": "1.1.0",
            "size": "10 MB", "created": "2026-01-01"}


#: The pending file every row starts from, in this order.
PENDING = ([_entry("web", "nginx:1.25", "local")]
           + [_entry(n, i, "local") for n, i in LOCAL_NEW
              if n not in ("d2", "d3")]
           + [_entry("lab1", "example/lab:1.0", "local"),
              _entry("web", "nginx:1.25", "nas"),
              _entry("media", "jellyfin/jellyfin:10.9", "nas"),
              _entry("full2", "example/full:1.0", "nas")])


def _deps(head, dependents, checker, max_wait=30):
    if head == "h3":
        return ("❌ `h3` dependents: 1 FAILED\n   • `d3`: exit 1\n"
                "🔁 0 ok (—)")
    return (f"🔁 `{head}` dependents restarted: "
            + ", ".join(f"`{d}`" for d in dependents))


def _programmed(host):
    def update_container(name, image, *a, **kw):
        m.EVENTS.append(f"update_container@{host}:{name}")
        got = OUTCOME.get((host, name), (True, "OK (unlisted)"))
        if isinstance(got, Exception):
            raise got
        return got
    return update_container


def _cleanup(host):
    def cleanup_images():
        m.EVENTS.append(f"cleanup_images@{host}")
        if host == "nas":
            raise RuntimeError("prune refused by the daemon")
        return True, "Reclaimed 1.2 GB"
    return cleanup_images


def _store_of(tg, host):
    return tg._store_for(host if tg.hosts else None)


def seed(cfg, tg, backends, engine):
    """Lay the outcomes into a freshly built world (`tg` knows the host
    stores the way every channel asks them)."""
    cfg.disk_warn_auto_cleanup = True
    cfg.disk_warn_percent = 85
    cfg.auto_update_all = True
    local = backends["local"]
    for name, image in LOCAL_NEW:
        local.containers[name] = m._container(name, image)
    local.containers["lab1"] = m._container(
        "lab1", "example/lab:1.0", labels={"docksentry.pin": "true"})
    if "nas" in backends:
        for name, image in NAS_NEW:
            backends["nas"].containers[name] = m._container(name, image)
    for h in (tg.hosts or ()):
        ch = h.checker
        # What a typed /update finds when it checks first.
        ch.outdated = frozenset(n for (hn, n) in OUTCOME if hn == h.name)
        ch.update_container = _programmed(h.name)
        ch.cleanup_images = _cleanup(h.name)
        ch.get_disk_usage = lambda: (91, 1_000_000, 10_000_000)
        if h.name == "local":
            ch.get_highest_semver_tag = (
                lambda registry, repo, tag, *a, **kw:
                ("17.0.0", (17, 0, 0)) if repo.endswith("postgres")
                else (None, None))
    engine._restart_group_dependents = _deps
    engine._sleep = lambda s: None
    st = _store_of(tg, "local")
    st.save_group("g1", "One", ["db", "app", "side"], wait_seconds=0,
                  restart_dependents=True)
    st.save_group("g2", "Two", ["h2", "d2"], wait_seconds=0,
                  restart_dependents=True)
    st.save_group("g3", "Three", ["h3", "d3"], wait_seconds=0,
                  restart_dependents=True)
    st.pin("pinned1")
    st.toggle_ask_before_major("pg")
    with open(cfg.pending_file, "w", encoding="utf-8") as f:
        json.dump(PENDING, f)


# ── Telegram and the engine, on the Telegram matrix's bot ──────────────
def _tg_world(setup):
    import hosts as hostslib
    hostslib.forget_unreachable()
    m.EVENTS.clear()
    del m.ESCAPES[:]
    del m.STARTED[:]
    del m.THREAD_ERRORS[:]
    bot, checker, backends, log, data = m.build(setup)
    seed(bot.config, bot, backends, bot.engine)
    for b in backends.values():
        del b.calls[:]
    m.EVENTS.clear()
    return bot, checker, backends, log, data


def _norm(data, s):
    from version import VERSION
    return str(s).replace(data, "{DATA}").replace(VERSION, "{VERSION}")


def _drive(bot, log, data, fn):
    """`fn()` on a built world: what Telegram was sent and edited, and
    what `fn` returned, with every thread it started joined."""
    mark = (len(log), len(m.STARTED), len(m.EVENTS), len(m.THREAD_ERRORS))
    raised, ret = None, None
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        try:
            ret = fn()
        except Exception as e:                          # noqa: BLE001
            raised = type(e).__name__
        hung, i = [], mark[1]
        while i < len(m.STARTED):
            m.STARTED[i].join(20)
            if m.STARTED[i].is_alive():
                hung.append(m.STARTED[i].name)
            i += 1
    out = []
    for kind, body, kb in log[mark[0]:]:
        line = (_norm(data, body) if kind == "send"
                else f"<{kind}> {_norm(data, body)}".rstrip())
        if kb:
            line += f"  [{kb} buttons]"
        out.append(line)
    rec = {"out": out,
           "events": [_norm(data, e) for e in m.EVENTS[mark[2]:]]
           + list(m.THREAD_ERRORS[mark[3]:])
           + [f"thread did not finish: {h}" for h in hung],
           "raised": raised}
    if ret is not None:
        rec["returned"] = ret
    return rec


def _pending_of(bot, host, names):
    with open(bot.config.pending_file, encoding="utf-8") as f:
        rows = json.load(f)
    return [dict(u) for u in rows
            if u.get("host") == host and u["name"] in names]


def _checker(bot, host):
    for h in bot.hosts or ():
        if h.name == host:
            return h.checker
    return None


#: Engine batches: (label, host, names, auto, extra entries).
BATCHES = (
    ("manual local", "local",
     ("web", "db", "app", "side", "h2", "h3", "full", "boom", "pinned1",
      "lab1"), False, ()),
    ("manual nas", "nas", ("web", "media", "full2"), False, ()),
    ("manual unmanaged host", "local", (), False,
     (_entry("ghost", "example/ghost:1.0", "vanished"),)),
    ("scheduled local", "local", ("web", "pg", "db", "app"), True, ()),
)


def _batch(label, host, names, auto, extra):
    import i18n
    from update_engine import UpdateEngine
    bot, _checker0, backends, log, data = _tg_world("multi")
    try:
        entries = _pending_of(bot, host, names) + [dict(u) for u in extra]
        calls = []

        def progress(lines, current, rest):
            calls.append((list(lines),
                          current["name"] if current else None,
                          [u["name"] for u in rest]))

        def run():
            lines, ok, majors = bot.engine._process_update_batch(
                entries, _checker(bot, host), auto=auto, progress=progress)
            return {"lines": [str(x) for x in lines], "ok": ok,
                    "majors": [list(x) for x in majors],
                    "count": UpdateEngine.count_results(lines),
                    "en": UpdateEngine.summarize(
                        i18n.get_translator("en"), "*Update Result:*",
                        lines),
                    "de": UpdateEngine.summarize(
                        i18n.get_translator("de"), "*Ergebnis:*", lines)}
        rec = _drive(bot, log, data, run)
        # How many lines each call saw, not the lines again: those are
        # `lines`, and every call sees the ones before it.
        rec["progress"] = [[len(ls), cur, rest] for ls, cur, rest in calls]
        rec["progress_lines_are_the_batch's"] = all(
            [str(x) for x in ls] == (rec.get("returned") or {}).get(
                "lines", [])[:len(ls)] for ls, _c, _r in calls)
        return rec
    finally:
        shutil.rmtree(data, ignore_errors=True)


#: Telegram rows: (label, what to do on the built bot).
def _tg_rows():
    def typed(text):
        def go(bot, checker, log):
            bot._handle_message({"message_id": 1, "text": text,
                                 "from": {"id": int(m.USER)},
                                 "chat": {"id": int(m.CHAT)}},
                                checker, None)
        return go

    def tap(key):
        def go(bot, checker, log):
            host = key.split("/")[0] if "/" in key else "local"
            bot._run_single_update(_checker(bot, host), key)
        return go

    def drain(*keys):
        def go(bot, checker, log):
            bot.engine.claim_update()
            bot.engine.enqueue_updates(list(keys))
            bot.engine.release_update()
        return go

    def scheduled(host, names):
        def go(bot, checker, log):
            return bot.handle_autoupdates(_pending_of(bot, host, names),
                                          _checker(bot, host))
        return go

    rows = [(f"typed {t}", typed(t)) for t in (
        "/update db", "/update h*", "/update full", "/update boom",
        "/update web @all", "/update media @nas", "/update full2 @nas",
        "/update lab1", "/update pinned1", "/update *")]
    rows += [(f"tap {k}", tap(k)) for k in (
        "h2", "h3", "db", "full", "boom", "lab1", "nas/web", "nas/media",
        "nas/full2")]
    rows += [("drain h3 full nas/web", drain("h3", "full", "nas/web")),
             ("drain db app", drain("db", "app")),
             ("drain lab1 boom", drain("lab1", "boom"))]
    rows += [("scheduled local", scheduled(
        "local", ("web", "pg", "db", "app", "side", "h2"))),
        ("scheduled nas", scheduled("nas", ("web", "media", "full2")))]
    return rows


def _tg_row(fn):
    bot, checker, backends, log, data = _tg_world("multi")
    try:
        return _drive(bot, log, data, lambda: fn(bot, checker, log))
    finally:
        shutil.rmtree(data, ignore_errors=True)


# ── Discord, on the Discord matrix's row ───────────────────────────────
class _SeededDiscordRow(dm.Row):
    def __init__(self, setup):
        super().__init__(setup)
        seed(self.cfg, self.tg, self.backends, self.engine)


DC_ROWS = (
    ("/update container:db", [("cmd", "update", [("container", "db")])]),
    ("/update container:h3", [("cmd", "update", [("container", "h3")])]),
    ("/update container:full", [("cmd", "update", [("container", "full")])]),
    ("/update container:boom", [("cmd", "update", [("container", "boom")])]),
    ("/update container:lab1", [("cmd", "update", [("container", "lab1")])]),
    ("/update container:web host:all",
     [("cmd", "update", [("container", "web"), ("host", "all")])]),
    ("/update container:media host:nas",
     [("cmd", "update", [("container", "media"), ("host", "nas")])]),
    ("/updateall + press", [("cmd", "updateall", []),
                            ("press", "updateall")]),
    ("/updateall host:nas + press", [("cmd", "updateall", [("host", "nas")]),
                                     ("press", "updateall")]),
    ("/updateall host:all + press", [("cmd", "updateall", [("host", "all")]),
                                     ("press", "updateall")]),
)


def _dc_row(steps):
    real, short = dm.Row, m._short
    dm.Row = _SeededDiscordRow
    # Whole lines: the matrix clips long ones to a hash, and a result
    # list is long.
    m._short = str
    try:
        rec, escapes = dm.run_scenario("multi", steps)
    finally:
        dm.Row, m._short = real, short
    return {"steps": [{"out": s.get("out", []),
                       "events": s.get("events", []),
                       "raised": s.get("raised")} for s in rec["steps"]],
            "pending": rec["state"].get("pending"),
            "escapes": escapes}


def all_rows():
    rows = []
    for b in BATCHES:
        rows.append((("engine", b[0]), lambda b=b: _batch(*b)))
    for label, fn in _tg_rows():
        rows.append((("telegram", label), lambda fn=fn: _tg_row(fn)))
    for label, steps in DC_ROWS:
        rows.append((("discord", label), lambda s=steps: _dc_row(s)))
    return rows


def _run_all():
    out = {}
    sink = io.StringIO()
    for key, fn in all_rows():
        with contextlib.redirect_stderr(sink):
            out[key] = fn()
    return out


def snapshot():
    got = _run_all()
    print("GOLDEN = {")
    for key, rec in got.items():
        print(f"    {key!r}:")
        print(textwrap_indent(pprint.pformat(rec, width=72, sort_dicts=True),
                              "        ") + ",")
    print("}")


def textwrap_indent(s, pre):
    return "\n".join(pre + line for line in s.splitlines())


# ── expected, generated by --snapshot from the tree before the split (239090a) ──
GOLDEN = {
    ('engine', 'manual local'):
        {'events': ['update_container@local:db',
                    'cleanup_images@local',
                    'update_container@local:h2',
                    'update_container@local:h3',
                    'update_container@local:web',
                    'update_container@local:full',
                    'cleanup_images@local',
                    'update_container@local:boom'],
         'out': [],
         'progress': [[0,
                       'db',
                       ['app',
                        'side',
                        'h2',
                        'h3',
                        'web',
                        'full',
                        'boom',
                        'pinned1',
                        'lab1']],
                      [3,
                       None,
                       ['app',
                        'side',
                        'h2',
                        'h3',
                        'web',
                        'full',
                        'boom',
                        'pinned1',
                        'lab1']],
                      [5,
                       'h2',
                       ['h3', 'web', 'full', 'boom', 'pinned1', 'lab1']],
                      [7,
                       None,
                       ['h3', 'web', 'full', 'boom', 'pinned1', 'lab1']],
                      [7, 'h3', ['web', 'full', 'boom', 'pinned1', 'lab1']],
                      [9, None, ['web', 'full', 'boom', 'pinned1', 'lab1']],
                      [9, 'web', ['full', 'boom', 'pinned1', 'lab1']],
                      [10, None, ['full', 'boom', 'pinned1', 'lab1']],
                      [10, 'full', ['boom', 'pinned1', 'lab1']],
                      [12, None, ['boom', 'pinned1', 'lab1']],
                      [12, 'boom', ['pinned1', 'lab1']],
                      [13, None, ['pinned1', 'lab1']],
                      [15, None, []]],
         "progress_lines_are_the_batch's": True,
         'raised': None,
         'returned': {'count': {'failed': 4, 'skipped': 2, 'updated': 3},
                      'de': '*Ergebnis:* 3 aktualisiert · 4 fehlgeschlagen · 2 '
                            'übersprungen',
                      'en': '*Update Result:* 3 updated · 4 failed · 2 skipped',
                      'lines': ['❌ [db](https://hub.docker.com/_/postgres): '
                                'Health check failed (state=running, '
                                'health=unhealthy) — rolled back',
                                '🧹 Local disk at 91% (≥85%) — cleaned between '
                                'updates: Reclaimed 1.2 GB',
                                '🔁 head rollback — dependents kicked: 🔁 `db` '
                                'dependents restarted: `app`, `side`',
                                '⏭ '
                                '[app](https://hub.docker.com/r/example/app): '
                                'skipped (group `g1` aborted earlier)',
                                '⏭ '
                                '[side](https://hub.docker.com/r/example/side): '
                                'skipped (group `g1` aborted earlier)',
                                '✅ [h2](https://hub.docker.com/r/example/h2): '
                                'OK (🗓️ new build from 2026-11-20, 📦 7 MB)',
                                '🔁 `h2` dependents restarted: `d2`',
                                '✅ [h3](https://hub.docker.com/r/example/h3): '
                                'OK (🗓️ 2026-03-03 → 2026-11-20, 📦 7 MB)',
                                '❌ `h3` dependents: 1 FAILED\n'
                                '   • `d3`: exit 1\n'
                                '🔁 0 ok (—)',
                                '✅ '
                                '[web](https://github.com/example/web/releases/latest): '
                                'OK (🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB '
                                '(v1.25.0 → v1.26.0))',
                                '❌ '
                                '[full](https://hub.docker.com/r/example/full): '
                                'Error: failed to register layer: write '
                                '/var/lib/docker/x: no space left on device',
                                '🧹 local: emergency cleanup after running out '
                                'of disk — Reclaimed 1.2 GB',
                                '❌ '
                                '[boom](https://hub.docker.com/r/example/boom): '
                                'daemon went away: '
                                'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end',
                                '📌 '
                                '[pinned1](https://hub.docker.com/r/example/pin): '
                                'pinned — not updated.',
                                '📌 '
                                '[lab1](https://hub.docker.com/r/example/lab): '
                                'has a `docksentry.pin` label — not updated.'],
                      'majors': [],
                      'ok': 3}},
    ('engine', 'manual nas'):
        {'events': ['update_container@nas:web',
                    'update_container@nas:media',
                    'update_container@nas:full2',
                    'cleanup_images@nas'],
         'out': [],
         'progress': [[0, 'web', ['media', 'full2']],
                      [1, None, ['media', 'full2']],
                      [1, 'media', ['full2']],
                      [2, None, ['full2']],
                      [2, 'full2', []],
                      [4, None, []],
                      [4, None, []]],
         "progress_lines_are_the_batch's": True,
         'raised': None,
         'returned': {'count': {'failed': 2, 'updated': 1},
                      'de': '*Ergebnis:* 1 aktualisiert · 2 fehlgeschlagen',
                      'en': '*Update Result:* 1 updated · 2 failed',
                      'lines': ['✅ '
                                '[web](https://github.com/example/web/releases/latest) '
                                "@nas: ⚠ Updated but still 'starting' after "
                                'our wait — left running. (🗓️ 2026-01-01 → '
                                '2026-11-20, 📦 10 MB)',
                                '❌ '
                                '[media](https://hub.docker.com/r/jellyfin/jellyfin) '
                                '@nas: ssh: connection reset by peer',
                                '❌ '
                                '[full2](https://hub.docker.com/r/example/full) '
                                '@nas: Error: no space left on device',
                                '🧹 Cleanup attempt failed: prune refused by '
                                'the daemon'],
                      'majors': [],
                      'ok': 1}},
    ('engine', 'manual unmanaged host'):
        {'events': [],
         'out': [],
         'progress': [[1, None, []]],
         "progress_lines_are_the_batch's": True,
         'raised': None,
         'returned': {'count': {'failed': 1},
                      'de': '*Ergebnis:* 1 fehlgeschlagen',
                      'en': '*Update Result:* 1 failed',
                      'lines': ['❌ '
                                '[ghost](https://hub.docker.com/r/example/ghost) '
                                '@vanished: host `vanished` is not managed any '
                                'more — skipped rather than acting on the '
                                'wrong machine'],
                      'majors': [],
                      'ok': 0}},
    ('engine', 'scheduled local'):
        {'events': ['update_container@local:db',
                    'cleanup_images@local',
                    'update_container@local:web'],
         'out': [],
         'progress': [[0, 'db', ['app', 'web', 'pg']],
                      [3, None, ['app', 'web', 'pg']],
                      [4, 'web', ['pg']],
                      [5, None, ['pg']],
                      [6, None, []]],
         "progress_lines_are_the_batch's": True,
         'raised': None,
         'returned': {'count': {'failed': 1,
                                'held': 1,
                                'skipped': 1,
                                'updated': 1},
                      'de': '*Ergebnis:* 1 aktualisiert · 1 fehlgeschlagen · 1 '
                            'wartet auf Bestätigung · 1 übersprungen',
                      'en': '*Update Result:* 1 updated · 1 failed · 1 '
                            'awaiting confirmation · 1 skipped',
                      'lines': ['❌ [db](https://hub.docker.com/_/postgres): '
                                'Health check failed (state=running, '
                                'health=unhealthy) — rolled back',
                                '🧹 Local disk at 91% (≥85%) — cleaned between '
                                'updates: Reclaimed 1.2 GB',
                                '🔁 head rollback — dependents kicked: 🔁 `db` '
                                'dependents restarted: `app`, `side`',
                                '⏭ '
                                '[app](https://hub.docker.com/r/example/app): '
                                'skipped (group `g1` aborted earlier)',
                                '✅ '
                                '[web](https://github.com/example/web/releases/latest): '
                                'OK (🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB '
                                '(v1.25.0 → v1.26.0))',
                                '⏸ [pg](https://hub.docker.com/_/postgres): '
                                'major bump 16.1.0 → 17.0.0 — confirmation '
                                'required'],
                      'majors': [['pg', '16.1.0', '17.0.0', 'local']],
                      'ok': 1}},
    ('telegram', 'typed /update db'):
        {'events': ["check_all@local only=['db']",
                    'update_container@local:db',
                    'cleanup_images@local'],
         'out': ['🔍 Checking for updates...',
                 '⏳ Updating 1 container(s) matching `db`…\n'
                 '\n'
                 'ℹ️ Local host only — add `@<host>` or `@all` for the others.',
                 '⏳ Updating · 0/1 · `local`\n\n· `db`',
                 '<edit> ⏳ Updating · 0/1 · `local`\n'
                 '\n'
                 '⏳ [db](https://hub.docker.com/_/postgres)',
                 '<edit> ⏳ Updating · 1/1 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`',
                 '<edit> *Update Result* · `local`:\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`',
                 '*Update Result* · `local`: 1 failed\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back'],
         'raised': None},
    ('telegram', 'typed /update h*'):
        {'events': ["check_all@local only=['h2', 'h3']",
                    'update_container@local:h2',
                    'cleanup_images@local',
                    'update_container@local:h3'],
         'out': ['🔍 Checking for updates...',
                 '⏳ Updating 2 container(s) matching `h*`…\n'
                 '\n'
                 'ℹ️ Local host only — add `@<host>` or `@all` for the others.',
                 '⏳ Updating · 0/2 · `local`\n\n· `h2`\n· `h3`',
                 '<edit> ⏳ Updating · 0/2 · `local`\n'
                 '\n'
                 '⏳ [h2](https://hub.docker.com/r/example/h2)\n'
                 '· [h3](https://hub.docker.com/r/example/h3)',
                 '<edit> ⏳ Updating · 1/2 · `local`\n'
                 '\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '· [h3](https://hub.docker.com/r/example/h3)',
                 '<edit> ⏳ Updating · 1/2 · `local`\n'
                 '\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '⏳ [h3](https://hub.docker.com/r/example/h3)',
                 '<edit> ⏳ Updating · 2/2 · `local`\n'
                 '\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)',
                 '<edit> *Update Result* · `local`:\n'
                 '\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)',
                 '*Update Result* · `local`: 2 updated · 1 failed\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)'],
         'raised': None},
    ('telegram', 'typed /update full'):
        {'events': ["check_all@local only=['full']",
                    'update_container@local:full',
                    'cleanup_images@local'],
         'out': ['🔍 Checking for updates...',
                 '⏳ Updating 1 container(s) matching `full`…\n'
                 '\n'
                 'ℹ️ Local host only — add `@<host>` or `@all` for the others.',
                 '⏳ Updating · 0/1 · `local`\n\n· `full`',
                 '<edit> ⏳ Updating · 0/1 · `local`\n'
                 '\n'
                 '⏳ [full](https://hub.docker.com/r/example/full)',
                 '<edit> ⏳ Updating · 1/1 · `local`\n'
                 '\n'
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device\n'
                 '🧹 local: emergency cleanup after running out of disk — '
                 'Reclaimed 1.2 GB',
                 '<edit> *Update Result* · `local`:\n'
                 '\n'
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device\n'
                 '🧹 local: emergency cleanup after running out of disk — '
                 'Reclaimed 1.2 GB',
                 '*Update Result* · `local`: 1 failed\n'
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device'],
         'raised': None},
    ('telegram', 'typed /update boom'):
        {'events': ["check_all@local only=['boom']",
                    'update_container@local:boom'],
         'out': ['🔍 Checking for updates...',
                 '⏳ Updating 1 container(s) matching `boom`…\n'
                 '\n'
                 'ℹ️ Local host only — add `@<host>` or `@all` for the others.',
                 '⏳ Updating · 0/1 · `local`\n\n· `boom`',
                 '<edit> ⏳ Updating · 0/1 · `local`\n'
                 '\n'
                 '⏳ [boom](https://hub.docker.com/r/example/boom)',
                 '<edit> ⏳ Updating · 1/1 · `local`\n'
                 '\n'
                 '❌ [boom](https://hub.docker.com/r/example/boom): daemon went '
                 'away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end',
                 '<edit> *Update Result* · `local`:\n'
                 '\n'
                 '❌ [boom](https://hub.docker.com/r/example/boom): daemon went '
                 'away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end',
                 '*Update Result* · `local`: 1 failed\n'
                 '❌ [boom](https://hub.docker.com/r/example/boom): daemon went '
                 'away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end'],
         'raised': None},
    ('telegram', 'typed /update web @all'):
        {'events': ["check_all@local only=['web']",
                    "check_all@nas only=['web']",
                    "check_all@flaky only=['web']",
                    'update_container@local:web',
                    'cleanup_images@local',
                    'update_container@nas:web'],
         'out': ['⚠️ `dead` unreachable (Docker is not answering)\n'
                 '⚠️ `refused` unreachable (connection refused)',
                 '🔍 Checking for updates...',
                 '⚠️ Host `flaky` could not be checked: registry did not '
                 'answer in 15s',
                 '⏳ Updating 2 container(s) matching `web`…',
                 '⏳ Updating · 0/2\n\n· `web`\n· `web` @nas',
                 '<edit> ⏳ Updating · 0/2\n'
                 '\n'
                 '⏳ [web](https://github.com/example/web/releases/latest)\n'
                 '· `web` @nas',
                 '<edit> ⏳ Updating · 1/2\n'
                 '\n'
                 '🖥 `local`\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '· `web` @nas',
                 '<edit> ⏳ Updating · 1/2\n'
                 '\n'
                 '🖥 `local`\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '⏳ [web](https://github.com/example/web/releases/latest) @nas',
                 '<edit> ⏳ Updating · 2/2\n'
                 '\n'
                 '🖥 `local`\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🖥 `nas`\n'
                 '✅ [web](https://github.com/example/web/releases/latest): ⚠ '
                 "Updated but still 'starting' after our wait — left running. "
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB)',
                 '<edit> *Update Result:*\n'
                 '\n'
                 '🖥 `local`\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🖥 `nas`\n'
                 '✅ [web](https://github.com/example/web/releases/latest): ⚠ '
                 "Updated but still 'starting' after our wait — left running. "
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB)',
                 '*Update Result:* 2 updated'],
         'raised': None},
    ('telegram', 'typed /update media @nas'):
        {'events': ["check_all@nas only=['media']",
                    'update_container@nas:media'],
         'out': ['🔍 Checking for updates...',
                 '⏳ Updating 1 container(s) matching `media`…',
                 '⏳ Updating · 0/1 · `nas`\n\n· `media`',
                 '<edit> ⏳ Updating · 0/1 · `nas`\n'
                 '\n'
                 '⏳ [media](https://hub.docker.com/r/jellyfin/jellyfin)',
                 '<edit> ⏳ Updating · 1/1 · `nas`\n'
                 '\n'
                 '❌ [media](https://hub.docker.com/r/jellyfin/jellyfin): ssh: '
                 'connection reset by peer',
                 '<edit> *Update Result* · `nas`:\n'
                 '\n'
                 '❌ [media](https://hub.docker.com/r/jellyfin/jellyfin): ssh: '
                 'connection reset by peer',
                 '*Update Result* · `nas`: 1 failed\n'
                 '❌ [media](https://hub.docker.com/r/jellyfin/jellyfin): ssh: '
                 'connection reset by peer'],
         'raised': None},
    ('telegram', 'typed /update full2 @nas'):
        {'events': ["check_all@nas only=['full2']",
                    'update_container@nas:full2',
                    'cleanup_images@nas'],
         'out': ['🔍 Checking for updates...',
                 '⏳ Updating 1 container(s) matching `full2`…',
                 '⏳ Updating · 0/1 · `nas`\n\n· `full2`',
                 '<edit> ⏳ Updating · 0/1 · `nas`\n'
                 '\n'
                 '⏳ [full2](https://hub.docker.com/r/example/full)',
                 '<edit> ⏳ Updating · 1/1 · `nas`\n'
                 '\n'
                 '❌ [full2](https://hub.docker.com/r/example/full): Error: no '
                 'space left on device\n'
                 '🧹 Cleanup attempt failed: prune refused by the daemon',
                 '<edit> *Update Result* · `nas`:\n'
                 '\n'
                 '❌ [full2](https://hub.docker.com/r/example/full): Error: no '
                 'space left on device\n'
                 '🧹 Cleanup attempt failed: prune refused by the daemon',
                 '*Update Result* · `nas`: 1 failed\n'
                 '❌ [full2](https://hub.docker.com/r/example/full): Error: no '
                 'space left on device'],
         'raised': None},
    ('telegram', 'typed /update lab1'):
        {'events': ["check_all@local only=['lab1']"],
         'out': ['🔍 Checking for updates...',
                 '✅ No pending updates among containers matching `lab1`.\n'
                 '\n'
                 'ℹ️ Local host only — add `@<host>` or `@all` for the '
                 'others.'],
         'raised': None},
    ('telegram', 'typed /update pinned1'):
        {'events': ["check_all@local only=['pinned1']"],
         'out': ['🔍 Checking for updates...',
                 '✅ No pending updates among containers matching `pinned1`.\n'
                 '\n'
                 'ℹ️ Local host only — add `@<host>` or `@all` for the '
                 'others.'],
         'raised': None},
    ('telegram', 'typed /update *'):
        {'events': ["check_all@local only=['app', 'boom', 'd2', 'd3', 'db', "
                    "'docksentry', 'full', 'h2', 'h3', 'lab1', 'pg', "
                    "'pinned1', 'side', 'web', 'webdav']",
                    'update_container@local:db',
                    'cleanup_images@local',
                    'update_container@local:h2',
                    'update_container@local:h3',
                    'update_container@local:web',
                    'update_container@local:full',
                    'cleanup_images@local',
                    'update_container@local:boom',
                    'update_container@local:pg'],
         'out': ['🔍 Checking for updates...',
                 '⏳ Updating 9 container(s) matching `*`…\n'
                 '\n'
                 'ℹ️ Local host only — add `@<host>` or `@all` for the others.',
                 '⏳ Updating · 0/9 · `local`\n'
                 '\n'
                 '· `web`\n'
                 '· `db`\n'
                 '· `app`\n'
                 '· `side`\n'
                 '· `h2`\n'
                 '· `h3`\n'
                 '· `full`\n'
                 '· `boom`\n'
                 '· `pg`',
                 '<edit> ⏳ Updating · 0/9 · `local`\n'
                 '\n'
                 '⏳ [db](https://hub.docker.com/_/postgres)\n'
                 '· [app](https://hub.docker.com/r/example/app)\n'
                 '· [side](https://hub.docker.com/r/example/side)\n'
                 '· [h2](https://hub.docker.com/r/example/h2)\n'
                 '· [h3](https://hub.docker.com/r/example/h3)\n'
                 '· [web](https://github.com/example/web/releases/latest)\n'
                 '· [full](https://hub.docker.com/r/example/full)\n'
                 '· [boom](https://hub.docker.com/r/example/boom)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '<edit> ⏳ Updating · 1/9 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '· [app](https://hub.docker.com/r/example/app)\n'
                 '· [side](https://hub.docker.com/r/example/side)\n'
                 '· [h2](https://hub.docker.com/r/example/h2)\n'
                 '· [h3](https://hub.docker.com/r/example/h3)\n'
                 '· [web](https://github.com/example/web/releases/latest)\n'
                 '· [full](https://hub.docker.com/r/example/full)\n'
                 '· [boom](https://hub.docker.com/r/example/boom)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back',
                 '<edit> ⏳ Updating · 3/9 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏳ [h2](https://hub.docker.com/r/example/h2)\n'
                 '· [h3](https://hub.docker.com/r/example/h3)\n'
                 '· [web](https://github.com/example/web/releases/latest)\n'
                 '· [full](https://hub.docker.com/r/example/full)\n'
                 '· [boom](https://hub.docker.com/r/example/boom)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '<edit> ⏳ Updating · 4/9 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '· [h3](https://hub.docker.com/r/example/h3)\n'
                 '· [web](https://github.com/example/web/releases/latest)\n'
                 '· [full](https://hub.docker.com/r/example/full)\n'
                 '· [boom](https://hub.docker.com/r/example/boom)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '<edit> ⏳ Updating · 4/9 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '⏳ [h3](https://hub.docker.com/r/example/h3)\n'
                 '· [web](https://github.com/example/web/releases/latest)\n'
                 '· [full](https://hub.docker.com/r/example/full)\n'
                 '· [boom](https://hub.docker.com/r/example/boom)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '<edit> ⏳ Updating · 5/9 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '· [web](https://github.com/example/web/releases/latest)\n'
                 '· [full](https://hub.docker.com/r/example/full)\n'
                 '· [boom](https://hub.docker.com/r/example/boom)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '❌ `h3` dependents: 1 FAILED\n   • `d3`: exit 1\n🔁 0 ok (—)',
                 '<edit> ⏳ Updating · 5/9 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '⏳ [web](https://github.com/example/web/releases/latest)\n'
                 '· [full](https://hub.docker.com/r/example/full)\n'
                 '· [boom](https://hub.docker.com/r/example/boom)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '<edit> ⏳ Updating · 6/9 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '· [full](https://hub.docker.com/r/example/full)\n'
                 '· [boom](https://hub.docker.com/r/example/boom)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '<edit> ⏳ Updating · 6/9 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '⏳ [full](https://hub.docker.com/r/example/full)\n'
                 '· [boom](https://hub.docker.com/r/example/boom)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '<edit> ⏳ Updating · 7/9 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device\n'
                 '🧹 local: emergency cleanup after running out of disk — '
                 'Reclaimed 1.2 GB\n'
                 '· [boom](https://hub.docker.com/r/example/boom)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device',
                 '<edit> ⏳ Updating · 7/9 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device\n'
                 '🧹 local: emergency cleanup after running out of disk — '
                 'Reclaimed 1.2 GB\n'
                 '⏳ [boom](https://hub.docker.com/r/example/boom)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '<edit> ⏳ Updating · 8/9 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device\n'
                 '🧹 local: emergency cleanup after running out of disk — '
                 'Reclaimed 1.2 GB\n'
                 '❌ [boom](https://hub.docker.com/r/example/boom): daemon went '
                 'away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '❌ [boom](https://hub.docker.com/r/example/boom): daemon went '
                 'away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end',
                 '<edit> ⏳ Updating · 8/9 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device\n'
                 '🧹 local: emergency cleanup after running out of disk — '
                 'Reclaimed 1.2 GB\n'
                 '❌ [boom](https://hub.docker.com/r/example/boom): daemon went '
                 'away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end\n'
                 '⏳ [pg](https://hub.docker.com/_/postgres)',
                 '<edit> ⏳ Updating · 9/9 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device\n'
                 '🧹 local: emergency cleanup after running out of disk — '
                 'Reclaimed 1.2 GB\n'
                 '❌ [boom](https://hub.docker.com/r/example/boom): daemon went '
                 'away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end\n'
                 '✅ [pg](https://hub.docker.com/_/postgres): OK (🗓️ 2026-04-04 '
                 '→ 2026-11-20, 📦 90 MB)',
                 '<edit> *Update Result* · `local`:\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device\n'
                 '🧹 local: emergency cleanup after running out of disk — '
                 'Reclaimed 1.2 GB\n'
                 '❌ [boom](https://hub.docker.com/r/example/boom): daemon went '
                 'away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end\n'
                 '✅ [pg](https://hub.docker.com/_/postgres): OK (🗓️ 2026-04-04 '
                 '→ 2026-11-20, 📦 90 MB)',
                 '*Update Result* · `local`: 4 updated · 4 failed · 2 skipped'],
         'raised': None},
    ('telegram', 'tap h2'):
        {'events': ['update_container@local:h2'],
         'out': ['⏳ Updating `h2`...',
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)',
                 '🔁 `h2` dependents restarted: `d2`'],
         'raised': None},
    ('telegram', 'tap h3'):
        {'events': ['update_container@local:h3'],
         'out': ['⏳ Updating `h3`...',
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)',
                 '❌ `h3` dependents: 1 FAILED\n   • `d3`: exit 1\n🔁 0 ok (—)'],
         'raised': None},
    ('telegram', 'tap db'):
        {'events': ['update_container@local:db'],
         'out': ['⏳ Updating `db`...',
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back',
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`'],
         'raised': None},
    ('telegram', 'tap full'):
        {'events': ['update_container@local:full', 'cleanup_images@local'],
         'out': ['⏳ Updating `full`...',
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device',
                 '🧹 local: emergency cleanup after running out of disk — '
                 'Reclaimed 1.2 GB'],
         'raised': None},
    ('telegram', 'tap boom'):
        {'events': ['update_container@local:boom'],
         'out': ['⏳ Updating `boom`...',
                 '❌ [boom](https://hub.docker.com/r/example/boom): daemon went '
                 'away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end'],
         'raised': None},
    ('telegram', 'tap lab1'):
        {'events': [],
         'out': ['⏳ Updating `lab1`...',
                 '📌 `lab1`: has a `docksentry.pin` label — not updated.'],
         'raised': None},
    ('telegram', 'tap nas/web'):
        {'events': ['update_container@nas:web'],
         'out': ['⏳ Updating `web @nas`...',
                 '✅ [web](https://github.com/example/web/releases/latest) '
                 "@nas: ⚠ Updated but still 'starting' after our wait — left "
                 'running. (🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB)'],
         'raised': None},
    ('telegram', 'tap nas/media'):
        {'events': ['update_container@nas:media'],
         'out': ['⏳ Updating `media @nas`...',
                 '❌ [media](https://hub.docker.com/r/jellyfin/jellyfin) @nas: '
                 'ssh: connection reset by peer'],
         'raised': None},
    ('telegram', 'tap nas/full2'):
        {'events': ['update_container@nas:full2', 'cleanup_images@nas'],
         'out': ['⏳ Updating `full2 @nas`...',
                 '❌ [full2](https://hub.docker.com/r/example/full) @nas: '
                 'Error: no space left on device',
                 '🧹 Cleanup attempt failed: prune refused by the daemon'],
         'raised': None},
    ('telegram', 'drain h3 full nas/web'):
        {'events': ['update_container@local:h3',
                    'update_container@local:full',
                    'cleanup_images@local',
                    'update_container@nas:web'],
         'out': ['⏳ Updating · 0/2 · `local`\n\n⏳ `h3`\n· `full`',
                 '<edit> ⏳ Updating · 1/2 · `local`\n'
                 '\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '· `full`',
                 '<edit> ⏳ Updating · 1/2 · `local`\n'
                 '\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '· `full`',
                 '❌ `h3` dependents: 1 FAILED\n   • `d3`: exit 1\n🔁 0 ok (—)',
                 '<edit> ⏳ Updating · 1/2 · `local`\n'
                 '\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '⏳ `full`',
                 '<edit> ⏳ Updating · 2/2 · `local`\n'
                 '\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device',
                 '<edit> ⏳ Updating · 2/2 · `local`\n'
                 '\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device\n'
                 '🧹 local: emergency cleanup after running out of disk — '
                 'Reclaimed 1.2 GB',
                 '<edit> *Update Result* · `local`:\n'
                 '\n'
                 '✅ [h3](https://hub.docker.com/r/example/h3): OK (🗓️ '
                 '2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                 '❌ `h3` dependents: 1 FAILED\n'
                 '   • `d3`: exit 1\n'
                 '🔁 0 ok (—)\n'
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device\n'
                 '🧹 local: emergency cleanup after running out of disk — '
                 'Reclaimed 1.2 GB',
                 '*Update Result* · `local`: 1 updated · 2 failed\n'
                 '❌ [full](https://hub.docker.com/r/example/full): Error: '
                 'failed to register layer: write /var/lib/docker/x: no space '
                 'left on device',
                 '⏳ Updating · 0/1 · `nas`\n\n⏳ `web`',
                 '<edit> ⏳ Updating · 1/1 · `nas`\n'
                 '\n'
                 '✅ [web](https://github.com/example/web/releases/latest): ⚠ '
                 "Updated but still 'starting' after our wait — left running. "
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB)',
                 '<edit> *Update Result* · `nas`:\n'
                 '\n'
                 '✅ [web](https://github.com/example/web/releases/latest): ⚠ '
                 "Updated but still 'starting' after our wait — left running. "
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB)',
                 '*Update Result* · `nas`: 1 updated'],
         'raised': None},
    ('telegram', 'drain db app'):
        {'events': ['update_container@local:db'],
         'out': ['⏳ Updating · 0/2 · `local`\n\n⏳ `db`\n· `app`',
                 '<edit> ⏳ Updating · 1/2 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '· `app`',
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back',
                 '<edit> ⏳ Updating · 1/2 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '· `app`',
                 '⚠️ Skipped the rest of group `g1` after the failure above: '
                 '`app`. They update in order for a reason — fix the one that '
                 'failed first.',
                 '<edit> *Update Result* · `local`:\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`',
                 '*Update Result* · `local`: 1 failed'],
         'raised': None},
    ('telegram', 'drain lab1 boom'):
        {'events': ['update_container@local:boom'],
         'out': ['📌 `lab1` has a `docksentry.pin` label — its queued update '
                 'did not run.',
                 '⏳ Updating · 0/1 · `local`\n\n⏳ `boom`',
                 '<edit> ⏳ Updating · 1/1 · `local`\n'
                 '\n'
                 '❌ [boom](https://hub.docker.com/r/example/boom): daemon went '
                 'away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end',
                 '<edit> *Update Result* · `local`:\n'
                 '\n'
                 '❌ [boom](https://hub.docker.com/r/example/boom): daemon went '
                 'away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end',
                 '*Update Result* · `local`: 1 failed\n'
                 '❌ [boom](https://hub.docker.com/r/example/boom): daemon went '
                 'away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end'],
         'raised': None},
    ('telegram', 'scheduled local'):
        {'events': ['update_container@local:db',
                    'cleanup_images@local',
                    'update_container@local:h2',
                    'update_container@local:web'],
         'out': ['⚡ Auto-updating 6 container(s): `web`, `db`, `app`, `side`, '
                 '`h2`, `pg`',
                 '<edit> ⚡ Auto-updating · 0/6 · `local`\n'
                 '\n'
                 '⏳ [db](https://hub.docker.com/_/postgres)\n'
                 '· [app](https://hub.docker.com/r/example/app)\n'
                 '· [side](https://hub.docker.com/r/example/side)\n'
                 '· [h2](https://hub.docker.com/r/example/h2)\n'
                 '· [web](https://github.com/example/web/releases/latest)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '<edit> ⚡ Auto-updating · 1/6 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '· [app](https://hub.docker.com/r/example/app)\n'
                 '· [side](https://hub.docker.com/r/example/side)\n'
                 '· [h2](https://hub.docker.com/r/example/h2)\n'
                 '· [web](https://github.com/example/web/releases/latest)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back',
                 '<edit> ⚡ Auto-updating · 3/6 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏳ [h2](https://hub.docker.com/r/example/h2)\n'
                 '· [web](https://github.com/example/web/releases/latest)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '<edit> ⚡ Auto-updating · 4/6 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '· [web](https://github.com/example/web/releases/latest)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '<edit> ⚡ Auto-updating · 4/6 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '⏳ [web](https://github.com/example/web/releases/latest)\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '<edit> ⚡ Auto-updating · 5/6 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '· [pg](https://hub.docker.com/_/postgres)',
                 '<edit> ⚡ Auto-updating · 6/6 · `local`\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '⏸ [pg](https://hub.docker.com/_/postgres): major bump 16.1.0 '
                 '→ 17.0.0 — confirmation required',
                 '<edit> ⚡ Auto-update complete · `local`: 2 updated · 1 '
                 'failed · 1 awaiting confirmation · 2 skipped\n'
                 '\n'
                 '❌ [db](https://hub.docker.com/_/postgres): Health check '
                 'failed (state=running, health=unhealthy) — rolled back\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '🔁 head rollback — dependents kicked: 🔁 `db` dependents '
                 'restarted: `app`, `side`\n'
                 '⏭ [app](https://hub.docker.com/r/example/app): skipped '
                 '(group `g1` aborted earlier)\n'
                 '⏭ [side](https://hub.docker.com/r/example/side): skipped '
                 '(group `g1` aborted earlier)\n'
                 '✅ [h2](https://hub.docker.com/r/example/h2): OK (🗓️ new '
                 'build from 2026-11-20, 📦 7 MB)\n'
                 '🔁 `h2` dependents restarted: `d2`\n'
                 '✅ [web](https://github.com/example/web/releases/latest): OK '
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 → v1.26.0))\n'
                 '⏸ [pg](https://hub.docker.com/_/postgres): major bump 16.1.0 '
                 '→ 17.0.0 — confirmation required',
                 '⚡ Auto-update complete · `local`: 2 updated · 1 failed · 1 '
                 'awaiting confirmation · 2 skipped',
                 '⚠️ *Major update for* `pg`\n'
                 '  16.1.0 → *17.0.0*\n'
                 '\n'
                 'Major version bumps can break configs. Confirm to proceed.  '
                 '[2 buttons]'],
         'raised': None,
         'returned': 2},
    ('telegram', 'scheduled nas'):
        {'events': ['update_container@nas:web',
                    'cleanup_images@local',
                    'update_container@nas:media',
                    'update_container@nas:full2',
                    'cleanup_images@nas'],
         'out': ['⚡ Auto-updating 3 container(s): `web` @nas, `media` @nas, '
                 '`full2` @nas',
                 '<edit> ⚡ Auto-updating · 0/3 · `nas`\n'
                 '\n'
                 '⏳ [web](https://github.com/example/web/releases/latest)\n'
                 '· [media](https://hub.docker.com/r/jellyfin/jellyfin)\n'
                 '· [full2](https://hub.docker.com/r/example/full)',
                 '<edit> ⚡ Auto-updating · 1/3 · `nas`\n'
                 '\n'
                 '✅ [web](https://github.com/example/web/releases/latest): ⚠ '
                 "Updated but still 'starting' after our wait — left running. "
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB)\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '· [media](https://hub.docker.com/r/jellyfin/jellyfin)\n'
                 '· [full2](https://hub.docker.com/r/example/full)',
                 '<edit> ⚡ Auto-updating · 1/3 · `nas`\n'
                 '\n'
                 '✅ [web](https://github.com/example/web/releases/latest): ⚠ '
                 "Updated but still 'starting' after our wait — left running. "
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB)\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '⏳ [media](https://hub.docker.com/r/jellyfin/jellyfin)\n'
                 '· [full2](https://hub.docker.com/r/example/full)',
                 '<edit> ⚡ Auto-updating · 2/3 · `nas`\n'
                 '\n'
                 '✅ [web](https://github.com/example/web/releases/latest): ⚠ '
                 "Updated but still 'starting' after our wait — left running. "
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB)\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '❌ [media](https://hub.docker.com/r/jellyfin/jellyfin): ssh: '
                 'connection reset by peer\n'
                 '· [full2](https://hub.docker.com/r/example/full)',
                 '❌ [media](https://hub.docker.com/r/jellyfin/jellyfin) @nas: '
                 'ssh: connection reset by peer',
                 '<edit> ⚡ Auto-updating · 2/3 · `nas`\n'
                 '\n'
                 '✅ [web](https://github.com/example/web/releases/latest): ⚠ '
                 "Updated but still 'starting' after our wait — left running. "
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB)\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '❌ [media](https://hub.docker.com/r/jellyfin/jellyfin): ssh: '
                 'connection reset by peer\n'
                 '⏳ [full2](https://hub.docker.com/r/example/full)',
                 '<edit> ⚡ Auto-updating · 3/3 · `nas`\n'
                 '\n'
                 '✅ [web](https://github.com/example/web/releases/latest): ⚠ '
                 "Updated but still 'starting' after our wait — left running. "
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB)\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '❌ [media](https://hub.docker.com/r/jellyfin/jellyfin): ssh: '
                 'connection reset by peer\n'
                 '❌ [full2](https://hub.docker.com/r/example/full): Error: no '
                 'space left on device\n'
                 '🧹 Cleanup attempt failed: prune refused by the daemon',
                 '<edit> ⚡ Auto-update complete · `nas`: 1 updated · 2 failed\n'
                 '\n'
                 '✅ [web](https://github.com/example/web/releases/latest): ⚠ '
                 "Updated but still 'starting' after our wait — left running. "
                 '(🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB)\n'
                 '🧹 Local disk at 91% (≥85%) — cleaned between updates: '
                 'Reclaimed 1.2 GB\n'
                 '❌ [media](https://hub.docker.com/r/jellyfin/jellyfin): ssh: '
                 'connection reset by peer\n'
                 '❌ [full2](https://hub.docker.com/r/example/full): Error: no '
                 'space left on device\n'
                 '🧹 Cleanup attempt failed: prune refused by the daemon',
                 '⚡ Auto-update complete · `nas`: 1 updated · 2 failed\n'
                 '❌ [full2](https://hub.docker.com/r/example/full): Error: no '
                 'space left on device'],
         'raised': None,
         'returned': 1},
    ('discord', '/update container:db'):
        {'escapes': [],
         'pending': ['web@local',
                     'app@local',
                     'side@local',
                     'h2@local',
                     'h3@local',
                     'full@local',
                     'boom@local',
                     'pinned1@local',
                     'pg@local',
                     'lab1@local',
                     'web@nas',
                     'media@nas',
                     'full2@nas'],
         'steps': [{'events': ['update_container@local:db',
                               'cleanup_images@local'],
                    'out': ['<ack deferred ephemeral>',
                            '<edit> ⏳ Working on it — this can take a few '
                            'minutes.\n'
                            "If it runs past Discord's reply window I will "
                            'post the result in the channel instead.',
                            '[rest] <channel chan-1>   embeds=[{"title": "❌ '
                            'Update FAILED: db", "description": '
                            '"[**db**](https://hub.docker.com/_/postgres) '
                            '(`postgres:16`)\\nHealth check failed '
                            '(state=running, health=unhealthy) — rolled '
                            'back"}]',
                            '<edit> **Update**\n'
                            '❌ [db](https://hub.docker.com/_/postgres): Health '
                            'check failed (state=running, health=unhealthy) — '
                            'rolled back\n'
                            '🧹 Local disk at 91% (≥85%) — cleaned between '
                            'updates: Reclaimed 1.2 GB\n'
                            '🔁 head rollback — dependents kicked: 🔁 `db` '
                            'dependents restarted: `app`, `side`  []'],
                    'raised': None}]},
    ('discord', '/update container:h3'):
        {'escapes': [],
         'pending': ['web@local',
                     'db@local',
                     'app@local',
                     'side@local',
                     'h2@local',
                     'full@local',
                     'boom@local',
                     'pinned1@local',
                     'pg@local',
                     'lab1@local',
                     'web@nas',
                     'media@nas',
                     'full2@nas'],
         'steps': [{'events': ['update_container@local:h3',
                               'cleanup_images@local'],
                    'out': ['<ack deferred ephemeral>',
                            '<edit> ⏳ Working on it — this can take a few '
                            'minutes.\n'
                            "If it runs past Discord's reply window I will "
                            'post the result in the channel instead.',
                            '[rest] <channel chan-1>   embeds=[{"title": "✅ '
                            'Update OK: h3", "description": '
                            '"[**h3**](https://hub.docker.com/r/example/h3) '
                            '(`example/h3:3.0`)\\nOK (🗓️ 2026-03-03 → '
                            '2026-11-20, 📦 7 MB)"}]',
                            '<edit> **Update**\n'
                            '✅ [h3](https://hub.docker.com/r/example/h3): OK '
                            '(🗓️ 2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                            '🧹 Local disk at 91% (≥85%) — cleaned between '
                            'updates: Reclaimed 1.2 GB\n'
                            '❌ `h3` dependents: 1 FAILED\n'
                            '   • `d3`: exit 1\n'
                            '🔁 0 ok (—)  []'],
                    'raised': None}]},
    ('discord', '/update container:full'):
        {'escapes': [],
         'pending': ['web@local',
                     'db@local',
                     'app@local',
                     'side@local',
                     'h2@local',
                     'h3@local',
                     'boom@local',
                     'pinned1@local',
                     'pg@local',
                     'lab1@local',
                     'web@nas',
                     'media@nas',
                     'full2@nas'],
         'steps': [{'events': ['update_container@local:full',
                               'cleanup_images@local'],
                    'out': ['<ack deferred ephemeral>',
                            '<edit> ⏳ Working on it — this can take a few '
                            'minutes.\n'
                            "If it runs past Discord's reply window I will "
                            'post the result in the channel instead.',
                            '[rest] <channel chan-1>   embeds=[{"title": "❌ '
                            'Update FAILED: full", "description": '
                            '"[**full**](https://hub.docker.com/r/example/full) '
                            '(`example/full:1.0`)\\nError: failed to register '
                            'layer: write /var/lib/docker/x: no space left on '
                            'device"}]',
                            '<edit> **Update**\n'
                            '❌ [full](https://hub.docker.com/r/example/full): '
                            'Error: failed to register layer: write '
                            '/var/lib/docker/x: no space left on device\n'
                            '🧹 local: emergency cleanup after running out of '
                            'disk — Reclaimed 1.2 GB  []'],
                    'raised': None}]},
    ('discord', '/update container:boom'):
        {'escapes': [],
         'pending': ['web@local',
                     'db@local',
                     'app@local',
                     'side@local',
                     'h2@local',
                     'h3@local',
                     'full@local',
                     'pinned1@local',
                     'pg@local',
                     'lab1@local',
                     'web@nas',
                     'media@nas',
                     'full2@nas'],
         'steps': [{'events': ['update_container@local:boom'],
                    'out': ['<ack deferred ephemeral>',
                            '<edit> ⏳ Working on it — this can take a few '
                            'minutes.\n'
                            "If it runs past Discord's reply window I will "
                            'post the result in the channel instead.',
                            '[rest] <channel chan-1>   embeds=[{"title": "❌ '
                            'Update FAILED: boom", "description": '
                            '"[**boom**](https://hub.docker.com/r/example/boom) '
                            '(`example/boom:1.0`)\\ndaemon went away: '
                            'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end"}]',
                            '<edit> **Update**\n'
                            '❌ [boom](https://hub.docker.com/r/example/boom): '
                            'daemon went away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx '
                            'the end  []'],
                    'raised': None}]},
    ('discord', '/update container:lab1'):
        {'escapes': [],
         'pending': ['web@local',
                     'db@local',
                     'app@local',
                     'side@local',
                     'h2@local',
                     'h3@local',
                     'full@local',
                     'boom@local',
                     'pinned1@local',
                     'pg@local',
                     'lab1@local',
                     'web@nas',
                     'media@nas',
                     'full2@nas'],
         'steps': [{'events': [],
                    'out': ['<ack deferred ephemeral>',
                            '<edit> ⏳ Working on it — this can take a few '
                            'minutes.\n'
                            "If it runs past Discord's reply window I will "
                            'post the result in the channel instead.',
                            '<edit> **Update**\n'
                            '📌 [lab1](https://hub.docker.com/r/example/lab): '
                            'has a `docksentry.pin` label — not updated.  []'],
                    'raised': None}]},
    ('discord', '/update container:web host:all'):
        {'escapes': [],
         'pending': ['db@local',
                     'app@local',
                     'side@local',
                     'h2@local',
                     'h3@local',
                     'full@local',
                     'boom@local',
                     'pinned1@local',
                     'pg@local',
                     'lab1@local',
                     'media@nas',
                     'full2@nas'],
         'steps': [{'events': ['update_container@local:web',
                               'cleanup_images@local',
                               'update_container@nas:web'],
                    'out': ['<ack deferred ephemeral>',
                            '<edit> ⏳ Working on it — this can take a few '
                            'minutes.\n'
                            "If it runs past Discord's reply window I will "
                            'post the result in the channel instead.',
                            '[rest] <channel chan-1>   embeds=[{"title": "✅ '
                            'Update OK: web", "description": '
                            '"[**web**](https://github.com/example/web/releases/latest) '
                            '(`nginx:1.25`)\\nOK (🗓️ 2026-01-01 → 2026-11-20, '
                            '📦 10 MB (v1.25.0 → v1.26.0))"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "✅ '
                            'Update OK: web", "description": '
                            '"[**web**](https://github.com/example/web/releases/latest) '
                            "(`nginx:1.25`)\\n⚠ Updated but still 'starting' "
                            'after our wait — left running. (🗓️ 2026-01-01 → '
                            '2026-11-20, 📦 10 MB)"}]',
                            '<edit> **Update**\n'
                            '⚠️ No pending updates found. @dead\n'
                            '⚠️ No pending updates found. @refused\n'
                            '⚠️ No pending updates found. @flaky\n'
                            '✅ '
                            '[web](https://github.com/example/web/releases/latest): '
                            'OK (🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 '
                            '→ v1.26.0))\n'
                            '🧹 Local disk at 91% (≥85%) — cleaned between '
                            'updates: Reclaimed 1.2 GB\n'
                            '✅ '
                            '[web](https://github.com/example/web/releases/latest) '
                            "@nas: ⚠ Updated but still 'starting' after our "
                            'wait — left running. (🗓️ 2026-01-01 → 2026-11-20, '
                            '📦 10 MB)  []'],
                    'raised': None}]},
    ('discord', '/update container:media host:nas'):
        {'escapes': [],
         'pending': ['web@local',
                     'db@local',
                     'app@local',
                     'side@local',
                     'h2@local',
                     'h3@local',
                     'full@local',
                     'boom@local',
                     'pinned1@local',
                     'pg@local',
                     'lab1@local',
                     'web@nas',
                     'full2@nas'],
         'steps': [{'events': ['update_container@nas:media'],
                    'out': ['<ack deferred ephemeral>',
                            '<edit> ⏳ Working on it — this can take a few '
                            'minutes.\n'
                            "If it runs past Discord's reply window I will "
                            'post the result in the channel instead.',
                            '[rest] <channel chan-1>   embeds=[{"title": "❌ '
                            'Update FAILED: media", "description": '
                            '"[**media**](https://hub.docker.com/r/jellyfin/jellyfin) '
                            '(`jellyfin/jellyfin:10.9`)\\nssh: connection '
                            'reset by peer"}]',
                            '<edit> **Update**\n'
                            '❌ '
                            '[media](https://hub.docker.com/r/jellyfin/jellyfin) '
                            '@nas: ssh: connection reset by peer  []'],
                    'raised': None}]},
    ('discord', '/updateall + press'):
        {'escapes': [],
         'pending': ['pinned1@local',
                     'lab1@local',
                     'web@nas',
                     'media@nas',
                     'full2@nas'],
         'steps': [{'events': [],
                    'out': ['<ack deferred ephemeral>',
                            '<edit> ⏳ Working on it — this can take a few '
                            'minutes.\n'
                            "If it runs past Discord's reply window I will "
                            'post the result in the channel instead.',
                            '<edit> ⚠ Update **11** container(s) on this '
                            'host?\n'
                            '• `web` — nginx:1.25\n'
                            '• `db` — postgres:16\n'
                            '• `app` — example/app:1.0\n'
                            '• `side` — example/side:1.0\n'
                            '• `h2` — example/h2:2.0\n'
                            '• `h3` — example/h3:3.0\n'
                            '• `full` — example/full:1.0\n'
                            '• `boom` — example/boom:1.0\n'
                            '• `pinned1` — example/pin:1.0\n'
                            '• `pg` — postgres:16.1.0\n'
                            '• `lab1` — example/lab:1.0\n'
                            '\n'
                            'Each one is pulled and recreated. Press the '
                            'button to go ahead.  [Update 11 '
                            'container(s)→ds:updateall:<tok1> | '
                            'Cancel→ds:cancel:<tok1>]'],
                    'raised': None},
                   {'events': ['update_container@local:db',
                               'cleanup_images@local',
                               'update_container@local:h2',
                               'update_container@local:h3',
                               'update_container@local:web',
                               'update_container@local:full',
                               'cleanup_images@local',
                               'update_container@local:boom',
                               'update_container@local:pg'],
                    'out': ['<ack deferred ephemeral>',
                            '<edit> ⏳ Working on it — this can take a few '
                            'minutes.\n'
                            "If it runs past Discord's reply window I will "
                            'post the result in the channel instead.',
                            '<edit itok1> ⏳ Confirmed — working on it…  []',
                            '[rest] <channel chan-1>   embeds=[{"title": "❌ '
                            'Update FAILED: db", "description": '
                            '"[**db**](https://hub.docker.com/_/postgres) '
                            '(`postgres:16`)\\nHealth check failed '
                            '(state=running, health=unhealthy) — rolled '
                            'back"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "✅ '
                            'Update OK: h2", "description": '
                            '"[**h2**](https://hub.docker.com/r/example/h2) '
                            '(`example/h2:2.0`)\\nOK (🗓️ new build from '
                            '2026-11-20, 📦 7 MB)"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "✅ '
                            'Update OK: h3", "description": '
                            '"[**h3**](https://hub.docker.com/r/example/h3) '
                            '(`example/h3:3.0`)\\nOK (🗓️ 2026-03-03 → '
                            '2026-11-20, 📦 7 MB)"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "✅ '
                            'Update OK: web", "description": '
                            '"[**web**](https://github.com/example/web/releases/latest) '
                            '(`nginx:1.25`)\\nOK (🗓️ 2026-01-01 → 2026-11-20, '
                            '📦 10 MB (v1.25.0 → v1.26.0))"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "❌ '
                            'Update FAILED: full", "description": '
                            '"[**full**](https://hub.docker.com/r/example/full) '
                            '(`example/full:1.0`)\\nError: failed to register '
                            'layer: write /var/lib/docker/x: no space left on '
                            'device"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "❌ '
                            'Update FAILED: boom", "description": '
                            '"[**boom**](https://hub.docker.com/r/example/boom) '
                            '(`example/boom:1.0`)\\ndaemon went away: '
                            'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "✅ '
                            'Update OK: pg", "description": '
                            '"[**pg**](https://hub.docker.com/_/postgres) '
                            '(`postgres:16.1.0`)\\nOK (🗓️ 2026-04-04 → '
                            '2026-11-20, 📦 90 MB)"}]',
                            '<edit> **Update all**\n'
                            '❌ [db](https://hub.docker.com/_/postgres): Health '
                            'check failed (state=running, health=unhealthy) — '
                            'rolled back\n'
                            '🧹 Local disk at 91% (≥85%) — cleaned between '
                            'updates: Reclaimed 1.2 GB\n'
                            '🔁 head rollback — dependents kicked: 🔁 `db` '
                            'dependents restarted: `app`, `side`\n'
                            '⏭ [app](https://hub.docker.com/r/example/app): '
                            'skipped (group `g1` aborted earlier)\n'
                            '⏭ [side](https://hub.docker.com/r/example/side): '
                            'skipped (group `g1` aborted earlier)\n'
                            '✅ [h2](https://hub.docker.com/r/example/h2): OK '
                            '(🗓️ new build from 2026-11-20, 📦 7 MB)\n'
                            '🔁 `h2` dependents restarted: `d2`\n'
                            '✅ [h3](https://hub.docker.com/r/example/h3): OK '
                            '(🗓️ 2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                            '❌ `h3` dependents: 1 FAILED\n'
                            '   • `d3`: exit 1\n'
                            '🔁 0 ok (—)\n'
                            '✅ '
                            '[web](https://github.com/example/web/releases/latest): '
                            'OK (🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 '
                            '→ v1.26.0))\n'
                            '❌ [full](https://hub.docker.com/r/example/full): '
                            'Error: failed to register layer: write '
                            '/var/lib/docker/x: no space left on device\n'
                            '🧹 local: emergency cleanup after running out of '
                            'disk — Reclaimed 1.2 GB\n'
                            '❌ [boom](https://hub.docker.com/r/example/boom): '
                            'daemon went away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx '
                            'the end\n'
                            '📌 '
                            '[pinned1](https://hub.docker.com/r/example/pin): '
                            'pinned — not updated.\n'
                            '✅ [pg](https://hub.docker.com/_/postgres): OK (🗓️ '
                            '2026-04-04 → 2026-11-20, 📦 90 MB)\n'
                            '📌 [lab1](https://hub.docker.com/r/example/lab): '
                            'has a `docksentry.pin` label — not updated.  []'],
                    'raised': None}]},
    ('discord', '/updateall host:nas + press'):
        {'escapes': [],
         'pending': ['web@local',
                     'db@local',
                     'app@local',
                     'side@local',
                     'h2@local',
                     'h3@local',
                     'full@local',
                     'boom@local',
                     'pinned1@local',
                     'pg@local',
                     'lab1@local'],
         'steps': [{'events': [],
                    'out': ['<ack deferred ephemeral>',
                            '<edit> ⏳ Working on it — this can take a few '
                            'minutes.\n'
                            "If it runs past Discord's reply window I will "
                            'post the result in the channel instead.',
                            '<edit> ⚠ Update **3** container(s) on @nas?\n'
                            '• `web` @nas — nginx:1.25\n'
                            '• `media` @nas — jellyfin/jellyfin:10.9\n'
                            '• `full2` @nas — example/full:1.0\n'
                            '\n'
                            'Each one is pulled and recreated. Press the '
                            'button to go ahead.  [Update 3 '
                            'container(s)→ds:updateall:<tok1> | '
                            'Cancel→ds:cancel:<tok1>]'],
                    'raised': None},
                   {'events': ['update_container@nas:web',
                               'update_container@nas:media',
                               'update_container@nas:full2',
                               'cleanup_images@nas'],
                    'out': ['<ack deferred ephemeral>',
                            '<edit> ⏳ Working on it — this can take a few '
                            'minutes.\n'
                            "If it runs past Discord's reply window I will "
                            'post the result in the channel instead.',
                            '<edit itok1> ⏳ Confirmed — working on it…  []',
                            '[rest] <channel chan-1>   embeds=[{"title": "✅ '
                            'Update OK: web", "description": '
                            '"[**web**](https://github.com/example/web/releases/latest) '
                            "(`nginx:1.25`)\\n⚠ Updated but still 'starting' "
                            'after our wait — left running. (🗓️ 2026-01-01 → '
                            '2026-11-20, 📦 10 MB)"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "❌ '
                            'Update FAILED: media", "description": '
                            '"[**media**](https://hub.docker.com/r/jellyfin/jellyfin) '
                            '(`jellyfin/jellyfin:10.9`)\\nssh: connection '
                            'reset by peer"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "❌ '
                            'Update FAILED: full2", "description": '
                            '"[**full2**](https://hub.docker.com/r/example/full) '
                            '(`example/full:1.0`)\\nError: no space left on '
                            'device"}]',
                            '<edit> **Update all**\n'
                            '✅ '
                            '[web](https://github.com/example/web/releases/latest) '
                            "@nas: ⚠ Updated but still 'starting' after our "
                            'wait — left running. (🗓️ 2026-01-01 → 2026-11-20, '
                            '📦 10 MB)\n'
                            '❌ '
                            '[media](https://hub.docker.com/r/jellyfin/jellyfin) '
                            '@nas: ssh: connection reset by peer\n'
                            '❌ [full2](https://hub.docker.com/r/example/full) '
                            '@nas: Error: no space left on device\n'
                            '🧹 Cleanup attempt failed: prune refused by the '
                            'daemon  []'],
                    'raised': None}]},
    ('discord', '/updateall host:all + press'):
        {'escapes': [],
         'pending': ['pinned1@local', 'lab1@local'],
         'steps': [{'events': [],
                    'out': ['<ack deferred ephemeral>',
                            '<edit> ⏳ Working on it — this can take a few '
                            'minutes.\n'
                            "If it runs past Discord's reply window I will "
                            'post the result in the channel instead.',
                            '<edit> ⚠ Update **14** container(s) on this '
                            'host?\n'
                            '• `web` — nginx:1.25\n'
                            '• `db` — postgres:16\n'
                            '• `app` — example/app:1.0\n'
                            '• `side` — example/side:1.0\n'
                            '• `h2` — example/h2:2.0\n'
                            '• `h3` — example/h3:3.0\n'
                            '• `full` — example/full:1.0\n'
                            '• `boom` — example/boom:1.0\n'
                            '• `pinned1` — example/pin:1.0\n'
                            '• `pg` — postgres:16.1.0\n'
                            '• `lab1` — example/lab:1.0\n'
                            '• `web` @nas — nginx:1.25\n'
                            '• `media` @nas — jellyfin/jellyfin:10.9\n'
                            '• `full2` @nas — example/full:1.0\n'
                            '\n'
                            'Each one is pulled and recreated. Press the '
                            'button to go ahead.  [Update 14 '
                            'container(s)→ds:updateall:<tok1> | '
                            'Cancel→ds:cancel:<tok1>]'],
                    'raised': None},
                   {'events': ['update_container@local:db',
                               'cleanup_images@local',
                               'update_container@local:h2',
                               'update_container@local:h3',
                               'update_container@local:web',
                               'update_container@local:full',
                               'cleanup_images@local',
                               'update_container@local:boom',
                               'update_container@local:pg',
                               'update_container@nas:web',
                               'update_container@nas:media',
                               'update_container@nas:full2',
                               'cleanup_images@nas'],
                    'out': ['<ack deferred ephemeral>',
                            '<edit> ⏳ Working on it — this can take a few '
                            'minutes.\n'
                            "If it runs past Discord's reply window I will "
                            'post the result in the channel instead.',
                            '<edit itok1> ⏳ Confirmed — working on it…  []',
                            '[rest] <channel chan-1>   embeds=[{"title": "❌ '
                            'Update FAILED: db", "description": '
                            '"[**db**](https://hub.docker.com/_/postgres) '
                            '(`postgres:16`)\\nHealth check failed '
                            '(state=running, health=unhealthy) — rolled '
                            'back"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "✅ '
                            'Update OK: h2", "description": '
                            '"[**h2**](https://hub.docker.com/r/example/h2) '
                            '(`example/h2:2.0`)\\nOK (🗓️ new build from '
                            '2026-11-20, 📦 7 MB)"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "✅ '
                            'Update OK: h3", "description": '
                            '"[**h3**](https://hub.docker.com/r/example/h3) '
                            '(`example/h3:3.0`)\\nOK (🗓️ 2026-03-03 → '
                            '2026-11-20, 📦 7 MB)"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "✅ '
                            'Update OK: web", "description": '
                            '"[**web**](https://github.com/example/web/releases/latest) '
                            '(`nginx:1.25`)\\nOK (🗓️ 2026-01-01 → 2026-11-20, '
                            '📦 10 MB (v1.25.0 → v1.26.0))"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "❌ '
                            'Update FAILED: full", "description": '
                            '"[**full**](https://hub.docker.com/r/example/full) '
                            '(`example/full:1.0`)\\nError: failed to register '
                            'layer: write /var/lib/docker/x: no space left on '
                            'device"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "❌ '
                            'Update FAILED: boom", "description": '
                            '"[**boom**](https://hub.docker.com/r/example/boom) '
                            '(`example/boom:1.0`)\\ndaemon went away: '
                            'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx the end"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "✅ '
                            'Update OK: pg", "description": '
                            '"[**pg**](https://hub.docker.com/_/postgres) '
                            '(`postgres:16.1.0`)\\nOK (🗓️ 2026-04-04 → '
                            '2026-11-20, 📦 90 MB)"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "✅ '
                            'Update OK: web", "description": '
                            '"[**web**](https://github.com/example/web/releases/latest) '
                            "(`nginx:1.25`)\\n⚠ Updated but still 'starting' "
                            'after our wait — left running. (🗓️ 2026-01-01 → '
                            '2026-11-20, 📦 10 MB)"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "❌ '
                            'Update FAILED: media", "description": '
                            '"[**media**](https://hub.docker.com/r/jellyfin/jellyfin) '
                            '(`jellyfin/jellyfin:10.9`)\\nssh: connection '
                            'reset by peer"}]',
                            '[rest] <channel chan-1>   embeds=[{"title": "❌ '
                            'Update FAILED: full2", "description": '
                            '"[**full2**](https://hub.docker.com/r/example/full) '
                            '(`example/full:1.0`)\\nError: no space left on '
                            'device"}]',
                            '<edit> **Update all**\n'
                            '❌ [db](https://hub.docker.com/_/postgres): Health '
                            'check failed (state=running, health=unhealthy) — '
                            'rolled back\n'
                            '🧹 Local disk at 91% (≥85%) — cleaned between '
                            'updates: Reclaimed 1.2 GB\n'
                            '🔁 head rollback — dependents kicked: 🔁 `db` '
                            'dependents restarted: `app`, `side`\n'
                            '⏭ [app](https://hub.docker.com/r/example/app): '
                            'skipped (group `g1` aborted earlier)\n'
                            '⏭ [side](https://hub.docker.com/r/example/side): '
                            'skipped (group `g1` aborted earlier)\n'
                            '✅ [h2](https://hub.docker.com/r/example/h2): OK '
                            '(🗓️ new build from 2026-11-20, 📦 7 MB)\n'
                            '🔁 `h2` dependents restarted: `d2`\n'
                            '✅ [h3](https://hub.docker.com/r/example/h3): OK '
                            '(🗓️ 2026-03-03 → 2026-11-20, 📦 7 MB)\n'
                            '❌ `h3` dependents: 1 FAILED\n'
                            '   • `d3`: exit 1\n'
                            '🔁 0 ok (—)\n'
                            '✅ '
                            '[web](https://github.com/example/web/releases/latest): '
                            'OK (🗓️ 2026-01-01 → 2026-11-20, 📦 10 MB (v1.25.0 '
                            '→ v1.26.0))\n'
                            '❌ [full](https://hub.docker.com/r/example/full): '
                            'Error: failed to register layer: write '
                            '/var/lib/docker/x: no space left on device\n'
                            '🧹 local: emergency cleanup after running out of '
                            'disk — Reclaimed 1.2 GB\n'
                            '❌ [boom](https://hub.docker.com/r/example/boom): '
                            'daemon went away: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx '
                            'the end\n'
                            '📌 '
                            '[pinned1](https://hub.docker.com/r/example/pin): '
                            'pinned — not updated.\n'
                            '✅ [pg](https://hub.docker.com/_/postgres): OK (🗓️ '
                            '2026-04-04 → 2026-11-20, 📦 90 MB)\n'
                            '📌 [lab1](https://hub.docker.com/r/example/lab): '
                            'has a `docksentry.pin` label — not updated.\n'
                            '✅ '
                            '[web](https://github.com/example/web/releases/latest) '
                            "@nas: ⚠ Updated but still 'starting' after our "
                            'wait — left running. (🗓️ 2026-01-01 → 2026-11-20, '
                            '📦 10 MB)\n'
                            '❌ '
                            '[media](https://hub.docker.com/r/jellyfin/jellyfin) '
                            '@nas: ssh: connection reset by peer\n'
                            '❌ [full2](https://hub.docker.com/r/example/full) '
                            '@nas: Error: no space left on device\n'
                            '🧹 Cleanup attempt failed: prune refused by the '
                            'daemon  []'],
                    'raised': None}]},
}
# ── end of the generated table ──


def golden_checks():
    checks = {}
    got = _run_all()
    for key, rec in got.items():
        want = GOLDEN.get(key)
        checks[f"golden {' · '.join(key)}"] = (
            want == rec, f"got {rec!r}" if want != rec else "")
    for key in GOLDEN:
        if key not in got:
            checks[f"golden {' · '.join(key)} still has a row"] = (
                False, "row vanished")
    return checks


# ── the core itself ────────────────────────────────────────────────────
class _Raised:
    def __init__(self, e):
        self.name = type(e).__name__

    def __repr__(self):
        return f"<raised {self.name}>"


def _try(fn, *a, **kw):
    """`fn(*a)`, or what it raised — a check that is red, not a crash."""
    try:
        return fn(*a, **kw)
    except Exception as e:                              # noqa: BLE001
        return _Raised(e)


def _mods():
    try:
        import result_render
        import update_result
    except ImportError:
        return None, None
    return update_result, result_render


def _t(key, **kw):
    """A translator that shows what it was asked."""
    return f"<{key} " + " ".join(f"{k}={kw[k]}" for k in sorted(kw)) + ">"


def core_checks():
    checks = {}

    def add(label, ok, detail=""):
        checks[label] = (bool(ok), detail)

    R, render = _mods()
    if R is None:
        add("update_result and result_render exist", False, "ImportError")
        return checks
    web = {"name": "web", "image": "nginx:1", "host": "nas",
           "source_url": "https://example.org/web"}
    old = {"name": "db", "image": "pg:1"}            # no host key (pre-#7)
    ch = R.Change("2026-01-01", "2026-11-20", "10 MB", "1.0", "1.1")

    # ── what a Result carries ──
    r = _try(R.of_update, web, True, R.Detail("OK (x)", ch))
    add("an update that ran: updated, with its name, host and link",
        getattr(r, "kind", None) == R.UPDATED and r.name == "web"
        and r.host == "nas" and r.link == "https://example.org/web",
        repr(r))
    add("…its detail is the checker's words, its change the numbers",
        getattr(r, "detail", None) == "OK (x)"
        and type(r.detail) is str and r.change == ch, repr(r))
    r = _try(R.of_update, old, False, "boom")
    add("a failure: failed, no host for a pre-#7 entry, no link, no change",
        getattr(r, "kind", None) == R.FAILED and r.host is None
        and r.link == "" and r.change is None and r.detail == "boom",
        repr(r))
    r = _try(R.of_update, old, False, "boom", why="raised")
    add("…one that raised says so", getattr(r, "why", None) == "raised",
        repr(r))
    r = _try(R.about, web, R.SKIPPED, "group_aborted", group="g1")
    add("a skipped one names its group", getattr(r, "kind", None)
        == R.SKIPPED and r.param("group") == "g1", repr(r))
    r = _try(R.about, web, R.HELD, "major", old="16", new="17")
    add("a held major names both versions", getattr(r, "kind", None)
        == R.HELD and (r.param("old"), r.param("new")) == ("16", "17"),
        repr(r))

    # ── counting by the data ──
    def counted(res):
        return getattr(res, "counted", _Raised(AttributeError()))
    add("each outcome counts as itself",
        [counted(R.Result(kind=k)) for k in R.COUNTED] == list(R.COUNTED))
    add("pinned or excluded is not counted",
        counted(R.Result(kind=R.KEPT, why="pinned")) is None)
    add("a dependents note counts as what its own line says",
        counted(R.note("dependents", text="❌ `h` dependents: 1 FAILED"))
        == R.FAILED
        and counted(R.note("dependents", text="🔁 `h` dependents "
                           "restarted: `d`")) is None)
    add("…the rollback note too, when its dependents failed",
        counted(R.note("rollback", text="❌ `h` dependents: 1 FAILED"))
        == R.FAILED)
    add("…a rollback note without failed dependents counts as nothing",
        counted(R.note("rollback", text="🔁 `h` dependents "
                       "restarted: `d`")) is None)
    add("a cleanup note is not counted",
        counted(R.note("cleanup_enospc", text="❌ odd")) is None)
    lie = R.Line("✅ reads like a success", R.Result(kind=R.FAILED))
    add("a batch's line is counted by its Result, not its glyph",
        _try(R.count, [lie]) == {"failed": 1})
    add("a line without one by its first glyph",
        _try(R.count, ["✅ a", " ⏭ b", "🔁 c", "❌ d"])
        == {"updated": 1, "skipped": 1, "failed": 1})
    add("a Line is still the text it says",
        lie == "✅ reads like a success" and isinstance(lie, str))

    # ── Telegram's words ──
    def tg(res, display=None):
        return _try(render.telegram, res, _t, display)
    want = {
        "updated": "✅ [web](https://example.org/web) @nas: OK (x)",
        "failed": "❌ `db`: boom",
        # B18: these three and the rollback note are translated; the
        # glyph stays in front, outside the sentence.
        "skipped": "⏭ <res_skipped group=g1 name=[web](https://example."
                   "org/web) @nas>",
        "held": "⏸ <res_major_held name=[web](https://example.org/web) "
                "@nas new=17 old=16>",
        "host_gone": "❌ <res_host_gone host=gone name=`db`>",
        "kept": "<update_held_pinned_label name=[web](https://example.org/"
                "web) @nas>",
        "enospc": "<cleanup_enospc host=nas message=freed>",
        "between": "<cleanup_between_updates message=m pct=91 "
                   "threshold=85>",
        "attempt": "<cleanup_attempt_failed error=e>",
        "dependents": "🔁 `h` dependents restarted: `d`",
        "rollback": "🔁 <res_head_rollback names=❌ x>",
    }
    got = {
        "updated": tg(R.of_update(web, True, R.Detail("OK (x)", ch))),
        "failed": tg(R.of_update(old, False, "boom")),
        "skipped": tg(R.about(web, R.SKIPPED, "group_aborted", group="g1")),
        "held": tg(R.about(web, R.HELD, "major", old="16", new="17")),
        "host_gone": tg(R.about(old, R.FAILED, "host_gone", host="gone")),
        "kept": tg(R.about(web, R.KEPT, "pinned_label")),
        "enospc": tg(R.note("cleanup_enospc", host="nas", message="freed")),
        "between": tg(R.note("cleanup_between_updates", pct=91,
                             threshold=85, message="m")),
        "attempt": tg(R.note("cleanup_attempt_failed", error="e")),
        "dependents": tg(R.note("dependents", name="h", text="🔁 `h` "
                                "dependents restarted: `d`")),
        "rollback": tg(R.note("rollback", name="h", text="❌ x")),
    }
    for k in want:
        add(f"Telegram words: {k}", got[k] == want[k],
            f"got {got[k]!r}")
    # …and in English they read as they always did.
    from i18n import get_translator
    en = get_translator("en")
    for k, res, line in (
            ("skipped", R.about(web, R.SKIPPED, "group_aborted", group="g1"),
             "⏭ [web](https://example.org/web) @nas: skipped (group `g1` "
             "aborted earlier)"),
            ("held", R.about(web, R.HELD, "major", old="16", new="17"),
             "⏸ [web](https://example.org/web) @nas: major bump 16 → 17 — "
             "confirmation required"),
            ("host_gone", R.about(old, R.FAILED, "host_gone", host="gone"),
             "❌ `db`: host `gone` is not managed any more — skipped rather "
             "than acting on the wrong machine"),
            ("rollback", R.note("rollback", name="h", text="❌ x"),
             "🔁 head rollback — dependents kicked: ❌ x")):
        got_en = _try(render.telegram, res, en)
        add(f"Telegram words in English: {k}", got_en == line,
            f"got {got_en!r}")
    seen = []
    named = tg(R.of_update(web, True, "OK"),
               display=lambda e: (seen.append(dict(e)), "NAME")[1])
    add("…a container is named by the display it is handed, from its entry",
        named == "✅ NAME: OK" and seen == [{
            "name": "web", "host": "nas",
            "source_url": "https://example.org/web"}], repr((named, seen)))
    add("…the glyph a counted line starts with is the one its kind counts "
        "by", all(R.GLYPHS.get(tg(R.Result(kind=k, name="x",
                                            why="w"))[:1]) == k
                  for k in R.COUNTED))
    add("names: link, plain, local host, remote host",
        [_try(render.name_md, *a) for a in (
            ("a", None, "https://x"), ("a", None, ""), ("a", "local", ""),
            ("a", "nas", ""), ("a", "nas", None))]
        == ["[a](https://x)", "`a`", "`a`", "`a` @nas", "`a` @nas"])

    # ── Discord's words ──
    for k, res in (("kept", R.about(web, R.KEPT, "excluded")),
                   ("updated", R.of_update(web, True, "OK"))):
        add(f"Discord words: {k}, in its own translator",
            _try(render.discord, res, _t) == _try(render.telegram, res, _t))
    try:
        from discord_bot import DiscordBot
        bot = DiscordBot.__new__(DiscordBot)
        bot.config = type("C", (), {"language": "de"})()
        out = _try(DiscordBot._result_lines, bot, [
            R.Line("stale text", R.about(web, R.KEPT, "excluded")),
            "a stand-in's plain line"])
        add("Discord renders the batch's lines from their Result",
            isinstance(out, list) and out[0] == render.telegram(
                R.about(web, R.KEPT, "excluded"),
                __import__("i18n").get_translator("de"))
            and out[1] == "a stand-in's plain line", repr(out))
    except Exception as e:                              # noqa: BLE001
        add("Discord renders the batch's lines from their Result", False,
            repr(e))
    # Before K3 Discord printed the engine's text as it was. A `*` in a
    # value — an exception's text, docker's stderr, a release link — must
    # still reach it as a `*`, not as Discord's `**` (review of K3).
    label = ("…a `*` in a value (cleanup error, docker's words, release "
             "link) reaches Discord as it was")
    try:
        from discord_bot import DiscordBot
        import i18n
        bot = DiscordBot.__new__(DiscordBot)
        bot.config = type("C", (), {"language": "en"})()
        starred = {"name": "web", "image": "nginx:1",
                   "source_url": "https://x.example/a*b*c"}
        rs = [R.note("cleanup_attempt_failed",
                     error="glob *.tar: file *x* busy"),
              R.note("cleanup_enospc", freed="1 GB", message="*foo* busy",
                     error="*e*", count=1, host="h", images=1, size="1 GB"),
              R.about(starred, R.KEPT, "pinned")]
        en = i18n.get_translator("en")
        want = [render.telegram(r, en) for r in rs]
        out = _try(DiscordBot._result_lines, bot,
                   [R.Line("stale", r) for r in rs])
        add(label, out == want and "*x*" in want[0]
            and "a*b*c" in want[2], repr((out, want)))
    except Exception as e:                              # noqa: BLE001
        add(label, False, repr(e))
    # …while the sentence's own bold is still Discord's.
    label = "…the sentence's own bold becomes Discord's, its values do not"
    try:
        from discord_bot import DiscordBot
        import i18n
        bot = DiscordBot.__new__(DiscordBot)
        bot.config = type("C", (), {"language": "en"})()
        real = i18n.get_translator
        i18n.get_translator = lambda lang="en": (
            lambda key, **kw: "*{x}* done".format(**kw) if kw
            else "*{x}* done")
        try:
            got = _try(lambda: bot.t_sentence("k", x="a*b*c"))
        finally:
            i18n.get_translator = real
        add(label, got == "**a*b*c** done", repr(got))
    except Exception as e:                              # noqa: BLE001
        add(label, False, repr(e))

    # ── the live status reads failures off the data ──
    try:
        import live_status
        got = _try(live_status.failures, [
            R.Line("✅ a", R.Result(kind=R.FAILED)),
            R.Line("❌ b", R.Result(kind=R.UPDATED)),
            R.Line("❌ c", R.note("dependents", text="❌ c")),
            "❌ plain", "✅ plain"], 0)
        add("the live status alerts on a Result's failure, not its glyph",
            got == ["✅ a", "❌ c", "❌ plain"], repr(got))
    except Exception as e:                              # noqa: BLE001
        add("the live status alerts on a Result's failure, not its glyph",
            False, repr(e))

    # ── the batch hands out the data ──
    checks.update(_batch_checks(R))
    return checks


def _batch_checks(R):
    checks = {}
    bot, _c, _b, log, data = _tg_world("multi")
    sink = io.StringIO()
    try:
        ch = R.Change("2026-01-01", "2026-11-20", "10 MB", "1.25.0",
                      "1.26.0")
        real = _checker(bot, "local").update_container

        def update_container(name, image, *a, **kw):
            ok, msg = real(name, image, *a, **kw)
            return ok, (R.Detail(msg, ch) if name == "web" else msg)
        _checker(bot, "local").update_container = update_container
        entries = _pending_of(bot, "local", BATCHES[0][2])
        with contextlib.redirect_stdout(sink):
            lines = _try(lambda: bot.engine._process_update_batch(
                entries, _checker(bot, "local"), auto=False)[0])
        got = [(getattr(getattr(x, "result", None), "kind", None),
                getattr(getattr(x, "result", None), "why", None),
                getattr(getattr(x, "result", None), "name", None))
               for x in (lines if isinstance(lines, list) else [])]
        want = [("failed", "", "db"), ("note", "cleanup_between_updates", ""),
                ("note", "rollback", "db"),
                ("skipped", "group_aborted", "app"),
                ("skipped", "group_aborted", "side"),
                ("updated", "", "h2"), ("note", "dependents", "h2"),
                ("updated", "", "h3"), ("note", "dependents", "h3"),
                ("updated", "", "web"), ("failed", "", "full"),
                ("note", "cleanup_enospc", ""), ("failed", "raised", "boom"),
                ("kept", "pinned", "pinned1"),
                ("kept", "pinned_label", "lab1")]
        checks["the batch hands out a Result for every line, in order"] = (
            got == want, f"got {got!r}")
        web = [x for x in (lines if isinstance(lines, list) else [])
               if getattr(getattr(x, "result", None), "name", "") == "web"]
        checks["…an update's line carries the change its checker measured"] \
            = (bool(web) and web[0].result.change == ch
               and web[0].result.host == "local"
               and web[0].result.link.startswith("https://"), repr(web))
        db = [x for x in (lines if isinstance(lines, list) else [])
              if getattr(getattr(x, "result", None), "why", "") == "rollback"]
        checks["…the rollback note carries its dependents' line"] = (
            bool(db) and db[0].result.text.startswith("🔁 `db` dependents"),
            repr(db))
        nas = _pending_of(bot, "nas", ("web",))
        with contextlib.redirect_stdout(sink):
            nl = _try(lambda: bot.engine._process_update_batch(
                nas + [dict(nas[0], name="ghost", host="vanished")],
                _checker(bot, "nas"), auto=False)[0])
        got = [(x.result.kind, x.result.why, x.result.host,
                x.result.param("host"))
               for x in (nl if isinstance(nl, list) else [])
               if getattr(x, "result", None) is not None]
        checks["…a host the engine no longer manages: failed, host_gone, "
               "with the host"] = (
            ("failed", "host_gone", "vanished", "vanished") in got, repr(got))
        # The engine's own `_display_name` names them: what tests stand
        # in for, and what every other Telegram message names with.
        bot.engine._display_name = lambda u: f"<{u['name']}>"
        with contextlib.redirect_stdout(sink):
            dl = _try(lambda: bot.engine._process_update_batch(
                _pending_of(bot, "local", ("web", "lab1")),
                _checker(bot, "local"), auto=False)[0])
        del bot.engine._display_name
        checks["…its lines name a container through the engine's "
               "_display_name"] = (
            isinstance(dl, list) and len(dl) >= 2
            and str(dl[0]).startswith("✅ <web>: ")
            and "<lab1>" in str(dl[-1]), repr(dl))
        pg = _pending_of(bot, "local", ("pg",))
        with contextlib.redirect_stdout(sink):
            pl = _try(lambda: bot.engine._process_update_batch(
                pg, _checker(bot, "local"), auto=True)[0])
        got = [(x.result.kind, x.result.why, x.result.param("old"),
                x.result.param("new"))
               for x in (pl if isinstance(pl, list) else [])
               if getattr(x, "result", None) is not None]
        checks["…a major held for confirmation: held, major, both "
               "versions"] = (
            got == [("held", "major", "16.1.0", "17.0.0")], repr(got))
    finally:
        shutil.rmtree(data, ignore_errors=True)
    return checks


#: (module, owner, method, what it must call, what it must not build itself)
_NO_PRIVATE_COPY = (
    ("update_engine", "UpdateEngine", "_process_update_batch",
     "update_result.Line(", ('"✅', '"❌', '"⏸', '"⏭', "self._t(",
                             "self._display_name(")),
    ("update_engine", "UpdateEngine", "_drain_entry",
     "update_result.of_update(", ("'✅'", "self._display_name(")),
    ("update_engine", "UpdateEngine", "run_keys",
     "update_result.of_update(", ("'✅'", "self._display_name(")),
    ("telegram_bot", "TelegramBot", "_report_single_update",
     "result_render.telegram(", ('"✅"', '"❌"')),
    ("discord_bot", "DiscordBot", "_cmd_update", "self._result_lines(",
     ("lines.extend(results)",)),
    ("discord_bot", "DiscordBot", "_do_updateall", "self._result_lines(",
     ("lines.extend(results)",)),
    ("update_engine", "UpdateEngine", "count_results",
     "update_result.count(", ("RESULT_GLYPHS.get",)),
)


def copy_checks():
    """No channel keeps a result line of its own next to the renderer."""
    import importlib
    import srcslice
    checks = {}
    for mod, owner, what, needs, gone in _NO_PRIVATE_COPY:
        module = importlib.import_module(mod)
        src = srcslice.method_source(getattr(module, owner), what,
                                     label=f"{owner}.{what}")
        label = f"{owner}.{what}"
        checks[f"{label} asks the core ({needs.rstrip('(')})"] = (
            src is not None and needs in src, "")
        for g in gone:
            checks[f"{label} has no {g!r} of its own"] = (
                src is not None and g not in src, "")
    return checks


def main():
    if "--snapshot" in sys.argv:
        snapshot()
        return 0
    checks = golden_checks()
    for part in (core_checks, copy_checks):
        try:
            checks.update(part())
        except Exception as e:                          # noqa: BLE001
            checks[f"{part.__name__} ran to the end"] = (
                False, f"raised {type(e).__name__}: {e}")
    bad = 0
    for name, (ok, why) in checks.items():
        print(("  ✅ " if ok else "  ❌ ") + name
              + ("" if ok else f"\n      {why[:1500]}"))
        bad += not ok
    print(f"\n{len(checks) - bad} passed, {bad} failed")
    print("PASS" if not bad else "FAIL")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
