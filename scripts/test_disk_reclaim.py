#!/usr/bin/env python3
"""Extended disk warning: reclaimable + auto-cleanup hint (#2, @famewolf).

A bare "disk at X%" got lost in the noise (famewolf's 215 GB lesson). The
warning now tells the user how much `/cleanup` could free AND whether
auto-cleanup is off — making it actionable.

Covers _parse_human_size, reclaimable_bytes (docker system df mocked), and
the warning scheduler._check_disk_space posts: its figures, its sentences in
the install's language, and the English log line. No Docker.
"""
import contextlib, io, json, sys, os, types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import update_checker
from update_checker import UpdateChecker
from scheduler import Scheduler
from i18n import get_translator


class _Res:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr = rc, out, ""


def run_warning(reclaim, lang="en", auto_cleanup=False, free_gb=1.2,
                percent=90.0):
    """Drive the real `_check_disk_space`; (messages posted, log output)."""
    sent = []
    bot = types.SimpleNamespace(
        enabled=True, notifier=None, t=get_translator(lang),
        send_message=lambda msg, auto=False: sent.append(msg),
        cleanup_guarded=lambda checker: (True, "cleaned"))
    checker = types.SimpleNamespace(
        check_disk_usage=lambda: ("warn", percent, free_gb),
        reclaimable_bytes=lambda: reclaim)
    config = types.SimpleNamespace(disk_warn_auto_cleanup=auto_cleanup,
                                   language=lang)
    s = Scheduler(config, checker, bot)
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        s._check_disk_space()
        box = getattr(s, "_outbox", None)
        if box is not None:
            box.drain(10)
    return sent, log.getvalue()


def warning(checks):
    mib, gib = 1024 ** 2, 1024 ** 3
    head = "⚠️ Disk usage at 90.0% — 1.2 GB free."
    hint = ("💡 Auto-cleanup is OFF — set `DISK_WARN_AUTO_CLEANUP=true` (or "
            "enable it in Web UI → Settings) to reclaim automatically next time.")

    def line(size):
        return f"🧹 {size} reclaimable via `/cleanup` (unused images / build cache)."

    # Byte for byte what the English warning has always said.
    for label, reclaim, size in (
            ("50 MiB", 50 * mib, "50 MB"),
            ("102 MiB, just under a tenth of a GiB", 102 * mib, "102 MB"),
            ("103 MiB, just over it", 103 * mib, "0.1 GB"),
            ("512 MiB", 512 * mib, "0.5 GB"),
            ("5 GiB", 5 * gib, "5.0 GB")):
        sent, _ = run_warning(reclaim)
        checks[f"en, {label}: the whole warning reads '{size}'"] = (
            sent[:1] == ["\n".join([head, line(size), hint])])

    sent, _ = run_warning(0)
    checks["nothing reclaimable: no second sentence"] = (
        sent[:1] == [head + "\n" + hint])
    sent, _ = run_warning(5 * gib, auto_cleanup=True)
    checks["auto-cleanup on: no hint"] = (
        sent[:1] == [head + "\n" + line("5.0 GB")])
    sent, _ = run_warning(0, free_gb=0.04)
    checks["free space stays in GB, however little"] = (
        sent[:1] != [] and "— 0.0 GB free." in sent[0])

    sent, log = run_warning(512 * mib, lang="de")
    lines = sent[0].split("\n") if sent else []
    lines += [""] * (3 - len(lines))
    checks["de: the usage sentence is German"] = (
        lines[0] == "⚠️ Speicher zu 90.0% belegt — 1.2 GB frei.")
    checks["de: the reclaimable sentence is German"] = (
        lines[1].startswith("🧹 0.5 GB lassen sich mit `/cleanup` freimachen"))
    checks["de: the auto-cleanup hint is German"] = (
        lines[2].startswith("💡 Auto-Cleanup ist AUS"))
    checks["de: the log keeps the English text"] = (
        "\n".join([head, line("0.5 GB"), hint]) in log)


def translations(checks):
    lang_dir = os.path.join(os.path.dirname(__file__), "..", "app", "lang")
    files = sorted(f for f in os.listdir(lang_dir) if f.endswith(".json"))
    checks["sixteen language files"] = len(files) == 16
    with open(os.path.join(lang_dir, "en.json"), encoding="utf-8") as fh:
        en = json.load(fh)
    for key in ("disk_warn_usage", "disk_warn_reclaimable",
                "disk_warn_auto_off"):
        missing = []
        for name in files:
            with open(os.path.join(lang_dir, name), encoding="utf-8") as fh:
                value = json.load(fh).get(key)
            if not value or (name != "en.json" and value == en.get(key)):
                missing.append(name[:-5])
        checks[f"{key}: translated in all 16 ({', '.join(missing) or 'ok'})"] = (
            not missing)


def main():
    checks = {}
    p = UpdateChecker._parse_human_size
    checks["parse: 20.1GB → ~20.1e9"] = 20_000_000_000 < p("20.1GB") < 21_000_000_000
    # Docker's `system df --format {{json .}}` appends " (N%)" — must not break parsing.
    checks["parse: 20.1GB (50%) [Docker's real format]"] = p("20.1GB (50%)") == p("20.1GB")
    checks["parse: 2.113MB"] = 2_000_000 < p("2.113MB") < 2_200_000
    checks["parse: 0B → 0"] = p("0B") == 0
    checks["parse: empty/junk → 0"] = p("") == 0 and p("nope") == 0

    df_out = "\n".join([
        '{"Type":"Images","Reclaimable":"20.1GB (50%)"}',
        '{"Type":"Containers","Reclaimable":"0B (0%)"}',
        '{"Type":"Local Volumes","Reclaimable":"43.03MB (0%)"}',
        '{"Type":"Build Cache","Reclaimable":"2.113MB"}',
    ])
    orig = update_checker.subprocess.run
    try:
        update_checker.subprocess.run = lambda *a, **k: _Res(0, df_out)
        chk = UpdateChecker(types.SimpleNamespace(debug=False))
        total = chk.reclaimable_bytes()
        # IMAGES ONLY, because that is all `/cleanup` prunes. Summing
        # every row is what this used to do, and on the owner's own
        # machine it answered "20.2 GB reclaimable" — of which 13.9 GB
        # was volumes, which are data and which nothing here deletes,
        # and 7.5 GB was build cache, which `image prune` does not
        # touch. `/cleanup` then freed 0 B. A dry run that promises
        # twenty gigabytes and delivers nothing sends you hunting for a
        # bug in the cleanup (#63, owner-reported).
        checks["reclaimable is the images figure, not every row"] = (
            20_090_000_000 < total < 20_110_000_000)
        detail = chk.reclaimable_breakdown()
        checks["…and the rest is reported separately"] = (
            detail.get("volumes", 0) > 40_000_000
            and detail.get("build_cache", 0) > 2_000_000)

        update_checker.subprocess.run = lambda *a, **k: _Res(1, "")
        checks["reclaimable: docker error → 0"] = chk.reclaimable_bytes() == 0

        update_checker.subprocess.run = lambda *a, **k: _Res(0, "")
        checks["reclaimable: no output → 0"] = chk.reclaimable_bytes() == 0
    finally:
        update_checker.subprocess.run = orig

    warning(checks)
    translations(checks)

    for k, v in checks.items():
        print(("  ✅" if v else "  ❌"), k)
    if not all(checks.values()):
        print("FAIL")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
