#!/usr/bin/env python3
"""Getting a backup out, and back in, without a browser (#2).

@famewolf asked for `/backup` on Telegram and, once it worked, said the
thing that explains why it matters: *"No more having to jump from webui
to webui."* Three hosts, one command, three files that say which is
which. Four hours later @NotRetarded asked why Discord did not have it,
and then asked for the other half:

    I'd love to see if it's possible to perform a /restore for Telegram
    by attaching that file from the backup. That will keep you out of
    the GUI even for restores.

Which is the case that actually counts. The day you need a restore is
the day the Web UI is the thing you cannot reach.

Three decisions worth pinning:

**One restore, two callers.** The apply logic moved out of the Web UI's
import endpoint into `backup.restore` rather than being written a second
time for the chat. A second implementation starts identical and quietly
stops being — and this one carries the security rules: settings through
the PERSISTENT_KEYS allow-list so a bundle cannot inject attributes, and
links through the same validator the live path uses, because a backup is
a file and nothing about "the user picked it" says the user wrote it.

**A file arriving is not a decision.** Dropping a backup into the chat
reports what it would restore and hands back a button. The press
restores. Somebody showing somebody else a backup file must not lose
their configuration to it.

**And `.json` keeps its name.** Both of them expected Discord would need
a `.txt` rename or a zip. If it turns out to, the answer is the zip:
renaming a file to hide what it is only moves the problem to whatever
has to open it later.
"""

import io
import json
import os
import sys
import types
import urllib.error

import srcslice

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import backup  # noqa: E402
import discord_rest  # noqa: E402
import telegram_bot  # noqa: E402

checks = {}

BUNDLE = {
    "schema_version": 1,
    "generated_at": "2026-08-17T19:04:07",
    "docksentry_version": "2.11.1",
    "instance": "dockmox.lan",
    "settings": {"language": "de", "disk_warn_percent": 60,
                 "totally_made_up": "nope"},
    "pinned": ["nginx"],
    "groups": {"vpn": {"name": "vpn", "containers": ["gluetun"]}},
    "links": {"ok": "https://example.com/notes",
              "bad": "javascript:alert(1)"},
    "notes": {}, "autoupdate": [], "ask_major": [], "update_windows": {},
}


# ═══ Discord: the same bundle, a different transport ═════════════════
sent = {}


class Resp:
    status = 200

    def read(self):
        return json.dumps({"id": "1", "attachments": [
            {"filename": "docksentry-backup-dockmox.lan-20260817-190407.json"}]}).encode()

    def __enter__(self): return self

    def __exit__(self, *a): return False


def fake_open(req, timeout=None):
    sent["url"] = req.full_url
    sent["headers"] = {k.lower(): v for k, v in req.headers.items()}
    sent["body"] = req.data
    return Resp()


discord_rest.urllib.request.urlopen = fake_open
rest = discord_rest.DiscordREST("tok")
out = rest.upload_followup("appid", "itoken", "docksentry-backup-x.json",
                           json.dumps(BUNDLE).encode(), "📦 backup")

body = sent["body"].decode("utf-8", "replace")
boundary = sent["headers"]["content-type"].split("boundary=")[1]
checks["Discord uploads to the interaction's own webhook"] = (
    sent["url"].endswith("/webhooks/appid/itoken"))
checks["…as multipart"] = sent["headers"]["content-type"].startswith(
    "multipart/form-data; boundary=")
checks["…with the JSON body under payload_json"] = (
    'name="payload_json"' in body)
checks["…the file under files[0]"] = 'name="files[0]"' in body
checks["…and the two tied together by an attachments entry"] = (
    '"attachments": [{"id": 0' in body)
checks["the file keeps its real name and extension"] = (
    'filename="docksentry-backup-x.json"' in body)
checks["the boundary cannot occur in the payload"] = (
    boundary not in json.dumps(BUNDLE))
checks["…and the body closes properly"] = body.rstrip().endswith(
    f"--{boundary}--")
checks["a successful upload is parsed"] = out["attachments"][0][
    "filename"].endswith(".json")


class Failing:
    status = 500


def fake_fail(req, timeout=None):
    raise urllib.error.HTTPError(req.full_url, 413, "Payload Too Large",
                                 {}, io.BytesIO(b'{"message":"too big"}'))


