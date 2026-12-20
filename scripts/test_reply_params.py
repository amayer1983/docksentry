#!/usr/bin/env python3
"""Every core Reply supplies exactly the placeholders its template wants.

`/note web GPU box` answered "📝 Note on `web`: —". The extraction into
`container_flags` renamed the parameter from `text` to `note` while the
template in all sixteen languages still said `{text}`, and `i18n`
renders a missing placeholder as an em dash rather than raising. So the
note was saved correctly and the confirmation showed nothing — in both
chats at once, because both now go through the same core.

Nothing caught it: the language check compares KEYS between files, and
the container-flags test checks that the keys EXIST. Neither compares a
call site's parameters against the sentence it fills in.

Reading the keys needs care. They are not all literals — `set_note`
picks between `note_set` and `note_cleared` with a ternary, which is
exactly the shape my first version of this scan skipped, certifying
zero while the bug it was written for sat in the file.
"""
import ast
import json
import os
import string
import sys

APP = os.path.join(os.path.dirname(__file__), "..", "app")
EN = json.load(open(os.path.join(APP, "lang", "en.json"), encoding="utf-8"))
CORE = ("container_flags.py", "lifecycle.py")

checks = {}


def placeholders(text):
    return {f for _, f, _, _ in string.Formatter().parse(text) if f}


