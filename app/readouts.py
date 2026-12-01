"""What the read-only answers say — decided once.

/groups, /events, /settings and /hosts; /audit, the dry run and
/checkimages.

The first four used to be assembled three times: Telegram, Discord and the
Web UI's event card each opened the event log, walked the groups and
picked the settings on their own. The other three were laid out in the
chat code, each chat its own copy: which audit section comes first
and when the "please report" line belongs, which update would go through
Compose, who restarts behind a group head, when the grace period gets a
line and when auto-cleanup is mentioned. Here they are data — plain lists
and frozen dataclasses, no Markdown, no HTML — and each channel only
renders them. The one exception is `event_text`: Telegram and the Web UI
word an event through the same `monitor_*` keys as the live alert, so the
translated sentence is part of what they share.

What a channel still decides on its own is what it always decided: its
markup, its headings, how long a message may get — and, for now, the few
places where the channels read the same data differently. Those are kept
as they were (the split changes nothing a user reads) and named where the
channel calls in.
"""
import json
import os
from dataclasses import dataclass


# ── /events ────────────────────────────────────────────────────────────
def read_events(path):
    """The monitor's event log as it is stored: the parsed JSON, whatever
    its shape. `[]` when there is no path, no file, or a file that does not
    parse — a stray non-UTF-8 byte included (`UnicodeDecodeError` is a
    `ValueError`), so one bad byte reads as no events rather than as a
    broken page.

    The shape is not checked here: Telegram, Discord and the Web UI
    guarded it differently before this was shared, and each still does it
    its own way at the call."""
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or []
    except (ValueError, OSError):
        return []


def entries(events):
    """The events that are objects; anything else in the list is left
    out."""
    return [e for e in events if isinstance(e, dict)]


def latest(events, limit):
    """The last `limit` events, newest first."""
    return list(reversed(events[-limit:]))


def event_text(t, ev):
    """An event in the words of its live alert (`monitor_<kind>`). An
    event no key fits — an unknown kind, a placeholder its detail does not
    fill — falls back to `kind: container`."""
    kind = ev.get("kind", "")
    try:
        return t(f"monitor_{kind}", name=ev.get("container", "?"),
                 **(ev.get("detail") or {}))
    except Exception:
        return f"{kind}: {ev.get('container', '?')}"


#: (resources key, i18n key) in the order the lines are shown. The memory
#: and CPU lists exist in two wordings, picked by `when` below.
_RESOURCE_LINES = (("host", "monitor_host_memory"),
                   ("load", "monitor_host_cpu"),
                   ("victim", "monitor_victim_usage"),
                   ("mem", "monitor_top_memory"),
                   ("cpu", "monitor_top_cpu"))


def resource_lines(ev):
    """What the host looked like around an event, as (i18n key, params)
    per line — the keys the alert uses, so the history and the alert
    cannot word it differently. Empty for an event without resources
    (older events, and kinds where they mean nothing).

    The top lists are either from the moment the container died or from
    the check right after (#66); events from before that carry no `at`
    and keep the death wording."""
    res = ev.get("resources") or {}
    when = "" if res.get("at", "death") == "death" else "_after"
    out = []
    for key, tkey in _RESOURCE_LINES:
        if not res.get(key):
            continue
        if key == "victim":
            out.append((tkey, {"state": res[key],
                               "name": ev.get("container", "?")}))
        elif key in ("host", "load"):
            out.append((tkey, {"state": res[key]}))
        else:
            out.append((tkey + when, {"list": res[key]}))
    # An idle host said out loud, so a row without the CPU line cannot be
    # mistaken for a lost measurement.
    if not res.get("cpu") and res.get("cpu_quiet"):
        out.append(("monitor_top_cpu_quiet" + when,
                    {"pct": res["cpu_quiet"]}))
    if res.get("oom_flag"):
        out.append(("monitor_oom_flag_" + res["oom_flag"], {}))
    return out


# ── /groups ────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class GroupRow:
    """One container group as the list shows it."""
    gid: str
    name: object                # as stored; the id when there is none
    members: tuple
    restart_dependents: bool

    @property
    def head(self):
        """The member the others follow — only in a group of two or
        more; a group of one has no head to speak of."""
        return self.members[0] if len(self.members) > 1 else None

    @property
    def followers(self):
        return self.members[1:] if len(self.members) > 1 else ()


def _row(gid, g):
    return GroupRow(gid, g.get("name", gid),
                    tuple(g.get("containers") or []),
                    bool(g.get("restart_dependents")))


def group_rows(store):
    """Every group of `store` (one host's view, #7), in stored order."""
    return [_row(gid, g) for gid, g in (store.get_groups() or {}).items()]


