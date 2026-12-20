# Web UI

Docksentry includes an optional, lightweight web dashboard. Enable it with `WEB_UI=true`.

![Web UI Status](https://raw.githubusercontent.com/amayer1983/docksentry/main/docs/images/webui-status.png)
![Web UI Logs](https://raw.githubusercontent.com/amayer1983/docksentry/main/docs/images/webui-logs.png)
![Web UI Settings](https://raw.githubusercontent.com/amayer1983/docksentry/main/docs/images/webui-settings.png)

## Setup

```yaml
environment:
  - WEB_UI=true
  - WEB_PASSWORD=your-secret    # optional, recommended
  - WEB_PORT=8080               # default
ports:
  - "9090:8080"
```

Access at `http://your-server:9090`. The browser gets a login form and a
session cookie; Basic Auth still works for scripts and for `curl`.

Without `WEB_PASSWORD`, the first visit opens the setup wizard. It asks for
the setup code from the container's log (`docker logs docksentry`, a line
starting with "Setup code for this start"); the code changes at every start
and is needed until a password is set or "no password" is ticked. Until
then every page takes you to the wizard, and every change the Web UI takes
asks for the code — the wizard and the backup import on its first page
have a field for it. Neither the Telegram
nor the Discord bot accepts `/restore` before that.

Moving to a new machine: during setup a new instance only takes a backup that
settles the Web UI password, by bringing one along or the "no password" tick.
The export with passwords and tokens brings the password. The normal backup
has no password in it, so it only does if the old instance ran with the tick,
and a password set as `WEB_PASSWORD` is in no export at all. With any other
backup, finish the wizard first (a password, or the "no password" tick) and
restore it afterwards under Settings. With the same `WEB_PASSWORD` set on the new machine, the wizard's
restore button takes any backup.

The wizard checks the schedule the way Settings does: one it can't read
sends you back to the wizard, and nothing of the form is saved.

Every page carries the same small toolbar in the header: theme, sign out, and
an arrow button that updates **Docksentry itself** — it pulls the latest image
and recreates this container, behind a confirmation dialog. It is only there
when Docksentry can identify its own container. The Self-Update button on the
Settings page works exactly as before; this is the same action, one click from
wherever you happen to be.

## Pages

Six of them, from the header navigation: **Status**, **Groups**, **History**,
**Logs**, **Connections**, **Settings**.

### Status

Live overview of all running containers with:
- Health badges (healthy / starting / running)
- Pending update badges
- `updating` badge while a run is in progress — `updating to 2.17.6` when the target version is known, plain `updating` when it isn't. It clears itself when the run finishes.
- Pinned container badges
- Auto-update toggle switches per container
- Pin/Unpin buttons per container
- Update buttons for containers with available updates
- `⚠ on/off` toggle to require confirmation for SemVer **major** bumps (per container)
- "Check Updates" button to trigger a manual scan
- **Bulk actions bar** — multi-select containers via checkboxes, then apply one of: Update / Pin / Unpin / Auto-update on / Auto-update off in a single click
- **Major-update banner** — when a major bump is held back by `⚠ on`, a yellow banner at the top lists pending containers with **Confirm** / **Skip** buttons

With `DOCKER_HOSTS` set, the table also gets a **Host** column, a host dropdown next to the search box that narrows the list to one host, and every button acts on the host of the row it sits on — updating `nginx` on the NAS never touches the local `nginx`. Deferred major bumps are listed per host too. A host that can't be reached shows up as a single line instead of taking the page down. The per-container detail page (click a container's name) is local-only, so remote rows aren't linked to it. Without `DOCKER_HOSTS` none of this renders and the page is exactly what it always was.

A Compose-managed container's detail page carries a **Compose** block: project
and service, and under it the exact file path Docksentry opens inside its own
container, marked `reachable` or `not reachable`. When it isn't reachable, the
page prints the volume line that would fix it. Where the daemon knows which
container holds those files, that line is read straight off it and marked
experimental — measured against 27 Compose files on one host, all 27 right,
but that is one host; tell me if it is wrong on yours. Otherwise the line is
the directory mounted onto itself. One case gets no line at all: a mount that would land on
Docksentry's own data directory would hide its files, so the page says to move
`DATA_DIR` first instead of offering it.

### Logs

View container logs directly in the browser:
- Dropdown to select any running container
- Configurable number of lines (10-500)

### History

Full update log showing:
- Timestamp
- Container name
- Success/failure status
- Detail message

### Settings

The Settings page is grouped into **four tabs**:

| Tab | Contents |
|-----|----------|
| **General** | Language, cron schedule, excluded containers, debug mode, session limits, Info (version, masked credentials), Backup / Restore |
| **Updates** | Auto self-update, update policy, minimum image age, healthcheck grace, stop timeout, and the per-container **Update Windows** (HH:MM ranges + weekdays) |
| **Cleanup** | Auto cleanup, grace hours, backup retention, local-only-images backup, **Maintenance** (one-shot Image Cleanup / Self-Update, both with a confirmation dialog) and maintenance mode |
| **Notifications** | Disk warning threshold + auto-cleanup-on-warning, quiet hours, weekly report, monitoring switches and interval |

The notification **channels** are not here — they have their own
**Connections** page (Telegram, both Discord routes, e-mail, ntfy, Gotify,
Matrix, Apprise, generic webhook), each with its own test button.

Hover a `?` icon next to any setting label for an inline explanation. Save feedback appears as a brief toast at the top-right.

All settings **persist across restarts** (saved to `settings.json` in the [data directory](configuration.md#where-the-data-lives)).

Almost everything is editable here — 76 settings persist, which is why this
page does not try to list them. The rule is easier than the list:

| | |
|---|---|
| **Editable in the Web UI** | Everything marked ⚙ in [configuration.md](configuration.md) — language, schedule, exclusions, the whole update and cleanup behaviour, quiet hours, monitoring, the weekly report, session limits, and every notification channel on the Connections page. `WEB_PASSWORD` included: set it here and it is stored hashed. |
| **Environment only** | `BOT_TOKEN` and `CHAT_ID` (shown masked), `WEB_PORT`, `WEB_FRAME_ANCESTORS`, `DATA_DIR`, `DOCKER_HOSTS`, `API_TOKENS`, `TZ` — the things that decide how the process starts or who may reach it at all. |

A setting given in the environment wins over the stored one and the field is
shown disabled, so the page never claims to have saved something the
environment then overrides.

The **Update Windows** section (Updates tab) lets you pick a container, set a `HH:MM`–`HH:MM` range, and tick which weekdays the window applies to. Containers without an entry update without restriction.

The **Maintenance** section (Cleanup tab) provides one-click buttons for **Image Cleanup** and **Self-Update** — same actions as Telegram `/cleanup` and `/selfupdate`, available headlessly. The Self-Update button is `/selfupdate`, Telegram on or off: it queues behind running container updates, takes an image a rollback left out, ignores `MIN_IMAGE_AGE_DAYS` and does not go back to an older version by itself. Without Telegram its answers go to the channels that are on and to the container log. Self-Update is also in the header toolbar on every page; both do the same thing. With several hosts managed, Image Cleanup runs on all of them like `/cleanup`; its confirmation names them first, and the page then shows what each host freed (reload while it is still running).

## Machine-readable endpoints

Two read-only endpoints, guarded by `API_TOKENS` (see
[security.md](security.md)):

- `GET /metrics` — Prometheus text format. Reports containers watched,
  updates pending, one gauge per host, and one per container that has an
  update — so an alert can name the thing that needs attention rather than
  only a count.
- `GET /api/status` — the same numbers as JSON.

Both read what the status page reads. Neither triggers a check: an endpoint
that did would let anyone with a scrape interval drive the update loop.

## On a phone

Below 700px the container table is replaced by one card per container —
same data, laid out to fit a screen you hold in one hand, with the actions
sized for a finger. Above that width the table returns. Both are built from
the same values, so they cannot disagree about a container's state.

## Security

- Password protection via Basic Auth (`WEB_PASSWORD`)
- After five failed sign-ins from one address — the login form and Basic Auth count together — sign-in from there pauses for a minute. Tries during the pause don't count, and it ends on its own: after it the count starts again, and the next pause from the same address is twice as long, up to 15 minutes, until an hour passes without a failure. A session that is already signed in keeps working. Behind a reverse proxy every visitor shares the proxy's address, so the pause applies to all of them at once
- Changing the password or the username in Settings asks for the current password. Two ways change the sign-in without it, both from a signed-in browser: the "use the environment value" button for a password or a username saved in the UI over `WEB_PASSWORD` or `WEB_USERNAME` (it switches to the environment's), and the setup wizard while it is not finished
- On a new instance, every change through the Web UI asks for the setup code from the container's log until a password is set or "no password" is ticked, and neither chat bot accepts `/restore` until then. Saving anything else in the meantime (a language, `/debug` or `/lang` in a chat) doesn't end that and doesn't lock the Web UI
- A password set here is hashed with **scrypt** before it is stored; one supplied as `WEB_PASSWORD` stays plain text, because an environment variable is
- Sensitive values (Bot Token, Chat ID) are masked in the UI, and so are the webhooks and a password or token inside a channel address (ntfy, Gotify, Apprise): an empty webhook field keeps the saved one, its box removes it, and an address sent back with the mask in it keeps its credential
- The backup export leaves out passwords, tokens and webhook addresses, and so does `/backup` in Telegram and Discord; restoring such a file keeps the ones already set. The export with them needs a ticked box and, with a password set, the current password. Restoring a backup never changes the Web UI password or username while one is set
- Every answer carries headers that keep the pages out of other sites' frames and let them load scripts, styles and images only from the Web UI itself. That also means the Web UI can't be shown inside another page, such as an iframe widget on a dashboard, unless you name that page in `WEB_FRAME_ANCESTORS` ([configuration.md](configuration.md))
- Whatever changes something — checking for updates, signing out, finishing the setup — is a POST, refused when its Origin or Referer names another host than the address it is sent to; opening such an address directly changes nothing. A script that started a check with `GET /api/check` needs a `POST` with an `Origin` header matching the address it calls
- For HTTPS, use a reverse proxy — see [Security](security.md)

Forgot the password? A password saved in the Web UI beats `WEB_PASSWORD`, so `WEB_PASSWORD` alone doesn't get you back in. Stop the container, take the `web_password` line out of `settings.json` in the data directory, set `WEB_PASSWORD` and start the container again: that password signs in. A username saved in the UI beats `WEB_USERNAME` the same way; take `web_username` out with it if you need to. Without `WEB_PASSWORD` the Web UI stays locked after that, and says so.
