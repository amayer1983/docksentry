# Security

## Overview

- Only the configured `CHAT_ID` can interact with the Telegram bot. If that is a group, every member of it can, unless `TELEGRAM_ALLOWED_USERS` lists who may (the start says so when it is empty)
- `no-new-privileges` security option recommended
- No third-party Python packages — the standard library and the Docker CLI only. The image and its build have dependencies of their own: the base image is pinned by digest and every GitHub Action by commit, Dependabot proposes the updates and I merge them, and each image published from 3.0.0-beta.2 on carries an SBOM, build provenance, the commit it was built from and a keyless cosign signature (earlier images have none; verifying needs cosign 3 or newer, because cosign 2.x answers "no signatures found" for a signed image too, which does not mean it is unsigned: `cosign verify --certificate-identity-regexp "^https://github.com/amayer1983/docksentry/.github/workflows/docker-publish.yml@refs/tags/v" --certificate-oidc-issuer https://token.actions.githubusercontent.com amayer1983/docksentry:<version>`)
- Docker credentials mounted read-only
- Web UI password set in the interface is hashed with **scrypt** (n=16384, r=8, p=1, per-password salt) before it reaches `settings.json`
- A password supplied as `WEB_PASSWORD` is **not** hashed — an environment variable is plain text by nature, and it is compared as such. Set it in the interface if you would rather it were not
- Web UI sign-in pauses after repeated failures from one address, and the password or username changes in Settings only with the current password (from a signed-in browser, the "use the environment value" button and the unfinished setup wizard change it too)
- Sensitive values (Bot Token, Chat ID) masked in Web UI
- Backups people download or get in a chat leave out passwords, tokens and webhook addresses; the export with them asks for the current password
- Web UI pages carry a Content-Security-Policy and can't be framed by another site, and every change is a POST; one whose Origin or Referer names a different host than the address it was sent to is refused

## Docker Socket Proxy (recommended)

Direct access to the Docker socket (`/var/run/docker.sock`) grants root-equivalent permissions on the host. This applies to **all** container management tools (Portainer, Watchtower, etc.), not just Docksentry.

For production environments, use a **Docker Socket Proxy** to restrict API access:

```yaml
services:
  socket-proxy:
    image: ghcr.io/tecnativa/docker-socket-proxy:latest
    container_name: socket-proxy
    restart: unless-stopped
    privileged: true
    environment:
      POST: 1           # Required for pull, rename, remove
      CONTAINERS: 1     # List, inspect, stop, start, rename, remove
      IMAGES: 1         # Pull, inspect, prune
      ALLOW_START: 1    # Start containers
      ALLOW_STOP: 1     # Stop containers
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    networks:
      - docksentry-internal

  docksentry:
    image: amayer1983/docksentry:latest
    container_name: docksentry
    restart: unless-stopped
    environment:
      - BOT_TOKEN=your-bot-token
      - CHAT_ID=your-chat-id
      - DOCKER_HOST=tcp://socket-proxy:2375
      - TZ=Europe/Berlin
    depends_on:
      - socket-proxy
    networks:
      - docksentry-internal
    # No docker.sock mount needed!
    volumes:
      - docksentry_data:/docksentry
    security_opt:
      - no-new-privileges:true

networks:
  docksentry-internal:
    driver: bridge

volumes:
  docksentry_data:
```

**What this blocks:** Exec into containers, volume/network management, Swarm/secrets access, image builds — only container lifecycle and image pull/inspect are allowed.

