#!/usr/bin/env python3
"""The "Updates Available" message names its host in the heading (UX2).

With several hosts, `/check` sends one Telegram notification per host,
and the host only showed as ` @nas` at the end of every container line
and every button — and not at all for the local one. My decision of
22.11.2026: the heading says how many and where ("🔄 6 Updates ·
local"), and the `@host` on the lines goes away in that message.

What this holds, on a real `TelegramBot` and its real `notify_updates`
(the command matrix's fixture: five hosts, a real store, the real
i18n tables; only Telegram's transport records instead of sending):

  * a message about one host, with several managed: the heading carries
    the count and the host, neither the lines nor the buttons carry
    `@host`, the buttons still update that host's container;
  * a message mixing hosts (the Web UI's check sends one): no host in
    the heading, and the remote lines and buttons keep their `@host` —
    there it is the only thing that tells two `web`s apart;
  * a single-host install (no registry, or a registry with only the
    local host): the count, no host;
  * one update and several read differently, in every language.
"""

import os
import sys
import tempfile
import shutil

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_telegram_dispatch_matrix as m  # noqa: E402

checks = {}
LANGS = "ar de en es fr hi it ja ko nl pl pt ru tr uk zh".split()


def _bot(setup):
    bot = m.build(setup)[0]
    sent = []

    def send_message(text, reply_markup=None, auto=False, _held=False,
                     silent=False, once=False, single=False):
        sent.append((text, reply_markup))
        return {"ok": True, "result": {"message_id": len(sent)}}
    bot.send_message = send_message
    return bot, sent


def _u(name, host, image="nginx:1.25", size="10 MB"):
    return {"name": name, "image": image, "host": host, "size": size,
            "created": "2026-01-01"}


def _buttons(markup):
    return [b for r in (markup or {}).get("inline_keyboard") or []
            for b in r if (b.get("callback_data") or "").startswith(
                "update_one:")]


def _notify(bot, sent, updates):
    del sent[:]
    bot.notify_updates([dict(u) for u in updates])
    return sent[0] if len(sent) == 1 else (None, None)


m._TMP_ROOT = tempfile.mkdtemp(prefix="ux2-head-")
try:
    # ── several hosts, a message about one of them ────────────────────
    bot, sent = _bot("multi")
    t = bot.t
    text, kb = _notify(bot, sent, [_u("web", "local"),
                                   _u("db", "local", "postgres:16")])
    head = (text or "").split("\n", 1)[0]
    checks["one host of several: the heading is the count and the host"] = (
        head == t("updates_head_many", count=2) + " · `local`")
    checks["…and no container line carries an `@host`"] = (
        text is not None and "@" not in text)
    checks["…nor a button"] = (
        len(_buttons(kb)) == 2
        and all("@" not in b["text"] for b in _buttons(kb)))

    text, kb = _notify(bot, sent, [_u("web", "nas")])
    head = (text or "").split("\n", 1)[0]
    checks["a remote host's message: one update, its host in the heading"] = (
        head == t("updates_head_one", count=1) + " · `nas`")
    checks["…its line without ` @nas` (and still the container)"] = (
        text is not None and "@nas" not in text
        and ("`web`" in text or "[web](" in text))
    _b = _buttons(kb)
    checks["…its button without ` @nas`, still updating the NAS's web"] = (
        len(_b) == 1 and "@" not in _b[0]["text"] and "web" in _b[0]["text"]
        and _b[0]["callback_data"] == "update_one:nas/web")

    # ── several hosts in one message ──────────────────────────────────
    text, kb = _notify(bot, sent, [_u("web", "local"), _u("web", "nas")])
    head = (text or "").split("\n", 1)[0]
    checks["a mixed message: the count, no host in the heading"] = (
        head == t("updates_head_many", count=2))
    checks["…and the remote line keeps its ` @nas`"] = (
        text is not None and text.count(" @nas") == 1)
    _b = _buttons(kb)
    checks["…and so does the remote button"] = (
        len(_b) == 2 and sum(" @nas" in b["text"] for b in _b) == 1
        and {b["callback_data"] for b in _b}
        == {"update_one:web", "update_one:nas/web"})

    # ── single-host installs ──────────────────────────────────────────
    for setup, what in (("none", "no registry"),
                        ("one", "a registry with only the local host")):
        bot, sent = _bot(setup)
        text, kb = _notify(bot, sent, [_u("web", "local")])
        head = (text or "").split("\n", 1)[0]
        checks[f"single host ({what}): the count, no host"] = (
            head == bot.t("updates_head_one", count=1))
        text, kb = _notify(bot, sent, [_u("web", "local"),
                                       _u("db", "local", "postgres:16")])
        head = (text or "").split("\n", 1)[0]
        checks[f"…({what}) and with two: the many form"] = (
            head == bot.t("updates_head_many", count=2))

    # ── every language ────────────────────────────────────────────────
    from i18n import get_translator
    import json
    en = json.load(open(os.path.join(m.APP, "lang", "en.json"),
                        encoding="utf-8"))
    bad = []
    for lang in LANGS:
        tl = get_translator(lang)
        own = json.load(open(os.path.join(m.APP, "lang", f"{lang}.json"),
                             encoding="utf-8"))
        one, many = tl("updates_head_one", count=1), \
            tl("updates_head_many", count=6)
        if ("updates_head_one" not in own or "updates_head_many" not in own
                or not one.startswith("🔄 ") or not many.startswith("🔄 ")
                or "6" not in many or "{" in one + many
                or (lang != "en"
                    and many == en.get("updates_head_many",
                                       "").format(count=6))):
            bad.append(lang)
    checks["in all 16 languages: both headings, own words, the count in it"] = (
        bad == [])
    # The real message in each language: its heading is that language's.
    bot, sent = _bot("multi")
    wrong = []
    for lang in LANGS:
        bot.t = get_translator(lang)
        text, kb = _notify(bot, sent, [_u("web", "nas")])
        if (text or "").split("\n", 1)[0] != (
                bot.t("updates_head_one", count=1) + " · `nas`"):
            wrong.append(lang)
    checks["…and the message uses it, host appended, in every language"] = (
        wrong == [])
finally:
    shutil.rmtree(m._TMP_ROOT, ignore_errors=True)

# ── verdict ────────────────────────────────────────────────────────────
print("UX2 — the \"Updates Available\" heading names its host")
failed = 0
for name, ok in checks.items():
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    failed += not ok
print(f"{len(checks) - failed}/{len(checks)} passed")
sys.exit(1 if failed else 0)
