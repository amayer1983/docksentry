#!/usr/bin/env python3
"""Test that the MANUAL update path (run_updates) honours the same group
gates as the auto path (#2, @famewolf — the two had drifted).

Asserts, driving run_updates with a stubbed updater/store (no Docker):
  - updates are processed in group order;
  - once a group member fails, the rest of that group is SKIPPED
    (update_container is NOT called for them) — the group_aborted gate.

Pure logic. Exits non-zero on any failure.
"""
import sys, os, types, threading, tempfile, subprocess

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from telegram_bot import TelegramBot
from update_engine import UpdateEngine
from update_checker import UpdateChecker
from i18n import get_translator


class _Store:
    def get_groups(self):
        return {"g": {"name": "G", "containers": ["head", "dep1", "dep2"],
                      "restart_dependents": True, "wait_seconds": 0}}


class _Updater:
    """`how` picks the way the head fails: by answering no, or by raising.

    Both arms matter and only one was covered. A mutation sweep on
    11.10.2026 switched off the `if cur_group:` inside the engine's
    `except Exception` and no procedure went red — so a head whose
    update *threw* (a daemon that went away mid-recreate, a rename that
    timed out) let the rest of the stack update against a head that is
    not there. That is the shape of failure a group exists to prevent,
    and it was the arm nobody drove.
    """

    def __init__(self, how="return"):
        self.calls = []
        self.how = how

    def netns_target_name(self, name):
        return None

    def update_container(self, name, image, **kw):
        self.calls.append(name)
        if name != "head":
            return (True, "ok")
        if self.how == "pull-timeout":
            # What the checker answers for a pull that ran out of time,
            # from the method that builds it.
            me = types.SimpleNamespace(_t=get_translator("en"),
                                       _save_history=lambda *a: None)
            made = getattr(UpdateChecker, "_pull_timed_out", None)
            if made is None:
                raise subprocess.TimeoutExpired(["docker", "pull"], 1800)
            return made(me, "upd_pull_failed", name, image,
                        subprocess.TimeoutExpired(["docker", "pull"], 1800))
        if self.how == "raise":
            raise RuntimeError("the daemon went away mid-recreate")
        return (False, "boom")


def _run(how, kicks=None):
    """One batch through the real engine loop; who got updated?"""
    up = _Updater(how)
    # The batch's `self` is the engine, so this is a real UpdateEngine made
    # without __init__ (as test_group_rules does): a method the batch starts
    # calling on itself exists, instead of ending this procedure in an
    # AttributeError.
    bot = UpdateEngine.__new__(UpdateEngine)
    # The lock lives on a real UpdateEngine, made without __init__ and
    # given the three lock fields its constructor sets, and `_update_lock`
    # points at the engine's, as TelegramBot's property does. Without an
    # engine, the first lock method called on it would take this procedure
    # down with an AttributeError instead of testing anything.
    bot.engine = UpdateEngine.__new__(UpdateEngine)
    bot.engine._update_lock = threading.Lock()
    bot.engine._queued_selfupdate = None
    bot.engine._swap_in_flight = False
    bot._update_lock = bot.engine._update_lock
    bot._run_queued_selfupdate = lambda: None
    bot.config = types.SimpleNamespace(pending_file=os.path.join(tempfile.mkdtemp(), "p.json"))
    bot.store = _Store()
    bot.notifier = None
    bot.t = get_translator("en")
    bot.send_message = lambda *a, **k: None
    bot._enrich_with_source_url = lambda u: None
    bot._display_name = lambda u: u["name"]
    bot._maybe_cooldown = lambda *a, **k: None
    # The batch says which container it is busy with while it is busy
    # with it; a stub missing the two calls takes the update down with
    # an AttributeError instead of testing anything.
    bot.mark_updating = lambda *a, **k: None
    bot.clear_updating = lambda *a, **k: None
    bot._remove_from_pending = lambda names: None
    bot._restart_group_dependents = lambda head, *a, **k: (
        kicks.append(head) if kicks is not None else None) or "cascade"
    # run_updates now delegates the per-container loop to the shared engine
    # (#2) — bind the real method so we still exercise the actual gate logic.
    bot._process_update_batch = lambda *a, **k: UpdateEngine._process_update_batch(bot, *a, **k)
    # A manual entry is asked the pin check right before its update
    # (Q16g); without it the stub fails the update, not the assertion.
    bot.held_back = lambda *a, **k: UpdateEngine.held_back(bot, *a, **k)

    # unsorted on purpose — run_updates should sort into group order
    updates = [{"name": "dep2", "image": "i"}, {"name": "head", "image": "i"},
               {"name": "dep1", "image": "i"}]
    TelegramBot.run_updates(bot, up, updates=updates)
    return up.calls


def main():
    _returned = _run("return")
    _raised = _run("raise")
    _timeout_kicks, _refused_kicks = [], []
    _timed_out = _run("pull-timeout", _timeout_kicks)
    _run("return", _refused_kicks)
    checks = {
        "a head whose pull timed out still aborts its group":
            _timed_out == ["head"],
        # Nothing of the head was stopped, so there is nothing for its
        # dependents to re-attach to; restarting them would touch them
        # for nothing, as the raised timeout never did.
        "…and its dependents are not restarted": _timeout_kicks == [],
        "a head that failed for another reason still kicks its dependents":
            _refused_kicks == ["head"],
        "head was attempted first (group order)": _returned[:1] == ["head"],
        "dep1 skipped after head failed (group_aborted)":
            "dep1" not in _returned,
        "dep2 skipped after head failed (group_aborted)":
            "dep2" not in _returned,
        "only the failed head was actually updated": _returned == ["head"],
        # The other failure arm: the head did not answer no, it threw.
        "a head whose update RAISED also aborts the group":
            _raised == ["head"],
    }
    for k, v in checks.items():
        print(("  ✅" if v else "  ❌"), k)
    if not all(checks.values()):
        print("returned:", _returned, "raised:", _raised)
        print("FAIL")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
