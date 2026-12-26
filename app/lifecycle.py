"""Stop, start and restart a container — the part that is not a chat (#63).

Both bots carried their own copy of this: the three refusals, the two CLI
calls, the protect check that reads a label before it reads the toggle.
Two copies of a rule is two chances to word it differently, and they did:
one chat said "⏳ Updates in progress — stop refused so it can't interfere
with a running update. Try again once they finish." and the other said
"An update is running — `stop` is refused until it finishes." Same event,
same day, two answers depending on which app you happened to have open.

The refusals, in the order they are checked and for the reasons they
exist:

  * Never stop or restart Docksentry itself. PID 1 dies before the
    recreate can finish — the same class of accident as #16. `/selfupdate`
    is the supported way.
  * Never stop or restart the container that carries Docksentry's
    connection to the host (a socket proxy publishing the endpoint). The
    stop goes through it, and the host is gone until someone starts it
    there by hand (`endpoint_guard`).
  * Nothing on a host while an update flow runs there. A stop during
    the post-update health wait reads as unhealthy and triggers a
    rollback of a perfectly good update; a restart can land on a
    container that is mid stop/rename/recreate. The update machinery
    does not come through here, so this can never block an update's own
    steps. It is asked per host (`busy(host)`, the engine's
    `host_busy`): an update on one machine used to refuse a stop on
    every other one too. A flow that holds every host — the scheduled
    pass, a self-update, a cleanup — still refuses everywhere. One
    command asks each host once: a glob does not get a mixed answer
    because an update started halfway through it. This only looks; it
    takes no claim of its own.
  * Never stop a stop-protected container (#38) — typically the VPN or
    tunnel carrying the owner's remote access, i.e. the one whose loss
    also costs them the way back in. Restart stays allowed: brief
    downtime is acceptable, a permanent stop is the dangerous one.

Globs (#40, @LeeNX) live here rather than in one chat, which is why
Discord could not do `/stop web*` and Telegram could. Each match runs
through the same guards; nothing is exempt for being part of a batch.
"""

import fnmatch

from container_flags import Outcome, Reply, _is_local, resolve_container

#: Actions that could take Docksentry itself down with them.
_SELF_RISK = ("stop", "restart")


def is_glob(pattern):
    """True if this looks like a pattern rather than a (partial) name."""
    return any(c in (pattern or "") for c in "*?[")


def glob_filter(pattern, names):
    """The names in `names` that `pattern` matches, case-insensitively,
    sorted. The one glob rule: the two lookups below and Telegram's busy
    /update (which matches against the pending list, not a host) go
    through it."""
    pl = (pattern or "").lower()
    return sorted(n for n in names if fnmatch.fnmatch(n.lower(), pl))


def match_glob(pattern, *, backend, include_stopped=True):
    """Every container name matching `pattern`, case-insensitively.

    Stopped ones included by default — `/start web*` is only useful if it
    can see the containers that are not running. Our own `_old` rollback
    leftovers are filtered out: they are an implementation detail of the
    update path, and stopping one means nothing.
    """
    cmd = ["ps", "--format", "{{.Names}}"]
    if include_stopped:
        cmd.insert(1, "-a")
    try:
        result = backend.run(cmd)
    except Exception:
        return []
    names = [n.strip() for n in (getattr(result, "stdout", "") or "").strip().split("\n")
             if n.strip() and not n.strip().endswith("_old")]
    return glob_filter(pattern, names)


def match_glob_checked(pattern, *, backend, include_stopped=True,
                       timeout=None):
    """`match_glob`, but a host that did not answer says so.

    Returns `(names, failure)`. `failure` is the exception the backend
    raised, or `(returncode, stderr)` when the CLI exited non-zero; then
    `names` is [] and means "not asked", not "nothing matches".
    `match_glob` keeps folding both into [] for the callers that have
    not moved. `timeout` None leaves the CLI's own default.
    """
    from container_flags import _listed_names
    cmd = ["ps", "--format", "{{.Names}}"]
    if include_stopped:
        cmd.insert(1, "-a")
    try:
        result = (backend.run(cmd) if timeout is None
                  else backend.run(cmd, timeout=timeout))
    except Exception as e:                                  # noqa: BLE001
        return [], e
    rc = getattr(result, "returncode", 0)
    if rc != 0:
        return [], (rc, getattr(result, "stderr", "") or "")
    return glob_filter(pattern, _listed_names(result)), None


def is_protected(name, checker, store):
    """True if `name` must not be stopped.

    A `docksentry.protect` label on the container wins over the stored
    toggle (#42, @LeeNX): GitOps-style, the compose file is the source of
    truth for people who keep one. A failing inspect falls back to the
    toggle rather than to "not protected", so a flaky host can never
    accidentally unprotect the container you most wanted protected.
    """
    try:
        lab = checker.label_bool(checker.get_container_labels(name), "protect")
    except Exception:
        lab = None
    if lab is not None:
        return lab
    if store is None:
        return False
    try:
        return bool(store.is_protect_stop(name))
    except Exception:
        return False


