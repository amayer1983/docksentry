#!/usr/bin/env python3
"""`upd_dep_rb_unknown` says "run" in English only.

The line ends "... and `{name}` the new one if the run created it, not
started". In 14 of the 15 other languages the English word "run" had
stayed in the sentence (only Arabic had translated it), and German said
"der Run" where its other texts say "Lauf". Each language now says it
with its own word; this reads every file and finds no standalone "run"
outside English, and checks that German says "Lauf".

Exits non-zero on any failure.
"""
import glob
import json
import os
import re
import sys

LANG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                    "app", "lang")
checks = {}
files = sorted(glob.glob(os.path.join(LANG, "*.json")))
stray, missing = [], []
for f in files:
    code = os.path.basename(f)[:-5]
    s = json.load(open(f, encoding="utf-8")).get("upd_dep_rb_unknown")
    if not s:
        missing.append(code)
    elif code != "en" and re.search(r"(?<![A-Za-z])run(?![A-Za-z])", s, re.I):
        stray.append(code)
checks["every language has the line"] = len(files) == 16 and missing == []
checks["…and none but English says \"run\" in it"] = stray == []
_de = json.load(open(os.path.join(LANG, "de.json"),
                     encoding="utf-8")).get("upd_dep_rb_unknown", "")
checks["…German says \"der Lauf\", as its other texts do"] = (
    "der Lauf" in _de and "Run" not in _de)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'}  {k}")
if stray:
    print(f"      still English: {stray}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
