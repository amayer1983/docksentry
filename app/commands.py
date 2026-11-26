#!/usr/bin/env python3
"""Every command Docksentry answers to, declared once.

Telegram and Discord each used to keep their own list: Telegram a tuple
per command for the `/` picker and `/help`, Discord a dict per command
for the slash-command registration. They agreed because a test compared
the two name sets, not because anything made them agree. Seven commands
once existed on Telegram only, the same kind of gap @NotRetarded found
in the auto-update notices (#61), where Discord got fewer messages than
Telegram.

So a command is one `Command` here, and both lists are views of the
table: `telegram_view()` is what `telegram_bot._BOT_COMMANDS` used to be
written out as, `discord_view()` what `discord_bot.COMMANDS` was, entry
for entry and in the same order (`scripts/test_command_table.py` holds
both against frozen copies of the old literals, and the two payloads that
leave the process against their measured hashes).

Fields:

  name          the command word, without the slash
  picker_desc   one line for Telegram's `/` picker. English on purpose:
                the picker follows the user's Telegram client language,
                not `config.language`, so English reaches everyone
  help_key      i18n key of the command's line in `/help`. Commands that
                share a line share the key (start/stop/restart all land
                under help_lifecycle); None leaves it out of `/help`
  detail_key    i18n key for `/help <cmd>` (#15): synopsis, parameters,
                examples, side effects. Shared the same way (pin/unpin)
  discord_desc  the slash command's description on Discord
  discord_options  its options, in registration order. Discord validates
                the whole registration as one document: one optional
                option before a required one makes the bulk PUT fail and
                the bot ends up with NO commands at all, so required ones
                come first (`scripts/test_discord_bot.py` asserts it)
  targeting     which hosts the command acts on (see TARGETING_MODES).
                Telegram's dispatcher reads it and hands each command its
                hosts (`TelegramBot._word_aim`); Discord still resolves
                them in each command
  confirm       True when every channel asks before acting
  aliases       other command words for the same command. Only `dryrun`
                (check's `/check --dry-run` as a word of its own; it is
                in no picker list). Telegram routes by the
                word since D9 and knows exactly these words: every name
                and every alias. Bare `/start` → `/help` is not an alias
                — `/start <name>` is the lifecycle command — so it is
                spelled out in Telegram's route table instead

Pure standard library, like the rest of the project.
"""

import copy
from dataclasses import dataclass

#: How a command picks its hosts, read off the dispatchers as they stand:
#:
#:   none                  no host involved
#:   read                  every host unless `@host` / `host:` narrows it
#:   write                 the local host unless `@host` / `@all` aims it
#:   list_read_else_write  with no container named it lists (a read, every
#:                         host); naming one sets it (a write, local)
#:   write_strict          per-container state writes that have no listing
#:                         form (unpin, note, setlink); a write, like above
#:   all_default           /cleanup: every host by default, one if named
#:   read_no_option        a read whose Discord command offers no `host`
#:                         option yet (/audit; D14 adds one), so Discord
#:                         always reads every host
TARGETING_MODES = ("none", "read", "write", "list_read_else_write",
                   "write_strict", "all_default", "read_no_option")


@dataclass(frozen=True)
class Command:
    name: str
    picker_desc: str
    help_key: object
    detail_key: object
    discord_desc: str
    discord_options: tuple = ()
    targeting: str = "none"
    confirm: bool = False
    aliases: tuple = ()


def _opt(name, description, type=3, required=False):
    """One Discord option. `type: 3` is a string, 4 an integer, 11 an
    attachment; the key order is the one the registration always had."""
    return {"name": name, "description": description, "type": type,
            "required": required}


#: The two `host` options most commands share. A write defaults to the
#: LOCAL host, never to "all of them" (`discord_bot._write_hosts_for`).
HOST_WRITE = _opt("host", "Host to act on (default: local)")
HOST_READ = _opt("host", "Limit to one host")