discord_rest.urllib.request.urlopen = fake_fail
try:
    rest.upload_followup("a", "b", "x.json", b"{}")
    ok = False
except discord_rest.DiscordRESTError as e:
    # The class formats code and body into one message and exposes the
    # code as `.status` — checked rather than assumed, because asserting
    # against the wrong attribute is how a test passes while the caller
    # cannot tell a 413 from a 401.
    ok = getattr(e, "status", None) == 413 or "413" in str(e)
checks["a refused upload raises rather than looking successful"] = ok
# Uploads are deliberately not retried: a duplicated 30 kB file in a
# channel is worse than an error the user can act on.
src = open(os.path.join(os.path.dirname(__file__), "..", "app",
                        "discord_rest.py"), encoding="utf-8").read()
up = srcslice.section(src, "def upload(", "def upload_to_channel",
                      label="discord_rest.py: upload")
checks["…and is not retried into a duplicate"] = (
    up is not None and "for attempt in" not in up)
checks["the untested part is labelled as untested"] = (
    up is not None and "Not verified against the live API" in up)

dsrc = open(os.path.join(os.path.dirname(__file__), "..", "app",
                         "discord_bot.py"), encoding="utf-8").read()


def dsrc_now():
    return dsrc

# The declaration lives in commands.COMMANDS since D1; Discord's list is
# its view, so the data is what is asked, not the source text.
import discord_bot as _dbot  # noqa: E402
checks["Discord has the command"] = (
    "backup" in {c["name"] for c in _dbot.COMMANDS})
# Since D11 `_dispatch` looks the name up in `DiscordBot._HANDLERS`; the
# entry is asked, and it has to hand the method the interaction: the
# file goes out as a followup on that interaction's token.
_backup = (getattr(_dbot.DiscordBot, "_HANDLERS", None) or {}).get("backup")
checks["…dispatched like the rest"] = (
    getattr(_backup, "method", None) == "_cmd_backup"
    and getattr(_backup, "args", None) == ("data",))
checks["…and it says it already answered"] = (
    "return ANSWERED" in dsrc and "if text is ANSWERED:" in dsrc)
# Returning "" instead would post "(no output)" under the file. Driven:
# the real `_deliver` is handed the marker and then an empty answer.
def _delivered(text):
    b = _dbot.DiscordBot.__new__(_dbot.DiscordBot)
    edits, posts = [], []
    b.application_id = "app"
    b._now = lambda: 0
    b.log = lambda *a, **k: None
    b.rest = types.SimpleNamespace(
        edit_original_response=lambda app, tok, body, components=None:
        edits.append(body))
    b._post_to_channel = lambda data, body: posts.append(body)
    b._deliver({"token": "t"}, 0, text)
    return edits, posts


checks["…and the marker is delivered as nothing at all"] = (
    _delivered(_dbot.ANSWERED) == ([], []))
checks["…because an empty answer would post a second message"] = (
    _delivered("") == (["(no output)"], []))


# ═══ Telegram: a file dropped into the chat ══════════════════════════
tsrc = open(os.path.join(os.path.dirname(__file__), "..", "app",
                         "telegram_bot.py"), encoding="utf-8").read()


def tsrc_head():
    return tsrc


def bot(**over):
    b = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
    b.config = types.SimpleNamespace(
        bot_token="1:x", chat_id="-100", telegram_allowed_users=[],
        debug=False, bot_label="", telegram_topic_id=None,
        data_dir="/tmp", settings_file="/tmp/nope.json")
    b.sent = []
    b.markups = []
    b.send_message = lambda text, reply_markup=None, **kw: (
        b.sent.append(text), b.markups.append(reply_markup))
    b.t = lambda key, **kw: key + (" " + json.dumps(kw, sort_keys=True)
                                   if kw else "")
    b.downloaded = json.dumps(BUNDLE).encode()
    b._download_file = lambda fid: b.downloaded
    for k, v in over.items():
        setattr(b, k, v)
    return b


b = bot()
b._offer_restore({"file_name": "docksentry-backup-dockmox.lan.json",
                  "file_size": 900, "file_id": "f1"})
checks["a dropped backup is recognised"] = any(
    "restore_offer" in s for s in b.sent)
