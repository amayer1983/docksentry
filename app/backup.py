"""One backup bundle, built in one place (#2, @famewolf).

The Web UI has been able to export this since v1.22.0, written the day
after he first lost a config. Since then he has asked for two more ways
to get at it, and both come from the same place he ended up in again on
16 August:

    I would REALLY REALLY like it if backups stored a local copy so
    restores are not dependent on another machine to get going again […]
    In every case I've lost a config having a copy in the docksentry
    container directory would have solved the issue.

and

    Can we get a /backup option in telegram that sends the backup as a
    file VIA telegram?

Both are the same bundle. It used to be assembled inline inside the HTTP
handler, which is fine for exactly one caller and wrong for three — the
second copy is the one that quietly stops matching the first.

Deliberately not included: `update_history.json` (large, and it
regenerates) and `pending_updates.json` (transient by definition).

Passwords, tokens and webhook addresses (`secret_settings`) are left out
unless the caller asks for them. The file a person downloads or gets in
a chat travels further than the data directory it came from; the copy
written next to the data keeps them, since that is the one a lost
settings.json comes back from.
"""

import json
import os
import re
import tempfile
from datetime import datetime

SCHEMA_VERSION = 1

#: Keep this many automatic copies. Small on purpose: these exist so a
#: wiped volume has *something* next to it, not as an archive.
KEEP = 5

#: The Web UI sign-in. A restore leaves both as they are while a password
#: is set.
SIGNIN_KEYS = ("web_password", "web_username")

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
#: A Docker container id as a hostname — 12 or 64 hex characters.
_CONTAINER_ID = re.compile(r"[0-9a-f]{12}|[0-9a-f]{64}")


def instance_slug(config):
    """A short name for this instance, for filenames.

    `BOT_LABEL` first: it is the value people already set to tell their
    instances apart in a shared Telegram group, so it is the one they
    will recognise on a file. Container hostname as the fallback, and
    an empty string when there is neither.
    """
    who = (getattr(config, "bot_label", "") or "").strip()
    if not who:
        host = os.environ.get("HOSTNAME", "").strip()
        # In a container HOSTNAME is usually the container id, and
        # `docksentry-backup-9cef9348bc8f-…` is no more use than no name
        # at all — worse, it looks like it means something. Only take a
        # hostname somebody chose. (Seen on this developer's own instance
        # the first time the file was written.)
        who = "" if _CONTAINER_ID.fullmatch(host) else host
    return _UNSAFE.sub("-", who).strip("-.")[:40]


def filename(config, when=None):
    """`docksentry-backup-<instance>-<timestamp>.json`.

    He backs three hosts up to one PC and ended up with three files
    called `docksentry-backup-20260816-15xxxx.json` and "no clue what
    host they are from" — and restoring the wrong one puts another
    machine's groups and pins on this one. With neither a label nor a
    hostname, the old name is kept.
    """
    stamp = (when or datetime.now()).strftime("%Y%m%d-%H%M%S")
    who = instance_slug(config)
    return f"docksentry-backup-{who + '-' if who else ''}{stamp}.json"