def keys_of(node):
    """Every key a Reply's first argument can evaluate to."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.IfExp):                    # a if c else b
        return keys_of(node.body) + keys_of(node.orelse)
    if isinstance(node, ast.BoolOp):                   # a or b
        out = []
        for v in node.values:
            out += keys_of(v)
        return out
    return []                                          # dynamic — skip


def params_of(node):
    """The parameter names a Reply call passes, or None if not a literal."""
    dict_node = None
    if len(node.args) > 1 and isinstance(node.args[1], ast.Dict):
        dict_node = node.args[1]
    for kw in node.keywords:
        if kw.arg == "params" and isinstance(kw.value, ast.Dict):
            dict_node = kw.value
    if dict_node is None:
        return None
    if any(k is None for k in dict_node.keys):         # **spread
        return None
    if not all(isinstance(k, ast.Constant) for k in dict_node.keys):
        return None
    return {k.value for k in dict_node.keys}


missing, unknown, spare, seen = [], [], [], 0
for mod in CORE:
    tree = ast.parse(open(os.path.join(APP, mod), encoding="utf-8").read())
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call)
                and getattr(node.func, "id", "") == "Reply"):
            continue
        if not node.args:
            continue
        for key in keys_of(node.args[0]):
            if not key:                                # Reply("") — the
                continue                               # `text` carrier
            seen += 1
            if key not in EN:
                unknown.append(f"{mod}:{node.lineno} {key}")
                continue
            given = params_of(node)
            if given is None:                          # forwarded params
                continue
            want = placeholders(EN[key])
            for p in sorted(want - given):
                missing.append(f"{mod}:{node.lineno} {key} → {{{p}}}")
            # A spare parameter on a call that picks between two keys is
            # expected — one dict serves both, and the shorter sentence
            # naturally uses less of it. A spare on a call with ONE key
            # is a value someone measured and nobody ever sees.
            if len(keys_of(node.args[0])) == 1:
                for p in sorted(given - want):
                    spare.append(f"{mod}:{node.lineno} {key} ← {p}")

checks["the scan actually found Reply calls"] = seen >= 30
# The ternary case specifically — the shape that hid the bug.
checks["…including keys chosen by a ternary"] = any(
    "note_set" in x or "note_cleared" in x
    for x in [f"{k}" for mod in CORE
              for node in ast.walk(ast.parse(
                  open(os.path.join(APP, mod), encoding="utf-8").read()))
              if isinstance(node, ast.Call)
              and getattr(node.func, "id", "") == "Reply" and node.args
              for k in keys_of(node.args[0])])

checks["no core Reply names a key that does not exist"] = unknown == []
if unknown:
    print("  unbekannt:", "; ".join(unknown))

checks["every placeholder a template wants is supplied"] = missing == []
if missing:
    print("  fehlend:", "; ".join(missing))

# A parameter nobody shows is not a crash — str.format ignores it — but
# it means someone measured a value the reader never sees. Worth knowing,
# not worth failing on its own; these are listed and pinned by count so a
# new one has to be a decision.
# Two remain, both a usage hint that deliberately says what IS accepted
# rather than repeating what you typed. Pinned by count so a third has
# to be a decision rather than an accident.
KNOWN_SPARE = 2
checks[f"no value is measured and then dropped (known: {KNOWN_SPARE})"] = (
    len(spare) <= KNOWN_SPARE)
if spare:
    print("  ungenutzt:", "; ".join(spare))

# ── the engine's busy answers (Q7) ──────────────────────────────────
# `claim_or_queue` and `claim_or_queue_many` answer with a key and its
# parameters; every connection fills in the container's name itself and
# renders a `<x>_seconds` value as `{x}` ("2m"). So for each answer the
# engine can give, in every language: the key exists, every placeholder
# is either one of those parameters or `name`, and no parameter is left
# with nowhere to go. Driven, not read off the source: the keys are the
# ones the engine actually returned, in every state it has.
import glob  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

sys.path.insert(0, APP)
from update_engine import UpdateEngine  # noqa: E402

LANGS = {os.path.basename(f)[:-5]: json.load(open(f, encoding="utf-8"))
         for f in sorted(glob.glob(os.path.join(APP, "lang", "*.json")))}


def _eng(queued=(), updating=(), held=True):
    e = UpdateEngine.__new__(UpdateEngine)
    e._update_queue, e._queued_at = [], {}
    e._update_queue_lock = threading.Lock()
    e._update_lock = threading.Lock()
    e._updating = {k: "" for k in updating}
    e._queued_selfupdate = None
    for k in queued:
        e.enqueue_update(k)
        e._queued_at[k] = time.time() - 90
    if held:
        e._update_lock.acquire()
    return e


answers = []          # (key, params), in the order the engine gave them
_full = [f"c{i}" for i in range(UpdateEngine.UPDATE_QUEUE_MAX)]
for coq in ("claim_or_queue", "claim_or_queue_many"):
    for state, kw, keys in (
            ("running", {"updating": ["web"]}, ["web"]),
            ("full", {"queued": _full}, ["web"]),
            ("already queued", {"queued": ["web"]}, ["web"]),
            ("queued", {}, ["web"])):
        e = _eng(**kw)
        f = getattr(e, coq, None)
        if f is None:
            checks[f"{coq} exists"] = False
            break
        if coq == "claim_or_queue":
            _c, key, params = f(keys[0])
            got = [(key, params)]
        else:
            _c, outcomes = f(keys)
            got = [(key, params) for _k, key, params in outcomes]
        checks[f"{coq}, {state}: answers busy"] = _c is False and len(got) == 1
        answers += got

_given = {key for key, _p in answers}
checks["the engine's busy answers are the four I know"] = _given == {
    "update_same_running", "update_queue_full", "update_already_queued",
    "update_queued"}

# A key kept off the queue by a pin, an exclusion or an unreadable pin
# list (Q16f) gets the engine's own answer for that reason. Driven
# below with the rest, through every connection's renderer.
from update_engine import UpdateEngine as _UE  # noqa: E402

_held = getattr(_UE, "_held_answer", None)
_held_answers = ([_held(w) for w in ("pinned", "excluded",
                                     "pin_list_unreadable")]
                 if _held is not None else [])
checks["the engine's held-back answers are the three I know"] = (
    {k for k, _p in _held_answers} == {
        "update_not_queued_pinned", "update_not_queued_excluded",
        "update_refused_pin_list"})
answers += _held_answers


def _rendered(params):
    return {p[:-len("_seconds")] if p.endswith("_seconds") else p
            for p in params}


_bad = []
for key, params in answers:
    want = _rendered(params)
    for lang, strings in LANGS.items():
        if key not in strings:
            _bad.append(f"{lang}: no {key}")
            continue
        have = placeholders(strings[key])
        if have - want - {"name"}:
            _bad.append(f"{lang}: {key} wants {sorted(have - want - {'name'})}")
        if want - have:
            _bad.append(f"{lang}: {key} drops {sorted(want - have)}")
checks[f"…exist in all {len(LANGS)} languages with matching placeholders"] = (
    bool(answers) and not _bad and len(LANGS) >= 16)
if _bad:
    print("  busy answers:", "; ".join(_bad))

# ── Discord's lines for the same answers (Q15) ──────────────────────
# A busy /update or confirmed /updateall renders the engine's answers
# itself, in its own keys. Driven through the real `_queued_lines` on
# every answer the engine gave above: each sentence it asks for exists
# in every language with exactly the placeholders it fills.
from discord_bot import DiscordBot  # noqa: E402


class _Said:
    # The real one: it picks the line on where a queued result shows up
    # from the bot channel setting, and is driven both ways below.
    _result_where = getattr(DiscordBot, "_result_where", None)

    def __init__(self):
        self.asked = []
        self.config = type("Cfg", (), {})()

    def t(self, key, **kw):
        self.asked.append((key, set(kw)))
        return key


_said = _Said()
_lines = getattr(DiscordBot, "_queued_lines", None)
checks["Discord renders the engine's busy answers (_queued_lines)"] = (
    _lines is not None)
import datetime as _dt  # noqa: E402

# Every branch of `_result_where`: nothing set, the bot channel, the bot
# channel switched off, the webhook, and quiet hours.
_branches = (
    {"discord_bot_channel": ""},
    {"discord_bot_channel": "1234"},
    {"discord_bot_channel": "1234", "channel_discordbot_enabled": False},
    {"discord_bot_channel": "", "discord_webhook": "https://x.invalid/h"},
    {"discord_bot_channel": "1234",
     "quiet_hours_start": (_dt.datetime.now()
                           - _dt.timedelta(hours=1)).strftime("%H:%M"),
     "quiet_hours_end": (_dt.datetime.now()
                         + _dt.timedelta(hours=1)).strftime("%H:%M")},
)
for _branch in _branches:
    _said.config = type("Cfg", (), dict(_branch))()
    for key, params in answers if _lines is not None else ():
        _lines(_said, [("web", key, params)], {"web": "web"})
_dbad = []
for key, given in _said.asked:
    for lang, strings in LANGS.items():
        if key not in strings:
            _dbad.append(f"{lang}: no {key}")
        elif placeholders(strings[key]) != given:
            _dbad.append(f"{lang}: {key} wants "
                         f"{sorted(placeholders(strings[key]))}, gets "
                         f"{sorted(given)}")
checks["Discord says every busy answer, in all languages, placeholders "
       "filled"] = (
    {k for k, _g in _said.asked} == {
        "chan_update_queued", "chan_update_already_queued",
        "chan_update_queue_full", "update_same_running",
        "update_not_queued_pinned", "update_not_queued_excluded",
        "update_refused_pin_list",
        "chan_update_result_channel", "chan_update_result_no_channel",
        "chan_update_result_off", "chan_update_result_webhook",
        "chan_update_result_quiet"}
    and not _dbad)
if _dbad:
    print("  Discord busy lines:", "; ".join(_dbad))

# ── Telegram's answer for a queued batch (Q16) ─────────────────────
# "Update all", /updateall and a busy /update hand several keys to
# `claim_or_queue_many`; the real `_queued_answer` says the result. One
# key gets the tap's sentence (`_claim_answer`), more get a heading and
# a line each, a batch that did not fit one line. Driven over every
# answer the engine gave above, alone and together, with and without a
# container being updated right now.
from telegram_bot import TelegramBot  # noqa: E402


class _TgSaid(_Said):
    _claim_answer = getattr(TelegramBot, "_claim_answer", None)

    def __init__(self, updating=()):
        super().__init__()
        self.engine = _eng(updating=updating, held=False)

    def _key_label(self, key):
        return key


_qa = getattr(TelegramBot, "_queued_answer", None)
checks["Telegram renders a queued batch (_queued_answer)"] = _qa is not None
_tg_asked = []
_mix = [("web", k, p) for k, p in answers
        if k not in ("update_queue_full", "update_refused_pin_list")]
_mix = [(f"c{i}", k, p) for i, (_w, k, p) in enumerate(_mix)]
_fullbatch = [(f"c{i}", k, p) for i, (k, p) in enumerate(answers)
              if k == "update_queue_full"] * 2
# An unreadable pin list refuses a batch as a whole (Q16f).
_refusedbatch = [(f"c{i}", k, p) for i, (k, p) in enumerate(answers)
                 if k == "update_refused_pin_list"] * 2
for _upd in ((), ("db",)):
    _s = _TgSaid(updating=_upd)
    for key, params in answers if _qa is not None else ():
        _qa(_s, [("web", key, params)])
    if _qa is not None:
        _qa(_s, _mix)
        _qa(_s, _fullbatch)
        _qa(_s, _refusedbatch)
    _tg_asked += _s.asked
_tbad = []
for key, given in _tg_asked:
    for lang, strings in LANGS.items():
        if key not in strings:
            _tbad.append(f"{lang}: no {key}")
        elif placeholders(strings[key]) - {"name"} != given - {"name"}:
            _tbad.append(f"{lang}: {key} wants "
                         f"{sorted(placeholders(strings[key]))}, gets "
                         f"{sorted(given)}")
checks["Telegram says every queued batch, in all languages, placeholders "
       "filled"] = (
    {k for k, _g in _tg_asked} == {
        "update_queued", "update_already_queued", "update_queue_full",
        "update_same_running", "update_batch_queued",
        "update_batch_queued_behind", "update_batch_line_queued",
        "update_batch_line_already_queued", "update_batch_line_same_running",
        "update_batch_queue_full", "update_not_queued_pinned",
        "update_not_queued_excluded", "update_refused_pin_list",
        "update_batch_line_pinned", "update_batch_line_excluded"}
    and not _tbad)
if _tbad:
    print("  Telegram batch lines:", "; ".join(sorted(set(_tbad))))

# The major confirmation stays refused while busy (Q16); its sentence
# names the container and its host tag in every language.
_mbad = [lang for lang, strings in LANGS.items()
         if placeholders(strings.get("major_confirm_busy", ""))
         != {"name", "tag"}]
checks["a refused major confirmation names the container and its host in "
       "all languages"] = not _mbad
if _mbad:
    print("  major_confirm_busy:", ", ".join(_mbad))

# A busy `/update <glob>` queues only what is pending and says the rest
# was not checked (Q16 review); the sentence names the typed pattern.
_gbad = [lang for lang, strings in LANGS.items()
         if placeholders(strings.get("update_busy_glob_unchecked", ""))
         != {"pattern"}]
checks["a busy /update <glob> says the other matches were not checked, in "
       "all languages"] = not _gbad
if _gbad:
    print("  update_busy_glob_unchecked:", ", ".join(_gbad))

# ── a container held right before its update (Q16g) ─────────────────
# The batch, the tap and the major confirmation say `update_held_<why>`
# with the container's name; a queued entry held there says the drain's
# `update_queue_skipped_<why>`. Every reason `held_back` can give is
# driven through the real `_single_update_skipped` and
# `_drain_skipped_text`; the batch and the major confirmation build the
# same `update_held_<why>` key with `name` alone.
import inspect as _inspect  # noqa: E402
import textwrap as _textwrap  # noqa: E402

from telegram_bot import TelegramBot as _TB  # noqa: E402

_hb = ast.parse(_textwrap.dedent(_inspect.getsource(_UE.held_back)))
_whys = {n.value.value for n in ast.walk(_hb)
         if isinstance(n, ast.Return) and isinstance(n.value, ast.Constant)
         and isinstance(n.value.value, str)}
checks["held_back gives the four reasons I know"] = _whys == {
    "pinned", "pinned_label", "excluded", "pin_list_unreadable"}


class _Asked:
    _key_label = _TB._key_label

    def __init__(self):
        self.asked = []

    def t(self, key, **kw):
        self.asked.append((key, set(kw)))
        return key
    _t = t


_ha = _Asked()
for _why in sorted(_whys):
    _TB._single_update_skipped(_ha, "nas/web", _why)
    _UE._drain_skipped_text(_ha, "nas/web", _why)
    _ha.asked.append((f"update_held_{_why}", {"name"}))
_hbad = []
for key, given in _ha.asked:
    for lang, strings in LANGS.items():
        if key not in strings:
            _hbad.append(f"{lang}: no {key}")
        elif placeholders(strings[key]) != given:
            _hbad.append(f"{lang}: {key} wants "
                         f"{sorted(placeholders(strings[key]))}, gets "
                         f"{sorted(given)}")
checks["a container held right before its update is said in all "
       "languages, placeholders filled"] = (
    {k for k, _g in _ha.asked} >= {
        "update_held_pinned", "update_held_pinned_label",
        "update_held_excluded", "update_held_pin_list_unreadable",
        "update_queue_skipped_pinned", "update_queue_skipped_pinned_label",
        "update_queue_skipped_excluded", "update_queue_skipped_pin_list"}
    and not _hbad)
if _hbad:
    print("  held right before the update:", "; ".join(sorted(set(_hbad))))

# ── the drain's other words, and a self-update that did not happen (Q16i)
# Driven through the real `_drain_skipped_text` for every other reason
# `run_keys` gives (no history, so "not listed"; with a success, "already
# done"), and the two sentences `selfupdate.swap` says with their one
# parameter each.
import types as _types  # noqa: E402


class _DrainAsked(_Asked):
    hosts = None
    config = _types.SimpleNamespace(pending_file=None, history_file=None)

    def __init__(self, evidence):
        super().__init__()
        self._evidence = evidence

    def _updated_since(self, key, since):
        return self._evidence


_dbad, _dkeys = [], set()
for _ev in (False, True):
    _da = _DrainAsked(_ev)
    for _why in ("no_pending_updates", "not_pending", "host_unknown",
                 "pin_list_unreadable"):
        try:
            _UE._drain_skipped_text(_da, "nas/web", _why, since=1.0)
        except Exception as _e:                         # noqa: BLE001
            _dbad.append(f"{_why}: {type(_e).__name__}: {_e}")
    _da.asked += [("selfupdate_not_happened", {"error"}),
                  ("selfupdate_not_stopped", {"seconds"}),
                  ("selfupdate_not_confirmed", {"seconds"}),
                  ("selfupdate_helper_unsettled", {"minutes"}),
                  ("selfupdate_stopped_instead", set()),
                  ("selfupdate_refused_stopping", set()),
                  ("update_queue_dropped_stopping", {"names"})]
    for key, given in _da.asked:
        _dkeys.add(key)
        for lang, strings in LANGS.items():
            if key not in strings:
                _dbad.append(f"{lang}: no {key}")
            elif placeholders(strings[key]) != given:
                _dbad.append(f"{lang}: {key} wants "
                             f"{sorted(placeholders(strings[key]))}, gets "
                             f"{sorted(given)}")
_src_su = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "..", "app", "selfupdate.py"),
               encoding="utf-8").read()
checks["a drained entry that ran nothing, and a self-update that did not "
       "happen, are said in all languages, placeholders filled"] = (
    _dkeys == {"update_queue_skipped_not_listed", "update_already_done",
               "update_queue_skipped_host_unknown",
               "update_queue_skipped_pin_list", "selfupdate_not_happened",
               "selfupdate_not_stopped", "selfupdate_not_confirmed",
               "selfupdate_helper_unsettled",
               "selfupdate_stopped_instead", "selfupdate_refused_stopping",
               "update_queue_dropped_stopping"}
    # Two since the follow-up of Q16i: a timed-out launch has its own
    # sentence ("could not be confirmed"), with the seconds. Three since
    # F4: a swap that breaks before the helper's pull says it too.
    and len(__import__("re").findall(
        r'"selfupdate_not_happened",\s*error=', _src_su)) == 3
    and _src_su.count('"selfupdate_not_happened"') == 3
    and 'ctx.t("selfupdate_not_stopped", seconds=' in _src_su
    and 'ctx.t("selfupdate_not_confirmed",\n'
        '                               seconds=' in _src_su
    # Since the review of 3999b85: a self-update that is off because the
    # process is being stopped says so, and names the queue with the stop.
    and 'ctx.t("selfupdate_helper_unsettled",\n' in _src_su
    and 'ctx.t("selfupdate_stopped_instead")' in _src_su
    and '_drop_queue(ctx, "update_queue_dropped_stopping")' in _src_su
    # Fourth review: `start` refusing in a stop has its own sentence.
    and 'ctx.send_message(ctx.t("selfupdate_refused_stopping"))' in _src_su
    and not _dbad)
if _dbad:
    print("  drain / self-update:", "; ".join(sorted(set(_dbad))))

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