checks["…and nothing is restored yet"] = b._pending_restores != {}
checks["…the offer names where it came from"] = "dockmox.lan" in b.sent[0]
checks["…and what it would overwrite"] = "settings" in b.sent[0]
checks["…with a confirm and a cancel"] = (
    len(b.markups[-1]["inline_keyboard"][0]) == 2)
checks["…the button carries a token, not the bundle"] = all(
    len(btn["callback_data"]) < 64
    for btn in b.markups[-1]["inline_keyboard"][0])

# Things that are not a backup are refused before anything is written.
b2 = bot()
b2._offer_restore({"file_name": "holiday.jpg", "file_size": 10, "file_id": "f"})
checks["a non-JSON attachment is ignored in silence"] = b2.sent == []
b3 = bot()
b3._offer_restore({"file_name": "huge.json",
                   "file_size": 9 * 1024 * 1024, "file_id": "f"})
checks["an implausibly large file is refused before downloading"] = any(
    "restore_too_big" in s for s in b3.sent)
b4 = bot(downloaded=b"not json at all")
b4._download_file = lambda fid: b"not json at all"
b4._offer_restore({"file_name": "x.json", "file_size": 10, "file_id": "f"})
checks["…and something that is not JSON says so"] = any(
    "restore_not_json" in s for s in b4.sent)
b5 = bot()
b5._download_file = lambda fid: json.dumps({"hello": "world"}).encode()
b5._offer_restore({"file_name": "x.json", "file_size": 10, "file_id": "f"})
checks["…JSON without a schema_version is not a backup"] = any(
    "restore_not_a_backup" in s for s in b5.sent)

# The press is what restores, and it only works once.
class Store:
    def __init__(self):
        self.saved = {}
        self.pinned_file = "pinned"; self.groups_file = "groups"
        self.notes_file = "notes"; self.links_file = "links"
        self.update_windows_file = "windows"
        self.ask_before_major_file = "major"

    def save_pinned(self, v): self.saved["pinned"] = v
    def save_autoupdate(self, v): self.saved["autoupdate"] = v
    def _save(self, f, v): self.saved[f] = v
    def _save_dict(self, f, v): self.saved[f] = v

    # Restore reads the current state before writing, so it can keep
    # entries for hosts a bundle never spoke for (#2). An empty store
    # is the honest fixture for "fresh instance" — and mirroring the
    # real signatures is what this file's fakes exist to do.
    def get_pinned(self): return []
    def get_autoupdate(self): return []
    def get_ask_before_major(self): return []
    def get_groups(self): return {}
    def get_notes(self): return {}
    def get_links(self): return {}
    def get_update_windows(self): return {}


b = bot()
b.store = Store()
b.config.save_persistent = lambda: b.__dict__.setdefault("saved_settings", True)
b._offer_restore({"file_name": "b.json", "file_size": 900, "file_id": "f1"})
token = list(b._pending_restores)[0]
msg, applied = b._do_restore(token)
checks["the press restores"] = "restore_done" in msg
checks["…and reports that it applied something"] = applied is True
checks["…settings among them"] = b.__dict__.get("saved_settings") is True
again, applied2 = b._do_restore(token)
checks["…and a second press finds nothing left"] = (
    "restore_expired" in again and applied2 is False)

# "Some settings only take effect after a restart" is a thing to do, not
# a thing to read — so the restore offers the restart instead of
# describing it. The owner's note when he tested it live.
checks["a restart is offered after a restore that applied something"] = (
    '"callback_data": "restart_self"' in tsrc_head())
checks["…and not after one that applied nothing"] = (
    "if ok else None" in tsrc_head())
# Scoped to the handler, not the file: `docker restart` appears
# elsewhere for perfectly good reasons — including the comment
# explaining why it is wrong *here*. A file-wide grep would have failed
# on our own reasoning, which is what it did the first time.
# The work moved into `restart_self` once it had to check the policy
# first, and the mechanism moved again into the neutral `selfrestart`
# module (#63) once Discord needed it too — so the shutdown itself is
# read there, and the ORDER is read here, in the Telegram adapter that
# still owns what Telegram says.
_h = tsrc_head()
_restart = srcslice.section(_h, "    def restart_self(self", "\n    def ",
                            label="telegram_bot.py: restart_self")
