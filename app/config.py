#!/usr/bin/env python3
"""Configuration from environment variables with persistent overrides."""

import json
import os
import re
import tempfile


def _strip_quotes(value):
    """Strip matching outer single/double quotes from an env-var value.

    Docker Compose passes env values literally — writing
    ``BOT_TOKEN="abc123"`` in a compose file lands in the runtime env as
    the string ``"abc123"`` (quotes included). Downstream parsing then
    fails: the Telegram API call uses the wrong token (with quotes in
    it), ``int()`` conversion on a quoted number raises ValueError, etc.
    Reported by @LeeNX in #30 against ``BOT_TOKEN`` quoting.

    Only strip when the FIRST and LAST chars are the same quote type
    (``"…"`` or ``'…'``). Anything else (mismatched, single quote,
    trailing whitespace) is left alone so we don't accidentally strip
    a legitimately-quoted password / token. Empty strings pass through.
    """
    if not value or len(value) < 2:
        return value
    if value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value



#: Where our state used to live, unconditionally. `/data` is a popular
#: name — Portainer keeps its stacks there, and so do a dozen images — so
#: a fresh install should not claim it. But an existing one already has a
#: volume mounted there, and moving the default out from under it would
#: strand it on an empty directory. So: if something is mounted at
#: `/data`, that is deliberate and it wins. Otherwise the new default.
LEGACY_DATA_DIR = "/data"
DEFAULT_DATA_DIR = "/docksentry"


#: Files only we write. Presence of one of these is what makes a directory
#: *ours* — "something is mounted there" is not the same question, and
#: getting the two confused sends a running install to the setup screen.
_OURS = ("update_history.json", "autoupdate_containers.json",
         "pending_updates.json", "container_links.json")


def _looks_like_ours(path):
    try:
        return bool(set(os.listdir(path)) & set(_OURS))
    except OSError:
        return False


def _default_data_dir():
    """Where our state lives when `DATA_DIR` says nothing.

    Order matters. Our own files decide it whenever they exist, because
    `/data` is a name other people mount things at — mounting Portainer's
    stacks there (which our own compose file used to suggest!) must not
    turn their volume into our database.

    Only when neither directory holds anything of ours does the mount
    itself decide, and then it means "an install that has always used
    /data, booting for the first time".
    """
    if _looks_like_ours(LEGACY_DATA_DIR):
        return LEGACY_DATA_DIR
    if _looks_like_ours(DEFAULT_DATA_DIR):
        return DEFAULT_DATA_DIR
    # Nothing of ours anywhere yet, so this is a first boot: whoever
    # mounted something at `/data` meant it, and that is the install we
    # must not strand. NOT also asking whether `/docksentry` is a mount —
    # the image declares a VOLUME there, so it always is, and the extra
    # condition made this branch unreachable. Measured: an old compose
    # file with an empty volume at /data then wrote to the image's own
    # anonymous volume and lost it on the next recreate.
    try:
        if os.path.ismount(LEGACY_DATA_DIR):
            return LEGACY_DATA_DIR
    except OSError:
        pass
    return DEFAULT_DATA_DIR


def _env(key, default=""):
    """Read an env var and strip matching outer quotes. See _strip_quotes."""
    return _strip_quotes(os.environ.get(key, default))


_FRAME_SOURCE = re.compile(
    r"^(?:https?://)?(?:\*\.)?"
    r"(?:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*|\[[0-9A-Fa-f:]+\])"
    r"(?::(?:\d{1,5}|\*))?$")


def parse_frame_ancestors(raw):
    """The sources of `WEB_FRAME_ANCESTORS` as one string for the CSP
    `frame-ancestors` directive, or "" when the value is empty or not
    usable. Returns `(value, problem)`; `problem` is the first token
    that was refused ("" when none).

    Only `'self'` and origins are taken (`https://dash.lan`,
    `http://192.168.1.5:7575`, `*.example.com`, a bare host). Anything
    else — a `;`, a quote other than in `'self'`, a path, `'none'`, a
    bare `*` — refuses the whole value, so the pages stay closed
    rather than half-open and no other directive can be smuggled in.
    """
    tokens = [t for t in re.split(r"[\s,]+", str(raw or "").strip()) if t]
    out = []
    for tok in tokens:
        # `_env` strips one outer pair of quotes, which is all of
        # "'self'" when it stands alone; so plain `self` means 'self'.
        # What is copied from an address bar ("https://Dash.lan/") is the
        # same origin to a browser: capitals do not matter, and one
        # trailing slash is no path.
        tok = tok.lower()
        if tok.endswith("/") and len(tok) > 1:
            tok = tok[:-1]
        if tok == "self":
            tok = "'self'"
        if tok == "none":
            return "", tok
        if tok != "'self'" and not _FRAME_SOURCE.match(tok):
            return "", tok
        if tok not in out:
            out.append(tok)
    return " ".join(out), ""


def _frame_ancestors_from_env():
    value, bad = parse_frame_ancestors(_env("WEB_FRAME_ANCESTORS"))
    if bad:
        print(f"WEB_FRAME_ANCESTORS: {bad[:60]!r} is not a frame source "
              f"(use 'self' or origins like https://dash.lan); ignoring "
              f"the whole value, the Web UI stays closed to frames.",
              flush=True)
    return value


class _DamagedSettings(Exception):
    """settings.json parsed, but is not something we can read.

    Separate from `json.JSONDecodeError` only so the one handler in
    `_load_persistent` covers both without the shape check having to
    live outside the `try` — where it used to, which let a file
    containing `null` crash the start.
    """


def _clamp_int(value, lo, hi, default, name=""):
    """`value` as an int within [lo, hi], or `default` if it isn't one.

    For settings read back from settings.json, where the value could be a
    string, None, or out of range if the file was edited by hand — and
    where the consumer does `int(x) * something`, so a bad value is a
    crash rather than a wrong number.

    It SAYS so when it moves a value. That is the whole point of the
    second half of this function: the reason it exists is that
    `MONITOR_INTERVAL=30m` raised a ValueError during __init__ and turned
    into a boot loop, and the ranges came along for the ride. A range
    that silently rewrites a working configuration is a different thing
    from one that stops a crash — somebody who had set
    `DOCKER_STOP_TIMEOUT=5400` for a slow database would have found it
    killed half an hour earlier with nothing anywhere saying why (audit,
    16.11.2026). The documentation never asked for 5400; on v2.19.0 it
    said "Raise for slow-shutdown apps" and printed (1–3600). The point
    is that going above a range was silent.
    """
    try:
        want = int(value)
    except (TypeError, ValueError):
        if value not in (None, ""):
            print(f"WARNING: {name or 'setting'}={value!r} is not a number "
                  f"— using {default}.", flush=True)
        return default
    got = max(lo, min(want, hi))
    if got != want:
        print(f"WARNING: {name or 'setting'}={want} is outside the "
              f"allowed range {lo}–{hi} — using {got}.", flush=True)
    return got


#: The allowed range of every numeric setting, kept in one place.
#: `from_env()` clamps the environment to it, the constructor and the
#: settings.json load clamp the two session lengths to it, and the
#: Settings form in web_ui.py renders its min/max attributes and clamps a
#: save with the same tuples. Until 18.11.2026 the form had copies of its
#: own: when the environment ranges were widened on 16.11. the copies
#: stayed at 3600 and 50, so `DOCKER_STOP_TIMEOUT=5400` rendered as
#: `value="5400" max="3600"`, and the audit measured in headless Firefox
#: that the browser then refuses to submit the whole Settings form.
INT_RANGES = {
    "monitor_interval_seconds": (15, 86400),
    "cleanup_grace_hours": (0, 8760),
    "cleanup_backup_days": (1, 365),
    "disk_warn_percent": (1, 100),
    "weekly_report_weekday": (0, 6),
    "weekly_report_hour": (0, 23),
    "web_port": (1, 65535),
    "web_session_hours": (1, 720),
    "web_session_max_days": (1, 365),
    "healthcheck_max_starting": (30, 86400),
    "docker_stop_timeout": (1, 86400),
    "pull_timeout": (60, 86400),
    "smtp_port": (1, 65535),
    "heartbeat_interval": (30, 86400),
    # Minutes; 0 alerts at the next monitor pass, the way it always did.
    "health_alert_delay": (0, 1440),
}


#: Host names we won't accept from config — `local` always means the
#: machine Docksentry itself runs on and can't be reassigned.
RESERVED_HOST_NAMES = ("local", "all")
#: `all` is reserved too: `@all` is the "every host" target in commands,
#: so a host actually named `all` could never be addressed individually.


def parse_docker_hosts(raw):
    """Parse `DOCKER_HOSTS` into a list of {"name", "endpoint"} dicts (#7).

    Format: ``name:endpoint, name2:endpoint2`` — e.g.
    ``pve1:ssh://root@pve1, nas:tcp://nas:2375``. Only the FIRST colon
    separates name from endpoint, because endpoints contain colons too.

    Fails soft, deliberately: a malformed entry is skipped with a warning
    rather than taking the whole instance down. A typo'd host should cost
    you that host, not your monitoring. Empty/unset input gives an empty
    list, which means "single-host, exactly as before".

    Names are lowercased and must be alphanumeric plus `-`/`_` so they can
    serve as routing tokens in commands and as state-key prefixes without
    quoting. Duplicates and the reserved `local` are dropped.
    """
    hosts = []
    seen = set()
    for chunk in (raw or "").split(","):
        entry = chunk.strip()
        if not entry:
            continue
        name, sep, endpoint = entry.partition(":")
        name = name.strip().lower()
        endpoint = endpoint.strip()
        if not sep or not endpoint:
            print(f"DOCKER_HOSTS: skipping {entry!r} — expected name:endpoint")
            continue
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name):
            print(f"DOCKER_HOSTS: skipping {entry!r} — host name must be "
                  f"alphanumeric (plus - and _)")
            continue
        if name in RESERVED_HOST_NAMES:
            why = ("means the machine Docksentry runs on" if name == "local"
                   else "means every host, as in `/check @all`")
            print(f"DOCKER_HOSTS: skipping {entry!r} — {name!r} is reserved: "
                  f"it {why}")
            continue
        if name in seen:
            print(f"DOCKER_HOSTS: skipping duplicate host {name!r}")
            continue
        seen.add(name)
        hosts.append({"name": name, "endpoint": endpoint})
    return hosts


# Settings that can be changed via Web UI and persist across restarts
PERSISTENT_KEYS = [
    "cron_schedule", "exclude_containers", "auto_selfupdate", "auto_cleanup",
    "cleanup_grace_hours", "cleanup_backup_local_only", "cleanup_backup_days",
    "disk_warn_percent", "disk_warn_auto_cleanup",
    "quiet_hours_start", "quiet_hours_end",
    "weekly_report_enabled", "weekly_report_weekday", "weekly_report_hour",
    "web_setup_done", "ui_mode", "status_view",
    "language", "web_password", "web_username", "web_session_hours",
    "web_session_max_days", "discord_webhook", "webhook_url", "debug",
    "telegram_topic_id", "telegram_allowed_users",
    "healthcheck_max_starting",
    "bot_label", "docker_stop_timeout", "pull_timeout",
    "monitor_enabled", "monitor_interval_seconds", "monitor_events_enabled",
    "monitor_mass_stop_enabled", "health_alert_delay",
    "smtp_tls_verify", "monitor_only_containers", "insecure_registries",
    "registry_mirrors", "min_image_age_days",
    "api_tokens",
    "discord_bot_token", "discord_app_id", "discord_guild_id",
    "discord_allowed_users",
    "smtp_host", "smtp_port", "smtp_user", "smtp_password",
    "smtp_from", "smtp_to", "smtp_tls",
    "ntfy_url",
    "ntfy_server",
    "ntfy_topic",
    "ntfy_token",
    "ntfy_user",
    "ntfy_password",
    "matrix_homeserver",
    "matrix_room",
    "matrix_token",
    "apprise_url",
    "apprise_urls",
    "apprise_tag",
    "gotify_url",
    "gotify_token",
    # The per-channel switches (v2.5.0).
    "channel_discord_enabled",
    "channel_webhook_enabled",
    "channel_smtp_enabled",
    "channel_ntfy_enabled",
    "channel_gotify_enabled",
    "channel_matrix_enabled",
    "channel_apprise_enabled",
    "channel_telegram_enabled",
    "channel_discordbot_enabled",
    "discord_bot_channel",
    "discord_public_replies",
    "heartbeat_url", "heartbeat_interval",
]

