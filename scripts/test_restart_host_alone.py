"""`/restart` with a host and no container restarts nothing.

Discord's `/restart host:nas` with the container left empty went the
way of the bare `/restart`: the host was dropped without a word and
Docksentry restarted itself. Telegram's `/restart @nas` never did that,
it answered the lifecycle usage. Both now ask which container, in the
same words, and the bare `/restart` (no host either) still restarts
Docksentry.

The rows in English are T2 and T4 (the Telegram and Discord dispatch
matrices). This drives the same real bots on the same hosts in each of
the 16 languages: `/lang <code>` first, through the command itself, then
the host alone. Each answer has to be that language's own sentence, and
nothing may arm a restart: no `selfrestart.go_down`, no
`restart_request.json`. An unknown host says so on both, before the
question (in all 16 languages on Discord; Telegram's line for it is
English only, which the T2 matrix holds, not this procedure).

`--app DIR` runs it against another tree's app/ (that is how it was seen
red: on 63536fc every Discord row restarted Docksentry).
"""
import json
import os
import shutil
import sys
import tempfile

import test_telegram_dispatch_matrix as m   # puts --app / app on sys.path
import test_discord_dispatch_matrix as d    # noqa: E402

KEY = "restart_host_needs_container"
LANG_DIR = os.path.join(m._app_dir(), "lang")
LANGS = sorted(f[:-5] for f in os.listdir(LANG_DIR) if f.endswith(".json"))

checks = {}
checks["16 languages to go through"] = len(LANGS) == 16


def said(lang):
    with open(os.path.join(LANG_DIR, f"{lang}.json"), encoding="utf-8") as f:
        return json.load(f).get(KEY)


def armed(rec):
    """Did anything in a T4 record start a restart of Docksentry?"""
    events = [e for s in rec["steps"] for e in s.get("events", [])]
    files = (rec.get("state") or {}).get("files") or {}
    return "selfrestart.go_down" in events or "restart_request.json" in files


m._TMP_ROOT = tempfile.mkdtemp(prefix="restart-host-alone-")
d.m._TMP_ROOT = m._TMP_ROOT
try:
    english = said("en")
    for lang in LANGS:
        text = said(lang)
        checks[f"[{lang}] has its own sentence"] = bool(text) and (
            lang == "en" or text != english)

        # Discord, on several hosts and on one.
        for setup in ("multi", "one"):
            for host in ("nas", "local", "all"):
                rec, esc = d.run_scenario(setup, [
                    d._c("lang", ("code", lang)),
                    d._c("restart", ("host", host))])
                out = rec["steps"][1].get("out", []) if len(
                    rec["steps"]) > 1 else []
                ok = (not esc and not armed(rec)
                      and out == ["<ack deferred ephemeral>",
                                  f"<edit> {text}  []"])
                checks[f"[{lang}] Discord ({setup}) /restart host:{host} "
                       "asks which container, restarts nothing"] = ok
                if not ok:
                    print(f"      → got {out!r}, armed={armed(rec)}, "
                          f"escaped={esc}")
        rec, esc = d.run_scenario("multi", [
            d._c("lang", ("code", lang)), d._c("restart", ("host", "zzz"))])
        out = rec["steps"][1].get("out", []) if len(rec["steps"]) > 1 else []
        checks[f"[{lang}] Discord /restart host:zzz names the unknown host, "
               "restarts nothing"] = (
            not esc and not armed(rec) and len(out) == 2
            and "`zzz`" in out[1] and text not in out[1])

        # Telegram, on several hosts (one host reads `@nas` as a name).
        for host in ("nas", "local", "all"):
            recs, esc = m.run_seq("multi", [f"/lang {lang}",
                                            f"/restart @{host}"], short=str)
            r = recs[1]
            ok = (not esc and r.get("out") == [text]
                  and "selfrestart.go_down" not in (r.get("events") or []))
            checks[f"[{lang}] Telegram /restart @{host} asks which "
                   "container, restarts nothing"] = ok
            if not ok:
                print(f"      → got {r!r}, escaped={esc}")

    # The bare one is untouched: it still restarts Docksentry, and a
    # host option of blanks is no host.
    for setup in ("multi", "one"):
        for opts in ((), (("host", "  "),)):
            rec, esc = d.run_scenario(setup, [d._c("restart", *opts)])
            checks[f"Discord ({setup}) /restart "
                   f"{'host:blank' if opts else 'bare'} still restarts "
                   "Docksentry"] = not esc and armed(rec)
finally:
    shutil.rmtree(m._TMP_ROOT, ignore_errors=True)

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print(f"{len(checks) - len(failed)}/{len(checks)}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
