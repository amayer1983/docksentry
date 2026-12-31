# Configuration reference

Every environment variable Docksentry reads, in one place.

This lives here rather than in the README because it is a *reference*, not
a *guide*. There are 87 of these, three of the descriptions run to a
paragraph, and a newcomer scrolling past all of them on the way to "how do
I start it" was the wrong first impression. The README keeps the handful
you need on day one; this is the rest.

Grouped by what the variable is *for*, and alphabetical within each group.
It was one flat table in no discernible order until @NotRetarded
pointed out that he had gone looking for the Discord variables at the top
and found them at row 39, with the webhook ones near the beginning (#57).

You do not need to read this file top to bottom. Search it.

At least one channel must be configured — `BOT_TOKEN`+`CHAT_ID`, `WEB_UI=true`, `DISCORD_WEBHOOK`, the Discord bot (`DISCORD_BOT_TOKEN`+`DISCORD_BOT_CHANNEL`), `WEBHOOK_URL`, e-mail (`SMTP_HOST`+`SMTP_FROM`+`SMTP_TO`), ntfy, Gotify, Matrix or Apprise, from the environment or from the Connections page — otherwise Docksentry has no way to notify or be controlled. A channel that is switched off (`CHANNEL_<NAME>_ENABLED=false`) does not count. The container's healthcheck uses the same rule (since 3.0.0-beta.3).

> **Quoting env values in `docker-compose.yml`**: Docker Compose passes env values literally, so `BOT_TOKEN="abc123"` lands as the string `"abc123"` (quotes included) in Docksentry — which breaks Telegram API calls, `int()` parsing on `WEB_PORT`, etc. Since v1.19.1 Docksentry strips matching outer `"…"` and `'…'` quote pairs automatically, but the cleanest fix is to leave the quotes off entirely: `BOT_TOKEN=abc123`.

### Getting started

The handful that decide whether Docksentry runs at all.

> **⚙ = also editable in the Web UI**, and the interface wins: a value saved there overrules this variable, on this boot and every one after. Everything without the mark is environment-only — credentials especially, which deliberately never touch the data volume.
>
> Since v2.13.0 a save only writes settings you actually changed, so a variable you set here keeps working unless you change that same setting in the interface. Settings › the *overruled variables* card lists any that are being overruled, with a button to take the environment's value back.

| Variable | Default | Description |
|----------|---------|-------------|
| `BOT_TOKEN` | | Telegram Bot API token (optional — set together with `CHAT_ID` to enable Telegram) |
| `CHAT_ID` | | Telegram chat ID (optional — set together with `BOT_TOKEN`) |
| `DATA_DIR` | `/docksentry` (see below) | Where Docksentry keeps its state — settings, pending updates, history, groups, the event log. Everything in it is what a backup would restore |
| `LANGUAGE` ⚙ | `en` | Bot language ([16 available](languages.md)) |
| `TZ` | `Europe/Berlin` | Timezone |
| `WEB_PASSWORD` ⚙ | | Web UI password. The browser gets a login form and a session cookie; Basic Auth still works for scripts. Set here it is stored hashed |
| `WEB_PORT` | `8080` | Web UI port (1–65535) |
| `WEB_FRAME_ANCESTORS` | | Who may show the Web UI in a frame, for a dashboard like Homarr or Organizr. Empty: nobody (`frame-ancestors 'none'`, `X-Frame-Options: DENY`). Set: a space- or comma-separated list of `'self'` and origins, e.g. `https://dash.lan http://192.168.1.5:7575`; the policy then names exactly those and `X-Frame-Options` is no longer sent. Anything else in the value (a `;`, a path, `none`, a bare `*`) and the whole value is refused, with a line in the log, and the pages stay closed. A trailing slash and capital letters are accepted. The session cookie is `SameSite=Lax`; I have not tried the sign-in inside a frame in a browser. As I understand the rule, a browser sends that cookie into a frame only when the dashboard and Docksentry count as the same site, which would not hold across http and https, or between two hosts under a suffix browsers do not know (such as `.lan`). If the sign-in does not stick, that is the first thing to look at. |
| `WEB_SESSION_HOURS` ⚙ | `8` | How long a browser session survives without being used. Signing in again is all it takes. Sessions live in memory, so a restart signs everyone out — writing them to disk would mean a file of live credentials, which is most of what the login rework was getting away from. |
| `WEB_SESSION_MAX_DAYS` ⚙ | `7` | A session ends after this long whatever happens. The idle timeout above catches a machine somebody walked away from; this catches a session a background tab has been keeping alive, which no idle timeout ever would. |
| `WEB_UI` | `false` | Enable web dashboard |
| `STATUS_VIEW` ⚙ | `table` | How the status page draws your containers. `table` is the original: every action on every row, wide layout. `list` is the compact one: one row per container leading with whether an update is waiting, everything else in a detail panel, and a layout that works on a phone. Also switchable in Settings › General — this variable only seeds the initial value. |
| `WEB_USERNAME` ⚙ | | Username for the Web UI login. **Optional**: left empty, any username is accepted, which is what Docksentry did before it had a username at all (the Basic Auth header was split and the name half then ignored). Set it and only that name gets in. Also editable in Settings › General. |

#### Where the data lives

**If Docksentry is already running, there is nothing to do here.** A volume
mounted at `/data` keeps being used, exactly as before.

New installs get `/docksentry` instead. `/data` is a busy name — Portainer
keeps its stacks there, and so do a dozen other images — and Docksentry
claiming it meant the two collided on the same install. The image no longer
reserves `/data` either.

Docksentry works out which one it is on, in this order: the directory that
already holds its files wins; failing that, a volume mounted at `/data` is
taken as an install that has always used it; otherwise `/docksentry`.
`DATA_DIR` overrides all of it.

The one reason to move an existing install is if you need `/data` for
something else — mounting a stack manager's volume there so Compose files
can be read, say. Point the same volume at the new path and set nothing
else:

```yaml
volumes:
  - docksentry_data:/docksentry      # was docksentry_data:/data
  - portainer_data:/data:ro          # …and now /data is free for this
```

The data comes with the volume; nothing is copied and nothing is lost. If
you get it wrong, Docksentry says so at startup rather than quietly writing
to a directory that disappears on the next recreate.

### Docker & Podman hosts

Where the containers are, and which CLI talks to them.

| Variable | Default | Description |
|----------|---------|-------------|
| `CONTAINER_CLI` | `auto` | Which container CLI to drive: `auto`, `docker` or `podman`. `auto` uses `docker` whenever that command exists — including the usual `docker`→`podman` alias — and only falls back to `podman` when `docker` genuinely isn't there, so existing setups are unaffected. Set `podman` to call `podman` directly, no alias needed. One caveat: Docksentry's **self-update** still shells out to `docker` and launches a `docker:cli` helper container (it can't run inside the container it's replacing), so on Podman that one path still needs `docker` to resolve. Everything else — checks, updates, recreates, rollback, lifecycle, cleanup — goes through the selected CLI. Env-only. See [docs/podman.md](podman.md) for the Podman side of this. |
| `DOCKER_API_VERSION` | | Force Docker API version (e.g. `1.43` for Synology/older Docker) |
| `DOCKER_HOST` | | Docker API endpoint (for [socket proxy](security.md)) |
| `DOCKER_HOSTS` | | **Multi-host (experimental).** Extra hosts this instance also manages, as `name:endpoint` pairs: `pve1:tcp://pve1:2375, nas:ssh://root@nas`. The endpoint is whatever the container CLI accepts for `-H`. **A TCP socket / [socket proxy](security.md) is the simplest option** — same pattern as the local `DOCKER_HOST` setup, no keys and nothing in `~/.ssh` to maintain. SSH endpoints also work and rely on the CLI's own handling, so key-based login must already succeed non-interactively for the user Docksentry runs as. An endpoint may instead be `context://<name>`, naming a context / system connection this machine has already stored (`docker --context <name>`, `podman --connection <name>`) — on Podman that is the only way to give each host its own SSH key, because `podman --url ssh://…` ignores `~/.ssh/config` and takes the identity of whichever stored connection is the *default* one, whatever host it points at (measured on 4.9.3; [docs/podman.md](podman.md) has the detail). An unknown name fails rather than falling back to the local socket. The machine Docksentry runs on is always managed and is *not* listed here — leave this unset and everything behaves exactly as a single-host install. A host that can't be reached is reported and skipped rather than taking the run down — every call to a host is time-bounded, so an unresponsive box costs a short wait on that host, not the others. A remote host that just failed to answer is then left alone for a while by every read — the status page, `/status` and `/check` and the container monitor alike: a minute at first, doubling with each failure up to 15 minutes, and forgotten the moment it answers anything. The scheduled check and updates you start yourself always ask. A host that is already not answering when "Update all" starts costs one timeout, not one per container: its containers are not tried, and the result says so in one line for that host. One that stops answering after that, in the middle of its own updates, still fails container by container. Self-update stays local-only: Docksentry updates the instance it runs in, not the ones on your other boxes. Env-only. |
| `DOCKER_STOP_TIMEOUT` ⚙ | `60` | Minimum seconds to allow `docker stop` to take before falling back to `docker kill` (1–86400). The effective wait is `max(this, container.Config.StopTimeout)`. Raise for slow-shutdown apps (some DBs, log aggregators).  It also bounds the commands that follow a stop — `kill`, `rm -f` and `rename` — which were fixed at 15 seconds until v2.8.3 and timed out on containers that are slow to die (a model loaded in VRAM, a busy daemon). Those get `max(30, this)`, so raising this one value covers the whole shutdown path rather than only the first step of it.|
| `DOCKSENTRY_IPV6` | `false` | Enable IPv6 outbound connections (default: IPv4-only to avoid `Network unreachable` in containers without IPv6 routing) |
| `HEALTHCHECK_MAX_STARTING` ⚙ | `600` | Max seconds to wait for a freshly-updated container to leave `starting` health-state (30–86400). Slow apps (GitLab, Nextcloud, Mastodon, large Postgres) may need more. We also respect the image's own `Healthcheck.StartPeriod` — the effective wait is `max(this, start_period × 1.5)`. If a container is still `starting` after the wait, Docksentry leaves it running (no rollback) and Docker's own healthcheck takes over. |

### What gets updated, and when

The schedule, the policy, and the containers it applies to.

| Variable | Default | Description |
|----------|---------|-------------|
| `AUTO_SELFUPDATE` ⚙ | `false` | Auto-update the bot itself on each check — **self-update / selfupdate: Docksentry updating itself** (via `/selfupdate` or the Web UI button), not your other containers. It only goes forward: an image older than the running version is pulled but not switched to, and the log says which version it holds. `/selfupdate <X.Y.Z>` (or `X.Y.Z-beta.N`) in Telegram or Discord goes back on purpose, and so does that version's image tag in your compose file. The same holds for a plain `/selfupdate`, `/selfupdate latest` and `stable`, and for the Web UI button: they never go back on their own, they say which version the tag holds now and how to go back (the command where there is a chat, else the `image:` line for your compose file); only a named version or `previous` goes back, and says so. The automatic check also waits for `MIN_IMAGE_AGE_DAYS`, see there. After a self-update that was rolled back because the new version didn't stay up, it leaves exactly that image out until a newer one is pushed; `/selfupdate` and the Self-Update button in the Web UI still take it. A rollback because Docker didn't answer during the check is no verdict on the image, so that one is not left out. |
| `AUTO_UPDATE_ALL` | `false` | Auto-update **every** checked container **(auto-updating your other containers, not Docksentry itself)** — Watchtower-style, not just per-container opt-ins. Pinned / excluded / `docksentry.exclude` containers are still skipped. |
| `CRON_SCHEDULE` ⚙ | `0 18 * * *` | Cron expression for scheduled checks |
| `EXCLUDE_CONTAINERS` ⚙ | | Comma-separated names to exclude — wildcards allowed (`systemd-*`) |
| `MIN_IMAGE_AGE_DAYS` ⚙ | `0` | Don't auto-update to an image younger than this many days. Two reasons people want it: let someone else find the broken release first, and give a compromised image time to be noticed before you pull it. **Auto path only** — pressing the button yourself always works, and the update stays pending so it applies by itself once the image has aged. It counts for Docksentry's own `AUTO_SELFUPDATE` too (one log line, no message), also with `docksentry.min-age` on its container; `/selfupdate` and the Web UI button ignore it. Per container with `docksentry.min-age=7`. Off by default |
| `MONITOR_ONLY_CONTAINERS` ⚙ | | Watch and report these, never update them. Wildcards allowed. For containers something else owns — quadlets, Portainer stacks, anything deployed by Ansible or GitOps, where a recreate fights the tool that put them there. Unlike `EXCLUDE_CONTAINERS` they stay visible and still report updates. The label `docksentry.monitor-only=true` does the same per container |
| `PULL_TIMEOUT` ⚙ | `1800` | Max seconds a single image pull may take before the update is given up (60–86400). Covers both paths — `compose pull` and the standalone `docker pull`. Raise it for very large images on a slow line: 1800 s is about 10.5 MB/s sustained for a 19 GB image, so the default can expire on a connection that is working perfectly well. It was hardcoded at 1800 from v1.7.0 to 2.18.0 and reachable by nothing — neither `DOCKER_STOP_TIMEOUT` nor `HEALTHCHECK_MAX_STARTING` touches the pull, they both apply to the steps after it. It covers Docksentry pulling its own new image during a self-update too (from 3.0.0-beta.3; before, that one was a fixed 300 s, and a timeout ended in an error instead of a message). |
| `QUIET_HOURS_END` ⚙ | | Quiet-hours window end (HH:MM). Manual command replies always go through. |
| `QUIET_HOURS_START` ⚙ | | Quiet-hours window start (HH:MM). Auto-notifications in this window are dropped. |
| `UPDATE_POLICY` | `all` | Global default cap on which semver bump levels **auto-updates** apply: `all` (every bump), `minor` (minor+patch, hold back majors) or `patch` (patch only). The per-container `docksentry.policy` label overrides it. Manual `/update` and Bulk update always apply. An update whose version can't be classified is allowed. This caps *by bump level only* — it does **not** make Docksentry follow or switch semver tags (it never rewrites `:1.2.3` → `:1.2.4`); that's a separate future capability. Env-only. |

### Registries

Credentials, mirrors, and certificates for pulling images.

| Variable | Default | Description |
|----------|---------|-------------|
| `DOCKER_AUTH_CONFIG` | | Path to an existing `config.json` with stored credentials (alternative to USERNAME/PASSWORD). Mount your host's `~/.docker/config.json` read-only and point at it. |
| `DOCKER_REGISTRY` | `docker.io` | Registry to log into. Set to `ghcr.io`, `quay.io`, an internal Harbor, etc. when using `DOCKER_USERNAME`/`PASSWORD`. |
| `DOCKER_USERNAME` / `DOCKER_PASSWORD` | | Docker Hub (or other registry) credentials. Bypasses the anonymous pull rate limit (100 / 6h / IP). We run `docker login` once at startup. |
| `INSECURE_REGISTRIES` ⚙ | | Registries to reach over plain HTTP instead of HTTPS, comma-separated, wildcards allowed. Only hosts named here — never guessed, and never a fallback when TLS fails |
| `REGISTRY_MIRRORS` ⚙ | | `origin=mirror` pairs, comma-separated (`docker.io=mirror.internal`). Applies to update **checks** only — those go straight to the registry over HTTPS and otherwise ignore the daemon's own `registry-mirrors`, so on a network where only the mirror is reachable Docksentry could not check at all. Pulling still goes through the daemon with the container's own image reference; use `registry-mirrors` in `daemon.json` for that side |
| `SSL_CERT_FILE` | | PEM bundle for a registry (or webhook / SMTP host) behind your own CA. Keeps TLS on, unlike `INSECURE_REGISTRIES`. Public roots keep working alongside it |

### Monitoring & events

Crash alerts, health flips, and the weekly report.

| Variable | Default | Description |
|----------|---------|-------------|
| `HEARTBEAT_URL` ⚙ | | A dead-man switch, off unless set: the scheduler's loop sends a GET to this URL every `HEARTBEAT_INTERVAL` seconds — a push check of healthchecks.io, Uptime Kuma, Better Stack and the like, which raises the alarm when the pings stop. A ping means that the scheduler's loop is alive. They stop when the process dies and when the loop stops going round. A scheduled update pass does not hold the loop: it runs on a thread of its own, and the pings go on beside it. **Two-hour rule:** while one pass (a scheduled one, or the check resumed after a self-update) has been running for more than two hours, no ping is sent, so a pass that hangs shows at the monitor; a pass that legitimately takes longer reads as "down" there until it ends. The log says when the silence begins and when it ends. The ping runs on its own thread, so a monitor that does not answer never holds the loop; the next one waits for it rather than stacking. Only `http://` and `https://`, and never a cloud metadata address. The log names the host, never the whole URL (it usually carries the check's secret); a monitor that stops answering is one log line, and one when it is back. Also a setting in the Web UI (Settings → Notifications, Monitoring), in effect without a restart; a saved value outranks the variable, so to switch it off for good remove the variable too. |
| `HEARTBEAT_INTERVAL` ⚙ | `60` | Seconds between two heartbeat pings (30–86400). The loop goes round every 30 s and a ping goes out on the first round after the interval, so an interval that is not a multiple of 30 is rounded up (45 → about 60 s, 61 → about 90 s; the start-up log says so). Also in the Web UI, next to the URL. |
| `MONITOR` ⚙ | `true` | Container state monitoring: notify on health turning unhealthy (and recovering), non-zero exits, OOM kills, and crash-restarts. Transitions only — no repeated alarms, quiet on a host while it is being updated ([details](monitoring.md#while-updates-run)). |
| `HEALTH_ALERT_DELAY` ⚙ | `0` | Minutes a container has to stay unhealthy, without a break, before the unhealthy alert is sent (0–1440). `0`: alerted at the next monitoring pass if it is still unhealthy. One that recovers earlier sends nothing. A pause during updates, maintenance mode, monitoring switched off and a look that finds the container not running start the count again; after a restart of Docksentry a container that is already unhealthy is not announced. Crash alerts are not delayed. Also in the Web UI (Settings → Notifications, Monitoring), in effect without a restart. [Details.](monitoring.md#waiting-before-the-unhealthy-alert) |
| `MONITOR_EVENTS` ⚙ | `true` | Watch the runtime's live event stream, so a death alert's resource snapshot is taken at the moment it happens rather than at the next poll |
| `MONITOR_INTERVAL` ⚙ | `60` | Seconds between monitoring passes (15–86400) |
| `MONITOR_MASS_STOP` ⚙ | `true` | When a whole host's containers stop in one pass (a reboot, `docker restart`, or daemon restart), send one digest message plus a log file instead of one crash alert per container. A single container crashing still alerts on its own. |
| `WEEKLY_REPORT_ENABLED` ⚙ | `false` | Send a once-a-week summary report to all configured channels |
| `WEEKLY_REPORT_HOUR` ⚙ | `9` | Hour of day for the report (0-23, local time) |
| `WEEKLY_REPORT_WEEKDAY` ⚙ | `0` | Day of week for the report (0=Mon, 6=Sun) |

### Cleanup & disk space

Reclaiming space, and warning before it runs out.

| Variable | Default | Description |
|----------|---------|-------------|
| `AUTO_CLEANUP` ⚙ | `false` | Run image cleanup after every successful auto-update |
| `CLEANUP_BACKUP_DAYS` ⚙ | `7` | How long backup tarballs are kept (1–365 days) |
| `CLEANUP_BACKUP_LOCAL_ONLY` ⚙ | `false` | Before deletion, save unused locally-built images (no registry digest) to `cleanup-backups/` in the [data directory](#where-the-data-lives). If one of those copies can't be written (the folder is full, say), that cleanup removes untagged leftovers only and leaves every tagged image where it is, and its result says so |
| `CLEANUP_GRACE_HOURS` ⚙ | `24` | Cleanup only removes images unused for at least this long (0–8760h; 0 means no grace at all) |
| `DISK_WARN_AUTO_CLEANUP` ⚙ | `false` | Automatically run cleanup when disk warning fires |
| `DISK_WARN_PERCENT` ⚙ | `85` | Notify when disk usage exceeds this percentage (1–100). A value outside the range is reported in the log and the nearest allowed one is used; a value that is not a number is reported too, and the default `85` is used. The Settings page takes the same range. |

A cleanup that runs into an update — `/cleanup` in either chat, the Web UI button, the one after auto-updates, or the disk-warning one — isn't skipped anymore, it waits for the updates (and for a scheduled run to finish all its hosts). When nothing is updating, it first checks that every container that ran before is running cleanly again: every one of them 30 seconds without a restart, and a container with a healthcheck also `healthy` at every look in those 30 seconds (it looks every 10 seconds, so a dip between two looks goes unseen) — the window applies to both. A container marked trust-running (the `docksentry.trust-running` label or the toggle) counts as clean while it runs, whatever its healthcheck says, as after an update. A job that ended by itself with exit code 0 in the meantime, a backup or a one-shot, counts as finished and holds nothing up. Whatever Docksentry itself stopped, started or recreated while the cleanup waits is watched too: updates, a confirmed major update, `/stop`, `/start`, `/restart`, the restart of a group's dependents and what the start puts back after an interrupted update. While one of those is down the cleanup holds, also when it exited with 0. It gives that 10 minutes, or `HEALTHCHECK_MAX_STARTING` if that's longer. If it doesn't get there, nothing is cleaned up, you get the list of containers that aren't right (or the host whose containers it couldn't read), and the rollback images stay where they are. For the automatic ones that message goes wherever their result normally goes.

The other way round, a scheduled run that meets a cleanup in the middle of removing images doesn't drop its updates: it goes on with the other hosts, comes back to that host at the end and waits up to 3 minutes for the cleanup (3 minutes for the whole run, not per host). If an update holds the lock instead, it tries that host once more at the end, without waiting. If that fails too, the updates wait for the next scheduled run.

### Notifications — Telegram

The Telegram bot: notifications and commands.

| Variable | Default | Description |
|----------|---------|-------------|
| `BOT_LABEL` ⚙ | | Optional prefix prepended to every outgoing notification (Telegram, Discord, webhook). Useful when multiple Docksentry instances share a chat / channel so you can tell which host a message is from. See [Multi-bot setup](../README.md#multi-bot-setup-one-group-multiple-hosts). Trimmed to 32 characters when set in the Web UI. |
| `TELEGRAM_ALLOWED_USERS` ⚙ | | Optional whitelist — comma-separated Telegram user IDs allowed to control the bot. Empty = anyone in the configured chat. See [Group / Topic setup](../README.md#group--topic-setup). |
| `TELEGRAM_POLLING` | `true` | Set `false` for **send-only mode**: Docksentry sends notifications but doesn't poll for commands. Use this to share one bot token with another app (e.g. Home Assistant) — Telegram allows only one command-polling consumer per token, so let the other app own commands while Docksentry just posts. Control Docksentry via the Web UI in this mode. |
| `TELEGRAM_TOPIC_ID` ⚙ | | Telegram topic/thread ID (for groups with topics) |

### Notifications — Discord

Two separate paths: a webhook that only posts, and a bot that also answers.

| Variable | Default | Description |
|----------|---------|-------------|
| `DISCORD_ALLOWED_USERS` ⚙ | | Optional, comma-separated Discord user IDs. Unset means anyone in that server can run the commands; set it when the server has members who shouldn't be able to stop a database or read `/logs`. On top of this, the commands are registered Administrator-only and disabled in DMs, so a server admin can also grant them per role in Discord itself. Also editable on the **Connections** page. |
| `DISCORD_APP_ID` ⚙ | | The application ID from the same portal page. Required alongside `DISCORD_BOT_TOKEN`; it's what the slash commands get registered against. Also editable on the **Connections** page. |
| `DISCORD_BOT_CHANNEL` ⚙ | | The channel the **bot** posts into of its own accord — start-up, alerts, update results. Every slash-command reply is *ephemeral* (visible only on the device that sent it, and it deletes itself), which is right for answers and useless for notifications; this is how the bot gets to speak rather than only reply. Distinct from `DISCORD_WEBHOOK`, which is a separate delivery path — with both set, every notification arrives twice, and the Connections page says so. Developer Mode on, right-click the channel, Copy Channel ID. Also editable on the **Connections** page (v2.7.0). |
| `DISCORD_BOT_TOKEN` ⚙ | | **Interactive Discord bot (experimental).** A bot token from the [Discord developer portal](https://discord.com/developers/applications) — this is *not* the same thing as `DISCORD_WEBHOOK`, which only pushes notifications one way. With a token, Docksentry connects to Discord and answers slash commands (`/status`, `/check`, `/updates`, `/hosts`), the same way the Telegram bot does. Needs `DISCORD_APP_ID` as well. Replies are ephemeral — only the person who ran the command sees them — because container listings name internal services. Also editable on the **Connections** page (v2.3.0); saving it there restarts the bot and reports back whether Discord accepted the token. |
| `DISCORD_GUILD_ID` ⚙<br>(`DISCORD_SERVER_ID`) | | Discord's interface calls this a **Server**, its API calls it a **Guild** — same thing, two names, and both variables work here (`DISCORD_GUILD_ID` wins if you set both). **Required** when `DISCORD_BOT_TOKEN` is set — the bot refuses to start without it. It is what restricts the bot to *your* server: it registers the slash commands there (which also makes them appear instantly rather than after up to an hour) and every incoming command is checked against it. Without that restriction the commands are global, and a "Public" application can be invited to a stranger's server and used to drive your containers. Discord → Settings → Advanced → Developer Mode, then right-click the server name → Copy Server ID. Also editable on the **Connections** page. |
| `DISCORD_PUBLIC_REPLIES` ⚙ | `false` | Make slash-command answers visible to the whole channel instead of only to whoever ran them. Off by default because a container listing names your internal services. On is for a channel you control — and note that an ephemeral answer also tidies itself away, which is a reason to want either setting. Also editable on the **Connections** page (v2.7.0). |
| `DISCORD_WEBHOOK` ⚙ | | Discord webhook URL |

### Notifications — e-mail

| Variable | Default | Description |
|----------|---------|-------------|
| `SMTP_FROM` ⚙ | | Sender address, e.g. `docksentry@example.com`. Also editable on the **Connections** page (v2.4.0). |
| `SMTP_HOST` ⚙ | | E-mail/SMTP server host. Setting this + `SMTP_FROM` + `SMTP_TO` enables e-mail notifications. Also editable on the **Connections** page (v2.4.0). |
| `SMTP_PASSWORD` ⚙ | | SMTP password. Also editable on the **Connections** page (v2.4.0). |
| `SMTP_PORT` ⚙ | `587` | SMTP port, 1–65535 (587 for STARTTLS, 465 for SSL, 25 for plain). Also editable on the **Connections** page (v2.4.0). |
| `SMTP_TLS` ⚙ | `starttls` | `starttls`, `ssl`, or `none`. Also editable on the **Connections** page (v2.4.0). |
| `SMTP_TLS_VERIFY` ⚙ | `true` | Verify the mail server's certificate. Set `false` only for an internal server with a self-signed certificate — it sends the password to whatever answers. Also editable on the **Connections** page (v2.4.0). |
| `SMTP_TO` ⚙ | | Recipient(s), comma-separated. Also editable on the **Connections** page (v2.4.0). |
| `SMTP_USER` ⚙ | | SMTP username (omit for an unauthenticated relay). Also editable on the **Connections** page (v2.4.0). |

### Notifications — ntfy, Gotify, Matrix, Apprise, webhook

| Variable | Default | Description |
|----------|---------|-------------|
| `APPRISE_URL` ⚙ | | **Apprise fan-out.** The notify endpoint of a self-hosted [Apprise API](https://github.com/caronc/apprise) container, e.g. `http://apprise:8000/notify/docksentry`. Apprise then forwards to whatever *it* is configured for — Pushover, Signal, Rocket.Chat, Mattermost, SMS gateways and ~100 more — so this one setting covers services Docksentry has no code for. Failures are sent with Apprise type `failure` so destinations that colour or prioritise by severity treat them differently. Optional `APPRISE_URLS` (comma-separated Apprise URLs) for the stateless endpoint, and `APPRISE_TAG` to route by tag. Also editable on the **Connections** page (v2.4.0). |
| `GOTIFY_URL` / `GOTIFY_TOKEN` ⚙ | | **Gotify push.** Base URL of your [Gotify](https://gotify.net) server plus an **application** token from its Apps tab (not a client token — they look alike and only the application one may post). Failed updates are sent at priority 8, which Gotify's app treats as loud and lets through quiet hours; everything else at 5. Also editable on the **Connections** page (v2.4.0). |
| `MATRIX_HOMESERVER` / `MATRIX_TOKEN` / `MATRIX_ROOM` ⚙ | | **Matrix room.** Homeserver base URL (`https://matrix.example.com`, *not* the server name), an access token for a dedicated sending account, and the internal room ID (`!abc:example.com`; a `#alias` also works and is resolved once). Messages carry both a plain-text and an HTML body, so formatting-capable clients render it and the rest still read fine. Also editable on the **Connections** page (v2.4.0). |
| `NTFY_SERVER` ⚙ | | ntfy server base URL, e.g. `https://ntfy.sh` — combined with `NTFY_TOPIC` when `NTFY_URL` isn't set |
| `NTFY_TOKEN` ⚙ | | ntfy access token for a protected topic |
| `NTFY_TOPIC` ⚙ | | ntfy topic name, e.g. `my-topic` — used together with `NTFY_SERVER` |
| `NTFY_URL` ⚙ | | [ntfy](https://ntfy.sh) topic URL (full), e.g. `https://ntfy.sh/my-topic`. Setting it enables ntfy push notifications — a plain HTTP POST with the message as body, the subject in the `Title` header and `Priority` set higher for failures. Use a private/self-hosted server or an unguessable topic; anyone who knows the topic URL can read your notifications. Alternatively set `NTFY_SERVER` + `NTFY_TOPIC`. |
| `NTFY_USER` / `NTFY_PASSWORD` ⚙ | | ntfy credentials, if you use basic auth rather than a token |
| `WEBHOOK_URL` ⚙ | | Generic webhook URL (JSON POST). Transient network failures (timeout / connection error) are retried up to 3× with a short backoff so a blip right after a self-update restart doesn't drop a notification — same as Telegram and Discord. Note: if the endpoint triggers an automation (Home Assistant, ntfy, custom script), a rare edge case can produce a duplicate delivery — prefer idempotent handlers. A message the network swallowed entirely is held in memory and retried for up to 15 minutes, arriving with a `⏳ Delayed …` line in front of it; held messages are dropped on restart. |

### Switching a channel off

Each channel has a switch, so it can be silenced without clearing its settings. Also on the Connections page.

| Variable | Default | Description |
|----------|---------|-------------|
| `CHANNEL_APPRISE_ENABLED` ⚙ | `true` | Switch the Apprise channel off without clearing its settings. Default on, so an upgrade changes nothing. Also editable on the **Connections** page (v2.5.0), where the switch only appears once the channel has everything it needs — offering to turn on something that would then do nothing is how you get "I enabled it and nothing happened". |
| `CHANNEL_DISCORDBOT_ENABLED` ⚙ | `true` | Switch the bot's own channel off without clearing its settings, like every other channel. Also editable on the **Connections** page. |
| `CHANNEL_DISCORD_ENABLED` ⚙ | `true` | Switch the Discord webhook channel off without clearing its settings. Default on, so an upgrade changes nothing. Also editable on the **Connections** page (v2.5.0), where the switch only appears once the channel has everything it needs — offering to turn on something that would then do nothing is how you get "I enabled it and nothing happened". |
| `CHANNEL_GOTIFY_ENABLED` ⚙ | `true` | Switch the Gotify channel off without clearing its settings. Default on, so an upgrade changes nothing. Also editable on the **Connections** page (v2.5.0), where the switch only appears once the channel has everything it needs — offering to turn on something that would then do nothing is how you get "I enabled it and nothing happened". |
| `CHANNEL_MATRIX_ENABLED` ⚙ | `true` | Switch the Matrix channel off without clearing its settings. Default on, so an upgrade changes nothing. Also editable on the **Connections** page (v2.5.0), where the switch only appears once the channel has everything it needs — offering to turn on something that would then do nothing is how you get "I enabled it and nothing happened". |
| `CHANNEL_NTFY_ENABLED` ⚙ | `true` | Switch the ntfy channel off without clearing its settings. Default on, so an upgrade changes nothing. Also editable on the **Connections** page (v2.5.0), where the switch only appears once the channel has everything it needs — offering to turn on something that would then do nothing is how you get "I enabled it and nothing happened". |
| `CHANNEL_SMTP_ENABLED` ⚙ | `true` | Switch the e-mail channel off without clearing its settings. Default on, so an upgrade changes nothing. Also editable on the **Connections** page (v2.5.0), where the switch only appears once the channel has everything it needs — offering to turn on something that would then do nothing is how you get "I enabled it and nothing happened". |
| `CHANNEL_TELEGRAM_ENABLED` ⚙ | `true` | Switch Telegram off without clearing `BOT_TOKEN`/`CHAT_ID`. Off means off: no notifications **and** no answers to commands — a channel that is off but still replies to `/status` is the confusing state, not the useful one. Distinct from `TELEGRAM_POLLING`, which keeps notifications on and only stops command polling so a second app can share the token. Also editable on the **Connections** page (v2.6.0). |
| `CHANNEL_WEBHOOK_ENABLED` ⚙ | `true` | Switch the generic webhook channel off without clearing its settings. Default on, so an upgrade changes nothing. Also editable on the **Connections** page (v2.5.0), where the switch only appears once the channel has everything it needs — offering to turn on something that would then do nothing is how you get "I enabled it and nothing happened". |

### API access & diagnostics

| Variable | Default | Description |
|----------|---------|-------------|
| `API_TOKENS` ⚙ | | `name:token` pairs, comma-separated (`prom:xxx,grafana:yyy`). Grants **read-only** access to `/metrics` and `GET /api/status` without the Web UI password — a scraper cannot log in, and the browser password would let a monitoring job stop containers. Named so one can be revoked without disturbing the other. Send as `Authorization: Bearer <token>`, or `?token=<token>` for scrapers that cannot set headers (note that a query string lands in access logs) |
| `DEBUG` ⚙ | `false` | Seed debug mode on at startup (verbose logging, the full registry diagnostics on every update check, and the check's debug output fanned out to Telegram). Also toggleable at runtime via `/debug` or the Web UI, which persists and overrides this on later restarts. |

> **For the persistent settings, the env var is only the *starting* value.** The settings listed in the next paragraph are stored in `settings.json` in the [data directory](#where-the-data-lives), and on every start the saved file is applied on top of the environment — so once a value has been saved, changing the env var in your compose file does nothing. Only what you actually changed is written, plus what you deliberately saved — a value you never touched stays out of the file. Docksentry says so at startup when it happens, e.g. `Env override: DEBUG=true is set in the environment, but the saved setting debug=false wins — change it under Settings › General, or remove "debug" from /docksentry/settings.json.`, and the affected field carries a small `env` marker in the Web UI. The path in that line is your data directory's, so an install from before the move reads `/data/settings.json` there. (This only triggers for a variable set to something other than its default — the image declares most of these itself, so a default value can't be told apart from you not setting it at all.) Two ways out: change the value in the Web UI (that's now the authoritative place), or delete the key from `settings.json` and restart so the env var takes over again.

Which settings the Web UI can change is marked ⚙ in the tables above — per variable, rather than described in a paragraph somewhere else. @NotRetarded had to guess from two pages that did not obviously agree (#2), which is a fair thing to be confused by. Telegram is fully optional: with `BOT_TOKEN` / `CHAT_ID` unset, Docksentry runs headless (Web UI + Discord/webhook/e-mail).

> **Synology / NAS users:** If Docksentry shows 0 containers, add `DOCKER_API_VERSION=1.43` to your environment variables.