def resolve_group(store, arg):
    """A /groups argument to (group_id, group): the id or the display
    name, case-insensitively, else a unique partial match of either.
    (None, None) when nothing matches or the partial is ambiguous."""
    groups = store.get_groups() or {}
    if not groups:
        return None, None
    if arg in groups:
        return arg, groups[arg]
    al = arg.strip().lower()
    for gid, g in groups.items():
        if gid.lower() == al or (g.get("name", "") or "").lower() == al:
            return gid, g
    partial = [(gid, g) for gid, g in groups.items()
               if al in gid.lower() or al in (g.get("name", "") or "").lower()]
    return partial[0] if len(partial) == 1 else (None, None)


def is_remote(host):
    """True for a managed host that is not this machine. None — a
    single-host install, or the local host asked for by default — is
    local."""
    return host is not None and not getattr(host, "is_local", False)


@dataclass(frozen=True)
class GroupMember:
    name: str
    running: bool
    head: bool


@dataclass(frozen=True)
class GroupDetail:
    """One group in full: who is up, and whether the restart-dependents
    button is offered."""
    gid: str
    name: object
    restart_dependents: bool
    members: tuple              # of GroupMember
    offer_restart: bool


def group_detail(gid, group, running, *, remote):
    """The detail of `group` given the names `running` on its host.

    The button that restarts the dependents only for a local group of
    two or more with restart-dependents on. The cascade itself goes
    through the checker it is handed (`_restart_group_dependents`, since
    ca7e49d); what keeps the button local is its press: Telegram's
    `_cb_restart_deps` carries only the group id, looks the group up in
    the local store and runs it with the dispatcher's local checker, so
    offered for a remote group it would restart whatever carries those
    names here."""
    members = list(group.get("containers") or [])
    rd = bool(group.get("restart_dependents"))
    return GroupDetail(
        gid, group.get("name", gid), rd,
        tuple(GroupMember(m, m in running, i == 0 and len(members) > 1)
              for i, m in enumerate(members)),
        rd and len(members) > 1 and not remote)


# ── /settings ──────────────────────────────────────────────────────────
@dataclass(frozen=True)
class SettingsView:
    """The instance's effective settings. Pins and auto-updates are the
    ones the caller hands in — the whole store, every host's keys,
    because this answers how Docksentry is configured, not what is set on
    one box."""
    schedule: object
    language: object
    auto_selfupdate: bool
    debug: bool
    exclude: tuple
    pinned: tuple
    autoupdate: tuple
    hosts: tuple                # the managed hosts' names; () on one host


def settings_view(config, pinned, autoupdate, hosts=None):
    multi = bool(hosts) and getattr(hosts, "is_multi", False)
    return SettingsView(
        getattr(config, "cron_schedule", "?"),
        getattr(config, "language", "?"),
        bool(getattr(config, "auto_selfupdate", False)),
        bool(getattr(config, "debug", False)),
        tuple(getattr(config, "exclude_containers", None) or ()),
        tuple(pinned or ()),
        tuple(autoupdate or ()),
        tuple(hosts.names) if multi else ())


def maintenance_on(config):
    """Whether maintenance mode is on now; off when it cannot be read."""
    try:
        from maintenance import get_state
        return bool(get_state(config).get("active"))
    except Exception:
        return False


# ── /hosts ─────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class HostRow:
    name: str
    where: str                  # "local" for this machine, else its endpoint
    is_local: bool


def host_rows(hosts):
    """A row per managed host, in registry order — or None when only one
    host is managed, which is an answer of its own."""
    if not hosts or not getattr(hosts, "is_multi", False):
        return None
    return [HostRow(h.name, "local" if h.is_local else h.endpoint,
                    bool(h.is_local)) for h in hosts]


def hostcheck_target(hosts, typed):
    """What `/hosts check <typed>` dials. A managed host's name, in any
    case, stands for its endpoint (UX5: a dead host's sentence points
    here by name when it cannot say why) — only one that has an endpoint
    to dial; the local host has none. Anything else is taken as typed."""
    for h in (hosts or ()):
        if h.endpoint and h.name.lower() == typed.lower():
            return h.endpoint
    return typed


# ── /audit ─────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class SelfAudit:
    """`/audit` with no name: what Docksentry sees of itself. The counts
    are the headline; `findings` are `selfcheck`'s (kind, params) pairs
    worth saying — a readable Compose file is not one, there is nothing
    to do about it."""
    total: int
    ok: int
    wrong: int
    missing: int
    findings: tuple


def self_audit(checker):
    """The self-audit for the host `checker` looks at. The running
    containers are the ones looked at; a listing that fails is an empty
    one, so the report still says who we are and what we mount."""
    import selfcheck
    try:
        names = [c.get("name") for c in
                 (checker.get_running_containers() or [])
                 if c.get("name")]
    except Exception:                               # noqa: BLE001
        names = []
    state = selfcheck.collect(checker, names)
    total, ok, wrong, missing = selfcheck.summary(state)
    return SelfAudit(total, ok, wrong, missing,
                     tuple((kind, p) for kind, p in selfcheck.findings(state)
                           if kind != "compose_ok"))


