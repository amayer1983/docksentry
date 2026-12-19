#!/usr/bin/env python3
"""/audit, the dry run and /checkimages: one core, two renderers.

What the three "what would happen" answers contain — which inspect
fields a recreate would drop and in which order they are listed, what
Docksentry sees of itself, how a pending update would be applied (Compose
or standalone, which dependents restart, which major jump is held), and
how much `/cleanup` would free with what the grace period keeps — is
decided in `app/readouts.py`. Telegram and Discord only turn that into
their own text. This procedure holds them to it, the way
test_readouts_core.py does for /groups, /events, /settings and /hosts:

  * GOLDEN: every answer as the channels gave it before the split, byte
    for byte, through each channel's real entry point (Telegram's
    `_handle_message`, Discord's `_on_event`), in states the dispatch
    matrices never reach: containers with dropped and unknown inspect
    fields, an inspect that fails and one that does not parse, pending
    updates on Compose with and without a reachable file, group heads
    with dependents, a container in two groups, a major jump and a tag
    lookup that raises, reclaimable space with images the grace period
    holds back, a host whose `system df` is refused, and auto-cleanup on
    and off. The table was generated from the tree before the split
    (`--snapshot`), so a green run on the split tree is the proof that
    the move changed nothing a user reads.
  * the core itself: its data checked against values written out by
    hand, and that no channel keeps a private copy of a decision.

The worlds are the dispatch matrices' fixtures (imported), so the same
traps hold: anything reaching a real process or socket turns its row red.

`python3 scripts/test_readouts_preview.py --snapshot [--app DIR]` prints
the golden table from DIR's app code (default this tree's).
"""
import contextlib
import io
import json
import os
import pprint
import shutil
import sys

import test_telegram_dispatch_matrix as m        # noqa: E402  (sets sys.path)
import test_discord_dispatch_matrix as dm        # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


# ── the states ─────────────────────────────────────────────────────────
def _with(c, host=None, config=None, labels=None):
    """`c` with fields laid into its inspect output."""
    c["HostConfig"].update(host or {})
    c["Config"].update(config or {})
    c["Config"]["Labels"].update(labels or {})
    return c


def _compose(project, service, files, workdir="/opt/stacks"):
    return {"com.docker.compose.project": project,
            "com.docker.compose.service": service,
            "com.docker.compose.project.config_files": files,
            "com.docker.compose.project.working_dir": workdir}


#: `system df --format {{json .}}` per host in the rich state, as the CLI
#: prints it, and the dangling images' CreatedAt column: three from long
#: ago (prunable), two from far ahead (inside any grace period).
_DF = {
    "local": "\n".join(json.dumps(d) for d in (
        {"Type": "Images", "Reclaimable": "2.5GB (40%)"},
        {"Type": "Containers", "Reclaimable": "0B (0%)"},
        {"Type": "Local Volumes", "Reclaimable": "13.93GB (99%)"},
        {"Type": "Build Cache", "Reclaimable": "1GB"})),
    "nas": json.dumps({"Type": "Images", "Reclaimable": "512MB (10%)"}),
}
_IMAGES = {
    "local": "\n".join(["2000-01-01 00:00:00 +0000 UTC"] * 3
                       + ["2999-01-01 00:00:00 +0000 UTC"] * 2),
}

STATES = ("plain", "rich", "rich_auto")


def _answers(name):
    """(match, (rc, stdout, stderr)) laid over host `name`'s CLI."""
    out = []
    if name == "flaky":
        out.append((lambda a: a[:2] == ["system", "df"],
                    (1, "", "Error response from daemon: 403 Forbidden")))
    if name in _DF:
        out.append((lambda a: a[:2] == ["system", "df"],
                    (0, _DF[name], "")))
    if name in _IMAGES:
        out.append((lambda a: a[:1] == ["images"] and "dangling=true" in a,
                    (0, _IMAGES[name], "")))
    if name == "local":
        out.append((lambda a: a == ["inspect", "broken"],
                    (1, "", "Error response from daemon: permission denied "
                            "while trying to connect")))
        out.append((lambda a: a == ["inspect", "garbled"],
                    (0, "not json at all", "")))
    return out


def _extend(backend, name):
    real = backend._answer
    answers = _answers(name)

    def answer(a):
        for match, (rc, so, se) in answers:
            if match(a):
                return m._CP(a, rc, so, se)
        return real(a)
    backend._answer = answer


def _tags(checker):
    """The registry's highest tag: postgres has a major jump waiting, the
    CUDA image's lookup raises, the rest asks the stand-in as before."""
    real = checker.get_highest_semver_tag

    def tags(registry, repository, current_tag, *a, **kw):
        got = real(registry, repository, current_tag, *a, **kw)
        if "postgres" in repository:
            return "17.0.0", (17, 0, 0)
        if "cuda" in repository:
            raise RuntimeError("registry did not answer")
        return got
    checker.get_highest_semver_tag = tags


def _store_of(tg, host):
    return tg._store_for(host if tg.hosts else None)


def seed(cfg, tg, backends, checkers, state):
    """Lay `state` into a freshly built world. `tg` is its Telegram bot,
    which knows the host stores the way every channel asks them."""
    if state == "plain":
        return
    if state == "rich_auto":
        cfg.disk_warn_auto_cleanup = True
    data = cfg.data_dir
    site = os.path.join(data, "site")
    os.makedirs(site, exist_ok=True)
    reachable = os.path.join(site, "compose.yaml")
    with open(reachable, "w", encoding="utf-8") as f:
        f.write("services: {}\n")
    local = backends["local"]
    local.containers["web"] = _with(
        local.containers["web"], labels=_compose("site", "web", reachable,
                                                 site))
    for c in (
            _with(m._container("gpu", "nvidia/cuda:12.2.0"),
                  host={"CgroupParent": "/gpu.slice", "FooBar": 1,
                        "Isolation": "hyperv"},
                  config={"Zed": "x"},
                  labels=_compose("ml", "", "")),
            _with(m._container("pg", "postgres:16.1.0"),
                  labels=_compose("site", "pg",
                                  "/opt/stacks/site/missing.yaml")),
            _with(m._container("half", "alpine:3.20"),
                  host={"Isolation": "hyperv"}),
            _with(m._container("cfgonly", "alpine:3.20"),
                  config={"Zed": "y", "Alpha": ["a"]}),
            m._container("broken", "alpine:3.20"),
            m._container("garbled", "alpine:3.20")):
        local.containers[c["Name"][1:]] = c
    if "nas" in backends:
        nas = backends["nas"]
        nas.containers["media"] = _with(
            nas.containers["media"], host={"CgroupParent": "/nas.slice"})
    for name, b in backends.items():
        _extend(b, name)
    outdated = {"local": {"web", "pg", "gpu"}, "nas": {"web", "media"}}
    for name, ch in checkers.items():
        if name in outdated:
            ch.outdated = frozenset(outdated[name])
        if name == "local":
            _tags(ch)
    st = _store_of(tg, "local")
    st.save_group("site", "Site", ["web", "pg", "webdav"],
                  restart_dependents=True)
    st.save_group("solo", "Solo", ["gpu"], restart_dependents=True)
    # pg heads a second group, without dependents: the later one wins.
    st.save_group("quiet", "Quiet", ["pg", "db"])
    if "nas" in backends:
        nst = _store_of(tg, "nas")
        nst.save_group("nasgrp", "NAS", ["media", "web"],
                       restart_dependents=True)


def _checkers_of(tg, checker):
    if tg.hosts:
        return {h.name: h.checker for h in tg.hosts}
    return {"local": checker}


# ── the commands ───────────────────────────────────────────────────────
TG_SETUPS = ("multi", "one", "none")
TG_AUDIT = ("/audit", "/audit web", "/audit gpu", "/audit gpu @nas",
            "/audit gpu @all", "/audit half", "/audit cfgonly",
            "/audit broken", "/audit garbled", "/audit media",
            "/audit media @all", "/audit nope", "/audit @nas", "/audit g",
            "/audit gp extra words")
TG_IMAGES = ("/checkimages", "/checkimages @nas", "/checkimages @all",
             "/checkimages @typo")
TG_DRY = ("/dryrun", "/dryrun @nas", "/dryrun @all", "/check --dry-run",
          "/dryrun web")

DC_SETUPS = ("multi", "one")
DC_AUDIT = ((), (("container", "web"),), (("container", "gpu"),),
            (("container", "gpu"), ("host", "nas")),
            (("container", "gpu"), ("host", "all")),
            (("container", "half"),), (("container", "cfgonly"),),
            (("container", "broken"),), (("container", "garbled"),),
            (("container", "media"),), (("container", "nope"),),
            (("host", "nas"),), (("container", "g"),))
DC_IMAGES = ((), (("host", "nas"),), (("host", "all"),))


def _tg_cmds(state):
    if state == "rich_auto":
        return TG_IMAGES
    return TG_AUDIT + TG_IMAGES + TG_DRY


def _dc_cmds(state):
    images = [("checkimages", o) for o in DC_IMAGES]
    if state == "rich_auto":
        return images
    return [("audit", o) for o in DC_AUDIT] + images


# ── the drivers ────────────────────────────────────────────────────────
def _tg_row(setup, state, text):
    import hosts as hostslib
    hostslib.forget_unreachable()
    m.EVENTS.clear()
    del m.ESCAPES[:]
    del m.STARTED[:]
    del m.THREAD_ERRORS[:]
    real_clock = hostslib.time
    hostslib.time = m._FrozenClock
    try:
        bot, checker, backends, log, data = m.build(setup)
        seed(bot.config, bot, backends, _checkers_of(bot, checker), state)
        for b in backends.values():
            del b.calls[:]
        m.EVENTS.clear()
        rec = m._drive(bot, checker, backends, log, data, text, short=str)
    finally:
        hostslib.time = real_clock
    shutil.rmtree(data, ignore_errors=True)
    rec["escapes"] = list(m.ESCAPES)
    return rec


class _SeededDiscordRow(dm.Row):
    STATE = [None]

    def __init__(self, setup):
        super().__init__(setup)
        seed(self.cfg, self.tg, self.backends,
             _checkers_of(self.tg, None), self.STATE[0])


def _dc_row(setup, state, name, opts):
    real = dm.Row
    _SeededDiscordRow.STATE[0] = state
    dm.Row = _SeededDiscordRow
    try:
        rec, escapes = dm.run_scenario(setup, [("cmd", name, list(opts))])
    finally:
        dm.Row = real
    step = rec["steps"][0]
    return {"out": step.get("out", []), "hosts": step.get("hosts", {}),
            "events": step.get("events", []), "raised": step.get("raised"),
            "escapes": escapes}


def all_rows():
    """((channel, setup, state, label), record) for every row."""
    rows = []
    for state in STATES:
        for setup in TG_SETUPS:
            for text in _tg_cmds(state):
                rows.append((("telegram", setup, state, text),
                             lambda s=setup, st=state, t=text:
                             _tg_row(s, st, t)))
        for setup in DC_SETUPS:
            for name, opts in _dc_cmds(state):
                label = "/" + name + "".join(f" {k}:{v}" for k, v in opts)
                rows.append((("discord", setup, state, label),
                             lambda s=setup, st=state, n=name, o=opts:
                             _dc_row(s, st, n, o)))
    return rows


def _run_all():
    out = {}
    sink = io.StringIO()
    for key, fn in all_rows():
        with contextlib.redirect_stderr(sink):
            out[key] = fn()
    return out


def snapshot():
    got = _run_all()
    print("GOLDEN = {")
    for key, rec in got.items():
        print(f"    {key!r}:")
        print(textwrap_indent(pprint.pformat(rec, width=72, sort_dicts=True),
                              "        ") + ",")
    print("}")


def textwrap_indent(s, pre):
    return "\n".join(pre + line for line in s.splitlines())