def build(config, store, version, when=None, secrets=False):
    """Everything worth keeping, as a dict.

    Without `secrets`, the settings leave out every secret and
    `secrets_omitted` names them; with it, nothing is left out and the
    list is empty. A bundle without that field is older than the rule
    and is whole."""
    bundle = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": (when or datetime.now()).isoformat(timespec="seconds"),
        "docksentry_version": version,
        "instance": instance_slug(config),
        "settings": {},
        "pinned": [],
        "autoupdate": [],
        "ask_major": [],
        "groups": {},
        "notes": {},
        "links": {},
        "update_windows": {},
        # The hosts this bundle speaks for. Restore uses it as the
        # boundary of what the bundle may overwrite: state for a host
        # the bundle never saw is kept, not wiped (#2 — a single-host
        # bundle imported into famewolf's multi-host instance used to
        # silently erase every dock8520/ entry). Older bundles lack the
        # field; restore infers it from the keys instead.
        "hosts": [],
        "secrets_omitted": [],
    }
    # Settings come off disk rather than off the live config: the file
    # holds what was actually saved, while the object also carries every
    # env-seeded default. Restoring the latter onto another host would
    # hand it that host's environment, frozen.
    settings_file = getattr(config, "settings_file", "")
    if settings_file and os.path.exists(settings_file):
        try:
            with open(settings_file, encoding="utf-8") as f:
                bundle["settings"] = json.load(f)
        except (IOError, ValueError):
            pass
    if not secrets:
        from secret_settings import split_secrets
        if isinstance(bundle["settings"], dict):
            bundle["settings"], bundle["secrets_omitted"] = split_secrets(
                bundle["settings"])
        else:
            bundle["settings"] = {}
    from container_store import LOCAL_HOST
    bundle["hosts"] = [LOCAL_HOST] + [
        h.get("name") for h in (getattr(config, "docker_hosts", None) or [])
        if isinstance(h, dict) and h.get("name")]
    bundle["pinned"] = store.get_pinned()
    bundle["autoupdate"] = store.get_autoupdate()
    bundle["ask_major"] = store.get_ask_before_major()
    bundle["groups"] = store.get_groups()
    bundle["notes"] = store.get_notes()
    bundle["links"] = store.get_links()
    bundle["update_windows"] = store.get_update_windows()
    return bundle


def payload(config, store, version, when=None, secrets=False):
    """The bundle as bytes, ready to send or write."""
    return json.dumps(build(config, store, version, when, secrets=secrets),
                      indent=2, ensure_ascii=False).encode("utf-8")


def local_dir(config):
    return os.path.join(getattr(config, "data_dir", "/data"), "backups")