#: The order Telegram's picker and `/help` render in.
COMMANDS = [
    Command("status",
            "Container overview (add a name for details + action buttons)",
            "help_status", "help_detail_status",
            discord_desc="Show container status",
            discord_options=(
                _opt("container", "Limit to one container"),
                HOST_READ,),
            targeting="read"),
    Command("check",
            "Check for updates (add a name/glob to scope)",
            "help_check", "help_detail_check",
            discord_desc="Check for container updates now",
            discord_options=(
                HOST_READ,),
            targeting="read",
            aliases=("dryrun",)),
    Command("update",
            "Update a container or glob — /update <name|*>",
            "help_update", "help_detail_update",
            discord_desc="Update one container that has a pending update",
            discord_options=(
                _opt("container", "Container to update", required=True),
                HOST_WRITE,),
            targeting="write"),
    Command("updates",
            "Show pending updates",
            "help_updates", "help_detail_updates",
            discord_desc="List pending updates",
            targeting="read"),
    Command("cleanup",
            "Remove unused images",
            "help_cleanup", "help_detail_cleanup",
            discord_desc="Remove unused images and build cache",
            discord_options=(
                _opt("host", "Host to clean (default: all)"),),
            targeting="all_default"),
    Command("checkimages",
            "How much space /cleanup would free (dry-run)",
            "help_checkimages", "help_detail_checkimages",
            discord_desc="How much space /cleanup would free (dry-run)",
            discord_options=(
                HOST_READ,),
            targeting="read"),
    Command("start",
            "Start a stopped container — /start <name>",
            "help_lifecycle", "help_detail_lifecycle",
            discord_desc="Start a stopped container",
            discord_options=(
                _opt("container", "Container to start", required=True),
                HOST_WRITE,),
            targeting="write"),
    Command("stop",
            "Stop a running container — /stop <name>",
            "help_lifecycle", "help_detail_lifecycle",
            discord_desc="Stop a container (asks first)",
            discord_options=(
                _opt("container", "Container to stop", required=True),
                HOST_WRITE,),
            targeting="write", confirm=True),
    # One entry, both meanings: `/restart <name>` restarts that
    # container, bare `/restart` restarts Docksentry. Two entries under
    # the same name looked tidier in the table and was wrong —
    # setMyCommands takes 29 and stores 28, silently dropping one, so
    # the picker showed a description for a command that no longer
    # matched what it did. On Discord the container is optional for the
    # same reason, and required on /stop and /start.
    Command("restart",
            "Restart a container — /restart <name>, or Docksentry itself with no name",
            "help_lifecycle", "help_detail_lifecycle",
            discord_desc="Restart a container — or Docksentry itself, with no container",
            discord_options=(
                _opt("container", "Container to restart (empty restarts Docksentry)"),
                HOST_WRITE,),
            targeting="write"),
    Command("maintenance",
            "Pause auto-updates — /maintenance 2h or /maintenance off",
            "help_maintenance", "help_detail_maintenance",
            discord_desc="Show or set maintenance mode (e.g. 2h, 30m, forever, off)",
            discord_options=(
                _opt("duration", "2h, 30m, 1d, forever or off — omit to just show"),),
            targeting="none"),
    Command("history",
            "Recent update history",
            "help_history", "help_detail_history",
            discord_desc="Recent update history",
            discord_options=(
                _opt("container", "Limit to one container"),),
            targeting="none"),
    Command("events",
            "Recent container events (crashes, OOM, health flips)",
            "help_events", "help_detail_events",
            discord_desc="Recent container events (crash, OOM, health flips)",
            targeting="none"),
    Command("groups",
            "Show container groups — /groups or /groups <name>",
            "help_groups", "help_detail_groups",
            discord_desc="List the configured container groups",
            targeting="read"),
    Command("pin",
            "Skip updates for a container — /pin <name>",
            "help_pin", "help_detail_pin",
            discord_desc="Pin a container so it is never updated",
            discord_options=(
                _opt("container", "Container to pin"),
                HOST_WRITE,),
            targeting="list_read_else_write"),
    Command("unpin",
            "Re-enable updates — /unpin <name>",
            "help_unpin", "help_detail_pin",
            discord_desc="Remove a container's update pin",
            discord_options=(
                _opt("container", "Container to unpin", required=True),
                HOST_WRITE,),
            targeting="write_strict"),
    Command("autoupdate",
            "Toggle auto-update — /autoupdate <name>",
            "help_autoupdate", "help_detail_autoupdate",
            discord_desc="Toggle auto-update for a container",
            discord_options=(
                _opt("container", "Container to toggle"),
                HOST_WRITE,),
            targeting="list_read_else_write"),
    # Both Discord options optional, which gives the same three behaviours
    # Telegram has always had from one command: no container lists what
    # is set, a container alone shows its value, both together set it.
    Command("cooldown",
            "Per-container update cooldown — /cooldown <name> <seconds>",
            "help_cooldown", "help_detail_cooldown",
            discord_desc="Show, set or list per-container update cooldowns",
            discord_options=(
                _opt("container", "Container to configure"),
                _opt("seconds", "Cooldown seconds (0 clears it)", type=4),
                HOST_WRITE,),
            targeting="list_read_else_write"),
    Command("protect",
            "Protect a container from Stop — /protect <name>",
            "help_protect", "help_detail_protect",
            discord_desc="Toggle stop-protection for a container",
            discord_options=(
                _opt("container", "Container to toggle"),
                HOST_WRITE,),
            targeting="list_read_else_write"),
    Command("setlink",
            "Set repo/changelog link — /setlink <name> <url>",
            "help_setlink", "help_detail_setlink",
            discord_desc="Set the changelog / repo link for a container",
            discord_options=(
                _opt("container", "Container name", required=True),
                _opt("url", "Link (omit to clear)"),
                HOST_WRITE,),
            targeting="write_strict"),
    Command("audit",
            "Audit a container, or Docksentry itself when you name none",
            "help_audit", "help_detail_audit",
            discord_desc="Audit a container, or Docksentry itself when you name none",
            discord_options=(
                _opt("container", "Container to audit — leave empty to audit Docksentry"),),
            targeting="read_no_option"),
    Command("backup",
            "Send a backup of settings, groups and pins as a file",
            "help_backup", "help_detail_backup",
            discord_desc="Send a backup of settings, groups and pins as a file",
            targeting="none"),
    # Option type 11 is ATTACHMENT — Discord uploads the file for us and
    # hands back an id we resolve out of `data.resolved.attachments`.
    Command("restore",
            "Restore from a backup — send the file, or attach it here",
            "help_restore", "help_detail_restore",
            discord_desc="Restore settings, groups and pins from a backup file",
            discord_options=(
                _opt("file", "A Docksentry backup (.json)", type=11, required=True),),
            targeting="none", confirm=True),
    # Five things the Web UI could do and the chat could not. All five
    # are container state, which is exactly what the chat is for — the
    # Web UI is the place you go when you are already at a desk.
    Command("note",
            "Attach a note to a container — /note <name> <text>",
            "help_note", "help_detail_note",
            discord_desc="Attach a note to a container",
            discord_options=(
                _opt("container", "Container name", required=True),
                _opt("text", "The note (omit to clear)"),
                HOST_WRITE,),
            targeting="write_strict"),
    Command("trustrunning",
            "Accept running-but-unhealthy for a container",
            "help_trustrunning", "help_detail_trustrunning",
            discord_desc="Accept running-but-unhealthy for a container",
            discord_options=(
                _opt("container", "Container name"),
                HOST_WRITE,),
            targeting="list_read_else_write"),
    Command("askmajor",
            "Ask before applying a major update — /askmajor <name>",
            "help_askmajor", "help_detail_askmajor",
            discord_desc="Ask before applying a major update",
            discord_options=(
                _opt("container", "Container name"),
                HOST_WRITE,),
            targeting="list_read_else_write"),
    Command("testchannel",
            "Send a test notification to every channel",
            "help_testchannel", "help_detail_testchannel",
            discord_desc="Send a test notification to every channel",
            targeting="none"),
    Command("hosts",
            "Show the hosts this instance manages",
            "help_hosts", "help_detail_hosts",
            discord_desc="List the hosts this instance manages",
            discord_options=(
                _opt("check", "Try an endpoint before adding it, e.g. ssh://user@10.0.0.5"),),
            targeting="none"),
    Command("updateall",
            "Update every container with a pending update",
            "help_updateall", "help_detail_updateall",
            discord_desc="Update every container with a pending update (asks first)",
            discord_options=(
                HOST_WRITE,),
            targeting="write"),
    Command("selfupdate",
            "Update the bot itself (add a version to pin)",
            "help_selfupdate", "help_detail_selfupdate",
            discord_desc="Update Docksentry itself",
            discord_options=(
                _opt("version", "A version to pin, or `previous` (default: latest)"),),
            targeting="none"),
    Command("changelog",
            "What's new in versions ahead of yours",
            "help_changelog", "help_detail_changelog",
            discord_desc="What is new in versions ahead of yours",
            targeting="none"),
    Command("debug",
            "Toggle debug mode",
            "help_debug", "help_detail_debug",
            discord_desc="Toggle debug logging",
            targeting="none"),
    Command("logs",
            "Last 30 log lines — /logs <name>",
            "help_logs", "help_detail_logs",
            discord_desc="Tail a container's logs",
            discord_options=(
                _opt("container", "Container to read logs from", required=True),
                _opt("lines", "How many lines to tail (default 30)", type=4),
                HOST_READ,),
            targeting="read"),
    Command("lang",
            "Switch bot language — /lang en or /lang de",
            "help_lang", "help_detail_lang",
            discord_desc="Switch the language Docksentry answers in",
            discord_options=(
                _opt("code", "e.g. en, de", required=True),),
            targeting="none"),
    Command("settings",
            "Show current settings",
            "help_settings", "help_detail_settings",
            discord_desc="Show the effective settings",
            targeting="none"),
    Command("help",
            "Show all commands (or /help <cmd> for details)",
            "help_help", "help_detail_help",
            discord_desc="What every command does",
            targeting="none"),
]

