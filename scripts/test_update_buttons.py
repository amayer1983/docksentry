#!/usr/bin/env python3
"""The "Updates Available" buttons sit two to a row, without the size (UX3).

Every container got a button of its own row, `🔄 web (182 MB)`, so six
updates made a keyboard seven rows tall, and the size stood twice: in
the line above (`📦 182 MB`) and on the button. My decision of
22.11.2026: two buttons to a row, no size on them (it is in the text),
the callback data unchanged.

What this holds, on a real `TelegramBot` and its real `notify_updates`
(the command matrix's fixture: a real store, the real i18n tables; only
Telegram's transport records instead of sending):

  * the container buttons come two to a row, an odd one alone in the
    last of them, and "Update all" / "Manual" stay a row of their own
    under them;
  * a button reads `🔄 name` (plus ` @host` in a message mixing hosts,
    as UX2 left it), no size — and the size is still in the message,
    each container's own;
  * the buttons keep the order of the lines, and each carries the same
    `update_one:` payload as before; "Update all" still carries the
    snapshot token, and that token still holds every container shown;
  * a tap marks its button ✅ where it sits, the other one of the pair
    stays beside it.
"""

import json
import os
import sys
import tempfile
import shutil

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_telegram_dispatch_matrix as m  # noqa: E402
import pending  # noqa: E402

checks = {}


def _bot(setup):
    bot = m.build(setup)[0]
    sent = []

    def send_message(text, reply_markup=None, auto=False, _held=False,
                     silent=False, once=False, single=False):
        sent.append((text, reply_markup))
        return {"ok": True, "result": {"message_id": len(sent)}}
    bot.send_message = send_message
    return bot, sent


def _u(name, host, size, image="nginx:1.25"):
    return {"name": name, "image": image, "host": host, "size": size,
            "created": "2026-01-01"}


def _notify(bot, sent, updates):
    del sent[:]
    bot.notify_updates([dict(u) for u in updates])
    return sent[0] if len(sent) == 1 else (None, None)


def _rows(kb):
    return (kb or {}).get("inline_keyboard") or []


def _shape(kb):
    """Row lengths of the container buttons, then the closing row's
    callback kinds — `[2, 1], ['update_all', 'update_skip']`."""
    rows = _rows(kb)
    if not rows:
        return None
    body = [len(r) for r in rows[:-1]]
    tail = [(b.get("callback_data") or "").split(":", 1)[0]
            for b in rows[-1]]
    return body, tail


def _buttons(kb):
    return [b for r in _rows(kb) for b in r
            if (b.get("callback_data") or "").startswith("update_one:")]


def _line_names(text):
    """The container names in the order the message lists them."""
    out = []
    for line in (text or "").splitlines():
        if line.startswith("• "):
            rest = line[2:]
            if rest.startswith("["):
                out.append(rest[1:rest.index("]")])
            else:
                out.append(rest.split("`")[1])
    return out


SIZES = {"web": "182 MB", "db": "95.3 MB", "cache": "31 MB",
         "proxy": "1.2 GB", "mail": "64 MB"}

