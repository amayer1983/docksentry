#!/usr/bin/env python3
"""Docksentry - Main entry point."""

if __name__ == "__main__":
    # First, before the imports below: a SIGTERM that comes while the
    # start still loads, or while the pair check waits for its first
    # daemon answers, ends me at once. As PID 1 with no handler I ignored
    # it: a `<n>_old` a boot had brought up beside `<n>` ran its whole
    # half-minute watch after `<n>`'s stop, and `<n>`'s own start waited
    # for it (measured on Docker 29.10.2, 21.12.2026: 30.4 s, where the
    # same setup took 0.07 s when the stop came a moment later). The
    # shutdown handler below replaces it once there is something to shut
    # down.
    import os as _os
    import signal as _signal
    _signal.signal(_signal.SIGTERM, lambda *_: _os._exit(0))

import json
import os
import shutil
import signal
import socket
import subprocess
import time
import sys

# Force IPv4-only by default — many containers lack IPv6 routing,
# causing "[Errno 101] Network unreachable" when Python prefers IPv6.
# Set DOCKSENTRY_IPV6=true to enable IPv6 (only if your network supports it).
if os.environ.get("DOCKSENTRY_IPV6", "false").lower() not in ("true", "1", "yes"):
    _orig_getaddrinfo = socket.getaddrinfo
    def _ipv4_only_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
    socket.getaddrinfo = _ipv4_only_getaddrinfo

from config import Config
from container_store import ContainerStore
from telegram_bot import TelegramBot
from update_engine import UpdateEngine
from update_checker import UpdateChecker
from scheduler import Scheduler
from notifier import Notifier
from broadcast import Broadcast
import selfupdate
import channels


def _setup_docker_auth(config):
    """Configure docker-CLI authentication if the user supplied
    credentials. Three modes, checked in priority order:

      1. DOCKER_AUTH_CONFIG path → point DOCKER_CONFIG at its parent
         dir. Docker CLI then reads the file automatically.
      2. DOCKER_USERNAME + DOCKER_PASSWORD → run `docker login` once.
         Falls back to anonymous on failure (with a printed warning)
         rather than blocking startup.
      3. Neither → anonymous pulls (existing behaviour).

    Bypasses Docker Hub's anonymous rate limit (100 / 6h / IP) for
    setups with many containers or NATted multi-host installs. See #18.
    """
    if config.docker_auth_config:
        path = config.docker_auth_config
        if os.path.isfile(path):
            os.environ["DOCKER_CONFIG"] = os.path.dirname(path) or "."
            print(f"Docker auth: using DOCKER_AUTH_CONFIG={path}")
            for line in docker_credentials_notes():
                print(line)
        else:
            print(f"Docker auth: DOCKER_AUTH_CONFIG={path} not found, skipping")
        return

    if config.docker_username and config.docker_password:
        registry = config.docker_registry or "docker.io"
        try:
            r = subprocess.run(
                ["docker", "login", "-u", config.docker_username,
                 "--password-stdin", registry],
                input=config.docker_password.encode(),
                capture_output=True,
                timeout=30,
            )
            if r.returncode == 0:
                # Don't print the password — it's somewhere in stderr otherwise
                print(f"Docker auth: logged in to {registry} as {config.docker_username}")
            else:
                err = (r.stderr or b"").decode(errors="replace").strip()[:200]
                print(f"Docker auth: docker login failed ({registry}): {err}")
                print("Docker auth: continuing with anonymous pulls")
        except (subprocess.SubprocessError, OSError) as e:
            print(f"Docker auth: docker login error: {e}")
            print("Docker auth: continuing with anonymous pulls")
        return

    # Neither: whatever is mounted at $DOCKER_CONFIG/config.json is it.
    for line in docker_credentials_notes():
        print(line)


def docker_credentials_notes():
    """What the Docker CLI will find at $DOCKER_CONFIG/config.json, as
    start lines. Registry names only, never what is stored for them.

    Three cases went by without a word before, measured on 29.11.2026:
    a mount source missing on the host (`docker run -v` created an
    empty directory there and mounted that), an exported DOCKER_CONFIG
    in the shell running compose (it names a directory and wins over
    .env, so `docker compose config` put a directory on config.json),
    and a credential helper the image does not have (in the published
    image every `docker pull` stopped at "error getting credentials",
    exit 1).
    """
    path = os.path.join(os.environ.get("DOCKER_CONFIG", "/.docker"),
                        "config.json")
    if os.path.isdir(path):
        return [f"Docker auth: {path} is a directory, not a file. The "
                f"credentials file mounted there did not exist on the host, "
                f"so Docker made a directory in its place, or DOCKER_CONFIG "
                f"was set to a directory in the "
                f"shell that ran compose. Pulls are anonymous."]
    if not os.path.exists(path):
        return [f"Docker auth: no credentials at {path}, pulls are "
                f"anonymous"]
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as e:
        return [f"Docker auth: {path} could not be read "
                f"({type(e).__name__}), pulls are anonymous"]
    lines = []
    auths = cfg.get("auths")
    both, pull_only, hub_unread = set(), set(), []
    for key, v in (auths.items() if isinstance(auths, dict) else ()):
        if not (isinstance(v, dict) and any(
                v.get(k) for k in _AUTH_FIELDS)):
            continue
        name = _registry_name(key)
        if name == "docker.io" and key != _HUB_KEY:
            hub_unread.append(key)
        elif v.get("auth"):
            both.add(name)
        else:
            pull_only.add(name)
    if both:
        lines.append(f"Docker auth: credentials for "
                     f"{', '.join(sorted(both))} in {path}")
    if pull_only:
        lines.append(f"Docker auth: {', '.join(sorted(pull_only))} in "
                     f"{path} have a token or password but no \"auth\" "
                     f"field: docker pull logs in with it, Docksentry's own "
                     f"update check asks without credentials")
    # The name docker login writes is there with credentials: that is
    # what docker pull reads, so the other spellings change nothing and
    # are not worth a line that says pulls are anonymous.
    if "docker.io" in both or "docker.io" in pull_only:
        hub_unread = []
    for key in sorted(hub_unread):
        lines.append(f"Docker auth: {path} has Docker Hub credentials under "
                     f"\"{key}\", where docker pull does not look for them "
                     f"(it reads \"{_HUB_KEY}\", the name docker login "
                     f"writes); pulls from Docker Hub are anonymous")
    helpers = []
    store = cfg.get("credsStore")
    if isinstance(store, str) and store:
        helpers.append((store, "every registry"))
    per = cfg.get("credHelpers")
    for reg, h in (per.items() if isinstance(per, dict) else ()):
        if isinstance(h, str) and h:
            helpers.append((h, reg))
    for helper, scope in helpers:
        prog = f"docker-credential-{helper}"
        if shutil.which(prog):
            lines.append(f"Docker auth: {path} asks {prog} for {scope}")
        else:
            lines.append(f"Docker auth: {path} asks {prog} for {scope}, "
                         f"and this image has no such program; a docker "
                         f"pull there stops at \"error getting "
                         f"credentials\". Mount a config.json without "
                         f"\"credsStore\"/\"credHelpers\".")
    if not lines:
        lines.append(f"Docker auth: {path} holds no registry credentials, "
                     f"pulls are anonymous")
    return lines


# What in an `auths` entry the CLI logs in with: "auth" (base64 of
# user:password), the token `docker login` stores when the registry
# hands one out, or the fields written by hand. Docksentry's own registry
# check (update_checker._get_docker_credentials) reads only "auth".
_AUTH_FIELDS = ("auth", "identitytoken", "registrytoken", "password")

# The one key the Docker CLI reads Docker Hub credentials from. Measured
# on 29.11.2026 with `docker manifest inspect alpine:latest` in the
# published image and a wrong password: under this key the pull failed
# with "incorrect username or password"; under "docker.io",
# "index.docker.io" and "registry-1.docker.io" it went through
# anonymously, as with an empty file. "registry.hub.docker.com" and
# "https://registry.hub.docker.com" measured the same way on 30.11.2026:
# with the host's CLI (29.5.3) twice like the empty file (through, while
# this key failed); in the published image (CLI 29.9.3) Docker Hub was
# answering with its unauthenticated pull rate limit by then, and both
# got that answer, as the empty file did, while this key still got
# "incorrect username or password".
_HUB_KEY = "https://index.docker.io/v1/"