def _once_per_host(busy):
    """`busy`, but each host is asked once for the whole command.

    Before the lock knew its hosts the question was one look per command,
    so a glob over twenty containers got one answer. Asked afresh per
    container, an update that starts (or ends) in the middle of `/restart
    web-*` would split the answer: the first restarted, the rest refused.
    The look is taken when a host is first asked about and kept."""
    if busy is None:
        return None
    seen = {}

    def ask(host):
        try:
            return seen[host]
        except KeyError:
            seen[host] = bool(busy(host))
            return seen[host]
        except TypeError:
            return busy(host)
    return ask


def _guard(action, name, checker, store, busy, host):
    """The refusal, or None. Order matters — see the module docstring.

    `busy` is the question "is an update running on this host?" and is
    asked about `host`, the one `name` lives on; None means nobody can
    be asked (no engine), and nothing is refused for an update."""
    if checker is None:
        return Reply("chan_no_backend_for", {"name": name}, ok=False)
    if action in _SELF_RISK:
        try:
            if checker._would_kill_self(name):
                return Reply("lifecycle_refused_self",
                             {"action": action, "name": name}, ok=False)
        except Exception:
            pass
        # Nor the container that carries our connection to this host: the
        # stop goes through it, and the host is gone for good. A restart
        # too — it is a stop first, and nobody has measured that the
        # daemon finishes it once the connection that asked for it dies.
        try:
            kind = checker.endpoint_check(name)
            if kind == "unsure":
                return Reply("endpoint_guard_unsure", {"name": name}, ok=False)
            head = checker.endpoint_head(name) if kind is not None else ""
            if head:
                return Reply("endpoint_guard_member",
                             {"name": name, "head": head}, ok=False)
            if kind is not None:
                return Reply(f"endpoint_guard_{action}", {"name": name},
                             ok=False)
        except Exception:
            pass
    if busy is not None and busy(host):
        return Reply("lifecycle_busy", {"action": action}, ok=False)
    if action == "stop" and is_protected(name, checker, store):
        return Reply("lifecycle_refused_protected", {"name": name}, ok=False)
    return None


def _run(action, name, checker, backend):
    """The CLI call itself. Returns a Reply.

    A cleanup that waits for the updates hears of it first
    (`cleanup_queue.touching`): a container stopped by hand is not a job
    that ended, and one started or restarted by hand has to come up
    before the rollback images go."""
    import cleanup_queue
    with cleanup_queue.touching(backend, name):
        return _verb(action, name, checker, backend)


def _verb(action, name, checker, backend):
    """`_run` without the word to the cleanup."""
    if action == "stop":
        ok, detail = checker._stop_container(name)
        if ok:
            return Reply("lifecycle_stopped", {"name": name})
        return Reply("lifecycle_stop_failed",
                     {"name": name, "error": str(detail)[:200]}, ok=False)

    if action == "start":
        argv, timeout, k_ok, k_bad = (["start", name], 30,
                                      "lifecycle_started",
                                      "lifecycle_start_failed")
    elif action == "restart":
        # Graceful stop + start, with a generous timeout: gitlab and
        # gluetun both take their time coming down.
        argv, timeout, k_ok, k_bad = (["restart", "-t", "30", name], 120,
                                      "lifecycle_restarted",
                                      "lifecycle_restart_failed")
    else:
        return Reply("chan_unknown_action", {"action": action}, ok=False)

    try:
        r = backend.run(argv, timeout=timeout)
    except Exception as e:
        return Reply(k_bad, {"name": name, "error": str(e)[:200]}, ok=False)
    if getattr(r, "returncode", 1) == 0:
        return Reply(k_ok, {"name": name})
    return Reply(k_bad, {"name": name,
                         "error": (getattr(r, "stderr", "") or "").strip()[:200]},
                 ok=False)