# Attribute name → environment variable, for every persistent key that can
# be seeded from the environment. Written out by hand and checked against
# from_env() one key at a time — `key.upper()` is NOT the rule: MONITOR
# seeds monitor_enabled and MONITOR_INTERVAL seeds monitor_interval_seconds.
# web_setup_done and ui_mode have no env var at all and are absent here on
# purpose. Keep this in sync when a key is added to PERSISTENT_KEYS.
PERSISTENT_ENV_VARS = {
    "cron_schedule": "CRON_SCHEDULE",
    "exclude_containers": "EXCLUDE_CONTAINERS",
    "auto_selfupdate": "AUTO_SELFUPDATE",
    "auto_cleanup": "AUTO_CLEANUP",
    "cleanup_grace_hours": "CLEANUP_GRACE_HOURS",
    "cleanup_backup_local_only": "CLEANUP_BACKUP_LOCAL_ONLY",
    "cleanup_backup_days": "CLEANUP_BACKUP_DAYS",
    "disk_warn_percent": "DISK_WARN_PERCENT",
    "disk_warn_auto_cleanup": "DISK_WARN_AUTO_CLEANUP",
    "quiet_hours_start": "QUIET_HOURS_START",
    "quiet_hours_end": "QUIET_HOURS_END",
    "weekly_report_enabled": "WEEKLY_REPORT_ENABLED",
    "weekly_report_weekday": "WEEKLY_REPORT_WEEKDAY",
    "weekly_report_hour": "WEEKLY_REPORT_HOUR",
    "language": "LANGUAGE",
    "status_view": "STATUS_VIEW",
    "web_password": "WEB_PASSWORD",
    "web_username": "WEB_USERNAME",
    "web_session_hours": "WEB_SESSION_HOURS",
    "web_session_max_days": "WEB_SESSION_MAX_DAYS",
    "discord_webhook": "DISCORD_WEBHOOK",
    "webhook_url": "WEBHOOK_URL",
    "debug": "DEBUG",
    "telegram_topic_id": "TELEGRAM_TOPIC_ID",
    "telegram_allowed_users": "TELEGRAM_ALLOWED_USERS",
    "healthcheck_max_starting": "HEALTHCHECK_MAX_STARTING",
    "bot_label": "BOT_LABEL",
    "docker_stop_timeout": "DOCKER_STOP_TIMEOUT",
    "pull_timeout": "PULL_TIMEOUT",
    "monitor_enabled": "MONITOR",
    "monitor_interval_seconds": "MONITOR_INTERVAL",
    "monitor_events_enabled": "MONITOR_EVENTS",
    "monitor_mass_stop_enabled": "MONITOR_MASS_STOP",
    "health_alert_delay": "HEALTH_ALERT_DELAY",
    "smtp_tls_verify": "SMTP_TLS_VERIFY",
    "monitor_only_containers": "MONITOR_ONLY_CONTAINERS",
    "insecure_registries": "INSECURE_REGISTRIES",
    "registry_mirrors": "REGISTRY_MIRRORS",
    "min_image_age_days": "MIN_IMAGE_AGE_DAYS",
    "api_tokens": "API_TOKENS",
    "discord_bot_token": "DISCORD_BOT_TOKEN",
    "discord_app_id": "DISCORD_APP_ID",
    "discord_guild_id": "DISCORD_GUILD_ID",
    "discord_allowed_users": "DISCORD_ALLOWED_USERS",
    "smtp_host": "SMTP_HOST",
    "smtp_port": "SMTP_PORT",
    "smtp_user": "SMTP_USER",
    "smtp_password": "SMTP_PASSWORD",
    "smtp_from": "SMTP_FROM",
    "smtp_to": "SMTP_TO",
    "smtp_tls": "SMTP_TLS",
    "ntfy_url": "NTFY_URL",
    "ntfy_server": "NTFY_SERVER",
    "ntfy_topic": "NTFY_TOPIC",
    "ntfy_token": "NTFY_TOKEN",
    "ntfy_user": "NTFY_USER",
    "ntfy_password": "NTFY_PASSWORD",
    "matrix_homeserver": "MATRIX_HOMESERVER",
    "matrix_room": "MATRIX_ROOM",
    "matrix_token": "MATRIX_TOKEN",
    "apprise_url": "APPRISE_URL",
    "apprise_urls": "APPRISE_URLS",
    "apprise_tag": "APPRISE_TAG",
    "gotify_url": "GOTIFY_URL",
    "gotify_token": "GOTIFY_TOKEN",
    "channel_discord_enabled": "CHANNEL_DISCORD_ENABLED",
    "channel_webhook_enabled": "CHANNEL_WEBHOOK_ENABLED",
    "channel_smtp_enabled": "CHANNEL_SMTP_ENABLED",
    "channel_ntfy_enabled": "CHANNEL_NTFY_ENABLED",
    "channel_gotify_enabled": "CHANNEL_GOTIFY_ENABLED",
    "channel_matrix_enabled": "CHANNEL_MATRIX_ENABLED",
    "channel_apprise_enabled": "CHANNEL_APPRISE_ENABLED",
    "channel_telegram_enabled": "CHANNEL_TELEGRAM_ENABLED",
    "channel_discordbot_enabled": "CHANNEL_DISCORDBOT_ENABLED",
    "discord_bot_channel": "DISCORD_BOT_CHANNEL",
    "discord_public_replies": "DISCORD_PUBLIC_REPLIES",
    "heartbeat_url": "HEARTBEAT_URL",
    "heartbeat_interval": "HEARTBEAT_INTERVAL",
}

# The value from_env() ends up with when the variable is absent — already
# parsed (bool / int / list), not the raw string, so the comparison in
# _detect_env_overrides is against the same type the attribute holds.
#
# These duplicate the defaults written inline in from_env(); keeping them
# honest is test_env_override.py's job — it builds a Config with every
# variable stripped from the environment and asserts each attribute comes
# out equal to its entry here, so a default changed in one place and not
# the other fails the suite instead of quietly skewing the detection.
#
# Deliberately NOT read from the Dockerfile: the image the process happens
# to run in is not the authority on what Docksentry's defaults are (it can
# be an old image, a rebuild, or no image at all when run from source).
PERSISTENT_ENV_DEFAULTS = {
    "cron_schedule": "0 18 * * *",
    "exclude_containers": [],
    "auto_selfupdate": False,
    "auto_cleanup": False,
    "cleanup_grace_hours": 24,
    "cleanup_backup_local_only": False,
    "cleanup_backup_days": 7,
    "disk_warn_percent": 85,
    "disk_warn_auto_cleanup": False,
    "quiet_hours_start": "",
    "quiet_hours_end": "",
    "weekly_report_enabled": False,
    "weekly_report_weekday": 0,
    "weekly_report_hour": 9,
    "language": "en",
    "status_view": "table",
    "web_password": "",
    "web_username": "",
    "web_session_hours": 8,
    "web_session_max_days": 7,
    "discord_webhook": "",
    "webhook_url": "",
    "debug": False,
    "telegram_topic_id": "",
    "telegram_allowed_users": [],
    "healthcheck_max_starting": 600,
    "bot_label": "",
    "docker_stop_timeout": 60,
    "pull_timeout": 1800,
    "monitor_enabled": True,
    "monitor_interval_seconds": 60,
    "monitor_events_enabled": True,
    "monitor_mass_stop_enabled": True,
    "health_alert_delay": 0,
    "smtp_tls_verify": True,
    "monitor_only_containers": [],
    "insecure_registries": [],
    "registry_mirrors": [],
    "min_image_age_days": 0,
    "api_tokens": [],
    "discord_bot_token": "",
    "discord_app_id": "",
    "discord_guild_id": "",
    "discord_allowed_users": [],
    "smtp_host": "",
    "smtp_port": 587,
    "smtp_user": "",
    "smtp_password": "",
    "smtp_from": "",
    "smtp_to": "",
    "smtp_tls": "starttls",
    "ntfy_url": "",
    "ntfy_server": "",
    "ntfy_topic": "",
    "ntfy_token": "",
    "ntfy_user": "",
    "ntfy_password": "",
    "matrix_homeserver": "",
    "matrix_room": "",
    "matrix_token": "",
    "apprise_url": "",
    "apprise_urls": "",
    "apprise_tag": "",
    "gotify_url": "",
    "gotify_token": "",
    "channel_discord_enabled": True,
    "channel_webhook_enabled": True,
    "channel_smtp_enabled": True,
    "channel_ntfy_enabled": True,
    "channel_gotify_enabled": True,
    "channel_matrix_enabled": True,
    "channel_apprise_enabled": True,
    "channel_telegram_enabled": True,
    "channel_discordbot_enabled": True,
    "discord_bot_channel": "",
    "discord_public_replies": False,
    "heartbeat_url": "",
    "heartbeat_interval": 60,
}

# Persistent keys whose *value* may be printed (startup log, Web UI hint).
# Deliberately an ALLOW-list: everything not named here — including any key
# someone adds to PERSISTENT_KEYS later — is treated as a secret and gets
# reported by name only. Forgetting to add a harmless key here costs a bit
# of detail in one log line; forgetting to add a secret to a deny-list
# would put a password into `docker logs`.
LOGGABLE_PERSISTENT_KEYS = {
    "cron_schedule", "exclude_containers", "auto_selfupdate", "auto_cleanup",
    "cleanup_grace_hours", "cleanup_backup_local_only", "cleanup_backup_days",
    "disk_warn_percent", "disk_warn_auto_cleanup",
    "quiet_hours_start", "quiet_hours_end",
    "weekly_report_enabled", "weekly_report_weekday", "weekly_report_hour",
    "web_setup_done", "ui_mode", "status_view", "language", "debug",
    "healthcheck_max_starting", "bot_label", "docker_stop_timeout",
    "pull_timeout",
    "monitor_enabled", "monitor_interval_seconds", "monitor_events_enabled",
    "monitor_mass_stop_enabled", "health_alert_delay",
    "smtp_tls_verify", "monitor_only_containers", "insecure_registries",
    "registry_mirrors", "min_image_age_days",
    "channel_discord_enabled",
    "channel_webhook_enabled",
    "channel_smtp_enabled",
    "channel_ntfy_enabled",
    "channel_gotify_enabled",
    "channel_matrix_enabled",
    "channel_apprise_enabled",
    "channel_telegram_enabled",
    "channel_discordbot_enabled",
    "discord_public_replies",
    "heartbeat_interval",
}
# NOT loggable, for the record: web_password, discord_webhook, webhook_url,
# heartbeat_url (it carries the check's secret),
# discord_bot_token (credentials / tokenised URLs) and telegram_topic_id +
# telegram_allowed_users + discord_allowed_users + discord_guild_id +
# discord_app_id (personal data, or identifiers for someone's private
# server — main.py already prints only the *count* of allowed users for the
# same reason). The allow-list above means none of these needed adding
# anywhere to be treated as secret; they are named here so that a later
# reader can see the decision was made rather than missed.

# ── Checking a saved value (29.11.2026) ───────────────────────────────
# settings.json is a file a person can edit and a restore can fill, and
# every value in it used to be taken as it stood: `monitor_interval_seconds:
# "abc"`, `cron_schedule: "nonsense-value"`, `auto_cleanup: "maybe"` all
# came through unchanged and unsaid (measured). The type each setting must
# have is the type of its environment default; the two keys without an
# environment variable are named here.
SETTING_TYPES = dict({k: type(v) for k, v in PERSISTENT_ENV_DEFAULTS.items()},
                     web_setup_done=bool, ui_mode=str)

#: The settings that decide who gets in. On a load, the fallback for a
#: value that cannot be used is the environment's — and that is usually
#: empty, which here means "everyone" or "no password". So a damaged value
#: of these is said and left as it is, never swapped for the open one.
ACCESS_KEYS = frozenset({"web_password", "web_username",
                         "telegram_allowed_users", "discord_allowed_users",
                         "discord_guild_id", "api_tokens"})

#: The settings of ACCESS_KEYS that are edited on the Connections page;
#: the others are under Settings, except those of ENV_ONLY_KEYS.
CONNECTIONS_ACCESS_KEYS = frozenset({"telegram_allowed_users",
                                     "discord_allowed_users",
                                     "discord_guild_id"})

#: Settings of ACCESS_KEYS that no Web page has a field for: only their
#: environment variable sets them. The API tokens' one card on
#: Connections says so and shows names, never a form (pre-tag audit of
#: 3.0, P15/P27: the start log sent people to Settings for them).
ENV_ONLY_KEYS = {"api_tokens": "API_TOKENS"}


def page_of(key):
    """The Web UI page a start-log line sends someone to for `key`, or
    the environment variable for a key no page sets (ENV_ONLY_KEYS)."""
    if key in ENV_ONLY_KEYS:
        return ENV_ONLY_KEYS[key]
    return "Connections" if key in CONNECTIONS_ACCESS_KEYS else "Settings"