def _registry_name(key):
    """`https://index.docker.io/v1/` → `docker.io`; other keys as hosts."""
    host = key.split("//", 1)[-1].split("/", 1)[0].strip().lower()
    if host in ("index.docker.io", "registry-1.docker.io",
                "registry.hub.docker.com"):
        return "docker.io"
    return host


def open_group_warning(config):
    """The start's line for a group chat anyone in it may command, or "".

    With CHAT_ID a group (a negative id) and TELEGRAM_ALLOWED_USERS
    empty, `TelegramBot._check_auth` lets every member of that group
    through. That
    is documented and can be what somebody wants; it should not be
    something they find out later. Said once at the start, in English
    like the other start lines. Here rather than in telegram_bot.py,
    whose own sentences all come from the translations.
    """
    if not (getattr(config, "bot_token", "") and getattr(config, "chat_id", "")):
        return ""
    if not getattr(config, "channel_telegram_enabled", True):
        return ""
    if not str(config.chat_id).strip().startswith("-"):
        return ""
    from config import allow_list
    if allow_list(getattr(config, "telegram_allowed_users", []))[0] is not None:
        return ""
    return ("Telegram: CHAT_ID is a group and TELEGRAM_ALLOWED_USERS is "
            "empty, so every member of that group can send the bot "
            "commands. List the user IDs that may in "
            "TELEGRAM_ALLOWED_USERS.")


def _announce_heartbeat(config):
    """The start-up line for HEARTBEAT_URL: where the ping goes, or why a
    set one is not used. Nothing while it is unset (heartbeat.py)."""
    try:
        import heartbeat
        line = heartbeat.startup_line(config)
        if line:
            print(line)
    except Exception as e:
        print(f"Heartbeat check failed (non-fatal): {e}")