#: The order the Discord registration has always sent them in.
DISCORD_ORDER = (
    "status", "backup", "help", "note", "trustrunning", "askmajor",
    "testchannel", "changelog", "selfupdate", "debug", "lang", "setlink",
    "audit", "restore", "check", "updates", "hosts", "pin", "unpin",
    "autoupdate", "protect", "cooldown", "maintenance", "history", "events",
    "logs", "groups", "settings", "update", "updateall", "restart", "stop",
    "start", "cleanup", "checkimages",
)


def command_word(text):
    """The command word of a typed `text`, without its slash, or None
    when the text is not a command at all.

    A command is a slash and then letters, digits or underscores, up to
    the first whitespace — a newline, a tab or a non-breaking space ends
    it as a space does. Before D9 that held for the words matched by a
    bare prefix (`/pin\\nweb` pinned web) and not for the ones whose test
    wanted a literal space (`/update\\nweb` answered nothing); now it
    holds for all of them. Deliberately narrow: a URL, a path, a lone
    `/` or `3/4 done` is chatter, and answering "unknown command" to it
    would be worse than the silence it replaces. Case is kept for now;
    whether `/Status` should be `/status` is still open.

    This is stricter than Telegram. Telegram's bot_command ends at the
    first character outside [A-Za-z0-9_], so in `/pin-web` it marks
    `/pin`; here the whole first word has to be such characters, and
    `/pin-web` is chatter that nothing answers (before D9 the prefix
    match listed the pins). T2 pins that with `/foo-bar`.
    """
    if not text or not text.startswith("/"):
        return None
    word = text.split(maxsplit=1)[0][1:]
    if not word or not word.replace("_", "").isalnum() or not word.isascii():
        return None
    return word


def by_name(name):
    """The declaration for `name`, or None."""
    for c in COMMANDS:
        if c.name == name:
            return c
    return None


def for_word(word):
    """The declaration a typed command word belongs to — its name or one
    of its aliases (`dryrun` is check's) — or None."""
    for c in COMMANDS:
        if c.name == word or word in c.aliases:
            return c
    return None


def telegram_view():
    """`(name, picker_desc, help_key, detail_key)` per command, in table
    order — the shape `telegram_bot._BOT_COMMANDS` always had."""
    return [(c.name, c.picker_desc, c.help_key, c.detail_key)
            for c in COMMANDS]


def discord_view():
    """The slash-command definitions, in DISCORD_ORDER.

    Fresh dicts on every call: `discord_bot._mark_autocomplete` writes
    into what it is given, and that must not reach the declaration.
    `type: 1` is a CHAT_INPUT command; `options` only where there are any,
    as the registration always had it.
    """
    table = {c.name: c for c in COMMANDS}
    out = []
    for name in DISCORD_ORDER:
        c = table[name]
        d = {"name": c.name, "description": c.discord_desc, "type": 1}
        if c.discord_options:
            d["options"] = [copy.deepcopy(o) for o in c.discord_options]
        out.append(d)
    return out
