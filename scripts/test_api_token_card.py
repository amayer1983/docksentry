#!/usr/bin/env python3
"""The one setting the interface said nothing at all about.

`API_TOKENS` grants read-only access to `/metrics` and `GET /api/status`
without the Web UI password. It is environment-only, which is defensible —
they are secrets, and the page that would edit them is reachable with a
*different* secret. What was not defensible: the interface didn't say
whether any existed. "Is my scraper authorised, or is it getting 401s?"
could only be answered by reading the compose file and then the container's
logs.

So the Connections page lists the token *names* and when each was last seen.
Never the tokens themselves — that is the whole point of the card, and this
file exists mostly to keep it that way.

Two things found while building it, both now asserted here:

**A saved empty list beats a set environment variable.** `api_tokens` is a
persistent key, so `"api_tokens": []` in `settings.json` overrules
`API_TOKENS=prom:…` — the variable sits in the compose file, plainly set,
doing nothing, and every request is refused. Measured: with the saved key
present, a correct token got 401; with it removed, 200.

**`API_TOKENS=prom` — no colon, no secret — can never match anything.** It
looks configured and protects nothing.
"""

import json
import os
import re
import sys
import types

import srcslice

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

WEB_UI = os.path.join(os.path.dirname(__file__), "..", "app", "web_ui.py")
LANG = os.path.join(os.path.dirname(__file__), "..", "app", "lang")

checks = {}
src = open(WEB_UI, encoding="utf-8").read()


def card_source():
    return srcslice.section(src, "def _api_token_card", "\n        def _help",
                            label="web_ui.py: _api_token_card")


card = card_source()

# ── the tokens themselves never reach the page ───────────────────────
# The card renders `entry.partition(":")` and must use the part BEFORE the
# colon and nothing else. Asserted against the source rather than a
# rendered page: a page test proves the current inputs are safe, this
# proves the code cannot leak a token it was never given.
checks["the card splits each entry on the colon"] = (
    card is not None and 'partition(":")' in card)
checks["…and renders only the name"] = (
    card is not None and "_e(label)" in card and "_e(token" not in card)
# The secret half never reaches the output: no `{...token...}` anywhere in
# an interpolation. Checked this way rather than by counting mentions,
# because the only thing that matters is whether it can be *rendered*.
checks["…the secret half is never interpolated into the page"] = (
    card is not None and not [
        m for m in re.findall(r"\{[^{}]*\}", card)
        if re.search(r"\btoken\b", m) and "token_seen" not in m
        and "api_tokens" not in m])
checks["…and is only ever tested for emptiness"] = (
    card is not None and "if not token.strip():" in card)
# A form would imply it can be saved here. It cannot — the value lives in
# the environment, and a field that silently fails to save is worse than
# no field at all.
checks["it is not a form"] = (
    card is not None and "<input" not in card and "<textarea" not in card)

# ── the states it has to distinguish ─────────────────────────────────
checks["it says when nothing is configured"] = (
    card is not None and "web_api_tokens_none" in card)
checks["it flags an entry with no secret after the colon"] = (
    card is not None
    and "web_api_tokens_broken" in card and "token.strip()" in card)
checks["it says when the environment is being overruled"] = (
    card is not None and 'env_override("api_tokens")' in card and
    "web_api_tokens_overruled" in card)
# The overruling notice must appear in BOTH renderings — the empty case is
# exactly where it matters most, because that is the state a set variable
# gets overruled INTO.
checks["…in the empty case too, which is where it matters"] = (
    card is not None and card.count("{overruled}") == 2)
_notice = srcslice.section(card, "overruled =", "if not configured",
                           label="web_api_tokens: the overruled notice")
checks["…and the notice never leaks the values either"] = (
    _notice is not None
    and "web_api_tokens_overruled" in card
    and "config.api_tokens" not in _notice)

# ── last-used is recorded at one seam ────────────────────────────────
# `_api_token_name` is what both endpoints authenticate through, so the
# third endpoint to be added is covered without anyone remembering to.
seam = srcslice.section(src, "def _api_token_name", "\n        def ",
                        label="web_ui.py: _api_token_name")
checks["usage is recorded where the token is verified"] = (
    seam is not None and "token_seen" in seam and "time.time()" in seam)
checks["…only after compare_digest succeeds"] = (
    srcslice.in_order(seam, "compare_digest", "token_seen"))
checks["…and nowhere else"] = src.count("seen[label] = time.time()") == 1
# In memory on purpose: a Prometheus scraper hits /metrics every few
# seconds and a file written that often would be a lot of I/O to learn
# "still being scraped". The page has to admit that a restart clears it,
# or "never used" reads as "safe to revoke".
checks["the page admits a restart clears the record"] = (
    card is not None and "web_api_tokens_hint" in card)