_srsrc = open(os.path.join(os.path.dirname(__file__), "..", "app",
                           "selfrestart.py"), encoding="utf-8").read()
_down = srcslice.section(_srsrc, "def go_down(",
                         label="selfrestart.py: go_down")
# Match on the statements, not on the prose. The docstring explains why
# SIGTERM is the mechanism, and the first version of this check found
# that sentence and concluded the code ran in the wrong order.
_code = (_down.split('"""')[2] if _down is not None and _down.count('"""') >= 2
         else _down)
checks["the restart goes through our own shutdown handler"] = (
    _code is not None and "signal.SIGTERM" in _code and "os.kill" in _code)
# `docker restart` on ourselves would ask the daemon to stop the process
# making the request, and the reply would die with it.
checks["…rather than asking the daemon to stop us mid-reply"] = (
    _down is not None
    and "backend.run" not in _down and "restart\"" not in _down)
_tg = (_restart.split('"""')[2]
       if _restart is not None and _restart.count('"""') >= 2 else _restart)
checks["…and the answer is sent before the process goes"] = srcslice.in_order(
    _tg, 'self.send_message(self.t("restart_going_down"',
    "selfrestart.go_down()")

# The bundle's own claims are not trusted.
checks["an unknown settings key is dropped"] = not hasattr(
    b.config, "totally_made_up")
checks["…and an unsafe link never reaches the store"] = (
    "bad" not in (b.store.saved.get("links") or {}))
checks["…while the safe one does"] = (
    (b.store.saved.get("links") or {}).get("ok") == "https://example.com/notes")

# "the confirm button strips itself before acting" used to live here
# as a grep over the first 400 characters after the branch — a check
# on a POSITION IN THE SOURCE, which went red the moment the ownership
# gate moved in front of it without anything behaving differently.
# Driven in `test_restore_parity.py` now, where both directions can be
# asked: the owner's press takes the buttons off, a stranger's leaves
# them for the owner.
checks["a command is never mistaken for an attachment"] = (
    'if doc and not text.startswith("/")' in tsrc)

# One implementation, two callers.
wsrc = open(os.path.join(os.path.dirname(__file__), "..", "app",
                         "web_ui.py"), encoding="utf-8").read()
checks["the Web UI import goes through the same restore"] = (
    "_backup.restore(" in wsrc)
checks["…and no longer keeps its own copy of it"] = (
    wsrc.count("dropped_links += 1") == 0)

# ═══ a restart that will not come back is not offered ════════════════
# The owner's question the moment the restart button shipped: "können
# wir das abfangen?" — stopping ourselves is easy, coming back is the
# container's job, and only its restart policy can promise that. Without
# one, a restart button is a stop button with a friendlier label, and
# the person who pressed it has just lost the bot they would have used
# to bring it back.
class Backend:
    def __init__(self, policy, rc=0):
        self.policy, self.rc = policy, rc

    def run(self, args, timeout=None):
        return types.SimpleNamespace(returncode=self.rc, stdout=self.policy,
                                     stderr="")


# The marker goes into a directory of this run's own: the suite runs
# procedures side by side (and the ratchet runs this one in several tree
# copies at once), and a fixed /tmp name let one run delete the other's.
import shutil  # noqa: E402
import tempfile  # noqa: E402
_restart_marker = os.path.join(tempfile.mkdtemp(prefix="ds-restart-test-"),
                               "restart.json")


def restarter(policy, rc=0, own="docksentry"):
    b = bot()
    b.backend = Backend(policy, rc)
    b.config.restart_request_file = _restart_marker
    b.checker = types.SimpleNamespace(_own_container_name=lambda: own)
    b.killed = []
    return b


import threading as _th  # noqa: E402
_real_timer = _th.Timer
_th.Timer = lambda delay, fn: types.SimpleNamespace(start=lambda: None)
try:
    b = restarter("unless-stopped")
    checks["a container that will come back is restarted"] = (
        b.restart_self(b.checker) is True)
    checks["…and the message names the policy"] = any(
        "unless-stopped" in s for s in b.sent)
    checks["…and the request is recorded for the next boot"] = os.path.exists(
        _restart_marker)
    os.unlink(_restart_marker)

    for policy in ("no", "none", ""):
        b = restarter(policy)
        checks[f"a restart policy of {policy!r} means we stay up"] = (
            b.restart_self(b.checker) is False)
        checks[f"…and {policy!r} is explained rather than just refused"] = any(
            "restart_no_policy" in s for s in b.sent)

    b = restarter("always", rc=1)
    checks["a daemon that will not answer counts as no"] = (
        b.restart_self(b.checker) is False)
    b = restarter("always", own="")
    checks["…and so does not knowing which container we are"] = (
        b.restart_self(b.checker) is False)