# ── expected, generated by --snapshot from the tree before the split (028f44d) ──
# The 14 /dryrun rows' help text since the should-fix batch (29.11.2026):
# the notification is named by its heading ("🔄 N updates"), nothing else.
GOLDEN = {
    ('telegram', 'multi', 'plain', '/audit'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×2, '
                            'inspect t=10, ps -a -q t=15, inspect t=30, '
                            'inspect --format ×2'},
         'out': ['🔍 *Docksentry, looking at itself*\n'
                 '0 Compose container(s): 0 readable, 0 behind a wrong mount, '
                 '0 with nothing mounted.\n'
                 '• I am container `docksentry`\n'
                 '• 0 mount(s) of my own'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/audit web'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['✅ `web`: clean — every non-default HostConfig and Config '
                 'field is restored on recreate.'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/audit gpu'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['Container `gpu` not found.'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/audit gpu @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'nas': 'ps -a --format'},
         'out': ['Container `gpu` not found. @nas'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/audit gpu @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['Container `gpu` not found.'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/audit half'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['Container `half` not found.'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/audit cfgonly'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['Container `cfgonly` not found.'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/audit broken'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['Container `broken` not found.'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/audit garbled'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['Container `garbled` not found.'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/audit media'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format',
                   'nas': 'ps -a --format, inspect t=10'},
         'out': ['✅ `media`: clean — every non-default HostConfig and Config '
                 'field is restored on recreate. @nas'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/audit media @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format',
                   'nas': 'ps -a --format, inspect t=10'},
         'out': ['✅ `media`: clean — every non-default HostConfig and Config '
                 'field is restored on recreate. @nas'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/audit nope'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['Container `nope` not found.'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/audit @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ["Usage: `/audit container_name` — checks the container's "
                 "inspect for fields we don't restore on recreate."],
         'raised': None},
    ('telegram', 'multi', 'plain', '/audit g'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['Container `g` not found.'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/audit gp extra words'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['Container `gp` not found.'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'system df --format t=15',
                   'flaky': 'system df --format t=15, images --filter --format '
                            't=20',
                   'local': 'system df --format t=15, images --filter --format '
                            't=20',
                   'nas': 'system df --format t=15, images --filter --format '
                          't=20',
                   'refused': 'system df --format t=15'},
         'out': ['🧹 Nothing to clean up right now — no unused images or build '
                 'cache. @local',
                 '🧹 Nothing to clean up right now — no unused images or build '
                 'cache. @nas',
                 '⚠️ Host `dead` could not be checked: no answer within 15 '
                 'seconds @dead',
                 '⚠️ Host `refused` could not be checked: error during '
                 'connect: Post "http://docker.example.com/v1.54/ […] nstalled '
                 'on the remote host: stderr=ssh: connect to host 192.0.2.30 '
                 'port 22: Connection refused @refused',
                 '🧹 Nothing to clean up right now — no unused images or build '
                 'cache. @flaky'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/checkimages @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'nas': 'system df --format t=15, images --filter --format '
                          't=20'},
         'out': ['🧹 Nothing to clean up right now — no unused images or build '
                 'cache. @nas'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/checkimages @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'system df --format t=15',
                   'flaky': 'system df --format t=15, images --filter --format '
                            't=20',
                   'local': 'system df --format t=15, images --filter --format '
                            't=20',
                   'nas': 'system df --format t=15, images --filter --format '
                          't=20',
                   'refused': 'system df --format t=15'},
         'out': ['🧹 Nothing to clean up right now — no unused images or build '
                 'cache. @local',
                 '🧹 Nothing to clean up right now — no unused images or build '
                 'cache. @nas',
                 '⚠️ Host `dead` could not be checked: no answer within 15 '
                 'seconds @dead',
                 '⚠️ Host `refused` could not be checked: error during '
                 'connect: Post "http://docker.example.com/v1.54/ […] nstalled '
                 'on the remote host: stderr=ssh: connect to host 192.0.2.30 '
                 'port 22: Connection refused @refused',
                 '🧹 Nothing to clean up right now — no unused images or build '
                 'cache. @flaky'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/checkimages @typo'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['❌ Unknown host `typo`. Managed hosts: `local`, `nas`, '
                 '`dead`, `refused`, `flaky`'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/dryrun'):
        {'escapes': [],
         'events': ['check_all@local',
                    'tags@local:library/nginx',
                    'check_all@nas',
                    'tags@nas:library/nginx',
                    'check_all@dead',
                    'check_all@refused',
                    'check_all@flaky'],
         'hosts': {'dead': 'ps --format',
                   'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×2, '
                            'inspect --format t=10, inspect --format t=5, '
                            'inspect --format --type t=5, ps -q --no-trunc '
                            't=10, inspect --format t=20',
                   'nas': 'ps --format, inspect --format t=5, inspect t=60, '
                          'inspect --format ×2, inspect --format t=10, inspect '
                          '--format t=5',
                   'refused': 'ps --format'},
         'out': ['🔍 Checking for updates · 0/5\n'
                 '\n'
                 '⏳ `local`\n'
                 '· `nas`\n'
                 '· `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '<edit> 🔍 Checking for updates · 1/5\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '⏳ `nas`\n'
                 '· `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._',
                 '<edit> 🔍 Checking for updates · 2/5\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '🔄 `nas`: 1 update\n'
                 '⏳ `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) @nas '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._',
                 '<edit> 🔍 Checking for updates · 3/5\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '🔄 `nas`: 1 update\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⏳ `refused`\n'
                 '· `flaky`',
                 '<edit> 🔍 Checking for updates · 4/5\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '🔄 `nas`: 1 update\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⚠️ `refused` unreachable (connection refused) · next try in '
                 '60 s\n'
                 '⏳ `flaky`',
                 '<edit> 🔍 *Check complete*\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '🔄 `nas`: 1 update\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⚠️ `refused` unreachable (connection refused) · next try in '
                 '60 s\n'
                 '⚠️ Host `flaky` could not be checked: registry did not '
                 'answer in 15s'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/dryrun @nas'):
        {'escapes': [],
         'events': ['check_all@nas', 'tags@nas:library/nginx'],
         'hosts': {'local': 'inspect --format --type t=5, ps -q --no-trunc '
                            't=10, inspect --format t=20',
                   'nas': 'ps --format, inspect --format t=5, inspect t=60, '
                          'inspect --format ×2, inspect --format t=10, inspect '
                          '--format t=5'},
         'out': ['🔍 Checking for updates · 0/1\n\n⏳ `nas`',
                 '<edit> 🔍 *Check complete*\n\n🔄 `nas`: 1 update',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) @nas '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/dryrun @all'):
        {'escapes': [],
         'events': ['check_all@local',
                    'tags@local:library/nginx',
                    'check_all@nas',
                    'tags@nas:library/nginx',
                    'check_all@dead',
                    'check_all@refused',
                    'check_all@flaky'],
         'hosts': {'dead': 'ps --format',
                   'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×2, '
                            'inspect --format t=10, inspect --format t=5, '
                            'inspect --format --type t=5, ps -q --no-trunc '
                            't=10, inspect --format t=20',
                   'nas': 'ps --format, inspect --format t=5, inspect t=60, '
                          'inspect --format ×2, inspect --format t=10, inspect '
                          '--format t=5',
                   'refused': 'ps --format'},
         'out': ['🔍 Checking for updates · 0/5\n'
                 '\n'
                 '⏳ `local`\n'
                 '· `nas`\n'
                 '· `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '<edit> 🔍 Checking for updates · 1/5\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '⏳ `nas`\n'
                 '· `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._',
                 '<edit> 🔍 Checking for updates · 2/5\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '🔄 `nas`: 1 update\n'
                 '⏳ `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) @nas '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._',
                 '<edit> 🔍 Checking for updates · 3/5\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '🔄 `nas`: 1 update\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⏳ `refused`\n'
                 '· `flaky`',
                 '<edit> 🔍 Checking for updates · 4/5\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '🔄 `nas`: 1 update\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⚠️ `refused` unreachable (connection refused) · next try in '
                 '60 s\n'
                 '⏳ `flaky`',
                 '<edit> 🔍 *Check complete*\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '🔄 `nas`: 1 update\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⚠️ `refused` unreachable (connection refused) · next try in '
                 '60 s\n'
                 '⚠️ Host `flaky` could not be checked: registry did not '
                 'answer in 15s'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/check --dry-run'):
        {'escapes': [],
         'events': ['check_all@local',
                    'tags@local:library/nginx',
                    'check_all@nas',
                    'tags@nas:library/nginx',
                    'check_all@dead',
                    'check_all@refused',
                    'check_all@flaky'],
         'hosts': {'dead': 'ps --format',
                   'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×2, '
                            'inspect --format t=10, inspect --format t=5, '
                            'inspect --format --type t=5, ps -q --no-trunc '
                            't=10, inspect --format t=20',
                   'nas': 'ps --format, inspect --format t=5, inspect t=60, '
                          'inspect --format ×2, inspect --format t=10, inspect '
                          '--format t=5',
                   'refused': 'ps --format'},
         'out': ['🔍 Checking for updates · 0/5\n'
                 '\n'
                 '⏳ `local`\n'
                 '· `nas`\n'
                 '· `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '<edit> 🔍 Checking for updates · 1/5\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '⏳ `nas`\n'
                 '· `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._',
                 '<edit> 🔍 Checking for updates · 2/5\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '🔄 `nas`: 1 update\n'
                 '⏳ `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) @nas '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._',
                 '<edit> 🔍 Checking for updates · 3/5\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '🔄 `nas`: 1 update\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⏳ `refused`\n'
                 '· `flaky`',
                 '<edit> 🔍 Checking for updates · 4/5\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '🔄 `nas`: 1 update\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⚠️ `refused` unreachable (connection refused) · next try in '
                 '60 s\n'
                 '⏳ `flaky`',
                 '<edit> 🔍 *Check complete*\n'
                 '\n'
                 '🔄 `local`: 1 update\n'
                 '🔄 `nas`: 1 update\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⚠️ `refused` unreachable (connection refused) · next try in '
                 '60 s\n'
                 '⚠️ Host `flaky` could not be checked: registry did not '
                 'answer in 15s'],
         'raised': None},
    ('telegram', 'multi', 'plain', '/dryrun web'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*/check* — Trigger an update check now\n'
                 '\n'
                 'Forces an immediate scan instead of waiting for the next '
                 '`CRON_SCHEDULE` tick. Compares the local image digest of '
                 'every running container against the registry. Pending '
                 'updates land in a new "🔄 N updates" notification with '
                 'one-tap buttons.\n'
                 '\n'
                 '🧪 `/check --dry-run` previews what applying those updates '
                 '*would* do — recreate path (Compose vs standalone), '
                 'dependents that would restart, and major-version jumps — and '
                 'changes nothing.\n'
                 '\n'
                 '⚠️ Refuses while an update is already running (race-lock '
                 'since v1.18.9).'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×2, '
                            'inspect t=10, ps -a -q t=15, inspect t=30, '
                            'inspect --format ×2'},
         'out': ['🔍 *Docksentry, looking at itself*\n'
                 '0 Compose container(s): 0 readable, 0 behind a wrong mount, '
                 '0 with nothing mounted.\n'
                 '• I am container `docksentry`\n'
                 '• 0 mount(s) of my own'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit web'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['✅ `web`: clean — every non-default HostConfig and Config '
                 'field is restored on recreate.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit gpu'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `gpu` not found.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit gpu @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `gpu` not found.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit gpu @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `gpu` not found.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit half'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `half` not found.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit cfgonly'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `cfgonly` not found.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit broken'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `broken` not found.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit garbled'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `garbled` not found.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit media'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `media` not found.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit media @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `media` not found.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit nope'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `nope` not found.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `@nas` not found.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit g'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `g` not found.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/audit gp extra words'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `gp` not found.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Nothing to clean up right now — no unused images or build '
                 'cache.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/checkimages @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Nothing to clean up right now — no unused images or build '
                 'cache.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/checkimages @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Nothing to clean up right now — no unused images or build '
                 'cache.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/checkimages @typo'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Nothing to clean up right now — no unused images or build '
                 'cache.'],
         'raised': None},
    ('telegram', 'one', 'plain', '/dryrun'):
        {'escapes': [],
         'events': ['check_all@local', 'tags@local:library/nginx'],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×2, '
                            'inspect --format t=10, inspect --format t=5'},
         'out': ['🔍 Checking for updates...',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._'],
         'raised': None},
    ('telegram', 'one', 'plain', '/dryrun @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*/check* — Trigger an update check now\n'
                 '\n'
                 'Forces an immediate scan instead of waiting for the next '
                 '`CRON_SCHEDULE` tick. Compares the local image digest of '
                 'every running container against the registry. Pending '
                 'updates land in a new "🔄 N updates" notification with '
                 'one-tap buttons.\n'
                 '\n'
                 '🧪 `/check --dry-run` previews what applying those updates '
                 '*would* do — recreate path (Compose vs standalone), '
                 'dependents that would restart, and major-version jumps — and '
                 'changes nothing.\n'
                 '\n'
                 '⚠️ Refuses while an update is already running (race-lock '
                 'since v1.18.9).'],
         'raised': None},
    ('telegram', 'one', 'plain', '/dryrun @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*/check* — Trigger an update check now\n'
                 '\n'
                 'Forces an immediate scan instead of waiting for the next '
                 '`CRON_SCHEDULE` tick. Compares the local image digest of '
                 'every running container against the registry. Pending '
                 'updates land in a new "🔄 N updates" notification with '
                 'one-tap buttons.\n'
                 '\n'
                 '🧪 `/check --dry-run` previews what applying those updates '
                 '*would* do — recreate path (Compose vs standalone), '
                 'dependents that would restart, and major-version jumps — and '
                 'changes nothing.\n'
                 '\n'
                 '⚠️ Refuses while an update is already running (race-lock '
                 'since v1.18.9).'],
         'raised': None},
    ('telegram', 'one', 'plain', '/check --dry-run'):
        {'escapes': [],
         'events': ['check_all@local', 'tags@local:library/nginx'],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×2, '
                            'inspect --format t=10, inspect --format t=5'},
         'out': ['🔍 Checking for updates...',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._'],
         'raised': None},
    ('telegram', 'one', 'plain', '/dryrun web'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*/check* — Trigger an update check now\n'
                 '\n'
                 'Forces an immediate scan instead of waiting for the next '
                 '`CRON_SCHEDULE` tick. Compares the local image digest of '
                 'every running container against the registry. Pending '
                 'updates land in a new "🔄 N updates" notification with '
                 'one-tap buttons.\n'
                 '\n'
                 '🧪 `/check --dry-run` previews what applying those updates '
                 '*would* do — recreate path (Compose vs standalone), '
                 'dependents that would restart, and major-version jumps — and '
                 'changes nothing.\n'
                 '\n'
                 '⚠️ Refuses while an update is already running (race-lock '
                 'since v1.18.9).'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×2, '
                            'inspect t=10, ps -a -q t=15, inspect t=30, '
                            'inspect --format ×2'},
         'out': ['🔍 *Docksentry, looking at itself*\n'
                 '0 Compose container(s): 0 readable, 0 behind a wrong mount, '
                 '0 with nothing mounted.\n'
                 '• I am container `docksentry`\n'
                 '• 0 mount(s) of my own'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit web'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['✅ `web`: clean — every non-default HostConfig and Config '
                 'field is restored on recreate.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit gpu'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `gpu` not found.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit gpu @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `gpu` not found.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit gpu @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `gpu` not found.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit half'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `half` not found.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit cfgonly'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `cfgonly` not found.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit broken'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `broken` not found.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit garbled'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `garbled` not found.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit media'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `media` not found.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit media @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `media` not found.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit nope'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `nope` not found.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `@nas` not found.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit g'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `g` not found.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/audit gp extra words'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `gp` not found.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Nothing to clean up right now — no unused images or build '
                 'cache.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/checkimages @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Nothing to clean up right now — no unused images or build '
                 'cache.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/checkimages @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Nothing to clean up right now — no unused images or build '
                 'cache.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/checkimages @typo'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Nothing to clean up right now — no unused images or build '
                 'cache.'],
         'raised': None},
    ('telegram', 'none', 'plain', '/dryrun'):
        {'escapes': [],
         'events': ['check_all@local', 'tags@local:library/nginx'],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×2, '
                            'inspect --format t=10, inspect --format t=5'},
         'out': ['🔍 Checking for updates...',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._'],
         'raised': None},
    ('telegram', 'none', 'plain', '/dryrun @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*/check* — Trigger an update check now\n'
                 '\n'
                 'Forces an immediate scan instead of waiting for the next '
                 '`CRON_SCHEDULE` tick. Compares the local image digest of '
                 'every running container against the registry. Pending '
                 'updates land in a new "🔄 N updates" notification with '
                 'one-tap buttons.\n'
                 '\n'
                 '🧪 `/check --dry-run` previews what applying those updates '
                 '*would* do — recreate path (Compose vs standalone), '
                 'dependents that would restart, and major-version jumps — and '
                 'changes nothing.\n'
                 '\n'
                 '⚠️ Refuses while an update is already running (race-lock '
                 'since v1.18.9).'],
         'raised': None},
    ('telegram', 'none', 'plain', '/dryrun @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*/check* — Trigger an update check now\n'
                 '\n'
                 'Forces an immediate scan instead of waiting for the next '
                 '`CRON_SCHEDULE` tick. Compares the local image digest of '
                 'every running container against the registry. Pending '
                 'updates land in a new "🔄 N updates" notification with '
                 'one-tap buttons.\n'
                 '\n'
                 '🧪 `/check --dry-run` previews what applying those updates '
                 '*would* do — recreate path (Compose vs standalone), '
                 'dependents that would restart, and major-version jumps — and '
                 'changes nothing.\n'
                 '\n'
                 '⚠️ Refuses while an update is already running (race-lock '
                 'since v1.18.9).'],
         'raised': None},
    ('telegram', 'none', 'plain', '/check --dry-run'):
        {'escapes': [],
         'events': ['check_all@local', 'tags@local:library/nginx'],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×2, '
                            'inspect --format t=10, inspect --format t=5'},
         'out': ['🔍 Checking for updates...',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._'],
         'raised': None},
    ('telegram', 'none', 'plain', '/dryrun web'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*/check* — Trigger an update check now\n'
                 '\n'
                 'Forces an immediate scan instead of waiting for the next '
                 '`CRON_SCHEDULE` tick. Compares the local image digest of '
                 'every running container against the registry. Pending '
                 'updates land in a new "🔄 N updates" notification with '
                 'one-tap buttons.\n'
                 '\n'
                 '🧪 `/check --dry-run` previews what applying those updates '
                 '*would* do — recreate path (Compose vs standalone), '
                 'dependents that would restart, and major-version jumps — and '
                 'changes nothing.\n'
                 '\n'
                 '⚠️ Refuses while an update is already running (race-lock '
                 'since v1.18.9).'],
         'raised': None},
    ('discord', 'multi', 'plain', '/audit'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×2, '
                            'inspect t=10, ps -a -q t=15, inspect t=30, '
                            'inspect --format ×2'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔍 **Docksentry, looking at itself**\n'
                 '0 Compose container(s): 0 readable, 0 behind a wrong mount, '
                 '0 with nothing mounted.\n'
                 '• I am container `docksentry`\n'
                 '• 0 mount(s) of my own  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/audit container:web'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ✅ `web`: clean — every non-default HostConfig and '
                 'Config field is restored on recreate.  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/audit container:gpu'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `gpu` not found.  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/audit container:gpu host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'nas': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `gpu` not found. @nas  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/audit container:gpu host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `gpu` not found.  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/audit container:half'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `half` not found.  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/audit container:cfgonly'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `cfgonly` not found.  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/audit container:broken'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `broken` not found.  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/audit container:garbled'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `garbled` not found.  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/audit container:media'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format',
                   'nas': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ✅ `media`: clean — every non-default HostConfig and '
                 'Config field is restored on recreate. @nas  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/audit container:nope'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `nope` not found.  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/audit host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Usage: `/audit container_name` — checks the '
                 "container's inspect for fields we don't restore on "
                 'recreate.  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/audit container:g'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `g` not found.  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'system df --format t=15',
                   'flaky': 'system df --format t=15, images --filter --format '
                            't=20',
                   'local': 'system df --format t=15, images --filter --format '
                            't=20',
                   'nas': 'system df --format t=15, images --filter --format '
                          't=20',
                   'refused': 'system df --format t=15'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Reclaimable image space**\n'
                 '🧹 @local — nothing to reclaim.\n'
                 '🧹 @nas — nothing to reclaim.\n'
                 '⚠️ Host `dead` could not be checked: no answer within 15 '
                 'seconds\n'
                 '⚠️ Host `refused` could not be checked: error during '
                 'connect: Post "http://docker.example.com/v1.54/ […] nstalled '
                 'on the remote host: stderr=ssh: connect to host 192.0.2.30 '
                 'port 22: Connection refused\n'
                 '🧹 @flaky — nothing to reclaim.  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/checkimages host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'nas': 'system df --format t=15, images --filter --format '
                          't=20'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Reclaimable image space**\n'
                 '🧹 @nas — nothing to reclaim.  []'],
         'raised': None},
    ('discord', 'multi', 'plain', '/checkimages host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'system df --format t=15',
                   'flaky': 'system df --format t=15, images --filter --format '
                            't=20',
                   'local': 'system df --format t=15, images --filter --format '
                            't=20',
                   'nas': 'system df --format t=15, images --filter --format '
                          't=20',
                   'refused': 'system df --format t=15'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Reclaimable image space**\n'
                 '🧹 @local — nothing to reclaim.\n'
                 '🧹 @nas — nothing to reclaim.\n'
                 '⚠️ Host `dead` could not be checked: no answer within 15 '
                 'seconds\n'
                 '⚠️ Host `refused` could not be checked: error during '
                 'connect: Post "http://docker.example.com/v1.54/ […] nstalled '
                 'on the remote host: stderr=ssh: connect to host 192.0.2.30 '
                 'port 22: Connection refused\n'
                 '🧹 @flaky — nothing to reclaim.  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/audit'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×2, '
                            'inspect t=10, ps -a -q t=15, inspect t=30, '
                            'inspect --format ×2'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔍 **Docksentry, looking at itself**\n'
                 '0 Compose container(s): 0 readable, 0 behind a wrong mount, '
                 '0 with nothing mounted.\n'
                 '• I am container `docksentry`\n'
                 '• 0 mount(s) of my own  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/audit container:web'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ✅ `web`: clean — every non-default HostConfig and '
                 'Config field is restored on recreate.  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/audit container:gpu'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `gpu` not found.  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/audit container:gpu host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ❌ Unknown host `nas`. Managed hosts: `local`  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/audit container:gpu host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ❌ Unknown host `all`. Managed hosts: `local`  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/audit container:half'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `half` not found.  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/audit container:cfgonly'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `cfgonly` not found.  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/audit container:broken'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `broken` not found.  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/audit container:garbled'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `garbled` not found.  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/audit container:media'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `media` not found.  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/audit container:nope'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `nope` not found.  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/audit host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ❌ Unknown host `nas`. Managed hosts: `local`  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/audit container:g'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `g` not found.  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Reclaimable image space**\n'
                 '🧹 — nothing to reclaim.  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/checkimages host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ❌ Unknown host `nas`. Managed hosts: `local`  []'],
         'raised': None},
    ('discord', 'one', 'plain', '/checkimages host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ❌ Unknown host `all`. Managed hosts: `local`  []'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×8, '
                            'inspect t=10, ps -a -q t=15, inspect t=30, '
                            'inspect --format ×8'},
         'out': ['🔍 *Docksentry, looking at itself*\n'
                 '3 Compose container(s): 1 readable, 0 behind a wrong mount, '
                 '2 with nothing mounted.\n'
                 '• I am container `docksentry`\n'
                 '• 0 mount(s) of my own\n'
                 '• `gpu`: Compose labels but no file path recorded, so there '
                 'is nothing to reach. It is rebuilt from its inspect data.\n'
                 '• `pg`: `/opt/stacks/site/missing.yaml` is not here and '
                 'nothing is mounted over it. Mount `/opt/stacks/site` to '
                 'reach it.'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit web'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['✅ `web`: clean — every non-default HostConfig and Config '
                 'field is restored on recreate.'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit gpu'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `gpu`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.CgroupParent`\n'
                 '  • `HostConfig.Isolation`\n'
                 '\n'
                 '*HostConfig:*\n'
                 '  • `HostConfig.FooBar`\n'
                 '\n'
                 '*Config:*\n'
                 '  • `Config.Zed`\n'
                 '\n'
                 '📬 Please [open an '
                 'issue](https://github.com/amayer1983/docksentry/issues) with '
                 'this list so we can extend coverage.'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit gpu @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'nas': 'ps -a --format'},
         'out': ['Container `gpu` not found. @nas'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit gpu @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `gpu`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.CgroupParent`\n'
                 '  • `HostConfig.Isolation`\n'
                 '\n'
                 '*HostConfig:*\n'
                 '  • `HostConfig.FooBar`\n'
                 '\n'
                 '*Config:*\n'
                 '  • `Config.Zed`\n'
                 '\n'
                 '📬 Please [open an '
                 'issue](https://github.com/amayer1983/docksentry/issues) with '
                 'this list so we can extend coverage.'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit half'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `half`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.Isolation`'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit cfgonly'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `cfgonly`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '\n'
                 '*Config:*\n'
                 '  • `Config.Alpha`\n'
                 '  • `Config.Zed`\n'
                 '\n'
                 '📬 Please [open an '
                 'issue](https://github.com/amayer1983/docksentry/issues) with '
                 'this list so we can extend coverage.'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit broken'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ["❌ Couldn't inspect `broken`: Error response from daemon: "
                 'permission denied while trying to connect'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit garbled'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ["❌ Couldn't inspect `garbled`: Expecting value: line 1 column "
                 '1 (char 0)'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit media'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format',
                   'nas': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `media`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped. @nas\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.CgroupParent`'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit media @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format',
                   'nas': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `media`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped. @nas\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.CgroupParent`'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit nope'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['Container `nope` not found.'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ["Usage: `/audit container_name` — checks the container's "
                 "inspect for fields we don't restore on recreate."],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit g'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['Multiple matches: `gpu`, `garbled`. Be more specific.'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/audit gp extra words'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `gpu`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.CgroupParent`\n'
                 '  • `HostConfig.Isolation`\n'
                 '\n'
                 '*HostConfig:*\n'
                 '  • `HostConfig.FooBar`\n'
                 '\n'
                 '*Config:*\n'
                 '  • `Config.Zed`\n'
                 '\n'
                 '📬 Please [open an '
                 'issue](https://github.com/amayer1983/docksentry/issues) with '
                 'this list so we can extend coverage.'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'system df --format t=15',
                   'flaky': 'system df --format t=15',
                   'local': 'system df --format t=15, images --filter --format '
                            't=20',
                   'nas': 'system df --format t=15, images --filter --format '
                          't=20',
                   'refused': 'system df --format t=15'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '💡 Auto-cleanup on disk warning: OFF — set '
                 '`DISK_WARN_AUTO_CLEANUP=true` (or enable it in Web UI → '
                 'Settings) to reclaim automatically.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B. @local',
                 '🧹 Up to *512 MB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '💡 Auto-cleanup on disk warning: OFF — set '
                 '`DISK_WARN_AUTO_CLEANUP=true` (or enable it in Web UI → '
                 'Settings) to reclaim automatically. @nas',
                 '⚠️ Host `dead` could not be checked: no answer within 15 '
                 'seconds @dead',
                 '⚠️ Host `refused` could not be checked: error during '
                 'connect: Post "http://docker.example.com/v1.54/ […] nstalled '
                 'on the remote host: stderr=ssh: connect to host 192.0.2.30 '
                 'port 22: Connection refused @refused',
                 '⚠️ Host `flaky` could not be checked: system df blocked '
                 '(403) — socket-proxy may need SYSTEM=1 @flaky'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/checkimages @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'nas': 'system df --format t=15, images --filter --format '
                          't=20'},
         'out': ['🧹 Up to *512 MB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '💡 Auto-cleanup on disk warning: OFF — set '
                 '`DISK_WARN_AUTO_CLEANUP=true` (or enable it in Web UI → '
                 'Settings) to reclaim automatically. @nas'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/checkimages @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'system df --format t=15',
                   'flaky': 'system df --format t=15',
                   'local': 'system df --format t=15, images --filter --format '
                            't=20',
                   'nas': 'system df --format t=15, images --filter --format '
                          't=20',
                   'refused': 'system df --format t=15'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '💡 Auto-cleanup on disk warning: OFF — set '
                 '`DISK_WARN_AUTO_CLEANUP=true` (or enable it in Web UI → '
                 'Settings) to reclaim automatically.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B. @local',
                 '🧹 Up to *512 MB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '💡 Auto-cleanup on disk warning: OFF — set '
                 '`DISK_WARN_AUTO_CLEANUP=true` (or enable it in Web UI → '
                 'Settings) to reclaim automatically. @nas',
                 '⚠️ Host `dead` could not be checked: no answer within 15 '
                 'seconds @dead',
                 '⚠️ Host `refused` could not be checked: error during '
                 'connect: Post "http://docker.example.com/v1.54/ […] nstalled '
                 'on the remote host: stderr=ssh: connect to host 192.0.2.30 '
                 'port 22: Connection refused @refused',
                 '⚠️ Host `flaky` could not be checked: system df blocked '
                 '(403) — socket-proxy may need SYSTEM=1 @flaky'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/checkimages @typo'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['❌ Unknown host `typo`. Managed hosts: `local`, `nas`, '
                 '`dead`, `refused`, `flaky`'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/dryrun'):
        {'escapes': [],
         'events': ['check_all@local',
                    'tags@local:library/nginx',
                    'tags@local:nvidia/cuda',
                    'tags@local:library/postgres',
                    'check_all@nas',
                    'tags@nas:library/nginx',
                    'tags@nas:jellyfin/jellyfin',
                    'check_all@dead',
                    'check_all@refused',
                    'check_all@flaky'],
         'hosts': {'dead': 'ps --format',
                   'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×8, '
                            'inspect --format t=10, inspect --format t=5, '
                            'inspect --format t=10, inspect --format t=5 ×2, '
                            'inspect --format t=10, inspect --format t=5 ×2, '
                            'inspect --format --type t=5, ps -q --no-trunc '
                            't=10, inspect --format t=20',
                   'nas': 'ps --format, inspect --format t=5, inspect t=60, '
                          'inspect --format ×2, inspect --format t=10, inspect '
                          '--format t=5, inspect --format t=10, inspect '
                          '--format t=5 ×2',
                   'refused': 'ps --format'},
         'out': ['🔍 Checking for updates · 0/5\n'
                 '\n'
                 '⏳ `local`\n'
                 '· `nas`\n'
                 '· `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '<edit> 🔍 Checking for updates · 1/5\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '⏳ `nas`\n'
                 '· `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via Compose: `up -d web`\n'
                 '  ↪ would restart dependents: `webdav`\n'
                 '\n'
                 '• [gpu](https://hub.docker.com/r/nvidia/cuda) '
                 '(nvidia/cuda:12.2.0)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '• [pg](https://hub.docker.com/_/postgres) (postgres:16.1.0)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '  ⚠ major jump `16.1.0` → `17.0.0` — would ask to confirm '
                 'first\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._',
                 '<edit> 🔍 Checking for updates · 2/5\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '🔄 `nas`: 2 updates\n'
                 '⏳ `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) @nas '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '• [media](https://hub.docker.com/r/jellyfin/jellyfin) @nas '
                 '(jellyfin/jellyfin:10.9)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '  ↪ would restart dependents: `web`\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._',
                 '<edit> 🔍 Checking for updates · 3/5\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '🔄 `nas`: 2 updates\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⏳ `refused`\n'
                 '· `flaky`',
                 '<edit> 🔍 Checking for updates · 4/5\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '🔄 `nas`: 2 updates\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⚠️ `refused` unreachable (connection refused) · next try in '
                 '60 s\n'
                 '⏳ `flaky`',
                 '<edit> 🔍 *Check complete*\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '🔄 `nas`: 2 updates\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⚠️ `refused` unreachable (connection refused) · next try in '
                 '60 s\n'
                 '⚠️ Host `flaky` could not be checked: registry did not '
                 'answer in 15s'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/dryrun @nas'):
        {'escapes': [],
         'events': ['check_all@nas',
                    'tags@nas:library/nginx',
                    'tags@nas:jellyfin/jellyfin'],
         'hosts': {'local': 'inspect --format --type t=5, ps -q --no-trunc '
                            't=10, inspect --format t=20',
                   'nas': 'ps --format, inspect --format t=5, inspect t=60, '
                          'inspect --format ×2, inspect --format t=10, inspect '
                          '--format t=5, inspect --format t=10, inspect '
                          '--format t=5 ×2'},
         'out': ['🔍 Checking for updates · 0/1\n\n⏳ `nas`',
                 '<edit> 🔍 *Check complete*\n\n🔄 `nas`: 2 updates',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) @nas '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '• [media](https://hub.docker.com/r/jellyfin/jellyfin) @nas '
                 '(jellyfin/jellyfin:10.9)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '  ↪ would restart dependents: `web`\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/dryrun @all'):
        {'escapes': [],
         'events': ['check_all@local',
                    'tags@local:library/nginx',
                    'tags@local:nvidia/cuda',
                    'tags@local:library/postgres',
                    'check_all@nas',
                    'tags@nas:library/nginx',
                    'tags@nas:jellyfin/jellyfin',
                    'check_all@dead',
                    'check_all@refused',
                    'check_all@flaky'],
         'hosts': {'dead': 'ps --format',
                   'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×8, '
                            'inspect --format t=10, inspect --format t=5, '
                            'inspect --format t=10, inspect --format t=5 ×2, '
                            'inspect --format t=10, inspect --format t=5 ×2, '
                            'inspect --format --type t=5, ps -q --no-trunc '
                            't=10, inspect --format t=20',
                   'nas': 'ps --format, inspect --format t=5, inspect t=60, '
                          'inspect --format ×2, inspect --format t=10, inspect '
                          '--format t=5, inspect --format t=10, inspect '
                          '--format t=5 ×2',
                   'refused': 'ps --format'},
         'out': ['🔍 Checking for updates · 0/5\n'
                 '\n'
                 '⏳ `local`\n'
                 '· `nas`\n'
                 '· `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '<edit> 🔍 Checking for updates · 1/5\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '⏳ `nas`\n'
                 '· `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via Compose: `up -d web`\n'
                 '  ↪ would restart dependents: `webdav`\n'
                 '\n'
                 '• [gpu](https://hub.docker.com/r/nvidia/cuda) '
                 '(nvidia/cuda:12.2.0)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '• [pg](https://hub.docker.com/_/postgres) (postgres:16.1.0)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '  ⚠ major jump `16.1.0` → `17.0.0` — would ask to confirm '
                 'first\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._',
                 '<edit> 🔍 Checking for updates · 2/5\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '🔄 `nas`: 2 updates\n'
                 '⏳ `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) @nas '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '• [media](https://hub.docker.com/r/jellyfin/jellyfin) @nas '
                 '(jellyfin/jellyfin:10.9)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '  ↪ would restart dependents: `web`\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._',
                 '<edit> 🔍 Checking for updates · 3/5\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '🔄 `nas`: 2 updates\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⏳ `refused`\n'
                 '· `flaky`',
                 '<edit> 🔍 Checking for updates · 4/5\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '🔄 `nas`: 2 updates\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⚠️ `refused` unreachable (connection refused) · next try in '
                 '60 s\n'
                 '⏳ `flaky`',
                 '<edit> 🔍 *Check complete*\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '🔄 `nas`: 2 updates\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⚠️ `refused` unreachable (connection refused) · next try in '
                 '60 s\n'
                 '⚠️ Host `flaky` could not be checked: registry did not '
                 'answer in 15s'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/check --dry-run'):
        {'escapes': [],
         'events': ['check_all@local',
                    'tags@local:library/nginx',
                    'tags@local:nvidia/cuda',
                    'tags@local:library/postgres',
                    'check_all@nas',
                    'tags@nas:library/nginx',
                    'tags@nas:jellyfin/jellyfin',
                    'check_all@dead',
                    'check_all@refused',
                    'check_all@flaky'],
         'hosts': {'dead': 'ps --format',
                   'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×8, '
                            'inspect --format t=10, inspect --format t=5, '
                            'inspect --format t=10, inspect --format t=5 ×2, '
                            'inspect --format t=10, inspect --format t=5 ×2, '
                            'inspect --format --type t=5, ps -q --no-trunc '
                            't=10, inspect --format t=20',
                   'nas': 'ps --format, inspect --format t=5, inspect t=60, '
                          'inspect --format ×2, inspect --format t=10, inspect '
                          '--format t=5, inspect --format t=10, inspect '
                          '--format t=5 ×2',
                   'refused': 'ps --format'},
         'out': ['🔍 Checking for updates · 0/5\n'
                 '\n'
                 '⏳ `local`\n'
                 '· `nas`\n'
                 '· `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '<edit> 🔍 Checking for updates · 1/5\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '⏳ `nas`\n'
                 '· `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via Compose: `up -d web`\n'
                 '  ↪ would restart dependents: `webdav`\n'
                 '\n'
                 '• [gpu](https://hub.docker.com/r/nvidia/cuda) '
                 '(nvidia/cuda:12.2.0)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '• [pg](https://hub.docker.com/_/postgres) (postgres:16.1.0)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '  ⚠ major jump `16.1.0` → `17.0.0` — would ask to confirm '
                 'first\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._',
                 '<edit> 🔍 Checking for updates · 2/5\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '🔄 `nas`: 2 updates\n'
                 '⏳ `dead`\n'
                 '· `refused`\n'
                 '· `flaky`',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) @nas '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '• [media](https://hub.docker.com/r/jellyfin/jellyfin) @nas '
                 '(jellyfin/jellyfin:10.9)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '  ↪ would restart dependents: `web`\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._',
                 '<edit> 🔍 Checking for updates · 3/5\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '🔄 `nas`: 2 updates\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⏳ `refused`\n'
                 '· `flaky`',
                 '<edit> 🔍 Checking for updates · 4/5\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '🔄 `nas`: 2 updates\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⚠️ `refused` unreachable (connection refused) · next try in '
                 '60 s\n'
                 '⏳ `flaky`',
                 '<edit> 🔍 *Check complete*\n'
                 '\n'
                 '🔄 `local`: 3 updates\n'
                 '🔄 `nas`: 2 updates\n'
                 '⚠️ `dead` unreachable (Docker is not answering) · next try '
                 'in 60 s\n'
                 '⚠️ `refused` unreachable (connection refused) · next try in '
                 '60 s\n'
                 '⚠️ Host `flaky` could not be checked: registry did not '
                 'answer in 15s'],
         'raised': None},
    ('telegram', 'multi', 'rich', '/dryrun web'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*/check* — Trigger an update check now\n'
                 '\n'
                 'Forces an immediate scan instead of waiting for the next '
                 '`CRON_SCHEDULE` tick. Compares the local image digest of '
                 'every running container against the registry. Pending '
                 'updates land in a new "🔄 N updates" notification with '
                 'one-tap buttons.\n'
                 '\n'
                 '🧪 `/check --dry-run` previews what applying those updates '
                 '*would* do — recreate path (Compose vs standalone), '
                 'dependents that would restart, and major-version jumps — and '
                 'changes nothing.\n'
                 '\n'
                 '⚠️ Refuses while an update is already running (race-lock '
                 'since v1.18.9).'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×8, '
                            'inspect t=10, ps -a -q t=15, inspect t=30, '
                            'inspect --format ×8'},
         'out': ['🔍 *Docksentry, looking at itself*\n'
                 '3 Compose container(s): 1 readable, 0 behind a wrong mount, '
                 '2 with nothing mounted.\n'
                 '• I am container `docksentry`\n'
                 '• 0 mount(s) of my own\n'
                 '• `gpu`: Compose labels but no file path recorded, so there '
                 'is nothing to reach. It is rebuilt from its inspect data.\n'
                 '• `pg`: `/opt/stacks/site/missing.yaml` is not here and '
                 'nothing is mounted over it. Mount `/opt/stacks/site` to '
                 'reach it.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit web'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['✅ `web`: clean — every non-default HostConfig and Config '
                 'field is restored on recreate.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit gpu'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `gpu`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.CgroupParent`\n'
                 '  • `HostConfig.Isolation`\n'
                 '\n'
                 '*HostConfig:*\n'
                 '  • `HostConfig.FooBar`\n'
                 '\n'
                 '*Config:*\n'
                 '  • `Config.Zed`\n'
                 '\n'
                 '📬 Please [open an '
                 'issue](https://github.com/amayer1983/docksentry/issues) with '
                 'this list so we can extend coverage.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit gpu @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `gpu`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.CgroupParent`\n'
                 '  • `HostConfig.Isolation`\n'
                 '\n'
                 '*HostConfig:*\n'
                 '  • `HostConfig.FooBar`\n'
                 '\n'
                 '*Config:*\n'
                 '  • `Config.Zed`\n'
                 '\n'
                 '📬 Please [open an '
                 'issue](https://github.com/amayer1983/docksentry/issues) with '
                 'this list so we can extend coverage.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit gpu @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `gpu`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.CgroupParent`\n'
                 '  • `HostConfig.Isolation`\n'
                 '\n'
                 '*HostConfig:*\n'
                 '  • `HostConfig.FooBar`\n'
                 '\n'
                 '*Config:*\n'
                 '  • `Config.Zed`\n'
                 '\n'
                 '📬 Please [open an '
                 'issue](https://github.com/amayer1983/docksentry/issues) with '
                 'this list so we can extend coverage.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit half'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `half`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.Isolation`'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit cfgonly'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `cfgonly`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '\n'
                 '*Config:*\n'
                 '  • `Config.Alpha`\n'
                 '  • `Config.Zed`\n'
                 '\n'
                 '📬 Please [open an '
                 'issue](https://github.com/amayer1983/docksentry/issues) with '
                 'this list so we can extend coverage.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit broken'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ["❌ Couldn't inspect `broken`: Error response from daemon: "
                 'permission denied while trying to connect'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit garbled'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ["❌ Couldn't inspect `garbled`: Expecting value: line 1 column "
                 '1 (char 0)'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit media'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `media` not found.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit media @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `media` not found.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit nope'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `nope` not found.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `@nas` not found.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit g'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Multiple matches: `gpu`, `garbled`. Be more specific.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/audit gp extra words'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `gpu`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.CgroupParent`\n'
                 '  • `HostConfig.Isolation`\n'
                 '\n'
                 '*HostConfig:*\n'
                 '  • `HostConfig.FooBar`\n'
                 '\n'
                 '*Config:*\n'
                 '  • `Config.Zed`\n'
                 '\n'
                 '📬 Please [open an '
                 'issue](https://github.com/amayer1983/docksentry/issues) with '
                 'this list so we can extend coverage.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '💡 Auto-cleanup on disk warning: OFF — set '
                 '`DISK_WARN_AUTO_CLEANUP=true` (or enable it in Web UI → '
                 'Settings) to reclaim automatically.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/checkimages @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '💡 Auto-cleanup on disk warning: OFF — set '
                 '`DISK_WARN_AUTO_CLEANUP=true` (or enable it in Web UI → '
                 'Settings) to reclaim automatically.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/checkimages @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '💡 Auto-cleanup on disk warning: OFF — set '
                 '`DISK_WARN_AUTO_CLEANUP=true` (or enable it in Web UI → '
                 'Settings) to reclaim automatically.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/checkimages @typo'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '💡 Auto-cleanup on disk warning: OFF — set '
                 '`DISK_WARN_AUTO_CLEANUP=true` (or enable it in Web UI → '
                 'Settings) to reclaim automatically.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'one', 'rich', '/dryrun'):
        {'escapes': [],
         'events': ['check_all@local',
                    'tags@local:library/nginx',
                    'tags@local:nvidia/cuda',
                    'tags@local:library/postgres'],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×8, '
                            'inspect --format t=10, inspect --format t=5, '
                            'inspect --format t=10, inspect --format t=5 ×2, '
                            'inspect --format t=10, inspect --format t=5 ×2'},
         'out': ['🔍 Checking for updates...',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via Compose: `up -d web`\n'
                 '  ↪ would restart dependents: `webdav`\n'
                 '\n'
                 '• [gpu](https://hub.docker.com/r/nvidia/cuda) '
                 '(nvidia/cuda:12.2.0)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '• [pg](https://hub.docker.com/_/postgres) (postgres:16.1.0)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '  ⚠ major jump `16.1.0` → `17.0.0` — would ask to confirm '
                 'first\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._'],
         'raised': None},
    ('telegram', 'one', 'rich', '/dryrun @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*/check* — Trigger an update check now\n'
                 '\n'
                 'Forces an immediate scan instead of waiting for the next '
                 '`CRON_SCHEDULE` tick. Compares the local image digest of '
                 'every running container against the registry. Pending '
                 'updates land in a new "🔄 N updates" notification with '
                 'one-tap buttons.\n'
                 '\n'
                 '🧪 `/check --dry-run` previews what applying those updates '
                 '*would* do — recreate path (Compose vs standalone), '
                 'dependents that would restart, and major-version jumps — and '
                 'changes nothing.\n'
                 '\n'
                 '⚠️ Refuses while an update is already running (race-lock '
                 'since v1.18.9).'],
         'raised': None},
    ('telegram', 'one', 'rich', '/dryrun @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*/check* — Trigger an update check now\n'
                 '\n'
                 'Forces an immediate scan instead of waiting for the next '
                 '`CRON_SCHEDULE` tick. Compares the local image digest of '
                 'every running container against the registry. Pending '
                 'updates land in a new "🔄 N updates" notification with '
                 'one-tap buttons.\n'
                 '\n'
                 '🧪 `/check --dry-run` previews what applying those updates '
                 '*would* do — recreate path (Compose vs standalone), '
                 'dependents that would restart, and major-version jumps — and '
                 'changes nothing.\n'
                 '\n'
                 '⚠️ Refuses while an update is already running (race-lock '
                 'since v1.18.9).'],
         'raised': None},
    ('telegram', 'one', 'rich', '/check --dry-run'):
        {'escapes': [],
         'events': ['check_all@local',
                    'tags@local:library/nginx',
                    'tags@local:nvidia/cuda',
                    'tags@local:library/postgres'],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×8, '
                            'inspect --format t=10, inspect --format t=5, '
                            'inspect --format t=10, inspect --format t=5 ×2, '
                            'inspect --format t=10, inspect --format t=5 ×2'},
         'out': ['🔍 Checking for updates...',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via Compose: `up -d web`\n'
                 '  ↪ would restart dependents: `webdav`\n'
                 '\n'
                 '• [gpu](https://hub.docker.com/r/nvidia/cuda) '
                 '(nvidia/cuda:12.2.0)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '• [pg](https://hub.docker.com/_/postgres) (postgres:16.1.0)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '  ⚠ major jump `16.1.0` → `17.0.0` — would ask to confirm '
                 'first\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._'],
         'raised': None},
    ('telegram', 'one', 'rich', '/dryrun web'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*/check* — Trigger an update check now\n'
                 '\n'
                 'Forces an immediate scan instead of waiting for the next '
                 '`CRON_SCHEDULE` tick. Compares the local image digest of '
                 'every running container against the registry. Pending '
                 'updates land in a new "🔄 N updates" notification with '
                 'one-tap buttons.\n'
                 '\n'
                 '🧪 `/check --dry-run` previews what applying those updates '
                 '*would* do — recreate path (Compose vs standalone), '
                 'dependents that would restart, and major-version jumps — and '
                 'changes nothing.\n'
                 '\n'
                 '⚠️ Refuses while an update is already running (race-lock '
                 'since v1.18.9).'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×8, '
                            'inspect t=10, ps -a -q t=15, inspect t=30, '
                            'inspect --format ×8'},
         'out': ['🔍 *Docksentry, looking at itself*\n'
                 '3 Compose container(s): 1 readable, 0 behind a wrong mount, '
                 '2 with nothing mounted.\n'
                 '• I am container `docksentry`\n'
                 '• 0 mount(s) of my own\n'
                 '• `gpu`: Compose labels but no file path recorded, so there '
                 'is nothing to reach. It is rebuilt from its inspect data.\n'
                 '• `pg`: `/opt/stacks/site/missing.yaml` is not here and '
                 'nothing is mounted over it. Mount `/opt/stacks/site` to '
                 'reach it.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit web'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['✅ `web`: clean — every non-default HostConfig and Config '
                 'field is restored on recreate.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit gpu'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `gpu`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.CgroupParent`\n'
                 '  • `HostConfig.Isolation`\n'
                 '\n'
                 '*HostConfig:*\n'
                 '  • `HostConfig.FooBar`\n'
                 '\n'
                 '*Config:*\n'
                 '  • `Config.Zed`\n'
                 '\n'
                 '📬 Please [open an '
                 'issue](https://github.com/amayer1983/docksentry/issues) with '
                 'this list so we can extend coverage.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit gpu @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `gpu`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.CgroupParent`\n'
                 '  • `HostConfig.Isolation`\n'
                 '\n'
                 '*HostConfig:*\n'
                 '  • `HostConfig.FooBar`\n'
                 '\n'
                 '*Config:*\n'
                 '  • `Config.Zed`\n'
                 '\n'
                 '📬 Please [open an '
                 'issue](https://github.com/amayer1983/docksentry/issues) with '
                 'this list so we can extend coverage.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit gpu @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `gpu`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.CgroupParent`\n'
                 '  • `HostConfig.Isolation`\n'
                 '\n'
                 '*HostConfig:*\n'
                 '  • `HostConfig.FooBar`\n'
                 '\n'
                 '*Config:*\n'
                 '  • `Config.Zed`\n'
                 '\n'
                 '📬 Please [open an '
                 'issue](https://github.com/amayer1983/docksentry/issues) with '
                 'this list so we can extend coverage.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit half'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `half`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.Isolation`'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit cfgonly'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `cfgonly`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '\n'
                 '*Config:*\n'
                 '  • `Config.Alpha`\n'
                 '  • `Config.Zed`\n'
                 '\n'
                 '📬 Please [open an '
                 'issue](https://github.com/amayer1983/docksentry/issues) with '
                 'this list so we can extend coverage.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit broken'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ["❌ Couldn't inspect `broken`: Error response from daemon: "
                 'permission denied while trying to connect'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit garbled'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ["❌ Couldn't inspect `garbled`: Expecting value: line 1 column "
                 '1 (char 0)'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit media'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `media` not found.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit media @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `media` not found.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit nope'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `nope` not found.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Container `@nas` not found.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit g'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['Multiple matches: `gpu`, `garbled`. Be more specific.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/audit gp extra words'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['🔍 *Audit for* `gpu`:\n'
                 '\n'
                 'The following fields are non-default in your inspect but NOT '
                 "restored by `_build_run_args`. On recreate they'd be "
                 'silently dropped.\n'
                 '*Skipped on purpose* — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `HostConfig.CgroupParent`\n'
                 '  • `HostConfig.Isolation`\n'
                 '\n'
                 '*HostConfig:*\n'
                 '  • `HostConfig.FooBar`\n'
                 '\n'
                 '*Config:*\n'
                 '  • `Config.Zed`\n'
                 '\n'
                 '📬 Please [open an '
                 'issue](https://github.com/amayer1983/docksentry/issues) with '
                 'this list so we can extend coverage.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '💡 Auto-cleanup on disk warning: OFF — set '
                 '`DISK_WARN_AUTO_CLEANUP=true` (or enable it in Web UI → '
                 'Settings) to reclaim automatically.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/checkimages @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '💡 Auto-cleanup on disk warning: OFF — set '
                 '`DISK_WARN_AUTO_CLEANUP=true` (or enable it in Web UI → '
                 'Settings) to reclaim automatically.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/checkimages @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '💡 Auto-cleanup on disk warning: OFF — set '
                 '`DISK_WARN_AUTO_CLEANUP=true` (or enable it in Web UI → '
                 'Settings) to reclaim automatically.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/checkimages @typo'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '💡 Auto-cleanup on disk warning: OFF — set '
                 '`DISK_WARN_AUTO_CLEANUP=true` (or enable it in Web UI → '
                 'Settings) to reclaim automatically.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'none', 'rich', '/dryrun'):
        {'escapes': [],
         'events': ['check_all@local',
                    'tags@local:library/nginx',
                    'tags@local:nvidia/cuda',
                    'tags@local:library/postgres'],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×8, '
                            'inspect --format t=10, inspect --format t=5, '
                            'inspect --format t=10, inspect --format t=5 ×2, '
                            'inspect --format t=10, inspect --format t=5 ×2'},
         'out': ['🔍 Checking for updates...',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via Compose: `up -d web`\n'
                 '  ↪ would restart dependents: `webdav`\n'
                 '\n'
                 '• [gpu](https://hub.docker.com/r/nvidia/cuda) '
                 '(nvidia/cuda:12.2.0)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '• [pg](https://hub.docker.com/_/postgres) (postgres:16.1.0)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '  ⚠ major jump `16.1.0` → `17.0.0` — would ask to confirm '
                 'first\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._'],
         'raised': None},
    ('telegram', 'none', 'rich', '/dryrun @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*/check* — Trigger an update check now\n'
                 '\n'
                 'Forces an immediate scan instead of waiting for the next '
                 '`CRON_SCHEDULE` tick. Compares the local image digest of '
                 'every running container against the registry. Pending '
                 'updates land in a new "🔄 N updates" notification with '
                 'one-tap buttons.\n'
                 '\n'
                 '🧪 `/check --dry-run` previews what applying those updates '
                 '*would* do — recreate path (Compose vs standalone), '
                 'dependents that would restart, and major-version jumps — and '
                 'changes nothing.\n'
                 '\n'
                 '⚠️ Refuses while an update is already running (race-lock '
                 'since v1.18.9).'],
         'raised': None},
    ('telegram', 'none', 'rich', '/dryrun @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*/check* — Trigger an update check now\n'
                 '\n'
                 'Forces an immediate scan instead of waiting for the next '
                 '`CRON_SCHEDULE` tick. Compares the local image digest of '
                 'every running container against the registry. Pending '
                 'updates land in a new "🔄 N updates" notification with '
                 'one-tap buttons.\n'
                 '\n'
                 '🧪 `/check --dry-run` previews what applying those updates '
                 '*would* do — recreate path (Compose vs standalone), '
                 'dependents that would restart, and major-version jumps — and '
                 'changes nothing.\n'
                 '\n'
                 '⚠️ Refuses while an update is already running (race-lock '
                 'since v1.18.9).'],
         'raised': None},
    ('telegram', 'none', 'rich', '/check --dry-run'):
        {'escapes': [],
         'events': ['check_all@local',
                    'tags@local:library/nginx',
                    'tags@local:nvidia/cuda',
                    'tags@local:library/postgres'],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×8, '
                            'inspect --format t=10, inspect --format t=5, '
                            'inspect --format t=10, inspect --format t=5 ×2, '
                            'inspect --format t=10, inspect --format t=5 ×2'},
         'out': ['🔍 Checking for updates...',
                 '🧪 *Dry run — what an update would do*\n'
                 '_Nothing is changed below._\n'
                 '\n'
                 '• [web](https://github.com/example/web/releases/latest) '
                 '(nginx:1.25)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via Compose: `up -d web`\n'
                 '  ↪ would restart dependents: `webdav`\n'
                 '\n'
                 '• [gpu](https://hub.docker.com/r/nvidia/cuda) '
                 '(nvidia/cuda:12.2.0)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '\n'
                 '• [pg](https://hub.docker.com/_/postgres) (postgres:16.1.0)\n'
                 '  📦 10 MB | 🗓️ Image from 2026-01-01\n'
                 '  ↪ via standalone recreate (rebuilt from `docker inspect`)\n'
                 '  ⚠ major jump `16.1.0` → `17.0.0` — would ask to confirm '
                 'first\n'
                 '\n'
                 '\n'
                 '_Nothing was changed. Run /check and tap Update to apply._'],
         'raised': None},
    ('telegram', 'none', 'rich', '/dryrun web'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*/check* — Trigger an update check now\n'
                 '\n'
                 'Forces an immediate scan instead of waiting for the next '
                 '`CRON_SCHEDULE` tick. Compares the local image digest of '
                 'every running container against the registry. Pending '
                 'updates land in a new "🔄 N updates" notification with '
                 'one-tap buttons.\n'
                 '\n'
                 '🧪 `/check --dry-run` previews what applying those updates '
                 '*would* do — recreate path (Compose vs standalone), '
                 'dependents that would restart, and major-version jumps — and '
                 'changes nothing.\n'
                 '\n'
                 '⚠️ Refuses while an update is already running (race-lock '
                 'since v1.18.9).'],
         'raised': None},
    ('discord', 'multi', 'rich', '/audit'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×8, '
                            'inspect t=10, ps -a -q t=15, inspect t=30, '
                            'inspect --format ×8'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔍 **Docksentry, looking at itself**\n'
                 '3 Compose container(s): 1 readable, 0 behind a wrong mount, '
                 '2 with nothing mounted.\n'
                 '• I am container `docksentry`\n'
                 '• 0 mount(s) of my own\n'
                 '• `gpu`: Compose labels but no file path recorded, so there '
                 'is nothing to reach. It is rebuilt from its inspect data.\n'
                 '• `pg`: `…#b4e66af6ad  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/audit container:web'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ✅ `web`: clean — every non-default HostConfig and '
                 'Config field is restored on recreate.  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/audit container:gpu'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔍 `gpu` — fields we would not carry over:\n'
                 '**Skipped on purpose** — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `CgroupParent`\n'
                 '  • `Isolation`\n'
                 '\n'
                 '**HostConfig:**\n'
                 '  • `FooBar`\n'
                 '\n'
                 '**Config:**\n'
                 '  • `Zed`  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/audit container:gpu host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'nas': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `gpu` not found. @nas  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/audit container:gpu host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔍 `gpu` — fields we would not carry over:\n'
                 '**Skipped on purpose** — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `CgroupParent`\n'
                 '  • `Isolation`\n'
                 '\n'
                 '**HostConfig:**\n'
                 '  • `FooBar`\n'
                 '\n'
                 '**Config:**\n'
                 '  • `Zed`  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/audit container:half'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔍 `half` — fields we would not carry over:\n'
                 '**Skipped on purpose** — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `Isolation`  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/audit container:cfgonly'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔍 `cfgonly` — fields we would not carry over:\n'
                 '\n'
                 '**Config:**\n'
                 '  • `Alpha`\n'
                 '  • `Zed`  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/audit container:broken'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 "<edit> ❌ Couldn't inspect `broken`: Error response from "
                 'daemon: permission denied while trying to connect  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/audit container:garbled'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 "<edit> ❌ Couldn't inspect `garbled`: Expecting value: line 1 "
                 'column 1 (char 0)  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/audit container:media'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format',
                   'nas': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔍 `media` — fields we would not carry over: @nas\n'
                 '**Skipped on purpose** — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `CgroupParent`  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/audit container:nope'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `nope` not found.  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/audit host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Usage: `/audit container_name` — checks the '
                 "container's inspect for fields we don't restore on "
                 'recreate.  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/audit container:g'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'ps -a --format',
                   'flaky': 'ps -a --format',
                   'local': 'ps -a --format',
                   'nas': 'ps -a --format',
                   'refused': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Multiple matches: `gpu`, `garbled`. Be more '
                 'specific.  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'system df --format t=15',
                   'flaky': 'system df --format t=15',
                   'local': 'system df --format t=15, images --filter --format '
                            't=20',
                   'nas': 'system df --format t=15, images --filter --format '
                          't=20',
                   'refused': 'system df --format t=15'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Reclaimable image space**\n'
                 '🧹 @local — 2.5 GB reclaimable.\n'
                 '🧹 @nas — 512 MB reclaimable.\n'
                 '⚠️ Host `dead` could not be checked: no answer within 15 '
                 'seconds\n'
                 '⚠️ Host `refused` could not be checked: error during '
                 'connect: Post "http://docker.example.com/v1.54/ […] nstalled '
                 'on the remote host: stderr=ssh: c…#e80e254c17  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/checkimages host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'nas': 'system df --format t=15, images --filter --format '
                          't=20'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Reclaimable image space**\n'
                 '🧹 @nas — 512 MB reclaimable.\n'
                 'Run `/cleanup` to free it.  []'],
         'raised': None},
    ('discord', 'multi', 'rich', '/checkimages host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'system df --format t=15',
                   'flaky': 'system df --format t=15',
                   'local': 'system df --format t=15, images --filter --format '
                            't=20',
                   'nas': 'system df --format t=15, images --filter --format '
                          't=20',
                   'refused': 'system df --format t=15'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Reclaimable image space**\n'
                 '🧹 @local — 2.5 GB reclaimable.\n'
                 '🧹 @nas — 512 MB reclaimable.\n'
                 '⚠️ Host `dead` could not be checked: no answer within 15 '
                 'seconds\n'
                 '⚠️ Host `refused` could not be checked: error during '
                 'connect: Post "http://docker.example.com/v1.54/ […] nstalled '
                 'on the remote host: stderr=ssh: c…#e80e254c17  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/audit'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format, inspect --format --type t=5, ps -q '
                            '--no-trunc t=10, inspect --format t=20, inspect '
                            '--format t=5, inspect t=60, inspect --format ×8, '
                            'inspect t=10, ps -a -q t=15, inspect t=30, '
                            'inspect --format ×8'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔍 **Docksentry, looking at itself**\n'
                 '3 Compose container(s): 1 readable, 0 behind a wrong mount, '
                 '2 with nothing mounted.\n'
                 '• I am container `docksentry`\n'
                 '• 0 mount(s) of my own\n'
                 '• `gpu`: Compose labels but no file path recorded, so there '
                 'is nothing to reach. It is rebuilt from its inspect data.\n'
                 '• `pg`: `…#b4e66af6ad  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/audit container:web'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ✅ `web`: clean — every non-default HostConfig and '
                 'Config field is restored on recreate.  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/audit container:gpu'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔍 `gpu` — fields we would not carry over:\n'
                 '**Skipped on purpose** — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `CgroupParent`\n'
                 '  • `Isolation`\n'
                 '\n'
                 '**HostConfig:**\n'
                 '  • `FooBar`\n'
                 '\n'
                 '**Config:**\n'
                 '  • `Zed`  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/audit container:gpu host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ❌ Unknown host `nas`. Managed hosts: `local`  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/audit container:gpu host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ❌ Unknown host `all`. Managed hosts: `local`  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/audit container:half'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔍 `half` — fields we would not carry over:\n'
                 '**Skipped on purpose** — set on this container, known to us, '
                 'and not carried on recreate:\n'
                 '  • `Isolation`  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/audit container:cfgonly'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔍 `cfgonly` — fields we would not carry over:\n'
                 '\n'
                 '**Config:**\n'
                 '  • `Alpha`\n'
                 '  • `Zed`  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/audit container:broken'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 "<edit> ❌ Couldn't inspect `broken`: Error response from "
                 'daemon: permission denied while trying to connect  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/audit container:garbled'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format, inspect t=10'},
         'out': ['<ack deferred ephemeral>',
                 "<edit> ❌ Couldn't inspect `garbled`: Expecting value: line 1 "
                 'column 1 (char 0)  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/audit container:media'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `media` not found.  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/audit container:nope'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Container `nope` not found.  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/audit host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ❌ Unknown host `nas`. Managed hosts: `local`  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/audit container:g'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps -a --format'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> Multiple matches: `gpu`, `garbled`. Be more '
                 'specific.  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Reclaimable image space**\n'
                 '🧹 — 2.5 GB reclaimable.\n'
                 'Run `/cleanup` to free it.  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/checkimages host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ❌ Unknown host `nas`. Managed hosts: `local`  []'],
         'raised': None},
    ('discord', 'one', 'rich', '/checkimages host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ❌ Unknown host `all`. Managed hosts: `local`  []'],
         'raised': None},
    ('telegram', 'multi', 'rich_auto', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'system df --format t=15',
                   'flaky': 'system df --format t=15',
                   'local': 'system df --format t=15, images --filter --format '
                            't=20',
                   'nas': 'system df --format t=15, images --filter --format '
                          't=20',
                   'refused': 'system df --format t=15'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '✅ Auto-cleanup on disk warning: ON.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B. @local',
                 '🧹 Up to *512 MB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '✅ Auto-cleanup on disk warning: ON. @nas',
                 '⚠️ Host `dead` could not be checked: no answer within 15 '
                 'seconds @dead',
                 '⚠️ Host `refused` could not be checked: error during '
                 'connect: Post "http://docker.example.com/v1.54/ […] nstalled '
                 'on the remote host: stderr=ssh: connect to host 192.0.2.30 '
                 'port 22: Connection refused @refused',
                 '⚠️ Host `flaky` could not be checked: system df blocked '
                 '(403) — socket-proxy may need SYSTEM=1 @flaky'],
         'raised': None},
    ('telegram', 'multi', 'rich_auto', '/checkimages @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'nas': 'system df --format t=15, images --filter --format '
                          't=20'},
         'out': ['🧹 Up to *512 MB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '✅ Auto-cleanup on disk warning: ON. @nas'],
         'raised': None},
    ('telegram', 'multi', 'rich_auto', '/checkimages @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'system df --format t=15',
                   'flaky': 'system df --format t=15',
                   'local': 'system df --format t=15, images --filter --format '
                            't=20',
                   'nas': 'system df --format t=15, images --filter --format '
                          't=20',
                   'refused': 'system df --format t=15'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '✅ Auto-cleanup on disk warning: ON.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B. @local',
                 '🧹 Up to *512 MB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '✅ Auto-cleanup on disk warning: ON. @nas',
                 '⚠️ Host `dead` could not be checked: no answer within 15 '
                 'seconds @dead',
                 '⚠️ Host `refused` could not be checked: error during '
                 'connect: Post "http://docker.example.com/v1.54/ […] nstalled '
                 'on the remote host: stderr=ssh: connect to host 192.0.2.30 '
                 'port 22: Connection refused @refused',
                 '⚠️ Host `flaky` could not be checked: system df blocked '
                 '(403) — socket-proxy may need SYSTEM=1 @flaky'],
         'raised': None},
    ('telegram', 'multi', 'rich_auto', '/checkimages @typo'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['❌ Unknown host `typo`. Managed hosts: `local`, `nas`, '
                 '`dead`, `refused`, `flaky`'],
         'raised': None},
    ('telegram', 'one', 'rich_auto', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '✅ Auto-cleanup on disk warning: ON.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'one', 'rich_auto', '/checkimages @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '✅ Auto-cleanup on disk warning: ON.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'one', 'rich_auto', '/checkimages @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '✅ Auto-cleanup on disk warning: ON.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'one', 'rich_auto', '/checkimages @typo'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '✅ Auto-cleanup on disk warning: ON.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'none', 'rich_auto', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '✅ Auto-cleanup on disk warning: ON.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'none', 'rich_auto', '/checkimages @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '✅ Auto-cleanup on disk warning: ON.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'none', 'rich_auto', '/checkimages @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '✅ Auto-cleanup on disk warning: ON.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('telegram', 'none', 'rich_auto', '/checkimages @typo'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['🧹 Up to *2.5 GB* could be freed by `/cleanup` — the '
                 "runtime's own estimate, and an upper bound.\n"
                 '✅ Auto-cleanup on disk warning: ON.\n'
                 '⏳ 2 of 5 unused images are younger than the 24h grace '
                 '(`CLEANUP_GRACE_HOURS`), so `/cleanup` will leave them for '
                 'now — that is why it can report 0 B.'],
         'raised': None},
    ('discord', 'multi', 'rich_auto', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'system df --format t=15',
                   'flaky': 'system df --format t=15',
                   'local': 'system df --format t=15, images --filter --format '
                            't=20',
                   'nas': 'system df --format t=15, images --filter --format '
                          't=20',
                   'refused': 'system df --format t=15'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Reclaimable image space**\n'
                 '🧹 @local — 2.5 GB reclaimable.\n'
                 '🧹 @nas — 512 MB reclaimable.\n'
                 '⚠️ Host `dead` could not be checked: no answer within 15 '
                 'seconds\n'
                 '⚠️ Host `refused` could not be checked: error during '
                 'connect: Post "http://docker.example.com/v1.54/ […] nstalled '
                 'on the remote host: stderr=ssh: c…#e7860b6353  []'],
         'raised': None},
    ('discord', 'multi', 'rich_auto', '/checkimages host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'nas': 'system df --format t=15, images --filter --format '
                          't=20'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Reclaimable image space**\n'
                 '🧹 @nas — 512 MB reclaimable.\n'
                 'Auto-cleanup is **on** — this happens by itself.  []'],
         'raised': None},
    ('discord', 'multi', 'rich_auto', '/checkimages host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {'dead': 'system df --format t=15',
                   'flaky': 'system df --format t=15',
                   'local': 'system df --format t=15, images --filter --format '
                            't=20',
                   'nas': 'system df --format t=15, images --filter --format '
                          't=20',
                   'refused': 'system df --format t=15'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Reclaimable image space**\n'
                 '🧹 @local — 2.5 GB reclaimable.\n'
                 '🧹 @nas — 512 MB reclaimable.\n'
                 '⚠️ Host `dead` could not be checked: no answer within 15 '
                 'seconds\n'
                 '⚠️ Host `refused` could not be checked: error during '
                 'connect: Post "http://docker.example.com/v1.54/ […] nstalled '
                 'on the remote host: stderr=ssh: c…#e7860b6353  []'],
         'raised': None},
    ('discord', 'one', 'rich_auto', '/checkimages'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'system df --format t=15, images --filter --format '
                            't=20'},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Reclaimable image space**\n'
                 '🧹 — 2.5 GB reclaimable.\n'
                 'Auto-cleanup is **on** — this happens by itself.  []'],
         'raised': None},
    ('discord', 'one', 'rich_auto', '/checkimages host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ❌ Unknown host `nas`. Managed hosts: `local`  []'],
         'raised': None},
    ('discord', 'one', 'rich_auto', '/checkimages host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> ❌ Unknown host `all`. Managed hosts: `local`  []'],
         'raised': None},
}
# ── end of the generated table ──


