#!/usr/bin/env python3
"""`dsEscape` in app.js makes text safe inside an attribute too.

The group auto-detect dialog builds its rows as an HTML string and puts
container, stack and network-mode names into `data-container="…"`,
`data-stack-name="…"` and `title="…"`. `dsEscape` used to go through a
`<div>`'s `textContent`/`innerHTML`, and that serialisation escapes `&`,
`<` and `>` but leaves both quote marks alone (measured in Firefox:
`a"b'c<d>&` came back as `a"b'c&lt;d&gt;&amp;`). A name with a quote in
it ended the attribute.

What holds:

  * `dsEscape` turns each of `& < > " '` into its entity, leaves other
    text alone, and returns "" for null and undefined like the `<div>`
    did;
  * the result, put between double or single quotes in an attribute,
    cannot end it;
  * v2.js's `esc` escapes the same five, so both front ends agree.

The function is cut out of app.js and run in a JavaScript engine (gjs)
when one is installed; the text checks run everywhere.
"""

import json
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "..", "app", "static")
FIVE = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}

checks = {}


def function_named(src, name):
    """`function <name>(…) { … }` cut out of `src` by its braces.

    Braces only, no string or regex parsing: neither function has a brace
    inside a string, and a quote inside a regex literal (`/[&<>"']/`)
    would throw a string-skipping scan off."""
    m = re.search(rf"\bfunction {name}\s*\([^)]*\)\s*\{{", src)
    if not m:
        return None
    depth, i = 0, m.end() - 1
    while i < len(src):
        ch = src[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[m.start():i + 1]
        i += 1
    return None


def mapped(fn):
    """Which of the five characters `fn` maps to which entity, read off
    an object literal of `'c': '&…;'` pairs in its body."""
    out = {}
    for m in re.finditer(r"""(['"])(.)\1\s*:\s*(['"])(&[#a-z0-9]+;)\3""",
                         fn or ""):
        out[m.group(2)] = m.group(4)
    return out


with open(os.path.join(STATIC, "app.js"), encoding="utf-8") as f:
    app = f.read()
with open(os.path.join(STATIC, "v2.js"), encoding="utf-8") as f:
    v2 = f.read()
ds = function_named(app, "dsEscape")
esc = function_named(v2, "esc")

checks["app.js has a dsEscape"] = ds is not None
checks["dsEscape maps each of & < > \" ' to its entity"] = (
    mapped(ds) == FIVE and bool(re.search(r"\[&<>\"'\]", ds or "")))
checks["…the same five as v2.js's esc"] = mapped(esc) == FIVE == mapped(ds)

SAMPLES = ['a"b', "a'b", "<b>&", 'x" onmouseover="alert(1)',
           "plain-name_1.2", "", "ü€ – ok"]

gjs = shutil.which("gjs")
if gjs is None:
    print("SKIP  no gjs here: dsEscape is only read, not run")
else:
    # A `document` for the old shape of the function, serialising a
    # text node the way the HTML spec says a browser does (& < > and
    # no-break space; quotes stay). The new one never asks for it.
    script = (
        "var document = {createElement: function () { var t = '';"
        " return {set textContent(v) { t = v == null ? '' : String(v); },"
        " get innerHTML() { return t.replace(/&/g, '&amp;')"
        ".replace(/\\u00a0/g, '&nbsp;').replace(/</g, '&lt;')"
        ".replace(/>/g, '&gt;'); }}; }};\n"
        + (ds or "function dsEscape(s) { return null; }") + "\n"
        + "var out = {};\n"
        + "var samples = " + json.dumps(SAMPLES) + ";\n"
        + "samples.forEach(function (s) { out[s] = dsEscape(s); });\n"
        + "out['<null>'] = dsEscape(null);\n"
        + "out['<undefined>'] = dsEscape(undefined);\n"
        + "out['<number>'] = dsEscape(42);\n"
        + "print(JSON.stringify(out));\n")
    try:
        r = subprocess.run([gjs, "-c", script], capture_output=True,
                           text=True, timeout=60)
        got = json.loads(r.stdout.strip().splitlines()[-1])
    except (subprocess.SubprocessError, ValueError, IndexError) as e:
        print(f"      → gjs: {e!r} {getattr(r, 'stderr', '')[:300]}")
        got = {}

    def want(s):
        return "".join(FIVE.get(c, c) for c in s)

    checks["run in gjs: each sample comes back with all five escaped"] = (
        bool(got) and all(got.get(s) == want(s) for s in SAMPLES))
    checks["…other text untouched (names, umlauts, the empty string)"] = (
        got.get("plain-name_1.2") == "plain-name_1.2"
        and got.get("ü€ – ok") == "ü€ – ok" and got.get("") == "")
    checks["…null and undefined are \"\", a number its digits"] = (
        got.get("<null>") == "" and got.get("<undefined>") == ""
        and got.get("<number>") == "42")
    attack = got.get('x" onmouseover="alert(1)', "")
    checks["…and the result cannot end a quoted attribute"] = (
        bool(attack) and '"' not in attack and "'" not in attack)
    if not all(checks.values()):
        print(f"      → {got}")

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