m._TMP_ROOT = tempfile.mkdtemp(prefix="ux3-buttons-")
try:
    bot, sent = _bot("multi")
    t = bot.t

    # ── the layout, by count ──────────────────────────────────────────
    names = list(SIZES)
    for n, want in ((1, [1]), (2, [2]), (3, [2, 1]), (4, [2, 2]),
                    (5, [2, 2, 1])):
        text, kb = _notify(bot, sent, [_u(x, "local", SIZES[x])
                                       for x in names[:n]])
        checks[f"{n} update(s): container buttons in rows of {want}, "
               f"then Update all | Manual"] = (
            _shape(kb) == (want, ["update_all", "update_skip"]))

    # ── what a button says ────────────────────────────────────────────
    ups = [_u(x, "local", SIZES[x]) for x in names[:3]]
    text, kb = _notify(bot, sent, ups)
    btns = _buttons(kb)
    checks["a button reads `🔄 name`, nothing else"] = (
        [b["text"] for b in btns] == [f"🔄 {x}" for x in names[:3]])
    checks["…no size on any button"] = (
        len(btns) == 3 and not any(
            s in b["text"] or "MB" in b["text"] or "(" in b["text"]
            for b in btns for s in SIZES.values()))
    checks["…and the size is still in the message, each container's own"] = (
        text is not None
        and all(f"📦 {SIZES[x]}" in text for x in names[:3]))

    # ── order and payloads unchanged ──────────────────────────────────
    checks["the buttons keep the order of the lines"] = (
        _line_names(text) == names[:3]
        and [b["callback_data"] for b in btns]
        == [f"update_one:{x}" for x in _line_names(text)])
    last = _rows(kb)[-1] if _rows(kb) else []
    tok = ((last[0].get("callback_data") or "").split(":", 1)[1]
           if last and ":" in (last[0].get("callback_data") or "") else None)
    checks["Update all still carries the snapshot of every container shown"] = (
        tok is not None
        and [u["name"] for u in bot._update_snapshots.get(tok) or []]
        == names[:3]
        and last[0]["text"] == t("update_all_btn"))
    checks["…and Manual carries the same snapshot as Update all"] = (
        len(last) == 2 and last[1].get("callback_data") == f"update_skip:{tok}"
        and last[1]["text"] == t("manual_btn"))

    # ── a tap marks the button in its row, the partner stays beside it ─
    # The keyboard a tap leaves behind is rebuilt from the message's own
    # rows (`_rebuild_keyboard_without`), so a pair must stay a pair.
    after = bot._rebuild_keyboard_without("update_one:db", _rows(kb))
    rows = _rows(after)
    checks["a tap on the right one of a pair: ✅ in place, the left one beside it"] = (
        len(rows) == 3
        and [(b["text"], b["callback_data"]) for b in rows[0]]
        == [("🔄 web", "update_one:web"), ("✅ db", "noop")]
        and [b["callback_data"] for b in rows[1]] == ["update_one:cache"]
        and (rows[2][0].get("callback_data") or "").startswith("update_all:"))

    # ── a remote host, and a mixed message ────────────────────────────
    text, kb = _notify(bot, sent, [_u("web", "nas", "182 MB"),
                                   _u("db", "nas", "95.3 MB")])
    btns = _buttons(kb)
    checks["a remote host's buttons: `🔄 name`, two in one row, its payload"] = (
        _shape(kb) == ([2], ["update_all", "update_skip"])
        and [b["text"] for b in btns] == ["🔄 web", "🔄 db"]
        and [b["callback_data"] for b in btns]
        == ["update_one:nas/web", "update_one:nas/db"])

    text, kb = _notify(bot, sent, [_u("web", "local", "182 MB"),
                                   _u("web", "nas", "190 MB"),
                                   _u("db", "nas", "95.3 MB")])
    btns = _buttons(kb)
    checks["a mixed message: ` @host` stays, the size goes, rows of two"] = (
        _shape(kb) == ([2, 1], ["update_all", "update_skip"])
        and [b["text"] for b in btns]
        == ["🔄 web", "🔄 web @nas", "🔄 db @nas"]
        and [b["callback_data"] for b in btns]
        == ["update_one:web", "update_one:nas/web", "update_one:nas/db"]
        and "📦 190 MB" in (text or ""))

    # ── a single-host install ─────────────────────────────────────────
    bot, sent = _bot("none")
    text, kb = _notify(bot, sent, [_u(x, "local", SIZES[x])
                                   for x in names[:3]])
    checks["single host: the same rows of two, `🔄 name`"] = (
        _shape(kb) == ([2, 1], ["update_all", "update_skip"])
        and [b["text"] for b in _buttons(kb)]
        == [f"🔄 {x}" for x in names[:3]])

    # ── tokens: unique per start, and a capped store ──────────────────
    # A token from a message sent before a restart must name nothing
    # after it (the counter starts at 1 again), and the store keeps 20.
    import secrets as _secrets
    _real_hex = _secrets.token_hex
    _boots = iter(["aa11", "bb22", "cc33"])
    _secrets.token_hex = lambda n=None: next(_boots)
    try:
        bot, sent = _bot("multi")
        bot._reset_snapshots()
        _notify(bot, sent, [_u("web", "local", 1)])
        _old = list(bot._update_snapshots)
        bot._reset_snapshots()
        _notify(bot, sent, [_u("db", "nas", 2)])
        _new = list(bot._update_snapshots)
    finally:
        _secrets.token_hex = _real_hex
    checks["a restart gives the snapshot tokens a new prefix, so an old "
           "message's token names nothing"] = (
        len(_old) == 1 and len(_new) == 1 and _old != _new
        and _old[0] not in bot._update_snapshots)
    # And the start itself, not `_reset_snapshots` called by hand: two
    # bots built the way a restart builds one, each with the same first
    # message, must not hand out the same token. Replacing the call in
    # `__init__` by the old inline start (prefix "") left the check above
    # green (rolled back by hand on 974813e).
    _boots2 = iter(["aa11", "bb22"])
    _secrets.token_hex = lambda n=None: next(_boots2)
    try:
        _b1, _s1 = _bot("multi")
        _b2, _s2 = _bot("multi")
        _notify(_b1, _s1, [_u("web", "local", 1)])
        _notify(_b2, _s2, [_u("web", "local", 1)])
        _t1 = list(getattr(_b1, "_update_snapshots", {}))
        _t2 = list(getattr(_b2, "_update_snapshots", {}))
    finally:
        _secrets.token_hex = _real_hex
    checks["two starts hand the same first message different tokens"] = (
        len(_t1) == 1 and len(_t2) == 1 and _t1 != _t2
        and _t1[0] not in _b2._update_snapshots)
    bot, sent = _bot("multi")
    # A prefix with letters in it, as token_hex gives most of the time.
    # Left to chance, an all-digit prefix (about 1 start in 7) lets a
    # numeric sort pass for the FIFO it is not.
    bot._snapshot_boot = "a3f0"
    toks = []
    err = None
    try:
        for i in range(25):
            _notify(bot, sent, [_u(f"c{i}", "local", 1)])
            toks.append(list(bot._update_snapshots)[-1])
    except Exception as e:                                  # noqa: BLE001
        err = e
    checks["25 update messages do not raise, and the store keeps 20"] = (
        err is None and len(bot._update_snapshots) == 20)
    checks["…the oldest five tokens are gone, the newest 20 stay"] = (
        err is None and not any(t_ in bot._update_snapshots
                                for t_ in toks[:5])
        and all(t_ in bot._update_snapshots for t_ in toks[5:]))

    # ── a card that could not be sent, delivered later ────────────────
    # The real send path and the real retry queue; only Telegram's API is
    # replaced, and the queue's clock handed in.
    import io as _io
    import contextlib as _ctx
    import notify_retry as _nr

    bot, checker = m.build("multi")[:2]
    log = []
    del bot.send_message
    wire = {"up": False}
    posted = []

    def api_call(method, data=None, *a, **k):
        if method != "sendMessage":
            return {"ok": True, "result": {}}
        if not wire["up"]:
            return None
        posted.append(dict(data))
        return {"ok": True, "result": {"message_id": 7}}
    bot.api_call = api_call
    bot.answer_callback = lambda cid, text: log.append(("toast", text))
    bot.remove_buttons = lambda c, i: log.append(("remove", i))
    ran = []
    bot.run_updates = lambda *a, **k: ran.append(k.get("updates"))
    orig_queue = _nr.queue
    clock = [0.0]
    _nr.queue = _nr.RetryQueue(clock=lambda: clock[0], wall=lambda: 0.0)
    try:
        with _ctx.redirect_stdout(_io.StringIO()):
            bot.notify_updates([_u("web", "local", "182 MB")])
            wire["up"] = True
            clock[0] = 120.0
            _nr.flush()
        card = posted[-1] if posted else {}
        markup = json.loads(card.get("reply_markup") or "{}")
        datas = [b.get("callback_data") or "" for r in _rows(markup) for b in r]
        checks["an update card delivered late still has its buttons"] = (
            "update_one:web" in datas
            and any(d.startswith("update_all:") for d in datas))
        # Twenty newer cards push its snapshot out of the store.
        crash = None
        try:
            with _ctx.redirect_stdout(_io.StringIO()):
                for i in range(20):
                    bot.notify_updates([_u(f"c{i}", "local", "1 MB")])
        except Exception as e:                              # noqa: BLE001
            crash = e
        checks["twenty newer cards after it do not raise"] = crash is None
        for kind in ("update_all", "update_skip"):
            data = next((d for d in datas if d.startswith(kind + ":")), "")
            del posted[:], log[:], ran[:]
            # What is listed as pending before the press, to be measured
            # after it.
            listed = [_u("web", "local", "182 MB"), _u("db", "nas", "1 MB")]
            pending.write(bot.config.pending_file, listed)
            with _ctx.redirect_stdout(_io.StringIO()):
                bot._handle_callback(
                    {"id": "cb", "data": data, "from": {"id": int(m.USER)},
                     "message": {"message_id": 7,
                                 "chat": {"id": int(m.CHAT)},
                                 "reply_markup": markup}}, checker)
            said = [p.get("text") for p in posted]
            if kind == "update_all":
                checks["…and with its snapshot gone, Update all on it "
                       "answers 'expired' and updates nothing"] = (
                    ("toast", bot.t("update_snapshot_stale")) in log
                    and said == [bot.t("update_snapshot_stale_msg")]
                    and ran == [])
            else:
                checks["…and Manual on it answers as under any expired "
                       "card, and updates nothing"] = (
                    ("toast", bot.t("ok_manual_cb")) in log
                    and said == [bot.t("manual_message")] and ran == [])
                checks["…and removes nothing from the pending list, whose "
                       "entries its snapshot no longer names"] = (
                    pending.read(bot.config.pending_file) == listed)

        # ── a reply to one person's command, delivered late ───────────
        # The buttons under it are that person's alone, late or not.
        kb = {"inline_keyboard": [[
            {"text": "Stop", "callback_data": "lifecycle:stop:web"}]]}
        cb = {"id": "cb"}

        def press(user, data="lifecycle:stop:web", mid=7):
            with _ctx.redirect_stdout(_io.StringIO()):
                return bot._button_refused(cb, data, user, mid)

        def late(user_id):
            bot._button_owners = None
            posted.clear()
            wire["up"] = False
            with _ctx.redirect_stdout(_io.StringIO()):
                bot._remember_owner(
                    bot.send_message("the card", reply_markup=kb), user_id)
                wire["up"] = True
                clock[0] += 120.0
                _nr.flush()
            return len(posted)

        sent_late = late("42")
        checks["a reply with owner-only buttons that arrives late is still "
               "its asker's: another user's press is refused"] = (
            sent_late == 1 and press("99"))
        checks["…and the asker's press is not"] = not press("42")
        sent_late = late(None)
        checks["a late message nobody asked for stays open to every "
               "allowed user"] = sent_late == 1 and not press("99")
        # A message that was not held says nothing about the one before.
        late("42")
        bot._button_owners = None
        with _ctx.redirect_stdout(_io.StringIO()):
            wire["up"] = False
            bot.send_message("lost", reply_markup=kb)
            bot.send_message("status", once=True)
            bot._remember_owner(False, "55")
            wire["up"] = True
            clock[0] += 120.0
            _nr.flush()
        checks["a send that held nothing gives its asker to no earlier "
               "message"] = not press("99")
    finally:
        _nr.queue = orig_queue
finally:
    shutil.rmtree(m._TMP_ROOT, ignore_errors=True)

# ── verdict ────────────────────────────────────────────────────────────
print("UX3 — the \"Updates Available\" buttons, two to a row, no size")
failed = 0
for name, ok in checks.items():
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    failed += not ok
print(f"{len(checks) - failed}/{len(checks)} passed")
sys.exit(1 if failed else 0)
