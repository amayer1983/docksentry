#!/usr/bin/env python3
"""A restored allow list, as a matrix: every bundle value over every
current value, for both allow lists, asked of the real gates.

Three review rounds of S6 each found one more kind of value an allow
list can hold. Measured on 1e52ca1 (29.11.2026): a scalar in the current
settings.json (`telegram_allowed_users: 12345` or `true`, which the load
keeps as it is) made `backup.restore` raise TypeError in its plan step;
and a bundle value of None, {}, 0 or False over an empty list was taken
as it is with a sentence saying it lets nobody in — while both gates
read a falsy value as "everyone".

What holds now, cell by cell, for `telegram_allowed_users` and
`discord_allowed_users`, bundle value x current value over {missing,
[], [a name], [no name], [""], ["  "], [no name, ""], None, {}, 0,
False, 12345, true, "x"}:

- the restore answers; it never raises;
- a bundle value that is not a list is left out, the current value
  stays, the answer names the key;
- a real list is checked: names come in; a list of no names comes in as
  it is only where the current value lets everyone in (the gate itself
  is asked), otherwise it is left out like the rest. That includes a
  list of blank entries (`[""]`): both gates let nobody in on it (B4),
  as a load keeps it, so a restore over an open list takes it as it is
  and does not turn it into "everyone". A value that is not a list is
  left out in every case, deliberately: a restore never makes nobody
  of a value no gate reads as a list;
- whatever the answer says, the Telegram and the Discord gate, asked
  with a listed and an unlisted user, do exactly that afterwards: "taken
  as it is" lets nobody in, "left out" changes nothing, a restored list
  lets in who is on it — and the other gate does not move.

The current value is what a load lets through, so each cell starts from
a real `Config.from_env()` over a settings.json holding it ("x" comes out
of the load as ["x"]).

And below the matrix: an unexpected exception anywhere in the plan step
is a named error in the caller's words, with nothing written. Measured
on 1e52ca1 with a group whose wait is `Infinity` (Python's json reads
it): OverflowError out of `backup.restore`, not RestoreFailed.
"""

import atexit
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import backup  # noqa: E402
import config as cm  # noqa: E402
from container_store import ContainerStore  # noqa: E402
from discord_bot import DiscordBot  # noqa: E402
from i18n import get_translator  # noqa: E402
from telegram_bot import TelegramBot  # noqa: E402

checks = {}
ENV_NAMES = ("DATA_DIR", "TELEGRAM_ALLOWED_USERS", "DISCORD_ALLOWED_USERS",
             "WEB_PASSWORD", "WEB_USERNAME")
KEYS = ("telegram_allowed_users", "discord_allowed_users")
KNOWN, STRANGER = "111", "999"
MISSING = object()
VALUES = [("missing", MISSING), ("[]", []), ("[a name]", [KNOWN]),
          ("[no name]", [{"id": KNOWN}]), ('[""]', [""]),
          ('["  "]', ["  "]), ('[no name, ""]', [{"id": KNOWN}, ""]),
          ("None", None), ("{}", {}),
          ("0", 0), ("False", False), ("12345", 12345), ("true", True),
          ('"x"', "x")]
en = get_translator("en")


#: Every directory this matrix makes goes in here, and this goes when it
#: exits: one per cell in /tmp before, 1.35 million `ds-allowmx-*` there
#: on 03.12.2026.
_WORK = tempfile.mkdtemp(prefix="ds-allowmx-")
atexit.register(shutil.rmtree, _WORK, True)


def _load(saved):
    """A real Config from_env() over a settings.json holding `saved`."""
    work = tempfile.mkdtemp(prefix="cell-", dir=_WORK)
    with open(os.path.join(work, "settings.json"), "w",
              encoding="utf-8") as f:
        json.dump(saved, f)
    keep = {k: os.environ.get(k) for k in ENV_NAMES}
    for k in ENV_NAMES:
        os.environ.pop(k, None)
    os.environ["DATA_DIR"] = work
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            c = cm.Config.from_env()
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return c


def _store():
    work = tempfile.mkdtemp(prefix="store-", dir=_WORK)
    scfg = types.SimpleNamespace()
    for stem in ("pinned", "autoupdate", "update_windows",
                 "ask_before_major", "trust_running", "cooldown",
                 "protect_stop", "major_pending", "groups", "notes",
                 "links"):
        setattr(scfg, f"{stem}_file", os.path.join(work, f"{stem}.json"))
    return ContainerStore(scfg)


def _ask(gate, cfg, uid):
    """The gate's answer for one user: True, False, or the exception's
    name — a gate that raises is recorded, not hidden."""
    try:
        if gate == "telegram":
            b = TelegramBot.__new__(TelegramBot)
            b.config = cfg
            cfg.chat_id, cfg.debug = "42", False
            with contextlib.redirect_stdout(io.StringIO()):
                return b._check_auth("42", uid)
        b = DiscordBot.__new__(DiscordBot)
        b.config, b.guild_id, b.log = cfg, "g1", (lambda *_a, **_k: None)
        return b._authorized({"guild_id": "g1", "type": 2,
                              "member": {"user": {"id": uid}}})
    except Exception as e:  # noqa: BLE001 — recorded as the answer
        return f"raises {type(e).__name__}"


def _gates(cfg):
    return {g: (_ask(g, cfg, KNOWN), _ask(g, cfg, STRANGER))
            for g in ("telegram", "discord")}


EVERYONE, ONLY_KNOWN, NOBODY = (True, True), (True, False), (False, False)

