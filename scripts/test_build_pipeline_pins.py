#!/usr/bin/env python3
"""The build pipeline runs only code that was looked at, with no more rights than it needs.

The app has no third-party Python dependencies, but the build still runs
code from elsewhere: the actions in three workflows and the base image.
This procedure pins down how the build takes them in.

What this holds, read from the files themselves:

* every `uses:` names a full commit SHA, with the version it was taken
  from in a comment next to it (that is what a person updates by);
* every workflow has a top-level `permissions:` that grants nothing to
  write; the only writes anywhere are `packages: write` and
  `id-token: write` (keyless signing) on the job that pushes to ghcr.io;
* every job has a `timeout-minutes:`, every workflow a `concurrency:`
  group, the publishing one never cancels a run in progress, and CI on
  main groups by commit so no push loses its run;
* every `FROM` in the Dockerfile carries a `@sha256:` digest;
* the build context is exactly what the Dockerfile copies — the
  .dockerignore is read with Docker's rules (last match wins, a pattern
  matching a parent directory covers what is inside) and fed the
  tracked files plus a few that must never go in;
* the image says which commit it was built from, and the publish step
  asks for an SBOM and full provenance.

No YAML parser: the project has none, and a test is no reason to add one.
The workflows are read by indentation, and every reader is first fed a
small file that breaks the rule, so a reader that sees nothing cannot
make these checks pass.
"""

import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")
DOCKERFILE = os.path.join(ROOT, "Dockerfile")
DOCKERIGNORE = os.path.join(ROOT, ".dockerignore")
SECURITY_MD = os.path.join(ROOT, "docs", "security.md")

checks = {}


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


# ── reading a workflow ────────────────────────────────────────────────