def golden_checks():
    checks = {}
    got = _run_all()
    for key, rec in got.items():
        want = GOLDEN.get(key)
        checks[f"golden {' · '.join(key)}"] = (
            want == rec, f"got {rec!r}" if want != rec else "")
    for key in GOLDEN:
        if key not in got:
            checks[f"golden {' · '.join(key)} still has a row"] = (
                False, "row vanished")
    return checks


# ── the core itself ────────────────────────────────────────────────────
def _core():
    try:
        import readouts
    except ImportError:
        return None
    return readouts


class _Raised:
    def __init__(self, e):
        self.name = type(e).__name__

    def __repr__(self):
        return f"<raised {self.name}>"


def _try(fn, *a, **kw):
    """`fn(*a)`, or what it raised — a check that is red, not a crash."""
    try:
        return fn(*a, **kw)
    except Exception as e:                              # noqa: BLE001
        return _Raised(e)


def _get(obj, *attrs):
    """`obj.a.b`, or a `_Raised` — a missing field is a red check."""
    for a in attrs:
        try:
            obj = getattr(obj, a)
        except Exception as e:                          # noqa: BLE001
            return _Raised(e)
    return obj


class _SelfChecker:
    """Just what `selfcheck.collect` asks; no backend, so the mount sweep
    answers "could not tell". `asked` records which names reached the
    Compose lookup."""

    def __init__(self, files, listing=None, raises=False):
        import types
        self.files, self.raises = files, raises
        self.listing = listing if listing is not None else [
            {"name": n} for n in files]
        self.asked = []
        self.config = types.SimpleNamespace(data_dir="/docksentry")

    def get_running_containers(self):
        if self.raises:
            raise RuntimeError("listing failed")
        return self.listing

    def _own_container_name(self):
        return "ds"

    def _own_mounts(self):
        return []

    def _get_compose_info(self, name):
        self.asked.append(name)
        return {"compose_file": self.files[name]} if name in self.files \
            else {}

    def _compose_files(self, cfg, wd=None):
        return [cfg] if cfg else []