def main():
    config = Config.from_env()
    # Never two of us on the same data (F11). A reboot inside the
    # self-update watch brings `<own>` and `<own>_old` back up together;
    # this looks at the pair before anything else here runs. The local
    # backend is built first so the question goes to the CLI configured.
    import container_backend
    import single_instance
    container_backend.get_backend(config)
    # What the helper has written so far, looked at and left, before the
    # pair check can close it as the proof of a cut-off watch: the lines
    # about a network it could not connect are read from it below, and
    # whether the swap failed.
    _log_seen = selfupdate.peek_helper_log(config.selfupdate_helper_log)
    # The container a self-update helper's watch names with no verdict
    # yet, read before the pair check can close that watch: is it me,
    # the hard-kill sentence and "updated" wait (below).
    _watch_named = selfupdate.cut_off_watch(config)
    pair = single_instance.check(config)
    if pair.get("step_down"):
        sys.exit(0)
    # I died twice after a cut-off self-update and `<own>_old` runs again
    # to take the version back: nothing else of mine starts.
    if pair.get("handed_back"):
        sys.exit(0)
    # Wire up Docker registry auth before any subprocess that calls
    # `docker pull` — registry / scheduler / etc. all rely on it.
    try:
        _setup_docker_auth(config)
    except Exception as e:
        print(f"Docker auth setup failed (non-fatal): {e}")

    # Telegram is now optional. At least one notification/control channel
    # must be configured, otherwise Docksentry has no way to talk to the
    # operator (and no way to be talked to).
    telegram_partial = bool(config.bot_token) ^ bool(config.chat_id)
    if telegram_partial:
        print("ERROR: BOT_TOKEN and CHAT_ID must be set together.")
        sys.exit(1)
    telegram_on = bool(config.bot_token and config.chat_id)
    # The startup guard has to see the switch too. Otherwise
    # CHANNEL_TELEGRAM_ENABLED=false alongside WEB_UI=false passes it —
    # the token is set, so it counts — and boots an instance with no way
    # to report anything and no interface to turn the switch back on.
    # Recoverable only by editing compose, which is exactly the state
    # this check exists to refuse. `has_channel` counts a switched-off
    # channel as none, Telegram and the plugins alike.
    #
    # The same rule the container's healthcheck uses (channels.py): the
    # notifier plugins say for themselves whether they are on and
    # complete, so a channel added later is counted without an edit here.
    import channels
    if not channels.has_channel(config):
        print("ERROR: configure at least one channel: BOT_TOKEN+CHAT_ID,")
        print("       WEB_UI=true, DISCORD_WEBHOOK, DISCORD_BOT_TOKEN+")
        print("       DISCORD_BOT_CHANNEL, WEBHOOK_URL, SMTP_HOST+SMTP_FROM+")
        print("       SMTP_TO, NTFY_URL (or NTFY_SERVER+NTFY_TOPIC), GOTIFY_URL+")
        print("       GOTIFY_TOKEN, MATRIX_HOMESERVER+MATRIX_ROOM+MATRIX_TOKEN")
        print("       or APPRISE_URL — otherwise Docksentry has no way to")
        print("       notify or be controlled. A channel switched off")
        print("       (CHANNEL_<NAME>_ENABLED=false) does not count.")
        sys.exit(1)

    store = ContainerStore(config)
    # State kept for a host that left DOCKER_HOSTS: said, never deleted.
    try:
        from container_store import stale_host_note
        _stale = stale_host_note(config, store)
        if _stale:
            print(_stale)
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not look for state of removed hosts (non-fatal): {e}")
    # Every managed host (#7): the machine we run on, plus anything in
    # DOCKER_HOSTS. With none configured this is a one-item registry whose
    # single entry is the local host, so nothing about a single-host
    # install changes. Built before the engine and the bot so BOTH can be
    # handed the registry — that's what makes `/check @nas` resolvable and
    # what keeps `nas`'s pins, cooldowns and groups out of the local host's
    # state (and vice versa).
    from hosts import build_hosts
    host_registry = build_hosts(config, store)
    # Update orchestration lives on a neutral engine (v2 groundwork); build
    # it once and hand it to the bot so both share the one update mutex.
    engine = UpdateEngine(config, store, hosts=host_registry)
    bot = TelegramBot(config, store, engine, hosts=host_registry)
    # One audit log shared by every front end (v2.1): the bots carry it
    # directly, and the Web UI gets this same object below.
    from audit import AuditLog
    audit_log = AuditLog(config)
    bot.audit = audit_log
    notifier = Notifier(config)
    bot.notifier = notifier
    # One all-channel seam, built here and handed to both front ends (#63).
    # It used to live on the Telegram bot, so Discord had to reach into that
    # instance to say anything outside its own channel — an all-channel seam
    # that only one front end could reach is how "unattended message goes to
    # Telegram alone" happened three times (#57, #61).
    broadcast = Broadcast(telegram=bot, notifier=notifier)
    bot.broadcast = broadcast
    # The engine reports through the seam too now, rather than holding
    # the notifier half and nothing else (#63 follow-up).
    engine.broadcast = broadcast
    # One self-update machine, shared by both front ends (#63). It reports
    # through the seam above rather than through Telegram, which is what
    # gives a /selfupdate started from Discord anything to say past
    # "started" — twelve of its thirteen reports were Telegram-only.
    su_ctx = selfupdate.Context(engine, config, broadcast.tell)
    # Where Telegram is off the log may be all there is: every answer and
    # event of a self-update is printed as well, also one that queued
    # behind a batch and runs in this context later.
    su_ctx.mirror_to_log = lambda: not channels.telegram_answers(bot)
    bot.selfupdate_ctx = su_ctx
    # The engine's queue drain hands a self-update that queued behind
    # one of its entries on through the same context (Q13).
    engine.selfupdate_ctx = su_ctx
    checker = host_registry.local.checker
    if host_registry.is_multi:
        print(f"Managing {len(host_registry)} hosts: "
              f"{', '.join(host_registry.names)}")
    scheduler = Scheduler(config, checker, bot, hosts=host_registry,
                          engine=engine)
    # Container CLI seam: the Web UI's views act on the machine Docksentry
    # runs on, so they share the local host's backend rather than building a
    # second one. The monitor is constructed lazily inside the scheduler and
    # defaults to its own backend there.
    backend = host_registry.local.backend
    web = None

    # Graceful shutdown
    # Filled in once the Discord bot exists; the signal handler below is
    # defined before it and reads through this rather than closing over a
    # name that doesn't exist yet.
    _discord_ref = {}

    def shutdown(sig, frame):
        # Before anything that can fail or block: a self-update whose
        # helper launch is still under way must know the stop has begun,
        # or it gives the update lock back into the shutdown (follow-up
        # of Q16i). An event, not the marker below, so a marker that
        # cannot be read or written can't decide it.
        selfupdate.stopping.set()
        # Record the exit cause first after that — before stopping services, so the
        # marker survives even if Docker escalates to SIGKILL after the stop
        # timeout. The next boot reads this to tell the operator it was an
        # external stop signal (host reboot, `docker restart`, daemon
        # restart) rather than Docksentry restarting itself (#2, @famewolf).
        try:
            from container_store import atomic_write_json
            try:
                signame = signal.Signals(sig).name
            except (ValueError, AttributeError):
                signame = str(sig)
            atomic_write_json(config.last_exit_file,
                              {"reason": "signal", "signal": signame,
                               "ts": time.time(), "done": False})
        except Exception as e:
            print(f"Could not record exit cause (non-fatal): {e}")
        print("Shutting down...")
        scheduler.stop()
        bot.stop()
        # Resolved at call time, so it's fine that the Discord bot is
        # built further down — by the time a signal arrives it exists (or
        # is still None, which this tolerates).
        #
        # This one BLOCKS, briefly and on purpose: its `stop()` waits for
        # any command still running (bounded by DiscordBot.SHUTDOWN_GRACE)
        # before returning. A SIGTERM landing in the middle of a
        # Discord-triggered /update used to kill the process between
        # `docker stop` and `docker run`, leaving the container down.
        if _discord_ref.get("bot"):
            _discord_ref["bot"].stop()
        if web:
            web.stop()
        # Rewritten now that everything has actually stopped. The marker
        # above proves a signal *arrived*; this proves we got to the end
        # of shutting down, and the difference is the whole point: a
        # `docker stop` that runs out of patience sends SIGKILL, and
        # without this the next boot could not tell that from a clean
        # exit. @NotRetarded's instance died with 137 mid-self-update and
        # Docksentry reported the update as a success and said nothing
        # about it (#62).
        try:
            from container_store import atomic_write_json as _aw
            _aw(config.last_exit_file,
                {"reason": "signal", "signal": signame,
                 "ts": time.time(), "done": True})
        except Exception:
            pass
        print("Shutdown complete.")

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    # Detect whether we're a fresh start or a post-selfupdate restart.
    # The scheduler consumes the deferred-check marker inside start(),
    # so we have to check (and remember) BEFORE that. The scheduler's
    # deferred-resume sends a more informative "Restarted on vX —
    # checking your containers..." message, so we skip the generic
    # "Docksentry started" notification to avoid two near-identical
    # restart messages back-to-back. Reported by the user from a
    # real-world v1.17.0 deployment.
    # Whether it is one is settled below, once the self-update marker and
    # the rollback note are read.
    _deferred_here = os.path.exists(config.deferred_check_file)

    # Why did we (re)start? The SIGTERM/SIGINT handler leaves a marker when
    # an external signal stopped the previous process; consume it here so the
    # startup notification can say "this was an external stop, not a
    # self-restart" (#2 — @famewolf's hosts reboot at midnight and the
    # generic "started" banner made it look self-inflicted). Absent marker =
    # first boot or an unclean kill (SIGKILL/OOM/power loss) — we don't claim
    # a cause we can't prove, so no suffix in that case.
    # Asked BEFORE the exit marker is consumed below — the whole point is
    # that the marker is ABSENT after a hard kill (#2, @NotRetarded, whose
    # Docksentry exited 137 and said nothing about it).
    from recovery import (consume_marker, previous_run_died,
                          recover_interrupted_updates,
                          hard_kill_sentence, note_hard_kill_said,
                          note_clean_stop)
    hard_kill = previous_run_died(config)
    note_clean_stop(config)
    # `<own>_old` ran beside us on the same data (F11): its start may
    # have read and removed the marker our shutdown wrote. A missing
    # marker is no proof of a kill then, so none is claimed. The pair
    # check leaves this out where `<own>_old` shows that it never got
    # that far (`single_instance._never_read_marker`): a power cut in
    # the self-update's watch brings it up beside me at every boot.
    if pair.get("exit_unknown"):
        hard_kill = False

    # A self-update whose new version did not stay up: the helper rolled
    # back to this version and left a note (F8). The last run was that
    # new version, and the helper removed it — no kill to report, no
    # update to announce, and the history row it left is no success.
    rolled_back = None
    refused_kept = False
    # Who I am, for the note and the history row below: my container's
    # name and id, and the image I run (id and reference). Empty where
    # the daemon does not say.
    self_name = ""
    self_id = ""
    own_image_id = ""
    own_image_ref = ""
    try:
        from update_checker import UpdateChecker
        _me = UpdateChecker.inspect_self() or {}
        self_name = str(_me.get("Name") or "").lstrip("/")
        self_id = str(_me.get("Id") or "")
        own_image_id = str(_me.get("Image") or "")
        own_image_ref = str((_me.get("Config") or {}).get("Image") or "")
    except Exception as e:                                  # noqa: BLE001
        _me = {}
        print(f"Could not tell which container I am (non-fatal): {e}")
    # A self-update helper's watch of me was open at this start: its log
    # names me and no verdict came yet (a helper still watching, or one a
    # reboot cut off). The watch's verdict is what this start says about
    # it; "updated" waits for it (below).
    watch_open = bool(self_id) and selfupdate.same_container(
        _watch_named, self_id)
    try:
        _deaths = int(_me.get("RestartCount") or 0)
    except (TypeError, ValueError):
        _deaths = 0
    # The hard-kill sentence held for the watch's verdict (below).
    _kill_held = False
    if watch_open and _deaths >= 1:
        # I died in this daemon life while the watch of me was open: the
        # helper's verdict, or `<n>_old`'s take-back, is the sentence
        # about it. Said as "killed rather than stopped … Exit 137" beside
        # it, where every measured death was exit 1 (live repeat,
        # 21.12.2026). A first start in this life (count 0, a power cut
        # in the watch) still says it, where the missing exit marker is
        # known to be mine (`exit_unknown` above).
        # Held, not dropped: a watch a reboot cut off forgives one death
        # (`stays_up(cut_off=True)`), and then no verdict and no take-back
        # follow. It is said once the watch kept me (review of 70fa060).
        _kill_held = hard_kill
        hard_kill = False
    # The helper's name goes by the name the self-update was for: the
    # one I had before, where I run as `<n>_old`.
    _helper_base = (self_name[:-4] if self_name.endswith("_old")
                    and len(self_name) > 4 else self_name)
    try:
        from version import VERSION as _RUNNING
        rolled_back, _note_mine = selfupdate.read_rollback_note_for(
            config,
            lambda n: selfupdate.note_names_me(
                n, own_image_id, own_image_ref, _RUNNING),
            lambda: selfupdate.helper_running(_helper_base))
        if _note_mine:
            # A note about this very version is no rollback: nothing
            # went back, nothing is refused, and the stop marker is
            # read as without a note.
            print("Self-update rollback note names the version that is "
                  "running now — not a rollback; left for the version the "
                  "helper brings back while it works, else removed")
            rolled_back = None
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not read the self-update rollback note (non-fatal): {e}")
    if rolled_back:
        hard_kill = False
        # The tag still points at the image that did not stay up; the
        # automatic self-update would take it again on its next tick.
        refused_kept = selfupdate.remember_refused(config, rolled_back)

    restart_signal = None
    killed_stopping = False
    _exit = consume_marker(config.last_exit_file, "exit cause") or {}
    if _exit.get("reason") == "signal":
        restart_signal = _exit.get("signal", "signal")
        # A stop that never finished. `done` is written after
        # every service has come to a halt, so its absence means
        # the process was killed partway through — almost always
        # a `docker stop` timeout expiring into SIGKILL (#62).
        killed_stopping = not _exit.get("done", True)
    # Behind a rollback the stop marker is the one the version the helper
    # removed left: its SIGTERM, which Podman's `rm -f` sends first.
    # Neither an external stop nor a kill of mine.
    if rolled_back:
        restart_signal = None
        killed_stopping = False
    # A self-update the helper cut off half-way (C7): its stop of me is no
    # external stop signal either.
    if pair.get("half_swap") or pair.get("cut_short"):
        restart_signal = None

    # A self-update restart ALSO arrives as SIGTERM (the recreate stops our
    # old container), but it is not an external stop. When our own
    # self-update marker is present, suppress the "external stop signal"
    # line — the version bump in the banner already tells the story (#2,
    # @famewolf). Stale markers (>1h) are ignored so a long-ago abandoned
    # self-update can't mask a later genuine external restart.
    #
    # The marker carries one more thing: who asked, when they asked in
    # private (#63, @NotRetarded). A Discord reply is ephemeral because
    # the server has no business reading which containers this instance
    # runs — and then the restart announced the version to the whole
    # channel anyway, which is the one thing the setting exists to
    # prevent. There is no answering the original interaction from here:
    # this is a different process and that token died with the old one.
    # So the answer goes to the person as a direct message, and the
    # channel is left out of it.
    selfupdate_restart = False
    selfupdate_reply_to = None
    # Who asked, from a marker that belongs to the cut-off watch, read
    # before the marker goes: one older than an hour is no self-update
    # restart, but it still names who asked for that watch. Taken away
    # here unread, the next take-back went to every Discord channel — the
    # new version's own start after a host that was down more than an
    # hour, or `<n>_old`'s after a refused take-back (review of 0598f4f).
    _tied_reply = selfupdate.marker_reply(config)
    # Not the marker of a swap that has not begun: I wrote it, and
    # somebody restarted me from outside before the helper stopped me. It
    # is the new version's to read (`selfupdate.marker_waits`); this
    # start was a stop from outside, and says so.
    _mark = {} if selfupdate.marker_waits(config, self_id, _helper_base) \
        else (consume_marker(config.selfupdate_marker_file,
                             "selfupdate marker") or {})
    try:
        import time as _time
        if _mark and _time.time() - float(_mark.get("ts", 0) or 0) < 3600:
            selfupdate_restart = True
            _reply = _mark.get("reply_to")
            if isinstance(_reply, dict) and _reply:
                selfupdate_reply_to = _reply
    except (TypeError, ValueError) as e:
        print(f"Could not read selfupdate marker (non-fatal): {e}")
    # A rollback the new version's start came before (F8): that start
    # consumed the marker, so who asked in private comes from the
    # helper's note. Without it the rollback words — both versions and
    # the new container's last lines — went to the Discord channels.
    if rolled_back:
        selfupdate_reply_to = (selfupdate.note_reply_to(rolled_back)
                               or selfupdate_reply_to)
    # A self-update is not an external signal, regardless of how we got here.
    if selfupdate_restart:
        restart_signal = None
    # The same for a take-back after a reboot cut the watch off (F11,
    # F12): the marker if the new version never read it, else what its
    # start kept (`selfupdate.keep_watch_reply`) — and so for a take-back
    # the daemon would not finish (delta audit over F13). The start that
    # reads the marker keeps who asked, should a reboot cut off the watch
    # it runs in; a later one inside the same watch leaves that alone.
    if (pair.get("rolled_back") or pair.get("take_back_refused")
            or pair.get("half_swap") or pair.get("cut_short")):
        selfupdate_reply_to = selfupdate_reply_to or pair.get("reply_to")
    # A marker tied to the watch counts as read here, as a fresh one
    # does. After a take-back the daemon would not finish that is who
    # asked for the retry: `_take_back` read the same marker, or what an
    # earlier start kept, which stays.
    _keep = selfupdate_reply_to if selfupdate_restart else _tied_reply
    selfupdate.keep_watch_reply(
        config, _keep, fresh=selfupdate_restart or bool(_keep),
        own_id="" if self_name.endswith("_old") else self_id,
        helper_base=_helper_base)
    # A self-update restart is the start that read a fresh self-update
    # marker, or the one a rollback brought back. The deferred-check
    # marker alone said it until F12 kept that marker through the
    # helper's watch: a reboot inside that wait made the next start a
    # "self-update restart", without its startup line or its storage
    # and data-loss alerts (delta audit over F12).
    post_selfupdate_restart = _deferred_here and bool(
        selfupdate_restart or rolled_back or pair.get("rolled_back"))

    # Neither is a restart somebody asked for. The stop still arrives as
    # SIGTERM — it is our own SIGTERM — so without this marker the banner
    # reports an external stop signal and adds "Docksentry did not
    # restart itself", which is exactly backwards.
    requested_restart = False
    try:
        if os.path.exists(config.restart_request_file):
            import json as _json, time as _time
            with open(config.restart_request_file, encoding="utf-8") as f:
                _req = _json.load(f)
            # Stale markers are ignored, same rule as the self-update one:
            # an abandoned request must not mask a genuine external stop
            # an hour later.
            if _time.time() - float(_req.get("ts", 0) or 0) < 3600:
                requested_restart = True
                restart_signal = None
            os.unlink(config.restart_request_file)
    except Exception as e:
        print(f"Could not read the restart request (non-fatal): {e}")

    # Post-selfupdate fixup: when _save_selfupdate_history wrote the
    # entry before the swap, the new version wasn't known yet — it's
    # stored as `v{old} → ?`. We're the freshly-booted process and
    # know our own VERSION now, so patch the placeholder. Only touches
    # the last entry, only when it ends with "→ ?)" — leaves anything
    # already complete (manual edits, old entries, regular container
    # updates) untouched. Reported by @famewolf in #22.
    #
    # v1.22.2: decoupled from `post_selfupdate_restart`. The deferred-
    # check marker only exists for the AUTO-selfupdate path (cron +
    # AUTO_SELFUPDATE=true). Manual `/selfupdate` doesn't write it,
    # so manual-update placeholders were never patched. Reported by
    # @famewolf in #2. The `endswith("→ ?)")` guard makes the fixup
    # safe regardless of why we restarted — only the real placeholder
    # matches the pattern, so all other history paths are no-ops.
    #
    # Which row, and whether its swap happened, goes by `self_id` in the
    # row (`settle_history_row`). Order: the rollback note, then the
    # pair's take-back (marked in `single_instance`), then this. Where
    # the pair check got no answer, or `<n>_old` did not take the version
    # back, nothing is known and the row stays.
    row_outcome = ""
    try:
        from version import VERSION as _NEW_VERSION
        if rolled_back:
            # No name of mine, no row: nothing is marked rather than
            # guessed.
            if self_name:
                selfupdate.mark_rolled_back(
                    config.history_file, rolled_back, container=self_name,
                    old=_NEW_VERSION, own_id=self_id)
            elif not self_id and selfupdate.prep_line(_log_seen)[0]:
                # The daemon did not say who I am at this start. The
                # helper's log does: its first line names the container
                # it took the version back to, and the row carries that
                # id. Left open, the next start read the row as a swap
                # that never took place, and said so.
                selfupdate.mark_rolled_back(
                    config.history_file, rolled_back, container="",
                    old=_NEW_VERSION,
                    own_id=selfupdate.prep_line(_log_seen)[0])
        elif (pair.get("rolled_back") or pair.get("take_back_refused")
              or (pair.get("unknown") and not pair.get("cut_short"))):
            pass
        else:
            # A swap the helper cut off half-way (C7) is known not to
            # have happened, whatever the row's helper mark says.
            row_outcome = selfupdate.settle_history_row(
                config.history_file, _NEW_VERSION, self_name, self_id,
                lambda: selfupdate.helper_running(_helper_base),
                _log_seen, undone=bool(pair.get("half_swap")
                                       or pair.get("cut_short")),
                as_old=bool(self_name) and self_name != _helper_base)
            if row_outcome == "filled":
                print(f"History: patched selfupdate entry with new version v{_NEW_VERSION}")
            elif row_outcome == "not_happened":
                print("History: the self-update did not happen — the row "
                      "carries my own container id and no helper runs")
            elif row_outcome == "rolled_back":
                print("History: the self-update row carries my own id and "
                      "the helper's log shows the new container was made "
                      "— marked rolled back, not 'did not happen'")
            elif row_outcome == "beside":
                print("History: the self-update row carries my own id, but "
                      "I run as the renamed old container — the swap went "
                      "further than 'did not happen'; left as it is")
            elif row_outcome == "open":
                print("History: the self-update row carries my own id and "
                      "the helper may still be at work — left as it is")
    except Exception as e:
        print(f"History fixup failed (non-fatal): {e}")

    # One-shot migration: if a previous Docksentry version saved its own
    # container into the auto-update list (which routes through the
    # regular `docker stop` flow and kills PID 1 — #16), strip it and
    # notify so the user knows what happened and where to look. Use
    # cgroup-based detection so HOSTNAME-override compose setups don't
    # slip through.
    self_in_autoupdate = False
    try:
        own_name = checker._own_container_name()
        if own_name:
            auto_list = store.get_autoupdate()
            if own_name in auto_list:
                auto_list = [n for n in auto_list if n != own_name]
                store.save_autoupdate(auto_list)
                self_in_autoupdate = True
                print(f"Migration: removed {own_name!r} from auto-update list (use /selfupdate instead — see #16)")
    except Exception as e:
        print(f"Self-autoupdate migration check failed (non-fatal): {e}")

    # Labels on OUR OWN container that describe how another instance would
    # treat us — and that therefore do nothing here. Say so out loud.
    #
    # @LeeNX in #51: "I am not a fan of things that get ignored, it's a
    # pattern that you don't know you might be doing something wrong and
    # things look like they're just breaking." He is right, and the silent
    # ignore was mine: the #51 fix made `docksentry.auto` on our own
    # container inert without telling anyone. Inert-and-silent is the same
    # class of defect the issue was about, one layer down.
    try:
        own_name = checker._own_container_name()
        if own_name:
            own_labels = checker.get_container_labels(own_name) or {}
            for key, instead in (
                    ("auto", "AUTO_SELFUPDATE (or Settings › Updates)"),
                    ("enable", "AUTO_SELFUPDATE (or Settings › Updates)"),
                    ("exclude", "AUTO_SELFUPDATE (or Settings › Updates)"),
            ):
                if f"docksentry.{key}" in own_labels:
                    print(f"NOTE: docksentry.{key} is set on Docksentry's own "
                          f"container and has NO effect there — that label "
                          f"tells another instance how to treat this "
                          f"container, and no other instance is watching us. "
                          f"Self-update is governed by {instead}.")
    except Exception as e:
        print(f"Own-label check failed (non-fatal): {e}")

    # UPDATE_POLICY only bites when a version can actually be read, and on
    # most real hosts it cannot. The policy compares an old and a new
    # version string; those come from the OCI `image.version` label, or
    # failing that from a full `x.y.z` image tag. Almost nobody runs
    # `:1.2.3` — they run `:latest`, `:17`, `:31-apache`, `:main` — and when
    # nothing parses, the bump level is unknown and the update is allowed
    # through. That fail-open is deliberate, but the operator set
    # "patch only" and was never told it does not apply, which is the part
    # that is wrong: a `postgres:16` → `17` jump sails past a setting whose
    # entire purpose was to stop it. Measured on this developer's host: 0 of
    # 14 distinct images carried a parseable version.
    try:
        policy = (getattr(config, "update_policy", "all") or "all").lower()
        if policy != "all":
            covered = uncovered = 0
            for c in checker.get_running_containers():
                ver = ""
                try:
                    ver = checker.image_version_label(c.get("image", "")) or ""
                except Exception:
                    ver = ""
                if not (ver and checker._parse_semver(ver)):
                    _, _, tag = checker._parse_image(c.get("image", ""))
                    ver = tag if (tag and checker._parse_semver(tag)) else ""
                if ver:
                    covered += 1
                else:
                    uncovered += 1
            if uncovered:
                print(f"NOTE: UPDATE_POLICY={policy} can only hold back "
                      f"{covered} of {covered + uncovered} containers. The "
                      f"other {uncovered} carry no readable version (tags "
                      f"like :latest, :17 or :main), so their bump size "
                      f"cannot be judged and they update as if the policy "
                      f"were 'all'. Use docksentry.pin, "
                      f"docksentry.auto=false or MONITOR_ONLY_CONTAINERS to "
                      f"hold those back.")
    except Exception as e:
        print(f"Update-policy coverage check failed (non-fatal): {e}")

    _announce_heartbeat(config)

    # Start scheduler in background
    # On a self-update restart the start line below is left to the resumed
    # check; the scheduler has to know, so that a resumed check that does
    # not run still says it.
    scheduler.restart_unannounced = post_selfupdate_restart
    scheduler.start()

    # We are PID 1, so every orphan in the container lands on us — the
    # ssh masters ControlPersist leaves behind, in particular. Collected
    # from inside rather than by an init in front of us, because
    # changing ENTRYPOINT broke the self-update twice. See reaper.py.
    try:
        import reaper
        reaper.start()
    except Exception as e:
        print(f"Reaper could not start (non-fatal): {e}")

    # Interactive Discord bot (v2.0) — a second front-end onto the same
    # update engine. Only starts when DISCORD_BOT_TOKEN and
    # DISCORD_APP_ID are set; a failure here is never fatal, because a
    # Discord problem must not take down update checking.
    discord_bot = None
    try:
        from discord_bot import DiscordBot
        # `telegram=bot` is only used to hand a queued self-update on
        # after a Discord-triggered update releases the shared lock —
        # the same handoff the Web UI does. No Discord command reaches
        # into the Telegram bot for anything else.
        discord_bot = DiscordBot(config, store, engine, hosts=host_registry,
                                 checker=checker, telegram=bot,
                                 broadcast=broadcast, selfupdate_ctx=su_ctx)
        discord_bot.audit = audit_log
        if discord_bot.enabled:
            if discord_bot.start():
                _discord_ref["bot"] = discord_bot
            else:
                discord_bot = None
    except Exception as e:
        print(f"Discord bot failed to start (non-fatal): {e}")
        discord_bot = None

    def restart_discord():
        """Stop the running Discord bot and start one from the current
        config. Returns `(running, code, detail)` for the Web UI.

        The construction lives here rather than in `web_ui`, because this
        is the only place that holds everything a DiscordBot needs — the
        store, the engine, the host registry, the checker and the Telegram
        bot it hands a queued self-update to. Handing the Web UI a
        callback keeps it from having to learn any of that; it knows the
        credentials changed and nothing else.

        Never raises. A Discord problem must not be able to take down a
        settings save — the same rule that makes the start-up block above
        non-fatal, and there it matters even more: the settings are
        already written to disk by the time this runs.
        """
        old = _discord_ref.pop("bot", None)
        if old:
            try:
                old.stop()
            except Exception as e:
                print(f"Discord bot stop failed (non-fatal): {e}")
        try:
            fresh = DiscordBot(config, store, engine, hosts=host_registry,
                               checker=checker, telegram=bot,
                               broadcast=broadcast, selfupdate_ctx=su_ctx)
            fresh.audit = audit_log
            if not fresh.enabled:
                # No token, or a token with no application id. This is
                # also how the bot is switched OFF from the interface:
                # clear the token, save, and nothing is left running.
                return False, "disabled", ""
            if fresh.start():
                _discord_ref["bot"] = fresh
                warn = fresh.last_warning or ("", "")
                return True, warn[0], warn[1]
            code, detail = fresh.last_error or ("error", "")
            return False, code, detail
        except Exception as e:
            print(f"Discord bot restart failed (non-fatal): {e}")
            return False, "error", str(e)[:200]

    # Start Web UI if enabled
    if config.web_ui:
        from web_ui import WebUI
        web = WebUI(config, checker, bot, store, config.web_port,
                    config.web_password, backend=backend,
                    hosts=host_registry,
                    restart_discord=restart_discord, audit=audit_log)
        web.start()

    # Version + debug state up front — the container log is often the only
    # thing a headless user can paste, and "which version even is this?"
    # was the first question every time (#43, @LeeNX).
    from version import VERSION as _V
    print(f"Docksentry started. (v{_V}, debug {'ON' if config.debug else 'OFF'})")
    print(f"Schedule: {config.cron_schedule}")
    print(f"Excluded: {config.exclude_containers or 'none'}")
    print(f"Auto selfupdate: {'ON' if config.auto_selfupdate else 'OFF'}")
    print(f"Language: {config.language}")
    # "ON" meant "BOT_TOKEN and CHAT_ID are set", which stopped being the
    # same thing as "Telegram will do anything" once it gained a switch.
    # A boot line that says ON while the next line says it is switched
    # off is worse than no line.
    _tg_switch = getattr(config, "channel_telegram_enabled", True)
    print(f"Telegram: {'ON' if telegram_on and _tg_switch else 'OFF'}"
          + ("" if _tg_switch else " (switched off on the Connections page)"))
    if telegram_on:
        # Print count, not the IDs themselves — those are personal data.
        from config import allow_list
        _names, _why = allow_list(config.telegram_allowed_users)
        if _why:
            print(f"Telegram: TELEGRAM_ALLOWED_USERS {_why}, so nobody is "
                  f"let in")
        elif _names:
            print(f"Telegram allowed-users whitelist: {len(_names)} user(s)")
    _tg_open = open_group_warning(config)
    if _tg_open:
        print(_tg_open)
    if config.bot_label:
        print(f"Bot label: {config.bot_label}")
    if config.web_ui:
        print(f"Web UI: http://0.0.0.0:{config.web_port}")
    if config.discord_webhook:
        print("Discord: webhook configured")
    if config.webhook_url:
        # Don't log the full URL — it can contain auth tokens (Ntfy, Gotify,
        # Home Assistant) that would otherwise leak via `docker logs` or log
        # aggregators.
        print("Webhook: configured")

    # Say out loud which env vars settings.json is overruling (#53, @LeeNX).
    # He set DEBUG=true, read "debug OFF" two lines up, and had no way to
    # find out why. The saved value still wins — but silently winning was
    # the actual bug. Values for secrets are never in these lines; see
    # Config.env_override_lines / LOGGABLE_PERSISTENT_KEYS.
    for _line in config.env_override_lines():
        print(_line)

    # Send startup notification to all channels — unless we're resuming
    # from a self-update, in which case the scheduler's deferred-check
    # resume will send a more specific message (with version + "checking
    # your containers now").
    from version import VERSION
    from i18n import get_translator
    t = get_translator(config.language)

    # Where does /data actually live? (#2, @famewolf)
    #
    # He lost his settings on every recreate because his compose file
    # bind-mounted to `/app/data`, a path nothing in this image reads,
    # which left the real `/data` on the anonymous volume our Dockerfile's
    # `VOLUME ["/data"]` creates — new one per container, gone with the
    # old one. From inside, both mistakes are plainly visible in our own
    # mounts, so look before the loss instead of describing it after.
    storage_findings = []
    try:
        import storage_check
        storage_findings = storage_check.check(
            backend, checker._own_container_name(), config.data_dir)
        for _line in storage_check.describe(storage_findings):
            print(_line)
    except Exception as e:
        print(f"Storage check failed (non-fatal): {e}")

    # Data-loss alert (v1.22.0): BOT_TOKEN configured via env but no
    # settings.json. Originally reported by @famewolf in #2 when three of
    # his hosts rebooted at once and all three came back with the setup
    # wizard up.
    #
    # The old comment here claimed this combination "means real loss".
    # Measured on a fresh env-only install, three boots: /data ends up
    # holding version_state.json and nothing else, because
    # `save_persistent()` only ever runs from a user action. So somebody
    # who configures everything through the environment and never saves
    # anything in the Web UI has no settings.json, has lost nothing, and
    # was being told about "possible data loss" on every single restart.
    # The alert cried wolf at exactly the people with nothing to lose.
    #
    # So the question is no longer "is settings.json here" but "was it
    # ever here" — which we now record rather than infer, with a marker
    # written alongside every save. A missing settings.json with the
    # marker present is real loss and worth shouting about. Without the
    # marker it is a fresh volume or an env-only install, and shouting at
    # those people is what the alert had been doing all along.
    settings_missing = (
        bot.enabled
        and not os.path.exists(config.settings_file)
        and not post_selfupdate_restart
    )
    settings_ever_saved = config.settings_ever_saved()

    # A copy next to the data, and a way back from it (#2, @famewolf).
    #
    #   "I would REALLY REALLY like it if backups stored a local copy so
    #    restores are not dependent on another machine to get going
    #    again […] and an option to load most recent when no config is
    #    found."
    #
    # The obvious objection — a backup inside the volume it backs up
    # protects against nothing — is answered by what keeps actually
    # happening: settings.json going while the rest of the directory
    # survives, or a restore needed from a browser on the very machine
    # that is broken. It is not a substitute for the copy you keep
    # elsewhere, and does not pretend to be.
    restored_from = ""
    try:
        import backup as _backup
        if settings_missing and settings_ever_saved:
            newest = _backup.newest_local(config)
            if newest:
                restored_from = config.restore_settings_from(newest)
                if restored_from:
                    print(f"Restored settings from {newest} — settings.json "
                          f"was missing and this directory has held one "
                          f"before.")
                    settings_missing = False
        # One copy per boot, and only when the newest is stale, so a
        # restart loop cannot churn through the retention window and
        # leave five copies of the same minute.
        #
        # Skipped only on a boot where settings are demonstrably lost and
        # we could not put them back: archiving the damage would evict the
        # good copies, and five wipes in a row would leave five backups of
        # nothing. A *fresh* install still gets one — groups, pins and
        # links live in their own files, so "no settings.json yet" does
        # not mean "nothing worth keeping" (found while testing this: an
        # instance driven entirely from compose, with groups configured,
        # was getting no automatic backup at all).
        if not (settings_missing and settings_ever_saved):
            _backup.write_local_if_stale(config, store, VERSION,
                                         min_gap_seconds=0)
    except Exception as e:
        print(f"Local backup step failed (non-fatal): {e}")
    # …but a storage finding beats the inference either way: if the data
    # directory demonstrably cannot survive a recreate, say so even when
    # this particular boot happens to look tidy.
    storage_key = ""
    try:
        storage_key = storage_check.summary_key(storage_findings)
    except Exception:
        pass

    if killed_stopping:
        # Into the log as well, not only the notification channels. An
        # instance with no channels configured — or one whose channels
        # are the thing that is broken — would otherwise have no record
        # of it at all, which is how #62 stayed invisible in the first
        # place.
        print("Restart cause: the previous run was KILLED before it finished "
              "shutting down (exit 137). `docker stop` timed out; raise "
              "DOCKER_STOP_TIMEOUT if this repeats.")
    if requested_restart:
        print("Restart cause: requested (restart button or /restart)")
    elif restart_signal:
        print(f"Restart cause: external stop signal ({restart_signal}) — not a self-restart")

    # ── where this boot's notices go ──────────────────────────────
    # Every startup notice used to repeat the same four lines: Telegram
    # if it is on, every other channel if there are any. They are one
    # function now, because there is finally a rule that applies to all
    # of them at once.
    #
    # The rule: a self-update someone triggered privately does not
    # announce itself in a Discord channel. It is not one message that
    # gives the game away — the banner names the version, what's-new
    # names it again, and a failed recreate quotes the helper log — so
    # the boundary is drawn once, here, rather than at each notice in
    # turn where the next one added would miss it.
    #
    # Telegram and e-mail and ntfy are unaffected: those are the
    # operator's own channels, not the server everybody else reads.
    def deliver_private(text):
        """Hand `text` to whoever asked for this self-update, privately.

        Falls back to the Discord channel — and says why — when the DM
        bounces. That is the leak this whole path avoids, so it happens
        only when the alternative is losing the result: somebody ran
        `/selfupdate` and would otherwise never learn whether it worked.
        A bot cannot DM a user who has turned off direct messages from
        server members, and that is a setting only they can change,
        which is what the note tells them.
        """
        from discord_bot import send_private
        from notifier import DISCORD_CHANNELS
        if send_private(config, selfupdate_reply_to.get("discord_user"), text):
            return
        print("Self-update result could not be sent as a direct message — "
              "falling back to the Discord channel rather than losing it.")
        if not notifier.has_channels():
            return
        # Only the Discord channels: every other channel already has this
        # message from the ordinary fan-out.
        others = tuple(name for name, *_ in notifier.channel_states()
                       if name not in DISCORD_CHANNELS)
        notifier.send_message(
            t("selfupdate_private_undeliverable") + "\n" + text, skip=others)

    def boot_announce(text, reply=False):
        """One start-up notice, to every channel that should see it.

        Both recipients, always. The "started" line went to Telegram
        alone for a long time while the hard-kill note and the what's-new
        note went to both, so a Discord, e-mail or ntfy user never saw
        "restarted on vX" at all — found by @NotRetarded (#57) while
        testing the bot's own channel, where the start announcement
        arrived and nothing else did. Having one function say who hears a
        boot notice is how that stops being possible again.
        """
        from notifier import DISCORD_CHANNELS
        # `reply` marks the ONE notice that answers a request. Only that
        # one takes the private route: the privacy belongs to the person
        # who asked, not to everything the boot happens to say. Routing
        # all of it privately kept a storage-misconfiguration warning out
        # of the channel the operator watches and put it in the DMs of
        # whoever last ran /selfupdate — which may not even be them.
        private = bool(reply and selfupdate_reply_to)
        # One call: both legs carry the same text, and `skip` is what
        # keeps a private self-update's report out of the Discord
        # channels. Written out by hand this was the last of the urgent
        # pairs — "recreate failed", "storage is misconfigured",
        # "started on vX", the notices where losing one is worst.
        bot.announce_urgent(text,
                            skip=DISCORD_CHANNELS if private else ())
        if private:
            deliver_private(text)

    # A new version that did not stay up (F8): said here, with the end
    # of the helper's log — the reason and the new container's last
    # lines. The log is taken here, so the block below, which reports a
    # recreate that failed outright, finds nothing. The new version's
    # own start left it alone while the helper was still watching.
    if rolled_back:
        try:
            _htext = selfupdate.take_helper_log(
                config.selfupdate_helper_log, wait_for_helper=False)
            boot_announce(selfupdate.rollback_message(
                t, rolled_back, VERSION, _htext, skipped=refused_kept),
                reply=True)
            print(selfupdate.rollback_log_line(rolled_back) + "\n" + _htext)
        except Exception as e:                              # noqa: BLE001
            print(f"Could not report the rolled-back self-update "
                  f"(non-fatal): {e}")

    # Surface a failed self-update recreate (#43). The helper writes its
    # stdout/stderr to /data/selfupdate_helper.log; if the recreate rolled
    # back (podman rejected `docker run`, etc.) we finally have the reason
    # here instead of it vanishing with the --rm helper. On success the log
    # exists too but has no "rolling back" marker — consume it silently.
    # While the helper still watches this very start (F8) the log stays:
    # what it decides goes in there, for the start that comes after.
    _said_failure = False

    def _helper_now():
        """Whether the helper runs, for `take_helper_log`. The pair
        check asked a moment ago; where it heard that the helper runs
        (`helper_runs`) and this question gets no answer, or none can be
        asked because the daemon did not say who I am, it still runs:
        the log of a swap that has not begun went on such a look, with
        the helper about to write the whole swap into it."""
        runs = selfupdate.helper_running(_helper_base)
        if runs is None and pair.get("helper_runs"):
            return True
        return runs
    try:
        # Not while the log is the proof of a cut-off watch nobody has
        # settled: after a take-back the daemon would not finish (the
        # next start tries again with it), or while I watch myself after
        # one (`single_instance`). One older than the helper's longest
        # watch went here, and the proof with it (delta audit over F13).
        # Nor when the pair check got no answer and the log still is
        # such a proof: nothing is known then (delta audit over F14).
        # Nor when it is the open prep line of a swap the helper may have
        # cut off half-way (C7): the next start with an answer acts on it.
        # Nor the log of a swap that has not begun while its helper runs
        # (`take_helper_log`, `helper`): I am the old version, restarted
        # from outside in the helper's first seconds, and the helper
        # writes the swap and its watch into this file.
        _hcontent = ("" if pair.get("take_back_refused")
                     or (pair.get("unknown")
                         and (selfupdate.cut_off_watch(config)
                              or (selfupdate.prep_line(_log_seen)[0]
                                  and not selfupdate.swap_said(_log_seen))))
                     or pair.get("settling") else
                     selfupdate.take_helper_log(
                         config.selfupdate_helper_log,
                         helper=_helper_now))
        if _hcontent:
            if "rolling back" in _hcontent:
                _tail = _hcontent.strip()[-900:]
                _fail = t("selfupdate_recreate_failed", detail=_tail)
                # One failure has a known cause and a one-line answer, and
                # the raw text does not carry either. A container created
                # by 2.17.10 / beta.27 asks the next image for an
                # entrypoint that is no longer in it; the recreate then
                # fails on `exec: "…": no such file or directory` and the
                # rollback keeps the old one running. Docker's words for
                # that are true and useless — @famewolf and @NotRetarded
                # both got them and neither could act on them.
                if ("no such file or directory" in _hcontent
                        and "exec:" in _hcontent):
                    _fail += "\n\n" + t("selfupdate_recreate_hint")
                boot_announce(_fail, reply=True)
                _said_failure = True
                print("Self-update recreate failed — helper output:\n" + _hcontent)
            elif selfupdate.HELPER_BACKUP_FAILED_LINE in _hcontent:
                # The rename of the old container was refused, the helper
                # started it again unchanged: nothing was swapped. Said
                # like the recreate that failed, with the helper's words.
                boot_announce(
                    t("selfupdate_not_happened_start", version=VERSION)
                    + "\n```\n" + _hcontent.strip()[-900:] + "\n```",
                    reply=True)
                _said_failure = True
                print("Self-update did not happen, the old container could "
                      "not be renamed — helper output:\n" + _hcontent)
    except Exception as e:
        print(f"Could not read selfupdate helper log (non-fatal): {e}")
    # A network the helper could not hang the new container into: the
    # self-update is no failure, but a container behind a reverse proxy
    # or with its socket proxy in a second network is cut off, so it is
    # said, with the command that adds it. Where I am the container the
    # helper created, once.
    try:
        _missing = selfupdate.networks_to_say(config, _log_seen, self_id)
        if _missing:
            _cli = selfupdate._local_cli()
            _target = self_name or self_id[:12]
            # The helper's own arguments (alias, fixed address, links)
            # where its log has them; else the bare command.
            _args = selfupdate.network_commands(_log_seen)
            _cmds = {_net: (f"{_cli} {_args[_net]}" if _net in _args
                            else f"{_cli} network connect {_net} {_target}")
                     for _net, _why in _missing}
            # In the log too, with the command: it is said once, and
            # where no channel takes it (the Web UI alone, or the missing
            # network is the way out) the log is all there is.
            for _net, _why in _missing:
                print(f"Self-update: the new container is not in the "
                      f"network {_net} ({(_why or '?')[:200]}). Add it "
                      f"with: {_cmds[_net]}")
            boot_announce("\n".join(
                t("selfupdate_network_missing", network=_net,
                  error=(_why or "?")[:200], command=_cmds[_net])
                for _net, _why in _missing), reply=True)
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not report the missing networks (non-fatal): {e}")
    # A swap that did not happen with nothing in the helper's log to say
    # why (it never started, or it was never asked): the row says so
    # (`settle_history_row`), and so does one sentence. A failure the log
    # said above is that sentence already.
    # A swap cut off half-way says its own sentence (`single_instance.
    # message`) instead.
    if (row_outcome == "not_happened" and not _said_failure
            and not (pair.get("half_swap") or pair.get("cut_short"))):
        try:
            boot_announce(t("selfupdate_not_happened_start",
                            version=VERSION), reply=True)
        except Exception as e:                              # noqa: BLE001
            print(f"Could not report the self-update that did not "
                  f"happen (non-fatal): {e}")

    # ── what changed in the version that just booted ───────────
    # The self-update path already announces itself, but that is the
    # minority route: most people run `docker pull` + `up -d`, and that
    # was completely silent. Features shipped and sat unused because
    # nobody was told they existed (#2 — my own point).
    #
    # Read BEFORE the marker is written, and only announced when a
    # PREVIOUS version was recorded. On a first-ever boot there is
    # nothing to compare against, and "updated to v1.75.0" would be a
    # plain untruth on a fresh install.
    whatsnew_msg = ""
    # The version file to write once the watch of me kept me, where it
    # waits (`watch_open`).
    _version_due = ""
    try:
        import json as _json
        _prev = ""
        _vpath = getattr(config, "version_state_file", "")
        if _vpath and os.path.exists(_vpath):
            with open(_vpath, encoding="utf-8") as f:
                _prev = str((_json.load(f) or {}).get("version") or "")
        # `<own>_old` was up beside us (F11): its start rewrote this file
        # with its own version (2.19.x does that at every start, and so
        # does this code). My first start, before the reboot, announced
        # the update; said again, it sits next to the pair sentence as a
        # second "updated". Unless the reboot came in the seconds before
        # that first start got here: then it goes unsaid, and only the
        # start line names the new version. I can't tell those apart from
        # the file 2.x rewrote.
        # With the watch of me still open my first start said nothing
        # (`watch_open`, below), so it is said here once I have stayed
        # up: a reboot in the watch brings `<n>_old` up beside me on its
        # lent `always`, and "updated" went unsaid altogether (live,
        # Docker 29.10.2, 21.12.2026).
        _old_ran = pair.get("old_ran") and not watch_open
        if _prev and _prev != VERSION and not rolled_back and not _old_ran:
            from whatsnew import summary as _whatsnew
            whatsnew_msg = _whatsnew(_prev, VERSION, t)
        if _vpath and _prev != VERSION:
            _version_due = _vpath
            if not watch_open:
                from container_store import atomic_write_json
                atomic_write_json(_vpath, {"version": VERSION})
    except Exception as e:
        print(f"Could not build the what's-new notice (non-fatal): {e}")

    # An update caught mid-swap leaves a container stopped and renamed,
    # and the rollback that guards every other failure cannot run when the
    # process is killed outright. Repaired before anything else starts, so
    # a service that is down comes back before the next check runs.
    recovery_msg = ""
    try:
        # Every host's own journal, on that host (P1): one file for all
        # of them was overwritten by whichever recreate came second.
        recovery_msg = recover_interrupted_updates(config, host_registry, t)
        if recovery_msg:
            print(f"Recovery: {recovery_msg}")
    except Exception as e:
        print(f"Recovery check failed (non-fatal): {e}")

    if not post_selfupdate_restart:
        startup_msg = t("startup_message", version=VERSION)
        if requested_restart:
            startup_msg += t("startup_reason_requested")
        elif restart_signal:
            startup_msg += t("startup_reason_signal", signal=restart_signal)
        boot_announce(startup_msg)
        # Three different things used to share one alarming message.
        # Now: name the cause when we can see it, stay quiet when there is
        # nothing to mourn, and keep the old warning for the case it was
        # actually written for.
        storage_msg = ""
        if storage_key:
            _f = storage_check.first(storage_findings,
                                     storage_key[len("storage_"):]) or {}
            storage_msg = t(storage_key,
                            data_dir=_f.get("data_dir", config.data_dir),
                            source=_f.get("source", ""),
                            dest=_f.get("dest", ""))
        elif settings_missing and settings_ever_saved:
            # This one is real: a settings.json existed in this data
            # directory and is not there any more.
            print(f"Data loss: {config.settings_file} is gone, but this data "
                  f"directory has held one before. Restore a backup via Web "
                  f"UI → Settings → Import.")
            storage_msg = t("data_loss_alert")
        elif settings_missing:
            # Never saved here, so nothing was lost — the normal state for
            # an install driven purely by environment variables, which is
            # measurably most of them: `save_persistent()` only ever runs
            # from a user action, so such an install never writes one.
            # Worth a log line and nothing more; this used to be a warning
            # about possible data loss, on every single boot.
            print("No settings.json yet — everything is coming from the "
                  "environment. Normal until you save something in the Web "
                  "UI or via the bot.")
        if storage_msg:
            boot_announce(storage_msg)

    # Sent regardless of how we restarted — a self-update and a manual
    # pull both land the user on a new version, and both deserve the note.
    # Said even when a self-update restart suppresses the ordinary startup
    # line: "we were killed" is never the story that message tells.
    # `<own>_old` found running beside us, or stepped down (F11): said
    # with the other start notices, a self-update restart included.
    pair_msg = ""
    try:
        pair_msg = single_instance.message(t, pair)
        if pair_msg:
            print(f"Single instance: {pair_msg}")
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not word the single-instance notice (non-fatal): {e}")
    # The take-back answers a self-update somebody asked for, like the
    # helper's rollback: to them alone when they asked in private (delta
    # audit over F12). So does one the daemon would not finish: it names
    # the same self-update and its version (delta audit over F13). With
    # nobody asking in private both go to every channel. The rest are
    # notices for everybody.
    _taken_back = bool(pair_msg and (pair.get("rolled_back")
                                     or pair.get("take_back_refused")
                                     or pair.get("half_swap")
                                     or pair.get("cut_short")))
    if hard_kill or recovery_msg or killed_stopping or (
            pair_msg and not _taken_back):
        parts = []
        _sentence = ""
        if hard_kill:
            _sentence = hard_kill_sentence(config, t, time.time())
            if _sentence:
                parts.append(_sentence)
        elif killed_stopping:
            parts.append(t("startup_killed_stopping"))
        if pair_msg and not _taken_back:
            parts.append(pair_msg)
        if recovery_msg:
            parts.append(recovery_msg)
        # Nothing where the hard kill was all there was to say and a
        # crash loop has been told already.
        if parts:
            boot_announce("\n".join(parts))
            note_hard_kill_said(config, t, _sentence)
    if _taken_back:
        boot_announce(pair_msg, reply=True)

    def _say_whatsnew():
        if _kill_held:
            # Counted when it is said, not when this start began.
            _sentence = hard_kill_sentence(config, t, time.time())
            if _sentence:
                boot_announce(_sentence)
                note_hard_kill_said(config, t, _sentence)
        if _version_due and watch_open:
            from container_store import atomic_write_json
            atomic_write_json(_version_due, {"version": VERSION})
        if whatsnew_msg:
            boot_announce(whatsnew_msg, reply=True)
            print(whatsnew_msg)

    if watch_open and (whatsnew_msg or _version_due or _kill_held):
        # Said at my first start inside the helper's watch, before its
        # verdict, "Docksentry updated" came, and "rolled back" after it
        # (live repeat, 21.12.2026). It waits for the watch to keep me
        # now, and so does the version file, so a start after a watch a
        # reboot cut off still has it to say; a rollback removes me
        # before it comes.
        print("What's new: held back until the self-update's watch has "
              "kept this version.")
        single_instance.when_kept(_say_whatsnew)
    else:
        _say_whatsnew()

    # One-shot migration notice if we just stripped self from auto-update.
    if self_in_autoupdate:
        notice = t("migration_self_autoupdate_removed")
        boot_announce(notice)

    # Start bot listener (blocking).
    # When Telegram is off this just blocks until shutdown — scheduler/Web UI
    # run in their own threads.
    bot.listen(checker, scheduler)


if __name__ == "__main__":
    main()
