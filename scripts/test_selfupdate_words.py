#!/usr/bin/env python3
"""The self-update is called what it is, in every language that had a
different word for it.

French said "mise à jour automatique" for the self-update in thirteen
keys, and that is the word for the per-container auto-update (the /autoupdate
list). A user who reads "La mise à jour automatique n'a pas eu lieu" does
not know whether Docksentry or one of their containers is meant. The
rest of the French file already says "auto-mise à jour". Turkish, Korean
and Polish said "automatic update" (otomatik güncelleme, 자동 업데이트,
automatyczna aktualizacja) in `selfupdate_restarting`, where their own
other self-update keys say "kendini güncelleme", "자체 업데이트" and
"samoaktualizacja". Italian said "aggiornamento automatico" in
`selfupdate_helper_unsettled`, where its other self-update keys say
"auto-aggiornamento".

Measured on the JSON files, not argued.
"""
import json
import os
import sys

_APP = (os.path.abspath(sys.argv[sys.argv.index("--app") + 1])
        if "--app" in sys.argv
        else os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "..", "app"))
LANG = os.path.join(_APP, "lang")


def load(code):
    with open(os.path.join(LANG, code + ".json"), encoding="utf-8") as f:
        return json.load(f)


checks = {}
fr = load("fr")
FR_KEYS = ("selfupdate_restarting", "chan_selfupdate_started",
           "chan_selfupdate_started_private", "selfupdate_failed",
           "selfupdate_not_happened", "selfupdate_not_stopped",
           "selfupdate_not_confirmed", "selfupdate_stopped_instead",
           "selfupdate_not_happened_start", "selfupdate_cut_short_start",
           "selfupdate_cut_short_unrenamed", "selfupdate_refused_stopping",
           "selfupdate_pull_denied_hint")
_bad = [k for k in FR_KEYS
        if "mise à jour automatique" in fr.get(k, "").lower()
        or "auto-mise à jour" not in fr.get(k, "").lower()]
checks["fr: no self-update key says 'mise à jour automatique'"] = not _bad
if _bad:
    print(f"      → {_bad}")

for code, bad, good in (("tr", "otomatik güncelleme", "kendini güncelleme"),
                        ("ko", "자동 업데이트", "자체 업데이트"),
                        ("pl", "automatyczn", "samoaktualizacj")):
    v = load(code)["selfupdate_restarting"].lower()
    checks[f"{code}: selfupdate_restarting says self-update, not automatic "
           f"update"] = bad not in v and good in v

# Italian: `selfupdate_helper_unsettled` said "aggiornamento automatico"
# twice, the word of the per-container auto-update (`autoupdate_on`:
# "aggiornamento automatico attivato"). It told the reader that a new
# automatic update stays refused while the helper runs; refused is a new
# self-update. The other Italian self-update sentences say
# "auto-aggiornamento".
it = load("it")
_v = it.get("selfupdate_helper_unsettled", "").lower()
checks["it: selfupdate_helper_unsettled says auto-aggiornamento, not "
       "aggiornamento automatico"] = (
    "aggiornamento automatico" not in _v
    and _v.count("auto-aggiornamento") == 2)
checks["it: …and that is not the word of the per-container auto-update "
       "(control)"] = (
    "aggiornamento automatico" in it.get("autoupdate_on", "").lower())

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