class _Groups:
    def __init__(self, groups, log, host):
        self.groups, self.log, self.host = groups, log, host

    def get_groups(self):
        self.log.append(self.host)
        return self.groups


def core_checks():
    """The core's data, checked against values written out by hand — not
    against what the channels make of them."""
    import tempfile
    import types
    checks = {}
    r = _core()
    checks["the core module app/readouts.py exists"] = (
        r is not None, "import readouts failed")
    if r is None:
        return checks
    tmp = tempfile.mkdtemp()
    here = os.path.join(tmp, "compose.yaml")
    with open(here, "w", encoding="utf-8") as f:
        f.write("services: {}\n")
    gone = "/opt/stacks/nowhere/compose.yaml"

    def add(label, ok, detail=""):
        checks[label] = (bool(ok), detail)

    # ── /audit, bare ──
    ch = _SelfChecker({"ok": here, "gone": gone},
                      listing=[{"name": "ok"}, {"name": ""}, {},
                               {"name": "gone"}, {"name": "plain"}])
    a = _try(getattr(r, "self_audit", None), ch)
    counts = tuple(_get(a, f) for f in ("total", "ok", "wrong", "missing"))
    add("self-audit: two Compose containers, one readable, one missing",
        counts == (2, 1, 0, 1), f"{counts!r}")
    add("self-audit: only the running containers with a name are looked at",
        ch.asked == ["ok", "gone", "plain"], f"{ch.asked!r}")
    kinds = [k for k, _p in (_get(a, "findings")
                             if isinstance(_get(a, "findings"), tuple)
                             else ())]
    add("self-audit: who we are and what we mount come first",
        kinds[:2] == ["self_name", "self_mounts"], f"{kinds!r}")
    add("self-audit: a readable file is not a finding",
        "compose_ok" not in kinds and bool(kinds), f"{kinds!r}")
    params = dict(_get(a, "findings") or ()) \
        if isinstance(_get(a, "findings"), tuple) else {}
    add("self-audit: the missing file is named, with the mount that reaches it",
        params.get("compose_no_mount", {}).get("container") == "gone"
        and params.get("compose_no_mount", {}).get("mount")
        == "/opt/stacks/nowhere", f"{params!r}")
    add("self-audit: the findings are a tuple (a frozen answer)",
        isinstance(_get(a, "findings"), tuple), f"{_get(a, 'findings')!r}")
    ch = _SelfChecker({"ok": here}, raises=True)
    a = _try(getattr(r, "self_audit", None), ch)
    counts = tuple(_get(a, f) for f in ("total", "ok", "wrong", "missing"))
    add("self-audit: a listing that fails is an empty one, not a crash",
        counts == (0, 0, 0, 0) and ch.asked == [],
        f"{counts!r} {ch.asked!r}")
    found = _get(a, "findings")
    add("…and still says who we are",
        isinstance(found, tuple)
        and [k for k, _p in found] == ["self_name", "self_mounts"],
        f"{found!r}")

    # ── /audit <name> ──
    rep = getattr(r, "audit_report", None)
    full = _try(rep, {"host_unknown": ["B2", "B1"], "config_unknown": ["C"],
                      "host_dropped": ["A"]})
    secs = _get(full, "sections")
    shape = [(_get(x, "key"), _get(x, "block"), _get(x, "fields"))
             for x in (secs if isinstance(secs, tuple) else ())]
    add("audit: skipped on purpose first, then unknown HostConfig, then Config",
        shape == [("audit_section_dropped", "HostConfig", ("A",)),
                  ("audit_section_host", "HostConfig", ("B2", "B1")),
                  ("audit_section_config", "Config", ("C",))], f"{shape!r}")
    add("audit: unknown fields ask for a report",
        _get(full, "unknown") is True and _get(full, "clean") is False,
        f"{full!r}")
    only = _try(rep, {"host_dropped": ["A"], "host_unknown": [],
                      "config_unknown": None})
    add("audit: fields skipped on purpose alone ask for no report",
        _get(only, "unknown") is False and len(_get(only, "sections") or ())
        == 1 and _get(only, "clean") is False, f"{only!r}")
    cfg = _try(rep, {"config_unknown": ["Z"]})
    add("audit: an unknown Config field alone asks for one",
        _get(cfg, "unknown") is True
        and [_get(x, "key") for x in (_get(cfg, "sections") or ())]
        == ["audit_section_config"], f"{cfg!r}")
    hst = _try(rep, {"host_unknown": ["Z"]})
    add("audit: so does an unknown HostConfig field alone",
        _get(hst, "unknown") is True, f"{hst!r}")
    for label, f in (("empty", {}), ("None", None),
                     ("all empty", {"host_unknown": [], "host_dropped": None,
                                    "config_unknown": []})):
        e = _try(rep, f)
        add(f"audit: {label} findings are clean",
            _get(e, "clean") is True and _get(e, "unknown") is False
            and _get(e, "sections") == (), f"{e!r}")

    # ── /checkimages ──
    rec = getattr(r, "reclaim", None)
    for n, empty in ((0, True), (-1, True), (1, False), (2 ** 40, False)):
        v = _try(rec, n, False)
        add(f"checkimages: {n} bytes {'is' if empty else 'is not'} "
            f"nothing to free", _get(v, "empty") is empty, f"{v!r}")
    v = _try(rec, 5, False, (3, 2, 24))
    add("checkimages: two of five held back by a 24 h grace",
        _get(v, "held") == (2, 5, 24), f"{v!r}")
    for grace in ((3, 0, 24), None, (), (0, 0, 72)):
        v = _try(rec, 5, False, grace)
        add(f"checkimages: grace {grace!r} holds nothing back",
            _get(v, "held") is None, f"{v!r}")
    v = _try(rec, 0, True, ("bad",))
    add("checkimages: nothing to free asks nothing of the grace figures",
        _get(v, "empty") is True, f"{v!r}")
    for given, want in ((1, True), (0, False), ("", False), (True, True)):
        v = _try(rec, 5, given)
        add(f"checkimages: auto-cleanup {given!r} reads as {want}",
            _get(v, "auto_cleanup") is want, f"{v!r}")
    add("checkimages: the bytes are kept as given",
        _get(_try(rec, 1234, False), "bytes") == 1234, "")
    on = getattr(r, "auto_cleanup_on", None)
    for c, want in ((types.SimpleNamespace(disk_warn_auto_cleanup=True), True),
                    (types.SimpleNamespace(disk_warn_auto_cleanup=False), False),
                    (types.SimpleNamespace(disk_warn_auto_cleanup=""), False),
                    (types.SimpleNamespace(), False)):
        add(f"checkimages: DISK_WARN_AUTO_CLEANUP {vars(c)!r} is "
            f"{'on' if want else 'off'}", _try(on, c) is want, "")
    hint = getattr(r, "cleanup_hint", None)
    for total, auto, want in ((0, True, None), (-3, False, None),
                              (1, True, "auto"), (1, False, "manual"),
                              (10 ** 9, True, "auto")):
        got = _try(hint, total, auto)
        add(f"checkimages: {total} bytes in all, auto {auto} → {want!r}",
            got == want, f"{got!r}")

    # ── the dry run ──
    log = []
    stores = {
        "local": _Groups({
            "g": {"containers": ["a", "b", "c"], "restart_dependents": True},
            "q": {"containers": ["solo"], "restart_dependents": True},
            "n": {"containers": ["m", "y"]},
            "g2": {"containers": ["x", "z"], "restart_dependents": True},
            "g3": {"containers": ["x", "w"]},
        }, log, "local"),
        "nas": _Groups({
            "h": {"containers": ["b", "a"], "restart_dependents": True},
        }, log, "nas"),
    }
    ups = [
        {"name": "a", "image": "i", "compose_project": "p",
         "compose_service": "svc", "compose_file": here},
        {"name": "b", "image": "i", "compose_project": "p",
         "compose_service": "svc", "compose_file": gone},
        {"name": "a", "image": "i", "host": "nas"},
        {"name": "b", "image": "i", "host": "nas", "compose_project": "p",
         "compose_file": here},
        {"name": "solo", "image": "i"},
        {"name": "m", "image": "i"},
        {"name": "x", "image": "i", "host": "local"},
        {"name": "c", "image": "i", "compose_service": "svc",
         "compose_file": here},
        {"name": "free", "image": "i", "compose_project": "p",
         "compose_service": "svc", "compose_file": tmp},
    ]
    asked = []

    def major(u):
        asked.append((u.get("host"), u["name"]))
        if u["name"] == "a" and not u.get("host"):
            return True, "1.0.0", "2.0.0"
        if u["name"] == "b" and not u.get("host"):
            raise RuntimeError("registry down")
        if u["name"] == "m":
            return False, "1.0.0", "1.1.0"
        return False, None, None

    steps = _try(getattr(r, "dry_run", None), ups,
                 store_for=lambda h: stores[h], is_major=major)
    got = [(_get(x, "compose_service"), _get(x, "dependents"),
            _get(x, "major")) for x in
           (steps if isinstance(steps, list) else ())]
    want = [("svc", ("b", "c"), ("1.0.0", "2.0.0")),
            (None, (), None),
            (None, (), None),
            (None, ("a",), None),
            (None, (), None),
            (None, (), None),
            (None, (), None),
            (None, (), None),
            (None, (), None)]
    labels = ("a: Compose (its file is here), dependents b and c, a major jump",
              "b: standalone (its file is not here), the raised lookup is no "
              "jump",
              "a@nas: second in the NAS group, so nothing restarts behind it",
              "b@nas: heads the NAS group — dependents a, and no Compose "
              "without a service",
              "solo: a group of one restarts nobody",
              "m: heads a group without restart_dependents; a minor is no jump",
              "x: in two groups, the one stored last describes it",
              "c: Compose needs a project too",
              "free: a directory is not a Compose file")
    for i, label in enumerate(labels):
        add(f"dry run: {label}",
            i < len(got) and got[i] == want[i],
            f"{got[i] if i < len(got) else 'missing'!r} want {want[i]!r}")
    add("dry run: one step per update, in their order, the row itself",
        isinstance(steps, list) and len(steps) == len(ups)
        and all(_get(x, "update") is u for x, u in zip(steps, ups)),
        f"{steps!r}")
    add("dry run: each host's groups are read once",
        log == ["local", "nas"], f"{log!r}")
    add("dry run: every update is asked about a major jump, in order",
        asked == [(u.get("host"), u["name"]) for u in ups], f"{asked!r}")
    add("dry run: no updates, no steps, no store read",
        _try(getattr(r, "dry_run", None), [],
             store_for=lambda h: stores[h], is_major=major) == [], "")
    shutil.rmtree(tmp, ignore_errors=True)
    return checks