def set_again(key):
    """The end of a start-log line about a saved `key` that cannot be
    used: where to set it again (`page_of`).

    For a key no page sets, the variable alone does not do it: the saved
    value is left as it is and outranks the variable, so the line said
    to set API_TOKENS and that changed nothing (measured 03.12.2026: a
    saved `"api_tokens": 5` with API_TOKENS set still read 5; the key
    taken out of settings.json, the variable's tokens applied)."""
    if key in ENV_ONLY_KEYS:
        return (f"no page has a field for it, and the saved value outranks "
                f"the {page_of(key)} environment variable: take \"{key}\" "
                f"out of settings.json, then {page_of(key)} applies")
    return f"set it again under {page_of(key)}"


#: The allow lists: empty means everyone. A saved one whose entries are
#: none of them names is not usable rather than emptied.
OPEN_WHEN_EMPTY = frozenset({"telegram_allowed_users",
                             "discord_allowed_users"})

#: `check_setting`'s answer for a value that cannot be used at all.
UNUSABLE = object()


def _lets_everyone_in(current, key="telegram_allowed_users"):
    """True for an allow list the gates read as "everyone": an empty
    list, nothing else (`allow_list`). A value that is not a list or a
    list of no names lets nobody in, in both bots. A load lets more than
    lists through (see ACCESS_KEYS), so anything else is only looked at,
    never iterated."""
    return allow_list(current)[0] is None


def allow_list(value):
    """`(names, why)` for an allow list as a gate reads it.

    `names` is None when the list lets everyone in, which is only an
    empty list: the setting that was not configured. Otherwise it is
    the list of ids that may (text or whole numbers; blank entries and
    anything else are no name). `why` is "" unless nobody gets in: a
    value that is not a list (None, {}, 0, False, 12345, true, "") or a
    list with no usable entry (`[""]`) lets NOBODY in, in both bots
    alike, with that sentence for the log. A load leaves such a saved
    value as it is (ACCESS_KEYS), so the gates must not read it as
    "unconfigured"."""
    if not isinstance(value, list):
        return [], f"is a {type(value).__name__}, not a list"
    if not value:
        return None, ""
    names = [str(u).strip() for u in value
             if isinstance(u, (str, int)) and not isinstance(u, bool)
             and str(u).strip()]
    if not names:
        return [], "has no usable entry"
    return names, ""


def env_allow_kept(key, value, env_value, owner=None):
    """`value` for an allow list, except that a saved empty list does not
    override a non-empty one from the environment (TELEGRAM_ALLOWED_USERS /
    DISCORD_ALLOWED_USERS): then the environment's names apply. Every
    other value, and every other key, comes back as it is. A saved list
    with names still wins over the environment, as for every setting.

    Versions up to 2.3.0 wrote every key on every save, so an empty list
    can sit in a settings.json that nobody set on purpose, and it must not
    open a gate the environment closed.

    With `owner` (the Config), a substitution is noted on it, so that
    `save_persistent` does not write the environment's names into
    settings.json: a saved list outranks the environment, and the names
    would stay in force after the variable is changed or removed."""
    if (key in OPEN_WHEN_EMPTY and isinstance(value, list) and not value
            and allow_list(env_value)[0]):
        if owner is not None:
            noted = getattr(owner, "_allow_from_env", None)
            if noted is None:
                noted = set()
                setattr(owner, "_allow_from_env", noted)
            noted.add(key)
        return list(env_value)
    return value


def allow_nobody_text(key, why, owner=None):
    """The sentence the Telegram and Discord gates log when an allowed-users
    list lets nobody in. It names where the value lives (a saved value in
    settings.json outranks the environment variable) and gives both ways
    out: the button on the Connections page, and the edit that lets everyone
    in. With names in the environment, `[]` hands the gate to that list
    instead (`env_allow_kept`), and the sentence says so."""
    var = PERSISTENT_ENV_VARS[key]
    text = (f'the allowed-users list {why}, so nobody is let in. It comes '
            f'from "{key}" in settings.json (a saved value outranks {var}). '
            f'Set it to the user IDs that may, or to [] to let everyone in: '
            f'edit "{key}": [] there and restart, or use the \'Clear list '
            f'(allow everyone)\' button under Connections in the web UI.')
    if allow_list((getattr(owner, "_env_seeded", None) or {}).get(key))[0]:
        text += (f" With names in {var}, [] gives the environment's list "
                 f"instead of letting everyone in; to allow everyone, "
                 f"remove {var} as well.")
    return text


def _blank(entry):
    """An entry that is text with nothing in it: no name, and no entry
    either. Telegram skips it, so it cannot be what restricts a list."""
    return isinstance(entry, str) and not entry.strip()


def check_restored(key, value, current):
    """`check_setting` for a value coming back from a backup, given the
    value in force now. `(value, note, as_is)`.

    A value that cannot be used is left out and the current one stays.
    For an allow list that is anything that is not a list — None, {}, 0,
    a number, true, text — and a list of no names, blank entries
    included (`[""]`, `[{"id": …}, ""]`). A value that is not a list is
    left out in every case, on purpose: no gate reads it as a list, and a
    restore does not make "nobody" of it. The one exception is a list of
    no names (`[{"id": …}]`, `[""]`) over a current value its own gate
    reads as everyone (`_lets_everyone_in`): leaving it out there would
    keep the gate open, and at the start or on a new instance the
    current list is the environment's, which usually is empty. So that
    list is taken as it is, the way a load takes it (see ACCESS_KEYS),
    and `as_is` says so. Both gates refuse every user on such a list
    until it is set again (the Connections page has a button for that).
    All of it is measured cell by cell in test_allow_list_restore_matrix.
    """
    if key in OPEN_WHEN_EMPTY and not isinstance(value, list):
        return UNUSABLE, f"is a {type(value).__name__}, not a list", False
    got, note = check_setting(key, value)
    if (got is UNUSABLE and key in OPEN_WHEN_EMPTY
            and _lets_everyone_in(current, key)):
        return value, note, True
    return got, note, False

_TRUE = ("true", "1", "yes", "on")
_FALSE = ("false", "0", "no", "off", "")


def check_setting(key, value):
    """`(value, note)` for one saved setting.

    `value` is what to apply — the saved one, or what it can be read as —
    or `UNUSABLE`. `note` is None when the value was fine as it stood,
    otherwise a short sentence for the log: what was converted, or why it
    cannot be used. A key without a known type passes as it is.
    """
    want = SETTING_TYPES.get(key)
    if want is None:
        return value, None
    if want is bool:
        if isinstance(value, bool):
            return value, None
        if isinstance(value, int) and value in (0, 1):
            return bool(value), f"{value} read as {'on' if value else 'off'}"
        if isinstance(value, str) and value.strip().lower() in _TRUE + _FALSE:
            on = value.strip().lower() in _TRUE
            return on, f"text read as {'on' if on else 'off'}"
        return UNUSABLE, "is neither on nor off"
    if want is int:
        if isinstance(value, bool):
            return UNUSABLE, "is a switch, not a number"
        note = None
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        elif isinstance(value, str):
            try:
                value = int(value.strip())
            except ValueError:
                return UNUSABLE, "is not a number"
            note = "text read as a number"
        if not isinstance(value, int):
            return UNUSABLE, "is not a number"
        if key in INT_RANGES:
            lo, hi = INT_RANGES[key]
            held = max(lo, min(value, hi))
            if held != value:
                return held, f"is outside {lo}–{hi}, held to {held}"
        return value, note
    if want is str:
        if isinstance(value, str):
            if key == "cron_schedule":
                from scheduler import validate_cron
                ok, why = validate_cron(value)
                if not ok:
                    return UNUSABLE, f"is not a schedule ({why})"
            return value, None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            # A topic id saved as a number is the same id; not news.
            return str(value), None
        return UNUSABLE, f"is a {type(value).__name__}, not text"
    if want is list:
        if isinstance(value, str):
            names = [p.strip() for p in value.split(",") if p.strip()]
            if not names and key in OPEN_WHEN_EMPTY:
                # Text with no name in it is no "not configured" list:
                # read as [] it would let everyone in. Not usable, so a
                # load leaves it as saved (ACCESS_KEYS) and the gates
                # let nobody in. (A restore of the same text over an
                # open list is left out, see check_restored.)
                return UNUSABLE, "has no usable entry"
            return names, "text read as a comma-separated list"
        if not isinstance(value, list):
            return UNUSABLE, f"is a {type(value).__name__}, not a list"
        if key == "api_tokens":
            # The documented form, and the one every reader takes:
            # "name:token", as in API_TOKENS. Only dicts were kept, so a
            # saved list in that form was emptied at the start and every
            # scraper got 401 (pre-tag audit of 3.0, P11). A dict was
            # kept as well, and the token reader takes strings only: every
            # request that carried a token raised on it (delta audit of
            # 3.0). Anything but "name:token" is left out now, and said.
            kept = [v for v in value if isinstance(v, str)
                    and v.partition(":")[2].strip()]
        else:
            kept = [str(v) if isinstance(v, int) and not isinstance(v, bool)
                    else v for v in value]
            kept = [v for v in kept if isinstance(v, str)]
        if key in OPEN_WHEN_EMPTY:
            kept = [v for v in kept if not _blank(v)]
        if value and not kept and key in OPEN_WHEN_EMPTY:
            # Leaving every entry out would empty the list, and an empty
            # allow list lets everyone in. Not usable instead, so it is
            # not swapped for the open value (see ACCESS_KEYS).
            return UNUSABLE, "holds no entry that is a name"
        if len(kept) != len(value):
            return kept, (f"{len(value) - len(kept)} entr"
                          f"{'y' if len(value) - len(kept) == 1 else 'ies'}"
                          f" left out")
        return kept, None
    return value, None


def _masked(key, value):
    """`value` with the credential in an address masked
    (`secret_settings.mask_url`), when it carries one: a loggable key can
    hold such an address (REGISTRY_MIRRORS with `user:pass@`), and the
    log and the Settings page show loggable values."""
    import secret_settings
    if not secret_settings.is_secret(key, value):
        return value
    if isinstance(value, (list, tuple)):
        return [secret_settings.mask_url(v) for v in value]
    return secret_settings.mask_url(value)


def _shown(key, value):
    """A value for the log — or only its type, for one that may not be
    logged (see LOGGABLE_PERSISTENT_KEYS). A number or a switch is shown
    either way; no secret has that type."""
    if (key in LOGGABLE_PERSISTENT_KEYS
            or SETTING_TYPES.get(key) in (int, bool)):
        text = repr(_masked(key, value))
        return text if len(text) <= 60 else text[:60] + "…"
    return f"<{type(value).__name__}, not shown>"


def _named(key, value):
    """`key (ENV_VAR=value)` — the setting by both its names, since the
    environment variable is the one people set — or `key=value`."""
    env = PERSISTENT_ENV_VARS.get(key)
    if env:
        return f"{key} ({env}={_shown(key, value)})"
    return f"{key}={_shown(key, value)}"


# Which Settings tab a key is edited on. Only meaningful for keys that
# actually have a field in the Web UI form — a warning that doesn't say
# where to go isn't worth printing. Keys with no field of their own are
# absent and get the settings.json-only wording instead.
PERSISTENT_SETTINGS_TAB = {
    "language": "General",
    "cron_schedule": "General",
    "exclude_containers": "General",
    "debug": "General",
    "web_password": "General",
    "web_username": "General",
    "web_session_hours": "General",
    "web_session_max_days": "General",
    "auto_selfupdate": "Updates",
    "healthcheck_max_starting": "Updates",
    "docker_stop_timeout": "Updates",
    "pull_timeout": "Updates",
    "auto_cleanup": "Cleanup",
    "cleanup_grace_hours": "Cleanup",
    "cleanup_backup_days": "Cleanup",
    "cleanup_backup_local_only": "Cleanup",
    "disk_warn_percent": "Notifications",
    "heartbeat_url": "Notifications",
    "heartbeat_interval": "Notifications",
    "disk_warn_auto_cleanup": "Notifications",
    "quiet_hours_start": "Notifications",
    "quiet_hours_end": "Notifications",
    "weekly_report_enabled": "Notifications",
    "weekly_report_weekday": "Notifications",
    "weekly_report_hour": "Notifications",
    "monitor_enabled": "Notifications",
    "monitor_events_enabled": "Notifications",
    "monitor_mass_stop_enabled": "Notifications",
    "monitor_interval_seconds": "Notifications",
    "health_alert_delay": "Notifications",
    "telegram_topic_id": "Connections",
    "telegram_allowed_users": "Connections",
    "bot_label": "Connections",
    "discord_webhook": "Connections",
    "discord_bot_token": "Connections",
    "discord_app_id": "Connections",
    "discord_guild_id": "Connections",
    "discord_allowed_users": "Connections",
    "smtp_host": "Connections",
    "smtp_port": "Connections",
    "smtp_user": "Connections",
    "smtp_password": "Connections",
    "smtp_from": "Connections",
    "smtp_to": "Connections",
    "smtp_tls": "Connections",
    "smtp_tls_verify": "Connections",
    "ntfy_url": "Connections",
    "ntfy_server": "Connections",
    "ntfy_topic": "Connections",
    "ntfy_token": "Connections",
    "ntfy_user": "Connections",
    "ntfy_password": "Connections",
    "matrix_homeserver": "Connections",
    "matrix_room": "Connections",
    "matrix_token": "Connections",
    "apprise_url": "Connections",
    "apprise_urls": "Connections",
    "apprise_tag": "Connections",
    "gotify_url": "Connections",
    "gotify_token": "Connections",
    "channel_discord_enabled": "Connections",
    "channel_webhook_enabled": "Connections",
    "channel_smtp_enabled": "Connections",
    "channel_ntfy_enabled": "Connections",
    "channel_gotify_enabled": "Connections",
    "channel_matrix_enabled": "Connections",
    "channel_apprise_enabled": "Connections",
    "channel_telegram_enabled": "Connections",
    "channel_discordbot_enabled": "Connections",
    "discord_bot_channel": "Connections",
    "discord_public_replies": "Connections",
    "webhook_url": "Connections",
}