> **Alternative:** [linuxserver/socket-proxy](https://github.com/linuxserver/docker-socket-proxy) is a drop-in replacement with the same environment variables and rootless support.

### Docksentry leaves the proxy alone

The proxy is a container on the host it serves, and Docksentry talks to that host through it. Stopping it from Docksentry goes through the proxy itself: the daemon stops it, and from then on nothing reaches that host until someone starts the proxy there by hand. So Docksentry never stops, restarts or recreates the container that carries its connection. Its updates are still reported (in Telegram's update offer, in the Web UI and in the channels' notifications; Discord's `/check` and `/updates` answers list only name and image, and the webhook's JSON has no such line), with the command to run on the host when it is a compose container, they are never applied unattended, and `/stop`, `/restart` and the update button say why they refuse.

Docksentry recognises that container when the endpoint is `tcp://` (`DOCKER_HOST` here, or a host's endpoint in `DOCKER_HOSTS`) and the container publishes the endpoint's port, has the endpoint's address itself, or, locally, is what the endpoint's name points to on a network Docksentry shares with it, as in the example above. A container that shares the network namespace of one of those (`network_mode: container:<name>`, or `service:<name>` in compose) counts too: the other container publishes the port, this one answers on it. Such a member is held back and reported as well, and its message names the container whose network it shares instead of claiming it carries the connection. If the host is too slow to answer the lookup within its limit, Docksentry holds back every stop, restart and update on that host until it answers, rather than guessing. The container list goes out in pages of 40, each with its own limit, so one big host does not run into a single limit. The answer is kept for a minute from when it is complete; a host that needs longer than that for the whole list is asked again on each stop, restart and update. A proxy running with `network_mode: host` publishes nothing and has no address of its own, and one behind a TCP forwarder (traefik, nginx stream, NAT) is not the one that holds the port, so neither can be recognised. Label that one yourself:

```yaml
    labels:
      - docksentry.connection=true
```

Docksentry then treats it exactly like a recognised one, members of its network included. The label only adds: `=false` does not release a container that is recognised anyway. It counts on `tcp://` endpoints, like the rest. `docksentry.monitor-only=true` is something else: no updates, but `/stop` and `/restart` still go through, which is not what a proxy needs.

One more container is left alone the same way, whatever the endpoint is: the one whose network Docksentry itself runs in (`network_mode: service:gluetun` on Docksentry). Recreating it takes Docksentry's network away. Where Docker stored that network as `container:<id>`, which is the normal case, and gives no clear answer when asked about a container (a timeout, an error, something unreadable), Docksentry refuses to update, stop or restart that container, whichever one on this host it is, because it could be the one. The messages are the ones above; more under [VPN sidecars](updates.md).

## Multi-host: how Docksentry reaches the other machines

Two directions, and they need different things. A reverse proxy protects
people *coming in* to the Web UI. It does nothing for the connection going
*out* from Docksentry to a remote Docker daemon, which is a separate link
that never passes through it. Worth stating plainly, because it is an easy
and reasonable thing to assume (#60).

| Endpoint in `DOCKER_HOSTS` | Encrypted | Authenticated |
|---|---|---|
| `ssh://user@host` | yes | yes, by your SSH key |
| `context://name` | whatever that stored connection uses | same |
| `tcp://host:2375` | **no** | **no** |

The last row is the one to be careful with. Docker's API on a plain `tcp://`
port has no TLS and no login: anyone who can reach that port can start a
container that mounts the host filesystem, which is root on that machine.
It does not matter how well the Web UI in front of it is protected.

**Use `ssh://` unless you have a specific reason not to.** It needs no
daemon configuration on the remote host, it is encrypted, and it
authenticates with a key you already manage. On Podman, give each host its
own key with `context://` — see [podman.md](podman.md) for why `ssh://`
cannot do that there.

`tcp://` is fine in two situations:

- the endpoint is a **socket proxy** on a private Docker network that only
  Docksentry is attached to (the section above), so the port is not
  reachable from your LAN at all;
- the remote daemon is configured with **TLS client certificates**
  (`2376`), which Docker supports and which is a job for the daemon's own
  configuration — but Docksentry has to be told where the certificates
  are, and the two ways to do that are below.

### TLS client certificates on 2376

Docksentry emits no certificate flags of its own. It does not need to:
it drives the container CLI, and the CLI takes the certificates from
either a saved context or the environment. Both routes are measured
against a `docker:dind` with `DOCKER_TLS_CERTDIR=/certs` — bare
`tcp://host:2376` gets as far as the handshake and no further, and each
of these gets all the way to listing containers.

**A context, one per host.** Save the connection wherever your `docker`
CLI keeps its contexts, mount `~/.docker` into the Docksentry container,
and name it as the endpoint:

```yaml
environment:
  - DOCKER_HOSTS=nas:context://nas
volumes:
  - ~/.docker:/.docker:ro
```

The path is `/.docker`, not `/root/.docker`: the image sets
`DOCKER_CONFIG=/.docker` (`Dockerfile`), and that is the only place the
CLI looks for `contexts/`. This said `/root/.docker` until 16.11.2026,
where nothing reads it — the context was simply never found. Note that
this line **replaces** the default `config.json` mount in
`docker-compose.yml`, which mounts a single file into the same
directory; you cannot have both.

This is the one that scales: a context carries its own `ca`, `cert` and
`key`, so several TLS hosts can each have their own.

**The environment, one set for all of them.** Simpler, and enough when
there is one such host:

```yaml
environment:
  - DOCKER_HOSTS=nas:tcp://nas:2376
  - DOCKER_TLS_VERIFY=1
  - DOCKER_CERT_PATH=/certs
volumes:
  - /path/to/certs:/certs:ro
```

`DOCKER_CERT_PATH` is global to the process, so every `tcp://` endpoint
is then verified against that one set of certificates.

The pre-flight says which of the two is missing: `/hosts check
tcp://nas:2376` answers that the port speaks TLS and nothing offered it
a certificate, rather than the "nothing answered" it used to report.

If you have a `tcp://` host that is neither, Docksentry says so once at
startup, naming the host. That warning is deliberately not silenceable: it
is a port that hands out root.

### ssh connections stay open for five minutes

For `ssh://` hosts the image reuses one connection per host
(`ControlMaster`, `ControlPersist 300` in the image's own ssh_config).
While that connection is open, a new command to the host goes through it
without authenticating again, for up to five minutes after the last one.
The socket is in `/tmp` inside the Docksentry container, not on the
host, and your own `~/.ssh` is not changed by this. Anyone who can run
commands in that container can use the open connection, which is one
more reason to keep `docker exec` on it to yourself.

## Web UI with HTTPS (Reverse Proxy)

The built-in Web UI uses HTTP. For secure remote access, put it behind a reverse proxy with TLS.

**Traefik example:**

```yaml
  docksentry:
    labels:
      - "traefik.enable=true"
      - "traefik.http.routers.docksentry.rule=Host(`docksentry.yourdomain.com`)"
      - "traefik.http.routers.docksentry.entrypoints=websecure"
      - "traefik.http.routers.docksentry.tls.certresolver=letsencrypt"
      - "traefik.http.services.docksentry.loadbalancer.server.port=8080"
```

**Caddy:**

```
docksentry.yourdomain.com {
    reverse_proxy docksentry:8080
}
```

> When using a reverse proxy, don't expose port 8080 directly — remove the `-p` mapping and let the proxy handle external access.

## API tokens (read-only)

`/metrics` and `GET /api/status` can be reached with a token instead of the
Web UI password:

```yaml
environment:
  - API_TOKENS=prom:a-long-random-string,grafana:another-one
```

```
curl -H "Authorization: Bearer a-long-random-string" http://host:8080/metrics
curl "http://host:8080/api/status?token=a-long-random-string"
```

Why a separate credential rather than the Web UI password: a scraper cannot
log in, and the browser password would give a monitoring job the ability to
stop your containers. A token reaches exactly two GET endpoints and can do
nothing else — `POST /api/update` with a valid token answers 401.

Name them so one can be revoked without disturbing the others. A token that
is presented and rejected gets a 401 rather than falling through to the
password check, so a revoked token stops working immediately even on an
instance with no `WEB_PASSWORD` set.

`?token=` exists because several scrapers cannot set headers. It does put
the secret in access logs — prefer the header where you can.

**Without `API_TOKENS` set, these endpoints follow the same rule as every
other page**: behind the Web UI password if there is one, open if you
ticked "no password" in the setup wizard, and open on a new instance
until the setup wizard has run. An instance that was set up once and
has neither stays locked. If your Web UI is reachable from
anywhere untrusted, set a password;
the metrics carry your container names.

## Mail

`SMTP_TLS_VERIFY` defaults to `true` and should stay there. Set it to
`false` only for an internal mail server with a self-signed certificate,
and know what it costs: the SMTP password is then sent to whatever answers
on that address, with any certificate at all.

## Security Checklist

| Measure | Priority | How |
|---------|----------|-----|
| Docker Socket Proxy | High | See example above |
| HTTPS for Web UI | High | Reverse proxy with TLS |
| Strong Web UI password | Medium | Set it in the Web UI (stored as a scrypt hash); `WEB_PASSWORD=...` is kept as plain text |
| `no-new-privileges` | Medium | `security_opt` in compose |
| Private network | Medium | Internal Docker network for proxy |
| Rotate Telegram bot token | Low | Revoke via @BotFather if compromised |
| Docker Hub login | Low | Avoids rate limits, credentials read-only |