finally:
    _th.Timer = _real_timer
    shutil.rmtree(os.path.dirname(_restart_marker), ignore_errors=True)

# The next boot must not call our own restart an external stop signal.
msrc = open(os.path.join(os.path.dirname(__file__), "..", "app",
                         "main.py"), encoding="utf-8").read()
checks["a requested restart is told apart from an external stop"] = (
    "requested_restart" in msrc and "startup_reason_requested" in msrc)
# Scoped to the block, not to a fixed window after the first mention —
# the first attempt sliced 600 characters and missed the guard by a line.
_req_block = srcslice.section(msrc, "    requested_restart = False",
                              "\n\n    ",
                              label="main.py: the restart request block")
checks["…and a stale request cannot mask a real one an hour later"] = (
    _req_block is not None and "< 3600" in _req_block)
checks["…the marker is consumed, not left to fire twice"] = (
    "os.unlink(config.restart_request_file)" in msrc)

# Asked of the lookup `_handle_message` makes (D7, by word since D9):
# bare /restart is answered by the self-restart route, not by the
# lifecycle one.
import tgroutes  # noqa: E402
checks["/restart is reachable without restoring something first"] = (
    "restart" in {c[0] for c in telegram_bot._BOT_COMMANDS}
    and tgroutes.method_for("/restart", tgroutes.routes(
        telegram_bot.TelegramBot)) == "_cmd_restart_self")

# ═══ the two front ends agree about what a command is ════════════════
# `/restart` was added to the Telegram table as a second entry under a
# name that already existed. The table looked tidier and setMyCommands
# took 29 and stored 28 — silently keeping one description for a command
# that no longer matched it. One name, one entry, both meanings.
from collections import Counter  # noqa: E402

from discord_bot import COMMANDS  # noqa: E402
from telegram_bot import _BOT_COMMANDS  # noqa: E402

tg_dupes = {n: k for n, k in Counter(c[0] for c in _BOT_COMMANDS).items()
            if k > 1}
dc_dupes = {n: k for n, k in Counter(c["name"] for c in COMMANDS).items()
            if k > 1}
checks["no Telegram command name is declared twice"] = not tg_dupes
checks["…nor a Discord one"] = not dc_dupes

_dc_restart = [c for c in COMMANDS if c["name"] == "restart"][0]
checks["Discord's restart takes an optional container"] = (
    _dc_restart["options"][0]["required"] is False)
checks["…and says what leaving it empty does"] = (
    "Docksentry" in _dc_restart["options"][0]["description"])
for other in ("stop", "start"):
    _c = [c for c in COMMANDS if c["name"] == other][0]
    checks[f"…while /{other} still requires one"] = (
        _c["options"][0]["required"] is True)

# Scoped to the STATEMENTS of the handler, not the file and not its
# prose. Read file-wide it passed on the docstring alone — which now
# explains the old borrow by name, so the check was satisfied by an
# explanation of the very thing it exists to forbid.
_dc = dsrc_now()
_dcr = srcslice.section(_dc, "    def _cmd_restart_self(self):", "\n    def ",
                        label="discord_bot.py: _cmd_restart_self")
_dcr_code = (_dcr.split('"""')[2]
             if _dcr is not None and _dcr.count('"""') >= 2 else _dcr)
checks["restarting Docksentry from Discord asks the same guard"] = (
    _dcr_code is not None and "selfrestart.policy(" in _dcr_code)
checks["…rather than growing a second copy of the rule"] = (
    "HostConfig.RestartPolicy" not in _dc)
# The answer has to be POSTED before the process goes — Discord's reply
# is only returned from the handler, so arming the timer inside it would
# race the message announcing the restart.
checks["…and Discord goes down only after its answer is out"] = (
    _dcr_code is not None
    and "selfrestart.go_down()" not in _dcr_code
    and "_shutdown_after_answer = True" in _dcr_code
    and srcslice.in_order(_dc, "self._deliver(data, started, text)",
                          "self._shutdown_if_asked()"))