class Config:
    def __init__(self, bot_token, chat_id, cron_schedule, exclude_containers, data_dir,
                 auto_selfupdate, auto_cleanup, cleanup_grace_hours,
                 cleanup_backup_local_only, cleanup_backup_days,
                 disk_warn_percent, disk_warn_auto_cleanup,
                 quiet_hours_start, quiet_hours_end,
                 weekly_report_enabled, weekly_report_weekday, weekly_report_hour,
                 language, web_ui, web_port, web_password,
                 discord_webhook, webhook_url, telegram_topic_id,
                 telegram_allowed_users, healthcheck_max_starting,
                 bot_label, docker_stop_timeout,
                 docker_username, docker_password,
                 docker_auth_config, docker_registry,
                 pull_timeout=1800,
                 heartbeat_url="", heartbeat_interval=60,
                 smtp_host="", smtp_port=587, smtp_user="", smtp_password="",
                 smtp_from="", smtp_to="", smtp_tls="starttls",
                 auto_update_all=False,
                 monitor_enabled=True, monitor_interval_seconds=60,
                 monitor_events_enabled=True, monitor_mass_stop_enabled=True,
                 health_alert_delay=0,
                 smtp_tls_verify=True,
                 monitor_only_containers=None, insecure_registries=None,
                 registry_mirrors=None, min_image_age_days=0,
                 api_tokens=None,
                 telegram_polling=True, debug=False, update_policy="all",
                 container_cli="auto", docker_hosts="",
                 discord_bot_token="", discord_app_id="", discord_guild_id="",
                 discord_allowed_users=None,
                 ntfy_url="",
                 ntfy_server="",
                 ntfy_topic="",
                 ntfy_token="",
                 ntfy_user="",
                 ntfy_password="",
                 matrix_homeserver="",
                 matrix_room="",
                 matrix_token="",
                 apprise_url="",
                 apprise_urls="",
                 apprise_tag="",
                 gotify_url="",
                 gotify_token="",
                 channel_discord_enabled=True,
                 channel_webhook_enabled=True,
                 channel_smtp_enabled=True,
                 channel_ntfy_enabled=True,
                 channel_gotify_enabled=True,
                 channel_matrix_enabled=True,
                 channel_apprise_enabled=True,
                 channel_telegram_enabled=True,
                 channel_discordbot_enabled=True,
                 discord_bot_channel="",
                 discord_public_replies=False,
                 web_username="", web_session_hours=8,
                 web_session_max_days=7,
                 status_view="table", web_frame_ancestors=""):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.cron_schedule = cron_schedule
        self.exclude_containers = exclude_containers
        self.data_dir = data_dir
        self.pending_file = os.path.join(data_dir, "pending_updates.json")
        self.history_file = os.path.join(data_dir, "update_history.json")
        self.pinned_file = os.path.join(data_dir, "pinned_containers.json")
        self.autoupdate_file = os.path.join(data_dir, "autoupdate_containers.json")
        self.settings_file = os.path.join(data_dir, "settings.json")
        # A marker saying "settings.json existed at some point" (#2).
        # Without it, a missing settings.json is ambiguous: it means real
        # loss for someone who configured things in the Web UI, and
        # absolutely nothing for someone who drives everything from the
        # environment and never saved — measured, an env-only install
        # never writes one. The old alert could not tell those apart and
        # warned both about "possible data loss" on every restart.
        #
        # It records an observation, never a setting, which is why it is
        # its own file rather than a key in settings.json: nothing here
        # can ever end up outranking an environment variable (#53).
        self.settings_seen_file = os.path.join(data_dir, ".settings_seen")
        # Whether this instance was set up: "claimed" once a password or
        # the wizard's "no password" choice was saved here, "open" for a
        # save that brought neither. The Web UI lock reads it
        # (`setup_claimed`). `.settings_seen` alone could not tell: any
        # save wrote it, a Telegram /debug on a fresh instance too, and
        # that locked the Web UI for good (measured on 4eaee6d).
        self.setup_state_file = os.path.join(data_dir, ".setup_state")
        # Written just before we ask ourselves to stop, so the next boot
        # can tell "somebody pressed restart" from "something stopped us".
        # Without it the banner claimed an external stop signal after our
        # own restart button — true of the mechanism, false about what
        # happened, which is the sort of message that sends people
        # looking for a host reboot that never occurred.
        self.restart_request_file = os.path.join(data_dir, "restart_request.json")
        # DEBUG follows the same precedence as every other persistent key:
        # the env var seeds the initial value, and a later /debug or Web UI
        # toggle persisted to settings.json still overrides on load (see
        # _load_persistent — "debug" is in PERSISTENT_KEYS). That precedence
        # is unchanged since #53 — but it is now announced instead of
        # happening silently; see _detect_env_overrides.
        self.debug = debug
        self.auto_selfupdate = auto_selfupdate
        # Global "auto-update every checked container" (Watchtower-style),
        # opposed to the per-container auto-update opt-in (#45, @NotRetarded).
        self.auto_update_all = auto_update_all
        # Global default update policy (v1.53.0, roadmap #2): caps which
        # semver bump levels auto-apply — "all" (every bump), "minor"
        # (minor+patch, skip major) or "patch" (patch only). The
        # per-container `docksentry.policy` label overrides this. Env-only
        # (a wiring decision, not a runtime toggle) — deliberately NOT in
        # PERSISTENT_KEYS, mirroring TELEGRAM_POLLING. Invalid → "all"
        # (fail-open).
        pol = (update_policy or "all").strip().lower()
        self.update_policy = pol if pol in ("all", "minor", "patch") else "all"
        # Which container CLI to speak: auto | docker | podman. "auto" keeps
        # the historical behaviour (Docker whenever `docker` exists, which
        # covers the docker→podman alias setups people already run).
        cli = (container_cli or "auto").strip().lower()
        self.container_cli = cli if cli in ("auto", "docker", "podman") else "auto"
        # Extra Docker/Podman hosts this instance also manages (#7). Format
        # (per the issue): "name:endpoint, name2:endpoint2", e.g.
        # "pve1:ssh://root@pve1, nas:tcp://nas:2375". Split on the FIRST
        # colon only — endpoints contain colons themselves. The machine we
        # run on is always managed and is NOT listed here; it stays the
        # implicit "local" host, so an unset DOCKER_HOSTS means exactly
        # today's single-host behaviour.
        self.docker_hosts = parse_docker_hosts(docker_hosts)
        # Interactive Discord bot (v2.0). Distinct from DISCORD_WEBHOOK,
        # which only pushes notifications one way — a bot token lets
        # Docksentry receive slash commands.
        #
        # These were env-only until v2.3.0, on the stated grounds that "a
        # bot token is a credential and has no business in the settings
        # file on disk". That reasoning does not survive looking at the
        # file: settings.json already holds web_password in plaintext and
        # webhook URLs whose path *is* the credential, and it is written
        # 0600 precisely because of that. The rule was never "no secrets
        # in settings.json"; it was "no secrets in settings.json except
        # the ones already there", which is not a rule.
        #
        # What the env-only stance did cost was real: setting the bot up
        # meant editing compose and recreating the container, and
        # @NotRetarded wrote a screenshot-by-screenshot guide (#57) to get
        # people through it before asking whether it could just be in the
        # interface. It can. The token is masked in the form, never
        # rendered back into HTML, excluded from the loggable allow-list,
        # and redacted in the audit trail.
        self.discord_bot_token = (discord_bot_token or "").strip()
        self.discord_app_id = (discord_app_id or "").strip()
        self.discord_guild_id = (discord_guild_id or "").strip()
        # Who may drive the Discord bot. Empty means "anyone in the
        # configured guild" — which is already a real restriction, since
        # the guild itself is required. Set this when the server has
        # members who shouldn't be able to stop your containers.
        raw = discord_allowed_users
        if isinstance(raw, str):
            raw = [p for p in raw.replace(";", ",").split(",")]
        self.discord_allowed_users = [str(u).strip() for u in (raw or [])
                                      if str(u).strip()]

        # ── ntfy / Matrix / Apprise / Gotify ───────────────────
        # These four channels read os.environ directly until v2.4.0,
        # deliberately, so that a channel stayed one file. They are
        # here now because they have fields on the Connections page,
        # and BaseNotifier.setting() prefers what is here over the
        # variable. Passwords and tokens among them: settings.json is
        # 0600 and they are off the loggable allow-list, same as the
        # Web password and the SMTP one.
        self.ntfy_url = (ntfy_url or "").strip()
        self.ntfy_server = (ntfy_server or "").strip()
        self.ntfy_topic = (ntfy_topic or "").strip()
        self.ntfy_token = (ntfy_token or "").strip()
        self.ntfy_user = (ntfy_user or "").strip()
        # Not stripped — a password may legitimately end in a space.
        self.ntfy_password = ntfy_password or ""
        self.matrix_homeserver = (matrix_homeserver or "").strip()
        self.matrix_room = (matrix_room or "").strip()
        self.matrix_token = (matrix_token or "").strip()
        self.apprise_url = (apprise_url or "").strip()
        self.apprise_urls = (apprise_urls or "").strip()
        self.apprise_tag = (apprise_tag or "").strip()
        self.gotify_url = (gotify_url or "").strip()
        self.gotify_token = (gotify_token or "").strip()
        # Per-channel switch. Default on, so an install upgrading
        # into this keeps every channel it already had — the point
        # is turning a WORKING channel off for a while without
        # clearing settings you would have to fetch again.
        self.channel_discord_enabled = bool(channel_discord_enabled)
        self.channel_webhook_enabled = bool(channel_webhook_enabled)
        self.channel_smtp_enabled = bool(channel_smtp_enabled)
        self.channel_ntfy_enabled = bool(channel_ntfy_enabled)
        self.channel_gotify_enabled = bool(channel_gotify_enabled)
        self.channel_matrix_enabled = bool(channel_matrix_enabled)
        self.channel_apprise_enabled = bool(channel_apprise_enabled)
        # Telegram is not a notifier plugin — it is the bot — but it
        # is a connection like the others and gets the same switch.
        # Off means off: no notifications AND no answers to
        # commands, because half-off ("why is it still replying?")
        # is the confusing state, not the useful one.
        self.channel_telegram_enabled = bool(channel_telegram_enabled)
        self.channel_discordbot_enabled = bool(channel_discordbot_enabled)
        # The channel the BOT posts into of its own accord (#57).
        # Distinct from DISCORD_WEBHOOK: that is a webhook URL and a
        # separate delivery path; this is the bot itself speaking,
        # which is what @NotRetarded asked for so that everything
        # lives in the bot's own settings.
        self.discord_bot_channel = (discord_bot_channel or "").strip()
        # Command answers visible to the whole channel. Off by
        # default: the default should be the one that cannot
        # embarrass anyone, because a container listing names your
        # internal services. On is for a channel you control.
        self.discord_public_replies = bool(discord_public_replies)
        # Container state monitoring (#2, @NotRetarded): health transitions,
        # non-zero exits, OOM kills, crash-restarts. Interval floored at 15s.
        self.monitor_enabled = monitor_enabled
        self.monitor_events_enabled = monitor_events_enabled
        self.monitor_mass_stop_enabled = monitor_mass_stop_enabled
        self.health_alert_delay = health_alert_delay
        self.smtp_tls_verify = smtp_tls_verify
        self.monitor_only_containers = monitor_only_containers or []
        self.insecure_registries = insecure_registries or []
        self.registry_mirrors = registry_mirrors or []
        try:
            self.min_image_age_days = max(0, int(min_image_age_days or 0))
        except (TypeError, ValueError):
            self.min_image_age_days = 0
        self.api_tokens = api_tokens or []
        try:
            self.monitor_interval_seconds = max(15, int(monitor_interval_seconds))
        except (TypeError, ValueError):
            self.monitor_interval_seconds = 60
        self.auto_cleanup = auto_cleanup
        self.cleanup_grace_hours = cleanup_grace_hours
        self.cleanup_backup_local_only = cleanup_backup_local_only
        self.cleanup_backup_days = cleanup_backup_days
        self.cleanup_backup_dir = os.path.join(data_dir, "cleanup-backups")
        # Disk space warning
        self.disk_warn_percent = disk_warn_percent
        self.disk_warn_auto_cleanup = disk_warn_auto_cleanup
        # Quiet hours (HH:MM strings, empty = feature off)
        self.quiet_hours_start = quiet_hours_start
        self.quiet_hours_end = quiet_hours_end
        # Weekly report
        self.weekly_report_enabled = weekly_report_enabled
        self.weekly_report_weekday = weekly_report_weekday  # 0=Mon..6=Sun
        self.weekly_report_hour = weekly_report_hour        # 0..23
        self.weekly_report_state_file = os.path.join(data_dir, "weekly_report_state.json")
        # First-run wizard flag — auto-true if env vars look configured
        self.web_setup_done = False
        # Ticked "no password" in the setup wizard: the Web UI runs open
        # because somebody chose that, not because a password got lost.
        # Kept in settings.json but deliberately NOT in PERSISTENT_KEYS,
        # so the Telegram and Discord /restore and the restore at boot
        # can't carry it in. Only the Web import may, onto an instance
        # that is open anyway. See `web_ui.open_by_choice`.
        self.web_auth_disabled = False
        # UI mode: "simple" hides advanced fields/cards; "advanced" shows
        # everything. New installs default simple via the wizard;
        # existing installs default advanced (preserved on migration).
        self.ui_mode = "advanced"
        # Per-container update windows (loaded by ContainerStore at runtime)
        self.update_windows_file = os.path.join(data_dir, "update_windows.json")
        # Per-container "ask before major update" flag
        self.ask_before_major_file = os.path.join(data_dir, "ask_before_major.json")
        # Per-container opt-in: after an update, accept `state=running` even
        # if the healthcheck reports `unhealthy`. For containers with brittle
        # healthchecks (e.g. VPN-sidecar dependents whose probe hits the
        # wrong namespace) that work fine but flap unhealthy. See #9.
        self.trust_running_file = os.path.join(data_dir, "trust_running_containers.json")
        # Per-container post-recreate cooldown (seconds). After updating a
        # container that declares one, Docksentry waits before recreating the
        # NEXT container in the same batch — so a heavy (GPU/RAM) container's
        # load peak settles before the next one starts and they don't contend
        # for memory. Opt-in, default 0. From #2 (@famewolf, GPU OOM).
        self.cooldown_file = os.path.join(data_dir, "update_cooldowns.json")
        # Per-container opt-in: refuse to STOP this container (Telegram +
        # Web UI hide/deny the Stop button) so you can't accidentally take
        # down something you depend on — e.g. the VPN/tunnel that carries
        # your remote access. Restart stays allowed. See #38 (@LeeNX).
        self.protect_stop_file = os.path.join(data_dir, "protect_stop_containers.json")
        # Pending major-confirmation queue (key: container_name → metadata)
        self.major_pending_file = os.path.join(data_dir, "major_confirmations.json")
        # Container groups (ordered update sequences)
        self.groups_file = os.path.join(data_dir, "groups.json")
        # Maintenance mode state ({"until": ISO|"forever"} or empty)
        self.maintenance_file = os.path.join(data_dir, "maintenance.json")
        # Per-container free-text notes
        self.notes_file = os.path.join(data_dir, "container_notes.json")
        # Per-container source/repo links (#20) — manual override of the
        # OCI `image.source` label auto-detection. Wraps the container
        # name in update notifications as a markdown link.
        self.links_file = os.path.join(data_dir, "container_links.json")
        # Last disk warning timestamp (rate-limit warnings to 1/day)
        self.disk_warn_state_file = os.path.join(data_dir, "disk_warn_state.json")
        self.monitor_events_file = os.path.join(data_dir, "monitor_events.json")
        # Who did what, through which front end (v2.1 audit trail).
        self.audit_file = os.path.join(data_dir, "audit.json")
        # Last version that completed a start here — how an ordinary
        # `docker pull` + `up -d` gets noticed at all.
        self.version_state_file = os.path.join(data_dir, "version_state.json")
        # The starts that said "the previous run ended without a clean
        # shutdown", so a crash loop does not say it for ever.
        self.hard_kill_file = os.path.join(data_dir, "hard_kill_starts.json")
        # An update that is mid-flight. Written before the container is
        # renamed out of the way and removed when it lands, so a hard kill
        # leaves a record the next boot can act on.
        self.inflight_file = os.path.join(data_dir, "update_inflight.json")
        # "A newer version exists" notes for pinned version tags (#33).
        # Advisory only — never a pending update.
        self.advisories_file = os.path.join(data_dir, "version_advisories.json")
        # Deferred-check marker — written when AUTO_SELFUPDATE is about to
        # restart the container during a cron tick. The freshly-booted
        # process sees the marker and runs the container-update check
        # immediately instead of waiting for the next tick. Stale markers
        # (> 1h) are ignored so a failed self-update doesn't trigger a
        # phantom check on the next manual restart.
        self.deferred_check_file = os.path.join(data_dir, "deferred_check.json")
        # Written by the SIGTERM/SIGINT handler so the next boot can report
        # *why* it restarted (external stop signal vs unexpected exit) — so
        # users don't mistake a host reboot / `docker restart` for Docksentry
        # restarting itself. See #2 (@famewolf).
        self.last_exit_file = os.path.join(data_dir, "last_exit.json")
        # Written just before a self-update recreate so the next boot knows
        # the imminent SIGTERM was self-inflicted (a self-update) and does
        # NOT mislabel it as an external restart in the startup message.
        # Manual /selfupdate doesn't write the deferred-check marker, so we
        # need this separate one to cover it. See #2 (@famewolf).
        self.selfupdate_marker_file = os.path.join(data_dir, "selfupdate_restart.json")
        # The self-update helper writes its stdout/stderr here (it mounts
        # /data). The next boot reads it: if the recreate rolled back, the
        # helper's error is finally visible instead of vanishing with the
        # --rm helper container (#43 — diagnosing why podman rejects the run).
        self.selfupdate_helper_log = os.path.join(data_dir, "selfupdate_helper.log")
        # Written by the helper when the new container did not stay up and
        # it rolled back (F8); the old version, started again, reads it on
        # its start and says so.
        self.selfupdate_rollback_file = os.path.join(data_dir,
                                                     "selfupdate_rolled_back.json")
        # The id of the image that last did not stay up; the automatic
        # self-update leaves it alone until the tag moves on.
        self.selfupdate_refused_file = os.path.join(data_dir,
                                                    "selfupdate_refused.json")
        self.language = language
        self.web_ui = web_ui
        self.web_port = web_port
        # Who may hold the Web UI in a frame. Empty: nobody (the
        # headers say 'none' / DENY). Env only; `parse_frame_ancestors`
        # has the rules.
        self.web_frame_ancestors = web_frame_ancestors or ""
        # How the status page draws its containers.
        #
        #   table — every action on every row, wide layout (the original)
        #   list  — one row per container leading with its update state,
        #           everything else in a detail panel
        #
        # This started life as WEB_UI_V2, an env-only switch for a rebuilt
        # interface. That was over-scoped: measured, the status page was
        # the dense one — 236 forms and 289 buttons at 25 containers —
        # while Settings, at four tabs and 45 fields, was the tidiest page
        # there was. A whole second interface would have been solving a
        # problem the measurements said did not exist.
        #
        # So it is a preference, not a test flag, and therefore an
        # ordinary persistent setting like `ui_mode` next to it. Defaults
        # to `table`: an upgrade must not rearrange the page somebody
        # already knows.
        self.status_view = status_view if status_view in (
            "table", "list") else "table"
        self.web_password = web_password
        # A username at last (#60). Empty accepts any name, which is what
        # the old code did by accident: it split the Basic Auth header and
        # then never looked at the user half. Kept as the default so an
        # upgrade cannot lock anyone out of their own dashboard.
        self.web_username = (web_username or "").strip()
        # How long a browser session lives. Idle first, then absolute:
        # the idle clock ends a session on a machine somebody walked away
        # from, the absolute one ends a session a background tab has been
        # keeping alive, which no idle timeout ever catches.
        try:
            lo, hi = INT_RANGES["web_session_hours"]
            self.web_session_hours = max(lo, min(int(web_session_hours), hi))
        except (TypeError, ValueError):
            self.web_session_hours = 8
        try:
            lo, hi = INT_RANGES["web_session_max_days"]
            self.web_session_max_days = max(lo, min(int(web_session_max_days), hi))
        except (TypeError, ValueError):
            self.web_session_max_days = 7
        self.discord_webhook = discord_webhook
        self.webhook_url = webhook_url
        # Native e-mail / SMTP notification channel (#2). Active when host +
        # from + to are set. tls: "starttls" (default, port 587), "ssl"
        # (implicit TLS, port 465), or "none" (plain, e.g. internal relay).
        self.smtp_host = smtp_host
        self.smtp_port = smtp_port
        self.smtp_user = smtp_user
        self.smtp_password = smtp_password
        self.smtp_from = smtp_from
        self.smtp_to = smtp_to
        self.smtp_tls = (smtp_tls or "starttls").lower()
        self.telegram_topic_id = telegram_topic_id
        # Optional whitelist of Telegram user IDs (in addition to the
        # chat-origin check). Empty list means "any user in the
        # configured chat is allowed" — fine for 1:1 chats; useful in
        # groups where you don't want every member to be able to
        # trigger updates. Stored as a list of stringified IDs.
        self.telegram_allowed_users = telegram_allowed_users
        # Send-only Telegram: keep sending notifications but DON'T poll
        # getUpdates. Telegram allows exactly one getUpdates consumer per
        # bot token — a second one (e.g. Home Assistant sharing the same
        # bot) gets "Conflict: terminated by other getUpdates request" on
        # a loop (#2, @famewolf). sendMessage never conflicts, so this lets
        # one bot fan out notifications from several apps while another app
        # owns the interactive side. Interactive commands are off in this
        # mode; control Docksentry via the Web UI instead.
        self.telegram_polling = telegram_polling
        # Max seconds we wait for a freshly-updated container to leave
        # "starting" health-state and report "healthy". Slow apps like
        # GitLab / Nextcloud / Mastodon can need 10+ minutes. We also
        # respect the image's own Healthcheck.StartPeriod and use the
        # larger of (this default, start_period × 1.5) at runtime.
        self.healthcheck_max_starting = healthcheck_max_starting
        # Optional label prepended to every outgoing notification —
        # useful when multiple Docksentry instances post into the same
        # Telegram group / Discord channel so the user can tell which
        # host a message is from. Empty = no prefix (default, suitable
        # for single-host or single-DM setups). Stepping stone toward
        # the v2.0 multi-host refactor.
        self.bot_label = bot_label
        # Minimum seconds we allow `docker stop` to take before falling
        # back to `docker kill`. Acts as a floor: the actual wait is
        # max(this, the container's own Config.StopTimeout). Default 60s
        # works for almost everything; raise for stacks with apps that
        # legitimately flush state for longer on shutdown (some DBs,
        # log aggregators). See #11.
        self.docker_stop_timeout = docker_stop_timeout
        # How long a single image pull may take. 1800s was hardcoded
        # in update_checker from v1.7.0 until 2.19.0, undocumented and
        # unreachable: @famewolf raised the two timeouts he COULD find
        # to 180 for a 19.2 GB image and neither one went anywhere near
        # the pull (#2). 1800s is ~11 MB/s sustained for that image, so
        # the limit is real on a slow line — it has to be settable.
        self.pull_timeout = pull_timeout
        # A ping to an outside uptime monitor every HEARTBEAT_INTERVAL
        # seconds, from the scheduler's loop (`heartbeat.py`; at most one
        # per round, none while the last one waits). Environment only, off while
        # empty; the URL usually carries the check's secret and is never
        # printed whole.
        self.heartbeat_url = heartbeat_url
        self.heartbeat_interval = heartbeat_interval
        # Docker registry authentication (#18). Three ways to supply
        # credentials, checked in priority order at startup:
        #   1. DOCKER_AUTH_CONFIG — path to an existing `config.json`
        #      (we set DOCKER_CONFIG to its parent dir; docker CLI picks
        #      the file up automatically). Best for users who already
        #      manage docker creds outside of Docksentry.
        #   2. DOCKER_USERNAME + DOCKER_PASSWORD — we run `docker login`
        #      once at startup. Simpler for users who don't already have
        #      a config.json.
        #   3. Neither — anonymous pulls (default).
        # DOCKER_REGISTRY lets the login point at a non-Docker-Hub
        # registry (ghcr.io, quay.io, internal Harbor, …). Empty = Hub.
        # Credentials are env-only on purpose: never persisted to
        # settings.json so they don't end up on the data volume.
        self.docker_username = docker_username
        self.docker_password = docker_password
        self.docker_auth_config = docker_auth_config
        self.docker_registry = docker_registry

        # Snapshot what the environment produced for every persistent key
        # that looks deliberately set — taken before settings.json lands on
        # top, so we can say afterwards which of them the saved file
        # overrules (#53, @LeeNX). "Deliberately set" = present in
        # os.environ AND not equal to our own default; see
        # _detect_env_overrides for why both halves are needed.
        _env_seeded = {}
        for key, var in PERSISTENT_ENV_VARS.items():
            if var not in os.environ:
                continue
            value = getattr(self, key)
            if value == PERSISTENT_ENV_DEFAULTS[key]:
                continue
            _env_seeded[key] = value



        # Load persistent overrides from settings.json
        self._load_persistent()

        # Precedence is unchanged — the saved value still wins, on purpose:
        # flipping it would silently reset every user who set something in
        # the env once and later changed it in the Web UI. What was missing
        # is that nothing ever *said* so.
        self._env_seeded = _env_seeded
        self.env_overrides = self._detect_env_overrides(_env_seeded)
        # Every persistent key as construction left it — environment,
        # then settings.json on top. `save_persistent` writes what has
        # changed since; see there.
        self._boot_state = {key: getattr(self, key, None)
                            for key in PERSISTENT_KEYS}

    def adopt_env_value(self, key):
        """Take the environment's value for one setting. True if taken.

        The precedence itself stays as it is: a saved value beats the
        environment, because flipping that would silently reset everyone
        who set something in the env once and later changed it in the Web
        UI. What was missing is a way back — @famewolf set
        DISK_WARN_AUTO_CLEANUP=true, watched a saved `false` win, and the
        only remedy on offer was hand-editing settings.json inside the
        volume (#2).

        The raw value is read from the private seed map and never from
        the override entries: those are built for display and get
        iterated, serialised and rendered, and half of these keys are
        passwords and webhook URLs. An earlier version of this carried
        the value in the entry, and `test_env_override.py` caught the
        leak by JSON-dumping one — the check it failed was written for
        exactly this.

        Adopting rather than deleting the key from settings.json is what
        makes it stick: save_persistent() writes *every* persistent key,
        so a key merely removed comes back the next time anything at all
        is saved.
        """
        seeded = getattr(self, "_env_seeded", {}) or {}
        if key not in seeded or not self.env_override(key):
            return False
        setattr(self, key, seeded[key])
        self.save_persistent()
        self.refresh_env_overrides()
        return True

    def refresh_env_overrides(self):
        """Recompute which env vars a saved value is overruling.

        Adopting one of them removes it from the list, and the page that
        offered the button is rendered from that same list — so without
        this the row survives its own click.
        """
        self.env_overrides = self._detect_env_overrides(
            getattr(self, "_env_seeded", {}) or {})
        return self.env_overrides

    def _detect_env_overrides(self, env_seeded):
        """Which explicitly set env vars does settings.json overrule?

        ``env_seeded`` maps key → the value the environment produced,
        captured before _load_persistent() ran, for variables that are both
        present in os.environ AND carrying something other than our own
        default (PERSISTENT_ENV_DEFAULTS).

        Presence alone does not work, however much it looks like the right
        test. Our own Dockerfile declares 18 of these variables with `ENV`
        — CRON_SCHEDULE, CLEANUP_GRACE_HOURS, DISK_WARN_PERCENT,
        QUIET_HOURS_*, WEEKLY_REPORT_*, LANGUAGE and more — all at exactly
        the built-in default. They are therefore in os.environ in *every*
        Docksentry container whether the user typed them or not, so a
        presence check reported eight lines on a normal install where two
        were real. Six wrong lines hide the two right ones; that is worse
        than not warning at all.

        KNOWN BLIND SPOT, accepted on purpose: setting a variable to
        exactly the default while a different value is saved is no longer
        reported — `DEBUG=false` in the compose file against
        ``"debug": true`` in settings.json stays silent. That case is real
        but rare, and it is indistinguishable from the Dockerfile's own
        `ENV DEBUG="false"`-style declarations without parsing the image,
        which would make the running container the authority on our
        defaults. Not a bug and not an oversight — the price of the
        warning being readable at all.

        The trap being warned about is unchanged. @LeeNX set ``DEBUG=true``
        and got "debug OFF" plus ``"debug": false`` in settings.json — not
        because he ever turned debug off, but because save_persistent()
        writes *all* PERSISTENT_KEYS at once, so any unrelated Web UI save
        froze the then-current value. Same trap for every persistent key.
        """
        overrides = []
        for key, env_value in env_seeded.items():
            saved_value = getattr(self, key, None)
            if saved_value == env_value:
                continue
            overrides.append({
                "key": key,
                "var": PERSISTENT_ENV_VARS[key],
                "env": self._display_value(key, env_value),
                "saved": self._display_value(key, saved_value),
                "secret": key not in LOGGABLE_PERSISTENT_KEYS,
                "tab": PERSISTENT_SETTINGS_TAB.get(key, ""),
            })
        return overrides

    def env_override(self, key):
        """Return the override entry for `key`, or None. For the Web UI."""
        for o in self.env_overrides:
            if o["key"] == key:
                return o
        return None

    @staticmethod
    def _display_value(key, value):
        """Human-readable value for a persistent key — None if it's secret.

        The allow-list check lives here rather than at every call site so
        there is exactly one place that can leak a value, and its default
        answer is "no".
        """
        if key not in LOGGABLE_PERSISTENT_KEYS:
            return None
        value = _masked(key, value)
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (list, tuple)):
            return ", ".join(str(v) for v in value) or "(empty)"
        return str(value) if str(value) != "" else "(empty)"

    def env_override_lines(self):
        """Startup log lines for the overruled env vars (English, like the
        rest of the boot output — no translation files down here).

        Every line has to answer "where do I change it?", otherwise it just
        tells the user something is wrong and leaves him there.
        """
        lines = []
        for o in self.env_overrides:
            if o["secret"]:
                what = (f"{o['var']} is set in the environment, but the saved "
                        f"setting wins (values hidden)")
            else:
                what = (f"{o['var']}={o['env']} is set in the environment, but "
                        f"the saved setting {o['key']}={o['saved']} wins")
            if o["tab"]:
                # "Connections" is a page of its own, not a tab inside
                # Settings — telling someone to look under "Settings ›
                # Connections" sends them somewhere that does not exist,
                # which is the whole failure mode this line exists to
                # avoid.
                place = ("the Connections page" if o["tab"] == "Connections"
                         else f"Settings › {o['tab']}")
                where = (f"change it under {place}, or remove "
                         f"\"{o['key']}\" from {self.settings_file}")
            else:
                where = (f"remove \"{o['key']}\" from {self.settings_file} to "
                         f"fall back to the environment")
            lines.append(f"Env override: {what} — {where}.")
        return lines

    def _load_persistent(self):
        """Load saved settings from settings.json, overriding ENV defaults."""
        if not os.path.exists(self.settings_file):
            return
        # Bound BEFORE the try. Without this a settings.json that will
        # not parse takes the `except` below, leaves `saved` unbound,
        # and the `_migrate_web_password(saved ...)` call at the end of
        # this method raises UnboundLocalError — during __init__, so the
        # process dies at startup, and the restart reads the same file
        # and dies again. A damaged settings file became a boot loop
        # that nobody without filesystem access could get out of.
        # Reproduced 18.10.2026:
        #   UnboundLocalError: cannot access local variable 'saved'
        #
        # This is the ONLY place `saved` is bound. The handlers
        # below each used to re-bind it, which made this line
        # dead and unguardable — breaking it changed nothing and
        # no procedure went red. One binding, and the mutation
        # check can see it.
        # Reset per load: the Web UI reads this to tell a genuinely
        # unconfigured instance from one that just lost its password
        # along with the file, and a later good load must not inherit
        # an earlier quarantine's answer.
        self.settings_quarantined = False
        saved = {}
        parsed = False
        try:
            # Explicit encoding: without it the decoder follows the
            # process locale, so the same file loads on one host and
            # raises on another. utf-8 is what we write.
            with open(self.settings_file, encoding="utf-8") as f:
                saved = json.load(f)
            # The shape check belongs HERE, before the first use, not
            # after the try. `null` parses fine and gives `None`, and
            # `k in None` raises TypeError — which neither handler
            # below catches, so the boot loop came straight back for
            # that one input. Found by test_config_damage.py while the
            # check sat after the block.
            if not isinstance(saved, dict):
                raise _DamagedSettings(
                    f"expected a JSON object, got {type(saved).__name__}")
            parsed = True
            # Which keys the file actually carried, so `save_persistent`
            # can tell "somebody saved this on purpose" from "this was
            # swept in by an unrelated save".
            self._loaded_keys = {k for k in PERSISTENT_KEYS if k in saved}
            for key in PERSISTENT_KEYS:
                if key in saved:
                    self._apply_saved(key, saved[key])
        # UnicodeDecodeError is neither a JSONDecodeError nor an IOError,
        # so it used to escape this method entirely — during __init__,
        # which is the boot loop this whole block exists to prevent. One
        # byte of Latin-1 in an otherwise valid file was enough.
        except (json.JSONDecodeError, UnicodeDecodeError,
                _DamagedSettings) as e:
            self._quarantine_settings(e)
        except IOError as e:
            # Could not read it at all — a permission problem or a
            # transient failure. The file may be perfectly fine, so it
            # is left exactly where it is; only the startup is saved.
            print(f"WARNING: could not read {self.settings_file}: {e}")
            print("WARNING: starting from environment defaults; saved "
                  "settings are NOT applied.")
        # The two session bounds are consumed as `int(...) * 3600` at
        # login time. Since 29.11.2026 `check_setting` above holds every
        # saved number to its range and names it (`_named`); this second
        # clamp stays for whatever set the attribute some other way. The
        # reason it was written: our own save_persistent always
        # writes clamped ints, so this only bites a hand-edited or foreign
        # settings.json — where a `null` becomes int(None) → TypeError and
        # takes the login page down, and a `100000` silently outlives the
        # 720-hour ceiling the form enforces. Re-clamp on load so the only
        # value that ever reaches the session store is a sane one.
        self.web_session_hours = _clamp_int(
            getattr(self, "web_session_hours", 8),
            *INT_RANGES["web_session_hours"], 8,
            name="WEB_SESSION_HOURS")
        self.web_session_max_days = _clamp_int(
            getattr(self, "web_session_max_days", 7),
            *INT_RANGES["web_session_max_days"], 7,
            name="WEB_SESSION_MAX_DAYS")
        # Tighten permissions on existing settings file (covers upgrade case
        # where the file was created with the umask default, typically 0644).
        self._restrict_settings_perms()
        self._load_open_choice(saved if isinstance(saved, dict) else {})
        self._migrate_web_password(saved if isinstance(saved, dict) else {})
        if parsed:
            self._stamp_setup_state(saved)

    def _stamp_setup_state(self, saved):
        """Record, once, what a settings.json from before 3.0 says about
        the setup: a password or the "no password" choice in it is a
        claim, anything else is not.

        Only when no state is on record yet: from then on
        `save_persistent` keeps it. A settings.json without either is
        what 2.19.x's wizard tick and any other save left behind on an
        instance nobody had set up, so such an instance starts open with
        the setup code instead of locked.

        Except next to a copy moved aside as damaged: the 2.x lock let
        chat saves through, so a /debug after the quarantine wrote a new
        settings.json without the password the old one had. Measured on
        1faf555: that instance started open with the setup code where
        2.x answered 401. The moved-aside copy is the one trace of the
        lost file, so it counts as set up. A file deleted on 2.x and
        saved again leaves no trace and still starts open.
        """
        if os.path.exists(self.setup_state_file):
            return
        self._note_setup_state(bool(saved.get("web_password"))
                               or saved.get("web_auth_disabled") is True
                               or self._settings_moved_aside())

    def _settings_moved_aside(self):
        """True when a `settings.json.corrupt-*` copy sits beside it."""
        where = os.path.dirname(self.settings_file)
        prefix = os.path.basename(self.settings_file) + ".corrupt-"
        try:
            return any(n.startswith(prefix) for n in os.listdir(where))
        except OSError:
            return True

    def setup_claimed(self):
        """True once a password or the "no password" choice was saved here.

        Read off `.setup_state`. Without a state on record (a data
        directory from before 3.0 whose settings.json is gone, or a
        state file that can't be read) it answers what the lock asked
        before: has a settings.json ever been here? A copy moved aside
        as damaged says one has, also where 2.18 or older never wrote
        `.settings_seen`: a chat save in the start that moved it aside
        recorded "open" there, and the next start opened the Web UI
        (delta audit of 3.0). The same rule as `_stamp_setup_state`.
        """
        try:
            with open(self.setup_state_file, encoding="utf-8") as f:
                said = f.read().strip()
        except OSError:
            said = ""
        if said == "claimed":
            return True
        if said == "open":
            return False
        return self.settings_ever_saved() or self._settings_moved_aside()

    def _note_setup_state(self, claimed):
        """Write "claimed" or "open" into `.setup_state`, best-effort, and
        only when it says something else.

        The callers decide; `save_persistent` passes what was on record
        along, so a save that brings no password leaves a set-up
        instance set up. A directory we can't write to keeps whatever it
        had, and `setup_claimed` falls back as described there."""
        want = "claimed" if claimed else "open"
        try:
            with open(self.setup_state_file, encoding="utf-8") as f:
                if f.read().strip() == want:
                    return
        except OSError:
            pass
        # A temp name of its own per write: two saves at the same moment
        # must not open one shared `<file>.tmp` and publish each other's
        # half-written bytes (atomic_write_json does the same).
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(
                dir=os.path.dirname(self.setup_state_file) or ".",
                prefix=os.path.basename(self.setup_state_file) + ".",
                suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(want + "\n")
            os.replace(tmp, self.setup_state_file)
        except OSError:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _apply_saved(self, key, value):
        """Apply one value from settings.json, checked (`check_setting`).

        One that cannot be used leaves the environment's value in place —
        except for the settings that decide who gets in, which stay as
        saved (see ACCESS_KEYS). Either way the start log names the key.
        """
        got, note = check_setting(key, value)
        where = os.path.basename(self.settings_file)
        if got is UNUSABLE and key in ACCESS_KEYS:
            print(f"WARNING: {where}: {key} {note} — left as it is, because "
                  f"it decides who gets in; {set_again(key)}.", flush=True)
            got = value
        elif got is UNUSABLE:
            print(f"WARNING: {where}: {_named(key, value)} {note} — "
                  f"not applied, the value from the environment "
                  f"({_shown(key, getattr(self, key, None))}) stays.",
                  flush=True)
            return
        elif note:
            print(f"WARNING: {where}: {_named(key, value)}"
                  f"{' ' if note.startswith('is ') else ': '}{note}.",
                  flush=True)
        # What the attribute holds here is still the environment's value.
        kept = env_allow_kept(key, got, getattr(self, key, None), self)
        if kept is not got:
            print(f"{where}: {key} is saved as an empty list; "
                  f"{PERSISTENT_ENV_VARS[key]} from the environment stays "
                  f"in force.", flush=True)
            got = kept
        setattr(self, key, got)

    def _load_open_choice(self, saved):
        """Read the wizard's "no password" tick, and drop it once a
        password exists.

        A password from anywhere ends the choice, `WEB_PASSWORD` in the
        environment included. Clearing it only in memory is not enough
        for that one: the file would still say "open", and the start
        after the variable is removed would open the Web UI to whoever
        comes first, which is exactly what the lock is there to stop.
        So it comes off the disk here, and nothing else in the file is
        touched. On a read-only data directory it stays there, and the
        start says so rather than a bare "Failed to save settings".
        """
        self.web_auth_disabled = saved.get("web_auth_disabled") is True
        if "web_auth_disabled" not in saved:
            return
        if not (getattr(self, "web_password", "") or ""):
            return
        self.web_auth_disabled = False
        from container_store import atomic_write_json
        try:
            atomic_write_json(self.settings_file,
                              {k: v for k, v in saved.items()
                               if k != "web_auth_disabled"}, indent=2)
            self._restrict_settings_perms()
        except OSError as e:
            # Then the file keeps saying "open", and the start after the
            # variable is removed opens the Web UI. Nothing here can
            # change that without a writable disk, so the log has to say
            # it in so many words; "Failed to save settings" didn't.
            print("Web UI: WEB_PASSWORD is set, but settings.json still "
                  "holds the setup wizard's \"no password\" choice and it "
                  f"couldn't be removed ({e}). The password is in force "
                  "now. Without WEB_PASSWORD the Web UI would be open "
                  "again after a restart; make the data directory "
                  "writable, or free up space on it if it's full, and "
                  "restart once to clear it.")

    def _quarantine_settings(self, why):
        """Move a damaged settings.json aside, loudly, and carry on.

        Three things have to be true at once after this, and only
        moving the file achieves all three:

        * **The process starts.** A damaged file must not be able to
          keep the instance down — see the UnboundLocalError note in
          `_load_persistent`.
        * **The old file survives.** The next `save_persistent()` would
          otherwise overwrite it, and with it the only copy of whatever
          the operator had configured. Renaming keeps it readable: the
          settings are usually still in there, one bad byte aside.
        * **Somebody finds out.** Silently starting from environment
          defaults looks exactly like a working instance until the
          first notification goes to nobody.

        A timestamp in the name so repeated failures do not overwrite
        each other — plus a counter, because the timestamp is only
        second-resolution and a crash loop can quarantine three times
        inside one second, which is how this was written the first time
        and what the check caught. If the rename itself fails there is
        nothing further to do but say so — the start continues either way.
        """
        import time
        # Say it out loud for the rest of the run. Everything the file
        # carried is gone, the Web UI password included, and a caller
        # that only sees an empty password cannot tell that apart from
        # an instance nobody has configured yet.
        self.settings_quarantined = True
        stamp = time.strftime("%Y%m%d-%H%M%S")
        kept = f"{self.settings_file}.corrupt-{stamp}"
        n = 1
        while os.path.exists(kept):
            n += 1
            kept = f"{self.settings_file}.corrupt-{stamp}-{n}"
        print(f"ERROR: {self.settings_file} is damaged ({why}).")
        try:
            os.replace(self.settings_file, kept)
            print(f"ERROR: moved it to {kept} — it is NOT lost, and the "
                  f"settings in it can be recovered by hand.")
        except OSError as e:
            print(f"ERROR: could not move it aside ({e}); it will be "
                  f"overwritten the next time settings are saved.")
        print("ERROR: starting from environment defaults. Check the Web UI "
              "settings page — anything configured there needs setting again.")

    def _migrate_web_password(self, saved):
        """Replace a plaintext `web_password` in settings.json with a hash.

        Until #60 the Web UI password sat in this file in cleartext, and
        the file's 0600 was the whole of the protection. It is hashed on
        save now, but an existing installation has the old value on disk
        and nobody is going to retype their password to fix that, so it
        is done here, once, on the first start after the upgrade.

        Only what came from the *file*. `WEB_PASSWORD` in the environment
        is plaintext by nature and hashing it here would write a value
        the env would overrule on the next start anyway.
        """
        stored = saved.get("web_password") or ""
        if not stored:
            return
        try:
            from webauth import is_hashed, hash_password
        except ImportError:                                # pragma: no cover
            return
        if is_hashed(stored):
            return
        # Only if the value in force is the one from the file. If an env
        # var is overruling it, the plaintext in the file is not what
        # authenticates anybody and rewriting it would be noise.
        if getattr(self, "web_password", "") != stored:
            return
        try:
            self.web_password = hash_password(stored)
            self.save_persistent()
            print("Web UI password migrated to a stored hash "
                  "(it was in plaintext in settings.json)")
        except Exception as e:                             # pragma: no cover
            print(f"Could not migrate the Web UI password: {e}")
            self.web_password = stored

    def save_persistent(self):
        """Save current settings to settings.json for persistence.

        Atomic write via the shared ``atomic_write_json`` helper —
        see its docstring for the rationale. v1.22.1 refactored this
        to share the helper with every other JSON write in the codebase.

        Returns False when the file could not be written, True when it
        was. The Settings page asks: it used to say "saved" either way.
        """
        from container_store import atomic_write_json
        # Only what differs from what the environment produced.
        #
        # This method used to write all ~80 keys on every save, which is
        # the root of a trap this project has hit repeatedly (#53, and
        # three times in one night for @famewolf with
        # DISK_WARN_AUTO_CLEANUP, WEB_PASSWORD and BOT_LABEL). Changing
        # any one setting froze the then-current value of every other —
        # including empty ones nobody had ever touched — and a saved
        # value outranks the environment. So a variable set in the
        # compose file stopped taking effect because an unrelated save
        # had written `""` next to its name.
        #
        # @NotRetarded put it plainly on #2: "A blank entry in
        # settings.json should not exist so it doesn't report the way it
        # did and the compose entry then sticks." He is right, and this
        # is that.
        #
        # A key is written when its value differs from what the
        # environment gave us — which is exactly "the user changed this
        # here". Anything still equal to the environment is left out, so
        # the environment keeps deciding it, on this boot and the next.
        # Nothing is lost: a value equal to the env's is the same value
        # either way.
        #
        # Two things get written, and nothing else:
        #
        #   * whatever changed since this process started — that is a
        #     person editing a setting, which is the whole point;
        #   * whatever settings.json already carried and is not at its
        #     default — somebody saved that on purpose once, and it must
        #     not evaporate because it happens to match the environment
        #     today.
        #
        # A blank sitting at its default is dropped either way, which is
        # what clears the accumulated bloat out of an existing
        # settings.json the next time anything is saved. That is the
        # entry @NotRetarded was pointing at: `bot_label: ""`, written by
        # a save that had nothing to do with it, quietly beating
        # `BOT_LABEL=QNAP` in his compose file ever after.
        #
        # Falls back to writing everything if the snapshot is missing,
        # which can only happen to a Config built by a test.
        # The "no password" choice, as the wizard or an import made it,
        # claims the instance even when a password in force drops it
        # right below: the tick with WEB_PASSWORD set was a setup too,
        # and removing the variable later locks (test_wizard_no_password).
        chose_open = getattr(self, "web_auth_disabled", False) is True
        # A password, however it got here, ends the wizard's "no
        # password" choice: the two are never stored side by side.
        if getattr(self, "web_password", "") or "":
            self.web_auth_disabled = False
        base = getattr(self, "_boot_state", None)
        was_saved = getattr(self, "_loaded_keys", set())
        data = {}
        for key in PERSISTENT_KEYS:
            value = getattr(self, key)
            if base is None:
                data[key] = value                 # test-built Config
                continue
            changed_now = value != base.get(key)
            kept_on_purpose = (key in was_saved
                               and value != PERSISTENT_ENV_DEFAULTS.get(key))
            # An allow list that is only the environment's names standing
            # in for a saved empty one is not written: a saved list
            # outranks the environment, so the names would stay in force
            # after the variable is changed or removed.
            # Once a list that differs from the environment's has been
            # saved, the note is dropped: what is typed after that is
            # the user's own, even when it matches the environment.
            if key in getattr(self, "_allow_from_env", ()):
                if value == (getattr(self, "_env_seeded", None)
                             or {}).get(key):
                    continue
                self._allow_from_env.discard(key)
            if changed_now or kept_on_purpose:
                data[key] = value
        if getattr(self, "web_auth_disabled", False) is True:
            data["web_auth_disabled"] = True
        # Set up before this save? Asked before settings.json is written:
        # for a directory without a state on record the answer falls back
        # to "has a settings.json been here", which this write would make
        # true. A password saved here or the choice claims the instance;
        # any other save leaves the state as it was.
        was_claimed = self.setup_claimed()
        try:
            atomic_write_json(self.settings_file, data, indent=2)
            self._restrict_settings_perms()
            self.mark_settings_seen()
            self._note_setup_state(
                was_claimed or chose_open or bool(data.get("web_password")))
        except OSError as e:
            print(f"Failed to save settings: {e}")
            # Said to the caller as well: a restore must not report
            # settings it could not write.
            return False
        return True

    def mark_settings_seen(self):
        """Record that a settings.json has existed in this data directory.

        Idempotent and best-effort: a data directory we cannot write to
        has bigger problems than this marker, and failing to write it
        only costs us the ability to call a later loss by its name.
        """
        try:
            if not os.path.exists(self.settings_seen_file):
                with open(self.settings_seen_file, "w", encoding="utf-8") as f:
                    f.write("settings.json has existed here\n")
        except OSError:
            pass

    def settings_ever_saved(self):
        """True when this data directory has held a settings.json before.

        Also true when one is sitting there right now — an install that
        predates the marker gets it stamped on the spot, so upgrading
        does not look like a fresh volume.
        """
        if os.path.exists(self.settings_file):
            self.mark_settings_seen()
            return True
        return os.path.exists(self.settings_seen_file)

    def restore_settings_from(self, path):
        """Put settings.json back from a backup bundle. Returns the keys.

        Only the `settings` half of the bundle, and only on a boot where
        settings.json is genuinely gone — groups, pins and links live in
        their own files and survive independently, so pulling them from
        an older backup would overwrite live state with stale state to
        fix a problem they never had.

        Unknown keys are dropped rather than trusted: this file may have
        come from a newer Docksentry, or from a hand-edited export.
        """
        try:
            with open(path, encoding="utf-8") as f:
                bundle = json.load(f)
        except (OSError, ValueError):
            return []
        saved = (bundle or {}).get("settings")
        if not isinstance(saved, dict) or not saved:
            return []
        applied = []
        for key, value in saved.items():
            if key not in PERSISTENT_KEYS:
                continue
            # Checked like a load. A value that cannot be used is not
            # restored and the environment's stays — but an allow list
            # whose environment value is empty is taken as it is, since
            # leaving it out would open the gate (check_restored).
            got, _note, as_is = check_restored(key, value,
                                               getattr(self, key, None))
            if as_is:
                print(f"WARNING: backup: {key} {_note} — restored as it "
                      f"is, because an empty list would let everyone in; "
                      f"{set_again(key)}.", flush=True)
            elif got is UNUSABLE:
                print(f"WARNING: backup: {_named(key, value)} "
                      f"{_note} — not restored.", flush=True)
                continue
            got = env_allow_kept(key, got, getattr(self, key, None), self)
            setattr(self, key, got)
            applied.append(key)
        if not applied:
            return []
        self.save_persistent()
        self.refresh_env_overrides()
        return sorted(applied)

    def _restrict_settings_perms(self):
        """Restrict settings.json to owner-only read/write (0600).

        settings.json contains webhook URLs that may include auth tokens,
        Telegram topic IDs, etc. — anyone who shares the data volume should
        not be able to read it.
        """
        try:
            os.chmod(self.settings_file, 0o600)
        except OSError:
            pass  # Best-effort; some filesystems (FAT, etc.) ignore chmod.

    @classmethod
    def from_env(cls):
        # All reads go through _env() which strips matching outer quote
        # pairs — Docker Compose passes `BOT_TOKEN="abc"` literally with
        # quotes (#30, @LeeNX). _env() is a thin wrapper around
        # os.environ.get with the strip. Boolean / int reads benefit too:
        # quoted `"true"` and `"5"` would otherwise miss the bool match
        # / break int() respectively.
        return cls(
            bot_token=_env("BOT_TOKEN"),
            chat_id=_env("CHAT_ID"),
            cron_schedule=_env("CRON_SCHEDULE", "0 18 * * *"),
            exclude_containers=[
                c.strip() for c in _env("EXCLUDE_CONTAINERS").split(",")
                if c.strip()
            ],
            data_dir=_env("DATA_DIR", _default_data_dir()),
            debug=_env("DEBUG", "false").lower() in ("true", "1", "yes"),
            auto_selfupdate=_env("AUTO_SELFUPDATE", "false").lower() in ("true", "1", "yes"),
            auto_update_all=_env("AUTO_UPDATE_ALL", "false").lower() in ("true", "1", "yes"),
            update_policy=_env("UPDATE_POLICY", "all"),
            container_cli=_env("CONTAINER_CLI", "auto"),
            docker_hosts=_env("DOCKER_HOSTS", ""),
            discord_bot_token=_env("DISCORD_BOT_TOKEN", ""),
            discord_app_id=_env("DISCORD_APP_ID", ""),
            # Discord's own interface says "Server", its API says "Guild",
            # and we had it both ways at once: the variable said GUILD, the
            # field said Server ID, the log said guild (#57, @NotRetarded).
            # The variable keeps its name — renaming it would break every
            # existing setup for a word — but DISCORD_SERVER_ID works too,
            # so guessing the name you can see in Discord is not a dead
            # end. GUILD wins when both are set, being the documented one.
            discord_guild_id=(_env("DISCORD_GUILD_ID", "")
                              or _env("DISCORD_SERVER_ID", "")),
            discord_allowed_users=_env("DISCORD_ALLOWED_USERS", ""),
            ntfy_url=_env("NTFY_URL", ""),
            ntfy_server=_env("NTFY_SERVER", ""),
            ntfy_topic=_env("NTFY_TOPIC", ""),
            ntfy_token=_env("NTFY_TOKEN", ""),
            ntfy_user=_env("NTFY_USER", ""),
            ntfy_password=_env("NTFY_PASSWORD", ""),
            matrix_homeserver=_env("MATRIX_HOMESERVER", ""),
            matrix_room=_env("MATRIX_ROOM", ""),
            matrix_token=_env("MATRIX_TOKEN", ""),
            apprise_url=_env("APPRISE_URL", ""),
            apprise_urls=_env("APPRISE_URLS", ""),
            apprise_tag=_env("APPRISE_TAG", ""),
            gotify_url=_env("GOTIFY_URL", ""),
            gotify_token=_env("GOTIFY_TOKEN", ""),
            channel_discord_enabled=_env("CHANNEL_DISCORD_ENABLED", "true").lower() not in ("false", "0", "no"),
            channel_webhook_enabled=_env("CHANNEL_WEBHOOK_ENABLED", "true").lower() not in ("false", "0", "no"),
            channel_smtp_enabled=_env("CHANNEL_SMTP_ENABLED", "true").lower() not in ("false", "0", "no"),
            channel_ntfy_enabled=_env("CHANNEL_NTFY_ENABLED", "true").lower() not in ("false", "0", "no"),
            channel_gotify_enabled=_env("CHANNEL_GOTIFY_ENABLED", "true").lower() not in ("false", "0", "no"),
            channel_matrix_enabled=_env("CHANNEL_MATRIX_ENABLED", "true").lower() not in ("false", "0", "no"),
            channel_apprise_enabled=_env("CHANNEL_APPRISE_ENABLED", "true").lower() not in ("false", "0", "no"),
            channel_telegram_enabled=_env("CHANNEL_TELEGRAM_ENABLED", "true").lower() not in ("false", "0", "no"),
            channel_discordbot_enabled=_env("CHANNEL_DISCORDBOT_ENABLED", "true").lower() not in ("false", "0", "no"),
            discord_bot_channel=_env("DISCORD_BOT_CHANNEL", ""),
            discord_public_replies=_env("DISCORD_PUBLIC_REPLIES", "false").lower() in ("true", "1", "yes"),
            monitor_enabled=_env("MONITOR", "true").lower() in ("true", "1", "yes"),
            monitor_events_enabled=_env("MONITOR_EVENTS", "true").lower() in ("true", "1", "yes"),
            monitor_mass_stop_enabled=_env("MONITOR_MASS_STOP", "true").lower() in ("true", "1", "yes"),
            smtp_tls_verify=_env("SMTP_TLS_VERIFY", "true").lower() in ("true", "1", "yes"),
            monitor_only_containers=[x.strip() for x in _env("MONITOR_ONLY_CONTAINERS", "").split(",") if x.strip()],
            insecure_registries=[x.strip() for x in _env("INSECURE_REGISTRIES", "").split(",") if x.strip()],
            registry_mirrors=[x.strip() for x in _env("REGISTRY_MIRRORS", "").split(",") if x.strip()],
            min_image_age_days=_env("MIN_IMAGE_AGE_DAYS", "0"),
            api_tokens=[x.strip() for x in _env("API_TOKENS", "").split(",") if x.strip()],
            # From here on every numeric variable goes through _clamp_int.
            # A bare `int()` turns a typo into a dead instance:
            # `PULL_TIMEOUT=30m` raises ValueError straight out of
            # `from_env()`, and `main()` calls that on its first line
            # with nothing around it — so the container exits with a
            # traceback and restarts into the same one. Measured on
            # four variables, 07.11.2026. The bounds come from
            # INT_RANGES, the same table the Settings form renders and
            # clamps with, so a value the environment accepts is one the
            # form accepts too, and the other way round.
            monitor_interval_seconds=_clamp_int(
                _env("MONITOR_INTERVAL", "60"),
                *INT_RANGES["monitor_interval_seconds"], 60,
                name="MONITOR_INTERVAL"),
            health_alert_delay=_clamp_int(
                _env("HEALTH_ALERT_DELAY", "0"),
                *INT_RANGES["health_alert_delay"], 0,
                name="HEALTH_ALERT_DELAY"),
            auto_cleanup=_env("AUTO_CLEANUP", "false").lower() in ("true", "1", "yes"),
            cleanup_grace_hours=_clamp_int(
                _env("CLEANUP_GRACE_HOURS", "24"),
                *INT_RANGES["cleanup_grace_hours"], 24,
                name="CLEANUP_GRACE_HOURS"),
            cleanup_backup_local_only=_env("CLEANUP_BACKUP_LOCAL_ONLY", "false").lower() in ("true", "1", "yes"),
            cleanup_backup_days=_clamp_int(
                _env("CLEANUP_BACKUP_DAYS", "7"),
                *INT_RANGES["cleanup_backup_days"], 7,
                name="CLEANUP_BACKUP_DAYS"),
            disk_warn_percent=_clamp_int(
                _env("DISK_WARN_PERCENT", "85"),
                *INT_RANGES["disk_warn_percent"], 85,
                name="DISK_WARN_PERCENT"),
            disk_warn_auto_cleanup=_env("DISK_WARN_AUTO_CLEANUP", "false").lower() in ("true", "1", "yes"),
            quiet_hours_start=_env("QUIET_HOURS_START"),
            quiet_hours_end=_env("QUIET_HOURS_END"),
            weekly_report_enabled=_env("WEEKLY_REPORT_ENABLED", "false").lower() in ("true", "1", "yes"),
            weekly_report_weekday=_clamp_int(
                _env("WEEKLY_REPORT_WEEKDAY", "0"),
                *INT_RANGES["weekly_report_weekday"], 0,
                name="WEEKLY_REPORT_WEEKDAY"),
            weekly_report_hour=_clamp_int(
                _env("WEEKLY_REPORT_HOUR", "9"),
                *INT_RANGES["weekly_report_hour"], 9,
                name="WEEKLY_REPORT_HOUR"),
            language=_env("LANGUAGE", "en"),
            web_ui=_env("WEB_UI", "false").lower() in ("true", "1", "yes"),
            # The one with no Settings field at all, so this is its only
            # bound anywhere.
            web_port=_clamp_int(_env("WEB_PORT", "8080"),
                                *INT_RANGES["web_port"], 8080,
                                name="WEB_PORT"),
            status_view=_env("STATUS_VIEW", "table").strip().lower(),
            web_password=_env("WEB_PASSWORD"),
            web_username=_env("WEB_USERNAME", ""),
            web_frame_ancestors=_frame_ancestors_from_env(),
            web_session_hours=_env("WEB_SESSION_HOURS", "8"),
            web_session_max_days=_env("WEB_SESSION_MAX_DAYS", "7"),
            discord_webhook=_env("DISCORD_WEBHOOK"),
            webhook_url=_env("WEBHOOK_URL"),
            telegram_topic_id=_env("TELEGRAM_TOPIC_ID"),
            telegram_polling=_env("TELEGRAM_POLLING", "true").lower() in ("true", "1", "yes"),
            telegram_allowed_users=[
                u.strip() for u in _env("TELEGRAM_ALLOWED_USERS").split(",")
                if u.strip()
            ],
            healthcheck_max_starting=_clamp_int(
                _env("HEALTHCHECK_MAX_STARTING", "600"),
                *INT_RANGES["healthcheck_max_starting"], 600,
                name="HEALTHCHECK_MAX_STARTING"),
            bot_label=_env("BOT_LABEL").strip(),
            docker_stop_timeout=_clamp_int(
                _env("DOCKER_STOP_TIMEOUT", "60"),
                *INT_RANGES["docker_stop_timeout"], 60,
                name="DOCKER_STOP_TIMEOUT"),
            pull_timeout=_clamp_int(
                _env("PULL_TIMEOUT", "1800"),
                *INT_RANGES["pull_timeout"], 1800,
                name="PULL_TIMEOUT"),
            heartbeat_url=_env("HEARTBEAT_URL").strip(),
            heartbeat_interval=_clamp_int(
                _env("HEARTBEAT_INTERVAL", "60"),
                *INT_RANGES["heartbeat_interval"], 60,
                name="HEARTBEAT_INTERVAL"),
            docker_username=_env("DOCKER_USERNAME").strip(),
            # DOCKER_PASSWORD: NO .strip() — leading/trailing whitespace
            # can be a legitimate part of a password. We still strip
            # matching outer quote pairs via _env() since those are an
            # unambiguous Compose-quoting artefact.
            docker_password=_env("DOCKER_PASSWORD"),
            docker_auth_config=_env("DOCKER_AUTH_CONFIG").strip(),
            docker_registry=_env("DOCKER_REGISTRY").strip(),
            smtp_host=_env("SMTP_HOST").strip(),
            smtp_port=_clamp_int(_env("SMTP_PORT", "587"),
                                 *INT_RANGES["smtp_port"], 587,
                                 name="SMTP_PORT"),
            smtp_user=_env("SMTP_USER").strip(),
            smtp_password=_env("SMTP_PASSWORD"),  # no strip — see DOCKER_PASSWORD
            smtp_from=_env("SMTP_FROM").strip(),
            smtp_to=_env("SMTP_TO").strip(),
            smtp_tls=_env("SMTP_TLS", "starttls").strip(),
        )
