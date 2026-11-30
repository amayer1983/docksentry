#!/usr/bin/env python3
"""The start says what it found where the Docker CLI looks for credentials.

docker-compose.yml mounts a credentials file at /.docker/config.json, and
until now nothing said whether it was there. Three ways it goes wrong
without a word, measured on 29.11.2026:

* the file does not exist on the host: `docker run -v` created an
  empty, root-owned *directory* at that path on the host and mounted
  it, and the CLI in the published image warned "Error parsing config
  file … is a directory" on a stream nobody reads;
* DOCKER_CONFIG is exported in the shell that runs `docker compose`
  (for the Docker CLI it names a directory, `~/.docker`): it wins over
  .env, and the mount becomes a directory on top of config.json —
  `docker compose config` shows it;
* the file names a credential helper (`"credsStore": "desktop"`): the
  published image has no `docker-credential-*` program, and every
  `docker pull` stopped at "error getting credentials", for any
  registry, exit 1.

So `_setup_docker_auth` prints one line about the file in the mode with
no credentials given (the bind mount) and after DOCKER_AUTH_CONFIG. It
names registries, never what is stored for them.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import main  # noqa: E402

checks = {}
SECRET = "c2VjcmV0OnB3"


def startup(files, auth_config=None, helpers=()):
    """Lines `_setup_docker_auth` prints with DOCKER_CONFIG at a fresh
    directory laid out as `files` ({name: text | None for a directory}),
    and `helpers` as the only docker-credential-* programs on PATH."""
    d = tempfile.mkdtemp(prefix="dsauth-")
    for name, text in files.items():
        p = os.path.join(d, name)
        if text is None:
            os.makedirs(p)
        else:
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)
    cfg = types.SimpleNamespace(
        docker_auth_config=(os.path.join(d, auth_config)
                            if auth_config else ""),
        docker_username="", docker_password="", docker_registry="")
    before = os.environ.get("DOCKER_CONFIG")
    os.environ["DOCKER_CONFIG"] = d
    # No docker-credential-* on PATH, like the image: measured there.
    path_before = os.environ.get("PATH", "")
    os.environ["PATH"] = tempfile.mkdtemp(prefix="dsauth-path-")
    for h in helpers:
        prog = os.path.join(os.environ["PATH"], f"docker-credential-{h}")
        with open(prog, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(prog, 0o755)
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            main._setup_docker_auth(cfg)
    except Exception as e:                                  # noqa: BLE001
        return f"RAISED {type(e).__name__}: {e}", d
    finally:
        os.environ["PATH"] = path_before
        if before is None:
            os.environ.pop("DOCKER_CONFIG", None)
        else:
            os.environ["DOCKER_CONFIG"] = before
    return out.getvalue(), d


def auth_lines(text):
    return [l for l in text.splitlines() if l.startswith("Docker auth:")]


hub = json.dumps({"auths": {"https://index.docker.io/v1/": {"auth": SECRET},
                            "ghcr.io": {"auth": SECRET}}})
out, d = startup({"config.json": hub})
lines = auth_lines(out)
checks["credentials in the mounted file: one line"] = len(lines) == 1
checks["…naming the registries"] = bool(lines) and (
    "docker.io" in lines[0] and "ghcr.io" in lines[0])
checks["…and the file"] = bool(lines) and os.path.join(
    d, "config.json") in lines[0]
checks["…and never what is stored for them"] = SECRET not in out

out, _ = startup({})
lines = auth_lines(out)
checks["no file: one line saying pulls go without credentials"] = (
    len(lines) == 1 and "no credentials at" in lines[0]
    and "anonymous" in lines[0])

out, _ = startup({"config.json": None})
lines = auth_lines(out)
checks["a directory where the file should be: said"] = (
    len(lines) == 1 and "directory" in lines[0])
checks["…with what made it"] = bool(lines) and (
    "did not exist on the host" in lines[0])

out, _ = startup({"config.json": "{not json"})
lines = auth_lines(out)
checks["a file that is not JSON: said, nothing raised"] = (
    len(lines) == 1 and "could not be read" in lines[0]
    and "RAISED" not in out)

out, _ = startup({"config.json": json.dumps({"auths": {}})})
lines = auth_lines(out)
checks["a file with no registries in it: said as anonymous"] = (
    len(lines) == 1 and "anonymous" in lines[0])

# `docker login` stores an identity token instead of "auth" when the
# registry hands one out; a hand-written file may hold username and
# password as fields, or a registry token. All are credentials to the
# CLI (its config file keeps these fields), so all are named — but
# Docksentry's own registry check reads only "auth", so the line says
# that those are for docker pull alone.
TOKEN = "eyJ-identity-token"
other = json.dumps({"auths": {"myacr.azurecr.io": {"identitytoken": TOKEN},
                              "reg.example.com": {"username": "u",
                                                  "password": TOKEN},
                              "tok.example.com": {"registrytoken": TOKEN}}})
out, _ = startup({"config.json": other})
lines = auth_lines(out)
checks["an identity token or a username/password entry counts too"] = (
    len(lines) == 1 and "myacr.azurecr.io" in lines[0]
    and "reg.example.com" in lines[0] and "tok.example.com" in lines[0]
    and "anonymous" not in lines[0])
checks["…said as docker pull's alone, Docksentry's check asks without"] = (
    len(lines) == 1 and "docker pull logs in with it" in lines[0]
    and "update check asks without credentials" in lines[0]
    and "credentials for" not in lines[0])
checks["…and the token stays out of the log"] = TOKEN not in out

# The update check's own reader, on the same file: it really does read
# only "auth" (the line above is about this, not a guess).
sys.path.insert(0, os.path.join(HERE, "..", "app"))
import update_checker  # noqa: E402

def checker_reads(cfg_text, registry):
    d = tempfile.mkdtemp(prefix="dsauth-uc-")
    with open(os.path.join(d, "config.json"), "w", encoding="utf-8") as f:
        f.write(cfg_text)
    before = os.environ.get("DOCKER_CONFIG")
    os.environ["DOCKER_CONFIG"] = d
    try:
        uc = update_checker.UpdateChecker.__new__(update_checker.UpdateChecker)
        return uc._get_docker_credentials(registry)
    finally:
        if before is None:
            os.environ.pop("DOCKER_CONFIG", None)
        else:
            os.environ["DOCKER_CONFIG"] = before

checks["…which the update check's reader confirms: no \"auth\", nothing"] = (
    checker_reads(other, "myacr.azurecr.io") is None
    and checker_reads(other, "tok.example.com") is None
    and checker_reads(hub, "ghcr.io") == SECRET)

# Docker Hub under any other key than https://index.docker.io/v1/ is not
# read by docker pull (measured in the published image, 29.11.2026; the
# two registry.hub.docker.com keys on 30.11.2026, see _HUB_KEY).
for key in ("docker.io", "index.docker.io", "registry-1.docker.io",
            "registry.hub.docker.com", "https://registry.hub.docker.com"):
    out, _ = startup({"config.json": json.dumps(
        {"auths": {key: {"auth": SECRET}}})})
    lines = auth_lines(out)
    checks[f"Docker Hub under \"{key}\": said as not read by docker pull"] = (
        len(lines) == 1 and f'"{key}"' in lines[0]
        and "https://index.docker.io/v1/" in lines[0]
        and "anonymous" in lines[0] and "credentials for" not in lines[0])
out, _ = startup({"config.json": json.dumps(
    {"auths": {"docker.io": {"auth": SECRET},
               "ghcr.io": {"auth": SECRET}}})})
lines = auth_lines(out)
checks["…while another registry in the same file is still named"] = (
    len(lines) == 2 and any("credentials for ghcr.io in" in l for l in lines)
    and SECRET not in out)

out, _ = startup({"config.json": json.dumps(
    {"auths": {"reg.example.com": {"email": "a@example.com"}}})})
lines = auth_lines(out)
checks["an entry with nothing to log in with: still anonymous"] = (
    len(lines) == 1 and "anonymous" in lines[0])

helper = json.dumps({"auths": {"https://index.docker.io/v1/": {}},
                     "credsStore": "desktop"})
out, _ = startup({"config.json": helper})
lines = auth_lines(out)
checks["a credential helper the image lacks: named"] = any(
    "docker-credential-desktop" in l for l in lines)
checks["…with what it does to a pull"] = any(
    "error getting credentials" in l for l in lines)

out, _ = startup({"config.json": helper}, helpers=("desktop",))
lines = auth_lines(out)
checks["a credential helper the image has: named, without the warning"] = (
    any("asks docker-credential-desktop for every registry" in l
        for l in lines)
    and not any("error getting credentials" in l for l in lines))

per = json.dumps({"auths": {"ghcr.io": {"auth": SECRET}},
                  "credHelpers": {"123.dkr.ecr.eu-west-1.amazonaws.com":
                                  "ecr-login"}})
out, _ = startup({"config.json": per})
lines = auth_lines(out)
checks["a per-registry helper: named with its registry"] = any(
    "docker-credential-ecr-login" in l
    and "123.dkr.ecr.eu-west-1.amazonaws.com" in l for l in lines)

# DOCKER_AUTH_CONFIG: the existing line stays, and the file gets the
# same look.
out, d = startup({"config.json": helper}, auth_config="config.json")
lines = auth_lines(out)
checks["DOCKER_AUTH_CONFIG still says it is used"] = any(
    "using DOCKER_AUTH_CONFIG" in l for l in lines)
checks["…and what is in that file"] = any(
    "docker-credential-desktop" in l for l in lines)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