# Telegram offers a button; Discord has no buttons on an ephemeral
# reply, so it says the same thing in words — from the shared
# translations, so the sentence lives in one place (#63).
checks["a Discord restore points at the restart too"] = (
    "chan_restore_restart_hint" in dsrc_now())

# ═══ the attachment fetch, which failed ten minutes after shipping ═══
# @NotRetarded ran /restore straight away and got "I could not read that
# attachment" — a message that says nothing, on a fetch that sent no
# User-Agent. The attachment does not come from the API; it comes from
# Discord's CDN behind Cloudflare, which answers Python-urllib with 403.
_fetch = srcslice.section(dsrc_now(), "def _cmd_restore", "\n    def ",
                          label="discord_bot.py: _cmd_restore")
checks["the attachment fetch identifies itself"] = (
    _fetch is not None and 'headers={"User-Agent": USER_AGENT}' in _fetch)
checks["…with the same agent every other call uses"] = (
    _fetch is not None and "from discord_rest import USER_AGENT" in _fetch)
# Checked by KEY, not by wording: every Discord reply reads from the
# shared translations now (#63), so the sentence lives in one place and a
# test that re-typed it would be the second place it could drift. What
# matters is that the failure still carries its detail — the status code,
# the error text — which is what the old silent message did not.
checks["an HTTP refusal reports its status code"] = (
    _fetch is not None and 'chan_attachment_http", code=e.code' in _fetch)
checks["…and a network failure reports what went wrong"] = (
    _fetch is not None
    and "chan_attachment_failed" in _fetch and "str(e)[:120]" in _fetch)
checks["…and a file that is not JSON says which part failed"] = (
    _fetch is not None
    and "restore_not_json" in _fetch and "str(e)[:100]" in _fetch)
# The old message told the user nothing and put the reason in a log they
# had no reason to open. That is the failure mode this whole thread has
# been about.
checks["no blank 'could not read that attachment' is left"] = (
    "I could not read that attachment." not in dsrc_now())

# ── the Web import has the same ceiling as the chats ─────────────────
# Both chat front ends refuse a bundle over `RESTORE_MAX_BYTES`;
# `/api/backup_import` trusted `Content-Length` and read it in one go,
# so a declared gigabyte was a gigabyte in memory before anything
# looked at it. It is behind the auth and CSRF gates, so this is about
# an accident or a logged-in mistake rather than a stranger — but the
# three front doors should not disagree about what is too big.
import io as _io2                                             # noqa: E402
import json as _json2                                         # noqa: E402
import types as _ty2                                          # noqa: E402

import web_ui as _wu2                                         # noqa: E402
from telegram_bot import TelegramBot as _TB2                  # noqa: E402

_CAP = _TB2.RESTORE_MAX_BYTES


def _import(declared, body=b"{}", rfile=None):
    """POST a bundle of `declared` bytes; return the status code."""
    class _C:
        _CALLS = ("env_override", "save", "load", "apply", "write", "set_")
        language = "en"
        # Set up without a password; a first run asks every change for
        # the setup code (test_setup_code_gate).
        web_auth_disabled = True

        def __getattr__(self, name):
            if name.startswith("_"):
                raise AttributeError(name)
            if name.startswith(self._CALLS):
                return lambda *a, **kw: None
            return ""

    cls = _wu2.create_handler(_C(), checker=None,
                              bot=_ty2.SimpleNamespace(t=None), store=None)
    h = cls.__new__(cls)
    h.path = "/api/backup_import"
    h.headers = {"Content-Length": str(declared), "Host": "x",
                 "Origin": "http://x", "Content-Type": "application/json"}
    h.rfile = rfile if rfile is not None else _io2.BytesIO(body)
    h.client_address = ("127.0.0.1", 0)
    h.wfile = _io2.BytesIO()
    seen = {}
    h.send_response = lambda c: seen.setdefault("code", c)
    h.send_error = lambda c, m="": seen.setdefault("code", c)
    h.send_header = lambda k, v: None
    h.end_headers = lambda: None
    h._check_auth = lambda: True
    h._check_csrf = lambda: True
    h._audit = lambda *a, **k: None
    try:
        h.do_POST()
    except Exception:                                       # noqa: BLE001
        pass
    return seen.get("code"), h.wfile.getvalue().decode("utf-8", "replace")