def top_block(text, key):
    """(inline value, [indented lines]) of a top-level `key:`, or None."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(rf"^{re.escape(key)}:\s*(.*?)\s*(#.*)?$", line)
        if not m:
            continue
        body = []
        for nxt in lines[i + 1:]:
            if nxt.strip() == "" or nxt.lstrip().startswith("#"):
                continue
            if not nxt.startswith(" "):
                break
            body.append(nxt)
        return m.group(1), body
    return None


def jobs_of(text):
    """{job name: [its lines]} for the top-level `jobs:` block."""
    jobs, cur, inside = {}, None, False
    for line in text.splitlines():
        if re.match(r"^jobs:\s*$", line):
            inside = True
            continue
        if not inside:
            continue
        if line and not line.startswith(" ") and not line.startswith("#"):
            break
        m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if m:
            cur = m.group(1)
            jobs[cur] = []
        elif cur is not None:
            jobs[cur].append(line)
    return jobs


def job_key(body, key):
    """(inline value, [lines below]) of a job-level `key:`, or None."""
    for i, line in enumerate(body):
        m = re.match(rf"^    {re.escape(key)}:\s*(.*?)\s*(#.*)?$", line)
        if m:
            below = []
            for nxt in body[i + 1:]:
                if nxt.strip() == "":
                    continue
                if len(nxt) - len(nxt.lstrip()) <= 4:
                    break
                below.append(nxt)
            return m.group(1), below
    return None


USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)\s*(?:#\s*(.*))?$")
PINNED = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")
VERSION_NOTE = re.compile(r"^v\d+(\.\d+){1,2}\b")


def unpinned(text):
    """Every `uses:` that is not `owner/repo@<40 hex>  # vX.Y[.Z]`."""
    bad, seen = [], 0
    for line in text.splitlines():
        m = USES.match(line)
        if not m:
            continue
        seen += 1
        ref, note = m.group(1), (m.group(2) or "").strip()
        if ref.startswith("./"):
            continue                       # a local action, nothing to pin
        if not PINNED.match(ref) or not VERSION_NOTE.match(note):
            bad.append(ref + (f"  # {note}" if note else ""))
    return seen, bad


def grants(lines, inline):
    """{scope: level} from a permissions block (or its inline form)."""
    if inline and inline not in ("", "{}"):
        return {"*": inline}
    out = {}
    for line in lines:
        m = re.match(r"^\s+([a-z-]+):\s*([a-z-]+)\s*(#.*)?$", line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def workflow_faults(text, publishing=False):
    """Everything this procedure holds a workflow to, as a list of faults."""
    faults = []
    seen, bad = unpinned(text)
    if not seen:
        faults.append("no `uses:` found at all")
    faults += [f"not pinned to a commit: {b}" for b in bad]

    perms = top_block(text, "permissions")
    if perms is None:
        faults.append("no top-level permissions")
    else:
        g = grants(perms[1], perms[0])
        if "*" in g or any(v != "read" and v != "none" for v in g.values()):
            faults.append(f"top-level permissions grant more than read: {g}")

    conc = top_block(text, "concurrency")
    if conc is None or not any(re.match(r"^\s+group:\s*\S", l)
                               for l in conc[1]):
        faults.append("no concurrency group")
    elif publishing and any(re.match(
            r"^\s+cancel-in-progress:\s*(?!false\b)\S", l) for l in conc[1]):
        faults.append("a publish run can be cancelled half way")

    jobs = jobs_of(text)
    if not jobs:
        faults.append("no jobs found")
    for name, body in jobs.items():
        t = job_key(body, "timeout-minutes")
        if t is None or not re.match(r"^\d+$", t[0]) or not (
                1 <= int(t[0]) <= 120):
            faults.append(f"job {name}: no timeout-minutes between 1 and 120")
        p = job_key(body, "permissions")
        if p is not None:
            for scope, level in grants(p[1], p[0]).items():
                if level == "write" and (scope, name) not in (
                        ("packages", "build-and-push"),
                        ("id-token", "build-and-push")):
                    faults.append(f"job {name}: {scope}: write")
                elif level not in ("read", "write", "none"):
                    faults.append(f"job {name}: {scope}: {level}")
    return faults


# The readers on a file that breaks every rule, and on one that keeps
# them — so neither "it sees nothing" nor "it rejects everything" passes.
_GOOD = (
    "name: x\n"
    "on: push\n"
    "permissions:\n  contents: read\n"
    "concurrency:\n  group: x-${{ github.ref }}\n  cancel-in-progress: false\n"
    "jobs:\n"
    "  build-and-push:\n    runs-on: ubuntu-latest\n    timeout-minutes: 30\n"
    "    permissions:\n      contents: read\n      packages: write\n"
    "    steps:\n"
    "      - uses: actions/checkout@" + "a" * 40 + " # v7.0.1\n")
_BAD = (
    "name: x\n"
    "on: push\n"
    "jobs:\n"
    "  suite:\n    runs-on: ubuntu-latest\n"
    "    permissions:\n      contents: write\n"
    "    steps:\n"
    "      - uses: actions/checkout@v4\n"
    "      - name: y\n        uses: peter-evans/dockerhub-description@"
    + "b" * 40 + "\n")
checks["the reader passes a workflow that keeps every rule"] = (
    workflow_faults(_GOOD, publishing=True) == [])
_bad_faults = workflow_faults(_BAD)
checks["…and names each rule a bad one breaks"] = (
    any("actions/checkout@v4" in f for f in _bad_faults)
    and any("dockerhub-description" in f for f in _bad_faults)
    and "no top-level permissions" in _bad_faults
    and "no concurrency group" in _bad_faults
    and any("timeout-minutes" in f for f in _bad_faults)
    and any("contents: write" in f for f in _bad_faults))
checks["…and a publish run that may be cancelled"] = (
    "a publish run can be cancelled half way" in workflow_faults(
        _GOOD.replace("cancel-in-progress: false", "cancel-in-progress: true"),
        publishing=True))
checks["…and a top level that grants write"] = any(
    "grant more than read" in f for f in workflow_faults(
        _GOOD.replace("permissions:\n  contents: read\n",
                      "permissions:\n  contents: write\n", 1)))

_wf_files = sorted(f for f in os.listdir(WORKFLOWS)
                   if f.endswith((".yml", ".yaml")))
checks["the three workflows are there to read"] = _wf_files == [
    "ci.yml", "docker-publish.yml", "dockerhub-description.yml"]
for wf in _wf_files:
    text = _read(os.path.join(WORKFLOWS, wf))
    faults = workflow_faults(text, publishing=(wf == "docker-publish.yml"))
    checks[f"{wf}: actions pinned to commits, read-only token, "
           f"timeouts, one run at a time"] = not faults
    for f in faults:
        print(f"      → {wf}: {f}")

# A run waiting in a concurrency group is cancelled by the next one that
# queues (GitHub's docs: "any existing pending job or workflow in the
# same concurrency group will be canceled"), unless `queue: max` is set.
# So on a push to main the group has to be the commit, or three pushes
# inside one suite run lose the middle commit's result.
_ci_conc = top_block(_read(os.path.join(WORKFLOWS, "ci.yml")) or "",
                     "concurrency")
_ci_body = _ci_conc[1] if _ci_conc else []
checks["ci.yml: on main every commit gets its own run"] = any(
    re.match(r"^\s+group:.*\bgithub\.sha\b", l) for l in _ci_body) or any(
    re.match(r"^\s+queue:\s*max\s*$", l) for l in _ci_body)

# The suite's JavaScript checks run in gjs and skip without it. A run on a
# machine without gjs is a run with fewer checks, so both suites install
# it, in the `suite` job of each workflow.
for _wf in ("ci.yml", "docker-publish.yml"):
    _suite = jobs_of(_read(os.path.join(WORKFLOWS, _wf)) or "").get(
        "suite", [])
    checks[f"{_wf}: the suite job installs gjs before it runs the suite"] = (
        any("apt-get install" in l and "gjs" in l for l in _suite)
        and "".join(_suite).find("apt-get install")
        < "".join(_suite).find("verify.py"))

# The suite's time limit. It is a setting, not a defect: the suite took
# 54 of its 60 minutes on the release commit, so a slower runner would
# have cut the tag's image off. The limit stays at least twice the last
# run the comment above it writes down, and the two suites (CI and the one
# in front of the image) carry the same one.
def suite_budget(text):
    """(limit in minutes, longest run in minutes the comment above names)."""
    body = jobs_of(text).get("suite", [])
    for i, line in enumerate(body):
        m = re.match(r"^    timeout-minutes:\s*(\d+)\s*$", line)
        if not m:
            continue
        runs, j = [], i - 1
        while j >= 0 and body[j].lstrip().startswith("#"):
            note = body[j]
            runs += [int(n) for n in re.findall(r"(\d+) minutes", note)]
            runs += [int(n) / 60 for n in re.findall(r"(\d+) s\b", note)]
            j -= 1
        return int(m.group(1)), (max(runs) if runs else None)
    return None, None


def budget_faults(budgets):
    out = []
    for name, (limit, run) in budgets.items():
        if limit is None or run is None:
            out.append(f"{name}: no limit or no measured run in its comment")
        elif limit < 2 * run:
            out.append(f"{name}: {limit} minutes is under twice the "
                       f"{run:g} the comment names")
    if len({v[0] for v in budgets.values()}) > 1:
        out.append("the suite jobs carry different limits")
    return out


_BUDGET_OK = ("jobs:\n  suite:\n    runs-on: x\n    # 54 minutes on abc.\n"
              "    timeout-minutes: 120\n")
checks["the suite's limit reader: twice the last run passes"] = (
    suite_budget(_BUDGET_OK) == (120, 54)
    and budget_faults({"a": suite_budget(_BUDGET_OK),
                       "b": suite_budget(_BUDGET_OK)}) == [])
checks["…60 minutes against a run of 54 is named"] = bool(budget_faults(
    {"a": suite_budget(_BUDGET_OK.replace("120", "60"))}))
checks["…a comment without a run is named"] = bool(budget_faults(
    {"a": suite_budget(_BUDGET_OK.replace("54 minutes", "no figure"))}))
checks["…two different limits are named"] = bool(budget_faults(
    {"a": suite_budget(_BUDGET_OK),
     "b": suite_budget(_BUDGET_OK.replace("120", "130"))}))
_budgets = {wf: suite_budget(_read(os.path.join(WORKFLOWS, wf)) or "")
            for wf in ("ci.yml", "docker-publish.yml")}
_bf = budget_faults(_budgets)
checks["ci.yml and docker-publish.yml: the suite's limit is twice the "
       "last run, and the same in both"] = not _bf
for _f in _bf:
    print(f"      → {_f}")

# The job that pushes is the one place with a write, and it says so
# itself rather than inheriting it.
_pub = _read(os.path.join(WORKFLOWS, "docker-publish.yml")) or ""
_bp = jobs_of(_pub).get("build-and-push", [])
_bp_perm = job_key(_bp, "permissions")
checks["the image push job asks for packages: write, id-token: write and contents: read"] = (
    _bp_perm is not None
    and grants(_bp_perm[1], _bp_perm[0]) == {"contents": "read",
                                             "packages": "write",
                                             "id-token": "write"})

# What the image says about where it came from.
_push_with = re.search(r"uses: docker/build-push-action@\S+.*?\n"
                       r"((?:\s{8,}.*\n)+)", _pub)
_with = _push_with.group(1) if _push_with else ""
checks["the image build asks for an SBOM"] = bool(
    re.search(r"^\s+sbom:\s*true\s*$", _with, re.M))
checks["…and for full provenance"] = bool(
    re.search(r"^\s+provenance:\s*mode=max\s*$", _with, re.M))
checks["…and hands the commit to the Dockerfile"] = bool(
    re.search(r"^\s+REVISION=\$\{\{ github\.sha \}\}\s*$", _with, re.M))

# Keyless signing: the digest that was pushed, once per repository, by the
# workflow's own identity, on tag runs only.
_job_text = "\n".join(_bp)
_sign = _job_text.split("- name: Sign the image", 1)[-1] if (
    "- name: Sign the image" in _job_text) else ""
checks["the publish job installs a pinned cosign"] = bool(re.search(
    r"uses: sigstore/cosign-installer@[0-9a-f]{40} # v\d", _job_text))
checks["…and signs the pushed digest, not a tag"] = bool(re.search(
    r'cosign sign --yes "\$\{IMG\}@\$\{DIGEST\}"', _sign)) and bool(
    re.search(r"DIGEST: \$\{\{ steps\.build\.outputs\.digest \}\}", _sign))
checks["…on a tag run only"] = len(re.findall(
    r"if: startsWith\(github\.ref, 'refs/tags/v'\)",
    _job_text.split("- name: Install cosign", 1)[-1])) == 2
checks["…and stops when the build gave no digest"] = (
    'if [[ -z "$DIGEST" ]]' in _sign and "exit 1" in _sign)
checks["id-token: write is on no other job"] = all(
    "id-token" not in "\n".join(b)
    for n, b in jobs_of(_pub).items() if n != "build-and-push")

# Dependabot watches the two things the build takes in from outside.
_dep = _read(os.path.join(ROOT, ".github", "dependabot.yml")) or ""
for _eco in ("github-actions", "docker"):
    checks[f"dependabot.yml watches {_eco}"] = bool(re.search(
        r'^\s*-\s*package-ecosystem:\s*"?%s"?\s*$' % _eco, _dep, re.M))
checks["…from the repository root, on a schedule"] = (
    len(re.findall(r'^\s+directory:\s*"/"\s*$', _dep, re.M)) == 2
    and len(re.findall(r'^\s+interval:\s*"?weekly"?\s*$', _dep, re.M)) == 2)


# ── the Dockerfile ────────────────────────────────────────────────────

_df = _read(DOCKERFILE) or ""
_froms = re.findall(r"^FROM\s+(\S+)", _df, re.M)
checks["the Dockerfile has a base image to read"] = bool(_froms)
checks["every base image is pinned by digest"] = bool(_froms) and all(
    re.search(r"@sha256:[0-9a-f]{64}$", f) for f in _froms)
for f in _froms:
    if not re.search(r"@sha256:[0-9a-f]{64}$", f):
        print(f"      → FROM {f}")
checks["the image carries the commit it was built from"] = bool(
    re.search(r"^ARG REVISION=", _df, re.M)) and bool(
    re.search(r'^LABEL org\.opencontainers\.image\.revision="\$\{REVISION\}"',
              _df, re.M))


# ── the build context ─────────────────────────────────────────────────

def _pattern_re(p):
    """One .dockerignore pattern as a regex, the way Docker reads it:
    `*` and `?` stop at a slash, `**` does not."""
    out, i = "", 0
    while i < len(p):
        if p.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif p.startswith("**", i):
            out += ".*"
            i += 2
        elif p[i] == "*":
            out += "[^/]*"
            i += 1
        elif p[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(p[i])
            i += 1
    return re.compile("^" + out + "$")


def ignore_rules(text):
    rules = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        neg = line.startswith("!")
        pat = os.path.normpath(line[1:] if neg else line).lstrip("/")
        rules.append((neg, _pattern_re(pat)))
    return rules


def in_context(path, rules):
    """Is `path` sent to the builder? Last matching rule wins, and a rule
    matches a file when it matches the file or any directory above it."""
    parts = path.split("/")
    prefixes = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
    included = True
    for neg, rx in rules:
        if any(rx.match(p) for p in prefixes):
            included = neg
    return included


def copied(path, dockerfile):
    """Does a `COPY` in the Dockerfile take `path`?"""
    for m in re.finditer(r"^COPY\s+(?!--from)(.+)$", dockerfile, re.M):
        srcs = m.group(1).split()[:-1]
        for s in srcs:
            s = s.rstrip("/")
            if path == s or path.startswith(s + "/"):
                return True
    return False


def _is_cache(path):
    return "__pycache__" in path.split("/") or path.endswith(".pyc")


_tracked = subprocess.run(["git", "-C", ROOT, "ls-files"],
                          capture_output=True, text=True).stdout.split()
if not _tracked:
    # The ratchet runs this in a copy with `.git` left out: walk it.
    for d, dirs, files in os.walk(ROOT):
        dirs[:] = [x for x in dirs if x != ".git"]
        for f in files:
            _tracked.append(os.path.relpath(os.path.join(d, f), ROOT))
_never = [".env", "docker-compose.dev.yml", "backups/docksentry-x.json",
          "audit-reports/notes.md", ".git/config", ".git/objects/ab/cdef",
          "app/__pycache__/main.cpython-312.pyc",
          "app/lang/__pycache__/x.cpython-312.pyc", "app/stray.pyc",
          "scripts/test_x.py", "VERIFICATION.md", "docs/security.md"]
_universe = sorted(set(_tracked) | set(_never))

# The reader first: with no .dockerignore at all, everything goes in.
checks["the context reader sends everything when nothing is ignored"] = all(
    in_context(p, []) for p in _never)
checks["…and leaves out a directory a pattern names"] = (
    not in_context("backups/a.json", ignore_rules("backups"))
    and in_context("app/a.py", ignore_rules("backups")))
checks["…and lets the last matching rule win"] = (
    in_context("app/a.py", ignore_rules("*\n!app"))
    and not in_context("app/__pycache__/a.pyc",
                       ignore_rules("*\n!app\n**/__pycache__")))

_rules = ignore_rules(_read(DOCKERIGNORE))
checks["there is a .dockerignore"] = _read(DOCKERIGNORE) is not None
_wrong_in = [p for p in _universe
             if in_context(p, _rules) and not (
                 copied(p, _df) and not _is_cache(p))]
_wrong_out = [p for p in _universe
              if copied(p, _df) and not _is_cache(p)
              and not in_context(p, _rules)]
checks["the build context is what the Dockerfile copies, nothing else"] = (
    not _wrong_in)
checks["…and everything it copies is in it"] = (
    not _wrong_out and any(copied(p, _df) for p in _universe))
for p in _wrong_in[:12]:
    print(f"      → sent to the builder: {p}")
for p in _wrong_out[:12]:
    print(f"      → copied but left out: {p}")


# ── what docs/security.md says about it ───────────────────────────────

_sec = _read(SECURITY_MD) or ""
checks["security.md no longer says there is no supply-chain risk"] = (
    bool(_sec) and "no supply-chain risk" not in _sec)
checks["…and says how the build is pinned instead"] = (
    "digest" in _sec and "commit" in _sec)
_row = [l for l in _sec.splitlines() if l.startswith("| Strong Web UI password")]
checks["…and the checklist does not call WEB_PASSWORD hashed"] = (
    len(_row) == 1 and "hashed internally" not in _row[0])
checks["…and says what CHAT_ID means in a group"] = (
    "TELEGRAM_ALLOWED_USERS" in _sec)
checks["…and says the images are signed and Dependabot proposes updates"] = (
    "cosign verify" in _sec and "Dependabot" in _sec)
checks["…and says signing starts with 3.0.0-beta.2 and earlier images have none"] = (
    "published from 3.0.0-beta.2 on" in _sec and "earlier images have none" in _sec)
checks["…and that ssh connections stay open for five minutes"] = (
    "ControlPersist" in _sec)


bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