for key in KEYS:
    own = key.split("_")[0]
    other = "discord" if own == "telegram" else "telegram"
    for cur_name, cur in VALUES:
        for bun_name, bun in VALUES:
            cell = f"{key}: bundle {bun_name} over current {cur_name}"
            c = _load({} if cur is MISSING else {key: cur})
            before_value = getattr(c, key, None)
            before = _gates(c)
            settings = {"bot_label": "after"}
            if bun is not MISSING:
                settings[key] = bun
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    restored, errors, _ = backup.restore(
                        {"settings": settings}, c, _store(),
                        cm.PERSISTENT_KEYS)
            except Exception as e:  # noqa: BLE001 — the cell's failure
                checks[f"{cell}: answers"] = False
                print(f"  {cell}: raised {type(e).__name__}: {e}")
                continue
            after = _gates(c)
            left_out = en("restore_settings_unusable", keys=key) in errors
            as_is = en("restore_settings_as_is", keys=key) in errors
            # What the cell should do, from the decision of 29.11.
            if bun is MISSING:
                want = "unchanged"
            elif not isinstance(bun, list):
                want = "left out"
            elif bun == [] or [u for u in bun
                                if isinstance(u, str) and u.strip()]:
                want = "taken"
            else:
                # A list of no names, blank entries included: taken as
                # it is over a current value that lets everyone in, like
                # a load takes it (B4b); left out over anything else.
                want = ("as is" if before[own][1] is True else "left out")
            with open(c.settings_file, encoding="utf-8") as f:
                disk = json.load(f)
            ok = (restored[:1] == ["settings"]
                  and c.bot_label == "after"
                  and disk.get(key, []) == getattr(c, key, None)
                  and after[other] == before[other])
            if want in ("unchanged", "left out"):
                said = left_out == (want == "left out") and not as_is
                ok = (ok and said and getattr(c, key, None) == before_value
                      and after[own] == before[own])
                label = ("the gates as before" if want == "unchanged"
                         else "left out, named, the gates as before")
            elif want == "as is":
                ok = (ok and as_is and not left_out
                      and getattr(c, key, None) == bun
                      and after[own] == NOBODY)
                label = "taken as it is, named, lets nobody in"
            else:
                ok = (ok and not as_is and not left_out
                      and getattr(c, key, None) == bun
                      and after[own] == (EVERYONE if bun == []
                                         else ONLY_KNOWN))
                label = ("restored, lets everyone in" if bun == []
                         else "restored, lets in who is on it")
            if not ok:
                print(f"  {cell}: errors={errors} value="
                      f"{getattr(c, key, None)!r} before={before} "
                      f"after={after}")
            checks[f"{cell}: {label}"] = ok

# ── an unexpected exception in the plan step ─────────────────────────
c = _load({"bot_label": "before"})
store = _store()
store.save_pinned(["web"])
with open(c.settings_file, "rb") as f:
    settings_before = f.read()
with open(store.pinned_file, "rb") as f:
    pinned_before = f.read()
bundle = json.loads('{"settings": {"bot_label": "after"},'
                    ' "pinned": ["db"],'
                    ' "groups": {"g": {"containers": ["db"],'
                    ' "wait_seconds": Infinity}}}')
caught = None
try:
    with contextlib.redirect_stdout(io.StringIO()):
        backup.restore(bundle, c, store, cm.PERSISTENT_KEYS,
                       t=get_translator("de"))
except Exception as e:  # noqa: BLE001 — sorted below
    caught = e
checks["a value the plan step does not expect stops the restore by name"] = (
    isinstance(caught, getattr(backup, "RestoreFailed", ()))
    and str(caught) == get_translator("de")("restore_check_failed")
    and str(caught) != "restore_check_failed")
with open(c.settings_file, "rb") as f:
    settings_after = f.read()
with open(store.pinned_file, "rb") as f:
    pinned_after = f.read()
checks["…and nothing is written"] = (
    settings_after == settings_before and pinned_after == pinned_before
    and c.bot_label == "before")

# The same for an exception anywhere in the check of a setting, not
# only the one measured: the check itself made to raise.
c = _load({"bot_label": "before"})
real = cm.check_restored


def _boom(*_a, **_k):
    raise RuntimeError("unexpected")


cm.check_restored = _boom
caught = None
try:
    with contextlib.redirect_stdout(io.StringIO()):
        backup.restore({"settings": {"bot_label": "after"}}, c, _store(),
                       cm.PERSISTENT_KEYS)
except Exception as e:  # noqa: BLE001 — sorted below
    caught = e
finally:
    cm.check_restored = real
checks["any exception in the check of a setting is the same named error"] = (
    isinstance(caught, getattr(backup, "RestoreFailed", ()))
    and str(caught) == en("restore_check_failed")
    and c.bot_label == "before")

# Only the plan step. An exception after the first write is not passed
# off as a failed check. What it leaves on disk is not asked here: that
# it is not rolled back is how it is today, not a promise.
c = _load({"bot_label": "before"})
store = _store()


def _save_boom(_data):
    raise RuntimeError("unexpected")


store.save_pinned = _save_boom
caught = None
try:
    with contextlib.redirect_stdout(io.StringIO()):
        backup.restore({"settings": {"bot_label": "after"},
                        "pinned": ["db"]}, c, store, cm.PERSISTENT_KEYS)
except Exception as e:  # noqa: BLE001 — sorted below
    caught = e
checks["an exception after the first write is not called a failed check"] = (
    isinstance(caught, RuntimeError))

sys.exit(__import__("webprobe").report(checks))
