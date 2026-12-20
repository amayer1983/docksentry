#!/usr/bin/env python3
"""Tell people what the version they just pulled actually changed.

The self-update path has announced itself since v1.17.0, but that is the
minority route. Most people update Docksentry the way they update
everything else — `docker pull` and `up -d` — and that was completely
silent. Features shipped and then sat unused because nobody was told they
existed.

The headlines are parsed out of CHANGELOG.md, which now ships in the image
for this. Parsed at runtime rather than baked into a summary at build time,
so the message and the file people read on GitHub cannot drift apart.

The case worth testing hardest is the one that is easy to get wrong and
embarrassing to ship: a FIRST-EVER boot has no previous version to compare
against, and announcing "updated to v1.75.0" on a fresh install is simply
untrue. Silence there, and the version recorded for next time.
"""

import os
import sys

import srcslice

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import whatsnew

SAMPLE = """# Changelog

## [2.0.0] - 2026-08-04

Some prose introducing the release.

### Added
- **A big new thing.** With an explanation that runs on for a while and
  should not end up in the message.
- **Another thing**, described here.

### Fixed
- **A bug that mattered.** More prose.
- a line with no bold lead, which is not a headline
- **A big new thing.** deliberately repeated

## [1.9.0] - 2026-08-01

### Fixed
- **Something older.** Prose.

## [1.8.0] - 2026-07-30

No bold entries at all in this one, just prose about what changed.
"""