def write_local(config, store, version, keep=KEEP, when=None):
    """Drop a copy next to the data and prune the old ones.

    Returns the path written, or "" if it could not be written — a
    failure here must never take down whatever triggered it.

    The obvious objection is that a backup living in the volume it is
    backing up protects against nothing. It does protect against the
    thing that actually keeps happening: a *container* recreated onto a
    fresh anonymous volume with the real directory sitting there intact,
    a settings.json lost while the rest of the directory survives, or a
    restore attempted from a laptop that is not to hand. It is not a
    substitute for the file you keep somewhere else, and does not claim
    to be.
    """
    directory = local_dir(config)
    try:
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, filename(config, when))
        # Whole, secrets included: this copy is what a lost settings.json
        # is restored from, and it lives next to that file at the same
        # 0600.
        data = payload(config, store, version, when, secrets=True)
        # Unique temp name, and 0600. Two separate findings from the
        # 18.10.2026 audit meeting in four lines:
        #
        # `<path>.tmp` is shared by every writer, so two backups
        # starting together wrote into one file and `os.replace`
        # published the mixture — the same defect as in
        # `container_store.atomic_write_json`, a second copy of it.
        #
        # And the bundle holds every channel credential this install
        # has, while being written with the umask default — in
        # practice 0644, next to a `settings.json` deliberately kept at
        # 0600. `mkstemp` creates at 0600 and `os.replace` keeps the
        # mode, so the permission comes from the same change.
        fd, tmp = tempfile.mkstemp(dir=directory,
                                   prefix=os.path.basename(path) + ".",
                                   suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                # Synced like every state write: the copy exists for
                # the day the rest is lost, a power cut included.
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            from container_store import sync_dir
            sync_dir(directory)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError:
        return ""
    prune(directory, keep)
    return path


_STAMP = re.compile(r"(\d{8}-\d{6})\.json$")


def _by_age(directory, names):
    """`names` oldest first, by the timestamp in the name.

    Not by the name itself. The instance part comes before the time, so
    once BOT_LABEL changed the old name sorted after the new one: six
    August copies of `zeus` and three October ones of `atlas`, and
    `prune(keep=5)` removed the three new ones (measured 29.11.2026). The
    same volume holds both names after a rename, so it does happen. A
    name without a timestamp goes by the file's modification time.
    """
    def _key(name):
        m = _STAMP.search(name)
        if m:
            return m.group(1), name
        try:
            when = datetime.fromtimestamp(
                os.path.getmtime(os.path.join(directory, name)))
        except OSError:
            when = datetime.fromtimestamp(0)
        return when.strftime("%Y%m%d-%H%M%S"), name
    return sorted(names, key=_key)


def prune(directory, keep=KEEP):
    """Keep the newest `keep` backups, delete the rest. Returns removed."""
    try:
        names = _by_age(directory, [n for n in os.listdir(directory)
                                    if n.startswith("docksentry-backup-")
                                    and n.endswith(".json")])
    except OSError:
        return []
    removed = []
    for name in names[:-keep] if keep > 0 else names:
        try:
            os.unlink(os.path.join(directory, name))
            removed.append(name)
        except OSError:
            pass
    return removed


def newest_local(config):
    """The most recent local copy, or "" — for offering a restore."""
    directory = local_dir(config)
    try:
        names = _by_age(directory, [n for n in os.listdir(directory)
                                    if n.startswith("docksentry-backup-")
                                    and n.endswith(".json")])
    except OSError:
        return ""
    return os.path.join(directory, names[-1]) if names else ""


#: Every file the bundle is built from. Used to answer "has anything
#: changed since the last copy?" without reading them all.
STATE_FILES = ("settings.json", "groups.json", "pinned_containers.json",
               "autoupdate_containers.json", "ask_before_major.json",
               "container_notes.json", "container_links.json",
               "update_windows.json")


def state_mtime(config):
    """When any of the backed-up files last changed. 0 if none exist."""
    data_dir = getattr(config, "data_dir", "/data")
    newest = 0.0
    for name in STATE_FILES:
        try:
            newest = max(newest, os.path.getmtime(os.path.join(data_dir, name)))
        except OSError:
            continue
    return newest


def write_local_if_stale(config, store, version, max_age_hours=12,
                         min_gap_seconds=300, keep=KEEP, when=None):
    """A copy when there is something new to copy, and not more often.

    Two guards, and both are there because the naive version fails:

    * **Age.** Restart loops are real — a bad compose value, a container
      failing its healthcheck — and a copy per boot walks the whole
      retention window in minutes, leaving five backups of the same
      broken minute and nothing older.

    * **Change.** Age alone is worse, and this was caught in testing
      rather than reasoned about: a fresh install writes a copy on its
      first boot, when nothing has been configured yet and `settings`
      is empty. Configure everything an hour later, lose settings.json,
      restart — and the copy being kept is the empty one from before you
      started. It restored nothing, correctly, and looked like the whole
      feature was broken. So a copy is also written whenever the state
      has changed since the last one, with a short gap so that a burst
      of saves produces one file rather than ten.

    Returns the path written, or "" when there was nothing to do.
    """
    now = (when or datetime.now()).timestamp()
    newest = newest_local(config)
    if newest:
        try:
            taken = os.path.getmtime(newest)
        except OSError:
            taken = 0.0
        age = now - taken
        changed_since = state_mtime(config) > taken
        # The gap exists to collapse a burst of saves into one file, so
        # it belongs on the request path and not on a boot. Callers that
        # cannot burst pass 0 — a startup blocked for five minutes after
        # an unrelated recent copy is how a genuinely needed one gets
        # skipped, which is exactly what happened the first time this was
        # tried against a real container.
        if min_gap_seconds and age < min_gap_seconds:
            return ""
        if age < max_age_hours * 3600 and not changed_since:
            return ""
    return write_local(config, store, version, keep=keep, when=when)


def bundle_hosts(bundle):
    """The hosts a bundle speaks for, lowercased, always including local.

    Newer bundles carry a `hosts` list. Older ones are inferred from
    their keys: a plain `nginx` is local, a `dock8520/nginx` names its
    host. The inference errs in the safe direction — a host the bundle
    managed but had no entries for is treated as not covered, so a
    restore keeps that host's current state instead of clearing it.
    Staleness is recoverable; a wipe is not.
    """
    from container_store import split_host_key, LOCAL_HOST
    declared = bundle.get("hosts")
    if isinstance(declared, list) and declared:
        return {str(h).strip().lower() for h in declared
                if isinstance(h, str) and h.strip()} | {LOCAL_HOST}
    hosts = {LOCAL_HOST}
    for section in ("pinned", "autoupdate", "ask_major"):
        for key in bundle.get(section) or []:
            if isinstance(key, str):
                hosts.add(split_host_key(key)[0])
    for section in ("notes", "links", "update_windows"):
        entries = bundle.get(section)
        if isinstance(entries, dict):
            for key in entries:
                hosts.add(split_host_key(str(key))[0])
    for group in (bundle.get("groups") or {}).values():
        if isinstance(group, dict):
            for key in group.get("containers") or []:
                if isinstance(key, str):
                    hosts.add(split_host_key(key)[0])
    return hosts


def restore(bundle, config, store, persistent_keys, open_choice=False,
            t=None):
    """Apply a backup bundle. Returns (restored, errors, dropped_links).

    Lifted verbatim out of the Web UI's import endpoint when Telegram
    needed the same thing (#2, @NotRetarded: "I'd love to see if it's
    possible to perform a /restore for Telegram by attaching that file").
    One implementation with two callers, rather than a second one that
    starts identical and quietly stops being.

    The care in here is not decoration. Settings go through the
    PERSISTENT_KEYS allow-list so a bundle cannot inject arbitrary
    attributes, and links go through the same validator the live write
    path uses — a backup is a file, not a trusted channel, and nothing
    about "the user picked it" says the user wrote it. Rejects are
    counted rather than swallowed, because a restore that reports
    success while quietly losing entries is worse than one that fails.

    `open_choice` lets the bundle's "no password" choice from the setup
    wizard (`web_auth_disabled`) come along. It is not on the allow-list
    and only the Web import passes it, and only on an instance that is
    open right now (`web_ui.open_right_now`). The chats stay without it:
    a chat user is not behind the Web UI's lock and must not be able to
    open it with a file.

    `t` is the caller's translator: the notes this adds to `restored`
    and `errors` go into its reply, so they are in its language. Without
    one, the instance's language at the time the note is written.

    All or nothing (29.11.2026). Every file is planned first, from the
    bundle held to the setters' own rules — a note kept to 2000
    characters, a group's wait to 0–600, a container in one group, a
    window that `is_window_open` can read, a setting of the right type
    (`config.check_restored`) — and what cannot be used is left out and
    counted in `errors`; only an allow list of no names over one that
    lets everyone in comes in as it is, since leaving it out would keep
    the gate open. Anything else the plan raises stops the restore as
    `RestoreFailed` before a byte is written. Then the files are
    written, under their locks.
    If one write fails, every file already written goes back to what it
    was, the settings in memory and on disk too, and `RestoreFailed`
    says which file. Before, the saves printed their OSError and carried
    on: a read-only data directory answered "restored: pinned, notes,
    update_windows" with nothing on disk (measured), and a failure in
    the middle left half a backup over half the old state.
    """
    def _say(key, **kw):
        if t is not None:
            return t(key, **kw)
        from i18n import get_translator
        return get_translator(getattr(config, "language", "en")
                              or "en")(key, **kw)

    restored = []
    errors = []
    dropped_links = 0   # links rejected by is_safe_link (#52)

    # The boundary of the overwrite (#2): a bundle replaces state only
    # for hosts it speaks for. Everything the current instance knows
    # about OTHER hosts is carried over untouched — famewolf restoring
    # a bundle from before his multi-host setup must not lose every
    # dock8520/ pin, group and note to it. Kept entries are counted and
    # said, because a restore that silently decides what survives is
    # only one step better than one that silently wipes.
    from container_store import split_host_key, path_lock
    covered = bundle_hosts(bundle)
    kept = {}   # host -> how many current entries were preserved

    def _keep_list(bundle_items, current):
        merged = list(bundle_items)
        for key in current or []:
            host = split_host_key(str(key))[0]
            if host not in covered and key not in merged:
                merged.append(key)
                kept[host] = kept.get(host, 0) + 1
        return merged

    def _keep_dict(bundle_items, current):
        merged = dict(bundle_items)
        for key, value in (current or {}).items():
            host = split_host_key(str(key))[0]
            if host not in covered and key not in merged:
                merged[key] = value
                kept[host] = kept.get(host, 0) + 1
        return merged

    left_out = {}   # section -> entries that could not be used

    def _skip(section):
        left_out[section] = left_out.get(section, 0) + 1

    # Every store file this may write, locked for the whole of it so a
    # toggle in between cannot be lost under the restore or half-undone
    # by a rollback. Sorted, so two restores take them in one order.
    files = [getattr(store, a, None) for a in (
        "pinned_file", "autoupdate_file", "ask_before_major_file",
        "groups_file", "notes_file", "links_file", "update_windows_file")]
    locks = [path_lock(p) for p in sorted({f for f in files if f})]
    for lock in locks:
        lock.acquire()
    planned = False   # True from the first write on
    try:
        # ── plan ────────────────────────────────────────────────────
        settings_plan = None   # (values, signin_kept, open_choice, from_env)
        if isinstance(bundle.get("settings"), dict):
            from config import check_restored, env_allow_kept, UNUSABLE
            # While a password is set, the sign-in stays as it is on all
            # three doors: changing it takes the current password, under
            # Settings, and a file is not that. Without one, the bundle's
            # comes along as before.
            keep_signin = bool(getattr(config, "web_password", "") or "")
            signin_kept = False
            values = {}
            unusable = []
            as_is = []
            from_env = []   # (key, value) where the environment's names stand in
            for key, value in bundle["settings"].items():
                if key in persistent_keys:
                    if keep_signin and key in SIGNIN_KEYS:
                        signin_kept |= value != getattr(config, key, None)
                        continue
                    # An allow list of no names over an empty one comes
                    # in as it is: leaving it out would let everyone in.
                    got, _note, raw = check_restored(
                        key, value, getattr(config, key, None))
                    if raw:
                        as_is.append(key)
                    elif got is UNUSABLE:
                        unusable.append(key)
                        continue
                    # A saved empty allow list does not override the
                    # environment's names (config.env_allow_kept).
                    # The mark is put on the config when the values are
                    # applied below, and taken back with them on a rollback.
                    values[key] = env_allow_kept(
                        key, got,
                        (getattr(config, "_env_seeded", None) or {}).get(key))
                    if values[key] is not got:
                        from_env.append((key, got))
            if unusable:
                errors.append(_say("restore_settings_unusable",
                                   keys=", ".join(sorted(unusable))))
            if as_is:
                errors.append(_say("restore_settings_as_is",
                                   keys=", ".join(sorted(as_is))))
            settings_plan = (values, signin_kept,
                             open_choice and bundle["settings"].get(
                                 "web_auth_disabled") is True, from_env)

        writes = []   # (label, path, save) in the order they are written
        if isinstance(bundle.get("pinned"), list):
            data = _keep_list(
                [str(x) for x in bundle["pinned"] if isinstance(x, str)],
                store.get_pinned())
            writes.append(("pinned", getattr(store, "pinned_file", None),
                           lambda d=data: store.save_pinned(d)))
        if isinstance(bundle.get("autoupdate"), list):
            data = _keep_list(
                [str(x) for x in bundle["autoupdate"] if isinstance(x, str)],
                store.get_autoupdate())
            writes.append(("autoupdate", getattr(store, "autoupdate_file",
                                                 None),
                           lambda d=data: store.save_autoupdate(d)))
        if isinstance(bundle.get("ask_major"), list):
            # No public save_ask_before_major — write through the same
            # _save the toggle uses.
            data = _keep_list(
                [str(x) for x in bundle["ask_major"] if isinstance(x, str)],
                store.get_ask_before_major())
            writes.append(("ask_major", store.ask_before_major_file,
                           lambda d=data: store._save(
                               store.ask_before_major_file, d)))
        if isinstance(bundle.get("groups"), dict):
            # Groups are keyed by id, not by host — a current group
            # survives when the bundle does not have its id AND every
            # container in it lives on an uncovered host. A group the
            # bundle knows, or one that mixes covered containers in, is
            # the bundle's to define. Each one held to `save_group`'s
            # rules: a name, member names, a wait of 0–600, a container
            # in one group only (the first that names it).
            merged_groups = {}
            taken = set()
            for gid, group in bundle["groups"].items():
                if not isinstance(group, dict):
                    _skip("groups")
                    continue
                members = group.get("containers")
                if not isinstance(members, list):
                    if members is not None:
                        _skip("groups")
                    members = []
                names = []
                for c in members:
                    c = c.strip() if isinstance(c, str) else ""
                    if not c:
                        _skip("groups")
                    elif c in taken:
                        _skip("groups")
                    elif c not in names:
                        names.append(c)
                # Emptied by the one-group rule: gone, as `save_group`
                # drops a group it empties. One that came empty stays.
                if members and not names:
                    continue
                taken.update(names)
                try:
                    wait = max(0, min(int(group.get("wait_seconds", 30)),
                                      600))
                except (ValueError, TypeError):
                    wait = 30
                name = group.get("name")
                clean = dict(group, containers=names, wait_seconds=wait,
                             name=(name.strip() if isinstance(name, str)
                                   and name.strip() else str(gid)))
                if "restart_dependents" in group:
                    clean["restart_dependents"] = bool(
                        group["restart_dependents"])
                merged_groups[str(gid)] = clean
            for gid, group in (store.get_groups() or {}).items():
                if gid in merged_groups or not isinstance(group, dict):
                    continue
                members = [str(c) for c in (group.get("containers") or [])]
                if members and all(split_host_key(c)[0] not in covered
                                   for c in members):
                    merged_groups[gid] = group
                    for c in members:
                        kept[split_host_key(c)[0]] = (
                            kept.get(split_host_key(c)[0], 0) + 1)
            writes.append(("groups", store.groups_file,
                           lambda d=merged_groups: store._save_dict(
                               store.groups_file, d)))
        if isinstance(bundle.get("notes"), dict):
            # Text, stripped, at most 2000 characters, and an empty one
            # not stored — what `set_note` does.
            clean_notes = {}
            for k, v in bundle["notes"].items():
                if not isinstance(v, str):
                    _skip("notes")
                    continue
                if v.strip():
                    clean_notes[str(k)] = v.strip()[:2000]
            data = _keep_dict(clean_notes, store.get_notes())
            writes.append(("notes", store.notes_file,
                           lambda d=data: store._save_dict(
                               store.notes_file, d)))
        if isinstance(bundle.get("links"), dict):
            # Links are the one section that gets rendered as an
            # `<a href>` (#52) — everything else in a bundle ends
            # up as escaped text. Writing them through _save_dict
            # raw bypassed set_link and therefore the validator,
            # so a hand-edited backup file could plant
            # `javascript:…` in container_links.json and have the
            # Web UI hand it to the browser on the next render.
            # A backup is a file, not a trusted channel: it
            # arrives over an unauthenticated-by-content upload
            # and nothing about "the user picked it" says the
            # user wrote it.
            #
            # Every entry goes through the same is_safe_link the
            # live write path uses. Rejects are dropped and
            # COUNTED — swallowing them silently would restore a
            # bundle "successfully" while quietly losing data the
            # user believes is back.
            from container_store import is_safe_link as _is_safe_link
            clean_links = {}
            for k, v in bundle["links"].items():
                if isinstance(k, str) and isinstance(v, str) and _is_safe_link(v.strip()):
                    clean_links[k] = v.strip()
                else:
                    dropped_links += 1
            data = _keep_dict(clean_links, store.get_links())
            # The import toast prints `restored` verbatim, so the
            # count has to travel inside it to be seen at all.
            writes.append(("links" if not dropped_links
                           else f"links ({dropped_links} unsafe dropped)",
                           store.links_file,
                           lambda d=data: store._save_dict(
                               store.links_file, d)))
        if isinstance(bundle.get("update_windows"), dict):
            # Read the way `is_window_open` reads one and stored the way
            # `set_update_window` stores one. A window that cannot be
            # read is left out and counted, not written as it was.
            from update_window import readable_window
            clean_windows = {}
            for k, v in bundle["update_windows"].items():
                w = readable_window(v)
                if w is None:
                    _skip("update_windows")
                else:
                    clean_windows[str(k)] = w
            data = _keep_dict(clean_windows, store.get_update_windows())
            writes.append(("update_windows", store.update_windows_file,
                           lambda d=data: store._save_dict(
                               store.update_windows_file, d)))

        # ── write, or put everything back ───────────────────────────
        # What every file holds now, before anything is written — the
        # rollback writes these bytes back, or removes a file that was
        # not there. One that cannot even be read stops the restore here,
        # with nothing changed.
        settings_file = getattr(config, "settings_file", "") or ""
        seen_file = getattr(config, "settings_seen_file", "") or ""
        # The setup state goes back with them: a restore that brought a
        # password and then failed must not leave the instance "set up"
        # without one, which is the lock.
        state_file = getattr(config, "setup_state_file", "") or ""
        snapshot = {}       # path -> bytes before, None if missing
        attrs = {}          # config attribute -> value before
        paths = ([settings_file, seen_file, state_file]
                 if settings_plan is not None
                 else []) + [path for _l, path, _s in writes]
        for path in paths:
            if path and path not in snapshot:
                try:
                    snapshot[path] = _read_bytes(path)
                except OSError:
                    raise RestoreFailed(_say("restore_write_failed",
                                             file=os.path.basename(path)))

        planned = True
        failed = None
        if settings_plan is not None:
            values, signin_kept, opened, from_env = settings_plan
            marks_before = set(getattr(config, "_allow_from_env", ()))
            for key, got in from_env:
                env_allow_kept(key, got, (getattr(config, "_env_seeded", None)
                                          or {}).get(key), config)
            # web_auth_disabled always: save_persistent turns it off as
            # soon as a password is in force, so a bundle with a password
            # changes it even when it does not carry it.
            for key in list(values) + ["web_auth_disabled"]:
                attrs[key] = getattr(config, key, _MISSING)
            for key, value in values.items():
                setattr(config, key, value)
            if opened:
                # A password in the bundle still wins: save_persistent
                # drops the choice as soon as one is in force.
                config.web_auth_disabled = True
            if config.save_persistent() is False:
                failed = os.path.basename(settings_file) or "settings.json"
            else:
                restored.append("settings")
                if signin_kept:
                    restored.append(_say("restore_signin_kept"))
                # A bundle exported without its secrets leaves the ones
                # set here alone — nothing in it says to clear them.
                # What is not set here either is named, so nobody
                # wonders later why a channel went quiet.
                omitted = bundle.get("secrets_omitted")
                if isinstance(omitted, list) and omitted:
                    names = sorted({k for k in omitted
                                    if isinstance(k, str)
                                    and k in persistent_keys})
                    missing = [k for k in names
                               if not getattr(config, k, None)]
                    restored.append(_say("restore_secrets_kept"))
                    if missing:
                        errors.append(_say("restore_secrets_missing",
                                           keys=", ".join(missing)))
        for label, path, save in writes if failed is None else ():
            if save() is False:
                failed = os.path.basename(path or label)
                break
            restored.append(label)

        if failed is not None:
            if settings_plan is not None:
                config._allow_from_env = marks_before
            for key, value in attrs.items():
                if value is _MISSING:
                    try:
                        delattr(config, key)
                    except AttributeError:
                        pass
                else:
                    setattr(config, key, value)
            not_back = []
            # Only a file that differs from what it held before goes back.
            # Putting back every file read was a second write per file: on
            # a read-only data directory the first save failed with
            # nothing changed, every put-back failed as well, and the
            # answer was "only partly undone … may still hold the
            # backup's data" about files nobody had touched (measured).
            for path, data in snapshot.items():
                try:
                    if _read_bytes(path) == data:
                        continue
                except OSError:
                    pass
                try:
                    _put_back(path, data)
                except OSError:
                    not_back.append(os.path.basename(path))
            if not_back:
                raise RestoreFailed(_say("restore_rollback_failed",
                                         file=failed,
                                         files=", ".join(not_back)))
            raise RestoreFailed(_say("restore_write_failed", file=failed))
    except RestoreFailed:
        raise
    except Exception as exc:
        if planned:
            raise
        # Up to here nothing is written. A value the plan did not expect
        # stops the restore with a sentence, not with the exception —
        # measured on 1e52ca1: a scalar allow list in force gave a
        # TypeError, a group's wait of Infinity an OverflowError. The log
        # gets the kind and the spot, not the value (it may be a secret).
        import traceback
        spot = traceback.extract_tb(exc.__traceback__)[-1]
        print(f"Restore stopped while checking the backup: "
              f"{type(exc).__name__} at {os.path.basename(spot.filename)}:"
              f"{spot.lineno} — nothing written.", flush=True)
        raise RestoreFailed(_say("restore_check_failed")) from exc
    finally:
        for lock in reversed(locks):
            lock.release()

    for section in ("notes", "groups", "update_windows"):
        if left_out.get(section):
            errors.append(_say("restore_left_out", section=section,
                               n=left_out[section]))
    if dropped_links:
        errors.append(
            f"links: {dropped_links} entry/entries rejected by the "
            f"URL validator (not http/https, or unsafe characters)")

    if kept:
        total = sum(kept.values())
        hosts_txt = ", ".join(sorted(kept))
        restored.append(f"kept {total} current entr"
                        f"{'y' if total == 1 else 'ies'} for "
                        f"{hosts_txt} (not covered by this bundle)")
    # Hosts the bundle speaks for that this instance does not manage —
    # a multi-host bundle imported into a smaller install. Restored as
    # data (they take effect if the host is added), said as a warning.
    from container_store import LOCAL_HOST
    managed = {LOCAL_HOST} | {
        str(h.get("name", "")).strip().lower()
        for h in (getattr(config, "docker_hosts", None) or [])
        if isinstance(h, dict)}
    foreign = sorted(h for h in covered - managed if h)
    if foreign:
        errors.append(
            f"bundle carries entries for host(s) this instance does not "
            f"manage: {', '.join(foreign)} — restored anyway; they take "
            f"effect if the host is added to DOCKER_HOSTS")
    return restored, errors, dropped_links


class RestoreFailed(Exception):
    """A restore that stopped: a write failed and every file written
    before it was put back — or, when putting one back failed too, the
    message names it. The message is the caller's sentence, in the
    caller's language, and the chat doors pass it on whole."""


_MISSING = object()


def _read_bytes(path):
    """A file's bytes, or None when there is none."""
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _put_back(path, data):
    """Return `path` to `data` (bytes), or remove it when `data` is None.
    Atomic like every other write here, and 0600 like them."""
    if data is None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        return
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=directory,
                               prefix=os.path.basename(path) + ".",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
