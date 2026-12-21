#!/usr/bin/env python3
"""One rule for "Docksentry has a channel": the start gate in main.py and
the container's healthcheck ask the same question here.

A channel is somewhere Docksentry can talk to the operator or be talked
to: Telegram (BOT_TOKEN + CHAT_ID, and not switched off), the Web UI, or
any notifier plugin that is switched on and complete (`active()`: Discord
webhook and bot, generic webhook, SMTP, ntfy, Gotify, Matrix, Apprise).
The plugins answer for themselves, so a new channel file needs no edit
here, and what the Connections page saved in settings.json counts as much
as the environment.

The healthcheck runs as its own short process every few seconds. It must
stay quick and quiet, so `read_only_view` builds what the plugins need
from the environment and a plain read of settings.json: it never goes
through `Config`, whose construction may move a damaged settings.json
aside, rewrite it, or write the setup state. Importing this module has no
side effects either; the notifier package (which hooks redirects for its
channels) is only imported when a question is asked.
"""
import json
import os
import types

#: What the environment says for a boolean switch, as `Config.from_env`
#: reads it: on switches are off only for these words, the others are on
#: only for the others list.
_OFF = ("false", "0", "no")
_ON = ("true", "1", "yes")

#: The settings that belong to a channel: the persistent keys of the
#: notifier plugins and the per-channel switches.
_PREFIXES = ("discord_", "webhook_", "smtp_", "ntfy_", "matrix_",
             "apprise_", "gotify_", "channel_")


def other_channel(config):
    """True when at least one notifier plugin is switched on and
    complete for `config`. Asked of the plugins themselves."""
    from notifiers import build_all
    return any(p.active() for p in build_all(config))


def has_channel(config):
    """True when Docksentry has at least one usable channel: Telegram
    (token and chat id, and not switched off), the Web UI, or a notifier
    plugin that is on and complete. `config` is the real `Config`."""
    telegram = bool(config.bot_token and config.chat_id) and getattr(
        config, "channel_telegram_enabled", True)
    return bool(telegram or config.web_ui or other_channel(config))


def _env_value(key):
    """The environment's value for one persistent key, typed like its
    default (`Config.from_env`)."""
    import config as _config
    var = _config.PERSISTENT_ENV_VARS[key]
    default = _config.PERSISTENT_ENV_DEFAULTS.get(key, "")
    raw = _config._env(var, "")
    if raw == "":
        return default
    if isinstance(default, bool):
        low = raw.lower()
        return (low not in _OFF) if default else (low in _ON)
    if isinstance(default, int):
        try:
            return int(raw)
        except ValueError:
            return default
    return raw


def telegram_answers(bot):
    """True when Telegram can take an answer: token and chat id are set
    and the channel is not switched off on the Connections page. Where it
    is false, `send_message` returns None, so the log is where the answer
    has to go. `bot.enabled` alone is only token and chat id."""
    return bool(bot.enabled and getattr(
        bot.config, "channel_telegram_enabled", True))


def has_chat_command(config):
    """True when somebody can type `/selfupdate` and its sisters
    somewhere: Telegram with token and chat id (and not switched off), or
    the Discord bot with token and application id (and not switched
    off). Where neither is on, the Web UI is the only door."""
    telegram = bool(getattr(config, "bot_token", "")
                    and getattr(config, "chat_id", "")
                    and getattr(config, "channel_telegram_enabled", True))
    bot = bool(getattr(config, "discord_bot_token", "")
               and getattr(config, "discord_app_id", "")
               and getattr(config, "channel_discordbot_enabled", True))
    return telegram or bot


def read_only_view(settings_file=None, saved=True):
    """The channel settings as `Config` would hold them, built without
    `Config`: environment first, then (`saved`) what settings.json
    carries for these keys. Reads, never writes; a settings.json that is
    missing, unreadable, not an object, or has an unusable value for a key
    leaves the environment's value in place."""
    import config as _config
    keys = [k for k in _config.PERSISTENT_ENV_VARS
            if k.startswith(_PREFIXES)]
    view = types.SimpleNamespace(**{k: _env_value(k) for k in keys})
    if saved:
        if settings_file is None:
            data_dir = _config._env("DATA_DIR", "") or (
                _config._default_data_dir())
            settings_file = os.path.join(data_dir, "settings.json")
        # A file that is not there is the environment alone. One that does
        # not parse raises (ValueError): `channel_for_healthcheck` then
        # asks the environment alone, so the damaged file is neither
        # trusted nor moved.
        try:
            with open(settings_file, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            data = None
        if isinstance(data, dict):
            for key in keys:
                if key not in data:
                    continue
                try:
                    got, _note = _config.check_setting(key, data[key])
                except Exception:                           # noqa: BLE001
                    continue
                if got is _config.UNUSABLE:
                    continue
                setattr(view, key, got)
    return view


def channel_for_healthcheck(settings_file=None):
    """True when a notifier channel is on and complete, from the
    environment and settings.json together. If that cannot be worked out
    (anything raises), the environment alone is asked, so a damaged
    settings.json never makes a check fail that the environment passes."""
    try:
        return other_channel(read_only_view(settings_file))
    except Exception:                                       # noqa: BLE001
        pass
    try:
        return other_channel(read_only_view(settings_file, saved=False))
    except Exception:                                       # noqa: BLE001
        return False