# The cheap `Content-Length` check exists to refuse an absurd claim
# *before* reading anything. Two layers now guard "too large" — this
# one and the check on the extracted body — so each is probed for what
# only it does: this one, that a declared gigabyte never reaches
# `read()` at all.
_touched = []


class _Tripwire(_io2.BytesIO):
    def read(self, n=-1):
        _touched.append(n)
        return super().read(n)


_code, _ = _import(1024 ** 3, body=b"{}", rfile=_Tripwire(b"{}"))
checks["a declared gigabyte is refused before the body is read"] = (
    _code == 413 and _touched == [])

# A body that really is too big, not a header claiming it: the cheap
# `Content-Length` check now allows a few kilobytes for the multipart
# envelope, so a claim one byte over the cap is no longer the refusal
# this is about.
_BIG = b'{"schema_version": 1, "pad": "' + b"x" * (_CAP + 1) + b'"}'
_code, _msg = _import(len(_BIG), body=_BIG)
checks["an oversized backup import is refused"] = _code == 413
# In megabytes and translated, like both chats. It used to be English
# and in bytes — the one door of three that answered differently, in
# the commit whose whole subject was making the three agree.
checks["…and says how big it may be, in MB"] = "2 MB" in _msg
checks["…in the reader's language, not in bytes"] = (
    str(_CAP) not in _msg and "too large" in _msg)
# …and a real bundle within the limit still goes through, or the cap is
# just a way of switching the feature off. `_code != 413` was what
# stood here and it could not tell an accepted bundle from a rejected
# one — every other refusal this endpoint has is also not 413.
_GOOD = b'{"schema_version": 1, "settings": {"language": "en"}}'

# The ceiling is on the backup, not on the wrapper a browser puts
# round it. A bundle just under the cap arrives with a boundary and
# part headers on top, and measuring those made the Web UI refuse a
# file both chats accept — with a message that then read "2.0 MB is
# too large … the limit is 2 MB".
_NEAR = b'{"schema_version": 1, "pad": "' + b"x" * (_CAP - 200) + b'"}'
_ENVELOPED = (b"------x\r\nContent-Disposition: form-data; name=\"file\"; "
              b"filename=\"docksentry-backup-dockmox.lan.json\"\r\n"
              b"Content-Type: application/json\r\n\r\n"
              + _NEAR + b"\r\n------x--\r\n")
_code, _ = _import(len(_ENVELOPED), body=_ENVELOPED)
checks["a backup just under the cap is not refused for its envelope"] = (
    _code != 413)
# …and the allowance is for the envelope only: the file itself is
# still held to the cap exactly.
_OVER = b'{"schema_version": 1, "pad": "' + b"x" * (_CAP + 100) + b'"}'
_WRAPPED = (b"------x\r\nContent-Disposition: form-data; name=\"file\"\r\n"
            b"\r\n" + _OVER + b"\r\n------x--\r\n")
_code, _ = _import(len(_WRAPPED), body=_WRAPPED)
checks["…while a file over it still is, envelope or not"] = _code == 413
_code, _ = _import(len(_GOOD), body=_GOOD)
checks["…while a real bundle within the limit is accepted"] = _code == 200

# A body longer than the header claims must not get through on the
# strength of the claim. Asserted on the bytes that were *read*, not on
# the status code: with an unbounded `self.rfile.read()` the oversized
# body simply made the JSON invalid, which answers 400 — and 400 is not
# 413 either, so the old check passed on exactly the defect it names.
_asked = []


class _Counting(_io2.BytesIO):
    def read(self, n=-1):
        _asked.append(n)
        return super().read(n)


_code, _ = _import(len(_GOOD), body=_GOOD + b"x" * (_CAP * 2),
                   rfile=_Counting(_GOOD + b"x" * (_CAP * 2)))
checks["…and the read is bounded by the cap, not by the claim"] = (
    bool(_asked) and all(0 <= n <= _CAP for n in _asked))
if not (_asked and all(0 <= n <= _CAP for n in _asked)):
    print(f"      → read() was asked for {_asked}")

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