#: (heading key, inspect block, findings key) in the order /audit lists
#: them: the fields skipped on purpose first, then the unknown ones.
_AUDIT_SECTIONS = (("audit_section_dropped", "HostConfig", "host_dropped"),
                   ("audit_section_host", "HostConfig", "host_unknown"),
                   ("audit_section_config", "Config", "config_unknown"))


@dataclass(frozen=True)
class AuditSection:
    key: str                    # the heading's i18n key
    block: str                  # "HostConfig" or "Config"
    fields: tuple


@dataclass(frozen=True)
class AuditReport:
    """`/audit <name>`: the sections that have fields in them, in order.

    `unknown` says whether the "please open an issue" line belongs: only
    under fields nobody has looked at. The skipped-on-purpose section is
    a statement of policy, and asking for reports about it invites
    issues that would be closed as intended."""
    sections: tuple             # of AuditSection, the empty ones left out
    unknown: bool

    @property
    def clean(self):
        return not self.sections


def audit_report(findings):
    """`container_flags.audit_container`'s findings as the report."""
    findings = findings or {}
    return AuditReport(
        tuple(AuditSection(key, block, tuple(findings.get(which) or ()))
              for key, block, which in _AUDIT_SECTIONS
              if findings.get(which)),
        bool(findings.get("host_unknown") or findings.get("config_unknown")))


# ── /checkimages ───────────────────────────────────────────────────────
def auto_cleanup_on(config):
    """Whether a disk warning cleans up on its own (DISK_WARN_AUTO_CLEANUP)."""
    return bool(getattr(config, "disk_warn_auto_cleanup", False))


@dataclass(frozen=True)
class Reclaim:
    """One host's `/checkimages` answer: what `/cleanup` could free."""
    bytes: int
    auto_cleanup: bool
    grace: object = None        # `grace_holds_back()`: (prunable, held, hours)

    @property
    def empty(self):
        """Nothing to free — the whole answer, no hints after it."""
        return self.bytes <= 0

    @property
    def held(self):
        """(held, of, grace hours) when the grace period keeps unused
        images back — why a cleanup can free 0 B after this said more —
        else None."""
        if not (self.grace and self.grace[1]):
            return None
        prunable, held, hours = self.grace
        return held, prunable + held, hours


def reclaim(free, auto_cleanup, grace=None):
    return Reclaim(free, bool(auto_cleanup), grace)


def cleanup_hint(total, auto_cleanup):
    """What a reply covering several hosts closes with: "auto" when a disk
    warning cleans up on its own, "manual" when `/cleanup` has to be run,
    None when there is nothing to free anywhere."""
    if total <= 0:
        return None
    return "auto" if auto_cleanup else "manual"


# ── the dry run ────────────────────────────────────────────────────────
@dataclass(frozen=True)
class DryRunStep:
    """What applying one pending update would do. `update` is the pending
    row itself, for the channel's own name, image, size and date."""
    update: dict
    compose_service: object     # the service `up -d` recreates; None: standalone
    dependents: tuple           # restarted after it
    major: object               # (current tag, candidate tag) held for a yes


def dry_run(updates, *, store_for, is_major):
    """The dry run for `updates`, in their order.

    `store_for(host)` is the host's state view — groups belong to a host
    (#7), so the local `plex`'s group must not describe the NAS's `plex`.
    `is_major(update)` is the engine's `(is_major, current, candidate)`;
    a lookup that raises is no major jump.

    The path is the update's own decision (`update_checker.compose_route`):
    Compose only for a local container whose every compose file is
    reachable from inside Docksentry, standalone otherwise.
    Dependents restart only behind the HEAD (position 0) of a group of
    two or more with restart_dependents on. A container in two groups is
    described by the one stored last."""
    from container_store import entry_host
    from update_checker import compose_route
    group_for = {}
    seen = set()
    for u in updates:
        host = entry_host(u)
        if host in seen:
            continue
        seen.add(host)
        for gid, g in (store_for(host).get_groups() or {}).items():
            members = g.get("containers") or []
            for pos, cname in enumerate(members):
                group_for[(host, cname)] = (
                    gid, pos, members, bool(g.get("restart_dependents")))
    steps = []
    for u in updates:
        name = u["name"]
        service = None
        if compose_route(entry_host(u), u.get("compose_project"),
                         u.get("compose_service"), u.get("compose_file"),
                         u.get("compose_dir"))[1] == "compose":
            service = u.get("compose_service")
        gp = group_for.get((entry_host(u), name))
        dependents = ()
        if gp and gp[1] == 0 and gp[3] and len(gp[2]) > 1:
            dependents = tuple(gp[2][1:])
        major = None
        try:
            jump, current, candidate = is_major(u)
            if jump:
                major = (current, candidate)
        except Exception:                           # noqa: BLE001
            pass
        steps.append(DryRunStep(u, service, dependents, major))
    return steps