def plan(action, targets, *, backend_for, checker_for, store_for, partial,
         busy=None, defaulted_to_local=False):
    """What `act` WOULD do, without doing any of it.

    Returns `(outcome, work)`. `work` is a list of `(host, names)` for
    what would actually run; `outcome` carries whatever can already be
    answered — a container that does not exist, a glob that matches
    nothing, a stop that is going to be refused anyway.

    This exists so a confirmation asks about something real. Being asked
    "are you sure you want to stop gluetun?", pressing yes, and THEN
    being told gluetun is stop-protected is a worse answer than being
    told straight away — Discord got that right from the start and the
    core is where the rule belongs, now that both chats ask.

    The plan is not a promise. Between the question and the press a
    container can stop existing, an update can start, protection can be
    switched on. `act` re-runs every guard on the way through; this only
    decides whether asking is worth anyone's time.
    """
    if not (partial or "").strip():
        return Outcome((), Reply("lifecycle_usage", ok=False),
                       defaulted_to_local, False), []
    partial = partial.strip()
    busy = _once_per_host(busy)
    work, refusals = [], []

    if is_glob(partial):
        matched_any = False
        for host in targets:
            names = match_glob(partial, backend=backend_for(host))
            if not names:
                continue
            matched_any = True
            checker, store = checker_for(host), store_for(host)
            keep = []
            for name in names:
                # Guarded here too, so `/stop *` asks about the containers
                # it will actually stop and says up front which ones it
                # will not. Asking "stop 24 containers?" and then refusing
                # two of them after the press is the same bad answer the
                # single-container path already avoids.
                r = _guard(action, name, checker, store, busy, host)
                if r is None:
                    keep.append(name)
                else:
                    refusals.append(Reply(r.key, r.params, host=host,
                                          host_is_local=_is_local(host),
                                          ok=False))
            if keep:
                work.append((host, keep))
        if not matched_any:
            return Outcome((), Reply("glob_no_match", {"pattern": partial},
                                     ok=False), defaulted_to_local, False), []
        return Outcome(tuple(refusals), None, defaulted_to_local,
                       False), work

    first_err = None
    for host in targets:
        name, err = resolve_container(partial, backend=backend_for(host))
        if err:
            first_err = first_err or err
            continue
        r = _guard(action, name, checker_for(host), store_for(host),
                   busy, host)
        if r is not None:
            refusals.append(Reply(r.key, r.params, host=host,
                                  host_is_local=_is_local(host), ok=False))
            continue
        work.append((host, [name]))
    if not work:
        if refusals:
            # Every host refused, and for a reason worth saying now
            # rather than after a button press.
            return Outcome(tuple(refusals), None, defaulted_to_local,
                           False), []
        return Outcome((), first_err or Reply("resolve_not_found",
                                              {"name": partial}, ok=False),
                       defaulted_to_local, False), []
    return Outcome(tuple(refusals), None, defaulted_to_local, False), work


def confirm_question(action, work, *, partial):
    """The sentence a chat asks before it stops something.

    One `Reply`, so both chats ask it in the same words in the reader's
    own language, and neither invents its own phrasing for the same
    question.
    """
    names = [n for _host, ns in work for n in ns]
    if len(names) == 1:
        return Reply("chan_confirm_stop", {"name": names[0]})
    return Reply("confirm_stop_many",
                 {"count": len(names), "pattern": partial,
                  "names": ", ".join(f"`{n}`" for n in names[:12])
                           + (", …" if len(names) > 12 else "")})


def act(action, targets, *, backend_for, checker_for, store_for, partial,
        busy=None, defaulted_to_local=False):
    """Run `action` on whatever `partial` names — one container or a glob.

    Returns an `Outcome` of the same shape every other core module
    returns, so both chats render it through the renderer they already
    have.

    A glob that matches nothing on ANY host is one `glob_no_match`, not
    one per host: "no container called web* here, and none there either"
    is the same answer said twice.
    """
    if not (partial or "").strip():
        return Outcome((), Reply("lifecycle_usage", ok=False),
                       defaulted_to_local, False)
    partial = partial.strip()
    busy = _once_per_host(busy)

    replies = []
    changed = False

    if is_glob(partial):
        matched_any = False
        for host in targets:
            backend = backend_for(host)
            local = _is_local(host)
            names = match_glob(partial, backend=backend)
            if not names:
                continue
            matched_any = True
            checker, store = checker_for(host), store_for(host)
            replies.append(Reply("glob_action_header",
                                 {"action": action, "count": len(names),
                                  "pattern": partial},
                                 host=host, host_is_local=local))
            for name in names:
                r = _guard(action, name, checker, store, busy, host)
                if r is None:
                    r = _run(action, name, checker, backend)
                    changed = changed or r.ok
                # No host tag on the individual lines: the header above
                # already names the host, and repeating `@nas` on each of
                # twenty lines is the kind of thoroughness that makes a
                # report harder to read, not easier.
                replies.append(Reply(r.key, r.params, ok=r.ok))
        if not matched_any:
            return Outcome((), Reply("glob_no_match", {"pattern": partial},
                                     ok=False),
                           defaulted_to_local, False)
        return Outcome(tuple(replies), None, defaulted_to_local,
                       changed, grouped=True)

    resolved_any = False
    first_err = None
    for host in targets:
        backend = backend_for(host)
        local = _is_local(host)
        name, err = resolve_container(partial, backend=backend)
        if err:
            # Held back, not sent: on a multi-host install a container
            # lives on one box, so "not found" from the other two is
            # noise around the one real answer. Only if NO host has it
            # does the error become the answer.
            first_err = first_err or err
            continue
        resolved_any = True
        r = _guard(action, name, checker_for(host), store_for(host),
                   busy, host)
        if r is None:
            r = _run(action, name, checker_for(host), backend)
            changed = changed or r.ok
        replies.append(Reply(r.key, r.params, host=host, host_is_local=local,
                             ok=r.ok))
    if not resolved_any:
        return Outcome((), first_err or Reply("resolve_not_found",
                                              {"name": partial}, ok=False),
                       defaulted_to_local, False)
    return Outcome(tuple(replies), None, defaulted_to_local, changed)