def main():
    checks = {}

    # ── headlines come out in order, deduplicated, capped ────────
    h = whatsnew.headlines("2.0.0", SAMPLE)
    checks["headlines are found"] = h[:3] == [
        "A big new thing", "Another thing", "A bug that mattered"]
    checks["only the bold lead is taken"] = not any(
        "explanation" in x for x in h)
    checks["a repeat is dropped"] = h.count("A big new thing") == 1
    checks["a plain line is not a headline"] = not any(
        "no bold lead" in x for x in h)
    checks["the trailing full stop goes"] = not any(
        x.endswith(".") for x in h)

    # It must stop at the next version, or every release announces the
    # whole history.
    checks["it stops at the next version"] = "Something older" not in h
    checks["an older section reads on its own"] = (
        whatsnew.headlines("1.9.0", SAMPLE) == ["Something older"])

    # ── nothing to quote ─────────────────────────────────────────
    # Better to send the link alone than to quote an arbitrary first line
    # and present it as a summary.
    checks["a section with no headlines yields none"] = (
        whatsnew.headlines("1.8.0", SAMPLE) == [])
    checks["an unknown version yields none"] = (
        whatsnew.headlines("9.9.9", SAMPLE) == [])
    checks["a missing changelog yields none"] = (
        whatsnew.headlines("2.0.0", "") == [])

    # ── the cap ──────────────────────────────────────────────────
    many = "## [3.0.0]\n" + "".join(
        f"- **Headline {i}.** prose\n" for i in range(20))
    checks["the headline list is capped"] = (
        len(whatsnew.headlines("3.0.0", many)) == whatsnew.MAX_HEADLINES)

    # ── the message ──────────────────────────────────────────────
    msg = whatsnew.summary("1.9.0", "2.0.0")
    checks["the message names both versions"] = (
        "1.9.0" in msg and "2.0.0" in msg)
    checks["the message links the release"] = (
        whatsnew.release_url("2.0.0") in msg)
    checks["the link points at a tag, not the repo root"] = (
        whatsnew.release_url("2.0.0").endswith("/releases/tag/v2.0.0"))

    # ── the real changelog parses ────────────────────────────────
    # The sample above proves the parser; this proves the FORMAT this
    # project actually writes in still matches it. A changelog style change
    # would otherwise quietly turn every announcement into a bare link.
    from version import VERSION
    real = whatsnew.headlines(VERSION)
    # Name kept free of the version number: embedding it would make the
    # generated report stale on every release, for no gain.
    checks["the shipped changelog yields headlines for the current version"] = bool(real)
    if real:
        print(f"    v{VERSION}: {'; '.join(real)[:110]}")

    # Every bold-lead bullet in the section has to come out as a
    # headline. A lead that WRAPS — `- **A release tag that disagrees\n
    # with x` — is read as an ordinary line and vanishes from the
    # message, silently, and the count is the only thing that notices.
    # Caught exactly that while writing the beta.43 entry: four bullets
    # went in, three came out, nothing said so.
    import re as _re
    _cl = open(os.path.join(os.path.dirname(__file__), "..", "CHANGELOG.md"),
               encoding="utf-8").read()
    _m = _re.search(r"^## \[%s\]" % _re.escape(VERSION), _cl, _re.M)
    _bullets = 0
    if _m:
        _sec = _cl[_m.end():]
        _nxt = _re.search(r"^## \[", _sec, _re.M)
        _sec = _sec[:_nxt.start()] if _nxt else _sec
        # Only the OPENING `- **`. Requiring the closing `**` on the
        # same line would count exactly what the extractor counts,
        # and the check could never disagree with it — which is what
        # it did when first written.
        _bullets = len(_re.findall(r"^- \*\*", _sec, _re.M))
    _expected = min(_bullets, whatsnew.MAX_HEADLINES)
    checks["every bold lead in the section becomes a headline"] = (
        _bullets == 0 or len(real) == _expected)
    if _bullets and len(real) != _expected:
        print(f"    {_bullets} Leads im Abschnitt, {len(real)} Überschriften "
              f"— einer bricht vermutlich um")

    # ── the guard against announcing on a fresh install ──────────
    # main.py owns the decision; assert the two conditions it must apply,
    # because getting this wrong means every new user is told they just
    # upgraded from nothing.
    main_src = open(os.path.join(os.path.dirname(__file__), "..", "app",
                                 "main.py"), encoding="utf-8").read()
    seg = srcslice.section(main_src, "whatsnew_msg = \"\"",
                           "if not post_selfupdate_restart",
                           label="main.py: the what's-new block")
    checks["a previous version is required"] = (
        seg is not None and "if _prev and _prev !=" in seg)
    checks["the version is recorded for next time"] = (
        seg is not None and "atomic_write_json" in seg)

    # ── a step back is not "updated" (C10) ───────────────────────
    # 3.0.0-beta.2 -> 2.19.4 (a self-update back, or the registry moved
    # the tag): no feature list of a version that is gone, no link, one
    # sentence that says which version runs again.
    try:
        from i18n import get_translator
        _en = get_translator("en")
        back = whatsnew.summary("3.0.0-beta.2", "2.19.4", _en)
        fwd = whatsnew.summary("2.19.4", "3.0.0-beta.2", _en)
    except Exception as e:                                  # noqa: BLE001
        print(f"      → {type(e).__name__}: {e}")
        back = fwd = ""
    checks["a step back says which version runs again, and before that "
           "which"] = ("runs v2.19.4 again" in back
                       and "before that v3.0.0-beta.2" in back)
    checks["…it does not say 'updated', lists nothing, has no link"] = (
        "updated" not in back and "•" not in back and "http" not in back
        and "\n" not in back.strip())
    checks["…a step forward is still the update message"] = (
        "updated" in fwd and "v2.19.4" in fwd)
    checks["…a beta before its own release is a step forward, not back"] = (
        "updated" in whatsnew.summary("3.0.0-beta.2", "3.0.0", _en))
    checks["…a release after its own beta is a step back"] = (
        "again" in whatsnew.summary("3.0.0", "3.0.0-beta.2", _en))
    checks["…no version recorded before is no step back"] = (
        "again" not in whatsnew.summary("", "3.0.0", _en))
    _langs = {}
    import glob
    import json
    for _f in glob.glob(os.path.join(os.path.dirname(__file__), "..", "app",
                                     "lang", "*.json")):
        _langs[os.path.basename(_f)[:-5]] = json.load(
            open(_f, encoding="utf-8"))
    checks["…the sentence is in all 16 languages, with both versions"] = (
        len(_langs) == 16 and all(
            "{old}" in d.get("whatsnew_older_again", "")
            and "{new}" in d.get("whatsnew_older_again", "")
            for d in _langs.values()))

    failed = [k for k, v in checks.items() if not v]
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'} {k}")
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