en = json.load(open(os.path.join(LANG, "en.json"), encoding="utf-8"))
checks["…in those words"] = "restart" in en["web_api_tokens_hint"].lower()
checks["the empty-usage wording does not claim 'never'"] = (
    "never" not in en["web_api_tokens_never"].lower())

# ── the strings exist, and fall back rather than showing keys ────────
KEYS = ["web_api_tokens", "web_api_tokens_intro", "web_api_tokens_none",
        "web_api_tokens_name", "web_api_tokens_last", "web_api_tokens_never",
        "web_api_tokens_hint", "web_api_tokens_broken",
        "web_api_tokens_overruled"]
checks["every string used by the card exists in English"] = all(
    k in en for k in KEYS)
de = json.load(open(os.path.join(LANG, "de.json"), encoding="utf-8"))
checks["…and in German"] = all(k in de for k in KEYS)
# The other 14 languages fall back to English (i18n: strings.get(key,
# en_strings.get(key, key))), so a missing key shows English rather than a
# raw `web_api_tokens_none` — which is why they are not required here.
i18n = open(os.path.join(os.path.dirname(__file__), "..", "app", "i18n.py"),
            encoding="utf-8").read()
checks["a missing translation falls back to English, not to the key"] = (
    "en_strings.get(key, key)" in i18n)
checks["no string mentions a token value"] = not any(
    "demo-token" in en[k] or "prom:" in en[k] for k in KEYS)

# ── the audit trail can be found by its own name ─────────────────────
# The heading is translated in all 16 languages and none of them contains
# "audit", so searching the page for the word everyone actually uses — the
# word in the docs, the changelog and the issue tracker — found nothing on
# the one page that has it.
head = srcslice.section(src, 'id="audit"', length=300,
                        label="web_ui.py: the audit section")
checks["the audit section has an anchor"] = 'class="card" id="audit"' in src
checks["…and carries the untranslated word"] = (
    head is not None and "Audit-Trail" in head)
checks["…as a quieter second label, not as the heading"] = (
    head is not None and 'class="h2-alt"' in head)
css = open(os.path.join(os.path.dirname(__file__), "..", "app", "static",
                        "app.css"), encoding="utf-8").read()
checks["…and that class is styled"] = ".h2-alt {" in css
# It must not be a translated string, or it would be translated away again
# in the 15 languages where it is needed most.
checks["…and is not itself translatable"] = (
    head is not None and 't("Audit' not in head)

# ── render it for real and prove the secret is not in the output ─────
# The whole point of this file is "the tokens never reach the page", and
# the checks above establish it by reading the source. That is worth
# something, but the direct proof is to render the card with a real secret
# and grep the HTML for it. Driven through create_handler, the same way
# test_settings_post reaches a live handler.
import web_ui  # noqa: E402
import i18n  # noqa: E402


def render_card(**cfgkw):
    base = dict(api_tokens=[], web_username="", language="en")
    base.update(cfgkw)
    cfg = types.SimpleNamespace(**base)
    cfg.env_override = lambda key: None
    hc = web_ui.create_handler(cfg, checker=None,
                               bot=types.SimpleNamespace(t=None), store=None)
    h = hc.__new__(hc)
    h.server = types.SimpleNamespace(token_seen={})
    return h._api_token_card(i18n.get_translator("en"))


SECRET = "s3cr3t-do-not-leak-0000"
html_out = render_card(api_tokens=[f"prom:{SECRET}", "grafana:other", "broken"])
checks["render: the token value is never in the HTML"] = SECRET not in html_out
checks["render: the token name IS shown"] = "prom" in html_out
checks["render: a colon-less entry is flagged, not silently accepted"] = (
    "broken" in html_out)
empty = render_card()
checks["render: says so when nothing is configured"] = (
    "token" in empty.lower())

# F13: a saved `api_tokens` the start leaves as it is, no list of
# `name:token` strings. The token reader refuses every request on it, and
# the card showed `str(dict)` as a valid, never-used token (delta audit
# over F12) — or raised on a number, which the guard against it kept from
# happening, with no check behind it.
_unusable = i18n.get_translator("en")("web_api_tokens_unusable")
for _how, _val in (("a number", 5), ("a mapping", {"grafana": "tok-abc"}),
                   ("a list holding a mapping", [{"grafana": "tok-abc"}])):
    try:
        _html = render_card(api_tokens=_val)
    except Exception as e:                                  # noqa: BLE001
        _html = f"raised {type(e).__name__}: {e}"
    checks[f"F13 render: a saved api_tokens that is {_how} is flagged as "
           f"one that can never match, and no token is shown as valid"] = (
        _unusable != "web_api_tokens_unusable" and _unusable in _html
        and "tok-abc" not in _html and "{'grafana'" not in _html
        # The "not since the last restart" cell is how a valid token
        # that nobody used yet looks.
        and "color:var(--text-muted)" not in _html)
_de = i18n.get_translator("de")
checks["F13: …in the reader's language (German)"] = (
    _de("web_api_tokens_unusable") != _unusable)

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
