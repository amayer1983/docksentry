"""Which of the updates a scheduled pass found it applies by itself.

The scheduler hands every host's updates to `handle_autoupdates`, and the
first thing that does is sort them: what goes in unattended, what waits
for its maintenance window, what an update policy or a minimum image age
holds back, and what is only reported. That sorting used to sit inside
Telegram's method, next to the messages about it. It is a decision about
containers, not about Telegram, so it is here (core split, K5); the bot
says what came out of it.

Neutral: no words, no markup, no lock. The store, the policy and the age
gate come in from the caller, because tests and the bot shadow them on
the instance (`bot._policy_decision = …`) and the order they are asked
in is part of what a pass does: every update's label first, then the
windows, then policy and age per container, exactly as before.
"""
import collections


#: What `select` sorted a batch into. Lists, in the order of `updates`:
#:
#:   candidates     auto-update by label, the per-host list or AUTO_UPDATE_ALL
#:   window_closed  candidates whose maintenance window is closed right now
#:   policy_held    (update, level, old, new) the update policy caps
#:   age_held       (update, days_old, required) too fresh to apply
#:   apply          what the pass updates by itself
#:   manual         everything that is not a candidate: only reported
AutoPick = collections.namedtuple(
    "AutoPick",
    "candidates window_closed policy_held age_held apply manual")


def select(updates, *, checker, store_for, host_of, all_auto, policy_of,
           age_of):
    """Sort one batch of `updates` for an unattended pass.

    `store_for(host)` is that host's store (its auto-update list and its
    windows, read once per host and only when needed), `host_of(update)`
    the host an update belongs to, `policy_of(update)` the policy gate's
    `(level, old, new)` or None, `age_of(update)` the age gate's
    `(days_old, required)` or None. `checker` reads the
    `docksentry.auto` label and may be None.

    The scheduler calls this once per managed host (#7), but each update
    is resolved to its own host rather than assumed: the auto-update
    list and the windows consulted are that host's — turning auto-update
    on for `nginx` on the NAS must not start auto-updating the local
    `nginx` too. The cost is one cached lookup, and it stays correct if
    a caller ever hands over a mixed batch.
    """
    from update_window import is_window_open

    _state = {}

    def _state_of(u):
        """(auto-update list, maintenance windows) for this update's host."""
        h = host_of(u)
        if h not in _state:
            s = store_for(h)
            _state[h] = (s.get_autoupdate(), s.get_update_windows())
        return _state[h]

    # AUTO_UPDATE_ALL (#45, @NotRetarded): treat *every* checked container
    # as auto-update, not just the per-container opt-ins. Pinned/excluded
    # and label-opt-out containers never reach `updates` in the first
    # place, so this only auto-applies things that were already going to
    # be reported. Off by default — the per-container list still rules.
    def _effective_auto(u):
        """Auto-update this container? A `docksentry.auto` label wins
        over both the stored per-container toggle and AUTO_UPDATE_ALL
        (#42, @LeeNX — compose file as source of truth): `auto=false`
        keeps a container manual even under AUTO_UPDATE_ALL, `auto=true`
        opts it in without touching the Web UI. No label → previous
        behaviour."""
        # The container that carries Docksentry's connection to its host
        # (`endpoint_guard`) is never applied unattended, whatever asks
        # for it: its update is refused anyway, every pass.
        if u.get("endpoint_guard"):
            return False
        lab = None
        if checker is not None:
            try:
                lab = checker.label_bool(
                    checker.get_container_labels(u["name"]), "auto")
            except Exception:
                lab = None
        if lab is not None:
            return lab
        return all_auto or u["name"] in _state_of(u)[0]

    auto_candidates = [u for u in updates if _effective_auto(u)]
    # Filter out containers whose maintenance window is closed right now
    skipped_window = [u for u in auto_candidates
                      if not is_window_open(_state_of(u)[1].get(u["name"]))]
    auto_updates = [u for u in auto_candidates if u not in skipped_window]

    # Per-container update policy (v1.53.0, roadmap #2 —
    # @NotRetarded/@famewolf): cap which semver bump levels auto-apply.
    # A policy-blocked update is held back from auto (but stays in
    # pending and is surfaced by the caller), exactly like the ask-major
    # gate — this does NOT rewrite image references or follow tags, it
    # only gates the existing auto path. Manual /update and "Update all"
    # (auto=False) bypass policy entirely — an explicit human action
    # always wins. Fail-open: an unclassifiable bump is allowed.
    policy_blocked = []  # list of (u, level, old, new)
    age_blocked = []     # list of (u, days_old, required)
    allowed_auto = []
    for u in auto_updates:
        dec = policy_of(u)
        if dec is not None:
            policy_blocked.append((u, dec[0], dec[1], dec[2]))
            continue
        # Too fresh to apply unattended (MIN_IMAGE_AGE_DAYS /
        # docksentry.min-age). Same gate as the policy: the AUTO path
        # only, and the update stays pending rather than being
        # discarded — it applies on a later tick once the image has
        # aged, without anyone doing anything.
        age = age_of(u)
        if age is not None:
            age_blocked.append((u, age[0], age[1]))
            continue
        allowed_auto.append(u)

    manual_updates = [u for u in updates if u not in auto_candidates]
    return AutoPick(auto_candidates, skipped_window, policy_blocked,
                    age_blocked, allowed_auto, manual_updates)
