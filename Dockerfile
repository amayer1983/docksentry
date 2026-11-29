# By digest, not only by tag: python:3.12-alpine moves with every rebuild
# upstream, and a build should take the base it was checked with. The
# tag stays for whoever reads this. Refreshed by hand: take the index
# digest `docker buildx imagetools inspect python:3.12-alpine` prints.
# Taken 29.11.2026 (3.12.16 on Alpine 3.24). The apk packages below are
# not pinned to versions; Alpine drops old ones from its mirrors, and a
# pinned version that is gone breaks the build. They come from the
# Alpine branch the digest fixes.
FROM python:3.12-alpine@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89

# Injected at build time from the release tag (see docker-publish.yml);
# defaults to "dev" for local builds. Drives the OCI version label so
# Docksentry's own image reports a version in /status etc. (#39, @LeeNX).
ARG VERSION=dev
# The commit the image was built from (docker-publish.yml passes it).
ARG REVISION=unknown

LABEL maintainer="Andreas Mayer <andreas.mayer.1983@outlook.de>"
LABEL org.opencontainers.image.title="Docksentry"
LABEL org.opencontainers.image.version="${VERSION}"
LABEL org.opencontainers.image.revision="${REVISION}"
LABEL org.opencontainers.image.source="https://github.com/amayer1983/docksentry"
LABEL org.opencontainers.image.description="Docksentry — Docker container update manager with Telegram bot, Web UI, and auto-rollback"

# openssh-client: DOCKER_HOSTS documents ssh:// endpoints and the tests
# assert the argv for them, but the binary was never in the image — so
# every ssh:// host failed with `exec: "ssh": executable file not found`
# while the README said it worked. Measured, not inferred.
# NOT tini, and that is a decision rather than an omission. Running as
# PID 1 means we inherit every orphan, and the ssh masters that
# ControlPersist backgrounds are exactly that — 12074 of them piled up on
# a live install until it could not fork. An init as ENTRYPOINT fixes it
# and 2.17.10 shipped that, which is where it went wrong: changing
# ENTRYPOINT was the first time a Docksentry image ever changed it, and
# the self-update path could not survive that. It rebuilt the container
# with the OLD entrypoint binary and none of its arguments, so the new
# container ran a bare `python3`, exited, and restarted forever.
#
# The self-update bug is fixed in this release. The init comes back once
# people are ON a version that can survive an ENTRYPOINT change — not in
# the same release that fixes the ability to survive it, because the
# update INTO this release still runs the old code.
RUN apk add --no-cache docker-cli docker-cli-compose openssh-client

# Reuse one ssh connection per host instead of building a new one for
# every command. Measured against an ssh:// host: a bare `ssh … true`
# costs 355 ms, so three quarters of every `docker -H ssh://…` call was
# the handshake — and the status page makes several per host. With
# multiplexing the same call goes from 475 ms to 148 ms, and the status
# page from 2.55 s to 1.32 s.
#
# In the image's own ssh_config, deliberately: the user's ~/.ssh is
# mounted in from their host and is theirs to keep. ControlPath lives in
# /tmp, which is ours, and the master closes after five idle minutes so a
# host that goes away does not leave a socket behind forever.
RUN printf '%s\n' \
      'Host *' \
      '    ControlMaster auto' \
      '    ControlPath /tmp/ds-ssh-%r@%h:%p' \
      '    ControlPersist 300' \
    >> /etc/ssh/ssh_config

WORKDIR /app

COPY app/ .
# Read at startup to tell the user what the version they just pulled
# actually changed. Parsed rather than baked into a summary so the
# message and the file people read on GitHub cannot drift apart.
COPY CHANGELOG.md .


ENV BOT_TOKEN=""
ENV CHAT_ID=""
ENV CRON_SCHEDULE="0 18 * * *"
ENV EXCLUDE_CONTAINERS=""
ENV AUTO_SELFUPDATE="false"
ENV AUTO_CLEANUP="false"
ENV CLEANUP_GRACE_HOURS="24"
ENV CLEANUP_BACKUP_LOCAL_ONLY="false"
ENV CLEANUP_BACKUP_DAYS="7"
ENV DISK_WARN_PERCENT="85"
ENV DISK_WARN_AUTO_CLEANUP="false"
ENV QUIET_HOURS_START=""
ENV QUIET_HOURS_END=""
ENV WEEKLY_REPORT_ENABLED="false"
ENV WEEKLY_REPORT_WEEKDAY="0"
ENV WEEKLY_REPORT_HOUR="9"
ENV LANGUAGE="en"
ENV WEB_UI="false"
ENV WEB_PORT=8080
ENV WEB_PASSWORD=""
ENV DISCORD_WEBHOOK=""
ENV WEBHOOK_URL=""
ENV TZ="Europe/Berlin"
ENV PYTHONUNBUFFERED=1
ENV DOCKER_CONFIG=/.docker

VOLUME ["/docksentry"]

HEALTHCHECK --interval=60s --timeout=10s --retries=3 \
  CMD python3 /app/healthcheck.py || exit 1

# A container created by 2.17.10 or beta.27 asks the next image for
# `/sbin/tini` with no arguments — see the file itself for why. Without
# it those installs cannot self-update at all, and both testers plus
# every silent user would be stuck until they recreated by hand.
COPY docker-entrypoint-compat.sh /sbin/tini
RUN chmod +x /sbin/tini

ENTRYPOINT ["python3", "/app/main.py"]