#: (module, class, method, the core call it makes, what it no longer has)
_NO_PRIVATE_COPY = (
    ("telegram_bot", "TelegramBot", "_self_audit_text",
     "readouts.self_audit(", ("selfcheck.", "compose_ok",
                              "get_running_containers")),
    ("discord_bot", "DiscordBot", "_self_audit_text",
     "readouts.self_audit(", ("selfcheck.", "compose_ok",
                              "get_running_containers")),
    ("telegram_bot", "TelegramBot", "_cmd_audit",
     "readouts.audit_report(", ("findings.get(", "audit_section_")),
    ("discord_bot", "DiscordBot", "_cmd_audit",
     "readouts.audit_report(", ("findings.get(", "audit_section_")),
    ("telegram_bot", "TelegramBot", "_build_checkimages_msg",
     "readouts.reclaim(", ("grace[", "<= 0", "prunable")),
    ("telegram_bot", "TelegramBot", "_cmd_checkimages",
     "readouts.auto_cleanup_on(", ("disk_warn_auto_cleanup",)),
    ("discord_bot", "DiscordBot", "_cmd_checkimages",
     "readouts.cleanup_hint(", ("disk_warn_auto_cleanup", "total > 0")),
    ("discord_bot", "DiscordBot", "_cmd_checkimages",
     "readouts.auto_cleanup_on(", ()),
    ("telegram_bot", "TelegramBot", "_build_dry_run",
     "readouts.dry_run(", ("get_groups", "isfile", "restart_dependents",
                           "gp[", "compose_project")),
)


