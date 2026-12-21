#!/usr/bin/env python3
"""The rollback note the helper writes is valid JSON whatever a label held.

The helper writes the note with printf, and the version, the image and the
image id go into it from the outside: the version is a label of the new
image. `_alive_check` lets through only what cannot break out of the
quotes (word characters and . : / @ + -); anything else becomes empty.
Nothing held that line: with it removed, a version label with a quote in
it made the note invalid JSON and the next start could not read why the
update was rolled back.

Run for real: the printf the script contains is executed by sh and the
file it writes is read as JSON.
"""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
_APP = (os.path.abspath(sys.argv[sys.argv.index("--app") + 1])
        if "--app" in sys.argv else os.path.join(HERE, "..", "app"))
sys.path.insert(0, _APP)
import selfupdate  # noqa: E402

checks = {}
tmp = tempfile.mkdtemp()


def note_for(version, image, image_id):
    path = os.path.join(tmp, "note.json")
    if os.path.exists(path):
        os.remove(path)
    script = selfupdate._alive_check(
        "ds", path, version, image, 10, 5, "true", image_id=image_id)
    start = script.find("{ printf ")
    end = script.find("2>/dev/null; ", start)
    if start < 0 or end < 0:
        return None, "no printf in the script"
    piece = script[start:end + len("2>/dev/null; ")]
    r = subprocess.run(["sh", "-c", "why=noanswer; " + piece],
                       capture_output=True, text=True)
    if r.returncode != 0 or not os.path.exists(path):
        return None, f"sh said rc={r.returncode} {r.stderr[:120]}"
    raw = open(path, encoding="utf-8").read()
    try:
        return json.loads(raw), raw
    except ValueError:
        return None, raw


note, raw = note_for("3.0.0-beta.3", "amayer1983/docksentry:3.0.0-beta.3",
                     "sha256:" + "ab" * 32)
checks["an ordinary version, image and id are written as they are"] = (
    note is not None and note["version"] == "3.0.0-beta.3"
    and note["image"] == "amayer1983/docksentry:3.0.0-beta.3"
    and note["image_id"].startswith("sha256:")
    and note["reason"] == "noanswer")
if note is None:
    print(f"      → {raw!r}")

for what, field, v, i, d in (
        ("a quote in the version", "version", '1.0"x', "img", "sha256:ab"),
        ("a quote in the image", "image", "1.0", 'img"y', "sha256:ab"),
        ("a backslash and a newline in the id", "image_id", "1.0", "img",
         "sha256:a\\b\nc"),
        ("a dollar and a backtick", "version", "1$(id)`x`", "img",
         "sha256:ab")):
    note, raw = note_for(v, i, d)
    checks[f"{what}: the note stays valid JSON"] = note is not None
    if note is None:
        print(f"      → {raw!r}")
    else:
        # Left out as a whole, never cut at the bad character: a half
        # version would be read as a real one.
        checks[f"{what}: that field is empty, the others are kept"] = (
            note.get(field, "") == ""
            and (field == "version" or note["version"] == v)
            and (field == "image" or note["image"] == i))

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
