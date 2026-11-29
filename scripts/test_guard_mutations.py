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
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

#: (promise, file, anchor, replacement, procedure that must go red)
#:
#: `anchor` has to occur exactly once, or the entry is stale and this
#: says so instead of quietly skipping it — a mutation that does not
#: apply is a check that passed without running, which is the whole
#: thing being hunted here.
GUARDED = [
    ("queued work is picked up even when nobody drains it",
     "app/telegram_bot.py",
     "                self._sweep_update_queue(checker)",
     "                pass",
     "test_update_queue_sweep.py"),

    ("the sweep leaves the queue alone while somebody holds the lock",
     "app/telegram_bot.py",
     "            if self._update_lock.locked():\n                return",
     "            if False:\n                return",
     "test_update_queue_sweep.py"),

    ("a queue entry remembers when it was queued",
     "app/update_engine.py",
     "            self._queued_at[key] = time.time()",
     "            pass",
     "test_update_queue_sweep.py"),

    ("a drained entry forgets its timestamp",
     "app/update_engine.py",
     "            key = self._update_queue.pop(0)\n            self._queued_at.pop(key, None)",
     "            key = self._update_queue.pop(0)",
     "test_update_queue_sweep.py"),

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
     "        saved = {}\n        try:",
     "        try:",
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

    ("clicking Update in the Web UI is answered, not swallowed",
     "app/web_ui.py",
     "                    self._send_redirect(\"/?update=started\")",
     "                    self._send_redirect(\"/\")",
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

    ("a key left on the English string is caught, not just a missing one",
     "app/lang/ja.json",
     '"web_update_busy": "別の更新がすでに実行中のため、これは開始されませんでした。完了してからもう一度お試しください。"',
     '"web_update_busy": "Another update is already running, so this one was not started. Try again once it has finished."',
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

    ("an ssh key refusal is not reported as a socket permission",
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
     "                    self.send_message(self._hostcheck_text(_ep))",
     '                    self.send_message("x")',
     "test_hostcheck.py"),

    ("…and the Discord option reaches it too",
     "app/discord_bot.py",
     "        if _ep:\n            return self._hostcheck_text(_ep)\n",
     '        if _ep:\n            return "x"\n',
     "test_hostcheck.py"),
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
     "        if is_quiet_now(self.config):\n            return True",
     "        if False:\n            return True",
     "test_quiet_enforcement.py"),

    ("…and the gate really asks about THIS config, not some other",
     "app/notifier.py",
     "        if is_quiet_now(self.config):",
     "        if is_quiet_now(None):",
     "test_quiet_enforcement.py"),

    ("…and so does the maintenance half of the same gate",
     "app/notifier.py",
     "            if _maint_active(self.config):",
     "            if _maint_active(None):",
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
     "            if _maint_active(self.config):\n                return True",
     "            if False:\n                return True",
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
     "                                   once=_held, answer=answer)",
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
     "        taken = _held and any(code == 504 for _p, code in unsent)",
     "        taken = False",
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
     "app/telegram_bot.py",
     "            if lab is not None:\n                return lab",
     "            if False:\n                return lab",
     "test_auto_label_rule.py"),

    ("a major version bump waits for confirmation",
     "app/update_engine.py",
     "            if auto and ask_this:",
     "            if False:",
     "test_debt_closers.py"),

    ("an image too fresh to trust is held back",
     "app/telegram_bot.py",
     "            if age is not None:",
     "            if False:",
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
     "                    audit.record(\"telegram\", user_id, cmd.strip(),",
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

    ("only the person who dropped a bundle may restore it",
     "app/telegram_bot.py",
     '            if _rrec is not None and (not _rrec.get("user")\n'
     '                                      or _rrec["user"] != user_id):',
     "            if False:",
     "test_restore_parity.py"),

    # The deadline has no entry of its own, and that is deliberate.
    # `_sweep_restores()` (below) drops anything past the TTL before a
    # button is handled, and `_do_restore` keeps a second check for a
    # direct caller. Two guards covering each other means neither can
    # be removed on its own — good code, and an unfalsifiable ratchet
    # entry. The sweep is the one mutated.

    ("a refused press leaves the owner's buttons alone",
     "app/telegram_bot.py",
     '            _rtok = data.split(":", 1)[1]\n'
     '            _rrec = (getattr(self, "_pending_restores", {}) or {}).get(_rtok)',
     '            if msg_id and chat_id:\n'
     '                self.remove_buttons(chat_id, msg_id)\n'
     '            _rtok = data.split(":", 1)[1]\n'
     '            _rrec = (getattr(self, "_pending_restores", {}) or {}).get(_rtok)',
     "test_restore_parity.py"),

    ("…and cancelling one offer does not forget another",
     "app/telegram_bot.py",
     "            if _ctok:\n                _pend.pop(_ctok, None)",
     "            _pend.clear()",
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

    ("apprise URLs are a secret like their four neighbours",
     "app/audit.py",
     '                "apprise")',
     "                )",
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
     "                threading.Thread(target=_probe, daemon=True).start()",
     "                _probe()",
     "test_hostcheck.py"),

    ("a failed update rolls back to the old container",
     "app/update_checker.py",
     "    def _rollback_to_old(self, name, old_name):\n",
     "    def _rollback_to_old(self, name, old_name):\n        return False  # MUTATION\n",
     "test_rollback.py"),

    ("…and never destroys the container when there is no backup",
     "app/update_checker.py",
     "        if not self._container_exists(old_name):",
     "        if False:",
     "test_rollback.py"),

    ("…removing the broken one forcibly, so a wedged container cannot block it",
     "app/update_checker.py",
     "            self.backend.rm(name, force=True,",
     "            self.backend.rm(name, force=False,",
     "test_rollback.py"),

    ("…and a restored-but-not-started container is not called a success",
     "app/update_checker.py",
     "            ok = start.returncode == 0",
     "            ok = True",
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
     '                if not self._check_csrf():\n                    return self._send_forbidden("CSRF check failed")',
     "                if False:\n                    return self._send_forbidden(\"CSRF check failed\")",
     "test_web_csrf.py"),

    ("a maintenance window holds an auto-update back",
     "app/telegram_bot.py",
     "        skipped_window = [u for u in auto_candidates\n                          if not is_window_open(_state_of(u)[1].get(u[\"name\"]))]",
     "        skipped_window = []",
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
     "app/update_checker.py",
     "        insp = self.backend.run([\"inspect\", name])\n        if insp.returncode != 0:\n            return False, \"inspect failed\"",
     "        self._stop_container(name)\n        insp = self.backend.run([\"inspect\", name])\n        if insp.returncode != 0:\n            return False, \"inspect failed\"",
     "test_netns_dependent_recreate.py"),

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
     "                if _hmac.compare_digest(token.strip(), supplied):",
     "                if token.strip() == supplied:",
     "test_metrics_api.py"),

    ("…and not by its prefix",
     "app/web_ui.py",
     "                if _hmac.compare_digest(token.strip(), supplied):",
     "                if supplied.startswith(token.strip()[:6]):",
     "test_metrics_api.py"),

    ("a compose recreate waits longer than the grace it grants",
     "app/update_checker.py",
     "        result = self.backend.run(up_cmd[1:], timeout=stop_grace + 120)",
     "        result = self.backend.run(up_cmd[1:], timeout=120)",
     "test_compose_recreate_budget.py"),

    ("a failed pull reports the end of what the tool said",
     "app/update_checker.py",
     '            msg = f"Compose pull failed: {clip(result.stderr)}"',
     '            msg = f"Compose pull failed: {result.stderr[:200]}"',
     "test_pull_failure_report.py"),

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
     "app/telegram_bot.py",
     "            if container_key in self.engine.updating:",
     "            if False:",
     "test_update_queue_duplicate.py"),

    ("…which needs the single-update path to say what it is doing",
     "app/telegram_bot.py",
     "            self.engine.mark_updating(container_key,\n                                      target.get(\"new_version\") or \"\")",
     "            pass  # MUTATION: nothing says what is running",
     "test_update_queue_duplicate.py"),

    ("…and finished work is not called a mistake",
     "app/telegram_bot.py",
     '                    "update_already_done" if from_queue else "container_not_in_list",',
     '                    "container_not_in_list",',
     "test_update_queue_duplicate.py"),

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

    ("who refused decides, not which scheme was typed",
     "app/hostcheck.py",
     "        elif _ssh_refused(why):",
     '        elif ep.startswith("ssh://"):',
     "test_hostcheck.py"),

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
     "                        _held = _nr.queue.drop_since(_mark)",
     "                        _held = 0",
     "test_channel_test_button.py"),

    ("…and says a real alert would have been held, not just 'failed'",
     "app/web_ui.py",
     "                        if _held:",
     "                        if False:",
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
     '            self.send_message(self.t("major_none_pending", name=name))\n            return\n        from update_checker import pin_list_unreadable\n        if pin_list_unreadable(checker):',
     '            self.send_message(self.t("major_none_pending", name=name))\n            return\n        from update_checker import pin_list_unreadable\n        if False:',
     'test_pin_unreadable_paths.py'),

    ('…nor Telegram "Update all"',
     'app/telegram_bot.py',
     '        if pin_list_unreadable(updater):',
     '        if False:',
     'test_pin_unreadable_paths.py'),

    ('…nor Telegram /update <name>, which says why instead of "no match"',
     'app/telegram_bot.py',
     '                if getattr(updates, "pin_list_unreadable", False):\n                    pins_unreadable = True',
     '                if False:\n                    pins_unreadable = True',
     'test_pin_unreadable_paths.py'),

    ('/check says nothing was checked when the pin list is unreadable',
     'app/telegram_bot.py',
     '            if getattr(updates, "pin_list_unreadable", False):\n                if not pins_said:\n                    self.send_message(self.t("check_pin_list_unreadable"))',
     '            if False:\n                if not pins_said:\n                    self.send_message(self.t("check_pin_list_unreadable"))',
     'test_pin_unreadable_paths.py'),

    ('…and so does /check --dry-run',
     'app/telegram_bot.py',
     '                if getattr(updates, "pin_list_unreadable", False):\n                    if not pins_said:\n                        self.send_message(\n                            self.t("check_pin_list_unreadable"))\n                        pins_said = True\n                    continue\n                if updates:\n                    found = True\n                    self.send_message(self._build_dry_run(updates,',
     '                if False:\n                    if not pins_said:\n                        self.send_message(\n                            self.t("check_pin_list_unreadable"))\n                        pins_said = True\n                    continue\n                if updates:\n                    found = True\n                    self.send_message(self._build_dry_run(updates,',
     'test_pin_unreadable_paths.py'),

    ('…and /check <name>',
     'app/telegram_bot.py',
     '                if getattr(updates, "pin_list_unreadable", False):\n                    if not pins_said:\n                        self.send_message(\n                            self.t("check_pin_list_unreadable"))\n                        pins_said = True\n                    continue\n                if updates:\n                    found = True\n                    self.notify_updates(updates)\n            if not found and not pins_said:',
     '                if False:\n                    if not pins_said:\n                        self.send_message(\n                            self.t("check_pin_list_unreadable"))\n                        pins_said = True\n                    continue\n                if updates:\n                    found = True\n                    self.notify_updates(updates)\n            if not found and not pins_said:',
     'test_pin_unreadable_paths.py'),

    ('Discord /check says nothing was checked when the pin list is unreadable',
     'app/discord_bot.py',
     '            if getattr(updates, "pin_list_unreadable", False):\n                pins_unreadable = True',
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
     '            if any(pin_list_unreadable(hc) for _h, hc, _e in batches):',
     '            if False:',
     'test_pin_unreadable_paths.py'),

    ('…and the status page shows why',
     'app/web_ui.py',
     '            if _upd in ("started", "busy", "gone", "pinlist"):',
     '            if _upd in ("started", "busy", "gone"):',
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
     '                                   cgroup_version=self._cgroup_version(self.backend))',
     '                                   inherited=self._image_config(config.get("Image")),\n'
     '                                   cgroup_version=None)',
     'test_cgroup_probe.py'),

    ('…and so is a standalone recreate',
     'app/update_checker.py',
     '                                       inherited=self._image_config(config.get("Image")),\n'
     '                                       cgroup_version=self._cgroup_version(self.backend))',
     '                                       inherited=self._image_config(config.get("Image")),\n'
     '                                       cgroup_version=None)',
     'test_cgroup_probe.py'),

    ('…and one whose container vanished when it stopped',
     'app/update_checker.py',
     '                    cgroup_version=self._cgroup_version(self.backend),\n',
     '                    cgroup_version=None,\n',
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
     '            if action != "stop":\n'
     '                self._emit(lifecycle.act(action, targets, partial=arg,',
     '            if True:\n'
     '                self._emit(lifecycle.act(action, targets, partial=arg,',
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

    ("maintenance mode stops the scheduled run: no self-update, no "
     "auto-update",
     "app/scheduler.py",
     "                if _maint_active(self.config):",
     "                if False:",
     "test_scheduler_maintenance.py"),

    ("…and keeps the monitor quiet while it lasts",
     "app/scheduler.py",
     "                            and not _maint_active2(self.config)):",
     "                            ):",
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
     "            if self._update_lock.acquire(blocking=False):\n"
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

    ("leftover _old containers are named on the Status page, with the "
     "command to remove them",
     "app/web_ui.py",
     '<pre>docker rm {_e(" ".join(leftovers))}</pre>\n',
     "",
     "test_leftover_not_during_update.py"),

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

    ("a hand-edited session length is named in the warning",
     "app/config.py",
     '            name="WEB_SESSION_HOURS")',
     '            )',
     "test_env_bounds.py"),

    ("…and so is the session maximum",
     "app/config.py",
     '            name="WEB_SESSION_MAX_DAYS")',
     '            )',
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

    # 22.11.2026: a pin set after the notification holds every manual
    # update, and a Web UI locked without a password says why.
    # Each one applied by hand in a copy: red, no traceback.
    ('a pin set after the notification holds every manual update',
     'app/update_engine.py',
     '                why = None if auto else held_back(u_checker, u["name"])\n',
     '                why = None\n',
     'test_pin_held_manual.py'),

    ('…while the scheduled pass is left as it was',
     'app/update_engine.py',
     '                why = None if auto else held_back(u_checker, u["name"])\n',
     '                why = held_back(u_checker, u["name"])\n',
     'test_pin_held_manual.py'),

    ('…and the batch tells its caller which entry it held',
     'app/update_engine.py',
     '                    u[HELD] = why\n',
     '                    pass\n',
     'test_pin_held_manual.py'),

    ('…and its line says why',
     'app/update_engine.py',
     '                    results.append(UpdateEngine._t(\n'
     '                        self, f"update_held_{why}",\n'
     '                        name=self._display_name(u)))\n',
     '                    pass\n',
     'test_pin_held_manual.py'),

    ('…and a hold from an earlier run does not stick to the entry',
     'app/update_engine.py',
     '            u.pop(HELD, None)\n',
     '            pass\n',
     'test_pin_held_manual.py'),

    ('held_back: a pin holds',
     'app/update_engine.py',
     '        if isinstance(pinned, (list, tuple, set, frozenset)) and name in pinned:\n',
     '        if False:\n',
     'test_pin_held_manual.py'),

    ('held_back: an unreadable pin list holds everything',
     'app/update_engine.py',
     '        if pinned is EVERYTHING_PINNED:\n'
     '            return "pin_list_unreadable"\n',
     '        if False:\n'
     '            return "pin_list_unreadable"\n',
     'test_pin_held_manual.py'),

    ('held_back: EXCLUDE_CONTAINERS holds, globs included',
     'app/update_engine.py',
     '    if isinstance(patterns, (list, tuple)) and name_matches(name, patterns):\n',
     '    if False:\n',
     'test_pin_held_manual.py'),

    ('held_back: a docksentry.pin label holds',
     'app/update_engine.py',
     '            if flag(lab, "pin") is True:\n',
     '            if False:\n',
     'test_pin_held_manual.py'),

    ('held_back: docksentry.enable=false holds',
     'app/update_engine.py',
     '            if flag(lab, "enable") is False or flag(lab, "exclude") is True:\n',
     '            if flag(lab, "exclude") is True:\n',
     'test_pin_held_manual.py'),

    ('held_back: a docksentry.exclude label holds',
     'app/update_engine.py',
     '            if flag(lab, "enable") is False or flag(lab, "exclude") is True:\n',
     '            if flag(lab, "enable") is False:\n',
     'test_pin_held_manual.py'),

    ('the Telegram button and a drained tap are held too',
     'app/telegram_bot.py',
     '            why = held_back(checker, container_name)\n',
     '            why = None\n',
     'test_pin_held_manual.py'),

    ('confirming a major is not a way past a pin',
     'app/telegram_bot.py',
     '            why = held_back(checker, name)\n',
     '            why = None\n',
     'test_pin_held_manual.py'),

    ('"Update all" without a snapshot keeps what it held pending',
     'app/telegram_bot.py',
     '            if from_snapshot or held:\n',
     '            if from_snapshot:\n',
     'test_pin_held_manual.py'),

    ('…and removes only what it did not hold',
     'app/telegram_bot.py',
     '                self._remove_from_pending([pending_key(u) for u in updates\n'
     '                                           if not u.get(HELD)])\n',
     '                self._remove_from_pending([pending_key(u) for u in updates])\n',
     'test_pin_held_manual.py'),

    ('Discord /update keeps a held entry pending',
     'app/discord_bot.py',
     '                if not target.get(HELD):\n',
     '                if True:\n',
     'test_pin_held_manual.py'),

    ('Discord /updateall keeps a held entry pending',
     'app/discord_bot.py',
     '                                    for u in entries if not u.get(HELD)])\n',
     '                                    for u in entries])\n',
     'test_pin_held_manual.py'),

    ('the Web UI worker keeps a held entry pending',
     'app/web_ui.py',
     '                    [(u.get("host") or _LOCAL_HOST, u["name"]) for u in targets\n'
     '                     if not u.get(HELD)])\n',
     '                    [(u.get("host") or _LOCAL_HOST, u["name"]) for u in targets])\n',
     'test_pin_held_manual.py'),

    ('the Web UI row button says a pinned container was not updated',
     'app/web_ui.py',
     '                elif _held_for([key]):\n',
     '                elif False:\n',
     'test_pin_held_manual.py'),

    ('the Web UI major confirmation is held on the page',
     'app/web_ui.py',
     '                if _held:\n'
     '                    self._send_redirect(_held_redirect(_held))\n'
     '                    return\n',
     '                if False:\n'
     '                    self._send_redirect(_held_redirect(_held))\n'
     '                    return\n',
     'test_pin_held_manual.py'),

    ('the Web UI bulk bar names what it held',
     'app/web_ui.py',
     '                _held = _held_for(keys) if action == "update" else []\n',
     '                _held = []\n',
     'test_pin_held_manual.py'),

    ('…and still starts the rest',
     'app/web_ui.py',
     '                    keys = [k for k in keys if k not in _skip]\n',
     '                    keys = []\n',
     'test_pin_held_manual.py'),

    ('the status page shows which were not updated and why',
     'app/web_ui.py',
     '            elif _upd == "pinned":\n',
     '            elif False:\n',
     'test_pin_held_manual.py'),

    ('…escaping the names it was handed',
     'app/web_ui.py',
     '                        f\'<li>{_e(t(f"update_held_{_why}", name=_who))}</li>\')\n',
     '                        f\'<li>{t(f"update_held_{_why}", name=_who)}</li>\')\n',
     'test_pin_held_manual.py'),

    ('…and only for reasons it has a sentence for',
     'app/web_ui.py',
     '                    if not (_sep and _key and _why in (\n'
     '                            "pinned", "excluded", "pinned_label",\n'
     '                            "pin_list_unreadable")):\n',
     '                    if not (_sep and _key):\n',
     'test_pin_held_manual.py'),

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
     '        if locked_without_password(self.config):\n'
     '            print("Web UI is locked: no Web UI password is set, and this "\n',
     '        if False:\n'
     '            print("Web UI is locked: no Web UI password is set, and this "\n',
     'test_web_locked_hint.py'),

    ('…and says none of it once a password is set',
     'app/web_ui.py',
     '    if getattr(config, "web_password", "") or "":\n'
     '        return False\n',
     '    if False:\n'
     '        return False\n',
     'test_web_locked_hint.py'),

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
     '        elif open_by_choice(self.config):\n'
     '            print("Web UI is open without a password, as chosen in the "\n',
     '        elif False:\n'
     '            print("Web UI is open without a password, as chosen in the "\n',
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
     '            if open_choice and bundle["settings"].get(\n',
     '            if False and bundle["settings"].get(\n',
     'test_wizard_no_password.py'),

    ('…the Web import is the one that asks for it',
     'app/web_ui.py',
     '                    open_choice=open_right_now(config))\n',
     '                    open_choice=False)\n',
     'test_wizard_no_password.py'),

    ('…the chats\' /restore do not bring it along',
     'app/backup.py',
     'def restore(bundle, config, store, persistent_keys, open_choice=False):\n',
     'def restore(bundle, config, store, persistent_keys, open_choice=True):\n',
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
     '            content = self._save_failed_html(t) + f"""\n',
     '            content = f"""\n',
     'test_wizard_no_password.py'),

    ('…in the page\'s language, not fixed English',
     'app/web_ui.py',
     '            content = self._save_failed_html(t) + f"""\n',
     '            content = self._save_failed_html(_web_translator("en")) + f"""\n',
     'test_wizard_no_password.py'),

    ('…its title too',
     'app/web_ui.py',
     '                    f\'<h2>{_e(t("web_save_failed_title"))}</h2>\'\n',
     '                    f\'<h2>Settings not saved</h2>\'\n',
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

    ('after the login a browser comes back to the address it asked for, '
     'query and all',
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
     "                    alert(['Restored: ' + keys].concat(said)"
     ".join('\\n\\n'));\n",
     "                    dsToast(said.join(' '), 'warning');\n",
     'test_wizard_no_password.py'),

    ('WEB_PASSWORD that cannot clear the open choice from a read-only '
     'disk says so at start',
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

    ('…and on a full disk it says to free up space, not only to make '
     'the directory writable',
     'app/config.py',
     '                  "writable, or free up space on it if it\'s full, and "\n',
     '                  "writable and "\n',
     'test_write_failed_says_so.py'),

    ('a backup import lists settings it couldn\'t write as an error, '
     'not as restored',
     'app/backup.py',
     '            if written is False:\n',
     '            if False:\n',
     'test_write_failed_says_so.py'),

    ('…and every other section it couldn\'t write too',
     'app/backup.py',
     '        if ok is False:\n',
     '        if False:\n',
     'test_write_failed_says_so.py'),

    ('…which the store reports for a list file it couldn\'t write',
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

    ('a Web import whose settings weren\'t written says they hold only '
     'until the next restart',
     'app/web_ui.py',
     '                        and "settings" not in restored):\n',
     '                        and False):\n',
     'test_write_failed_says_so.py'),

    ('…the password from the backup too',
     'app/web_ui.py',
     '                        _lost += " " + _t_now("web_save_failed_password")\n',
     '                        pass\n',
     'test_write_failed_says_so.py'),

    ('the import\'s notice comes in the language the import just set',
     'app/web_ui.py',
     '                _t_now = _web_translator(config.language)\n',
     '                _t_now = _web_translator("en")\n',
     'test_write_failed_says_so.py'),

    ('…and the import page shows every error in the box that waits',
     'app/static/app.js',
     '                var said = [data.notice].concat(data.errors || [])\n',
     '                var said = [data.notice]\n',
     'test_write_failed_says_so.py'),

    ('the setup wizard that couldn\'t write settings doesn\'t say saved',
     'app/web_ui.py',
     '                    self._send_redirect("/settings?save_failed="\n'
     '                                        + ("1" if no_pw else "password"))\n',
     '                    self._send_redirect("/?saved=1")\n',
     'test_write_failed_says_so.py'),

    ('…and with a password its box says the password holds only until '
     'a restart',
     'app/web_ui.py',
     '                                        + ("1" if no_pw else "password"))\n',
     '                                        + "1")\n',
     'test_write_failed_says_so.py'),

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
        r = subprocess.run([sys.executable, p], cwd=tree, timeout=timeout,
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


def main():
    checks = {}
    tree = _tree()
    try:
        for promise, rel, anchor, repl, procedure in GUARDED:
            if not _baseline(tree, procedure):
                checks[f"[cannot run] {promise}"] = False
                print(f"      → {procedure} is not green on an untouched "
                      f"copy, so breaking things proves nothing")
                continue
            sane, why = _mutation_still_parses(rel, anchor, repl)
            if not sane:
                checks[f"[broken mutation] {promise}"] = False
                print(f"      → {why}")
                continue
            ok, note = _mutate(tree, rel, anchor, repl)
            if not ok:
                checks[f"[stale] {promise}"] = False
                print(f"      → {note}")
                continue
            red = _red(tree, procedure)
            _restore(tree, rel)
            if red is None:
                checks[f"[unrunnable] {promise}"] = False
                print(f"      → {procedure} did not finish")
                continue
            checks[promise] = red
            if not red:
                print(f"      → {rel}: the guard can go and "
                      f"{procedure} stays green")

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
        _drop(tree)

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