def copy_checks():
    """No channel keeps a decision of its own next to the core's."""
    import importlib
    import srcslice
    checks = {}
    for mod, owner, what, needs, gone in _NO_PRIVATE_COPY:
        module = importlib.import_module(mod)
        src = srcslice.method_source(getattr(module, owner), what,
                                     label=f"{owner}.{what}")
        label = f"{owner}.{what}"
        checks[f"{label} asks the core ({needs.rstrip('(')})"] = (
            src is not None and needs in src, "")
        for g in gone:
            checks[f"{label} has no {g!r} of its own"] = (
                src is not None and g not in src, "")
    return checks


def main():
    if "--snapshot" in sys.argv:
        snapshot()
        return 0
    checks = golden_checks()
    for part in (core_checks, copy_checks):
        try:
            checks.update(part())
        except Exception as e:                          # noqa: BLE001
            checks[f"{part.__name__} ran to the end"] = (
                False, f"raised {type(e).__name__}: {e}")
    bad = 0
    for name, (ok, why) in checks.items():
        print(("  ✅ " if ok else "  ❌ ") + name
              + ("" if ok else f"\n      {why[:1500]}"))
        bad += not ok
    print(f"\n{len(checks) - bad} passed, {bad} failed")
    print("PASS" if not bad else "FAIL")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
