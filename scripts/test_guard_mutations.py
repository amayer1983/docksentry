#!/usr/bin/env python3
"""Does the suite actually hold the promises, or only run near them?

On 06.10.2026 an audit deleted the one-retry cap out of `notify_retry`
entirely and ran all 181 procedures. Not one went red. The check that
was supposed to guard it asserted that `tries=1` had been *passed*, with
`remember` mocked away, so the enforcement was never executed by
anything. Three greps for `/hosts check` were satisfied by the call
being present as a *comment*, with the feature dead for every user.

Both were invisible to a green suite, and both were found the same way:
break the guard on purpose, and see whether anything notices. That is
what this file does, on a schedule instead of when somebody thinks of
it.

`test_check_quality.py` is the companion one floor down — it catches
checks that are wrong in their own right. This one catches checks that
are fine as code and guard nothing.

Two lists, and the second is the honest half.

`GUARDED` is a promise, the line that delivers it, and the procedure
that must go red when that line is taken away. If the procedure stays
green the promise is decoration, and this says so with the promise's own
words rather than a file name.

`UNGUARDED` is the debt: promises measured to have no guard at all.
Every entry is a thing the README or the docs tell people the program
does, where the enforcement can be removed and the suite notices
nothing. The list may only get shorter — an entry that starts failing
means somebody wrote a real check, and the message says to move it up.
That way the hole is in the suite rather than in a note nobody reads.

It is empty as of 16.10.2026, and that is worth stating carefully:
empty means every promise *this file knows about* can be falsified. It
does not mean every promise can be. The 10.10. sweep found six that
nobody had thought to list, and the one on 11.10. found nine more. The
list being empty is an invitation to sweep again, not a result.

Deliberately NOT here: anything whose mutation needs a live daemon, and
anything where the mutated line is the only caller of itself. Those are
unfalsifiable in a copy of the tree, and a check that cannot fail is
what this file exists to find.
"""
import ast
import io
import os
import shutil
import queue
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import suitepool  # noqa: E402


def _pin_line(rel, action):
    """The `uses:` line of `action` as the workflow `rel` has it now.

    Dependabot moves these pins. An anchor with the commit copied into it
    went stale on every bump, so the pull request was red although the
    new action was fine. What is mutated is "a commit, not a tag", and
    that does not depend on which commit. A line that is not there gives
    an anchor that matches nothing, which is reported as stale.
    """
    with io.open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        for line in f:
            if f"uses: {action}@" in line:
                return line
    return f"no `uses: {action}@` in {rel}"


#: (promise, file, anchor, replacement, procedure that must go red)
#:
#: `anchor` has to occur exactly once, or the entry is stale and this
#: says so instead of quietly skipping it — a mutation that does not
#: apply is a check that passed without running, which is the whole
#: thing being hunted here.
GUARDED = [
    # Since Q13 the poll loop hands the engine's sweep the engine's own
    # drainer; Telegram keeps no drain of its own.
    ("queued work is picked up even when nobody drains it",
     "app/telegram_bot.py",
     "                self.engine.sweep_queue(self.engine.kick_drain)",
     "                pass",
     "test_update_queue_sweep.py"),

    # The sweep's rules are the engine's since Q9.
    ("the sweep leaves the queue alone while somebody holds the lock",
     "app/update_engine.py",
     '            if self.update_claimed and (\n',
     '            if False and (\n',
     "test_update_queue_sweep.py"),

    ("the sweep does not call the drain when nothing is queued",
     "app/update_engine.py",
     "        try:\n            if not self.has_queued_updates():\n                return",
     "        try:\n            if False:\n                return",
     "test_update_queue_sweep.py"),

    ("…and does call it when something is queued and the lock is free",
     "app/update_engine.py",
     "            drain()\n        except",
     "            pass\n        except",
     "test_update_queue_sweep.py"),

    ("a failing drain does not take the listener loop down with it",
     "app/update_engine.py",
     '            print(f"Queue sweep failed: {e}")',
     "            raise",
     "test_update_queue_sweep.py"),

    ("the poll loop's sweep goes through the engine's rules, not its own",
     "app/telegram_bot.py",
     "                self.engine.sweep_queue(self.engine.kick_drain)",
     "                self.engine.kick_drain()",
     "test_update_queue_sweep.py"),

    ("a queue entry remembers when it was queued",
     "app/update_engine.py",
     "            self._queued_at[key] = time.time()",
     "            pass",
     "test_update_queue_sweep.py"),

    ('a drained entry forgets its timestamp',
     'app/update_engine.py',
     '            taken[key] = self._queued_at.pop(key, None)\n',
     '            taken[key] = self._queued_at.get(key)\n',
     'test_update_queue_sweep.py'),

    ("the 'already queued' answer says how long",
     "app/lang/en.json",
     "has been in the queue for {since}",
     "is already in the queue.",
     "test_update_queue_sweep.py"),

    ("a tag that disagrees with version.py does not build",
     ".github/workflows/docker-publish.yml",
     '          if [[ "$TAG_VERSION" != "$FILE_VERSION" ]]; then',
     '          if false; then',
     "test_release_tag_guard.py"),

    ("the outer page frame filters the language attribute too",
     "app/web_ui.py",
     '<html lang="{_e(safe_language(config.language))}"><head>',
     '<html lang="{_e(config.language)}"><head>',
     "test_v2_output_safety.py"),

    ("a backup bundle is written only its owner can read",
     "app/backup.py",
     '        fd, tmp = tempfile.mkstemp(dir=directory,\n'
     '                                   prefix=os.path.basename(path) + ".",\n'
     '                                   suffix=".tmp")',
     '        tmp = path + ".tmp"\n'
     "        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644)",
     "test_backup_write_safety.py"),

    ("a damaged settings file does not take the start down",
     "app/config.py",
     '        saved = {}\n'
     '        parsed = False\n'
     '        try:',
     '        parsed = False\n'
     '        try:',
     "test_config_damage.py"),

    ("…including one that is damaged below the JSON layer",
     "app/config.py",
     "        except (json.JSONDecodeError, UnicodeDecodeError,\n"
     "                _DamagedSettings) as e:",
     "        except (json.JSONDecodeError,\n"
     "                _DamagedSettings) as e:",
     "test_config_damage.py"),

    ("…and the rest of the process is told it happened",
     "app/config.py",
     "        self.settings_quarantined = True\n",
     "        self.settings_quarantined = False\n",
     "test_config_damage.py"),

    ("losing the settings file does not open the Web UI",
     "app/web_ui.py",
     '    return bool(getattr(config, "settings_quarantined", False)\n'
     "                or configured_before)",
     "    return False",
     "test_web_auth_gate.py"),

    ("a settings file of the wrong shape is damage, not a crash",
     "app/config.py",
     "            if not isinstance(saved, dict):\n"
     "                raise _DamagedSettings(",
     "            if False:\n                raise _DamagedSettings(",
     "test_config_damage.py"),

    # Since Q14 the claim and its answer live in `_start_web_update`.
    ("clicking Update in the Web UI is answered, not swallowed",
     "app/web_ui.py",
     "            return \"/?update=started\" + (f\"&held={len(held)}\" if held else \"\")\n",
     "            return \"/\"\n",
     "test_web_update_feedback.py"),

    ("the image's own start_period extends the health wait",
     "app/update_checker.py",
     "        effective = max(int(max_starting), int(image_start * 1.5))",
     "        effective = int(max_starting)",
     "test_health_outcomes.py"),

    ("a refused image lookup is a failed check, not a phantom update",
     "app/update_checker.py",
     "                    if run_id and self._digests_unreadable(run_id):",
     "                    if False and self._digests_unreadable(run_id):",
     "test_running_image_check.py"),

    ("an unreadable pin list stops updates instead of waving them through",
     "app/update_checker.py",
     "                self._pin_file_unreadable(e)\n                return EVERYTHING_PINNED",
     "                raw = []",
     "test_pin_fail_closed.py"),

    ("…and does not take this host's pending list down with it",
     "app/update_checker.py",
     '            if pin_unreadable:',
     "            if False:",
     "test_pin_fail_closed.py"),

    ("…and says so, instead of stopping them in silence",
     "app/update_checker.py",
     '        print(f"ERROR: {self.config.pinned_file} could not be read "',
     '        print(f"ERROR: {self.config.pinned_file} "',
     "test_pin_fail_closed.py"),

    ("a quarantined instance is still locked after a restart",
     "app/web_ui.py",
     '    return bool(getattr(config, "settings_quarantined", False)\n'
     "                or configured_before)",
     '    return bool(getattr(config, "settings_quarantined", False))',
     "test_web_auth_gate.py"),

    ("a rate limit answers in the user's language, not in German",
     "app/update_checker.py",
     '                msg = self._t("rate_limit")',
     '                msg = "Rate limit erreicht"',
     "test_pull_failure_report.py"),

    # web_update_busy, the old anchor, went with Q14; its successor.
    ("a key left on the English string is caught, not just a missing one",
     "app/lang/ja.json",
     '"web_update_queue_full": "何も追加されませんでした：別の更新が実行中で、順番待ちがいっぱいです（{max}）。消化されてからもう一度お試しください。"',
     '"web_update_queue_full": "Nothing was queued: another update is running and the queue is full ({max}). Try again once it has worked through."',
     "test_lang_parity.py"),

    ("the one writer of every JSON file names its encoding",
     "app/container_store.py",
     "        with os.fdopen(fd, \"w\", encoding=\"utf-8\") as f:",
     "        with os.fdopen(fd, \"w\") as f:",
     "test_file_encoding.py"),

    ("an API token reaches the two read endpoints and nothing else",
     "app/web_ui.py",
     "            if path.split(\"?\")[0] in (\"/metrics\", \"/api/status\"):",
     "            if path.split(\"?\")[0] in (\"/metrics\", \"/api/status\", \"/logs\"):",
     "test_metrics_api.py"),

    ("an advisory never becomes a pending update",
     "app/update_checker.py",
     "                        advisories[c[\"name\"]] = {\"current\": tag, \"newer\": newer}",
     "                        advisories[c[\"name\"]] = {\"current\": tag, \"newer\": newer}\n"
     "                        updates.extend([c])",
     "test_newer_version.py"),

    ("docker wins over podman while it is on PATH",
     "app/container_backend.py",
     "    if shutil.which(\"docker\"):\n"
     "        return \"docker\"\n"
     "    if shutil.which(\"podman\"):\n"
     "        return \"podman\"",
     "    if shutil.which(\"podman\"):\n"
     "        return \"podman\"\n"
     "    if shutil.which(\"docker\"):\n"
     "        return \"docker\"",
     "test_container_backend.py"),

    ("every Discord command is admin-only and unusable in a DM",
     "app/discord_bot.py",
     "        out.append(c)",
     "        pass  # out.append(c)",
     "test_discord_bot.py"),

    # D1: one declaration per command in app/commands.py; Telegram's and
    # Discord's lists are views of it, byte-identical to the old literals.
    ("Telegram's command list is the declaration's Telegram view",
     "app/telegram_bot.py",
     "_BOT_COMMANDS = commands.telegram_view()\n",
     "_BOT_COMMANDS = commands.telegram_view()[1:]\n",
     "test_command_table.py"),

    ("Discord's registered commands are the declaration's Discord view",
     "app/discord_bot.py",
     "COMMANDS = commands.discord_view()\n",
     "COMMANDS = commands.discord_view()[1:]\n",
     "test_command_table.py"),

    ("both command lists are assigned from the view, not pasted in",
     "app/telegram_bot.py",
     "_BOT_COMMANDS = commands.telegram_view()\n",
     "_BOT_COMMANDS = list(commands.telegram_view())\n",
     "test_channel_parity.py"),

    ("the Telegram view keeps the (name, picker, help, detail) shape",
     "app/commands.py",
     "    return [(c.name, c.picker_desc, c.help_key, c.detail_key)\n",
     "    return [(c.name, c.picker_desc, c.help_key, c.help_key)\n",
     "test_command_table.py"),

    ("Discord's commands go out in the order they always did",
     "app/commands.py",
     "    for name in DISCORD_ORDER:\n",
     "    for name in sorted(DISCORD_ORDER):\n",
     "test_command_table.py"),

    ("a Discord command without options carries no options key",
     "app/commands.py",
     "        if c.discord_options:\n",
     "        if True:\n",
     "test_command_table.py"),

    ("marking autocomplete on Discord's copy leaves the declaration alone",
     "app/commands.py",
     "            d[\"options\"] = [copy.deepcopy(o) for o in c.discord_options]\n",
     "            d[\"options\"] = list(c.discord_options)\n",
     "test_command_table.py"),

    # D14: /audit offers Discord's host option and is a plain read; the
    # mode that only existed for the gap is gone with it.
    ("/audit offers Discord's host option",
     "app/commands.py",
     "                _opt(\"container\", \"Container to audit — leave empty to audit Docksentry\"),\n"
     "                HOST_READ,),\n",
     "                _opt(\"container\", \"Container to audit — leave empty to audit Docksentry\"),),\n",
     "test_discord_dispatch_matrix.py"),

    ("/audit is declared a read, every host unless one is named",
     "app/commands.py",
     "                HOST_READ,),\n            targeting=\"read\"),\n    Command(\"backup\",\n",
     "                HOST_READ,),\n            targeting=\"write\"),\n    Command(\"backup\",\n",
     "test_command_table.py"),

    ("no targeting mode outlives the last command declared with it",
     "app/commands.py",
     "                   \"write_strict\", \"all_default\")\n",
     "                   \"write_strict\", \"all_default\", \"read_no_option\")\n",
     "test_command_table.py"),

    ("Discord /audit looks where the dispatcher's aim points",
     "app/discord_bot.py",
     "        targets = aim.targets\n"
     "        name, host, findings, err = container_flags.audit_container(\n",
     "        targets = self._targets(\"read\", None)\n"
     "        name, host, findings, err = container_flags.audit_container(\n",
     "test_discord_dispatch_matrix.py"),

    # D14 review: a host without a container is not the self-audit with
    # the host dropped; it answers like Telegram's `/audit @host`.
    ("Discord /audit with a host and no container is not the self-audit",
     "app/discord_bot.py",
     "        if not arg and not (opts.get(\"host\") or \"\").strip():\n",
     "        if not arg:\n",
     "test_discord_dispatch_matrix.py"),

    ("Discord /audit with a known host and no container answers the usage",
     "app/discord_bot.py",
     "            # without a word; Telegram's `/audit @nas` answers the usage.\n"
     "            return self.t(\"audit_usage\")\n",
     "            # without a word; Telegram's `/audit @nas` answers the usage.\n"
     "            return self._self_audit_text()\n",
     "test_discord_dispatch_matrix.py"),

    ("/stop is declared as asking first",
     "app/commands.py",
     "            targeting=\"write\", confirm=True),\n",
     "            targeting=\"write\"),\n",
     "test_command_table.py"),

    ("/restore is declared as asking first",
     "app/commands.py",
     "            targeting=\"none\", confirm=True),\n",
     "            targeting=\"none\"),\n",
     "test_command_table.py"),

    ("a write command offers Discord's host option",
     "app/commands.py",
     "                HOST_WRITE,),\n            targeting=\"write\", confirm=True),\n",
     "                ),\n            targeting=\"write\", confirm=True),\n",
     "test_command_table.py"),

    # Since D2 the flag family's branches are one call each into a
    # `_cmd_*` method. Calling a sibling instead is the mistake a move
    # like that makes, and the Telegram matrix sees it in the replies.
    # Since D7 the call is a route entry in `_TEXT_ROUTES`; the mutation
    # names the sibling's method in the entry.
    ('Telegram /pin runs its own command, not /autoupdate',
     'app/telegram_bot.py',
     '        "pin": _word("_cmd_pin"),\n',
     '        "pin": _word("_cmd_autoupdate"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /unpin runs its own command, not /pin',
     'app/telegram_bot.py',
     '        "unpin": _word("_cmd_unpin"),\n',
     '        "unpin": _word("_cmd_pin"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /autoupdate runs its own command, not /protect',
     'app/telegram_bot.py',
     '        "autoupdate": _word("_cmd_autoupdate"),\n',
     '        "autoupdate": _word("_cmd_protect"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /cooldown runs its own command, not /pin',
     'app/telegram_bot.py',
     '        "cooldown": _word("_cmd_cooldown"),\n',
     '        "cooldown": _word("_cmd_pin"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /protect runs its own command, not /askmajor',
     'app/telegram_bot.py',
     '        "protect": _word("_cmd_protect"),\n',
     '        "protect": _word("_cmd_askmajor"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /note runs its own command, not /setlink',
     'app/telegram_bot.py',
     '        "note": _word("_cmd_note"),\n',
     '        "note": _word("_cmd_setlink"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /trustrunning runs its own command, not /askmajor',
     'app/telegram_bot.py',
     '        "trustrunning": _word("_cmd_trustrunning"),\n',
     '        "trustrunning": _word("_cmd_askmajor"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /askmajor runs its own command, not /trustrunning',
     'app/telegram_bot.py',
     '        "askmajor": _word("_cmd_askmajor"),\n',
     '        "askmajor": _word("_cmd_trustrunning"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /setlink runs its own command, not /note',
     'app/telegram_bot.py',
     '        "setlink": _word("_cmd_setlink"),\n',
     '        "setlink": _word("_cmd_note"),\n',
     'test_telegram_dispatch_matrix.py'),

    # The host-coverage audit reads the method a route names; without
    # that, a command has no router in it to find.
    ('the host-coverage audit reads the method each route names',
     "scripts/test_command_host_coverage.py",
     '            blocks[cmd] += "\\n" + body\n',
     "            pass\n",
     "test_command_host_coverage.py"),

    ('the flag parity check reads the method the route names, not just its name',
     "scripts/test_flag_command_parity.py",
     '    body = None if _meth is None else srcslice.method_source(\n'
     '        TelegramBot, _meth, label=f"telegram_bot.py: {cmd} → {_meth}")\n',
     '    body = _meth\n',
     "test_flag_command_parity.py"),

    # The parity check reads the method the route names: a store call
    # put in there is logic of its own. Since D7 nothing of a command
    # stands beside the route, so the method is the only place for it.
    ('Telegram /cooldown keeps no store logic of its own beside the core',
     "app/telegram_bot.py",
     '    def _cmd_cooldown(self, text, checker, scheduler, user_id, *, aim):\n'
     '        import container_flags\n',
     '    def _cmd_cooldown(self, text, checker, scheduler, user_id, *, aim):\n'
     '        if False:\n'
     '            self._store_for(host)\n'
     '        import container_flags\n',
     "test_flag_command_parity.py"),

    # D3: bare /restart, the lifecycle commands, /selfupdate, /hosts,
    # /restore and /backup are one call each into a `_cmd_*` method too.
    ('Telegram bare /restart restarts Docksentry, not a container',
     'app/telegram_bot.py',
     '        "restart": _word("_cmd_lifecycle", exact={"/restart": "_cmd_restart_self"}),\n',
     '        "restart": _word("_cmd_lifecycle", exact={"/restart": "_cmd_lifecycle"}),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /stop runs the lifecycle command, not the self-restart',
     'app/telegram_bot.py',
     '        "stop": _word("_cmd_lifecycle"),\n',
     '        "stop": _word("_cmd_restart_self"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram bare /selfupdate runs the self-update, not the self-restart',
     'app/telegram_bot.py',
     '        "selfupdate": _word("_cmd_selfupdate", arg="_cmd_selfupdate_to"),\n',
     '        "selfupdate": _word("_cmd_restart_self", arg="_cmd_selfupdate_to"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /selfupdate <version> keeps the version it was given',
     'app/telegram_bot.py',
     '        "selfupdate": _word("_cmd_selfupdate", arg="_cmd_selfupdate_to"),\n',
     '        "selfupdate": _word("_cmd_selfupdate", arg="_cmd_selfupdate"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /hosts runs its own command, not /restore',
     'app/telegram_bot.py',
     '        "hosts": _word("_cmd_hosts"),\n',
     '        "hosts": _word("_cmd_restore"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /restore runs its own command, not /hosts',
     'app/telegram_bot.py',
     '        "restore": _word("_cmd_restore"),\n',
     '        "restore": _word("_cmd_hosts"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /backup runs its own command, not /restore',
     'app/telegram_bot.py',
     '        "backup": _word("_cmd_backup"),\n',
     '        "backup": _word("_cmd_restore"),\n',
     'test_telegram_dispatch_matrix.py'),

    # The method's name contains "restart_self", so the reachability
    # check has to read the method, not the one-line branch.
    ('the bare-/restart reachability check reads the method the route names',
     "scripts/test_restart_self_reachable.py",
     '_body = (None if _meth is None else srcslice.method_source(\n'
     '    TelegramBot, _meth, label=f"telegram_bot.py: {_meth}"))\n',
     '_body = _meth\n',
     "test_restart_self_reachable.py"),

    ("…and that method is the one that restarts the bot",
     "app/telegram_bot.py",
     "        # a restart you cannot reach.\n"
     "        self.restart_self(checker)\n",
     "        # a restart you cannot reach.\n"
     "        pass\n",
     "test_restart_self_reachable.py"),

    # D4: /status (both forms), /changelog (both forms) and /updates are
    # methods. /status <arg> is the one branch that can hand over to
    # another: `/status @nas` names a host and no container, and the
    # overview runs with that host's targets. Since D7 that is the one
    # route that falls through, and the walk in _handle_message goes on.
    ('Telegram bare /status runs the overview, not /updates',
     'app/telegram_bot.py',
     '        "status": _word(_route("_cmd_status_overview", "status_targets"),\n',
     '        "status": _word(_route("_cmd_updates"),\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /status @host hands its targets to the overview",
     "app/telegram_bot.py",
     '            values = {"status_targets": status_targets, "chat_id": chat_id}\n',
     '            values = {"status_targets": None, "chat_id": chat_id}\n',
     "test_telegram_dispatch_matrix.py"),

    ("…which /status <arg> gives back for a host without a container",
     "app/telegram_bot.py",
     '            return "/status", status_targets\n',
     '            return "/status", None\n',
     "test_telegram_dispatch_matrix.py"),

    ("Telegram /status @host goes on to the overview",
     "app/telegram_bot.py",
     '            text, status_targets = out\n',
     '            status_targets = out[1]\n',
     "test_telegram_dispatch_matrix.py"),

    ('the /status fall-through walks on to the overview',
     'app/telegram_bot.py',
     '                        arg=_route("_cmd_status_arg", falls_through=True)),\n',
     '                        arg=_route("_cmd_status_arg", falls_through=False)),\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /status <name> answers once, no overview after it",
     "app/telegram_bot.py",
     '            if not falls_through or out is None:\n'
     '                return\n',
     '            if not falls_through:\n'
     '                return\n'
     '            out = out or ("/status", None)\n',
     "test_telegram_dispatch_matrix.py"),

    ('Telegram /changelog runs its own command, not /changelog <name>',
     'app/telegram_bot.py',
     '        "changelog": _word("_cmd_changelog", arg="_cmd_changelog_container"),\n',
     '        "changelog": _word("_cmd_changelog_container", arg="_cmd_changelog_container"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /changelog <name> runs its own command, not /changelog',
     'app/telegram_bot.py',
     '        "changelog": _word("_cmd_changelog", arg="_cmd_changelog_container"),\n',
     '        "changelog": _word("_cmd_changelog", arg="_cmd_changelog"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /updates runs its own command, not /changelog',
     'app/telegram_bot.py',
     '        "updates": _word("_cmd_updates"),\n',
     '        "updates": _word("_cmd_changelog"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /debug runs its own command, not /settings',
     'app/telegram_bot.py',
     '        "debug": _word("_cmd_debug"),\n',
     '        "debug": _word("_cmd_settings"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /maintenance runs its own command, not /debug',
     'app/telegram_bot.py',
     '        "maintenance": _word("_cmd_maintenance"),\n',
     '        "maintenance": _word("_cmd_debug"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /cleanup runs its own command, not /checkimages',
     'app/telegram_bot.py',
     '        "cleanup": _word("_cmd_cleanup"),\n',
     '        "cleanup": _word("_cmd_checkimages"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /checkimages runs its own command, not /cleanup',
     'app/telegram_bot.py',
     '        "checkimages": _word("_cmd_checkimages"),\n',
     '        "checkimages": _word("_cmd_cleanup"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /events runs its own command, not /history',
     'app/telegram_bot.py',
     '        "events": _word("_cmd_events"),\n',
     '        "events": _word("_cmd_history"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /lang runs its own command, not /settings',
     'app/telegram_bot.py',
     '        "lang": _word("_cmd_lang"),\n',
     '        "lang": _word("_cmd_settings"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /history runs its own command, not /events',
     'app/telegram_bot.py',
     '        "history": _word("_cmd_history"),\n',
     '        "history": _word("_cmd_events"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /testchannel runs its own command, not /events',
     'app/telegram_bot.py',
     '        "testchannel": _word("_cmd_testchannel"),\n',
     '        "testchannel": _word("_cmd_events"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /audit runs its own command, not /logs',
     'app/telegram_bot.py',
     '        "audit": _word("_cmd_audit"),\n',
     '        "audit": _word("_cmd_logs"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /groups <name> runs its own command, not /groups',
     'app/telegram_bot.py',
     '        "groups": _word("_cmd_groups", arg="_cmd_groups_arg"),\n',
     '        "groups": _word("_cmd_groups", arg="_cmd_groups"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /groups runs its own command, not /settings',
     'app/telegram_bot.py',
     '        "groups": _word("_cmd_groups", arg="_cmd_groups_arg"),\n',
     '        "groups": _word("_cmd_settings", arg="_cmd_groups_arg"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /settings runs its own command, not /debug',
     'app/telegram_bot.py',
     '        "settings": _word("_cmd_settings"),\n',
     '        "settings": _word("_cmd_debug"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /logs runs its own command, not /audit',
     'app/telegram_bot.py',
     '        "logs": _word("_cmd_logs"),\n',
     '        "logs": _word("_cmd_audit"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /help <command> runs its own command, not /help',
     'app/telegram_bot.py',
     '        "help": _word("_cmd_help", arg="_cmd_help_detail"),\n',
     '        "help": _word("_cmd_help", arg="_cmd_help"),\n',
     'test_telegram_dispatch_matrix.py'),

    # Since F6 (A56) the detail answers an empty argument with the
    # overview, so T2 sees the same text either way: the route is asked
    # in test_small_findings instead.
    ('Telegram /help runs its own command, not /help <command>',
     'app/telegram_bot.py',
     '        "help": _word("_cmd_help", arg="_cmd_help_detail"),\n',
     '        "help": _word("_cmd_help_detail", arg="_cmd_help_detail"),\n',
     'test_small_findings.py'),

    # D5: the branch is one line now; since D7 it is a route entry and
    # test_cleanup_shared reads the method it names — a loop put there
    # is seen.
    ('Telegram /cleanup keeps no per-host loop of its own',
     "app/telegram_bot.py",
     '    def _cmd_cleanup(self, text, checker, scheduler, user_id, *, aim):\n'
     '        import container_flags\n',
     '    def _cmd_cleanup(self, text, checker, scheduler, user_id, *, aim):\n'
     '        for host in []:\n'
     '            pass\n'
     '        import container_flags\n',
     "test_cleanup_shared.py"),

    ("Telegram /audit asks for an issue only about unknown fields",
     "app/telegram_bot.py",
     '        if report.unknown:\n            lines.append(self.t("audit_footer"))\n',
     '        if True:\n            lines.append(self.t("audit_footer"))\n',
     "test_gpu_recreate.py"),

    ("Telegram bare /audit audits us with the checker it was handed",
     "app/telegram_bot.py",
     "            self.send_message(self._self_audit_text(checker))\n",
     "            self.send_message(self._self_audit_text(None))\n",
     "test_selfcheck.py"),

    # D6: the check and update family as methods.
    ('Telegram /check --dry-run runs its own command, not /check',
     'app/telegram_bot.py',
     '        "check": _word("_cmd_check", arg="_cmd_check_arg", exact={"/check --dry-run": "_cmd_check_dry_run", "/check dry-run": "_cmd_check_dry_run"}),\n',
     '        "check": _word("_cmd_check", arg="_cmd_check_arg", exact={"/check --dry-run": "_cmd_check", "/check dry-run": "_cmd_check_dry_run"}),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /check <name> runs its own command, not /update <name>',
     'app/telegram_bot.py',
     '        "check": _word("_cmd_check", arg="_cmd_check_arg", exact={"/check --dry-run": "_cmd_check_dry_run", "/check dry-run": "_cmd_check_dry_run"}),\n',
     '        "check": _word("_cmd_check", arg="_cmd_update", exact={"/check --dry-run": "_cmd_check_dry_run", "/check dry-run": "_cmd_check_dry_run"}),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /update runs its own command, not /check <name>',
     'app/telegram_bot.py',
     '        "update": _word("_cmd_update"),\n',
     '        "update": _word("_cmd_check_arg"),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram bare /check runs its own command, not the dry run',
     'app/telegram_bot.py',
     '        "check": _word("_cmd_check", arg="_cmd_check_arg", exact={"/check --dry-run": "_cmd_check_dry_run", "/check dry-run": "_cmd_check_dry_run"}),\n',
     '        "check": _word("_cmd_check_dry_run", arg="_cmd_check_arg", exact={"/check --dry-run": "_cmd_check_dry_run", "/check dry-run": "_cmd_check_dry_run"}),\n',
     'test_telegram_dispatch_matrix.py'),

    ('Telegram /updateall runs its own command, not /update',
     'app/telegram_bot.py',
     '        "updateall": _word(_route("_cmd_updateall", "chat_id")),\n',
     '        "updateall": _word(_route("_cmd_update")),\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /updateall's Update all press carries the chat it was typed in",
     "app/telegram_bot.py",
     '            values = {"status_targets": status_targets, "chat_id": chat_id}\n',
     '            values = {"status_targets": status_targets, "chat_id": None}\n',
     "test_telegram_dispatch_matrix.py"),

    # D7: the procedures that read the elif chain ask the route table
    # now (scripts/tgroutes.py). Since D9 they ask the very lookup
    # `_handle_message` makes, `telegram_bot._text_route`; one of their
    # own would agree with itself whatever the dispatcher does.
    ("the tests' route lookup asks the lookup the dispatcher asks",
     'scripts/tgroutes.py',
     '        return lookup(table, text)[1]\n',
     '        return table[text.split()[0][1:]]["bare"]\n',
     'test_restart_self_reachable.py'),

    ('bare /restart is reachable without restoring something first',
     'app/telegram_bot.py',
     '        "restart": _word("_cmd_lifecycle", exact={"/restart": "_cmd_restart_self"}),\n',
     '        "restart": _word("_cmd_lifecycle", exact={}),\n',
     'test_backup_channels.py'),

    ('every declared Telegram command is answered by a route',
     'app/telegram_bot.py',
     '        "settings": _word("_cmd_settings"),\n',
     '',
     'test_channel_parity.py'),

    # The host-coverage audit drives every command declared with a host
    # reach through T2's world; the list is the declaration, so a
    # command dropped from it would drop out of the audit unseen.
    ("every command declared with a host reach is in the host-coverage "
     "audit",
     "app/commands.py",
     "                HOST_READ,),\n            targeting=\"read\"),\n"
     "    Command(\"lang\",",
     "                HOST_READ,),\n            targeting=\"none\"),\n"
     "    Command(\"lang\",",
     "test_command_host_coverage.py"),

    # D12: the dispatcher hands the aim only to the commands declared to
    # pick hosts, so a wrong declaration is a method called without its
    # hosts; the declaration is checked against the methods' signatures.
    ("a command declared as picking no host is not routed to one that "
     "needs its hosts",
     "app/commands.py",
     "                HOST_READ,),\n            targeting=\"read\"),\n"
     "    Command(\"lang\",",
     "                HOST_READ,),\n            targeting=\"none\"),\n"
     "    Command(\"lang\",",
     "test_target_resolution_shared.py"),

    ("Telegram /updateall @host updates what that host has pending",
     "app/telegram_bot.py",
     "            _names = {h.name for h in _targets}\n",
     "            _names = {self.hosts.local.name}\n",
     "test_command_host_coverage.py"),

    ("Telegram /unpin takes the pin off the host it names",
     "app/telegram_bot.py",
     'container_flags.FLAGS["unpin"], targets or [None],',
     'container_flags.FLAGS["unpin"], [None],',
     "test_command_host_coverage.py"),

    # The local halves of /groups and /unpin read local's own answer, not
    # just the absence of nas: a one-line wrong reply on local, or nas's
    # pin cleared behind an unpin aimed at local, turns them red.
    ("Telegram /groups @host answers with that host's group list",
     "app/telegram_bot.py",
     "                self.send_message(self._build_groups_list(self._store_for(host))\n",
     "                self.send_message(self.t(\"groups_not_found\", name=arg)\n",
     "test_command_host_coverage.py"),

    # With a group of its own on nas and on local, a list read from the
    # wrong host's store no longer looks like the right one.
    ("Telegram /groups @host reads that host's store, not local's",
     "app/telegram_bot.py",
     "                self.send_message(self._build_groups_list(self._store_for(host))\n",
     "                self.send_message(self._build_groups_list(self._store_for(None))\n",
     "test_command_host_coverage.py"),

    ("Telegram /groups lists each host from its own store",
     "app/telegram_bot.py",
     "        targets = aim.targets\n"
     "        for host in (targets or [None]):\n"
     "            self.send_message(self._build_groups_list(self._store_for(host))\n",
     "        targets = aim.targets\n"
     "        for host in (targets or [None]):\n"
     "            self.send_message(self._build_groups_list(self._store_for(None))\n",
     "test_command_host_coverage.py"),

    ("Telegram /unpin aimed at local answers with local's pin state",
     "app/telegram_bot.py",
     "        if not argv:\n"
     "            self.send_message(self.t(\"unpin_usage\") + hint)\n",
     "        if not argv or \"@nas\" not in text:\n"
     "            self.send_message(self.t(\"unpin_usage\") + hint)\n",
     "test_command_host_coverage.py"),

    ("Telegram /unpin aimed at local leaves another host's pin in place",
     "app/telegram_bot.py",
     "        self._emit(container_flags.apply_flag(\n"
     "            container_flags.FLAGS[\"unpin\"], targets or [None],",
     "        if \"@local\" in text:\n"
     "            self._store_for(\"nas\").unpin(argv[0])\n"
     "        self._emit(container_flags.apply_flag(\n"
     "            container_flags.FLAGS[\"unpin\"], targets or [None],",
     "test_command_host_coverage.py"),

    ("every language file carries the same keys as English",
     "app/lang/de.json",
     '"status_queued"',
     '"status_queued_BROKEN"',
     "test_lang_parity.py"),

    ("a cleanup grace of zero means none, not the default",
     "app/update_checker.py",
     "        grace = grace_hours(self.config.cleanup_grace_hours)",
     "        try:\n"
     "            grace = int(self.config.cleanup_grace_hours or 24)\n"
     "        except (ValueError, TypeError):\n"
     "            grace = 24",
     "test_cleanup_rules.py"),

    ("the cleanup preview counts against the configured grace",
     "app/update_checker.py",
     "        cutoff = datetime.now(timezone.utc) - timedelta(hours=grace)",
     "        cutoff = datetime.now(timezone.utc) - timedelta(hours=999)",
     "test_cleanup_rules.py"),

    ("a maintenance file of the wrong shape does not stop the updates",
     "app/maintenance.py",
     "    return data if isinstance(data, dict) else {}",
     "    return data",
     "test_maintenance_damage.py"),

    ("a typo in an environment variable does not kill the boot",
     "app/config.py",
     "            pull_timeout=_clamp_int(\n"
     "                _env(\"PULL_TIMEOUT\", \"1800\"),\n"
     "                *INT_RANGES[\"pull_timeout\"], 1800,\n"
     "                name=\"PULL_TIMEOUT\")",
     "            pull_timeout=int(_env(\"PULL_TIMEOUT\", \"1800\"))",
     "test_env_bounds.py"),

    ("…and the ranges the Settings form enforces hold for the environment too",
     "app/config.py",
     "            disk_warn_percent=_clamp_int(\n"
     "                _env(\"DISK_WARN_PERCENT\", \"85\"),\n"
     "                *INT_RANGES[\"disk_warn_percent\"], 85,\n"
     "                name=\"DISK_WARN_PERCENT\")",
     "            disk_warn_percent=int(_env(\"DISK_WARN_PERCENT\", \"85\"))",
     "test_env_bounds.py"),

    ("a damaged settings file is kept, not overwritten",
     "app/config.py",
     "            os.replace(self.settings_file, kept)",
     "            pass",
     "test_config_damage.py"),

    ("two quarantines in one second do not overwrite each other",
     "app/config.py",
     "        n = 1\n        while os.path.exists(kept):",
     "        n = 1\n        while False:",
     "test_config_damage.py"),

    ("a value cannot close the page's script block",
     "app/web_v2.py",
     '.replace("<", "\\\\u003c")',
     '.replace("<", "<")',
     "test_v2_output_safety.py"),

    ("an unknown language code is never rendered",
     "app/web_v2.py",
     "    lang = safe_language(lang)",
     "    pass",
     "test_v2_output_safety.py"),

    ("a stored link is checked before the V2 page gets it",
     "app/web_v2.py",
     '                "link": _link(links.get(name, "")),',
     '                "link": links.get(name, ""),',
     "test_v2_output_safety.py"),

    ("two writers cannot publish a mixture of their writes",
     "app/container_store.py",
     '    fd, tmp = tempfile.mkstemp(dir=d, prefix=os.path.basename(path) + ".",\n'
     '                               suffix=".tmp")',
     '    tmp = path + ".tmp"\n'
     "    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)",
     "test_store_concurrency.py"),

    ("a failed write removes its own temp file",
     "app/container_store.py",
     "        try:\n            os.unlink(tmp)\n        except OSError:\n            pass\n        raise",
     "        raise",
     "test_store_concurrency.py"),

    # Still unique per writer, so only the mode changes: a temp file
    # opened 0644 under umask 022, the way a plain open() makes it.
    ("a state file is owner-only from the moment it is written",
     "app/container_store.py",
     '    fd, tmp = tempfile.mkstemp(dir=d, prefix=os.path.basename(path) + ".",\n'
     '                               suffix=".tmp")',
     '    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"\n'
     "    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_EXCL, 0o644)",
     "test_state_file_modes.py"),
    # …and opened 0644 and tightened just before the rename: the mode
    # at the rename is right, the mode while it is written is not.
    ("…not only by the time it is renamed into place",
     "app/container_store.py",
     '    fd, tmp = tempfile.mkstemp(dir=d, prefix=os.path.basename(path) + ".",\n'
     '                               suffix=".tmp")\n'
     '    try:\n'
     '        with os.fdopen(fd, "w", encoding="utf-8") as f:\n'
     '            json.dump(data, f, **dump_kwargs)\n'
     '            f.flush()\n'
     '            os.fsync(f.fileno())\n'
     '        os.replace(tmp, path)\n',
     '    tmp = path + ".x.tmp"\n'
     '    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644)\n'
     '    try:\n'
     '        with os.fdopen(fd, "w", encoding="utf-8") as f:\n'
     '            json.dump(data, f, **dump_kwargs)\n'
     '            f.flush()\n'
     '            os.fsync(f.fileno())\n'
     '        os.chmod(tmp, 0o600)\n'
     '        os.replace(tmp, path)\n',
     "test_state_file_modes.py"),

    ("an unreadable pin list means protected, not unprotected",
     "app/container_store.py",
     "        readable, pinned = self._load_checked(self.pinned_file)\n"
     "        if not readable:\n            return True",
     "        readable, pinned = self._load_checked(self.pinned_file)\n"
     "        if not readable:\n            return False",
     "test_store_concurrency.py"),

    ("an unreadable ask-before-major list means ask",
     "app/container_store.py",
     "        readable, names = self._load_checked(self.ask_before_major_file)\n"
     "        if not readable:\n            return True",
     "        readable, names = self._load_checked(self.ask_before_major_file)\n"
     "        if not readable:\n            return False",
     "test_store_concurrency.py"),

    ("an unreadable protect-stop list means protected",
     "app/container_store.py",
     "        readable, names = self._load_checked(self.protect_stop_file)\n"
     "        if not readable:\n            return True",
     "        readable, names = self._load_checked(self.protect_stop_file)\n"
     "        if not readable:\n            return False",
     "test_store_concurrency.py"),

    ("a file that exists but will not parse is reported as unreadable",
     "app/container_store.py",
     '                print(f"Failed to read {path}: {e}")\n                return False, []',
     "                return True, []",
     "test_store_concurrency.py"),

    ("concurrent pins are serialised and none is lost",
     "app/container_store.py",
     "            with path_lock(target):\n                return fn(self, *args, **kwargs)",
     "            return fn(self, *args, **kwargs)",
     "test_store_concurrency.py"),

    ("the alert is logged before the channels are tried",
     "app/monitor.py",
     '        print(f"Monitor: {msg}")\n        try:\n'
     "            sent = self.bot.send_message(msg, auto=True)",
     "        try:\n            sent = self.bot.send_message(msg, auto=True)",
     "test_monitor.py"),

    ("the mail subject says which container and what happened",
     "app/notifiers/smtp.py",
     "        ok, why, msgid = self._attempt(_subject_for(text),",
     '        ok, why, msgid = self._attempt("Docksentry",',
     "test_smtp.py"),

    ("a mail the server took is not delivered a third time",
     "app/notify_retry.py",
     "            elif result is STOP:",
     "            elif False:",
     "test_smtp_resilience.py"),

    ("a connection that dies before the server says 'go ahead' is retried free",
     "app/notifiers/smtp.py",
     "                _data = getattr(server, \"data\", None)",
     '                handed["over"] = True\n                _data = getattr(server, "data", None)',
     "test_smtp_resilience.py"),

    ("a greylisting relay's 'come back later' is come back to",
     "app/notifiers/smtp.py",
     "        return TEMPORARY if 400 <= code <= 499 else PERMANENT",
     "        return PERMANENT",
     "test_smtp_resilience.py"),

    ("an outage during the TLS handshake holds the alert",
     "app/notifiers/smtp.py",
     "    if isinstance(err, (ssl.SSLEOFError, ssl.SSLZeroReturnError)):",
     "    if False:",
     "test_smtp_resilience.py"),

    ("a server that refuses outright is not asked again every 30s",
     "app/notifiers/smtp.py",
     "        if ok or why == PERMANENT:",
     "        if ok:",
     "test_smtp_resilience.py"),

    ("a stopped daemon is not reported as a permission problem",
     "app/hostcheck.py",
     '_REFUSED = ("permission denied", "access denied", "not permitted",',
     '_REFUSED = ("cannot connect to the docker daemon at unix",\n            "permission denied", "access denied", "not permitted",',
     "test_hostcheck.py"),

    # One entry for two promises: the same mutation against the same
    # procedure is one run, and two entries only counted it twice (F6).
    ("an ssh key refusal is not reported as a socket permission; who "
     "refused decides, not which scheme was typed",
     "app/hostcheck.py",
     "        elif _ssh_refused(why):",
     '        elif ep.startswith("ssh://"):',
     "test_hostcheck.py"),

    ("containers that finished mid-check do not condemn the host",
     "app/hostcheck.py",
     "        if every_one_gone:",
     "        if False:",
     "test_hostcheck.py"),

    ("a socket that refuses us blocks the host",
     "app/hostcheck.py",
     '    bad = {"scheme_bad", "unreachable", "needs_tls", "denied", '
     '"denied_ssh",',
     '    bad = {"scheme_bad", "unreachable", "needs_tls",',
     "test_hostcheck.py"),

    ("the phrase for 'not TLS' does not produce a TLS finding",
     "app/hostcheck.py",
     '_TLS_WORDS = ("client sent an http request to an https server",)',
     '_TLS_WORDS = ("client sent an http request to an https server",\n'
     '              "tls handshake")',
     "test_hostcheck.py"),

    ("a TLS port is named as one, not called unreachable",
     "app/hostcheck.py",
     '            out.append(("needs_tls", params))',
     '            out.append(("unreachable", params))',
     "test_hostcheck.py"),

    ("…and the port is asked rather than guessed from the words",
     "app/hostcheck.py",
     "                and (_tls_said or (probe_tls or speaks_tls)(ep))):",
     "                and (_tls_said)):",
     "test_hostcheck.py"),

    ("…and a refusal is not made to wait for a handshake",
     "app/hostcheck.py",
     "        if (ep.startswith(\"tcp://\") and not _refused(why)",
     "        if (ep.startswith(\"tcp://\")",
     "test_hostcheck.py"),

    ("/hosts check reaches the pre-flight in Telegram",
     "app/telegram_bot.py",
     "                self.send_message(self._hostcheck_text(_ep))",
     '                self.send_message("x")',
     "test_hostcheck.py"),

    ('…and the Discord option reaches it too',
     'app/discord_bot.py',
     '            return self._hostcheck_text(\n'
     '                readouts.hostcheck_target(self.hosts, _ep))\n',
     '            return "x"\n',
     'test_hostcheck.py'),
    ("EXCLUDE_CONTAINERS keeps a container out of every run",
     "app/update_checker.py",
     '            if name_matches(name, self.config.exclude_containers):',
     '            if False and name_matches(name, self.config.exclude_containers):',
     "test_container_scope.py"),
    ("a pinned container is never listed and never updated",
     "app/update_checker.py",
     '            if name in pinned:',
     '            if False and name in pinned:',
     "test_container_scope.py"),
    ("docksentry.pin on the container does the same",
     "app/update_checker.py",
     '            if self.label_bool(labels, "pin") is True:',
     '            if False and self.label_bool(labels, "pin") is True:',
     "test_container_scope.py"),
    ("docksentry.enable=false takes a container out of scope",
     "app/update_checker.py",
     '            if self.label_bool(labels, "enable") is False',
     '            if False and self.label_bool(labels, "enable") is False',
     "test_container_scope.py"),
    ("the update path never touches Docksentry's own container",
     "app/update_checker.py",
     "            if own_name and name == own_name and not include_self:",
     "            if False and own_name and name == own_name:",
     "test_container_scope.py"),
    ("quiet hours hold routine notifications back",
     "app/notifier.py",
     "    if is_quiet_now(config):\n        return True",
     "    if False:\n        return True",
     "test_quiet_enforcement.py"),

    ("…and the gate really asks about THIS config, not some other",
     "app/notifier.py",
     "    if is_quiet_now(config):",
     "    if is_quiet_now(None):",
     "test_quiet_enforcement.py"),

    # Since the Q15 review the gate is `notifier.suppressed(config)`, so
    # the Discord bot can ask it too; the notifier hands it its own.
    ("…and the notifier hands the gate its own config",
     "app/notifier.py",
     "        return suppressed(self.config)\n",
     "        return suppressed(None)\n",
     "test_quiet_enforcement.py"),

    ("…and so does the maintenance half of the same gate",
     "app/notifier.py",
     "        if _maint_active(config):",
     "        if _maint_active(None):",
     "test_quiet_enforcement.py"),

    ("podman is asked for its cgroup version in podman's own words",
     "app/update_checker.py",
     '            for fmt in ("{{.CgroupVersion}}", "{{.Host.CgroupsVersion}}"):',
     '            for fmt in ("{{.CgroupVersion}}",):',
     "test_cgroup_probe.py"),

    ("…and its leading v is not mistaken for a nonsense answer",
     "app/update_checker.py",
     '                out = (r.stdout or "").strip().lstrip("vV")',
     '                out = (r.stdout or "").strip()',
     "test_cgroup_probe.py"),

    ("a host that just booted still gets its first alert",
     "app/monitor.py",
     "            _last = self._last_sent.get((n, k))",
     "            _last = self._last_sent.get((n, k), 0)",
     "test_mass_stop.py"),

    ("…and so does a container that turns unhealthy right after boot",
     "app/monitor.py",
     "            last = self._last_sent.get(key)",
     "            last = self._last_sent.get(key, 0)",
     "test_boot_clock.py"),

    ("the first disk check runs on startup, however long the host has been up",
     "app/scheduler.py",
     "        last_disk_ts = None",
     "        last_disk_ts = 0.0",
     "test_boot_clock.py"),

    ("…and so does the first monitor pass",
     "app/scheduler.py",
     "        last_mon_ts = None",
     "        last_mon_ts = 0.0",
     "test_boot_clock.py"),

    ("a death right after boot still gets its memory picture taken",
     "app/event_watcher.py",
     '        self._recent_snap = (None, "")',
     '        self._recent_snap = (0.0, "")',
     "test_boot_clock.py"),

    ("a setting the range moves is reported, not silently rewritten",
     "app/config.py",
     "    got = max(lo, min(want, hi))\n    if got != want:",
     "    got = max(lo, min(want, hi))\n    if False:",
     "test_env_bounds.py"),

    ("…and the range the code enforces is the one the docs print",
     "docs/configuration.md",
     "before falling back to `docker kill` (1\u201386400).",
     "before falling back to `docker kill` (1\u20133600).",
     "test_env_bounds.py"),

    # A floor is a number too. `str(lo) in row` found the "1" of a new
    # floor inside the "100" of the old range, so this stayed green.
    ("\u2026including a floor, not only a ceiling",
     "docs/configuration.md",
     "exceeds this percentage (1\u2013100).",
     "exceeds this percentage (50\u2013100).",
     "test_env_bounds.py"),

    ("a missing container CLI is a skip, not a crash that hides every later check",
     "scripts/livefixture.py",
     "    try:\n        return subprocess.run([cli, \"info\"],\n                              capture_output=True).returncode == 0\n    except OSError:\n        return False",
     "    return subprocess.run([cli, \"info\"],\n                          capture_output=True).returncode == 0",
     "test_live_fixtures.py"),

    ("…and a window across midnight really is two intervals",
     "app/quiet_hours.py",
     "    # Wrap around midnight\n    return current >= start or current < end",
     "    # Wrap around midnight\n    return start <= current < end",
     "test_quiet_enforcement.py"),

    ("…but an urgent alert gets out of them anyway",
     "app/notifier.py",
     "        if not urgent and self._suppressed():",
     "        if self._suppressed():",
     "test_quiet_enforcement.py"),

    ("maintenance mode holds routine notifications back too",
     "app/notifier.py",
     "        if _maint_active(config):\n            return True",
     "        if False:\n            return True",
     "test_quiet_enforcement.py"),

    ("the SMTP password is never sent to an unverified server",
     "app/notifiers/smtp.py",
     "            ctx = ssl.create_default_context()",
     "            ctx = ssl._create_unverified_context()",
     "test_cron_dow.py"),

    ("a rate-limited alert is held, not thrown away",
     "app/notifiers/base.py",
     "TEMPORARY_STATUS = (408, 429, 502, 503, 504)",
     "TEMPORARY_STATUS = ()",
     "test_channel_backoff.py"),

    ("…and a refused one is not asked again every 30 seconds",
     "app/notifiers/base.py",
     "        return int(code) in TEMPORARY_STATUS",
     "        return True",
     "test_channel_backoff.py"),

    ("…and Telegram reads the same table, not only 429",
     "app/telegram_bot.py",
     "                temporary = retryable_status(e.code)",
     "                temporary = e.code == 429",
     "test_telegram_transient.py"),

    ("…while a burst of them does not fill the log one line per poll",
     "app/telegram_bot.py",
     "                if quiet_timeout and (self._is_timeout(e) or temporary):",
     "                if quiet_timeout and self._is_timeout(e):",
     "test_telegram_transient.py"),

    ("a held Telegram redelivery is one attempt, with no sleep on the scheduler thread",
     "app/telegram_bot.py",
     "        attempts = 1 if (quiet_timeout or once) else 3",
     "        attempts = 1 if quiet_timeout else 3",
     "test_telegram_transient.py"),

    ("…and the redelivery asks for exactly that",
     "app/telegram_bot.py",
     "            result = self.api_call(\"sendMessage\", data, timeout=timeout,\n"
     "                                   once=_held or once, answer=answer)",
     "            result = self.api_call(\"sendMessage\", data, timeout=timeout,\n"
     "                                   once=False, answer=answer)",
     "test_telegram_transient.py"),

    ("a 504 from Telegram is not retried inside the call",
     "app/telegram_bot.py",
     "                if temporary and e.code != 504 and attempt < attempts - 1:",
     "                if temporary and attempt < attempts - 1:",
     "test_telegram_transient.py"),

    ("…and the caller learns which status it was",
     "app/telegram_bot.py",
     "                        answer[\"code\"] = e.code",
     "                        pass",
     "test_telegram_transient.py"),

    ("…and a held message answered 504 again is not sent a third time",
     "app/telegram_bot.py",
     "        taken = (_held or _notice) and any(code == 504\n",
     "        taken = _notice and any(code == 504\n",
     "test_telegram_transient.py"),

    ("…which the retry queue is told as STOP, not as 'still down'",
     "app/telegram_bot.py",
     "            return notify_retry.STOP",
     "            return False",
     "test_telegram_transient.py"),

    ("a gateway's HTML error page is classified by its status",
     "app/telegram_bot.py",
     "                    if not temporary:",
     "                    if True:",
     "test_telegram_transient.py"),

    ("the poll summary does not call a status answer 'no answer'",
     "app/telegram_bot.py",
     "            if isinstance(exc, urllib.error.HTTPError):",
     "            if False:",
     "test_telegram_transient.py"),

    ("the send log does not call a status answer 'no answer from Telegram'",
     "app/telegram_bot.py",
     "                elif code:",
     "                elif False:",
     "test_telegram_transient.py"),

    ("a redelivered message does not blame the network",
     "app/notify_retry.py",
     "        return (f\"⏳ Delayed {_ago(now - held['at'])} — could not be \"",
     "        return (f\"⏳ Delayed {_ago(now - held['at'])} — no network, could not be \"",
     "test_telegram_transient.py"),

    ("the ssh hint is spoken in the reader's language",
     "app/hostdiag.py",
     "                return t(key, dir=ssh_dir)",
     "                return _EN[key].format(dir=ssh_dir)",
     "test_ssh_hint.py"),

    ("…and the scheduled check asks for it that way too",
     "app/scheduler.py",
     "            extra = hostdiag.hint(endpoint, err, t=self.bot.t)",
     "            extra = hostdiag.hint(endpoint, err)",
     "test_ssh_hint.py"),

    ("a container that is merely slow is not rolled back",
     "app/update_checker.py",
     '        return "starting", state, health',
     '        return "unhealthy", state, health',
     "test_health_outcomes.py"),

    ("…and a crash loop is not mistaken for a slow start",
     "app/update_checker.py",
     "            if restarts > baseline_restarts:",
     "            if False:",
     "test_health_outcomes.py"),

    ("docksentry.auto=false keeps a container manual under AUTO_UPDATE_ALL",
     "app/auto_select.py",
     "        if lab is not None:\n"
     "            return lab",
     "        if False:\n"
     "            return lab",
     "test_auto_label_rule.py"),

    ("a major version bump waits for confirmation",
     "app/update_engine.py",
     "            if auto and ask_this:",
     "            if False:",
     "test_debt_closers.py"),

    ("an image too fresh to trust is held back",
     "app/auto_select.py",
     "        if age is not None:",
     "        if False:",
     "test_debt_closers.py"),

    ("secrets are redacted before anything is written to the audit log",
     "app/audit.py",
     "        clean = redact(detail)",
     "        clean = detail",
     "test_audit.py"),

    ("an OOM kill is recognised as one",
     "app/monitor.py",
     '"oom": bool(state.get("OOMKilled"))',
     '"oom": False',
     "test_debt_closers.py"),

    ("a held notification is not kept past its usefulness",
     "app/notify_retry.py",
     "MAX_AGE_SECONDS = 900",
     "MAX_AGE_SECONDS = 999999",
     "test_notifier_retry.py"),

    ("only the registries named in the setting are treated as insecure",
     "app/update_checker.py",
     '            host, getattr(self.config, "insecure_registries", []))',
     "            host, [])",
     "test_debt_closers.py"),

    ("a failed pull stops the self-update before the swap",
     "app/selfupdate.py",
     "        ctx.send_message(msg)\n        return\n\n    # Check if image actually changed",
     "        ctx.send_message(msg)\n\n    # Check if image actually changed",
     "test_selfupdate_chain.py"),

    ("…and an identical image is not swapped onto itself",
     "app/selfupdate.py",
     "    if new_id == old_id:",
     "    if False:",
     "test_selfupdate_chain.py"),

    ("a hostile container name cannot reach the self-update shell",
     "app/selfupdate.py",
     "    qname = shlex.quote(name)",
     "    qname = name",
     "test_selfupdate_chain.py"),

    ("…and the boot report that names a failed recreate stays live",
     "app/main.py",
     '            if "rolling back" in _hcontent:',
     "            if False:",
     "test_selfupdate_chain.py"),

    ("…and `/selfupdate previous` finds the release below this one",
     "app/selfupdate.py",
     '    if target.lower() == "previous":',
     "    if False:",
     "test_selfupdate_chain.py"),

    ("the disk warning waits the documented twenty-three hours",
     "app/update_checker.py",
     "        if last_warn and (datetime.now() - last_warn) < timedelta(hours=23):",
     "        if last_warn and (datetime.now() - last_warn) < timedelta(hours=24):",
     "test_disk_warn_rules.py"),

    ("the batch really pauses between a group's containers",
     "app/update_engine.py",
     "                    _wait(wait_s, self)",
     "                    pass  # _wait(wait_s, self)",
     "test_group_rules.py"),

    ("a group member whose update raised still aborts the group",
     "app/update_engine.py",
     "                if cur_group:\n                    group_aborted.add(abort_key)",
     "                if False:\n                    group_aborted.add(abort_key)",
     "test_manual_update_gates.py"),

    ("a new password ends the old password's sessions",
     "app/web_ui.py",
     "                        sessions = self._sessions()\n"
     "                        if sessions is not None:\n"
     "                            sessions.clear()",
     "                        sessions = self._sessions()\n"
     "                        if False:\n"
     "                            sessions.clear()",
     "test_secret_handling.py"),

    ("settings.json is not left world-readable",
     "app/config.py",
     "            os.chmod(self.settings_file, 0o600)",
     "            pass  # os.chmod(self.settings_file, 0o600)",
     "test_secret_handling.py"),

    ("the settings page does not print the bot token",
     "app/web_ui.py",
     '            token_masked = f"{config.bot_token[:4]}...{config.bot_token[-4:]}" if len(config.bot_token) > 8 else "***"',
     "            token_masked = config.bot_token",
     "test_secret_handling.py"),

    ("cleanup only prunes images idle for the grace period",
     "app/update_checker.py",
     '                all=True, force=True, until=f"{grace}h", timeout=180)',
     "                all=True, force=True, timeout=180)",
     "test_cleanup_rules.py"),

    ("…and only deletes backups older than the retention window",
     "app/update_checker.py",
     "                if os.path.isdir(path) and os.path.getmtime(path) < cutoff:",
     "                if os.path.isdir(path):",
     "test_cleanup_rules.py"),

    ("…and a locally-built image is copied before it is pruned",
     "app/update_checker.py",
     "        if self.config.cleanup_backup_local_only:",
     "        if False:",
     "test_cleanup_rules.py"),

    ("…while an image that can be pulled again is not copied",
     "app/update_checker.py",
     "            if repo_digests:\n                continue",
     "            if False:\n                continue",
     "test_cleanup_rules.py"),

    ("a Web UI POST leaves a trace",
     "app/web_ui.py",
     "            self._audit_post(path)",
     "            pass  # self._audit_post(path)",
     "test_audit.py"),

    ("…and so does a Discord command",
     "app/discord_bot.py",
     '                audit.record("discord",',
     '                (lambda *a, **kw: None)(',
     "test_audit.py"),

    ("…and so does a Telegram button press",
     "app/telegram_bot.py",
     '                audit.record("telegram", user_id, f"button:{_btn}")',
     "                pass",
     "test_audit.py"),

    ("a Telegram command leaves a trace",
     "app/telegram_bot.py",
     "                    audit.record(\"telegram\", user_id, cmd,",
     "                    (lambda *a, **kw: None)(",
     "test_audit.py"),

    ("a token is recorded as a token, not as a person",
     "app/web_ui.py",
     '                return f"token:{token}", "api"',
     '                return "?", "web"',
     "test_audit.py"),

    ("the history page shows the trail",
     "app/web_ui.py",
     "            rows = audit.entries(100) if audit is not None else []",
     "            rows = []",
     "test_audit.py"),

    ("a logged value is a pointer, not a copy",
     "app/audit.py",
     "        elif len(text) > MAX_VALUE:",
     "        elif False:",
     "test_audit.py"),

    ("a server asking for an hour does not get it",
     "app/notifiers/base.py",
     "                wait = _ra.usable_wait(_retry_after(e), slept)",
     "                wait = _retry_after(e)",
     "test_channel_backoff.py"),

    ("…and the wait budget is for the send, not for each attempt",
     "app/retry_after.py",
     "    remaining = budget - float(already_slept or 0.0)",
     "    remaining = budget",
     "test_channel_backoff.py"),

    ("…and a negative Retry-After never reaches sleep()",
     "app/retry_after.py",
     "    if wait < 0:\n        return None",
     "    if False:\n        return None",
     "test_channel_backoff.py"),

    ("…and reads at most the cap, not the length the caller claims",
     "app/web_ui.py",
     "                raw = self.rfile.read(min(length, _cap + _envelope))",
     "                raw = self.rfile.read()",
     "test_backup_channels.py"),

    ("the Web door asks whether the file is a backup at all",
     "app/web_ui.py",
     '                if not isinstance(bundle, dict) or "schema_version" not in bundle:',
     "                if False:",
     "test_restore_parity.py"),

    # Since K4 the gate is `confirm.gate`; this is Telegram acting on it.
    ("only the person who dropped a bundle may restore it",
     "app/telegram_bot.py",
     "        if _verdict == confirm.NOT_YOURS:\n",
     "        if False:\n",
     "test_restore_parity.py"),

    # The deadline has no entry of its own, and that is deliberate.
    # `_sweep_restores()` (below) drops anything past the TTL before a
    # button is handled, and `_do_restore` keeps a second check for a
    # direct caller. Two guards covering each other means neither can
    # be removed on its own — good code, and an unfalsifiable ratchet
    # entry. The sweep is the one mutated.

    ("a refused press leaves the owner's buttons alone",
     "app/telegram_bot.py",
     '        _rtok = data.split(":", 1)[1]\n        _verdict, _rrec = confirm.gate(\n',
     '        if msg_id and chat_id:\n            self.remove_buttons(chat_id, msg_id)\n        _rtok = data.split(":", 1)[1]\n        _verdict, _rrec = confirm.gate(\n',
     "test_restore_parity.py"),

    ("…and cancelling one offer does not forget another",
     "app/telegram_bot.py",
     '        if _ctok:\n            _pend.pop(_ctok, None)',
     '        _pend.clear()',
     "test_restore_parity.py"),

    ("…and an expired offer is swept out of memory",
     "app/telegram_bot.py",
     '        self._sweep_restores()\n        data = callback.get("data", "")',
     '        data = callback.get("data", "")',
     "test_restore_parity.py"),

    ("the backup cap weighs the file, not the envelope around it",
     "app/web_ui.py",
     "                if len(body) > _cap:",
     "                if False and len(body) > _cap:",
     "test_backup_channels.py"),

    ("a body that is not a form is not read as one",
     "app/web_ui.py",
     '                if "application/x-www-form-urlencoded" in _ctype:',
     "                if True:",
     "test_audit.py"),

    # Since S3 two things hide them: the "apprise" hint and the shared
    # list of secret settings (which also counts an address with a
    # credential). Taking one away leaves the other, so the mutation
    # takes both.
    ("apprise URLs are a secret like their four neighbours",
     "app/audit.py",
     '        if (any(h in low for h in SECRET_HINTS)\n'
     '                or is_secret(key, text)):\n',
     '        if (any(h in low for h in SECRET_HINTS if h != "apprise")\n'
     '                or False):\n',
     "test_audit.py"),

    ("…and ssh refusing its own config is a refusal, not silence",
     "app/hostcheck.py",
     '            "permission or group", "insufficient privileges",',
     '            "permission or group", "insufficient privileges")\nX_UNUSED = (',
     "test_ssh_hint.py"),

    ("…and one that looked healthy before the wait ran out is accepted",
     "app/update_checker.py",
     "        if healthy_since is not None:\n"
     '            return "healthy", state, health',
     "        if False:\n"
     '            return "healthy", state, health',
     "test_health_outcomes.py"),

    ("a locally-built image is copied BEFORE the prune, not after",
     "app/update_checker.py",
     '        backup_msg = ""\n        if self.config.cleanup_backup_local_only:',
     '        backup_msg = ""\n        if False:',
     "test_cleanup_rules.py"),

    ("a major version bump is detected, not just acted on",
     "app/update_engine.py",
     "        return best_parsed[0] > cur[0], tag, best_tag",
     "        return False, tag, best_tag",
     "test_debt_closers.py"),

    ("a backup dropped on Discord has the same size ceiling",
     "app/discord_bot.py",
     "        if size > self.RESTORE_MAX_BYTES:",
     "        if False:",
     "test_restore_parity.py"),

    ("…and the same question of whether it is a backup at all",
     "app/discord_bot.py",
     '        if not isinstance(bundle, dict) or "schema_version" not in bundle:',
     "        if False:",
     "test_restore_parity.py"),

    ("a STOPped message is never logged as delivered",
     "app/notify_retry.py",
     "    def __bool__(self):\n        return False",
     "    def __bool__(self):\n        return True",
     "test_notifier_retry.py"),

    ("a host nobody measured is not called usable",
     "app/hostcheck.py",
     "    return bool(findings) and not any(kind in bad for kind, _p in findings)",
     "    return not any(kind in bad for kind, _p in findings)",
     "test_hostcheck.py"),

    ("a docker cli talking to podman is not reported as docker",
     "app/hostcheck.py",
     '        out.append(("engine", {"engine": "podman" if "podman" in low',
     '        out.append(("engine", {"engine": "docker" if "docker" in low',
     "test_hostcheck.py"),

    ("the pre-flight does not promise what it never tested",
     "app/lang/en.json",
     '"hostcheck_ready": "\u2022 Ready: `{endpoint}` can be read in full.',
     '"hostcheck_ready": "\u2022 Ready: `{endpoint}` is fully writable.',
     "test_hostcheck.py"),

    ("a capitalised or unknown SMTP_TLS never means plaintext",
     "app/notifiers/smtp.py",
     '        if _tls not in ("ssl", "starttls", "none"):',
     "        if False:",
     "test_cron_dow.py"),

    ("one message cannot make the retry queue grow past its cap",
     "app/notify_retry.py",
     "            while len(self._items) > self.max_items:\n                gone = self._items.pop(0)\n                dropped += 1",
     "            while False:\n                gone = self._items.pop(0)\n                dropped += 1",
     "test_notifier_retry.py"),

    ("a slow pre-flight does not stop the Telegram bot answering",
     "app/telegram_bot.py",
     "            threading.Thread(target=_probe, daemon=True).start()",
     "            _probe()",
     "test_hostcheck.py"),

    ("a failed update rolls back to the old container",
     "app/update_checker.py",
     "    def _rollback_to_old(self, name, old_name, expect_id=\"\",\n"
     "                         confirmed=True):\n",
     "    def _rollback_to_old(self, name, old_name, expect_id=\"\",\n"
     "                         confirmed=True):\n        return False  # MUTATION\n",
     "test_rollback.py"),

    ("…and never destroys the container when there is no backup",
     "app/update_checker.py",
     '        if not got:\n            self._debug(f"  Rollback: no {old_name} backup',
     '        if False:\n            self._debug(f"  Rollback: no {old_name} backup',
     "test_rollback.py"),

    ("…removing the broken one forcibly, so a wedged container cannot block it",
     "app/update_checker.py",
     "            self.backend.rm(name, force=True,",
     "            self.backend.rm(name, force=False,",
     "test_rollback.py"),

    ("…and a restored-but-not-started container is not called a success",
     "app/update_checker.py",
     "            return True\n        return self._runs(name)\n",
     "            return True\n        return True\n",
     "test_rollback.py"),

    ("the Web UI rejects a POST that did not come from its own page",
     "app/web_ui.py",
     "        def _check_csrf(self):\n",
     "        def _check_csrf(self):\n            return True  # MUTATION\n",
     "test_web_csrf.py"),

    ("…including one with no Origin and no Referer at all",
     "app/web_ui.py",
     "            source = origin or referer\n            if not source:\n                return False",
     "            source = origin or referer\n            if not source:\n                return True",
     "test_web_csrf.py"),

    ("…and the login form is checked too",
     "app/web_ui.py",
     '                if not self._check_csrf():\n                    return self._send_forbidden("CSRF check failed")\n'
     '                length = int(',
     "                if False:\n                    return self._send_forbidden(\"CSRF check failed\")\n"
     "                length = int(",
     "test_web_csrf.py"),

    ("a maintenance window holds an auto-update back",
     "app/auto_select.py",
     "    skipped_window = [u for u in auto_candidates\n"
     "                      if not is_window_open(_state_of(u)[1].get(u[\"name\"]))]",
     "    skipped_window = []",
     "test_update_window_enforcement.py"),

    ("…and its weekday list is not ignored",
     "app/update_window.py",
     "        if weekdays and current_wd not in weekdays:\n            return False",
     "        if False:\n            return False",
     "test_update_window_enforcement.py"),

    ("…and the small hours belong to the day the window opened on",
     "app/update_window.py",
     "            return not weekdays or yesterday_wd in weekdays",
     "            return not weekdays or current_wd in weekdays",
     "test_update_window_enforcement.py"),

    ("the Web UI asks for a password when one is set",
     "app/web_ui.py",
     "        def _check_auth(self):\n",
     "        def _check_auth(self):\n            return True  # MUTATION\n",
     "test_web_auth_gate.py"),

    ("…and reads it fresh, so setting one takes effect at once",
     "app/web_ui.py",
     '            current = getattr(config, "web_password", "") or ""\n            if not current:',
     '            current = ""\n            if not current:',
     "test_web_auth_gate.py"),

    ("the weekly report fires on its day and hour, not every tick",
     "app/weekly_report.py",
     "    if now.weekday() != target_wd:\n        return False",
     "    if False:\n        return False",
     "test_weekly_schedule.py"),

    ("…and only once a day",
     "app/weekly_report.py",
     "    if last == now.date().isoformat():\n        return False",
     "    if False:\n        return False",
     "test_weekly_schedule.py"),

    ("…and not at all when it is switched off",
     "app/weekly_report.py",
     '    if not getattr(config, "weekly_report_enabled", False):\n        return False',
     "    if False:\n        return False",
     "test_weekly_schedule.py"),

    ("a Web UI that stopped listening reports the container unhealthy",
     "app/healthcheck.py",
     "        if _check_web_ui(web_port):\n            sys.exit(0)",
     "        if True:\n            sys.exit(0)",
     "test_healthcheck_exit.py"),

    ("…and a webhook-only install is not reported unhealthy forever",
     "app/healthcheck.py",
     "    if headless_only:",
     "    if False:",
     "test_healthcheck_exit.py"),

    ("a --rm sidecar's config is read before it is stopped, not after",
     'app/update_checker.py',
     '        insp = self.backend.run(["inspect", name])\n        if insp.returncode != 0:\n            return False, self._t("upd_dep_inspect_failed")',
     '        self._stop_container(name)\n        insp = self.backend.run(["inspect", name])\n        if insp.returncode != 0:\n            return False, self._t("upd_dep_inspect_failed")',
     'test_netns_dependent_recreate.py'),

    ("the session cookie cannot be read by a script",
     "app/web_ui.py",
     'f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; "',
     'f"{SESSION_COOKIE}={token}; Path=/; SameSite=Lax; "',
     "test_web_login.py"),

    ("…and is not sent on a cross-site request",
     "app/web_ui.py",
     'f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; "',
     'f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; "',
     "test_web_login.py"),

    ("an API token is compared in constant time",
     "app/web_ui.py",
     "                if _hmac.compare_digest(webauth.utf8_bytes(token.strip()),\n"
     "                                        webauth.utf8_bytes(supplied)):\n",
     "                if token.strip() == supplied:\n",
     "test_metrics_api.py"),

    ("…and not by its prefix",
     "app/web_ui.py",
     "                if _hmac.compare_digest(webauth.utf8_bytes(token.strip()),\n"
     "                                        webauth.utf8_bytes(supplied)):\n",
     "                if supplied.startswith(token.strip()[:6]):\n",
     "test_metrics_api.py"),

    ("…as UTF-8 bytes: a token with an umlaut is refused, not a crash",
     "app/web_ui.py",
     "                if _hmac.compare_digest(webauth.utf8_bytes(token.strip()),\n"
     "                                        webauth.utf8_bytes(supplied)):\n",
     "                if _hmac.compare_digest(token.strip(), supplied):\n",
     "test_web_signin_bytes.py"),

    ("…and a right umlaut token in the Bearer header gets in, although "
     "the server reads header values as latin-1",
     "app/web_ui.py",
     '                    supplied = supplied.encode("latin-1").decode("utf-8")\n',
     "                    supplied = supplied\n",
     "test_web_signin_bytes.py"),

    ("…a Bearer value that is not UTF-8 stays as the server read it",
     "app/web_ui.py",
     '                    supplied = supplied.encode("latin-1").decode("utf-8")\n'
     "                except UnicodeError:\n"
     "                    pass\n",
     '                    supplied = supplied.encode("latin-1").decode("utf-8")\n'
     "                except UnicodeError:\n"
     '                    supplied = ""\n',
     "test_web_signin_bytes.py"),

    ("a Basic Auth password sent as latin-1 is read as latin-1, not "
     "refused and counted",
     "app/webauth.py",
     "    except UnicodeDecodeError:\n"
     '        return raw.decode("latin-1")\n',
     "    except UnicodeDecodeError:\n"
     '        return raw.decode("utf-8", "replace")\n',
     "test_web_signin_bytes.py"),

    ("…while Basic Auth credentials are read as UTF-8 first",
     "app/webauth.py",
     "    try:\n"
     '        return raw.decode("utf-8")\n',
     "    try:\n"
     '        return raw.decode("latin-1")\n',
     "test_web_signin_bytes.py"),

    ("Basic Auth sign-in decodes the credentials through basic_text",
     "app/web_ui.py",
     "                decoded = webauth.basic_text(auth[6:])\n",
     '                decoded = __import__("base64").b64decode(auth[6:]).decode()\n',
     "test_web_signin_bytes.py"),

    ("the audit log names a Basic Auth user through basic_text too",
     "app/web_ui.py",
     '                    user = webauth.basic_text(hdr[6:]).split(":", 1)[0]\n',
     '                    user = __import__("base64").b64decode(hdr[6:]).decode(\n'
     '                        "utf-8", "replace").split(":", 1)[0]\n',
     "test_web_signin_bytes.py"),

    ("the Basic Auth 401 asks the browser for UTF-8 (RFC 7617)",
     "app/web_ui.py",
     """                                 'Basic realm="Docksentry", charset="UTF-8"')\n""",
     """                                 'Basic realm="Docksentry"')\n""",
     "test_web_signin_bytes.py"),

    ("a compose recreate waits longer than the grace it grants",
     "app/update_checker.py",
     "        result = self.backend.run(up_cmd[1:], timeout=stop_grace + 120)",
     "        result = self.backend.run(up_cmd[1:], timeout=120)",
     "test_compose_recreate_budget.py"),

    ('a failed pull reports the end of what the tool said',
     'app/update_checker.py',
     '            msg = self._t("upd_compose_pull_failed", err=clip(result.stderr))',
     '            msg = self._t("upd_compose_pull_failed", err=result.stderr[:200])',
     'test_pull_failure_report.py'),

    ("…and the time a pull may take comes from the configuration",
     "app/update_checker.py",
     "        result = self.backend.run(pull_cmd[1:], timeout=pull_grace)",
     "        result = self.backend.run(pull_cmd[1:], timeout=1800)",
     "test_pull_failure_report.py"),

    ("…and still grants it",
     "app/update_checker.py",
     '                                 "--timeout", str(stop_grace), service]',
     "                                 service]",
     "test_compose_recreate_budget.py"),

    ("the bot forwards the policy question to the engine",
     "app/telegram_bot.py",
     "    def _policy_decision(self, *a, **k):\n        return self.engine._policy_decision(*a, **k)",
     "    def _policy_decision(self, *a, **k):\n        return None",
     "test_update_policy.py"),

    ("tapping the same update twice does not produce a bogus warning",
     "app/update_engine.py",
     "        if container_key in self.updating:\n"
     "            return (False,) + self._queue_answer(container_key, None)\n",
     "        if False:\n"
     "            return (False,) + self._queue_answer(container_key, None)\n",
     "test_update_queue_duplicate.py"),

    # Q7: the engine claims or queues; a connection only translates.
    ("a tap on a free lock claims it in the engine",
     "app/update_engine.py",
     '        if self.claim_update(keys=[container_key]):\n'
     '            return True, None, {}\n',
     '        if False:\n'
     '            return True, None, {}\n',
     "test_update_queue.py"),

    ("a request for several containers takes one claim, and queues nothing",
     "app/update_engine.py",
     '        if self.claim_update(keys=keys):\n'
     '            return True, []\n',
     '        if False:\n'
     '            return True, []\n',
     "test_update_queue.py"),

    ("a batch goes on the queue whole or not at all",
     "app/update_engine.py",
     "            if len(self._update_queue) + len(new) > self.UPDATE_QUEUE_MAX:\n",
     "            if False:\n",
     "test_update_queue.py"),

    ("…and one that fits exactly goes in",
     "app/update_engine.py",
     "            if len(self._update_queue) + len(new) > self.UPDATE_QUEUE_MAX:\n",
     "            if len(self._update_queue) + len(new) >= self.UPDATE_QUEUE_MAX:\n",
     "test_update_queue.py"),

    ("…in the order it was asked for",
     "app/update_engine.py",
     "                self._update_queue.append(k)\n",
     "                self._update_queue.insert(0, k)\n",
     "test_update_queue.py"),

    ("…and each key of it knows since when it waits",
     "app/update_engine.py",
     "                self._queued_at[k] = now\n",
     "                pass\n",
     "test_update_queue.py"),

    ("…and the container being updated is not queued behind itself",
     "app/update_engine.py",
     "        running = self.updating\n",
     "        running = {}\n",
     "test_update_queue.py"),

    ("…and a batch that does not fit is answered as a whole",
     "app/update_engine.py",
     "        if -1 in positions.values():\n",
     "        if False:\n",
     "test_update_queue.py"),

    ("'already queued' hands over raw seconds, not a rendered time",
     "app/update_engine.py",
     '                "since_seconds": waited if waited is not None else 0}\n',
     '                "since_seconds": 0}\n',
     "test_update_queue.py"),

    ("every busy answer carries what its sentence needs",
     "app/update_engine.py",
     '            return "update_queue_full", {"max": self.UPDATE_QUEUE_MAX}\n',
     '            return "update_queue_full", {}\n',
     "test_reply_params.py"),

    ("Telegram's tap asks the engine instead of deciding itself",
     "app/telegram_bot.py",
     "        claimed, busy, params = self.engine.claim_or_queue(container_key)\n",
     "        claimed, busy, params = (self.engine.claim_update(), \"update_queued\", {\"pos\": 1})\n",
     "test_update_queue.py"),

    ("…renders how long an entry has waited",
     "app/telegram_bot.py",
     '            kw["since"] = _ago(kw.pop("since_seconds"))\n',
     '            kw["since"] = kw.pop("since_seconds")\n',
     "test_update_queue.py"),

    ("…and names the container, host included",
     "app/telegram_bot.py",
     "        return self.t(key, name=name, **kw)\n",
     "        return self.t(key, **kw)\n",
     "test_update_queue.py"),

    ("the lock-site list sees a claim through claim_or_queue",
     "scripts/test_update_lock_sites.py",
     "                    elif c in DOOR_QUEUE:\n",
     "                    elif False:\n",
     "test_update_lock_sites.py"),

    ("…and a batch feeding the queue",
     "scripts/test_update_lock_sites.py",
     'QUEUE_FEEDERS = ("enqueue_update", "enqueue_updates")\n',
     'QUEUE_FEEDERS = ("enqueue_update",)\n',
     "test_update_lock_sites.py"),

    # The single update's body is the engine's run_keys since Q11a;
    # Telegram keeps the sentences.
    ("…which needs the single-update path to say what it is doing",
     "app/update_engine.py",
     "                self.mark_updating(key, target.get(\"new_version\") or \"\")\n",
     "                pass  # MUTATION: nothing says what is running\n",
     "test_update_queue_duplicate.py"),

    # The engine's drainer says it for a queued key since Q13.
    ('…and finished work is not called a mistake',
     'app/update_engine.py',
     '            return self._t("update_already_done", name=self._key_label(key))\n'
     '        return self._t("update_queue_skipped_not_listed",\n',
     '            return self._t("container_not_in_list", name=self._key_label(key))\n'
     '        return self._t("update_queue_skipped_not_listed",\n',
     'test_update_queue_duplicate.py'),

    # Q11a: run_keys runs the single update; Telegram says how it went.
    # Each of these goes red in test_single_update_report, which drives
    # the real tap and drain with a recording notifier and Broadcast.
    # Since Q11c the card for the other channels is the batch's, through
    # the broadcast seam; Telegram's own renderer only says the line.
    ("a single update is reported to the other channels",
     "app/update_engine.py",
     "                if not getattr(msg, \"reported\", False):\n                    _report_result(self, u[\"name\"], u[\"image\"], success, msg,\n                                   u.get(\"source_url\", \"\"))\n                if on_result is not None:\n",
     "                if on_result is not None:\n",
     "test_single_update_report.py"),

    ("…and Telegram does not send that card a second time",
     "app/telegram_bot.py",
     '            lambda key, **kw: self.t(key, **kw), self._display_name))\n',
     '            lambda key, **kw: self.t(key, **kw), self._display_name))\n'
     '        if self.notifier:\n'
     '            self.notifier.send_update_result(target["name"], target.get("image", "?"), success, msg)\n',
     "test_single_update_report.py"),

    ("…and said on Telegram",
     "app/telegram_bot.py",
     '        self.send_message(result_render.telegram(\n'
     '            update_result.of_update(target, success, msg),\n'
     '            lambda key, **kw: self.t(key, **kw), self._display_name))\n',
     "        pass  # MUTATION: no result line\n",
     "test_single_update_report.py"),

    ("…each of them once, not twice",
     "app/update_engine.py",
     "                    if report is not None:\n                        report(key, entry, success, msg)\n",
     "                    if report is not None:\n                        report(key, entry, success, msg)\n                        report(key, entry, success, msg)\n",
     "test_single_update_report.py"),

    ("…an update that raises is reported, as a failure",
     "app/update_engine.py",
     "                if on_result is not None:\n                    on_result(u, False, _words)\n",
     "                pass  # MUTATION: a crash goes unreported\n",
     "test_single_update_report.py"),

    ("…and the report does not wait for the pending file to be rewritten",
     "app/update_engine.py",
     "                lines, _n, _m = self._process_update_batch(\n",
     "                _pending.write(pending_file, [u for u in updates if _pending.key_of(u) != (host_name, name)])\n                lines, _n, _m = self._process_update_batch(\n",
     "test_single_update_report.py"),

    # Q11c review: a host that stops answering, and a link lookup that
    # raises, on the single update.
    ("A netns snapshot that raises is that container's failure, not the batch's",
     'app/update_engine.py',
     '                snapshot_failed[(_host_of(u), u["name"])] = e\n'
     '                from container_flags import host_lost\n',
     '                raise  # MUTATION: the snapshot takes the batch with it\n',
     'test_single_update_report.py'),

    ("…and only when asked: without it the batch raises, as it always has",
     "app/update_engine.py",
     "                if not snapshot_fails_entry:\n                    raise\n",
     "                if False:  # MUTATION: every caller gets the guard\n                    raise\n",
     "test_single_update_report.py"),

    ("…on the single update, which asks the batch for it",
     "app/update_engine.py",
     "                    proactive_cleanup=False, snapshot_fails_entry=True,\n                    held=held)\n",
     "                    proactive_cleanup=False,\n                    held=held)\n",
     "test_single_update_report.py"),

    ('…and nothing is recreated after it',
     'app/update_engine.py',
     '                    raise snapshot_failed[(u_host, u["name"])]\n',
     "                    pass  # MUTATION: runs without the owner's name\n",
     'test_dead_host_everywhere.py'),

    ("A single update looks up its link first",
     "app/update_engine.py",
     "                entry = dict(target)\n                try:\n                    enrich([entry])\n",
     "                entry = dict(target)\n                try:\n                    pass  # MUTATION: no lookup before the mark\n",
     "test_single_update_report.py"),

    # Q11c follow-up: what goes wrong after a good recreate, or in the
    # link lookup, is not the update's failure.
    ("…and a lookup that raises is logged, the key runs without a link",
     "app/update_engine.py",
     '                except Exception as e:              # noqa: BLE001\n'
     '                    print(f"Link lookup for {key} failed, updating "\n',
     '                except Exception as e:              # noqa: BLE001\n'
     '                    raise  # MUTATION: the lookup ends the call\n'
     '                    print(f"Link lookup for {key} failed, updating "\n',
     "test_single_update_report.py"),

    ("A head's health check that raises leaves its ✅ alone and the "
     "dependents are fixed anyway",
     "app/update_engine.py",
     "        try:\n"
     "            outcome, _, _ = checker._wait_healthy(head_name, max_wait)\n"
     "        except Exception as e:                      # noqa: BLE001\n",
     "        try:\n"
     "            outcome, _, _ = checker._wait_healthy(head_name, max_wait)\n"
     "        except ImportError as e:  # MUTATION: the raise reaches the batch\n",
     "test_single_update_report.py"),

    ("A dependent whose fix raises anything is that dependent's failure, "
     "not the head's",
     "app/update_engine.py",
     "            except Exception as e:                  # noqa: BLE001\n"
     "                # Any exception, not only a subprocess one: a missing CLI\n",
     "            except OSError as e:  # MUTATION: only some of them\n"
     "                # Any exception, not only a subprocess one: a missing CLI\n",
     "test_single_update_report.py"),

    ("'Updating …' is said before the single update runs, not after it",
     'app/update_engine.py',
     '                if starting is not None:\n                    starting(key, target)\n                self._wait_after_last_recreate(host_name, name)\n                # Through the shared batch (Q11c), so a tap gets what\n                # "Update all" gives the same container: the netns\n                # snapshot, the ENOSPC cleanup, the group head\'s cascade\n                # and the report to the other channels. The link is on\n                # `entry` already, so the batch looks up none. A netns\n                # snapshot that raises is that container\'s failure there.\n                outcome = []\n\n                def on_result(u, success, msg, key=key, entry=entry):\n                    outcome.append((success, msg))\n                    if report is not None:\n                        report(key, entry, success, msg)\n                # What the batch raises outside its per-container guard\n                # (a report that raised twice) ends the call, and the\n                # entry stays in the file.\n                held = {}\n                lines, _n, _m = self._process_update_batch(\n                    [entry], ck, auto=False, enrich=lambda us: None,\n                    checker_of=lambda u, ck=ck: ck,\n                    on_result=on_result, marks=False,\n                    proactive_cleanup=False, snapshot_fails_entry=True,\n                    held=held)\n',
     '                self._wait_after_last_recreate(host_name, name)\n                # Through the shared batch (Q11c), so a tap gets what\n                # "Update all" gives the same container: the netns\n                # snapshot, the ENOSPC cleanup, the group head\'s cascade\n                # and the report to the other channels. The link is on\n                # `entry` already, so the batch looks up none. A netns\n                # snapshot that raises is that container\'s failure there.\n                outcome = []\n\n                def on_result(u, success, msg, key=key, entry=entry):\n                    outcome.append((success, msg))\n                    if report is not None:\n                        report(key, entry, success, msg)\n                # What the batch raises outside its per-container guard\n                # (a report that raised twice) ends the call, and the\n                # entry stays in the file.\n                held = {}\n                lines, _n, _m = self._process_update_batch(\n                    [entry], ck, auto=False, enrich=lambda us: None,\n                    checker_of=lambda u, ck=ck: ck,\n                    on_result=on_result, marks=False,\n                    proactive_cleanup=False, snapshot_fails_entry=True,\n                    held=held)\n                if starting is not None:\n                    starting(key, target)\n',
     'test_single_update_report.py'),

    ("a failed single update names the group it takes out of the queue",
     "app/update_engine.py",
     "                last_group = None if success else group_of(key)\n",
     "                last_group = None\n",
     "test_single_update_report.py"),

    # Q11c: the single update runs through the shared batch. Each of
    # these was applied by hand and went red without a traceback.
    ('a queued container waits the cooldown of the one that ran before it',
     'app/update_engine.py',
     '        cooldown = host_store(self, l_host).get_cooldown(l_name) or 0\n',
     '        cooldown = 0\n',
     'test_telegram_callback_matrix.py'),

    ("…and a queued group-mate waits the group's pause after it",
     'app/update_engine.py',
     '                pause = int(g.get("wait_seconds", 0) or 0)\n',
     '                pause = 0\n',
     'test_telegram_callback_matrix.py'),

    ('…counted from when that recreate finished, not waited again',
     'app/update_engine.py',
     '        elapsed = _now(self) - at\n',
     '        elapsed = 0\n',
     'test_single_update_report.py'),

    ('…because the batch remembers its last recreate past its end',
     'app/update_engine.py',
     '            recreated[u_host] = (u_host, cur_group, u["name"], _now(self))\n',
     '            pass\n',
     'test_telegram_callback_matrix.py'),

    ('…and the waiting container counts as in flight while it waits',
     'app/update_engine.py',
     '                self.mark_updating(key, target.get("new_version") or "")\n                # Said before the wait, not after: a cooldown can be\n                # minutes, and the chat would show nothing but the toast\n                # until it was over (Q11c review). The Web UI\'s badge\n                # already says "updating" from the mark above.\n                if starting is not None:\n                    starting(key, target)\n                self._wait_after_last_recreate(host_name, name)\n',
     '                # Said before the wait, not after: a cooldown can be\n                # minutes, and the chat would show nothing but the toast\n                # until it was over (Q11c review). The Web UI\'s badge\n                # already says "updating" from the mark above.\n                if starting is not None:\n                    starting(key, target)\n                self._wait_after_last_recreate(host_name, name)\n                self.mark_updating(key, target.get("new_version") or "")\n',
     'test_single_update_report.py'),

    ('a single update runs on the checker its caller hands it, remote too',
     'app/update_engine.py',
     '                    checker_of=lambda u, ck=ck: ck,\n',
     '                    checker_of=None,\n',
     'test_single_update_report.py'),

    ('…and a key nobody can reach runs nothing and stays pending',
     'app/update_engine.py',
     '                if ck is None:\n',
     '                if False:\n',
     'test_single_update_report.py'),

    ("the single update keeps its in-flight mark through 'all done'",
     'app/update_engine.py',
     '                    on_result=on_result, marks=False,\n',
     '                    on_result=on_result, marks=True,\n',
     'test_single_update_report.py'),

    ('…because the batch leaves the mark alone when told to',
     'app/update_engine.py',
     '                finally:\n                    if marks:\n                        self.clear_updating(_u_key)\n',
     '                finally:\n                    self.clear_updating(_u_key)\n',
     'test_single_update_report.py'),

    ('the batch hands each result to its caller',
     'app/update_engine.py',
     '                if on_result is not None:\n                    on_result(u, success, msg)\n',
     '                pass  # MUTATION: no result handed on\n',
     'test_single_update_report.py'),

    # Q11c review: each applied by hand and red without a traceback.
    ("a single update does not run the batch's proactive disk prune",
     'app/update_engine.py',
     '                    proactive_cleanup=False, snapshot_fails_entry=True,\n                    held=held)\n',
     '                    proactive_cleanup=True, snapshot_fails_entry=True,\n                    held=held)\n',
     'test_single_update_report.py'),

    ('…because the batch leaves that prune out when told to',
     'app/update_engine.py',
     '                    elif (proactive_cleanup\n',
     '                    elif (True\n',
     'test_single_update_report.py'),

    ("…and 'Updating' is said before the wait for the last recreate",
     'app/update_engine.py',
     '                if starting is not None:\n                    starting(key, target)\n                self._wait_after_last_recreate(host_name, name)\n',
     '                self._wait_after_last_recreate(host_name, name)\n                if starting is not None:\n                    starting(key, target)\n',
     'test_single_update_report.py'),

    ('a recreate on another host owes nothing: no group pause for its member of the same group id, no cooldown (P1)',
     'app/update_engine.py',
     '        last = (getattr(self, "_last_recreate", None) or {}).get(host_name)\n',
     '        last = next(iter((getattr(self, "_last_recreate", None) or {}).values()), None)\n',
     'test_single_update_report.py'),

    ("a group head's cascade after a tap is said on Telegram",
     'app/telegram_bot.py',
     '                note=lambda key, line: self.send_message(line),\n',
     '                note=None,\n',
     'test_single_update_report.py'),

    ('…handed on by run_keys',
     'app/update_engine.py',
     '                            note(key, line)\n',
     '                            pass\n',
     'test_telegram_callback_matrix.py'),

    ('…without the result line a second time',
     'app/update_engine.py',
     '                        if line not in said and getattr(getattr(\n',
     '                        if True or getattr(getattr(\n',
     'test_single_update_report.py'),

    ("Telegram's drain finds a queued container's group",
     'app/telegram_bot.py',
     '            return gid or None\n',
     '            return None\n',
     'test_single_update_report.py'),

    ("the single update stops saying a container is in flight once done",
     "app/update_engine.py",
     "            finally:\n                self.clear_updating(key)\n",
     "            finally:\n                pass\n",
     "test_update_queue_duplicate.py"),

    # Since 11d1e45 the "all done" line goes through done(); these two
    # hold run_keys' all_done answer, which Q11b/Q11c/Q13 may read.
    ("run_keys answers all_done after the call that took the last entry",
     "app/update_engine.py",
     "        return results, (written and not updates)\n",
     "        return results, False\n",
     "test_single_update_report.py"),

    ("…and not all_done while another entry is still pending",
     "app/update_engine.py",
     "        return results, (written and not updates)\n",
     "        return results, written\n",
     "test_single_update_report.py"),

    ("Telegram hands the engine the tapped key's own checker",
     "app/telegram_bot.py",
     "                checker_for=lambda key: checker,\n",
     "                checker_for=lambda key: (self.hosts.local.checker\n"
     "                                         if self.hosts else checker),\n",
     "test_telegram_callback_matrix.py"),

    ("…and its own link lookup, so the result line carries the link",
     "app/telegram_bot.py",
     "                enrich=self._enrich_with_source_url,\n",
     "                enrich=lambda updates: None,\n",
     "test_telegram_callback_matrix.py"),

    # Q11a review: "all done" goes out while the tapped container still
    # counts as in flight, so a second tap during it is "the same one"
    # instead of a queued job the drain then calls already updated.
    ("'all done' is said while the tapped container is still in flight",
     "app/telegram_bot.py",
     '                done=lambda: self.send_message(self.t("update_all_done")),\n',
     '                done=lambda: (self.engine.clear_updating(container_key),\n                              self.send_message(self.t("update_all_done"))),\n',
     "test_single_update_report.py"),

    ("…because run_keys calls done before the mark goes",
     "app/update_engine.py",
     "                    done()\n            finally:\n",
     "                    self.clear_updating(key)\n                    done()\n            finally:\n",
     "test_single_update_report.py"),

    ("…and only once the file is empty",
     "app/update_engine.py",
     "                if not updates and done is not None:\n",
     "                if done is not None:\n",
     "test_single_update_report.py"),

    # Q11b: a tapped or queued key whose host has left the registry is
    # refused in run_keys instead of running on the local checker.
    ("a pending key whose host left the registry is refused, not run locally",
     "app/update_engine.py",
     "                if not self._manages_host(host_name):\n",
     "                if False:\n",
     "test_telegram_callback_matrix.py"),

    ("…a queued one too, when the drain comes to it",
     "app/update_engine.py",
     "                if not self._manages_host(host_name):\n",
     "                if False:\n",
     "test_single_update_report.py"),

    ("…and without any registry every host but the local one is unknown",
     "app/update_engine.py",
     "        if name in (None, \"\", LOCAL_HOST):\n            return True\n",
     "        if name in (None, \"\", LOCAL_HOST) or not self.hosts:\n            return True\n",
     "test_telegram_callback_matrix.py"),

    ("…while the local host is always known, registry or not",
     "app/update_engine.py",
     "        if name in (None, \"\", LOCAL_HOST):\n            return True\n",
     "        if name in (None, \"\"):\n            return True\n",
     "test_telegram_callback_matrix.py"),

    ("…the refused entry stays in the pending file",
     "app/update_engine.py",
     "                    # that is not pending still answers \"not pending\".\n                    results.append((key, None, None, \"host_unknown\", None))\n",
     "                    # that is not pending still answers \"not pending\".\n                    _pending.write(pending_file, [u for u in updates if u is not target])\n                    results.append((key, None, None, \"host_unknown\", None))\n",
     "test_telegram_callback_matrix.py"),

    ("…and a key that is not pending still says so, whatever its host",
     "app/update_engine.py",
     "                        why = \"not_pending\"\n",
     "                        why = (\"not_pending\" if self._manages_host(host_name)\n"
     "                               else \"host_unknown\")\n",
     "test_telegram_callback_matrix.py"),

    ("Telegram answers the refusal with the unknown-host sentence",
     "app/telegram_bot.py",
     "        if why == \"host_unknown\":\n",
     "        if False:\n",
     "test_telegram_callback_matrix.py"),

    ("a confirm_major key for a host the registry does not know is refused",
     "app/telegram_bot.py",
     '        if not self.engine._manages_host(host_name):\n            self.send_message(self._unknown_host_text(host_name))\n            return\n        host = self._host_by_name(host_name)\n',
     '        host = self._host_by_name(host_name)\n',
     "test_telegram_callback_matrix.py"),

    ("…with the unknown-host sentence",
     "app/telegram_bot.py",
     '            self.send_message(self._unknown_host_text(host_name))\n            return\n        host = self._host_by_name(host_name)\n',
     '            self.send_message(self.t("major_none_pending", name=name))\n            return\n        host = self._host_by_name(host_name)\n',
     "test_telegram_callback_matrix.py"),

    ("…before the deferred majors are looked up",
     "app/telegram_bot.py",
     "        if not self.engine._manages_host(host_name):\n            self.send_message(self._unknown_host_text(host_name))\n            return\n"
     "        host = self._host_by_name(host_name)\n        checker = self._checker_for(host, checker)\n        store = self._store_for(host_name)\n        pending = store.get_pending_major().get(name)\n        if not pending:\n            self.send_message(self.t(\"major_none_pending\", name=name))\n            return\n",
     "        host = self._host_by_name(host_name)\n        checker = self._checker_for(host, checker)\n        store = self._store_for(host_name)\n        pending = store.get_pending_major().get(name)\n        if not pending:\n            self.send_message(self.t(\"major_none_pending\", name=name))\n            return\n"
     "        if not self.engine._manages_host(host_name):\n            self.send_message(self._unknown_host_text(host_name))\n            return\n",
     "test_telegram_callback_matrix.py"),

    ("a reject_major key for a host the registry does not know is refused",
     "app/telegram_bot.py",
     '        if not self.engine._manages_host(host_name):\n            self.send_message(self._unknown_host_text(host_name))\n            return\n        self._store_for(host_name).remove_pending_major(name)\n',
     '        self._store_for(host_name).remove_pending_major(name)\n',
     "test_telegram_callback_matrix.py"),

    ("…with the unknown-host sentence, not 'skipped'",
     "app/telegram_bot.py",
     '            self.send_message(self._unknown_host_text(host_name))\n            return\n        self._store_for(host_name).remove_pending_major(name)\n',
     '            self.send_message(self.t("major_skipped", name=name, tag=self._entry_host_tag({"host": host_name})))\n            return\n        self._store_for(host_name).remove_pending_major(name)\n',
     "test_telegram_callback_matrix.py"),

    ("…before the deferred major is dropped from a store",
     "app/telegram_bot.py",
     '        if not self.engine._manages_host(host_name):\n            self.send_message(self._unknown_host_text(host_name))\n            return\n        self._store_for(host_name).remove_pending_major(name)\n',
     '        self._store_for(host_name).remove_pending_major(name)\n        if not self.engine._manages_host(host_name):\n            self.send_message(self._unknown_host_text(host_name))\n            return\n',
     "test_telegram_callback_matrix.py"),

    ("a server that answers after the body is believed over a guess",
     "app/notifiers/smtp.py",
     "    code = _smtp_code(err)\n    if code is not None:\n        return TEMPORARY if 400 <= code <= 499 else PERMANENT\n    if taken:",
     "    if taken:\n        return TAKEN\n    code = _smtp_code(err)\n    if code is not None:\n        return TEMPORARY if 400 <= code <= 499 else PERMANENT\n    if taken:",
     "test_smtp_resilience.py"),

    ("…and mixed recipient codes follow the recoverable one",
     "app/notifiers/smtp.py",
     "            return min(codes)",
     "            return max(codes)",
     "test_smtp_resilience.py"),

    ("…and a daemon refusal over ssh is still the socket's",
     "app/hostcheck.py",
     '    if "docker daemon socket" in low or "unix://" in low:\n        return False            # the far side\'s socket, over ssh\n    return any(k in low for k in _SSH_REFUSED)',
     "    return True",
     "test_hostcheck.py"),

    ("a very long endpoint does not split the two chats",
     "app/telegram_bot.py",
     "        endpoint = hostcheck.short_endpoint(endpoint)",
     "        endpoint = endpoint",
     "test_hostcheck.py"),

    ("an empty SMTP_TLS means STARTTLS, as it does everywhere else",
     "app/notifiers/smtp.py",
     '        _tls = (c.smtp_tls or "").strip().lower() or "starttls"',
     '        _tls = (c.smtp_tls or "none").strip().lower()',
     "test_cron_dow.py"),

    ("a weekday list that cannot be read does not mean every day",
     "app/update_window.py",
     "    if _raw and not weekdays:\n        return False",
     "    if False:\n        return False",
     "test_update_window_enforcement.py"),

    ("a revoked API token is rejected, not passed to the password check",
     "app/web_ui.py",
     "                if self._api_token_supplied():",
     "                if False:",
     "test_metrics_api.py"),

    ("the Web UI's session cookie keeps its path and its lifetime",
     "app/web_ui.py",
     '            max_age = int(getattr(config, "web_session_hours", 8)) * 3600',
     "            max_age = 0",
     "test_web_login.py"),

    ("a scheme that is not Basic does not authenticate",
     "app/web_ui.py",
     '            if not auth.startswith("Basic "):',
     "            if not auth:",
     "test_web_auth_gate.py"),

    ("a sidecar rejoins the head's current container, not its dead one",
     "app/update_checker.py",
     "                                   netns_name=netns_name,\n                                   inherited=self._image_config(config.get(\"Image\")),",
     "                                   netns_name=None,\n                                   inherited=self._image_config(config.get(\"Image\")),",
     "test_netns_dependent_recreate.py"),

    ("the interface does not claim STARTTLS for a value that is not valid",
     "app/web_ui.py",
     '            if _tls not in ("starttls", "ssl", "none"):\n                smtp_tls_options = (',
     "            if False:\n                smtp_tls_options = (",
     "test_cron_dow.py"),

    ("a test send leaves nothing in the retry queue",
     "app/web_ui.py",
     "            _held = _nr.queue.drop_since(_mark)",
     "            _held = 0",
     "test_channel_test_button.py"),

    ("…and says a real alert would have been held, not just 'failed'",
     "app/web_ui.py",
     "            if _held:",
     "            if False:",
     "test_channel_test_button.py"),

    ("the certificate warning names what is actually at risk",
     "app/notifiers/smtp.py",
     '        _has_password = bool(c.smtp_user and c.smtp_password)',
     "        _has_password = True",
     "test_cron_dow.py"),

    ("/metrics reports that the program is up",
     "app/web_ui.py",
     '                "docksentry_up 1",',
     "",
     "test_machine_endpoints.py"),

    ("…and counts the containers it is watching",
     "app/web_ui.py",
     "                f\"docksentry_containers {st['containers']}\",",
     '                "docksentry_containers 0",',
     "test_machine_endpoints.py"),

    ("…and the updates that are pending",
     "app/web_ui.py",
     "docksentry_updates_pending {st['pending']}",
     "docksentry_x_pending {st['pending']}",
     "test_machine_endpoints.py"),

    ("…and says which hosts answered",
     "app/web_ui.py",
     "                lines.append(f'docksentry_host_up{{host=\"{_metric_label(host)}\"}} {up}')",
     "                pass",
     "test_machine_endpoints.py"),

    ("…as Prometheus text, not as a web page",
     "app/web_ui.py",
     '"text/plain; version=0.0.4; charset=utf-8"',
     '"text/html"',
     "test_machine_endpoints.py"),

    ("the JSON endpoint reports the same numbers",
     "app/web_ui.py",
     '                "containers": st["containers"],',
     '                "containers": 0,',
     "test_machine_endpoints.py"),

    ("…under the names it documents",
     "app/web_ui.py",
     '                "updates_pending": st["pending"],',
     '                "pending_updates": st["pending"],',
     "test_machine_endpoints.py"),

    ("a container name cannot break the metrics format",
     "app/web_ui.py",
     """            .replace('"', '\\\\"')\n""",
     "",
     "test_machine_endpoints.py"),

    ("a self-update clears the old backup before it starts",
     "app/selfupdate.py",
     'f"docker rm -f {qname}_old >/dev/null 2>&1; "',
     '""',
     "test_selfupdate_chain.py"),

    ("…stops itself with the configured grace, not Docker's ten seconds",
     "app/selfupdate.py",
     "docker stop -t {stop_timeout} {qname}",
     "docker stop {qname}",
     "test_selfupdate_chain.py"),

    ("…restarts the container it still has if the rename fails",
     "app/selfupdate.py",
     "docker start {qname}; exit 1",
     "exit 1",
     "test_selfupdate_chain.py"),

    ("…rolls back if the new container will not run",
     "app/selfupdate.py",
     "'Selfupdate recreate failed — rolling back'",
     "'Selfupdate recreate failed'",
     "test_selfupdate_chain.py"),

    ("…and removes the backup only once the new one is up",
     "app/selfupdate.py",
     'f"docker rm {qname}_old"',
     'f"true"',
     "test_selfupdate_chain.py"),

    ("the next boot reports a self-update that rolled back",
     "app/main.py",
     '            if "rolling back" in _hcontent:',
     '            if "xx-never-matches" in _hcontent:',
     "test_selfupdate_chain.py"),

    ("an unattended update leaves a record too",
     "app/telegram_bot.py",
     '                        _audit.record(\n                            "schedule", "system", "auto-update",',
     '                        pass  # MUTATION\n                        _noop = (\n                            "schedule", "system", "auto-update",',
     "test_audit.py"),

    ("a declared gigabyte is refused before the body is read",
     "app/web_ui.py",
     "                if length > _cap + _envelope:",
     "                if False:",
     "test_backup_channels.py"),

    ("the disk warning fires at the configured threshold",
     "app/update_checker.py",
     "        if percent < threshold:",
     "        if False:",
     "test_disk_warn_rules.py"),

    ("…and says it once a day, not once a tick",
     "app/update_checker.py",
     "        if last_warn and (datetime.now() - last_warn) < timedelta(hours=23):",
     "        if False:",
     "test_disk_warn_rules.py"),

    ("…and the settings page cannot store a threshold that never fires",
     "app/web_ui.py",
     "                        config.disk_warn_percent = _in_range(\"disk_warn_percent\", v)",
     "                        config.disk_warn_percent = v",
     "test_disk_warn_rules.py"),

    # The Settings form against the environment (18.11.2026). from_env()
    # had been widened, the form kept 3600 and 50, and a value the
    # environment accepts made the whole form refuse to submit.
    ("the Settings form admits every stop timeout the environment admits",
     "app/web_ui.py",
     'name="docker_stop_timeout" value="{_e(config.docker_stop_timeout)}" {_range_attrs("docker_stop_timeout")}',
     'name="docker_stop_timeout" value="{_e(config.docker_stop_timeout)}" min="1" max="3600"',
     "test_settings_ranges.py"),

    ("…and every healthcheck grace",
     "app/web_ui.py",
     'name="healthcheck_max_starting" value="{_e(config.healthcheck_max_starting)}" {_range_attrs("healthcheck_max_starting")}',
     'name="healthcheck_max_starting" value="{_e(config.healthcheck_max_starting)}" min="30" max="3600"',
     "test_settings_ranges.py"),

    ("…and every disk-warning threshold",
     "app/web_ui.py",
     'name="disk_warn_percent" value="{_e(config.disk_warn_percent)}" {_range_attrs("disk_warn_percent")}',
     'name="disk_warn_percent" value="{_e(config.disk_warn_percent)}" min="50" max="100"',
     "test_settings_ranges.py"),

    ("saving the Settings page keeps a long stop timeout as it is",
     "app/web_ui.py",
     '                        config.docker_stop_timeout = _in_range("docker_stop_timeout", v)',
     "                        config.docker_stop_timeout = max(1, min(v, 3600))",
     "test_settings_ranges.py"),

    ("…and a long healthcheck grace",
     "app/web_ui.py",
     '                        config.healthcheck_max_starting = _in_range("healthcheck_max_starting", v)',
     "                        config.healthcheck_max_starting = max(30, min(v, 3600))",
     "test_settings_ranges.py"),

    ("…and a disk-warning threshold below 50",
     "app/web_ui.py",
     '                        config.disk_warn_percent = _in_range("disk_warn_percent", v)',
     "                        config.disk_warn_percent = max(50, min(v, 100))",
     "test_settings_ranges.py"),

    ("every number field on the settings pages has the environment's bounds",
     "app/web_ui.py",
     "    return f'min=\"{lo}\" max=\"{hi}\"'",
     "    return f'min=\"{lo}\" max=\"{min(hi, 3600)}\"'",
     "test_settings_ranges.py"),

    ("…and every save of one is clamped to them, not tighter",
     "app/web_ui.py",
     "    return max(lo, min(v, hi))",
     "    return max(lo, min(v, hi, 3600))",
     "test_settings_ranges.py"),

    ("the environment keeps the long stop timeout it documents",
     "app/config.py",
     '    "docker_stop_timeout": (1, 86400),',
     '    "docker_stop_timeout": (1, 3600),',
     "test_env_bounds.py"),

    ("…and the long healthcheck grace",
     "app/config.py",
     '    "healthcheck_max_starting": (30, 86400),',
     '    "healthcheck_max_starting": (30, 3600),',
     "test_env_bounds.py"),

    ("…and the disk-warning floor of 1",
     "app/config.py",
     '    "disk_warn_percent": (1, 100),',
     '    "disk_warn_percent": (50, 100),',
     "test_env_bounds.py"),

    ("a group pauses between its containers",
     "app/update_engine.py",
     "                if wait_s > 0:\n                    _wait(wait_s, self)",
     "                pass",
     "test_group_rules.py"),

    ("…and a dependent restart never waits less than thirty seconds",
     "app/update_engine.py",
     '                            wait_s = max(int(grp.get("wait_seconds", 30) or 30), 30)',
     '                            wait_s = int(grp.get("wait_seconds", 30) or 30)',
     "test_group_rules.py"),

    ("a container belongs to one group, not two",
     "app/container_store.py",
     '            other["containers"] = [c for c in (other.get("containers") or []) if c not in cleaned]',
     "            pass",
     "test_group_rules.py"),

    ("…and a group's wait cannot be absurd",
     "app/container_store.py",
     "            wait = max(0, min(int(wait_seconds), 600))",
     "            wait = int(wait_seconds)",
     "test_group_rules.py"),

    ("the Discord bot channel holds a 'not now' like every other channel",
     "app/notifiers/discordbot.py",
     "            temporary = e.status == 0 or retryable_status(e.status)",
     "            temporary = e.status == 0",
     "test_channel_backoff.py"),

    ("…and still holds when nothing answered at all",
     "app/notifiers/discordbot.py",
     "            temporary = e.status == 0 or retryable_status(e.status)",
     "            temporary = retryable_status(e.status)",
     "test_channel_backoff.py"),

    ("…and does not hold a refusal",
     "app/notifiers/discordbot.py",
     "            temporary = e.status == 0 or retryable_status(e.status)",
     "            temporary = True",
     "test_channel_backoff.py"),

    ("Apprise does not send a temporary answer to the settings",
     "app/notifiers/apprise.py",
     "                     if retryable_status(e.code)\n",
     "                     if False\n",
     "test_channel_backoff.py"),

    ("…while a refusal still points at APPRISE_URL",
     "app/notifiers/apprise.py",
     "                     if e.code < 500 else \"\")",
     "                     if False else \"\")",
     "test_channel_backoff.py"),

    ("a new channel cannot be added without its hold check",
     "app/notifiers/ntfy.py",
     "class NtfyNotifier(BaseNotifier):",
     'class PagerNotifier(BaseNotifier):\n    name = "pager"\n\n\n'
     "class NtfyNotifier(BaseNotifier):",
     "test_channel_backoff.py"),

    # A failed cgroup probe is not remembered as an answer (18.11.2026).
    ('a cgroup probe that failed is asked again on the next recreate',
     'app/update_checker.py',
     '            if version is None:\n                return "1"',
     '            if version is None:\n                version = "1"',
     'test_cgroup_probe.py'),

    # An unreadable pin list means every container is pinned, on every
    # update path and not only in `check_all`; and a check that could not
    # look says so instead of "up to date" (18.11.2026).

    ('the container listing says when the pin list could not be read',
     'app/update_checker.py',
     '        containers.pin_list_unreadable = pinned is EVERYTHING_PINNED',
     '        containers.pin_list_unreadable = False',
     'test_pin_fail_closed.py'),

    ('every manual update path reads the pin list the way the check does',
     'app/update_checker.py',
     '    return read() is EVERYTHING_PINNED',
     '    return False',
     'test_pin_unreadable_paths.py'),

    ('the Telegram update button does nothing while the pin list is unreadable',
     'app/telegram_bot.py',
     '        # entry where it is (see `pin_list_unreadable`).\n        from update_checker import pin_list_unreadable\n        if pin_list_unreadable(checker):',
     '        # entry where it is (see `pin_list_unreadable`).\n        from update_checker import pin_list_unreadable\n        if False:',
     'test_pin_unreadable_paths.py'),

    ('…and neither does the Telegram major confirmation',
     'app/telegram_bot.py',
     '        from update_checker import pin_list_unreadable\n'
     '        if pin_list_unreadable(checker):\n'
     "            # The major stays deferred, and the tap took the prompt's\n",
     '        from update_checker import pin_list_unreadable\n'
     '        if False:\n'
     "            # The major stays deferred, and the tap took the prompt's\n",
     'test_pin_unreadable_paths.py'),

    ('…nor Telegram "Update all"',
     'app/telegram_bot.py',
     '        if pin_list_unreadable(updater):',
     '        if False:',
     'test_pin_unreadable_paths.py'),

    ('…nor Telegram /update <name>, which says why instead of "no match"',
     'app/telegram_bot.py',
     '            if getattr(updates, "pin_list_unreadable", False):\n'
     '                pins_unreadable = True',
     '            if False:\n'
     '                pins_unreadable = True',
     'test_pin_unreadable_paths.py'),

    ('/check says nothing was checked when the pin list is unreadable',
     'app/telegram_bot.py',
     '            if getattr(updates, "pin_list_unreadable", False):\n                if not pins_said:\n                    self.send_message(self.t("check_pin_list_unreadable"))',
     '            if False:\n                if not pins_said:\n                    self.send_message(self.t("check_pin_list_unreadable"))',
     'test_pin_unreadable_paths.py'),

    ('…and so does /check --dry-run',
     'app/telegram_bot.py',
     '            if getattr(updates, "pin_list_unreadable", False):\n'
     '                if not pins_said:\n'
     '                    self.send_message(\n'
     '                        self.t("check_pin_list_unreadable"))\n'
     '                    pins_said = True\n'
     '                self._check_line(status,\n'
     '                                 self.t("check_host_pins", host=name), None)\n'
     '                return\n'
     '            if updates:\n'
     '                found = True\n'
     '                self._check_line(status, self._check_found(name, updates),\n'
     '                                 None)\n'
     '                self.send_message(self._build_dry_run(updates,\n',
     '            if False:\n'
     '                if not pins_said:\n'
     '                    self.send_message(\n'
     '                        self.t("check_pin_list_unreadable"))\n'
     '                    pins_said = True\n'
     '                self._check_line(status,\n'
     '                                 self.t("check_host_pins", host=name), None)\n'
     '                return\n'
     '            if updates:\n'
     '                found = True\n'
     '                self._check_line(status, self._check_found(name, updates),\n'
     '                                 None)\n'
     '                self.send_message(self._build_dry_run(updates,\n',
     'test_pin_unreadable_paths.py'),

    ('…and /check <name>',
     'app/telegram_bot.py',
     '            if getattr(updates, "pin_list_unreadable", False):\n'
     '                if not pins_said:\n'
     '                    self.send_message(\n'
     '                        self.t("check_pin_list_unreadable"))\n'
     '                    pins_said = True\n'
     '                self._check_line(status,\n'
     '                                 self.t("check_host_pins", host=name), None)\n'
     '                return\n'
     '            if updates:\n'
     '                found = True\n'
     '                self._check_line(status, self._check_found(name, updates),\n'
     '                                 None)\n'
     '                self.notify_updates(updates)\n'
     '            else:\n',
     '            if False:\n'
     '                if not pins_said:\n'
     '                    self.send_message(\n'
     '                        self.t("check_pin_list_unreadable"))\n'
     '                    pins_said = True\n'
     '                self._check_line(status,\n'
     '                                 self.t("check_host_pins", host=name), None)\n'
     '                return\n'
     '            if updates:\n'
     '                found = True\n'
     '                self._check_line(status, self._check_found(name, updates),\n'
     '                                 None)\n'
     '                self.notify_updates(updates)\n'
     '            else:\n',
     'test_pin_unreadable_paths.py'),

    ('Discord /check says nothing was checked when the pin list is unreadable',
     'app/discord_bot.py',
     '            if getattr(hc.updates, "pin_list_unreadable", False):\n                pins_unreadable = True',
     '            if False:\n                pins_unreadable = True',
     'test_pin_unreadable_paths.py'),

    ('Discord /update does nothing while the pin list is unreadable',
     'app/discord_bot.py',
     '        if any(pin_list_unreadable(self._checker_for(h)) for h, _t in jobs):',
     '        if False:',
     'test_pin_unreadable_paths.py'),

    ('…Discord /updateall does not even ask',
     'app/discord_bot.py',
     '        if any(pin_list_unreadable(self._checker_for(h)) for h in targets):',
     '        if False:',
     'test_pin_unreadable_paths.py'),

    ('…and its press is refused if the list broke while it waited',
     'app/discord_bot.py',
     '        if any(pin_list_unreadable(self._checker_for(h)) for h, _e in batches):',
     '        if False:',
     'test_pin_unreadable_paths.py'),

    ('the Web UI update button starts nothing while the pin list is unreadable',
     'app/web_ui.py',
     '                elif _pins_unreadable_for([key]):',
     '                elif False:',
     'test_pin_unreadable_paths.py'),

    ('…nor does the Web UI major confirmation',
     'app/web_ui.py',
     '                        and _pins_unreadable_for([raw])):',
     '                        and False):',
     'test_pin_unreadable_paths.py'),

    ('…nor the Web UI bulk update',
     'app/web_ui.py',
     '                if action == "update" and keys and _pins_unreadable_for(keys):',
     '                if False:',
     'test_pin_unreadable_paths.py'),

    ('…nor the Web UI update worker behind them',
     'app/web_ui.py',
     '                if any(pin_list_unreadable(hc) for _h, hc, _e in batches):',
     '                if False:',
     'test_pin_unreadable_paths.py'),

    ('…and the status page shows why',
     'app/web_ui.py',
     '            if _upd in ("started", "gone", "pinlist", "queued",',
     '            if _upd in ("started", "gone", "queued",',
     'test_pin_unreadable_paths.py'),

    ('the Web UI row check is not "up to date" when nothing was checked',
     'app/web_ui.py',
     '                    if getattr(updates, "pin_list_unreadable", False):\n                        # Not "up to date": nothing was checked.',
     '                    if False:\n                        # Not "up to date": nothing was checked.',
     'test_pin_unreadable_paths.py'),

    # The three recreate paths hand the probe's answer to
    # `_build_run_args`. Each of these went green with `None` in its
    # place until test_cgroup_probe drove the paths themselves.
    ('a dependent recreate is built for the host\'s cgroup version',
     'app/update_checker.py',
     '                                   inherited=self._image_config(config.get("Image")),\n'
     '                                   cgroup_version=self._cgroup_version(self.backend),\n'
     '                                   cli=self._cli_name())',
     '                                   inherited=self._image_config(config.get("Image")),\n'
     '                                   cgroup_version=None,\n'
     '                                   cli=self._cli_name())',
     'test_cgroup_probe.py'),

    ('…and so is a standalone recreate',
     'app/update_checker.py',
     '                                       inherited=self._image_config(config.get("Image")),\n'
     '                                       cgroup_version=self._cgroup_version(self.backend),\n'
     '                                       cli=self._cli_name())',
     '                                       inherited=self._image_config(config.get("Image")),\n'
     '                                       cgroup_version=None,\n'
     '                                       cli=self._cli_name())',
     'test_cgroup_probe.py'),

    ('…and one whose container vanished when it stopped',
     'app/update_checker.py',
     '                    cgroup_version=self._cgroup_version(self.backend),\n'
     '                    cli=self._cli_name(),\n',
     '                    cgroup_version=None,\n'
     '                    cli=self._cli_name(),\n',
     'test_cgroup_probe.py'),

    ('a backend that raises during the cgroup probe does not take the '
     'recreate down',
     'app/update_checker.py',
     '                except (subprocess.SubprocessError, OSError):\n'
     '                    break\n'
     '                if r.returncode != 0:',
     '                except ():\n'
     '                    break\n'
     '                if r.returncode != 0:',
     'test_cgroup_probe.py'),

    ('another host\'s pending updates survive this host\'s scan',
     'app/update_checker.py',
     '    others = [u for u in prev if host_of(u) != host_name]',
     '    others = []',
     'test_pin_fail_closed.py'),

    ('/stop on Telegram asks before it stops anything',
     'app/telegram_bot.py',
     '        if action != "stop":\n'
     '            self._emit(lifecycle.act(action, targets, partial=arg,',
     '        if True:\n'
     '            self._emit(lifecycle.act(action, targets, partial=arg,',
     'test_stop_confirms.py'),

    ('a Discord 404 that is not the webhook being gone keeps a private '
     'answer private',
     'app/discord_bot.py',
     '        return code in (10015, 50027)',
     '        return True',
     'test_discord_bot.py'),

    ('…and so does a 429 or a 500',
     'app/discord_bot.py',
     '        if status != 404:\n            return False',
     '        if status != 404:\n            return True',
     'test_discord_bot.py'),

    ("maintenance mode stops the scheduled run: no self-update, no auto-update",
     "app/scheduler.py",
     "        if _maint_active(self.config):",
     "        if False:",
     "test_scheduler_maintenance.py"),

    ("…and keeps the monitor quiet while it lasts",
     "app/scheduler.py",
     "                                and not _maint_active2(self.config)):",
     "                                ):",
     "test_scheduler_maintenance.py"),

    ("a scheduled auto-update touches nothing while a manual update holds "
     "the lock",
     "app/telegram_bot.py",
     '                      "(will retry next tick)")\n'
     '                auto_updates = []',
     '                      "(will retry next tick)")',
     "test_auto_update_lock.py"),

    ("…because it claims the lock instead of assuming it is free",
     "app/telegram_bot.py",
     "            if self.engine.claim_update():\n"
     "                auto_lock_held = True",
     "            if True:\n"
     "                auto_lock_held = False",
     "test_auto_update_lock.py"),

    ("an update aimed at Docksentry's own container stops nothing, "
     "whoever asks",
     "app/update_checker.py",
     "        if self._would_kill_self(name):",
     "        if False:",
     "test_self_kill_backstop.py"),

    ("the weekly report reaches Telegram during quiet hours",
     "app/weekly_report.py",
     "            bot.send_message(text, auto=False)",
     "            bot.send_message(text, auto=True)",
     "test_weekly_report_channels.py"),

    ('leftover _old containers are named on the Status page, with the command to remove them',
     'app/web_ui.py',
     '                _cmd = (f"<pre>docker rm {_e(\' \'.join(_cmd_names))}</pre>"\n'
     '                        if _cmd_names else "")\n',
     '                _cmd = ""\n',
     'test_leftover_not_during_update.py'),

    ("…and rendering that page removes none of them",
     "app/web_ui.py",
     "            leftovers = sorted(set(leftovers))",
     "            leftovers = sorted(set(leftovers))\n"
     "            for _v in views:\n"
     '                if _v.get("backend") is not None and leftovers:\n'
     '                    _v["backend"].rm(leftovers, force=True, timeout=10)',
     "test_leftover_not_during_update.py"),

    ("…and neither does a cleanup run",
     "app/update_checker.py",
     "            result = self.backend.image_prune(",
     '            _ps = self.backend.ps(all=True, fmt="{{.Names}}", timeout=10)\n'
     '            _stale = [n for n in (_ps.stdout or "").split()\n'
     '                      if n.endswith("_old")]\n'
     "            if _stale:\n"
     "                self.backend.rm(_stale, force=True, timeout=30)\n"
     "            result = self.backend.image_prune(",
     "test_leftover_not_during_update.py"),

    # ── the run log, the release gate, the ratchet's own copy ─────────
    ("a procedure that fails without a word still shows its exit code",
     "scripts/verify.py",
     '            tail = "\\n".join(lines[-12:] + [_ended(r.returncode, lines)])',
     '            tail = "\\n".join(lines[-12:])',
     "test_suite_runner.py"),

    ("the report does not say the suite stays out of CI",
     "scripts/verify.py",
     '    L.append("> CI runs the suite on every push to main and before an "',
     '    L.append("> The suite runs locally, not in CI. "\n'
     '             "CI runs the suite on every push to main and before an "',
     "test_suite_runner.py"),

    ("a tag on a red tree is not published",
     ".github/workflows/docker-publish.yml",
     "    needs: suite\n",
     "",
     "test_release_tag_guard.py"),

    ("…and the job the build waits for really runs the suite",
     ".github/workflows/docker-publish.yml",
     "        run: python3 scripts/verify.py\n",
     '        run: "true"\n',
     "test_release_tag_guard.py"),

    # Since S6 every saved number is held to its range on load and named
    # by its environment variable there (`_named`); the clamp after the
    # load no longer sees an out-of-range file value.
    ("a hand-edited session length is named in the warning",
     "app/config.py",
     '    env = PERSISTENT_ENV_VARS.get(key)\n',
     '    env = None\n',
     "test_env_bounds.py"),

    ("…and so is the session maximum",
     "app/config.py",
     '        return f"{key} ({env}={_shown(key, value)})"\n',
     '        return f"{key}={_shown(key, value)}"\n',
     "test_env_bounds.py"),

    # The anchors below are split into two literals on purpose: written
    # in one piece they would occur here as well as at the code they
    # point at, and every anchor has to occur exactly once in this file.
    ("the ratchet's copy leaves out what the ignore rules leave out",
     "scripts/test_guard_mutations.py",
     '         "--exclude-' 'standard"],',
     '         ],',
     "test_ratchet_copy.py"),

    ("…and still takes a new file nobody has committed yet",
     "scripts/test_guard_mutations.py",
     '        ["git", "-C", root, "ls-files", "-z", "--cached", ' '"--others",',
     '        ["git", "-C", root, "ls-files", "-z", "--cached",',
     "test_ratchet_copy.py"),

    ("a damaged exit marker is set aside, so it cannot hide the next kill",
     "app/recovery.py",
     '            os.replace(path, path + ".damaged")\n',
     '            raise OSError("left in place")\n',
     "test_exit_marker_damage.py"),

    ("…and a marker that is not an object counts as damaged",
     "app/recovery.py",
     "        if not isinstance(data, dict):\n",
     "        if False:\n",
     "test_exit_marker_damage.py"),

    ("…and no stale bytecode rides along into the copy",
     "scripts/test_guard_mutations.py",
     "        if not os.path.isfile(src) or " "_cache(rel):\n",
     "        if not os.path.isfile(src):\n",
     "test_ratchet_copy.py"),

    ("…and removes the directory it made, not only the copy in it",
     "scripts/test_guard_mutations.py",
     "    shutil.rmtree(os.path.dirname(tree), " "ignore_errors=True)\n",
     "    shutil.rmtree(tree, ignore_errors=True)\n",
     "test_ratchet_copy.py"),

    # The source-reading procedures cut app/ code through srcslice so a
    # moved anchor reads as a red check, not as a traceback this file
    # can only score as [cannot run]. On an untouched tree no procedure
    # takes the missing-anchor path, so test_srcslice drives it.
    ("a source slice whose anchor is gone is None, not a ValueError",
     "scripts/srcslice.py",
     "    i = -1 if src is None else src.find(needle, start)",
     "    i = src.index(needle, start)",
     "test_srcslice.py"),

    ("…and says which anchor it was, in a FAIL line",
     "scripts/srcslice.py",
     '    print(f"  FAIL  {label}: anchor not found")',
     "    pass",
     "test_srcslice.py"),

    ("…and a missing end anchor is not read as 'to the end of the file'",
     "scripts/srcslice.py",
     "    j = position(src, end, i + len(start), label=label)\n"
     "    if j is None:\n        return None\n",
     "    j = src.find(end, i + len(start))\n",
     "test_srcslice.py"),

    ("…and the end anchor is looked for behind the start, not inside it",
     "scripts/srcslice.py",
     "i + len(start), label=label)",
     "i, label=label)",
     "test_srcslice.py"),

    ("a method that has moved is None, not an AttributeError",
     "scripts/srcslice.py",
     "    except AttributeError:\n        _fail(label or",
     "    except KeyError:\n        _fail(label or",
     "test_srcslice.py"),

    ("an order check over a missing needle is False, not a pass",
     "scripts/srcslice.py",
     "    return all(i >= 0 for i in at) and all(",
     "    return all(",
     "test_srcslice.py"),

    ("walking back to a marker that is gone is None, not a ValueError",
     "scripts/srcslice.py",
     "    i = -1 if src is None else src.rfind(needle, 0, stop)",
     "    i = src.rindex(needle, 0, stop)",
     "test_srcslice.py"),

    ("…and it only walks back from where it was told to start",
     "scripts/srcslice.py",
     "src.rfind(needle, 0, stop)",
     "src.rfind(needle)",
     "test_srcslice.py"),

    # The Telegram command matrix (core split, T2). Bare `/restart` was
    # the one route whose position in the table was its meaning: below
    # the lifecycle prefix it answered with a usage line. Since D9 it is
    # the restart word's whole-text entry, and without it `/restart` is
    # the lifecycle command's usage line again.
    ('a typed command is answered from the branch its word names',
     'app/telegram_bot.py',
     '        "restart": _word("_cmd_lifecycle", exact={"/restart": "_cmd_restart_self"}),\n',
     '        "restart": _word("_cmd_lifecycle", exact={}),\n',
     'test_telegram_dispatch_matrix.py'),

    # D9: the word is looked up, not tested as a prefix, and a word we do
    # not have is answered instead of falling out of the bottom.
    ("a command we do not have is answered",
     "app/telegram_bot.py",
     "                if word is not None and (addressed_to_us or not in_group):\n",
     "                if False:\n",
     "test_telegram_dispatch_matrix.py"),

    ("…but not in a group, where a bare word can be another bot's",
     "app/telegram_bot.py",
     "                if word is not None and (addressed_to_us or not in_group):\n",
     "                if word is not None:\n",
     "test_telegram_dispatch_matrix.py"),

    ("…and in a group when it was aimed at us by name",
     "app/telegram_bot.py",
     "            addressed_to_us = bool(own)\n",
     "            addressed_to_us = False\n",
     "test_telegram_dispatch_matrix.py"),

    ("a line that is no command at all gets no answer",
     "app/commands.py",
     '    if not word or not word.replace("_", "").isalnum() or not word.isascii():\n',
     "    if not word:\n",
     "test_telegram_dispatch_matrix.py"),

    ("Telegram matches the command word, not a prefix of it",
     "app/telegram_bot.py",
     "    entry = None if word is None else table.get(word)\n",
     "    entry = None if word is None else next(\n"
     "        (v for k, v in table.items() if word.startswith(k)), None)\n",
     "test_telegram_dispatch_matrix.py"),

    ("a whole-text entry wins over the word's bare and argument routes",
     "app/telegram_bot.py",
     '    if text in entry["exact"]:\n',
     "    if False:\n",
     "test_telegram_dispatch_matrix.py"),

    ("an argument is what follows the word; whitespace is none",
     "app/telegram_bot.py",
     "    if len(text.split(maxsplit=1)) > 1:\n",
     "    if text != \"/\" + word:\n",
     "test_small_findings.py"),

    ("/dryrun is a declared alias, so the table's words are the declared ones",
     "app/commands.py",
     '            aliases=("dryrun",)),\n',
     "            aliases=()),\n",
     "test_telegram_dispatch_matrix.py"),

    ("a handed-back text is looked up and answered too",
     "app/telegram_bot.py",
     "        for _step in range(2):\n",
     "        for _step in range(1):\n",
     "test_telegram_dispatch_matrix.py"),

    ("Telegram /dryrun runs the dry run, not the check",
     "app/telegram_bot.py",
     '        "dryrun": _word("_cmd_check_dry_run", arg="_cmd_check_dry_run_arg"),\n',
     '        "dryrun": _word("_cmd_check", arg="_cmd_check_dry_run_arg"),\n',
     "test_telegram_dispatch_matrix.py"),

    # D9 review: `/dryrun @nas` ignored the host and reported every one.
    ("Telegram /dryrun <arg> does not ignore the argument",
     "app/telegram_bot.py",
     '        "dryrun": _word("_cmd_check_dry_run", arg="_cmd_check_dry_run_arg"),\n',
     '        "dryrun": _word("_cmd_check_dry_run"),\n',
     "test_telegram_dispatch_matrix.py"),

    ("…/dryrun @nas is the dry run on the hosts named, and only there",
     "app/telegram_bot.py",
     "            return\n        self._dry_run(checker, targets)\n\n    def _dry_run(",
     "            return\n        self._dry_run(checker, self._resolve_targets(\"\", write=False)[1])\n\n    def _dry_run(",
     "test_telegram_dispatch_matrix.py"),

    ("…/dryrun @typo refuses the unknown host",
     "app/telegram_bot.py",
     "        if host_err:\n            self.send_message(host_err)\n            return\n        if arg:\n            self._cmd_help_detail(",
     "        if host_err:\n            self.send_message(host_err)\n        if arg:\n            self._cmd_help_detail(",
     "test_telegram_dispatch_matrix.py"),

    ("…and /dryrun <name> runs no dry run, it answers with /help check",
     "app/telegram_bot.py",
     "        if arg:\n            self._cmd_help_detail(",
     "        if False:\n            self._cmd_help_detail(",
     "test_telegram_dispatch_matrix.py"),

    ("…and /dryrun @host waits while an update runs, like the bare one",
     "app/telegram_bot.py",
     "        if self.update_running:\n"
     "            self.send_message(self.t(\"update_already_running\"))\n"
     "            return\n"
     "        arg, targets, host_err = aim.arg, aim.targets, aim.error\n",
     "        if False:\n"
     "            self.send_message(self.t(\"update_already_running\"))\n"
     "            return\n"
     "        arg, targets, host_err = aim.arg, aim.targets, aim.error\n",
     "test_update_lock_sites.py"),

    ("a newline, a tab or a non-breaking space ends the command word too",
     "app/commands.py",
     "    word = text.split(maxsplit=1)[0][1:]\n",
     "    word = text.split(\" \", 1)[0][1:]\n",
     "test_telegram_dispatch_matrix.py"),

    ("a whole-text entry is matched with any whitespace as a space "
     "(/check\\n--dry-run is the dry run)",
     "app/telegram_bot.py",
     '    text = re.sub(r"\\s+", " ", text)\n',
     "    pass\n",
     "test_telegram_dispatch_matrix.py"),

    ("the @bot check reads the first word up to any whitespace, so "
     "/status\\n@nas is not another bot's",
     "app/telegram_bot.py",
     '        if text.startswith("/") and "@" in text.split(maxsplit=1)[0]:\n',
     '        if text.startswith("/") and "@" in text.split(" ", 1)[0]:\n',
     "test_telegram_dispatch_matrix.py"),

    ("/cmd@ourbot followed by a newline or tab is ours, and answered",
     "app/telegram_bot.py",
     "            cmd = text.split(maxsplit=1)[0]\n",
     "            cmd = text.split(\" \", 1)[0]\n",
     "test_telegram_dispatch_matrix.py"),

    ("Telegram /debug on and /debug off set debug, they do not toggle it",
     "app/telegram_bot.py",
     '        if said in (["on"], ["off"]):\n',
     "        if False:\n",
     "test_telegram_dispatch_matrix.py"),

    ("Telegram /debug off switches debug off, /debug on switches it on",
     "app/telegram_bot.py",
     '            self.config.debug = said == ["on"]\n',
     "            self.config.debug = True\n",
     "test_telegram_dispatch_matrix.py"),

    ("Telegram /debug ON and /debug Off are read like on and off",
     "app/telegram_bot.py",
     "        said = [w.lower() for w in text.split()[1:]]\n",
     "        said = [w for w in text.split()[1:]]\n",
     "test_telegram_dispatch_matrix.py"),

    ("Telegram /restart <name> runs the lifecycle command, not the self-restart",
     "app/telegram_bot.py",
     '        "restart": _word("_cmd_lifecycle", exact={"/restart": "_cmd_restart_self"}),\n',
     '        "restart": _word("_cmd_restart_self", exact={"/restart": "_cmd_restart_self"}),\n',
     "test_telegram_dispatch_matrix.py"),

    ("Telegram /start <name> runs the lifecycle command, bare /start greets",
     "app/telegram_bot.py",
     '        "start": _word("_cmd_lifecycle", exact={"/start": "_cmd_help"}),\n',
     '        "start": _word("_cmd_help", exact={"/start": "_cmd_help"}),\n',
     "test_telegram_dispatch_matrix.py"),

    ("Telegram bare /start greets with the help",
     "app/telegram_bot.py",
     '        "start": _word("_cmd_lifecycle", exact={"/start": "_cmd_help"}),\n',
     '        "start": _word("_cmd_lifecycle"),\n',
     "test_telegram_dispatch_matrix.py"),

    ("Telegram /check dry-run is the dry run as well",
     "app/telegram_bot.py",
     '"/check dry-run": "_cmd_check_dry_run"}),\n',
     '"/check dry-run": "_cmd_check"}),\n',
     "test_telegram_dispatch_matrix.py"),

    ("…and a call that gets past the matrix's stand-ins turns it red",
     "scripts/test_telegram_dispatch_matrix.py",
     '        ESCAPES.append(f"{kind}({what!r})"[:200])',
     "        pass",
     "test_telegram_dispatch_matrix.py"),

    # The trap covers raw sockets too (follow-up to T2): hostcheck's TLS
    # probe, the websocket client and smtplib dial past urlopen.
    ("…and so does a raw socket.create_connection",
     "scripts/test_telegram_dispatch_matrix.py",
     '    socket.create_connection = _escape("socket.create_connection")\n',
     "    pass\n",
     "test_telegram_dispatch_matrix.py"),

    ("…and a bare socket.connect",
     "scripts/test_telegram_dispatch_matrix.py",
     '    socket.socket.connect = _escape_method("socket.connect")\n',
     "    pass\n",
     "test_telegram_dispatch_matrix.py"),

    # The Telegram callback matrix (core split, T3). With `stop_cancel`
    # switched off the press falls through every route and nothing
    # answers — only that family's rows go red, measured.
    ("a button press is answered from the branch its data names",
     "app/telegram_bot.py",
     '        (lambda self, data: data == "stop_cancel"\n'
     '                       or data.startswith("stop_cancel:"), "_cb_stop_cancel"),\n',
     '        (lambda self, data: False, "_cb_stop_cancel"),\n',
     "test_telegram_callback_matrix.py"),

    ("…and an exception inside the thread a press starts turns it red",
     "scripts/test_telegram_dispatch_matrix.py",
     '    THREAD_ERRORS.append(f"{args.exc_type.__name__} in thread")',
     "    pass",
     "test_telegram_callback_matrix.py"),

    # D8: every family is one line of `_CALLBACK_ROUTES`. A route that
    # names a sibling's method instead of its own turns T3 red.

    ("Telegram's stop_cancel button runs its own method, not restore_cancel's",
     "app/telegram_bot.py",
     '        (lambda self, data: data == "stop_cancel"\n'
     '                       or data.startswith("stop_cancel:"), "_cb_stop_cancel"),\n',
     '        (lambda self, data: data == "stop_cancel"\n'
     '                       or data.startswith("stop_cancel:"), "_cb_restore_cancel"),\n',
     "test_telegram_callback_matrix.py"),

    ("Telegram's stop_go button runs its own method, not restore_go's",
     "app/telegram_bot.py",
     '        (lambda self, data: data.startswith("stop_go:"), "_cb_stop_go"),\n',
     '        (lambda self, data: data.startswith("stop_go:"), "_cb_restore_go"),\n',
     "test_telegram_callback_matrix.py"),

    ("Telegram's restore_cancel button runs its own method, not stop_cancel's",
     "app/telegram_bot.py",
     '        (lambda self, data: data.startswith("restore_cancel"), "_cb_restore_cancel"),\n',
     '        (lambda self, data: data.startswith("restore_cancel"), "_cb_stop_cancel"),\n',
     "test_telegram_callback_matrix.py"),

    ("Telegram's restore_go button runs its own method, not stop_go's",
     "app/telegram_bot.py",
     '        (lambda self, data: data.startswith("restore_go:"), "_cb_restore_go"),\n',
     '        (lambda self, data: data.startswith("restore_go:"), "_cb_stop_go"),\n',
     "test_telegram_callback_matrix.py"),

    ("Telegram's restart_self button runs its own method, not restart_deps's",
     "app/telegram_bot.py",
     '        (lambda self, data: data == "restart_self", "_cb_restart_self"),\n',
     '        (lambda self, data: data == "restart_self", "_cb_restart_deps"),\n',
     "test_telegram_callback_matrix.py"),

    ("a snapshot token carries a run prefix, so a message from before a restart names nothing",
     "app/telegram_bot.py",
     '        token = f"{self._snapshot_boot}{self._snapshot_seq}"\n',
     '        token = str(self._snapshot_seq)\n',
     "test_telegram_callback_matrix.py"),

    ("B3 fix: every start draws a new snapshot prefix",
     "app/telegram_bot.py",
     '        self._snapshot_boot = secrets.token_hex(2)\n',
     '        self._snapshot_boot = ""\n',
     "test_update_buttons.py"),
    ("B3 fix: the snapshot store drops the oldest, not the newest",
     "app/telegram_bot.py",
     '            self._update_snapshots.pop(next(iter(self._update_snapshots)), None)\n',
     '            self._update_snapshots.pop(next(reversed(self._update_snapshots)), None)\n',
     "test_update_buttons.py"),
    ("B3 fix: the snapshot store is capped",
     "app/telegram_bot.py",
     '            self._update_snapshots.pop(next(iter(self._update_snapshots)), None)\n',
     '            pass\n',
     "test_update_buttons.py"),
    ("B3 fix: the eviction does not read the token as a number",
     "app/telegram_bot.py",
     '            self._update_snapshots.pop(next(iter(self._update_snapshots)), None)\n',
     '            self._update_snapshots.pop(sorted(self._update_snapshots, key=lambda k: int(k))[0], None)\n',
     "test_update_buttons.py"),

    ("the Stop button's answer carries no typed-command hint",
     "app/telegram_bot.py",
     '            hint="" if rec.get("button") else self._host_hint(rec["raw"]))\n',
     '            hint=self._host_hint(rec["raw"]))\n',
     "test_telegram_callback_matrix.py"),

    ("Telegram's update_all button runs its own method, not update_one's",
     "app/telegram_bot.py",
     '        (lambda self, data: data == "update_all" or data.startswith("update_all:"), "_cb_update_all"),\n',
     '        (lambda self, data: data == "update_all" or data.startswith("update_all:"), "_cb_update_one"),\n',
     "test_telegram_callback_matrix.py"),

    ("Telegram's update_skip button runs its own method, not update_all's",
     "app/telegram_bot.py",
     '         "_cb_update_skip"),\n',
     '         "_cb_update_all"),\n',
     "test_telegram_callback_matrix.py"),

    ("the Manual button under an update message carries that message's token",
     "app/telegram_bot.py",
     '             "callback_data": f"update_skip:{token}"}\n',
     '             "callback_data": "update_skip"}\n',
     "test_telegram_callback_matrix.py"),

    ("Manual with a token is routed to the skip method",
     "app/telegram_bot.py",
     '                       or data.startswith("update_skip:"),\n',
     '                       or data.startswith("update_skipX:"),\n',
     "test_telegram_callback_matrix.py"),

    ("Manual removes exactly the entries of the message it sits under",
     "app/telegram_bot.py",
     '                self._remove_from_pending([pending_key(u) for u in snap])\n',
     '                self._remove_from_pending([])\n',
     "test_telegram_callback_matrix.py"),

    ("the Stop button under /status asks before it stops",
     "app/telegram_bot.py",
     '        if action == "stop":\n            # A stop asks first, exactly as the typed /stop does (B6):\n',
     '        if action == "stopX":\n            # A stop asks first, exactly as the typed /stop does (B6):\n',
     "test_telegram_callback_matrix.py"),

    ("the Stop button under /status says why it refuses before it asks",
     "app/telegram_bot.py",
     '            self._emit(outcome)\n            if outcome.fatal is None and work:\n                self._offer_stop(target, target,\n',
     '            if outcome.fatal is None and work:\n                self._offer_stop(target, target,\n',
     "test_telegram_callback_matrix.py"),

    ("the question under the Stop button is the asker's own",
     "app/telegram_bot.py",
     '                                     "stop", work, partial=target),\n                                 asker=user_id, button=True)\n',
     '                                     "stop", work, partial=target),\n                                 asker=None, button=True)\n',
     "test_telegram_callback_matrix.py"),

    ("Telegram's update_one button runs its own method, not update_all's",
     "app/telegram_bot.py",
     '        (lambda self, data: data.startswith("update_one:"), "_cb_update_one"),\n',
     '        (lambda self, data: data.startswith("update_one:"), "_cb_update_all"),\n',
     "test_telegram_callback_matrix.py"),

    ("Telegram's confirm_major button runs its own method, not reject_major's",
     "app/telegram_bot.py",
     '        (lambda self, data: data.startswith("confirm_major:"), "_cb_confirm_major"),\n',
     '        (lambda self, data: data.startswith("confirm_major:"), "_cb_reject_major"),\n',
     "test_telegram_callback_matrix.py"),

    ("Telegram's reject_major button runs its own method, not confirm_major's",
     "app/telegram_bot.py",
     '        (lambda self, data: data.startswith("reject_major:"), "_cb_reject_major"),\n',
     '        (lambda self, data: data.startswith("reject_major:"), "_cb_confirm_major"),\n',
     "test_telegram_callback_matrix.py"),

    ("Telegram's lifecycle button runs its own method, not restart_self's",
     "app/telegram_bot.py",
     '        (lambda self, data: data.startswith("lifecycle:"), "_cb_lifecycle"),\n',
     '        (lambda self, data: data.startswith("lifecycle:"), "_cb_restart_self"),\n',
     "test_telegram_callback_matrix.py"),

    ("Telegram's restart_deps button runs its own method, not restart_self's",
     "app/telegram_bot.py",
     '        (lambda self, data: data.startswith("restart_deps:"), "_cb_restart_deps"),\n',
     '        (lambda self, data: data.startswith("restart_deps:"), "_cb_restart_self"),\n',
     "test_telegram_callback_matrix.py"),

    ("the button dispatcher hands each method the press's own data",
     "app/telegram_bot.py",
     '                getattr(self, method)(callback, data, user_id, msg_id,\n                                      chat_id, checker, snapshot)\n',
     '                getattr(self, method)(callback, "", user_id, msg_id,\n                                      chat_id, checker, snapshot)\n',
     'test_telegram_callback_matrix.py'),

    ('…who pressed it',
     "app/telegram_bot.py",
     '                getattr(self, method)(callback, data, user_id, msg_id,\n                                      chat_id, checker, snapshot)\n',
     '                getattr(self, method)(callback, data, None, msg_id,\n                                      chat_id, checker, snapshot)\n',
     'test_stop_confirms.py'),

    ('…the message it sits under',
     "app/telegram_bot.py",
     '                getattr(self, method)(callback, data, user_id, msg_id,\n                                      chat_id, checker, snapshot)\n',
     '                getattr(self, method)(callback, data, user_id, None,\n                                      chat_id, checker, snapshot)\n',
     'test_telegram_callback_matrix.py'),

    ('…the chat it came from',
     "app/telegram_bot.py",
     '                getattr(self, method)(callback, data, user_id, msg_id,\n                                      chat_id, checker, snapshot)\n',
     '                getattr(self, method)(callback, data, user_id, msg_id,\n                                      None, checker, snapshot)\n',
     'test_telegram_callback_matrix.py'),

    ("…the caller's checker",
     "app/telegram_bot.py",
     '                getattr(self, method)(callback, data, user_id, msg_id,\n                                      chat_id, checker, snapshot)\n',
     '                getattr(self, method)(callback, data, user_id, msg_id,\n                                      chat_id, None, snapshot)\n',
     'test_telegram_callback_matrix.py'),

    ('…and the snapshot /updateall @host hands in',
     "app/telegram_bot.py",
     '                getattr(self, method)(callback, data, user_id, msg_id,\n                                      chat_id, checker, snapshot)\n',
     '                getattr(self, method)(callback, data, user_id, msg_id,\n                                      chat_id, checker, None)\n',
     'test_command_host_coverage.py'),

    # D10: the ✅ button an update tap leaves behind (`noop`) is answered,
    # so Telegram's spinner stops, and the answer carries no text.

    ("Telegram answers a tap on an already-used update button",
     "app/telegram_bot.py",
     '        # an empty answer stops it without a toast. Nothing else happens.\n'
     '        self.answer_callback(callback["id"], "")\n',
     '        # an empty answer stops it without a toast. Nothing else happens.\n'
     '        pass\n',
     "test_telegram_callback_matrix.py"),

    ("…through its own route, matched on the exact data",
     "app/telegram_bot.py",
     '        (lambda self, data: data == "noop", "_cb_noop"),\n',
     '        (lambda self, data: data == "noop:", "_cb_noop"),\n',
     "test_telegram_callback_matrix.py"),

    ("…with an empty answer, no toast",
     "app/telegram_bot.py",
     '        # an empty answer stops it without a toast. Nothing else happens.\n'
     '        self.answer_callback(callback["id"], "")\n',
     '        # an empty answer stops it without a toast. Nothing else happens.\n'
     '        self.answer_callback(callback["id"], self.t("chan_cancelled"))\n',
     "test_telegram_callback_matrix.py"),

    # The Discord matrix (core split, T4). Without the action check a
    # stop token pressed as "updateall" runs an update with the stop's
    # parameters — exactly the two "pressed as updateall" rows go red,
    # measured. Since K4 the check is `confirm.gate`'s; the entry for
    # Discord asking it about the button's action is in the K4 block.
    ("a Discord confirmation only answers the action it was issued for",
     "app/confirm.py",
     '    if rec is None or (action is not None and rec.get("action") != action):\n',
     "    if rec is None:\n",
     "test_discord_dispatch_matrix.py"),

    ("…the restore fetch's stand-in still hands everything else to the trap",
     "scripts/test_discord_dispatch_matrix.py",
     "        return trap(req, *a, **kw)",
     '        return _Body(b"")',
     "test_discord_dispatch_matrix.py"),

    ("…and what the bot sends to Discord is what the matrix compares",
     "scripts/test_discord_dispatch_matrix.py",
     '            LOG.append(("rest", (self.who, method, path,\n',
     '            (("rest", (self.who, method, path,\n',
     "test_discord_dispatch_matrix.py"),

    # The Web action matrix (core split, T5). /api/unpin calling the
    # store's `pin` instead turns exactly the unpin rows red (7 of 612,
    # measured). A flag branch, so none of the queue, walk or cleanup
    # slices moves it.
    ("a Web request acts through the store method its path names",
     "app/web_ui.py",
     "                    target[4].unpin(target[1])\n",
     "                    target[4].pin(target[1])\n",
     "test_web_action_matrix.py"),

    ("…the webhook stand-in still hands every other URL to the trap",
     "scripts/test_web_action_matrix.py",
     "        return trap(req, *a, **kw)",
     "        return _Resp()",
     "test_web_action_matrix.py"),

    ("…the docker-pull stand-in still hands every other command to the trap",
     "scripts/test_web_action_matrix.py",
     "        return trap(args, *a, **kw)",
     '        return subprocess.CompletedProcess(args, 0, "", "")',
     "test_web_action_matrix.py"),

    ("…and what reaches Telegram is what the Web matrix compares",
     "scripts/test_web_action_matrix.py",
     '                LOG.append(("telegram", (data.get("text", ""), n)))',
     "                pass",
     "test_web_action_matrix.py"),

    # WB1: the V2 list view's Check button posts /api/check, which only
    # do_GET answered (404). Measured by hand: dropping the thread start
    # turns the three T5 POST rows red; renaming the POST path, or the
    # path v2.js posts, turns test_v2_endpoints red (6 FAIL each);
    # exempting the path from the CSRF check turns the three T5
    # cross-origin POST rows red. None with a traceback.
    ("the V2 list view's Check button starts a check on the server",
     "app/web_ui.py",
     "                # button posts here too since its link (a GET) went.\n"
     "                threading.Thread(target=self._api_check).start()\n",
     "                # button posts here too since its link (a GET) went.\n",
     "test_web_action_matrix.py"),

    ("…do_POST answers the path the V2 Check button posts",
     "app/web_ui.py",
     '            elif path == "/api/check":\n                # The V2 list view\'s',
     '            elif path == "/api/check-gone":\n                # The V2 list view\'s',
     "test_v2_endpoints.py"),

    ("…and the button posts the path do_POST answers",
     "app/static/v2.js",
     "            post('/api/check', {}).then(function () {\n",
     "            post('/api/check_all', {}).then(function () {\n",
     "test_v2_endpoints.py"),

    ("…and a POST /api/check from another site is refused",
     "app/web_ui.py",
     '            if not self._check_csrf():\n'
     '                return self._send_forbidden("CSRF check failed")\n'
     '            path = self._get_path()\n',
     '            if not self._check_csrf() and self._get_path() != "/api/check":\n'
     '                return self._send_forbidden("CSRF check failed")\n'
     '            path = self._get_path()\n',
     "test_web_action_matrix.py"),

    # WB2: the V2 bulk bar's Update fired one /api/update per selected
    # key and dropped the answers; the V2 page showed no banner at all.
    # Measured by hand, each in a copy, none with a traceback: renaming
    # the branch (the per-key loop takes over again) turns 7 checks of
    # test_v2_endpoints red, posting /api/update instead 7, sending
    # only the first key 1, reloading the list instead of following the
    # answer 1, leaving the banner out of the V2 page (handler or shell)
    # 3 each.
    ("the V2 bulk Update has a branch of its own, ahead of the per-key loop",
     "app/static/v2.js",
     "            if (a === 'bulk-update') {\n                // One request",
     "            if (a === 'bulk-update-gone') {\n                // One request",
     "test_v2_endpoints.py"),

    ("…which posts the selection to /api/bulk",
     "app/static/v2.js",
     "                post('/api/bulk', { action: 'update',\n",
     "                post('/api/update', { action: 'update',\n",
     "test_v2_endpoints.py"),

    ("…all of it, joined with commas",
     "app/static/v2.js",
     "names: Array.from(S.selected).join(',') })\n",
     "names: Array.from(S.selected)[0] })\n",
     "test_v2_endpoints.py"),

    ("…and goes to the page the answer was redirected to",
     "app/static/v2.js",
     "                        if (r.redirected) { location.href = r.url; return; }\n",
     "                        if (false) { location.href = r.url; return; }\n",
     "test_v2_endpoints.py"),

    ('the V2 page shows the update banner the table shows',
     'app/web_ui.py',
     '                                 banner=(self._update_banner(t)\n'
     '                                         + _left + _major)),\n',
     '                                 banner=""),\n',
     'test_v2_endpoints.py'),

    ("…and the V2 shell puts it above the list",
     "app/web_v2.py",
     '  {banner}<header class="v2-bar">',
     '  <header class="v2-bar">',
     "test_v2_endpoints.py"),

    # WB3: the Web cleanup button handed the local checker alone to
    # cleanup_guarded and answered 'Settings saved.' whatever happened.
    # Measured by hand, each in a copy, none with a traceback: every
    # mutation below turns its procedure red (1 to 14 checks of
    # test_web_cleanup_hosts, 3 to 5 rows of the Web matrix).
    ('the Web cleanup prunes the hosts it was given, not the local one alone',
     'app/web_ui.py',
     '                    list(targets), checker_for=_ck,\n',
     '                    [None], checker_for=_ck,\n',
     'test_web_cleanup_hosts.py'),

    ('…on several hosts with none posted it asks and prunes nothing',
     'app/web_ui.py',
     '            if not names:\n'
     '                return [], "confirm"\n',
     '            if not names:\n'
     '                return list(multi), None\n',
     'test_web_cleanup_hosts.py'),

    ('…a host it does not manage prunes nothing, not even the local one',
     'app/web_ui.py',
     '                if h is None:\n'
     '                    return [], "host_unknown"\n',
     '                if h is None:\n'
     '                    continue\n',
     'test_web_cleanup_hosts.py'),

    ("…the button's form posts every host its question names",
     'app/web_ui.py',
     '                     f\'value="{_e(",".join(names))}">\')\n',
     '                     f\'value="local">\')\n',
     'test_web_cleanup_hosts.py'),

    ('…and the question names them',
     'app/web_ui.py',
     '            question = t("web_confirm_cleanup_many", count=len(names),\n',
     '            question = t("web_confirm_cleanup", count=len(names),\n',
     'test_web_cleanup_hosts.py'),

    ('…with one host managed the question is the one it was',
     'app/web_ui.py',
     '            _cl_confirm = _asked[0] if _asked else t("web_confirm_cleanup")\n',
     '            _cl_confirm = _asked[0] if _asked else ""\n',
     'test_web_cleanup_hosts.py'),

    ('…the page it asks on has a form posting the hosts it names',
     'app/web_ui.py',
     '                        f\'{field}<button type="submit" class="btn btn-blue \'\n',
     '                        f\'<button type="submit" class="btn btn-blue \'\n',
     'test_web_cleanup_hosts.py'),

    ("…a press lands on the cleanup banner, not 'Settings saved.'",
     'app/web_ui.py',
     '                    self._send_redirect("/settings?cleanup=started")\n',
     '                    self._send_redirect("/settings?saved=1")\n',
     'test_web_cleanup_hosts.py'),

    ('…the Settings page shows that banner',
     'app/web_ui.py',
     '                       + f"""{self._cleanup_banner(t)}\n',
     '                       + f"""\n',
     'test_web_cleanup_hosts.py'),

    ('…which shows the result once the run is done',
     'app/web_ui.py',
     '                            run["queued"] = queued\n'
     '                            run["done"] = not queued\n',
     '                            run["queued"] = queued\n',
     'test_web_cleanup_hosts.py'),

    ('…names the hosts while it still runs',
     'app/web_ui.py',
     '                        if run["hosts"] else t("web_cleanup_running"))\n',
     '                        if False else t("web_cleanup_running"))\n',
     'test_web_cleanup_hosts.py'),

    ("…puts each host's name on its line",
     'app/web_ui.py',
     '                if run["hosts"] and ln["host"]:\n',
     '                if False:\n',
     'test_web_cleanup_hosts.py'),

    ('…turns into a warning when a host failed or was skipped',
     'app/web_ui.py',
     '            bad = any(not ln["ok"] or ln["skipped"] for ln in run["lines"])\n',
     '            bad = False\n',
     'test_web_cleanup_hosts.py'),

    ("…and escapes docker's words",
     'app/web_ui.py',
     '                text = _e(_strip_md(ln["text"])).replace("\\n", "<br>")\n',
     '                text = _strip_md(ln["text"]).replace("\\n", "<br>")\n',
     'test_web_cleanup_hosts.py'),

    ("the Web cleanup tags each host's answer as /cleanup does",
     'app/web_ui.py',
     '                msg = body + bot._host_tag(r.host)\n',
     '                msg = body\n',
     'test_web_action_matrix.py'),

    ('…and a host skipped for a running update stays out of the plugins',
     'app/web_ui.py',
     '                          f": {msg}")\n'
     '                    continue\n',
     '                          f": {msg}")\n',
     'test_web_cleanup_hosts.py'),

    ('the core cleanup marks a host skipped for a running update',
     'app/container_flags.py',
     '                             values={"skipped": True} if ok is None\n',
     '                             values=None if ok is None\n',
     'test_web_cleanup_hosts.py'),

    # Follow-up to T5: a self-update queued behind the lock is handed
    # over by the Web worker once it releases. Dropping the hand-over or
    # running it before the release both turn the two "hands over" rows
    # red, measured. Q14 rewrites this claim and release — re-point the
    # anchor there. Since Q3 the hand-over is the door's `after`.
    ("…and a Web update hands a queued self-update over after its release",
     "app/web_ui.py",
     '            finally:\n'
     '                # The hosts the handler claimed for `keys` (P1).\n'
     '                engine.release_update(after=bot._run_queued_selfupdate,\n'
     '                                      keys=keys)\n',
     '            finally:\n'
     '                # The hosts the handler claimed for `keys` (P1).\n'
     '                engine.release_update(keys=keys)\n',
     "test_web_action_matrix.py"),

    # Q3: the Web worker and the banner's question go through the
    # engine's door. Each one applied by hand in a copy, red without a
    # traceback.
    ("the engine's update_claimed answers what the lock says",
     "app/update_engine.py",
     "        returned; the claim that decides is still `claim_update`.\n"
     "        \"\"\"\n"
     "        return self._update_lock.locked()\n",
     "        returned; the claim that decides is still `claim_update`.\n"
     "        \"\"\"\n"
     "        return False\n",
     "test_update_lock_door.py"),

    # Q14: the Web banner's look at the lock is gone; the handler claims
    # or queues in `_start_web_update` and the worker only gives back.
    ("the Web UI starts no update while somebody else holds the lock",
     "app/web_ui.py",
     "            claimed, outcomes = engine.claim_or_queue_many(keys)\n",
     "            claimed, outcomes = True, []\n",
     "test_update_lock_sites.py"),
    ("the Web UI claims through the engine's door, not the raw lock",
     "app/web_ui.py",
     "            claimed, outcomes = engine.claim_or_queue_many(keys)\n",
     "            claimed, outcomes = "
     "engine._update_lock.acquire(blocking=False), []\n",
     "test_update_lock_sites.py"),
    ("a read of the door's update_claimed is noticed",
     "scripts/test_update_lock_sites.py",
     "                    ops[(rel, qual)].append(DOOR_READ)\n",
     "                    pass\n",
     "test_update_lock_sites.py"),

    # Q14: a Web update click while another update runs is queued, not
    # thrown away, and the page says where it went. Applied by hand in a
    # copy, each red without a traceback.
    ("a busy Web update click is queued and told so, not thrown away",
     "app/web_ui.py",
     "                return self._queue_redirect(outcomes)\n",
     "                return \"/\"\n",
     "test_web_update_feedback.py"),
    ("…a request that does not fit the queue is told it is full",
     "app/web_ui.py",
     "            if \"update_queue_full\" in answers:\n",
     "            if False:\n",
     "test_web_multihost.py"),
    ("…a selection that queued several says how many wait",
     "app/web_ui.py",
     "            if len(waiting) > 1:\n",
     "            if False:\n",
     "test_web_multihost.py"),
    ("…a click on a container already waiting says since when",
     "app/web_ui.py",
     "            if answer == \"update_queued\":\n",
     "            if True:\n",
     "test_web_update_feedback.py"),
    ("…and a click on the container updating now is not a second job",
     "app/web_ui.py",
     "                return \"/?update=same_running\" + (f\"&held={held}\" if held\n",
     "                return \"/?update=queued&pos=0\" + (f\"&held={held}\" if held\n",
     "test_web_update_feedback.py"),
    # Q14b: a key with nothing pending is answered before anything is
    # claimed or queued. Applied by hand in a copy, each red without a
    # traceback.
    ('a Web update click for a container no longer pending is told so, '
     'before anything is claimed or queued',
     'app/web_ui.py',
     '                    if not _left:\n'
     '                        self._send_redirect("/?update=" + _why)\n',
     '                    if False:\n'
     '                        self._send_redirect("/?update=" + _why)\n',
     'test_web_update_feedback.py'),
    ('…a Web bulk update with nothing pending left says so too',
     'app/web_ui.py',
     '                    if not keys:\n'
     '                        self._send_redirect("/?update=" + _why)\n',
     '                    if False:\n'
     '                        self._send_redirect("/?update=" + _why)\n',
     'test_web_action_matrix.py'),
    ('…and of a selection only what is still pending is claimed or queued',
     'app/web_ui.py',
     '                    keys, _why = _still_pending(keys)\n',
     '                    _why = _still_pending(keys)[1]\n',
     'test_web_action_matrix.py'),
    ("…a container on a host nobody manages is told that, not 'gone'",
     'app/web_ui.py',
     '        if named and unknown == named:\n',
     '        if False:\n',
     'test_web_update_feedback.py'),
    ("…another host's entry of the same name is not this one pending",
     'app/web_ui.py',
     '                   for e in _pending.entries_for(entries, [resolved[0]])):\n',
     '                   for e in entries if isinstance(e, dict)):\n',
     'test_web_update_feedback.py'),
    ('…the host nobody manages is still logged where it is dropped',
     'app/web_ui.py',
     "                # The worker's own words for it, said where it is dropped.\n"
     '                print(',
     "                # The worker's own words for it, said where it is dropped.\n"
     '                (',
     'test_web_action_matrix.py'),
    ('…and the status page shows the host-not-managed answer',
     'app/web_ui.py',
     '                        "host_unknown", "pending_unreadable", "held",\n',
     '                        "pending_unreadable", "held",\n',
     'test_web_update_feedback.py'),
    ('…and has its words in every language',
     'app/lang/ja.json',
     '"web_update_host_unknown": "更新は開始されませんでした。Docksentry はこのホストを（もう）管理していません。ページを再読み込みすると現在の一覧が表示されます。"',
     '"web_update_host_unknown": "No update was started: Docksentry does not manage that host (any more). Reload the page for the current list."',
     'test_lang_parity.py'),
    # Review of Q14b: an unreadable pending file was answered `gone`,
    # whose words send the user looking for an update that never ran.
    ('a Web update on an unreadable pending file says it is the file',
     'app/web_ui.py',
     '        if named and unreadable:\n',
     '        if False:\n',
     'test_web_action_matrix.py'),
    ('…while no pending file at all is still nothing to update',
     'app/web_ui.py',
     '        unreadable = loaded is None and bool(path) and os.path.exists(path)\n',
     '        unreadable = loaded is None and bool(path)\n',
     'test_web_update_feedback.py'),
    ('…and a readable file is not called unreadable',
     'app/web_ui.py',
     '        unreadable = loaded is None and bool(path) and os.path.exists(path)\n',
     '        unreadable = bool(path) and os.path.exists(path)\n',
     'test_web_update_feedback.py'),
    ('…a host nobody manages is still told first',
     'app/web_ui.py',
     '        if named and unknown == named:\n'
     '            return [], "host_unknown"\n'
     '        if named and unreadable:\n'
     '            return [], "pending_unreadable"\n',
     '        if named and unreadable:\n'
     '            return [], "pending_unreadable"\n'
     '        if named and unknown == named:\n'
     '            return [], "host_unknown"\n',
     'test_web_update_feedback.py'),
    ('…the status page shows the unreadable answer',
     'app/web_ui.py',
     '                        "host_unknown", "pending_unreadable", "held",\n',
     '                        "host_unknown", "held",\n',
     'test_web_update_feedback.py'),
    ('…and the unreadable answer has its words in every language',
     'app/lang/ja.json',
     '"web_update_pending_unreadable": "更新は開始されませんでした。保留中の更新の一覧を読み込めませんでした。次回のチェックで書き直されます。"',
     '"web_update_pending_unreadable": "No update was started: the list of pending updates could not be read. The next check writes it again."',
     'test_lang_parity.py'),
    # Review of Q14b: that banner promises the next check writes the list
    # again. A pending file that is not UTF-8 made the check raise before
    # it got there, so the promise was false for it.
    ("a check gets past a pending file that is not UTF-8 and writes it again",
     "app/update_checker.py",
     "            # \"pending list unreadable\" banner tells the user to expect.\n"
     "            except (OSError, ValueError):\n",
     "            # \"pending list unreadable\" banner tells the user to expect.\n"
     "            except (OSError, json.JSONDecodeError):\n",
     "test_check_scoped.py"),
    # Review of Q14: the drainer runs one queued key per run, so the
    # batch's group sort never saw two of them and a busy bulk ran a
    # group's dependent before its head.
    ("a queued selection goes on the queue in the order its batch runs",
     "app/update_engine.py",
     "        positions = self.enqueue_updates(self._in_group_order(\n",
     "        positions = self.enqueue_updates((\n",
     "test_web_update_feedback.py"),
    ("…and a busy bulk of a group runs its head first, as a free one does",
     "app/update_engine.py",
     "        positions = self.enqueue_updates(self._in_group_order(\n",
     "        positions = self.enqueue_updates((\n",
     "test_web_action_matrix.py"),
    ("…while the answers stay in the order asked",
     "app/update_engine.py",
     "                        k, None if k in running else positions[k]))\n"
     "            for k in keys]\n",
     "                        k, None if k in running else positions[k]))\n"
     "            for k in self._in_group_order(keys)]\n",
     "test_web_update_feedback.py"),
    ("…containers in no group keep the order they were selected in",
     "app/update_engine.py",
     "                return (0,) + gp if gp else (1, \"\", 0)\n",
     "                return (0,) + gp if gp else (1, k, 0)\n",
     "test_web_update_feedback.py"),
    ("…each host's keys by that host's groups",
     "app/update_engine.py",
     "                groups = host_store(self, h).get_groups() or {}\n",
     "                groups = self.store.get_groups() or {}\n",
     "test_web_update_feedback.py"),
    ("…the hosts in the order they first come up",
     "app/update_engine.py",
     "        for h in hosts:\n            mine = by_host[h]\n",
     "        for h in sorted(hosts):\n            mine = by_host[h]\n",
     "test_web_update_feedback.py"),
    ("…and groups that cannot be read do not refuse the request",
     "app/update_engine.py",
     "                out.extend(mine)\n                continue\n",
     "                raise\n",
     "test_web_update_feedback.py"),
    ("a Web bulk update claims or queues the whole selection at once",
     "app/web_ui.py",
     "                if action == \"update\" and keys:\n",
     "                if False:\n",
     "test_web_multihost.py"),
    ("the Web worker gives back the claim it was handed, even with "
     "nothing to do",
     "app/web_ui.py",
     '            finally:\n'
     '                # The hosts the handler claimed for `keys` (P1).\n'
     '                engine.release_update(after=bot._run_queued_selfupdate,\n'
     '                                      keys=keys)\n',
     '            finally:\n'
     '                pass\n',
     "test_web_multihost.py"),
    ("a Web worker that cannot start gives the claim back",
     "app/web_ui.py",
     '                    # No worker, so nobody else gives the claim back.\n'
     '                    engine.release_update(after=bot._run_queued_selfupdate,\n'
     '                                          keys=keys)\n',
     '                    # No worker, so nobody else gives the claim back.\n'
     '                    pass\n',
     "test_web_update_feedback.py"),
    ("the status page says where a queued click went",
     "app/web_ui.py",
     "                        if _jobs else t(\"web_update_queued\", pos=_unum(\"pos\")))\n",
     "                        if _jobs else t(\"web_update_started\"))\n",
     "test_web_update_feedback.py"),
    ("…and reads the numbers off the URL as numbers only",
     "app/web_ui.py",
     "                    return max(0, int((_uq.get(name) or [\"0\"])[0]))\n",
     "                    return (_uq.get(name) or [\"0\"])[0]\n",
     "test_web_update_feedback.py"),
    ("the Web matrix records what is left on the update queue",
     "scripts/test_web_action_matrix.py",
     "               \"queued\": [k for k, _w in self.engine.queued_updates()],\n",
     "               \"queued\": [],\n",
     "test_web_action_matrix.py"),
    ("a call through a reader helper is still counted with none in app/",
     "scripts/test_update_lock_sites.py",
     "    LOCK_OPS[site] = (\"READER\", [\"update_claimed\"])\n",
     "    LOCK_OPS[site] = (\"DOOR\", [\"update_claimed\"])\n",
     "test_update_lock_sites.py"),

    # Q4: update_running only looks. Applied by hand in a copy, red
    # without a traceback.
    ("update_running only looks at the lock, so a claim landing while "
     "it asks is not refused",
     "app/update_engine.py",
     "        although nobody was updating.\"\"\"\n"
     "        return self._update_lock.locked()\n",
     "        although nobody was updating.\"\"\"\n"
     "        locked = self._update_lock.acquire(blocking=False)\n"
     "        if locked:\n"
     "            self._update_lock.release()\n"
     "            return False\n"
     "        return True\n",
     "test_update_lock_door.py"),
    ("…and T6 lists update_running as a reader, not a probe",
     "app/update_engine.py",
     "        although nobody was updating.\"\"\"\n"
     "        return self._update_lock.locked()\n",
     "        although nobody was updating.\"\"\"\n"
     "        if self._update_lock.acquire(blocking=False):\n"
     "            self._update_lock.release()\n"
     "        return self._update_lock.locked()\n",
     "test_update_lock_sites.py"),

    # The update-lock sites (core split, T6). A claim added anywhere in
    # app/ shows up as an unlisted function in the AST enumeration; the
    # construction line is the anchor because the claim/release slices
    # replace every site but keep the one lock.
    ("a new place that takes the update lock is noticed",
     "app/update_engine.py",
     '        self._update_lock = HostLocks()\n',
     '        self._update_lock = HostLocks()\n'
     '        self._update_lock.acquire(blocking=False)\n'
     '        self._update_lock.release()\n',
     "test_update_lock_sites.py"),

    # Follow-up to T6: asking the lock through a reader helper is counted
    # per caller. Since Q14 took the Web's `_update_lock_held` away, the
    # count is shown on a snippet with a reader listed for the walk.
    ("…and so is a new place that asks it through a reader helper",
     "scripts/test_update_lock_sites.py",
     "                        helpers[(rel, qual, c)] += 1\n",
     "                        pass\n",
     "test_update_lock_sites.py"),

    # selfupdate.start stays a raw claim by design (Q3), so this anchor
    # survives the split. Dropping the queue turns QUEUE_SELF into REJECT.
    ("a self-update asked for while the lock is held is remembered",
     "app/selfupdate.py",
     "        ctx._queued_selfupdate = (target, reply_to) if reply_to else (target,)\n",
     "        ctx._queued_selfupdate = None\n",
     "test_update_lock_sites.py"),

    # Discord's worker-pool refusal: not the update lock, and nothing in
    # the split moves it. Swapping the key is a busy sentence the list
    # does not know.
    ("a new busy sentence anywhere in app/ is noticed",
     "app/discord_bot.py",
     'self.t("chan_busy_capacity")',
     'self.t("chan_update_busy")',
     "test_update_lock_sites.py"),

    ("…the lock-site drive still sees the work a claim does",
     "scripts/test_update_lock_sites.py",
     '            WORK.append((f"update_container@{host}:{name}",\n'
     "                         self.lock.locked()))\n",
     "            pass\n",
     "test_update_lock_sites.py"),

    # Q1: the engine's door to the update lock. Telegram's six claims go
    # through it; the promises are the door's own.
    ("the update lock stays held while the self-update swaps",
     "app/update_engine.py",
     '        if not swap:\n'
     '            names = _claim_host_names(keys, hosts)\n',
     '        if True:\n'
     '            names = _claim_host_names(keys, hosts)\n',
     "test_update_lock_door.py"),

    ("…and a swap flag that raises does not keep it held instead",
     "app/update_engine.py",
     "        try:\n"
     '            swap = bool(getattr(self, "_swap_in_flight", False))\n'
     "        except Exception:\n"
     "            swap = False\n",
     "        swap = bool(self._swap_in_flight)\n",
     "test_update_lock_door.py"),

    ("giving back a lock nobody holds never raises out of a finally",
     "app/update_engine.py",
     "            except RuntimeError:\n"
     '                print("release_update: the update lock was not held "\n',
     "            except ZeroDivisionError:\n"
     '                print("release_update: the update lock was not held "\n',
     "test_update_lock_door.py"),

    ("…what comes after a flow runs once it has given the lock back",
     "app/update_engine.py",
     "            if after is not None:\n"
     "                after()\n",
     "            pass\n",
     "test_update_lock_door.py"),

    ("a claim on the update lock never waits",
     "app/update_engine.py",
     '            return lock.acquire(blocking=False)\n',
     '            return lock.acquire(timeout=1)\n',
     "test_update_lock_door.py"),

    ("giving back a lock nobody holds leaves it free for the next claim",
     "app/update_engine.py",
     "                print(\"release_update: the update lock was not held \"\n"
     "                      \"— nothing to give back\")\n",
     "                print(\"release_update: the update lock was not held \"\n"
     "                      \"— nothing to give back\")\n"
     "                self._update_lock.acquire()\n",
     "test_update_lock_door.py"),

    ("the door keeps no state of its own next to the lock",
     "app/update_engine.py",
     '            return lock.acquire(blocking=False)\n',
     '            self._door_claims = 1\n'
     '            return lock.acquire(blocking=False)\n',
     "test_update_lock_door.py"),

    ("…and a `with update_claim()` that lost gives back nobody's lock",
     "app/update_engine.py",
     '            if claimed:\n'
     '                self.release_update(after=after, keys=keys, hosts=hosts)\n',
     '            if True:\n'
     '                self.release_update(after=after, keys=keys, hosts=hosts)\n',
     "test_update_lock_door.py"),

    ("the bot's update lock is the engine's, not one of its own",
     "app/telegram_bot.py",
     "        return self.engine._update_lock\n",
     "        return threading.Lock()\n",
     "test_update_lock_door.py"),

    ("…and the bot's update_running reads the engine's",
     "app/telegram_bot.py",
     "        return self.engine.update_running\n",
     "        return False\n",
     "test_update_lock_door.py"),

    ("a new caller of the update-lock door is noticed",
     "scripts/test_update_lock_sites.py",
     "                    elif c in (DOOR_CLAIM, DOOR_RELEASE) or (\n",
     "                    elif False and (\n",
     "test_update_lock_sites.py"),

    ("…including one that spells it as a with block",
     "scripts/test_update_lock_sites.py",
     "                        if isinstance(e, ast.Call) \\\n"
     "                                and _callee(e) == DOOR_WITH:\n",
     "                        if False:\n",
     "test_update_lock_sites.py"),

    ("…and which sentence a busy site picked",
     "scripts/test_update_lock_sites.py",
     "            KEYS.append(key)\n",
     "            pass\n",
     "test_update_lock_sites.py"),

    # A1: which hosts a command reaches is decided once, in the core, and
    # Telegram only parses and renders. Both halves of the no-host rule
    # sit on one line of targets_for, so each gets its own mutation.
    # Since D12 that line reads `stays_local`, which knows all six modes.
    ("a read with no host named reaches every host",
     "app/container_flags.py",
     "        return ([registry.local] if local else list(registry)), None\n",
     "        return ([registry.local] if local else [registry.local]), None\n",
     "test_target_resolution_shared.py"),

    ("…and a write with no host named stays on the local one",
     "app/container_flags.py",
     "        return ([registry.local] if local else list(registry)), None\n",
     "        return (list(registry) if local else list(registry)), None\n",
     "test_target_resolution_shared.py"),

    ("a target mode the core does not know is refused, not read as a write",
     "app/container_flags.py",
     "    if mode not in TARGET_MODES:\n",
     "    if False:\n",
     "test_target_resolution_shared.py"),

    ("a one-host install's @-token stays in the text, unparsed",
     "app/telegram_bot.py",
     "        if not self._multi():\n"
     "            return Aim(arg_text, None, False, None)\n"
     "        import container_flags\n",
     "        import container_flags\n",
     "test_target_resolution_shared.py"),

    # D12: Telegram's dispatcher picks the hosts by the command's declared
    # targeting and hands them on; the three modes the core learnt with it
    # each get a mutation of their own, through T2's real dispatch.
    ("a flag command with nothing named lists every host",
     "app/container_flags.py",
     "    if mode == \"list_read_else_write\":\n        return not listing\n",
     "    if mode == \"list_read_else_write\":\n        return True\n",
     "test_telegram_dispatch_matrix.py"),

    ("…which the flag-list procedure sees in the core",
     "app/container_flags.py",
     "    if mode == \"list_read_else_write\":\n        return not listing\n",
     "    if mode == \"list_read_else_write\":\n        return True\n",
     "test_flag_list_multihost.py"),

    ("…and once a container is named it sets on the local host only",
     "app/container_flags.py",
     "    if mode == \"list_read_else_write\":\n        return not listing\n",
     "    if mode == \"list_read_else_write\":\n        return False\n",
     "test_telegram_dispatch_matrix.py"),

    ("/unpin, /note and /setlink stay on the local host when none is named",
     "app/container_flags.py",
     "    return mode in (\"write\", \"write_strict\")\n",
     "    return mode in (\"write\",)\n",
     "test_telegram_dispatch_matrix.py"),

    ("/cleanup with no host named frees space on every host",
     "app/container_flags.py",
     "    return mode in (\"write\", \"write_strict\")\n",
     "    return mode in (\"write\", \"write_strict\", \"all_default\")\n",
     "test_telegram_dispatch_matrix.py"),

    ("Telegram aims a command by its declared targeting, not as a read",
     "app/telegram_bot.py",
     "        return self._aim(spec.targeting,\n",
     "        return self._aim(\"read\",\n",
     "test_telegram_dispatch_matrix.py"),

    ("…and says it stayed local exactly when no host was named on a write",
     "app/telegram_bot.py",
     "                   target is None and container_flags.stays_local(\n",
     "                   target is not None and container_flags.stays_local(\n",
     "test_telegram_dispatch_matrix.py"),

    ("…and the local-only hint follows that",
     "app/telegram_bot.py",
     "                if aim.defaulted_to_local else \"\")\n",
     "                if False else \"\")\n",
     "test_telegram_dispatch_matrix.py"),

    ("a command that picks no host is handed no aim",
     "app/telegram_bot.py",
     "        if spec is None or spec.targeting == \"none\":\n            return None\n",
     "        if spec is None:\n            return None\n",
     "test_target_resolution_shared.py"),

    ("an alias aims as its command is declared (/dryrun as /check)",
     "app/commands.py",
     "        if c.name == word or word in c.aliases:\n",
     "        if c.name == word:\n",
     "test_target_resolution_shared.py"),

    ("the bare /status overview reads the dispatcher's hosts",
     "app/telegram_bot.py",
     "        if status_targets is None:\n"
     "            # Bare `/status` — every managed host (#7); None on a\n"
     "            # single-host install, i.e. just the local machine.\n"
     "            status_targets = aim.targets\n",
     "        if status_targets is None:\n"
     "            # Bare `/status` — every managed host (#7); None on a\n"
     "            # single-host install, i.e. just the local machine.\n"
     "            status_targets = [self.hosts.local] if self._multi() else None\n",
     "test_telegram_dispatch_matrix.py"),

    # The host error is the command's to send, not the dispatcher's:
    # /check looks at the lock first. Sent up front, `/check @typo` while
    # an update runs would name the host instead of saying busy.
    ("while an update runs, /check @typo says busy before the unknown host",
     "app/telegram_bot.py",
     "    def _cmd_check_arg(self, text, checker, scheduler, user_id, *, aim):\n",
     "    def _cmd_check_arg(self, text, checker, scheduler, user_id, *, aim):\n"
     "        if aim.error:\n"
     "            self.send_message(aim.error)\n"
     "            return\n",
     "test_telegram_dispatch_matrix.py"),

    # A2: Discord reads go through the same core on multi, and `all` is
    # the every-host sentinel there. Handing the core the raw name makes
    # `host: all` an unknown host again.
    ("Discord `host: all` on a read reaches every host (multi-host)",
     "app/discord_bot.py",
     "        targets, fatal = container_flags.targets_for(\n"
     "            mode, self.hosts, self._host_token(name), listing=listing)\n",
     "        targets, fatal = container_flags.targets_for(\n"
     "            mode, self.hosts, name, listing=listing)\n",
     "test_target_resolution_shared.py"),

    ("…and the Discord matrix sees it: `host: all` rows equal the no-host rows",
     "app/discord_bot.py",
     "        targets, fatal = container_flags.targets_for(\n"
     "            mode, self.hosts, self._host_token(name), listing=listing)\n",
     "        targets, fatal = container_flags.targets_for(\n"
     "            mode, self.hosts, name, listing=listing)\n",
     "test_discord_dispatch_matrix.py"),

    ("Discord's `all` is `all` in any case, for reads and writes",
     "app/discord_bot.py",
     '        return ALL_HOSTS if name.strip().lower() == "all" else name\n',
     '        return ALL_HOSTS if name == "all" else name\n',
     "test_target_resolution_shared.py"),

    ("a one-host Discord read keeps its own path; `all` stays unknown there",
     "app/discord_bot.py",
     '        if not getattr(self.hosts, "is_multi", False):\n',
     "        if False:\n",
     "test_target_resolution_shared.py"),

    ("Discord autocomplete with `host: all` asks the local host only",
     "app/discord_bot.py",
     "        named = self._host_token(host_name) not in (None, hostslib.ALL_HOSTS)\n",
     "        named = bool(host_name)\n",
     "test_target_resolution_shared.py"),

    # …which only holds while no host can be called `all`. The host list
    # drops one at load and says so in the log.
    ("the log says why a host named `all` was dropped at load",
     "app/config.py",
     '            print(f"DOCKER_HOSTS: skipping {entry!r} — {name!r} is reserved: "\n',
     '            (f"DOCKER_HOSTS: skipping {entry!r} — {name!r} is reserved: "\n',
     "test_docker_hosts.py"),

    # The host walk lives once, in hosts.walk (W1); the Web UI's
    # _host_views is its first caller.
    ("a host found dead is not waited for again within its cooldown",
     "app/hosts.py",
     "            if left > 0:\n                skip[i] = (cached, int(left))\n",
     "            if False:\n                skip[i] = (cached, int(left))\n",
     "test_dead_host_memory.py"),

    ("the status page skips a host still in its cooldown, via the walk",
     "app/hosts.py",
     "            if left > 0:\n                skip[i] = (cached, int(left))\n",
     "            if False:\n                skip[i] = (cached, int(left))\n",
     "test_host_views_parallel.py"),

    ("the walk remembers a host that did not answer",
     "app/hosts.py",
     "            mark_unreachable(host.name, why)\n",
     "            pass\n",
     "test_dead_host_memory.py"),

    ("the walk forgets a host's failures once it answers",
     "app/hosts.py",
     "        mark_reachable(host.name)\n        walked.append",
     "        walked.append",
     "test_dead_host_memory.py"),

    ("the walk asks at most eight hosts at once",
     "app/hosts.py",
     "        workers = min(max_workers, MAX_WALK_WORKERS, len(todo))\n",
     "        workers = len(todo)\n",
     "test_dead_host_memory.py"),

    ("a walk with use_cache=False asks a host inside its cooldown",
     "app/hosts.py",
     "        if use_cache:\n",
     "        if True:\n",
     "test_dead_host_memory.py"),

    ("a skipped host's retry_in is whole seconds, rounded down",
     "app/hosts.py",
     "                skip[i] = (cached, int(left))\n",
     "                skip[i] = (cached, int(left) + 1)\n",
     "test_dead_host_memory.py"),

    ("a caller's max_workers cannot lift the walk above eight",
     "app/hosts.py",
     "        workers = min(max_workers, MAX_WALK_WORKERS, len(todo))\n",
     "        workers = min(max_workers, len(todo))\n",
     "test_dead_host_memory.py"),

    ("a skipped host keeps its place in the walk's order",
     "app/hosts.py",
     "    return walked\n",
     "    walked.sort(key=lambda w: not w.skipped)\n    return walked\n",
     "test_dead_host_memory.py"),

    ("use_cache=False still remembers a host that fails",
     "app/hosts.py",
     "            mark_unreachable(host.name, why)\n",
     "            if use_cache:\n                mark_unreachable(host.name, why)\n",
     "test_dead_host_memory.py"),

    ("use_cache=False still forgets a host that answers",
     "app/hosts.py",
     "        mark_reachable(host.name)\n        walked.append",
     "        if use_cache:\n            mark_reachable(host.name)\n        walked.append",
     "test_dead_host_memory.py"),

    ("the status page hands the walk its own words for a dead host",
     "app/web_ui.py",
     "                    describe=self._why):\n",
     "                    describe=str):\n",
     "test_dead_host_memory.py"),

    # Finding a container across hosts (W2): unreachable is named, never
    # folded into "not found". test_find_on_hosts drives the core; since
    # W3 Telegram's /status, /check and /update <name> call it too.
    ('a host that does not answer is named, not called empty',
     'app/container_flags.py',
     '    if rc != 0:\n        return None, None, (rc, getattr(result, "stderr", "") or "")\n',
     '    if False:\n        return None, None, (rc, getattr(result, "stderr", "") or "")\n',
     'test_find_on_hosts.py'),

    ("a glob on a host that does not answer is unreachable, not 'no match'",
     'app/lifecycle.py',
     '    if rc != 0:\n        return [], (rc, getattr(result, "stderr", "") or "")\n',
     '    if False:\n        return [], (rc, getattr(result, "stderr", "") or "")\n',
     'test_find_on_hosts.py'),

    ("a backend that raises is the checked resolver's failure, not a crash",
     'app/container_flags.py',
     '    except Exception as e:                                  # noqa: BLE001\n        return None, None, e\n',
     '    except ZeroDivisionError as e:                          # noqa: BLE001\n        return None, None, e\n',
     'test_find_on_hosts.py'),

    ('find_on_hosts never raises for a host, whatever it throws',
     'app/container_flags.py',
     '        except Exception as e:                              # noqa: BLE001\n            backend, failure = None, e\n',
     '        except ZeroDivisionError as e:                      # noqa: BLE001\n            backend, failure = None, e\n',
     'test_find_on_hosts.py'),

    ("a host with no backend is chan_no_backend, not unreachable",
     'app/container_flags.py',
     '        elif backend is None:\n            reply = Reply("chan_no_backend", ok=False)\n',
     '        elif False:\n            reply = Reply("chan_no_backend", ok=False)\n',
     'test_find_on_hosts.py'),

    ("a caller's mistake raises from find_on_hosts, it is no dead host",
     'app/container_flags.py',
     '            name, reply, failure = resolve_container_checked(\n                arg, backend=backend, timeout=probe)\n',
     '            try:\n                name, reply, failure = resolve_container_checked(\n                    arg, backend=backend, timeout=probe)\n            except Exception as e:                          # noqa: BLE001\n                name, reply, failure = None, None, e\n',
     'test_find_on_hosts.py'),

    ("a bare non-zero exit is named in the reader's language",
     'app/container_flags.py',
     '                        else _exit_text(rc, t))\n',
     '                        else _exit_text(rc, None))\n',
     'test_find_on_hosts.py'),

    ('find_on_hosts hands every host to on_host',
     'app/container_flags.py',
     '        if on_host is not None:\n            on_host(HostFind(host, tuple(names), reply, gone))\n',
     '        pass\n',
     'test_find_on_hosts.py'),

    ("an unreachable host's SSH hint is in the reader's language",
     'app/container_flags.py',
     '                hint = hostdiag.hint(getattr(host, "endpoint", ""), raw,\n                                     t=t) or ""\n',
     '                hint = hostdiag.hint(getattr(host, "endpoint", ""), raw,\n                                     t=None) or ""\n',
     'test_find_on_hosts.py'),

    ("a dead host's error says how long we waited, not the argv",
     'app/container_flags.py',
     '                text = _human(failure, t)\n',
     '                text = str(failure)\n',
     'test_find_on_hosts.py'),

    ("nothing found anywhere answers with the first host's Reply",
     'app/container_flags.py',
     '        return self.errors[0] if self.errors else None\n',
     '        return None\n',
     'test_find_on_hosts.py'),

    ("a per-host 'not found' says which host it is about",
     'app/container_flags.py',
     '            reply = replace(reply, host=host, host_is_local=_is_local(host))\n',
     '            reply = reply\n',
     'test_find_on_hosts.py'),

    ("a plain name on two hosts is found on both, not just the first",
     'app/container_flags.py',
     '            found.append((host, tuple(names)))\n',
     '            if is_glob or not found:\n                found.append((host, tuple(names)))\n',
     'test_find_on_hosts.py'),

    # W3: Telegram's plain-name /status, /check and /update go through
    # find_on_hosts, so the W2 promise now guards a production path and
    # the Telegram matrix sees it break.
    ("…and Telegram says a refused host is unreachable, not 'not found'",
     'app/container_flags.py',
     '    if rc != 0:\n        return None, None, (rc, getattr(result, "stderr", "") or "")\n',
     '    if False:\n        return None, None, (rc, getattr(result, "stderr", "") or "")\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /check and /update <name> keep an unreachable host apart from 'not found'",
     'app/telegram_bot.py',
     '        if found.unreachable:\n            return [], None, found.unreachable[0]\n',
     '        if found.unreachable:\n            return [], self.t("resolve_not_found", name=arg), None\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /status <name> names the hosts that did not answer",
     'app/telegram_bot.py',
     '                on_host=_show, t=self.t).unreachable\n',
     '                on_host=_show, t=self.t).unreachable[:0]\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /check <name> names the hosts that did not answer",
     'app/telegram_bot.py',
     '                 for gone in (unreachable if in_status else ())]\n',
     '                 for gone in ()]\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /update <name> names the hosts that did not answer",
     'app/telegram_bot.py',
     '        # the lookup ends, before anything is checked or updated.\n'
     '        tail = self._lookup_tail(bool(selections), first_err, unreachable)\n',
     '        # the lookup ends, before anything is checked or updated.\n'
     '        tail = self._lookup_tail(bool(selections), first_err, [])\n',
     'test_telegram_dispatch_matrix.py'),

    ("found nowhere that answered: Telegram's 'not found' leads the unreachable lines",
     'app/telegram_bot.py',
     '        lines = [] if found_any or not first_err else [first_err]\n',
     '        lines = []\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram shows an unreachable host's SSH hint under its line",
     'app/telegram_bot.py',
     '                         + ("\\n" + gone.hint if gone.hint else ""))\n',
     '                         + "")\n',
     'test_telegram_dispatch_matrix.py'),

    # The behavioural half of command_host_coverage drives /logs and
    # /audit through _handle_message now. Both mutations keep the text
    # the static half looks for (`backend_for=self._backend_for`), so
    # only a real dispatch to a remote-only container sees them; the old
    # hand-built sweep stayed green under both (measured on 1403ec1).
    ("Telegram /logs <name> looks on every host the token names",
     "app/telegram_bot.py",
     "            log_targets or [None], backend_for=self._backend_for,",
     "            [None], backend_for=self._backend_for,",
     "test_command_host_coverage.py"),

    ("Telegram /audit <name> looks on every host the token names",
     "app/telegram_bot.py",
     "            audit_targets or [None], backend_for=self._backend_for,",
     "            [None], backend_for=self._backend_for,",
     "test_command_host_coverage.py"),

    # W3d: Discord /status <container> names a dead or refused host as
    # unreachable and never answers "not found" for it. Two lines carry
    # that: the lookup error is not the answer, and the overview it
    # falls into writes the unreachable line. Measured on f713111, the
    # plan expected "not found" there and it was not.
    ("Discord /status <container>: a lookup error falls into the overview, "
     "never the answer",
     "app/discord_bot.py",
     "                name, err = self._resolve_container(wanted, backend, host)\n"
     "                if err:\n",
     "                name, err = self._resolve_container(wanted, backend, host)\n"
     "                if err:\n"
     "                    return err\n",
     "test_discord_dispatch_matrix.py"),

    # The handler raising there is caught by the dispatcher and still
    # makes one edit ("Something went wrong"), so the W3d "nothing
    # raised" check has to look at the log line, not only at `raised`.
    ("Discord /status <container>: a lookup error never ends in "
     "\"Something went wrong\"",
     "app/discord_bot.py",
     "                name, err = self._resolve_container(wanted, backend, host)\n"
     "                if err:\n",
     "                name, err = self._resolve_container(wanted, backend, host)\n"
     "                if err:\n"
     "                    raise RuntimeError(err)\n",
     "test_discord_dispatch_matrix.py"),

    ('Discord /status: a host that does not answer the overview is named unreachable',
     'app/discord_bot.py',
     '                _g = gone[host_name]\n'
     '                lines.append(self._dead_line(_g.host or host,\n'
     '                                             _g.raw or _g.why)\n'
     '                             + ("\\n" + _g.hint if _g.hint else ""))\n',
     '                pass\n',
     'test_discord_dispatch_matrix.py'),

    # W4: Telegram's glob /status, /check and /update go through
    # find_on_hosts too, so a dead or refused host is named instead of
    # reading as "no containers match". The two failure lines of
    # match_glob_checked now guard a chat path, and the two glob call
    # sites each get a mutation that puts the old shortcut back.
    ("…and Telegram says a refused host is unreachable for a glob, not 'no match'",
     'app/lifecycle.py',
     '    if rc != 0:\n        return [], (rc, getattr(result, "stderr", "") or "")\n',
     '    if False:\n        return [], (rc, getattr(result, "stderr", "") or "")\n',
     'test_telegram_dispatch_matrix.py'),

    ("…and Telegram says a dead host is unreachable for a glob, not 'no match'",
     'app/lifecycle.py',
     '    except Exception as e:                                  # noqa: BLE001\n'
     '        return [], e\n',
     '    except Exception as e:                                  # noqa: BLE001\n'
     '        return [], None\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /check and /update <glob> keep an unreachable host apart from 'no match'",
     'app/telegram_bot.py',
     '        /update leaves it False: a write always asks."""\n'
     '        import container_flags\n',
     '        /update leaves it False: a write always asks."""\n'
     '        if self._is_glob(arg):\n'
     '            import lifecycle\n'
     '            names = lifecycle.match_glob(arg, backend=backend or self.backend)\n'
     '            if not names:\n'
     '                return [], self.t("glob_no_match", pattern=arg), None\n'
     '            return names, None, None\n'
     '        import container_flags\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /status <glob> names the hosts that did not answer",
     'app/telegram_bot.py',
     '                on_host=_show, t=self.t).unreachable\n',
     '                on_host=_show, t=self.t).unreachable[:0 if glob else None]\n',
     'test_telegram_dispatch_matrix.py'),

    # W5: the /status overview's host walk moved out of Telegram into
    # status_render.collect_overview, unchanged. Each line of the walk
    # that decides what the overview says about a host gets broken here,
    # and test_status_overview_core drives the walk on T2's hosts.
    ("the /status overview lists a host whose ps raises (dead host) as unreachable",
     'app/status_render.py',
     '            ids_p = _b.run(["ps", "-q"], timeout=10)\n'
     '        except Exception as _e:\n'
     '            _mark_unreachable(_host, clip(str(_e)))\n',
     '            ids_p = _b.run(["ps", "-q"], timeout=10)\n'
     '        except Exception as _e:\n'
     '            pass\n',
     'test_status_overview_core.py'),

    ("…and a host whose ps exits non-zero (refused SSH) too",
     'app/status_render.py',
     '        if getattr(ids_p, "returncode", 0) != 0:\n',
     '        if False:\n',
     'test_status_overview_core.py'),

    ("…and a host whose inspect raises",
     'app/status_render.py',
     '            ins_p = _b.run(["inspect", *ids], timeout=10)\n'
     '        except Exception as _e:\n'
     '            _mark_unreachable(_host, clip(str(_e)))\n',
     '            ins_p = _b.run(["inspect", *ids], timeout=10)\n'
     '        except Exception as _e:\n'
     '            pass\n',
     'test_status_overview_core.py'),

    ("the /status overview asks each host's ps for ten seconds, not the backend's 30",
     'app/status_render.py',
     '_b.run(["ps", "-q"], timeout=10)',
     '_b.run(["ps", "-q"], timeout=30)',
     'test_status_overview_core.py'),

    ("…and its inspect for ten seconds",
     'app/status_render.py',
     '_b.run(["inspect", *ids], timeout=10)',
     '_b.run(["inspect", *ids], timeout=30)',
     'test_status_overview_core.py'),

    ("an unreachable host in the /status overview gets its SSH hint in the reader's language",
     'app/status_render.py',
     '_h = hostdiag.hint(getattr(_host, "endpoint", ""), _why, t=t)',
     '_h = hostdiag.hint(getattr(_host, "endpoint", ""), _why, t=None)',
     'test_status_overview_core.py'),

    ("…and a hint that raises costs the hint, not the overview",
     'app/status_render.py',
     '        try:\n'
     '            import hostdiag\n'
     '            _h = hostdiag.hint(getattr(_host, "endpoint", ""), _why, t=t)\n'
     '            if _h:\n'
     '                _why += "\\n" + _h\n'
     '        except Exception:\n'
     '            pass\n',
     '        if True:\n'
     '            import hostdiag\n'
     '            _h = hostdiag.hint(getattr(_host, "endpoint", ""), _why, t=t)\n'
     '            if _h:\n'
     '                _why += "\\n" + _h\n',
     'test_status_overview_core.py'),

    ("a single-host install's unreachable daemon is called local in the overview",
     'app/status_render.py',
     '            getattr(_host, "name", "") or LOCAL_HOST, _why,\n',
     '            getattr(_host, "name", ""), _why,\n',
     'test_status_overview_core.py'),

    ("a refused host with nothing on stderr says its exit code",
     'app/status_render.py',
     '                or f"exit {ids_p.returncode}")\n',
     '                or "")\n',
     'test_status_overview_core.py'),

    ("a refused host's words are clipped like every other host line",
     'app/status_render.py',
     '                clip(getattr(ids_p, "stderr", "") or "")\n',
     '                (getattr(ids_p, "stderr", "") or "")\n',
     'test_status_overview_core.py'),

    ("…and so are a raising ps's",
     'app/status_render.py',
     '            ids_p = _b.run(["ps", "-q"], timeout=10)\n'
     '        except Exception as _e:\n'
     '            _mark_unreachable(_host, clip(str(_e)))\n',
     '            ids_p = _b.run(["ps", "-q"], timeout=10)\n'
     '        except Exception as _e:\n'
     '            _mark_unreachable(_host, str(_e))\n',
     'test_status_overview_core.py'),

    ("…and a raising inspect's",
     'app/status_render.py',
     '            ins_p = _b.run(["inspect", *ids], timeout=10)\n'
     '        except Exception as _e:\n'
     '            _mark_unreachable(_host, clip(str(_e)))\n',
     '            ins_p = _b.run(["inspect", *ids], timeout=10)\n'
     '        except Exception as _e:\n'
     '            _mark_unreachable(_host, str(_e))\n',
     'test_status_overview_core.py'),

    ("an inspect that answers null leaves the overview standing",
     'app/status_render.py',
     '_cfgs = json.loads(ins_p.stdout) or []',
     '_cfgs = json.loads(ins_p.stdout)',
     'test_status_overview_core.py'),

    ("the /status overview walks the hosts in registry order",
     'app/status_render.py',
     '    for _host in (targets or [None]):\n',
     '    for _host in reversed(targets or [None]):\n',
     'test_status_overview_core.py'),

    ("Telegram /status renders what the core walk found",
     'app/telegram_bot.py',
     '        inspected, unreachable = status_render.collect_overview(\n'
     '            status_targets, backend_for=self._backend_for, t=self.t,\n'
     '            use_cache=True)\n',
     '        inspected, unreachable = [], []\n',
     'test_status_overview_core.py'),

    ("…and so do T2's /status rows",
     'app/telegram_bot.py',
     '        inspected, unreachable = status_render.collect_overview(\n'
     '            status_targets, backend_for=self._backend_for, t=self.t,\n'
     '            use_cache=True)\n',
     '        inspected, unreachable = [], []\n',
     'test_telegram_dispatch_matrix.py'),

    # W5d: Discord's /status overview walks collect_overview too, so both
    # chats list the same containers and a dead or refused host carries
    # its SSH hint. T4's W5d checks compare Discord's answer with
    # Telegram's own /status in the same world.
    ("Discord /status lists pinned and excluded containers, like Telegram",
     'app/discord_bot.py',
     '                nm = (cfg.get("Name") or "?").lstrip("/")\n',
     '                nm = (cfg.get("Name") or "?").lstrip("/")\n'
     '                if nm not in {c["name"] for c in self._checker_for(host)\n'
     '                              .get_running_containers(include_self=True)}:\n'
     '                    continue\n',
     'test_discord_dispatch_matrix.py'),

    ("…and test_status_parity sees a Discord back on the update path's list",
     'app/discord_bot.py',
     '                nm = (cfg.get("Name") or "?").lstrip("/")\n',
     '                nm = (cfg.get("Name") or "?").lstrip("/")\n'
     '                if nm not in {c["name"] for c in self._checker_for(host)\n'
     '                              .get_running_containers(include_self=True)}:\n'
     '                    continue\n',
     'test_status_parity.py'),

    ("Discord /status lists containers opted out by docksentry label",
     'app/discord_bot.py',
     '                nm = (cfg.get("Name") or "?").lstrip("/")\n',
     '                nm = (cfg.get("Name") or "?").lstrip("/")\n'
     '                lab = (cfg.get("Config") or {}).get("Labels") or {}\n'
     '                if lab.get("docksentry.enable") == "false" or lab.get("docksentry.exclude") == "true":\n'
     '                    continue\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /status lists EXCLUDE_CONTAINERS, on one host and on many",
     'app/discord_bot.py',
     '                nm = (cfg.get("Name") or "?").lstrip("/")\n',
     '                nm = (cfg.get("Name") or "?").lstrip("/")\n'
     '                if nm in (self.config.exclude_containers or ()):\n'
     '                    continue\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /status lists the container that answers it",
     'app/discord_bot.py',
     '                nm = (cfg.get("Name") or "?").lstrip("/")\n',
     '                nm = (cfg.get("Name") or "?").lstrip("/")\n'
     '                if cfg.get("Id", "")[:12] == __import__("os").environ.get("HOSTNAME"):\n'
     '                    continue\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /status puts the SSH hint under an unreachable host's line",
     'app/discord_bot.py',
     '                             + ("\\n" + _g.hint if _g.hint else ""))\n',
     '                             )\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /status <name> that does not resolve still narrows the overview",
     'app/discord_bot.py',
     '                if wanted and wanted.lower() not in nm.lower():\n'
     '                    continue\n'
     '                lines.append(status_render.overview_line(\n',
     '                lines.append(status_render.overview_line(\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /status overview keeps the image's version label",
     'app/discord_bot.py',
     'nm, container_info.state_of(self._backend_for(host), cfg),',
     'nm, dict(container_info.state_of(self._backend_for(host), cfg), version=""),',
     'test_discord_dispatch_matrix.py'),

    ("…and test_status_parity drives that label through Discord too",
     'app/discord_bot.py',
     'nm, container_info.state_of(self._backend_for(host), cfg),',
     'nm, dict(container_info.state_of(self._backend_for(host), cfg), version=""),',
     'test_status_parity.py'),

    ("…and each line is the shared overview line",
     'app/discord_bot.py',
     '                lines.append(status_render.overview_line(\n'
     '                    nm, container_info.state_of(self._backend_for(host), cfg),\n'
     '                    host_tag=tag))\n',
     '                lines.append(f"{nm}{tag}")\n',
     'test_status_parity.py'),

    # W6: Telegram's four check walks are container_flags.check_on_hosts.
    ("a single-host install's check still raises as it always did",
     'app/container_flags.py',
     '            if alone and raise_alone:\n                raise\n',
     '            if False:\n                raise\n',
     'test_check_on_hosts.py'),

    ("one host failing its check does not stop the others (Telegram)",
     'app/container_flags.py',
     '            updates, error = None, e\n',
     '            raise\n',
     'test_telegram_dispatch_matrix.py'),

    ("the check walk asks for a hint only when the caller wants one",
     'app/container_flags.py',
     '        if error is not None and hint:\n',
     '        if error is not None:\n',
     'test_check_on_hosts.py'),

    ("…in the reader's language",
     'app/container_flags.py',
     '                why = hostdiag.hint(getattr(host, "endpoint", ""), error,\n'
     '                                    t=t) or ""\n',
     '                why = hostdiag.hint(getattr(host, "endpoint", ""), error,\n'
     '                                    t=None) or ""\n',
     'test_check_on_hosts.py'),

    ("…and a hint that throws costs the hint, not the check",
     'app/container_flags.py',
     '            try:\n'
     '                import hostdiag\n'
     '                why = hostdiag.hint(getattr(host, "endpoint", ""), error,\n'
     '                                    t=t) or ""\n'
     '            except Exception:                               # noqa: BLE001\n'
     '                why = ""\n',
     '            import hostdiag\n'
     '            why = hostdiag.hint(getattr(host, "endpoint", ""), error,\n'
     '                                t=t) or ""\n',
     'test_check_on_hosts.py'),

    ("a host's check result is handed on before the next host is checked",
     'app/container_flags.py',
     '        out.append(answer)\n'
     '        if on_host is not None:\n'
     '            on_host(answer)\n'
     '    return out\n',
     '        out.append(answer)\n'
     '    for answer in out:\n'
     '        if on_host is not None:\n'
     '            on_host(answer)\n'
     '    return out\n',
     'test_check_on_hosts.py'),

    ("a scoped check asks each host only about its own matches",
     'app/container_flags.py',
     '            kw["only"] = only_for(host)\n',
     '            pass\n',
     'test_telegram_dispatch_matrix.py'),

    ("the check walk hands the debug sink to check_all",
     'app/container_flags.py',
     '            kw["bot"] = debug_sink\n',
     '            pass\n',
     'test_check_on_hosts.py'),

    ("a host without a checker is that host's failure, not the walk's",
     'app/container_flags.py',
     '        checker = None\n        try:\n            checker = checker_for(host)\n',
     '        checker = checker_for(host)\n        try:\n',
     'test_check_on_hosts.py'),

    ("Telegram /check asks for the SSH hint under a failed host",
     'app/telegram_bot.py',
     '            debug_sink=self, hint=True, on_host=_report, t=self.t)\n',
     '            debug_sink=self, hint=False, on_host=_report, t=self.t)\n',
     'test_check_on_hosts.py'),

    ('…and puts it under the failure',
     'app/telegram_bot.py',
     '                           error=_detail + ("\\n" + hc.hint\n',
     '                           error=_detail + ("\\n" + ""\n',
     'test_check_on_hosts.py'),

    ("…and sends the debug trace through the bot",
     'app/telegram_bot.py',
     '            debug_sink=self, hint=True, on_host=_report, t=self.t)\n',
     '            debug_sink=None, hint=True, on_host=_report, t=self.t)\n',
     'test_check_per_host.py'),

    ("the dry run says a failed host without a hint, as it always did",
     'app/telegram_bot.py',
     '            debug_sink=self, on_host=_dry, t=self.t)\n',
     '            debug_sink=self, hint=True, on_host=_dry, t=self.t)\n',
     'test_check_on_hosts.py'),

    ("…and so does /check <name>",
     'app/telegram_bot.py',
     '            only_for=scoped.__getitem__, debug_sink=self,\n'
     '            on_host=_scoped_check, t=self.t)\n',
     '            only_for=scoped.__getitem__, debug_sink=self, hint=True,\n'
     '            on_host=_scoped_check, t=self.t)\n',
     'test_check_on_hosts.py'),

    ("Telegram /check <name> scopes each host's check to its matches",
     'app/telegram_bot.py',
     '            only_for=scoped.__getitem__, debug_sink=self,\n'
     '            on_host=_scoped_check, t=self.t)\n',
     '            only_for=None, debug_sink=self,\n'
     '            on_host=_scoped_check, t=self.t)\n',
     'test_telegram_dispatch_matrix.py'),

    ("…and so does /update <name>",
     'app/telegram_bot.py',
     '            only_for=scoped.__getitem__, debug_sink=self,\n'
     '            on_host=_batch, t=self.t)\n',
     '            only_for=None, debug_sink=self,\n'
     '            on_host=_batch, t=self.t)\n',
     'test_telegram_dispatch_matrix.py'),

    # W6d: Discord's /check walk is check_on_hosts too.
    ("raise_alone=False reports a single-host install's failed check",
     'app/container_flags.py',
     '            if alone and raise_alone:\n                raise\n',
     '            if alone:\n                raise\n',
     'test_check_on_hosts.py'),

    ("Discord /check never raises out of the handler, not even alone",
     'app/discord_bot.py',
     '                raise_alone=False, use_cache=True,\n',
     '                raise_alone=True, use_cache=True,\n',
     'test_check_on_hosts.py'),

    ("Discord /check asks for no SSH hint",
     'app/discord_bot.py',
     '                walk, checker_for=self._checker_for, hint=False,\n',
     '                walk, checker_for=self._checker_for, hint=True,\n',
     'test_check_on_hosts.py'),

    ("Discord /check lists the hosts in the order they were asked",
     'app/discord_bot.py',
     '                walk, checker_for=self._checker_for, hint=False,\n',
     '                walk[::-1], checker_for=self._checker_for, hint=False,\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /check skips a host without a checker, as it always did",
     'app/discord_bot.py',
     '        walk = [h for h in targets if self._checker_for(h) is not None]\n',
     '        walk = list(targets)\n',
     'test_check_on_hosts.py'),

    ("…and with nothing left starts no walk at all",
     'app/discord_bot.py',
     '                t=self.t) if walk else ():\n',
     '                t=self.t):\n',
     'test_check_on_hosts.py'),

    ("…not even for the pseudo-host check_on_hosts makes of []",
     'app/discord_bot.py',
     '        walk = [h for h in targets if self._checker_for(h) is not None]\n',
     '        walk = [h for h in targets if self._checker_for(h) is not None]'
     ' or [None]\n',
     'test_check_on_hosts.py'),

    ("Discord /check cuts a host's error to 80 characters",
     'app/discord_bot.py',
     '        return str(error)[:80]\n',
     '        return str(error)\n',
     'test_dead_host_everywhere.py'),

    ("Discord /check names the host that could not be checked",
     'app/discord_bot.py',
     '                                    host=getattr(hc.host, "name", "local"),\n',
     '                                    host="local",\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /check tags an update with its host",
     'app/discord_bot.py',
     '{self._label(hc.host)} — ',
     '{self._label(None)} — ',
     'test_discord_dispatch_matrix.py'),

    # W7d: Discord's reads and its container autocomplete take the
    # dead-host memory and a short probe.
    ("Discord /status skips a remote host found dead a moment ago",
     'app/discord_bot.py',
     '            targets, backend_for=self._backend_for, t=self.t,\n'
     '            use_cache=True)\n',
     '            targets, backend_for=self._backend_for, t=self.t,\n'
     '            use_cache=False)\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /check skips a remote host found dead a moment ago",
     'app/discord_bot.py',
     '                raise_alone=False, use_cache=True,\n',
     '                raise_alone=False, use_cache=False,\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /status <container> does not ask a remembered host for the name",
     'app/discord_bot.py',
     '                if hostslib.remembered_dead(host) is not None:\n'
     '                    continue\n',
     '                if False:\n'
     '                    continue\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /status <container> gives a remote host ten seconds",
     'app/discord_bot.py',
     '            result = (backend.run(cmd, timeout=10) if remote\n',
     '            result = (backend.run(cmd) if remote\n',
     'test_discord_dispatch_matrix.py'),

    ("…and the local host its backend's default",
     'app/discord_bot.py',
     '        remote = host is not None and not getattr(host, "is_local", False)\n',
     '        remote = host is not None\n',
     'test_discord_dispatch_matrix.py'),

    ("…remembers a remote host whose listing raised",
     'app/discord_bot.py',
     '            hostslib.remember(host, clip(str(e)))\n',
     '            pass\n',
     'test_discord_dispatch_matrix.py'),

    ("…remembers a remote host whose listing exited non-zero",
     'app/discord_bot.py',
     '            hostslib.remember(host, words)\n',
     '            pass\n',
     'test_discord_dispatch_matrix.py'),

    ("…and clears the record of a host that answered",
     'app/discord_bot.py',
     '        hostslib.remember(host, None)\n        names = [',
     '        names = [',
     'test_discord_dispatch_matrix.py'),

    ("Discord autocomplete gives `ps -a` three seconds",
     'app/discord_bot.py',
     '        result = backend.run(["ps", "-a", "--format", "{{.Names}}"],\n'
     '                             timeout=3)\n',
     '        result = backend.run(["ps", "-a", "--format", "{{.Names}}"])\n',
     'test_discord_dispatch_matrix.py'),

    ("…does not ask a host found dead a moment ago",
     'app/discord_bot.py',
     '        if backend is None or hostslib.remembered_dead(host) is not None:\n',
     '        if backend is None:\n',
     'test_discord_dispatch_matrix.py'),

    ("…and marks no host dead itself",
     'app/discord_bot.py',
     '        result = backend.run(["ps", "-a", "--format", "{{.Names}}"],\n'
     '                             timeout=3)\n',
     '        try:\n'
     '            result = backend.run(["ps", "-a", "--format", "{{.Names}}"],\n'
     '                                 timeout=3)\n'
     '        except Exception as e:\n'
     '            hostslib.remember(host, str(e))\n'
     '            raise\n',
     'test_discord_dispatch_matrix.py'),

    ("Web Check Updates walks every host, not only the first",
     'app/web_ui.py',
     '                    list(hosts) if hosts else None,\n',
     '                    list(hosts)[:1] if hosts else None,\n',
     'test_web_action_matrix.py'),

    ("…each host with its own checker",
     'app/web_ui.py',
     '                    checker_for=lambda h: checker if h is None else h.checker,\n',
     '                    checker_for=lambda h: checker,\n',
     'test_manual_check_hosts.py'),

    ("Web Check Updates asks for no SSH hint",
     'app/web_ui.py',
     '                    hint=False, raise_alone=False, use_cache=True,\n',
     '                    hint=True, raise_alone=False, use_cache=True,\n',
     'test_check_on_hosts.py'),

    ("…hands check_all no bot, so DEBUG does not send a click's trace",
     'app/web_ui.py',
     '                    on_host=_report, t=None)\n',
     '                    on_host=_report, t=None, debug_sink=bot)\n',
     'test_check_on_hosts.py'),

    ("…and never raises, not even without a registry",
     'app/web_ui.py',
     '                    hint=False, raise_alone=False, use_cache=True,\n',
     '                    hint=False, raise_alone=True, use_cache=True,\n',
     'test_check_on_hosts.py'),

    ("…and skips a remote host found dead a moment ago (W7w)",
     'app/web_ui.py',
     '                    hint=False, raise_alone=False, use_cache=True,\n',
     '                    hint=False, raise_alone=False, use_cache=False,\n',
     'test_web_action_matrix.py'),

    ("Web Check Updates logs a host's failure on one host too",
     'app/web_ui.py',
     '                    if hc.error is not None:\n'
     '                        where = f" on {hc.host.name}" if named else ""\n',
     '                    if hc.error is not None and named:\n'
     '                        where = f" on {hc.host.name}" if named else ""\n',
     'test_check_on_hosts.py'),

    ("…naming the host only on a multi-host install",
     'app/web_ui.py',
     '                named = bool(hosts) and hosts.is_multi\n',
     '                named = bool(hosts)\n',
     'test_check_on_hosts.py'),

    ("…and naming the host that failed",
     'app/web_ui.py',
     '                        where = f" on {hc.host.name}" if named else ""\n',
     '                        where = f" on {hosts.local.name}" if named else ""\n',
     'test_web_action_matrix.py'),

    ("Web Check Updates notifies what the hosts found",
     'app/web_ui.py',
     '                        found.extend(hc.updates)\n',
     '                        found.extend(hc.updates[:0])\n',
     'test_web_action_matrix.py'),

    # W7: Telegram's reads (/status, /status <name>, /check, /check
    # --dry-run, /check <name>) take the dead-host memory and give a
    # remote lookup ten seconds; /update never does. Every mutation was
    # applied by hand in a scratch copy and turned its procedure red
    # without a traceback.
    ('a chat command does not wait 30 s on a host found dead a moment ago',
     'app/container_flags.py',
     '    for host in walk:\n'
     '        dead = (_hosts.remembered_dead(host)\n'
     '                if use_cache and not ask_dead else None)\n',
     '    for host in walk:\n'
     '        dead = None\n',
     'test_check_on_hosts.py'),

    ('…and /status then /check on Telegram does not ask the dead host again',
     'app/container_flags.py',
     '    for host in walk:\n'
     '        dead = (_hosts.remembered_dead(host)\n'
     '                if use_cache and not ask_dead else None)\n',
     '    for host in walk:\n'
     '        dead = None\n',
     'test_telegram_dispatch_matrix.py'),

    # Review of W7w: the memory is shared by readers in different
    # languages (the Web's check passes t=None, the chats their bot's), so
    # every walk keeps the CLI's words and `skipped_words` translates.
    ("a check remembers the CLI's words, not a reader's (Web, then German chat)",
     'app/container_flags.py',
     '            _hosts.remember(host, errfmt.clip(error))\n',
     '            _hosts.remember(host, _human(error, t))\n',
     'test_check_on_hosts.py'),

    ("a lookup remembers the CLI's words, not a reader's",
     'app/container_flags.py',
     '                _hosts.remember(host, errfmt.clip(kept))\n',
     '                _hosts.remember(host, gone.error)\n',
     'test_find_on_hosts.py'),

    ("a lookup's bare exit is remembered as \"exit code N\", untranslated",
     'app/container_flags.py',
     '                kept = stderr if stderr.strip() else _exit_text(rc, None)\n',
     '                kept = stderr if stderr.strip() else _exit_text(rc, t)\n',
     'test_find_on_hosts.py'),

    ("a skipped host's remembered \"exit code N\" is said in the reader's language",
     'app/hosts.py',
     '    if code and t is not None:\n',
     '    if False:\n',
     'test_find_on_hosts.py'),

    ("a check that failed with its daemon answering is not remembered as dead",
     'app/container_flags.py',
     '        elif use_cache and _lost_host(error):\n',
     '        elif use_cache:\n',
     'test_check_on_hosts.py'),

    ("…so /status after /check still asks that host (T2)",
     'app/container_flags.py',
     '        elif use_cache and _lost_host(error):\n',
     '        elif use_cache:\n',
     'test_telegram_dispatch_matrix.py'),

    ("a host that could not list its containers is remembered after a check",
     'app/container_flags.py',
     '    return isinstance(error, (subprocess.TimeoutExpired,\n'
     '                              ContainerListUnavailable))\n',
     '    return isinstance(error, (subprocess.TimeoutExpired,))\n',
     'test_check_on_hosts.py'),

    ("a host that checked fine is forgotten",
     'app/container_flags.py',
     '        if error is None:\n'
     '            _hosts.remember(host, None)\n',
     '        if False:\n'
     '            _hosts.remember(host, None)\n',
     'test_check_on_hosts.py'),

    # Review of W7: a host that answers a walk without the cache (every
    # write, Discord, the Web's check) is forgotten too — /update reached
    # nas and the next /status still skipped it as dead.
    ("a host that checked fine without the cache is forgotten too",
     'app/container_flags.py',
     '        if error is None:\n'
     '            _hosts.remember(host, None)\n',
     '        if use_cache and error is None:\n'
     '            _hosts.remember(host, None)\n',
     'test_check_on_hosts.py'),

    ("a skipped check says the remembered words and the seconds left",
     'app/container_flags.py',
     '            answer = HostCheck(host, None, _hosts.StillUnreachable(\n'
     '                _hosts.skipped_words(*dead, t=t), *dead),\n',
     '            answer = HostCheck(host, None, _hosts.StillUnreachable(\n'
     '                dead[0], *dead),\n',
     'test_check_on_hosts.py'),

    # Review of W7: hostdiag's hint is a check of the remembered words
    # and of this container's ~/.ssh, so a skipped host keeps it.
    ("a skipped check keeps hostdiag's hint when hints are asked for",
     'app/container_flags.py',
     '                _hosts.skipped_hint(host, dead[0], t=t) if hint else "",\n',
     '                "",\n',
     'test_check_on_hosts.py'),

    ("…and /status then /check on Telegram shows it under the refused host",
     'app/container_flags.py',
     '                _hosts.skipped_hint(host, dead[0], t=t) if hint else "",\n',
     '                "",\n',
     'test_telegram_dispatch_matrix.py'),

    ("…and only when hints are asked for",
     'app/container_flags.py',
     '                _hosts.skipped_hint(host, dead[0], t=t) if hint else "",\n',
     '                _hosts.skipped_hint(host, dead[0], t=t),\n',
     'test_check_on_hosts.py'),

    ("a skipped lookup keeps hostdiag's hint",
     'app/container_flags.py',
     '                               _hosts.skipped_hint(host, dead[0], t=t),\n'
     '                               raw=dead[0], retry_in=dead[1])\n',
     '                               "",\n'
     '                               raw=dead[0], retry_in=dead[1])\n',
     'test_find_on_hosts.py'),

    ("…and /status then /status web on Telegram shows it",
     'app/container_flags.py',
     '                               _hosts.skipped_hint(host, dead[0], t=t),\n'
     '                               raw=dead[0], retry_in=dead[1])\n',
     '                               "",\n'
     '                               raw=dead[0], retry_in=dead[1])\n',
     'test_telegram_dispatch_matrix.py'),

    ("a skipped check still reaches on_host, in its place",
     'app/container_flags.py',
     '            out.append(answer)\n'
     '            if on_host is not None:\n'
     '                on_host(answer)\n'
     '            continue\n',
     '            out.append(answer)\n'
     '            continue\n',
     'test_check_on_hosts.py'),

    ("a lookup skips a remote host found dead a moment ago",
     'app/container_flags.py',
     '    for host in targets:\n'
     '        names, reply, failure = [], None, None\n'
     '        dead = _hosts.remembered_dead(host) if use_cache else None\n',
     '    for host in targets:\n'
     '        names, reply, failure = [], None, None\n'
     '        dead = None\n',
     'test_find_on_hosts.py'),

    ("…and /status then /status web on Telegram names it without asking",
     'app/container_flags.py',
     '    for host in targets:\n'
     '        names, reply, failure = [], None, None\n'
     '        dead = _hosts.remembered_dead(host) if use_cache else None\n',
     '    for host in targets:\n'
     '        names, reply, failure = [], None, None\n'
     '        dead = None\n',
     'test_telegram_dispatch_matrix.py'),

    ("a lookup without the cache (every write) asks a remembered host",
     'app/container_flags.py',
     '    for host in targets:\n'
     '        names, reply, failure = [], None, None\n'
     '        dead = _hosts.remembered_dead(host) if use_cache else None\n',
     '    for host in targets:\n'
     '        names, reply, failure = [], None, None\n'
     '        dead = _hosts.remembered_dead(host)\n',
     'test_find_on_hosts.py'),

    ("…so /update right after /status asks the dead host again (T2)",
     'app/container_flags.py',
     '    for host in targets:\n'
     '        names, reply, failure = [], None, None\n'
     '        dead = _hosts.remembered_dead(host) if use_cache else None\n',
     '    for host in targets:\n'
     '        names, reply, failure = [], None, None\n'
     '        dead = _hosts.remembered_dead(host)\n',
     'test_telegram_dispatch_matrix.py'),

    ("a skipped lookup still reaches on_host, in its place",
     'app/container_flags.py',
     '            unreachable.append(gone)\n'
     '            if on_host is not None:\n'
     '                on_host(HostFind(host, (), None, gone))\n'
     '            continue\n',
     '            unreachable.append(gone)\n'
     '            continue\n',
     'test_find_on_hosts.py'),

    ("a lookup leaves what it learnt for the next read",
     'app/container_flags.py',
     '            if use_cache:\n'
     '                _hosts.remember(host, errfmt.clip(kept))\n',
     '            if False:\n'
     '                _hosts.remember(host, errfmt.clip(kept))\n',
     'test_find_on_hosts.py'),

    ("…so /status after /status web skips the dead host (T2)",
     'app/container_flags.py',
     '            if use_cache:\n'
     '                _hosts.remember(host, errfmt.clip(kept))\n',
     '            if False:\n'
     '                _hosts.remember(host, errfmt.clip(kept))\n',
     'test_telegram_dispatch_matrix.py'),

    ("a lookup without the cache marks no host dead",
     'app/container_flags.py',
     '            if use_cache:\n'
     '                _hosts.remember(host, errfmt.clip(kept))\n',
     '            if True:\n'
     '                _hosts.remember(host, errfmt.clip(kept))\n',
     'test_find_on_hosts.py'),

    ("a host without a backend is not remembered as answered or dead",
     'app/container_flags.py',
     '        elif backend is not None:\n'
     '            _hosts.remember(host, None)\n',
     '        else:\n'
     '            _hosts.remember(host, None)\n',
     'test_find_on_hosts.py'),

    ("a host that answers a lookup without the cache (/update's) is "
     "forgotten",
     'app/container_flags.py',
     '        elif backend is not None:\n'
     '            _hosts.remember(host, None)\n',
     '        elif use_cache and backend is not None:\n'
     '            _hosts.remember(host, None)\n',
     'test_find_on_hosts.py'),

    ("a remote lookup gets the short probe, the local one does not",
     'app/container_flags.py',
     '        probe = (remote_timeout if remote_timeout is not None\n'
     '                 and not _is_local(host) else timeout)\n',
     '        probe = (remote_timeout if remote_timeout is not None\n'
     '                 else timeout)\n',
     'test_find_on_hosts.py'),

    ("Telegram's read lookups ask a remote host with ten seconds (T2 rows)",
     'app/container_flags.py',
     '        probe = (remote_timeout if remote_timeout is not None\n'
     '                 and not _is_local(host) else timeout)\n',
     '        probe = timeout\n',
     'test_telegram_dispatch_matrix.py'),

    ("the /status overview skips a remote host found dead a moment ago",
     'app/status_render.py',
     '        _dead = _hosts.remembered_dead(_host) if use_cache else None\n',
     '        _dead = None\n',
     'test_status_overview_core.py'),

    ("…and /status then /status on Telegram does not ask it again",
     'app/status_render.py',
     '        _dead = _hosts.remembered_dead(_host) if use_cache else None\n',
     '        _dead = None\n',
     'test_telegram_dispatch_matrix.py'),

    ("the overview without the cache skips nobody",
     'app/status_render.py',
     '        _dead = _hosts.remembered_dead(_host) if use_cache else None\n',
     '        _dead = _hosts.remembered_dead(_host)\n',
     'test_status_overview_core.py'),

    ("a skipped overview host is listed with its words and the seconds left",
     'app/status_render.py',
     '            _skip = _hosts.skipped_words(*_dead, t=t)\n',
     '            _skip = _dead[0]\n',
     'test_status_overview_core.py'),

    ("a skipped overview host keeps its SSH hint under the words",
     'app/status_render.py',
     '            _h = _hosts.skipped_hint(_host, _dead[0], t=t)\n',
     '            _h = ""\n',
     'test_status_overview_core.py'),

    ("…and /status then /status on Telegram shows it",
     'app/status_render.py',
     '            _h = _hosts.skipped_hint(_host, _dead[0], t=t)\n',
     '            _h = ""\n',
     'test_telegram_dispatch_matrix.py'),

    ("hostdiag's hint for a skipped host is in the reader's language",
     'app/hosts.py',
     '        return hostdiag.hint(getattr(host, "endpoint", ""), reason or "",\n'
     '                             t=t) or ""\n',
     '        return hostdiag.hint(getattr(host, "endpoint", ""), reason or "",\n'
     '                             t=None) or ""\n',
     'test_find_on_hosts.py'),

    ("a hint that throws costs a skipped host the hint, not the walk",
     'app/hosts.py',
     '                             t=t) or ""\n'
     '    except Exception:                                       # noqa: BLE001\n'
     '        return ""\n',
     '                             t=t) or ""\n'
     '    except LookupError:\n'
     '        return ""\n',
     'test_find_on_hosts.py'),

    ("the overview remembers a host that did not answer, without its hint",
     'app/status_render.py',
     '    def _mark_unreachable(_host, _why):\n'
     '        if use_cache:\n'
     '            _hosts.remember(_host, _why)\n',
     '    def _mark_unreachable(_host, _why):\n'
     '        pass\n',
     'test_status_overview_core.py'),

    ("…the words of its line, not the hint under them",
     'app/status_render.py',
     '        if use_cache:\n'
     '            _hosts.remember(_host, _why)\n'
     '        _raw, _h = _why, ""\n'
     '        # The host\'s own diagnostic hint (SSH auth, wrong socket …)\n'
     '        # appended when hostdiag has one.\n'
     '        try:\n'
     '            import hostdiag\n'
     '            _h = hostdiag.hint(getattr(_host, "endpoint", ""), _why, t=t)\n'
     '            if _h:\n'
     '                _why += "\\n" + _h\n'
     '        except Exception:\n'
     '            pass\n',
     '        _raw, _h = _why, ""\n'
     '        # The host\'s own diagnostic hint (SSH auth, wrong socket …)\n'
     '        # appended when hostdiag has one.\n'
     '        try:\n'
     '            import hostdiag\n'
     '            _h = hostdiag.hint(getattr(_host, "endpoint", ""), _why, t=t)\n'
     '            if _h:\n'
     '                _why += "\\n" + _h\n'
     '        except Exception:\n'
     '            pass\n'
     '        if use_cache:\n'
     '            _hosts.remember(_host, _why)\n',
     'test_status_overview_core.py'),

    ("the overview forgets a host with nothing running: it answered",
     'app/status_render.py',
     '        if not ids:\n'
     '            _hosts.remember(_host, None)\n'
     '            continue\n',
     '        if not ids:\n'
     '            continue\n',
     'test_status_overview_core.py'),

    ("…without the cache too",
     'app/status_render.py',
     '        if not ids:\n'
     '            _hosts.remember(_host, None)\n'
     '            continue\n',
     '        if not ids:\n'
     '            if use_cache:\n'
     '                _hosts.remember(_host, None)\n'
     '            continue\n',
     'test_status_overview_core.py'),

    ("the overview forgets a host that answered",
     'app/status_render.py',
     '        _hosts.remember(_host, None)\n'
     '        try:\n'
     '            _cfgs = json.loads(ins_p.stdout) or []\n',
     '        try:\n'
     '            _cfgs = json.loads(ins_p.stdout) or []\n',
     'test_status_overview_core.py'),

    ("the overview without the cache forgets a host that answered",
     'app/status_render.py',
     '        _hosts.remember(_host, None)\n'
     '        try:\n'
     '            _cfgs = json.loads(ins_p.stdout) or []\n',
     '        if use_cache:\n'
     '            _hosts.remember(_host, None)\n'
     '        try:\n'
     '            _cfgs = json.loads(ins_p.stdout) or []\n',
     'test_status_overview_core.py'),

    ("the local host is never skipped or marked",
     'app/hosts.py',
     '    if host is None or getattr(host, "is_local", False):\n'
     '        return ""\n',
     '    if host is None:\n'
     '        return ""\n',
     'test_find_on_hosts.py'),

    ("a skipped host's seconds are whole",
     'app/hosts.py',
     '        return reason, math.ceil(left)\n',
     '        return reason, left\n',
     'test_find_on_hosts.py'),

    ("a skipped host's seconds are rounded up: never \"0s\" while skipped",
     'app/hosts.py',
     '        return reason, math.ceil(left)\n',
     '        return reason, int(left)\n',
     'test_status_overview_core.py'),

    ("a skipped host's remembered words are said as errfmt.human says them",
     'app/hosts.py',
     '    try:\n'
     '        reason = errfmt.human(reason or "", t)\n',
     '    try:\n'
     '        reason = reason or ""\n',
     'test_dead_host_everywhere.py'),

    ("a Telegram read's failure moves the backoff the Web page sees",
     'app/hosts.py',
     '    else:\n'
     '        mark_unreachable(name, failed_with)\n',
     '    else:\n'
     '        mark_unreachable(name, failed_with, cooldown=UNREACHABLE_COOLDOWN)\n',
     'test_status_overview_core.py'),

    ("answering clears a host's mark and its backoff",
     'app/hosts.py',
     '    if failed_with is None:\n'
     '        mark_reachable(name)\n',
     '    if failed_with is None:\n'
     '        pass\n',
     'test_find_on_hosts.py'),

    ("failing marks a host with the words it gave",
     'app/hosts.py',
     '    else:\n'
     '        mark_unreachable(name, failed_with)\n',
     '    else:\n'
     '        pass\n',
     'test_find_on_hosts.py'),

    ("a skipped host's line is in the reader's language",
     'app/hosts.py',
     '            return t("host_skipped_retry", error=reason, seconds=retry_in)\n',
     '            raise LookupError("no translation")\n',
     'test_find_on_hosts.py'),

    ("the remembered words come first in the skipped line",
     'app/lang/de.json',
     '"host_skipped_retry": "{error} (vom letzten Versuch, wird {seconds} s lang nicht erneut gefragt)"',
     '"host_skipped_retry": "(vom letzten Versuch, wird {seconds} s lang nicht erneut gefragt) {error}"',
     'test_check_on_hosts.py'),

    # Review of W7: with the backoff a host is skipped up to 900 s, so
    # the clause claims nothing about the words' age.
    ("a skipped host's line does not claim its words are a moment old",
     'app/lang/en.json',
     '"host_skipped_retry": "{error} (from the last try, not asked again for {seconds}s)"',
     '"host_skipped_retry": "{error} (from a moment ago, not asked again for {seconds}s)"',
     'test_dead_host_everywhere.py'),

    ("Telegram /status takes the cache",
     'app/telegram_bot.py',
     '            status_targets, backend_for=self._backend_for, t=self.t,\n'
     '            use_cache=True)\n',
     '            status_targets, backend_for=self._backend_for, t=self.t,\n'
     '            use_cache=False)\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /check takes the cache",
     'app/telegram_bot.py',
     '            use_cache=True, raise_alone=False,\n            debug_sink=self, hint=True, on_host=_report, t=self.t)\n',
     '            use_cache=False, raise_alone=False,\n            debug_sink=self, hint=True, on_host=_report, t=self.t)\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /check --dry-run takes the cache",
     'app/telegram_bot.py',
     '            use_cache=True, raise_alone=False,\n            debug_sink=self, on_host=_dry, t=self.t)\n',
     '            use_cache=False, raise_alone=False,\n            debug_sink=self, on_host=_dry, t=self.t)\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /check <name>'s check takes the cache",
     'app/telegram_bot.py',
     '            use_cache=True,\n'
     '            only_for=scoped.__getitem__, debug_sink=self,\n'
     '            on_host=_scoped_check, t=self.t)\n',
     '            use_cache=False,\n'
     '            only_for=scoped.__getitem__, debug_sink=self,\n'
     '            on_host=_scoped_check, t=self.t)\n',
     'test_check_on_hosts.py'),

    ("Telegram /update <name>'s check never takes the cache",
     'app/telegram_bot.py',
     '            only_for=scoped.__getitem__, debug_sink=self,\n'
     '            on_host=_batch, t=self.t)\n',
     '            only_for=scoped.__getitem__, debug_sink=self,\n'
     '            use_cache=True, on_host=_batch, t=self.t)\n',
     'test_check_on_hosts.py'),

    ("Telegram /check <name>'s lookup is a read",
     'app/telegram_bot.py',
     '                arg, backend=self._backend_for(host), host=host,\n'
     '                read=True)\n',
     '                arg, backend=self._backend_for(host), host=host)\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /status <name> takes the cache",
     'app/telegram_bot.py',
     '                use_cache=True, remote_timeout=10,\n',
     '                use_cache=False, remote_timeout=10,\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /status <name> asks a remote host with ten seconds",
     'app/telegram_bot.py',
     '                use_cache=True, remote_timeout=10,\n',
     '                use_cache=True,\n',
     'test_telegram_dispatch_matrix.py'),

    ("Telegram /update <name>'s lookup is a write: no cache, no short probe",
     'app/telegram_bot.py',
     '            arg=arg, use_cache=read, remote_timeout=10 if read else None,\n',
     '            arg=arg, use_cache=True, remote_timeout=10,\n',
     'test_telegram_dispatch_matrix.py'),


    # Q2: Discord's claims and both cleanup guards go through the engine's
    # door; the engine's guard answers busy with the key, each chat says
    # it in its own language and hands on its own queued self-update.
    ('a cleanup never prunes while an update holds the lock',
     'app/update_engine.py',
     '        if not self.claim_update():\n'
     '            return None, "cleanup_busy"\n',
     '        if not self.claim_update():\n'
     '            pass\n',
     'test_op_coordination.py'),

    ('…and the busy answer is the key, each chat says it itself',
     'app/update_engine.py',
     '        if not self.claim_update():\n'
     '            return None, "cleanup_busy"\n',
     '        if not self.claim_update():\n'
     '            return None, "⏳ Updates in progress — cleanup skipped."\n',
     'test_op_coordination.py'),

    ('a cleanup hands on a queued self-update once the lock is back',
     'app/update_engine.py',
     '        finally:\n'
     '            self.release_update(after=after)\n',
     '        finally:\n'
     '            self.release_update()\n',
     'test_op_coordination.py'),

    ('a crashing prune still gives the update lock back',
     'app/update_engine.py',
     '            return checker.cleanup_images()\n'
     '        finally:\n'
     '            self.release_update(after=after)\n',
     '            res = checker.cleanup_images()\n'
     '            self.release_update(after=after)\n'
     '            return res\n'
     '        finally:\n'
     '            pass\n',
     'test_op_coordination.py'),

    ("Telegram's cleanup says busy in Telegram's language",
     'app/telegram_bot.py',
     '        if ok is None:\n'
     '            return None, self.t(msg)\n'
     '        return ok, msg\n',
     '        if ok is None:\n'
     '            return None, msg\n'
     '        return ok, msg\n',
     'test_op_coordination.py'),

    ("…and hands on Telegram's queued self-update",
     'app/telegram_bot.py',
     '            checker, after=self._run_queued_selfupdate)\n',
     '            checker)\n',
     'test_op_coordination.py'),

    ("Discord's cleanup says busy in Discord's language",
     'app/discord_bot.py',
     '        if ok is None:\n'
     '            return None, self.t(msg)\n'
     '        return ok, msg\n',
     '        if ok is None:\n'
     '            return None, msg\n'
     '        return ok, msg\n',
     'test_op_coordination.py'),

    ("…and hands on Discord's queued self-update",
     'app/discord_bot.py',
     '            checker, after=self._hand_on_selfupdate)\n',
     '            checker)\n',
     'test_op_coordination.py'),

    ('a Discord update hands a queued self-update on through the door',
     'app/discord_bot.py',
     '        self.engine.release_update(after=self._hand_on_selfupdate,\n'
     '                                   keys=keys)\n',
     '        self.engine.release_update(keys=keys)\n',
     'test_discord_bot.py'),

    # Q15: a busy /update and a confirmed /updateall are queued on the
    # engine and told where, instead of "nothing was started". Taking
    # the claim alone (no queue) is what they did before.
    ('Discord /update queues a busy request on the engine and says where',
     'app/discord_bot.py',
     '        claimed, outcomes = self.engine.claim_or_queue_many(list(labels))\n'
     '        if not claimed:\n'
     '            return self._clip("**Update**\\n"',
     '        claimed, outcomes = self.engine.claim_update(), []\n'
     '        if not claimed:\n'
     '            return self._clip("**Update**\\n"',
     'test_update_lock_sites.py'),

    ('…and so does a confirmed Discord /updateall',
     'app/discord_bot.py',
     '        claimed, outcomes = self.engine.claim_or_queue_many(list(labels))\n'
     '        if not claimed:\n'
     '            return self._clip("**Update all**" + note',
     '        claimed, outcomes = self.engine.claim_update(), []\n'
     '        if not claimed:\n'
     '            return self._clip("**Update all**" + note',
     'test_discord_dispatch_matrix.py'),

    ("…a queued /updateall still says what it left out and why",
     'app/discord_bot.py',
     '            return self._clip("**Update all**" + note + "\\n" + "\\n".join(\n',
     '            return self._clip("**Update all**\\n" + "\\n".join(\n',
     'test_discord_dispatch_matrix.py'),

    ("…and queues only what was approved and is still pending",
     'app/discord_bot.py',
     '            (h, u["name"]) for h, entries in batches for u in entries)\n',
     '            (h, u["name"]) for h in targets for u in self._pending_for(h))\n',
     'test_discord_dispatch_matrix.py'),

    ("a queued container is told its place in the queue",
     'app/discord_bot.py',
     '                    else "chan_update_queued", name=name,\n'
     '                    pos=params.get("pos", 0)))\n',
     '                    else "chan_update_queued", name=name,\n'
     '                    pos=1))\n',
     'test_discord_dispatch_matrix.py'),

    ("…a request that does not fit says the queue is full",
     'app/discord_bot.py',
     '        if full is not None:\n'
     '            return [self.t("chan_update_queue_full", max=full.get("max", 0))]\n',
     '        if False:\n'
     '            return []\n',
     'test_discord_dispatch_matrix.py'),

    ("…one already waiting says so, not 'queued'",
     'app/discord_bot.py',
     '            elif answer == "update_already_queued":\n'
     '                from notify_retry import _ago\n',
     '            elif False:\n'
     '                from notify_retry import _ago\n',
     'test_discord_dispatch_matrix.py'),

    ("…each queued container is named with its host",
     'app/discord_bot.py',
     '        return {host_key(host_name_of(h), n): f"{n}{self._label(h)}"\n',
     '        return {host_key(host_name_of(h), n): n\n',
     'test_discord_dispatch_matrix.py'),

    ("…and queued under its host's key, so the drainer runs it there",
     'app/discord_bot.py',
     '        return {host_key(host_name_of(h), n): f"{n}{self._label(h)}"\n',
     '        return {n: f"{n}{self._label(h)}"\n',
     'test_discord_dispatch_matrix.py'),

    ("the Discord matrix's release goes through the door and drains",
     'scripts/test_discord_dispatch_matrix.py',
     '            # what Discord queued (Q15).\n'
     '            self.engine.release_update()\n',
     '            # what Discord queued (Q15).\n'
     '            self.engine._update_lock.release()\n',
     'test_discord_dispatch_matrix.py'),

    ("…and its state shows what is still queued",
     'scripts/test_discord_dispatch_matrix.py',
     '               "queued": [k for k, _w in self.engine.queued_updates()],\n',
     '               "queued": [],\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord's queue sentences exist in every language",
     'app/lang/ja.json',
     '  "chan_update_queued": "🕒 `{name}` をキューに追加しました — {pos} 番目。順番が来たら実行します。",\n',
     '',
     'test_lang_parity.py'),

    ("…with the placeholders Discord fills",
     'app/lang/de.json',
     '  "chan_update_queued": "🕒 `{name}` eingereiht — Platz {pos}.',
     '  "chan_update_queued": "🕒 `{name}` eingereiht — Platz {position}.',
     'test_reply_params.py'),

    # Where a queued result shows up (Q15 review): the bot channel by
    # name, or that there is none — never a promise with nothing behind it.
    ("a queued Discord answer names the bot channel its result goes to",
     'app/discord_bot.py',
     '            return self.t("chan_update_result_channel", channel=channel)\n',
     '            return self.t("chan_update_result_no_channel")\n',
     'test_discord_dispatch_matrix.py'),

    ("…and with no bot channel set says it won't show up in Discord",
     'app/discord_bot.py',
     '            return self.t("chan_update_result_no_channel")\n',
     '            return self.t("chan_update_result_channel", channel=channel)\n',
     'test_discord_bot.py'),

    ("…a bot channel that is switched off counts as none",
     'app/discord_bot.py',
     '        bot_on = bool(channel) and getattr(cfg, "channel_discordbot_enabled", True)\n',
     '        bot_on = bool(channel)\n',
     'test_discord_bot.py'),

    # Q15 review 2: the webhook is a Discord transport too, "off" is not
    # "unset", and quiet hours drop the card rather than hold it.
    ("…and is said to be switched off, not unset",
     'app/discord_bot.py',
     '            if channel or hook:\n'
     '                return self.t("chan_update_result_off")\n',
     '            if False:\n'
     '                return self.t("chan_update_result_off")\n',
     'test_discord_bot.py'),

    ("a queued result that goes out through the Discord webhook says so",
     'app/discord_bot.py',
     '        hook_on = hook and getattr(cfg, "channel_discord_enabled", True)\n',
     '        hook_on = False\n',
     'test_discord_bot.py'),

    ("…in its own words",
     'app/discord_bot.py',
     '        return self.t("chan_update_result_webhook")\n',
     '        return self.t("chan_update_result_no_channel")\n',
     'test_discord_bot.py'),

    ("…and a webhook that is switched off counts as none",
     'app/discord_bot.py',
     '        hook_on = hook and getattr(cfg, "channel_discord_enabled", True)\n',
     '        hook_on = hook\n',
     'test_discord_bot.py'),

    ("in quiet hours a queued Discord answer names no channel the card won't reach",
     'app/discord_bot.py',
     '        if suppressed(cfg):\n'
     '            return self.t("chan_update_result_quiet")\n',
     '        if False:\n'
     '            return self.t("chan_update_result_quiet")\n',
     'test_discord_bot.py'),

    ("…and neither in maintenance mode, by the condition that drops the card",
     'app/notifier.py',
     '        if _maint_active(config):\n'
     '            return True\n',
     '        if False:\n'
     '            return True\n',
     'test_discord_bot.py'),

    ("…the switched-off line in every language",
     'app/lang/ja.json',
     '  "chan_update_result_off": ',
     '  "chan_update_result_off_x": ',
     'test_lang_parity.py'),

    ("…the webhook line in every language",
     'app/lang/de.json',
     '  "chan_update_result_webhook": ',
     '  "chan_update_result_webhook_x": ',
     'test_lang_parity.py'),

    ("…the quiet-hours line in every language",
     'app/lang/ko.json',
     '  "chan_update_result_quiet": ',
     '  "chan_update_result_quiet_x": ',
     'test_lang_parity.py'),

    ("…the line comes with every answer that leaves something waiting",
     'app/discord_bot.py',
     '        if waits:\n'
     '            lines.append(self._result_where())\n',
     '        if False:\n'
     '            lines.append(self._result_where())\n',
     'test_discord_dispatch_matrix.py'),

    ("…including one that was already waiting",
     'app/discord_bot.py',
     '                from notify_retry import _ago\n'
     '                waits = True\n',
     '                from notify_retry import _ago\n',
     'test_discord_dispatch_matrix.py'),

    ("…in every language (chan_update_result_no_channel)",
     'app/lang/ko.json',
     '  "chan_update_result_no_channel": ',
     '  "chan_update_result_no_channel_x": ',
     'test_lang_parity.py'),

    ("…with the channel Discord fills in",
     'app/lang/de.json',
     '  "chan_update_result_channel": "Das Ergebnis kommt in <#{channel}>',
     '  "chan_update_result_channel": "Das Ergebnis kommt in <#{kanal}>',
     'test_reply_params.py'),

    ("a full queue does not tell a waiting container 'nothing was queued'",
     'app/lang/en.json',
     '— this request was not queued; anything already waiting keeps its place.',
     '— nothing was queued.',
     'test_discord_bot.py'),

    # ── the runner's own timeout ──────────────────────────────────────
    ("a procedure past its timeout is FAIL in the run, not a traceback",
     'scripts/verify.py',
     '    except subprocess.TimeoutExpired as e:\n'
     '        return _timed_out(e)\n',
     '    except OSError as e:\n'
     '        return _timed_out(e)\n',
     'test_suite_runner.py'),

    ("…and keeps what it said before it was killed",
     'scripts/verify.py',
     '    out = _as_text(e.stdout) + _as_text(e.stderr)\n',
     '    out = ""\n',
     'test_suite_runner.py'),

    ("the lock-site list sees a claim through the engine's cleanup guard",
     'scripts/test_update_lock_sites.py',
     '                    elif c in (DOOR_CLAIM, DOOR_RELEASE) or (\n'
     '                            c == DOOR_GUARDED and _on_engine(f)):\n',
     '                    elif c in (DOOR_CLAIM, DOOR_RELEASE):\n',
     'test_update_lock_sites.py'),

    ("…but not the bot's delegator called by the scheduler and the Web UI",
     'scripts/test_update_lock_sites.py',
     '                            c == DOOR_GUARDED and _on_engine(f)):\n',
     '                            c == DOOR_GUARDED):\n',
     'test_update_lock_sites.py'),

    # Q5: one reader and one writer for pending_updates.json. Each line
    # that decides what a caller gets out of the file, or what a removal
    # leaves in it, is broken here; test_pending_file drives the core and
    # every caller on missing, corrupt, wrongly-shaped and valid files.
    ('a corrupt pending file reads as nothing pending, not a crash',
     'app/pending.py',
     '    except (OSError, ValueError):\n        return None\n',
     '    except OSError:\n        return None\n',
     'test_pending_file.py'),

    ('…and so does a pending file that is not a list',
     'app/pending.py',
     '    return data if isinstance(data, list) else None\n',
     '    return data\n',
     'test_pending_file.py'),

    ('named_only keeps only the pending entries that carry a name',
     'app/pending.py',
     '    if named_only:\n        return [e for e in data if isinstance(e, dict) and e.get("name")]\n',
     '    if named_only:\n        return data\n',
     'test_pending_file.py'),

    ("entries_for hands out only the asked hosts' pending entries",
     'app/pending.py',
     '            if isinstance(e, dict) and entry_host(e) in names]\n',
     '            if isinstance(e, dict)]\n',
     'test_pending_file.py'),

    ('a pending entry is identified by (host, name), not the name',
     'app/pending.py',
     '    return entry_host(entry), entry.get("name")\n',
     '    return LOCAL_HOST, entry.get("name")\n',
     'test_pending_file.py'),

    ('a bare name in a pending removal means the local host',
     'app/pending.py',
     '        wanted = {(LOCAL_HOST, k) if isinstance(k, str) else tuple(k)\n'
     '                  for k in keys}\n',
     '        wanted = {tuple(k)\n'
     '                  for k in keys}\n',
     'test_pending_file.py'),

    ('a pending removal keeps entries that are not dicts',
     'app/pending.py',
     '                 if not isinstance(e, dict) or key_of(e) not in wanted]\n',
     '                 if isinstance(e, dict) and key_of(e) not in wanted]\n',
     'test_pending_file.py'),

    ('a pending removal leaves a file it cannot read alone',
     'app/pending.py',
     '        data = load(path)\n'
     '        if data is None:\n'
     '            return None\n'
     '        wanted',
     '        data = load(path)\n'
     '        if data is None:\n'
     '            data = []\n'
     '        wanted',
     'test_pending_file.py'),

    ('a pending removal that empties the file deletes it when asked',
     'app/pending.py',
     '    if remaining or not delete_when_empty:\n',
     '    if True:\n',
     'test_pending_file.py'),

    ('the pending file is written atomically',
     'app/pending.py',
     '    atomic_write_json(path, entries)\n',
     '    with open(path, "w") as fh:\n        json.dump(entries, fh)\n',
     'test_pending_file.py'),

    ("Telegram's pending removal deletes the emptied file",
     'app/telegram_bot.py',
     '        _pending.remove(self.config.pending_file, keys,\n                        delete_when_empty=True)\n',
     '        _pending.remove(self.config.pending_file, keys,\n                        delete_when_empty=False)\n',
     'test_pending_file.py'),

    ("Telegram's read_pending hands back every entry",
     'app/telegram_bot.py',
     '    return _pending.read(path)\n',
     '    return _pending.read(path, named_only=True)\n',
     'test_pending_file.py'),

    ("Discord's pending removal deletes the emptied file",
     'app/discord_bot.py',
     '        _pending.remove(getattr(self.config, "pending_file", ""), keys,\n                        delete_when_empty=True)\n',
     '        _pending.remove(getattr(self.config, "pending_file", ""), keys,\n                        delete_when_empty=False)\n',
     'test_pending_file.py'),

    ('Discord reads only named pending entries',
     'app/discord_bot.py',
     '        return _pending.read(getattr(self.config, "pending_file", ""),\n                             named_only=True)\n',
     '        return _pending.read(getattr(self.config, "pending_file", ""),\n                             named_only=False)\n',
     'test_pending_file.py'),

    ("Discord's pending list for a host is that host's",
     'app/discord_bot.py',
     '        return _pending.entries_for(self._pending(), [host_name_of(host)])\n',
     '        return _pending.entries_for(self._pending(), ["local"])\n',
     'test_pending_file.py'),

    ("the Web UI's pending list for a host is that host's",
     'app/web_ui.py',
     '                                        [host or LOCAL_HOST])\n',
     '                                        [LOCAL_HOST])\n',
     'test_pending_file.py'),

    ("Discord's /updates lists every pending entry, nameless ones too",
     'app/discord_bot.py',
     '        pending = _pending.read(getattr(self.config, "pending_file", ""))\n',
     '        pending = _pending.read(getattr(self.config, "pending_file", ""),\n                                named_only=True)\n',
     'test_pending_file.py'),

    # Q6: Telegram's update flows read and write pending_updates.json
    # through app/pending.py. An unreadable file is answered as nothing
    # pending instead of raising (T2 q6_checks, T3 q6_checks), and the
    # moved writes keep what they wrote before (T3 rows).
    # The single update reads and rewrites through the engine's
    # run_keys since Q11a.
    ('a single update answers an unreadable pending file instead of raising',
     'app/update_engine.py',
     '        updates = _pending.load(pending_file)\n',
     '        updates = (__import__("json").load(open(pending_file, encoding="utf-8"))\n                   if __import__("os").path.exists(pending_file) else None)\n',
     'test_telegram_callback_matrix.py'),

    ('…and tells it from a file that holds [], which is "not in the list"',
     'app/update_engine.py',
     '                if updates is None:\n',
     '                if not updates:\n',
     'test_telegram_callback_matrix.py'),

    ('a single update that takes the last entry leaves [], not no file',
     'app/update_engine.py',
     '                _pending.write(pending_file, updates)\n',
     '                _pending.remove(pending_file,\n                                [(host_name, name)],\n                                delete_when_empty=True)\n',
     'test_telegram_callback_matrix.py'),

    ('the bare "Update all" answers an unreadable pending file instead of raising',
     'app/telegram_bot.py',
     '                updates = _pending.read(pending_file)\n',
     '                with open(pending_file, encoding="utf-8") as f:\n                    updates = json.load(f)\n',
     'test_telegram_dispatch_matrix.py'),

    ('…and deletes the pending file when it is done',
     'app/telegram_bot.py',
     '                        delete_when_empty=True)\n',
     '                        delete_when_empty=False)\n',
     'test_telegram_callback_matrix.py'),

    ('/updates answers an unreadable pending file instead of raising',
     'app/telegram_bot.py',
     '        pending = _pending.read(self.config.pending_file)\n',
     '        pending = json.load(open(self.config.pending_file, encoding="utf-8"))\n',
     'test_telegram_dispatch_matrix.py'),

    ('/updates @host lists that host\'s pending entries only',
     'app/telegram_bot.py',
     '                                           [h.name for h in targets])\n',
     '                                           ["local"])\n',
     'test_telegram_dispatch_matrix.py'),

    ('"I\'ll do it manually" keeps the other hosts\' pending entries',
     'app/telegram_bot.py',
     '                pending.write(self.config.pending_file, keep)\n',
     '                pending.clear(self.config.pending_file)\n',
     'test_telegram_callback_matrix.py'),

    ('…and deletes the pending file on a single host',
     'app/telegram_bot.py',
     '            else:\n                pending.clear(self.config.pending_file)\n',
     '            else:\n                pass\n',
     'test_telegram_callback_matrix.py'),

    ('pending.clear is fine with a file that is already gone',
     'app/pending.py',
     '    try:\n        os.remove(path)\n    except OSError:\n        pass\n',
     '    os.remove(path)\n',
     'test_pending_file.py'),

    ('…and with no path',
     'app/pending.py',
     '    if not path:\n        return\n    try:\n',
     '    try:\n',
     'test_pending_file.py'),

    ('a pending removal that empties the file really deletes it',
     'app/pending.py',
     '        clear(path)\n',
     '        pass\n',
     'test_pending_file.py'),

    ('the command matrix really seeds an unreadable pending file for Q6',
     'scripts/test_telegram_dispatch_matrix.py',
     '        with open(cfg.pending_file, "wb") as f:\n            f.write(PENDING_RAW[0])\n        return\n',
     '        pass\n',
     'test_telegram_dispatch_matrix.py'),

    ('the callback matrix records an unreadable pending file as its bytes',
     'scripts/test_telegram_callback_matrix.py',
     '                else f"unreadable: {raw!r}"\n',
     '                else []\n',
     'test_telegram_callback_matrix.py'),

    ("the auto-update batch carries the other hosts' pending entries over",
     'app/telegram_bot.py',
     '                _pending.write(self.config.pending_file, others + remaining)\n',
     '                _pending.write(self.config.pending_file, remaining)\n',
     'test_host_state_wiring.py'),

    # Q7b: the drain after a single update gets the checker the tap was
    # called with, so a queued local key no longer runs on the tapped
    # remote host's checker (T3 "queue drain after a remote tap"); the
    # reverse row ("…after a local tap") holds that a queued remote key
    # still runs on its own host's.
    # Since Q13 the engine's drainer looks each queued key's checker up
    # in the registry itself; there is no tapped checker to hand on.
    ('a drained entry runs on its own host\'s checker, not the tapped one\'s',
     'app/update_engine.py',
     '            for h in hosts:\n                if getattr(h, "is_local", False):\n',
     '            for h in hosts:\n                if not getattr(h, "is_local", False):\n',
     'test_telegram_callback_matrix.py'),

    ('…and a queued remote key runs on its own host\'s checker',
     'app/update_engine.py',
     '        for h in hosts:\n            if getattr(h, "name", None) == host_name:\n',
     '        for h in hosts:\n            if getattr(h, "is_local", False):\n',
     'test_telegram_callback_matrix.py'),

    ('…and a tapped remote key runs on its own host\'s checker',
     'app/telegram_bot.py',
     '        host = self._host_by_name(split_host_key(container_key)[0])\n'
     '        checker = self._checker_for(host, checker)\n',
     '        host = self._host_by_name(split_host_key(container_key)[0])\n',
     'test_telegram_callback_matrix.py'),

    ('…and an engine without a registry finds the local checker it was given',
     'app/update_engine.py',
     '            return getattr(self, "local_checker", None)\n',
     '            return None\n',
     'test_telegram_callback_matrix.py'),

    # Q8: the drain loop moved into UpdateEngine.drain_queue. Its rules
    # had no guard of their own before; test_update_queue drives the
    # engine with a run_one recorder, and Telegram's wrapper on top.
    ("the drain stops for a pending self-update",
     "app/update_engine.py",
     "        if not self._queued_selfupdate and not swapping:\n"
     "            return False\n",
     "        if True:\n"
     "            return False\n",
     "test_update_queue.py"),

    ("…and names what it dropped",
     "app/update_engine.py",
     '            say("update_queue_dropped_selfupdate", {"keys": left})\n',
     "            pass\n",
     "test_update_queue.py"),

    ("a failure in the drain takes its group-mates off the queue",
     "app/update_engine.py",
     "            if last_group:\n"
     "                self.drop_group_mates(last_group, group_of=group_of, say=say)\n",
     "            if False:\n"
     "                self.drop_group_mates(last_group, group_of=group_of, say=say)\n",
     "test_update_queue.py"),

    ("…and says which, with the group",
     "app/update_engine.py",
     '            say("update_queue_skipped_group", {"group": group, "keys": mates})\n',
     "            pass\n",
     "test_update_queue.py"),

    ("the group a drained run leaves is the one its failure takes down",
     "app/update_engine.py",
     "                last_group = run_one(key)\n",
     "                run_one(key)\n",
     "test_update_queue.py"),

    # Q10 replaced the probe and its re-enqueue ("a drained entry that
    # loses the race goes back on the queue", "…and the per-entry probe
    # gives the lock straight back") with a claim held through each
    # entry; their entries are further down.

    ("a drained run that raises is said and the drain goes on",
     "app/update_engine.py",
     "                last_group = None\n                continue\n",
     "                return\n",
     "test_update_queue.py"),

    ("…said, with the key and the error",
     "app/update_engine.py",
     '                say("entry_failed", {"key": key, "error": str(e)})\n',
     "                pass\n",
     "test_update_queue.py"),

    # Q13: Telegram's drain is gone. A failed tap drops its own queued
    # group-mates before it lets go of the lock, and the engine's drainer
    # names what its loop reports, the way Telegram's `_say_drain` did.
    ("a failed tap takes its queued group-mates off before it lets go",
     "app/telegram_bot.py",
     "                if last_group:\n"
     "                    # A failed container takes its queued group-mates\n",
     "                if False:\n"
     "                    # A failed container takes its queued group-mates\n",
     "test_single_update_report.py"),

    ("…and a drained run's failed group, from the run itself",
     "app/update_engine.py",
     "            return last_group\n        return None\n\n    def _seam(self):",
     "            return None\n        return None\n\n    def _seam(self):",
     "test_update_queue_sweep.py"),

    ("…found through the engine's own group lookup",
     "app/update_engine.py",
     "            return gid or None\n",
     "            return None\n",
     "test_update_queue_sweep.py"),

    ("…and names the containers the drain reports",
     "app/update_engine.py",
     '            kw["names"] = ", ".join(f"`{self._key_label(k)}`"\n'
     '                                    for k in params["keys"])\n',
     '            kw["names"] = ""\n',
     "test_update_queue.py"),

    ("…and cuts a raised error to 200 characters",
     "app/update_engine.py",
     "{params['error'][:200]}\")\n",
     "{params['error']}\")\n",
     "test_update_queue.py"),

    # Q10: the drain claims before it takes an entry, holds the claim
    # through it and is its one releaser. Before, it took the lock, gave
    # it straight back and let the run claim again; a claim landing in
    # between sent the entry to the back with a second "queued".
    ("a drained entry whose claim is lost keeps its place at the head",
     "app/update_engine.py",
     '            if not self.claim_update(hosts=[mine]):\n'
     '                # Something else holds it.',
     '            if not self.claim_update(hosts=[mine]):\n'
     '                self.enqueue_update(self.take_queued_update(host=mine))\n'
     '                return\n'
     '                # Something else holds it.',
     "test_update_queue.py"),

    ("…and the drain holds its claim through the entry",
     "app/update_engine.py",
     '            key = self.take_queued_update(host=mine)\n'
     '            if key is None:\n'
     '                # Emptied between',
     '            self.release_update(hosts=[mine], kick=False)\n'
     '            key = self.take_queued_update(host=mine)\n'
     '            if key is None:\n'
     '                # Emptied between',
     "test_update_queue.py"),

    ("…and gives it back after each entry",
     "app/update_engine.py",
     '            self.release_update(after=after, kick=False, hosts=[mine])\n'
     '\n'
     '    def _drop_for_selfupdate(',
     '            pass\n'
     '\n'
     '    def _drop_for_selfupdate(',
     "test_update_queue.py"),

    ("…handing each release the connection's after()",
     "app/update_engine.py",
     '            self.release_update(after=after, kick=False, hosts=[mine])\n'
     '\n'
     '    def _drop_for_selfupdate(',
     '            self.release_update(after=None, kick=False, hosts=[mine])\n'
     '\n'
     '    def _drop_for_selfupdate(',
     "test_update_queue.py"),

    ("…and does not claim at all for an empty queue",
     "app/update_engine.py",
     '            if not self.has_queued_updates(mine):\n'
     '                return\n'
     '            # Claimed per entry',
     '            # Claimed per entry',
     "test_update_queue.py"),

    ("a queue emptied between the drain's look and its claim gives the claim back",
     "app/update_engine.py",
     '                # Emptied between the look and the claim.\n'
     '                self.release_update(after=after, kick=False, hosts=[mine])\n',
     '                # Emptied between the look and the claim.\n',
     "test_update_queue.py"),

    # Q10 review: the rest was named and dropped before the self-update
    # had run, under the drain's claim. A self-update that came back
    # without a restart lost b and c for nothing, and a `say` that raised
    # there kept the update lock for good.
    ("a drained entry is given back before anything is said about it",
     "app/update_engine.py",
     '            # this entry runs from this release, through `after`, and the\n'
     '            # top of the loop then sees whether it is restarting.\n'
     '            self.release_update(after=after, kick=False, hosts=[mine])\n',
     '            # this entry runs from this release, through `after`, and the\n'
     '            # top of the loop then sees whether it is restarting.\n'
     '            if self._drop_for_selfupdate(say):\n'
     '                self.release_update(after=after, kick=False, hosts=[mine])\n'
     '                return\n'
     '            self.release_update(after=after, kick=False, hosts=[mine])\n',
     "test_update_queue.py"),

    ("…a self-update after a drained entry that does not restart drops nothing",
     "app/update_engine.py",
     '            # top of the loop then sees whether it is restarting.\n'
     '            self.release_update(after=after, kick=False, hosts=[mine])\n',
     '            # top of the loop then sees whether it is restarting.\n'
     '            _su = self._queued_selfupdate\n'
     '            self.release_update(after=after, kick=False, hosts=[mine])\n'
     '            if _su:\n'
     '                self.drop_queued_updates()\n'
     '                return\n',
     "test_update_queue.py"),

    ("…and a swap under way names the rest it takes with it",
     "app/update_engine.py",
     "        if not self._queued_selfupdate and not swapping:\n",
     "        if not self._queued_selfupdate:\n",
     "test_update_queue.py"),

    ("a drained entry that crashed is given back inside the crash, so after() sees it",
     "app/update_engine.py",
     "            except BaseException as e:\n"
     "                # Given back inside the handler",
     "            except BaseException as _crash:\n"
     "                e = _crash\n"
     "            else:\n"
     "                e = None\n"
     "            if e is not None:\n"
     "                # Given back inside the handler",
     "test_update_queue.py"),

    ("…and a drained run that exits is not swallowed",
     "app/update_engine.py",
     "                if not isinstance(e, Exception):\n                    raise\n",
     "                if False:\n                    raise\n",
     "test_update_queue.py"),

    ("…nor left holding the lock",
     "app/update_engine.py",
     '                self.release_update(after=after, kick=False, hosts=[mine])\n'
     '                if not isinstance(e, Exception):\n',
     '                if not isinstance(e, Exception):\n',
     "test_update_queue.py"),

    # Since Q13 a drained entry is the engine's `_drain_one`, which runs
    # under the drain's claim and never touches the lock itself.
    ('a drained entry does not claim for itself',
     'app/update_engine.py',
     '        seam = self._seam()\n'
     '        since = self._taken_since(key)',
     '        if not self.claim_update():\n'
     '            return None\n'
     '        seam = self._seam()\n'
     '        since = self._taken_since(key)',
     'test_update_queue.py'),

    ("…nor give back the drain's claim",
     "app/update_engine.py",
     "        for k, target, _success, msg, last_group in results:\n",
     "        self.release_update()\n"
     "        for k, target, _success, msg, last_group in results:\n",
     "test_update_queue.py"),

    ("…and the drainer hands each release the engine's self-update hand-over",
     "app/update_engine.py",
     '                             after=after or self._hand_on_selfupdate,\n',
     '                             after=after,\n',
     "test_update_queue.py"),

    ("…or the after() of the release that kicked it",
     "app/update_engine.py",
     '                             after=after or self._hand_on_selfupdate,\n',
     '                             after=self._hand_on_selfupdate,\n',
     "test_update_queue.py"),

    ("…which starts a self-update queued behind a drained entry",
     "app/update_engine.py",
     "            selfupdate.run_queued(ctx)\n",
     "            pass\n",
     "test_update_queue.py"),

    # Q13 review: a release with no `after` (check_selfupdate_auto) left
    # a queued self-update waiting, and the drainer dropped the queue
    # "because a self-update restarts first". It hands it on itself now,
    # once, before it looks at the queue.
    ("a self-update stranded behind a release with no after() is handed on by the drainer",
     "app/update_engine.py",
     "                    if self.claim_update():\n"
     "                        self.release_update(after=after, kick=False)\n"
     "                        continue\n",
     "                    pass\n",
     "test_update_queue_sweep.py"),

    ("…once: a hand-over that leaves it waiting falls through to the drop",
     "app/update_engine.py",
     "                    handed_on = True\n",
     "                    pass\n",
     "test_update_queue_sweep.py"),

    # Q13 review 2: a scheduled pass claims and releases once per step
    # (self-update check, each host, both cleanups), and every release
    # kicked the drainer — a queued key took the lock between two hosts
    # and the next host's batch was skipped. The pass holds the drainer
    # back until _after_tick. Each applied by hand, red without a
    # traceback.
    ("a scheduled pass keeps the drainer out of the gaps between its hosts",
     "app/scheduler.py",
     "        self._hold_queue()\n",
     "        pass  # MUTATION: no hold\n",
     "test_scheduler_pass_queue.py"),

    ("…a kick while the drainer is held starts nothing",
     "app/update_engine.py",
     '                if getattr(self, "_drain_holds", 0):\n',
     "                if False:  # MUTATION\n",
     "test_scheduler_pass_queue.py"),

    ("…the end of the pass lets the kept kick go",
     "app/scheduler.py",
     "                self._let_queue_go()\n"
     "                engine.sweep_queue(engine.kick_drain)\n",
     "                engine.sweep_queue(engine.kick_drain)\n",
     "test_scheduler_pass_queue.py"),

    ("…and letting the hold go starts the drainer it kept",
     "app/update_engine.py",
     "            started = self.kick_drain(after=kept[0])\n",
     "            started = None  # MUTATION\n",
     "test_scheduler_pass_queue.py"),

    # Every way out of `_run` lets the pass's hold go, in one `finally`:
    # the applied self-update's `return` and an error out of the loop.
    # Before, the `return` let go by itself and an error left the hold
    # counted for good (followup to cbd4790: a raising host list froze
    # the queue for every front end). Applied by hand: the self-update
    # row and the three raising-pass rows go red, no traceback.
    ("…an applied self-update leaves no hold behind, and neither does "
     "a pass that raises out of the loop",
     "app/scheduler.py",
     "        finally:\n            self._let_queue_go()\n",
     "        finally:\n            pass  # MUTATION\n",
     "test_scheduler_pass_queue.py"),

    ("…the deferred check after a restart holds the drainer too",
     "app/scheduler.py",
     "                    engine.hold_drain()\n",
     "                    pass  # MUTATION\n",
     "test_scheduler_pass_queue.py"),

    ("…and lets it go after its last host",
     "app/scheduler.py",
     "                        engine.let_drain_go()\n",
     "                        pass  # MUTATION\n",
     "test_scheduler_pass_queue.py"),

    ("…holds are counted: a pass and a deferred check both let go first",
     "app/update_engine.py",
     '                self._drain_holds = getattr(self, "_drain_holds", 0) + 1\n',
     "                self._drain_holds = 1  # MUTATION\n",
     "test_scheduler_pass_queue.py"),

    # Q12: Telegram's "Update all" runs one batch per host, each with
    # that host's checker, so the netns snapshot and a group head's
    # cascade reach the entry's own host.
    ("Update all splits a mixed snapshot into one batch per host",
     "app/telegram_bot.py",
     "                by_host.setdefault(pending_host(u), []).append(u)\n",
     "                by_host.setdefault(LOCAL_HOST, []).append(u)  # MUTATION: one batch\n",
     "test_telegram_callback_matrix.py"),

    ("…driven with a stand-in bot: one batch per host, in host order",
     "app/telegram_bot.py",
     "                by_host.setdefault(pending_host(u), []).append(u)\n",
     "                by_host.setdefault(LOCAL_HOST, []).append(u)  # MUTATION: one batch\n",
     "test_batch_host_routing.py"),

    ("…each host's batch takes that host's checker, not the caller's",
     "app/telegram_bot.py",
     "                            return getattr(host, \"checker\", None) or updater\n",
     "                            return updater  # MUTATION: the caller's checker\n",
     "test_telegram_callback_matrix.py"),

    ("…so a remote group head's dependents restart on that host",
     "app/telegram_bot.py",
     "                            return getattr(host, \"checker\", None) or updater\n",
     "                            return updater  # MUTATION: the caller's checker\n",
     "test_batch_host_routing.py"),

    ("Update all: a host that stops answering fails its own entry, the "
     "rest still report",
     "app/telegram_bot.py",
     "                    proactive_cleanup=not cleaned, snapshot_fails_entry=True,\n                    held=held, progress=progress)\n",
     "                    proactive_cleanup=not cleaned,  # MUTATION: the snapshot raises out\n                    held=held, progress=progress)\n",
     "test_telegram_callback_matrix.py"),

    ("Update all prunes a full local disk once, not once per host batch",
     "app/telegram_bot.py",
     "                    proactive_cleanup=not cleaned, snapshot_fails_entry=True,\n                    held=held, progress=progress)\n",
     "                    proactive_cleanup=True, snapshot_fails_entry=True,  # MUTATION\n                    held=held, progress=progress)\n",
     "test_batch_host_routing.py"),

    ("…because it remembers that a host's batch pruned",
     "app/telegram_bot.py",
     "                cleaned = cleaned or bool(\n"
     "                    getattr(self.engine, \"_batch_cleaned\", False))\n",
     "                cleaned = False  # MUTATION: forgets the prune\n",
     "test_batch_host_routing.py"),

    # Q12 review: the three batch sites that take the batch's checker for
    # an entry's host. Each mutation hands that site the LOCAL host's
    # checker instead, which is what a mixed batch did before Q12. Each
    # applied by hand and red without a traceback.
    ("Update all: a remote head that rolls back has its dependents kicked "
     "on its own host",
     "app/update_engine.py",
     '                                u["name"], members[1:], checker,\n',
     '                                u["name"], members[1:], next((h.checker for h in (getattr(self, "hosts", None) or ()) if getattr(h, "is_local", False)), checker),  # MUTATION\n',
     "test_batch_host_routing.py"),

    ("…a remote head that updates has its dependents restarted on its own "
     "host",
     "app/update_engine.py",
     '                                    u["name"], deps, checker,\n',
     '                                    u["name"], deps, next((h.checker for h in (getattr(self, "hosts", None) or ()) if getattr(h, "is_local", False)), checker),  # MUTATION\n',
     "test_batch_host_routing.py"),

    ("…and a remote entry's netns owner is asked of its own host",
     "app/update_engine.py",
     '                tn = checker.netns_target_name(u["name"])\n',
     '                tn = next((h.checker for h in (getattr(self, "hosts", None) or ()) if getattr(h, "is_local", False)), checker).netns_target_name(u["name"])  # MUTATION\n',
     "test_batch_host_routing.py"),

    ("Update all: a local daemon that hangs in the snapshot still ends "
     "with a summary; /update <pattern>: a host that stops answering "
     "fails its own entries, and the host after it still updates",
     "app/telegram_bot.py",
     "                    proactive_cleanup=not cleaned, snapshot_fails_entry=True,\n                    held=held, progress=progress)\n",
     "                    proactive_cleanup=not cleaned,  # MUTATION: the snapshot raises out\n                    held=held, progress=progress)\n",
     "test_batch_host_routing.py"),

    # S1: the end of a scheduler pass has its own method, and the
    # scheduler holds the engine. Each applied by hand, red without a
    # traceback.
    ("the scheduler takes the bot's engine when it is not handed one",
     "app/scheduler.py",
     '                       else getattr(bot, "engine", None))\n',
     '                       else None)  # MUTATION\n',
     "test_scheduler_after_tick.py"),

    ("…and an engine handed in wins over the bot's",
     "app/scheduler.py",
     '        self.engine = (engine if engine is not None\n'
     '                       else getattr(bot, "engine", None))\n',
     '        self.engine = getattr(bot, "engine", None)  # MUTATION\n',
     "test_scheduler_after_tick.py"),

    ("main.py hands the scheduler the engine it built",
     "app/main.py",
     "    scheduler = Scheduler(config, checker, bot, hosts=host_registry,\n"
     "                          engine=engine)\n",
     "    scheduler = Scheduler(config, checker, bot, hosts=host_registry)\n",
     "test_scheduler_after_tick.py"),

    ("every pass of the scheduler loop ends in _after_tick, before the "
     "sleep",
     "app/scheduler.py",
     "                self._after_tick()\n\n                time.sleep(30)\n",
     "                time.sleep(30)  # MUTATION: no end-of-pass work\n",
     "test_scheduler_after_tick.py"),

    ("_after_tick gives held notifications their next go",
     "app/scheduler.py",
     "            notify_retry.flush()\n",
     "            pass  # MUTATION: nothing is resent\n",
     "test_scheduler_after_tick.py"),

    ("…and a flush that raises stays in the log instead of ending the "
     "scheduler thread",
     "app/scheduler.py",
     "        except Exception as e:\n"
     "            print(f\"Notify retry error: {e}\")\n",
     "        except ImportError as e:  # MUTATION\n"
     "            print(f\"Notify retry error: {e}\")\n",
     "test_scheduler_after_tick.py"),

    ("the cron minute in maintenance mode skips _after_tick",
     "app/scheduler.py",
     "                        # check, monitor and `_after_tick`.\n"
     "                        time.sleep(30)\n",
     "                        # check, monitor and `_after_tick`.\n"
     "                        self._after_tick()  # MUTATION\n"
     "                        time.sleep(30)\n",
     "test_scheduler_after_tick.py"),

    ("an applied self-update leaves the loop without _after_tick",
     "app/scheduler.py",
     "                        # hold go on the way out.\n"
     "                        return\n",
     "                        # hold go on the way out.\n"
     "                        self._after_tick()  # MUTATION\n"
     "                        return\n",
     "test_scheduler_after_tick.py"),

    # Q13: one drainer, the engine's, kicked by every release and by
    # both sweeps, on every install. Each goes red in the procedure named;
    # the drainer's rows are in test_update_queue_sweep.py, the
    # releasers in test_update_lock_sites.py.
    ("queued work runs on an install without a Telegram poll loop",
     "app/scheduler.py",
     "                engine.sweep_queue(engine.kick_drain)\n",
     "                pass\n",
     "test_update_queue_sweep.py"),

    ("…and the scheduler's sweep still keeps the sweep's rules",
     "app/scheduler.py",
     "                engine.sweep_queue(engine.kick_drain)\n",
     "                engine.kick_drain()\n",
     "test_update_queue_sweep.py"),

    ('two kicks at once start one drainer for a host',
     "app/update_engine.py",
     '                    if h in drainers or (hosts is not None\n',
     '                    if (hosts is not None\n',
     "test_parallel_hosts.py"),

    ("…and the drainer gives the slot back when it is done",
     "app/update_engine.py",
     '            with self._update_queue_lock:\n'
     '                (getattr(self, "_drainers", None) or {}).pop(host, None)\n'
     '        # Not after a drain that raised',
     '            pass\n'
     '        # Not after a drain that raised',
     "test_update_queue_sweep.py"),

    ("every release works off what queued behind it",
     "app/update_engine.py",
     "            if kick:\n                self.kick_drain(after=after)\n",
     "            pass\n",
     "test_update_queue_sweep.py"),

    ("…which the lock-site drive sees for every releasing site",
     "app/update_engine.py",
     "            if kick:\n                self.kick_drain(after=after)\n",
     "            pass\n",
     "test_update_lock_sites.py"),

    ("…after its own after(): a queued self-update goes first",
     "app/update_engine.py",
     "        try:\n"
     "            if after is not None:\n"
     "                after()\n"
     "        finally:\n"
     "            if kick:\n"
     "                self.kick_drain(after=after)\n",
     "        if kick:\n"
     "            self.kick_drain(after=after)\n"
     "        if after is not None:\n"
     "            after()\n",
     "test_update_queue_sweep.py"),

    ("a release that lands while the drainer leaves is not lost",
     "app/update_engine.py",
     "            self.sweep_queue(lambda: self.kick_drain(after=after))\n",
     "            pass\n",
     "test_update_queue_sweep.py"),

    ("a drain that raised is not restarted by itself",
     "app/update_engine.py",
     "        if finished:\n"
     "            self.sweep_queue(lambda: self.kick_drain(after=after))\n",
     "        if True:\n"
     "            self.sweep_queue(lambda: self.kick_drain(after=after))\n",
     "test_update_queue_sweep.py"),

    ("a drained update is said on Telegram, beside the plugins' card",
     "app/update_engine.py",
     "            starting=starting, report=report, done=done,\n",
     "            starting=starting, report=None, done=done,\n",
     "test_update_queue_sweep.py"),

    ('…and what did not run is told to every channel',
     'app/update_engine.py',
     '                text = self._drain_skipped_text(k, msg, since=since)\n'
     '                seam.tell(text)\n',
     '                text = self._drain_skipped_text(k, msg, since=since)\n'
     '                seam.update_line(text)\n',
     'test_update_queue_sweep.py'),

    ("…while the result line stays Telegram's, not a second card",
     "app/broadcast.py",
     "        if tg is not None and getattr(tg, \"enabled\", False):\n"
     "            return tg.send_message(text)\n"
     "        return None\n\n"
     "    def tell(self, text, skip=(), others=None):",
     "        if self.notifier is not None:\n"
     "            self.notifier.send_message(text)\n"
     "        if tg is not None and getattr(tg, \"enabled\", False):\n"
     "            return tg.send_message(text)\n"
     "        return None\n\n"
     "    def tell(self, text, skip=(), others=None):",
     "test_update_queue_sweep.py"),

    ("…and the drain's notices go to every channel",
     "app/update_engine.py",
     "        self._seam().tell(text)\n",
     "        self._seam().update_line(text)\n",
     "test_update_queue_sweep.py"),

    ("main.py hands the engine the shared self-update context",
     "app/main.py",
     "    engine.selfupdate_ctx = su_ctx\n",
     "",
     "test_update_queue_sweep.py"),

    ("selfupdate.start's raw release is the one releaser exempt from the drain",
     "app/selfupdate.py",
     "        elif not swap:\n            ctx._update_lock.release()\n",
     "        elif not swap:\n            ctx._update_lock.release()\n"
     "            ctx.engine.kick_drain()\n",
     "test_update_lock_sites.py"),

    # ── Q16: Telegram's "Update all", /updateall and a busy /update ──
    ('a busy "Update all" on Telegram queues its set instead of refusing it',
     'app/telegram_bot.py',
     '        claimed, outcomes = self.engine.claim_or_queue_many(keys)\n',
     '        claimed, outcomes = self.engine.claim_update(), []\n',
     'test_update_lock_sites.py'),

    ("…one queued container is told what a tap is told",
     'app/telegram_bot.py',
     '        if len(outcomes) == 1:\n',
     '        if False:\n',
     'test_update_lock_sites.py'),

    ("…several get a heading that names the container being updated",
     'app/telegram_bot.py',
     '        running = [self._key_label(k) for k in self.engine.updating]\n',
     '        running = []\n',
     'test_telegram_callback_matrix.py'),

    ("…a batch that does not fit is answered once, as a whole",
     'app/telegram_bot.py',
     '        if full is not None:\n'
     '            return self.t("update_batch_queue_full", count=len(outcomes),\n',
     '        if False:\n'
     '            return self.t("update_batch_queue_full", count=len(outcomes),\n',
     'test_telegram_callback_matrix.py'),

    ("…each queued container in it is told its place",
     'app/telegram_bot.py',
     '                lines.append(self.t("update_batch_line_queued", name=name,\n'
     '                                    pos=params.get("pos", 0)))\n',
     '                lines.append(self.t("update_batch_line_queued", name=name,\n'
     '                                    pos=1))\n',
     'test_parallel_hosts.py'),

    ("…and one already waiting is told so, not given a place",
     'app/telegram_bot.py',
     '                    "update_batch_line_already_queued", name=name,\n',
     '                    "update_batch_line_queued", name=name,\n',
     'test_telegram_callback_matrix.py'),

    ('…a busy "Update all" with nothing pending says so, not "busy"',
     'app/telegram_bot.py',
     '            answer = (self._queued_answer(outcomes) if outcomes\n'
     '                      else self.t("no_pending_updates"))\n',
     '            answer = (self._queued_answer(outcomes) if outcomes\n'
     '                      else self.t("update_already_running"))\n',
     'test_telegram_callback_matrix.py'),

    ("a busy /update checks nothing and asks no host (#26)",
     'app/telegram_bot.py',
     '        if self.update_running:\n'
     '            # Busy (Q16): no lookup and no check now',
     '        if False:\n'
     '            # Busy (Q16): no lookup and no check now',
     'test_check_glob_only.py'),

    ("…and hands on what the pending list holds for the pattern",
     'app/telegram_bot.py',
     '            entries = self._pending_matching(arg, targets)\n',
     '            entries = []\n',
     'test_check_glob_only.py'),

    ("…a plain name only exactly, never a prefix of a pending name",
     'app/telegram_bot.py',
     '        return [e for e in entries if e.get("name") == arg]\n',
     '        return [e for e in entries\n'
     '                if (e.get("name") or "").startswith(arg)]\n',
     'test_check_glob_only.py'),

    ("…a glob through the one glob rule, ignoring case like the free path",
     'app/telegram_bot.py',
     '            hit = set(lifecycle.glob_filter(\n'
     '                arg, [e.get("name") or "" for e in entries]))\n',
     '            hit = {e.get("name") for e in entries\n'
     '                   if e.get("name") == arg}\n',
     'test_check_glob_only.py'),

    ("…on the hosts the command names, not only the local one",
     'app/telegram_bot.py',
     '        hosts = ([h.name for h in targets] if targets is not None\n'
     '                 else [LOCAL_HOST])\n',
     '        hosts = [LOCAL_HOST]\n',
     'test_telegram_callback_matrix.py'),

    ("a busy major confirmation says it was not queued and still waits",
     'app/telegram_bot.py',
     '                "major_confirm_busy", name=name,\n',
     '                "update_already_running", name=name,\n',
     'test_update_lock_sites.py'),

    # Q16 review: the confirm callback takes the prompt's buttons away
    # before it knows the lock is held, so the refusal brings them back.
    ("…and brings Confirm/Skip back, since the tap took the prompt's away",
     'app/telegram_bot.py',
     '                tag=self._entry_host_tag({"host": host_name})),\n'
     '                reply_markup=self._major_keyboard(host_key(host_name, name)))\n',
     '                tag=self._entry_host_tag({"host": host_name})),\n'
     '                reply_markup=None)\n',
     'test_telegram_callback_matrix.py'),

    ("…for that container on its own host",
     'app/telegram_bot.py',
     '                tag=self._entry_host_tag({"host": host_name})),\n'
     '                reply_markup=self._major_keyboard(host_key(host_name, name)))\n',
     '                tag=self._entry_host_tag({"host": host_name})),\n'
     '                reply_markup=self._major_keyboard(name))\n',
     'test_telegram_callback_matrix.py'),

    # Q16 review: a busy glob queues only what is pending; the rest it
    # matches was not checked, and the answer says so.
    ("a busy /update <glob> says the other matches were not checked",
     'app/telegram_bot.py',
     '            if queued_note and waits:\n',
     '            if False and waits:\n',
     'test_telegram_callback_matrix.py'),

    # Q16 review 2: nothing queued (queue full, or the match is the one
    # running) gets no "were queued" under it.
    ("…but only when something of it waits on the queue",
     'app/telegram_bot.py',
     '            waits = any(a in ("update_queued", "update_already_queued")\n',
     '            waits = True or any(a in ("update_queued", "update_already_queued")\n',
     'test_telegram_callback_matrix.py'),

    ("…an earlier queued match counts as waiting too",
     'app/telegram_bot.py',
     '            waits = any(a in ("update_queued", "update_already_queued")\n',
     '            waits = any(a in ("update_queued",)\n',
     'test_telegram_callback_matrix.py'),

    ("…the busy /update hands that line on to run_updates",
     'app/telegram_bot.py',
     '                                     "queued_note": note}).start()\n',
     '                                     "queued_note": None}).start()\n',
     'test_check_glob_only.py'),

    ("…only for a glob, not for a plain pending name",
     'app/telegram_bot.py',
     '                    if lifecycle.is_glob(arg) else None)\n',
     '                    if True else None)\n',
     'test_check_glob_only.py'),

    ("…and names the typed pattern in every language",
     'app/lang/de.json',
     '"Eingereiht ist nur, was schon als Update bekannt war. Weitere Treffer für `{pattern}` wurden',
     '"Eingereiht ist nur, was schon als Update bekannt war. Weitere Treffer für `{muster}` wurden',
     'test_reply_params.py'),

    ("the queue holds two hosts' 'Update all' of twenty, one after the other",
     'app/update_engine.py',
     '    UPDATE_QUEUE_MAX = 50\n',
     '    UPDATE_QUEUE_MAX = 10\n',
     'test_update_queue.py'),

    ("a queued tap no longer promises the next turn",
     'app/lang/en.json',
     '  "update_queued": "🕒 `{name}` queued — position {pos}. It runs when its turn comes.",\n',
     '  "update_queued": "🕒 `{name}` queued — position {pos}. It starts when the current update finishes.",\n',
     'test_update_lock_sites.py'),

    ("a queued batch's heading exists in every language",
     'app/lang/ja.json',
     '  "update_batch_queued": "🕒 いま別の更新が実行中です。以下は順番待ちに入り、順番が来たら実行します:",\n',
     '',
     'test_lang_parity.py'),

    ("…and each language's line fills the place it is given",
     'app/lang/de.json',
     '  "update_batch_line_queued": "• `{name}` — Platz {pos}",\n',
     '  "update_batch_line_queued": "• `{name}` — Platz {position}",\n',
     'test_reply_params.py'),

    ("T3's release goes through the engine's door, so the drainer runs",
     'scripts/test_telegram_callback_matrix.py',
     '            bot.engine.release_update()\n',
     '            bot._update_lock.release()\n',
     'test_telegram_callback_matrix.py'),

    # ── Q16f: a pin or an exclusion holds for a queued update too ──
    ("a pinned container tapped while busy is not queued",
     'app/update_engine.py',
     '        why = self.held_back(container_key)\n',
     '        why = None\n',
     'test_queue_held_back.py'),

    ("…nor in a batch (Update all, a busy /update, Discord, the Web UI)",
     'app/update_engine.py',
     '            why = None if k in running else self.held_back(k, pins=pins)\n',
     '            why = None\n',
     'test_queue_held_back.py'),

    ("…a key that was already waiting is taken off the queue when a tap "
     "answers it is pinned — unpinning it later must not let the drain run it",
     'app/update_engine.py',
     '            self._unqueue_held({container_key: why})\n',
     '            pass\n',
     'test_queue_held_back.py'),

    ("…the same for a batch that names it again",
     'app/update_engine.py',
     '        self._unqueue_held(held)\n',
     '        pass\n',
     'test_queue_held_back.py'),

    ("…and for an exclusion as much as for a pin",
     'app/update_engine.py',
     '                if why in ("pinned", "excluded")}\n',
     '                if why == "pinned"}\n',
     'test_queue_held_back.py'),

    ("…an unreadable pin list refuses the whole batch at the claim",
     'app/update_engine.py',
     '        if "pin_list_unreadable" in held.values():\n',
     '        if False:\n',
     'test_queue_held_back.py'),

    ("…the drain asks again right before it runs an entry",
     'app/update_engine.py',
     '        why = self.held_back(key, labels=True)\n',
     '        why = None\n',
     'test_queue_held_back.py'),

    ("…and there it reads the container's labels from its host",
     'app/update_engine.py',
     '        why = self.held_back(key, labels=True)\n',
     '        why = self.held_back(key, labels=False)\n',
     'test_queue_held_back.py'),

    ("…a docksentry.pin label holds it",
     'app/update_engine.py',
     '            if flag(lab, "pin") is True:\n',
     '            if False:\n',
     'test_queue_held_back.py'),

    ("…docksentry.exclude / enable=false hold it",
     'app/update_engine.py',
     '            if flag(lab, "enable") is False or flag(lab, "exclude") is True:\n',
     '            if False:\n',
     'test_queue_held_back.py'),

    ("…EXCLUDE_CONTAINERS holds it",
     'app/update_engine.py',
     '        if name_matches(name, getattr(cfg, "exclude_containers", None) or []):\n',
     '        if False:\n',
     'test_queue_held_back.py'),

    ("…the pin list holds it",
     'app/update_engine.py',
     '            if name in pinned:\n',
     '            if False:\n',
     'test_queue_held_back.py'),

    ("…an unreadable pin list is told apart from a pin",
     'app/update_engine.py',
     '            if pinned is EVERYTHING_PINNED:\n',
     '            if False:\n',
     'test_queue_held_back.py'),

    ("…the answer says pinned, not excluded",
     'app/update_engine.py',
     '            return "update_not_queued_pinned", {}\n',
     '            return "update_not_queued_excluded", {}\n',
     'test_queue_held_back.py'),

    ("…the drain says why it skipped the entry",
     'app/update_engine.py',
     '            seam.tell(self._t(f"update_queue_skipped_{why}",\n',
     '            seam.tell(self._t("update_queue_skipped_pinned",\n',
     'test_queue_held_back.py'),

    ('…an unreadable pin list at the drain refuses the entry, said as such',
     'app/update_engine.py',
     '        if why == "pin_list_unreadable":\n'
     '            # Named: two entries refused here',
     '        if False:\n'
     '            # Named: two entries refused here',
     'test_queue_held_back.py'),

    ("…a label hold names the label, not a pin set while it waited",
     'app/update_engine.py',
     '                return "pinned_label"\n',
     '                return "pinned"\n',
     'test_queue_held_back.py'),

    ("Telegram names a pinned member of a queued batch",
     'app/telegram_bot.py',
     '                lines.append(self.t("update_batch_line_pinned", name=name))\n',
     '                lines.append(self.t("update_batch_line_same_running", name=name))\n',
     'test_queue_held_back.py'),

    ("…says a batch refused for the pin list once",
     'app/telegram_bot.py',
     '        if any(a == "update_refused_pin_list" for _k, a, _p in outcomes):\n'
     '            # Refused as a whole: nobody can tell what is pinned (Q16f).\n',
     '        if False:\n'
     '            # Refused as a whole: nobody can tell what is pinned (Q16f).\n',
     'test_queue_held_back.py'),

    ("…and puts no queue heading over a batch where nothing waits",
     'app/telegram_bot.py',
     '        lines = [] if not waits else (\n',
     '        lines = [] if False else (\n',
     'test_queue_held_back.py'),

    ('the "Update all" toast says queued when it was queued',
     'app/telegram_bot.py',
     '                  "queued": "updates_queued_cb"}\n',
     '                  "queued": "updates_starting_cb"}\n',
     'test_queue_held_back.py'),

    ("…and not started when nothing waits",
     'app/telegram_bot.py',
     '            decide("queued" if waits else "refused")\n',
     '            decide("queued")\n',
     'test_queue_held_back.py'),

    ("…nor when the claim finds nothing pending",
     'app/telegram_bot.py',
     '                decide("refused")\n',
     '                decide("started")\n',
     'test_telegram_dispatch_matrix.py'),

    ('a busy "Update all" that does not fit brings its buttons back',
     'app/telegram_bot.py',
     '            if keyboard and any(a == "update_queue_full"\n',
     '            if False and any(a == "update_queue_full"\n',
     'test_telegram_callback_matrix.py'),

    ("…the tap hands run_updates the message's own keyboard",
     'app/telegram_bot.py',
     '                                     "keyboard": keyboard})\n',
     '                                     "keyboard": None})\n',
     'test_queue_held_back.py'),

    ("Discord says a pinned or excluded container was not queued",
     'app/discord_bot.py',
     '                lines.append(self.t(answer, name=name))\n',
     '                lines.append(self.t("update_same_running", name=name))\n',
     'test_queue_held_back.py'),

    ("…and a request refused for the pin list once",
     'app/discord_bot.py',
     '        if any(a == "update_refused_pin_list" for _k, a, _p in outcomes):\n'
     '            return [self.t("update_refused_pin_list")]\n',
     '        if False:\n'
     '            return [self.t("update_refused_pin_list")]\n',
     'test_reply_params.py'),

    ("the Web UI sends a pin-list refusal at the claim to its banner",
     'app/web_ui.py',
     '            if "update_refused_pin_list" in answers:\n',
     '            if False:\n',
     'test_queue_held_back.py'),

    ("…counts what was held back",
     'app/web_ui.py',
     '            held = sum(a in ("update_not_queued_pinned",\n',
     '            held = 0 * sum(a in ("update_not_queued_pinned",\n',
     'test_queue_held_back.py'),

    ("…and passes the count on with several queued",
     'app/web_ui.py',
     '                return f"/?update=queued&n={len(waiting)}{more}"\n',
     '                return f"/?update=queued&n={len(waiting)}"\n',
     'test_queue_held_back.py'),

    ("…and with an already-queued answer",
     'app/web_ui.py',
     "                    f\"{int(params.get('since_seconds', 0))}{more}\")\n",
     "                    f\"{int(params.get('since_seconds', 0))}\")\n",
     'test_queue_held_back.py'),

    ("…the page knows the 'held' answer",
     'app/web_ui.py',
     '                        "host_unknown", "pending_unreadable", "held",\n',
     '                        "host_unknown", "pending_unreadable",\n',
     'test_web_update_feedback.py'),

    ("…says how many",
     'app/web_ui.py',
     '                    _text = t("web_update_" + _upd, count=_unum("n"))\n',
     '                    _text = t("web_update_" + _upd, count=0)\n',
     'test_web_update_feedback.py'),

    ("…and says it under a queued answer for the rest",
     'app/web_ui.py',
     '                if (_upd in ("queued", "already_queued", "same_running")\n                        and _unum("held")):\n',
     '                if False:\n',
     'test_web_update_feedback.py'),

    ("the pinned answer names the container in every language",
     'app/lang/de.json',
     '"📌 `{name}` ist gepinnt — nicht eingereiht.',
     '"📌 `{container}` ist gepinnt — nicht eingereiht.',
     'test_reply_params.py'),

    ("…and the batch line for it exists in every language",
     'app/lang/ja.json',
     '  "update_batch_line_pinned": "• `{name}` — 固定済みのため順番待ちに追加していません",\n',
     '',
     'test_lang_parity.py'),

    # ── Q16g: the free path holds a pin set after the pending entry ──
    ('every manual update asks the pin check right before update_container, '
     'so a pin set after the pending entry was written holds (Q16g)',
     'app/update_engine.py',
     '                    why = self.held_back(\n'
     '                        host_key(u_host, u["name"]),\n'
     '                        labels=(u_host, u["name"]) not in snapshot_failed,\n'
     '                        checker=u_checker)\n',
     '                    why = None\n',
     'test_queue_held_back.py'),

    ("…and reads the container's labels there",
     'app/update_engine.py',
     '                        labels=(u_host, u["name"]) not in snapshot_failed,\n',
     '                        labels=False,\n',
     'test_queue_held_back.py'),

    ('…its line says why it was held: pinned, the label, excluded, the pin '
     'list',
     'app/result_render.py',
     '        return t(f"update_held_{r.why}", name=name)\n',
     '        return t("update_held_pinned", name=name)\n',
     'test_queue_held_back.py'),

    ('…and the caller learns which entries were held, so they stay pending',
     'app/update_engine.py',
     '                            held[(u_host, u["name"])] = why\n',
     '                            pass\n',
     'test_queue_held_back.py'),

    ('a tap held right before its update says so and leaves its entry pending',
     'app/update_engine.py',
     '                if held:\n'
     '                    # Pinned or excluded right before its update (Q16g):\n',
     '                if False:\n'
     '                    # Pinned or excluded right before its update (Q16g):\n',
     'test_queue_held_back.py'),

    ('…with the reason the check gave',
     'app/update_engine.py',
     '                                    next(iter(held.values())), None))\n',
     '                                    "pinned", None))\n',
     'test_queue_held_back.py'),

    ('…Telegram says that reason for the tap',
     'app/telegram_bot.py',
     '        if why in ("pinned", "pinned_label", "excluded",\n'
     '                   "pin_list_unreadable"):\n',
     '        if False:\n',
     'test_queue_held_back.py'),

    ('a queued entry pinned during its wait in the drain is said as the '
     "drain's skip",
     'app/update_engine.py',
     '        if why in ("pinned", "pinned_label", "excluded"):\n',
     '        if False:\n',
     'test_queue_held_back.py'),

    ('…and an unreadable pin list there as the refusal',
     'app/update_engine.py',
     '        if why == "pin_list_unreadable":\n'
     '            return self._t("update_queue_skipped_pin_list",\n',
     '        if False:\n'
     '            return self._t("update_queue_skipped_pin_list",\n',
     'test_queue_held_back.py'),

    ('the major confirmation asks the pin check right before its update',
     'app/telegram_bot.py',
     '            why = self.engine.held_back(container_key, labels=True,\n'
     '                                        checker=checker)\n',
     '            why = None\n',
     'test_queue_held_back.py'),

    ('…labels included',
     'app/telegram_bot.py',
     '            why = self.engine.held_back(container_key, labels=True,\n',
     '            why = self.engine.held_back(container_key, labels=False,\n',
     'test_queue_held_back.py'),

    ('"Update all" keeps a held entry in the pending file, also when it '
     'read the whole file (bare update_all, /updateall), which it used to '
     'clear',
     'app/telegram_bot.py',
     '                                       if pending_key(u) not in held])\n',
     '                                       ])\n',
     'test_queue_held_back.py'),

    ("…because each host's batch hands back what it held",
     'app/telegram_bot.py',
     '                    proactive_cleanup=not cleaned, snapshot_fails_entry=True,\n'
     '                    held=held, progress=progress)\n',
     '                    proactive_cleanup=not cleaned, snapshot_fails_entry=True,\n'
     '                    progress=progress)\n',
     'test_queue_held_back.py'),

    ('Discord /update keeps a held entry pending',
     'app/discord_bot.py',
     '                if key not in held:\n',
     '                if True:\n',
     'test_queue_held_back.py'),

    ('…and so does a confirmed /updateall',
     'app/discord_bot.py',
     '                                    not in held])\n',
     '                                    not in {}])\n',
     'test_queue_held_back.py'),

    ('the Web UI worker keeps a held entry pending',
     'app/web_ui.py',
     '                     if (u.get("host") or _LOCAL_HOST, u["name"]) not in held])\n',
     '                     if (u.get("host") or _LOCAL_HOST, u["name"]) not in {}])\n',
     'test_queue_held_back.py'),

    ("a Web UI click on a pinned container is answered 'not updated', not "
     "'started'",
     'app/web_ui.py',
     '                held = [why for why in (engine.held_back(k) for k in keys)\n',
     '                held = [why for why in (None for k in keys)\n',
     'test_queue_held_back.py'),

    ('…with how many',
     'app/web_ui.py',
     '                return f"/?update=pinned&n={len(held)}"\n',
     '                return "/?update=started"\n',
     'test_queue_held_back.py'),

    ("…and a selection with some held is 'started' with the count",
     'app/web_ui.py',
     '            return "/?update=started" + (f"&held={len(held)}" if held else "")\n',
     '            return "/?update=started"\n',
     'test_queue_held_back.py'),

    ('…an unreadable pin list at the claim is the pin-list answer',
     'app/web_ui.py',
     '            if "pin_list_unreadable" in held:\n'
     '                return "/?update=pinlist"\n',
     '            if False:\n'
     '                return "/?update=pinlist"\n',
     'test_queue_held_back.py'),

    ('a busy Web request whose rest is running and held says both',
     'app/web_ui.py',
     '                if held and not running:\n',
     '                if held:\n',
     'test_queue_held_back.py'),

    ("the page knows the 'pinned' answer",
     'app/web_ui.py',
     '                        "pinned", "restarting", "stopping", "refused"):\n',
     '                        "restarting", "stopping", "refused"):\n',
     'test_web_update_feedback.py'),

    ("…says the held count under 'already updating'",
     'app/web_ui.py',
     '                if (_upd in ("queued", "already_queued", "same_running")\n',
     '                if (_upd in ("queued", "already_queued")\n',
     'test_web_update_feedback.py'),

    ("…and under 'started'",
     'app/web_ui.py',
     '                if _upd == "started" and _unum("held"):\n',
     '                if False:\n',
     'test_web_update_feedback.py'),

    ('the held-back lines exist in every language',
     'app/lang/ko.json',
     '  "update_held_excluded": "🚫 {name}: 업데이트에서 제외됨 — 업데이트하지 않았습니다.",\n',
     '',
     'test_lang_parity.py'),

    ('…and name the container in every language',
     'app/lang/fr.json',
     '"📌 {name} : épinglé — pas mis à jour."',
     '"📌 {container} : épinglé — pas mis à jour."',
     'test_reply_params.py'),

    ("…the page's 'not updated' sentence exists in every language",
     'app/lang/pt.json',
     '  "web_update_pinned": "{count} contêiner(es) não atualizados: fixados ou excluídos das atualizações.",\n',
     '',
     'test_lang_parity.py'),

    # ── Q16h: the queue around a self-update, the drain's words, a held major ──
    ('a self-update names and drops the queue once its helper has started, w'
     'hoever started it (Q16h; after the launch since Q16i)',
     'app/selfupdate.py',
     '    _drop_queue(ctx)\n'
     '    # The helper container will stop us in ~3 seconds.',
     '    pass\n'
     '    # The helper container will stop us in ~3 seconds.',
     'test_selfupdate_swap_queue.py'),

    ('…through the engine, which takes every entry off the queue',
     'app/update_engine.py',
     '            left = self.drop_queued_updates()\n'
     '        except Exception as e:                              # noqa: BLE001\n'
     '            print(f"Queue drop before the self-update failed',
     '            left = []\n'
     '        except Exception as e:                              # noqa: BLE001\n'
     '            print(f"Queue drop before the self-update failed',
     'test_selfupdate_swap_queue.py'),

    ('…and names them to every channel, with their hosts',
     'app/update_engine.py',
     '                self._say_drain(key, {"keys": left})\n',
     '                pass\n',
     'test_selfupdate_swap_queue.py'),

    ('…the swap flag goes up before the helper starts, so nothing queues in '
     'its last seconds',
     'app/selfupdate.py',
     '    ctx._swap_in_flight = True\n'
     '    try:\n'
     '        result = subprocess.run(helper_args,',
     '    try:\n'
     '        result = subprocess.run(helper_args,',
     'test_selfupdate_swap_queue.py'),

    ('…and comes down again when the swap does not happen, so the lock is gi'
     'ven back (since Q16i also after a timed-out launch and a helper that d'
     'oes not stop us)',
     'app/selfupdate.py',
     '        _stopped_anyway(ctx)\n'
     '        return\n'
     '    ctx._swap_in_flight = False\n'
     '    _say_everywhere(ctx, text, reply_to)\n',
     '        _stopped_anyway(ctx)\n'
     '        return\n'
     '    _say_everywhere(ctx, text, reply_to)\n',
     'test_selfupdate_swap_queue.py'),

    ('…or when its launch times out — reported, not raised (Q16i)',
     'app/selfupdate.py',
     '        _not_confirmed(ctx, e.timeout, reply_to)\n'
     '        return\n',
     '        _not_confirmed(ctx, e.timeout, reply_to)\n'
     '        raise\n',
     'test_selfupdate_swap_queue.py'),

    ('during the swap a single update is refused, not queued — by the queue '
     'itself, under its own lock (Q16h; no window since Q16i)',
     'app/update_engine.py',
     '            if getattr(self, "_swap_in_flight", False):\n'
     '                return -2\n',
     '            if False:\n'
     '                return -2\n',
     'test_selfupdate_swap_queue.py'),

    ('…and so is a request for several, as a whole',
     'app/update_engine.py',
     '            if getattr(self, "_swap_in_flight", False):\n'
     '                # As `enqueue_update`: none of it while a swap runs (-2).\n',
     '            if False:\n'
     '                # As `enqueue_update`: none of it while a swap runs (-2).\n',
     'test_selfupdate_swap_queue.py'),

    ('…Telegram says the refusal once for a batch',
     'app/telegram_bot.py',
     '        if any(a == "update_refused_selfupdate" for _k, a, _p in outcomes):\n',
     '        if False:\n',
     'test_selfupdate_swap_queue.py'),

    ('…Discord says it',
     'app/discord_bot.py',
     '        if any(a == "update_refused_selfupdate" for _k, a, _p in outcomes):\n',
     '        if False:\n',
     'test_selfupdate_swap_queue.py'),

    ('…the Web UI sends the page to its banner',
     'app/web_ui.py',
     '            if "update_refused_selfupdate" in answers:\n',
     '            if False:\n',
     'test_selfupdate_swap_queue.py'),

    ('…which the page knows',
     'app/web_ui.py',
     '                        "pinned", "restarting", "stopping", "refused"):\n',
     '                        "pinned", "stopping", "refused"):\n',
     'test_web_update_feedback.py'),

    ('a self-update that gives its lock back by hand kicks the drainer, so w'
     'hat queued meanwhile runs without waiting for a sweep (Q16h)',
     'app/selfupdate.py',
     '            ctx._update_lock.release()\n'
     '            _kick_queue(ctx)\n',
     '            ctx._update_lock.release()\n',
     'test_selfupdate_swap_queue.py'),

    ('…through the engine of its context',
     'app/selfupdate.py',
     '            engine.kick_drain()\n',
     '            pass\n',
     'test_selfupdate_decoupled.py'),

    ('a queued entry the batch already did is named as done, not the nameles'
     's "no pending updates" (Q16h)',
     'app/update_engine.py',
     '        if self._updated_since(key, since):\n',
     '        if False:\n',
     'test_selfupdate_swap_queue.py'),

    ('…and one over an unreadable pending list is named as that, not as done',
     'app/update_engine.py',
     '            if path and os.path.exists(path):\n',
     '            if False:\n',
     'test_selfupdate_swap_queue.py'),

    ('the drain names the containers it reports with their host (Q16h)',
     'app/update_engine.py',
     '            kw["names"] = ", ".join(f"`{self._key_label(k)}`"\n',
     '            kw["names"] = ", ".join(f"`{k}`"\n',
     'test_selfupdate_swap_queue.py'),

    ('…and a drained entry that raised',
     'app/update_engine.py',
     '            text = (f"❌ `{self._key_label(params[\'key\'])}`: "\n',
     '            text = (f"❌ `{params[\'key\']}`: "\n',
     'test_selfupdate_swap_queue.py'),

    ('a Web major confirmation of a container pinned or excluded since the p'
     'rompt says so on the page and starts nothing (Q16h)',
     'app/web_ui.py',
     '                    why = bot.engine.held_back(raw)\n',
     '                    why = None\n',
     'test_selfupdate_swap_queue.py'),

    ('…excluded as well as pinned',
     'app/web_ui.py',
     '                    if why in ("pinned", "excluded"):\n'
     '                        self._send_redirect("/?update=pinned&n=1")\n',
     '                    if why in ("pinned",):\n'
     '                        self._send_redirect("/?update=pinned&n=1")\n',
     'test_selfupdate_swap_queue.py'),

    ('a held major in Telegram brings Confirm/Skip back',
     'app/telegram_bot.py',
     '                    name=f"`{self._key_label(container_key)}`"),\n'
     '                    reply_markup=self._major_keyboard(\n'
     '                        host_key(host_name, name)))\n',
     '                    name=f"`{self._key_label(container_key)}`"))\n',
     'test_selfupdate_swap_queue.py'),

    ('…and so does one refused over an unreadable pin list',
     'app/telegram_bot.py',
     '                self.t("update_refused_pin_list"),\n'
     '                reply_markup=self._major_keyboard(host_key(host_name, name)))\n',
     '                self.t("update_refused_pin_list"))\n',
     'test_selfupdate_swap_queue.py'),

    ('an entry whose netns snapshot failed is not asked for its labels on th'
     'at host again',
     'app/update_engine.py',
     '                        labels=(u_host, u["name"]) not in snapshot_failed,\n',
     '                        labels=True,\n',
     'test_selfupdate_swap_queue.py'),

    ('the swap refusal is in every language',
     'app/lang/ko.json',
     '  "update_refused_selfupdate": ',
     '  "update_refused_selfupdate_x": ',
     'test_lang_parity.py'),

    ('…and the named unreadable-pending sentence',
     'app/lang/pl.json',
     '  "update_queue_skipped_pending_unreadable": ',
     '  "update_queue_skipped_pending_unreadablex": ',
     'test_lang_parity.py'),

    ('…and the Web banner',
     'app/lang/tr.json',
     '  "web_update_restarting": ',
     '  "web_update_restartingx": ',
     'test_lang_parity.py'),

    ('…and its title',
     'app/lang/zh.json',
     '  "web_update_restarting_title": ',
     '  "web_update_restarting_titlex": ',
     'test_lang_parity.py'),
    # ── Q16i: the review of 2ddd2a0 — a swap that did not happen, the queue's own refusal, named drain lines ──
    ('the drain calls an entry already updated only on a success in the upda'
     'te history (Q16i)',
     'app/update_engine.py',
     '            if not isinstance(h, dict) or h.get("success") is not True:\n',
     '            if not isinstance(h, dict):\n',
     'test_selfupdate_swap_queue.py'),

    ('…for that very container',
     'app/update_engine.py',
     '            if h.get("container") != name:\n',
     '            if False:\n',
     'test_selfupdate_swap_queue.py'),

    ('…on its own host',
     'app/update_engine.py',
     '            if (h.get("host") or LOCAL_HOST) != host:\n',
     '            if False:\n',
     'test_selfupdate_swap_queue.py'),

    ('…since it was queued',
     'app/update_engine.py',
     '            if ts >= floor:\n',
     '            if True:\n',
     'test_selfupdate_swap_queue.py'),

    ('…which the drain knows for the entry it took',
     'app/update_engine.py',
     '        since = self._taken_since(key)\n',
     '        since = None\n',
     'test_selfupdate_swap_queue.py'),

    ('…and without it the entry is named as no longer listed',
     'app/update_engine.py',
     '        return self._t("update_queue_skipped_not_listed",\n'
     '                       name=self._key_label(key))\n',
     '        return self._t("update_already_done", name=self._key_label(key))\n',
     'test_selfupdate_swap_queue.py'),

    ('a helper that fails has not cost the queue: it is named and dropped on'
     'ly after the launch (Q16i)',
     'app/selfupdate.py',
     '    ctx._swap_in_flight = True\n'
     '    try:\n'
     '        result = subprocess.run(',
     '    ctx._swap_in_flight = True\n'
     '    _drop_queue(ctx)\n'
     '    try:\n'
     '        result = subprocess.run(',
     'test_selfupdate_swap_queue.py'),

    ('…every channel hears that the self-update did not happen',
     'app/selfupdate.py',
     '        tell(text, skip=DISCORD_CHANNELS if reply_to else ())\n'
     '        if reply_to:\n',
     '        if reply_to:\n',
     'test_selfupdate_swap_queue.py'),

    ('…a helper that does not start says it',
     'app/selfupdate.py',
     '    if result.returncode != 0:\n'
     '        _not_happened(',
     '    if result.returncode != 0:\n'
     '        ctx._swap_in_flight = False\n'
     '        return\n'
     '        _not_happened(',
     'test_selfupdate_swap_queue.py'),

    ('…and one whose launch times out',
     'app/selfupdate.py',
     '        _not_confirmed(ctx, e.timeout, reply_to)\n',
     '        ctx._swap_in_flight = False\n',
     'test_selfupdate_swap_queue.py'),

    ('…and one that cannot run, without raising',
     'app/selfupdate.py',
     '            own=own_name)\n'
     '        return\n'
     '    except BaseException:\n',
     '            own=own_name)\n'
     '        raise\n'
     '    except BaseException:\n',
     'test_selfupdate_swap_queue.py'),

    ('a helper that never stops the process: flag down, lock given back, sai'
     'd to every channel (Q16i)',
     'app/selfupdate.py',
     '    _not_happened(ctx, ctx.t("selfupdate_not_stopped", seconds=HELPER_WAIT),\n'
     '                  reply_to, own=own_name, started=True)\n',
     '    pass\n',
     'test_selfupdate_swap_queue.py'),

    # Since the review of 3999b85 the lock would stay without this check
    # too (`_not_happened` asks again); what it still decides is that the
    # log does not claim a failed stop and a released lock.
    ('…but while the stop is under way the lock stays with the process, and '
     'the log does not say otherwise',
     'app/selfupdate.py',
     '    if _being_stopped():\n'
     '        return\n'
     '    print(f"Selfupdate helper',
     '    if False:\n'
     '        return\n'
     '    print(f"Selfupdate helper',
     'test_selfupdate_swap_queue.py'),

    ('…known from the event the SIGTERM handler sets first, no longer from th'
     'e exit marker (follow-up of Q16i)',
     'app/selfupdate.py',
     '    return stopping.is_set()\n',
     '    return False\n',
     'test_selfupdate_swap_queue.py'),

    ('…answered as the swap refusal',
     'app/update_engine.py',
     '        if pos == -2:\n',
     '        if False:\n',
     'test_selfupdate_swap_queue.py'),

    ('the drain names an entry it refuses over an unreadable pin list (Q16i)',
     'app/update_engine.py',
     '            seam.tell(self._t("update_queue_skipped_pin_list",\n'
     '                              name=self._key_label(key)))\n',
     '            seam.tell(self._t("update_refused_pin_list"))\n',
     'test_selfupdate_swap_queue.py'),

    ("…and where the update's own pin check finds it",
     'app/update_engine.py',
     '            return self._t("update_queue_skipped_pin_list",\n'
     '                           name=self._key_label(key))\n',
     '            return self._t("update_refused_pin_list")\n',
     'test_queue_held_back.py'),

    ('…and one whose host is gone, with the container',
     'app/update_engine.py',
     '            return self._t("update_queue_skipped_host_unknown",\n'
     '                           name=self._key_label(key),\n',
     '            return self._t("host_unknown",\n'
     '                           name=split_host_key(key)[0],\n',
     'test_selfupdate_swap_queue.py'),

    ('the neutral drain sentence is in every language',
     'app/lang/es.json',
     '  "update_queue_skipped_not_listed": ',
     '  "update_queue_skipped_not_listedx": ',
     'test_lang_parity.py'),

    ('…and the named pin-list refusal',
     'app/lang/fr.json',
     '  "update_queue_skipped_pin_list": ',
     '  "update_queue_skipped_pin_listx": ',
     'test_lang_parity.py'),

    ('…and the named unknown host',
     'app/lang/it.json',
     '  "update_queue_skipped_host_unknown": ',
     '  "update_queue_skipped_host_unknownx": ',
     'test_lang_parity.py'),

    ('…and the self-update that did not happen',
     'app/lang/ja.json',
     '  "selfupdate_not_happened": ',
     '  "selfupdate_not_happenedx": ',
     'test_lang_parity.py'),

    ('…and the helper that did not stop us',
     'app/lang/nl.json',
     '  "selfupdate_not_stopped": ',
     '  "selfupdate_not_stoppedx": ',
     'test_lang_parity.py'),

    # ── follow-up of Q16i: a stop under way, the timeout's words, records ──
    ('a launch that times out while the stop is under way keeps the lock, s'
     'o nothing starts in the shutdown (follow-up of Q16i)',
     'app/selfupdate.py',
     '    except subprocess.TimeoutExpired as e:\n'
     '        if _being_stopped():\n',
     '    except subprocess.TimeoutExpired as e:\n'
     '        if False:\n',
     'test_selfupdate_swap_queue.py'),

    # Since the review of 3999b85 a launch that fails during the stop has
    # its own way out (`_stopped_instead`, below); this line is left with a
    # helper that started and a stop that begins right after the wait.
    ('…and so does a stop that begins right after the wait: _not_happened '
     'asks too',
     'app/selfupdate.py',
     '    if stop:\n'
     '        _stopped_anyway(ctx)\n',
     '    if False:\n'
     '        _stopped_anyway(ctx)\n',
     'test_selfupdate_swap_queue.py'),

    ('…naming the queue, which goes with the process',
     'app/selfupdate.py',
     '          "update lock")\n'
     '    _drop_queue(ctx)\n',
     '          "update lock")\n',
     'test_selfupdate_swap_queue.py'),

    ("…main.py's handler sets the event as its first statement",
     'app/main.py',
     '        selfupdate.stopping.set()\n',
     '        pass\n',
     'test_selfupdate_swap_queue.py'),

    ('a stop that begins right after the wait keeps the records of a helper '
     'that started',
     'app/selfupdate.py',
     '    if own is not None and not (stop and started):\n',
     '    if own is not None:\n',
     'test_selfupdate_swap_queue.py'),

    ('a timed-out launch says its start could not be confirmed, not that the'
     ' helper did not start',
     'app/selfupdate.py',
     '    _say_everywhere(ctx, ctx.t("selfupdate_not_confirmed",\n'
     '                               seconds=f"{seconds:g}"), reply_to)\n',
     '    _say_everywhere(ctx, ctx.t("selfupdate_not_happened",\n'
     '                               error="docker run timed out"), reply_to)\n',
     'test_selfupdate_swap_queue.py'),

    ('…and gives the lock back',
     'app/selfupdate.py',
     '    ctx._swap_in_flight = False\n'
     '    _say_everywhere(ctx, ctx.t("selfupdate_not_confirmed",\n',
     '    _say_everywhere(ctx, ctx.t("selfupdate_not_confirmed",\n',
     'test_selfupdate_swap_queue.py'),

    ('…in every language (selfupdate_not_confirmed)',
     'app/lang/pl.json',
     '  "selfupdate_not_confirmed": ',
     '  "selfupdate_not_confirmedx": ',
     'test_lang_parity.py'),

    ('a self-update that did not happen removes its marker, so the next rest'
     'art is not read as one',
     'app/selfupdate.py',
     '            os.unlink(path)\n'
     '        except FileNotFoundError:\n',
     '            pass\n'
     '        except FileNotFoundError:\n',
     'test_selfupdate_swap_queue.py'),

    ('…and marks its history row failed',
     'app/selfupdate.py',
     '                entry["success"] = False\n',
     '                pass\n',
     'test_selfupdate_swap_queue.py'),

    ('…so the next boot does not fill in its version',
     'app/selfupdate.py',
     '                entry["detail"] = re.sub(',
     '                entry["_detail"] = re.sub(',
     'test_selfupdate_swap_queue.py'),

    ('…for a helper that does not start',
     'app/selfupdate.py',
     '            reply_to, own=own_name)\n',
     '            reply_to)\n',
     'test_selfupdate_swap_queue.py'),

    ('…for one that cannot run',
     'app/selfupdate.py',
     '            "selfupdate_not_happened", error=str(e)[:200]), reply_to,\n'
     '            own=own_name)\n',
     '            "selfupdate_not_happened", error=str(e)[:200]), reply_to,\n'
     '            own=None)\n',
     'test_selfupdate_swap_queue.py'),

    ('…for one that never stops us',
     'app/selfupdate.py',
     '                  reply_to, own=own_name, started=True)\n',
     '                  reply_to, started=True)\n',
     'test_selfupdate_swap_queue.py'),

    ('…and for a helper image that cannot be pulled',
     'app/selfupdate.py',
     '    if helper_pull.returncode != 0:\n'
     '        _forget_records(ctx, own_name)\n',
     '    if helper_pull.returncode != 0:\n',
     'test_selfupdate_swap_queue.py'),

    # Review of 3999b85 (probes P-a..P-c): a stop that begins during the
    # helper pull, or a launch that fails during the stop.
    ('a stop that begins during the helper pull launches no helper and keeps '
     'the lock, whatever the pull answered',
     'app/selfupdate.py',
     '    if _being_stopped():\n'
     '        _stopped_instead(ctx, own_name, reply_to)\n',
     '    if False:\n'
     '        _stopped_instead(ctx, own_name, reply_to)\n',
     'test_selfupdate_swap_queue.py'),

    ('a helper pull that times out is a failed pull, not an exception that '
     'gives the lock back',
     'app/selfupdate.py',
     '    except Exception as e:                                  # noqa: BLE001\n'
     '        helper_pull = types.SimpleNamespace(',
     '    except ZeroDivisionError as e:\n'
     '        helper_pull = types.SimpleNamespace(',
     'test_selfupdate_swap_queue.py'),

    ('a launch that fails or cannot run during the stop says the self-update '
     'is off because of the stop',
     'app/selfupdate.py',
     '    if stop and not started:\n'
     '        print(',
     '    if False:\n'
     '        print(',
     'test_selfupdate_swap_queue.py'),

    ('…a self-update off because of the stop keeps the lock: the flag goes up',
     'app/selfupdate.py',
     '    ctx._swap_in_flight = True\n'
     '    _say_everywhere(ctx, ctx.t("selfupdate_stopped_instead"), reply_to)\n',
     '    ctx._swap_in_flight = False\n'
     '    _say_everywhere(ctx, ctx.t("selfupdate_stopped_instead"), reply_to)\n',
     'test_selfupdate_swap_queue.py'),

    ('…takes back marker and history row',
     'app/selfupdate.py',
     '    if own_name is not None:\n'
     '        _forget_records(ctx, own_name)\n'
     '    ctx._swap_in_flight = True\n',
     '    if False:\n'
     '        _forget_records(ctx, own_name)\n'
     '    ctx._swap_in_flight = True\n',
     'test_selfupdate_swap_queue.py'),

    ('…tells every channel the self-update did not happen because of the stop',
     'app/selfupdate.py',
     '    _say_everywhere(ctx, ctx.t("selfupdate_stopped_instead"), reply_to)\n',
     '    pass\n',
     'test_selfupdate_swap_queue.py'),

    ('…and names the queue with the stop, not with a restart',
     'app/selfupdate.py',
     '    _say_everywhere(ctx, ctx.t("selfupdate_stopped_instead"), reply_to)\n'
     '    _drop_queue(ctx, "update_queue_dropped_stopping")\n',
     '    _say_everywhere(ctx, ctx.t("selfupdate_stopped_instead"), reply_to)\n'
     '    _drop_queue(ctx)\n',
     'test_selfupdate_swap_queue.py'),

    # Review of 66de4bb (probe Q1): a stop that begins while our own image
    # is pulled, and `run` leaves before any swap.
    ('a stop under way when the self-update leaves before any swap keeps '
     'the lock, so no queued update starts in the shutdown',
     'app/selfupdate.py',
     '        if not swap and _being_stopped():\n',
     '        if False:\n',
     'test_selfupdate_swap_queue.py'),

    ('…and names the queue with the stop there',
     'app/selfupdate.py',
     '                  "the update lock")\n'
     '            _drop_queue(ctx, "update_queue_dropped_stopping")\n',
     '                  "the update lock")\n',
     'test_selfupdate_swap_queue.py'),

    ('…with the stop\'s words, not a restart\'s',
     'app/selfupdate.py',
     '                  "the update lock")\n'
     '            _drop_queue(ctx, "update_queue_dropped_stopping")\n',
     '                  "the update lock")\n'
     '            _drop_queue(ctx)\n',
     'test_selfupdate_swap_queue.py'),

    ('…the stop\'s words reach the engine',
     'app/selfupdate.py',
     '                engine.drop_queue_for_swap(key)\n',
     '                engine.drop_queue_for_swap()\n',
     'test_selfupdate_swap_queue.py'),

    ('…and the engine says them',
     'app/update_engine.py',
     '                self._say_drain(key, {"keys": left})\n',
     '                self._say_drain("update_queue_dropped_selfupdate",\n'
     '                                {"keys": left})\n',
     'test_selfupdate_swap_queue.py'),

    ('…both sentences in every language',
     'app/lang/tr.json',
     '  "selfupdate_stopped_instead": ',
     '  "selfupdate_stopped_insteadx": ',
     'test_lang_parity.py'),

    ('…both sentences in every language (the queue)',
     'app/lang/ja.json',
     '  "update_queue_dropped_stopping": ',
     '  "update_queue_dropped_stoppingx": ',
     'test_lang_parity.py'),

    # Third review of the self-update edge cases (probes rv3 auto.py,
    # auto2.py, measured on 73505a7): the automatic self-update said none
    # of its corrections, and a release during a stop drained the queue.
    ('the automatic self-update swaps in the shared context, so a helper '
     'image that cannot be pulled reaches every channel',
     'app/telegram_bot.py',
     '        ctx = self._selfupdate_ctx()\n'
     '        selfupdate.swap(ctx, config, own_name, own_image)\n',
     '        ctx = self\n'
     '        selfupdate.swap(ctx, config, own_name, own_image)\n',
     'test_selfupdate_swap_queue.py'),

    ('…and the Telegram bot, where it stands in as the context, has the '
     '`tell` the contract asks for',
     'app/telegram_bot.py',
     '    tell = announce_urgent\n',
     '',
     'test_selfupdate_decoupled.py'),

    ('…a context without `tell` raises instead of being swallowed',
     'app/selfupdate.py',
     '    tell = ctx.tell\n'
     '    try:\n',
     '    try:\n'
     '        tell = ctx.tell\n',
     'test_selfupdate_swap_queue.py'),

    ('a release while Docksentry is being stopped keeps the lock and '
     'starts no queued update, whoever releases',
     'app/update_engine.py',
     '        if _being_stopped():\n'
     '            if not swap:\n'
     '                print("release_update: this process is being stopped',
     '        if False:\n'
     '            if not swap:\n'
     '                print("release_update: this process is being stopped',
     'test_selfupdate_swap_queue.py'),

    ('…names the queue there',
     'app/update_engine.py',
     '            finally:\n'
     '                self.drop_queue_for_swap("update_queue_dropped_stopping")\n',
     '            finally:\n'
     '                pass\n',
     'test_selfupdate_swap_queue.py'),

    ('…with the stop\'s words, not a restart\'s (any release)',
     'app/update_engine.py',
     '                self.drop_queue_for_swap("update_queue_dropped_stopping")\n'
     '            return\n',
     '                self.drop_queue_for_swap()\n'
     '            return\n',
     'test_selfupdate_swap_queue.py'),

    ('…and still hands a queued self-update on, which then says it does '
     'not happen',
     'app/update_engine.py',
     '            try:\n'
     '                if after is not None:\n'
     '                    after()\n'
     '            finally:\n'
     '                self.drop_queue_for_swap(',
     '            try:\n'
     '                pass\n'
     '            finally:\n'
     '                self.drop_queue_for_swap(',
     'test_selfupdate_swap_queue.py'),

    ('the engine knows when Docksentry is being stopped',
     'app/update_engine.py',
     '        return selfupdate.stopping.is_set()\n',
     '        return False\n',
     'test_selfupdate_swap_queue.py'),

    ('while Docksentry is being stopped nothing claims a free update lock',
     'app/update_engine.py',
     '        if _being_stopped():\n'
     '            return False\n'
     '        names = _claim_host_names(keys, hosts)\n',
     '        names = _claim_host_names(keys, hosts)\n',
     'test_selfupdate_swap_queue.py'),

    ('…and no drainer starts, whoever kicks',
     'app/update_engine.py',
     '                    print(f"Could not name the queue the stop drops: {e}")\n'
     '            return None\n'
     '        # An engine assembled by hand without a queue',
     '                    print(f"Could not name the queue the stop drops: {e}")\n'
     '        # An engine assembled by hand without a queue',
     'test_selfupdate_swap_queue.py'),

    # Fourth review (probes p1.py, p2.py, measured on 2a41a6f): a queue the
    # stop finds with the lock free went unnamed, and a queued /selfupdate
    # said "starting" right before "did not happen".
    ('a kick in the stop names the queue and drops it: behind a held '
     'drainer',
     'app/update_engine.py',
     '                    self.drop_queue_for_swap("update_queue_dropped_stopping")\n'
     '                except Exception as e:                      # noqa: BLE001\n'
     '                    print(f"Could not name the queue the stop drops',
     '                    pass\n'
     '                except Exception as e:                      # noqa: BLE001\n'
     '                    print(f"Could not name the queue the stop drops',
     'test_selfupdate_swap_queue.py'),

    ('…with the stop\'s words, not a restart\'s (a kick)',
     'app/update_engine.py',
     '                    self.drop_queue_for_swap("update_queue_dropped_stopping")\n'
     '                except Exception as e:                      # noqa: BLE001\n'
     '                    print(f"Could not name the queue the stop drops',
     '                    self.drop_queue_for_swap()\n'
     '                except Exception as e:                      # noqa: BLE001\n'
     '                    print(f"Could not name the queue the stop drops',
     'test_selfupdate_swap_queue.py'),

    ('…but leaves the queue to the swap while one is under way',
     'app/update_engine.py',
     '            if not getattr(self, "_swap_in_flight", False):\n'
     '                try:\n'
     '                    self.drop_queue_for_swap("update_queue_dropped_stopping")\n',
     '            if True:\n'
     '                try:\n'
     '                    self.drop_queue_for_swap("update_queue_dropped_stopping")\n',
     'test_selfupdate_swap_queue.py'),

    ('a self-update queued behind a batch that ends in the stop does not '
     'announce its start first',
     'app/selfupdate.py',
     '        if not _being_stopped():\n'
     '            ctx.send_message(ctx.t("selfupdate_dequeued"))\n',
     '        if True:\n'
     '            ctx.send_message(ctx.t("selfupdate_dequeued"))\n',
     'test_selfupdate_swap_queue.py'),

    ('…and a self-update refused in the stop says so without a helper '
     'that "did not start"',
     'app/selfupdate.py',
     '        ctx.send_message(ctx.t("selfupdate_refused_stopping"))\n',
     '        ctx.send_message(ctx.t("selfupdate_stopped_instead"))\n',
     'test_selfupdate_swap_queue.py'),

    ('…that sentence in every language',
     'app/lang/pl.json',
     '  "selfupdate_refused_stopping": ',
     '  "selfupdate_refused_stoppingx": ',
     'test_lang_parity.py'),

    ('…and a /selfupdate says it does not happen because of the stop, '
     'without pulling or taking the lock',
     'app/selfupdate.py',
     '    if _being_stopped():\n'
     '        # Nothing starts in a shutdown',
     '    if False:\n'
     '        # Nothing starts in a shutdown',
     'test_selfupdate_swap_queue.py'),

    # Fifth review (probe rvfu5/q1.py, measured on ef42cf3): an update that
    # ends in the stop keeps the lock, and a request after it was answered
    # "queued — position 1" and lost with the process. The queue refuses
    # in a stop now, on every way in.
    ('in a stop the queue refuses one new key under its own lock',
     'app/update_engine.py',
     '            if _being_stopped():\n'
     '                return -3\n',
     '            if False:\n'
     '                return -3\n',
     'test_selfupdate_swap_queue.py'),

    ('…and several, all of them',
     'app/update_engine.py',
     '            if _being_stopped():\n'
     '                # As `enqueue_update`: none of it in a stop (-3).\n',
     '            if False:\n'
     '                # As `enqueue_update`: none of it in a stop (-3).\n',
     'test_selfupdate_swap_queue.py'),

    ('…answered with the stop\'s own key',
     'app/update_engine.py',
     '        if pos == -3:\n',
     '        if pos == -4:\n',
     'test_selfupdate_swap_queue.py'),

    ('…Telegram says the stop refusal once for a batch',
     'app/telegram_bot.py',
     '        if any(a == "update_refused_stopping" for _k, a, _p in outcomes):\n',
     '        if False:\n',
     'test_selfupdate_swap_queue.py'),

    ('…Discord says the stop refusal',
     'app/discord_bot.py',
     '        if any(a == "update_refused_stopping" for _k, a, _p in outcomes):\n',
     '        if False:\n',
     'test_selfupdate_swap_queue.py'),

    ('…the Web UI sends the page to its stop banner',
     'app/web_ui.py',
     '            if "update_refused_stopping" in answers:\n',
     '            if False:\n',
     'test_selfupdate_swap_queue.py'),

    ('…which the page knows (stop)',
     'app/web_ui.py',
     '                        "pinned", "restarting", "stopping", "refused"):\n',
     '                        "pinned", "restarting", "refused"):\n',
     'test_web_update_feedback.py'),

    ('…the stop refusal in every language',
     'app/lang/tr.json',
     '  "update_refused_stopping": ',
     '  "update_refused_stoppingx": ',
     'test_lang_parity.py'),

    ('…and its banner',
     'app/lang/hi.json',
     '  "web_update_stopping": ',
     '  "web_update_stoppingx": ',
     'test_lang_parity.py'),

    ('…with its title',
     'app/lang/ja.json',
     '  "web_update_stopping_title": ',
     '  "web_update_stopping_titlex": ',
     'test_lang_parity.py'),
    ('a Web UI locked without a password says so in its 401',
     'app/web_ui.py',
     '            if locked_without_password(config):\n'
     '                # Otherwise the lock answers for a password nobody set.\n',
     '            if False:\n'
     '                # Otherwise the lock answers for a password nobody set.\n',
     'test_web_locked_hint.py'),

    ('…and on the login form',
     'app/web_ui.py',
     '            if locked_without_password(config):\n'
     '                note += (f\'<p class="login-error">\'\n',
     '            if False:\n'
     '                note += (f\'<p class="login-error">\'\n',
     'test_web_locked_hint.py'),

    ('…instead of calling it password protected',
     'app/web_ui.py',
     '            intro = ("" if locked_without_password(config) else\n',
     '            intro = ("" if False else\n',
     'test_web_locked_hint.py'),

    ('…and in the log at startup',
     'app/web_ui.py',
     '    if locked_without_password(config):\n'
     '        return ["Web UI is locked: no Web UI password is set, and this "\n',
     '    if False:\n'
     '        return ["Web UI is locked: no Web UI password is set, and this "\n',
     'test_web_locked_hint.py'),

    ('…and says none of it once a password is set',
     'app/web_ui.py',
     '    if getattr(config, "web_password", "") or "":\n'
     '        return False\n',
     '    if False:\n'
     '        return False\n',
     'test_web_locked_hint.py'),

    # P1: updates on different hosts run side by side. The door takes the
    # named hosts, not the whole lock.
    ("an update on one host does not wait for another host's",
     'app/update_engine.py',
     '        return lock.try_hosts(names)\n',
     '        return lock.acquire(blocking=False)\n',
     'test_parallel_hosts.py'),

    ('a host never runs two updates at once',
     'app/update_engine.py',
     '            if self._whole or (self._hosts & names):\n',
     '            if self._whole:\n',
     'test_parallel_hosts.py'),

    ('nothing takes every host while one host is held',
     'app/update_engine.py',
     '        return not self._whole and not self._hosts\n',
     '        return not self._whole\n',
     'test_parallel_hosts.py'),

    ('…and no host is taken while every host is held',
     'app/update_engine.py',
     '            if self._whole or (self._hosts & names):\n'
     '                return False\n',
     '            if (self._hosts & names):\n'
     '                return False\n',
     'test_parallel_hosts.py'),

    ('giving one host back leaves the others held',
     'app/update_engine.py',
     '            self._hosts -= names\n',
     '            self._hosts.clear()\n',
     'test_parallel_hosts.py'),

    ('a self-update waiting for a busy host keeps other hosts from starting',
     'app/update_engine.py',
     '        if getattr(self, "_queued_selfupdate", None) and lock.locked():\n'
     '            return False\n',
     '',
     'test_parallel_hosts.py'),

    ('…and is taken off only once the last host is given back',
     'app/selfupdate.py',
     '            if busy:\n'
     '                return\n'
     '            ctx._queued_selfupdate = None',
     '            ctx._queued_selfupdate = None',
     'test_parallel_hosts.py'),

    ('…while the queue behind it waits instead of being dropped',
     'app/update_engine.py',
     '                if self.update_claimed:\n'
     '                    # Another host is still updating (P1).',
     '                if False:\n'
     '                    # Another host is still updating (P1).',
     'test_parallel_hosts.py'),

    # P1 review: a drainer that had handed one self-update on skipped the
    # "another host is busy" look for the rest of its run, and dropped
    # its queue as "restarts now" for a second self-update that was only
    # waiting (measured on 0351e8f). The mutation puts the old gate back.
    ('…also for a second self-update queued after the drainer handed one on',
     'app/update_engine.py',
     '            if (self._queued_selfupdate\n'
     '                    and not getattr(self, "_swap_in_flight", False)):\n'
     '                if not handed_on:\n',
     '            if (not handed_on and self._queued_selfupdate\n'
     '                    and not getattr(self, "_swap_in_flight", False)):\n'
     '                if not handed_on:\n',
     'test_parallel_hosts.py'),

    # P1 review: a crash on one host while another still updated left
    # the queued self-update waiting, and the other host's ordinary
    # release started it on top of the crash (measured on 0351e8f).
    ('a crashed batch cancels the queued self-update, even while another '
     'host still updates',
     'app/selfupdate.py',
     '        crashed = _sys.exc_info()[0] is not None\n',
     '        crashed = False\n',
     'test_parallel_hosts.py'),

    # Second P1 review: the two last hosts giving back at the same moment
    # both started the queued self-update, the loser queued it again with
    # the lock free (3 of 12000 runs of two threads on c896381). The
    # mutation takes the lock around read-decide-take away.
    ('two hosts giving back at the same moment start the queued '
     'self-update once',
     'app/selfupdate.py',
     '    with _TAKE:\n',
     '    if True:\n',
     'test_parallel_hosts.py'),

    # Second P1 review: a cleanup claims every host, so it is busy while
    # any one still updates and no host starts while it prunes. The
    # first mutation claims one host, the second gives the claim back
    # before the prune.
    ('a cleanup does not run beside any host still updating',
     'app/update_engine.py',
     '        if not self.claim_update():\n'
     '            return None, "cleanup_busy"\n',
     '        if not self.claim_update(hosts=["local"]):\n'
     '            return None, "cleanup_busy"\n',
     'test_parallel_hosts.py'),

    ('…and no host starts an update while it prunes',
     'app/update_engine.py',
     '        try:\n'
     '            return checker.cleanup_images()\n'
     '        finally:\n'
     '            self.release_update(after=after)\n',
     '        self.release_update(after=after)\n'
     '        return checker.cleanup_images()\n',
     'test_parallel_hosts.py'),

    ('every host with queued entries gets a drainer of its own',
     'app/update_engine.py',
     '                    first = first or t\n',
     '                    first = first or t\n'
     '                    break\n',
     'test_parallel_hosts.py'),

    ('a drainer claims its own host only',
     'app/update_engine.py',
     '            if not self.claim_update(hosts=[mine]):\n',
     '            if not self.claim_update():\n',
     'test_parallel_hosts.py'),

    ("…and takes only its own host's entries",
     'app/update_engine.py',
     '                if host is None or _host_of_key(k) == host:\n',
     '                if True:\n',
     'test_parallel_hosts.py'),

    ('a queued place is counted on its own host',
     'app/update_engine.py',
     '        if _host_of_key(k) == host:\n'
     '            place += 1\n',
     '        if True:\n'
     '            place += 1\n',
     'test_parallel_hosts.py'),

    ("a request queued over a busy and a free host starts the free host's part at once",
     'app/update_engine.py',
     '        if any(p > 0 for p in positions.values()):\n'
     '            _kick_free_hosts(self)\n',
     '',
     'test_parallel_hosts.py'),

    ('an entry queued on a free host while another is busy is swept',
     'app/update_engine.py',
     '                    or all(self.host_busy(h) for h in self.queued_hosts())):\n',
     '                    or True):\n',
     'test_parallel_hosts.py'),

    # P1: what only the one lock protected, each kept apart per host or
    # given a lock of its own.
    ('a single update takes its entry out of a pending file read again, not of its old copy',
     'app/update_engine.py',
     '                    if fresh is not None:\n'
     '                        updates = fresh\n',
     '                    if False:\n'
     '                        updates = fresh\n',
     'test_parallel_hosts.py'),

    ("…under the file's lock",
     'app/update_engine.py',
     '                with _pending.LOCK:\n'
     '                    fresh = _pending.load(pending_file)\n',
     '                with __import__("threading").Lock():\n'
     '                    fresh = _pending.load(pending_file)\n',
     'test_parallel_hosts.py'),

    ("a removal from the pending file holds the file's lock",
     'app/pending.py',
     '    with LOCK:\n'
     '        data = load(path)\n',
     '    with threading.Lock():\n'
     '        data = load(path)\n',
     'test_parallel_hosts.py'),

    ('a check merges its result into the pending file under the same lock',
     'app/update_checker.py',
     '        with _pending_merge.LOCK:\n',
     '        with __import__("threading").Lock():\n',
     'test_parallel_hosts.py'),

    # The lock moved with the writer into container_store (S6).
    ("two hosts' history entries written at once are both kept",
     'app/container_store.py',
     '    with path_lock(path):\n        history = read_history(path)\n',
     '    with __import__("threading").Lock():\n        history = read_history(path)\n',
     'test_parallel_hosts.py'),

    ('every host has its own crash-recovery journal',
     'app/recovery.py',
     '    if not path or host in (None, "", "local"):\n'
     '        return path\n',
     '    if True:\n'
     '        return path\n',
     'test_parallel_hosts.py'),

    ('…and the next boot recovers each on its own host',
     'app/recovery.py',
     '            msg = recover_interrupted_update(config, h.backend, t,\n',
     '            msg = recover_interrupted_update(config, list(hosts)[0].backend, t,\n',
     'test_parallel_hosts.py'),

    # Second P1 review: a host that did not answer at boot lost its
    # journal, and the message said `web` without the host (measured on
    # c896381).
    ('a host unreachable at boot keeps its journal for the next boot',
     'app/recovery.py',
     '        print(f"Recovery of {label}: the host did not answer, the note "\n',
     '        clear_inflight(config, host)\n'
     '        print(f"Recovery of {label}: the host did not answer, the note "\n',
     'test_parallel_hosts.py'),

    ('…and the recovery message names the host',
     'app/recovery.py',
     '    label = name if host in (None, "", "local") else f"{name} @{host}"\n',
     '    label = name\n',
     'test_parallel_hosts.py'),

    ('…for every managed host',
     'app/main.py',
     '        recovery_msg = recover_interrupted_updates(config, host_registry, t)\n',
     '        recovery_msg = recover_interrupted_updates(config, [host_registry.local], t)\n',
     'test_parallel_hosts.py'),

    ("a batch on another thread does not reset this one's 'already pruned'",
     'app/update_engine.py',
     '_BATCH = threading.local()\n',
     '_BATCH = threading\n',
     'test_parallel_hosts.py'),

    ('a remote batch prunes the local disk only while every host is held',
     'app/update_engine.py',
     '    return bool(getattr(getattr(engine, "_update_lock", None), "whole", True))\n',
     '    return True\n',
     'test_parallel_hosts.py'),

    ("a drain names 'already updated' from its own entry's queue time",
     'app/update_engine.py',
     '            taken[key] = self._queued_at.pop(key, None)\n',
     '            taken.clear()\n'
     '            taken[key] = self._queued_at.pop(key, None)\n',
     'test_parallel_hosts.py'),

    ("Telegram's tap gives back the host it claimed",
     'app/telegram_bot.py',
     '            self.engine.release_update(after=self._run_queued_selfupdate,\n'
     '                                       keys=[container_key])\n'
     '\n'
     '    def _single_update_skipped(',
     '            self.engine.release_update(after=self._run_queued_selfupdate)\n'
     '\n'
     '    def _single_update_skipped(',
     'test_parallel_hosts.py'),

    ("Telegram's 'Update all' runs only the hosts it claimed",
     'app/telegram_bot.py',
     '                    updates = [u for u in updates if isinstance(u, dict)\n'
     '                               and pending_host(u) in claimed_hosts]\n',
     '                    pass\n',
     'test_parallel_hosts.py'),

    ("…and leaves an entry another host's check wrote meanwhile in the file",
     'app/telegram_bot.py',
     '            self._remove_from_pending([pending_key(u) for u in updates\n',
     '            _pending.clear(pending_file) or self._remove_from_pending([pending_key(u) for u in updates\n',
     'test_parallel_hosts.py'),

    # D11: Discord's _dispatch looks the name up in DiscordBot._HANDLERS.
    ("Discord /hosts runs its own method, not /status's",
     'app/discord_bot.py',
     '        "hosts": _handler("_cmd_hosts", "opts"),\n',
     '        "hosts": _handler("_cmd_status", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /status runs its own method, not /check's",
     'app/discord_bot.py',
     '        "status": _handler("_cmd_status", "opts"),\n',
     '        "status": _handler("_cmd_check", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /check runs its own method, not /updates's",
     'app/discord_bot.py',
     '        "check": _handler("_cmd_check", "opts"),\n',
     '        "check": _handler("_cmd_updates"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /updates runs its own method, not /pin's",
     'app/discord_bot.py',
     '        "updates": _handler("_cmd_updates"),\n',
     '        "updates": _handler("_cmd_pin", "opts", remove=False),\n',
     'test_discord_dispatch_matrix.py'),

    ('Discord /pin pins, not the other way round',
     'app/discord_bot.py',
     '        "pin": _handler("_cmd_pin", "opts", remove=False),\n',
     '        "pin": _handler("_cmd_pin", "opts", remove=True),\n',
     'test_discord_dispatch_matrix.py'),

    ('Discord /unpin unpins, not the other way round',
     'app/discord_bot.py',
     '        "unpin": _handler("_cmd_pin", "opts", remove=True),\n',
     '        "unpin": _handler("_cmd_pin", "opts", remove=False),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /autoupdate runs its own method, not /protect's",
     'app/discord_bot.py',
     '        "autoupdate": _handler("_cmd_autoupdate", "opts"),\n',
     '        "autoupdate": _handler("_cmd_protect", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /protect runs its own method, not /cooldown's",
     'app/discord_bot.py',
     '        "protect": _handler("_cmd_protect", "opts"),\n',
     '        "protect": _handler("_cmd_cooldown", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /cooldown runs its own method, not /maintenance's",
     'app/discord_bot.py',
     '        "cooldown": _handler("_cmd_cooldown", "opts"),\n',
     '        "cooldown": _handler("_cmd_maintenance", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /maintenance runs its own method, not /history's",
     'app/discord_bot.py',
     '        "maintenance": _handler("_cmd_maintenance", "opts"),\n',
     '        "maintenance": _handler("_cmd_history", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /history runs its own method, not /events's",
     'app/discord_bot.py',
     '        "history": _handler("_cmd_history", "opts"),\n',
     '        "history": _handler("_cmd_events"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /events runs its own method, not /logs's",
     'app/discord_bot.py',
     '        "events": _handler("_cmd_events"),\n',
     '        "events": _handler("_cmd_logs", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /logs runs its own method, not /groups's",
     'app/discord_bot.py',
     '        "logs": _handler("_cmd_logs", "opts"),\n',
     '        "logs": _handler("_cmd_groups"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /groups runs its own method, not /settings's",
     'app/discord_bot.py',
     '        "groups": _handler("_cmd_groups"),\n',
     '        "groups": _handler("_cmd_settings"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /settings runs its own method, not /backup's",
     'app/discord_bot.py',
     '        "settings": _handler("_cmd_settings"),\n',
     '        "settings": _handler("_cmd_backup", "data"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /backup runs its own method, not /help's",
     'app/discord_bot.py',
     '        "backup": _handler("_cmd_backup", "data"),\n',
     '        "backup": _handler("_cmd_help"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /help runs its own method, not /note's",
     'app/discord_bot.py',
     '        "help": _handler("_cmd_help"),\n',
     '        "help": _handler("_cmd_note", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /note runs its own method, not /trustrunning's",
     'app/discord_bot.py',
     '        "note": _handler("_cmd_note", "opts"),\n',
     '        "note": _handler("_cmd_flag", "name", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /trustrunning runs its own method, not /testchannel's",
     'app/discord_bot.py',
     '        "trustrunning": _handler("_cmd_flag", "name", "opts"),\n',
     '        "trustrunning": _handler("_cmd_testchannel"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /askmajor runs its own method, not /testchannel's",
     'app/discord_bot.py',
     '        "askmajor": _handler("_cmd_flag", "name", "opts"),\n',
     '        "askmajor": _handler("_cmd_testchannel"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /testchannel runs its own method, not /changelog's",
     'app/discord_bot.py',
     '        "testchannel": _handler("_cmd_testchannel"),\n',
     '        "testchannel": _handler("_cmd_changelog"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /changelog runs its own method, not /selfupdate's",
     'app/discord_bot.py',
     '        "changelog": _handler("_cmd_changelog"),\n',
     '        "changelog": _handler("_cmd_selfupdate", "opts", "data"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /selfupdate runs its own method, not /debug's",
     'app/discord_bot.py',
     '        "selfupdate": _handler("_cmd_selfupdate", "opts", "data"),\n',
     '        "selfupdate": _handler("_cmd_debug"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /debug runs its own method, not /lang's",
     'app/discord_bot.py',
     '        "debug": _handler("_cmd_debug"),\n',
     '        "debug": _handler("_cmd_lang", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /lang runs its own method, not /setlink's",
     'app/discord_bot.py',
     '        "lang": _handler("_cmd_lang", "opts"),\n',
     '        "lang": _handler("_cmd_setlink", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /setlink runs its own method, not /audit's",
     'app/discord_bot.py',
     '        "setlink": _handler("_cmd_setlink", "opts"),\n',
     '        "setlink": _handler("_cmd_audit", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /audit runs its own method, not /restore's",
     'app/discord_bot.py',
     '        "audit": _handler("_cmd_audit", "opts"),\n',
     '        "audit": _handler("_cmd_restore", "opts", "data"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /restore runs its own method, not /update's",
     'app/discord_bot.py',
     '        "restore": _handler("_cmd_restore", "opts", "data"),\n',
     '        "restore": _handler("_cmd_update", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /update runs its own method, not /updateall's",
     'app/discord_bot.py',
     '        "update": _handler("_cmd_update", "opts"),\n',
     '        "update": _handler("_cmd_updateall", "opts", "data"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /updateall runs its own method, not /stop's",
     'app/discord_bot.py',
     '        "updateall": _handler("_cmd_updateall", "opts", "data"),\n',
     '        "updateall": _handler("_cmd_lifecycle", "name", "opts", "data"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /restart <name> runs its own method, not /cleanup's",
     'app/discord_bot.py',
     '        "restart": _handler("_cmd_lifecycle", "name", "opts", "data",\n',
     '        "restart": _handler("_cmd_cleanup", "opts",\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /stop runs its own method, not /cleanup's",
     'app/discord_bot.py',
     '        "stop": _handler("_cmd_lifecycle", "name", "opts", "data"),\n',
     '        "stop": _handler("_cmd_cleanup", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /start runs its own method, not /cleanup's",
     'app/discord_bot.py',
     '        "start": _handler("_cmd_lifecycle", "name", "opts", "data"),\n',
     '        "start": _handler("_cmd_cleanup", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /cleanup runs its own method, not /checkimages's",
     'app/discord_bot.py',
     '        "cleanup": _handler("_cmd_cleanup", "opts", "data"),\n',
     '        "cleanup": _handler("_cmd_checkimages", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ("Discord /checkimages runs its own method, not /hosts's",
     'app/discord_bot.py',
     '        "checkimages": _handler("_cmd_checkimages", "opts"),\n',
     '        "checkimages": _handler("_cmd_hosts", "opts"),\n',
     'test_discord_dispatch_matrix.py'),

    ('Discord answers a command it does not have, by name',
     'app/discord_bot.py',
     '            return self.t("chan_unknown_command", name=name)\n',
     '            return ""\n',
     'test_discord_dispatch_matrix.py'),

    ('…and one named with no string too, instead of raising',
     'app/discord_bot.py',
     '        entry = self._HANDLERS.get(name) if isinstance(name, str) else None\n',
     '        entry = self._HANDLERS.get(name)\n',
     'test_discord_bot.py'),

    ("Discord's bare /restart restarts Docksentry itself",
     'app/discord_bot.py',
     '        if entry.no_container is not None and not opts.get("container"):\n',
     '        if False:\n',
     'test_discord_dispatch_matrix.py'),

    ('…and /restart with a container restarts that container',
     'app/discord_bot.py',
     '        if entry.no_container is not None and not opts.get("container"):\n',
     '        if entry.no_container is not None:\n',
     'test_discord_dispatch_matrix.py'),

    ('Discord hands each method the command name its entry asks for',
     'app/discord_bot.py',
     '        values = {"opts": opts, "data": data, "name": name}\n',
     '        values = {"opts": opts, "data": data, "name": "stop"}\n',
     'test_discord_dispatch_matrix.py'),

    ('…and the interaction',
     'app/discord_bot.py',
     '        values = {"opts": opts, "data": data, "name": name}\n',
     '        values = {"opts": opts, "data": {}, "name": name}\n',
     'test_discord_dispatch_matrix.py'),

    ('every Discord command has an entry in the dispatch table',
     'app/discord_bot.py',
     '        "settings": _handler("_cmd_settings"),\n',
     '',
     'test_channel_parity.py'),

    ('…and the table answers nothing Discord does not register',
     'app/discord_bot.py',
     '        "help": _handler("_cmd_help"),\n',
     '        "help": _handler("_cmd_help"),\n        "helpme": _handler("_cmd_help"),\n',
     'test_channel_parity.py'),

    ('…and every method it names exists',
     'app/discord_bot.py',
     '        "testchannel": _handler("_cmd_testchannel"),\n',
     '        "testchannel": _handler("_cmd_testchanel"),\n',
     'test_channel_parity.py'),

    ('…the bare-/restart one too',
     'app/discord_bot.py',
     '                            no_container="_cmd_restart_self"),\n',
     '                            no_container="_cmd_restart_slef"),\n',
     'test_channel_parity.py'),

    ("the host-option check reads Discord's dispatch table",
     'app/discord_bot.py',
     '        "note": _handler("_cmd_note", "opts"),\n',
     '        "note": _handler("_cmd_help"),\n',
     'test_discord_host_options.py'),

    ('…and misses no write command in it',
     'app/discord_bot.py',
     '        "setlink": _handler("_cmd_setlink", "opts"),\n',
     '',
     'test_discord_host_options.py'),

    ('Discord /backup gets the interaction it answers on',
     'app/discord_bot.py',
     '        "backup": _handler("_cmd_backup", "data"),\n',
     '        "backup": _handler("_cmd_backup", "opts"),\n',
     'test_backup_channels.py'),

    # D13: Discord's dispatcher picks the hosts from the declaration in
    # commands.py and hands the handler an Aim; the handlers stopped
    # resolving.
    ("Discord's dispatcher hands the handler its aim",
     "app/discord_bot.py",
     "        fixed = entry.fixed if aim is None else dict(entry.fixed, aim=aim)\n",
     "        fixed = entry.fixed\n",
     "test_discord_host_options.py"),

    ("…and a command that reaches no host gets none",
     "app/discord_bot.py",
     '        if spec is None or spec.targeting == "none":\n',
     "        if spec is None:\n",
     "test_discord_host_options.py"),

    ("Discord aims by the declared mode: a write stays local unless aimed",
     "app/discord_bot.py",
     "            spec.targeting, host,\n",
     '            "read", host,\n',
     "test_discord_dispatch_matrix.py"),

    ("Discord's flag commands list across every host while nothing is named",
     "app/discord_bot.py",
     '            listing=not (opts.get("container") or "").strip())\n',
     "            listing=False)\n",
     "test_flag_list_multihost.py"),

    ("Discord reads the host option only where the declaration offers it",
     "app/discord_bot.py",
     '        host = opts.get("host") if offers else None\n',
     '        host = opts.get("host")\n',
     "test_target_resolution_shared.py"),

    ("an unknown Discord host comes back as the unknown-host answer",
     "app/discord_bot.py",
     "                   None if targets is not None else self._unknown_host(host))\n",
     "                   None)\n",
     "test_target_resolution_shared.py"),

    ("a one-host Discord write ignores the host option, as before D13",
     "app/discord_bot.py",
     "            if local:\n",
     "            if False:\n",
     "test_discord_dispatch_matrix.py"),

    ("the handler, not the dispatcher, sends the unknown host: usage first",
     "app/discord_bot.py",
     "        aim = self._aim_for(name, opts)\n",
     "        aim = self._aim_for(name, opts)\n"
     "        if aim is not None and aim.error:\n"
     "            return aim.error\n",
     "test_discord_dispatch_matrix.py"),

    ("the /stop button picks its hosts as /stop does",
     "app/discord_bot.py",
     '        aim = self._aim_for("stop", params)\n',
     '        aim = self._aim_for("status", params)\n',
     "test_discord_dispatch_matrix.py"),

    ("the /updateall button picks its hosts as /updateall does",
     "app/discord_bot.py",
     '        aim = self._aim_for("updateall", params)\n',
     '        aim = self._aim_for("status", params)\n',
     "test_discord_dispatch_matrix.py"),

    # UX1: a batch of updates is one Telegram message that runs along
    # (test_live_status.py). Each applied by hand in a copy of the tree,
    # red without a traceback.
    ("a batch's progress edits its status message instead of sending new ones",
     "app/live_status.py",
     "        if edit is not None and edit(self.message_id, text):\n",
     "        if False:\n",
     "test_live_status.py"),
    ("…an edit that does not land puts the status in a new message",
     "app/live_status.py",
     "        mid = message_id_of(self.sender.send_message(\n"
     "            text, auto=self.auto, silent=True, once=True,\n"
     "            single=True))\n",
     "        mid = None\n",
     "test_live_status.py"),
    ("…and that message goes out without a sound",
     "app/telegram_bot.py",
     "            if silent:\n"
     "                data[\"disable_notification\"] = \"true\"\n",
     "            if False:\n"
     "                data[\"disable_notification\"] = \"true\"\n",
     "test_live_status.py"),
    ("a status edit itself is one HTTP attempt (`once`), no retry loop",
     "app/telegram_bot.py",
     "        result = self.api_call(\"editMessageText\", data, timeout=15, once=True)\n",
     "        result = self.api_call(\"editMessageText\", data, timeout=15, once=False)\n",
     "test_live_status.py"),
    ("'message is not modified' is no failed edit",
     "app/telegram_bot.py",
     "        if result and not result.get(\"ok\") and \"not modified\" in said:\n"
     "            return True\n",
     "        if False:\n"
     "            return True\n",
     "test_live_status.py"),
    ("an edit Telegram cannot parse is made again without Markdown",
     "app/telegram_bot.py",
     "        if result and not result.get(\"ok\") and \"parse\" in said:\n",
     "        if False:\n",
     "test_live_status.py"),
    ("a status edit keeps the BOT_LABEL in front",
     "app/telegram_bot.py",
     "        if label:\n"
     "            text = f\"{label} · {text}\"\n"
     "        text = text[:TELEGRAM_MAX]\n"
     "        data = {\n"
     "            \"chat_id\": self.config.chat_id,\n"
     "            \"message_id\": message_id,\n",
     "        text = text[:TELEGRAM_MAX]\n"
     "        data = {\n"
     "            \"chat_id\": self.config.chat_id,\n"
     "            \"message_id\": message_id,\n",
     "test_live_status.py"),
    # Held back to the last step, not removed: the status edit shows the
    # line all along, so only a check on the alert itself sees the delay.
    ("a failed container is said at once, in a message that notifies",
     "app/live_status.py",
     "                for line in fresh:\n",
     "                for line in (fresh if done == total else ()):\n",
     "test_live_status.py"),
    ("…and said at all",
     "app/live_status.py",
     "                for line in fresh:\n",
     "                for line in ():\n",
     "test_live_status.py"),
    ("a batch closes with a short line when the status holds the result",
     "app/live_status.py",
     "        if self.settle(head, lines):\n"
     "            self.say(summary + self.carried())\n",
     "        if False:\n"
     "            self.say(summary + self.carried())\n",
     "test_live_status.py"),
    ("…a result too long for the status still ends it, not at 'running'",
     "app/live_status.py",
     "            self.live.show(render(head, lines))\n"
     "            return False\n",
     "            return False\n",
     "test_live_status.py"),
    ("…and a status that cannot close takes no update down",
     "app/live_status.py",
     "        try:\n"
     "            lines = shape(lines)[0]\n"
     "            text = head + \"\\n\\n\" + \"\\n\".join(lines)\n"
     "            if self.live is None:\n"
     "                return False\n"
     "            if len(text) <= LIMIT:\n"
     "                return self.live.show(text)\n"
     "            self.live.show(render(head, lines))\n"
     "            return False\n"
     "        except Exception as e:                              # noqa: BLE001\n"
     "            self.log(f\"Update status could not be closed: {e}\")\n"
     "            return False\n",
     "        lines = shape(lines)[0]\n"
     "        text = head + \"\\n\\n\" + \"\\n\".join(lines)\n"
     "        if self.live is None:\n"
     "            return False\n"
     "        if len(text) <= LIMIT:\n"
     "            return self.live.show(text)\n"
     "        self.live.show(render(head, lines))\n"
     "        return False\n",
     "test_live_status.py"),
    ("…nor one that cannot be shown while it runs",
     "app/live_status.py",
     "        except Exception as e:                              # noqa: BLE001\n"
     "            self.log(f\"Update status could not be shown: {e}\")\n",
     "        except ZeroDivisionError as e:                      # MUTATION\n"
     "            self.log(f\"Update status could not be shown: {e}\")\n",
     "test_live_status.py"),
    ("a long status is kept under Telegram's limit, newest lines kept",
     "app/live_status.py",
     "    while len(text) > limit and lines:\n",
     "    while False:\n",
     "test_live_status.py"),
    ("a message id is read only from an answer that has one",
     "app/live_status.py",
     "    return mid if isinstance(mid, int) and not isinstance(mid, bool) else None\n",
     "    return mid if isinstance(mid, int) else None\n",
     "test_live_status.py"),
    ("'Update all' runs its status message along with the batch",
     "app/telegram_bot.py",
     "                    batch_step(self, status, so_far(host_name, lines),\n"
     "                               current, rest + later, total)\n",
     "                    pass\n",
     "test_live_status.py"),
    ("…and a status it cannot render takes no update down",
     "app/telegram_bot.py",
     "    except Exception as e:                                  # noqa: BLE001\n"
     "        # A status that cannot be shown is no reason to stop the update.\n",
     "    except ZeroDivisionError as e:                          # MUTATION\n"
     "        # A status that cannot be shown is no reason to stop the update.\n",
     "test_live_status.py"),
    ("the batch shows an entry running before its update",
     "app/update_engine.py",
     "                _tick(u, updates[idx + 1:])\n",
     "",
     "test_live_status.py"),
    ("…and its outcome before its cooldown",
     "app/update_engine.py",
     "            _tick(None, updates[idx + 1:])\n",
     "",
     "test_live_status.py"),
    ("a progress hook that raises does not stop the batch",
     "app/update_engine.py",
     "            try:\n"
     "                progress(list(results), current, list(rest))\n"
     "            except Exception as e:                          # noqa: BLE001\n"
     "                print(f\"Update progress could not be shown: {clip(e)}\")\n",
     "            progress(list(results), current, list(rest))\n",
     "test_live_status.py"),
    ("a drain run closes its status message",
     "app/update_engine.py",
     "            sessions.pop(id(self), None)\n"
     "            session.close()\n",
     "            sessions.pop(id(self), None)\n",
     "test_live_status.py"),
    ("…its entries share that one status message",
     "app/update_engine.py",
     "        session = (getattr(_DRAIN, \"by_engine\", None) or {}).get(id(self))\n",
     "        session = None\n",
     "test_live_status.py"),
    ("…an entry drained on its own gets a status message, closed",
     "app/update_engine.py",
     "        try:\n"
     "            return self._drain_entry(key, session)\n"
     "        finally:\n"
     "            session.close()\n",
     "        return self._drain_entry(key, session)\n",
     "test_live_status.py"),
    ("…its closing line says all is done when the list emptied",
     "app/update_engine.py",
     "            if self.all_done:\n",
     "            if False:\n",
     "test_live_status.py"),
    ("…it shows the entries still queued as waiting",
     "app/update_engine.py",
     "                if self.host is None or _host_of_key(k) == self.host]\n",
     "                if False]\n",
     "test_live_status.py"),
    ("…and a closing line that raises still frees the drainer's slot",
     "app/update_engine.py",
     "            self.status.close(head, lines, summary)\n"
     "        except Exception as e:                              # noqa: BLE001\n",
     "            self.status.close(head, lines, summary)\n"
     "        except ZeroDivisionError as e:                      # MUTATION\n",
     "test_live_status.py"),
    ("…an entry held at the batch's own check ends the status with why",
     "app/update_engine.py",
     "        if self.status is not None and self.running == key:\n",
     "        if False:\n",
     "test_live_status.py"),
    ("…and no empty closing line follows the sentence that told it",
     "app/update_engine.py",
     "            if not self.done and not self.prior_done:\n",
     "            if False:\n",
     "test_live_status.py"),
    ("the drain opens its status through the seam and edits that message",
     "app/broadcast.py",
     "            return tg.send_message(text)\n",
     "            tg.send_message(text)\n",
     "test_live_status.py"),
    ("the scheduled batch edits its announcement as it runs",
     "app/telegram_bot.py",
     "                status.opened(_opening, self.announce(_opening))\n",
     "                status.opened(_opening, None); self.announce(_opening)\n",
     "test_live_status.py"),
    ("…because the seam hands back what Telegram answered",
     "app/broadcast.py",
     "        return sent\n",
     "        return None\n",
     "test_live_status.py"),
    # Since UX6 this branch is the single-host install's (one host of
    # several names it, below); test_queue_progress drives that install.
    ("…and closes with the count alone when the status holds the list",
     "app/telegram_bot.py",
     "                elif status.settle(_head, results):\n"
     "                    self.announce(_head, detail=status.carried())\n",
     "                elif False:\n"
     "                    self.announce(_head, detail=status.carried())\n",
     "test_queue_progress.py"),
    ("…one host of several the same, under its host's heading (UX6)",
     "app/telegram_bot.py",
     "                    if status.settle(_tg, _shown(results)):\n",
     "                    if False:\n",
     "test_live_status.py"),
    ("…and the bot's announce hands that answer on",
     "app/telegram_bot.py",
     "            return seam.announce(text, reply_markup=reply_markup,\n"
     "                                 detail=detail)\n",
     "            seam.announce(text, reply_markup=reply_markup,\n"
     "                                 detail=detail)\n",
     "test_live_status.py"),

    # UX1 review: the status sent again after a failed edit went through
    # the normal send — three attempts with sleeps on the update's thread,
    # and held for a redelivery that came later with a sound. Measured on
    # 25c1c97 under a 429: 90 s asleep and nine stale messages held for
    # three containers. Each applied by hand in a copy, red, no traceback.
    ("a status sent again is one attempt (`once`), not the normal send",
     "app/live_status.py",
     "            text, auto=self.auto, silent=True, once=True,\n",
     "            text, auto=self.auto, silent=True,\n",
     "test_live_status.py"),
    ("…a status that could not be sent again is given up, not tried per step",
     "app/live_status.py",
     "        if mid is None:\n"
     "            self.message_id = None\n"
     "            return False\n",
     "        if mid is None:\n"
     "            return False\n",
     "test_live_status.py"),
    ("…a send with `once` is one HTTP attempt with no sleeping",
     "app/telegram_bot.py",
     "            result = self.api_call(\"sendMessage\", data, timeout=timeout,\n"
     "                                   once=_held or once, answer=answer)\n",
     "            result = self.api_call(\"sendMessage\", data, timeout=timeout,\n"
     "                                   once=_held, answer=answer)\n",
     "test_live_status.py"),
    ("…its retry without Markdown is one attempt too",
     "app/telegram_bot.py",
     "                result = self.api_call(\"sendMessage\", data, timeout=timeout,\n"
     "                                       once=_held or once, answer=answer)\n",
     "                result = self.api_call(\"sendMessage\", data, timeout=timeout,\n"
     "                                       once=_held, answer=answer)\n",
     "test_live_status.py"),
    ("…a send with `once` waits at most 15 s for an answer",
     "app/telegram_bot.py",
     "        timeout = 15 if (_held or once) else 60\n",
     "        timeout = 15 if _held else 60\n",
     "test_live_status.py"),
    ("…a send with `once` that does not go out is not held for redelivery",
     "app/telegram_bot.py",
     "        if unsent and not _held and not once:\n",
     "        if unsent and not _held:\n",
     "test_live_status.py"),
    ("…and does not take the supergroup notice with it",
     "app/telegram_bot.py",
     "        if (not _held and not once\n",
     "        if (not _held\n",
     "test_live_status.py"),

    # UX1 review, second round: a failed container's own line still went
    # through the normal send. Measured on 8eaa3c1 with three failing
    # containers under a 429: 40 s asleep and four messages held instead
    # of 10 s and one. And a status near the limit sent again with a
    # BOT_LABEL went out in two parts. Each applied by hand in a copy,
    # red, no traceback.
    ("a failed container's own line is one attempt (`once`), never held",
     "app/live_status.py",
     "            self.live.sender.send_message(line, auto=self.auto, once=True)\n",
     "            self.live.sender.send_message(line, auto=self.auto)\n",
     "test_live_status.py"),
    ("…and said only while the status is live; the result lists it otherwise",
     "app/live_status.py",
     "        if self.live is not None and self.live.live:\n            self.live.sender.send_message(line, auto=self.auto, once=True)\n",
     "        if self.live is not None:\n            self.live.sender.send_message(line, auto=self.auto, once=True)\n",
     "test_live_status.py"),
    ("a BOT_LABEL does not count against the split limit",
     "app/telegram_bot.py",
     "            room = min(len(label) + 3, 4096 - 8 - TELEGRAM_LIMIT)\n",
     "            room = 0\n",
     "test_live_status.py"),
    ("…up to what keeps a part under 4096",
     "app/telegram_bot.py",
     "            room = min(len(label) + 3, 4096 - 8 - TELEGRAM_LIMIT)\n",
     "            room = len(label) + 3\n",
     "test_live_status.py"),

    # UX1 followup: the supergroup notice rode on the next message, often
    # a batch's status, and the first edit replaced it (measured on
    # 5fbae27 on all four opening paths). A status sent again went out in
    # two parts with a label over 185 characters, and an edit with a long
    # one was longer than Telegram takes (measured with 300; 193 is the
    # arithmetic, 3900 + 3 + L > 4096, not a measurement). Each applied by
    # hand in a copy, red, no traceback.
    ("the supergroup notice is a message of its own, not on top of the next",
     "app/telegram_bot.py",
     '            self.send_message(self.t("chat_migrated",\n                                     old=self.config.chat_id,\n                                     new=self._migrated_chat_id),\n                              once=True, _notice=True)\n',
     '            text = (self.t("chat_migrated", old=self.config.chat_id,\n                           new=self._migrated_chat_id) + "\\n\\n" + text)\n',
     "test_live_status.py"),
    # should-fix batch (29.11.): the notice costs one short attempt while
    # Telegram is down, and stays pending when it does not go out.
    # UX3: a tapped button's row partner stays beside it. Guarded by
    # test_update_buttons, not by test_update_button_scope (measured in
    # the review of a6ab4ab: the scope test stays green).
    # T7: verify.py and the ratchet share one live lock per machine.
    # UX5: a single-host /check whose daemon does not answer says so.
    # UX5: a flag command's write on a host that does not list its
    # containers says the sentence, in both chats.
    # UX6: the drain's result lines, the one-section pass, the job line
    # in front of "already queued".
    # UX8: an "Update all" where everything is held does not toast "starting".
    # UX9: a check summary too long for one message loses no host.
    ("/check <name> on several hosts says the lookup's dead hosts in its status",
     "app/telegram_bot.py",
     "        in_status = bool(selections) and bool(targets)\n",
     "        in_status = False\n",
     "test_check_status.py"),
    ("…already done in the opening",
     "app/telegram_bot.py",
     "        status.lines.extend(str(x) for x in done)\n",
     "        pass\n",
     "test_check_status.py"),
    ("…and as a message when there is no status to show them",
     "app/telegram_bot.py",
     '            # No status to show them in: said now, as before UX9.\n            self.send_message("\\n".join(_dead))\n',
     '            # No status to show them in: said now, as before UX9.\n            pass\n',
     "test_check_status.py"),
    ("the hosts a check summary leaves out go in a message of their own",
     "app/live_status.py",
     '                if cut:\n                    self.sender.send_message("\\n".join(self.lines[:cut]))\n',
     '                if False:\n                    self.sender.send_message("\\n".join(self.lines[:cut]))\n',
     "test_check_status.py"),
    ("…counted by the summary's own cut",
     "app/live_status.py",
     "    return text[:limit], dropped\n",
     "    return text[:limit], 0\n",
     "test_check_status.py"),
    ("the drain reads a queued key's labels once, not again in run_keys",
     "app/update_engine.py",
     "            held_asked=True)\n",
     "            held_asked=False)\n",
     "test_held_tap_words.py"),
    ("…run_keys does not ask again when the caller has",
     "app/update_engine.py",
     "                    if self._manages_host(host_name) and not held_asked:\n",
     "                    if self._manages_host(host_name):\n",
     "test_held_tap_words.py"),
    ("the toast of an Update all where every entry is held does not say it starts",
     "app/telegram_bot.py",
     '            decide("held" if quiet_run else "started")\n',
     '            decide("started")\n',
     "test_held_tap_words.py"),
    ("a drain on one host leaves @host off its result lines",
     "app/update_engine.py",
     "        return [(self.one, raw)] if self.one else raw\n",
     "        return raw\n",
     "test_queue_progress.py"),
    ("a pass where one host of several auto-updates names it in the closing heading",
     "app/telegram_bot.py",
     '        if len(p.sections) == 1:\n            _head = self.t("autoupdate_done_on", host=p.sections[0][0])\n',
     '        if False:\n            _head = self.t("autoupdate_done_on", host=p.sections[0][0])\n',
     "test_queue_progress.py"),
    ("a second tap on a queued container names the running job first",
     "app/telegram_bot.py",
     '        if key in ("update_queued", "update_already_queued"):\n',
     '        if key in ("update_queued",):\n',
     "test_queue_progress.py"),
    ("…and so does the Web's already-queued banner",
     "app/web_ui.py",
     '                    _text = " ".join(_jobs + [t(\n                        "web_update_already_queued",\n',
     '                    _text = " ".join([t(\n                        "web_update_already_queued",\n',
     "test_queue_progress.py"),
    ("a flag write on a host that did not answer says what the host did",
     "app/container_flags.py",
     '        return None, Reply("", ok=False, lost=failure)\n',
     '        return None, Reply("chan_list_failed", {"error": str(failure)[:80]}, ok=False)\n',
     "test_telegram_dispatch_matrix.py"),
    ("…as Telegram's one sentence for a host that did not answer",
     "app/telegram_bot.py",
     "                    hostslib.dead_words(r.host, r.lost, self.t) + hint)\n",
     "                    str(r.lost) + hint)\n",
     "test_telegram_dispatch_matrix.py"),
    ("…and Discord's",
     "app/discord_bot.py",
     "                lines.append(hostslib.dead_words(r.host, r.lost, self.t))\n",
     "                lines.append(str(r.lost))\n",
     "test_discord_dispatch_matrix.py"),
    ("the scheduler's stand-in for a single host is the local host",
     "app/scheduler.py",
     '                name=host_name or "local", is_local=not host_name)\n',
     '                name=host_name or "local", is_local=False)\n',
     "test_dead_host_line.py"),
    ("a plain /check on one host whose daemon does not answer says the sentence",
     "app/telegram_bot.py",
     "            use_cache=True, raise_alone=False,\n            debug_sink=self, hint=True, on_host=_report, t=self.t)\n",
     "            use_cache=True,\n            debug_sink=self, hint=True, on_host=_report, t=self.t)\n",
     "test_dead_host_line.py"),
    ("…and no \"all up to date\" behind it",
     "app/telegram_bot.py",
     "        if not self._multi() and failed:\n",
     "        if False:\n",
     "test_dead_host_line.py"),
    ("…the dry run too",
     "app/telegram_bot.py",
     "            use_cache=True, raise_alone=False,\n            debug_sink=self, on_host=_dry, t=self.t)\n",
     "            use_cache=True,\n            debug_sink=self, on_host=_dry, t=self.t)\n",
     "test_dead_host_line.py"),
    ("…also without \"all up to date\"",
     "app/telegram_bot.py",
     "        self._close_check(held, failed=failed,\n"
     "                          said=found or pins_said,\n",
     "        self._close_check(held, failed=False,\n"
     "                          said=found or pins_said,\n",
     "test_dead_host_line.py"),
    ("the live lock is one file for the whole machine, not one per runner",
     "scripts/suitepool.py",
     'LOCK = os.path.join(MACHINE_TMP, "docksentry-suite-live.lock")\n',
     'LOCK = os.path.join(MACHINE_TMP, f"docksentry-suite-live-{os.getpid()}.lock")\n',
     "test_suite_runner.py"),
    ("a tapped update button keeps its row partner beside it",
     "app/telegram_bot.py",
     "            if new_row:\n                keyboard.append(new_row)\n",
     "            keyboard.extend([b] for b in new_row)\n",
     "test_update_buttons.py"),
    ("…sent in one attempt, nothing held",
     "app/telegram_bot.py",
     "                              once=True, _notice=True)\n",
     "                              once=False, _notice=True)\n",
     "test_live_status.py"),
    ("…and kept for the next message when it gets no answer",
     "app/telegram_bot.py",
     '            if self._last_send_problem == "network":\n                self._migration_notice_pending = True\n',
     '            if self._last_send_problem == "network":\n                pass\n',
     "test_live_status.py"),
    # followup (30.11.): a notice Telegram refuses is dropped once, as on
    # dc152ce (on 2cc245d it stayed pending, two refused calls in front of
    # every later message), and the log says the notice's own lines, not
    # the status message's (measured on 2cc245d with _notice_while_down).
    ("…but dropped once when Telegram refuses it",
     "app/telegram_bot.py",
     '            if self._last_send_problem == "network":\n                self._migration_notice_pending = True\n',
     '            if self._last_send_problem in ("network", "rejected"):\n                self._migration_notice_pending = True\n',
     "test_live_status.py"),
    ("…its log says it comes with the next message, not the status line",
     "app/telegram_bot.py",
     "        elif unsent and once and not _held and _notice:\n",
     "        elif False:\n",
     "test_live_status.py"),
    # should-fix batch (30.11.): a notice answered 504 may be in the chat
    # already, so it is dropped like a held message answered 504 again
    # (on 5430dfc it stayed pending and went out again in front of every
    # later message, measured with _notice_while_down).
    ("…dropped once when it is answered 504, it may have arrived",
     "app/telegram_bot.py",
     "        taken = (_held or _notice) and any(code == 504\n",
     "        taken = _held and any(code == 504\n",
     "test_live_status.py"),
    ("…only a 504 counts as maybe arrived, a 503 keeps it pending",
     "app/telegram_bot.py",
     "        taken = (_held or _notice) and any(code == 504\n",
     "        taken = (_held or _notice) and any(code\n",
     "test_live_status.py"),
    ("…and its log says it may have arrived, not that it did not go out",
     "app/telegram_bot.py",
     "        if taken and _notice:\n",
     "        if False:\n",
     "test_live_status.py"),
    # followup (30.11.): registry.hub.docker.com is a Docker Hub alias
    # docker pull does not read (measured, see _HUB_KEY in app/main.py).
    ("a Docker Hub key under registry.hub.docker.com is said as not read",
     "app/main.py",
     '    if host in ("index.docker.io", "registry-1.docker.io",\n                "registry.hub.docker.com"):\n',
     '    if host in ("index.docker.io", "registry-1.docker.io"):\n',
     "test_docker_auth_line.py"),
    ("…and says when it was refused and is not sent again",
     "app/telegram_bot.py",
     "        elif rejected and _notice:\n",
     "        elif False:\n",
     "test_live_status.py"),
    ("…the notice goes out marked as the notice",
     "app/telegram_bot.py",
     "                              once=True, _notice=True)\n",
     "                              once=True)\n",
     "test_live_status.py"),
    ("a status sent again is one message, never split (`single`)",
     "app/live_status.py",
     "            single=True))\n",
     "            single=False))\n",
     "test_live_status.py"),
    ("…a send with `single` is cut to one message, not split",
     "app/telegram_bot.py",
     "        parts = ([text[:TELEGRAM_MAX]] if single\n",
     "        parts = ([text[:TELEGRAM_MAX]] if False\n",
     "test_live_status.py"),
    ("…and a status edit is cut to what one message holds",
     "app/telegram_bot.py",
     "        text = text[:TELEGRAM_MAX]\n",
     "",
     "test_live_status.py"),

    # UX2: the "Updates Available" heading says how many and, for a
    # message about one host of several, which one; that message's lines
    # and buttons drop their `@host`, a mixed one keeps it. Each applied
    # by hand in a copy, red, no traceback.
    ("a one-host \"Updates Available\" message names its host in the heading",
     "app/telegram_bot.py",
     "            head += f\" · `{one_host}`\"\n",
     "            pass\n",
     "test_updates_head.py"),
    ("…only with several hosts managed; a single-host install names none",
     "app/telegram_bot.py",
     "            len(_hosts) == 1 and self._multi()) else None\n",
     "            len(_hosts) == 1) else None\n",
     "test_updates_head.py"),
    ("…and only when the message is about one host; a mixed one names none",
     "app/telegram_bot.py",
     "            len(_hosts) == 1 and self._multi()) else None\n",
     "            self._multi()) else None\n",
     "test_updates_head.py"),
    ("the heading counts: one update reads differently from several",
     "app/telegram_bot.py",
     "        head = self.t(\"updates_head_one\" if len(updates) == 1\n",
     "        head = self.t(\"updates_head_one\" if False\n",
     "test_updates_head.py"),
    ("a one-host message's lines drop their `@host`",
     "app/telegram_bot.py",
     "            shown = (self._display_name(u, host=False) if one_host\n",
     "            shown = (self._display_name(u) if one_host\n",
     "test_updates_head.py"),
    ("…a mixed message's lines keep it",
     "app/telegram_bot.py",
     "                     else self._display_name(u))\n",
     "                     else self._display_name(u, host=False))\n",
     "test_updates_head.py"),
    ("`_display_name(host=False)` leaves the `@host` off",
     "app/update_engine.py",
     "        if not host:\n"
     "            u = dict(u, host=None) if isinstance(u, dict) else u\n",
     "",
     "test_updates_head.py"),
    ("a one-host message's buttons drop their `@host`",
     "app/telegram_bot.py",
     "                         f\"{'' if one_host else self._entry_host_tag(u)}\",\n",
     "                         f\"{self._entry_host_tag(u)}\",\n",
     "test_updates_head.py"),
    ("…a mixed message's buttons keep it",
     "app/telegram_bot.py",
     "                         f\"{'' if one_host else self._entry_host_tag(u)}\",\n",
     "                         f\"{''}\",\n",
     "test_updates_head.py"),
    ("the heading is translated: French has its own words for it",
     "app/lang/fr.json",
     "  \"updates_head_many\": \"🔄 *{count} mises à jour*\",\n",
     "  \"updates_head_many\": \"🔄 *{count} updates*\",\n",
     "test_updates_head.py"),

    # UX3: the "Updates Available" buttons sit two to a row and carry no
    # size (the line above says it); payloads and the closing row as
    # before. Each applied by hand in a copy, red, no traceback.
    ("the update buttons sit two to a row",
     "app/telegram_bot.py",
     "        keyboard = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]\n",
     "        keyboard = [[b] for b in buttons]\n",
     "test_update_buttons.py"),
    ("…an odd one alone in the last of them, none dropped",
     "app/telegram_bot.py",
     "        keyboard = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]\n",
     "        keyboard = [buttons[i:i + 2] for i in range(0, len(buttons) - 1, 2)]\n",
     "test_update_buttons.py"),
    ("…and Update all | Manual stay a row of their own under them",
     "app/telegram_bot.py",
     "        keyboard = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]\n"
     "        keyboard.append([\n",
     "        keyboard = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]\n"
     "        keyboard[-1].extend([\n",
     "test_update_buttons.py"),
    ("an update button carries no size",
     "app/telegram_bot.py",
     "                         f\"{'' if one_host else self._entry_host_tag(u)}\",\n",
     "                         f\"{'' if one_host else self._entry_host_tag(u)}\"\n"
     "                         f\" ({u.get('size', '?')})\",\n",
     "test_update_buttons.py"),
    ("…the buttons keep the order of the lines",
     "app/telegram_bot.py",
     "            buttons.append(\n",
     "            buttons.insert(0,\n",
     "test_update_buttons.py"),
    ("…and each carries the `update_one:` payload it had, host and all",
     "app/telegram_bot.py",
     "                 \"callback_data\": f\"update_one:{self._update_one_key(u)}\"})\n",
     "                 \"callback_data\": f\"update_one:{u['name']}\"})\n",
     "test_update_buttons.py"),

    # UX4: the date on an update line says what it is — "Image from …"
    # instead of "Current: …", no 🐳, a same-day rebuild named as a new
    # build in the result line, the auto-update announcement quoting each
    # name once. Each applied by hand in a copy, red, no traceback.
    ("Updates Available: the date line names the image's build date",
     "app/telegram_bot.py",
     "| 🗓️ {self.t('update_image_from', date=created)}\")\n",
     "| 🗓️ {created}\")\n",
     "test_update_lines.py"),
    ("…and a Compose container's line carries no 🐳",
     "app/telegram_bot.py",
     "({u['image']}){self._version_badge(u)}\\n",
     "({u['image']}){' 🐳' if u.get('compose_project') else ''}"
     "{self._version_badge(u)}\\n",
     "test_update_lines.py"),
    ("the dry run: the same date line",
     "app/telegram_bot.py",
     "                     f\"{self.t('update_image_from', date=created)}\"]\n",
     "                     f\"{created}\"]\n",
     "test_update_lines.py"),
    ("…and no 🐳 there either",
     "app/telegram_bot.py",
     "            block = [f\"\\n• {self._display_name(u)} ({u['image']})\"\n",
     "            block = [f\"\\n• {self._display_name(u)} ({u['image']})\"\n"
     "                     f\"{' 🐳' if u.get('compose_project') else ''}\"\n",
     "test_update_lines.py"),
    ("a result with the same date before and after reads as a new build",
     "app/update_checker.py",
     "        if old_created == new_created and old_created not in (\"\", \"?\"):\n",
     "        if False:\n",
     "test_update_lines.py"),
    ("…two unknown dates are not called one",
     "app/update_checker.py",
     "        if old_created == new_created and old_created not in (\"\", \"?\"):\n",
     "        if old_created == new_created:\n",
     "test_update_lines.py"),
    ("…in the configured language",
     "app/update_checker.py",
     "            return \"🗓️ \" + self._t(\"update_new_build\", date=new_created)\n",
     "            return \"🗓️ new build from \" + new_created\n",
     "test_update_lines.py"),
    ("…on the compose path",
     "app/update_checker.py",
     "        detail = f\"{self._date_detail(old_created, new_created)}, 📦 {new_size}{getattr(self, '_version_arrow', '')}\"\n"
     "        self._save_history(name, image, True, f\"compose: {detail}\")\n",
     "        detail = f\"🗓️ {old_created} → {new_created}, 📦 {new_size}{getattr(self, '_version_arrow', '')}\"\n"
     "        self._save_history(name, image, True, f\"compose: {detail}\")\n",
     "test_update_lines.py"),
    ("…on the compose path's slow start",
     'app/update_checker.py',
     '            detail = f"{self._date_detail(old_created, new_created)}, 📦 {new_size}{getattr(self, \'_version_arrow\', \'\')}"\n            msg = self._t("upd_slow_compose", detail=detail)\n',
     '            detail = f"🗓️ {old_created} → {new_created}, 📦 {new_size}{getattr(self, \'_version_arrow\', \'\')}"\n            msg = self._t("upd_slow_compose", detail=detail)\n',
     'test_update_lines.py'),
    ('…on the standalone path',
     'app/update_checker.py',
     '            detail = f"{self._date_detail(old_created, new_created)}, 📦 {new_size}{getattr(self, \'_version_arrow\', \'\')}"\n            if stop_forced:\n',
     '            detail = f"🗓️ {old_created} → {new_created}, 📦 {new_size}{getattr(self, \'_version_arrow\', \'\')}"\n            if stop_forced:\n',
     'test_update_lines.py'),
    ("…on the standalone path's slow start",
     'app/update_checker.py',
     '                detail = f"{self._date_detail(old_created, new_created)}, 📦 {new_size}{getattr(self, \'_version_arrow\', \'\')}"\n                msg = self._t("upd_slow", detail=detail)\n',
     '                detail = f"🗓️ {old_created} → {new_created}, 📦 {new_size}{getattr(self, \'_version_arrow\', \'\')}"\n                msg = self._t("upd_slow", detail=detail)\n',
     'test_update_lines.py'),
    ("…and on a recreate after --rm",
     "app/update_checker.py",
     "                detail = (f\"{self._date_detail(old_created, new_created)}, \"\n",
     "                detail = (f\"🗓️ {old_created} → {new_created}, \"\n",
     "test_update_lines.py"),
    ("the new strings are each language's own (de)",
     "app/lang/de.json",
     "  \"update_image_from\": \"Image vom {date}\",\n",
     "  \"update_image_from\": \"Image from {date}\",\n",
     "test_update_lines.py"),
    ("the auto-update announcement quotes each name once",
     "app/telegram_bot.py",
     "                _list = \", \".join(_shown)\n",
     "                _list = \", \".join(f\"`{n}`\" for n in _shown)\n",
     "test_live_status.py"),

    # T7: the suite runs on a pool, and the procedures that drive the
    # real runtime keep to themselves under one lock for every runner.
    ("a live procedure waits for the lock another runner holds",
     "scripts/suitepool.py",
     "    if not live(path):\n        yield\n        return\n",
     "    if True:\n        yield\n        return\n",
     "test_suite_runner.py"),
    ("…and a procedure counts as live when it imports the live fixture",
     "scripts/suitepool.py",
     '_LIVE = re.compile(r"^import livefixture\\b", re.M)',
     '_LIVE = re.compile(r"^import no_such_fixture\\b", re.M)',
     "test_suite_runner.py"),
    ("verify.py runs a procedure through the lock",
     "scripts/verify.py",
     "        r = suitepool.run(path, [sys.executable, path],\n"
     "                          capture_output=True, text=True, cwd=ROOT,\n"
     "                          timeout=PROC_TIMEOUT)",
     "        r = subprocess.run([sys.executable, path],\n"
     "                           capture_output=True, text=True, cwd=ROOT,\n"
     "                           timeout=PROC_TIMEOUT)",
     "test_suite_runner.py"),
    ("…and so does the ratchet in its copy",
     "scripts/test_guard_mutations.py",
     "        r = suitepool.run(p, [sys.executable, p], cwd=tree, timeout=timeout,\n"
     "                          env=env, stdout=subprocess.PIPE,\n",
     "        r = subprocess.run([sys.executable, p], cwd=tree, timeout=timeout,\n"
     "                          env=env, stdout=subprocess.PIPE,\n",
     "test_suite_runner.py"),
    ("procedures run side by side",
     "scripts/suitepool.py",
     "    if workers <= 1 or len(items) <= 1:\n",
     "    if True:\n",
     "test_suite_runner.py"),
    ("…and their results come back in name order",
     "scripts/suitepool.py",
     "        out[i] = fn(items[i])\n",
     "        out[len(items) - 1 - i] = fn(items[i])\n",
     "test_suite_runner.py"),
    ("SUITE_JOBS sets the width of the pool",
     "scripts/suitepool.py",
     "    if want.isdigit() and int(want) > 0:\n",
     "    if False:\n",
     "test_suite_runner.py"),
    ("the run log says how long each procedure took",
     "scripts/verify.py",
     "          f\"  {r['secs']:7.1f} s\")",
     "          \"\")",
     "test_suite_runner.py"),
    ("the ratchet judges its entries side by side, a copy each",
     "scripts/test_guard_mutations.py",
     "        for _ in range(workers):\n            trees.append(_tree())\n",
     "        for _ in range(1):\n            trees.append(_tree())\n",
     "test_ratchet_copy.py"),
    ("…on as many workers as the pool has",
     "scripts/test_guard_mutations.py",
     "                lambda e: _judge(e, borrow), GUARDED, workers=workers):\n"
     "            for line in notes:\n",
     "                lambda e: _judge(e, borrow), GUARDED, workers=1):\n"
     "            for line in notes:\n",
     "test_ratchet_copy.py"),
    ("…and removes every copy afterwards",
     "scripts/test_guard_mutations.py",
     "        for t in trees:\n            _drop(t)\n",
     "        _drop(trees[0])\n",
     "test_ratchet_copy.py"),
    ("the time a procedure took starts once it holds the live lock",
     "scripts/suitepool.py",
     "        with alone(path):\n            t0 = time.monotonic()\n",
     "        t0 = time.monotonic()\n        with alone(path):\n",
     "test_suite_runner.py"),
    ("…and that is the time verify.py logs for it",
     "scripts/verify.py",
     "        secs = suitepool.ran_for()\n",
     "        secs = 0.0\n",
     "test_suite_runner.py"),

    # Suite hygiene (03.12.2026): /tmp ran out of inodes on 6.9 million
    # directories the procedures had left. Each procedure the pool runs
    # gets a temp directory of its own, removed after it, and verify.py
    # names the ones that left something there.
    ("a procedure the pool runs gets a temp directory of its own",
     "scripts/suitepool.py",
     "    env.update(TMPDIR=own, TEMP=own, TMP=own)\n",
     "    pass\n",
     "test_suite_runner.py"),
    ("…and it is removed after the procedure, whatever was left in it",
     "scripts/suitepool.py",
     "        shutil.rmtree(own, ignore_errors=True)\n",
     "        pass\n",
     "test_suite_runner.py"),
    ("…and what was left there is counted before it goes",
     "scripts/suitepool.py",
     "        _ran.left = _left(own)\n",
     "        _ran.left = []\n",
     "test_suite_runner.py"),
    ("a procedure in its own temp directory still takes the machine's live lock",
     "scripts/suitepool.py",
     "    env[MACHINE_TMP_ENV] = MACHINE_TMP\n",
     "    pass\n",
     "test_suite_runner.py"),
    ("…because it reads the machine's temp directory from what the pool hands down",
     "scripts/suitepool.py",
     "MACHINE_TMP = os.environ.get(MACHINE_TMP_ENV) or tempfile.gettempdir()\n",
     "MACHINE_TMP = tempfile.gettempdir()\n",
     "test_suite_runner.py"),
    ("verify.py keeps what each procedure left behind",
     "scripts/verify.py",
     "            \"left\": suitepool.left_behind(),\n",
     "            \"left\": [],\n",
     "test_suite_runner.py"),
    ("…and its summary names the procedures that left something",
     "scripts/verify.py",
     "    warned = leaks(results)\n",
     "    warned = []\n",
     "test_suite_runner.py"),
    ("…and only those",
     "scripts/verify.py",
     "    bad = [r for r in results if r.get(\"left\")]\n",
     "    bad = list(results)\n",
     "test_suite_runner.py"),

    # UX5: a dead host is one short sentence in Telegram — why in a few
    # words, the next try while a read skips it, the CLI's words in the
    # log; "other" points at /hosts check, which takes a host's name.
    # Each applied by hand in a copy, red, no traceback.
    ("a dead host's kind: the Docker socket's permission denied is not SSH's",
     "app/hosts.py",
     '    ("docker_access", ("permission denied while trying to connect to the "\n',
     '    ("docker_access", ("NEVER while trying to connect to the "\n',
     "test_dead_host_line.py"),
    ("…a missing socket on a new CLI is no daemon",
     "app/hosts.py",
     '                     "failed to connect to the docker api")),\n',
     '                     )),\n',
     "test_dead_host_line.py"),
    ("…a skipped host is read by its remembered words",
     "app/hosts.py",
     "        error = error.reason\n",
     '        error = ""\n',
     "test_dead_host_line.py"),
    ("…the words are read on one line, in any case",
     "app/hosts.py",
     '    text = " ".join(str(error or "").split()).lower()\n',
     '    text = str(error or "")\n',
     "test_dead_host_line.py"),
    ("…and words nobody named are \"other\", never a guess",
     "app/hosts.py",
     '            return kind\n    return "other"\n',
     '            return kind\n    return "timeout"\n',
     "test_dead_host_line.py"),
    ("the local host's unnamed failure points at the log, not /hosts check",
     "app/hosts.py",
     '    if kind == "other" and not _remote_name(host):\n',
     "    if False:\n",
     "test_dead_host_line.py"),
    ("the sentence names the next try only while a read skips the host",
     "app/hosts.py",
     "    if retry_in and retry_in > 0:\n",
     "    if True:\n",
     "test_dead_host_line.py"),
    ("…and names it when one does",
     "app/hosts.py",
     "    if retry_in and retry_in > 0:\n",
     "    if False:\n",
     "test_dead_host_line.py"),
    ("the CLI's words go to the log",
     "app/hosts.py",
     '        print(f"Host {name} unreachable ({kind}): {errfmt.clip(raw)}")\n',
     "        pass\n",
     "test_dead_host_line.py"),
    ("a check whose host was skipped counts as a host that did not answer",
     "app/container_flags.py",
     "    return isinstance(error, _hosts.StillUnreachable) or _lost_host(error)\n",
     "    return _lost_host(error)\n",
     "test_telegram_dispatch_matrix.py"),
    ("…and so does one whose listing failed",
     "app/container_flags.py",
     "    return isinstance(error, _hosts.StillUnreachable) or _lost_host(error)\n",
     "    return isinstance(error, _hosts.StillUnreachable)\n",
     "test_dead_host_line.py"),
    ("a lookup's dead host carries the CLI's own words",
     "app/container_flags.py",
     "            gone = Unreachable(host, text, hint, raw=kept)\n",
     "            gone = Unreachable(host, text, hint)\n",
     "test_dead_host_line.py"),
    ("…a skipped one its remembered words",
     "app/container_flags.py",
     "                               raw=dead[0], retry_in=dead[1])\n",
     '                               raw="", retry_in=dead[1])\n',
     "test_dead_host_line.py"),
    ("…and the seconds a read still skips it",
     "app/container_flags.py",
     "                               raw=dead[0], retry_in=dead[1])\n",
     "                               raw=dead[0], retry_in=0)\n",
     "test_dead_host_line.py"),
    ("…as a fresh failure does, after a read marked it",
     "app/container_flags.py",
     "                gone.retry_in = _left[1] if _left else 0\n",
     "                gone.retry_in = 0\n",
     "test_dead_host_line.py"),
    ("the overview's dead host carries the host itself",
     "app/status_render.py",
     '            host=_host, raw=_raw, hint=_h or ""))\n',
     '            host=None, raw=_raw, hint=_h or ""))\n',
     "test_dead_host_line.py"),
    ("…and its hint apart from the words",
     "app/status_render.py",
     '            host=_host, raw=_raw, hint=_h or ""))\n',
     '            host=_host, raw=_raw, hint=""))\n',
     "test_telegram_dispatch_matrix.py"),
    ("…a skipped overview host its remembered words",
     "app/status_render.py",
     '                host=_host, raw=_dead[0], hint=_h or ""))\n',
     '                host=_host, raw="", hint=_h or ""))\n',
     "test_dead_host_line.py"),
    ("Telegram: a read's sentence asks the memory for the next try",
     "app/telegram_bot.py",
     "        if retry_in is None:\n            dead = hostslib.remembered_dead(host)\n",
     "        if False:\n            dead = hostslib.remembered_dead(host)\n",
     "test_dead_host_line.py"),
    ("Telegram: a lookup's dead host is the sentence, not its words",
     "app/telegram_bot.py",
     "            lines.append(self._dead_line(gone.host, gone.raw or gone.error,\n"
     "                                         retry_in=gone.retry_in)\n",
     "            lines.append(self.t(gone.reply().key, **gone.reply().params)\n",
     "test_dead_host_line.py"),
    ("…with the lookup's own next try, none after a write",
     "app/telegram_bot.py",
     "                                         retry_in=gone.retry_in)\n",
     "                                         retry_in=None)\n",
     "test_dead_host_line.py"),
    ('Telegram /check: a host that did not answer is the sentence',
     'app/telegram_bot.py',
     '                if container_flags.host_lost(hc.error):\n'
     '                    _dead = self._dead_line(host, hc.error)\n',
     '                if False:\n'
     '                    _dead = self._dead_line(host, hc.error)\n',
     'test_dead_host_line.py'),
    ('…with the hint right under it in the status',
     'app/telegram_bot.py',
     '                        status, _dead + ("\\n" + hc.hint if hc.hint else ""),\n',
     '                        status, _dead + "",\n',
     'test_dead_host_line.py'),
    ("Telegram dry run: the same sentence",
     "app/telegram_bot.py",
     '                # single-host install is told too, as for /check.\n                failed = True\n                if container_flags.host_lost(hc.error):\n',
     '                # single-host install is told too, as for /check.\n                failed = True\n                if False:\n',
     "test_dead_host_line.py"),
    ("Telegram scoped /check: the same sentence",
     "app/telegram_bot.py",
     "                # results — same rule the scheduler follows.\n"
     "                failed = True\n"
     "                if container_flags.host_lost(hc.error):\n",
     "                # results — same rule the scheduler follows.\n"
     "                failed = True\n"
     "                if False:\n",
     "test_dead_host_line.py"),
    ("Telegram /update batch: the same sentence",
     "app/telegram_bot.py",
     "                if container_flags.host_lost(hc.error):\n"
     "                    # A write's walk: no cache, no next try (W7).\n",
     "                if False:\n"
     "                    # A write's walk: no cache, no next try (W7).\n",
     "test_dead_host_line.py"),
    ("…without a next try, memory or not",
     "app/telegram_bot.py",
     "                    self.send_message(self._dead_line(hc.host, hc.error,\n"
     "                                                      retry_in=0))\n",
     "                    self.send_message(self._dead_line(hc.host, hc.error,\n"
     "                                                      retry_in=None))\n",
     "test_dead_host_line.py"),
    ("Telegram /status: the overview's dead host is the not-counted sentence",
     "app/telegram_bot.py",
     '                key="status_host_dead") + (\n',
     '                key="host_dead") + (\n',
     "test_dead_host_line.py"),
    ("…after the counts, which stay on the 📊 line",
     "app/telegram_bot.py",
     '        if healthy:\n            summary += f" · 🟢 {healthy}"\n',
     '        for _gone in unreachable:\n'
     '            summary += "\\n" + str(_gone[0])\n'
     '        if healthy:\n            summary += f" · 🟢 {healthy}"\n',
     "test_dead_host_line.py"),
    # Since K1 the lookup is the core's (`readouts.hostcheck_target`).
    ("/hosts check takes a managed host's name for its endpoint",
     "app/readouts.py",
     "            return h.endpoint\n",
     "            pass\n",
     "test_dead_host_line.py"),
    ("…whatever its case",
     "app/readouts.py",
     "        if h.endpoint and h.name.lower() == typed.lower():\n",
     "        if h.endpoint and h.name == typed:\n",
     "test_dead_host_line.py"),
    ("…but only one with an endpoint to dial",
     "app/readouts.py",
     "        if h.endpoint and h.name.lower() == typed.lower():\n",
     "        if h.name.lower() == typed.lower():\n",
     "test_dead_host_line.py"),
    ("the scheduled check: a host that did not answer is the sentence",
     "app/scheduler.py",
     "        if container_flags.host_lost(err):\n",
     "        if False:\n",
     "test_dead_host_line.py"),
    ("…its SSH hint underneath",
     "app/scheduler.py",
     '                       + ("\\n\\n" + extra if extra else ""), others=full)\n',
     '                       + "", others=full)\n',
     "test_dead_host_line.py"),
    ("…while the other channels keep the alert with the reason (#2)",
     "app/scheduler.py",
     '                       + ("\\n\\n" + extra if extra else ""), others=full)\n',
     '                       + ("\\n\\n" + extra if extra else ""))\n',
     "test_dead_host_line.py"),
    ("…handed on to the seam",
     "app/scheduler.py",
     "                    seam.tell(text, others=others)\n",
     "                    seam.tell(text)\n",
     "test_dead_host_line.py"),
    ("…and by the fallback without one",
     "app/scheduler.py",
     "                    if others is not None:\n"
     "                        text = others\n",
     "                    if others is not None:\n"
     "                        pass\n",
     "test_dead_host_line.py"),
    ("Broadcast.tell: `others` is what the channels besides Telegram get",
     "app/broadcast.py",
     "                notifier.send_message(text if others is None else others,\n",
     "                notifier.send_message(text,\n",
     "test_dead_host_line.py"),
    ("every language keeps the dead-host sentence's placeholders",
     "app/lang/de.json",
     "oben nicht mitgezählt · nächster Versuch in {seconds} s\",\n",
     "oben nicht mitgezählt · nächster Versuch in 60 s\",\n",
     "test_dead_host_line.py"),
    ("…and its words logged once, by _run",
     "app/scheduler.py",
     "            self._tell(hostslib.dead_words(who, err, self.bot.t, log=False)\n",
     "            self._tell(hostslib.dead_words(who, err, self.bot.t, log=True)\n",
     "test_dead_host_line.py"),
    ("the dead-host sentence is German in German",
     "app/lang/de.json",
     '  "host_dead_timeout": "Docker antwortet nicht",\n',
     '  "host_dead_timeout": "Docker is not answering",\n',
     "test_dead_host_line.py"),
    # UX6: a queued answer names the job running on its host (how far it
    # is, what is left) and puts the place after that; the same source
    # lets a queued tap join the batch's status, a scheduled pass and
    # /update … @all are one status over their hosts, and a result names
    # its host in its headings, not on its lines. Each applied by hand in
    # a copy, red, no traceback.
    ('the job a queued answer names: its place and what is left of it',
     'app/update_engine.py',
     '        return t("queue_job", num=num, total=total, rest=total - num, **kw)\n',
     '        return t("queue_job", num=num, total=total, rest=total, **kw)\n',
     'test_queue_progress.py'),
    ('…on its last container nothing is said to be left',
     'app/update_engine.py',
     '        if num >= total:\n',
     '        if False:\n',
     'test_queue_progress.py'),
    ('…a drained entry is a job of one, its waiting counted in the place',
     'app/update_engine.py',
     '        if total <= 1:\n',
     '        if False:\n',
     'test_queue_progress.py'),
    ('…the job names its host once several are managed',
     'app/update_engine.py',
     '        kw = {"where": where(h) if _engine_multi(self) else "",\n',
     '        kw = {"where": "",\n',
     'test_queue_progress.py'),
    ('the batch notes the container it is at, for that answer',
     'app/update_engine.py',
     '                _note_job(self, _u_key, idx + 1, len(updates))\n',
     '                pass\n',
     'test_queue_progress.py'),
    ('…counting from one',
     'app/update_engine.py',
     '                _note_job(self, _u_key, idx + 1, len(updates))\n',
     '                _note_job(self, _u_key, idx, len(updates))\n',
     'test_queue_progress.py'),
    ('…and forgets it when its batch is done, while the run goes on',
     'app/update_engine.py',
     '        _forget_jobs(self, {_host_of(u) for u in updates})\n',
     '        pass\n',
     'test_queue_progress.py'),
    ('…and every release forgets it, after a batch that raised out too',
     'app/update_engine.py',
     '        _forget_jobs(self, _claim_host_names(keys, hosts))\n',
     '        pass\n',
     'test_queue_progress.py'),
    ('Telegram: a queued tap names the job it waits behind first',
     'app/telegram_bot.py',
     '            if job:\n                return job + "\\n" + self.t(\n',
     '            if False:\n                return job + "\\n" + self.t(\n',
     'test_queue_progress.py'),
    ('…and says its place comes after that',
     'app/telegram_bot.py',
     '                    "update_queued_after" if key == "update_queued"\n',
     '                    "update_queued" if key == "update_queued"\n',
     'test_queue_progress.py'),
    ('…a queued list: the job, then what waits after it',
     'app/telegram_bot.py',
     '            jobs + [self.t("update_batch_queued_after")] if jobs else [\n',
     '            jobs + [self.t("update_batch_queued_after")] if False else [\n',
     'test_queue_progress.py'),
    ('Discord: a queued request names the job on its host first',
     'app/discord_bot.py',
     '        lines.extend(f"⏳ {j}" for j in jobs.values() if j)\n',
     '        pass\n',
     'test_queue_progress.py'),
    ('…and its place comes after that',
     'app/discord_bot.py',
     '                    if jobs.get(split_host_key(key)[0])\n',
     '                    if False\n',
     'test_queue_progress.py'),
    ('Web UI: the queued banner names the job the queue waits behind',
     'app/web_ui.py',
     '                                _jobs.append(_e(_w))\n',
     '                                pass\n',
     'test_queue_progress.py'),
    ("…and puts the click's place after it",
     'app/web_ui.py',
     '                        "web_update_queued_after", pos=_unum("pos"))])\n',
     '                        "web_update_queued", pos=_unum("pos"))])\n',
     'test_queue_progress.py'),
    ("…and a selection's too",
     'app/web_ui.py',
     '                        "web_update_queued_many_after", count=_unum("n"))])\n',
     '                        "web_update_queued_many", count=_unum("n"))])\n',
     'test_queue_progress.py'),
    ("'Update all' on one host of several names that host in its headings",
     'app/telegram_bot.py',
     '            one = (next(iter(by_host)) if multi and len(by_host) == 1\n',
     '            one = (None if multi and len(by_host) == 1\n',
     'test_queue_progress.py'),
    ('…a single-host install reads as before',
     'app/telegram_bot.py',
     '            multi = _bot_multi(self)\n            one = (next(iter(by_host))',
     '            multi = True\n            one = (next(iter(by_host))',
     'test_queue_progress.py'),
    ('…several hosts: the lines grouped under each',
     'app/telegram_bot.py',
     '                if not multi:\n                    return results + list(now)\n',
     '                if True:\n                    return results + list(now)\n',
     'test_queue_progress.py'),
    ('…the result heading names the host',
     'app/telegram_bot.py',
     '            head = (self.t("update_result_on", host=one) if one\n',
     '            head = (self.t("update_result") if one\n',
     'test_queue_progress.py'),
    ('…the running and waiting names carry no @host under it',
     'app/telegram_bot.py',
     '            return strip_host(bot._display_name(u), host)\n',
     '            return bot._display_name(u)\n',
     'test_queue_progress.py'),
    ("a status's running heading names its one host",
     'app/live_status.py',
     '                          + where(self.host), shown, running, waiting)\n',
     '                          + "", shown, running, waiting)\n',
     'test_queue_progress.py'),
    ("…one host's lines lose their @host",
     'app/live_status.py',
     '        return [strip_host(x, host) for x in ls], raw\n',
     '        return [str(x) for x in ls], raw\n',
     'test_queue_progress.py'),
    ("…several hosts' lines go under a line naming each",
     'app/live_status.py',
     '        shown.append(HOST_LINE.format(host=host))\n',
     '        pass\n',
     'test_queue_progress.py'),
    ('…the marker after a name, at the end of a line too',
     'app/live_status.py',
     '    return re.sub(r" @" + re.escape(host) + r"(?=$|[\\s:,.;)])", "",\n',
     '    return re.sub(r" @" + re.escape(host) + r"(?=:)", "",\n',
     'test_queue_progress.py'),
    ('…a failure said at once keeps its @host',
     'app/live_status.py',
     '            fresh = self.unsaid + self.live.new_failures(raw)\n',
     '            fresh = self.unsaid + self.live.new_failures(shown)\n',
     'test_queue_progress.py'),
    ('…and the result sent whole when it cannot settle is grouped too',
     'app/live_status.py',
     '            self.say(head + "\\n\\n" + "\\n".join(shape(lines)[0]))',
     '            self.say(head + "\\n\\n" + "\\n".join(str(x) for x in lines))',
     'test_live_status.py'),
    ('the queue drain names its host in its headings',
     'app/update_engine.py',
     '        self.one = host if (host and _engine_multi(engine)) else None\n',
     '        self.one = None\n',
     'test_queue_progress.py'),
    ('…its result heading too',
     'app/update_engine.py',
     '            head = (t("update_result_on", host=self.one) if self.one\n',
     '            head = (t("update_result") if self.one\n',
     'test_queue_progress.py'),
    ('…and its names carry no @host',
     'app/update_engine.py',
     '        return strip_host(self.engine._key_display(key), self.one)\n',
     '        return self.engine._key_display(key)\n',
     'test_queue_progress.py'),
    ('…from its first heading on',
     'app/update_engine.py',
     '                                      say=seam.update_line, host=self.one)\n',
     '                                      say=seam.update_line)\n',
     'test_queue_progress.py'),
    ("a batch on one host hands its open status to that host's drain",
     'app/telegram_bot.py',
     '            if not (len(by_host) == 1 and callable(offer) and offer(\n',
     '            if not (False and callable(offer) and offer(\n',
     'test_queue_progress.py'),
    ('…the drainer the release starts takes it along',
     'app/update_engine.py',
     '                    offer = (getattr(self, "_status_offers", None)\n                             or {}).pop(h, None)\n',
     '                    offer = None\n',
     'test_queue_progress.py'),
    ('…nobody took it: the batch closes it itself',
     'app/telegram_bot.py',
     '        if closing is not None and self.engine.take_status_back(\n',
     '        if False and self.engine.take_status_back(\n',
     'test_queue_progress.py'),
    ("…the drain goes on after the batch's lines",
     'app/update_engine.py',
     '            self.prior = list(offer.lines)\n',
     '            self.prior = []\n',
     'test_queue_progress.py'),
    ('…and counts on from its containers',
     'app/update_engine.py',
     '            self.prior_done = offer.done\n',
     '            self.prior_done = 0\n',
     'test_queue_progress.py'),
    ("…a drain that runs nothing still closes it with the batch's count",
     'app/update_engine.py',
     '            if not self.done and not self.prior_done:\n',
     '            if not self.done:\n',
     'test_queue_progress.py'),
    ('…offered only with something queued: else it closes before the release',
     'app/update_engine.py',
     '                if not any(_host_of_key(k) == host\n',
     '                if False and any(_host_of_key(k) == host\n',
     'test_queue_progress.py'),
    ("a scheduled pass over several hosts opens one status for all of them",
     "app/scheduler.py",
     '        # resumed pass closes it (`_resume_deferred_check`).\n        auto_pass = self._auto_pass_begin()\n',
     '        # resumed pass closes it (`_resume_deferred_check`).\n        auto_pass = None\n',
     "test_queue_progress.py"),
    ('…the deferred check after a restart too',
     'app/scheduler.py',
     '                # One status message over the hosts (UX6).\n                auto_pass = self._auto_pass_begin()\n',
     '                # One status message over the hosts (UX6).\n                auto_pass = None\n',
     'test_queue_progress.py'),
    ('…only for several hosts: one reads as before',
     'app/scheduler.py',
     '            if callable(begin) and len(self._checkers()) > 1:\n',
     '            if callable(begin) and len(self._checkers()) > 0:\n',
     'test_queue_progress.py'),
    ("…a later host's batch goes on in that status",
     'app/telegram_bot.py',
     '                if _pass is not None and _pass.box.get("status"):\n',
     '                if False:\n',
     'test_queue_progress.py'),
    ('…its announcement to the other channels alone',
     'app/telegram_bot.py',
     '                    self.announce(_opening, telegram=False)\n',
     '                    self.announce(_opening)\n',
     'test_queue_progress.py'),
    ("…each host's closing line to the other channels, as before",
     'app/telegram_bot.py',
     '                    self.announce(_head, telegram=False)\n',
     '                    pass\n',
     'test_queue_progress.py'),
    ("…and the pass's closing line to Telegram alone",
     'app/telegram_bot.py',
     '            self.announce(_head, detail=status.carried(), others=False)\n',
     '            self.announce(_head, detail=status.carried())\n',
     'test_queue_progress.py'),
    ('…counted on over the hosts',
     'app/telegram_bot.py',
     '                        _before + _total))\n',
     '                        _total))\n',
     'test_queue_progress.py'),
    ('…naming the one host while only one has run',
     'app/telegram_bot.py',
     '                        status.host = (secs[0][0] if len(secs) == 1\n',
     '                        status.host = (None if len(secs) == 1\n',
     'test_queue_progress.py'),
    ('a scheduled batch on one host of several names it, in Telegram',
     'app/telegram_bot.py',
     '                _one = (_here if _pass is None and _bot_multi(self)\n',
     '                _one = (None if _pass is None and _bot_multi(self)\n',
     'test_live_status.py'),
    ('Broadcast.announce: `telegram=False` leaves Telegram out',
     'app/broadcast.py',
     '        if telegram and tg is not None and getattr(tg, "enabled", False):\n',
     '        if tg is not None and getattr(tg, "enabled", False):\n',
     'test_queue_progress.py'),
    ('…`others=False` the other channels',
     'app/broadcast.py',
     '            if (others is not False and notifier is not None\n',
     '            if (notifier is not None\n',
     'test_queue_progress.py'),
    ('…and `others` is what they get when it differs',
     'app/broadcast.py',
     '                notifier.send_message(text if others is None else others)\n',
     '                notifier.send_message(text)\n',
     'test_live_status.py'),
    ('/update <pattern> @all is one run over its hosts',
     'app/telegram_bot.py',
     '            threading.Thread(target=self.run_updates, args=(checker,),\n                             kwargs={"updates": merged}).start()\n',
     '            threading.Thread(target=lambda: [\n                self.run_updates(_hc, updates=_u)\n                for _hc, _u in batches]).start()\n',
     'test_queue_progress.py'),
    ('…the same in the T2 row',
     'app/telegram_bot.py',
     '            threading.Thread(target=self.run_updates, args=(checker,),\n                             kwargs={"updates": merged}).start()\n',
     '            threading.Thread(target=lambda: [\n                self.run_updates(_hc, updates=_u)\n                for _hc, _u in batches]).start()\n',
     'test_telegram_dispatch_matrix.py'),
    ("the job's words are German in German",
     'app/lang/de.json',
     '  "queue_job": "Läuft gerade{where}: {name}, {num}/{total}, danach {rest} weitere.",\n',
     '  "queue_job": "Running now{where}: {name}, {num}/{total}, then {rest} more.",\n',
     'test_queue_progress.py'),
    # UX7: "before" on an update line is the image the container ran, not
    # the tag — the first pull of two containers on one tag moved it. Each
    # applied by hand in a copy, red, no traceback.
    ("an update's before is read from the image the container runs",
     "app/update_checker.py",
     "        return self._container_image_id(name) or image\n",
     "        return image\n",
     "test_update_before.py"),
    ("…on the standalone path, date and version label",
     "app/update_checker.py",
     "        old_ref = self._before_ref(name, image)\n"
     "        old_inspect = self.backend.run(\n",
     "        old_ref = image\n"
     "        old_inspect = self.backend.run(\n",
     "test_update_before.py"),
    ("…on the Compose path, the date",
     "app/update_checker.py",
     "        old_ref = self._before_ref(name, image)\n"
     "        old_created = self._get_image_created(old_ref)\n",
     "        old_ref = image\n"
     "        old_created = self._get_image_created(old_ref)\n",
     "test_update_before.py"),
    ("…on the Compose path, the version label",
     "app/update_checker.py",
     "        old_version = self._get_image_version_label(old_ref)\n",
     "        old_version = self._get_image_version_label(image)\n",
     "test_update_before.py"),
    ("…standalone: an image ID that gives nothing falls back to the tag",
     "app/update_checker.py",
     "        if old_inspect.returncode != 0 and old_ref != image:\n",
     "        if False:\n",
     "test_update_before.py"),
    ("…Compose: an image ID that gives nothing falls back to the tag",
     "app/update_checker.py",
     "        if old_created == \"?\" and old_ref != image:\n",
     "        if False:\n",
     "test_update_before.py"),
    # UX8: a held container is answered with its pin, and nothing says
    # an update starts that will not. Each applied by hand in a copy,
    # red, no traceback.
    ("a tap on a container a check left out for its pin says the pin, not 'not in update list'",
     'app/update_engine.py',
     '                        why = self._held_now(key, checker_for(key),\n'
     '                                             labels=True)\n',
     '                        why = None\n',
     'test_held_tap_words.py'),
    ('…a docksentry.pin label as well',
     'app/update_engine.py',
     '                        why = self._held_now(key, checker_for(key),\n'
     '                                             labels=True)\n',
     '                        why = self._held_now(key, checker_for(key),\n'
     '                                             labels=False)\n',
     'test_held_tap_words.py'),
    ("…only on a host this engine manages, not with the local checker's pins",
     'app/update_engine.py',
     '                    if self._manages_host(host_name) and not held_asked:\n                        why = self._held_now(key, checker_for(key),\n',
     '                    if not held_asked:\n                        why = self._held_now(key, checker_for(key),\n',
     'test_held_tap_words.py'),
    ("…and only for a pin, an exclusion or a label: anything else stays 'not_pending'",
     'app/update_engine.py',
     '                    if why not in ("pinned", "pinned_label", "excluded"):\n',
     '                    if why is None:\n',
     'test_held_tap_words.py'),
    ('…a label read that raises on the way leaves the answer as it was',
     'app/update_engine.py',
     '            return self.held_back(key, labels=labels, checker=checker)\n'
     '        except Exception as e:                              # noqa: BLE001\n',
     '            return self.held_back(key, labels=labels, checker=checker)\n'
     '        except ZeroDivisionError as e:\n',
     'test_held_tap_words.py'),
    ("a tap on a pinned pending container says the pin without 'Updating …' first",
     'app/update_engine.py',
     '                why = self._held_now(key, ck, labels=False)\n',
     '                why = None\n',
     'test_held_tap_words.py'),
    ("…and that question asks no host: the labels are the batch's to read",
     'app/update_engine.py',
     '                why = self._held_now(key, ck, labels=False)\n',
     '                why = self._held_now(key, ck, labels=True)\n',
     'test_held_tap_words.py'),
    ("'Update all' with every entry held opens no status and sends the result alone",
     'app/telegram_bot.py',
     '            quiet_run = _all_held(self, updates, checker_on)\n',
     '            quiet_run = False\n',
     'test_held_tap_words.py'),
    ("…no opening 'Updating · 0/N'",
     'app/telegram_bot.py',
     '            if not quiet_run:\n'
     '                batch_step(self, status, so_far(), None, updates, total)\n',
     '            if True:\n'
     '                batch_step(self, status, so_far(), None, updates, total)\n',
     'test_held_tap_words.py'),
    ("…and no status opened by the batch's progress",
     'app/telegram_bot.py',
     '                    if quiet_run:\n'
     '                        return\n',
     '                    if False:\n'
     '                        return\n',
     'test_held_tap_words.py'),
    ('…only when every entry is held: one that runs opens the status as before',
     'app/telegram_bot.py',
     '        return all(\n'
     '            held_back(host_key(pending_host(u), u.get("name")), pins=pins,\n',
     '        return any(\n'
     '            held_back(host_key(pending_host(u), u.get("name")), pins=pins,\n',
     'test_held_tap_words.py'),
    ('…a label is no reason to be quiet up front',
     'app/telegram_bot.py',
     '            held_back(host_key(pending_host(u), u.get("name")), pins=pins,\n',
     '            held_back(host_key(pending_host(u), u.get("name")), pins=pins, labels=True,\n',
     'test_held_tap_words.py'),
    ('…a pin question that raises up front: the batch opens as before',
     'app/telegram_bot.py',
     '            for u in updates)\n'
     '    except Exception as e:                                  # noqa: BLE001\n',
     '            for u in updates)\n'
     '    except ZeroDivisionError as e:\n',
     'test_held_tap_words.py'),

    # UX9: /check on several hosts is one status message that runs
    # along; only hosts with updates get a message of their own. Each
    # applied by hand in a copy, red, no traceback.
    ("/check on several hosts: the last edit of its status is the summary under 'Check complete'",
     'app/live_status.py',
     '            return render(self.t("check_done"), self.lines)\n',
     '            return render(self.t("check_progress", done=done, total=total), self.lines)\n',
     'test_check_status.py'),
    ('…the host being checked runs, the rest wait',
     'app/live_status.py',
     '                      self.lines, rest[0], rest[1:])\n',
     '                      self.lines, None, rest)\n',
     'test_check_status.py'),
    ('…the opening is the message the status edits',
     'app/live_status.py',
     '                self.sender, self.sender.send_message(text, once=True),\n',
     '                self.sender, self.sender.send_message(text, once=True) and None,\n',
     'test_check_status.py'),
    ('…an opening that raises costs the status, not the check',
     'app/live_status.py',
     '                text)\n'
     '        except Exception as e:                              # noqa: BLE001\n',
     '                text)\n'
     '        except ZeroDivisionError as e:\n',
     'test_check_status.py'),
    ('…an edit that raises costs the status, not the check',
     'app/live_status.py',
     '            return True\n        except Exception as e:                              # noqa: BLE001\n',
     '            return True\n        except ZeroDivisionError as e:\n',
     'test_check_status.py'),
    ('…a line the status could not show is said on its own',
     'app/live_status.py',
     '            if self.live is None or not self.live.show(self.text()):\n                return False\n',
     '            if self.live is None:\n                return False\n            self.live.show(self.text())\n',
     'test_check_status.py'),
    ("…a single-host install keeps 'Checking for updates...' and no status",
     'app/telegram_bot.py',
     '        if not targets:\n'
     '            self.send_message(self.t("checking_updates"))\n'
     '            return None\n',
     '        if not targets:\n'
     '            targets = [None]\n',
     'test_check_status.py'),
    ('…the status lists the hosts in the order the walk asks them',
     'app/telegram_bot.py',
     '            hosts=[getattr(h, "name", "local") for h in targets])\n',
     '            hosts=[getattr(h, "name", "local") for h in reversed(targets)])\n',
     'test_check_status.py'),
    ('…the status is opened',
     'app/telegram_bot.py',
     '        status.begin()\n'
     '        return status\n',
     '        return status\n',
     'test_check_status.py'),
    ('…a line the status shows is not said again',
     'app/telegram_bot.py',
     '        if status is not None and status.host(line):\n'
     '            return\n',
     '        if status is not None and status.host(line):\n'
     '            pass\n',
     'test_check_status.py'),
    ('…a host with updates has no line of its own besides its message',
     'app/telegram_bot.py',
     '        if alone:\n'
     '            self.send_message(alone)\n',
     '        if alone or line:\n'
     '            self.send_message(alone or line)\n',
     'test_check_status.py'),
    ('…one update and several read differently',
     'app/telegram_bot.py',
     '        return self.t("check_host_one" if count == 1 else "check_host_many",\n',
     '        return self.t("check_host_many",\n',
     'test_check_status.py'),
    ('/check: a dead host is a line in the status, not a message',
     'app/telegram_bot.py',
     '                    self._check_line(\n'
     '                        status, _dead + ("\\n" + hc.hint if hc.hint else ""),\n',
     '                    self._check_line(\n'
     '                        None, _dead + ("\\n" + hc.hint if hc.hint else ""),\n',
     'test_check_status.py'),
    ('…its SSH hint right under its line',
     'app/telegram_bot.py',
     '                        status, _dead + ("\\n" + hc.hint if hc.hint else ""),\n',
     '                        status, _dead + ("\\n\\n" + hc.hint if hc.hint else ""),\n',
     'test_check_status.py'),
    ('…a host whose check failed is a line in the status',
     'app/telegram_bot.py',
     '                self._check_line(\n                    status,\n                    self.t("host_check_failed", host=name,\n',
     '                self._check_line(\n                    None,\n                    self.t("host_check_failed", host=name,\n',
     'test_check_status.py'),
    ("…a failed host's hint right under its line",
     'app/telegram_bot.py',
     '                           error=_detail + ("\\n" + hc.hint\n',
     '                           error=_detail + ("\\n\\n" + hc.hint\n',
     'test_check_on_hosts.py'),
    ("…an unreadable pin list makes each host 'not checked' in the status",
     'app/telegram_bot.py',
     '                self._check_line(status,\n'
     '                                 self.t("check_host_pins", host=name), None)\n'
     '                return\n'
     '            if updates:\n'
     '                found = True\n'
     '                self._check_line(status, self._check_found(name, updates),\n'
     '                                 None)\n'
     '                self.notify_updates(updates)\n'
     '            elif self._multi():\n',
     '                return\n'
     '            if updates:\n'
     '                found = True\n'
     '                self._check_line(status, self._check_found(name, updates),\n'
     '                                 None)\n'
     '                self.notify_updates(updates)\n'
     '            elif self._multi():\n',
     'test_check_status.py'),
    ('…a host with updates is a line in the status',
     'app/telegram_bot.py',
     '                self._check_line(status, self._check_found(name, updates),\n'
     '                                 None)\n'
     '                self.notify_updates(updates)\n'
     '            elif self._multi():\n',
     '                self.notify_updates(updates)\n'
     '            elif self._multi():\n',
     'test_check_status.py'),
    ('…an up-to-date host is a line in the status, not a message',
     'app/telegram_bot.py',
     '                self._check_line(status, _fine, _fine)\n',
     '                self.send_message(_fine)\n',
     'test_check_status.py'),
    ("…its 'Checking…' is the status",
     'app/telegram_bot.py',
     '        status = self._check_status(targets)\n'
     '        found = False\n',
     '        self.send_message(self.t("checking_updates"))\n'
     '        status = None\n'
     '        found = False\n',
     'test_check_status.py'),
    ("/dryrun on several hosts: its 'Checking…' is the status",
     'app/telegram_bot.py',
     '        status = self._check_status(targets)\n'
     '        import container_flags\n',
     '        self.send_message(self.t("checking_updates"))\n'
     '        status = None\n'
     '        import container_flags\n',
     'test_check_status.py'),
    ('…a dead host is a line in the status (dry run)',
     'app/telegram_bot.py',
     '                # single-host install is told too, as for /check.\n                failed = True\n                if container_flags.host_lost(hc.error):\n                    _dead = self._dead_line(hc.host, hc.error)\n                    self._check_line(status, _dead, _dead)\n',
     '                # single-host install is told too, as for /check.\n                failed = True\n                if container_flags.host_lost(hc.error):\n                    _dead = self._dead_line(hc.host, hc.error)\n                    self._check_line(None, _dead, _dead)\n',
     'test_check_status.py'),
    ('…a failed host is a line in the status (dry run)',
     'app/telegram_bot.py',
     '                _failed = self.t("host_check_failed", host=name,\n                                 error=human(hc.error, self.t))\n                self._check_line(status, _failed, _failed)\n',
     '                _failed = self.t("host_check_failed", host=name,\n                                 error=human(hc.error, self.t))\n                self._check_line(None, _failed, _failed)\n',
     'test_check_status.py'),
    ("…'not checked' for an unreadable pin list (dry run)",
     'app/telegram_bot.py',
     '                self._check_line(status,\n'
     '                                 self.t("check_host_pins", host=name), None)\n'
     '                return\n'
     '            if updates:\n'
     '                found = True\n'
     '                self._check_line(status, self._check_found(name, updates),\n'
     '                                 None)\n'
     '                self.send_message(self._build_dry_run(updates,\n',
     '                return\n'
     '            if updates:\n'
     '                found = True\n'
     '                self._check_line(status, self._check_found(name, updates),\n'
     '                                 None)\n'
     '                self.send_message(self._build_dry_run(updates,\n',
     'test_check_status.py'),
    ('…a host with a dry run is a line in the status (dry run)',
     'app/telegram_bot.py',
     '                self._check_line(status, self._check_found(name, updates),\n'
     '                                 None)\n'
     '                self.send_message(self._build_dry_run(updates,\n',
     '                self.send_message(self._build_dry_run(updates,\n',
     'test_check_status.py'),
    ('…an up-to-date host is a line in the status (dry run)',
     'app/telegram_bot.py',
     '                # a host failed — see below.\n'
     '                self._held_line(status, held,\n',
     '                # a host failed — see below.\n'
     '                if False: self._held_line(status, held,\n',
     'test_check_status.py'),
    ('/check <name> on several hosts: one status over the hosts that answered',
     'app/telegram_bot.py',
     '            + [host for host, _ in selections] if targets else None,\n',
     '            + [host for host, _ in selections] if False else None,\n',
     'test_check_status.py'),
    ('…a host lost inside its check is a line in the status (/check <name>)',
     'app/telegram_bot.py',
     '                # results — same rule the scheduler follows.\n'
     '                failed = True\n'
     '                if container_flags.host_lost(hc.error):\n'
     '                    _dead = self._dead_line(hc.host, hc.error)\n'
     '                    self._check_line(status, _dead, _dead)\n',
     '                # results — same rule the scheduler follows.\n'
     '                failed = True\n'
     '                if container_flags.host_lost(hc.error):\n'
     '                    _dead = self._dead_line(hc.host, hc.error)\n'
     '                    self._check_line(None, _dead, _dead)\n',
     'test_check_status.py'),
    ('…a failed host is a line in the status (/check <name>)',
     'app/telegram_bot.py',
     '                # results — same rule the scheduler follows.\n'
     '                failed = True\n'
     '                if container_flags.host_lost(hc.error):\n'
     '                    _dead = self._dead_line(hc.host, hc.error)\n'
     '                    self._check_line(status, _dead, _dead)\n'
     '                    return\n'
     '                _failed = self.t("host_check_failed", host=hc.host.name,\n'
     '                                 error=human(hc.error, self.t))\n'
     '                self._check_line(status, _failed, _failed)\n',
     '                # results — same rule the scheduler follows.\n'
     '                failed = True\n'
     '                if container_flags.host_lost(hc.error):\n'
     '                    _dead = self._dead_line(hc.host, hc.error)\n'
     '                    self._check_line(status, _dead, _dead)\n'
     '                    return\n'
     '                _failed = self.t("host_check_failed", host=hc.host.name,\n'
     '                                 error=human(hc.error, self.t))\n'
     '                self._check_line(None, _failed, _failed)\n',
     'test_check_status.py'),
    ("…'not checked' for an unreadable pin list (/check <name>)",
     'app/telegram_bot.py',
     '                self._check_line(status,\n'
     '                                 self.t("check_host_pins", host=name), None)\n'
     '                return\n'
     '            if updates:\n'
     '                found = True\n'
     '                self._check_line(status, self._check_found(name, updates),\n'
     '                                 None)\n'
     '                self.notify_updates(updates)\n'
     '            else:\n',
     '                return\n'
     '            if updates:\n'
     '                found = True\n'
     '                self._check_line(status, self._check_found(name, updates),\n'
     '                                 None)\n'
     '                self.notify_updates(updates)\n'
     '            else:\n',
     'test_check_status.py'),
    ('…a host with updates is a line in the status (/check <name>)',
     'app/telegram_bot.py',
     '                self._check_line(status, self._check_found(name, updates),\n'
     '                                 None)\n'
     '                self.notify_updates(updates)\n'
     '            else:\n',
     '                self.notify_updates(updates)\n'
     '            else:\n',
     'test_check_status.py'),
    ('…an up-to-date host is a line in the status (/check <name>)',
     'app/telegram_bot.py',
     '                # closing line (`_close_check`).\n'
     '                self._held_line(status, held,\n',
     '                # closing line (`_close_check`).\n'
     '                if False: self._held_line(status, held,\n',
     'test_check_status.py'),
    ("the check's status in German",
     'app/lang/de.json',
     '  "check_progress": "🔍 Prüfe auf Updates · {done}/{total}",\n',
     '  "check_progress": "🔍 Checking for updates · {done}/{total}",\n',
     'test_check_status.py'),
    ('…and with no status to edit, its own message keeps the hint after a blank line',
     'app/telegram_bot.py',
     '                        _dead + ("\\n\\n" + hc.hint if hc.hint else ""))\n',
     '                        _dead)\n',
     'test_check_status.py'),
    # C1: a cleanup met by an update waits for it in the engine's
    # cleanup queue, then for its gate — every container that ran before
    # the updates runs cleanly again — and only then prunes, holding
    # every host. Each mutation applied by hand in a copy, red without a
    # traceback (scratchpad c1/runmut.py, entries.py).
    ("a cleanup met by an update is queued in place of the per-host 'skipped'",
     'app/container_flags.py',
     '    if busy and queue is not None:\n',
     '    if False:\n',
     'test_cleanup_queue.py'),
    ("Telegram /cleanup hands the walk the engine's cleanup queue",
     'app/telegram_bot.py',
     '            guarded_run=self.cleanup_guarded,\n'
     '            queue=lambda hs: self.engine.queue_cleanup(\n',
     '            guarded_run=self.cleanup_guarded,\n'
     '            queue=lambda hs: None and self.engine.queue_cleanup(\n',
     'test_telegram_dispatch_matrix.py'),
    ("Discord /cleanup hands the walk the engine's cleanup queue",
     'app/discord_bot.py',
     '            queue=lambda hs: self.engine.queue_cleanup(\n'
     '                hs, checker_for=self._checker_for,\n',
     '            queue=lambda hs: None and self.engine.queue_cleanup(\n'
     '                hs, checker_for=self._checker_for,\n',
     'test_discord_bot.py'),
    ('…and its result comes to the channel it was asked in',
     'app/discord_bot.py',
     '            self.rest.create_message(channel, self._clip(prefix + body))\n',
     '            pass\n',
     'test_discord_bot.py'),
    ("the Web cleanup button hands the walk the engine's cleanup queue",
     'app/web_ui.py',
     '                    queue=lambda hs: bot.engine.queue_cleanup(\n',
     '                    queue=lambda hs: None and bot.engine.queue_cleanup(\n',
     'test_web_cleanup_hosts.py'),
    ('…and its result lands on the page once it ran',
     'app/web_ui.py',
     '                        deliver=lambda o: self._cleanup_said(o, run, True),\n',
     '                        deliver=lambda o: None,\n',
     'test_web_cleanup_hosts.py'),
    ('…and the page says it is queued while it waits',
     'app/web_ui.py',
     '                if run["queued"]:\n'
     '                    text = t("web_cleanup_queued")\n',
     '                if False:\n'
     '                    text = t("web_cleanup_queued")\n',
     'test_web_cleanup_hosts.py'),
    ('the cleanup after automatic updates queues behind a running update',
     'app/scheduler.py',
     '        if engine is not None and hasattr(engine, "queue_cleanup"):\n'
     '            queued = engine.queue_cleanup(\n'
     '                [None], checker_for=lambda h: self.checker,\n'
     '                deliver=self._deliver_auto_cleanup,',
     '        if False:\n'
     '            queued = engine.queue_cleanup(\n'
     '                [None], checker_for=lambda h: self.checker,\n'
     '                deliver=self._deliver_auto_cleanup,',
     'test_cleanup_queue.py'),
    ('…and reports what it freed when it ran',
     'app/scheduler.py',
     '    if r.text:\n        return bool(r.ok)\n',
     '    if r.text:\n        return False\n',
     'test_cleanup_queue.py'),
    ("every release starts a waiting cleanup's gate",
     'app/update_engine.py',
     '            # still goes first.\n'
     '            _kick_waiting_cleanup(self)\n',
     '            # still goes first.\n'
     '            pass\n',
     'test_cleanup_queue.py'),
    ('a cleanup queued with nothing running starts by itself',
     'app/cleanup_queue.py',
     '    # this entry: nothing would start the gate then.\n'
     '    kick(engine)\n',
     '    # this entry: nothing would start the gate then.\n'
     '    pass\n',
     'test_cleanup_queue.py'),
    ("a waiting cleanup's gate does not start while updates are queued",
     'app/cleanup_queue.py',
     '        if has is not None and has():\n'
     '            return True\n',
     '        if False:\n'
     '            return True\n',
     'test_cleanup_queue.py'),
    ('a cleanup asked for while one waits joins it, never prunes past the gate',
     'app/update_engine.py',
     '        if getattr(engine, "_queued_cleanup", None) is not None:\n'
     '            return True\n'
     '        if getattr(engine, "_drain_holds", 0):\n',
     '        if getattr(engine, "_drain_holds", 0):\n',
     'test_cleanup_queue.py'),
    ('a cleanup asked for while updates are queued waits behind them',
     'app/update_engine.py',
     '        return bool(engine.has_queued_updates())\n',
     '        return False\n',
     'test_cleanup_queue.py'),
    ("…except the scheduled pass's own cleanups during its hold",
     'app/update_engine.py',
     '        if getattr(engine, "_drain_holds", 0):\n'
     '            return not _holds_drain_here(engine)\n',
     '',
     'test_scheduler_pass_queue.py'),
    ("a self-update's swap or a stop drops a waiting cleanup and says so",
     'app/update_engine.py',
     '        cleanup_queue.drop(self, "cleanup_queue_dropped_stopping"\n'
     '                           if key == "update_queue_dropped_stopping"\n'
     '                           else "cleanup_queue_dropped_selfupdate")\n',
     '        pass\n',
     'test_cleanup_queue.py'),
    ("…with the stop's words in a stop",
     'app/update_engine.py',
     '                           if key == "update_queue_dropped_stopping"\n',
     '                           if False\n',
     'test_cleanup_queue.py'),
    ('a stop while the gate watches ends the waiting cleanup, said',
     'app/cleanup_queue.py',
     '        if _being_stopped():\n'
     '            drop(engine, "cleanup_queue_dropped_stopping")\n',
     '        if False:\n'
     '            drop(engine, "cleanup_queue_dropped_stopping")\n',
     'test_cleanup_queue.py'),
    ('the gate: an unhealthy container is not clean',
     'app/cleanup_queue.py',
     '            if health == "unhealthy":\n',
     '            if False:\n',
     'test_cleanup_queue.py'),
    ('the gate: a healthcheck still starting is not clean',
     'app/cleanup_queue.py',
     '            if health == "starting":\n',
     '            if False:\n',
     'test_cleanup_queue.py'),
    ('the gate: a restart restarts the stability window',
     'app/cleanup_queue.py',
     '        if self.sig is not None and sig != self.sig:\n',
     '        if False:\n',
     'test_cleanup_queue.py'),
    ('the gate: a container not running is not clean',
     'app/cleanup_queue.py',
     '        if state != "running":\n',
     '        if False:\n',
     'test_cleanup_queue.py'),
    ('the gate: a container gone since it was listed is not clean',
     'app/cleanup_queue.py',
     '        if row is None:\n'
     '            self.why, self.since = "down", None\n'
     '            return\n',
     '        if row is None:\n'
     '            self.since = now if self.since is None else self.since\n'
     '            return\n',
     'test_cleanup_queue.py'),
    ('the gate honours trust-running as the update check does',
     'app/cleanup_queue.py',
     '        if not trusted:\n',
     '        if True:\n',
     'test_cleanup_queue.py'),
    ('the gate waits HEALTHCHECK_MAX_STARTING when that is longer',
     'app/cleanup_queue.py',
     '    return max(GATE_SECONDS, mx)\n',
     '    return GATE_SECONDS\n',
     'test_cleanup_queue.py'),
    ('the gate wants the whole stability window',
     'app/cleanup_queue.py',
     '        return self.since is not None and now - self.since >= stable\n',
     '        return self.since is not None\n',
     'test_cleanup_queue.py'),
    ('the gate gives up only after its time',
     'app/cleanup_queue.py',
     '        if now - start >= limit and (bad or unread):\n',
     '        if now - start >= 0 and (bad or unread):\n',
     'test_cleanup_queue.py'),
    ('the gate steps aside for an update asked for while it waits',
     'app/cleanup_queue.py',
     '            if blocked(engine):\n'
     '                # An update goes first;',
     '            if False:\n'
     '                # An update goes first;',
     'test_cleanup_queue.py'),
    ('the queued cleanup prunes holding every host',
     'app/cleanup_queue.py',
     '            if engine.claim_update():\n',
     '            if engine.claim_update(hosts=["local"]):\n',
     'test_cleanup_queue.py'),
    ('each asker hears about the hosts it asked for',
     'app/cleanup_queue.py',
     '                     if everyone or _host_name(r.host) in names)\n',
     '                     if True)\n',
     'test_cleanup_queue.py'),
    ('a channel asking twice is told once, for both',
     'app/cleanup_queue.py',
     '        if old is not None:\n'
     '            names |= old[1]\n',
     '        if False:\n'
     '            names |= old[1]\n',
     'test_cleanup_queue.py'),
    ('a host that does not answer at the gate is left out',
     'app/cleanup_queue.py',
     '                go = [n for n in entry.hosts if n not in down]\n',
     '                go = list(entry.hosts)\n',
     'test_cleanup_queue.py'),
    ('…and named',
     'app/cleanup_queue.py',
     '                            for n in entry.hosts if n in down]\n',
     '                            for n in entry.hosts if False]\n',
     'test_cleanup_queue.py'),
    ('what updates when the cleanup is queued is watched',
     'app/cleanup_queue.py',
     '        entry.touched.update(getattr(engine, "_updating", None) or ())\n',
     '        pass\n',
     'test_cleanup_queue.py'),
    ('…and what an update starts on afterwards',
     'app/update_engine.py',
     '            cleanup_queue.touch(self, key)\n',
     '            pass\n',
     'test_cleanup_queue.py'),
    ('…and the gate looks at them',
     'app/cleanup_queue.py',
     '    names = set(names) | {split_host_key(k)[1] for k in entry.touched\n'
     '                          if split_host_key(k)[0] == n}\n',
     '    names = set(names)\n',
     'test_cleanup_queue.py'),
    ('what ran when the cleanup was queued is what the gate watches',
     'app/cleanup_queue.py',
     '            got = _running(_backend(entry, n))\n',
     '            got = None\n',
     'test_cleanup_queue.py'),
    ('the not-clean message names each container and why',
     'app/cleanup_queue.py',
     '    parts = [t(f"cleanup_gate_{tracks[k].reason()}", name=_label(engine, k))\n',
     '    parts = [t("cleanup_gate_down", name="?")\n',
     'test_cleanup_queue.py'),
    # C1 review: three holes the review measured, each red on a8adfca
    # in the new checks of test_cleanup_queue.py (sections 11-13), each
    # mutation applied by hand in a copy, red without a traceback
    # (scratchpad c1fix/runmut.py).
    ('a cleanup queued while the queued one prunes or tells runs after it',
     'app/cleanup_queue.py',
     '            pass\n        kick(engine)\n',
     '            pass\n',
     'test_cleanup_queue.py'),
    ("…because the gate's thread steps down before that kick",
     'app/cleanup_queue.py',
     '                    engine._cleanup_thread = None\n'
     '        except Exception:',
     '                    pass\n'
     '        except Exception:',
     'test_cleanup_queue.py'),
    ('an update that came and went during the gate\'s look starts it over',
     'app/cleanup_queue.py',
     '                if gen is not None and _claims(engine) > gen + 1:\n',
     '                if False:\n',
     'test_cleanup_queue.py'),
    ('…the lock counts a claim taken whole',
     'app/update_engine.py',
     '                self._whole = True\n'
     '                self.claims += 1\n',
     '                self._whole = True\n',
     'test_cleanup_queue.py'),
    ('…and a claim by host',
     'app/update_engine.py',
     '            self._hosts |= names\n'
     '            self.claims += 1\n',
     '            self._hosts |= names\n',
     'test_cleanup_queue.py'),
    ('a gate whose every look failed says the state could not be read, '
     'not an empty list',
     'app/cleanup_queue.py',
     '            bad, down, unread = [], set(), set(entry.hosts)\n',
     '            bad, down, unread = [], set(), set()\n',
     'test_cleanup_queue.py'),
    # C1, second review: lock releases that go around release_update, and
    # the scheduled cleanup's message when it does not run. Each red on
    # c97e3b5 in sections 14-15 of test_cleanup_queue.py, each mutation
    # applied by hand in a copy, red without a traceback (scratchpad
    # c1rev2/runmut.py).
    ("a direct self-update's hand-back starts a cleanup queued during it",
     'app/selfupdate.py',
     '            if kick_cleanup is not None:\n'
     '                kick_cleanup()\n',
     '            if kick_cleanup is not None:\n'
     '                pass\n',
     'test_cleanup_queue.py'),
    ('a queue emptied without a release starts the waiting cleanup',
     'app/update_engine.py',
     '        if taken and not keep:\n'
     '            _kick_waiting_cleanup(self)\n',
     '        if taken and not keep:\n'
     '            pass\n',
     'test_cleanup_queue.py'),
    ('a sweep starts a waiting cleanup no release kicked',
     'app/update_engine.py',
     '        """\n        _kick_waiting_cleanup(self)\n'
     '        try:\n            if not self.has_queued_updates():\n',
     '        """\n        pass\n'
     '        try:\n            if not self.has_queued_updates():\n',
     'test_cleanup_queue.py'),
    ('the queued automatic cleanup tells when its gate fails',
     'app/scheduler.py',
     '    return r.key != "cleanup_error"\n',
     '    return False\n',
     'test_cleanup_queue.py'),
    # C1 Nachtrag (followup, 28.11.): the third review's must-fix and my
    # decisions on the rest. Each red on e447323 in sections 13, 16, 17
    # and 19 of test_cleanup_queue.py, each mutation applied by hand in
    # a copy, red without a traceback (scratchpad followup/runmut.py).
    ("a scheduled pass's hold keeps a waiting cleanup's gate back",
     'app/cleanup_queue.py',
     '        if getattr(engine, "_drain_holds", 0):\n'
     '            return True\n',
     '        if False:\n'
     '            return True\n',
     'test_cleanup_queue.py'),
    ('…and the end of the hold starts it',
     'app/update_engine.py',
     '        # loop early do too, and neither sweeps.\n'
     '        _kick_waiting_cleanup(self)\n',
     '        # loop early do too, and neither sweeps.\n'
     '        pass\n',
     'test_cleanup_queue.py'),
    ("a host whose look breaks is not clean, it is unreadable",
     'app/cleanup_queue.py',
     '            unread.add(n)\n',
     '            pass\n',
     'test_cleanup_queue.py'),
    ('…and keeps the gate from pruning',
     'app/cleanup_queue.py',
     '        if not bad and not unread and now - start >= stable:\n',
     '        if not bad and now - start >= stable:\n',
     'test_cleanup_queue.py'),
    ('…and is named, with its host, when the time is up',
     'app/cleanup_queue.py',
     '            if unread:\n'
     '                # The containers\' state could not be read',
     '            if False:\n'
     '                # The containers\' state could not be read',
     'test_cleanup_queue.py'),
    ('a gate clean at its end that loses the claim names nothing',
     'app/cleanup_queue.py',
     '        if now - start >= limit and (bad or unread):\n',
     '        if now - start >= limit:\n',
     'test_cleanup_queue.py'),
    ('a queued automatic cleanup whose prune breaks stays in the log',
     'app/scheduler.py',
     '    return r.key != "cleanup_error"\n',
     '    return True\n',
     'test_cleanup_queue.py'),
    ('the disk-warning cleanup met by an update is queued',
     'app/scheduler.py',
     '                self._queue_disk_cleanup(cmsg)\n',
     '                print(f"Disk auto cleanup skipped: {cmsg}")\n',
     'test_cleanup_queue.py'),
    ('…and announces what it came to',
     'app/scheduler.py',
     '            self._announce_disk_cleanup(text)\n',
     '            pass\n',
     'test_cleanup_queue.py'),
    ('…except a prune that broke, which stays in the log',
     'app/scheduler.py',
     '            if not r.text and r.key == "cleanup_error":\n',
     '            if False:\n',
     'test_cleanup_queue.py'),
    # C1, fourth review (28.11.): both red on 77fe105 in sections 13 and
    # 16 of test_cleanup_queue.py; each mutation applied by hand in a
    # copy, red without a traceback.
    ("a pass that begins during the gate's last look keeps it from "
     "pruning",
     'app/cleanup_queue.py',
     '                if _ahead(engine):\n',
     '                if False:\n',
     'test_cleanup_queue.py'),
    ("a claim between two of the gate's looks starts it over",
     'app/cleanup_queue.py',
     '        if gen is not None and last is not None and gen != last:\n',
     '        if False:\n',
     'test_cleanup_queue.py'),
    # S1: sign-in and credentials. Each mutation applied by hand in a
    # copy of the tree; the named procedure goes red without a traceback.
    ('a POST body over the cap is refused before it is read',
     'app/web_ui.py',
     '            if self._body_refused():\n'
     '                return\n',
     '            if False:\n'
     '                return\n',
     'test_web_body_cap.py'),
    ('…and /login has a smaller cap of its own',
     'app/web_ui.py',
     '                   MAX_LOGIN_BYTES if path == "/login" else MAX_POST_BYTES)\n',
     '                   MAX_POST_BYTES if path == "/login" else MAX_POST_BYTES)\n',
     'test_web_body_cap.py'),
    ('a Content-Length that is not a number is a 400, unread',
     'app/web_ui.py',
     '            if raw.isascii() and raw.isdigit():\n',
     '            if raw.lstrip("-").isdigit():\n',
     'test_web_body_cap.py'),
    ('the backup import keeps its own, larger cap',
     'app/web_ui.py',
     '            cap = (None if path == "/api/backup_import" else\n',
     '            cap = (None if path == "/api/backup_importx" else\n',
     'test_web_body_cap.py'),
    ('an address that failed too often waits on the login form',
     'app/web_ui.py',
     '            if wait:\n'
     '                return _answer(429, self._paused_text(wait), wait)\n',
     '            if False:\n'
     '                return _answer(429, self._paused_text(wait), wait)\n',
     'test_web_signin_guard.py'),
    ('…and on Basic Auth',
     'app/web_ui.py',
     '            if wait:\n'
     '                self._auth_paused = wait\n'
     '                return False\n',
     '            if False:\n'
     '                self._auth_paused = wait\n'
     '                return False\n',
     'test_web_signin_guard.py'),
    ('…answered 429 there, without summoning the password box',
     'app/web_ui.py',
     '            wait = getattr(self, "_auth_paused", 0)\n'
     '            if wait:\n'
     '                return self._send_paused(wait)\n',
     '            wait = getattr(self, "_auth_paused", 0)\n'
     '            if False:\n'
     '                return self._send_paused(wait)\n',
     'test_web_signin_guard.py'),
    ('a malformed Basic Auth header is a failure that decides its try',
     'app/web_ui.py',
     '            except Exception:\n'
     '                user, pw = "", None\n',
     '            except Exception:\n'
     '                return False\n',
     'test_web_signin_guard.py'),
    ('a plaintext password is compared as UTF-8 bytes',
     'app/webauth.py',
     '        return hmac.compare_digest(utf8_bytes(password), utf8_bytes(stored))\n',
     '        return hmac.compare_digest(str(password), str(stored))\n',
     'test_web_signin_bytes.py'),
    ('…and the username too',
     'app/webauth.py',
     '    return hmac.compare_digest(utf8_bytes(str(submitted or "").strip()),\n'
     '                               utf8_bytes(want))\n',
     '    return hmac.compare_digest(str(submitted or "").strip(), want)\n',
     'test_web_signin_bytes.py'),
    ('…and a lone surrogate is encoded, not an error',
     'app/webauth.py',
     '    return str(value).encode("utf-8", "surrogatepass")\n',
     '    return str(value).encode("utf-8")\n',
     'test_web_signin_bytes.py'),
    ('a wrong Basic Auth password counts as a failed sign-in',
     'app/web_ui.py',
     '            self._signin_failed(key, user, quiet=True)\n'
     '            return False\n',
     '            return False\n',
     'test_web_signin_guard.py'),
    ('…without an audit entry for every one of them',
     'app/web_ui.py',
     '            self._signin_failed(key, user, quiet=True)\n',
     '            self._signin_failed(key, user, quiet=False)\n',
     'test_web_signin_guard.py'),
    ('a successful form sign-in forgets the failures before it',
     'app/web_ui.py',
     '            self.signin_guard.succeeded(key)\n'
     '            token = store.create(user) if store is not None else ""\n',
     '            token = store.create(user) if store is not None else ""\n',
     'test_web_signin_guard.py'),
    ('…a right Basic Auth request does not',
     'app/web_ui.py',
     "                # wipe everybody's count. An hour without a failure does.\n"
     '                return True\n',
     "                # wipe everybody's count. An hour without a failure does.\n"
     '                self.signin_guard.succeeded(key)\n'
     '                return True\n',
     'test_web_signin_guard.py'),
    ('each sign-in pause is twice the one before',
     'app/webauth.py',
     '                pause = min(self.max_pause, self.first_pause * (2 ** over))\n',
     '                pause = min(self.max_pause, self.first_pause)\n',
     'test_web_signin_guard.py'),
    ('…counted per pause, not per failure',
     'app/webauth.py',
     '                entry[3] += 1\n',
     '',
     'test_web_signin_guard.py'),
    ('after a sign-in pause the count starts again',
     'app/webauth.py',
     '        if entry[2] and entry[2] <= now:\n'
     '            entry[0] = 0\n',
     '        if False:\n'
     '            entry[0] = 0\n',
     'test_web_signin_guard.py'),
    ('…and a failure decided during a pause neither counts nor lengthens it',
     'app/webauth.py',
     '            if entry is not None and entry[2] > now:\n'
     '                return 0\n',
     '            if False:\n'
     '                return 0\n',
     'test_web_signin_guard.py'),
    ('…up to 15 minutes',
     'app/webauth.py',
     '                pause = min(self.max_pause, self.first_pause * (2 ** over))\n',
     '                pause = self.first_pause * (2 ** over)\n',
     'test_web_signin_guard.py'),
    ('an hour without a failure forgets an address',
     'app/webauth.py',
     '                 forget=3600, limit=4096):\n',
     '                 forget=360000, limit=4096):\n',
     'test_web_signin_guard.py'),
    ('an IPv6 address counts by its /64',
     'app/web_ui.py',
     '                return str(ipaddress.ip_network(f"{addr}/64", strict=False))\n',
     '                return addr\n',
     'test_web_signin_guard.py'),
    ('the record of failed sign-ins is bounded',
     'app/webauth.py',
     '            if len(self._seen) > self.limit:\n'
     '                self._trim_locked(now)\n',
     '            if False:\n'
     '                self._trim_locked(now)\n',
     'test_web_signin_guard.py'),
    ('a try in flight counts against the free ones',
     'app/webauth.py',
     '                if busy < max(1, self.free - failures):\n',
     '                if True:\n',
     'test_web_signin_guard.py'),
    ('…and with four failures behind it only one try at a time is open',
     'app/webauth.py',
     '                if busy < max(1, self.free - failures):\n',
     '                if busy < max(self.free, self.free - failures):\n',
     'test_web_signin_guard.py'),
    ('…a request beyond them waits its turn instead of being refused',
     'app/webauth.py',
     '                self._turn.wait(left)\n',
     '                return 1\n',
     'test_web_signin_guard.py'),
    ('…a decided try gives its slot back',
     'app/webauth.py',
     '        if busy > 1:\n'
     '            self._busy[key] = busy - 1\n',
     '        if busy > 1:\n'
     '            self._busy[key] = busy\n',
     'test_web_signin_guard.py'),
    ('…a right Basic Auth request too',
     'app/web_ui.py',
     '                self.signin_guard.release(key)\n'
     '                # Not `succeeded()`',
     '                # Not `succeeded()`',
     'test_web_signin_guard.py'),
    ('…and a check that raises too',
     'app/web_ui.py',
     '            except BaseException:\n'
     '                self.signin_guard.release(key)\n'
     '                raise\n',
     '            except BaseException:\n'
     '                raise\n',
     'test_web_signin_guard.py'),
    ('the login page says a paused address has to wait',
     'app/web_ui.py',
     '            wait = self.signin_guard.wait(self._client_key())\n',
     '            wait = 0\n',
     'test_web_signin_guard.py'),
    ('a failed sign-in waits before it is answered, Basic Auth too',
     'app/web_ui.py',
     '            time.sleep(FAILED_SIGNIN_DELAY)\n',
     '            time.sleep(0)\n',
     'test_web_signin_guard.py'),
    ('the start of a sign-in pause is a line in the log',
     'app/web_ui.py',
     '            if pause:\n'
     '                print(f"Web UI: repeated failed sign-ins from {key}; "\n',
     '            if False:\n'
     '                print(f"Web UI: repeated failed sign-ins from {key}; "\n',
     'test_web_signin_guard.py'),
    ('…and an audit entry with the address',
     'app/web_ui.py',
     '                    if pause:\n'
     '                        audit.record("web", user or "?", "/login", "paused",\n',
     '                    if False:\n'
     '                        audit.record("web", user or "?", "/login", "paused",\n',
     'test_web_signin_guard.py'),
    ('a failed form sign-in is audited with its address',
     'app/web_ui.py',
     '                        audit.record("web", user or "?", "/login", "failed",\n'
     '                                     {"from": key})\n',
     '                        audit.record("web", user or "?", "/login", "failed",\n'
     '                                     {})\n',
     'test_web_signin_guard.py'),
    ('the pause is explained in the configured language',
     'app/web_ui.py',
     '            t = _web_translator(config.language)\n'
     '            return t("web_login_paused"',
     '            t = _web_translator("en")\n'
     '            return t("web_login_paused"',
     'test_web_signin_guard.py'),
    ('an action through a session is audited under its name',
     'app/web_ui.py',
     '            user = self._session_user()\n'
     '            if user:\n'
     '                return user, "web"\n',
     '            user = self._session_user()\n'
     '            if False:\n'
     '                return user, "web"\n',
     'test_web_signin_guard.py'),
    ('…in the Web action matrix too',
     'app/web_ui.py',
     '            user = self._session_user()\n'
     '            if user:\n'
     '                return user, "web"\n',
     '            user = self._session_user()\n'
     '            if False:\n'
     '                return user, "web"\n',
     'test_web_action_matrix.py'),
    ('a new password or username without the current password is refused',
     'app/web_ui.py',
     '                if refusal:\n'
     '                    errors.append(refusal)\n',
     '                if False:\n'
     '                    errors.append(refusal)\n',
     'test_web_credentials_change.py'),
    ('…and in the Web action matrix',
     'app/web_ui.py',
     '                if refusal:\n'
     '                    errors.append(refusal)\n',
     '                if False:\n'
     '                    errors.append(refusal)\n',
     'test_web_action_matrix.py'),
    ('…and the current password has to verify',
     'app/web_ui.py',
     '                    key, lambda: webauth.verify(given, stored)):\n',
     '                    key, lambda: True):\n',
     'test_web_credentials_change.py'),
    ('…for a different username too',
     'app/web_ui.py',
     '            renames = (name is not None and name[0].strip()\n',
     '            renames = (False and name[0].strip()\n',
     'test_web_credentials_change.py'),
    ('a wrong current password counts as a failed sign-in',
     'app/web_ui.py',
     '            if given:\n'
     '                self._signin_failed(key, self._audit_actor()[0])\n',
     '            if False:\n'
     '                self._signin_failed(key, self._audit_actor()[0])\n',
     'test_web_credentials_change.py'),
    ('…and a paused address is not asked at all',
     'app/web_ui.py',
     '            if wait:\n'
     '                return self._paused_text(wait)\n',
     '            if False:\n'
     '                return self._paused_text(wait)\n',
     'test_web_credentials_change.py'),
    ('without a password set, the first one needs no old one',
     'app/web_ui.py',
     '            stored = getattr(config, "web_password", "") or ""\n'
     '            if not stored:\n'
     '                return ""\n',
     '            stored = getattr(config, "web_password", "") or ""\n'
     '            if False:\n'
     '                return ""\n',
     'test_web_credentials_change.py'),
    ('after setup, the wizard does not change password or username',
     'app/web_ui.py',
     '                if (getattr(config, "web_setup_done", False)\n'
     '                        and (getattr(config, "web_password", "") or "")):\n'
     '                    _name = params.get("web_username")\n',
     '                if (False\n'
     '                        and (getattr(config, "web_password", "") or "")):\n'
     '                    _name = params.get("web_username")\n',
     'test_web_credentials_change.py'),
    ('Settings shows the current-password field while a password is set',
     'app/web_ui.py',
     '            if getattr(config, "web_password", "") or "":\n'
     '                _current_pw = (\n',
     '            if False:\n'
     '                _current_pw = (\n',
     'test_web_credentials_change.py'),
    ('the start says so when the Web UI has no password',
     'app/web_ui.py',
     '    if getattr(config, "web_password", "") or "":\n'
     '        return []\n',
     '    if True:\n'
     '        return []\n',
     'test_open_access_warning.py'),
    ('the start says so when a Telegram group may command the bot',
     'app/main.py',
     '    if not str(config.chat_id).strip().startswith("-"):\n'
     '        return ""\n',
     '    if False:\n'
     '        return ""\n',
     'test_open_access_warning.py'),
    ('…not when TELEGRAM_ALLOWED_USERS names who may',
     'app/main.py',
     '    if allow_list(getattr(config, "telegram_allowed_users", []))[0] is not None:\n'
     '        return ""\n',
     '    if False:\n'
     '        return ""\n',
     'test_open_access_warning.py'),
    ('…and main.py prints it',
     'app/main.py',
     '    if _tg_open:\n'
     '        print(_tg_open)\n',
     '    if _tg_open:\n'
     '        pass\n',
     'test_open_access_warning.py'),
    ('the sign-in pause speaks every language',
     'app/lang/ja.json',
     '  "web_login_paused": ',
     '  "web_login_pausedx": ',
     'test_lang_parity.py'),
    ('…and so does the current-password refusal',
     'app/lang/ar.json',
     '  "web_password_current_wrong": ',
     '  "web_password_current_wrongx": ',
     'test_lang_parity.py'),
    ('the wizard\'s "no password" tick opens the Web UI instead of locking it',
     'app/web_ui.py',
     '                    config.web_auth_disabled = True\n',
     '                    pass\n',
     'test_wizard_no_password.py'),

    ('…the lock stays out of the way of that choice',
     'app/web_ui.py',
     '    if open_by_choice(config):\n'
     '        return False\n',
     '    if False:\n'
     '        return False\n',
     'test_wizard_no_password.py'),

    ('…only a stored true counts as the choice',
     'app/web_ui.py',
     '            and getattr(config, "web_auth_disabled", False) is True)\n',
     '            and bool(getattr(config, "web_auth_disabled", False)))\n',
     'test_wizard_no_password.py'),

    ('…and a password beats it',
     'app/web_ui.py',
     '    return (not (getattr(config, "web_password", "") or "")\n'
     '            and getattr(config, "web_auth_disabled", False)',
     '    return (True\n'
     '            and getattr(config, "web_auth_disabled", False)',
     'test_wizard_no_password.py'),

    ('…the tick is written to settings.json',
     'app/config.py',
     '        if getattr(self, "web_auth_disabled", False) is True:\n'
     '            data["web_auth_disabled"] = True\n',
     '        if False:\n'
     '            data["web_auth_disabled"] = True\n',
     'test_wizard_no_password.py'),

    ('…and read back after a restart',
     'app/config.py',
     '        self.web_auth_disabled = saved.get("web_auth_disabled") is True\n',
     '        self.web_auth_disabled = False\n',
     'test_wizard_no_password.py'),

    ('…the start says once that the Web UI is open without a password',
     'app/web_ui.py',
     '    if open_by_choice(config):\n'
     '        return ["Web UI is open without a password, as chosen in the "\n',
     '    if False:\n'
     '        return ["Web UI is open without a password, as chosen in the "\n',
     'test_wizard_no_password.py'),

    ('no backup restore can carry the open state in',
     'app/config.py',
     '    "web_setup_done", "ui_mode", "status_view",\n',
     '    "web_setup_done", "web_auth_disabled", "ui_mode", "status_view",\n',
     'test_wizard_no_password.py'),

    ('a password set in the wizard or under Settings ends the open state',
     'app/config.py',
     '        if getattr(self, "web_password", "") or "":\n'
     '            self.web_auth_disabled = False\n'
     '        base = getattr(self, "_boot_state", None)\n',
     '        if False:\n'
     '            self.web_auth_disabled = False\n'
     '        base = getattr(self, "_boot_state", None)\n',
     'test_wizard_no_password.py'),

    ('…and WEB_PASSWORD in the environment ends it too',
     'app/config.py',
     '        if not (getattr(self, "web_password", "") or ""):\n'
     '            return\n'
     '        self.web_auth_disabled = False\n'
     '        from container_store import atomic_write_json\n',
     '        if True:\n'
     '            return\n'
     '        self.web_auth_disabled = False\n'
     '        from container_store import atomic_write_json\n',
     'test_wizard_no_password.py'),

    ('…on the disk as well, so removing the variable later locks',
     'app/config.py',
     '            atomic_write_json(self.settings_file,\n'
     '                              {k: v for k, v in saved.items()\n'
     '                               if k != "web_auth_disabled"}, indent=2)\n',
     '            pass\n',
     'test_wizard_no_password.py'),

    ('…leaving the rest of settings.json as it was',
     'app/config.py',
     '                              {k: v for k, v in saved.items()\n'
     '                               if k != "web_auth_disabled"}, indent=2)\n',
     '                              {}, indent=2)\n',
     'test_wizard_no_password.py'),

    ('moving an instance open by choice through the Web import keeps it open',
     'app/backup.py',
     '                             open_choice and bundle["settings"].get(\n',
     '                             False and bundle["settings"].get(\n',
     'test_wizard_no_password.py'),

    ('…the Web import is the one that asks for it',
     'app/web_ui.py',
     '                    open_choice=open_right_now(config), t=t)\n',
     '                    open_choice=False, t=t)\n',
     'test_wizard_no_password.py'),

    ('…the chats\' /restore do not bring it along',
     'app/backup.py',
     'def restore(bundle, config, store, persistent_keys, open_choice=False,\n',
     'def restore(bundle, config, store, persistent_keys, open_choice=True,\n',
     'test_wizard_no_password.py'),

    ('…only onto an instance that is open right now, not a locked one',
     'app/web_ui.py',
     '            and not locked_without_password(config))\n',
     '            )\n',
     'test_wizard_no_password.py'),

    ('…and not onto one with a password',
     'app/web_ui.py',
     '    return (not (getattr(config, "web_password", "") or "")\n'
     '            and not locked_without_password(config))\n',
     '    return (True\n'
     '            and not locked_without_password(config))\n',
     'test_wizard_no_password.py'),

    # S2: a first run is claimed with the setup code from the start log.
    ('a first run asks for the setup code',
     'app/web_ui.py',
     '    return open_right_now(config) and not open_by_choice(config)\n',
     '    return False\n',
     'test_setup_code.py'),
    ('…and only a first run: a password or the tick needs none',
     'app/web_ui.py',
     '            if not needs_setup_code(config):\n'
     '                return False\n'
     '            reason, wait = self._setup_code_refusal(self._setup_code_given())\n',
     '            if False:\n'
     '                return False\n'
     '            reason, wait = self._setup_code_refusal(self._setup_code_given())\n',
     'test_setup_code_gate.py'),
    ('a wrong setup code is refused',
     'app/web_ui.py',
     '    return hmac.compare_digest(got.encode("utf-8").upper(), want)\n',
     '    return True\n',
     'test_setup_code.py'),
    ('…and the case of the code does not matter',
     'app/web_ui.py',
     '    return hmac.compare_digest(got.encode("utf-8").upper(), want)\n',
     '    return hmac.compare_digest(got.encode("utf-8"), want)\n',
     'test_setup_code.py'),
    ('…but only ASCII letters are folded for it',
     'app/web_ui.py',
     '    return hmac.compare_digest(got.encode("utf-8").upper(), want)\n',
     '    return hmac.compare_digest(got.upper().encode("utf-8"), want)\n',
     'test_setup_code.py'),
    ('every start has a setup code of its own',
     'app/web_ui.py',
     '            raw = "".join(secrets.choice(_SETUP_ALPHABET) for _ in range(8))\n',
     '            raw = "ABCDEFGH"\n',
     'test_setup_code.py'),
    # S2 Nachtrag: one check in front of the POST dispatch, for every
    # route, instead of one per key.
    ('a first run changes nothing without the setup code, whatever the route',
     'app/web_ui.py',
     '            if self._setup_code_gate(path):\n'
     '                return\n',
     '            if False:\n'
     '                return\n',
     'test_setup_code_gate.py'),
    ('…the wizard among them',
     'app/web_ui.py',
     '            if self._setup_code_gate(path):\n'
     '                return\n',
     '            if path != "/api/wizard" and self._setup_code_gate(path):\n'
     '                return\n',
     'test_setup_code.py'),
    ('…and the code a form brings is read from its body',
     'app/web_ui.py',
     '                    .get("setup_code") or [""])[0]\n',
     '                    .get("setup_kode") or [""])[0]\n',
     'test_setup_code_gate.py'),
    ('…which the handler still gets to read',
     'app/web_ui.py',
     '            self.rfile = _ReplayedBody(body, self.rfile)\n'
     '            return (parse_qs(',
     '            return (parse_qs(',
     'test_setup_code.py'),
    ('…also from a body without a content type',
     'app/web_ui.py',
     '            if ctype and "application/x-www-form-urlencoded" not in ctype:\n',
     '            if "application/x-www-form-urlencoded" not in ctype:\n',
     'test_setup_password.py'),
    ('…and the import\'s code comes as a header',
     'app/web_ui.py',
     '            given = self.headers.get("X-Setup-Code", "") or ""\n',
     '            given = ""\n',
     'test_setup_code.py'),
    ('…a page\'s fetch is refused with JSON, not a redirect',
     'app/web_ui.py',
     '                    and mode in ("", "navigate")\n',
     '                    and True\n',
     'test_setup_code_gate.py'),
    ('…and that refusal is a 403',
     'app/web_ui.py',
     '                payload = json.dumps({"ok": False, "error": reason}).encode()\n'
     '                self.send_response(403)\n',
     '                payload = json.dumps({"ok": False, "error": reason}).encode()\n'
     '                self.send_response(200)\n',
     'test_setup_code_gate.py'),
    ('…Settings and Connections get their own page back with the reason',
     'app/web_ui.py',
     '            if form and path in ("/settings", "/connections"):\n',
     '            if False and path in ("/settings", "/connections"):\n',
     'test_setup_code.py'),
    ('…and the wizard says when it is a pause, not a wrong code',
     'app/web_ui.py',
     '                    max(1, -(-int(wait) // 60)) if wait else 0))\n',
     '                    0 if wait else 0))\n',
     'test_setup_code.py'),
    # Since S4 the GET starts no check at all (the POST is one of the
    # gated routes); the mutation puts the old GET back.
    ('…and GET /api/check starts no check before the setup',
     'app/web_ui.py',
     '                # if it had.\n'
     '                self._send_post_only()\n',
     '                # if it had.\n'
     '                threading.Thread(target=self._api_check).start()\n'
     '                self._send_redirect("/")\n',
     'test_setup_code_gate.py'),
    ('the setup code is not written into the audit log',
     'app/audit.py',
     '                "setup_code",\n',
     '',
     'test_setup_code_gate.py'),
    ('…and says why it sent the person back',
     'app/web_ui.py',
     '                              if int(_code_q) else t("web_setup_code_wrong"))\n',
     '                              if int(_code_q) else "")\n',
     'test_setup_code.py'),
    ('a wrong setup code counts as a failed sign-in',
     'app/web_ui.py',
     '            if given:\n'
     '                self._signin_failed(key, "setup code")\n',
     '            if given:\n'
     '                pass\n',
     'test_setup_code.py'),
    ('…an empty one does not',
     'app/web_ui.py',
     '            if given:\n'
     '                self._signin_failed(key, "setup code")\n',
     '            if True:\n'
     '                self._signin_failed(key, "setup code")\n',
     'test_setup_code.py'),
    ('…in a pause even the right setup code waits',
     'app/web_ui.py',
     '            if wait:\n'
     '                return self._paused_text(wait), wait\n',
     '            if False:\n'
     '                return self._paused_text(wait), wait\n',
     'test_setup_code.py'),
    ('…and the right one clears the count',
     'app/web_ui.py',
     '                    key, lambda: setup_code_matches(config, given)):\n'
     '                self.signin_guard.succeeded(key)\n',
     '                    key, lambda: setup_code_matches(config, given)):\n'
     '                self.signin_guard.release(key)\n',
     'test_setup_code.py'),
    ('the start prints the setup code',
     'app/web_ui.py',
     '    if needs_setup_code(config):\n'
     '        # The one place the code is shown; the wizard asks for it\n',
     '    if False:\n'
     '        # The one place the code is shown; the wizard asks for it\n',
     'test_setup_code.py'),
    ('the wizard has a field for the setup code',
     'app/web_ui.py',
     '            if needs_setup_code(config):\n'
     '                code_field = (\n',
     '            if False:\n'
     '                code_field = (\n',
     'test_setup_code.py'),
    ('…and Settings too',
     'app/web_ui.py',
     '            elif needs_setup_code(config):\n',
     '            elif False:\n',
     'test_setup_code.py'),
    ('a start that is open by choice prints no setup code',
     'app/web_ui.py',
     '                "host; set a password under Settings to close it."]\n',
     '                "host; set a password under Settings to close it. "\n'
     '                + setup_code(config)]\n',
     'test_setup_code.py'),
    ('the wizard\'s first step stops on an empty setup code',
     'app/web_ui.py',
     "        if (code && !code.value.trim()) {{ codeMsg.style.display = 'block'; code.focus(); return false; }}\n",
     "        if (false) {{ codeMsg.style.display = 'block'; code.focus(); return false; }}\n",
     'test_setup_code.py'),
    ('…and says why there',
     'app/web_ui.py',
     '                    f\'display:none">{_e(t("web_setup_code_wrong"))}</p>\\n\'\n',
     '                    f\'display:none"></p>\\n\'\n',
     'test_setup_code.py'),
    ('the browser adds the setup code field to a page\'s own requests',
     'app/static/app.js',
     "    if (code && code.value) headers['X-Setup-Code'] = code.value;\n",
     "    if (false) headers['X-Setup-Code'] = code.value;\n",
     'test_setup_code.py'),
    ('…the import among them',
     'app/static/app.js',
     "    var opts = { method: 'POST', body: fd, headers: dsSetupCode({}) };\n",
     "    var opts = { method: 'POST', body: fd, headers: {} };\n",
     'test_setup_code.py'),
    ('…and the channel test',
     'app/static/app.js',
     "        headers: dsSetupCode({'Content-Type': 'application/x-www-form-urlencoded'}),\n",
     "        headers: {'Content-Type': 'application/x-www-form-urlencoded'},\n",
     'test_setup_code.py'),
    ('…and with the code the bot\'s credentials are saved',
     'app/web_ui.py',
     '                if _discord_changed:\n'
     '                    (config.discord_bot_token, config.discord_app_id,\n',
     '                if False:\n'
     '                    (config.discord_bot_token, config.discord_app_id,\n',
     'test_setup_code.py'),
    ('…and a change to only who may command the bot is applied',
     'app/web_ui.py',
     '                    _users)\n'
     '                _discord_changed = _discord_before != _discord_after\n',
     '                    list(config.discord_allowed_users or []))\n'
     '                _discord_changed = _discord_before != _discord_after\n',
     'test_setup_code.py'),
    ('Connections has a field for the setup code',
     'app/web_ui.py',
     '            if needs_setup_code(config):\n'
     '                conn_code_row = (\n',
     '            if False:\n'
     '                conn_code_row = (\n',
     'test_setup_code.py'),
    ('…next to the page\'s one Save',
     'app/web_ui.py',
     '{conn_code_row}  <button type="submit" class="btn" form="conn-form">',
     '  <button type="submit" class="btn" form="conn-form">',
     'test_setup_code.py'),
    # S2 Nachtrag: no restore from a chat before the setup.
    ('Telegram offers no restore while the setup code is needed',
     'app/telegram_bot.py',
     '        if _waits_for_setup(self.config):\n'
     '            self.send_message(self.t("restore_needs_setup"))\n',
     '        if False:\n'
     '            self.send_message(self.t("restore_needs_setup"))\n',
     'test_setup_code_gate.py'),
    ('…and a confirm restores nothing then',
     'app/telegram_bot.py',
     '        if _waits_for_setup(self.config):\n'
     '            return self.t("restore_needs_setup"), False\n',
     '        if False:\n'
     '            return self.t("restore_needs_setup"), False\n',
     'test_setup_code_gate.py'),
    ('…while with the Web UI off nothing waits (Telegram)',
     'app/telegram_bot.py',
     '    if not getattr(config, "web_ui", False):\n'
     '        return False\n',
     '    if False:\n'
     '        return False\n',
     'test_setup_code_gate.py'),
    ('Discord refuses /restore while the setup code is needed',
     'app/discord_bot.py',
     '        if _waits_for_setup(self.config):\n'
     '            return self.t("restore_needs_setup")\n'
     '        if size > self.RESTORE_MAX_BYTES:\n',
     '        if False:\n'
     '            return self.t("restore_needs_setup")\n'
     '        if size > self.RESTORE_MAX_BYTES:\n',
     'test_setup_code_gate.py'),
    ('…and a confirmed one restores nothing then',
     'app/discord_bot.py',
     '        """Apply a confirmed bundle. Returns the reply."""\n'
     '        if _waits_for_setup(self.config):\n',
     '        """Apply a confirmed bundle. Returns the reply."""\n'
     '        if False:\n',
     'test_setup_code_gate.py'),
    ('…while with the Web UI off nothing waits (Discord)',
     'app/discord_bot.py',
     '    if not getattr(config, "web_ui", False):\n'
     '        return False\n',
     '    if False:\n'
     '        return False\n',
     'test_setup_code_gate.py'),
    ('…and the bots\' refusal is in every language',
     'app/lang/ko.json',
     '  "restore_needs_setup": ',
     '  "restore_needs_setupx": ',
     'test_lang_parity.py'),
    ('the setup code\'s label is in every language',
     'app/lang/ja.json',
     '  "web_setup_code_label": ',
     '  "web_setup_code_labelx": ',
     'test_lang_parity.py'),
    ('…and so is its refusal',
     'app/lang/uk.json',
     '  "web_setup_code_wrong": ',
     '  "web_setup_code_wrongx": ',
     'test_lang_parity.py'),
    ('…and its help',
     'app/lang/hi.json',
     '  "web_setup_code_help": ',
     '  "web_setup_code_helpx": ',
     'test_lang_parity.py'),
    # S3: passwords, tokens and webhook addresses leave the instance only
    # when someone asks for them; one list says which they are.
    ('a backup someone downloads or gets in a chat leaves every secret out',
     'app/backup.py',
     '    if not secrets:\n'
     '        from secret_settings import split_secrets\n',
     '    if False:\n'
     '        from secret_settings import split_secrets\n',
     'test_backup_secrets.py'),
    ("…and its bytes are built with the caller's choice",
     'app/backup.py',
     '    return json.dumps(build(config, store, version, when, secrets=secrets),\n',
     '    return json.dumps(build(config, store, version, when, secrets=True),\n',
     'test_backup_secrets.py'),
    ('the copy next to the data keeps every secret',
     'app/backup.py',
     '        data = payload(config, store, version, when, secrets=True)\n',
     '        data = payload(config, store, version, when)\n',
     'test_backup_secrets.py'),
    ('…what is left out goes by the shared list',
     'app/secret_settings.py',
     '        if is_secret(key, value):\n'
     '            omitted.append(key)\n',
     '        if False:\n'
     '            omitted.append(key)\n',
     'test_backup_secrets.py'),
    ('…every credential is on that list',
     'app/secret_settings.py',
     '    "smtp_password",\n',
     '',
     'test_backup_secrets.py'),
    ('an address is a secret when it carries a credential',
     'app/secret_settings.py',
     '    return url_has_secret(value)\n',
     '    return False\n',
     'test_backup_secrets.py'),
    ('…a password in the address',
     'app/secret_settings.py',
     '    return bool(userinfo or query or "/api/webhooks/" in hostpath)\n',
     '    return bool(query or "/api/webhooks/" in hostpath)\n',
     'test_backup_secrets.py'),
    ('…a token in its query',
     'app/secret_settings.py',
     '    return bool(userinfo or query or "/api/webhooks/" in hostpath)\n',
     '    return bool(userinfo or "/api/webhooks/" in hostpath)\n',
     'test_backup_secrets.py'),
    ("…a Discord webhook's path",
     'app/secret_settings.py',
     '    return bool(userinfo or query or "/api/webhooks/" in hostpath)\n',
     '    return bool(userinfo or query)\n',
     'test_backup_secrets.py'),
    ("the Web UI's export link leaves the secrets out",
     'app/web_ui.py',
     '                self._send_backup(secrets=False)\n',
     '                self._send_backup(secrets=True)\n',
     'test_backup_secrets.py'),
    ('the export with secrets needs the box ticked',
     'app/web_ui.py',
     '                if "confirm" not in params:\n'
     '                    refusal = t("web_backup_secrets_unconfirmed")\n',
     '                if False:\n'
     '                    refusal = t("web_backup_secrets_unconfirmed")\n',
     'test_backup_secrets.py'),
    ('…and the current password while one is set',
     'app/web_ui.py',
     '                elif getattr(config, "web_password", "") or "":\n'
     '                    refusal = self._current_password_refusal(\n',
     '                elif False:\n'
     '                    refusal = self._current_password_refusal(\n',
     'test_backup_secrets.py'),
    ('…which has to verify',
     'app/web_ui.py',
     '                    key, lambda: webauth.verify(given, stored)):\n',
     '                    key, lambda: True):\n',
     'test_backup_secrets.py'),
    ('…and a wrong one there is a failed sign-in too',
     'app/web_ui.py',
     '            if given:\n'
     '                self._signin_failed(key, self._audit_actor()[0])\n',
     '            if False:\n'
     '                self._signin_failed(key, self._audit_actor()[0])\n',
     'test_backup_secrets.py'),
    ('…and with both it carries every secret',
     'app/web_ui.py',
     '                self._send_backup(secrets=True)\n',
     '                self._send_backup(secrets=False)\n',
     'test_backup_secrets.py'),
    ('while a password is set, a restore keeps the sign-in',
     'app/backup.py',
     '                    if keep_signin and key in SIGNIN_KEYS:\n',
     '                    if False and key in SIGNIN_KEYS:\n',
     'test_backup_secrets.py'),
    ('…and only then',
     'app/backup.py',
     '            keep_signin = bool(getattr(config, "web_password", "") or "")\n',
     '            keep_signin = True\n',
     'test_backup_secrets.py'),
    ('…and says it kept it',
     'app/backup.py',
     '            if signin_kept:\n',
     '            if False:\n',
     'test_backup_secrets.py'),
    ('a restore of a file without secrets says so',
     'app/backup.py',
     '            if isinstance(omitted, list) and omitted:\n',
     '            if False:\n',
     'test_backup_secrets.py'),
    ('…and names the ones missing here',
     'app/backup.py',
     '                    if missing:\n                        errors.append(_say("restore_secrets_missing",\n',
     '                    if False:\n                        errors.append(_say("restore_secrets_missing",\n',
     'test_backup_secrets.py'),
    ('the audit goes by the shared list of secrets, addresses and all',
     'app/audit.py',
     '                or is_secret(key, text)):\n',
     '                or False):\n',
     'test_backup_secrets.py'),
    ('Connections never writes the Discord webhook back into the page',
     'app/web_ui.py',
     '  {secret_field("discord_webhook", "Discord Webhook", t("web_discord_help"), config.discord_webhook, "https://discord.com/api/webhooks/...")}\n',
     '  <input type="text" name="discord_webhook" value="{_e(config.discord_webhook)}" form="conn-form">\n',
     'test_backup_secrets.py'),
    ('…nor the webhook URL',
     'app/web_ui.py',
     '  {secret_field("webhook_url", "Webhook URL", t("web_webhook_help"), config.webhook_url, "https://your-service/webhook")}\n',
     '  <input type="text" name="webhook_url" value="{_e(config.webhook_url)}" form="conn-form">\n',
     'test_backup_secrets.py'),
    ('…and shows the credential in an ntfy address as a mask',
     'app/web_ui.py',
     'value="{_e(mask_url(config.ntfy_url))}"',
     'value="{_e(config.ntfy_url)}"',
     'test_backup_secrets.py'),
    ('…in a Gotify address',
     'app/web_ui.py',
     'value="{_e(mask_url(config.gotify_url))}"',
     'value="{_e(config.gotify_url)}"',
     'test_backup_secrets.py'),
    ('…in an Apprise address',
     'app/web_ui.py',
     'value="{_e(mask_url(config.apprise_url))}"',
     'value="{_e(config.apprise_url)}"',
     'test_backup_secrets.py'),
    ('an empty webhook field keeps the saved webhook',
     'app/web_ui.py',
     '                    if _hook in params and params[_hook][0].strip():\n',
     '                    if _hook in params:\n',
     'test_backup_secrets.py'),
    ('…and its box removes it',
     'app/web_ui.py',
     '                    if f"{_hook}_clear" in params:\n'
     '                        setattr(config, _hook, "")\n',
     '                    if False:\n'
     '                        setattr(config, _hook, "")\n',
     'test_backup_secrets.py'),
    ('an address sent back with the mask keeps its credential',
     'app/web_ui.py',
     '                        if _plain in SECRET_URL_KEYS:\n',
     '                        if False:\n',
     'test_backup_secrets.py'),
    ('…sent back as shown, it stays to the letter',
     'app/secret_settings.py',
     '    if sent == mask_url(current):\n'
     '        return current\n',
     '    if False:\n'
     '        return current\n',
     'test_backup_secrets.py'),
    ('…with a changed path, the masked password stays',
     'app/secret_settings.py',
     '        if colon and pw == MASK and o_colon:\n',
     '        if False:\n',
     'test_backup_secrets.py'),
    ('…a masked query value stays',
     'app/secret_settings.py',
     '            if eq and v == MASK and n < len(old_vals):\n',
     '            if False:\n',
     'test_backup_secrets.py'),
    ('…a masked lone token stays',
     'app/secret_settings.py',
     '        elif userinfo == MASK and old_user and not o_colon:\n',
     '        elif False:\n',
     'test_backup_secrets.py'),
    ('a masked address sent for another host does not keep its credential',
     'app/secret_settings.py',
     '    return _origin(new) != _origin(old)\n',
     '    return False\n',
     'test_backup_secrets.py'),
    ('…and what comes back from unmask_url is not given that credential',
     'app/secret_settings.py',
     '    if credential_lost(sent, current):\n'
     '        return sent\n',
     '    if False:\n'
     '        return sent\n',
     'test_backup_secrets.py'),
    ('…the same host with its default port written out is still the same',
     'app/secret_settings.py',
     '    return scheme, host.lower(), port or _DEFAULT_PORTS.get(scheme, "")\n',
     '    return scheme, host.lower(), port\n',
     'test_backup_secrets.py'),
    ('…nor is a host written in another case another host',
     'app/secret_settings.py',
     '    return scheme, host.lower(), port or _DEFAULT_PORTS.get(scheme, "")\n',
     '    return scheme, host, port or _DEFAULT_PORTS.get(scheme, "")\n',
     'test_backup_secrets.py'),
    ('a metadata name is refused at send time',
     'app/link_guard.py',
     '    if host in CLOUD_METADATA_HOSTS:\n',
     '    if False:\n',
     'test_link_guard.py'),
    ('…and a link-local address',
     'app/link_guard.py',
     '    if ip.is_link_local:\n',
     '    if False:\n',
     'test_link_guard.py'),
    ('…and an IPv4-mapped one',
     'app/link_guard.py',
     '    if ip.version == 6 and ip.ipv4_mapped is not None:\n',
     '    if False:\n',
     'test_link_guard.py'),
    ('…and a name that resolves to one',
     'app/link_guard.py',
     '        why = _bad_ip(found)\n',
     '        why = None\n',
     'test_link_guard.py'),
    ('…and the AWS IPv6 address, which is on the list but not link-local',
     'app/link_guard.py',
     '    if str(ip) in CLOUD_METADATA_HOSTS:\n',
     '    if False:\n',
     'test_link_guard.py'),
    ('…and an address written with a zone index',
     'app/link_guard.py',
     '    if ip.version == 6 and ip.scope_id is not None:\n',
     '    if False:\n',
     'test_link_guard.py'),
    ('…nor a changed scheme with the same explicit port',
     'app/secret_settings.py',
     '    return scheme, host.lower(), port or _DEFAULT_PORTS.get(scheme, "")\n',
     '    return "", host.lower(), port or _DEFAULT_PORTS.get(scheme, "")\n',
     'test_backup_secrets.py'),
    ('a comma list in a cron field is compared by number',
     'app/scheduler.py',
     '                if value not in nums:\n',
     '                if str(value) not in pattern.split(","):\n',
     'test_cron_dow.py'),
    ('…and a non-number element in a list is skipped, not fatal',
     'app/scheduler.py',
     '                nums = [int(v) for v in pattern.split(",") if v.strip().isdigit()]\n',
     '                nums = [int(v) for v in pattern.split(",")]\n',
     'test_cron_dow.py'),
    ('…and Sunday written 07 in a day list',
     'app/scheduler.py',
     '        if piece.isdigit() and int(piece) == 7:\n',
     '        if piece == "7":\n',
     'test_cron_dow.py'),
    ('…and a name written with a trailing dot',
     'app/link_guard.py',
     '.lower().rstrip(".")\n',
     '.lower()\n',
     'test_link_guard.py'),
    ('…and a host written with percent escapes, as urllib reads it',
     'app/link_guard.py',
     '        host = unquote(parsed.hostname or "").lower().rstrip(".")\n',
     '        host = (parsed.hostname or "").lower().rstrip(".")\n',
     'test_link_guard.py'),
    ('…a temporary lookup failure is not remembered like a missing name',
     'app/link_guard.py',
     '        if isinstance(exc, socket.gaierror) and exc.errno in _NO_SUCH_NAME:\n',
     '        if True:\n',
     'test_link_guard.py'),
    ('the webhook check at save time reads an escaped host as urllib does',
     'app/link_guard.py',
     '        host = unquote(parsed.hostname or "").lower().rstrip(".")\n',
     '        host = (parsed.hostname or "").lower().rstrip(".")\n',
     'test_settings_post.py'),
    ('a scheme other than http(s) is refused at send time',
     'app/link_guard.py',
     '    if schemes is not None and parsed.scheme.lower() not in schemes:\n',
     '    if False:\n',
     'test_link_guard.py'),
    ('a name that did not resolve is not asked again at once',
     'app/link_guard.py',
     '    if asked is not None and time.monotonic() - asked < _NEGATIVE_SECONDS:\n',
     '    if False:\n',
     'test_link_guard.py'),
    ('the save-time check does not wait for DNS',
     'app/link_guard.py',
     '    if not resolve:\n        return None\n',
     '    if False:\n        return None\n',
     'test_link_guard.py'),
    ('a refusal is not a network error the retry queue would repeat',
     'app/link_guard.py',
     'class LinkRefused(Exception):',
     'class LinkRefused(OSError):',
     'test_link_guard.py'),
    ("every channel's connection goes through the check",
     'app/notifiers/base.py',
     '    link_guard.check(req.full_url, schemes=schemes)\n',
     '    pass\n',
     'test_link_guard.py'),
    ('…the generic and Discord webhooks',
     'app/notifiers/base.py',
     '            with open_url(req) as resp:\n',
     '            with urllib.request.urlopen(req, timeout=15) as resp:\n',
     'test_link_guard.py'),
    ('…ntfy',
     'app/notifiers/ntfy.py',
     '            with open_url(req) as resp:\n',
     '            with urllib.request.urlopen(req, timeout=15) as resp:\n',
     'test_link_guard.py'),
    ('…Gotify',
     'app/notifiers/gotify.py',
     '            with open_url(req) as r:\n',
     '            with urllib.request.urlopen(req, timeout=15) as r:\n',
     'test_link_guard.py'),
    ('…Matrix',
     'app/notifiers/matrix.py',
     '        with open_url(req) as r:\n',
     '        with urllib.request.urlopen(req, timeout=15) as r:\n',
     'test_link_guard.py'),
    ('…Apprise',
     'app/notifiers/apprise.py',
     '            with open_url(req, schemes=None) as r:\n',
     '            with urllib.request.urlopen(req, timeout=15) as r:\n',
     'test_link_guard.py'),
    ("…and Apprise's own address is not held to a scheme",
     'app/notifiers/apprise.py',
     '            with open_url(req, schemes=None) as r:\n',
     '            with open_url(req) as r:\n',
     'test_link_guard.py'),
    ('a redirect to such a target is refused',
     'app/link_guard.py',
     '        if why:\n            # The host, not the address',
     '        if False:\n            # The host, not the address',
     'test_link_guard.py'),
    ('…and the log names the host, not the address with its query',
     'app/link_guard.py',
     '            host = urlparse(newurl).hostname or "?"\n',
     '            host = newurl\n',
     'test_link_guard.py'),
    ('…for every channel, because importing them installs the guard',
     'app/link_guard.py',
     '    urllib.request.install_opener(\n        urllib.request.build_opener(_GuardedRedirect))\n',
     '    urllib.request.build_opener(_GuardedRedirect)\n',
     'test_link_guard.py'),
    ("…which the channels' base module does at import",
     'app/notifiers/base.py',
     '\nlink_guard.install()\n',
     '\npass\n',
     'test_link_guard.py'),
    ('the Connections save asks the same of ntfy, Gotify and Matrix addresses',
     'app/web_ui.py',
     '                        _err = _validate_webhook_url(_cand)[1]\n',
     '                        _err = None\n',
     'test_settings_post.py'),
    ("…and of Apprise's, with the metadata block only",
     'app/web_ui.py',
     '                    if _plain == "apprise_url":\n',
     '                    if False:\n',
     'test_settings_post.py'),
    ('the old webhook test answers through the channel test, not by itself',
     'app/web_ui.py',
     '                    response = _channel_test_response(\n                        test_config, "discord"',
     '                    response = {"ok": True} or _channel_test_response(\n                        test_config, "discord"',
     'test_web_webhook_probe.py'),
    ('…and sends to the typed address',
     'app/web_ui.py',
     '                        test_config.webhook_url = url\n',
     '                        pass\n',
     'test_web_webhook_probe.py'),
    ('the channel test sends to the named channel only',
     'app/web_ui.py',
     '        probe = Notifier(Notifier(config).isolated_config(name))\n',
     '        probe = Notifier(config)\n',
     'test_web_webhook_probe.py'),
    ('…and a test leaves nothing in the retry queue',
     'app/web_ui.py',
     '            _held = _nr.queue.drop_since(_mark)\n',
     '            _held = []\n',
     'test_web_webhook_probe.py'),
    ('…and a 404 is not reported as sent',
     'app/web_ui.py',
     '            elif last and any(w in last.lower() for w in\n',
     '            elif False and any(w in last.lower() for w in\n',
     'test_web_webhook_probe.py'),
    ('the Connections save turns such an address down before it writes anything',
     'app/web_ui.py',
     '                    if _plain in params and credential_lost(\n',
     '                    if False and credential_lost(\n',
     'test_settings_post.py'),
    ('…and says so in the instance\'s language',
     'app/web_ui.py',
     '                        errors.append(_web_translator(config.language)(\n'
     '                            "web_url_credential_moved", field=_field))\n',
     '                        errors.append(_web_translator("en")(\n'
     '                            "web_url_credential_moved", field=_field))\n',
     'test_settings_post.py'),
    ('the wizard does not show a saved webhook',
     'app/web_ui.py',
     '<input type="password" name="discord_webhook" value="" autocomplete="off"',
     '<input type="password" name="discord_webhook" value="{_e(config.discord_webhook)}" autocomplete="off"',
     'test_backup_secrets.py'),
    ('…and an empty webhook there keeps it',
     'app/web_ui.py',
     '                    if ok and cand:\n'
     '                        config.discord_webhook = cand\n',
     '                    if ok:\n'
     '                        config.discord_webhook = cand\n',
     'test_backup_secrets.py'),
    ('the Backup card offers the export with secrets',
     'app/web_ui.py',
     '<p class="form-help" style="margin-top:12px">{t("web_backup_hint")}</p>\n'
     '{_export_form}\n',
     '<p class="form-help" style="margin-top:12px">{t("web_backup_hint")}</p>\n'
     '\n',
     'test_backup_secrets.py'),
    ('…with the current password in it while one is set',
     'app/web_ui.py',
     '            elif getattr(config, "web_password", "") or "":\n'
     '                _export_form += (\n',
     '            elif False:\n'
     '                _export_form += (\n',
     'test_backup_secrets.py'),
    ('…and the setup code on a first run',
     'app/web_ui.py',
     '            if needs_setup_code(config):\n'
     '                _export_form += (\n',
     '            if False:\n'
     '                _export_form += (\n',
     'test_backup_secrets.py'),
    ("Telegram's /backup goes without secrets",
     'app/telegram_bot.py',
     '            data = _backup.payload(self.config, self.store, _V)\n',
     '            data = _backup.payload(self.config, self.store, _V, secrets=True)\n',
     'test_backup_secrets.py'),
    ("Discord's /backup too",
     'app/discord_bot.py',
     '            payload = _backup.payload(self.config, self.store, _V)\n',
     '            payload = _backup.payload(self.config, self.store, _V, secrets=True)\n',
     'test_backup_secrets.py'),
    ('the chat caption says the file has no passwords and tokens',
     'app/lang/en.json',
     '  "backup_caption": "📦 Docksentry backup, without passwords and tokens',
     '  "backup_caption": "📦 Docksentry backup',
     'test_backup_secrets.py'),
    ("the browser's import shows what a restore could not bring along",
     'app/static/app.js',
     '                var said = [data.notice].concat(data.errors || [])\n',
     '                var said = [data.notice].concat([])\n',
     'test_backup_secrets.py'),
    ("the export's refusals are in every language",
     'app/lang/de.json',
     '  "web_backup_secrets_password": ',
     '  "web_backup_secrets_passwordx": ',
     'test_backup_secrets.py'),
    ('…and its box and button',
     'app/lang/tr.json',
     '  "web_backup_secrets_confirm": ',
     '  "web_backup_secrets_confirmx": ',
     'test_lang_parity.py'),
    ('…and the button',
     'app/lang/zh.json',
     '  "web_backup_export_secrets": ',
     '  "web_backup_export_secretsx": ',
     'test_lang_parity.py'),
    ('…and the refusal without the box',
     'app/lang/nl.json',
     '  "web_backup_secrets_unconfirmed": ',
     '  "web_backup_secrets_unconfirmedx": ',
     'test_lang_parity.py'),
    # S3 review: the normal export on a new machine, every address, the
    # restore's own sentences, the mask at its edges.
    ('a first run turns a backup without a password away',
     'app/web_ui.py',
     '                if (needs_setup_code(config) and isinstance(_bs, dict)\n',
     '                if (False and isinstance(_bs, dict)\n',
     'test_backup_secrets.py'),
    ('…but takes one with a password',
     'app/web_ui.py',
     '                        and not (isinstance(_bs.get("web_password"), str)\n',
     '                        and not (False and isinstance(_bs.get("web_password"), str)\n',
     'test_backup_secrets.py'),
    ('…and one that chose no password',
     'app/web_ui.py',
     '                        and _bs.get("web_auth_disabled") is not True):\n',
     '                        and True):\n',
     'test_backup_secrets.py'),
    ('…and says so in every language',
     'app/lang/ko.json',
     '  "web_backup_import_needs_password": ',
     '  "web_backup_import_needs_passwordx": ',
     'test_backup_secrets.py'),
    ('a list holding an address with a credential is a secret',
     'app/secret_settings.py',
     '        return any(url_has_secret(v) for v in value)\n',
     '        return False\n',
     'test_backup_secrets.py'),
    ('the ntfy server is masked on Connections',
     'app/web_ui.py',
     'value="{_e(mask_url(config.ntfy_server))}"',
     'value="{_e(config.ntfy_server)}"',
     'test_backup_secrets.py'),
    ('…and the Matrix homeserver',
     'app/web_ui.py',
     'value="{_e(mask_url(config.matrix_homeserver))}"',
     'value="{_e(config.matrix_homeserver)}"',
     'test_backup_secrets.py'),
    ('…and the mask sent back keeps their credential',
     'app/secret_settings.py',
     '    "ntfy_server",\n',
     '',
     'test_backup_secrets.py'),
    ('a bare query token is masked',
     'app/secret_settings.py',
     '            f"{name}={MASK}" if eq else (MASK if name else name)\n',
     '            f"{name}={MASK}" if eq else name\n',
     'test_backup_secrets.py'),
    ('…and comes back when the mask is sent',
     'app/secret_settings.py',
     '            elif not eq and name == MASK and n < len(old_vals):\n',
     '            elif False:\n',
     'test_backup_secrets.py'),
    ('a repeated query name keeps each of its values',
     'app/secret_settings.py',
     '                out_parts.append(f"{name}={old_vals[n]}")\n',
     '                out_parts.append(f"{name}={old_vals[0]}")\n',
     'test_backup_secrets.py'),
    ("the restore's notes use the caller's translator",
     'app/backup.py',
     '        if t is not None:\n'
     '            return t(key, **kw)\n',
     '        if False:\n'
     '            return t(key, **kw)\n',
     'test_backup_secrets.py'),
    ("…and without one, the instance's language",
     'app/backup.py',
     '        return get_translator(getattr(config, "language", "en")\n'
     '                              or "en")(key, **kw)\n',
     '        return get_translator("en")(key, **kw)\n',
     'test_backup_secrets.py'),
    ('…the note about the sign-in is translated',
     'app/backup.py',
     '                restored.append(_say("restore_signin_kept"))\n',
     '                restored.append("Web UI sign-in kept as it is")\n',
     'test_backup_secrets.py'),
    ('…and the note about missing secrets',
     'app/backup.py',
     '                restored.append(_say("restore_secrets_kept"))\n',
     '                restored.append("passwords and tokens were not in this file")\n',
     'test_backup_secrets.py'),
    ("the Web import passes its translator",
     'app/web_ui.py',
     '                    open_choice=open_right_now(config), t=t)\n',
     '                    open_choice=open_right_now(config))\n',
     'test_backup_secrets.py'),
    ("…and Telegram's restore its own",
     'app/telegram_bot.py',
     '                bundle, self.config, self.store, _PK, t=self.t)\n',
     '                bundle, self.config, self.store, _PK)\n',
     'test_backup_secrets.py'),
    ('the restore notes are in every language',
     'app/lang/ar.json',
     '  "restore_signin_kept": ',
     '  "restore_signin_keptx": ',
     'test_backup_secrets.py'),
    ('…the one about secrets left out',
     'app/lang/it.json',
     '  "restore_secrets_kept": ',
     '  "restore_secrets_keptx": ',
     'test_lang_parity.py'),
    ('…and the one naming the missing ones',
     'app/lang/pl.json',
     '  "restore_secrets_missing": ',
     '  "restore_secrets_missingx": ',
     'test_lang_parity.py'),

    # S4: the security headers on every answer, and what changes
    # something only as a POST behind the CSRF check. Each mutation
    # applied by hand in a copy first: red, no traceback.
    ("every answer of the Web UI carries the security headers",
     "app/web_ui.py",
     "                    getattr(config, \"web_frame_ancestors\", \"\")):\n"
     "                self.send_header(name, value)\n",
     "                    getattr(config, \"web_frame_ancestors\", \"\"))[:0]:\n"
     "                self.send_header(name, value)\n",
     "test_web_security_headers.py"),
    ("…and the Web action matrix checks them on all its answers",
     "app/web_ui.py",
     "                    getattr(config, \"web_frame_ancestors\", \"\")):\n"
     "                self.send_header(name, value)\n",
     "                    getattr(config, \"web_frame_ancestors\", \"\"))[1:]:\n"
     "                self.send_header(name, value)\n",
     "test_web_action_matrix.py"),
    ("…no other site may show the pages in a frame (the policy)",
     "app/web_ui.py",
     "     \"frame-ancestors 'none'\"),\n",
     "     \"frame-ancestors *\"),\n",
     "test_web_security_headers.py"),
    ("…nor by the older header",
     "app/web_ui.py",
     '    ("X-Frame-Options", "DENY"),\n',
     '    ("X-Frame-Options", "SAMEORIGIN"),\n',
     "test_web_security_headers.py"),
    ('WEB_FRAME_ANCESTORS: a value with anything but sources in it is refused whole',
     'app/config.py',
     '        if tok != "\'self\'" and not _FRAME_SOURCE.match(tok):\n',
     '        if False and not _FRAME_SOURCE.match(tok):\n',
     "test_web_frame_ancestors.py"),
    ('…a bare none is refused too',
     'app/config.py',
     '        if tok == "none":\n',
     '        if tok == "none!":\n',
     "test_web_frame_ancestors.py"),
    ("…a lone 'self', quotes stripped by the environment, still means 'self'",
     'app/config.py',
     '        if tok == "self":\n',
     '        if tok == "selfx":\n',
     "test_web_frame_ancestors.py"),
    ('…set, the page is not sent with X-Frame-Options',
     'app/web_ui.py',
     '        if name == "X-Frame-Options":\n            continue\n',
     '        if name == "X-Frame-Options":\n            pass\n',
     "test_web_frame_ancestors.py"),
    ('…set, the policy names those sources',
     'app/web_ui.py',
     '                                  "frame-ancestors " + frame_ancestors)',
     '                                  "frame-ancestors \'none\' " + frame_ancestors)',
     "test_web_frame_ancestors.py"),
    ('…empty, the headers are what they always were',
     'app/web_ui.py',
     '    if not frame_ancestors:\n        return SECURITY_HEADERS\n',
     '    if frame_ancestors is None:\n        return SECURITY_HEADERS\n',
     "test_web_frame_ancestors.py"),
    ('…the handler hands the configured value to the headers',
     'app/web_ui.py',
     '                    getattr(config, "web_frame_ancestors", "")):\n                self.send_header(name, value)',
     '                    ""):\n                self.send_header(name, value)',
     "test_web_frame_ancestors.py"),
    ('…the environment variable reaches the config',
     'app/config.py',
     '            web_frame_ancestors=_frame_ancestors_from_env(),\n',
     '            web_frame_ancestors="",\n',
     "test_web_frame_ancestors.py"),
    ('the yellow update badge names the target version (table row and card)',
     'app/web_ui.py',
     '{_e(_update_label(t, pending_versions.get(c["name"])))}',
     '{t("web_badge_update")}',
     "test_web_update_badge.py"),
    ('…the version in it is escaped',
     'app/web_ui.py',
     '{_e(_update_label(t, pending_versions.get(c["name"])))}',
     '{_update_label(t, pending_versions.get(c["name"]))}',
     "test_web_update_badge.py"),
    ("…on the container's own page too",
     'app/web_ui.py',
     '{_e(_update_label(t, pending_for_self.get("new_version")))}',
     '{t("web_badge_update")}',
     "test_web_update_badge.py"),
    ("…the view carries each pending entry's version",
     'app/web_ui.py',
     'u.get("new_version") or ""',
     'u.get("new_versionx") or ""',
     "test_web_update_badge.py"),
    ('…a very long version is cut',
     'app/web_ui.py',
     '        version = version[:23] + "…"\n',
     '        version = version\n',
     "test_web_update_badge.py"),
    ('…the V2 list is handed the wording',
     'app/web_ui.py',
     '                    update_label=lambda v: _update_label(t, v))',
     '                    update_label=None)',
     "test_web_update_badge.py"),
    ('…the V2 row carries it only when the entry knows a version',
     'app/web_v2.py',
     'if (update_label and versions.get(name))',
     'if False',
     "test_web_update_badge.py"),
    ('…the V2 client prints it on the update row',
     'app/static/v2.js',
     "esc(r.update_label || L.pending) + '</span>' +",
     "esc(L.pending) + '</span>' +",
     "test_web_update_badge.py"),
    ('…in every language, with the version in it',
     'app/lang/de.json',
     '"web_badge_update_to": "Update auf {version}"',
     '"web_badge_update_to": "Update auf"',
     "test_web_update_badge.py"),
    ("…scripts load only from the Web UI itself",
     "app/web_ui.py",
     "     \"default-src 'self'; script-src 'self' 'unsafe-inline'; \"\n",
     "     \"default-src 'self'; script-src * 'unsafe-inline'; \"\n",
     "test_web_security_headers.py"),
    ("…and so does everything else",
     "app/web_ui.py",
     "     \"default-src 'self'; script-src 'self' 'unsafe-inline'; \"\n",
     "     \"default-src *; script-src 'self' 'unsafe-inline'; \"\n",
     "test_web_security_headers.py"),
    ("…forms post only back to it, no plugins, no <base>",
     "app/web_ui.py",
     "     \"object-src 'none'; base-uri 'none'; form-action 'self'; \"\n",
     "     \"object-src 'none'; base-uri 'none'; \"\n",
     "test_web_security_headers.py"),
    ("…a script or stylesheet is never sniffed as something else",
     "app/web_ui.py",
     '    ("X-Content-Type-Options", "nosniff"),\n',
     '    ("X-Content-Type-Options", ""),\n',
     "test_web_security_headers.py"),
    ("…and the Referer stays on our own requests, which the CSRF check "
     "falls back to",
     "app/web_ui.py",
     '    ("Referrer-Policy", "same-origin"),\n',
     '    ("Referrer-Policy", "no-referrer"),\n',
     "test_web_security_headers.py"),
    ("GET /api/check starts no check",
     "app/web_ui.py",
     '                # if it had.\n'
     '                self._send_post_only()\n',
     '                # if it had.\n'
     '                threading.Thread(target=self._api_check).start()\n'
     '                self._send_redirect("/")\n',
     "test_web_post_only.py"),
    ("…and its 405 names the method that does",
     "app/web_ui.py",
     '            self.send_response(405)\n'
     '            self.send_header("Allow", "POST")\n',
     '            self.send_response(405)\n',
     "test_web_post_only.py"),
    ("…and the status page's Check Updates is a POST button",
     "app/web_ui.py",
     '<form method="POST" action="/api/check" class="header-form">\n',
     '<form method="GET" action="/api/check" class="header-form">\n',
     "test_web_post_only.py"),
    ("GET /api/wizard_skip leaves the setup as it is",
     "app/web_ui.py",
     "                # unfinished setup to the wizard.\n"
     '                self._send_redirect("/")\n',
     "                # unfinished setup to the wizard.\n"
     "                config.web_setup_done = True\n"
     '                self._send_redirect("/")\n',
     "test_web_post_only.py"),
    ("…POST /api/wizard_skip with a password finishes it",
     "app/web_ui.py",
     "                config.web_setup_done = True\n"
     "                config.save_persistent()\n"
     '                self._send_redirect("/")\n',
     '                self._send_redirect("/")\n',
     "test_web_post_only.py"),
    ("…and without one still sends the person back to the wizard",
     "app/web_ui.py",
     '                # jumped by URL. A POST since it finishes the setup: the\n'
     '                # CSRF check and the audit log above see it.\n'
     '                if not (getattr(config, "web_password", "") or ""):\n',
     '                # jumped by URL. A POST since it finishes the setup: the\n'
     '                # CSRF check and the audit log above see it.\n'
     '                if False:\n',
     "test_web_post_only.py"),
    ("GET /logout leaves the session alone",
     "app/web_ui.py",
     "                # session alone.\n"
     '                return self._send_redirect("/")\n',
     "                # session alone.\n"
     "                return self._do_logout()\n",
     "test_web_post_only.py"),
    ("…POST /logout ends it",
     "app/web_ui.py",
     '                    return self._send_forbidden("CSRF check failed")\n'
     "                return self._do_logout()\n",
     '                    return self._send_forbidden("CSRF check failed")\n'
     '                return self._send_redirect("/")\n',
     "test_web_post_only.py"),
    ("…but not when another site asks",
     "app/web_ui.py",
     "                if not self._check_csrf():\n"
     '                    return self._send_forbidden("CSRF check failed")\n'
     "                return self._do_logout()\n",
     "                if False:\n"
     '                    return self._send_forbidden("CSRF check failed")\n'
     "                return self._do_logout()\n",
     "test_web_post_only.py"),
    ("…and the sign-out button is a POST form",
     "app/web_ui.py",
     "                    f'<form method=\"POST\" action=\"/logout\" class=\"header-form\">'\n",
     "                    f'<form method=\"GET\" action=\"/logout\" class=\"header-form\">'\n",
     "test_web_post_only.py"),
    ("dsEscape escapes quote marks, so a name cannot end an attribute",
     "app/static/app.js",
     "    return String(s == null ? '' : s).replace(/[&<>\"']/g, function (c) {\n",
     "    return String(s == null ? '' : s).replace(/[&<>]/g, function (c) {\n",
     "test_js_escape.py"),
    ("the webhook test sends only where the Connections page would save",
     "app/web_ui.py",
     "                elif not link_ok:\n",
     "                elif False:\n",
     "test_web_webhook_probe.py"),
    ("…a Discord test only to a Discord host",
     "app/web_ui.py",
     '                    url, kind="discord" if kind == "discord" else "generic")\n',
     '                    url, kind="generic")\n',
     "test_web_webhook_probe.py"),
    ("…and a refused test says why, in the Connections page's words",
     "app/web_ui.py",
     '                    response = {"ok": False, "error": link_err}\n',
     '                    response = {"ok": False, "error": "refused"}\n',
     "test_web_webhook_probe.py"),

    # ── S6: the state files — one audit lock, readers that survive a stray
    # byte, checks on the way out and on load, restore as a transaction,
    # synced renames, prune by time, removed hosts named ──
    ('every AuditLog on one file shares one lock',
     'app/audit.py',
     '            self._lock = path_lock(os.path.abspath(self.path))\n',
     '            self._lock = threading.Lock()\n',
     'test_audit_one_file.py'),
    ('…the Web UI writes into the audit log it is handed',
     'app/web_ui.py',
     '        self.server.audit = self.audit\n',
     '        self.server.audit = __import__("audit").AuditLog(self.config)\n',
     'test_audit_one_file.py'),
    ('…and main.py hands it the one the bots write into',
     'app/main.py',
     '                    restart_discord=restart_discord, audit=audit_log)\n',
     '                    restart_discord=restart_discord)\n',
     'test_audit_one_file.py'),
    ('a kind of audit entry only loses entries while it is above its share',
     'app/audit.py',
     '        if over > 0 and held[kind] > share[kind]:\n',
     '        if over > 0:\n',
     'test_audit_one_file.py'),
    ('…and every record is trimmed by that rule',
     'app/audit.py',
     '                atomic_write_json(self.path, trim(entries))',
     '                atomic_write_json(self.path, entries[-MAX_ENTRIES:])',
     'test_audit_one_file.py'),
    ('a pin list with a stray non-UTF-8 byte fails closed instead of raising',
     'app/container_store.py',
     '            except (ValueError, OSError) as e:\n                print(f"Failed to read {path}: {e}")\n                return False, []',
     '            except (json.JSONDecodeError, OSError) as e:\n                print(f"Failed to read {path}: {e}")\n                return False, []',
     'test_state_readers_bytes.py'),
    ('…a dict file with one reads as empty',
     'app/container_store.py',
     '            except (ValueError, OSError) as e:     # see _load_checked\n',
     '            except (json.JSONDecodeError, OSError) as e:\n',
     'test_state_readers_bytes.py'),
    ('update_history.json has one reader, and a stray byte reads as empty',
     'app/container_store.py',
     '    except (ValueError, OSError) as e:\n        print(f"Failed to read {path}: {e}")\n        return []\n',
     '    except (json.JSONDecodeError, OSError) as e:\n        print(f"Failed to read {path}: {e}")\n        return []\n',
     'test_state_readers_bytes.py'),
    ('…a history that is not a list reads as empty',
     'app/container_store.py',
     '    if not isinstance(data, list):\n        print(f"Failed to read {path}: expected a list, got "\n',
     '    if False:\n        print(f"Failed to read {path}: expected a list, got "\n',
     'test_state_readers_bytes.py'),
    ('…entries that are not objects are left out',
     'app/container_store.py',
     '    return [h for h in data if isinstance(h, dict)]\n',
     '    return data\n',
     'test_state_readers_bytes.py'),
    ('…and it keeps HISTORY_KEEP entries',
     'app/container_store.py',
     '        atomic_write_json(path, history[-HISTORY_KEEP:], indent=2)\n',
     '        atomic_write_json(path, history, indent=2)\n',
     'test_state_readers_bytes.py'),
    ('an update is recorded through the one history writer',
     'app/update_checker.py',
     '        append_history(self.config.history_file, entry)\n',
     '        pass\n',
     'test_state_readers_bytes.py'),
    ('…a self-update too',
     'app/selfupdate.py',
     '        append_history(ctx.config.history_file, entry)\n',
     '        pass\n',
     'test_state_readers_bytes.py'),
    ("the start's version fill-in writes back no more than the cap",
     'app/selfupdate.py',
     '        atomic_write_json(path, history[-HISTORY_KEEP:], indent=2)\n        return True\n',
     '        atomic_write_json(path, history, indent=2)\n        return True\n',
     'test_state_readers_bytes.py'),
    ("…and main.py's start goes through it",
     'app/main.py',
     '        elif selfupdate.fill_in_version(config.history_file, _NEW_VERSION):\n',
     '        elif False:\n',
     'test_state_readers_bytes.py'),
    ('the weekly report reads the history through the one reader',
     'app/weekly_report.py',
     '    return read_history(history_file)\n',
     '    return json.load(open(history_file, encoding="utf-8"))\n',
     'test_state_readers_bytes.py'),
    ('…and its own state with a stray byte reads as empty',
     'app/weekly_report.py',
     '    except (ValueError, OSError):\n        return {}\n',
     '    except (json.JSONDecodeError, OSError):\n        return {}\n',
     'test_state_readers_bytes.py'),
    ('a disk-warning state with a stray byte does not stop the warning',
     'app/update_checker.py',
     '        except (ValueError, OSError):\n            pass\n        if not isinstance(state, dict):\n',
     '        except (json.JSONDecodeError, OSError):\n            pass\n        if not isinstance(state, dict):\n',
     'test_state_readers_bytes.py'),
    ('…nor one that is a list',
     'app/update_checker.py',
     '        if not isinstance(state, dict):\n            state = {}\n',
     '        if False:\n            state = {}\n',
     'test_state_readers_bytes.py'),
    ('the History page reads the history through the one reader',
     'app/web_ui.py',
     '            from container_store import read_history\n            history = read_history(config.history_file)\n',
     '            history = json.load(open(config.history_file, encoding="utf-8"))\n',
     'test_state_readers_bytes.py'),
    # Since K1 the page reads the events through `readouts.read_events`.
    ('…and its container events with a stray byte read as none',
     'app/readouts.py',
     '    except (ValueError, OSError):\n        return []\n',
     '    except (json.JSONDecodeError, OSError):\n        return []\n',
     'test_state_readers_bytes.py'),
    ('a link the write paths would refuse is not handed out on the read',
     'app/container_store.py',
     '            if isinstance(url, str) and is_safe_link(url):\n',
     '            if True:\n',
     'test_state_load_checks.py'),
    ('a note that is not text is not handed out',
     'app/container_store.py',
     '            if isinstance(note, str):\n                out[name] = note\n',
     '            if True:\n                out[name] = note\n',
     'test_state_load_checks.py'),
    ('a group that is not an object is left out',
     'app/container_store.py',
     '            if not isinstance(group, dict):\n                _left_out(self.groups_file, gid, "not a group")\n',
     '            if False:\n                _left_out(self.groups_file, gid, "not a group")\n',
     'test_state_load_checks.py'),
    ('…its members are names',
     'app/container_store.py',
     '            out[gid] = dict(group, containers=_names(self.groups_file,\n                                                     members))\n',
     '            out[gid] = dict(group, containers=members)\n',
     'test_state_load_checks.py'),
    ('a list file hands out names only',
     'app/container_store.py',
     '        return True, _names(path, data)',
     '        return True, data',
     'test_state_load_checks.py'),
    ('what is left out is said once, not on every read',
     'app/container_store.py',
     '        if (path, key) in _SAID:\n            return\n',
     '        if False:\n            return\n',
     'test_state_load_checks.py'),
    ('an update window that cannot be read is closed, not an exception',
     'app/update_window.py',
     '    if not isinstance(window, dict) or not isinstance(\n            window.get("weekdays") or [], (list, tuple)):\n',
     '    if False:\n',
     'test_state_load_checks.py'),
    ('…weekdays that are not a list too',
     'app/update_window.py',
     '    if not isinstance(window, dict) or not isinstance(\n            window.get("weekdays") or [], (list, tuple)):\n',
     '    if not isinstance(window, dict):\n',
     'test_state_load_checks.py'),
    ('every value in settings.json is checked before it is applied',
     'app/config.py',
     '                    self._apply_saved(key, saved[key])',
     '                    setattr(self, key, saved[key])',
     'test_settings_load_check.py'),
    ('…a damaged value of a setting that decides who gets in is left as it is',
     'app/config.py',
     '        if got is UNUSABLE and key in ACCESS_KEYS:\n',
     '        if False:\n',
     'test_settings_load_check.py'),
    ("…a secret's value stays out of the start log",
     'app/config.py',
     '    if (key in LOGGABLE_PERSISTENT_KEYS\n            or SETTING_TYPES.get(key) in (int, bool)):\n',
     '    if True:\n',
     'test_settings_load_check.py'),
    ('…a schedule must be one the scheduler can run',
     'app/config.py',
     '                ok, why = validate_cron(value)\n',
     '                ok, why = True, None\n',
     'test_settings_load_check.py'),
    ('…a number is held to its range',
     'app/config.py',
     '            held = max(lo, min(value, hi))\n',
     '            held = value\n',
     'test_settings_load_check.py'),
    ('…"true" as text is read as on',
     'app/config.py',
     '        if isinstance(value, str) and value.strip().lower() in _TRUE + _FALSE:\n',
     '        if False:\n',
     'test_settings_load_check.py'),
    ('…a list written as text is read as the list',
     'app/config.py',
     '            names = [p.strip() for p in value.split(",") if p.strip()]\n',
     '            return UNUSABLE, "x"\n            names = [p.strip() for p in value.split(",") if p.strip()]\n',
     'test_settings_load_check.py'),
    ('…the boot-time restore from the local copy is checked the same way',
     'app/config.py',
     '            got, _note, as_is = check_restored(key, value,\n                                               getattr(self, key, None))\n',
     '            got, _note, as_is = value, None, False\n',
     'test_settings_load_check.py'),
    ('a restored setting is checked the same way',
     'app/backup.py',
     '                    got, _note, raw = check_restored(\n                        key, value, getattr(config, key, None))\n',
     '                    got, _note, raw = value, None, False\n',
     'test_settings_load_check.py'),
    ('…and the restore names the ones it left out',
     'app/backup.py',
     '                errors.append(_say("restore_settings_unusable",\n',
     '                print(_say("restore_settings_unusable",\n',
     'test_settings_load_check.py'),
    ('a store write that fails stops the restore',
     'app/backup.py',
     '            if save() is False:\n',
     '            if False:\n',
     'test_restore_transaction.py'),
    ('…a settings.json that cannot be written stops it too',
     'app/backup.py',
     '            if config.save_persistent() is False:\n',
     '            if config.save_persistent() and False:\n',
     'test_restore_transaction.py'),
    ('…and every file goes back to what it was',
     'app/backup.py',
     '                    _put_back(path, data)\n',
     '                    pass\n',
     'test_restore_transaction.py'),
    ('…the settings in memory as well',
     'app/backup.py',
     '                else:\n                    setattr(config, key, value)\n            not_back',
     '                else:\n                    pass\n            not_back',
     'test_restore_transaction.py'),
    ("…the 'settings were saved here' marker as well",
     'app/backup.py',
     '        paths = ([settings_file, seen_file, state_file]\n',
     '        paths = ([settings_file, state_file]\n',
     'test_restore_transaction.py'),
    ("…and the restore says it failed, in the caller's words",
     'app/backup.py',
     '            raise RestoreFailed(_say("restore_write_failed", file=failed))',
     '            return [], [], 0',
     'test_restore_transaction.py'),
    ("…holding the files' locks while it works",
     'app/backup.py',
     '    locks = [path_lock(p) for p in sorted({f for f in files if f})]\n',
     '    locks = []\n',
     'test_restore_transaction.py'),
    ('a list save that fails says so',
     'app/container_store.py',
     '                # else\'s leftover.\n                print(f"Failed to save {path}: {e}")\n                return False\n',
     '                # else\'s leftover.\n                print(f"Failed to save {path}: {e}")\n                return None\n',
     'test_restore_transaction.py'),
    ('…and a dict save',
     'app/container_store.py',
     '                # See `_save` — the temp file cleans itself up now.\n                print(f"Failed to save {path}: {e}")\n                return False\n',
     '                # See `_save` — the temp file cleans itself up now.\n                print(f"Failed to save {path}: {e}")\n                return None\n',
     'test_restore_transaction.py'),
    ('…and a settings save',
     'app/config.py',
     '            # settings it could not write.\n            return False\n',
     '            # settings it could not write.\n            return None\n',
     'test_restore_transaction.py'),
    ('a restored note is kept to 2000 characters',
     'app/backup.py',
     '                    clean_notes[str(k)] = v.strip()[:2000]\n',
     '                    clean_notes[str(k)] = v.strip()\n',
     'test_restore_transaction.py'),
    ('…a restored group waits 0–600 seconds',
     'app/backup.py',
     'max(0, min(int(group.get("wait_seconds", 30)),\n                                      600))',
     'group.get("wait_seconds", 30)',
     'test_restore_transaction.py'),
    ('…a container is restored into one group only',
     'app/backup.py',
     '                    elif c in taken:\n',
     '                    elif False:\n',
     'test_restore_transaction.py'),
    ('…an update window is restored only when it can be read',
     'app/backup.py',
     '                w = readable_window(v)\n',
     '                w = v\n',
     'test_restore_transaction.py'),
    ("…and unreadable weekdays do not become 'every day'",
     'app/update_window.py',
     '    if raw and not days:\n        return None\n',
     '    if False:\n        return None\n',
     'test_restore_transaction.py'),
    ('…and what was left out is counted in the answer',
     'app/backup.py',
     '            errors.append(_say("restore_left_out", section=section,\n',
     '            print(_say("restore_left_out", section=section,\n',
     'test_restore_transaction.py'),
    ('the Web import answers a failed restore with ok: false',
     'app/web_ui.py',
     '                except _backup.RestoreFailed as e:\n',
     '                except ZeroDivisionError as e:\n',
     'test_restore_transaction.py'),
    ('a state write syncs the directory after the rename',
     'app/container_store.py',
     '        os.replace(tmp, path)\n        sync_dir(d)\n',
     '        os.replace(tmp, path)\n',
     'test_state_housekeeping.py'),
    ('…and a directory that refuses it is not a failed write',
     'app/container_store.py',
     '        os.fsync(fd)\n    except OSError:\n        pass\n    finally:\n',
     '        os.fsync(fd)\n    finally:\n',
     'test_state_housekeeping.py'),
    ('the local backup copy syncs its file',
     'app/backup.py',
     '                f.flush()\n                os.fsync(f.fileno())\n            os.replace(tmp, path)\n',
     '            os.replace(tmp, path)\n',
     'test_state_housekeeping.py'),
    ('…and its directory',
     'app/backup.py',
     '            sync_dir(directory)\n',
     '            pass\n',
     'test_state_housekeeping.py'),
    ('backups are pruned by the time in their name, not by the name',
     'app/backup.py',
     '            return m.group(1), name\n',
     '            return name, name\n',
     'test_state_housekeeping.py'),
    ('…and the newest local copy is the newest by time',
     'app/backup.py',
     '        return ""\n    return os.path.join(directory, names[-1]) if names else ""',
     '        return ""\n    names = sorted(names)\n    return os.path.join(directory, names[-1]) if names else ""',
     'test_state_housekeeping.py'),
    ('state for a host that left DOCKER_HOSTS is named',
     'app/container_store.py',
     '             if h.lower() not in managed}\n',
     '             if False}\n',
     'test_state_housekeeping.py'),
    ('…at the start',
     'app/main.py',
     '        _stale = stale_host_note(config, store)\n',
     '        _stale = ""\n',
     'test_state_housekeeping.py'),

    # S6 review: an allow list, the rollback of the open choice, a stray
    # audit value, the whole restore sentence in the chats.
    ('an allow list of no names is not emptied into "everyone"',
     'app/config.py',
     '        if value and not kept and key in OPEN_WHEN_EMPTY:\n',
     '        if False:\n',
     'test_settings_load_check.py'),
    # A restore over an empty allow list (the start, a new instance)
    # takes a list of no names as it is instead of leaving it out, since
    # leaving it out would let everyone in.
    ('a restored allow list of no names over an empty one comes in as it is',
     'app/config.py',
     '        return value, note, True\n',
     '        return got, note, False\n',
     'test_settings_load_check.py'),
    ('…"empty" is a list without a single entry',
     'app/config.py',
     '    if not value:\n        return None, ""\n',
     '    if not value:\n        return [], ""\n',
     'test_allow_list_gate.py'),
    ('…the restore weighs it against the list in force',
     'app/backup.py',
     '                        key, value, getattr(config, key, None))\n',
     '                        key, value, ["x"])\n',
     'test_settings_load_check.py'),
    ('…and its answer says the list came in as it is',
     'app/backup.py',
     '                errors.append(_say("restore_settings_as_is",\n',
     '                print(_say("restore_settings_as_is",\n',
     'test_settings_load_check.py'),
    ('…the start\'s restore weighs it against the environment\'s list',
     'app/config.py',
     '                                               getattr(self, key, None))\n',
     '                                               ["x"])\n',
     'test_settings_load_check.py'),
    ('…and the start log names it',
     'app/config.py',
     '            if as_is:\n                print(f"WARNING: backup: {key} {_note}',
     '            if False:\n                print(f"WARNING: backup: {key} {_note}',
     'test_settings_load_check.py'),
    # The allow lists as a matrix (S6 Nachtrag, 29.11.): every bundle
    # value over every current value, asked of the real gates.
    ('an allow list in force that is not a list is only looked at, not iterated',
     'app/config.py',
     '    if not isinstance(value, list):\n        return [], f"is a',
     '    if False:\n        return [], f"is a',
     'test_allow_list_restore_matrix.py'),
    ('a bundle allow list that is not a list is left out, never taken as it is',
     'app/config.py',
     '    if key in OPEN_WHEN_EMPTY and not isinstance(value, list):\n',
     '    if False:\n',
     'test_allow_list_restore_matrix.py'),
    ('an exception in the plan step stops the restore by name, nothing written',
     'app/backup.py',
     '        raise RestoreFailed(_say("restore_check_failed")) from exc\n',
     '        raise\n',
     'test_allow_list_restore_matrix.py'),
    ('…but one after the first write is not passed off as a failed check',
     'app/backup.py',
     '        planned = True\n',
     '        pass\n',
     'test_allow_list_restore_matrix.py'),
    # should-fix batch (29.11.): a blank entry is no name, and Telegram
    # and Discord read a list of blanks the opposite way.
    ('a blank entry in an allow list is no name',
     'app/config.py',
     '        if key in OPEN_WHEN_EMPTY:\n            kept = [v for v in kept if not _blank(v)]\n',
     '        if False:\n            kept = [v for v in kept if not _blank(v)]\n',
     'test_allow_list_restore_matrix.py'),
    ('…"everyone" is asked the way the gates read it: only an empty list',
     'app/config.py',
     '    return allow_list(current)[0] is None\n',
     '    return not current\n',
     'test_allow_list_restore_matrix.py'),
    # B4 (09.12.): an allow list without a usable entry lets nobody in.
    ('an allow list that is no list lets nobody in, in Telegram',
     'app/config.py',
     '    if not isinstance(value, list):\n        return [], f"is a',
     '    if not isinstance(value, list):\n        return None, "" if not value else f"is a',
     'test_allow_list_gate.py'),
    ('…and a list with no usable entry lets nobody in',
     'app/config.py',
     '    if not names:\n        return [], "has no usable entry"\n',
     '    if not names:\n        return None, ""\n',
     'test_allow_list_gate.py'),
    ('…the Telegram gate refuses on that and says why once',
     'app/telegram_bot.py',
     '        if _why:\n            if self.config.debug:\n                print(f"Auth fail ({kind}): user {user_id}: "',
     '        if False:\n            if self.config.debug:\n                print(f"Auth fail ({kind}): user {user_id}: "',
     'test_allow_list_gate.py'),
    ('…the Discord gate refuses on that and says why once',
     'app/discord_bot.py',
     '        if _why:\n            if not getattr(self, "_allowlist_said", False):',
     '        if False:\n            if not getattr(self, "_allowlist_said", False):',
     'test_allow_list_gate.py'),
    ('…the Discord log line is said once, not per interaction',
     'app/discord_bot.py',
     '                self._allowlist_said = True\n',
     '                self._allowlist_said = False\n',
     'test_allow_list_gate.py'),
    ('…the start says no open-group warning for a list that lets nobody in',
     'app/main.py',
     '[0] is not None:\n        return ""\n    return ("Telegram: CHAT_ID',
     '[0] is None:\n        return ""\n    return ("Telegram: CHAT_ID',
     'test_allow_list_gate.py'),
    ('…and a blank Telegram field does not open a list that lets nobody in',
     'app/web_ui.py',
     '                    if raw.strip() or allow_list(\n                            config.telegram_allowed_users)[0] != []:\n',
     '                    if True:\n',
     'test_settings_post.py'),
    ('…and a blank Discord field does not open a list that lets nobody in',
     'app/web_ui.py',
     '                    if raw.strip() or allow_list(_users)[0] != []:\n',
     '                    if True:\n',
     'test_settings_post.py'),
    ('the page renders only the names of the Telegram list, so saving it unchanged keeps what lets nobody in',
     'app/web_ui.py',
     '(allow_list(config.telegram_allowed_users)[0] or [])',
     '(config.telegram_allowed_users if isinstance(config.telegram_allowed_users, list) else [])',
     'test_settings_post.py'),
    ('…and the same for the Discord list',
     'app/web_ui.py',
     '(allow_list(config.discord_allowed_users)[0] or [])',
     '(config.discord_allowed_users if isinstance(config.discord_allowed_users, list) else [])',
     'test_settings_post.py'),
    ('a refused answer to a stop question leaves its asker the buttons',
     'app/telegram_bot.py',
     '        if verdict == confirm.NOT_YOURS:\n            self.answer_callback(callback["id"],\n                                 self.t("chan_confirm_not_yours"))\n            return\n        if msg_id and chat_id:\n            self.remove_buttons(chat_id, msg_id)\n        if verdict != confirm.CLAIMED:',
     '        if msg_id and chat_id:\n            self.remove_buttons(chat_id, msg_id)\n        if verdict == confirm.NOT_YOURS:\n            self.answer_callback(callback["id"],\n                                 self.t("chan_confirm_not_yours"))\n            return\n        if verdict != confirm.CLAIMED:',
     'test_telegram_callback_matrix.py'),
    ('…and only the asker cancels a stop question',
     'app/telegram_bot.py',
     '        if _stok and confirm.gate(_pend, _stok, user_id)[0] == \\\n                confirm.NOT_YOURS:',
     '        if False:',
     'test_telegram_callback_matrix.py'),
    ('buttons under a typed command answer to that person only',
     'app/telegram_bot.py',
     '        if owner is None or owner == user_id:\n            return False',
     '        return False',
     'test_telegram_callback_matrix.py'),
    ('…the check runs before any route takes the buttons off',
     'app/telegram_bot.py',
     '        if self._button_refused(callback, data, user_id, msg_id):\n            return\n',
     '',
     'test_telegram_callback_matrix.py'),
    ('…a /status detail remembers who asked',
     'app/telegram_bot.py',
     '        ), asker)\n        return None',
     '        ), None)\n        return None',
     'test_telegram_callback_matrix.py'),
    ('…a /groups detail remembers who asked',
     'app/telegram_bot.py',
     '                user_id if markup else None)\n        if not found:',
     '                None)\n        if not found:',
     'test_telegram_callback_matrix.py'),
    ('…and the restart button after a restore remembers who restored',
     'app/telegram_bot.py',
     ']]} if ok else None)), user_id if ok else None)',
     ']]} if ok else None)), None)',
     'test_telegram_callback_matrix.py'),
    ('…and the Connections page renders a saved Telegram list that is no list as nothing, not a crash',
     'app/web_ui.py',
     '(allow_list(config.telegram_allowed_users)[0] or [])',
     '(config.telegram_allowed_users)',
     'test_settings_post.py'),
    ('…and the Connections page renders a saved Discord list that is no list as nothing, not a crash',
     'app/web_ui.py',
     '(allow_list(config.discord_allowed_users)[0] or [])',
     '(config.discord_allowed_users)',
     'test_settings_post.py'),
    ("an address saved for a channel is read like the send reads it: trailing dot, IPv4-mapped IPv6",
     'app/web_ui.py',
     '    why = link_guard.reason(url, resolve=False)\n',
     '    why = None\n',
     'test_settings_post.py'),
    ("an address that holds the mask without a saved credential is still checked for its host",
     'app/web_ui.py',
     '                    if MASK in _cand and credential_lost(\n',
     '                    if MASK in _cand or credential_lost(\n',
     'test_settings_post.py'),
    ("a row that is updating does not also show the waiting badge (the label test, beside the badge test)",
     'app/web_ui.py',
     '            elif c["name"] in pending_names:\n',
     '            if c["name"] in pending_names:\n',
     'test_updating_label.py'),
    ("a frame origin copied with capitals is the same origin",
     'app/config.py',
     '        tok = tok.lower()\n',
     '        pass\n',
     'test_web_frame_ancestors.py'),
    ("a frame origin copied with a trailing slash is the same origin",
     'app/config.py',
     '        if tok.endswith("/") and len(tok) > 1:\n            tok = tok[:-1]\n',
     '        pass\n',
     'test_web_frame_ancestors.py'),
    ("a cron range written backwards with a step (10-5/2) is refused",
     'app/scheduler.py',
     '                if int(start_s) > int(end_s):\n                    raise ValueError("backwards")\n                if int(step_part) == 0:\n',
     '                if int(step_part) == 0:\n',
     'test_schedule_wizard_backup.py'),
    ("a host list that throws as the scheduler starts does not end its thread",
     'app/scheduler.py',
     '                    except Exception as e:                  # noqa: BLE001\n                        print(f"Monitors not started yet',
     '                    except KeyboardInterrupt as e:\n                        print(f"Monitors not started yet',
     'test_schedule_wizard_backup.py'),
    ("the monitors are built in a later round once the host list answers",
     'app/scheduler.py',
     '                if not monitors_built:\n',
     '                if False:\n',
     'test_schedule_wizard_backup.py'),
    ("a failure on a host's last container that another host follows goes out under that host's own closing line",
     'app/telegram_bot.py',
     '                        if status.release(_said):\n',
     '                        if status.release():\n',
     'test_queue_progress.py'),
    ("release says the held lines under the given closing line in one message",
     'app/live_status.py',
     '            if head and lines:\n',
     '            if False:\n',
     'test_live_status.py'),
    ('a list that lets nobody in shows a warning and a clear button on the Connections page',
     'app/web_ui.py',
     '                if not allow_list(getattr(config, key))[1]:\n                    return ""\n                # With names in the environment',
     '                if True:\n                    return ""\n                # With names in the environment',
     'test_settings_post.py'),
    ('…and its help text does not say "leave empty to allow anyone"',
     'app/web_ui.py',
     '                if allow_list(getattr(config, key))[1]:\n                    return ""\n                # With names',
     '                if False:\n                    return ""\n                # With names',
     'test_settings_post.py'),
    ('the Telegram clear button empties that list',
     'app/web_ui.py',
     '                if "telegram_allowed_users_clear" in params:\n',
     '                if False:\n',
     'test_settings_post.py'),
    ('the Discord clear button empties that list',
     'app/web_ui.py',
     '                if "discord_allowed_users_clear" in params:\n',
     '                if False:\n',
     'test_settings_post.py'),
    ('Enter in a Connections field presses the unnamed save button, not a clear button',
     'app/web_ui.py',
     '<button type="submit" form="conn-form" tabindex="-1" aria-hidden="true" data-default-save\n',
     '<button type="button" form="conn-form" tabindex="-1" aria-hidden="true" data-default-save\n',
     'test_settings_post.py'),
    ('the nobody-list warning stays visible in simple mode',
     'app/web_ui.py',
     '  {allow_nobody_row("telegram_allowed_users")}\n</div>\n',
     '  <div class="adv-only">{allow_nobody_row("telegram_allowed_users")}</div>\n</div>\n',
     'test_settings_post.py'),
    ('B4b fix: the Discord nobody-list warning stays visible in simple mode',
     'app/web_ui.py',
     '  {allow_nobody_row("discord_allowed_users")}\n',
     '  <div class="adv-only">{allow_nobody_row("discord_allowed_users")}</div>\n',
     'test_settings_post.py'),
    ('B4b fix: the nobody-list warning points at the button, not at emptying the field',
     'app/lang/de.json',
     'oder nimm den Knopf darunter, damit alle hineinkommen.',
     'oder leere sie, damit alle hineinkommen.',
     'test_settings_post.py'),
    ('B4b fix: the confirm dialog appends the pressed button to the form',
     'app/static/app.js',
     '                    form.appendChild(h);\n',
     '',
     'test_settings_post.py'),
    ('B4b fix: …and before it submits, not after',
     'app/static/app.js',
     '                    form.appendChild(h);\n                }\n                form.submit();\n',
     '                }\n                form.submit();\n                form.appendChild(h);\n',
     'test_settings_post.py'),
    ('the no-channel confirm keeps the pressed button in its submit',
     'app/static/app.js',
     'h.type = \'hidden\'; h.name = sub.name; h.value = sub.value;',
     'h.type = \'hidden\'; h.name = \'x\'; h.value = sub.value;',
     'test_settings_post.py'),
    ('a restore of a list of blank entries over an open list is taken as it is, like a load',
     'app/config.py',
     '            and _lets_everyone_in(current, key)):\n',
     '            and _lets_everyone_in(current, key)\n            and [u for u in value if not _blank(u)]):\n',
     'test_allow_list_restore_matrix.py'),
    ('the Telegram log line points to the clear button',
     'app/config.py',
     "            f'(allow everyone)\\' button under Connections in the web UI.')\n",
     "            f'clear it, under Connections in the web UI.')\n",
     'test_allow_list_gate.py'),
    ('the Discord log line points to the clear button',
     'app/config.py',
     "            f'edit \"{key}\": [] there and restart, or use the \\'Clear list '\n",
     "            f'edit \"{key}\": [] there and restart, or use the \\'Clear it '\n",
     'test_allow_list_gate.py'),
    ('a saved allow list of empty text is no usable entry on a load',
     'app/config.py',
     '            if not names and key in OPEN_WHEN_EMPTY:\n',
     '            if False:\n',
     'test_allow_list_gate.py'),
    ('a Cancel from before the upgrade leaves other people\'s offers alone',
     'app/telegram_bot.py',
     '        if _stok:\n            _pend.pop(_stok, None)\n',
     '        if _stok:\n            _pend.pop(_stok, None)\n        else:\n            _pend.clear()\n',
     'test_telegram_callback_matrix.py'),
    ("a saved empty allow list does not override the environment's names",
     'app/config.py',
     '            and allow_list(env_value)[0]):\n',
     '            and False):\n',
     'test_allow_list_env.py'),
    ('a saved allow list with names still wins over the environment',
     'app/config.py',
     '    if (key in OPEN_WHEN_EMPTY and isinstance(value, list) and not value\n',
     '    if (key in OPEN_WHEN_EMPTY and isinstance(value, list)\n',
     'test_allow_list_env.py'),
    ("a load keeps the environment's names over a saved empty allow list",
     'app/config.py',
     '        kept = env_allow_kept(key, got, getattr(self, key, None), self)\n',
     '        kept = got\n',
     'test_allow_list_env.py'),
    ("the start log says the environment's allow list stays in force",
     'app/config.py',
     '                  f"{PERSISTENT_ENV_VARS[key]} from the environment stays "\n',
     '                  f"{PERSISTENT_ENV_VARS[key]} from the environment "\n',
     'test_allow_list_env.py'),
    ("a boot restore keeps the environment's names over an empty allow list",
     'app/config.py',
     '            got = env_allow_kept(key, got, getattr(self, key, None), self)\n',
     '            pass\n',
     'test_allow_list_env.py'),
    ("a restore keeps the environment's names over an empty allow list",
     'app/backup.py',
     '                    values[key] = env_allow_kept(\n',
     '                    values[key] = (lambda k, g, *_: g)(\n',
     'test_allow_list_env.py'),
    ("the Telegram field saved empty keeps the environment's names",
     'app/web_ui.py',
     '                config.telegram_allowed_users = env_allow_kept(\n',
     '                config.telegram_allowed_users = (lambda k, g, *_: g)(\n',
     'test_allow_list_env.py'),
    ("the Discord field saved empty keeps the environment's names",
     'app/web_ui.py',
     '                _users = env_allow_kept("discord_allowed_users", _users,\n',
     '                _users = (lambda k, g, *_: g)("discord_allowed_users", _users,\n',
     'test_allow_list_env.py'),
    # A4 (12.12.): wording that fits every setup, and no mark from a refused save.
    ('the nobody-list log line names settings.json and the key as the source',
     'app/config.py',
     "            f'from \"{key}\" in settings.json (a saved value outranks {var}). '\n",
     "            f'from the environment (a saved value outranks {var}). '\n",
     'test_allow_list_gate.py'),
    ('the nobody-list log line gives the edit that lets everyone in',
     'app/config.py',
     "            f'edit \"{key}\": [] there and restart, or use the \\'Clear list '\n",
     "            f'edit it there and restart, or use the \\'Clear list '\n",
     'test_allow_list_gate.py'),
    ("the nobody-list log line says the environment's list applies when it has names",
     'app/config.py',
     '    if allow_list((getattr(owner, "_env_seeded", None) or {}).get(key))[0]:\n',
     '    if False:\n',
     'test_allow_list_gate.py'),
    ('the allowed-users hint does not promise "anyone" while the environment has names',
     'app/web_ui.py',
     '                               or {}).get(key))[0]:\n                    from config import PERSISTENT_ENV_VARS\n                    return help_(',
     '                               or {}).get(key))[0] and False:\n                    from config import PERSISTENT_ENV_VARS\n                    return help_(',
     'test_allow_list_env.py'),
    ('a refused Connections save leaves no environment mark on the Discord list',
     'app/web_ui.py',
     '                _users = env_allow_kept("discord_allowed_users", _users,\n                                        _discord_env)\n',
     '                _users = env_allow_kept("discord_allowed_users", _users,\n                                        _discord_env, config)\n',
     'test_allow_list_env.py'),
    ('a Connections save that goes through marks the Discord list as the environment\'s',
     'app/web_ui.py',
     '                env_allow_kept("discord_allowed_users", _users_asked,\n                               _discord_env, config)\n',
     '                pass\n',
     'test_allow_list_env.py'),
    ('a restore rolled back takes its environment mark back too',
     'app/backup.py',
     '                config._allow_from_env = marks_before\n',
     '                pass\n',
     'test_allow_list_env.py'),
    ('a restore that goes through marks the list as the environment\'s',
     'app/backup.py',
     '            for key, got in from_env:\n',
     '            for key, got in ():\n',
     'test_allow_list_env.py'),
    ("the Connections page says the environment's allow list is in force",
     'app/web_ui.py',
     '                if not names or allow_list(getattr(config, key))[0] != names:\n',
     '                if True:\n',
     'test_allow_list_env.py'),
    ("a save does not write the environment's names in place of a saved empty allow list",
     'app/config.py',
     '            if key in getattr(self, "_allow_from_env", ()):\n',
     '            if False:\n',
     'test_allow_list_env.py'),
    ("names typed after a substitution are written, whatever the environment says",
     'app/config.py',
     '                if value == (getattr(self, "_env_seeded", None)\n',
     '                if True or (getattr(self, "_env_seeded", None)\n',
     'test_allow_list_env.py'),
    ("a list typed over a substitution ends the note, so the environment's own name typed later is written",
     'app/config.py',
     '                self._allow_from_env.discard(key)\n',
     '                pass\n',
     'test_allow_list_env.py'),
    ("a list that lets nobody in says that clearing it brings the environment's list, not everyone",
     'app/web_ui.py',
     '                               or {}).get(key))[0]:\n                    from config import PERSISTENT_ENV_VARS\n                    text = _e(',
     '                               or {}).get(key))[0] and False:\n                    from config import PERSISTENT_ENV_VARS\n                    text = _e(',
     'test_allow_list_env.py'),
    ("the environment's names standing in for a saved empty allow list are noted",
     'app/config.py',
     '        if owner is not None:\n',
     '        if False:\n',
     'test_allow_list_env.py'),
    ("the page says the environment's list is in force only where it stands in",
     'app/web_ui.py',
     '                if key not in getattr(config, "_allow_from_env", ()):\n',
     '                if False:\n',
     'test_allow_list_env.py'),
    ('a failed restore puts the "no password" choice back too',
     'app/backup.py',
     '            for key in list(values) + ["web_auth_disabled"]:\n',
     '            for key in list(values):\n',
     'test_restore_transaction.py'),
    ('a stray non-object in audit.json does not stop the log',
     'app/audit.py',
     '    if isinstance(entry, dict) and entry.get("action") == "/login":\n',
     '    if entry.get("action") == "/login":\n',
     'test_audit_one_file.py'),
    ('Telegram says a failed restore\'s sentence whole',
     'app/telegram_bot.py',
     '            return self.t("restore_failed", error=str(e)), False\n',
     '            return self.t("restore_failed", error=str(e)[:150]), False\n',
     'test_restore_transaction.py'),
    ('…and so does Discord',
     'app/discord_bot.py',
     '            return self.t("restore_failed", error=str(e))\n',
     '            return self.t("restore_failed", error=str(e)[:150])\n',
     'test_restore_transaction.py'),
    ('"could not be put back" does not say nothing was restored',
     'app/lang/en.json',
     '"restore_rollback_failed": "Only partly undone: ',
     '"restore_rollback_failed": "Nothing was restored: ',
     'test_restore_transaction.py'),

    # S7: the build pipeline and what docs/security.md says about it.
    ('the action handed the Docker Hub token is pinned to a commit',
     '.github/workflows/dockerhub-description.yml',
     _pin_line('.github/workflows/dockerhub-description.yml',
               'peter-evans/dockerhub-description'),
     '        uses: peter-evans/dockerhub-description@v4\n',
     'test_build_pipeline_pins.py'),
    ('…and so is the action that builds and pushes the image',
     '.github/workflows/docker-publish.yml',
     _pin_line('.github/workflows/docker-publish.yml',
               'docker/build-push-action'),
     '        uses: docker/build-push-action@v7\n',
     'test_build_pipeline_pins.py'),
    ('…and the checkout in CI',
     '.github/workflows/ci.yml',
     '    # 5 s on 29.11.2026.\n    timeout-minutes: 10\n    steps:\n      - name: Checkout\n'
     + _pin_line('.github/workflows/ci.yml', 'actions/checkout'),
     '    # 5 s on 29.11.2026.\n    timeout-minutes: 10\n    steps:\n      - name: Checkout\n        uses: actions/checkout@v4\n',
     'test_build_pipeline_pins.py'),
    ('CI runs with a read-only token',
     '.github/workflows/ci.yml',
     'permissions:\n  contents: read\n',
     '',
     'test_build_pipeline_pins.py'),
    ('…and so does the Docker Hub description',
     '.github/workflows/dockerhub-description.yml',
     'permissions:\n  contents: read\n',
     '',
     'test_build_pipeline_pins.py'),
    ('…and the publish workflow grants nothing to write by default',
     '.github/workflows/docker-publish.yml',
     'permissions:\n  contents: read\n\n# One publish',
     'permissions:\n  contents: write\n\n# One publish',
     'test_build_pipeline_pins.py'),
    ('the one write is packages, on the job that pushes',
     '.github/workflows/docker-publish.yml',
     '    # 1190 s on 29.11.2026; same headroom as ci.yml.\n',
     '    # 1190 s on 29.11.2026; same headroom as ci.yml.\n    permissions:\n      packages: write\n',
     'test_build_pipeline_pins.py'),
    ('the image push job has a timeout',
     '.github/workflows/docker-publish.yml',
     '    timeout-minutes: 30\n',
     '',
     'test_build_pipeline_pins.py'),
    ('…and so does the suite in CI',
     '.github/workflows/ci.yml',
     '    timeout-minutes: 60\n',
     '',
     'test_build_pipeline_pins.py'),
    ('CI runs in a concurrency group',
     '.github/workflows/ci.yml',
     "concurrency:\n  group: ci-${{ github.event_name == 'pull_request' && github.ref || github.sha }}\n",
     "concurrency:\n",
     'test_build_pipeline_pins.py'),
    ('…and on main by commit, so a waiting run is not cancelled by the next push',
     '.github/workflows/ci.yml',
     "  group: ci-${{ github.event_name == 'pull_request' && github.ref || github.sha }}\n",
     "  group: ci-${{ github.ref }}\n",
     'test_build_pipeline_pins.py'),
    ('a publish run is never cancelled half way',
     '.github/workflows/docker-publish.yml',
     '  cancel-in-progress: false\n',
     '  cancel-in-progress: true\n',
     'test_build_pipeline_pins.py'),
    ('the image build asks for an SBOM',
     '.github/workflows/docker-publish.yml',
     '          sbom: true\n',
     '',
     'test_build_pipeline_pins.py'),
    ('…and for full provenance',
     '.github/workflows/docker-publish.yml',
     '          provenance: mode=max\n',
     '          provenance: mode=min\n',
     'test_build_pipeline_pins.py'),
    ('…and hands the commit to the Dockerfile',
     '.github/workflows/docker-publish.yml',
     '            REVISION=${{ github.sha }}\n',
     '',
     'test_build_pipeline_pins.py'),
    ('the base image is pinned by digest',
     'Dockerfile',
     'FROM python:3.12-alpine@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89\n',
     'FROM python:3.12-alpine\n',
     'test_build_pipeline_pins.py'),
    ('the image is labelled with the commit it was built from',
     'Dockerfile',
     'LABEL org.opencontainers.image.revision="${REVISION}"\n',
     '',
     'test_build_pipeline_pins.py'),
    ('the build context holds only what the Dockerfile copies',
     '.dockerignore',
     '\n*\n!app\n',
     '\n!app\n',
     'test_build_pipeline_pins.py'),
    ('…and no bytecode from a local run',
     '.dockerignore',
     '**/__pycache__\n**/*.pyc\n',
     '',
     'test_build_pipeline_pins.py'),
    ('…but everything the Dockerfile copies',
     '.dockerignore',
     '!CHANGELOG.md\n',
     '',
     'test_build_pipeline_pins.py'),
    ('security.md does not call the project free of supply-chain risk',
     'docs/security.md',
     '- No third-party Python packages — the standard library and the Docker CLI only. The image and its build have dependencies of their own: the base image is pinned by digest and every GitHub Action by commit, Dependabot proposes the updates and I merge them, and each image published from 3.0.0-beta.2 on carries an SBOM, build provenance, the commit it was built from and a keyless cosign signature (earlier images have none; `cosign verify --certificate-identity-regexp "^https://github.com/amayer1983/docksentry/.github/workflows/docker-publish.yml@refs/tags/v" --certificate-oidc-issuer https://token.actions.githubusercontent.com amayer1983/docksentry:<version>`)\n',
     '- Zero external dependencies — Python standard library + Docker CLI only (no supply-chain risk)\n',
     'test_build_pipeline_pins.py'),
    ('…nor WEB_PASSWORD hashed',
     'docs/security.md',
     '| Set it in the Web UI (stored as a scrypt hash); `WEB_PASSWORD=...` is kept as plain text |',
     '| `WEB_PASSWORD=...` (hashed internally) |',
     'test_build_pipeline_pins.py'),
    ('…and says what CHAT_ID means in a group',
     'docs/security.md',
     '- Only the configured `CHAT_ID` can interact with the Telegram bot. If that is a group, every member of it can, unless `TELEGRAM_ALLOWED_USERS` lists who may (the start says so when it is empty)\n',
     '- Only the configured `CHAT_ID` can interact with the Telegram bot\n',
     'test_build_pipeline_pins.py'),
    ('…and that an ssh connection stays open for five minutes',
     'docs/security.md',
     '(`ControlMaster`, `ControlPersist 300` in the image\'s own ssh_config)',
     '(`ControlMaster` in the image\'s own ssh_config)',
     'test_build_pipeline_pins.py'),

    # S7: the start says what is at $DOCKER_CONFIG/config.json.
    ('the start says when the credentials mount is a directory',
     'app/main.py',
     '    if os.path.isdir(path):\n        return [f"Docker auth: {path} is a directory',
     '    if False:\n        return [f"Docker auth: {path} is a directory',
     'test_docker_auth_line.py'),
    ('…and when there is no file at all',
     'app/main.py',
     '    if not os.path.exists(path):\n        return [f"Docker auth: no credentials at',
     '    if False:\n        return [f"Docker auth: no credentials at',
     'test_docker_auth_line.py'),
    ('…and a file that is not JSON is said, not raised',
     'app/main.py',
     '    except (OSError, ValueError) as e:\n        return [f"Docker auth: {path} could not be read "',
     '    except OSError as e:\n        return [f"Docker auth: {path} could not be read "',
     'test_docker_auth_line.py'),
    ('…and names the registries it has credentials for',
     'app/main.py',
     '    if both:\n        lines.append(f"Docker auth: credentials for "',
     '    if False:\n        lines.append(f"Docker auth: credentials for "',
     'test_docker_auth_line.py'),
    ('…an identity token counts as credentials',
     'app/main.py',
     '_AUTH_FIELDS = ("auth", "identitytoken", "registrytoken", "password")\n',
     '_AUTH_FIELDS = ("auth", "registrytoken", "password")\n',
     'test_docker_auth_line.py'),
    ('…and so does a password field',
     'app/main.py',
     '_AUTH_FIELDS = ("auth", "identitytoken", "registrytoken", "password")\n',
     '_AUTH_FIELDS = ("auth", "identitytoken", "registrytoken")\n',
     'test_docker_auth_line.py'),
    ('…and a registry token',
     'app/main.py',
     '_AUTH_FIELDS = ("auth", "identitytoken", "registrytoken", "password")\n',
     '_AUTH_FIELDS = ("auth", "identitytoken", "password")\n',
     'test_docker_auth_line.py'),
    ('…but an entry with none of them is not',
     'app/main.py',
     '                v.get(k) for k in _AUTH_FIELDS)):\n',
     '                v for k in _AUTH_FIELDS)):\n',
     'test_docker_auth_line.py'),
    ('…never what is stored for them',
     'app/main.py',
     '            both.add(name)\n',
     '            both.add(name + "=" + str(v.get("auth")))\n',
     'test_docker_auth_line.py'),
    ('…and a credential helper the image lacks, with what it does to a pull',
     'app/main.py',
     '        if shutil.which(prog):\n',
     '        if True:\n',
     'test_docker_auth_line.py'),
    # should-fix batch (29.11.): a helper that is there, Docker Hub under
    # a key docker pull does not read, fields only docker pull uses.
    ('…a credential helper the image has is not called missing',
     'app/main.py',
     '        if shutil.which(prog):\n',
     '        if False:\n',
     'test_docker_auth_line.py'),
    ('Docker Hub credentials under a key docker pull does not read are said so',
     'app/main.py',
     '        if name == "docker.io" and key != _HUB_KEY:\n',
     '        if False:\n',
     'test_docker_auth_line.py'),
    ('…and a token docker pull uses but the update check does not is said so',
     'app/main.py',
     '        elif v.get("auth"):\n',
     '        elif True:\n',
     'test_docker_auth_line.py'),
    ('…a per-registry helper too',
     'app/main.py',
     '    per = cfg.get("credHelpers")\n',
     '    per = None\n',
     'test_docker_auth_line.py'),
    ('…and a file with nothing in it as anonymous',
     'app/main.py',
     '    if not lines:\n        lines.append(f"Docker auth: {path} holds no registry',
     '    if False:\n        lines.append(f"Docker auth: {path} holds no registry',
     'test_docker_auth_line.py'),
    ('the start line is printed when no credentials are given',
     'app/main.py',
     '    # Neither: whatever is mounted at $DOCKER_CONFIG/config.json is it.\n    for line in docker_credentials_notes():\n        print(line)\n',
     '',
     'test_docker_auth_line.py'),
    ('…and after DOCKER_AUTH_CONFIG',
     'app/main.py',
     '            print(f"Docker auth: using DOCKER_AUTH_CONFIG={path}")\n            for line in docker_credentials_notes():\n                print(line)\n',
     '            print(f"Docker auth: using DOCKER_AUTH_CONFIG={path}")\n',
     'test_docker_auth_line.py'),

    # S8: the scheduler's loop hands its messages to an outbox, asks the
    # memory of hosts that just failed, pings HEARTBEAT_URL; the helper's
    # log path is quoted; the monitor forgets history that cannot matter.
    ("the scheduler's messages go out on its outbox, not on the loop's thread",
     'app/scheduler.py',
     '        box = getattr(self, "_outbox", None)\n        if box is None:\n            return fn(*args)\n',
     '        box = None\n        if box is None:\n            return fn(*args)\n',
     'test_scheduler_offthread.py'),
    ("…a host that dropped out of the scheduled check is reported off the loop",
     "app/scheduler.py",
     "                    self._post(self._host_failed, host_name, e)\n",
     "                    self._host_failed(host_name, e)\n",
     "test_scheduler_offthread.py"),
    ('…the weekly report is sent off the loop',
     'app/scheduler.py',
     '                            self._post(self._weekly_report,\n                                       maybe_send_weekly_report, t, today)\n',
     '                            self._weekly_report(maybe_send_weekly_report, t, today)\n',
     'test_scheduler_offthread.py'),
    ("…and the weekly report's day is remembered once it went out",
     'app/scheduler.py',
     '            if send(self.config, self.bot, t):\n                self._weekly_sent_date = today\n',
     '            if send(self.config, self.bot, t):\n                pass\n',
     'test_scheduler_offthread.py'),
    ('…the retry of held notifications runs off the loop',
     'app/scheduler.py',
     '        self._post(self._flush_held, key="flush")\n',
     '        self._flush_held()\n',
     'test_scheduler_offthread.py'),
    ('…and a second retry does not queue behind one that is still waiting',
     'app/scheduler.py',
     '        self._post(self._flush_held, key="flush")\n',
     '        self._post(self._flush_held)\n',
     'test_scheduler_offthread.py'),
    ('…the outbox drops a post whose key is already waiting',
     'app/outbox.py',
     '            if key is not None and key in self._keys:\n                return False\n',
     '            if False:\n                return False\n',
     'test_scheduler_offthread.py'),
    ("…and so is the line that says it is back",
     "app/scheduler.py",
     "                    self._post(self._host_recovered, host_name)\n",
     "                    self._host_recovered(host_name)\n",
     "test_scheduler_offthread.py"),
    ('…the report of the cleanup behind a disk warning is sent off the loop',
     'app/scheduler.py',
     '            self._post(self._announce_disk_cleanup, cmsg)\n',
     '            self._announce_disk_cleanup(cmsg)\n',
     'test_scheduler_offthread.py'),
    ("a cleanup after the pass that raises does not end the scheduler",
     'app/scheduler.py',
     '            except Exception as e:\n                print(f"Auto cleanup error: {e}")\n',
     '            except ZeroDivisionError as e:\n                print(f"Auto cleanup error: {e}")\n',
     'test_scheduler_pass_core.py'),
    ("the cron pass closes its status whatever leaves the walk",
     'app/scheduler.py',
     '        finally:\n            self._auto_pass_end(auto_pass)\n\n',
     '        except BaseException:\n            raise\n        self._auto_pass_end(auto_pass)\n\n',
     'test_scheduler_pass_core.py'),
    ("the swap hands the helper the log path quoted",
     'app/selfupdate.py',
     '        run_script = logged_script(update_script, ctx.config.data_dir)\n',
     '        run_script = f"({update_script}) > {ctx.config.data_dir}/selfupdate_helper.log 2>&1"\n',
     'test_selfupdate_logpath.py'),
    ('…the disk warning is sent off the loop',
     'app/scheduler.py',
     '        self._post(self._announce_disk_warning, msg)\n',
     '        self._announce_disk_warning(msg)\n',
     'test_scheduler_offthread.py'),
    ('…the report of the cleanup after automatic updates is sent off the loop',
     'app/scheduler.py',
     '            self._post(self._report_auto_cleanup, ok, msg)\n',
     '            self._report_auto_cleanup(ok, msg)\n',
     'test_scheduler_offthread.py'),
    ('…the scheduler hands its monitors the outbox',
     'app/scheduler.py',
     '                host_name=host_name, post=self._post,\n',
     '                host_name=host_name, post=None,\n',
     'test_scheduler_offthread.py'),
    ('…and a monitor sends through what it was handed',
     'app/monitor.py',
     '        post = getattr(self, "_post", None)\n        if post is None:\n            return fn(*args)\n',
     '        post = None\n        if post is None:\n            return fn(*args)\n',
     'test_scheduler_offthread.py'),
    ('…the crash alert goes through it',
     'app/monitor.py',
     '        self._send(self._deliver, kind, shown, msg)\n',
     '        self._deliver(kind, shown, msg)\n',
     'test_scheduler_offthread.py'),
    ("…and so does a host's digest",
     'app/monitor.py',
     '        self._send(self._deliver_mass, host, msg, msg_nofile,\n                   send_doc if will_attach else None, body)\n',
     '        self._deliver_mass(host, msg, msg_nofile,\n                   send_doc if will_attach else None, body)\n',
     'test_scheduler_offthread.py'),
    ('the outbox runs its posts in the order they came',
     'app/outbox.py',
     '                fn, args, kwargs, key = self._items.popleft()\n',
     '                fn, args, kwargs, key = self._items.pop()\n',
     'test_scheduler_offthread.py'),
    ('…a send that raises does not end the outbox',
     'app/outbox.py',
     '            except Exception as e:                          # noqa: BLE001\n                self.log(f"{self.name}: a send failed: {e}")\n',
     '            except Exception as e:                          # noqa: BLE001\n                return\n',
     'test_scheduler_offthread.py'),
    ('…and past its bound the oldest goes',
     'app/outbox.py',
     '            if len(self._items) >= self.max_queued:\n',
     '            if False:\n',
     'test_scheduler_offthread.py'),
    ('a stop gives the messages on their way a moment',
     'app/scheduler.py',
     '            box.drain(self.STOP_GRACE)\n',
     '            pass\n',
     'test_scheduler_offthread.py'),
    ('the scheduled check asks a host in its cooldown all the same (F1)',
     'app/scheduler.py',
     '            checker_for=lambda _h: checker, use_cache=True, ask_dead=True,\n',
     '            checker_for=lambda _h: checker, use_cache=True, ask_dead=False,\n',
     'test_scheduler_dead_hosts.py'),
    ("…it finds the host behind a check's name",
     'app/scheduler.py',
     '            return get(host_name)\n',
     '            return None\n',
     'test_scheduler_dead_hosts.py'),
    ("…and a host's failure in the walk is the pass's failure",
     'app/scheduler.py',
     '        if walk and walk[0].error is not None:\n            raise walk[0].error\n',
     '        if walk and walk[0].error is not None:\n            return None\n',
     'test_scheduler_dead_hosts.py'),
    ('the monitor skips a remote host in its cooldown',
     'app/monitor.py',
     '        if self._skip_dead_host():\n            return []\n',
     '        if False:\n            return []\n',
     'test_scheduler_dead_hosts.py'),
    ("…and leaves each round's outcome in the memory",
     'app/monitor.py',
     '            _hosts.remember(host, errfmt.clip(words) if words else None)\n',
     '            pass\n',
     'test_scheduler_dead_hosts.py'),
    ('…a host that answered the monitor is forgotten',
     'app/monitor.py',
     '            _hosts.remember(host, errfmt.clip(words) if words else None)\n',
     '            _hosts.remember(host, errfmt.clip(words)) if words else None\n',
     'test_scheduler_dead_hosts.py'),
    ('…a listing that times out counts against the host',
     'app/monitor.py',
     '            self._unanswered = str(e)\n',
     '            pass\n',
     'test_scheduler_dead_hosts.py'),
    ('…and so does one that exits non-zero, with its words',
     'app/monitor.py',
     '                self._unanswered = ((ps.stderr or "").strip()\n                                    or f"exit code {ps.returncode}")\n',
     '                pass\n',
     'test_scheduler_dead_hosts.py'),
    ('the scheduler hands each monitor its host',
     'app/scheduler.py',
     '                host=self._host_named(host_name))\n',
     '                host=None)\n',
     'test_scheduler_dead_hosts.py'),
    ('the loop pings the heartbeat on every round',
     'app/scheduler.py',
     '                    beat.beat()\n',
     '                    pass\n',
     'test_heartbeat.py'),
    ('…the scheduler builds it from the config',
     'app/scheduler.py',
     '        self._heartbeat = heartbeat.from_config(config)\n',
     '        self._heartbeat = None\n',
     'test_heartbeat.py'),
    ('…HEARTBEAT_URL is read from the environment',
     'app/config.py',
     '            heartbeat_url=_env("HEARTBEAT_URL").strip(),\n',
     '            heartbeat_url="",\n',
     'test_heartbeat.py'),
    ("…HEARTBEAT_INTERVAL is held to 30–86400 at the environment's door",
     'app/config.py',
     '                _env("HEARTBEAT_INTERVAL", "60"), 30, 86400, 60,\n',
     '                _env("HEARTBEAT_INTERVAL", "60"), 1, 10 ** 9, 60,\n',
     'test_heartbeat.py'),
    ('…and wherever else the interval comes from',
     'app/heartbeat.py',
     '    interval = max(MIN_INTERVAL, min(interval, MAX_INTERVAL))\n',
     '    pass\n',
     'test_heartbeat.py'),
    ('…a ping at most once per interval',
     'app/heartbeat.py',
     '            if self._last is not None and now - self._last < self.interval:\n                return False\n',
     '            if False:\n                return False\n',
     'test_heartbeat.py'),
    ('…the next ping waits for one still out',
     'app/heartbeat.py',
     '            if running is not None and running.is_alive():\n                return False\n',
     '            if False:\n                return False\n',
     'test_heartbeat.py'),
    ("…and a ping never runs on the loop's thread",
     'app/heartbeat.py',
     '            self._running = self._spawn(self._ping)\n',
     '            self._running = self._ping()\n',
     'test_heartbeat.py'),
    ('…off while the URL is unset',
     'app/heartbeat.py',
     '    url = usable_url(getattr(config, "heartbeat_url", "") or "")\n    if not url:\n        return None\n',
     '    url = usable_url(getattr(config, "heartbeat_url", "") or "")\n',
     'test_heartbeat.py'),
    ('…only http(s)',
     'app/heartbeat.py',
     '    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:\n',
     '    if not parsed.hostname:\n',
     'test_heartbeat.py'),
    ('…the log names the host, never the URL',
     'app/heartbeat.py',
     '        return f"{parsed.scheme}://{parsed.hostname}/…"\n',
     '        return url\n',
     'test_heartbeat.py'),
    ('…a monitor that is down is said once',
     'app/heartbeat.py',
     '        elif not ok and not self._failing:\n',
     '        elif not ok:\n',
     'test_heartbeat.py'),
    ('…and its recovery once',
     'app/heartbeat.py',
     '        if ok and self._failing:\n',
     '        if False:\n',
     'test_heartbeat.py'),
    ('…and the start says where it goes',
     'app/main.py',
     '        line = heartbeat.startup_line(config)\n        if line:\n            print(line)\n',
     '        line = heartbeat.startup_line(config)\n',
     'test_heartbeat.py'),
    ("the self-update helper's log path is quoted for the shell",
     'app/selfupdate.py',
     '    return f"({update_script}) > {shlex.quote(logpath)} 2>&1"\n',
     '    return f"({update_script}) > {logpath} 2>&1"\n',
     'test_selfupdate_logpath.py'),
    ('the monitor forgets alert history that can no longer matter',
     'app/monitor.py',
     '        self._forget_quiet(now_ts)\n',
     '        pass\n',
     'test_monitor_memory.py'),
    ('…only what has been quiet longer than the longest wait',
     'app/monitor.py',
     '                 if now_ts - ts > self.MAX_COOLDOWN_SECONDS]\n',
     '                 if now_ts - ts > self.COOLDOWN_SECONDS]\n',
     'test_monitor_memory.py'),
    ('…and its streak with it',
     'app/monitor.py',
     '            self._alert_streak.pop(key, None)\n',
     '            pass\n',
     'test_monitor_memory.py'),

    # ── K1: /groups, /events, /settings, /hosts decided in the core ──
    ("the event log has one reader: a stray byte is no events in every channel",
     "app/readouts.py",
     '    except (ValueError, OSError):\n        return []\n',
     '    except (json.JSONDecodeError, OSError):\n        return []\n',
     "test_readouts_core.py"),
    ("…and a log of `null` is none, not None",
     "app/readouts.py",
     "            return json.load(f) or []\n",
     "            return json.load(f)\n",
     "test_readouts_core.py"),
    ("events are shown newest first",
     "app/readouts.py",
     "    return list(reversed(events[-limit:]))\n",
     "    return list(events[-limit:])\n",
     "test_readouts_core.py"),
    ("…and only the last ones up to the limit",
     "app/readouts.py",
     "    return list(reversed(events[-limit:]))\n",
     "    return list(reversed(events))\n",
     "test_readouts_core.py"),
    ("Discord leaves out what in the log is not an event",
     "app/readouts.py",
     "    return [e for e in events if isinstance(e, dict)]\n",
     "    return list(events)\n",
     "test_readouts_core.py"),
    ("an event no key fits still says its kind and container",
     "app/readouts.py",
     "        return f\"{kind}: {ev.get('container', '?')}\"\n",
     "        return kind\n",
     "test_readouts_core.py"),
    ("an event is worded by its live alert's key",
     "app/readouts.py",
     '        return t(f"monitor_{kind}", name=ev.get("container", "?"),\n',
     '        return t(f"monitor_{kind}", name="?",\n',
     "test_readouts_core.py"),
    ("the history's resource lines keep the moment they were taken",
     "app/readouts.py",
     '    when = "" if res.get("at", "death") == "death" else "_after"\n',
     '    when = ""\n',
     "test_readouts_core.py"),
    ("…the idle-CPU line only stands in for a missing CPU list",
     "app/readouts.py",
     '    if not res.get("cpu") and res.get("cpu_quiet"):\n',
     '    if res.get("cpu_quiet"):\n',
     "test_readouts_core.py"),
    ("…and the victim line names the container",
     "app/readouts.py",
     '            out.append((tkey, {"state": res[key],\n'
     '                               "name": ev.get("container", "?")}))\n',
     '            out.append((tkey, {"state": res[key],\n'
     '                               "name": "?"}))\n',
     "test_readouts_core.py"),
    ("a group without a name is listed by its id",
     "app/readouts.py",
     '    return GroupRow(gid, g.get("name", gid),\n',
     '    return GroupRow(gid, g.get("name", ""),\n',
     "test_readouts_core.py"),
    ("a group has a head only with two members or more",
     "app/readouts.py",
     "        return self.members[0] if len(self.members) > 1 else None\n",
     "        return self.members[0] if self.members else None\n",
     "test_readouts_core.py"),
    ("/groups <name> matches the name whatever its case",
     "app/readouts.py",
     "    al = arg.strip().lower()\n",
     "    al = arg.strip()\n",
     "test_readouts_core.py"),
    ("…and a partial only when it is unique",
     "app/readouts.py",
     "    return partial[0] if len(partial) == 1 else (None, None)\n",
     "    return partial[0] if partial else (None, None)\n",
     "test_readouts_core.py"),
    ("a remote group's members are asked on their own host",
     "app/readouts.py",
     '    return host is not None and not getattr(host, "is_local", False)\n',
     "    return False\n",
     "test_readouts_core.py"),
    ("the restart-dependents button only for a local group",
     "app/readouts.py",
     "        rd and len(members) > 1 and not remote)\n",
     "        rd and len(members) > 1)\n",
     "test_readouts_core.py"),
    ("…and never for a group of one",
     "app/readouts.py",
     "        rd and len(members) > 1 and not remote)\n",
     "        rd and not remote)\n",
     "test_readouts_core.py"),
    ("a group's detail says who is up",
     "app/readouts.py",
     "        tuple(GroupMember(m, m in running, i == 0 and len(members) > 1)\n",
     "        tuple(GroupMember(m, True, i == 0 and len(members) > 1)\n",
     "test_readouts_core.py"),
    ("/settings names the managed hosts when there are several",
     "app/readouts.py",
     "        tuple(hosts.names) if multi else ())\n",
     "        ())\n",
     "test_readouts_core.py"),
    ("/settings says whether debug is on",
     "app/readouts.py",
     '        bool(getattr(config, "debug", False)),\n',
     "        True,\n",
     "test_readouts_core.py"),
    ("/settings says whether maintenance is on",
     "app/readouts.py",
     '        return bool(get_state(config).get("active"))\n',
     "        return False\n",
     "test_readouts_core.py"),
    ("/hosts says where each host is",
     "app/readouts.py",
     '    return [HostRow(h.name, "local" if h.is_local else h.endpoint,\n',
     '    return [HostRow(h.name, h.endpoint,\n',
     "test_readouts_core.py"),
    ("…and on one host that it manages one",
     "app/readouts.py",
     '    if not hosts or not getattr(hosts, "is_multi", False):\n        return None\n',
     '    if not hosts:\n        return None\n',
     "test_readouts_core.py"),
    ("/hosts check with a host's name dials its endpoint (the core's lookup)",
     "app/readouts.py",
     "            return h.endpoint\n",
     "            pass\n",
     "test_readouts_core.py"),
    ("the Web event card shows the resource lines",
     "app/web_ui.py",
     "                        for tkey, arg in readouts.resource_lines(ev))\n",
     "                        for tkey, arg in [])\n",
     "test_readouts_core.py"),
    ("Telegram's group detail offers the button the core decided on",
     "app/telegram_bot.py",
     "        if d.offer_restart:\n",
     "        if True:\n",
     "test_readouts_core.py"),
    ("Discord's /settings shows the maintenance state the core read",
     "app/discord_bot.py",
     "                            state=on_off(readouts.maintenance_on(cfg))))\n",
     "                            state=on_off(False)))\n",
     "test_readouts_core.py"),
    # K2: /audit, the dry run and /checkimages decided in readouts.
    ('the self-audit leaves a readable Compose file unsaid',
     'app/readouts.py',
     '                           if kind != "compose_ok"))\n',
     '                           if True))\n',
     'test_readouts_preview.py'),
    ('the self-audit survives a listing that fails',
     'app/readouts.py',
     '    except Exception:                               # noqa: BLE001\n        names = []\n',
     '    except ValueError:\n        names = []\n',
     'test_readouts_preview.py'),
    ('the self-audit looks only at containers with a name',
     'app/readouts.py',
     '                 if c.get("name")]\n',
     '                 ]\n',
     'test_readouts_preview.py'),
    ('/audit lists the fields skipped on purpose first',
     'app/readouts.py',
     '_AUDIT_SECTIONS = (("audit_section_dropped", "HostConfig", "host_dropped"),\n                   ("audit_section_host", "HostConfig", "host_unknown"),\n',
     '_AUDIT_SECTIONS = (("audit_section_host", "HostConfig", "host_unknown"),\n                   ("audit_section_dropped", "HostConfig", "host_dropped"),\n',
     'test_readouts_preview.py'),
    ('/audit leaves an empty section out',
     'app/readouts.py',
     '              if findings.get(which)),\n',
     '              ),\n',
     'test_readouts_preview.py'),
    ('/audit asks for a report about an unknown Config field too',
     'app/readouts.py',
     '        bool(findings.get("host_unknown") or findings.get("config_unknown")))\n',
     '        bool(findings.get("host_unknown")))\n',
     'test_readouts_preview.py'),
    ('/audit says clean when no section has a field',
     'app/readouts.py',
     '        return not self.sections\n',
     '        return False\n',
     'test_readouts_preview.py'),
    ('/checkimages reads DISK_WARN_AUTO_CLEANUP',
     'app/readouts.py',
     '    return bool(getattr(config, "disk_warn_auto_cleanup", False))\n',
     '    return False\n',
     'test_readouts_preview.py'),
    ('/checkimages says nothing to free at 0 bytes',
     'app/readouts.py',
     '        return self.bytes <= 0\n',
     '        return self.bytes < 0\n',
     'test_readouts_preview.py'),
    ('/checkimages mentions the grace period only when it holds images back',
     'app/readouts.py',
     '        if not (self.grace and self.grace[1]):\n',
     '        if not self.grace:\n',
     'test_readouts_preview.py'),
    ('/checkimages counts the held images out of all unused ones',
     'app/readouts.py',
     '        return held, prunable + held, hours\n',
     '        return held, prunable, hours\n',
     'test_readouts_preview.py'),
    ('/checkimages closes without a hint when nothing can be freed',
     'app/readouts.py',
     '    if total <= 0:\n        return None\n',
     '    if total < 0:\n        return None\n',
     'test_readouts_preview.py'),
    ('/checkimages tells auto-cleanup from run-it-yourself',
     'app/readouts.py',
     '    return "auto" if auto_cleanup else "manual"\n',
     '    return "manual"\n',
     'test_readouts_preview.py'),
    # F5 (A11): the dry run asks the update's own `compose_route`.
    ('the dry run says Compose only when the update goes through Compose',
     'app/readouts.py',
     '                         u.get("compose_dir"))[1] == "compose":\n',
     '                         u.get("compose_dir"))[1] != "plain":\n',
     'test_scope_parity.py'),
    ("the dry run restarts dependents only behind a group's head",
     'app/readouts.py',
     '        if gp and gp[1] == 0 and gp[3] and len(gp[2]) > 1:\n',
     '        if gp and gp[3] and len(gp[2]) > 1:\n',
     'test_readouts_preview.py'),
    ('the dry run restarts dependents only where the group says so',
     'app/readouts.py',
     '        if gp and gp[1] == 0 and gp[3] and len(gp[2]) > 1:\n',
     '        if gp and gp[1] == 0 and len(gp[2]) > 1:\n',
     'test_readouts_preview.py'),
    ('the dry run survives a tag lookup that raises',
     'app/readouts.py',
     '        except Exception:                           # noqa: BLE001\n            pass\n        steps.append(',
     '        except ValueError:\n            pass\n        steps.append(',
     'test_readouts_preview.py'),
    ('the dry run names a major jump only when there is one',
     'app/readouts.py',
     '            if jump:\n                major = (current, candidate)\n',
     '            if True:\n                major = (current, candidate)\n',
     'test_readouts_preview.py'),
    ("the dry run reads each host's own groups",
     'app/readouts.py',
     '                group_for[(host, cname)] = (\n',
     '                group_for[("local", cname)] = (\n',
     'test_readouts_preview.py'),
    ("the dry run reads each host's groups once",
     'app/readouts.py',
     '        if host in seen:\n            continue\n',
     '        if False:\n            continue\n',
     'test_readouts_preview.py'),
    ("Telegram's /audit names the inspect block in front of each field",
     'app/telegram_bot.py',
     '            lines.extend(f"  • `{section.block}.{k}`"\n',
     '            lines.extend(f"  • `{k}`"\n',
     'test_readouts_preview.py'),
    ("Discord's /audit lists each section's fields",
     'app/discord_bot.py',
     '            out += [f"  • `{k}`" for k in section.fields]\n',
     '            pass\n',
     'test_readouts_preview.py'),
    ("Telegram's bare /audit looks at the host it was handed",
     'app/telegram_bot.py',
     '        a = readouts.self_audit(checker)\n',
     '        a = readouts.self_audit(None)\n',
     'test_readouts_preview.py'),
    ("Discord's bare /audit looks at its own checker",
     'app/discord_bot.py',
     '        a = readouts.self_audit(self.checker)\n',
     '        a = readouts.self_audit(None)\n',
     'test_readouts_preview.py'),
    ("Telegram's /checkimages reads the auto-cleanup setting",
     'app/telegram_bot.py',
     '        auto_on = readouts.auto_cleanup_on(self.config)\n',
     '        auto_on = False\n',
     'test_readouts_preview.py'),
    ("Telegram's /checkimages says nothing to free on its own",
     'app/telegram_bot.py',
     '        if v.empty:\n            return self.t("checkimages_none")\n',
     '        if False:\n            return self.t("checkimages_none")\n',
     'test_readouts_preview.py'),
    ("Telegram's /checkimages shows what the grace period holds back",
     'app/telegram_bot.py',
     '        if v.held:\n',
     '        if False:\n',
     'test_readouts_preview.py'),
    ("Discord's /checkimages closes with the core's hint",
     'app/discord_bot.py',
     '        if hint is not None:\n',
     '        if False:\n',
     'test_readouts_preview.py'),
    ("Telegram's dry run shows the Compose path",
     'app/telegram_bot.py',
     '            if step.compose_service:\n',
     '            if False:\n',
     'test_readouts_preview.py'),
    ("Telegram's dry run shows the dependents",
     'app/telegram_bot.py',
     '            if step.dependents:\n',
     '            if False:\n',
     'test_readouts_preview.py'),
    ("Telegram's dry run shows the major jump",
     'app/telegram_bot.py',
     '            if step.major:\n',
     '            if False:\n',
     'test_readouts_preview.py'),
    ("Telegram's dry run reads each update's own host's groups",
     'app/telegram_bot.py',
     '            updates, store_for=lambda h: host_store(self, h),\n',
     '            updates, store_for=lambda h: host_store(self, "local"),\n',
     'test_readouts_preview.py'),
    # ── K3: update results as data (update_result) ──
    ("an update's Result says whether it worked",
     'app/update_result.py',
     '    return Result(kind=UPDATED if success else FAILED,\n',
     '    return Result(kind=UPDATED,\n',
     'test_result_lines.py'),
    ("…and carries the release link of its entry",
     'app/update_result.py',
     '                  link=entry.get("source_url") or "",\n                  detail=str(msg), change=getattr',
     '                  link="",\n                  detail=str(msg), change=getattr',
     'test_result_lines.py'),
    ("…and the change its checker measured",
     'app/update_result.py',
     '                  detail=str(msg), change=getattr(msg, "change", None),\n',
     '                  detail=str(msg), change=None,\n',
     'test_result_lines.py'),
    ("the closing count counts each container's outcome",
     'app/update_result.py',
     '        if self.kind in COUNTED:\n            return self.kind\n',
     '        if self.kind in COUNTED:\n            return None\n',
     'test_result_lines.py'),
    ("…and a group head's failed dependents as a failure, as before",
     'app/update_result.py',
     '            return GLYPHS.get((self.text or "").strip()[:1]) \\\n',
     '            return None and GLYPHS.get((self.text or "").strip()[:1]) \\\n',
     'test_result_lines.py'),
    ("…reading a batch's line by its Result, not by its glyph",
     'app/update_result.py',
     '    if r is not None:\n        return r.counted\n',
     '    if r is not None and False:\n        return r.counted\n',
     'test_result_lines.py'),
    ("the engine's count goes through the shared counting",
     'app/update_engine.py',
     '        return update_result.count(results)\n',
     '        return {}\n',
     'test_v260_batch.py'),
    # ── K3: Telegram's words (result_render) ──
    ("a result line names a remote host",
     'app/result_render.py',
     '    if host and host != LOCAL_HOST:\n        return f"{shown} @{host}"\n',
     '    if False:\n        return f"{shown} @{host}"\n',
     'test_result_lines.py'),
    ("…and links the release when there is a link",
     'app/result_render.py',
     '    shown = f"[{name}]({link})" if link else f"`{name}`"\n',
     '    shown = f"`{name}`"\n',
     'test_result_lines.py'),
    ("…and names the container through the display it is handed",
     'app/result_render.py',
     '    if display is not None:\n        return display(entry_view(r))\n',
     '    if False:\n        return display(entry_view(r))\n',
     'test_result_lines.py'),
    ("…which gets the entry's host",
     'app/result_render.py',
     '    return {"name": r.name, "host": r.host, "source_url": r.link or None}\n',
     '    return {"name": r.name, "host": None, "source_url": r.link or None}\n',
     'test_result_lines.py'),
    ('a skipped line names the aborted group',
     'app/result_render.py',
     '        return "⏭ " + t("res_skipped", name=name, group=r.param("group"))\n',
     '        return "⏭ " + t("res_skipped", name=name, group=r.param("host"))\n',
     'test_result_lines.py'),
    ('a held major names old and new',
     'app/result_render.py',
     '        return "⏸ " + t("res_major_held", name=name, old=r.param("old"),\n',
     '        return "⏸ " + t("res_major_held", name=name, old=r.param("new"),\n',
     'test_result_lines.py'),
    ("a host that is gone gets its refusal",
     'app/result_render.py',
     '    if r.why == "host_gone":\n',
     '    if False:\n',
     'test_result_lines.py'),
    ('the rollback note says it is one',
     'app/result_render.py',
     '            return "🔁 " + t("res_head_rollback", names=r.text)\n',
     '            return r.text\n',
     'test_result_lines.py'),
    ("the cleanup notes are worded in the configured language",
     'app/result_render.py',
     '            return t(r.why, **dict(r.params))\n',
     '            return r.text\n',
     'test_result_lines.py'),
    ("an update's line says ✅ or ❌ by its outcome",
     'app/result_render.py',
     "    return f\"{'✅' if r.kind == R.UPDATED else '❌'} {name}: {r.detail}\"\n",
     "    return f\"{'✅'} {name}: {r.detail}\"\n",
     'test_result_lines.py'),
    ("Discord's renderer gives Discord's lines",
     'app/result_render.py',
     '    return telegram(r, t)\n',
     '    return r.detail\n',
     'test_result_lines.py'),
    # ── K3: the engine hands out data and renders through it ──
    ("the batch hands out a Result with every line",
     'app/update_engine.py',
     '            results.append(update_result.Line(_result_line(self, r), r))\n',
     '            results.append(_result_line(self, r))\n',
     'test_result_lines.py'),
    ("…a pinned one as kept, not as skipped",
     'app/update_engine.py',
     '                        _say(update_result.about(u, update_result.KEPT, why))\n',
     '                        _say(update_result.about(u, update_result.SKIPPED, why))\n',
     'test_result_lines.py'),
    ("…a head's dependents as their own note",
     'app/update_engine.py',
     '                                "dependents", name=u["name"],\n',
     '                                "rollback", name=u["name"],\n',
     'test_result_lines.py'),
    ('…one that raised as raised',
     'app/update_engine.py',
     '                _say(update_result.of_update(u, False, _raised_words(self, u, e),\n                                             why="raised"))\n',
     '                _say(update_result.of_update(u, False, _raised_words(self, u, e)))\n',
     'test_result_lines.py'),
    ("…named through the engine's display",
     'app/update_engine.py',
     '        r, t, lambda entry: engine._display_name(entry))\n',
     '        r, t, None)\n',
     'test_result_lines.py'),
    ("the drain says a queued update's result in the batch's words",
     'app/update_engine.py',
     '            session.result(_result_line(\n'
     '                self, update_result.of_update(target, success, msg)))\n',
     '            session.result(f"{success} {msg}")\n',
     'test_result_lines.py'),
    ("a tap's notes are the lines that are not its result",
     'app/update_engine.py',
     '                    said = {_result_line(\n'
     '                        self, update_result.of_update(entry, ok, m))\n'
     '                        for ok, m in outcome}\n',
     '                    said = set()\n',
     'test_result_lines.py'),
    # ── K3: the channels render from the data ──
    ("Discord /update renders the batch's lines itself",
     'app/discord_bot.py',
     '                    [target], checker, auto=False, held=held,\n'
     '                    snapshot_fails_entry=True)\n'
     '                lines.extend(self._result_lines(results))\n',
     '                    [target], checker, auto=False, held=held,\n'
     '                    snapshot_fails_entry=True)\n'
     '                lines.extend(r + "." for r in results)\n',
     'test_result_lines.py'),
    ("Discord /updateall renders the batch's lines itself",
     'app/discord_bot.py',
     '                    entries, checker, auto=False, held=held,\n'
     '                    snapshot_fails_entry=True)\n'
     '                lines.extend(self._result_lines(results))\n',
     '                    entries, checker, auto=False, held=held,\n'
     '                    snapshot_fails_entry=True)\n'
     '                lines.extend(r + "." for r in results)\n',
     'test_result_lines.py'),
    ("…from each line's Result",
     'app/discord_bot.py',
     '                if getattr(x, "result", None) is not None else x\n',
     '                if False else x\n',
     'test_result_lines.py'),
    ("the live status alerts on a batch line's Result",
     'app/live_status.py',
     '            return r.counted == "failed"\n',
     '            return str(x).startswith("❌")\n',
     'test_result_lines.py'),
    # ── K3: the checker's message carries its numbers ──
    ("an update's change has its dates the right way round",
     'app/update_checker.py',
     '        return _Change(before=old_created, after=new_created, size=new_size,\n',
     '        return _Change(before=new_created, after=old_created, size=new_size,\n',
     'test_update_before.py'),
    ("…and the compose path's version labels",
     'app/update_checker.py',
     '        new_version = self._get_image_version_label(image)\n'
     '        self._version_arrow = self._format_version_arrow(old_version, new_version)\n'
     '        self._versions = (old_version, new_version)\n',
     '        new_version = self._get_image_version_label(image)\n'
     '        self._version_arrow = self._format_version_arrow(old_version, new_version)\n'
     '        self._versions = (new_version, old_version)\n',
     'test_update_before.py'),
    ("…and the standalone path's",
     'app/update_checker.py',
     '        # both standalone and compose paths get the same treatment.\n'
     '        self._version_arrow = self._format_version_arrow(old_version, new_version)\n'
     '        self._versions = (old_version, new_version)\n',
     '        # both standalone and compose paths get the same treatment.\n'
     '        self._version_arrow = self._format_version_arrow(old_version, new_version)\n'
     '        self._versions = (new_version, old_version)\n',
     'test_update_before.py'),
    ("…the compose update's message carries it",
     'app/update_checker.py',
     '        return True, _Detail(f"OK ({detail}){layer_note}",\n',
     '        return True, (lambda text, change: text)(f"OK ({detail}){layer_note}",\n',
     'test_update_before.py'),
    ("…and the standalone one's",
     'app/update_checker.py',
     '            return True, _Detail(f"OK ({detail})",\n',
     '            return True, (lambda text, change: text)(f"OK ({detail})",\n',
     'test_update_before.py'),
    # K3 review: the four other messages with measured numbers, each
    # applied by hand in a copy, red, no traceback.
    ("…a compose slow start's",
     'app/update_checker.py',
     '            return True, _Detail(msg, self._change(old_created, new_created,\n',
     '            return True, (lambda text, change: text)(msg, self._change(old_created, new_created,\n',
     'test_update_before.py'),
    ("…a standalone slow start's",
     'app/update_checker.py',
     '                return True, _Detail(msg, self._change(old_created,\n',
     '                return True, (lambda text, change: text)(msg, self._change(old_created,\n',
     'test_update_before.py'),
    ("…a --rm container recreated after auto-remove",
     'app/update_checker.py',
     '                return True, _Detail(f"OK ({detail}){suffix}{layer_note}",\n',
     '                return True, (lambda text, change: text)(f"OK ({detail}){suffix}{layer_note}",\n',
     'test_update_before.py'),
    ("…and one recreated but unhealthy",
     'app/update_checker.py',
     '                    return False, _Detail(msg, self._change(\n',
     '                    return False, (lambda text, change: text)(msg, self._change(\n',
     'test_update_before.py'),
    # K3 review: Discord words the batch's lines as before K3 — a `*` in
    # a value stays a `*`; only the sentence's own bold is converted.
    ("Discord's update lines convert only the sentence's markup",
     'app/discord_bot.py',
     '        return [result_render.discord(x.result, self.t_sentence)\n',
     '        return [result_render.discord(x.result, self.t)\n',
     'test_result_lines.py'),
    ("…the sentence's own bold still becomes Discord's",
     'app/discord_bot.py',
     '                text = self._tg_bold_to_discord(base(key, **marks))\n',
     '                text = base(key, **marks)\n',
     'test_result_lines.py'),
    ("…its values go back in unconverted",
     'app/discord_bot.py',
     '                    text = text.replace(mark, format(kw[k]))\n',
     '                    text = self._tg_bold_to_discord(text.replace(mark, format(kw[k])))\n',
     'test_result_lines.py'),

    # K4: the confirmation rules (token, deadline, asker, single use) are
    # `app/confirm.py` now, and both chats call them. Every entry below
    # was applied by hand in a copy: the named procedure goes red, no
    # traceback. test_confirm_core drives the rules with hand values and
    # each chat's offer; the others drive the real buttons.
    ('a confirmation answers only the person who asked',
     'app/confirm.py',
     '    return bool(who) and bool(owner) and who == owner\n',
     '    return True\n',
     'test_stop_confirms.py'),
    ('…and a press nobody can attribute matches no question nobody asked',
     'app/confirm.py',
     '    return bool(who) and bool(owner) and who == owner\n',
     '    return who == owner\n',
     'test_confirm_core.py'),
    ('a confirmation expires after its deadline',
     'app/confirm.py',
     '    return now - (rec or {}).get("created", 0) > ttl\n',
     '    return False\n',
     'test_stop_confirms.py'),
    ('…and is still answerable in its last second',
     'app/confirm.py',
     '    return now - (rec or {}).get("created", 0) > ttl\n',
     '    return now - (rec or {}).get("created", 0) >= ttl\n',
     'test_confirm_core.py'),
    ('the sweep drops questions past their deadline',
     'app/confirm.py',
     '    for token in [k for k, v in table.items() if expired(v, now, ttl)]:\n',
     '    for token in []:\n',
     'test_restore_parity.py'),
    ('one question at a time where the channel asks for it',
     'app/confirm.py',
     '    if single:\n        table.clear()\n',
     '    if False:\n        table.clear()\n',
     'test_confirm_core.py'),
    ('…and where several stay open, a new one sweeps out the expired',
     'app/confirm.py',
     '    else:\n        sweep(table, now, ttl)\n',
     '    else:\n        pass\n',
     'test_confirm_core.py'),
    ('every question gets a fresh token',
     'app/confirm.py',
     '    token = secrets.token_hex(nbytes)\n',
     '    token = "0" * (2 * nbytes)\n',
     'test_confirm_core.py'),
    ('a question records who asked',
     'app/confirm.py',
     '    table[token] = dict(record, user=user, created=now)\n',
     '    table[token] = dict(record, user=None, created=now)\n',
     'test_stop_confirms.py'),
    ('…and when',
     'app/confirm.py',
     '    table[token] = dict(record, user=user, created=now)\n',
     '    table[token] = dict(record, user=user, created=0)\n',
     'test_stop_confirms.py'),
    ("…in a copy, not in the caller's record",
     'app/confirm.py',
     '    table[token] = dict(record, user=user, created=now)\n',
     '    record.update(user=user, created=now); table[token] = record\n',
     'test_confirm_core.py'),
    ("the gate refuses somebody else's press",
     'app/confirm.py',
     '    if not owned_by(rec, who):\n        return NOT_YOURS, rec\n',
     '    if False:\n        return NOT_YOURS, rec\n',
     'test_stop_confirms.py'),
    ('a claim past the deadline is gone',
     'app/confirm.py',
     '    if expired(rec, now, ttl):\n        table.pop(token, None)\n        return GONE, None\n',
     '    if False:\n        table.pop(token, None)\n        return GONE, None\n',
     'test_stop_confirms.py'),
    ('…and the expired question is dropped',
     'app/confirm.py',
     '    if expired(rec, now, ttl):\n        table.pop(token, None)\n',
     '    if expired(rec, now, ttl):\n        pass\n',
     'test_confirm_core.py'),
    ('a claimed token is spent',
     'app/confirm.py',
     '    rec = table.pop(token, None)\n',
     '    rec = table.get(token)\n',
     'test_stop_confirms.py'),
    ('the asker is asked before the deadline',
     'app/confirm.py',
     '    verdict, rec = gate(table, token, who, action=action)\n',
     '    if token in table and expired(table[token], now, ttl):\n        table.pop(token, None)\n        return GONE, None\n    verdict, rec = gate(table, token, who, action=action)\n',
     'test_confirm_core.py'),
    ("Telegram's stop button tells somebody else it is not theirs",
     'app/telegram_bot.py',
     '        if verdict == confirm.NOT_YOURS:\n            self.answer_callback(callback["id"],\n                                 self.t("chan_confirm_not_yours"))\n',
     '        if False:\n            self.answer_callback(callback["id"],\n                                 self.t("chan_confirm_not_yours"))\n',
     'test_telegram_callback_matrix.py'),
    ('…and claims from the stop table',
     'app/telegram_bot.py',
     '            getattr(self, "_pending_stops", {}), data.split(":", 1)[1],\n',
     '            {}, data.split(":", 1)[1],\n',
     'test_stop_confirms.py'),
    ('an expired restore button says so before it says restoring',
     'app/telegram_bot.py',
     '        if _verdict == confirm.GONE:\n',
     '        if False:\n',
     'test_telegram_callback_matrix.py'),
    ('Telegram keeps one stop question at a time',
     'app/telegram_bot.py',
     '            pending, {"arg": arg, "raw": raw_arg, "button": button},\n            str(asker) if asker is not None else "", self._now(),\n            single=True, nbytes=6)\n',
     '            pending, {"arg": arg, "raw": raw_arg, "button": button},\n            str(asker) if asker is not None else "", self._now(),\n            single=False, nbytes=6)\n',
     'test_confirm_core.py'),
    ('…and one restore question',
     'app/telegram_bot.py',
     '            pending, {"bundle": bundle},\n            str(asker) if asker is not None else "", self._now(),\n            single=True, nbytes=6)\n',
     '            pending, {"bundle": bundle},\n            str(asker) if asker is not None else "", self._now(),\n            single=False, nbytes=6)\n',
     'test_confirm_core.py'),
    ("…and Discord asks it about the button's own action",
     'app/discord_bot.py',
     '            action=action, ttl=CONFIRM_TTL)\n',
     '            ttl=CONFIRM_TTL)\n',
     'test_discord_dispatch_matrix.py'),
    ('Discord tells somebody else the button is not theirs',
     'app/discord_bot.py',
     '        if verdict == confirm.NOT_YOURS:\n            return self.t("chan_confirm_not_yours")\n',
     '        if False:\n            return self.t("chan_confirm_not_yours")\n',
     'test_discord_dispatch_matrix.py'),
    ('Discord records who asked',
     'app/discord_bot.py',
     '            self._invoker(data), self._now(), ttl=CONFIRM_TTL)\n',
     '            None, self._now(), ttl=CONFIRM_TTL)\n',
     'test_discord_dispatch_matrix.py'),
    # K5: the sorting of a scheduled pass's updates is auto_select.select.
    # Each gate below is driven through the real handle_autoupdates in
    # test_scheduler_pass_core (GOLDEN, generated on 467d45d).
    ("a scheduled pass reads each host's auto-update list and windows once",
     "app/auto_select.py",
     "        if h not in _state:\n",
     "        if True:\n",
     "test_scheduler_pass_core.py"),
    ("every update that is no candidate is reported, not dropped",
     "app/auto_select.py",
     "    manual_updates = [u for u in updates if u not in auto_candidates]\n",
     "    manual_updates = []\n",
     "test_scheduler_pass_core.py"),
    ("the update policy holds an auto-update back",
     "app/auto_select.py",
     "        if dec is not None:\n",
     "        if False:\n",
     "test_scheduler_pass_core.py"),
    ("…and a closed window keeps its candidate out of the batch",
     "app/auto_select.py",
     "    auto_updates = [u for u in auto_candidates if u not in skipped_window]\n",
     "    auto_updates = list(auto_candidates)\n",
     "test_scheduler_pass_core.py"),
    ("handle_autoupdates sorts each update by its own host's store",
     "app/telegram_bot.py",
     "            store_for=lambda h: host_store(self, h), host_of=_host_of,\n",
     "            store_for=lambda h: self.store, host_of=_host_of,\n",
     "test_scheduler_pass_core.py"),
    ("…hands AUTO_UPDATE_ALL to the core",
     "app/telegram_bot.py",
     "            all_auto=getattr(self.config, \"auto_update_all\", False),\n",
     "            all_auto=False,\n",
     "test_auto_update_all.py"),
    ("…asks its own policy gate",
     "app/telegram_bot.py",
     "            policy_of=lambda u: self._policy_decision(u, checker),\n",
     "            policy_of=lambda u: None,\n",
     "test_scheduler_pass_core.py"),
    ("…and its own age gate",
     "app/telegram_bot.py",
     "            age_of=lambda u: self._age_decision(u, checker))\n",
     "            age_of=lambda u: None)\n",
     "test_scheduler_pass_core.py"),
    # K5: the hosts a pass walks are targets_for's answer to a read.
    ("the scheduled pass walks the hosts a read with no host named reaches",
     "app/hosts.py",
     "        targets, _fatal = container_flags.targets_for(\"read\", self, None)\n",
     "        targets, _fatal = container_flags.targets_for(\"write\", self, None)\n",
     "test_scheduler_pass_core.py"),
    # K5: the cron minute is Scheduler._tick, both passes walk with
    # _walk_hosts.
    ("the cleanup after a pass counts what the pass auto-updated",
     "app/scheduler.py",
     "                        applied += done or 0\n",
     "                        applied += 0\n",
     "test_scheduler_pass_core.py"),
    ("…and runs only when something was",
     "app/scheduler.py",
     "        if self.config.auto_cleanup and auto_updated > 0:\n",
     "        if self.config.auto_cleanup and auto_updated >= 0:\n",
     "test_scheduler_pass_core.py"),
    ("the pass resumed after a self-update reports a dead host to nobody",
     "app/scheduler.py",
     "                if scheduled:\n"
     "                    self._post(self._host_failed, host_name, e)\n",
     "                if True:\n"
     "                    self._post(self._host_failed, host_name, e)\n",
     "test_scheduler_pass_core.py"),
    ("…and asks check_all straight, without the memory of dead hosts",
     "app/scheduler.py",
     "                    self._walk_hosts(lambda c, _name: c.check_all(),\n",
     "                    self._walk_hosts(self._check_host,\n",
     "test_scheduler_pass_core.py"),
    ("the cron pass leaves a host's failure in the memory of dead hosts",
     'app/scheduler.py',
     '        auto_updated = self._walk_hosts(self._check_host,\n',
     '        auto_updated = self._walk_hosts(lambda c, _n: c.check_all(),\n',
     'test_scheduler_dead_hosts.py'),
    ("a cron minute in maintenance mode ends the round early",
     "app/scheduler.py",
     "            return TICK_MAINTENANCE\n",
     "            return TICK_RAN\n",
     "test_scheduler_pass_core.py"),
    ("an applied self-update ends the pass before any host is checked",
     "app/scheduler.py",
     "                    return TICK_RESTARTING\n",
     "                    pass  # MUTATION\n",
     "test_scheduler_pass_core.py"),
    # V1: the jump to 3.0. Each driven with 2.19.x/2.20/3.0 versions in
    # test_selfupdate_major_jump.
    ("/selfupdate previous on a beta finds the release before it",
     "app/selfupdate.py",
     "        cur = changelog.version_key(VERSION)\n",
     "        try:\n"
     "            cur = tuple(int(x) for x in VERSION.split(\".\")[:3]) + (1, \"\", 0)\n"
     "        except ValueError:\n"
     "            cur = (0, 0, 0, 0, \"\", 0)\n",
     "test_selfupdate_major_jump.py"),
    ("…and never the running release itself",
     "app/selfupdate.py",
     "            if (changelog.version_key(\"%d.%d.%d\" % v) < cur\n",
     "            if (changelog.version_key(\"%d.%d.%d\" % v) <= cur\n",
     "test_selfupdate_major_jump.py"),
    ("the automatic self-update does not swap onto an older version",
     "app/telegram_bot.py",
     "        if older:\n            print(selfupdate.not_backwards_line(own_image, older))\n",
     "        if False:\n            print(selfupdate.not_backwards_line(own_image, older))\n",
     "test_selfupdate_major_jump.py"),
    # S2 review: a refused upload is read first, so the refusal arrives;
    # the two clauses of the gate no test noticed going.
    ("a large upload refused for its missing setup code still gets its answer",
     "app/web_ui.py",
     "            self._drain_unread_body(path)\n            ctype = (self.headers.get(\"Content-Type\", \"\") or \"\").lower()\n            mode = ",
     "            ctype = (self.headers.get(\"Content-Type\", \"\") or \"\").lower()\n            mode = ",
     "test_setup_code_gate.py"),
    ("a webhook to an IPv4 address written as one number, hex or octal is checked as that address",
     "app/link_guard.py",
     "        return ipaddress.ip_address(socket.inet_aton(host))\n",
     "        return None\n",
     "test_web_webhook_probe.py"),
    ("a loggable setting's address credential is masked where it is shown",
     "app/config.py",
     "        value = _masked(key, value)\n        if isinstance(value, bool):\n",
     "        if isinstance(value, bool):\n",
     "test_backup_secrets.py"),
    ("…masked by the one list of secrets",
     "app/config.py",
     "    if not secret_settings.is_secret(key, value):\n        return value\n",
     "    if True:\n        return value\n",
     "test_backup_secrets.py"),
    ("/help backup says what the chat's bundle leaves out",
     "app/lang/en.json",
     "_Passwords and tokens are left out of this file: the Web UI password, bot tokens, webhook URLs and addresses with credentials in them.",
     "_The file contains your saved settings, which includes webhook URLs and the Web UI password hash.",
     "test_backup_secrets.py"),
    ("the wizard page's header has no button the setup-code gate refuses",
     "app/web_ui.py",
     '            if needs_setup_code(config):\n                ui_mode_form = selfupdate_html = ""\n',
     '            if False:\n                ui_mode_form = selfupdate_html = ""\n',
     "test_setup_code_gate.py"),
    ("a form that brings X-Setup-Code is answered as a fetch, with the reason",
     "app/web_ui.py",
     '                    and not self.headers.get("X-Setup-Code"))\n',
     '                    and True)\n',
     "test_setup_code_gate.py"),
    ("a form body over the POST cap is not read for its setup code",
     "app/web_ui.py",
     '            if not 0 < length <= MAX_POST_BYTES:\n                return ""\n            body = self.rfile.read(length)\n            self.rfile = _ReplayedBody(body, self.rfile)\n',
     '            if not 0 < length:\n                return ""\n            body = self.rfile.read(length)\n            self.rfile = _ReplayedBody(body, self.rfile)\n',
     "test_setup_code_gate.py"),
    ("the automatic self-update swaps nothing when the inspect after the pull fails",
     "app/telegram_bot.py",
     "        if new_inspect.returncode != 0 or not new_id:\n            print(f\"Selfupdate check: FAILED",
     "        if False:\n            print(f\"Selfupdate check: FAILED",
     "test_selfupdate_major_jump.py"),
    ("…and the log line names the compose tag as a way back, for installs without a chat",
     "app/selfupdate.py",
     '    back = (f"/selfupdate {older} in Telegram or Discord, or {compose}"\n',
     '    back = (f"/selfupdate {older}"\n',
     "test_selfupdate_major_jump.py"),
    ("the tag guard's history check reaches the 2.20 tags",
     "scripts/test_release_tag_guard.py",
     'SHIPPED = r"^v(2\\.[1-9][0-9]+|[3-9]|[1-9][0-9]+)\\."\n',
     'SHIPPED = r"^v(2\\.1[0-9]+|[3-9]|[1-9][0-9]+)\\."\n',
     "test_release_tag_guard.py"),
    ("…nor does the manual one",
     "app/selfupdate.py",
     "    if new_inspect.returncode != 0 or not new_id:\n        ctx.send_message(",
     "    if False:\n        ctx.send_message(",
     "test_selfupdate_major_jump.py"),
    ("…while an image whose label is no version is not called older",
     "app/selfupdate.py",
     "    if not new_ver or new_key == changelog.version_key(\"\"):\n",
     "    if not new_ver:\n",
     "test_selfupdate_major_jump.py"),
    ("a release moves its rolling tag only when nothing newer is on it",
     "scripts/release_channel.py",
     "    if key(version) >= key(newest):\n",
     "    if True:\n",
     "test_selfupdate_major_jump.py"),
    ("…compared within its own channel, so a 3.0 beta does not hold latest",
     "scripts/release_channel.py",
     "    same = [t for t in tags if (\"-\" in t) == pre]\n",
     "    same = list(tags)\n",
     "test_selfupdate_major_jump.py"),
    ("…and decides nothing from a tag list without the tag being published",
     "scripts/release_channel.py",
     "    if version not in tags:\n",
     "    if False:\n",
     "test_selfupdate_major_jump.py"),
    ("the publish workflow pushes the rolling tag release_channel names",
     ".github/workflows/docker-publish.yml",
     "              echo \"${{ env.GHCR_IMAGE }}:$R\" >> $GITHUB_OUTPUT\n",
     "              echo \"${{ env.GHCR_IMAGE }}:latest\" >> $GITHUB_OUTPUT\n",
     "test_selfupdate_major_jump.py"),
    ("…on Docker Hub too",
     ".github/workflows/docker-publish.yml",
     "                echo \"${{ env.DOCKERHUB_IMAGE }}:$R\" >> $GITHUB_OUTPUT\n",
     "                echo \"${{ env.DOCKERHUB_IMAGE }}:latest\" >> $GITHUB_OUTPUT\n",
     "test_selfupdate_major_jump.py"),
    ("a release that moves latest moves beta too when it ranks above every pre-release",
     "scripts/release_channel.py",
     "    if \"-\" not in version and names:\n",
     "    if False:\n",
     "test_selfupdate_major_jump.py"),
    ("…but not when a pre-release ranks above it",
     "scripts/release_channel.py",
     "        if not pre or key(version) >= max(key(t) for t in pre):\n",
     "        if True:\n",
     "test_selfupdate_major_jump.py"),
    ("…and not when it did not move latest itself",
     "scripts/release_channel.py",
     "    if \"-\" not in version and names:\n",
     "    if \"-\" not in version:\n",
     "test_selfupdate_major_jump.py"),
    ("a pre-release moves beta only when it ranks at or above every release",
     "scripts/release_channel.py",
     "        if final and key(version) < max(key(t) for t in final):\n",
     "        if False:\n",
     "test_selfupdate_major_jump.py"),
    ("a Compose update looks the image date up once before and once after",
     "app/update_checker.py",
     "        new_created = self._get_image_created(image)\n",
     "        self._get_image_created(image)\n        new_created = self._get_image_created(image)\n",
     "test_update_lines.py"),
    ("the publish job signs the pushed digest keylessly",
     ".github/workflows/docker-publish.yml",
     "            cosign sign --yes \"${IMG}@${DIGEST}\"\n",
     "            cosign sign --yes \"${IMG}:latest\"\n",
     "test_build_pipeline_pins.py"),
    ("…with the workflow's identity token, asked for on that job only",
     ".github/workflows/docker-publish.yml",
     "      packages: write\n      id-token: write\n",
     "      packages: write\n",
     "test_build_pipeline_pins.py"),
    ("…on tag runs only",
     ".github/workflows/docker-publish.yml",
     "      - name: Sign the image\n        if: startsWith(github.ref, 'refs/tags/v')\n",
     "      - name: Sign the image\n",
     "test_build_pipeline_pins.py"),
    ("…with a cosign installer pinned to a commit",
     ".github/workflows/docker-publish.yml",
     _pin_line(".github/workflows/docker-publish.yml",
               "sigstore/cosign-installer"),
     "        uses: sigstore/cosign-installer@v4\n",
     "test_build_pipeline_pins.py"),
    ("…and refuses to sign without a digest",
     ".github/workflows/docker-publish.yml",
     "          if [[ -z \"$DIGEST\" ]]; then\n",
     "          if false; then\n",
     "test_build_pipeline_pins.py"),
    ("Dependabot watches the pinned actions",
     ".github/dependabot.yml",
     "  - package-ecosystem: \"github-actions\"\n",
     "  - package-ecosystem: \"npm\"\n",
     "test_build_pipeline_pins.py"),
    ("…and the base image digest",
     ".github/dependabot.yml",
     "  - package-ecosystem: \"docker\"\n",
     "  - package-ecosystem: \"npm\"\n",
     "test_build_pipeline_pins.py"),
    ("the setup state is written through a temp file of its own",
     "app/config.py",
     "            fd, tmp = tempfile.mkstemp(\n"
     "                dir=os.path.dirname(self.setup_state_file) or \".\",\n"
     "                prefix=os.path.basename(self.setup_state_file) + \".\",\n"
     "                suffix=\".tmp\")\n",
     "            tmp = self.setup_state_file + \".tmp\"\n"
     "            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n",
     "test_setup_state_tmp.py"),
    ("…and a write that fails takes its temp file with it",
     "app/config.py",
     "        except OSError:\n            if tmp:\n                try:\n",
     "        except OSError:\n            if False:\n                try:\n",
     "test_setup_state_tmp.py"),
    ("…builds nothing when release_channel cannot decide",
     ".github/workflows/docker-publish.yml",
     "            if ! ROLLING=\"$(printf '%s\\n' \"$TAG_LIST\" | python3 scripts/release_channel.py \"$VERSION\")\"; then\n",
     "            if ! ROLLING=\"$(printf '%s\\n' \"$TAG_LIST\" | python3 scripts/release_channel.py \"$VERSION\" || true)\"; then\n",
     "test_selfupdate_major_jump.py"),
    ("…and says so when the tags cannot be read",
     ".github/workflows/docker-publish.yml",
     "            if ! TAG_LIST=\"$(git ls-remote --tags --refs origin 'v*')\"; then\n",
     "            if ! TAG_LIST=\"$(git ls-remote --tags --refs origin 'v*' || true)\"; then\n",
     "test_selfupdate_major_jump.py"),

    # ── 2.20.0-beta.3 from main: a save, an import or the wizard that
    # couldn't write says so; the login keeps the address; the locked
    # import says how to get in. Re-anchored where core-split moved it. ──
    ('a Settings save that can\'t be written does not answer "saved"',
     'app/web_ui.py',
     '                if config.save_persistent() is False:\n'
     '                    _what = ("password"',
     '                if config.save_persistent() is False and False:\n'
     '                    _what = ("password"',
     'test_wizard_no_password.py'),
    ('…because save_persistent says when the write failed',
     'app/config.py',
     '            return False\n'
     '        return True\n',
     '            pass\n'
     '        return True\n',
     'test_wizard_no_password.py'),
    ('…and a save that reached the disk still says saved',
     'app/config.py',
     '            return False\n'
     '        return True\n',
     '            return False\n'
     '        return False\n',
     'test_wizard_no_password.py'),
    ('…it says the new password only holds until the next restart',
     'app/web_ui.py',
     '                    _what = ("password" if params.get("web_password", [""])[0]\n',
     '                    _what = ("1" if params.get("web_password", [""])[0]\n',
     'test_wizard_no_password.py'),
    ('…and only mentions a password when one was set',
     'app/web_ui.py',
     '                             else "1")\n',
     '                             else "password")\n',
     'test_wizard_no_password.py'),
    ('…in a box rendered with the Settings page, not only a toast',
     'app/web_ui.py',
     '            content = (self._save_failed_html(t) + self._selfupdate_banner(t)\n',
     '            content = (self._selfupdate_banner(t)\n',
     'test_wizard_no_password.py'),
    ("…in the page's language, not fixed English",
     'app/web_ui.py',
     '            content = (self._save_failed_html(t) + self._selfupdate_banner(t)\n',
     '            content = (self._save_failed_html(_web_translator("en")) + self._selfupdate_banner(t)\n',
     'test_wizard_no_password.py'),
    ('…its title too',
     'app/web_ui.py',
     '                    f\'<h2>{_e(t("web_save_failed_title"))}</h2>\'\n',
     "                    f'<h2>Settings not saved</h2>'\n",
     'test_wizard_no_password.py'),
    ('…and the sentence about the new password',
     'app/web_ui.py',
     '                text += " " + t("web_save_failed_password")\n',
     '                text += (" That goes for the new password too: after a "\n'
     '                         "restart the Web UI is back to how it was before.")\n',
     'test_wizard_no_password.py'),
    ('…the box shows only after a failed save',
     'app/web_ui.py',
     '            if what not in ("1", "password"):\n'
     '                return ""\n',
     '            if False:\n'
     '                return ""\n',
     'test_wizard_no_password.py'),
    ('after the login a browser comes back to the address it asked for, query and all',
     'app/web_ui.py',
     '                if query and "?" not in target:\n',
     '                if False:\n',
     'test_wizard_no_password.py'),
    ('…escaped whole, so a second parameter does not fall off',
     'app/web_ui.py',
     '                nxt = quote(target, safe="/")\n',
     '                nxt = quote(target, safe="/?=&")\n',
     'test_web_login.py'),
    ('a Web import that leaves the instance locked says so in its answer',
     'app/web_ui.py',
     '                _locked_now = locked_without_password(config)\n',
     '                _locked_now = False\n',
     'test_wizard_no_password.py'),
    ('…and one that leaves it open carries no such notice',
     'app/web_ui.py',
     '                if _locked_now:\n'
     '                    _notice.append(_t_now("web_import_locked"))\n',
     '                _notice.append(_t_now("web_import_locked"))\n',
     'test_wizard_no_password.py'),
    ('…and the page shows that notice in a box that waits for the reader',
     'app/static/app.js',
     "                    alert([done].concat(said).join('\\n\\n'));\n",
     "                    dsToast(said.join(' '), 'warning');\n",
     'test_wizard_no_password.py'),
    ('WEB_PASSWORD that cannot clear the open choice from a read-only disk says so at start',
     'app/config.py',
     '            print("Web UI: WEB_PASSWORD is set, but settings.json still "\n'
     '                  "holds the setup wizard\'s \\"no password\\" choice and it "\n'
     '                  f"couldn\'t be removed ({e}). The password is in force "\n'
     '                  "now. Without WEB_PASSWORD the Web UI would be open "\n'
     '                  "again after a restart; make the data directory "\n'
     '                  "writable, or free up space on it if it\'s full, and "\n'
     '                  "restart once to clear it.")\n',
     '            print(f"Failed to save settings: {e}")\n',
     'test_wizard_no_password.py'),
    ('…and on a full disk it says to free up space, not only to make the directory writable',
     'app/config.py',
     '                  "writable, or free up space on it if it\'s full, and "\n',
     '                  "writable and "\n',
     'test_write_failed_says_so.py'),
    ("a backup import that couldn't write settings.json doesn't list it as restored: it stops and names the file",
     'app/backup.py',
     '            if config.save_persistent() is False:\n'
     '                failed = os.path.basename(settings_file) or "settings.json"\n',
     '            if False:\n'
     '                failed = os.path.basename(settings_file) or "settings.json"\n',
     'test_write_failed_says_so.py'),
    ("…and every other section it couldn't write too",
     'app/backup.py',
     '            if save() is False:\n'
     '                failed = os.path.basename(path or label)\n',
     '            if False:\n'
     '                failed = os.path.basename(path or label)\n',
     'test_write_failed_says_so.py'),
    ("…which the store reports for a list file it couldn't write",
     'app/container_store.py',
     "                # else's leftover.\n"
     '                print(f"Failed to save {path}: {e}")\n'
     '                return False\n',
     "                # else's leftover.\n"
     '                print(f"Failed to save {path}: {e}")\n',
     'test_write_failed_says_so.py'),
    ('…and for a dict file',
     'app/container_store.py',
     '                # See `_save` — the temp file cleans itself up now.\n'
     '                print(f"Failed to save {path}: {e}")\n'
     '                return False\n',
     '                # See `_save` — the temp file cleans itself up now.\n'
     '                print(f"Failed to save {path}: {e}")\n',
     'test_write_failed_says_so.py'),
    ('…and save_pinned passes that on',
     'app/container_store.py',
     '        return self._save(self.pinned_file, names)\n',
     '        self._save(self.pinned_file, names)\n',
     'test_write_failed_says_so.py'),
    ('…and save_autoupdate too',
     'app/container_store.py',
     '        return self._save(self.autoupdate_file, names)\n',
     '        self._save(self.autoupdate_file, names)\n',
     'test_write_failed_says_so.py'),
    ("a Web import that couldn't write says it restored nothing, naming the file, instead of ok",
     'app/web_ui.py',
     '                    payload = json.dumps(\n'
     '                        {"ok": False, "error": str(e)}).encode()\n'
     '                    self.send_response(500)\n',
     '                    payload = json.dumps(\n'
     '                        {"ok": True, "restored": [], "errors": [str(e)]}).encode()\n'
     '                    self.send_response(500)\n',
     'test_write_failed_says_so.py'),
    ('…and the password from the backup is not in force either: the settings in memory go back too',
     'app/backup.py',
     '                else:\n'
     '                    setattr(config, key, value)\n'
     '            not_back',
     '                else:\n'
     '                    pass\n'
     '            not_back',
     'test_write_failed_says_so.py'),
    ("the import's notice comes in the language the import just set",
     'app/web_ui.py',
     '                _t_now = _web_translator(config.language)\n',
     '                _t_now = _web_translator("en")\n',
     'test_wizard_no_password.py'),
    ('…and the import page shows every error in the box that waits',
     'app/static/app.js',
     '                var said = [data.notice].concat(data.errors || [])\n',
     '                var said = [data.notice]\n',
     'test_write_failed_says_so.py'),
    ('…and an import that restored nothing says why in that box too',
     'app/static/app.js',
     "                alert(dsMsg(input, 'msgFailed', 'Import failed: {error}',\n",
     "                dsToast(dsMsg(input, 'msgFailed', 'Import failed: {error}',\n",
     'test_write_failed_says_so.py'),
    ("the setup wizard that couldn't write settings doesn't say saved",
     'app/web_ui.py',
     '                    self._send_redirect("/settings?save_failed="\n'
     '                                        + ("1" if no_pw else "password"))\n',
     '                    self._send_redirect("/?saved=1")\n',
     'test_write_failed_says_so.py'),
    ('…and with a password its box says the password holds only until a restart',
     'app/web_ui.py',
     '                                        + ("1" if no_pw else "password"))\n',
     '                                        + "1")\n',
     'test_write_failed_says_so.py'),

    # F1: a dead host, said and handled the same everywhere.
    ("Discord /hosts check dials a managed host's endpoint, as Telegram's does",
     'app/discord_bot.py',
     '                readouts.hostcheck_target(self.hosts, _ep))\n',
     '                _ep)\n',
     'test_dead_host_everywhere.py'),
    ("Discord /status says a host that did not answer in UX5's sentence",
     'app/discord_bot.py',
     '                lines.append(self._dead_line(_g.host or host,\n'
     '                                             _g.raw or _g.why)\n',
     '                lines.append(self.t("host_unreachable_short",\n'
     '                                    host=host_name, error=_g.why)\n',
     'test_dead_host_everywhere.py'),
    ("Discord /check says a host that did not answer in UX5's sentence",
     'app/discord_bot.py',
     '                if container_flags.host_lost(hc.error):\n'
     '                    found.append(self._dead_line(hc.host, hc.error))\n',
     '                if False:\n'
     '                    found.append(self._dead_line(hc.host, hc.error))\n',
     'test_dead_host_everywhere.py'),
    ('…with the seconds until a read asks again, from the memory',
     'app/discord_bot.py',
     '                                   retry_in=dead[1] if dead else 0)\n',
     '                                   retry_in=0)\n',
     'test_dead_host_everywhere.py'),
    ('Discord /updateall: a dead host is one line and the hosts after it run',
     'app/discord_bot.py',
     '                    entries, checker, auto=False, held=held,\n'
     '                    snapshot_fails_entry=True)\n',
     '                    entries, checker, auto=False, held=held,\n'
     '                    snapshot_fails_entry=False)\n',
     'test_dead_host_everywhere.py'),
    ('Discord /update over several hosts: a dead one does not end it',
     'app/discord_bot.py',
     '                    [target], checker, auto=False, held=held,\n'
     '                    snapshot_fails_entry=True)\n',
     '                    [target], checker, auto=False, held=held,\n'
     '                    snapshot_fails_entry=False)\n',
     'test_dead_host_everywhere.py'),
    ('Web bulk update: a dead host is one line and the hosts after it run',
     'app/web_ui.py',
     '                        entries, hchecker, auto=False, held=held,\n'
     '                        snapshot_fails_entry=True)\n',
     '                        entries, hchecker, auto=False, held=held,\n'
     '                        snapshot_fails_entry=False)\n',
     'test_dead_host_everywhere.py'),
    ('a host that did not answer is asked once per batch, not per entry',
     'app/update_engine.py',
     '            if _host_of(u) in dead_hosts:\n',
     '            if False:\n',
     'test_dead_host_everywhere.py'),
    ("…only for a host that did not answer, not one container's failure",
     'app/update_engine.py',
     '                if host_lost(e):\n'
     '                    dead_hosts[_host_of(u)] = e\n',
     '                if True:\n'
     '                    dead_hosts[_host_of(u)] = e\n',
     'test_dead_host_everywhere.py'),
    ('…and a timeout makes it so',
     'app/update_engine.py',
     '                if host_lost(e):\n'
     '                    dead_hosts[_host_of(u)] = e\n',
     '                if False:\n'
     '                    dead_hosts[_host_of(u)] = e\n',
     'test_dead_host_everywhere.py'),
    ('…its entries are not handed to the link resolver',
     'app/update_engine.py',
     '            if dead_hosts else updates)\n',
     '            if False else updates)\n',
     'test_dead_host_everywhere.py'),
    ('…none of its entries is tried or said on its own',
     'app/update_engine.py',
     '                if u_host in dead_hosts:\n',
     '                if False:\n',
     'test_dead_host_everywhere.py'),
    ('…the batch says one line for the host',
     'app/update_engine.py',
     '            _say(update_result.Result(\n',
     '            (update_result.Result(\n',
     'test_dead_host_everywhere.py'),
    ("…one card for a host's many entries",
     'app/update_engine.py',
     '            if len(entries) == 1:\n',
     '            if True:\n',
     'test_dead_host_everywhere.py'),
    ('…and a single entry keeps its own card',
     'app/update_engine.py',
     '            if len(entries) == 1:\n',
     '            if False:\n',
     'test_single_update_report.py'),
    ('…counted as every entry it stands for',
     'app/update_result.py',
     '            return len(self.param("names") or ()) or 1\n',
     '            return 1\n',
     'test_dead_host_everywhere.py'),
    ("…worded as UX5's sentence and the names not tried",
     'app/result_render.py',
     '    if r.why == "host_dead":\n',
     '    if False:\n',
     'test_dead_host_everywhere.py'),
    ('…and alerted once, though it does not start with ❌',
     'app/live_status.py',
     '    raw = [x for _h, ls in lines for x in ls]\n',
     '    raw = [str(x) for _h, ls in lines for x in ls]\n',
     'test_dead_host_everywhere.py'),
    ('…on a single-host install too',
     'app/live_status.py',
     '        return [str(x) for x in lines], list(lines)\n',
     '        return [str(x) for x in lines], [str(x) for x in lines]\n',
     'test_dead_host_everywhere.py'),
    ('the link breaks after the rename: the journal stays for the next start',
     'app/update_checker.py',
     '            if journaled and left and host_lost(e):\n',
     '            if False:\n',
     'test_dead_host_everywhere.py'),
    ('…only when the host did not answer',
     'app/update_checker.py',
     '            if journaled and left and host_lost(e):\n',
     '            if journaled and left:\n',
     'test_dead_host_everywhere.py'),
    ('…when the rollback could not put the backup back',
     'app/update_checker.py',
     '            self._rollback_left = old_name\n'
     '            self._rollback_end = "left"\n',
     '            pass\n'
     '            self._rollback_end = "left"\n',
     'test_rollback.py'),
    ('…and the message says it is stopped as <name>_old',
     'app/update_checker.py',
     '            renamed = True\n            self._debug(f"  Renamed to: {old_name}")\n',
     '            renamed = False\n            self._debug(f"  Renamed to: {old_name}")\n',
     'test_dead_host_everywhere.py'),
    ('a host that does not answer at start: nothing was tried, the next start tries again',
     'app/recovery.py',
     '        return _t("recovery_host_unreachable", name=label, old=old_name)\n',
     '        return _t("recovery_failed", name=label, old=old_name)\n',
     'test_dead_host_everywhere.py'),
    ('…and the scheduled check still remembers a fresh failure for the others',
     'app/scheduler.py',
     '            checker_for=lambda _h: checker, use_cache=True, ask_dead=True,\n',
     '            checker_for=lambda _h: checker, use_cache=False, ask_dead=True,\n',
     'test_scheduler_dead_hosts.py'),
    ("…and a chat's read still skips a host in its cooldown",
     'app/container_flags.py',
     '                if use_cache and not ask_dead else None)\n',
     '                if False else None)\n',
     'test_dead_host_everywhere.py'),
    ('…while the scheduled pass asks it',
     'app/container_flags.py',
     '                if use_cache and not ask_dead else None)\n',
     '                if use_cache else None)\n',
     'test_dead_host_everywhere.py'),
    ("the dead host's sentence names what was not tried, in every language",
     'app/lang/de.json',
     '"update_host_dead": "{line} — nicht versucht: {names}",',
     '"update_host_dead": "{line} — nicht versucht",',
     'test_dead_host_everywhere.py'),
    ("…and the start's sentence too, naming no backup",
     'app/lang/fr.json',
     'Tout reste tel quel ; le prochain',
     '`{old}` reste tel quel ; le prochain',
     'test_dead_host_everywhere.py'),
    # F1 review: the kept note lives until the start, the Web bulk check
    # asserts what ran, a dead host's single card keeps its link.
    ('…and the kept note outlives the next update on that host',
     'app/update_checker.py',
     '                msg = self._t("upd_err_where", err=clip(e), where=where)\n                self._keep_inflight(name)\n',
     '                msg = self._t("upd_err_where", err=clip(e), where=where)\n                pass\n',
     'test_dead_host_everywhere.py'),
    ("…which the next start reads",
     'app/recovery.py',
     '        for path in [None] + kept_paths(config, h.name):\n',
     '        for path in [None]:\n',
     'test_dead_host_everywhere.py'),
    ("…for the host it names, not every host",
     'app/recovery.py',
     '        if (rec.get("host") or "local") == want:\n',
     '        if True:\n',
     'test_dead_host_everywhere.py'),
    ('Web bulk update: the hosts after a dead one are updated',
     'app/web_ui.py',
     '                    results.extend(r)\n',
     '                    results.extend(r)\n'
     '                    if any(getattr(getattr(x, "result", None), "why",'
     ' "") == "host_dead" for x in r):\n'
     '                        break\n',
     'test_dead_host_everywhere.py'),
    ("one entry on a dead host: its card keeps the link that needs no host",
     'app/update_engine.py',
     '            if _host_of(u) in dead_hosts and not u.get("source_url"):\n',
     '            if False:\n',
     'test_dead_host_everywhere.py'),
    ("…a manual one first",
     'app/link_resolver.py',
     '        manual = self.store.get_link(host_key(host, name))\n'
     '        if manual:\n'
     '            return manual\n'
     '        return (self.guess_registry_overview_url(image) if image else "") \\\n',
     '        manual = self.store.get_link(host_key(host, name))\n'
     '        if False:\n'
     '            return manual\n'
     '        return (self.guess_registry_overview_url(image) if image else "") \\\n',
     'test_dead_host_everywhere.py'),
    # Second F1 review: a kept note whose `docker run` reached the daemon
    # before the link dropped deleted the backup at the next start; the
    # message promised a start with no time limit; a dead host cost one
    # listing per note; a host named `kept` had its journal read twice.
    ('a kept note where both names are there removes neither',
     'app/recovery.py',
     '        if live and backup and path:\n',
     '        if False:\n',
     'test_dead_host_everywhere.py'),
    ('…and the update message says the next start helps only within a day',
     'app/lang/en.json',
     'so it may be stopped under that name; a restart of Docksentry within a day looks again if the host answers by then, after that it needs renaming back by hand',
     'so it may be stopped under that name; a restart of Docksentry looks again if the host answers by then, after that it needs renaming back by hand',
     'test_dead_host_everywhere.py'),
    ('a dead host is listed once at start, not once per note',
     'app/recovery.py',
     '            if lost:\n'
     '                raise lost[0]\n',
     '            if False:\n'
     '                raise lost[0]\n',
     'test_dead_host_everywhere.py'),
    ('…by the shared listing',
     'app/recovery.py',
     '        present = names() if names else _names(backend)\n',
     '        present = _names(backend)\n',
     'test_dead_host_everywhere.py'),
    ('…and a host named `kept` has its journal read once',
     'app/recovery.py',
     '        if journal and os.path.abspath(p) == os.path.abspath(journal):\n'
     '            continue\n',
     '        if False:\n'
     '            continue\n',
     'test_dead_host_everywhere.py'),
    ('…and the both-names sentence in every language',
     'app/lang/ja.json',
     '  "recovery_kept_both": "⚠️ `{name}` の更新はホストが応答しなくなった時点で途切れ、現在はコンテナと `{old}` の両方があります — 新しい方は一度も起動していない可能性があります。どちらを残すか確認してください。`{old}` は自分で削除するまで残り、残っている間は `{name}` の更新は止まります。",\n',
     '  "recovery_kept_both": "⚠️ `{name}` の更新はホストが応答しなくなった時点で途切れ、現在はコンテナと 古い方 の両方があります — 新しい方は一度も起動していない可能性があります。どちらを残すか確認してください。古い方 は自分で削除するまで残り、残っている間は `{name}` の更新は止まります。",\n',
     'test_dead_host_everywhere.py'),
    # F1 Nachtrag: the kept note as a matrix. Wherever the link drops, the
    # next start keeps what the update message promised; a note goes in
    # silence only when the container runs under its name.
    ('a stop and kill with no answer: the message says it may be stopped and keeps a note',
     'app/update_checker.py',
     '            self._stop_lost = e\n',
     '            pass\n',
     'test_dead_host_everywhere.py'),
    ('…only when the host was lost, then',
     'app/update_checker.py',
     '                if lost is not None and (host_lost(lost)\n'
     '                                         or isinstance(lost, LinkDropped)):\n',
     '                if False:\n',
     'test_dead_host_everywhere.py'),
    ('stopped, the host quiet before the rename: the message says so and keeps a note',
     'app/update_checker.py',
     '            if stopped and not journaled and host_lost(e):\n',
     '            if False:\n',
     'test_dead_host_everywhere.py'),
    ('…once the stop answered',
     'app/update_checker.py',
     '            stopped = True\n',
     '            stopped = False\n',
     'test_dead_host_everywhere.py'),
    ('the note says whether it ran before the update',
     'app/update_checker.py',
     '            ran = bool((config.get("State") or {}).get("Running"))\n',
     '            ran = False\n',
     'test_dead_host_everywhere.py'),
    ('…written into the note',
     'app/update_checker.py',
     '                    rec["ran"] = bool(ran)\n',
     '                    pass\n',
     'test_dead_host_everywhere.py'),
    ('a kept note with only <name> there: never dropped in silence unless it runs',
     'app/recovery.py',
     '        if live and not backup and path:\n',
     '        if False:\n',
     'test_dead_host_everywhere.py'),
    ('…and dropped in silence when it runs',
     'app/recovery.py',
     '    if runs is True:\n'
     '        drop_note()\n'
     '        return ""\n',
     '    if False:\n'
     '        drop_note()\n'
     '        return ""\n',
     'test_dead_host_everywhere.py'),
    ('…started again only when it ran before the update',
     'app/recovery.py',
     '    if rec.get("ran") is True and age <= INFLIGHT_TRUST_SECONDS:\n',
     '    if age <= INFLIGHT_TRUST_SECONDS:\n',
     'test_dead_host_everywhere.py'),
    ('…and within a day, as the update message said',
     'app/recovery.py',
     '    if rec.get("ran") is True and age <= INFLIGHT_TRUST_SECONDS:\n',
     '    if rec.get("ran") is True:\n',
     'test_dead_host_everywhere.py'),
    ('…a start that fails says it needs a hand',
     'app/recovery.py',
     '        if getattr(r, "returncode", 1) == 0:\n'
     '            drop_note()\n'
     '            return _t("recovery_kept_started", name=label)\n',
     '        if True:\n'
     '            drop_note()\n'
     '            return _t("recovery_kept_started", name=label)\n',
     'test_dead_host_everywhere.py'),
    ('…a host quiet after the listing keeps the note',
     'app/recovery.py',
     '        return _t("recovery_host_unreachable", name=label)\n',
     '        clear_inflight(config, host, path)\n'
     '        return _t("recovery_host_unreachable", name=label)\n',
     'test_dead_host_everywhere.py'),
    ('…the started and stopped sentences in every language',
     'app/lang/de.json',
     '"recovery_kept_stopped": "⚠️ Ein Update von `{name}` brach ab',
     '"recovery_kept_stopped": "⚠️ Ein Update brach ab',
     'test_dead_host_everywhere.py'),
    ('…both of them',
     'app/lang/tr.json',
     '"recovery_kept_started": "🔧 `{name}` güncellemesi',
     '"recovery_kept_started": "🔧 güncellemesi',
     'test_dead_host_everywhere.py'),
    # Review of af4aff3: a later update that went through drops the old
    # note; a stop-cell note says no rename was sent, so an earlier
    # `<name>_old` is not taken for this run's backup; no rollback before
    # this run journaled; a start without an answer is said as such.
    ('a later update that went through drops the note an earlier cut-off update kept',
     'app/update_checker.py',
     '            self._clear_inflight()\n'
     '            self._drop_kept(name)\n',
     '            self._clear_inflight()\n',
     'test_dead_host_everywhere.py'),
    ('…the note it drops is that container\'s kept note',
     'app/update_checker.py',
     '"name", None), name)\n'
     '            if path and os.path.exists(path):\n',
     '"name", None), name)\n'
     '            if False:\n',
     'test_dead_host_everywhere.py'),
    ('…and not at the start of the update',
     'app/update_checker.py',
     '        self._debug(f"Updating: {name} ({image})...")\n',
     '        self._debug(f"Updating: {name} ({image})...")\n'
     '        self._drop_kept(name)\n',
     'test_dead_host_everywhere.py'),
    ('a note kept at the stop says no rename was sent',
     'app/update_checker.py',
     '                    rec["rename_sent"] = bool(rename_sent)\n',
     '                    pass\n',
     'test_dead_host_everywhere.py'),
    ('…written by the stop that got no answer',
     'app/update_checker.py',
     '                    self._mark_inflight(name, f"{name}_old", image, ran=ran,\n'
     '                                        rename_sent=False, cid=orig_id)\n',
     '                    self._mark_inflight(name, f"{name}_old", image, ran=ran,\n'
     '                                        cid=orig_id)\n',
     'test_dead_host_everywhere.py'),
    ('…and by the host lost right after the stop',
     'app/update_checker.py',
     '                # start, which starts it again.\n'
     '                self._mark_inflight(name, f"{name}_old", image, ran=ran,\n'
     '                                    rename_sent=False, cid=orig_id)\n',
     '                # start, which starts it again.\n'
     '                self._mark_inflight(name, f"{name}_old", image, ran=ran,\n'
     '                                    cid=orig_id)\n',
     'test_dead_host_everywhere.py'),
    ('an earlier <name>_old is not taken for the backup of an update that sent no rename',
     'app/recovery.py',
     '        backup = old_name in present and rec.get("rename_sent") is not False\n',
     '        backup = old_name in present\n',
     'test_dead_host_everywhere.py'),
    ('a start sent at recovery without an answer is said as tried, not as nothing tried',
     'app/recovery.py',
     '                  f"stays for the next start ({str(e)[:200]})")\n'
     '            return _t("recovery_kept_start_unanswered", name=label)\n',
     '                  f"stays for the next start ({str(e)[:200]})")\n'
     '            return _t("recovery_host_unreachable", name=label)\n',
     'test_dead_host_everywhere.py'),
    ('…and keeps the note',
     'app/recovery.py',
     '                  f"stays for the next start ({str(e)[:200]})")\n'
     '            return _t("recovery_kept_start_unanswered", name=label)\n',
     '                  f"stays for the next start ({str(e)[:200]})")\n'
     '            clear_inflight(config, host, path)\n'
     '            return _t("recovery_kept_start_unanswered", name=label)\n',
     'test_dead_host_everywhere.py'),
    ('…in every language (recovery_kept_start_unanswered)',
     'app/lang/pl.json',
     '"recovery_kept_start_unanswered": "⚠️ Aktualizacja `{name}`',
     '"recovery_kept_start_unanswered": "⚠️ Aktualizacja',
     'test_dead_host_everywhere.py'),
    # Review of 1dacd8a: the kept note goes only where a later update ends
    # with <name> running under its name; a later update that is cut off
    # too carries over what the earlier note knew.
    ('a later update that fails keeps the earlier note for the start',
     'app/update_checker.py',
     '            ran = bool((config.get("State") or {}).get("Running"))\n',
     '            ran = bool((config.get("State") or {}).get("Running"))\n'
     '            self._drop_kept(name)\n',
     'test_dead_host_everywhere.py'),
    ('…drops it when it went through still starting',
     'app/update_checker.py',
     '                self._save_history(name, image, True, self._t(\n                    "upd_slow_start_hist", detail=detail))\n                self._drop_kept(name)\n',
     '                self._save_history(name, image, True, self._t(\n                    "upd_slow_start_hist", detail=detail))\n',
     'test_dead_host_everywhere.py'),
    ('…drops it when it recreated a container removed at the stop',
     'app/update_checker.py',
     '                self._save_history(name, image, True, detail + suffix)\n'
     '                self._drop_kept(name)\n',
     '                self._save_history(name, image, True, detail + suffix)\n',
     'test_dead_host_everywhere.py'),
    ('…drops it when its rollback put the backup back and started it',
     'app/update_checker.py',
     '        if ok:\n'
     '            # `name` runs under its name again: a note an earlier,\n',
     '        if False:\n'
     '            # `name` runs under its name again: a note an earlier,\n',
     'test_dead_host_everywhere.py'),
    ('a note kept a second time reads the earlier one before writing over it',
     'app/update_checker.py',
     '                if os.path.exists(dst):\n'
     '                    self._carry_over(src, dst)\n',
     '                if False:\n'
     '                    self._carry_over(src, dst)\n',
     'test_dead_host_everywhere.py'),
    ('…keeps that <name> ran before the first cut',
     'app/update_checker.py',
     '                    and earlier.get("ran") is True):\n'
     '                rec["ran"] = True\n',
     '                    and earlier.get("ran") is True):\n'
     '                pass\n',
     'test_dead_host_everywhere.py'),
    ('…and that <name>_old is the earlier run\'s backup when this run sent no rename',
     'app/update_checker.py',
     '            if rec.get("rename_sent") is False:\n',
     '            if False:\n',
     'test_dead_host_everywhere.py'),
    ('…but only from a note the start would still act on, younger than a day',
     'app/update_checker.py',
     '            if (note_age(earlier) <= INFLIGHT_TRUST_SECONDS\n',
     '            if (True\n',
     'test_dead_host_everywhere.py'),
    ('…and still from one just under a day old',
     'app/update_checker.py',
     '            if (note_age(earlier) <= INFLIGHT_TRUST_SECONDS\n',
     '            if (note_age(earlier) <= INFLIGHT_TRUST_SECONDS // 2\n',
     'test_dead_host_everywhere.py'),
    ('a kept note\'s age is counted from its own time',
     'app/recovery.py',
     '        return time.time() - float(rec.get("ts") or 0)\n',
     '        return 0\n',
     'test_dead_host_everywhere.py'),
    # ── F3: the schedule, the setup wizard, the backup sentences, a
    # restore's rollback (test_schedule_wizard_backup.py) ──
    ('validate_cron turns away a step of 0 (*/0)',
     'app/scheduler.py',
     '                if int(pattern[2:]) == 0:\n',
     '                if int(pattern[2:]) == 0 and False:\n',
     'test_schedule_wizard_backup.py'),
    ('…and a step of 0 on a range (1-5/0)',
     'app/scheduler.py',
     '                if int(step_part) == 0:\n',
     '                if int(step_part) == 0 and False:\n',
     'test_schedule_wizard_backup.py'),
    ('the scheduler loop outlives a schedule that raises',
     'app/scheduler.py',
     '            return cron_matches(expr, now)\n'
     '        except Exception as e:\n',
     '            return cron_matches(expr, now)\n'
     '        except ValueError as e:\n',
     'test_schedule_wizard_backup.py'),
    ('…runs no pass for it, as for any schedule it cannot use',
     'app/scheduler.py',
     '                      f"runs until it is changed.", flush=True)\n'
     '            return False\n',
     '                      f"runs until it is changed.", flush=True)\n'
     '            return True\n',
     'test_schedule_wizard_backup.py'),
    ('validate_cron turns away a value outside its field (minute 61)',
     'app/scheduler.py',
     '            if not lo <= int(v) <= hi:\n',
     '            if int(v) < 0:\n',
     'test_schedule_wizard_backup.py'),
    ('…day-of-week takes 7 as Sunday',
     'app/scheduler.py',
     '    bounds = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))\n',
     '    bounds = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))\n',
     'test_schedule_wizard_backup.py'),
    ('…a range written backwards (5-1) is turned away',
     'app/scheduler.py',
     '                _in_range(start_s); _in_range(end_s)\n'
     '                if int(start_s) > int(end_s):\n'
     '                    raise ValueError("backwards")\n'
     '            else:\n',
     '                _in_range(start_s); _in_range(end_s)\n'
     '            else:\n',
     'test_schedule_wizard_backup.py'),
    ('a pass that throws ends the pass, the scheduler thread goes on',
     'app/scheduler.py',
     '                    except Exception as e:                  # noqa: BLE001\n'
     '                        # Whatever throws outside',
     '                    except KeyboardInterrupt as e:          # noqa: BLE001\n'
     '                        # Whatever throws outside',
     'test_schedule_wizard_backup.py'),
    ('…the failed pass is logged with its minute and the reason',
     'app/scheduler.py',
     '                        print(f"Scheduled check at {current_minute} "\n'
     '                              f"failed: {e}", flush=True)\n',
     '                        pass\n',
     'test_schedule_wizard_backup.py'),
    ('…and says so once per schedule, not every round',
     'app/scheduler.py',
     '            if getattr(self, "_cron_unusable", None) != expr:\n',
     '            if True:\n',
     'test_schedule_wizard_backup.py'),
    ('the wizard checks the schedule the way Settings does',
     'app/web_ui.py',
     '                if _cron and not _validate_cron(_cron)[0]:\n',
     '                if False:\n',
     'test_schedule_wizard_backup.py'),
    ('…and sends a schedule it cannot use back to the wizard',
     'app/web_ui.py',
     '                    self._send_redirect("/setup?cron=1")\n',
     '                    self._send_redirect("/setup")\n',
     'test_schedule_wizard_backup.py'),
    ('…where the page says why',
     'app/web_ui.py',
     '''{'<p class="login-error">' + _e(t("web_setup_cron_invalid")) + '</p>' if cron_error else ''}\n''',
     '''{'<p class="login-error">' + _e(t("web_setup_cron_invalid")) + '</p>' if False else ''}\n''',
     'test_schedule_wizard_backup.py'),
    ('a cron example on a page keeps its stars',
     'app/web_ui.py',
     '    text = re.sub(r"\\*([^*\\s](?:[^*\\n]*[^*\\s])?)\\*", r"\\1", text)\n',
     '    text = re.sub(r"\\*([^*\\n]+)\\*", r"\\1", text)\n',
     'test_schedule_wizard_backup.py'),
    ('a run of stars in a history log is not taken for a bold pair',
     'app/web_ui.py',
     '    text = re.sub(r"\\*([^*\\s](?:[^*\\n]*[^*\\s])?)\\*", r"\\1", text)\n',
     '    text = re.sub(r"\\*(?=\\S)([^*\\n]*?\\S)\\*", r"\\1", text)\n',
     'test_schedule_wizard_backup.py'),
    ('a failed restore puts back only files that changed: a read-only directory says "nothing restored"',
     'app/backup.py',
     '                    if _read_bytes(path) == data:\n'
     '                        continue\n',
     '                    if False:\n'
     '                        continue\n',
     'test_schedule_wizard_backup.py'),
    ("the first-run refusal doesn't send you to an export with passwords and tokens",
     'app/lang/en.json',
     '  "web_backup_import_needs_password": "This backup has no Web UI password, so it can\'t finish the setup.',
     '  "web_backup_import_needs_password": "This backup has no Web UI password: the normal export leaves passwords out. Set a password in the setup wizard first and restore the backup afterwards under Settings, or use an export with passwords and tokens. Ignored:',
     'test_schedule_wizard_backup.py'),
    ('…and says a WEB_PASSWORD is in no export, in every language',
     'app/lang/ja.json',
     'WEB_PASSWORD で設定したパスワードはどの書き出しにも含まれません。先にウィザードを完了し',
     '先にウィザードを完了し',
     'test_schedule_wizard_backup.py'),
    ("the wizard's restore button no longer promises a normal backup the skip",
     'app/lang/en.json',
     '  "web_setup_restore_intro": "Moving from another install? An export with passwords and tokens restores here and skips the rest of this. A normal backup has no password in it,',
     '  "web_setup_restore_intro": "Already have a backup from another install, or from this one? Restore it and skip the rest of this. Ignored:',
     'test_schedule_wizard_backup.py'),
    ('…the restore intro names WEB_PASSWORD in every language',
     'app/lang/zh.json',
     '；通过 WEB_PASSWORD 设置的密码也不在任何导出中。其他情况',
     '。其他情况',
     'test_schedule_wizard_backup.py'),
    ('a normal export of an instance with the "no password" tick finishes the wizard',
     'app/web_ui.py',
     '                        and _bs.get("web_auth_disabled") is not True):\n',
     '                        and True):\n',
     'test_schedule_wizard_backup.py'),
    ("the wizard's restore intro says a normal backup with the tick skips the rest too",
     'app/lang/en.json',
     ', so it does the same only if the old install ran with the “no password” tick, and a password',
     ', and a password',
     'test_schedule_wizard_backup.py'),
    ('…naming the tick, in every language',
     'app/lang/ko.json',
     "이전 설치가 '비밀번호 없이'로 운영되던",
     '이전 설치가 비밀번호 없이 운영되던',
     'test_schedule_wizard_backup.py'),
    ('docs/web-ui.md says the same about the normal backup and the tick',
     'docs/web-ui.md',
     'has no password in it, so it only does if the old instance ran with the tick,\n',
     'has no password in it,\n',
     'test_schedule_wizard_backup.py'),
    ("the wizard's schedule sentence is there in every language",
     'app/lang/pl.json',
     '  "web_setup_cron_invalid": ',
     '  "web_setup_cron_invalidx": ',
     'test_schedule_wizard_backup.py'),
    # ── F4: a queued self-update, the swap's records, the cleanup queue
    # and the pending list (test_selfupdate_cleanup_handover.py). Each
    # mutation applied by hand in a copy, red without a traceback
    # (scratchpad f4/runmut.py). ──
    ('a queued self-update starts from a release that hands nothing on',
     'app/update_engine.py',
     '            after = getattr(self, "_hand_on_selfupdate", None)\n',
     '            after = None\n',
     'test_selfupdate_cleanup_handover.py'),
    ("…and from a direct /selfupdate's own release",
     'app/selfupdate.py',
     '            _hand_on(ctx)\n'
     '            engine.kick_drain()\n',
     '            engine.kick_drain()\n',
     'test_selfupdate_cleanup_handover.py'),
    ('…and when the last release came between its claim and its queue line',
     'app/selfupdate.py',
     '        if free:\n'
     '            _hand_on(ctx)\n',
     '        if False:\n'
     '            _hand_on(ctx)\n',
     'test_selfupdate_cleanup_handover.py'),
    ('a swap that breaks before the helper pull says it did not happen',
     'app/selfupdate.py',
     '                      own=own_name)\n'
     '        return\n'
     '    except Exception as e:                                  # noqa: BLE001\n'
     '        _not_happened(ctx, ctx.t("selfupdate_not_happened",\n',
     '                      own=own_name)\n'
     '        return\n'
     '    except ZeroDivisionError as e:\n'
     '        _not_happened(ctx, ctx.t("selfupdate_not_happened",\n',
     'test_selfupdate_cleanup_handover.py'),
    ('…and takes its marker and history row back',
     'app/selfupdate.py',
     '                                 error=str(e)[:200]), reply_to,\n'
     '                      own=own_name)\n',
     '                                 error=str(e)[:200]), reply_to)\n',
     'test_selfupdate_cleanup_handover.py'),
    ("a /cleanup during a scheduled pass waits for the pass's end",
     'app/update_engine.py',
     '            return not _holds_drain_here(engine)\n',
     '            return False\n',
     'test_selfupdate_cleanup_handover.py'),
    ("…the pass's own cleanups know their thread",
     'app/update_engine.py',
     '                                       or []) + [threading.get_ident()]\n',
     '                                       or [])\n',
     'test_selfupdate_cleanup_handover.py'),
    ("…and another thread's hold ending first leaves the pass's hold in place",
     'app/update_engine.py',
     '                if me in holders:\n'
     '                    holders.remove(me)\n',
     '                if False:\n'
     '                    holders.remove(me)\n',
     'test_selfupdate_cleanup_handover.py'),
    ("a cleanup is not queued during a self-update's swap",
     'app/cleanup_queue.py',
     '    if _being_stopped() or getattr(engine, "_swap_in_flight", False):\n'
     '        return None\n',
     '    if _being_stopped():\n'
     '        return None\n',
     'test_selfupdate_cleanup_handover.py'),
    ('"I\'ll do it manually" rewrites the pending list under its lock',
     'app/telegram_bot.py',
     '        with pending.LOCK:\n',
     '        if True:\n',
     'test_selfupdate_cleanup_handover.py'),
    # F4 review: the automatic check's own release is what hands a
    # /selfupdate queued during it on — and, when the check broke,
    # cancels it with a message (red on a5b226e, measured).
    ("the automatic self-update check's release hands a queued "
     "self-update on, and cancels it when the check broke",
     'app/telegram_bot.py',
     '            self.engine.release_update()\n',
     '            self.engine.release_update(after=lambda: None)\n',
     'test_selfupdate_cleanup_handover.py'),
    # Second F4 review: a swap that did not happen is not "applied" —
    # the scheduler's loop ended with that tick (measured on 5e04b2d).
    ("the automatic check answers 'applied' only when the swap's flag is "
     "still up, so the scheduler goes on after a swap that did not happen",
     'app/telegram_bot.py',
     '        if getattr(ctx, "_swap_in_flight", False):\n'
     '            return True\n',
     '        if True:\n'
     '            return True\n',
     'test_selfupdate_cleanup_handover.py'),
    ("…while a swap that went through still ends the tick",
     'app/telegram_bot.py',
     '        if getattr(ctx, "_swap_in_flight", False):\n'
     '            return True\n',
     '        if False:\n'
     '            return True\n',
     'test_selfupdate_cleanup_handover.py'),
    ("…and its deferred-check marker is taken back",
     'app/telegram_bot.py',
     '                os.remove(self.config.deferred_check_file)\n',
     '                pass\n',
     'test_selfupdate_cleanup_handover.py'),
    # F5 — labels, exclusions and the guards the 3.0 audit found missing.
    # A19: a batch inspect that lost one container keeps the others' labels.
    ("a label read that lost one container (exit 1/125) keeps the pin and "
     "opt-out labels of the others",
     'app/update_checker.py',
     '                data = self._partial_inspect(r)\n                if not data:\n',
     '                data = []\n                if not data:\n',
     'test_scope_parity.py'),
    ("…while a failed label read with no JSON still says the labels are off",
     'app/update_checker.py',
     '                data = self._partial_inspect(r)\n                if not data:\n',
     '                data = self._partial_inspect(r)\n                if False:\n',
     'test_scope_parity.py'),
    # A10: the monitor takes EXCLUDE_CONTAINERS with the update path's
    # wildcards.
    ("the monitor leaves out EXCLUDE_CONTAINERS with the same wildcards as "
     "the update path",
     'app/monitor.py',
     '        if name_matches(name, self.config.exclude_containers or []):\n',
     '        if name in (self.config.exclude_containers or []):\n',
     'test_scope_parity.py'),
    # A11: one decision for the update and its dry run.
    ("Compose is local-only: a remote container is recreated standalone, "
     "and the dry run says so",
     'app/update_checker.py',
     '    if (host_name or LOCAL_HOST) != LOCAL_HOST:\n        return None, "remote"\n',
     '    if False:\n        return None, "remote"\n',
     'test_scope_parity.py'),
    ("the dry run resolves a relative compose label against its working_dir "
     "like the update",
     'app/readouts.py',
     '                         u.get("compose_dir"))[1] == "compose":\n',
     '                         None)[1] == "compose":\n',
     'test_scope_parity.py'),
    # A14: maintenance skips the disk check and the cleanup behind it.
    ("maintenance mode skips the disk check (and its cleanup)",
     'app/scheduler.py',
     '                            and not _maint_active(self.config)):\n',
     '                            and True):\n',
     'test_scheduler_maintenance.py'),
    # A15: the persisted once-a-day disk warning holds across a restart.
    ("the disk warning is said once a day, across a restart too",
     'app/scheduler.py',
     '        if action == "silent":\n            return  # already warned today (persisted throttle)\n',
     '        if False:\n            return  # already warned today (persisted throttle)\n',
     'test_gate_guards.py'),
    # A16: Telegram's half of the maintenance gate.
    ("maintenance mode keeps Telegram's automatic messages back",
     'app/telegram_bot.py',
     '                if _maint_active(self.config):\n                    return None\n',
     '                if False:\n                    return None\n',
     'test_gate_guards.py'),
    # A18: #35, still on the old image after the recreate.
    ("an update that leaves the container on the old image is a failure, "
     "not an OK (#35)",
     'app/update_checker.py',
     '        if pulled_id and running_id and pulled_id != running_id:\n',
     '        if False:\n',
     'test_gate_guards.py'),
    # A90: the last check before a stored link becomes an href.
    ("_link_anchor renders no link for an unsafe scheme, whoever calls it",
     'app/web_ui.py',
     '            if not url or not is_safe_link(url):\n',
     '            if not url:\n',
     'test_gate_guards.py'),
    # A26: /check's self-update hint, driven through the real /check.
    ("/check says when a Docksentry update is available",
     'app/telegram_bot.py',
     '        if checker.has_selfupdate_available():\n',
     '        if False:\n',
     'test_checkimages.py'),
    ("…and only when the checker says so",
     'app/telegram_bot.py',
     '        if checker.has_selfupdate_available():\n',
     '        if True:\n',
     'test_checkimages.py'),
    # A27: the denied-pull hint, driven through the real selfupdate.run.
    ("a denied self-update pull names both likely causes",
     'app/selfupdate.py',
     '        if "access denied" in _low or "repository does not exist" in _low:\n',
     '        if False and ("access denied" in _low\n'
     '                      or "repository does not exist" in _low):\n',
     'test_selfupdate_pull_hint.py'),
    ("…whatever the case of the daemon's words",
     'app/selfupdate.py',
     '        _low = (pull.stderr or "").lower()\n',
     '        _low = (pull.stderr or "")\n',
     'test_selfupdate_pull_hint.py'),
    # The #65 call site, driven since F5 instead of grepped.
    ("the compose update resolves a relative label against its working_dir",
     'app/update_checker.py',
     '            host_name, project, service, config_file, working_dir,\n'
     '            files_of=self._compose_files)\n',
     '            host_name, project, service, config_file, None,\n'
     '            files_of=self._compose_files)\n',
     'test_compose_relative_config.py'),
    # ── F6: the small findings of the 3.0 audit. Each applied by hand in
    # a copy of the tree, red without a traceback (scratchpad f6). ──
    ("the webhook probe's address goes into the audit log redacted",
     'app/web_ui.py',
     '            if path == "/api/test_webhook" and "url" in params:\n',
     '            if False:\n',
     'test_small_findings.py'),
    ("Telegram's restore answer escapes the underscores of setting names",
     'app/telegram_bot.py',
     '        parts[i] = parts[i].replace("_", "\\\\_")\n',
     '        pass\n',
     'test_small_findings.py'),
    ("the allow-list start-log line sends people to Connections",
     'app/config.py',
     '    return "Connections" if key in CONNECTIONS_ACCESS_KEYS else "Settings"\n',
     '    return "Settings"\n',
     'test_small_findings.py'),
    ("…and so does the restore sentence",
     'app/lang/de.json',
     'bis du sie unter Verbindungen neu setzt',
     'bis du sie unter Einstellungen neu setzt',
     'test_small_findings.py'),
    ("Discord's Cancel follows the owner rule",
     'app/discord_bot.py',
     '            if verdict == confirm.NOT_YOURS:\n'
     '                return self.t("chan_confirm_not_yours")\n',
     '            if False:\n'
     '                return self.t("chan_confirm_not_yours")\n',
     'test_small_findings.py'),
    ("the heartbeat's start line says the interval it really keeps",
     'app/heartbeat.py',
     '    if beat.interval % ROUND:\n',
     '    if False:\n',
     'test_small_findings.py'),
    ("a batch's opening is one attempt, never held",
     'app/telegram_bot.py',
     '        open_say=lambda text: bot.send_message(text, auto=auto, once=True))\n',
     '        open_say=None)\n',
     'test_small_findings.py'),
    ("…the status sends its opening through it",
     'app/live_status.py',
     '                self.opened(text, self.open_say(text))\n',
     '                self.opened(text, self.say(text))\n',
     'test_small_findings.py'),
    ("…and a check's opening is one attempt too",
     'app/live_status.py',
     '                self.sender, self.sender.send_message(text, once=True),\n',
     '                self.sender, self.sender.send_message(text),\n',
     'test_small_findings.py'),
    ("a status cut for length keeps the host heading of the lines left",
     'app/live_status.py',
     '        text = build(lines, dropped, waiting, carry)\n',
     '        text = build(lines, dropped, waiting)\n',
     'test_small_findings.py'),
    ("Docker Hub credentials under the canonical key are not called anonymous",
     'app/main.py',
     '    if "docker.io" in both or "docker.io" in pull_only:\n'
     '        hub_unread = []\n',
     '    if False:\n'
     '        hub_unread = []\n',
     'test_small_findings.py'),
    ("an inspect timeout after a listing that answered leaves the host alone",
     'app/monitor.py',
     '            except subprocess.TimeoutExpired:\n'
     '                # The listing answered, so the daemon did: an inspect\n',
     '            except ZeroDivisionError:\n'
     '                # The listing answered, so the daemon did: an inspect\n',
     'test_small_findings.py'),
    ("an earlier version's note for a remote host moves to that host's journal",
     'app/recovery.py',
     '    _hand_on_legacy_note(config)\n',
     '',
     'test_small_findings.py'),
    ("…and one that cannot move is never acted on against the local host",
     'app/recovery.py',
     '    if (path is None and host in (None, "", "local")\n',
     '    if (False and path is None and host in (None, "", "local")\n',
     'test_small_findings.py'),
    ("the dry run on several hosts says 'all up to date' only when each was checked",
     'app/telegram_bot.py',
     '        self._close_check(held, failed=failed,\n'
     '                          said=found or pins_said,\n',
     '        self._close_check(held, failed=failed and not targets,\n'
     '                          said=found or pins_said,\n',
     'test_small_findings.py'),
    ("a scoped /check says 'up to date' only when each host was checked",
     'app/telegram_bot.py',
     '        self._close_check(\n'
     '            held, failed=failed, said=found or pins_said,\n',
     '        self._close_check(\n'
     '            held, failed=False, said=found or pins_said,\n',
     'test_small_findings.py'),
    ("a scoped /update says 'no pending updates' only when each host was checked",
     'app/telegram_bot.py',
     '            if not check_failed:\n',
     '            if True:\n',
     'test_small_findings.py'),
    ("a button whose data Telegram would refuse is left out, not the message",
     'app/telegram_bot.py',
     '                data["reply_markup"] = json.dumps(_fit_keyboard(reply_markup))\n',
     '                data["reply_markup"] = json.dumps(reply_markup)\n',
     'test_small_findings.py'),
    ("Telegram's stop question is answered on the monotonic clock",
     'app/telegram_bot.py',
     '            user_id, self._now(), ttl=self.STOP_CONFIRM_TTL)\n',
     '            user_id, time.time(), ttl=self.STOP_CONFIRM_TTL)\n',
     'test_small_findings.py'),
    ("…and asked on it",
     'app/telegram_bot.py',
     '            pending, {"arg": arg, "raw": raw_arg, "button": button},\n            str(asker) if asker is not None else "", self._now(),\n',
     '            pending, {"arg": arg, "raw": raw_arg, "button": button},\n            str(asker) if asker is not None else "", time.time(),\n',
     'test_small_findings.py'),
    ("a one-try message that did not go out is named in the log",
     'app/telegram_bot.py',
     '            _first = (str(text).strip().splitlines() or [""])[0][:80]\n',
     '            _first = ""\n',
     'test_small_findings.py'),
    ("the Telegram audit seam reads the command word up to any whitespace",
     'app/telegram_bot.py',
     '                _words = text.split(maxsplit=1)\n',
     '                _words = text.split(" ", 1)\n',
     'test_small_findings.py'),
    ("/help for an alias is the command's help",
     'app/telegram_bot.py',
     '        decl = commands.for_word(requested)\n',
     '        decl = commands.by_name(requested)\n',
     'test_small_findings.py'),
    ("`/help /` is the overview",
     'app/telegram_bot.py',
     '            self._cmd_help("/help", checker, scheduler, user_id)\n'
     '            return\n',
     '            requested = None\n',
     'test_small_findings.py'),
    ("a release candidate ranks above a later-numbered beta",
     'app/changelog.py',
     '    return base + (0, m.group(4).lower(), int(m.group(5)))  # prerelease\n',
     '    return base + (0, "", int(m.group(5)))  # prerelease\n',
     'test_changelog_versions.py'),
    ("…so the release channel moves `beta` to it",
     'app/changelog.py',
     '    return base + (0, m.group(4).lower(), int(m.group(5)))  # prerelease\n',
     '    return base + (0, "", int(m.group(5)))  # prerelease\n',
     'test_small_findings.py'),
    ("no code span inside an italic paragraph of /help backup",
     'app/lang/fr.json',
     'La copie dans /data/backups/',
     'La copie dans `/data/backups/`',
     'test_small_findings.py'),
    ("a pending file removed during an update stays empty",
     'app/update_engine.py',
     '                    elif not os.path.exists(pending_file):\n'
     '                        updates = []\n',
     '                    elif False:\n'
     '                        updates = []\n',
     'test_single_update_report.py'),
    ("an update window whose times cannot be read is closed",
     'app/update_window.py',
     '    if start is None or end is None:\n',
     '    if start is None or end is None:\n'
     '        return True  # MUTATION: the old "no restriction"\n',
     'test_update_window_enforcement.py'),
    ("a queued cleanup's result that arrives early stays on the Web banner",
     'app/web_ui.py',
     '                        if run.get("delivered"):\n',
     '                        if False:\n',
     'test_web_cleanup_hosts.py'),
    ("…and the hosts that ran at once keep their lines beside it",
     'app/web_ui.py',
     '                            run["lines"] = [ln for ln in lines\n'
     '                                            if not ln.get("queued")\n'
     '                                            ] + run["lines"]\n',
     '                            pass  # MUTATION: the late result alone\n',
     'test_web_cleanup_hosts.py'),
    ("…but not this click's 'queued' line",
     'app/web_ui.py',
     '                            run["lines"] = [ln for ln in lines\n'
     '                                            if not ln.get("queued")\n'
     '                                            ] + run["lines"]\n',
     '                            run["lines"] = lines + run["lines"]\n',
     'test_web_cleanup_hosts.py'),
    ("…the result marks the run as delivered",
     'app/web_ui.py',
     '                    run["delivered"] = True\n',
     '                    pass\n',
     'test_web_cleanup_hosts.py'),
    ("the Web cleanup banner shows the chat's words without Markdown",
     'app/web_ui.py',
     '                text = _e(_strip_md(ln["text"])).replace("\\n", "<br>")\n',
     '                text = _e(ln["text"]).replace("\\n", "<br>")\n',
     'test_web_cleanup_hosts.py'),
    ("after a pause a second try waits and is not let in beside the first",
     'app/webauth.py',
     '                if left <= 0:\n'
     '                    return 1\n',
     '                if left <= 0:\n'
     '                    return 0\n',
     'test_web_signin_guard.py'),
    ("a host that answered at the queue and not at the gate is left out",
     'app/cleanup_queue.py',
     '        if _running(backend) is None:\n'
     '            return None\n',
     '        if _running(backend) is None:\n'
     '            pass\n',
     'test_cleanup_queue.py'),
    ("what a host showed before a gap is no evidence for after it",
     'app/cleanup_queue.py',
     '        for nm in names:\n'
     '            tracks.pop(host_key(n, nm), None)\n',
     '        for nm in ():\n'
     '            tracks.pop(host_key(n, nm), None)\n',
     'test_cleanup_queue.py'),
    ("/checkimages reports a host that could not be read, not skips it",
     'app/container_flags.py',
     '        except Exception as e:\n'
     '            replies.append(Reply("host_check_failed",\n'
     '                                 {"host": getattr(host, "name", "local"),\n'
     '                                  "error": _reclaim_error(e, t)},\n'
     '                                 host=host, host_is_local=local, ok=False))\n'
     '            continue\n',
     '        except Exception as e:\n'
     '            continue\n',
     'test_checkimages.py'),
    ("a script still gets 401 with WWW-Authenticate",
     'app/web_ui.py',
     '                self.send_header("WWW-Authenticate",\n'
     '                                 \'Basic realm="Docksentry", charset="UTF-8"\')\n',
     '                pass\n',
     'test_web_login.py'),
    ("Basic Auth verifies through webauth, so a hash works",
     'app/web_ui.py',
     '                    and webauth.username_matches(user, want_user)\n'
     '                    and webauth.verify(pw, current))):\n',
     '                    and webauth.username_matches(user, want_user)\n'
     '                    and pw == current)):\n',
     'test_web_login.py'),
    ('the leftover card offers the docker rm command',
     'app/web_ui.py',
     '                _cmd = (f"<pre>docker rm {_e(\' \'.join(_cmd_names))}</pre>"\n'
     '                        if _cmd_names else "")\n',
     '                _cmd = ""\n',
     'test_leftover_backups.py'),
    ("a confirmation table is swept by the deadline the caller gives",
     'app/confirm.py',
     '        sweep(table, now, ttl)\n',
     '        sweep(table, now)\n',
     'test_confirm_core.py'),
    ("with a host failed and no status, a dry run or scoped /check names the hosts that are up to date",
     'app/telegram_bot.py',
     '        elif held:\n'
     '            self.send_message("\\n".join(held))\n',
     '        elif False:\n'
     '            self.send_message("\\n".join(held))\n',
     'test_small_findings.py'),
    ("…but not a host the status already shows",
     'app/telegram_bot.py',
     '        if not (status is not None and status.host(line)):\n'
     '            held.append(line)\n',
     '        if True:\n'
     '            held.append(line)\n',
     'test_small_findings.py'),
    ("…and with every host checked the one closing line says it, nothing beside it",
     'app/telegram_bot.py',
     '        if not failed:\n'
     '            closing()\n'
     '        elif held:\n',
     '        if not failed:\n'
     '            closing()\n'
     '        if held:\n',
     'test_small_findings.py'),
    ("a dry run that found updates does not close with 'all up to date'",
     'app/telegram_bot.py',
     '        if said:\n'
     '            return\n'
     '        if not failed:\n',
     '        if False:\n'
     '            return\n'
     '        if not failed:\n',
     'test_telegram_dispatch_matrix.py'),
    # F7: the rollback asks in three states and never removes the only
    # copy; it says how it ended, and the start's restore says
    # 'started' only where the start answered (test_rollback_flap.py).
    ('F7: the rollback does not take an unanswered inspect of <name>_old for a backup that is there',
     'app/update_checker.py',
     '        got = self._probe_id(old_name)\n'
     '        if got is None:\n',
     '        got = self._probe_id(old_name)\n'
     '        got = "?" if got is None else got\n'
     '        if got is None:\n',
     'test_rollback_flap.py'),
    ('…nor for one that is not there: with no answer nothing is touched and the note stays',
     'app/update_checker.py',
     '        if got is None:\n'
     '            self._debug(f"  Rollback: no answer whether {old_name} is "\n',
     '        if False:\n'
     '            self._debug(f"  Rollback: no answer whether {old_name} is "\n',
     'test_rollback_flap.py'),
    ("…an earlier run's <name>_old (another Id) is never put in <name>'s place",
     'app/update_checker.py',
     '            return got == expect_id\n',
     '            return True\n',
     'test_rollback_flap.py'),
    ('…and is left alone',
     'app/update_checker.py',
     '        if not ours:\n',
     '        if False:\n',
     'test_rollback_flap.py'),
    ("…without an Id, the backup is this run's only where <name> is known to be gone",
     'app/update_checker.py',
     '        return None if there is None else not there\n',
     '        return True\n',
     'test_rollback.py'),
    ('…and with no answer about <name>, nothing is touched',
     'app/update_checker.py',
     '        if ours is None:\n',
     '        if False:\n',
     'test_rollback.py'),
    ("a rollback whose start got no answer says so, not 'did not start'",
     'app/update_checker.py',
     '            return True if self._runs(name) is True else None\n',
     '            return True if self._runs(name) is True else False\n',
     'test_rollback_flap.py'),
    ('…and one whose start was refused says it did not start',
     'app/update_checker.py',
     '        self._rollback_end = {True: "restored", False: "not_started",\n',
     '        self._rollback_end = {True: "restored", False: "restored",\n',
     'test_rollback_flap.py'),
    ("'rolled back' only where the old container was put back and started",
     'app/update_checker.py',
     '        if back:\n            return self._t("upd_rb_done")\n',
     '        if True:\n            return self._t("upd_rb_done")\n',
     'test_rollback_flap.py'),
    ("…'did not start again' where its start was refused",
     'app/update_checker.py',
     '        if end == "not_started":\n',
     '        if False:\n',
     'test_rollback_flap.py'),
    ('…and a rollback that did not finish keeps the note for the next start',
     'app/update_checker.py',
     '            return self._t("upd_rb_none", **words)\n        self._keep_inflight(name, failed=failed, src=src)\n',
     '            return self._t("upd_rb_none", **words)\n',
     'test_rollback_flap.py'),
    ('the health-check rollback says how it ended',
     'app/update_checker.py',
     '                undo = self._rollback_words(name, old_name, back,\n'
     '                                            failed=True)\n',
     '                undo = " — rolled back"\n',
     'test_rollback_flap.py'),
    ('…and so does the rollback after a refused new container',
     'app/update_checker.py',
     '                if not back:\n'
     '                    msg += self._rollback_words(name, old_name, back,\n',
     '                if False:\n'
     '                    msg += self._rollback_words(name, old_name, back,\n',
     'test_rollback_flap.py'),
    ('…and the one after a new container on the old image',
     'app/update_checker.py',
     '                       f"{self._rollback_words(name, old_name, back, failed=True)}")\n',
     '                       " — rolled back")\n',
     'test_rollback_flap.py'),
    ('a rename that got no answer and did not happen: <name> is said stopped under its name, the next start starts it',
     'app/update_checker.py',
     '            if (journaled and not renamed and end in ("none", "other")\n',
     '            if (False and not renamed and end in ("none", "other")\n',
     'test_rollback_flap.py'),
    ('…with the note kept',
     'app/update_checker.py',
     '                self._keep_inflight(name)\n'
     '                older = (',
     '                older = (',
     'test_rollback_flap.py'),
    ("…and a cut-off update's rollback says how it ended",
     'app/update_checker.py',
     '            if journaled and end not in (None, "none"):\n',
     '            if False:\n',
     'test_rollback_flap.py'),
    ("the dependent recreate's rollback does not put an earlier <name>_old in place",
     'app/update_checker.py',
     '            back = self._rollback_to_old(name, old_name, expect_id=orig_id,\n',
     '            back = self._rollback_to_old(name, old_name, expect_id="",\n',
     'test_rollback_flap.py'),
    ('the note carries the Id the update started from',
     'app/update_checker.py',
     '                if cid:\n'
     '                    rec["id"] = cid\n',
     '                if False:\n'
     '                    rec["id"] = cid\n',
     'test_rollback_flap.py'),
    ('…read from the container before the update',
     'app/update_checker.py',
     '            orig_id = str(config.get("Id") or "")\n'
     '            self._debug(f"  Recreating container: {name}")\n',
     '            orig_id = ""\n'
     '            self._debug(f"  Recreating container: {name}")\n',
     'test_rollback_flap.py'),
    ('a start that finds the original under <name> beside an older <name>_old starts it, leaves the older one',
     'app/recovery.py',
     '        if live and backup and path and _is(backend, name, rec.get("id")):\n',
     '        if False:\n',
     'test_rollback_flap.py'),
    ('…only where <name> carries that Id',
     'app/recovery.py',
     '            and (getattr(r, "stdout", "") or "").strip() == cid)\n',
     '            and (getattr(r, "stdout", "") or "").strip() != cid)\n',
     'test_rollback_flap.py'),
    ("the start's restore says 'started' only where the start answered yes",
     'app/recovery.py',
     '            if not ok:\n'
     '                print(f"Recovery of {label}: restored, the start was "\n',
     '            if False:\n'
     '                print(f"Recovery of {label}: restored, the start was "\n',
     'test_rollback_flap.py'),
    ('…and says it got no answer where it got none',
     'app/recovery.py',
     '            return _t("recovery_restored_start_unanswered", name=label)\n',
     '            return _t("recovery_restored", name=label)\n',
     'test_rollback_flap.py'),
    ('…in every language',
     'app/lang/de.json',
     '"recovery_restored_not_started": "⚠️ Ein Update wurde mitten im Wechsel unterbrochen. `{name}`',
     '"recovery_restored_not_started": "⚠️ Ein Update wurde mitten im Wechsel unterbrochen. `{Name}`',
     'test_rollback_flap.py'),
    # F7 review: a refusal is no answer unless the daemon says the
    # container is not there; a refused rename starts `web` again; a
    # failed update's unfinished rollback is said as such at the start
    # (test_rollback_flap.py).
    ("F7 review: a refused inspect is 'not there' only in the daemon's words, a link that fails fast is no answer",
     'app/update_checker.py',
     '            return "" if _gone(said) else None\n',
     '            return ""\n',
     'test_rollback_flap.py'),
    ("…and the daemon's 'no such container' still is 'not there'",
     'app/update_checker.py',
     '            return "" if _gone(said) else None\n',
     '            return None\n',
     'test_rollback_flap.py'),
    ("a rename that came back non-zero is looked at, not left with the host's journal",
     'app/update_checker.py',
     '                              words=self._unrenamed_words(\n                                  name, old_name, image, ran, orig_id))\n',
     '                              words="")\n',
     'test_rollback_flap.py'),
    ('…<name> counts as not renamed only when it still carries the Id the update started from',
     'app/update_checker.py',
     '        if not (orig_id and got == orig_id):\n',
     '        if not (orig_id or got == orig_id):\n',
     'test_rollback_flap.py'),
    ('…otherwise the note is kept for the next start',
     'app/update_checker.py',
     '        if not (orig_id and got == orig_id):\n'
     '            self._keep_inflight(name)\n',
     '        if not (orig_id and got == orig_id):\n'
     '            self._clear_inflight()\n',
     'test_rollback_flap.py'),
    ('…not renamed and it ran: it is started again',
     'app/update_checker.py',
     '        if not ran:\n            return self._t("upd_unrenamed_stopped", name=name)\n',
     '        if True:\n            return self._t("upd_unrenamed_stopped", name=name)\n',
     'test_rollback_flap.py'),
    ('…a start that got no answer keeps a note for the next start',
     'app/update_checker.py',
     '                                rename_sent=False, cid=orig_id)\n'
     '            self._keep_inflight(name)\n',
     '                                rename_sent=False, cid=orig_id)\n',
     'test_rollback_flap.py'),
    ('…a start the daemon refused is said as one',
     'app/update_checker.py',
     '        if runs is False:\n            return self._t("upd_unrenamed_not_started", name=name)\n',
     '        if False:\n            return self._t("upd_unrenamed_not_started", name=name)\n',
     'test_rollback_flap.py'),
    ('…and once it runs again, an earlier kept note goes',
     'app/update_checker.py',
     '        self._drop_kept(name, old_name=old_name)\n        return self._t("upd_unrenamed_runs", name=name)\n',
     '        return self._t("upd_unrenamed_runs", name=name)\n',
     'test_rollback_flap.py'),
    ("a failed update's unfinished rollback marks the kept note failed",
     'app/update_checker.py',
     '                if failed:\n'
     '                    self._note_failed(src)\n',
     '                if False:\n'
     '                    self._note_failed(src)\n',
     'test_rollback_flap.py'),
    ('…from the rollback after a refused new container',
     'app/update_checker.py',
     '                    msg += self._rollback_words(name, old_name, back,\n'
     '                                                failed=True)\n',
     '                    msg += self._rollback_words(name, old_name, back,\n'
     '                                                failed=False)\n',
     'test_rollback_flap.py'),
    ('…from the health-check rollback',
     'app/update_checker.py',
     '                undo = self._rollback_words(name, old_name, back,\n'
     '                                            failed=True)\n',
     '                undo = self._rollback_words(name, old_name, back,\n'
     '                                            failed=False)\n',
     'test_rollback_flap.py'),
    ('…and from the one after a new container on the old image',
     'app/update_checker.py',
     '                       f"{self._rollback_words(name, old_name, back, failed=True)}")\n',
     '                       f"{self._rollback_words(name, old_name, back)}")\n',
     'test_rollback_flap.py'),
    ("…and the start says the update failed and its rollback did not finish",
     'app/recovery.py',
     '        if (live and backup and path and rec.get("failed") is True\n',
     '        if (False and backup and path and rec.get("failed") is True\n',
     'test_rollback_flap.py'),
    ('…only where <name>_old carries the Id the update started from',
     'app/recovery.py',
     '                and _is(backend, old_name, rec.get("id"))):\n',
     '                ):\n',
     'test_rollback_flap.py'),
    ("…and those words in every language",
     'app/lang/de.json',
     '"recovery_rollback_unfinished": "⚠️ Ein Update von `{name}`',
     '"recovery_rollback_unfinished": "⚠️ Ein Update von `{Name}`',
     'test_rollback_flap.py'),
    # F7 review of b6a5aed: the weekly report counts as rolled back only
    # what the message says is back and started.
    ("F7: the weekly report does not count '— not rolled back: …' as a rollback",
     'app/weekly_report.py',
     '_ROLLED_BACK = re.compile(r" — rolled back(?!,)", re.IGNORECASE)\n',
     '_ROLLED_BACK = re.compile(r"rolled back(?!,)", re.IGNORECASE)\n',
     'test_rollback_flap.py'),
    ("…nor '— rolled back, but …'",
     'app/weekly_report.py',
     '_ROLLED_BACK = re.compile(r" — rolled back(?!,)", re.IGNORECASE)\n',
     '_ROLLED_BACK = re.compile(r" — rolled back", re.IGNORECASE)\n',
     'test_rollback_flap.py'),
    # F7 Nachtrag (review of 303e4ee): an update never clears the
    # `<name>_old` a kept note younger than a day points to; the rollback
    # and the start look once after an answer that is not exit 0; the
    # dependent recreate says where both are and keeps a note.
    ("F7 Nachtrag: an update leaves the <name>_old an earlier update kept for the next start",
     'app/update_checker.py',
     '            held = self._kept_backup(name, f"{name}_old")\n'
     '            if held:\n',
     '            held = self._kept_backup(name, f"{name}_old")\n'
     '            if False:\n',
     'test_rollback_flap.py'),
    ("…and so does a dependent recreate",
     'app/update_checker.py',
     '        held = self._kept_backup(name, old_name)\n'
     '        if held:\n',
     '        held = self._kept_backup(name, old_name)\n'
     '        if False:\n',
     'test_rollback_flap.py'),
    ('A1: a kept note holds its <name>_old at any age, not for a day only',
     'app/update_checker.py',
     '        if not isinstance(rec, dict):\n'
     '            return ""\n'
     '        cid = str(rec.get("id") or "")\n',
     '        if not isinstance(rec, dict) or (\n'
     '                float(rec.get("ts") or 0) < time.time() - 86400):\n'
     '            return ""\n'
     '        cid = str(rec.get("id") or "")\n',
     'test_rollback_flap.py'),
    ("…and where the host does not say what <name>_old is, it stays too",
     'app/update_checker.py',
     '        got = self._probe_id(old_name)\n'
     '        if got == "":\n',
     '        got = self._probe_id(old_name)\n'
     '        if got in ("", None):\n',
     'test_rollback_flap.py'),
    ("…a <name>_old under another Id than the note's is cleared as before",
     'app/update_checker.py',
     '            if cid and got != cid:\n'
     '                return ""\n',
     '            if False:\n'
     '                return ""\n',
     'test_rollback_flap.py'),
    ("…as is one beside a note without an Id that says no rename was sent",
     'app/update_checker.py',
     '            if not cid and rec.get("rename_sent") is False:\n',
     '            if False:\n',
     'test_rollback_flap.py'),
    ("…but beside a note without an Id that does not say so, it stays",
     'app/update_checker.py',
     '            if not cid and rec.get("rename_sent") is False:\n',
     '            if not cid:\n',
     'test_rollback_flap.py'),
    ("the note of a rename that got no answer and did not happen carries the Id",
     'app/update_checker.py',
     '                self._mark_inflight(name, f"{name}_old", image, ran=ran,\n'
     '                                    rename_sent=False, cid=orig_id)\n'
     '                self._keep_inflight(name)\n'
     '                older = ',
     '                self._mark_inflight(name, f"{name}_old", image, ran=ran,\n'
     '                                    rename_sent=False)\n'
     '                self._keep_inflight(name)\n'
     '                older = ',
     'test_rollback_flap.py'),
    ("…and so does the one written when the host went quiet right after the stop",
     'app/update_checker.py',
     '                # start, which starts it again.\n'
     '                self._mark_inflight(name, f"{name}_old", image, ran=ran,\n'
     '                                    rename_sent=False, cid=orig_id)\n',
     '                # start, which starts it again.\n'
     '                self._mark_inflight(name, f"{name}_old", image, ran=ran,\n'
     '                                    rename_sent=False)\n',
     'test_rollback_flap.py'),
    ("a rollback's rename back that came back non-zero is looked at once",
     'app/update_checker.py',
     '            return self._renamed(src, dst) if unknown else False\n'
     '        except subprocess.TimeoutExpired:\n',
     '            return False\n'
     '        except subprocess.TimeoutExpired:\n',
     'test_rollback_flap.py'),
    ("…and where that look gets no answer, it says so instead of 'left stopped'",
     'app/update_checker.py',
     '        if back is None:\n',
     '        if False:\n',
     'test_rollback_flap.py'),
    ("…said as a rename back nobody answered",
     'app/update_checker.py',
     '        if end == "rename_unanswered":\n',
     '        if False:\n',
     'test_rollback_flap.py'),
    ("a rollback's start that came back non-zero is looked at once",
     'app/update_checker.py',
     '            return True\n'
     '        return self._runs(name)\n',
     '            return True\n'
     '        return False\n',
     'test_rollback_flap.py'),
    ("…and a start that timed out counts as done where the look says it runs",
     'app/update_checker.py',
     '            return True if self._runs(name) is True else None\n',
     '            return None\n',
     'test_rollback_flap.py'),
    ("…the look reads the daemon's answer",
     'app/update_checker.py',
     '        return {"true": True, "false": False}.get(said)\n',
     '        return None\n',
     'test_rollback_flap.py'),
    ("a dependent whose rollback got no answer about <name>_old keeps a note",
     'app/update_checker.py',
     '            if getattr(self, "_rollback_end", None) == "unknown":\n'
     '                self._keep_inflight(name, failed=True, src=note)\n',
     '            if getattr(self, "_rollback_end", None) == "unknown":\n'
     '                pass\n',
     'test_rollback_flap.py'),
    ("…and says how any other unfinished rollback ended",
     'app/update_checker.py',
     '            return False, f"{err}{words}"\n',
     '            return False, err\n',
     'test_rollback_flap.py'),
    ("the start's rename back that did not come back with exit 0 is looked at once",
     'app/recovery.py',
     '            try:\n'
     '                now = _names(backend)\n',
     '            try:\n'
     '                raise RuntimeError("no look")\n',
     'test_rollback_flap.py'),
    ("…and counts as done where both names say so",
     'app/recovery.py',
     '            if not (name in now and old_name not in now):\n',
     '            if True:\n',
     'test_rollback_flap.py'),
    ("…and with no answer the note stays as a kept note for the next start",
     'app/recovery.py',
     '                      f"back happened, the note stays ({str(e)[:200]})")\n'
     '                _keep_for_next_start(config, host, path, name)\n',
     '                      f"back happened, the note stays ({str(e)[:200]})")\n'
     '                pass\n',
     'test_rollback_flap.py'),
    ("the start's start that did not come back with exit 0 is looked at once",
     'app/recovery.py',
     '            ok = runs is True\n',
     '            ok = False\n',
     'test_rollback_flap.py'),
    ("…and one that timed out stays 'not known' unless it runs",
     'app/recovery.py',
     '            if not ok and (runs is None or timed_out):\n',
     '            if not ok and runs is None:\n',
     'test_rollback_flap.py'),
    ("…and those words in every language (rename back without an answer)",
     'app/lang/de.json',
     '"recovery_restore_unanswered": "⚠️ Ein Update von `{name}`',
     '"recovery_restore_unanswered": "⚠️ Ein Update von `{Name}`',
     'test_rollback_flap.py'),
    # Review of 1b2bd87: `rename_sent` carries at any age, `ran` only
    # from a note younger than a day.
    ("a later note keeps whether <name>_old is the earlier backup at any age",
     'app/update_checker.py',
     '            if (note_age(earlier) <= INFLIGHT_TRUST_SECONDS\n'
     '                    and earlier.get("ran") is True):\n'
     '                rec["ran"] = True\n',
     '            if note_age(earlier) > INFLIGHT_TRUST_SECONDS:\n'
     '                return\n'
     '            if (note_age(earlier) <= INFLIGHT_TRUST_SECONDS\n'
     '                    and earlier.get("ran") is True):\n'
     '                rec["ran"] = True\n',
     'test_dead_host_everywhere.py'),
    # Review of 3a7ffd0: a later note cut before its rename carries the
    # earlier backup's Id as `backup_id`; the start and the next update
    # go by it.
    ("a later note cut before its rename carries the earlier backup's Id",
     'app/update_checker.py',
     '                if earlier.get("rename_sent") is not False:\n'
     '                    bid = earlier.get("backup_id") or earlier.get("id")\n',
     '                if False:\n'
     '                    bid = earlier.get("backup_id") or earlier.get("id")\n',
     'test_rollback_flap.py'),
    ("…passed on from note to note, not the Id of the later update's <name>",
     'app/update_checker.py',
     '                    bid = earlier.get("backup_id") or earlier.get("id")\n',
     '                    bid = earlier.get("id")\n',
     'test_rollback_flap.py'),
    ("…the start names both where <name>_old carries it",
     'app/recovery.py',
     '        if (live and backup and path\n'
     '                and _is(backend, old_name, rec.get("backup_id"))):\n',
     '        if (live and backup and path\n'
     '                and False):\n',
     'test_rollback_flap.py'),
    ("…and a later update leaves that <name>_old alone",
     'app/update_checker.py',
     '        if bid and got == bid:\n'
     '            cid = bid\n',
     '        if False:\n'
     '            cid = bid\n',
     'test_rollback_flap.py'),
    # Review of 84e1219: where `<name>` ran before that later update, or
    # runs now, the start does for it what `_kept_alone` does and names
    # `<name>_old` beside it.
    ("…where <name> ran before that later update, the start starts it again",
     'app/recovery.py',
     '            if rec.get("ran") is True or _runs(backend, name) is True:\n',
     '            if False:\n',
     'test_rollback_flap.py'),
    ("…and where it was started by hand since, says it runs",
     'app/recovery.py',
     '            if rec.get("ran") is True or _runs(backend, name) is True:\n',
     '            if rec.get("ran") is True:\n',
     'test_rollback_flap.py'),
    ("…naming <name>_old beside it where <name> runs",
     'app/recovery.py',
     '                if not said:\n'
     '                    return _t("recovery_kept_running_beside", name=label,\n',
     '                if False:\n'
     '                    return _t("recovery_kept_running_beside", name=label,\n',
     'test_rollback_flap.py'),
    ("…and beside a <name> started again or left stopped",
     'app/recovery.py',
     '                return (f"{said} "\n'
     '                        f"{_t(\'recovery_old_beside\', name=label, old=old_name)}")\n',
     '                return said\n',
     'test_rollback_flap.py'),
    ("…but not while the note stays for the next start",
     'app/recovery.py',
     '                if marker and read_inflight(config, host, path):\n'
     '                    # The note stays (no answer); the next start says it.\n',
     '                if False:\n'
     '                    # The note stays (no answer); the next start says it.\n',
     'test_rollback_flap.py'),
    # Should-fix batch (review of ad61870): a fast-failing link in
    # `_kept_alone` is no answer. A start that came back non-zero is
    # looked at once; an inspect the link refused sends no start.
    ("a kept-note start that came back non-zero is looked at once, and a <name> that runs is said as started",
     'app/recovery.py',
     '        runs = _running(backend, name)\n'
     '        if runs is True:\n',
     '        runs = _running(backend, name)\n'
     '        if False:\n',
     'test_rollback_flap.py'),
    ("…a look after it without an answer keeps the note, said as not known",
     'app/recovery.py',
     '        if runs is None:\n'
     '            print(f"Recovery of {label}: the start came back with exit "\n',
     '        if False:\n'
     '            print(f"Recovery of {label}: the start came back with exit "\n',
     'test_rollback_flap.py'),
    ("a kept note whose inspect of <name> the link refused: no start sent, the note stays",
     'app/recovery.py',
     '    if runs is None:\n'
     '        print(f"Recovery of {label}: the host did not say whether it runs, "\n',
     '    if False:\n'
     '        print(f"Recovery of {label}: the host did not say whether it runs, "\n',
     'test_rollback_flap.py'),
    ("…a refusal that is not the daemon's no-such-container is no answer",
     'app/recovery.py',
     '    return False if _gone(said) else None\n',
     '    return False\n',
     'test_rollback_flap.py'),
    ("…and the daemon's no-such-container is an answer",
     'app/recovery.py',
     '    return False if _gone(said) else None\n',
     '    return None\n',
     'test_rollback_flap.py'),
    ("…and an inspect that times out is no answer either",
     'app/recovery.py',
     '        print(f"Recovery: no answer whether {name} runs ({str(e)[:200]})")\n'
     '        return None\n',
     '        print(f"Recovery: no answer whether {name} runs ({str(e)[:200]})")\n'
     '        return False\n',
     'test_dead_host_everywhere.py'),
    # F8: the self-update keeps `<name>_old` until the new container
    # shows it stays up, and rolls back when it does not; the start of
    # the version rolled back to says so.
    ("F8: the self-update helper waits for the new container before it removes <name>_old",
     'app/selfupdate.py',
     '        f"{{ {alive_check}; }} && "\n',
     '        f"{{ true; }} && "\n',
     'test_selfupdate_alive.py'),
    ("…a new container that stopped running is not up",
     'app/selfupdate.py',
     """        'if [ "$1" != true ]; then why=exited; break; fi; '\n""",
     """        'if false; then why=exited; break; fi; '\n""",
     'test_selfupdate_alive.py'),
    ("…a restart, or another start time, is not up (a restart loop)",
     'app/selfupdate.py',
     """        'if [ "$2" != 0 ] || [ "$3" != "$s0" ]; then why=restarted; break; fi; '\n""",
     """        'if false; then why=restarted; break; fi; '\n""",
     'test_selfupdate_alive.py'),
    ("…a healthcheck saying unhealthy is not up",
     'app/selfupdate.py',
     """        'if [ "$4" = unhealthy ]; then why=unhealthy; break; fi; '\n""",
     """        ''\n""",
     'test_selfupdate_alive.py'),
    ("…a healthcheck saying healthy is what is waited for",
     'app/selfupdate.py',
     """        'if [ "$4" = healthy ]; then break; fi; '\n""",
     """        ''\n""",
     'test_selfupdate_alive.py'),
    ("…only when the old container was healthy before the stop",
     'app/selfupdate.py',
     """        'if [ "$h0" = healthy ] && [ "$4" != none ]; then '\n""",
     """        'if [ "$4" != none ]; then '\n""",
     'test_selfupdate_alive.py'),
    ("…which the script reads before it stops the old one",
     'app/selfupdate.py',
     '        f"h0=$(docker inspect -f {shlex.quote(HEALTH_FORMAT)} {qname} "\n',
     '        f"h0=x$(docker inspect -f {shlex.quote(HEALTH_FORMAT)} {qname} "\n',
     'test_selfupdate_alive.py'),
    ("…without a verdict it is up after the alive seconds, not at once",
     'app/selfupdate.py',
     '        f"elif [ $w -ge {int(alive)} ]; then break; fi; "\n',
     '        f"elif [ $w -ge 0 ]; then break; fi; "\n',
     'test_selfupdate_alive.py'),
    ("…nor only at the end of the health wait",
     'app/selfupdate.py',
     '        f"elif [ $w -ge {int(alive)} ]; then break; fi; "\n',
     '        f"fi; "\n',
     'test_selfupdate_alive.py'),
    ("…no answer from the daemon is not up",
     'app/selfupdate.py',
     '        "why=noanswer; continue; fi; "\n',
     '        "why=; continue; fi; "\n',
     'test_selfupdate_alive.py'),
    ("…Podman's empty health status reads as no healthcheck",
     'app/selfupdate.py',
     '               "{{if .State.Health}}{{if .State.Health.Status}}"\n',
     '               "{{if .State.Health}}{{if .State}}"\n',
     'test_selfupdate_alive.py'),
    ("…not up: the old container is put back and started",
     'app/selfupdate.py',
     '        f"{rollback}; exit 1; fi; "\n',
     '        f"exit 1; fi; "\n',
     'test_selfupdate_alive.py'),
    ("…the note for the next start is written before the old one starts",
     'app/selfupdate.py',
     '        f"{note}"\n        f"{rollback}; exit 1; fi; "\n',
     '        f"{rollback}; {note}exit 1; fi; "\n',
     'test_selfupdate_alive.py'),
    ("…the helper log keeps the new container's last lines",
     'app/selfupdate.py',
     '        f"docker logs --tail 30 {qname} 2>&1; "\n',
     '        ""\n',
     'test_selfupdate_alive.py'),
    ("…the note goes where the start reads it",
     'app/selfupdate.py',
     '        note_path=getattr(ctx.config, "selfupdate_rollback_file", None),\n',
     '        note_path=None,\n',
     'test_selfupdate_alive.py'),
    ("…and names the version that did not come up",
     'app/selfupdate.py',
     '        version=new_version,\n',
     '        version="",\n',
     'test_selfupdate_alive.py'),
    ("…the wait for a verdict is sized from the image's healthcheck",
     'app/selfupdate.py',
     '        wait=health_wait(new_health,\n',
     '        wait=HEALTH_WAIT_MIN or health_wait(new_health,\n',
     'test_selfupdate_alive.py'),
    ("…one interval more than Docker needs to call it unhealthy",
     'app/selfupdate.py',
     '                    + (int(hc.get("Retries") or 3) + 1) * interval\n',
     '                    + int(hc.get("Retries") or 3) * interval\n',
     'test_selfupdate_alive.py'),
    ("F8: the start reads the helper's rollback note",
     'app/main.py',
     '        rolled_back = selfupdate.read_rollback_note(config)\n',
     '        rolled_back = None\n',
     'test_selfupdate_alive.py'),
    ("…a rolled-back start reports no hard kill",
     'app/main.py',
     '    if rolled_back:\n        hard_kill = False\n',
     '    if rolled_back:\n        pass\n',
     'test_selfupdate_alive.py'),
    ("…marks the history row instead of filling in its own version",
     'app/main.py',
     '        if rolled_back:\n            selfupdate.mark_rolled_back(config.history_file, rolled_back)\n',
     '        if False:\n            pass\n',
     'test_selfupdate_alive.py'),
    ("…announces the rollback on the channels",
     'app/main.py',
     '            boot_announce(selfupdate.rollback_message(\n',
     '            print(selfupdate.rollback_message(\n',
     'test_selfupdate_alive.py'),
    ("…and sends no what's-new note for going back",
     'app/main.py',
     '        if _prev and _prev != VERSION and not rolled_back and not _old_ran:\n',
     '        if _prev and _prev != VERSION and not _old_ran:\n',
     'test_selfupdate_alive.py'),
    ("…the words carry the helper's reason and the new one's last lines",
     'app/selfupdate.py',
     '    if tail:\n        text += "\\n" + t("selfupdate_not_alive_log", detail=tail)\n',
     '    if False:\n        text += "\\n" + t("selfupdate_not_alive_log", detail=tail)\n',
     'test_selfupdate_alive.py'),
    ("…the history row ends in ' — rolled back', which the weekly report counts",
     'app/selfupdate.py',
     '                                   f"{_not_alive_name(note)}) — rolled back"),\n',
     '                                   f"{_not_alive_name(note)})"),\n',
     'test_selfupdate_alive.py'),
    ("F8 review: the helper says it is watching, so the new version's start leaves its log",
     'app/selfupdate.py',
     '        f"{{ echo {shlex.quote(HELPER_WATCH_LINE)}; "\n',
     '        f"{{ "\n',
     'test_selfupdate_alive.py'),
    ('…and says so once it kept the new one, so the next start takes it',
     'app/selfupdate.py',
     '        f"echo {shlex.quote(HELPER_KEPT_LINE)}"\n',
     '        f"true"\n',
     'test_selfupdate_alive.py'),
    ('…a start leaves a log the helper is still writing',
     'app/selfupdate.py',
     '    if wait_for_helper and helper_still_watching(\n',
     '    if False and helper_still_watching(\n',
     'test_selfupdate_alive.py'),
    ('…a log without the watch line is taken as before',
     'app/selfupdate.py',
     '    if HELPER_WATCH_LINE not in text:\n        return False\n',
     '    if False:\n        return False\n',
     'test_selfupdate_alive.py'),
    ('…the log of a kept update is no watch',
     'app/selfupdate.py',
     '    if HELPER_KEPT_LINE in text or "rolling back" in text:\n',
     '    if "rolling back" in text:\n',
     'test_selfupdate_alive.py'),
    ('…nor that of a run that failed (#43)',
     'app/selfupdate.py',
     '    if HELPER_KEPT_LINE in text or "rolling back" in text:\n',
     '    if HELPER_KEPT_LINE in text:\n',
     'test_selfupdate_alive.py'),
    ('…a helper that went away does not keep its log forever',
     'app/selfupdate.py',
     '        HEALTH_WAIT_MAX + 120)\n',
     '        10 ** 9)\n',
     'test_selfupdate_alive.py'),
    ('…the rolled-back start takes the log without waiting',
     'app/main.py',
     '                config.selfupdate_helper_log, wait_for_helper=False)\n',
     '                config.selfupdate_helper_log)\n',
     'test_selfupdate_alive.py'),
    ('…every other start leaves it while the helper watches',
     'app/main.py',
     '                     selfupdate.take_helper_log(config.selfupdate_helper_log))\n',
     '                     selfupdate.take_helper_log(config.selfupdate_helper_log, wait_for_helper=False))\n',
     'test_selfupdate_alive.py'),
    ("…the words carry the note's reason when the log does not",
     'app/selfupdate.py',
     '    if reason and f"{line} ({reason})" not in tail:\n',
     '    if False:\n',
     'test_selfupdate_alive.py'),
    ('…and only a plain word of it',
     'app/selfupdate.py',
     '    if not re.fullmatch(r"[a-z]+", reason):\n',
     '    if not re.fullmatch(r"[\\s\\S]+", reason):\n',
     'test_selfupdate_alive.py'),
    ('F8 review: a rolled-back private self-update stays private — swap hands who asked to the helper',
     'app/selfupdate.py',
     '            ctx, config, own_name, own_image, reply_to=reply_to)\n',
     '            ctx, config, own_name, own_image)\n',
     'test_selfupdate_alive.py'),
    ('…_prepare_helper puts it into the script',
     'app/selfupdate.py',
     '        image_id=new_id,\n        reply_to=reply_to,\n',
     '        image_id=new_id,\n        reply_to=None,\n',
     'test_selfupdate_alive.py'),
    ("…the helper's note carries it",
     'app/selfupdate.py',
     '        if isinstance(reply_to, dict) and reply_to:\n',
     '        if False:\n',
     'test_selfupdate_alive.py'),
    ('…the start rolled back to takes it from the note',
     'app/main.py',
     '        selfupdate_reply_to = (selfupdate.note_reply_to(rolled_back)\n',
     '        selfupdate_reply_to = (None\n',
     'test_selfupdate_alive.py'),
    ('…only a mapping counts as who asked',
     'app/selfupdate.py',
     '    return reply if isinstance(reply, dict) and reply else None\n',
     '    return reply or None\n',
     'test_selfupdate_alive.py'),
    ('F8 review: AUTO_SELFUPDATE leaves a rolled-back image alone — the helper reads its id',
     'app/selfupdate.py',
     '                new_id = str(data[0].get("Id") or "")\n',
     '                new_id = ""\n',
     'test_selfupdate_alive.py'),
    ('…and puts it into the note',
     'app/selfupdate.py',
     '        if image_id:\n            keys.append(\'"image_id": "%s"\')\n',
     '        if False:\n            keys.append(\'"image_id": "%s"\')\n',
     'test_selfupdate_alive.py'),
    ('…the start rolled back to remembers it',
     'app/main.py',
     '        refused_kept = selfupdate.remember_refused(config, rolled_back)\n',
     '        refused_kept = False\n',
     'test_selfupdate_alive.py'),
    ('…what is remembered is the id from the note',
     'app/selfupdate.py',
     '    if not path or not _IMAGE_ID.fullmatch(image_id):\n        return False\n',
     '    if True:\n        return False\n',
     'test_selfupdate_alive.py'),
    ('…and read back',
     'app/selfupdate.py',
     '    return image_id if _IMAGE_ID.fullmatch(image_id) else ""\n',
     '    return ""\n',
     'test_selfupdate_alive.py'),
    ('…the automatic check skips that image',
     'app/telegram_bot.py',
     '        if selfupdate.canon_image_id(new_id) == selfupdate.refused_image(\n'
     '                self.config):\n',
     '        if False:\n',
     'test_selfupdate_alive.py'),
    ('…and only that image: a newer one under the tag is taken',
     'app/telegram_bot.py',
     '        if selfupdate.canon_image_id(new_id) == selfupdate.refused_image(\n'
     '                self.config):\n',
     '        if selfupdate.refused_image(self.config):\n',
     'test_selfupdate_alive.py'),
    ('F8 review: Telegram /restart stays up while the self-update helper watches',
     'app/telegram_bot.py',
     '        if selfrestart.selfupdate_watching(self.config, self.backend,\n'
     '                                           checker):\n'
     '            self.send_message(self.t("restart_selfupdate_watching"))\n',
     '        if False:\n'
     '            self.send_message(self.t("restart_selfupdate_watching"))\n',
     'test_selfrestart_decoupled.py'),
    ('…Discord /restart too',
     'app/discord_bot.py',
     '        if selfrestart.selfupdate_watching(\n'
     '                self.config, self._backend_for(None), self.checker):\n'
     '            return self.t("restart_selfupdate_watching")\n',
     '        if False:\n'
     '            return self.t("restart_selfupdate_watching")\n',
     'test_selfrestart_decoupled.py'),
    ('…the watch is read from the helper log',
     'app/selfupdate.py',
     '    return helper_still_watching(text, mtime, running=running)\n',
     '    return False\n',
     'test_selfrestart_decoupled.py'),
    ('…and ends when the helper kept the new version',
     'app/selfupdate.py',
     '    return helper_still_watching(text, mtime, running=running)\n',
     '    return True\n',
     'test_selfrestart_decoupled.py'),
    # followup — F8 Nachtrag (02.12.): the helper that watches a new
    # version is not to be touched. The daemon is asked first whether it
    # still runs; no second self-update starts while it does; the
    # restart button asks before it answers; a rollback says that
    # AUTO_SELFUPDATE leaves the image out; the recovery texts say the
    # next update removes `<name>_old`.
    ('followup F8: a helper the daemon calls stopped or gone watches nothing, whatever its log says',
     'app/selfupdate.py',
     '    if running is False:\n        return False\n    if HELPER_KEPT_LINE in text or "rolling back" in text:\n',
     '    if HELPER_KEPT_LINE in text or "rolling back" in text:\n',
     'test_selfupdate_window.py'),
    ('…a helper the daemon says runs is watching, with or without a log',
     'app/selfupdate.py',
     '    if running is True:\n        return True\n',
     '    if False:\n        return True\n',
     'test_selfupdate_window.py'),
    ('…the daemon saying true is "runs"',
     'app/selfupdate.py',
     '        if said == "true":\n            return True\n',
     '        if said == "true":\n            return None\n',
     'test_selfupdate_window.py'),
    ('…saying false is "stopped"',
     'app/selfupdate.py',
     '        if said == "false":\n            return False\n',
     '        if said == "false":\n            return None\n',
     'test_selfupdate_window.py'),
    ('…no such container is "gone"',
     'app/selfupdate.py',
     '    return False if _gone(f"{getattr(r, \'stderr\', \'\') or \'\'} {said}") else None\n',
     '    return None\n',
     'test_selfupdate_window.py'),
    ('…and any other refusal is no answer, which leaves it to the log',
     'app/selfupdate.py',
     '    return False if _gone(f"{getattr(r, \'stderr\', \'\') or \'\'} {said}") else None\n',
     '    return False\n',
     'test_selfupdate_window.py'),
    ('…an inspect that times out is no answer either',
     'app/selfupdate.py',
     '        print(f"Selfupdate: no answer whether the helper runs ({e})")\n        return None\n',
     '        print(f"Selfupdate: no answer whether the helper runs ({e})")\n        return False\n',
     'test_selfupdate_window.py'),
    ('…the container asked about is <own>_updater',
     'app/selfupdate.py',
     '                 f"{own_name}_updater"], timeout=10)\n',
     '                 f"{own_name}"], timeout=10)\n',
     'test_selfupdate_window.py'),
    ('…the daemon\'s answer goes into the verdict',
     'app/selfupdate.py',
     '    return helper_still_watching(text, mtime, running=running)\n',
     '    return helper_still_watching(text, mtime)\n',
     'test_selfupdate_window.py'),
    ('…and without an answer the log decides',
     'app/selfupdate.py',
     '                text = f.read()\n            mtime = os.path.getmtime(path)\n',
     '                text = ""\n            mtime = os.path.getmtime(path)\n',
     'test_selfupdate_window.py'),
    ('…/restart asks for its own container',
     'app/selfrestart.py',
     '        own = checker._own_container_name() if checker else None\n',
     '        own = None\n',
     'test_selfupdate_window.py'),
    ('…through the backend it was handed, not a docker of its own',
     'app/selfrestart.py',
     '        config, own, getattr(backend, "run", None))\n',
     '        config, own, None)\n',
     'test_selfupdate_window.py'),
    ('…Telegram /restart hands it its backend and checker',
     'app/telegram_bot.py',
     '        if selfrestart.selfupdate_watching(self.config, self.backend,\n'
     '                                           checker):\n'
     '            self.send_message(self.t("restart_selfupdate_watching"))\n',
     '        if selfrestart.selfupdate_watching(self.config):\n'
     '            self.send_message(self.t("restart_selfupdate_watching"))\n',
     'test_selfupdate_window.py'),
    ('…Discord /restart hands it its backend and checker too',
     'app/discord_bot.py',
     '                self.config, self._backend_for(None), self.checker):\n',
     '                self.config):\n',
     'test_selfupdate_window.py'),
    ('followup F8: the restart button asks before it answers or takes its buttons away',
     'app/telegram_bot.py',
     '        if selfrestart.selfupdate_watching(self.config, self.backend,\n'
     '                                           checker):\n'
     '            self.answer_callback(callback["id"], "")\n',
     '        if False:\n'
     '            self.answer_callback(callback["id"], "")\n',
     'test_selfupdate_window.py'),
    ('…and answers the tap there, so the spinner stops',
     'app/telegram_bot.py',
     '                                           checker):\n'
     '            self.answer_callback(callback["id"], "")\n',
     '                                           checker):\n'
     '            pass\n',
     'test_selfupdate_window.py'),
    ('followup F8: no second /selfupdate while a helper watches',
     'app/selfupdate.py',
     '    if helper_watching(ctx.config, own_name):\n',
     '    if False:\n',
     'test_selfupdate_window.py'),
    ('…and it says why',
     'app/selfupdate.py',
     '        ctx.send_message(ctx.t("selfupdate_helper_watching"))\n',
     '        pass\n',
     'test_selfupdate_window.py'),
    ('…nor an automatic one',
     'app/telegram_bot.py',
     '        if selfupdate.helper_watching(\n',
     '        if False and selfupdate.helper_watching(\n',
     'test_selfupdate_window.py'),
    ('…which asks through the local backend, not a docker of its own (T5: no docker escapes the matrix)',
     'app/telegram_bot.py',
     '                getattr(getattr(self, "backend", None), "run", None)):\n',
     '                lambda a, timeout=None: subprocess.run(\n'
     '                    ["docker", *a], capture_output=True, text=True,\n'
     '                    timeout=timeout)):\n',
     'test_web_action_matrix.py'),
    ('…and _prepare_helper leaves a helper that runs alone',
     'app/selfupdate.py',
     '    if helper_running(own_name) is True:\n        raise HelperStillWatching(',
     '    if False:\n        raise HelperStillWatching(',
     'test_selfupdate_window.py'),
    ('…said in the words for a watching helper',
     'app/selfupdate.py',
     '        _not_happened(ctx, ctx.t("selfupdate_helper_watching"), reply_to,\n',
     '        _not_happened(ctx, ctx.t("selfupdate_not_happened", error=""), reply_to,\n',
     'test_selfupdate_window.py'),
    ('followup F8: a rollback whose image id was kept says AUTO_SELFUPDATE leaves it out',
     'app/selfupdate.py',
     '    if skipped:\n        text += " " + t("selfupdate_not_alive_skip")\n',
     '    if False:\n        text += " " + t("selfupdate_not_alive_skip")\n',
     'test_selfupdate_window.py'),
    ('…main.py says it from what remember_refused answered',
     'app/main.py',
     '                t, rolled_back, VERSION, _htext, skipped=refused_kept),\n',
     '                t, rolled_back, VERSION, _htext),\n',
     'test_selfupdate_window.py'),
    ('…in words that name the automatic self-update and /selfupdate',
     'app/lang/en.json',
     '  "selfupdate_not_alive_skip": "The automatic self-update leaves exactly this image out until a newer one comes; /selfupdate or the maintenance button in the Web UI tries it again if you want it.",\n',
     '  "selfupdate_not_alive_skip": "",\n',
     'test_selfupdate_window.py'),
    ('…the refused id is forgotten once that image runs outside a watch',
     'app/telegram_bot.py',
     '        selfupdate.forget_refused(self.config, old_id)\n',
     '        pass\n',
     'test_selfupdate_window.py'),
    ('…only that image, not the one it was rolled back to',
     'app/selfupdate.py',
     '    if not path or not running_id or (\n'
     '            refused_image(config) != canon_image_id(running_id)):\n',
     '    if not path or not running_id:\n',
     'test_selfupdate_window.py'),
    ('followup F8: recovery_old_beside names whose next update removes <name>_old',
     'app/recovery.py',
     '                        f"{_t(\'recovery_old_beside\', name=label, old=old_name)}")\n',
     '                        f"{_t(\'recovery_old_beside\', old=old_name)}")\n',
     'test_rollback_flap.py'),
    ('followup F8: en recovery_old_beside says the next update removes it, not that it stays',
     'app/lang/en.json',
     '  "recovery_old_beside": "`{old}`, the container from before an earlier update, is still there beside it. It stays until you remove it yourself, and updates of `{name}` stop while it is there.",\n',
     '  "recovery_old_beside": "`{old}`, the container from before an earlier update, is still there beside it. The next update of `{name}` removes it — rename it first if you want to keep it.",\n',
     'test_selfupdate_window.py'),
    ('…en recovery_kept_running_beside too',
     'app/lang/en.json',
     '  "recovery_kept_running_beside": "⚠️ An update to `{name}` was cut off when its host stopped answering; the container is running. `{old}`, the one from before an earlier update, is still there beside it. It stays until you remove it yourself, and updates of `{name}` stop while it is there.",\n',
     '  "recovery_kept_running_beside": "⚠️ An update to `{name}` was cut off when its host stopped answering; the container is running. `{old}`, the one from before an earlier update, is still there beside it. The next update of `{name}` removes it — rename it first if you want to keep it.",\n',
     'test_selfupdate_window.py'),
    ('…en recovery_kept_both too',
     'app/lang/en.json',
     '  "recovery_kept_both": "⚠️ An update to `{name}` was cut off when its host stopped answering, and now both the container and `{old}` are there — the new one may never have started. Check which one to keep. `{old}` stays until you remove it yourself, and updates of `{name}` stop while it is there.",\n',
     '  "recovery_kept_both": "⚠️ An update to `{name}` was cut off when its host stopped answering, and now both the container and `{old}` are there — the new one may never have started. Check which one to keep: the next update of `{name}` removes `{old}`, so rename it first if that is the one.",\n',
     'test_selfupdate_window.py'),
    ('…en recovery_rollback_unfinished too',
     'app/lang/en.json',
     '  "recovery_rollback_unfinished": "⚠️ An update to `{name}` failed and its rollback did not finish. Both the new container and `{old}`, the one from before the update, are there. Check which one to keep. `{old}` stays until you remove it yourself, and updates of `{name}` stop while it is there.",\n',
     '  "recovery_rollback_unfinished": "⚠️ An update to `{name}` failed and its rollback did not finish. Both the new container and `{old}`, the one from before the update, are there. Check which one to keep: the next update of `{name}` removes `{old}`, so rename it first if that is the one.",\n',
     'test_selfupdate_window.py'),
    ('should-fix batch to 3610468: the headless Web UI button is somebody asking',
     'app/web_ui.py',
     '                    applied = bot.check_selfupdate_auto(asked=True)\n',
     '                    applied = bot.check_selfupdate_auto()\n',
     'test_selfupdate_window.py'),
    ('…the automatic check hands that on',
     'app/telegram_bot.py',
     '            if asked:\n'
     '                return self._check_selfupdate_auto_locked(defer_check,\n'
     '                                                          asked=True)\n',
     '            if False:\n'
     '                return self._check_selfupdate_auto_locked(defer_check,\n'
     '                                                          asked=True)\n',
     'test_selfupdate_window.py'),
    ('…and a press takes the image a rollback left out',
     'app/telegram_bot.py',
     '            if not asked:\n',
     '            if True:\n',
     'test_selfupdate_window.py'),
    ('…while AUTO_SELFUPDATE itself still leaves it out',
     'app/telegram_bot.py',
     '            if not asked:\n',
     '            if False:\n',
     'test_selfupdate_window.py'),
    ('…the scheduled check is not a press',
     'app/scheduler.py',
     '                applied = self.bot.check_selfupdate_auto(defer_check=True)\n',
     '                applied = self.bot.check_selfupdate_auto(defer_check=True, asked=True)\n',
     'test_selfupdate_window.py'),
    ('…the rollback names the Web UI button as well as /selfupdate (en)',
     'app/lang/en.json',
     '  "selfupdate_not_alive_skip": "The automatic self-update leaves exactly this image out until a newer one comes; /selfupdate or the maintenance button in the Web UI tries it again if you want it.",\n',
     '  "selfupdate_not_alive_skip": "The automatic self-update leaves exactly this image out until a newer one comes; /selfupdate tries it again if you want it.",\n',
     'test_selfupdate_window.py'),
    ('…and in the other fifteen (de)',
     'app/lang/de.json',
     '  "selfupdate_not_alive_skip": "Das automatische Self-Update lässt genau dieses Image aus, bis ein neueres kommt; /selfupdate oder der Maintenance-Button im Web-UI versucht es bei Bedarf noch einmal.",\n',
     '  "selfupdate_not_alive_skip": "Das automatische Self-Update lässt genau dieses Image aus, bis ein neueres kommt; /selfupdate versucht es bei Bedarf noch einmal.",\n',
     'test_selfupdate_window.py'),
    ('should-fix batch to 3610468: every gate asks the local backend whether the helper runs',
     'app/selfupdate.py',
     '        run = container_backend.default_backend().run\n',
     '        def run(args, timeout=None):\n'
     '            return subprocess.run(["docker", *args], capture_output=True,\n'
     '                                  text=True, timeout=timeout)\n',
     'test_selfupdate_window.py'),
    # F9, the pre-tag audit of 3.0.0-beta.1 (P01–P41). Each new branch
    # and each guard the audit found missing; each turned red by hand.
    ('F9 P01/P06: after the stop only the daemon\'s "no such container" is gone',
     'app/update_checker.py',
     '        return not _gone(said)\n',
     '        return False\n',
     'test_rollback_flap.py'),
    ('F9 P05: a kill lost on the link is no answer — by the CLI\'s words, '
     'not an exit 255 neither CLI gives (F12)',
     'app/update_checker.py',
     '            if link_lost(full):\n',
     '            if False:\n',
     'test_rollback_flap.py'),
    ('…and the update keeps a note for it as for a lost kill',
     'app/update_checker.py',
     '                                         or isinstance(lost, LinkDropped)):\n',
     '                                         or False):\n',
     'test_rollback_flap.py'),
    ('F9 P03: an update whose note cannot be written is not begun',
     'app/update_checker.py',
     '            folder = self._note_unwritable()\n'
     '            if folder:\n',
     '            folder = self._note_unwritable()\n'
     '            if False:\n',
     'test_rollback_flap.py'),
    ('…and writes its history row like every other end',
     'app/update_checker.py',
     '                msg = self._unwritable_words(name, folder)\n'
     '                self._save_history(name, image, False, msg)\n',
     '                msg = self._unwritable_words(name, folder)\n',
     'test_rollback_flap.py'),
    ('…nor a dependent recreate',
     'app/update_checker.py',
     '        if folder:\n'
     '            msg = self._unwritable_words(name, folder)\n',
     '        if False:\n'
     '            msg = self._unwritable_words(name, folder)\n',
     'test_rollback_flap.py'),
    ('…the probe says when nothing can be written there',
     'app/update_checker.py',
     '            self._note_error = e\n'
     '            return folder\n',
     '            self._note_error = e\n'
     '            return ""\n',
     'test_rollback_flap.py'),
    ('…a note that fails right before the rename stops the rename',
     'app/update_checker.py',
     '                                   cid=orig_id) is False:\n',
     '                                   cid=orig_id) is None:\n',
     'test_rollback_flap.py'),
    ('…because a write that failed says so',
     'app/update_checker.py',
     '            self._note_error = e\n'
     '            return False\n',
     '            self._note_error = e\n'
     '            return True\n',
     'test_rollback_flap.py'),
    ('F9 P08: a held update writes its history row',
     'app/update_checker.py',
     '                msg = self._t("upd_not_updated", held=held)\n                self._save_history(name, image, False, msg)\n',
     '                msg = self._t("upd_not_updated", held=held)\n',
     'test_rollback_flap.py'),
    ('F9 P04: a dependent recreate that went through drops the kept note',
     'app/update_checker.py',
     '        self._drop_kept(name)\n'
     '        return True, "recreated"\n',
     '        return True, "recreated"\n',
     'test_rollback_flap.py'),
    ('F9 P13: a failed dependent recreate writes its note to a file of its own',
     'app/update_checker.py',
     '                ran=bool((config.get("State") or {}).get("Running")),\n'
     '                path=note)\n',
     '                ran=bool((config.get("State") or {}).get("Running")))\n',
     'test_rollback_flap.py'),
    ('…and clears that one, not the host\'s journal',
     'app/update_checker.py',
     '            self._clear_inflight(note)\n',
     '            self._clear_inflight()\n',
     'test_rollback_flap.py'),
    ('…keeps it from there when its rollback did not finish',
     'app/update_checker.py',
     '            words = self._rollback_words(name, old_name, back, failed=True,\n'
     '                                         src=note)\n',
     '            words = self._rollback_words(name, old_name, back, failed=True)\n',
     'test_rollback_flap.py'),
    ('…and when the host did not say whether <name>_old is there',
     'app/update_checker.py',
     '                self._keep_inflight(name, failed=True, src=note)\n',
     '                self._keep_inflight(name, failed=True)\n',
     'test_rollback_flap.py'),
    ('F9 P07: a dependent recreate that renamed nothing keeps no note',
     'app/update_checker.py',
     '            if back or not renamed:\n',
     '            if back:\n',
     'test_rollback_flap.py'),
    ('F9 P19: a look the link refused after the rollback\'s start is "not known"',
     'app/update_checker.py',
     '        if getattr(r, "returncode", 1) != 0:\n'
     '            return None\n'
     '        said = (getattr(r, "stdout", "") or "").strip()\n'
     '        return {"true": True, "false": False}.get(said)\n',
     '        if getattr(r, "returncode", 1) != 0:\n'
     '            return False\n'
     '        said = (getattr(r, "stdout", "") or "").strip()\n'
     '        return {"true": True, "false": False}.get(said)\n',
     'test_rollback_flap.py'),
    ('F9 P09: the journal removes <name>_old only where <name> runs',
     'app/recovery.py',
     '                if not up:\n',
     '                if False:\n',
     'test_rollback_flap.py'),
    ('…a host that does not say keeps it and the note',
     'app/recovery.py',
     '                if up is None:\n',
     '                if False:\n',
     'test_rollback_flap.py'),
    ('…and a restart loop is not running',
     'app/selfupdate.py',
     '        if status != "running":\n            return False, ("restarted"',
     '        if status not in ("running", "restarting"):\n'
     '            return False, ("restarted"',
     'test_rollback_flap.py'),
    ('…said in every language (de)',
     'app/lang/de.json',
     '  "recovery_new_not_running": "⚠️ Ein Update von `{name}` brach ab, während es auf den neuen Container wartete, und der neue bleibt nicht oben. Er und `{old}`, der von vor dem Update, sind beide da. Bitte prüfen, welcher bleiben soll. `{old}` bleibt, bis du es selbst entfernst, und Updates von `{name}` halten an, solange es da ist.",\n',
     '',
     'test_rollback_flap.py'),
    ('F9 P03: the sentence in every language (de)',
     'app/lang/de.json',
     '  "update_note_unwritable": "⚠️ Nicht aktualisiert: Ich kann meine Notiz in {path} nicht schreiben, deshalb habe ich das Update von `{name}` nicht begonnen — nichts wurde gestoppt oder umbenannt.",\n',
     '',
     'test_rollback_flap.py'),
    ('F9 P26: a kept note is never moved over by the host\'s journal',
     'app/recovery.py',
     '        if path:\n'
     '            return\n'
     '        src = inflight_path(config, host)\n',
     '        src = inflight_path(config, host)\n',
     'test_rollback_flap.py'),
    ('F9 P16: the container\'s name in backticks in the recovery texts (en)',
     'app/lang/en.json',
     '  "recovery_kept_stopped": "⚠️ An update to `{name}` was cut off',
     '  "recovery_kept_stopped": "⚠️ An update to {name} was cut off',
     'test_rollback_flap.py'),
    ('…and in the other fifteen (fr)',
     'app/lang/fr.json',
     '"recovery_gone": "⚠️ Une mise à jour de `{name}`',
     '"recovery_gone": "⚠️ Une mise à jour de {name}',
     'test_rollback_flap.py'),
    ('F9 P02: no update while a self-update helper still watches',
     'app/update_checker.py',
     '        _selfupdate.wait_while_watching(self.config)\n'
     '\n'
     '        # Netns owner resolved',
     '        pass\n'
     '\n'
     '        # Netns owner resolved',
     'test_selfupdate_window.py'),
    ('…nor a dependent\'s recreate from the restart-dependents button '
     '(review of F9)',
     'app/update_checker.py',
     '        _selfupdate.wait_while_watching(self.config)\n'
     '        # Capture config up front',
     '        pass\n'
     '        # Capture config up front',
     'test_selfupdate_window.py'),
    ('…nor the deferred pass after the self-update',
     'app/scheduler.py',
     '                selfupdate.wait_while_watching(self.config)\n',
     '                pass\n',
     'test_selfupdate_window.py'),
    ('…the hold ends once the daemon says the helper is gone',
     'app/selfupdate.py',
     '                                         running=helper_running(own, run)):\n'
     '                break\n',
     '                                         running=helper_running(own, run)) and False:\n'
     '                break\n',
     'test_selfupdate_window.py'),
    ('…and an install without a watching helper pays no call for it',
     'app/selfupdate.py',
     '            if not helper_still_watching(text, mtime, now=mtime):\n'
     '                break\n',
     '            if False:\n'
     '                break\n',
     'test_selfupdate_window.py'),
    ('F9 P17: the Web UI button while a helper watches starts nothing',
     'app/web_ui.py',
     '                if selfrestart.selfupdate_watching(\n'
     '                        config, getattr(bot, "backend", None), checker):\n',
     '                if False:\n',
     'test_selfupdate_window.py'),
    ('…and Settings says why',
     'app/web_ui.py',
     '            if what != "watching":\n',
     '            if True:\n',
     'test_selfupdate_window.py'),
    ('…in a box rendered with the page',
     'app/web_ui.py',
     '            content = (self._save_failed_html(t) + self._selfupdate_banner(t)\n',
     '            content = (self._save_failed_html(t)\n',
     'test_selfupdate_window.py'),
    ('F9 P14: a new container the daemon calls gone is rolled back',
     'app/selfupdate.py',
     '        "why=gone; break;; esac; "\n',
     '        "why=; break;; esac; "\n',
     'test_selfupdate_alive.py'),
    ('F9 P33: a look without an answer is "not known", not the look before',
     'app/selfupdate.py',
     '        "why=noanswer; continue; fi; "\n',
     '        "continue; fi; "\n',
     'test_selfupdate_alive.py'),
    ('F9 P25: noanswer has its own sentence',
     'app/selfupdate.py',
     '           if isinstance(note, dict) and note.get("reason") == "noanswer"\n',
     '           if False\n',
     'test_selfupdate_alive.py'),
    ('…and does not put the image on the skip list',
     'app/selfupdate.py',
     '    if note.get("reason") not in VERDICTS:\n'
     '        return False\n',
     '',
     'test_selfupdate_alive.py'),
    ('…while every verdict does',
     'app/selfupdate.py',
     'VERDICTS = ("exited", "restarted", "unhealthy", "gone")\n',
     'VERDICTS = ("exited", "restarted", "unhealthy")\n',
     'test_selfupdate_alive.py'),
    ('…the sentence in every language (de)',
     'app/lang/de.json',
     '  "selfupdate_not_alive_noanswer": "⚠️ Self-Update zurückgerollt: die Docker-Verbindung hat während der Prüfung der neuen Version ({new}) nicht geantwortet, ob sie oben blieb, ist also nicht bekannt. Docksentry ist zurück auf {old} und läuft wieder darauf.",\n',
     '',
     'test_selfupdate_alive.py'),
    ('F9 P10: a rollback marks a row the new version filled in (→ v…)',
     'app/selfupdate.py',
     '    pat = re.compile(r"\\(selfupdate (v\\S+) → (?:\\?|v\\S+)\\)$")\n',
     '    pat = re.compile(r"\\(selfupdate (v\\S+) → (?:\\?)\\)$")\n',
     'test_selfupdate_alive.py'),
    ('F9 P23: a rollback marks the last self-update row only',
     'app/selfupdate.py',
     '                    atomic_write_json(path, history[-HISTORY_KEEP:],\n'
     '                                      indent=2)\n'
     '                    return True\n'
     '    except Exception as e:                                  # noqa: BLE001\n'
     '        print(f"Could not mark the rolled-back self-update in the "\n',
     '                    atomic_write_json(path, history[-HISTORY_KEEP:],\n'
     '                                      indent=2)\n'
     '    except Exception as e:                                  # noqa: BLE001\n'
     '        print(f"Could not mark the rolled-back self-update in the "\n',
     'test_selfupdate_alive.py'),
    ('F9 P24: the helper waits as long as the container\'s own healthcheck needs',
     'app/selfupdate.py',
     '        wait=health_wait(new_health,\n'
     '                         (config.get("Config") or {}).get("Healthcheck")))\n',
     '        wait=health_wait(new_health))\n',
     'test_selfupdate_alive.py'),
    ('F9 P32: main.py marks the history row in the history file',
     'app/main.py',
     '            selfupdate.mark_rolled_back(config.history_file, rolled_back)\n',
     '            selfupdate.mark_rolled_back(config.selfupdate_helper_log, rolled_back)\n',
     'test_selfupdate_alive.py'),
    ('F9 P18: a long Discord message goes out in pieces Discord takes',
     'app/notifiers/discord.py',
     '        for piece in split_content(clean):\n',
     '        for piece in [clean]:\n',
     'test_channel_backoff.py'),
    ('…and the bot channel cuts what is still too long with a mark',
     'app/notifiers/discordbot.py',
     '                content = content[:1899] + "…"\n',
     '                content = content[:1900]\n',
     'test_channel_backoff.py'),
    ('F9 P20: a tap on a dead host gets no second line beside its result',
     'app/update_engine.py',
     '                                "") != "host_dead":\n',
     '                                "") != "host_deadX":\n',
     'test_single_update_report.py'),
    ('F9 P11: a saved api_tokens list in the form name:token is kept',
     'app/config.py',
     '            kept = [v for v in value if isinstance(v, str)\n'
     '                    and v.partition(":")[2].strip()]\n',
     '            kept = [v for v in value if False]\n',
     'test_small_findings.py'),
    ('F9 P15: the start log sends no one to a page for the API tokens',
     'app/config.py',
     '    if key in ENV_ONLY_KEYS:\n'
     '        return ENV_ONLY_KEYS[key]\n',
     '',
     'test_small_findings.py'),
    ('…and says the environment variable sets them',
     'app/config.py',
     '    if key in ENV_ONLY_KEYS:\n'
     '        return (f"no page has a field for it, and the saved value outranks "\n',
     '    if False:\n'
     '        return (f"no page has a field for it, and the saved value outranks "\n',
     'test_small_findings.py'),
    ('F9 P28: Telegram\'s restore Cancel is its owner\'s only',
     'app/telegram_bot.py',
     '        if _ctok and confirm.gate(_pend, _ctok, user_id)[0] == \\\n'
     '                confirm.NOT_YOURS:\n',
     '        if False:\n',
     'test_small_findings.py'),
    ('F9 P30: docs/web-ui.md names the username with the environment button',
     'docs/web-ui.md',
     'for a password or a username saved in the UI over `WEB_PASSWORD` or `WEB_USERNAME`',
     'for a password saved in the UI over `WEB_PASSWORD`',
     'test_small_findings.py'),
    ('F10: a save that is not the wizard leaves the setup state as it was, a set-up instance stays set up',
     'app/config.py',
     '        was_claimed = self.setup_claimed()\n',
     '        was_claimed = False\n',
     'test_firstrun_lock.py'),
    ('F10: a password saved claims the instance (the wizard, Settings, an import)',
     'app/config.py',
     '                was_claimed or chose_open or bool(data.get("web_password")))\n',
     '                was_claimed or chose_open)\n',
     'test_firstrun_lock.py'),
    ('F10: the "no password" choice claims it, with WEB_PASSWORD set too',
     'app/config.py',
     '                was_claimed or chose_open or bool(data.get("web_password")))\n',
     '                was_claimed or bool(data.get("web_password")))\n',
     'test_wizard_no_password.py'),
    ('F10: a save that brings neither leaves an unclaimed instance open, the setup code asking',
     'app/config.py',
     '        if said == "open":\n'
     '            return False\n',
     '',
     'test_firstrun_lock.py'),
    ('F10: a pre-3.0 data directory whose settings.json is gone stays locked',
     'app/config.py',
     '        return self.settings_ever_saved() or self._settings_moved_aside()\n',
     '        return False\n',
     'test_firstrun_lock.py'),
    ('F10: a pre-3.0 settings.json is read once for its setup state',
     'app/config.py',
     '        if parsed:\n'
     '            self._stamp_setup_state(saved)\n',
     '        if False:\n'
     '            self._stamp_setup_state(saved)\n',
     'test_firstrun_lock.py'),
    ('F10: …a password in it counts as set up',
     'app/config.py',
     '        self._note_setup_state(bool(saved.get("web_password"))\n',
     '        self._note_setup_state(False\n',
     'test_firstrun_lock.py'),
    ('F10: …and so does the "no password" choice in it',
     'app/config.py',
     '                               or saved.get("web_auth_disabled") is True\n',
     '                               or False\n',
     'test_firstrun_lock.py'),
    ('F10: …only once: from then on the saves keep the state',
     'app/config.py',
     '        if os.path.exists(self.setup_state_file):\n'
     '            return\n'
     '        self._note_setup_state(',
     '        self._note_setup_state(',
     'test_firstrun_lock.py'),
    ('F10: the lock asks the setup state, not "anything saved ever"',
     'app/web_ui.py',
     '    claimed = getattr(config, "setup_claimed", None)\n',
     '    claimed = getattr(config, "settings_ever_saved", None)\n',
     'test_firstrun_lock.py'),
    ('F10: a failed restore puts the setup state back too',
     'app/backup.py',
     '        paths = ([settings_file, seen_file, state_file]\n',
     '        paths = ([settings_file, seen_file]\n',
     'test_firstrun_lock.py'),
    ('should-fix F10: a pre-3.0 settings.json beside a copy moved aside as damaged counts as set up',
     'app/config.py',
     '                               or self._settings_moved_aside())\n',
     '                               or False)\n',
     'test_firstrun_lock.py'),
    ('should-fix F10: …the copy is found by its settings.json.corrupt- name',
     'app/config.py',
     '        prefix = os.path.basename(self.settings_file) + ".corrupt-"\n',
     '        prefix = os.path.basename(self.settings_file) + ".corrupted-"\n',
     'test_firstrun_lock.py'),
    ("should-fix F10: …a directory that can't be listed counts as one with a copy",
     'app/config.py',
     '            return any(n.startswith(prefix) for n in os.listdir(where))\n'
     '        except OSError:\n'
     '            return True\n',
     '            return any(n.startswith(prefix) for n in os.listdir(where))\n'
     '        except OSError:\n'
     '            return False\n',
     'test_firstrun_lock.py'),
    ('should-fix F10: the lock line names a saved empty web_password that overrules WEB_PASSWORD',
     'app/web_ui.py',
     '                ] + _empty_saved_password(config)\n',
     '                ]\n',
     'test_firstrun_lock.py'),
    ('should-fix F10: …and so does the no-password line',
     'app/web_ui.py',
     '    lines += _empty_saved_password(config)\n',
     '',
     'test_firstrun_lock.py'),
    ('should-fix F10: …only when WEB_PASSWORD is overruled',
     'app/web_ui.py',
     '    if not getattr(config, "env_override", lambda _key: None)(\n'
     '            "web_password"):\n'
     '        return []\n',
     '    if False:\n'
     '        return []\n',
     'test_firstrun_lock.py'),
    ('F10: the start prints what access_lines says',
     'app/web_ui.py',
     '        for line in access_lines(self.config, self.port):\n'
     '            print(line)\n',
     '        for line in ():\n'
     '            print(line)\n',
     'test_open_access_warning.py'),
    ('F10: docs/web-ui.md says how to get back in without the password',
     'docs/web-ui.md',
     'Forgot the password? A password saved in the Web UI beats `WEB_PASSWORD`',
     'A password saved in the Web UI beats `WEB_PASSWORD`',
     'test_firstrun_lock.py'),
    ("F10: the 405 page speaks the instance's language",
     'app/web_ui.py',
     '                (f"<h1>405 - {_e(t(\'web_post_only_title\'))}</h1>"\n',
     '                (f"<h1>405 - Method Not Allowed</h1>"\n',
     'test_web_page_language.py'),
    ("F10: the 429 heading speaks the instance's language",
     'app/web_ui.py',
     '            body = (f"<h1>429 - {_e(t(\'web_login_paused_title\'))}</h1>"\n',
     '            body = (f"<h1>429 - Too many failed sign-ins</h1>"\n',
     'test_web_page_language.py'),
    ('F10: every page hands app.js the saved toast in its language',
     'app/web_ui.py',
     ' data-ui="{ui_gen}" data-msg-saved="{_e(t("web_saved"))}">',
     ' data-ui="{ui_gen}">',
     'test_web_page_language.py'),
    ('F10: …and the ?saved=1 toast takes it',
     'app/static/app.js',
     "window.dsToast(dsMsg(document.body, 'msgSaved', 'Settings saved.'), 'success');",
     "window.dsToast('Settings saved.', 'success');",
     'test_web_page_language.py'),
    ("F10: the import input carries the restore question in the page's language",
     'app/web_ui.py',
     'id="backup-import-file" accept=".json,application/json" style="display:none" onchange="dsBackupImport(this)"\n'
     '    data-msg-confirm="{_e(t("web_backup_import_confirm", name="{name}"))}"\n',
     'id="backup-import-file" accept=".json,application/json" style="display:none" onchange="dsBackupImport(this)"\n',
     'test_web_page_language.py'),
    ('F10: dsMsg fills in the blanks (the file name, the error, the keys)',
     'app/static/app.js',
     "        s = s.split('{' + k + '}').join(String(vars[k]));\n",
     '        s = s;\n',
     'test_web_page_language.py'),
    ("F10: the restore question is the page's",
     'app/static/app.js',
     "    if (!confirm(dsMsg(input, 'msgConfirm', ",
     "    if (!confirm(dsMsg(null, 'msgConfirm', ",
     'test_web_page_language.py'),
    ("F10: a failed import says the page's prefix",
     'app/static/app.js',
     "                alert(dsMsg(input, 'msgFailed', 'Import failed: {error}',\n",
     "                alert(dsMsg(null, 'msgFailed', 'Import failed: {error}',\n",
     'test_web_page_language.py'),
    ('F10: a restore says the page\'s "restored"',
     'app/static/app.js',
     "                var done = dsMsg(input, 'msgRestored', 'Restored: {keys}',\n",
     "                var done = dsMsg(null, 'msgRestored', 'Restored: {keys}',\n",
     'test_web_page_language.py'),
    ('F10: …and the page\'s "nothing"',
     'app/static/app.js',
     "                    || dsMsg(input, 'msgNothing', 'nothing');\n",
     "                    || 'nothing';\n",
     'test_web_page_language.py'),
    ("F10: the Settings info row says Telegram's state in the page's language",
     'app/web_ui.py',
     '            telegram_status = t("web_telegram_on" if (config.bot_token and config.chat_id)\n'
     '                                else "web_telegram_headless")\n',
     "            telegram_status = 'enabled' if (config.bot_token and config.chat_id) else 'disabled (headless)'\n",
     'test_web_page_language.py'),
    ("F10: the wizard's Telegram badge, on, in the page's language",
     'app/web_ui.py',
     '                f\'<span class="badge badge-green">{_e(t("web_telegram_on"))}</span>\'\n',
     '                \'<span class="badge badge-green">enabled</span>\'\n',
     'test_web_page_language.py'),
    ('F10: …and off',
     'app/web_ui.py',
     '                f\'<span class="badge badge-yellow">{_e(t("web_telegram_env_only"))}</span>\')',
     '                \'<span class="badge badge-yellow">env-only</span>\')',
     'test_web_page_language.py'),
    ("F10: the wizard's generic webhook label in the page's language",
     'app/web_ui.py',
     '<label>{_e(t("web_setup_generic_webhook"))} ({t("web_setup_optional")})</label>',
     '<label>Generic Webhook ({t("web_setup_optional")})</label>',
     'test_web_page_language.py'),
    # F11 (02.12.): never two Docksentry on the same data. A reboot in
    # the self-update watch brought <own> and <own>_old up together;
    # the start looks at its own pair first now.
    ('F11: the start asks about its own pair before anything else runs',
     'app/main.py',
     '    pair = single_instance.check(config)\n',
     '    pair = {}\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …and a <n>_old that stepped down exits there',
     'app/main.py',
     '    if pair.get("step_down"):\n        sys.exit(0)\n',
     '    if False:\n        sys.exit(0)\n',
     'test_selfupdate_one_instance.py'),
    ('F11: <n>_old steps down only beside a <n> that runs and is no restart loop',
     'app/single_instance.py',
     '        if other and (running or restarting or proof) and same_data(other):\n'
     '            if watching(base):\n',
     '        if other and same_data(other):\n'
     '            if watching(base):\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …only beside a <n> on the same data',
     'app/single_instance.py',
     '        if other and (running or restarting or proof) and same_data(other):\n'
     '            if watching(base):\n',
     '        if other and (running or restarting or proof):\n'
     '            if watching(base):\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …and not while a helper watches',
     'app/single_instance.py',
     '            if watching(base):\n                return {}\n',
     '            if False:\n                return {}\n',
     'test_selfupdate_one_instance.py'),
    ('F11: same data needs a data mount of my own',
     'app/single_instance.py',
     '        return home is not None and _data_home(other, data_dir) == home\n',
     '        return _data_home(other, data_dir) == home\n',
     'test_selfupdate_one_instance.py'),
    ('F11: a stepping-down <n>_old sets its own restart policy to no',
     'app/single_instance.py',
     '    off = _restart_off(run, mine)\n',
     '    off = False\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …leaves the note for <n>',
     'app/single_instance.py',
     '        _write_note(config, base, mine, off, clock)\n',
     '        pass\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …has the daemon stop it where the policy stays',
     'app/single_instance.py',
     '    if not off:\n        # An exit alone',
     '    if False:\n        # An exit alone',
     'test_selfupdate_one_instance.py'),
    ('F11: …with a SIGTERM handler set before that stop',
     'app/single_instance.py',
     '            signal.signal(signal.SIGTERM, lambda *_: os._exit(0))\n',
     '            pass\n',
     'test_selfupdate_one_instance.py'),
    ('F11: <n> stops a <n>_old that runs or restarts',
     'app/single_instance.py',
     '\n    if other and (running or restarting) and same_data(other):\n'
     '        if watching(mine):\n',
     '\n    if other and running and not restarting and same_data(other):\n'
     '        if watching(mine):\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …only a <n>_old on the same data',
     'app/single_instance.py',
     '\n    if other and (running or restarting) and same_data(other):\n'
     '        if watching(mine):\n',
     '\n    if other and (running or restarting):\n'
     '        if watching(mine):\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …not while a helper watches',
     'app/single_instance.py',
     '        if watching(mine):\n            return {}\n',
     '        if False:\n            return {}\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …and stops it',
     'app/single_instance.py',
     '        result = _stop_old(config, run, mine, old)\n',
     '        result = {}\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …after setting its restart policy to no',
     'app/single_instance.py',
     '    off = _restart_off(run, old)\n',
     '    off = False\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …and puts back the exit marker its stop overwrote',
     'app/single_instance.py',
     '    if stopped:\n        put_back()\n',
     '    if False:\n        put_back()\n',
     'test_selfupdate_one_instance.py'),
    ('F11: no exit marker beside a running <n>_old is no proof of a kill',
     'app/single_instance.py',
     '            "exit_unknown": not had_marker}\n',
     '            "exit_unknown": False}\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …so the start claims no hard kill then',
     'app/main.py',
     '    if pair.get("exit_unknown"):\n        hard_kill = False\n',
     '    if False:\n        hard_kill = False\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …but without <n>_old beside me a missing marker is still told '
     'as a hard kill',
     'app/main.py',
     '    if pair.get("exit_unknown"):\n        hard_kill = False\n',
     '    if True:\n        hard_kill = False\n',
     'test_selfupdate_one_instance.py'),
    ('F11: a stopped (or unstoppable) running <n>_old is marked as having '
     'run',
     'app/single_instance.py',
     '            "old_ran": True,\n',
     '            "old_ran": False,\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …so the version file it rewrote announces no second update',
     'app/main.py',
     '        _old_ran = pair.get("old_ran")\n',
     '        _old_ran = False\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …and without <n>_old an older version file is still announced',
     'app/main.py',
     '        _old_ran = pair.get("old_ran")\n',
     '        _old_ran = True\n',
     'test_selfupdate_one_instance.py'),
    ('F11: no answer about myself is no answer: normal start, one log line',
     'app/single_instance.py',
     '        raise _NoAnswer("no answer about my own container")\n',
     '        return {}\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …no answer about the sibling is no answer, not "gone"',
     'app/single_instance.py',
     '    raise _NoAnswer(f"inspect {name}: {said.strip()[:200]}")\n',
     '    return None\n',
     'test_selfupdate_one_instance.py'),
    ('F11: <n> reads the note of a <n>_old that stepped down',
     'app/single_instance.py',
     '    note = take_note(config, mine, clock)\n',
     '    note = None\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …removes it once read',
     'app/single_instance.py',
     '    try:\n        os.unlink(path)\n    except OSError:\n        pass\n    if not isinstance(data, dict)',
     '    if not isinstance(data, dict)',
     'test_selfupdate_one_instance.py'),
    ("F11: …only its own pair's",
     'app/single_instance.py',
     '    if not isinstance(data, dict) or name not in (\n            data.get("name"), data.get("or_name")):\n',
     '    if not isinstance(data, dict):\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …and not one older than a day',
     'app/single_instance.py',
     '        if clock() - float(data.get("ts")) > NOTE_TRUST_SECONDS:\n',
     '        if False:\n',
     'test_selfupdate_one_instance.py'),
    ('F11: the sentence says when the daemon would not stop it',
     'app/single_instance.py',
     '    if not result.get("stopped"):\n        # Where the policy stayed',
     '    if False:\n        # Where the policy stayed',
     'test_selfupdate_one_instance.py'),
    ('F11: …and when the restart policy stayed',
     'app/single_instance.py',
     '    elif result.get("restart_off"):\n',
     '    elif True:\n',
     'test_selfupdate_one_instance.py'),
    ('F11: the start message carries the sentence',
     'app/main.py',
     '        if pair_msg and not _taken_back:\n            parts.append(pair_msg)\n',
     '        if False:\n            parts.append(pair_msg)\n',
     'test_selfupdate_one_instance.py'),
    ('F11: …also on a start with nothing else to say',
     'app/main.py',
     '    if hard_kill or recovery_msg or killed_stopping or (\n            pair_msg and not _taken_back):\n',
     '    if hard_kill or recovery_msg or killed_stopping:\n',
     'test_selfupdate_one_instance.py'),
    ('F11: the sentence in German',
     'app/lang/de.json',
     '"pair_old_stopped": "⚠️ Ein unterbrochenes',
     '"pair_old_stopped_x": "⚠️ Ein unterbrochenes',
     'test_selfupdate_one_instance.py'),
    # F12, the delta audit of b7cee1c..8693619. Each new branch and each
    # guard the audit found missing; each turned red by hand.
    ('F12: a kill the daemon refuses because the container is not running '
     'means the stop went through — stopped, the update goes on',
     'app/update_checker.py',
     '            if _not_running(full):\n',
     '            if False:\n',
     'test_rollback_flap.py'),
    ('F12: …Podman\'s words for it too',
     'app/update_checker.py',
     '    return "is not running" in low or "can only kill running" in low\n',
     '    return "is not running" in low\n',
     'test_rollback_flap.py'),
    ('F12: Podman\'s link failure is no answer either',
     'app/hostcheck.py',
     '               "cannot connect to podman", "unable to connect to podman")\n',
     '               )\n',
     'test_rollback_flap.py'),
    ('F12: a dependent\'s rename that came back non-zero is looked at once',
     'app/update_checker.py',
     '            got = self._rename_container(name, old_name, unknown=True)\n',
     '            got = self._rename_container(name, old_name)\n',
     'test_rollback_flap.py'),
    ('F12: …no answer there says the host stopped answering, not "left '
     'untouched"',
     'app/update_checker.py',
     '            if got is None:\n                note = self._dependent_note(name)\n',
     '            if False:\n                note = self._dependent_note(name)\n',
     'test_rollback_flap.py'),
    ('F12: …and keeps a note for the next start',
     'app/update_checker.py',
     '                    self._keep_inflight(name, src=note)\n',
     '                    pass\n',
     'test_rollback_flap.py'),
    ('F12: the finished swap at the start is watched the helper\'s way '
     'before `<name>_old` goes',
     'app/recovery.py',
     '                up, _why = selfupdate.stays_up(backend.run, name,\n'
     '                                               clock=CLOCK, sleep=SLEEP)\n',
     '                up, _why = True, ""\n',
     'test_rollback_flap.py'),
    ('F12: stays up — a new RestartCount or StartedAt between looks is '
     'not up (a restart loop reads running)',
     'app/selfupdate.py',
     '        elif (count, started) != first:\n            return False, "restarted"\n',
     '        elif False:\n            return False, "restarted"\n',
     'test_rollback_flap.py'),
    ('F12: stays up — an unhealthy healthcheck is not up',
     'app/selfupdate.py',
     '        if health == "unhealthy":\n            return False, "unhealthy"\n',
     '        if False:\n            return False, "unhealthy"\n',
     'test_rollback_flap.py'),
    ('F12: stays up — any look not running is not up',
     'app/selfupdate.py',
     '        if status != "running":\n            return False, ("restarted"',
     '        if False:\n            return False, ("restarted"',
     'test_rollback_flap.py'),
    ('F12: stays up — a look the host refuses is not known, not up '
     '(recovery keeps the note)',
     'app/selfupdate.py',
     '                  f"({said.strip()[:200]})")\n            return None, "noanswer"\n',
     '                  f"({said.strip()[:200]})")\n            return True, ""\n',
     'test_rollback_flap.py'),
    ('F12: stays up — it is watched over time, not one look',
     'app/selfupdate.py',
     '        if clock() - start >= seconds or looks >= most:\n',
     '        if True:\n',
     'test_selfupdate_one_instance.py'),
    ('F12: <n>_old steps down only beside a <n> that stays up',
     'app/single_instance.py',
     '            if up:\n                selfupdate.close_cut_off_watch(config)\n                return _step_down(config, run, mine, base, clock)\n',
     '            if True:\n                selfupdate.close_cut_off_watch(config)\n                return _step_down(config, run, mine, base, clock)\n',
     'test_selfupdate_one_instance.py'),
    ('F12: …a <n> restarting at the first look is watched too',
     'app/single_instance.py',
     '        if other and (running or restarting or proof) and same_data(other):\n            if watching(base):\n',
     '        if other and (running and not restarting or proof) and same_data(other):\n            if watching(base):\n',
     'test_selfupdate_one_instance.py'),
    ('F12: …no answer whether <n> stays up: nothing touched',
     'app/single_instance.py',
     '            if up is None:\n                raise _NoAnswer(f"whether {base} stays up")\n',
     '            if False:\n                raise _NoAnswer(f"whether {base} stays up")\n',
     'test_selfupdate_one_instance.py'),
    ('F12: <n> that does not stay up: <n>_old takes its place',
     'app/single_instance.py',
     '                    return _take_back(config, run, mine, base, other, why,\n                                      me.get("Id"), asked)\n',
     '                    return {}\n',
     'test_selfupdate_one_instance.py'),
    ('F12: …a remove the daemon refuses leaves both as they are',
     'app/single_instance.py',
     '    if not removed:\n        # Two Docksentry on one data directory',
     '    if False:\n        # Two Docksentry on one data directory',
     'test_selfupdate_one_instance.py'),
    ('F12: …the image is left out of the automatic self-update',
     'app/single_instance.py',
     '    skipped = selfupdate.remember_refused(config, note)\n',
     '    skipped = False\n',
     'test_selfupdate_one_instance.py'),
    ('F12: …no hard kill claimed after going back',
     'app/single_instance.py',
     '                  "exit_unknown": True, "old_ran": True})\n',
     '                  "exit_unknown": False, "old_ran": True})\n',
     'test_selfupdate_one_instance.py'),
    ('F12: …no "updated" from the version file the new version wrote',
     'app/single_instance.py',
     '                  "exit_unknown": True, "old_ran": True})\n',
     '                  "exit_unknown": True, "old_ran": False})\n',
     'test_selfupdate_one_instance.py'),
    ('F12: …and the start says it went back',
     'app/single_instance.py',
     '    if result and result.get("rolled_back"):\n',
     '    if False:\n',
     'test_selfupdate_one_instance.py'),
    ('F12: the going-back sentence in German',
     'app/lang/de.json',
     '"pair_rolled_back": "⚠️ Selbst-Update',
     '"pair_rolled_back_x": "⚠️ Selbst-Update',
     'test_selfupdate_one_instance.py'),
    ('F12: an update waits while the daemon says the helper runs, however '
     'old the log looks',
     'app/selfupdate.py',
     '            if not helper_still_watching(text, mtime, now=mtime):\n',
     '            if not helper_still_watching(text, mtime, now=clock()):\n',
     'test_selfupdate_window.py'),
    ('F12: the hold is capped at HEALTH_WAIT_MAX + 120 s',
     'app/selfupdate.py',
     '            if (waited >= HEALTH_WAIT_MAX + 120\n',
     '            if (False\n',
     'test_selfupdate_window.py'),
    ('F12: …by a clock that does not jump as well',
     'app/selfupdate.py',
     '                    or mono() - began >= HEALTH_WAIT_MAX + 120):\n',
     '                    or False):\n',
     'test_selfupdate_window.py'),
    ('F12: the deferred pass\'s marker stays until the wait is over',
     'app/scheduler.py',
     '                os.remove(path)\n                return\n',
     '                os.remove(path)\n                return\n            os.remove(path)\n',
     'test_selfupdate_window.py'),
    ('F12: …and goes once the pass runs',
     'app/scheduler.py',
     '                try:\n                    os.remove(path)\n                except OSError:\n                    pass\n                from version import VERSION\n',
     '                from version import VERSION\n',
     'test_selfupdate_window.py'),
    ('F12: …and the probe keeps the cause it saw',
     'app/update_checker.py',
     '            self._note_error = e\n            return folder\n',
     '            return folder\n',
     'test_rollback_flap.py'),
    ('F12: a held dependent recreate writes its history row',
     'app/update_checker.py',
     '            msg = self._t("upd_not_recreated", held=held)\n            self._save_history(name, image, False, msg)\n',
     '            msg = self._t("upd_not_recreated", held=held)\n',
     'test_rollback_flap.py'),
    ('F12: …and one refused for its note',
     'app/update_checker.py',
     '\n            msg = self._unwritable_words(name, folder)\n            self._save_history(name, image, False, msg)\n            return False, msg\n        # Clear any stale backup',
     '\n            msg = self._unwritable_words(name, folder)\n            return False, msg\n        # Clear any stale backup',
     'test_rollback_flap.py'),
    ('F12: the note that fails right before the rename is said in the '
     'reader\'s language',
     'app/update_checker.py',
     '                    name=name, after=self._t(after))\n',
     '                    name=name, after=after)\n',
     'test_rollback_flap.py'),
    ('F12: …in German',
     'app/lang/de.json',
     '"update_note_late": "⚠️ Nicht aktualisiert',
     '"update_note_late_x": "⚠️ Nicht aktualisiert',
     'test_rollback_flap.py'),
    ('F12: …a `web` that was stopped is not started there',
     'app/update_checker.py',
     '                if ran:\n                    runs = self._start_and_look(name)\n                    after = {',
     '                if True:\n                    runs = self._start_and_look(name)\n                    after = {',
     'test_rollback_flap.py'),
    ('F12: the helper\'s line for noanswer does not say "did not stay up"',
     'app/selfupdate.py',
     '        \'if [ "$why" = noanswer ]; then \'\n',
     '        \'if false; then \'\n',
     'test_selfupdate_alive.py'),
    ('F12: …nor the line the message builds for it',
     'app/selfupdate.py',
     '    line = HELPER_NOANSWER_LINE if reason == "noanswer" else HELPER_NOT_UP_LINE\n',
     '    line = HELPER_NOT_UP_LINE\n',
     'test_selfupdate_alive.py'),
    ('F12: the wizard\'s restore asks in the reader\'s language',
     'app/web_ui.py',
     '<input type="file" id="wiz-restore-file" accept=".json,application/json" style="display:none" onchange="dsBackupImport(this)"\n    data-msg-confirm=',
     '<input type="file" id="wiz-restore-file" accept=".json,application/json" style="display:none" onchange="dsBackupImport(this)"\n    data-msg-confirmx=',
     'test_web_page_language.py'),
    ('F12: the ?saved=1 toast takes its word from <body>, run',
     'app/static/app.js',
     "    if (qs.get('saved') === '1') window.dsToast(dsMsg(document.body, 'msgSaved', 'Settings saved.'), 'success');\n",
     "    if (qs.get('saved') === '1') window.dsToast('Settings saved.', 'success'); // dsMsg(document.body, 'msgSaved'\n",
     'test_web_page_language.py'),
    ('F12: the advice for an unusable saved api_tokens is the one that works',
     'app/config.py',
     '                f"the {page_of(key)} environment variable: take \\"{key}\\" "\n                f"out of settings.json, then {page_of(key)} applies")\n',
     '                f"the {page_of(key)} environment variable: set "\n                f"{page_of(key)}")\n',
     'test_small_findings.py'),
    ('F12: api_tokens keeps only name:token strings',
     'app/config.py',
     '            kept = [v for v in value if isinstance(v, str)\n                    and v.partition(":")[2].strip()]\n',
     '            kept = [v for v in value if isinstance(v, dict)\n                    or (isinstance(v, str) and v.partition(":")[2].strip())]\n',
     'test_small_findings.py'),
    ('F12: a token request never raises on a saved entry that is no string',
     'app/web_ui.py',
     '                if not isinstance(entry, str):\n                    continue\n                name, _, token = entry.partition(":")\n',
     '                name, _, token = entry.partition(":")\n',
     'test_small_findings.py'),
    ('F12: …nor on a saved value that is no list',
     'app/web_ui.py',
     '            if not isinstance(configured, (list, tuple)):\n                return ""\n',
     '            if False:\n                return ""\n',
     'test_small_findings.py'),
    ('F12: Discord gets no empty piece',
     'app/notifiers/discord.py',
     '    return [p for p in pieces if p.strip()]\n',
     '    return pieces\n',
     'test_channel_backoff.py'),
    ('F12: a piece that does not arrive stops the rest',
     'app/notifiers/discord.py',
     '            if not reached[0]:\n                break\n',
     '            if not reached[0]:\n                pass\n',
     'test_channel_backoff.py'),
    ('F12: a copy moved aside counts as set up without a state on record',
     'app/config.py',
     '        return self.settings_ever_saved() or self._settings_moved_aside()\n',
     '        return self.settings_ever_saved()\n',
     'test_firstrun_lock.py'),
    ('F12: the Podman sentence says to keep the image, not rename',
     'app/lang/en.json',
     'is stopped now and kept, but the daemon would not change its restart policy: if a reboot brings it back up, that start stops it again. The next update of `{name}` removes it. Renamed, it would keep that policy and start at every boot beside `{name}`, under a name nothing checks — to keep that version, keep its image (`podman tag` or `docker tag`) and remove `{old}`.',
     'is stopped now and kept, but the daemon would not change its restart policy: if a reboot brings it back up, that start stops it again. The next update of `{name}` removes it — rename it first if you want to keep it.',
     'test_selfupdate_one_instance.py'),
    ('F12: the Hindi pair sentences use the words hi.json uses',
     'app/lang/hi.json',
     'और डेमॉन ने उसे नहीं रोका',
     'और daemon ने उसे नहीं रोका',
     'test_selfupdate_one_instance.py'),
    ('F12: the SIGTERM handler of a stepping-down <n>_old ends the process',
     'app/single_instance.py',
     '            signal.signal(signal.SIGTERM, lambda *_: os._exit(0))\n',
     '            signal.signal(signal.SIGTERM, lambda *_: None)\n',
     'test_selfupdate_one_instance.py'),
    ('F12: "no such container" is an answer: a normal start logs no '
     'single-instance line',
     'app/single_instance.py',
     '    if _gone(said):\n        return None\n    raise _NoAnswer(f"inspect {name}: {said.strip()[:200]}")\n',
     '    raise _NoAnswer(f"inspect {name}: {said.strip()[:200]}")\n',
     'test_selfupdate_one_instance.py'),
    ('F12: one key, one check in test_dead_host_everywhere',
     'scripts/test_dead_host_everywhere.py',
     '    check("…a refused one says it was refused (/check)",\n',
     '    check("…a refused one says it was refused",\n',
     'test_dead_host_everywhere.py'),
    ("F12 review: the refused image is kept as sha256:… also from the Podman CLI's bare id",
     'app/selfupdate.py',
     '    image_id = canon_image_id(image_id)\n',
     '    pass\n',
     'test_selfupdate_one_instance.py'),
    ('F12 review: a bare 64-hex id is the same image as sha256:<hex>',
     'app/selfupdate.py',
     '    if re.fullmatch(r"[0-9a-f]{64}", text):\n',
     '    if False:\n',
     'test_selfupdate_window.py'),
    ('F12 review: the automatic self-update compares the refused image in one form',
     'app/telegram_bot.py',
     '        if selfupdate.canon_image_id(new_id) == selfupdate.refused_image(\n',
     '        if new_id == selfupdate.refused_image(\n',
     'test_selfupdate_window.py'),
    ('F12 review: …and forgets it by a bare running id too',
     'app/selfupdate.py',
     '            refused_image(config) != canon_image_id(running_id)):\n',
     '            refused_image(config) != running_id):\n',
     'test_selfupdate_window.py'),
    ('F12 review: a take-back whose rename was not confirmed does not say "runs as <n> again"',
     'app/single_instance.py',
     '        if result.get("renamed", True):\n',
     '        if True:\n',
     'test_selfupdate_one_instance.py'),
    ('F12 review: …a rename with no answer is not taken as done',
     'app/single_instance.py',
     '        renamed = None if left is None else not left\n',
     '        renamed = True\n',
     'test_selfupdate_one_instance.py'),
    ('F12 review: …and the sentence names the container it may still run as',
     'app/single_instance.py',
     '            "renamed": renamed, "running": base if renamed else mine,\n',
     '            "renamed": renamed, "running": base,\n',
     'test_selfupdate_one_instance.py'),
    ("F12 review: a dependent's rename with no answer and no note written promises no restart that looks again",
     'app/update_checker.py',
     '                    after=self._t("dependent_rename_noanswer_kept" if kept\n',
     '                    after=self._t("dependent_rename_noanswer_kept" if True\n',
     'test_rollback_flap.py'),
    ('F12 review: …and that end writes its history row',
     'app/update_checker.py',
     '                                  else "dependent_rename_noanswer_nonote"))\n'
     '                self._save_history(name, image, False, msg)\n',
     '                                  else "dependent_rename_noanswer_nonote"))\n',
     'test_rollback_flap.py'),
    ('F12 review: the hold for one watch is capped once, not per call',
     'app/selfupdate.py',
     '            if _HELD["log"] != (mtime, len(text)):\n',
     '            if True:\n',
     'test_selfupdate_window.py'),
    ('F12 review, other way: a new helper log is a new watch, held again',
     'app/selfupdate.py',
     '            if _HELD["log"] != (mtime, len(text)):\n'
     '                _HELD.update(log=(mtime, len(text)), since=mono())\n',
     '            if _HELD["log"] is None:\n'
     '                _HELD.update(log=(mtime, len(text)), since=mono())\n',
     'test_selfupdate_window.py'),
    ("F12 review: /checkimages keeps both ends of a host's error",
     'app/container_flags.py',
     '    return errfmt.clip(text, limit=160, head=60)\n',
     '    return text[:80]\n',
     'test_checkimages.py'),
    ("F12 review: …and says a timeout in the reader's language",
     'app/container_flags.py',
     '    text = _human(err, t)\n',
     '    text = str(err)\n',
     'test_checkimages.py'),
    ("F12 review: Telegram's /checkimages hands it the translator",
     'app/telegram_bot.py',
     '            targets, checker_for=lambda h: self._checker_for(h, checker),\n'
     '            t=self.t)\n',
     '            targets, checker_for=lambda h: self._checker_for(h, checker))\n',
     'test_checkimages.py'),
    ("F12 review: Discord's /checkimages hands it the translator",
     'app/discord_bot.py',
     '            targets, checker_for=self._checker_for, t=self.t)\n',
     '            targets, checker_for=self._checker_for)\n',
     'test_checkimages.py'),
    ("F12 review: docker system df's error reaches /checkimages whole",
     'app/update_checker.py',
     '            raise RuntimeError(clip(err) or "docker system df failed")\n',
     '            raise RuntimeError(err[:70] or "docker system df failed")\n',
     'test_telegram_dispatch_matrix.py'),
    ('F12 review: the unconfirmed-rename sentence exists in every language',
     'app/lang/de.json',
     '  "pair_rolled_back_unrenamed": ',
     '  "pair_rolled_back_unrenamed_x": ',
     'test_selfupdate_one_instance.py'),
    ('F13: the CLI\'s own "no space left" still gets that host\'s cleanup',
     'app/update_engine.py',
     '                    if not success and "no space left" in str(msg).lower():\n',
     '                    if False:\n',
     'test_disk_pressure.py'),
    ("F13: the full-data-directory refusal never says the CLI's words, so it starts no cleanup",
     'app/lang/en.json',
     '"update_note_nospace": "⚠️ Not updated: {path} is full — no room for my note there,',
     '"update_note_nospace": "⚠️ Not updated: no space left in {path} — no room for my note there,',
     'test_disk_pressure.py'),
    ('F13: a full data directory says so before the stop',
     'app/update_checker.py',
     '        return getattr(err, "errno", None) == errno.ENOSPC\n',
     '        return False\n',
     'test_rollback_flap.py'),
    ('F13: …and right before the rename',
     'app/update_checker.py',
     '                    "update_note_late_nospace" if self._note_full()\n',
     '                    "update_note_late" if self._note_full()\n',
     'test_rollback_flap.py'),
    ("F13: …the note's writer keeps the cause it saw",
     'app/update_checker.py',
     "            # The cause, for the late refusal's words (F13).\n            self._note_error = e\n",
     '',
     'test_rollback_flap.py'),
    ('F13: a held update leaves no rebuild-losses note',
     'app/update_checker.py',
     '                # returns (delta audit over F12).\n                self._rebuild_losses = []\n',
     '                # returns (delta audit over F12).\n',
     'test_rollback_flap.py'),
    ('F13: …nor one refused for its note',
     'app/update_checker.py',
     '                self._save_history(name, image, False, msg)\n                self._rebuild_losses = []\n                return False, msg\n\n            # Stop container',
     '                self._save_history(name, image, False, msg)\n                return False, msg\n\n            # Stop container',
     'test_rollback_flap.py'),
    ('F13: …nor one refused right before the rename',
     'app/update_checker.py',
     '                    name=name, after=self._t(after))\n                self._save_history(name, image, False, msg)\n                self._rebuild_losses = []\n',
     '                    name=name, after=self._t(after))\n                self._save_history(name, image, False, msg)\n',
     'test_rollback_flap.py'),
    ('F13: "stays up": healthy ends no watch early',
     'app/selfupdate.py',
     '        if health == "unhealthy":\n            return False, "unhealthy"\n        if clock() - start >= seconds or looks >= most:\n',
     '        if health == "unhealthy":\n            return False, "unhealthy"\n        if health == "healthy":\n            return True, ""\n        if clock() - start >= seconds or looks >= most:\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …the watch takes as many looks as the whole window needs',
     'app/selfupdate.py',
     '    most = int(seconds / max(interval, 0.001)) + 2\n',
     '    most = 2\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …and lasts the whole window by the clock',
     'app/selfupdate.py',
     '        if clock() - start >= seconds or looks >= most:\n',
     '        if clock() - start >= seconds / 2 or looks >= most:\n',
     'test_selfupdate_one_instance.py'),
    ("F13: …the health word is the last one, past Podman's StartedAt with spaces",
     'app/selfupdate.py',
     '        status, count, health = parts[0], parts[1], parts[-1]\n',
     '        status, count, health = parts[0], parts[1], parts[3]\n',
     'test_selfupdate_one_instance.py'),
    ('F13: <n>_old takes the version back only on proof of a cut-off watch',
     'app/single_instance.py',
     '                if up is False and proof:\n',
     '                if up is False:\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …the proof is the id of this very <n>',
     'app/single_instance.py',
     '        proof = bool(other) and selfupdate.same_container(\n            selfupdate.cut_off_watch(config), (other or {}).get("Id"))\n',
     '        proof = bool(other) and bool(selfupdate.cut_off_watch(config))\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …a watch that already ended is no proof',
     'app/selfupdate.py',
     '    if any(word in rest for word in _WATCH_ENDS):\n        return ""\n',
     '',
     'test_selfupdate_one_instance.py'),
    ('F13: …with proof, a <n> not running at the first look is watched too',
     'app/single_instance.py',
     '        if other and (running or restarting or proof) and same_data(other):\n',
     '        if other and (running or restarting) and same_data(other):\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …the take-back uses up the proof',
     'app/single_instance.py',
     '    selfupdate.close_cut_off_watch(config)\n    return heard({"rolled_back": True, "name": base, "old": mine,\n',
     '    return heard({"rolled_back": True, "name": base, "old": mine,\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …so does a step-down',
     'app/single_instance.py',
     '                selfupdate.close_cut_off_watch(config)\n                return _step_down(config, run, mine, base, clock)\n',
     '                return _step_down(config, run, mine, base, clock)\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …and the stop of a running <n>_old',
     'app/single_instance.py',
     '        # read the notes; this start says the stop (delta audit over F12).\n        selfupdate.close_cut_off_watch(config)\n',
     '        # read the notes; this start says the stop (delta audit over F12).\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …the proof is cleared, not left for a later <n>_old',
     'app/selfupdate.py',
     '            os.unlink(p)\n        except OSError as e:\n            print(f"Could not clear the cut-off self-update watch "\n',
     '            pass\n        except OSError as e:\n            print(f"Could not clear the cut-off self-update watch "\n',
     'test_selfupdate_one_instance.py'),
    ('F13: the take-back marks the history row of this self-update',
     'app/single_instance.py',
     '        selfupdate.mark_rolled_back(getattr(config, "history_file", None),\n                                    note, container=base, old=VERSION)\n',
     '        pass\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …and only that one, from the version that runs here',
     'app/single_instance.py',
     '                                    note, container=base, old=VERSION)\n',
     '                                    note)\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …to ? or to the version that did not stay up',
     'app/selfupdate.py',
     '                            or to.search(detail).group(1) not in (\n                                "?", _not_alive_name(note))):\n',
     '                            or False):\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …the newest self-update row is the only candidate',
     'app/selfupdate.py',
     '                            or m.group(1) != f"v{old}"\n',
     '                            or False\n',
     'test_selfupdate_one_instance.py'),
    ('F13: SIGTERM ends <n>_old while it watches <n>',
     'app/single_instance.py',
     '            before = _exit_on_term()\n',
     '            before = None\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …and the handler from before is back after the watch',
     'app/single_instance.py',
     '            finally:\n                _restore_term(before)\n',
     '            finally:\n                pass\n',
     'test_selfupdate_one_instance.py'),
    ('F13: a step-down note that comes during the stop does not outlive it',
     'app/single_instance.py',
     '        try:\n            os.unlink(note_path(config))\n        except OSError:\n            pass\n        return result\n',
     '        return result\n',
     'test_selfupdate_one_instance.py'),
    ('F13: the take-back names the reason',
     'app/single_instance.py',
     '        if result.get("why"):\n',
     '        if False:\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …and says the image is left out of the automatic self-update',
     'app/single_instance.py',
     '        if result.get("skipped"):\n            text += " " + t("selfupdate_not_alive_skip")\n',
     '        if False:\n            text += " " + t("selfupdate_not_alive_skip")\n',
     'test_selfupdate_one_instance.py'),
    ('F13: a refused remove at the take-back is said',
     'app/single_instance.py',
     '    if result and result.get("take_back_refused"):\n',
     '    if False:\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …and comes back from the check',
     'app/single_instance.py',
     '        return heard({"take_back_refused": True, "name": base, "old": mine,\n',
     '        return heard({"take_back_refused": False, "name": base, "old": mine,\n',
     'test_selfupdate_one_instance.py'),
    ('F13: the take-back goes to who asked, as a reply',
     'app/main.py',
     '    if _taken_back:\n        boot_announce(pair_msg, reply=True)\n',
     '    if _taken_back:\n        boot_announce(pair_msg)\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …from the marker the new version never read',
     'app/main.py',
     '        selfupdate_reply_to = selfupdate_reply_to or pair.get("reply_to")\n',
     '        selfupdate_reply_to = pair.get("reply_to")\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …or from what its start kept',
     'app/single_instance.py',
     '                  "skipped": skipped, "why": why, "reply_to": reply_to,\n',
     '                  "skipped": skipped, "why": why, "reply_to": None,\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …kept only for the container being watched',
     'app/selfupdate.py',
     '    if not isinstance(data, dict) or not same_container(data.get("id"), cid):\n',
     '    if not isinstance(data, dict):\n',
     'test_selfupdate_one_instance.py'),
    ('F13: a start inside the watch keeps who asked',
     'app/main.py',
     '    selfupdate.keep_watch_reply(\n        config, _keep, fresh=selfupdate_restart or bool(_keep))\n',
     '',
     'test_selfupdate_one_instance.py'),
    ('F13: …and drops it outside one',
     'app/selfupdate.py',
     '        elif os.path.exists(path):\n            os.unlink(path)\n    except Exception as e:                                  # noqa: BLE001\n        print(f"Could not keep who asked',
     '        elif False:\n            os.unlink(path)\n    except Exception as e:                                  # noqa: BLE001\n        print(f"Could not keep who asked',
     'test_selfupdate_one_instance.py'),
    ('F13: a deferred-check marker alone makes no self-update restart',
     'app/main.py',
     '    post_selfupdate_restart = _deferred_here and bool(\n        selfupdate_restart or rolled_back or pair.get("rolled_back"))\n',
     '    post_selfupdate_restart = _deferred_here\n',
     'test_selfupdate_one_instance.py'),
    ("F13: the stand-in refuses rm without -f on a running container, so the take-back's -f is guarded",
     'app/single_instance.py',
     '             else run(["rm", "-f", base], timeout=60))\n',
     '             else run(["rm", base], timeout=60))\n',
     'test_selfupdate_one_instance.py'),
    ('F13 fr: the take-back is no "mise à jour automatique"',
     'app/lang/fr.json',
     '"pair_rolled_back": "⚠️ Auto-mise à jour annulée',
     '"pair_rolled_back": "⚠️ Mise à jour automatique annulée',
     'test_selfupdate_one_instance.py'),
    ('F13: the refused-remove sentence exists in every language',
     'app/lang/de.json',
     '  "pair_take_back_refused": ',
     '  "pair_take_back_refused_x": ',
     'test_selfupdate_one_instance.py'),
    ('F13: …and so does the reason line',
     'app/lang/de.json',
     '  "pair_rolled_back_log": ',
     '  "pair_rolled_back_log_x": ',
     'test_selfupdate_one_instance.py'),
    ('F13: a refused take-back claims no hard kill',
     'app/single_instance.py',
     '                      "old_ran": True, "exit_unknown": True})\n',
     '                      "old_ran": True, "exit_unknown": False})\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …and no "updated" from the new version\'s version file',
     'app/single_instance.py',
     '                      "old_ran": True, "exit_unknown": True})\n',
     '                      "old_ran": False, "exit_unknown": True})\n',
     'test_selfupdate_one_instance.py'),
    ("F13: Discord's /checkimages shortens host errors before it clips",
     'app/discord_bot.py',
     '        for short in (None, 80, 40):\n',
     '        for short in (None,):\n',
     'test_checkimages.py'),
    ('F13: …and its cleanup hint stays outside the clip',
     'app/discord_bot.py',
     '        return self._clip(head + body, limit=1900 - len(tail)) + tail\n',
     '        return self._clip(head + body + tail)\n',
     'test_checkimages.py'),
    ("F13: a stop in the link's words is looked at before any kill",
     'app/update_checker.py',
     '            if link_lost(said):\n                # The link refused the stop or dropped it',
     '            if False:\n                # The link refused the stop or dropped it',
     'test_rollback_flap.py'),
    ('F13: …stopped, it went through',
     'app/update_checker.py',
     '                runs = self._runs(name)\n                if runs is False:\n                    return True, self._t("upd_stop_stopped")\n',
     '                runs = self._runs(name)\n',
     'test_rollback_flap.py'),
    ('F13: …still running, the stop once more',
     'app/update_checker.py',
     '                if runs is True:\n                    r = self.backend.stop(name, time=effective_stop,\n',
     '                if False:\n                    r = self.backend.stop(name, time=effective_stop,\n',
     'test_rollback_flap.py'),
    ('F13: …no answer, no kill and a note',
     'app/update_checker.py',
     '                if runs is None or link_lost(said):\n',
     '                if False:\n',
     'test_rollback_flap.py'),
    ("F13: …in the reader's words",
     'app/lang/de.json',
     '"dependent_rename_noanswer": "der Host hat',
     '"dependent_rename_noanswer_x": "der Host hat',
     'test_rollback_flap.py'),
    ("F13: Docker's own words for a dropped link are read",
     'app/hostcheck.py',
     '_LINK_WORDS = ("error during connect", "exited with exit status 255",\n',
     '_LINK_WORDS = (\n',
     'test_rollback_flap.py'),
    ("F13: …and Docker's over TCP",
     'app/hostcheck.py',
     '               "cannot connect to the docker daemon",\n',
     '',
     'test_rollback_flap.py'),
    ("F13: …and Docker's on a socket that is not there",
     'app/hostcheck.py',
     '               "failed to connect to the docker api",\n',
     '',
     'test_rollback_flap.py'),
    ('F13: …and ssh\'s "Connection … closed"',
     'app/hostcheck.py',
     '_LINK_CLOSED = __import__("re").compile(r"\\bconnection\\b[^\\n]{0,80}\\bclosed\\b")\n',
     '_LINK_CLOSED = __import__("re").compile(r"(?!x)x")\n',
     'test_rollback_flap.py'),
    ('F13: a note that fails right before the rename says a refused start as such',
     'app/update_checker.py',
     '                             False: "update_note_late_not_started",\n',
     '                             False: "update_note_late_runs",\n',
     'test_rollback_flap.py'),
    ('F13: …and a start with no answer as not known',
     'app/update_checker.py',
     '                             None: "update_note_late_unknown"}[runs]\n',
     '                             None: "update_note_late_runs"}[runs]\n',
     'test_rollback_flap.py'),
    ('F13: the token card takes a saved api_tokens that is no list',
     'app/web_ui.py',
     '            if not isinstance(configured, (list, tuple)):\n                configured = [None]\n',
     '',
     'test_api_token_card.py'),
    ('F13: …and shows what can never match as such, not as a token',
     'app/web_ui.py',
     '                if not isinstance(entry, str):\n                    rows += (f"<tr><td><code>api_tokens</code></td>"\n',
     '                if False:\n                    rows += (f"<tr><td><code>api_tokens</code></td>"\n',
     'test_api_token_card.py'),
    ("F13: …in the reader's language",
     'app/lang/de.json',
     '"web_api_tokens_unusable": ',
     '"web_api_tokens_unusable_x": ',
     'test_api_token_card.py'),
    ('F13: the app.js run is red, not skipped, without a JavaScript engine',
     'scripts/test_web_page_language.py',
     'engine = shutil.which("gjs") or shutil.which("node")\n',
     'engine = None\n',
     'test_web_page_language.py'),
    ('F13: where the policy stayed and the stop was refused, the sentence keeps the image instead of advising a rename',
     'app/single_instance.py',
     '        key = ("pair_old_running" if result.get("restart_off")\n               else "pair_old_running_policy")\n',
     '        key = "pair_old_running"\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …in every language',
     'app/lang/de.json',
     '  "pair_old_running_policy": ',
     '  "pair_old_running_policy_x": ',
     'test_selfupdate_one_instance.py'),
    ('should-fix: the proof is the id under the watch line, past warnings and pull lines before it',
     'app/selfupdate.py',
     '    ids = [ln.strip() for ln in rest.splitlines()\n           if re.fullmatch(r"[0-9a-f]{64}", ln.strip())]\n',
     '    ids = [ln.strip() for ln in rest.splitlines() if ln.strip()][:1]\n    ids = [i for i in ids if re.fullmatch(r"[0-9a-f]{64}", i)]\n',
     'test_selfupdate_one_instance.py'),
    ('should-fix: …and only a line that is an id',
     'app/selfupdate.py',
     '    ids = [ln.strip() for ln in rest.splitlines()\n           if re.fullmatch(r"[0-9a-f]{64}", ln.strip())]\n',
     '    ids = [ln.strip() for ln in rest.splitlines() if ln.strip()]\n',
     'test_selfupdate_one_instance.py'),
    ('should-fix: with proof, a <n> not started yet gets time to come up',
     'app/single_instance.py',
     '                    come_up=selfupdate.COME_UP_SECONDS if proof else 0)\n',
     '                    come_up=0)\n',
     'test_selfupdate_one_instance.py'),
    ('should-fix: stays up — a container not running yet is waited for',
     'app/selfupdate.py',
     '                and clock() - start < come_up and waited < most_waits):\n',
     '                and False):\n',
     'test_selfupdate_one_instance.py'),
    ('should-fix: …for no longer than the time to come up',
     'app/selfupdate.py',
     '                and clock() - start < come_up and waited < most_waits):\n',
     '                and clock() - start < come_up * 5 and waited < most_waits * 5):\n',
     'test_selfupdate_one_instance.py'),
    ('F13: …the time to come up is bounded by its looks, not only the clock',
     'app/selfupdate.py',
     '                and clock() - start < come_up and waited < most_waits):\n',
     '                and clock() - start < come_up and True):\n',
     'test_selfupdate_one_instance.py'),
    ('should-fix: …a restarting one is not waited for',
     'app/selfupdate.py',
     '        if (first is None and status not in ("running", "restarting")\n',
     '        if (first is None and status != "running"\n',
     'test_selfupdate_one_instance.py'),
    ('should-fix: …and the window starts when it runs',
     'app/selfupdate.py',
     '            if waited:\n                start, looks = clock(), 1\n',
     '            if False:\n                start, looks = clock(), 1\n',
     'test_selfupdate_one_instance.py'),
    ('F14: who asked stays while the cut-off watch of that container is open',
     'app/selfupdate.py',
     '        elif not fresh and cid and watch_reply(config, cid) is not None:\n            pass\n',
     '        elif False:\n            pass\n',
     'test_selfupdate_one_instance.py'),
    ('F14: …only for a start without a fresh marker; a fresh public ask drops it',
     'app/selfupdate.py',
     '        elif not fresh and cid and watch_reply(config, cid) is not None:\n',
     '        elif cid and watch_reply(config, cid) is not None:\n',
     'test_selfupdate_one_instance.py'),
    ('F14: …main says whether the start read a fresh marker',
     'app/main.py',
     '        config, _keep, fresh=selfupdate_restart or bool(_keep))\n',
     '        config, _keep, fresh=True)\n',
     'test_selfupdate_one_instance.py'),
    ('F14: the take-back reads who asked from the marker the new version never read, also after an hour',
     'app/single_instance.py',
     '        asked = (selfupdate.watch_reply(config, (other or {}).get("Id"))\n                 or selfupdate.marker_reply(config)) if proof else None\n',
     '        asked = selfupdate.watch_reply(\n            config, (other or {}).get("Id")) if proof else None\n',
     'test_selfupdate_one_instance.py'),
    ("F14: …only a marker written before the cut-off watch's log",
     'app/selfupdate.py',
     '    if not (-5 <= logged - ts < 3600):\n        return None\n',
     '',
     'test_selfupdate_one_instance.py'),
    ("F14: a refused take-back goes the take-back's way, privately to who asked",
     'app/main.py',
     '    _taken_back = bool(pair_msg and (pair.get("rolled_back")\n                                     or pair.get("take_back_refused")))\n',
     '    _taken_back = bool(pair_msg and pair.get("rolled_back"))\n',
     'test_selfupdate_one_instance.py'),
    ('F14: …with who asked taken from what the check found',
     'app/main.py',
     '    if pair.get("rolled_back") or pair.get("take_back_refused"):\n',
     '    if pair.get("rolled_back"):\n',
     'test_selfupdate_one_instance.py'),
    ('F14: …which the refused take-back hands over',
     'app/single_instance.py',
     '                      "noanswer": noanswer, "reply_to": reply_to,\n',
     '                      "noanswer": noanswer, "reply_to": None,\n',
     'test_selfupdate_one_instance.py'),
    ("F14: no answer to the take-back's remove is no refusal",
     'app/single_instance.py',
     '        removed, noanswer = term["base"] is False, term["base"] is not False\n',
     '        removed, noanswer = term["base"] is False, False\n',
     'test_selfupdate_one_instance.py'),
    ('F14: …and is said in its own sentence',
     'app/single_instance.py',
     '        return t("pair_take_back_noanswer" if result.get("noanswer")\n',
     '        return t("pair_take_back_refused" if result.get("noanswer")\n',
     'test_selfupdate_one_instance.py'),
    ('F14: …the no-answer sentence in every language',
     'app/lang/de.json',
     '  "pair_take_back_noanswer": ',
     '  "pair_take_back_noanswer_x": ',
     'test_selfupdate_one_instance.py'),
    ('F14: a <n> that stays up after a start with an open proof settles it',
     'app/single_instance.py',
     '            selfupdate.close_cut_off_watch(config)\n        elif up is False:\n',
     '            pass\n        elif up is False:\n',
     'test_selfupdate_one_instance.py'),
    ('F14: …not while a helper still watches it',
     'app/single_instance.py',
     '                                 me.get("Id")) and not watching(mine):\n',
     '                                 me.get("Id")):\n',
     'test_selfupdate_one_instance.py'),
    ('F14: …and only the proof it watched for',
     'app/single_instance.py',
     '        if up and selfupdate.same_container(selfupdate.cut_off_watch(config),\n                                            my_id):\n',
     '        if up:\n',
     'test_selfupdate_one_instance.py'),
    ('F14: …meanwhile the start leaves the helper log alone',
     'app/single_instance.py',
     '        result["settling"] = True\n',
     '',
     'test_selfupdate_one_instance.py'),
    ('F14: …as main reads it',
     'app/main.py',
     '                     or pair.get("settling") else\n',
     '                     or False else\n',
     'test_selfupdate_one_instance.py'),
    ('F14: after a refused take-back the proof stays for the next start',
     'app/main.py',
     '        _hcontent = ("" if pair.get("take_back_refused")\n',
     '        _hcontent = ("" if False\n',
     'test_selfupdate_one_instance.py'),
    ('F14: a stop during the take-back is heard',
     'app/single_instance.py',
     '        signal.signal(signal.SIGTERM, on_term)\n',
     '        pass\n',
     'test_selfupdate_one_instance.py'),
    ("F14: …from the remove on it waits for the take-back's end",
     'app/single_instance.py',
     '    term["late"] = True\n',
     '',
     'test_selfupdate_one_instance.py'),
    ('F14: …and then ends <n>_old',
     'app/single_instance.py',
     '        if term["came"]:\n',
     '        if False:\n',
     'test_selfupdate_one_instance.py'),
    ('F14: a stop the link refuses a second time is not followed by a kill',
     'app/update_checker.py',
     '                if runs is None or link_lost(said):\n',
     '                if runs is None:\n',
     'test_rollback_flap.py'),
    ("F14: the start a helper's rollback brought back is a self-update restart",
     'app/main.py',
     '        selfupdate_restart or rolled_back or pair.get("rolled_back"))\n',
     '        selfupdate_restart or pair.get("rolled_back"))\n',
     'test_selfupdate_one_instance.py'),
    ('F14: …and so is the start that took the version back',
     'app/main.py',
     '        selfupdate_restart or rolled_back or pair.get("rolled_back"))\n',
     '        selfupdate_restart or rolled_back)\n',
     'test_selfupdate_one_instance.py'),
    ("F14: the helper's no-answer verdict ends the watch",
     'app/selfupdate.py',
     '_WATCH_ENDS = (HELPER_KEPT_LINE, HELPER_NOT_UP_LINE, HELPER_NOANSWER_LINE,\n               "rolling back")\n',
     '_WATCH_ENDS = (HELPER_KEPT_LINE, HELPER_NOT_UP_LINE,\n               "rolling back")\n',
     'test_selfupdate_one_instance.py'),
    ('F14: …and so does a recreate that failed',
     'app/selfupdate.py',
     '_WATCH_ENDS = (HELPER_KEPT_LINE, HELPER_NOT_UP_LINE, HELPER_NOANSWER_LINE,\n               "rolling back")\n',
     '_WATCH_ENDS = (HELPER_KEPT_LINE, HELPER_NOT_UP_LINE, HELPER_NOANSWER_LINE)\n',
     'test_selfupdate_one_instance.py'),
    ('F14: a history row that cannot be written costs the row, not the message',
     'app/update_checker.py',
     '        except OSError as e:\n            print(f"Could not write the update history for {name} "\n',
     '        except KeyError as e:\n            print(f"Could not write the update history for {name} "\n',
     'test_rollback_flap.py'),
    ('F14: an ENOSPC raised by a local write names the local folder',
     'app/update_engine.py',
     '    if isinstance(e, OSError) and e.errno == errno.ENOSPC:\n',
     '    if False:\n',
     'test_disk_pressure.py'),
    ('F14: …and that sentence in every language',
     'app/lang/de.json',
     '"update_raised_local_full": ',
     '"update_raised_local_full_x": ',
     'test_disk_pressure.py'),
    ('F14: a stop that failed leaves no rebuild losses for the compose fallback',
     'app/update_checker.py',
     '                self._rebuild_losses = []\n                from container_flags import host_lost\n                lost = getattr(self, "_stop_lost", None)\n',
     '                from container_flags import host_lost\n                lost = getattr(self, "_stop_lost", None)\n',
     'test_rollback_flap.py'),
    ('F14: …nor does a rename the daemon refused',
     'app/update_checker.py',
     '                self._rebuild_losses = []\n                return False, msg\n            renamed = True\n',
     '                return False, msg\n            renamed = True\n',
     'test_rollback_flap.py'),
    ('F14: a dependent whose stop did not happen is not recreated',
     'app/update_checker.py',
     '        if not stop_ok and self._container_exists(name):\n',
     '        if False:\n',
     'test_rollback_flap.py'),
    ('F14: …and keeps a note where the host may have taken the stop',
     'app/update_checker.py',
     '                if kept:\n                    self._keep_inflight(name, src=kept_at)\n',
     '',
     'test_rollback_flap.py'),
    ('F14: …with a history row',
     'app/update_checker.py',
     '            self._save_history(name, image, False, msg)\n            return False, msg\n        # Back up by renaming',
     '            return False, msg\n        # Back up by renaming',
     'test_rollback_flap.py'),
    ('F14 review: a start reads who asked from a marker older than an hour that is tied to the cut-off watch',
     'app/main.py',
     '    _tied_reply = selfupdate.marker_reply(config)\n',
     '    _tied_reply = None\n',
     'test_selfupdate_one_instance.py'),
    ('F14 review: …and keeps them as it would from a fresh one',
     'app/main.py',
     '        config, _keep, fresh=selfupdate_restart or bool(_keep))\n',
     '        config, _keep, fresh=selfupdate_restart)\n',
     'test_selfupdate_one_instance.py'),
    ('F14 review: a take-back a stop cut short of its sentence is left for the next start',
     'app/single_instance.py',
     '            if result.get("rolled_back") or (\n                    result.get("noanswer") and term["base"] is None):\n                _left_for_next_start(config, run, now, other, result,\n                                     my_id)\n',
     '',
     'test_selfupdate_one_instance.py'),
    ('F14 review: …which says it',
     'app/single_instance.py',
     '    if note and isinstance(note.get("rolled_back"), dict):\n',
     '    if False:\n',
     'test_selfupdate_one_instance.py'),
    ("F14 review: …and <n>_old exits with <n>'s restart policy",
     'app/single_instance.py',
     '        r = run(["update", f"--restart={name}", target], timeout=20)\n',
     '        r = None\n',
     'test_selfupdate_one_instance.py'),
    ('Should-fix batch: a remove with no answer that went through: the take-back goes on',
     'app/single_instance.py',
     '        removed, noanswer = term["base"] is False, term["base"] is not False\n',
     '        removed, noanswer = False, term["base"] is not False\n',
     'test_selfupdate_one_instance.py'),
    ('Should-fix batch: …the daemon is asked once more whether <n> is there',
     'app/single_instance.py',
     '        term["base"] = _there(run, base)\n',
     '        term["base"] = True\n',
     'test_selfupdate_one_instance.py'),
    ('Should-fix batch: a stop after a remove with no answer either way leaves the sentence and the policy',
     'app/single_instance.py',
     '                    result.get("noanswer") and term["base"] is None):\n',
     '                    result.get("noanswer") and False):\n',
     'test_selfupdate_one_instance.py'),
    ('Should-fix batch, other way: …not when <n> is known to be there',
     'app/single_instance.py',
     '                    result.get("noanswer") and term["base"] is None):\n',
     '                    result.get("noanswer")):\n',
     'test_selfupdate_one_instance.py'),
    ('Should-fix batch: a rename with no answer is asked about once more',
     'app/single_instance.py',
     '        left = _there(run, mine)\n',
     '        left = None\n',
     'test_selfupdate_one_instance.py'),
    ('Should-fix batch: …one still not known stays not known',
     'app/single_instance.py',
     '        renamed = None if left is None else not left\n',
     '        renamed = False if left is None else not left\n',
     'test_selfupdate_one_instance.py'),
    ('Should-fix batch: …its note goes under both names',
     'app/single_instance.py',
     '        note["or_name"] = result.get("name")\n',
     '        pass\n',
     'test_selfupdate_one_instance.py'),
    ('Should-fix batch: …the next start reads it under the other name',
     'app/single_instance.py',
     '            data.get("name"), data.get("or_name")):\n',
     '            data.get("name"),):\n',
     'test_selfupdate_one_instance.py'),
    ('Should-fix batch: …and its own name decides the rename',
     'app/single_instance.py',
     '            result["renamed"] = mine == result.get("name")\n',
     '            pass\n',
     'test_selfupdate_one_instance.py'),
    ('Should-fix batch, other way: …not beside a <n>_old that is still there',
     'app/single_instance.py',
     '    if note and note.get("name") != mine and other and (\n            note.get("or_name") == mine):\n',
     '    if False:\n',
     'test_selfupdate_one_instance.py'),
    # Follow-up to fecf61d: the policy after a take-back a stop cut short
    # goes to my own id, which a rename does not change.
    ("Follow-up: a stop after a rename nobody could confirm gives <n>'s policy to my id, not to a name that is gone",
     'app/single_instance.py',
     '    target = my_id or now\n',
     '    target = now\n',
     'test_selfupdate_one_instance.py'),
    # Since F15 a take-back that went through gives the policy itself
    # (`_take_policy`), stop or not; the id goes there.
    ('Follow-up: …the id comes from my own inspect at the start',
     'app/single_instance.py',
     '    _take_policy(run, base if renamed else mine, other, my_id)\n',
     '    _take_policy(run, base if renamed else mine, other, None)\n',
     'test_selfupdate_one_instance.py'),
    ('Follow-up: …and the hint names both names',
     'app/single_instance.py',
     '        start_it = (f"`docker start {result.get(\'name\')}` (or "\n',
     '        start_it = (f"`docker start {now}` (or "\n',
     'test_selfupdate_one_instance.py'),
    # Should-fix over 0b449ea: after a remove with no answer no rename
    # was tried, and the hint docs/updates.md points to names <n>_old.
    ('Should-fix: after a remove with no answer the hint names <n>_old alone, not the <n> still there',
     'app/single_instance.py',
     '    start_it = f"`docker start {now}`"\n',
     '    start_it = f"`docker start {result.get(\'name\') or now}`"\n',
     'test_selfupdate_one_instance.py'),
    # F15 — delta audit over F14.
    # A: an end in the except before any `docker run` loses nothing.
    ('F15: an end in the except before any run leaves no rebuild losses',
     'app/update_checker.py',
     '            if not built:\n',
     '            if False:\n',
     'test_rollback_flap.py'),
    ('F15: …while a run that went out keeps them',
     'app/update_checker.py',
     '            built = True\n            result = self.backend.run(cmd[1:], timeout=120)\n',
     '            result = self.backend.run(cmd[1:], timeout=120)\n',
     'test_rollback_flap.py'),
    # B: a raised ENOSPC in the same words on every surface.
    ('F15: the card of a raised ENOSPC says the folder is full',
     'app/update_engine.py',
     '                               _words, u.get("source_url", ""))\n',
     '                               clip(e), u.get("source_url", ""))\n',
     'test_single_update_report.py'),
    ("F15: …and the tap's own result, with no second line beside it",
     'app/update_engine.py',
     '                    on_result(u, False, _words)\n',
     '                    on_result(u, False, clip(e))\n',
     'test_single_update_report.py'),
    ('F15: a local container is not pointed away to another host',
     'app/update_engine.py',
     '                "update_raised_full_here" if entry_host(u) == LOCAL_HOST\n',
     '                "update_raised_full_here" if False\n',
     'test_disk_pressure.py'),
    ('F15: …and that sentence in every language',
     'app/lang/de.json',
     '"update_raised_full_here": ',
     '"update_raised_full_here_x": ',
     'test_disk_pressure.py'),
    # C: the dependent's stop refusal, its other halves and its words.
    ("F15: a dependent's stop and kill with no answer keep a note",
     'app/update_checker.py',
     '            if lost is not None and (host_lost(lost)\n                                     or isinstance(lost, LinkDropped)):\n',
     '            if lost is not None and (False\n                                     or isinstance(lost, LinkDropped)):\n',
     'test_rollback_flap.py'),
    ('F15: a --rm dependent gone after a failed stop is recreated',
     'app/update_checker.py',
     '        if not stop_ok and self._container_exists(name):\n',
     '        if not stop_ok:\n',
     'test_rollback_flap.py'),
    ("F15: the dependent's stop is read right after it",
     'app/update_checker.py',
     '        if not stop_ok and self._container_exists(name):\n            from container_flags import host_lost\n',
     '        if not stop_ok and self._container_exists(name):\n            lost = getattr(self, "_stop_lost", None)\n            from container_flags import host_lost\n',
     'test_rollback_flap.py'),
    ("F15: a dependent's refused stop in the reader's language",
     'app/update_checker.py',
     '                msg = self._t("dependent_stop_failed", detail=stop_said)\n',
     '                msg = f"Couldn\'t stop container: {stop_said}"\n',
     'test_rollback_flap.py'),
    ("F15: …and its stop with no answer",
     'app/update_checker.py',
     '                msg = self._t("dependent_stop_noanswer", detail=stop_said,\n                              name=name, after=then)\n',
     '                msg = (f"Couldn\'t stop container: {stop_said} — the host "\n                       f"stopped answering, so `{name}` may be stopped or "\n                       f"still running; {then}")\n',
     'test_rollback_flap.py'),
    ("F15: …the dependent's stop sentences in every language",
     'app/lang/de.json',
     '"dependent_stop_noanswer": ',
     '"dependent_stop_noanswer_x": ',
     'test_rollback_flap.py'),
    # D: <n> watching itself, on its thread, by the helper's rule.
    ('F15: <n> watches itself on a thread of its own',
     'app/single_instance.py',
     '    threading.Thread(target=fn, name="pair-settle", daemon=True).start()\n',
     '    threading.Thread(target=fn, name="pair-settle", daemon=True)\n',
     'test_selfupdate_one_instance.py'),
    ("F15: …until its healthcheck's first verdict",
     'app/single_instance.py',
     '        wait = selfupdate.HEALTH_WAIT_MAX if h0 == "healthy" else 0\n',
     '        wait = 0\n',
     'test_selfupdate_one_instance.py'),
    ('F15: stays_up looks on while a check still starts, when asked to',
     'app/selfupdate.py',
     '            if (health == "starting" and clock() - start < verdict\n',
     '            if (False and clock() - start < verdict\n',
     'test_selfupdate_one_instance.py'),
    ('F15: only a proof of my own container makes the start watch itself',
     'app/single_instance.py',
     '    if selfupdate.same_container(selfupdate.cut_off_watch(config),\n                                 me.get("Id")) and not watching(mine):\n',
     '    if selfupdate.cut_off_watch(config) and not watching(mine):\n',
     'test_selfupdate_one_instance.py'),
    # E: the take-back, small things.
    ('F15: a stop before the take-back\'s remove ends <n>_old at once',
     'app/single_instance.py',
     '        if not term["late"]:\n            os._exit(0)\n',
     '        if False:\n            os._exit(0)\n',
     'test_selfupdate_one_instance.py'),
    ("F15: a marker written after the cut-off watch's log is not who asked",
     'app/selfupdate.py',
     '    if not (-5 <= logged - ts < 3600):\n',
     '    if not (logged - ts < 3600):\n',
     'test_selfupdate_one_instance.py'),
    ('F15: a pair check with no answer says so',
     'app/single_instance.py',
     '    return {"unknown": True}\n',
     '    return {}\n',
     'test_selfupdate_one_instance.py'),
    ('F15: …and main leaves an open proof alone then',
     'app/main.py',
     '                     or (pair.get("unknown")\n                         and selfupdate.cut_off_watch(config))\n',
     '',
     'test_selfupdate_one_instance.py'),
    ('F15: who asked is read before the watch',
     'app/single_instance.py',
     '                                      me.get("Id"), asked)\n',
     '                                      me.get("Id"), (\n                        selfupdate.watch_reply(config, other.get("Id"))\n                        or selfupdate.marker_reply(config)))\n',
     'test_selfupdate_one_instance.py'),
    ('F15: a take-back said at a later start says so',
     'app/single_instance.py',
     '        result["before"] = True\n',
     '',
     'test_selfupdate_one_instance.py'),
    ('F15: …in its own words',
     'app/single_instance.py',
     '        later = "_before" if result.get("before") else ""\n',
     '        later = ""\n',
     'test_selfupdate_one_instance.py'),
    ('F15: …the said-later take-back sentences in every language',
     'app/lang/de.json',
     '"pair_rolled_back_before": ',
     '"pair_rolled_back_before_x": ',
     'test_selfupdate_one_instance.py'),
    ('F15: the no-answer advice says how to give the policy back',
     'app/lang/de.json',
     '`docker update --restart=always {name}`.",\n  "recovery_new_not_running": ',
     '`docker update {name}`.",\n  "recovery_new_not_running": ',
     'test_selfupdate_one_instance.py'),
    ("F15: a take-back that went through gives me <n>'s restart policy",
     'app/single_instance.py',
     '    _take_policy(run, base if renamed else mine, other, my_id)\n',
     '',
     'test_selfupdate_one_instance.py'),
    ('F15: …once, not again when a stop leaves it for the next start',
     'app/single_instance.py',
     '    if not result.get("rolled_back"):\n        _take_policy(run, now, other, my_id)\n',
     '    _take_policy(run, now, other, my_id)\n',
     'test_selfupdate_one_instance.py'),
    # Review of d68d37b: a take-back whose remove is refused or gets no
    # answer, with no stop in it, leaves <n>_old running, and it gets
    # <n>'s restart policy too, by its id; with a stop in it, not.
    ("Review of d68d37b: a remove refused or not answered, no stop: <n>_old gets <n>'s restart policy",
     'app/single_instance.py',
     '            _take_policy(run, mine, other, my_id)\n',
     '            pass\n',
     'test_selfupdate_one_instance.py'),
    ('Review of d68d37b: …by its id',
     'app/single_instance.py',
     '            _take_policy(run, mine, other, my_id)\n',
     '            _take_policy(run, mine, other, None)\n',
     'test_selfupdate_one_instance.py'),
    ('Review of d68d37b, other way: …not with a stop in it',
     'app/single_instance.py',
     '        if not term["came"]:\n            # I run on as `<n>_old`',
     '        if True:\n            # I run on as `<n>_old`',
     'test_selfupdate_one_instance.py'),
    # G: the pool keeps the environment it is handed.
    ('F15: a procedure the pool runs keeps the environment it was handed',
     'scripts/suitepool.py',
     '    env = dict(kw.pop("env", None) or os.environ)\n',
     '    env = dict(os.environ)\n    kw.pop("env", None)\n',
     'test_suite_runner.py'),
    # F16 (delta audit 6 over F15). A: <n> watching itself after a
    # cut-off watch follows the helper's rule, its h0 half too.
    ('F16: the helper writes the old one\'s health before the stop after its watch line',
     'app/selfupdate.py',
     '        f"printf \'%s %s\\\\n\' {shlex.quote(HELPER_H0_LINE)} "\n        f\'"${{h0:-unknown}}"; \'\n',
     '',
     'test_selfupdate_alive.py'),
    ('F16: …and h0 is read from there',
     'app/selfupdate.py',
     '        if ln.startswith(HELPER_H0_LINE):\n',
     '        if False:\n',
     'test_selfupdate_one_instance.py'),
    ('F16: …and the h0 line is never read as the new container\'s id',
     'app/selfupdate.py',
     '    ids = [ln.strip() for ln in rest.splitlines()\n           if re.fullmatch(r"[0-9a-f]{64}", ln.strip())]\n',
     '    ids = [ln.strip() for ln in rest.splitlines()\n           if re.search(r"[0-9a-f]{64}", ln)]\n',
     'test_selfupdate_one_instance.py'),
    ('F16: <n> waits for its verdict only where the old one was healthy',
     'app/single_instance.py',
     '        wait = selfupdate.HEALTH_WAIT_MAX if h0 == "healthy" else 0\n',
     '        wait = selfupdate.HEALTH_WAIT_MAX\n',
     'test_selfupdate_one_instance.py'),
    ('F16: …and a log without h0 gets the half minute',
     'app/single_instance.py',
     '        wait = selfupdate.HEALTH_WAIT_MAX if h0 == "healthy" else 0\n',
     '        wait = selfupdate.HEALTH_WAIT_MAX if h0 in ("healthy", None) else 0\n',
     'test_selfupdate_one_instance.py'),
    # Review of 543c059: `starting` and `unknown` (no h0 from the daemon,
    # `${h0:-unknown}`) are not `healthy` either, so the helper does not
    # wait for them.
    ('F16: …and an old one still starting before the stop gets the half minute',
     'app/single_instance.py',
     '        wait = selfupdate.HEALTH_WAIT_MAX if h0 == "healthy" else 0\n',
     '        wait = selfupdate.HEALTH_WAIT_MAX if h0 in ("healthy", "starting") else 0\n',
     'test_selfupdate_one_instance.py'),
    ('F16: …and so does one the daemon gave the helper no health for',
     'app/single_instance.py',
     '        wait = selfupdate.HEALTH_WAIT_MAX if h0 == "healthy" else 0\n',
     '        wait = selfupdate.HEALTH_WAIT_MAX if h0 in ("healthy", "unknown") else 0\n',
     'test_selfupdate_one_instance.py'),
    # B: the refused advice says the stopped case, as the no-answer one.
    ('F16: the refused advice says how to start <old> and give the policy back',
     'app/lang/en.json',
     ' If `{old}` is stopped by then, a start of `{name}` may have set its restart policy to `no`: after the rename, start it with `docker start {name}` and set its policy back, e.g. `docker update --restart=always {name}`.",\n  "pair_take_back_noanswer": ',
     '",\n  "pair_take_back_noanswer": ',
     'test_selfupdate_one_instance.py'),
    ('F16: …in every language',
     'app/lang/de.json',
     '`docker update --restart=always {name}`.",\n  "pair_take_back_noanswer": ',
     '`docker update {name}`.",\n  "pair_take_back_noanswer": ',
     'test_selfupdate_one_instance.py'),
    # C: the other `docker run` of `_update_standalone` keeps the losses.
    ('F16: the recreate of a --rm container gone with its stop keeps the rebuild losses once its run went out',
     'app/update_checker.py',
     '                built = True\n                run = self.backend.run(cmd[1:], timeout=120)\n',
     '                run = self.backend.run(cmd[1:], timeout=120)\n',
     'test_rollback_flap.py'),
    # ── B1 (beta.2): the leftover card and originals an update kept ──
    ("B1: the Status page offers no docker rm for a <name>_old a kept note points to",
     'app/web_ui.py',
     "                        out.add(_rec.get(\"old_name\")\n"
     "                                or f'{_rec[\"name\"]}_old')\n",
     "                        pass\n",
     'test_leftover_kept_originals.py'),
    ("B1: …nor for one a start named beside <name> and dropped the note for",
     'app/web_ui.py',
     "                    if recovery.said_original(config, host_name,\n"
     "                                              n[:-4]) == n:\n",
     "                    if False:\n",
     'test_leftover_kept_originals.py'),
    ("B1: …nor for Docksentry's own <own>_old",
     'app/web_ui.py',
     '                    if _own and n == f"{_own}_old":\n',
     '                    if False:\n',
     'test_leftover_kept_originals.py'),
    ("B1: …only on the local host: another host's docksentry_old is a leftover",
     'app/web_ui.py',
     '                _own = _v.get("own_name") if _host == LOCAL_HOST else ""\n',
     '                _own = _v.get("own_name")\n',
     'test_leftover_kept_originals.py'),
    ("B1: …and where reading the notes raises, no command is offered",
     'app/web_ui.py',
     '            except Exception:\n                return set(found)\n',
     '            except Exception:\n                return set()\n',
     'test_leftover_kept_originals.py'),
    ("B1: the kept card names them without a command",
     'app/web_ui.py',
     '{_kept_p}</div>"""\n',
     '{_kept_p}<pre>docker rm {_e(" ".join(kept_old))}</pre></div>"""\n',
     'test_leftover_kept_originals.py'),
    ("B1: a kept <name>_old on another host is named with its host",
     'app/web_ui.py',
     '                        kept_old.append(n if _host == LOCAL_HOST\n'
     '                                        else f"{n} @{_host}")\n',
     '                        kept_old.append(n)\n',
     'test_leftover_kept_originals.py'),
    ("B1: the kept card speaks the page's language",
     'app/lang/de.json',
     '  "web_kept_old_title": "Behaltene Update-Sicherungen",\n',
     '  "web_kept_old_title": "Kept update backups",\n',
     'test_leftover_kept_originals.py'),
    ('B1: the start remembers web_old where it names it beside a running web',
     'app/recovery.py',
     '                marker = _said_both(config, host, name, old_name)\n'
     '                said = _kept_alone(',
     '                marker = True\n'
     '                said = _kept_alone(',
     'test_leftover_kept_originals.py'),
    ('B1: …where it names both from a carried note',
     'app/recovery.py',
     '                        f"{_t(\'recovery_old_beside\', name=label, old=old_name)}")\n'
     '            _said_then_clear(config, host, path, name, old_name)\n',
     '                        f"{_t(\'recovery_old_beside\', name=label, old=old_name)}")\n'
     '            clear_inflight(config, host, path)\n',
     'test_leftover_kept_originals.py'),
    ('B1: …where a rollback did not finish',
     'app/recovery.py',
     '            _said_then_clear(config, host, path, name, old_name)\n'
     '            return _t("recovery_rollback_unfinished", name=label,\n',
     '            clear_inflight(config, host, path)\n'
     '            return _t("recovery_rollback_unfinished", name=label,\n',
     'test_leftover_kept_originals.py'),
    ('B1: …where the host stopped answering mid-update (kept_both)',
     'app/recovery.py',
     '            # drops the link). Both stay; the user picks.\n'
     '            _said_then_clear(config, host, path, name, old_name)\n',
     '            # drops the link). Both stay; the user picks.\n'
     '            clear_inflight(config, host, path)\n',
     'test_leftover_kept_originals.py'),
    ('B1: …where the new container does not stay up',
     'app/recovery.py',
     '                    _said_then_clear(config, host, path, name, old_name)\n'
     '                    return _t("recovery_new_not_running", name=label,\n',
     '                    clear_inflight(config, host, path)\n'
     '                    return _t("recovery_new_not_running", name=label,\n',
     'test_leftover_kept_originals.py'),
    ("B1: what the start remembered counts only for its own host and name",
     'app/recovery.py',
     '    if not isinstance(rec, dict) or rec.get("name") != name or (\n'
     '            (rec.get("host") or "local") != (host or "local")):\n',
     '    if not isinstance(rec, dict):\n',
     'test_leftover_kept_originals.py'),
    ('B1: an update of web that ends with web running forgets it',
     'app/update_checker.py',
     '                return\n'
     '            drop_said(self.config, host, name)\n',
     '                return\n'
     '            pass\n',
     'test_leftover_kept_originals.py'),
    ("B1: a host's journal the start left for the next start holds its <name>_old too",
     'app/web_ui.py',
     '                    _notes.append(_journal)\n',
     '                    pass\n',
     'test_leftover_kept_originals.py'),
    ("B1: …but not another host's note in the local journal",
     'app/web_ui.py',
     '                        # the local journal (`_hand_on_legacy_note`).\n'
     '                        continue\n',
     '                        # the local journal (`_hand_on_legacy_note`).\n'
     '                        pass\n',
     'test_leftover_kept_originals.py'),
    ("B1: a note whose update sent no rename leaves <name>_old a leftover",
     'app/web_ui.py',
     '                            _rec.get("rename_sent") is not False):\n',
     '                            True):\n',
     'test_leftover_kept_originals.py'),
    ("B1: an update that did not rename <name> keeps what the start remembered while <name>_old is there",
     'app/update_checker.py',
     '        self._drop_kept(name, old_name=old_name)\n',
     '        self._drop_kept(name)\n',
     'test_leftover_kept_originals.py'),
    ("B1: …also where the host does not say whether <name>_old is there",
     'app/update_checker.py',
     '                    and self._probe_id(old_name) != ""):\n',
     '                    and self._probe_id(old_name) not in ("", None)):\n',
     'test_leftover_kept_originals.py'),
    ("B1: …and forgets it once the host says <name>_old is gone",
     'app/update_checker.py',
     '                    and self._probe_id(old_name) != ""):\n',
     '                    and True):\n',
     'test_leftover_kept_originals.py'),
    ("B1: …and asks the host nothing where nothing is remembered",
     'app/update_checker.py',
     '            if (old_name and said_original(self.config, host, name)\n',
     '            if (old_name\n',
     'test_leftover_kept_originals.py'),
    # ── B2 (beta.2): /restart with a host and no container ──
    ("B2: Discord's /restart with a host and no container does not restart Docksentry",
     'app/discord_bot.py',
     '            if not (opts.get("host") or "").strip():\n',
     '            if True:\n',
     'test_restart_host_alone.py'),
    ('B2: …a host option of blanks is no host, the bare /restart',
     'app/discord_bot.py',
     '            if not (opts.get("host") or "").strip():\n',
     '            if not (opts.get("host") or ""):\n',
     'test_restart_host_alone.py'),
    ('B2: …it asks which container',
     'app/discord_bot.py',
     '            return aim.error or self.t("restart_host_needs_container")\n',
     '            return aim.error or self.t("chan_usage_container", command=action)\n',
     'test_restart_host_alone.py'),
    ('B2: …and an unknown host is named before the question',
     'app/discord_bot.py',
     '            return aim.error or self.t("restart_host_needs_container")\n',
     '            return self.t("restart_host_needs_container")\n',
     'test_restart_host_alone.py'),
    ("B2: a blank container with no host keeps the usage line",
     'app/discord_bot.py',
     '        if not arg and action == "restart" and (opts.get("host") or "").strip():\n',
     '        if not arg and action == "restart":\n',
     'test_discord_dispatch_matrix.py'),
    ("B2: Telegram's /restart @host with no name asks the same",
     'app/telegram_bot.py',
     '        if action == "restart" and raw_arg and not arg:\n',
     '        if False:\n',
     'test_restart_host_alone.py'),
    ("B2: the question speaks the chat's language",
     'app/lang/de.json',
     '  "restart_host_needs_container": "❓ Welcher Container? Nenn ihn zusammen mit dem Host. Nur ein `/restart` ganz ohne Host startet Docksentry selbst neu.",\n',
     '  "restart_host_needs_container": "❓ Which container? Name one along with the host. Only a bare `/restart`, with no host, restarts Docksentry itself.",\n',
     'test_restart_host_alone.py'),
    # ── B17 (beta.2): the container that carries the connection to its host ──
    ('B17: an update never stops the container that carries the connection to its host',
     'app/update_checker.py',
     '        words = self.endpoint_words(name, image, strict=True)\n        if words:\n',
     '        words = self.endpoint_words(name, image, strict=True)\n        if False:\n',
     'test_endpoint_guard.py'),
    ('B17: …the scan reports it with the line that says why and how',
     'app/update_checker.py',
     '                u["endpoint_guard"] = words\n',
     '                pass\n',
     'test_endpoint_guard.py'),
    ('B17: …a netns dependent that carries it is not recreated',
     'app/update_checker.py',
     '        msg = self.endpoint_refusal(name, "recreate")\n        if msg:\n',
     '        msg = self.endpoint_refusal(name, "recreate")\n        if False:\n',
     'test_endpoint_guard.py'),
    ('B17: …nor restarted as a group member',
     'app/update_engine.py',
     '                    if said:\n',
     '                    if False:\n',
     'test_endpoint_guard.py'),
    ('B17: …/stop and /restart refuse it before anyone is asked',
     'app/lifecycle.py',
     '            if kind is not None:\n',
     '            if False:\n',
     'test_endpoint_guard.py'),
    ('B17: …the unattended pass never applies it',
     'app/auto_select.py',
     '        if u.get("endpoint_guard"):\n            return False\n',
     '        if False:\n            return False\n',
     'test_endpoint_guard.py'),
    ('B17: …the Telegram offer carries the line under it',
     'app/telegram_bot.py',
     '                names[-1] += f"\\n  {u[\'endpoint_guard\']}"\n',
     '                pass\n',
     'test_endpoint_guard.py'),
    ('B17: …and offers no update button for it',
     'app/telegram_bot.py',
     '            if u.get("endpoint_guard"):\n                continue\n',
     '            if False:\n                continue\n',
     'test_endpoint_guard.py'),
    ("B17: …the other channels' update list carries the line",
     'app/notify_text.py',
     '            lines.append(f"  {u[\'endpoint_guard\']}")\n',
     '            pass\n',
     'test_endpoint_guard.py'),
    ('B17: …the Discord embed too',
     'app/notifiers/discord.py',
     '            guard_line = (f"\\n{u[\'endpoint_guard\']}"\n',
     '            guard_line = ("" and f"\\n{u[\'endpoint_guard\']}"\n',
     'test_endpoint_guard.py'),
    ("B17: …and Matrix's list",
     'app/notifiers/matrix.py',
     '                      + (f"<br>{_esc(u[\'endpoint_guard\'])}"\n',
     '                      + ("" and f"<br>{_esc(u[\'endpoint_guard\'])}"\n',
     'test_endpoint_guard.py'),
    ('B17: …the refusal names the compose command for the host',
     'app/endpoint_guard.py',
     '    return f"{cd}{base} pull {q(svc)} && {base} up -d {q(svc)}"\n',
     '    return ""\n',
     'test_endpoint_guard.py'),
    ("B17: …and speaks the chat's language",
     'app/lang/de.json',
     '  "endpoint_guard_update": "🔌 `{name}` trägt Docksentrys Verbindung zu seinem Docker-Host.',
     '  "endpoint_guard_update": "🔌 `{name}` carries Docksentry\'s connection to its Docker host.',
     'test_endpoint_guard.py'),
    ('B17: only tcp:// endpoints can be carried by a container',
     'app/endpoint_guard.py',
     '    if not e.lower().startswith("tcp://"):\n        return None\n',
     '    if False:\n        return None\n',
     'test_endpoint_guard.py'),
    ("B17: a port published on every address is the endpoint's",
     'app/endpoint_guard.py',
     '        return any(hp == str(port) and (hip in _WILDCARD or hip in addrs)\n',
     '        return any(hp == str(port) and (hip in addrs)\n',
     'test_endpoint_guard.py'),
    ("B17: …and only on the endpoint's port",
     'app/endpoint_guard.py',
     '        return any(hp == str(port) and (hip in _WILDCARD or hip in addrs)\n',
     '        return any((hip in _WILDCARD or hip in addrs)\n',
     'test_endpoint_guard.py'),
    ("B17: a remote container that IS the endpoint's address carries it",
     'app/endpoint_guard.py',
     '        found = [c for c in others if by_port(c) or by_address(c)]\n',
     '        found = [c for c in others if by_port(c)]\n',
     'test_endpoint_guard.py'),
    ('B17: locally, only a name on a network we share counts',
     'app/endpoint_guard.py',
     '        shared = [k for k in nets if not own_nets or k in own_nets]\n',
     '        shared = list(nets)\n',
     'test_endpoint_guard.py'),
    ('B17: locally, a network alias counts',
     'app/endpoint_guard.py',
     '            if host in (n.get("Aliases") or []) or host in (n.get("DNSNames") or []):\n',
     '            if False:\n',
     'test_endpoint_guard.py'),
    ('B17: we are never our own door',
     'app/endpoint_guard.py',
     '    others = [c for c in containers if c is not own]\n',
     '    others = list(containers)\n',
     'test_endpoint_guard.py'),
    ('B17: one listing per host and minute',
     'app/endpoint_guard.py',
     '    if seen and seen[1] == ep and now - seen[0] < TTL_SECONDS:\n',
     '    if False:\n',
     'test_endpoint_guard.py'),
    # B17 should-fix batch 1: a slow lookup is a refusal, a netns member
    # carries too, the refusals speak the chat's language.
    ('B17 fix: a lookup that timed out twice is a refusal where something would be stopped',
     'app/update_checker.py',
     '        return None, True\n',
     '        return None, False\n',
     'test_endpoint_guard.py'),
    ('B17 fix: …the lookup is tried a second time first',
     'app/update_checker.py',
     '        for _ in range(2 if strict else 1):\n            try:\n                return self._endpoint_carrier(name), False\n',
     '        for _ in range(1 if strict else 1):\n            try:\n                return self._endpoint_carrier(name), False\n',
     'test_endpoint_guard.py'),
    ('B17 fix: …the update itself asks strictly',
     'app/update_checker.py',
     '        words = self.endpoint_words(name, image, strict=True)\n',
     '        words = self.endpoint_words(name, image)\n',
     'test_endpoint_guard.py'),
    ('B17 fix: …/stop and /restart say the lookup was unsure',
     'app/lifecycle.py',
     '            if kind == "unsure":\n',
     '            if False:\n',
     'test_endpoint_guard.py'),
    ('B17 fix: a container in a carrier\'s network namespace carries it too',
     'app/endpoint_guard.py',
     '            if via is not None:\n',
     '            if False and via is not None:\n',
     'test_endpoint_guard.py'),
    ('B17 fix: the refusal of /stop and /restart names the action in the chat\'s language',
     'app/lifecycle.py',
     '                return Reply(f"endpoint_guard_{action}", {"name": name},\n',
     '                return Reply("endpoint_guard_stop", {"name": name},\n',
     'test_endpoint_guard.py'),
    ('B17 fix: …and the unsure sentence speaks the chat\'s language',
     'app/lang/de.json',
     '  "endpoint_guard_unsure": "🔌 `{name}` zurückgehalten',
     '  "endpoint_guard_unsure": "🔌 `{name}` held back',
     'test_endpoint_guard.py'),
    ('B17 fix: a member of the head\'s network is not told it carries the connection',
     'app/update_checker.py',
     '        head = endpoint_guard.head_of(c)\n        if head:\n',
     '        head = endpoint_guard.head_of(c)\n        if False:\n',
     'test_endpoint_guard.py'),
    ('B17 fix: /stop of a member names the head it shares its network with',
     'app/lifecycle.py',
     '            if head:\n                return Reply("endpoint_guard_member",\n',
     '            if False:\n                return Reply("endpoint_guard_member",\n',
     'test_endpoint_guard.py'),
    # B18 should-fix batch 1: the last English update details, and a
    # force-kill flag that belongs to the thread that stopped.
    ('B18 fix: a host that did not answer says so in the instance language',
     'app/update_engine.py',
     '            why = say("upd_host_not_tried", detail=human(dead_hosts[h], say))\n',
     '            why = f"Not tried: the host did not answer ({human(dead_hosts[h])})"\n',
     'test_batch_host_routing.py'),
    ('B18 fix: …and so does the timeout inside it',
     'app/update_engine.py',
     'detail=human(dead_hosts[h], say))\n',
     'detail=human(dead_hosts[h]))\n',
     'test_batch_host_routing.py'),
    ('B18 fix: a failing health probe with no output says so in the instance language',
     'app/update_checker.py',
     '                    out.append(self._t("upd_health_noout", code=code))\n',
     '                    out.append(f"exit {code} (no output)")\n',
     'test_health_output.py'),
    ('B18 fix: the force-kill flag is the stopping thread\'s own',
     'app/update_checker.py',
     '                                             threading.local())\n',
     '                                             types.SimpleNamespace())\n',
     'test_hardkill_report.py'),
    # B19 should-fix batch 1: the held failure line is said once, in the
    # right form, and not held across another host's check.
    ('B19 fix: a failure said before the next step is not held for the closing message as well',
     'app/live_status.py',
     '            fresh = self.unsaid + self.live.new_failures(raw)\n            self.unsaid = []\n',
     '            fresh = self.unsaid + self.live.new_failures(raw)\n',
     'test_live_status.py'),
    ('B19 fix: a closing that could not settle forgets the held lines',
     'app/live_status.py',
     '        else:\n            self.unsaid = []\n            self.say(head',
     '        else:\n            self.say(head',
     'test_live_status.py'),
    ('B19 fix: the carried line stands on a line of its own',
     'app/live_status.py',
     '        return "\\n" + "\\n".join(lines) if lines else ""\n',
     '        return "".join(lines) if lines else ""\n',
     'test_live_status.py'),
    ('B19 fix: the held lines are handed over once',
     'app/live_status.py',
     '        lines, self.unsaid = self.unsaid, []\n        # Under a heading',
     '        lines = list(self.unsaid)\n        # Under a heading',
     'test_live_status.py'),
    ('B19 fix: the carried line does not name the host its heading names',
     'app/live_status.py',
     '        lines = [strip_host(x, self.host) for x in lines]\n',
     '        lines = list(lines)\n',
     'test_live_status.py'),
    ('B19 fix: release says the held lines',
     'app/live_status.py',
     '            for line in lines:\n                self.alert(line)\n        except',
     '            for line in []:\n                self.alert(line)\n        except',
     'test_live_status.py'),
    ('B19 fix: a host of a pass that another follows does not hold its failure for the closing line',
     'app/telegram_bot.py',
     '                    if _more is not None and _more():\n',
     '                    if False:\n',
     'test_queue_progress.py'),
    ('B19 fix: the walk tells the pass whether another host follows',
     'app/scheduler.py',
     '                        goes_on(more)\n',
     '                        goes_on(lambda: False)\n',
     'test_queue_progress.py'),
    ('B17: a host that does not answer decides nothing',
     'app/endpoint_guard.py',
     '    r = backend.run(["ps", "--format", "{{.Names}}"], timeout=15)\n    if getattr(r, "returncode", 1) != 0:\n        return None\n',
     '    r = backend.run(["ps", "--format", "{{.Names}}"], timeout=15)\n    if getattr(r, "returncode", 1) != 0:\n        return {}\n',
     'test_endpoint_guard.py'),
    ('B17: a setup without a tcp:// endpoint asks the daemon nothing more',
     'app/update_checker.py',
     '                                            own_id=self._own_container_id)\n',
     '                                            own_id=self._own_container_id())\n',
     'test_telegram_callback_matrix.py'),
    ('B17: a day-old note on a dead host says a hand is needed, not the next start',
     'app/recovery.py',
     '        # said it at every start, for good (srv30, 06.12.2026).\n        if age > INFLIGHT_TRUST_SECONDS:\n            return _t("recovery_host_unreachable_old", name=label)\n',
     '        # said it at every start, for good (srv30, 06.12.2026).\n        if False:\n            return _t("recovery_host_unreachable_old", name=label)\n',
     'test_endpoint_guard.py'),
    # B17 review: a container gone between ps and inspect, the host's
    # compose command with its files and project, and the restart's look
    # promised only if the host answers by then.
    ('B17 review: a container gone between the ps and the inspect does not hide the carrier',
     'app/endpoint_guard.py',
     '        if getattr(r, "returncode", 1) != 0 and not page:\n',
     '        if getattr(r, "returncode", 1) != 0:\n',
     'test_endpoint_guard.py'),
    ('B17 review: …while an inspect with nothing in it still decides nothing',
     'app/endpoint_guard.py',
     '        if getattr(r, "returncode", 1) != 0 and not page:\n',
     '        if False:\n',
     'test_endpoint_guard.py'),
    ("B17 review: the host's command names every compose file",
     'app/endpoint_guard.py',
     '    base = " ".join([f"{cli} compose"] + [f"-f {q(f)}" for f in files]\n',
     '    base = " ".join([f"{cli} compose"]\n',
     'test_endpoint_guard.py'),
    ('B17 review: …and the project',
     'app/endpoint_guard.py',
     '                    + [f"-p {q(project)}"])\n',
     '                    + [])\n',
     'test_endpoint_guard.py'),
    ('B17 review: …quoted for a shell',
     'app/endpoint_guard.py',
     '    q = shlex.quote\n',
     '    q = str\n',
     'test_endpoint_guard.py'),
    ("B17 review: the kept note's sentence promises the restart's look only if the host answers (en)",
     'app/lang/en.json',
     '  "dependent_rename_noanswer_kept": "a restart of Docksentry within a day looks again if the host answers by then, after that it needs a look by hand",\n',
     '  "dependent_rename_noanswer_kept": "a restart of Docksentry within a day looks again, after that it needs a look by hand",\n',
     'test_endpoint_guard.py'),
    ('B17 review: …and in German',
     'app/lang/de.json',
     '  "dependent_rename_noanswer_kept": "ein Neustart von Docksentry innerhalb eines Tages schaut noch einmal nach, wenn der Host bis dahin antwortet, danach braucht es einen Blick von Hand",\n',
     '  "dependent_rename_noanswer_kept": "ein Neustart von Docksentry innerhalb eines Tages schaut noch einmal nach, danach braucht es einen Blick von Hand",\n',
     'test_endpoint_guard.py'),
    ("B17 review: an unanswered rename promises the restart's look only if the host answers",
     'app/update_checker.py',
     '        later = self._t("dependent_rename_noanswer_kept")\n        got = self._probe_id(name)\n',
     '        later = "a restart of Docksentry within a day looks again, after that it needs a look by hand"\n        got = self._probe_id(name)\n',
     'test_rollback_flap.py'),
    ('B17 review: …a rollback the host stopped answering in, too',
     'app/update_checker.py',
     '        words = dict(name=name, old=old_name,\n                     later=self._t("dependent_rename_noanswer_kept"))\n',
     '        words = dict(name=name, old=old_name,\n                     later="a restart of Docksentry within a day looks again, after that it needs a look by hand")\n',
     'test_rollback_flap.py'),
    ('B17 review: …a dependent whose rollback could not tell',
     'app/lang/en.json',
     'it needs a hand, and a restart of Docksentry within a day looks again if the host answers by then"',
     'it needs a hand, and a restart of Docksentry within a day looks again"',
     'test_rollback_flap.py'),
    ('B17 review: …a stop the host stopped answering in',
     'app/update_checker.py',
     '                        "dependent_stop_noanswer", detail=stop_detail,\n                        name=name,\n                        after=self._t("dependent_rename_noanswer_kept"))\n',
     '                        "dependent_stop_noanswer", detail=stop_detail,\n                        name=name,\n                        after="a restart of Docksentry within a day looks again, after that it needs a look by hand")\n',
     'test_rollback_flap.py'),
    ('B17 review: …the host gone right after the stop',
     'app/update_checker.py',
     '                msg = self._t("upd_err_after_stop", err=clip(e), name=name,\n                              later=self._t("dependent_rename_noanswer_kept"))\n',
     '                msg = self._t("upd_err_after_stop", err=clip(e), name=name,\n                              later="a restart of Docksentry within a day looks again, after that it needs a look by hand")\n',
     'test_dead_host_everywhere.py'),
    ('B17 review: …the host gone after the rename',
     'app/lang/en.json',
     'within a day looks again if the host answers by then, after that it needs renaming back by hand',
     'within a day looks again, after that it needs renaming back by hand',
     'test_dead_host_everywhere.py'),
    ('B17 review: …the host gone without saying whether the rename went through',
     'app/update_checker.py',
     '                        "upd_err_left_unknown", name=name, left=left,\n                        later=self._t("dependent_rename_noanswer_kept"))\n',
     '                        "upd_err_left_unknown", name=name, left=left,\n                        later="a restart of Docksentry within a day looks again, after that it needs a look by hand")\n',
     'test_rollback_flap.py'),
    ('B17 review: …the rename that did not go through',
     'app/update_checker.py',
     '                              older=older,\n                              later=self._t("dependent_rename_noanswer_kept"))\n',
     '                              older=older,\n                              later="a restart of Docksentry within a day looks again, after that it needs a look by hand")\n',
     'test_rollback_flap.py'),
    # ── B18 (beta.2): update details in the instance's language; -t; no CLI flag notice ──
    ("B18: an update whose stop the daemon refused says so in the instance's language",
     'app/update_checker.py',
     '                return False, self._t("dependent_stop_failed",\n                                      detail=stop_detail)\n',
     '                return False, f"Couldn\'t stop container: {stop_detail}"\n',
     'test_update_detail_language.py'),
    ('B18: …and one whose stop got no answer (06.12.2026)',
     'app/update_checker.py',
     '                    return False, self._t(\n                        "dependent_stop_noanswer", detail=stop_detail,\n                        name=name,\n                        after=self._t("dependent_rename_noanswer_kept"))\n',
     '                    return False, (\n                        f"Couldn\'t stop container: {stop_detail} — the "\n                        f"host stopped answering, so `{name}` may be "\n                        f"stopped or still running; a restart of "\n                        f"Docksentry within a day looks again if the host "\n                        f"answers by then, after that it needs a look by "\n                        f"hand")\n',
     'test_update_detail_language.py'),
    ("B18: …the stop's own words are translated: no answer",
     'app/update_checker.py',
     '                    return False, self._t("upd_stop_noanswer",\n                                          detail=clip(said)[:200])\n',
     '                    return False, (f"the stop got no answer: "\n                                   f"{clip(said)[:200]}")\n',
     'test_update_detail_language.py'),
    ('B18: …and stop and kill both refused',
     'app/update_checker.py',
     '            return False, self._t("upd_stop_kill_failed", detail=said)\n',
     '            return False, f"stop+kill both failed: {said}"\n',
     'test_update_detail_language.py'),
    ("B18: a pull that failed is said in the instance's language",
     'app/update_checker.py',
     '            msg = self._t("upd_pull_failed", err=clip(result.stderr))\n',
     '            msg = f"Pull failed: {clip(result.stderr)}"\n',
     'test_update_detail_language.py'),
    ('B18: …a recreate the daemon refused',
     'app/update_checker.py',
     '                msg = self._t("upd_recreate_failed", err=clip(result.stderr))\n',
     '                msg = f"Recreate failed: {clip(result.stderr)}"\n',
     'test_update_detail_language.py'),
    ('B18: …a failed health check',
     'app/update_checker.py',
     '                    msg = self._t("upd_health_failed",\n                                  state=self._state_note(state, health),\n                                  undo=undo)\n',
     '                    msg = (f"Health check failed "\n                           f"({self._state_note(state, health)}){undo}")\n',
     'test_update_detail_language.py'),
    ('B18: …a crash-restart loop',
     'app/update_checker.py',
     '                    msg = self._t("upd_crashloop",\n                                  state=self._state_note(state, health),\n                                  undo=undo)\n',
     '                    msg = (f"Update produced a crash-restart loop "\n                           f"({self._state_note(state, health)}){undo}")\n',
     'test_update_detail_language.py'),
    ('B18: …a rename the daemon refused',
     'app/update_checker.py',
     '                msg = self._t("upd_backup_failed", err=err,\n                              words=self._unrenamed_words(\n                                  name, old_name, image, ran, orig_id))\n',
     '                msg = (f"Couldn\'t back up the container before recreating: "\n                       f"{err}{self._unrenamed_words(name, old_name, image, ran, orig_id)}")\n',
     'test_update_detail_language.py'),
    ('B18: …and what was done about it',
     'app/update_checker.py',
     '        return self._t("upd_unrenamed_runs", name=name)\n',
     '        return f" — `{name}` was not renamed and runs again"\n',
     'test_update_detail_language.py'),
    ('B18: "rolled back" in the instance\'s language',
     'app/update_checker.py',
     '        if back:\n            return self._t("upd_rb_done")\n',
     '        if back:\n            return " — rolled back"\n',
     'test_update_detail_language.py'),
    ('B18: …and "rolled back, but it did not start again"',
     'app/update_checker.py',
     '            return self._t("upd_rb_not_started", **words)\n',
     '            return (f" — rolled back, but `{name}` did not start again; "\n                    f"it needs a hand")\n',
     'test_update_detail_language.py'),
    ("B18: the refusal of Docksentry's own container is in the instance's language",
     'app/update_checker.py',
     '            msg = self._t("upd_refused_self")\n',
     '            msg = "Refused: this is the running Docksentry container — use /selfupdate (or set AUTO_SELFUPDATE=true)"\n',
     'test_update_detail_language.py'),
    ('B18: …and of a monitor-only one',
     'app/update_checker.py',
     '                msg = self._t("upd_refused_monitor")\n',
     '                msg = "Refused: this container is monitor-only"\n',
     'test_update_detail_language.py'),
    ('B18: a force-kill is noted in every language, not found by an English word',
     'app/update_checker.py',
     '            if stop_forced:\n',
     '            if "force-killed" in (stop_detail or ""):\n',
     'test_update_detail_language.py'),
    ('B18: …the stop says it was a force-kill',
     'app/update_checker.py',
     '            self._stop_forced = True\n',
     '            pass\n',
     'test_update_detail_language.py'),
    ("B18: the renderer's skipped line is in the instance's language",
     'app/result_render.py',
     '        return "⏭ " + t("res_skipped", name=name, group=r.param("group"))\n',
     '        return (f"⏭ {name}: skipped (group `{r.param(\'group\')}` "\n                f"aborted earlier)")\n',
     'test_update_detail_language.py'),
    ('B18: …the held major',
     'app/result_render.py',
     '        return "⏸ " + t("res_major_held", name=name, old=r.param("old"),\n                        new=r.param("new"))\n',
     '        return (f"⏸ {name}: major bump {r.param(\'old\')} → "\n                f"{r.param(\'new\')} — confirmation required")\n',
     'test_update_detail_language.py'),
    ('B18: …the host no longer managed',
     'app/result_render.py',
     '        return "❌ " + t("res_host_gone", name=name, host=r.param("host"))\n',
     '        return (f"❌ {name}: host `{r.param(\'host\')}` is not managed any "\n                f"more — skipped rather than acting on the wrong machine")\n',
     'test_update_detail_language.py'),
    ('B18: …the head rollback note',
     'app/result_render.py',
     '            return "🔁 " + t("res_head_rollback", names=r.text)\n',
     '            return "🔁 head rollback — dependents kicked: " + r.text\n',
     'test_update_detail_language.py'),
    ("B18: the dependents line under a group update is in the instance's language",
     'app/update_engine.py',
     '            lines = ["❌ " + t("eng_deps_failed", head=head, n=len(failed))]\n',
     '            lines = [f"❌ `{head_name}` dependents: {len(failed)} FAILED"]\n',
     'test_update_detail_language.py'),
    ('B18: …and when they all came back',
     'app/update_engine.py',
     '        return "🔁 " + t("eng_deps_recreated" if recreated\n                         else "eng_deps_restarted", head=head, names=ok_str)\n',
     '        verb = "recreated/restarted" if recreated else "restarted"\n        return f"🔁 `{head_name}` dependents {verb}: {ok_str}"\n',
     'test_update_detail_language.py'),
    ('B18: the weekly report counts "rolled back" in every language',
     'app/weekly_report.py',
     '    said = _rolled_back()\n',
     '    said = _ROLLED_BACK\n',
     'test_update_detail_language.py'),
    ('B18: …and not "rolled back, but …" in a language whose "but" has no comma',
     'app/weekly_report.py',
     '    other = "|".join(re.escape(w) + r"(?!\\S)" for w in sorted(said))\n',
     '    other = "|".join(re.escape(w) + r"(?!,)" for w in sorted(said))\n',
     'test_update_detail_language.py'),
    ('B18: docker stop is passed -t',
     'app/container_backend.py',
     '        args = ["stop"]\n        if time is not None:\n            args += ["-t", str(time)]\n',
     '        args = ["stop"]\n        if time is not None:\n            args += ["--time", str(time)]\n',
     'test_update_detail_language.py'),
    ('B18: …docker restart too',
     'app/container_backend.py',
     '        args = ["restart"]\n        if time is not None:\n            args += ["-t", str(time)]\n',
     '        args = ["restart"]\n        if time is not None:\n            args += ["--time", str(time)]\n',
     'test_update_detail_language.py'),
    ('B18: …/restart',
     'app/lifecycle.py',
     '(["restart", "-t", "30", name], 120,\n',
     '(["restart", "--time", "30", name], 120,\n',
     'test_update_detail_language.py'),
    ("B18: …the single-instance check's stop",
     'app/single_instance.py',
     '        r = run(["stop", "-t", str(wait), old], timeout=wait + 30)\n',
     '        r = run(["stop", "--time", str(wait), old], timeout=wait + 30)\n',
     'test_update_detail_language.py'),
    ("B18: the CLI's flag deprecation line never reaches a stop's message",
     'app/update_checker.py',
     '            said = cli_said(r.stderr, getattr(r, "stdout", ""))\n            if link_lost(said):\n',
     '            said = f"{r.stderr or \'\'}\\n{getattr(r, \'stdout\', \'\') or \'\'}"\n            if link_lost(said):\n',
     'test_update_detail_language.py'),
    ('B18: …nor the stop sent again after the look',
     'app/update_checker.py',
     '                    said = cli_said(r.stderr, getattr(r, "stdout", ""))\n                if runs is None or link_lost(said):\n',
     '                    said = (f"{r.stderr or \'\'}\\n"\n                            f"{getattr(r, \'stdout\', \'\') or \'\'}")\n                if runs is None or link_lost(said):\n',
     'test_update_detail_language.py'),
    ("B18: …nor a kill's",
     'app/update_checker.py',
     '            full = cli_said(kill.stderr, getattr(kill, "stdout", ""))\n',
     '            full = f"{kill.stderr or \'\'}\\n{getattr(kill, \'stdout\', \'\') or \'\'}"\n',
     'test_update_detail_language.py'),
    ("B18: …and cli_said drops only the CLI's own deprecation lines",
     'app/errfmt.py',
     '    r"^Flag --\\S+ has been deprecated\\b.*$\\n?", __import__("re").M)\n',
     '    r"^Flag --\\S+ was deprecated\\b.*$\\n?", __import__("re").M)\n',
     'test_update_detail_language.py'),
    # B19: the last or only step's failure line rides on the closing
    # message instead of a message of its own (test_live_status.py).
    ("B19: a failure on the batch's last step is not said in a message of its own",
     'app/live_status.py',
     '            if running is None and not waiting:\n',
     '            if False:\n',
     'test_live_status.py'),
    ("B19: …the closing message carries it, so the push preview names the container",
     'app/live_status.py',
     '            self.say(summary + self.carried())\n',
     '            self.say(summary)\n',
     'test_live_status.py'),
    ("B19: …and a step that does come after it says it first, before its container runs",
     'app/live_status.py',
     '            fresh = self.unsaid + self.live.new_failures(raw)\n',
     '            fresh = self.live.new_failures(raw)\n',
     'test_live_status.py'),
    ("B19: …on the scheduled batch's closing line too",
     'app/telegram_bot.py',
     '                    self.announce(_head, detail=status.carried())\n',
     '                    self.announce(_head)\n',
     'test_queue_progress.py'),
    ("B19: …on one host of several, under its heading",
     'app/telegram_bot.py',
     '                        self.announce(_tg, detail=status.carried(),\n'
     '                                      others=_head)\n',
     '                        self.announce(_tg, others=_head)\n',
     'test_result_lines.py'),
    ("B19: …and on the pass over several hosts",
     'app/telegram_bot.py',
     '            self.announce(_head, detail=status.carried(), others=False)\n',
     '            self.announce(_head, others=False)\n',
     'test_queue_progress.py'),
    # B16: a crash/restart alert's log tail ends at the death, not at the
    # restart (test_death_logs.py; the live twin needs a daemon).
    ("B16: a crash/restart alert reads the log tail cut at the container's death",
     'app/monitor.py',
     '                    tail, bounded = self.checker._tail_logs_before_death(\n                        name, lines=10)\n',
     '                    tail, bounded = (\n                        self.checker._tail_logs(name, lines=10), True)\n',
     'test_death_logs.py'),
    ('B16: …and says so when it could not be cut',
     'app/monitor.py',
     '                         if (kind == "crash_restart"\n                             or detail.get("restarted")) and not bounded\n',
     '                         if False\n',
     'test_death_logs.py'),
    ('B16: …a health flip is no death and keeps the plain tail',
     'app/monitor.py',
     '                if kind == "unhealthy":\n                    tail = self.checker._tail_logs(name, lines=10)\n',
     '                if False:\n                    tail = self.checker._tail_logs(name, lines=10)\n',
     'test_death_logs.py'),
    ('B16: …the mass-death file warns for a tail it could not cut',
     'app/monitor.py',
     '                if (kind == "crash_restart"\n                        or detail.get("restarted")) and not bounded:\n                    out.append(',
     '                if False:\n                    out.append(',
     'test_death_logs.py'),
    ('B16: the cut is asked for when the death time is known',
     'app/update_checker.py',
     '        if until:\n            text = self._tail_logs(',
     '        if False:\n            text = self._tail_logs(',
     'test_death_logs.py'),
    ('B16: …and handed on to the logs call',
     'app/update_checker.py',
     '            r = self.backend.logs(name, tail=k, timeout=10, until=until)\n',
     '            r = self.backend.logs(name, tail=k, timeout=10)\n',
     'test_death_logs.py'),
    ('B16: …a backend that refuses --until falls back to the plain tail',
     'app/update_checker.py',
     '            if text is not None:\n                return text, True\n',
     '            if True:\n                return text, True\n',
     'test_death_logs.py'),
    ('B16: the cut reads a bounded window, not the whole log up to the death',
     'app/update_checker.py',
     '            r = self.backend.logs(name, tail=k, timeout=10, until=until)\n',
     '            r = self.backend.logs(name, timeout=10, until=until)\n',
     'test_death_logs.py'),
    ('B16: …the window grows when the restarted run is longer than it',
     'app/update_checker.py',
     '            k = min(k * 10, self._CUT_WINDOW_CAP)\n',
     '            return None\n',
     'test_death_logs.py'),
    ('B16: …and stops at the cap',
     'app/update_checker.py',
     '    _CUT_WINDOW_CAP = 100000\n',
     '    _CUT_WINDOW_CAP = 100000000\n',
     'test_death_logs.py'),
    ('B16: …a window that held the whole log is the answer, even when empty',
     'app/update_checker.py',
     '                    len((whole.stdout or "").splitlines()) < k:\n',
     '                    len((whole.stdout or "").splitlines()) > k:\n',
     'test_death_logs.py'),
    ('B16: a log byte that is not UTF-8 is replaced when the log is read',
     'app/container_backend.py',
     '        return self.run(args, timeout=timeout, merge_stderr=True,\n                        errors="replace")\n',
     '        return self.run(args, timeout=timeout, merge_stderr=True)\n',
     'test_death_logs.py'),
    ('B16: the detector marks an oom that came with a restart',
     'app/monitor.py',
     '                                                 "restarted": True}))\n',
     '                                                 }))\n',
     'test_death_logs.py'),
    ('B16: …and keeps the last lines in Python',
     'app/update_checker.py',
     'have[-lines:]',
     'have[:lines]',
     'test_death_logs.py'),
    ('B16: the logs call carries --until',
     'app/container_backend.py',
     '        if until is not None:\n            args += ["--until", str(until)]\n',
     '        if until is not None:\n            pass\n',
     'test_death_logs.py'),
    ("B16: the death time keeps Podman's zone offset",
     'app/update_checker.py',
     '                when -= sign * timedelta(hours=',
     '                when += sign * timedelta(hours=',
     'test_death_logs.py'),
    ("B16: …and the last line's stamp, a hair after FinishedAt, still falls inside",
     'app/update_checker.py',
     'timedelta(milliseconds=50)',
     'timedelta(milliseconds=0)',
     'test_death_logs.py'),
    ('B16: a container that never died has no cut',
     'app/update_checker.py',
     'int(m.group(1)) < 1971',
     'int(m.group(1)) < 1',
     'test_death_logs.py'),
    ('the scan asks the endpoint lookup once; only a stop-like caller retries',
     'app/update_checker.py',
     'for _ in range(2 if strict else 1):',
     'for _ in range(2):',
     'test_endpoint_guard.py'),
    ("a lone '/' in WEB_FRAME_ANCESTORS is named as the refused token",
     'app/config.py',
     'if tok.endswith("/") and len(tok) > 1:',
     'if tok.endswith("/"):',
     'test_web_frame_ancestors.py'),
    ('a v2.js that throws in gjs is a red check, not a silent skip',
     'app/static/v2.js',
     "'<span class=\"v2-pending\">' + esc(r.update_label || L.pending) + '</span>' +",
     "esc(L.pending) // esc(r.update_label || L.pending) + '</span>' +",
     'test_web_update_badge.py'),
    # ── A1 (beta.2): a kept original stays kept ──
    ('A1: an update leaves the <name>_old a start named beside <name> where it is',
     'app/update_checker.py',
     '        if not said or said != old_name:\n'
     '            return ""\n',
     '        if True:\n'
     '            return ""\n',
     'test_rollback_flap.py'),
    ('A1: …and the hold forgets what the start remembered once the host says <name>_old is gone',
     'app/update_checker.py',
     '        if self._probe_id(old_name) == "":\n'
     '            drop_said(self.config, host, name)\n'
     '            return ""\n',
     '        if self._probe_id(old_name) == "":\n'
     '            return ""\n',
     'test_rollback_flap.py'),
    ('A1: …where the host does not say whether <name>_old is there, it stays',
     'app/update_checker.py',
     '        if self._probe_id(old_name) == "":\n'
     '            drop_said(',
     '        if self._probe_id(old_name) in ("", None):\n'
     '            drop_said(',
     'test_rollback_flap.py'),
    ('A1: the hold on a kept note gives the command to remove it by hand',
     'app/update_checker.py',
     '            return f"{why}\\n{self._rm_by_hand(old_name, host)}"\n',
     '            return why\n',
     'test_rollback_flap.py'),
    ('A1: …and so does the hold on what a start named',
     'app/update_checker.py',
     '                f"{self._rm_by_hand(old_name, host)}")\n',
     '                f"")\n',
     'test_rollback_flap.py'),
    ('A1: …naming the host where the container is on another one',
     'app/update_checker.py',
     '        if host and host != LOCAL_HOST:\n',
     '        if False:\n',
     'test_rollback_flap.py'),
    ('A1: a journal the start left for an unanswered host holds the update too',
     'app/update_checker.py',
     '                rec = read_inflight(self.config, path=self._inflight_path())\n',
     '                rec = None\n',
     'test_rollback_flap.py'),
    ('A1: …but only the journal of this container',
     'app/update_checker.py',
     '                        rec.get("name") != name\n',
     '                        False\n',
     'test_rollback_flap.py'),
    ('A1: a kept original here stays out of the command while its container is not running',
     'app/web_ui.py',
     '                kept_bare.update(n for n in _olds\n'
     '                                 if n in _held and n not in _found)\n',
     '                kept_bare.update(())\n',
     'test_leftover_kept_originals.py'),
    ('A1: the start writes what it names before it drops the note',
     'app/recovery.py',
     '    if _said_both(config, host, name, old_name):\n'
     '        clear_inflight(config, host, path)\n'
     '        return True\n',
     '    clear_inflight(config, host, path)\n'
     '    if _said_both(config, host, name, old_name):\n'
     '        return True\n',
     'test_leftover_kept_originals.py'),
    ('A1: …and keeps the note where that write failed',
     'app/recovery.py',
     '    if _said_both(config, host, name, old_name):\n'
     '        clear_inflight(config, host, path)\n'
     '        return True\n',
     '    _said_both(config, host, name, old_name)\n'
     '    clear_inflight(config, host, path)\n'
     '    if True:\n'
     '        return True\n',
     'test_leftover_kept_originals.py'),
    ('A1: …and takes the marker back where the note stays for the next start',
     'app/recovery.py',
     '                    drop_said(config, host, name)\n'
     '                    return said\n',
     '                    return said\n',
     'test_leftover_kept_originals.py'),
    ('A1: where the marker cannot be written, the running-beside start keeps its note',
     'app/recovery.py',
     '                                   host, path, keep_note=not marker)\n',
     '                                   host, path)\n',
     'test_leftover_kept_originals.py'),
    ('A1: a kept original on another host is named, never given a command',
     'app/update_checker.py',
     '            cmd = f"{old_name} @{host}"\n',
     '            cmd += f"  # @{host}"\n',
     'test_rollback_flap.py'),
    ('A1: a leftover on another host with a kept name here gets no command on the page',
     'app/web_ui.py',
     '                _mine = [n for n, h in _marked if h == LOCAL_HOST]\n',
     '                _mine = [n for n, h in _marked]\n',
     'test_leftover_kept_originals.py'),
    ('A1: the marker file is one per host and container, not per file name',
     'app/recovery.py',
     '                        f"{safe(name)}.{pair}.json")\n',
     '                        f"{safe(name)}.json")\n',
     'test_leftover_kept_originals.py'),
    ('A1: a name kept on one host and left over on another carries its host in the command',
     'app/web_ui.py',
     '            _marked = sorted({(n, h) for n, h in _left_at\n'
     '                              if n in kept_bare})\n',
     '            _marked = []\n',
     'test_leftover_kept_originals.py'),
    ('A1: …and is not in the plain command as well',
     'app/web_ui.py',
     '            leftovers = [n for n in leftovers if n not in kept_bare]\n',
     '            leftovers = list(leftovers)\n',
     'test_leftover_kept_originals.py'),
    ('A1: the list view shows the leftover and kept cards',
     'app/web_ui.py',
     '                                         + _left + _major)),\n',
     '                                         + _major)),\n',
     'test_leftover_kept_originals.py'),
    ('A1: …and the major-update card',
     'app/web_ui.py',
     '                                         + _left + _major)),\n',
     '                                         + _left)),\n',
     'test_leftover_kept_originals.py'),
    ("A1: the hold's command line is in every language (de)",
     'app/lang/de.json',
     '  "upd_kept_rm_hint": "Wenn du geprüft hast, welches bleiben soll, entferne es selbst: `{cmd}`",\n',
     '  "upd_kept_rm_hint": "Wenn du geprüft hast, welches bleiben soll, entferne es selbst: (Befehl)",\n',
     'test_rollback_flap.py'),
    ("A1: …and the hold's sentence for what a start named (ja)",
     'app/lang/ja.json',
     '  "upd_kept_original": "`{old}` は `{name}` の以前の更新が開始した元のコンテナで、Docksentry の起動時に `{name}` の隣にあると伝えた後、保持されています。まだ残っているため、今回の更新は何にも触れる前に停止しました",\n',
     '  "upd_kept_original": "古い方 は `{name}` の以前の更新が開始した元のコンテナで、Docksentry の起動時に `{name}` の隣にあると伝えた後、保持されています。まだ残っているため、今回の更新は何にも触れる前に停止しました",\n',
     'test_rollback_flap.py'),
    # ── A2 (beta.2): label for the carrier, pages, reported is no failure, Web UI ──
    ('A2: a container labelled docksentry.connection counts as a carrier',
     'app/endpoint_guard.py',
     '    found = list(found) + [c for c in others\n                           if labelled(c) and id(c) not in taken]\n',
     '    found = list(found)\n',
     'test_endpoint_guard.py'),
    ('A2: …every spelling label_bool reads as true',
     'app/endpoint_guard.py',
     '        "true", "1", "yes", "on")\n',
     '        "true",)\n',
     'test_endpoint_guard.py'),
    ("A2: a container whose name only starts like a head's name is no member",
     'app/endpoint_guard.py',
     '    return ref == _name(c) or (bool(cid) and (\n',
     '    return ref == _name(c) or (len(ref) >= 12 and _name(c).startswith(ref)) or (bool(cid) and (\n',
     'test_endpoint_guard.py'),
    ('A2: …while an id prefix of 12 letters or more still is',
     'app/endpoint_guard.py',
     'len(ref) >= 12 and cid.startswith(ref)',
     'len(ref) >= 12 and False',
     'test_endpoint_guard.py'),
    ('A2: a host with hundreds of containers is asked in pages',
     'app/endpoint_guard.py',
     'PAGE = 40\n',
     'PAGE = 100000\n',
     'test_endpoint_guard.py'),
    ('A2: …each page with a timeout of its own that holds a page',
     'app/endpoint_guard.py',
     'names[i:i + PAGE], timeout=30)',
     'names[i:i + PAGE], timeout=3)',
     'test_endpoint_guard.py'),
    ('A2: the refusal of a reported container is told apart from a failure',
     'app/update_checker.py',
     '            return False, _Reported(words)\n',
     '            return False, words\n',
     'test_endpoint_guard.py'),
    ('A2: …and becomes a result of its own, not a failure',
     'app/update_result.py',
     '    if not success and getattr(msg, "reported", False):\n',
     '    if False:\n',
     'test_endpoint_guard.py'),
    ('A2: …worded with the line that says how to update it by hand',
     'app/result_render.py',
     '            return f"{name}: {r.detail}"\n',
     '            return r.detail\n',
     'test_endpoint_guard.py'),
    ('A2: …a reported container is no group failure: the group goes on',
     'app/update_engine.py',
     '                elif cur_group and not getattr(msg, "reported", False):\n',
     '                elif cur_group:\n',
     'test_endpoint_guard.py'),
    ('A2: the lookup is cached from when it ended, not from when it began',
     'app/endpoint_guard.py',
     '            time.monotonic() if stamp_at_end else now, ep, found)',
     '            now, ep, found)',
     'test_endpoint_guard.py'),
    ('A2: …and no failure card goes out for it',
     'app/update_engine.py',
     '                if not getattr(msg, "reported", False):\n                    _report_result(',
     '                if True:\n                    _report_result(',
     'test_endpoint_guard.py'),
    ('A2: Web UI: a refused Stop or Restart sends the page to the answer',
     'app/web_ui.py',
     '                            self._send_redirect("/?update=refused")\n                            return\n',
     '                            pass\n',
     'test_web_multihost.py'),
    ('A2: …the words are kept for the page',
     'app/web_ui.py',
     '                            _lifecycle_said["replies"] = _no\n',
     '                            pass\n',
     'test_web_multihost.py'),
    ('A2: …the card is part of the page',
     'app/web_ui.py',
     '"pinned", "restarting", "stopping", "refused"):',
     '"pinned", "restarting", "stopping"):',
     'test_web_multihost.py'),
    ('A2: …and an old answer goes after a few minutes',
     'app/web_ui.py',
     '- _said["at"] > _LIFECYCLE_SAID_SECONDS):',
     '- _said["at"] > 10 ** 9):',
     'test_web_multihost.py'),
    ("A2: …with a title in the page's language",
     'app/lang/en.json',
     '  "web_update_refused_title": "Not done",\n',
     '  "web_update_refused_titel": "Not done",\n',
     'test_web_multihost.py'),
    ('A2: Web UI: the status view hands the reported lines to the page',
     'app/web_ui.py',
     '                                     if u.get("endpoint_guard")},\n',
     '                                     if False},\n',
     'test_web_endpoint_guard.py'),
    ('A2: …the row says why a container is only reported',
     'app/web_ui.py',
     '                if pending_reported.get(c["name"]):\n',
     '                if False:\n',
     'test_web_endpoint_guard.py'),
    ('A2: …and offers no Update button for it',
     'app/web_ui.py',
     '                   and not pending_reported.get(c["name"])) or _running) else',
     '                   and True) or _running) else',
     'test_web_endpoint_guard.py'),
    ("A2: …the sentence's backticks become code, escaped",
     'app/web_ui.py',
     '    return re.sub(r"`([^`]*)`", r"<code>\\1</code>", _e(text))\n',
     '    return _e(text)\n',
     'test_web_endpoint_guard.py'),
    ("A2: …the container's own page has no Update button for it",
     'app/web_ui.py',
     '            if pending_for_self and not pending_for_self.get("endpoint_guard"):\n',
     '            if pending_for_self:\n',
     'test_web_endpoint_guard.py'),
    ('A2: …and says why',
     'app/web_ui.py',
     '                if pending_for_self.get("endpoint_guard"):\n                    badges.append(',
     '                if False:\n                    badges.append(',
     'test_web_endpoint_guard.py'),
    ('A2: …the V2 payload carries the line',
     'app/web_v2.py',
     '                "reported": reported.get(name, ""),\n',
     '                "reported": "",\n',
     'test_web_endpoint_guard.py'),
    ('A2: …the V2 list shows it under name and image',
     'app/static/v2.js',
     "            (r.reported && r.update && !r.updating\n                ? '<span class=\"v2-note\">'",
     "            (false && r.update && !r.updating\n                ? '<span class=\"v2-note\">'",
     'test_web_endpoint_guard.py'),
    ('A2: …the V2 panel shows it too',
     'app/static/v2.js',
     "            (r.reported && r.update && !r.updating\n                ? '<p class=\"v2-hint\">'",
     "            (false && r.update && !r.updating\n                ? '<p class=\"v2-hint\">'",
     'test_web_endpoint_guard.py'),
    ('A2: …and has no button for it',
     'app/static/v2.js',
     '(r.update && !r.updating && !r.reported && S.can.update',
     '(r.update && !r.updating && S.can.update',
     'test_web_endpoint_guard.py'),
    ('A2: …a refused Stop or Restart takes the list view to the answer',
     'app/static/v2.js',
     'if (res && res.redirected && /[?&]update=refused/.test(res.url)) {',
     'if (false) {',
     'test_web_endpoint_guard.py'),

    # A5: promises the suite did not hold. Each of these was rolled back
    # by hand on 974813e and every procedure stayed green.
    ('A5: Telegram switched off does not poll or register commands',
     'app/telegram_bot.py',
     '        if not getattr(self.config, "channel_telegram_enabled", True):\n'
     '            print("Telegram is switched off (Connections page): no "',
     '        if False:\n'
     '            print("Telegram is switched off (Connections page): no "',
     'test_telegram_switch_off.py'),
    ('A5: Telegram switched off sends no file (/backup, mass-stop log)',
     'app/telegram_bot.py',
     '        if not getattr(self.config, "channel_telegram_enabled", True):\n'
     '            return False\n'
     '        if not self.enabled:\n'
     '            return False\n'
     '        chat_id = str(self._effective_chat_id())',
     '        if not self.enabled:\n'
     '            return False\n'
     '        chat_id = str(self._effective_chat_id())',
     'test_telegram_switch_off.py'),
    ('A5: a head that is not healthy still gets its dependents fixed',
     'app/update_engine.py',
     'after {max_wait}s — fixing dependents anyway")\n',
     'after {max_wait}s — fixing dependents anyway")\n            return ""\n',
     'test_dependent_failure_report.py'),
    ('A5: a health check that raises still gets the dependents fixed',
     'app/update_engine.py',
     '            outcome = None\n            print(f"⚠ {head_name}: health check failed',
     '            raise\n            print(f"⚠ {head_name}: health check failed',
     'test_dependent_failure_report.py'),
    ('A5: quotes around an environment value are taken off',
     'app/config.py',
     "    if value[0] == value[-1] and value[0] in ('\"', \"'\"):\n",
     "    if False:\n",
     'test_env_quotes.py'),
    ('A5: …but only a matching pair, nothing else',
     'app/config.py',
     "    if value[0] == value[-1] and value[0] in ('\"', \"'\"):\n",
     "    if value[0] in ('\"', \"'\"):\n",
     'test_env_quotes.py'),
    ('A5: a tcp:// host is named in the start-up warning',
     'app/hosts.py',
     '            plaintext.append((name, endpoint))\n',
     '            pass\n',
     'test_plaintext_host_warning.py'),
    ('A5: …and the warning is only printed when there is one',
     'app/hosts.py',
     '    if plaintext:\n        # Said once, at startup',
     '    if plaintext:\n        pass\n    if True:\n        # Said once, at startup',
     'test_plaintext_host_warning.py'),
    ('A5: the tag list follows the Link header past the first page',
     'app/update_checker.py',
     '        page_url, pages = self._next_tag_page(last_resp_headers, host, scheme), 0\n',
     '        page_url, pages = None, 0\n',
     'test_tag_pagination.py'),
    ('A5: …each page after the first is asked with the negotiated token',
     'app/update_checker.py',
     '                if last_token:\n                    req.add_header("Authorization", last_token)\n                with urllib',
     '                if False:\n                    req.add_header("Authorization", last_token)\n                with urllib',
     'test_tag_pagination.py'),
    ('A5: …a registry that never stops is cut at 60 pages',
     'app/update_checker.py',
     '        while page_url and pages < 60:\n',
     '        while page_url and pages < 70:\n',
     'test_tag_pagination.py'),
    ('A5: …a registry that points back at a page it served ends the crawl',
     'app/update_checker.py',
     '            if page_url in seen_urls:\n                break\n',
     '            if False:\n                break\n',
     'test_tag_pagination.py'),
    ('A5: …a page that fails keeps the pages already read',
     'app/update_checker.py',
     '                self._debug(f"  Tag list pagination stopped: {e}")\n                break\n',
     '                self._debug(f"  Tag list pagination stopped: {e}")\n                return []\n',
     'test_tag_pagination.py'),
    ('A5: …a second ask in the same run does not crawl again',
     'app/update_checker.py',
     '        cache[url] = tags\n        return tags\n',
     '        return tags\n',
     'test_tag_pagination.py'),
    ('A5: a gjs probe that ran and gave no list is a red check, not a skip',
     'app/static/v2.js',
     "    if (document.readyState === 'loading') {",
     "    if (true) {",
     'test_web_update_badge.py'),
    ('A5: a pull whose inspect failed is reported as a failed update',
     'app/update_checker.py',
     '                return False, self._t(\n                    "upd_inspect_failed", name=name,',
     '                return True, self._t(\n                    "upd_inspect_failed", name=name,',
     'test_inspect_failed_update.py'),
    ('A5: every start of the Telegram front end numbers its update messages afresh',
     'app/telegram_bot.py',
     '        self._reset_snapshots()\n        self.notifier = None  # Set by main.py after init',
     '        self._update_snapshots = {}\n        self._snapshot_seq = 0\n        self._snapshot_boot = ""\n        self.notifier = None  # Set by main.py after init',
     'test_update_buttons.py'),
    ('A5: the table of who asked for a reply drops the oldest first',
     'app/telegram_bot.py',
     '            owners.popitem(last=False)\n',
     '            owners.popitem(last=True)\n',
     'test_button_owners.py'),
    ('A5: …and stops at 500',
     'app/telegram_bot.py',
     '        while len(owners) > self._OWNERS_KEPT:\n',
     '        while False:\n',
     'test_button_owners.py'),
    ('A5: …and a message nobody asked for is not noted',
     'app/telegram_bot.py',
     '        if not user_id or not isinstance(result, dict):\n            return\n        mid = (result',
     '        if not isinstance(result, dict):\n            return\n        mid = (result',
     'test_button_owners.py'),

    ('A5: a context:// endpoint is resolved to the address behind it',
     'app/endpoint_guard.py',
     '    if ep.startswith("context://"):\n        ep = _context_endpoint(backend)',
     '    if False:\n        ep = _context_endpoint(backend)',
     'test_endpoint_guard_rules.py'),
    ('A5: …under podman the connection list is searched by name',
     'app/endpoint_guard.py',
     'if len(parts) == 2 and parts[0].strip() == name:',
     'if len(parts) == 2 and parts[0].strip() != name:',
     'test_endpoint_guard_rules.py'),
    ('A5: a proxy on the same network is found by its container name',
     'app/endpoint_guard.py',
     '        if _name(c) == host:\n            return True\n',
     '        if False:\n            return True\n',
     'test_endpoint_guard_rules.py'),
    ('A5: …or by its compose service',
     'app/endpoint_guard.py',
     '        if labels.get("com.docker.compose.service") == host:\n            return True\n',
     '        if False:\n            return True\n',
     'test_endpoint_guard_rules.py'),
    ('A5: …but only on a network Docksentry shares',
     'app/endpoint_guard.py',
     '        shared = [k for k in nets if not own_nets or k in own_nets]\n',
     '        shared = list(nets)\n',
     'test_endpoint_guard_rules.py'),
    ('A5: a tcp:// address without a port is 2376 with TLS',
     'app/endpoint_guard.py',
     '    return host, port or (2376 if tls else 2375)',
     '    return host, port or 2375',
     'test_endpoint_guard_rules.py'),
    ('A5: …and DOCKER_TLS_VERIFY is what says TLS is on',
     'app/endpoint_guard.py',
     'tls=bool(os.environ.get("DOCKER_TLS_VERIFY"))',
     'tls=False',
     'test_endpoint_guard_rules.py'),
    ('A5: a container:<id> member is held with its head by a 12-character id prefix',
     'app/endpoint_guard.py',
     '        ref == cid or (len(ref) >= 12 and cid.startswith(ref))))',
     '        ref == cid))',
     'test_endpoint_guard_rules.py'),
    ('A5: …and not by a shorter one',
     'app/endpoint_guard.py',
     '(len(ref) >= 12 and cid.startswith(ref))',
     '(len(ref) >= 4 and cid.startswith(ref))',
     'test_endpoint_guard_rules.py'),
    ('A5: a failed dependent says why in the instance language, not in a literal',
     'app/update_checker.py',
     '            return False, self._t("upd_dep_no_image")',
     '            return False, "Could not read the dependent image"',
     'test_update_detail_language.py'),

    ('A5: a procedure that stands in for the daemon asks no real CLI for the running image (check diagnostics)',
     'scripts/test_check_diag.py',
     '    chk = UpdateChecker(cfg, backend=_NoDaemon())\n    calls = []\n',
     '    chk = UpdateChecker(cfg)\n    calls = []\n',
     'test_live_fixtures.py'),
    ("A5: …nor for the settings page's container list (backup secrets)",
     'scripts/test_backup_secrets.py',
     '    inst.cls._get_containers = lambda self: []\n',
     '    pass\n',
     'test_live_fixtures.py'),
    ('A5: …nor for the image defaults (self-kill backstop)',
     'scripts/test_self_kill_backstop.py',
     '    checker._image_config = lambda image: {}\n',
     '    pass\n',
     'test_live_fixtures.py'),
    ('A5: …nor for a link lookup (updating label)',
     'scripts/test_updating_label.py',
     '    engine._enrich_with_source_url = lambda updates: None\n',
     '    pass\n',
     'test_live_fixtures.py'),
    ("A5: …nor for a link lookup behind the bot's engine (host state)",
     'scripts/test_host_state_wiring.py',
     '    bot.engine._enrich_with_source_url = lambda ups: None\n',
     '    pass\n',
     'test_live_fixtures.py'),
    ('A5: …and one that skips the daemon question imports what its fallback needs (image ref)',
     'scripts/test_image_ref.py',
     'import sys, os, subprocess, types\n',
     'import sys, os, subprocess\n',
     'test_live_fixtures.py'),

    ('A5: the suite job of ci.yml installs gjs, so the JavaScript checks run',
     '.github/workflows/ci.yml',
     '        run: sudo apt-get update && sudo apt-get install -y --no-install-recommends gjs\n',
     '        run: echo gjs\n',
     'test_build_pipeline_pins.py'),
    ('A5: the suite job of docker-publish.yml installs gjs, so the JavaScript checks run',
     '.github/workflows/docker-publish.yml',
     '        run: sudo apt-get update && sudo apt-get install -y --no-install-recommends gjs\n',
     '        run: echo gjs\n',
     'test_build_pipeline_pins.py'),
    # ── A6: docs and messages that say what is true ────────────────────
    ('A6: security.md says the signature starts with 3.0.0-beta.2',
     'docs/security.md',
     'each image published from 3.0.0-beta.2 on carries',
     'each published image carries',
     'test_build_pipeline_pins.py'),
    ('A6: a host\'s closing line already said with its failure is not sent again at the end of the pass',
     'app/telegram_bot.py',
     '            if _head != p.box.get("said_closing"):\n',
     '            if True:\n',
     'test_queue_progress.py'),
    ('A6: the pass remembers the closing line it said under a host',
     'app/telegram_bot.py',
     '                        if status.release(_said):\n',
     '                        if False:\n',
     'test_queue_progress.py'),
    ('A6: a held failure said under the host\'s closing line tells the caller it was said',
     'app/live_status.py',
     '                        auto=self.auto, once=True)\n                    return True\n',
     '                        auto=self.auto, once=True)\n                    return False\n',
     'test_queue_progress.py'),
    ('A6: the command a failed compose update names starts in the project directory',
     'app/endpoint_guard.py',
     '    chdir = f"cd {quote(working_dir)} && " if working_dir else ""\n',
     '    chdir = ""\n',
     'test_compose_manual_command.py'),
    ('A6: …and gives every compose file with -f',
     'app/endpoint_guard.py',
     '        argv.append(f"-f {quote(f)}")\n',
     '        pass\n',
     'test_compose_manual_command.py'),
    ('A6: the failed compose update hands the helper its files and directory',
     'app/update_checker.py',
     '                              project, service, config_file, working_dir,\n',
     '                              project, service, "", "",\n',
     'test_compose_manual_command.py'),
    ('A6: the message takes the whole command',
     'app/lang/en.json',
     '"upd_compose_try": "{mismatch}. Try `{cmd}` manually."',
     '"upd_compose_try": "{mismatch}. Try `docker compose -p {project} up -d --force-recreate {service}` manually."',
     'test_compose_manual_command.py'),
    ('A6: a kept note older than a day whose host does not answer the inspect does not promise the next start',
     'app/recovery.py',
     '        if age > INFLIGHT_TRUST_SECONDS:\n            return _t("recovery_host_unreachable_old", name=label)\n        return _t("recovery_host_unreachable", name=label)\n    if rec.get("ran")',
     '        if False:\n            return _t("recovery_host_unreachable_old", name=label)\n        return _t("recovery_host_unreachable", name=label)\n    if rec.get("ran")',
     'test_endpoint_guard.py'),
    ('A6: German says "der Lauf" in the unknown-rollback line',
     'app/lang/de.json',
     'falls der Lauf ihn angelegt hat',
     'falls der Run ihn angelegt hat',
     'test_rollback_unknown_wording.py'),
    ('A6: Korean says the run in Korean in the unknown-rollback line',
     'app/lang/ko.json',
     '실행이 만들었다면',
     'run이 만들었다면',
     'test_rollback_unknown_wording.py'),
    ("a held-back row prints its line in a cell of its own, not the badge's",
     'app/static/v2.js',
     """'<span class="v2-note">' + words(r.reported) + '</span>'""",
     """'<span class="v2-update">' + words(r.reported) + '</span>'""",
     "test_web_endpoint_guard.py"),
    ("…and the `code` of that line is shown as code in the list",
     'app/static/v2.js',
     "return esc(s).replace(/`([^`]*)`/g, '<code>$1</code>');",
     "return esc(s);",
     "test_web_endpoint_guard.py"),
    ("…the badge of a held-back row stays alone in its cell",
     'app/static/v2.js',
     """(r.reported
                ? ''
                : S.can.update""",
     """(r.reported
                ? '<span class="v2-hint">' + words(r.reported) + '</span>'
                : S.can.update""",
     "test_web_update_badge.py"),
    ("an outline button that is also small keeps its border",
     'app/static/app.css',
     "    cursor: pointer;\n    font-family: inherit;\n}\n/* An outline button keeps",
     "    border: none;\n    cursor: pointer;\n    font-family: inherit;\n}\n/* An outline button keeps",
     "test_settings_post.py"),
    ("the allow-list warning is set at the size of the hints around it",
     'app/web_ui.py',
     """f'<div style="font-size:13px">'""",
     """f'<div>'""",
     "test_settings_post.py"),
    ("the kept names do not run into the sentence after them",
     'app/web_ui.py',
     r"""f'<p style="margin-bottom:12px">{_names}</p>\n'""",
     r"""f'<p>{_names}</p>\n'""",
     "test_leftover_kept_originals.py"),
    ("German: the legend names the button's word",
     'app/lang/de.json',
     '"web_update": "Aktualisieren"',
     '"web_update": "Updaten"',
     "test_web_update_badge.py"),

    # Own identity (beta.3): who I am is read from the /etc/hostname
    # mount first, never from a $HOSTNAME that Podman keeps stale.
    ("the id in the root field of the /etc/hostname mount is taken",
     "app/update_checker.py",
     "            if fid == mine:\n",
     "            if False and fid == mine:\n",
     "test_own_identity.py"),

    ("only the root field of that mount line is read, not its options",
     "app/update_checker.py",
     '        parts = [x for x in fields[3].split("/") if _HEX64.match(x)]\n',
     '        parts = [x for x in line.replace("=", "/").replace(",", "/")'
     '.split("/") if _HEX64.match(x)]\n',
     "test_own_identity.py"),

    ("$HOSTNAME counts only when that container has my real hostname",
     "app/update_checker.py",
     '            if source == "env" and (not real or hostname != real):\n',
     '            if False:\n',
     "test_own_identity.py"),

    ("a name in /etc/hostname or $HOSTNAME is no id",
     "app/update_checker.py",
     "            if not value or value in tried or not _HEX_ID.match(value):\n"
     "                continue\n"
     "            tried.add(value)\n"
     "            fid, hostname = ask(value)\n"
     "            if len(fid) != 64 or not fid.startswith(value):\n",
     "            if not value or value in tried:\n"
     "                continue\n"
     "            tried.add(value)\n"
     "            fid, hostname = ask(value)\n"
     "            if len(fid) != 64:\n",
     "test_own_identity.py"),

    ("the hostname scan takes my real hostname before $HOSTNAME",
     "app/update_checker.py",
     "        hosts = [h for h in (real, env_host) if h]\n",
     "        hosts = [h for h in (env_host, real) if h]\n",
     "test_own_identity.py"),

    ("two containers with my hostname are unknown, not the first",
     "app/update_checker.py",
     "            if len(found) == 1:\n                return found[0], False, True\n",
     "            if found:\n                return found[0], False, True\n",
     "test_own_identity.py"),

    ("a hostname that is the container's own short id is not passed on",
     "app/update_checker.py",
     "            if drop_ids and re.fullmatch(r\"HOSTNAME=[0-9a-f]{12}\", env):\n"
     "                continue\n",
     "            if False:\n                continue\n",
     "test_own_identity.py"),

    ("a stale id of an earlier recreate is dropped too, not only my own",
     "app/update_checker.py",
     "            if drop_ids and re.fullmatch(r\"HOSTNAME=[0-9a-f]{12}\", env):\n",
     "            if drop_ids and env == f\"HOSTNAME={own_short}\":\n",
     "test_own_identity.py"),

    ("a $HOSTNAME that looks like an id but is not mine is no last resort",
     "app/update_checker.py",
     "        if not h or not _HEX_ID.match(h):\n            return h\n",
     "        return h\n        if not h or not _HEX_ID.match(h):\n            return h\n",
     "test_own_identity.py"),

    ("a no-answer for my id is not kept for the life of the process",
     "app/update_checker.py",
     "        if own_id or definitive:\n            self._own_id_cache = own_id\n",
     "        if True:\n            self._own_id_cache = own_id\n",
     "test_own_identity.py"),

    ("a no-answer for my name is not kept for the life of the process",
     "app/update_checker.py",
     "        if name or not unanswered:\n",
     "        if True:\n",
     "test_own_identity.py"),

    ("the Web UI button refuses a self-update from <n>_old beside <n>",
     "app/web_ui.py",
     "                elif selfrestart.selfupdate_beside_name(bot, checker):\n",
     "                elif False:\n",
     "test_selfupdate_window.py"),

    ("Settings says why after such a refused press",
     "app/web_ui.py",
     "            if what == \"beside\":\n",
     "            if False:\n",
     "test_selfupdate_window.py"),

    ("/selfupdate from <n>_old beside a running <n> pulls nothing",
     "app/selfupdate.py",
     "    if old_beside_running(_local_run(), own_name):\n",
     "    if False and old_beside_running(_local_run(), own_name):\n",
     "test_own_identity.py"),

    ("the automatic self-update check does not run from <n>_old beside <n>",
     "app/telegram_bot.py",
     "        if selfupdate.old_beside_running(\n",
     "        if False and selfupdate.old_beside_running(\n",
     "test_own_identity.py"),

    ("_own_name_local asks the resolver, not $HOSTNAME first",
     "app/selfupdate.py",
     "        ref, ambiguous = UpdateChecker.resolve_own(run)\n",
     "        ref, ambiguous = '', False\n",
     "test_own_identity.py"),

    ("my own container's name comes from the resolved id, not $HOSTNAME",
     "app/update_checker.py",
     "        cid = self._own_container_id()\n        if cid:\n            candidates.append(cid)\n",
     "        cid = ''\n        if cid:\n            candidates.append(cid)\n",
     "test_own_identity.py"),

    # Networks of a recreate (beta.3): Podman reads every named network as
    # NetworkMode=bridge.
    ("a recreate on Podman keeps the one named network it was on",
     "app/update_checker.py",
     "            network_mode = UpdateChecker._network_plan(config)[0]\n",
     "            network_mode = host.get(\"NetworkMode\") or \"\"\n",
     "test_recreate_networks.py"),

    ("the primary network of a Podman-shaped inspect is the first by name",
     "app/update_checker.py",
     "            primary = sorted(networks)[0]\n",
     "            primary = sorted(networks, reverse=True)[0]\n",
     "test_recreate_networks.py"),

    ("a network that is the primary under bridge/default is no extra one",
     "app/update_checker.py",
     '                if (mode in ("bridge", "default") and name == "podman"\n'
     '                        and "bridge" not in networks):\n'
     "                    continue\n",
     '                if False:\n'
     "                    continue\n",
     "test_recreate_networks.py"),

    ("a network called podman beside `bridge` (Docker) is connected again",
     "app/update_checker.py",
     '                        and "bridge" not in networks):\n',
     '                        and True):\n',
     "test_recreate_networks.py"),

    ("`bridge` under mode default is no extra network",
     "app/update_checker.py",
     '                if mode == "default" and name == "bridge":\n'
     "                    continue\n",
     '                if False:\n'
     "                    continue\n",
     "test_recreate_networks.py"),

    ("a fixed IP is read from IPAMConfig only, never from the assigned address",
     "app/update_checker.py",
     '        ipam = net_info.get("IPAMConfig") or {}\n'
     '        if ipam.get("IPv4Address"):\n'
     '            cmd.extend(["--ip", ipam["IPv4Address"]])\n',
     '        ipam = net_info.get("IPAMConfig") or {}\n'
     '        if net_info.get("IPAddress"):\n'
     '            cmd.extend(["--ip", net_info["IPAddress"]])\n',
     "test_recreate_networks.py"),

    ("the extra networks are connected through the one shared builder",
     "app/update_checker.py",
     "            cmd = self._network_connect_args(\n"
     "                net_name, net_info, container_name, short_id,\n",
     "            cmd = [\"network\", \"connect\", net_name, container_name]\n"
     "            _x = dict(a=(net_name, net_info, container_name, short_id),\n",
     "test_recreate_networks.py"),

    ("HEALTHCHECK NONE comes back as --no-healthcheck alone",
     "app/update_checker.py",
     "                args.append(\"--no-healthcheck\")\n                hc = {}\n",
     "                args.append(\"--no-healthcheck\")\n",
     "test_recreate_networks.py"),

    ("a container named as mine is asked whether anyone joined its network",
     "app/update_checker.py",
     "            if not joiners:\n                return cid, False, True\n",
     "            if True:\n                return cid, False, True\n",
     "test_own_identity.py"),

    ("an id named by /etc/hostname or $HOSTNAME is checked for joiners too",
     "app/update_checker.py",
     "            return mine_or_joiner(fid)\n",
     "            return fid, False, True\n",
     "test_own_identity.py"),

    ("a container with a mount that is not mine does not fit",
     "app/update_checker.py",
     "            if p is None:\n                mine = None\n                break\n",
     "            if p is None:\n                continue\n",
     "test_own_identity.py"),

    ("a container lacking a mount of mine that another one has does not fit",
     "app/update_checker.py",
     "        if mine is None or not used <= set(mine):\n",
     "        if mine is None:\n",
     "test_own_identity.py"),

    ("a volume fits only under the name my mountinfo shows for it",
     "app/update_checker.py",
     "                    and names[-1] != m[\"Name\"]):\n",
     "                    and False):\n",
     "test_own_identity.py"),

    ("a mount under /var/run is found where the link leads",
     "app/update_checker.py",
     "        real = _realpath(dest)\n        return real if real in points else None\n",
     "        return None\n",
     "test_own_identity.py"),

    ("two containers whose mounts both fit are nobody, not the first",
     "app/update_checker.py",
     "    if len(fit) != 1:\n        return \"\"\n",
     "    if not fit:\n        return \"\"\n",
     "test_own_identity.py"),

    ("several with my hostname are told apart by their mounts",
     "app/update_checker.py",
     "                got = by_mounts(found)\n",
     "                got = \"\"\n",
     "test_own_identity.py"),

    ("a shared network nothing tells apart leaves no $HOSTNAME fallback",
     "app/update_checker.py",
     "                unknown_among(1 + len(joiners), f\"the network of {cid[:12]}\")\n"
     "                return \"\", True, not unanswered\n",
     "                unknown_among(1 + len(joiners), f\"the network of {cid[:12]}\")\n"
     "                return \"\", False, not unanswered\n",
     "test_own_identity.py"),

    ("a ps that exits non-zero is no answer",
     "app/update_checker.py",
     "            if getattr(ps, \"returncode\", 1) != 0:\n                return None\n",
     "            if False:\n                return None\n",
     "test_own_identity.py"),

    ("no id is taken while the joiner question has no answer",
     "app/update_checker.py",
     "            ids = running()\n            if ids is None:\n                return \"\", True, False\n",
     "            ids = running()\n            if ids is None:\n                return cid, False, True\n",
     "test_own_identity.py"),

    ("a ps without an answer leaves the hostname scan undecided, not empty",
     "app/update_checker.py",
     "        ids = running()\n        if ids is None:\n            return \"\", False, False\n",
     "        ids = running() or []\n        if ids is None:\n            return \"\", False, False\n",
     "test_own_identity.py"),

    ("a clear no-such-container is an answer, not a reason to ask again",
     "app/update_checker.py",
     "                if \"no such\" not in (getattr(r, \"stderr\", \"\") or \"\").lower():\n"
     "                    unanswered.append(ref)\n",
     "                if True:\n"
     "                    unanswered.append(ref)\n",
     "test_own_identity.py"),

    ("an ambiguous scan after a stalled question is asked again",
     "app/update_checker.py",
     "        self._own_definitive = bool(own_id or definitive)\n",
     "        self._own_definitive = True\n        definitive = True\n",
     "test_own_identity.py"),

    ("Podman: the hostname it lists itself is not passed back as an alias",
     "app/update_checker.py",
     "                    or alias == host or alias in out):\n",
     "                    or alias in out):\n",
     "test_recreate_networks.py"),

    ("an alias listed twice is passed once",
     "app/update_checker.py",
     "                    or alias == host or alias in out):\n",
     "                    or alias == host):\n",
     "test_recreate_networks.py"),

    ("the extra networks hear which engine this is",
     "app/update_checker.py",
     "                config=config, cli=self._cli_name())\n",
     "                config=config)\n",
     "test_recreate_networks.py"),

    ("a recreate hands the engine's name to the run-argument builder",
     "app/update_checker.py",
     "                    cgroup_version=self._cgroup_version(self.backend),\n"
     "                    cli=self._cli_name(),\n",
     "                    cgroup_version=self._cgroup_version(self.backend),\n",
     "test_cgroup_probe.py"),

    ("the second recreate path hands the engine's name on too",
     "app/update_checker.py",
     "                                       cgroup_version=self._cgroup_version(self.backend),\n"
     "                                       cli=self._cli_name())\n",
     "                                       cgroup_version=self._cgroup_version(self.backend))\n",
     "test_cgroup_probe.py"),
]

#: Promises with no guard at all — measured, not suspected. Each was
#: mutated and the WHOLE suite run; the number is how many procedures
#: went red, and it is zero for every one of them.
#:
#: `watchers` are the procedures that would plausibly notice, and the
#: only ones run here: proving "nothing in 181 catches it" takes two
#: minutes per entry, which is not a price a pre-commit run can pay. The
#: full sweep is the pre-tag audit's job; this keeps the finding from
#: rotting away between audits.
#: Promises measured to have no guard at all. The list may only get
#: shorter — an entry that starts failing means somebody wrote a real
#: check, and the message says to move it up.
#:
#: **Empty since 16.10.2026.** The six that stood here came out of the
#: 10.10. sweep, and the last three went with
#: `test_debt_closers.py`. That is a milestone and not a finish line:
#: empty means every promise this file knows about is falsifiable, not
#: that every promise is here. The next sweep is what tells us which
#: ones are not.
UNGUARDED = []

#: How many promises are known to be unguarded. May only go down.
#:
#: The sweep found more than these — `/metrics` content, the group
#: wait, the disk-warning threshold, the self-update chain, the Discord
#: restore parity. They are in my audit notes with their measurements; an
#: entry only comes in here once its anchor is pinned down, because a
#: stale anchor is a check that passed without running.
DEBT = 0


def _tree():
    """A copy of the whole program to break, minus history and caches.

    The whole thing, not just `app/` and `scripts/`: the first version
    copied those two and `test_gluetun_docs.py` then died on a missing
    `docs/updates.md` — which this file read as "the guard was caught",
    because a crash and a failed check look the same from out here. It
    reported a promise as guarded that is not. Hence `_baseline` below
    as well; a mutation is only evidence if the procedure passed before
    it.
    """
    d = tempfile.mkdtemp(prefix="guardmut-")
    repo = os.path.join(d, "repo")
    for rel in _program_files(ROOT):
        src = os.path.join(ROOT, rel)
        if not os.path.isfile(src) or _cache(rel):
            continue                        # deleted in the work tree
        dst = os.path.join(repo, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    return repo


def _program_files(root):
    """What git counts as the program: tracked files plus new ones that
    no ignore rule covers.

    The copy used to be the whole directory minus a list of names, and
    that took everything local along: my notes, the audit reports, the
    backups, whole worktrees and the dev compose file with its real
    credentials. Eight full copies from interrupted runs sat in /tmp on
    18.11.2026, seven of them with that file inside. A list of names to
    leave out is a list that is always one name short; the ignore rules
    already say what is not the program, so the copy reads them.
    """
    out = subprocess.run(
        ["git", "-C", root, "ls-files", "-z", "--cached", "--others",
         "--exclude-standard"],
        capture_output=True, check=True).stdout
    return sorted({p for p in out.decode("utf-8").split("\0") if p})


def _cache(rel):
    parts = rel.split("/")
    return "__pycache__" in parts or rel.endswith(".pyc")


def _drop(tree):
    """Remove a copy made by `_tree`, the mkdtemp directory included.

    Removing only `…/repo` left an empty `guardmut-*` behind on every
    run: 68 of them were in /tmp on 18.11.2026.
    """
    shutil.rmtree(os.path.dirname(tree), ignore_errors=True)


def _mutate(tree, rel, anchor, replacement):
    """Apply one mutation. `(ok, note)` — `ok` False means it did not
    apply, which is a failure of this file, not of the suite."""
    path = os.path.join(tree, rel)
    src = open(path, encoding="utf-8").read()
    n = src.count(anchor)
    if n != 1:
        return False, f"anchor occurs {n}x in {rel}, expected once"
    open(path, "w", encoding="utf-8").write(src.replace(anchor, replacement))
    return True, ""


def _restore(tree, rel):
    shutil.copyfile(os.path.join(ROOT, rel), os.path.join(tree, rel))


def _red(tree, procedure, timeout=240):
    """`True` failed a check, `False` passed, `None` could not say.

    The three are different and the first version had two. It returned
    `r.returncode != 0`, so a procedure that CRASHED — a traceback, no
    verdict line, not one check reported — counted as having caught the
    mutation. Two entries lived off that: one mutation opened an auth
    gate and the procedure then died in `save_persistent`, printing no
    ✅ or ❌ at all, and another named a method that does not exist, so
    an `AttributeError` made it red whatever the checks said.
    So a crash is `None` and is reported as such, not banked.

    `PYTHONDONTWRITEBYTECODE` is the other half, and it is not a tidying
    detail. Python invalidates a `.pyc` on `(mtime seconds, size)`; the
    mutations here are written within the same second and several leave
    the size unchanged, so the second run of a procedure imported the
    FIRST mutation's bytecode. Measured: a cosmetic comment edit was
    certified as a caught mutation. Four entries on `update_checker.py`
    were in that position.
    """
    p = os.path.join(tree, "scripts", procedure)
    if not os.path.exists(p):
        return None
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    try:
        r = suitepool.run(p, [sys.executable, p], cwd=tree, timeout=timeout,
                          env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT)
    except subprocess.TimeoutExpired:
        return None
    out = (r.stdout or b"").decode("utf-8", "replace")
    said_something = ("FAIL" in out or "PASS" in out
                      or "✅" in out or "❌" in out)
    if not said_something:
        return None                     # it died before judging anything
    if r.returncode != 0 and "Traceback (most recent call last)" in out:
        # It judged some checks and THEN fell over. The verdict is not
        # trustworthy: the mutation may have broken the fixture rather
        # than tripped a check.
        return None
    return r.returncode != 0


_BASE = {}


def _baseline(tree, procedure):
    """Is `procedure` green on the untouched copy?

    Asked once per procedure and remembered. Without it a procedure that
    cannot run in the copy at all — a missing file, a daemon it needs —
    counts as having caught every mutation, and this file then certifies
    guards that do not exist. It did exactly that once.
    """
    if procedure not in _BASE:
        _BASE[procedure] = _red(tree, procedure) is False
    return _BASE[procedure]


def _mutation_still_parses(rel, anchor, repl):
    """Does this mutation leave a file Python can still read?

    A mutation that produces a SyntaxError does not test anything: every
    import of that module dies, the procedure prints no verdict, and
    `_red` reports None — which lands in `[unrunnable]`, several screens
    away from the cause. That is exactly what two entries did on
    16.11.2026, after their anchors were re-pointed at a changed call
    and the replacement kept a trailing comma the anchor no longer
    covered: `int(_env(...)),,`. Asked here, the message names the
    entry and the syntax error instead.

    Only for Python; a mutation in a .md or .json file has nothing to
    parse.
    """
    if not rel.endswith(".py"):
        return True, ""
    try:
        text = io.open(os.path.join(ROOT, rel), encoding="utf-8").read()
    except OSError as e:
        return False, str(e)
    if text.count(anchor) != 1:
        return True, ""          # the stale check below says it better
    try:
        ast.parse(text.replace(anchor, repl))
    except SyntaxError as e:
        return False, f"the mutation leaves invalid Python: {e.msg} (line {e.lineno})"
    return True, ""


def _judge(entry, borrow):
    """One GUARDED entry: `(check name, verdict, notes to print)`.

    `borrow(fn)` runs `fn(tree)` on a copy nobody else is using right
    then, so entries can be judged side by side: each mutation is applied
    to, run in and restored in a copy of its own.
    """
    promise, rel, anchor, repl, procedure = entry
    if not _baseline(None, procedure):
        return (f"[cannot run] {promise}", False,
                [f"      → {procedure} is not green on an untouched "
                 f"copy, so breaking things proves nothing"])
    sane, why = _mutation_still_parses(rel, anchor, repl)
    if not sane:
        return f"[broken mutation] {promise}", False, [f"      → {why}"]

    def mutated(tree):
        ok, note = _mutate(tree, rel, anchor, repl)
        if not ok:
            return f"[stale] {promise}", False, [f"      → {note}"]
        try:
            red = _red(tree, procedure)
        finally:
            _restore(tree, rel)
        if red is None:
            return (f"[unrunnable] {promise}", False,
                    [f"      → {procedure} did not finish"])
        if not red:
            return promise, red, [f"      → {rel}: the guard can go and "
                                  f"{procedure} stays green"]
        return promise, red, []
    return borrow(mutated)


def _twins(entries):
    """`(same mutation, same promise)`: the entries that are the same
    mutation against the same procedure as one before them, and the
    promises named twice. Either hides a verdict — `checks` is keyed by
    the promise, and a second run of one mutation proves nothing the
    first did not (F6: three such pairs, two names)."""
    seen, twins, names, again = set(), [], set(), []
    for e in entries:
        key = tuple(e[1:])
        if key in seen:
            twins.append(e[0])
        seen.add(key)
        if e[0] in names:
            again.append(e[0])
        names.add(e[0])
    return twins, again


def main():
    checks = {}
    _same, _named = _twins(GUARDED)
    checks["no two entries are the same mutation against the same "
           "procedure"] = not _same
    checks["no promise is named twice"] = not _named
    for p in _same + _named:
        print(f"      → twice: {p}")
    workers = suitepool.jobs()
    trees = []
    free = queue.Queue()

    def borrow(fn):
        t = free.get()
        try:
            return fn(t)
        finally:
            free.put(t)

    try:
        for _ in range(workers):
            trees.append(_tree())
            free.put(trees[-1])
        tree = trees[0]
        # Every baseline first, side by side, so `_judge` only reads them.
        # The same set the serial run asked one at a time: each procedure
        # GUARDED names and each UNGUARDED watcher. A live one among them
        # waits for the lock in `_red`.
        wanted = sorted({e[4] for e in GUARDED}
                        | {w for e in UNGUARDED for w in e[4]})
        greens = suitepool.each(
            lambda p: borrow(lambda t: _red(t, p) is False), wanted,
            workers=workers)
        _BASE.update(zip(wanted, greens))

        for key, verdict, notes in suitepool.each(
                lambda e: _judge(e, borrow), GUARDED, workers=workers):
            for line in notes:
                print(line)
            checks[key] = verdict

        still_blind = []
        for promise, rel, anchor, repl, watchers in UNGUARDED:
            watchers = [w for w in watchers if _baseline(tree, w)]
            ok, note = _mutate(tree, rel, anchor, repl)
            if not ok:
                checks[f"[stale debt] {promise}"] = False
                print(f"      → {note}; the entry needs updating")
                continue
            # Only procedures that are green without the mutation count.
            # `_baseline` BEFORE the mutation, always. It used to be
            # asked inside the comprehension, after `_mutate` had run —
            # so a watcher with no cached baseline was measured on the
            # MUTATED tree, went red, was recorded as "not green on an
            # untouched copy" and dropped. A promise that is in fact
            # guarded then stayed on the debt list, and the "move it to
            # GUARDED" message could never fire.
            noticed = [w for w in watchers if _red(tree, w)]
            _restore(tree, rel)
            if noticed:
                checks[f"'{promise}' is guarded now — move it to GUARDED "
                       f"({', '.join(noticed)} caught it)"] = False
            else:
                still_blind.append(promise)

        checks[f"the unguarded list is still {DEBT} long, not longer"] = (
            len(still_blind) <= DEBT)
        if len(still_blind) < DEBT:
            checks[f"…and DEBT is {DEBT} but only {len(still_blind)} are "
                   f"blind — lower it"] = False

        # This file has to be able to fail, or it is the thing it hunts.
        # The debt list IS empty since 16.10.2026, so it cannot be what
        # proves that — the comment above said "it IS empty now" while
        # six entries were sitting in it, which an audit pointed out. What proves the machinery ran is that
        # procedures were actually started and came back green on the
        # untouched copy; a baseline that was never taken means every
        # mutation above was compared against nothing.
        # Not "are they applied" by counting baselines, which is what
        # this measured while saying something else. A control: a
        # mutation that changes NOTHING a check can see must come back
        # green, or every ✅ above is the machinery agreeing with itself.
        _ok, _note = _mutate(tree, "app/hostcheck.py",
                             "def _gone(text):",
                             "def _gone(text):  # control, changes nothing")
        _control = _red(tree, "test_hostcheck.py") if _ok else None
        _restore(tree, "app/hostcheck.py")
        checks["a change no check can see comes back green"] = (
            _control is False)
        if _control is not False:
            print(f"      → the control came back {_control!r}; every "
                  f"caught mutation above is in doubt")
    finally:
        for t in trees:
            _drop(t)

    bad = [k for k, v in checks.items() if not v]
    for k, v in checks.items():
        print(f"  {'✅' if v else '❌'} {k}")
    if still_blind:
        print(f"\n  {len(still_blind)} promises are kept by nothing the "
              f"suite can see:")
        for p in still_blind:
            print(f"      · {p}")
    print("FAIL" if bad else "PASS")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
