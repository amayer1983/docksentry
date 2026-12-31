# Notification Channels

Docksentry sends notifications over eight channels: **Telegram** and the
**Discord bot** (both interactive), plus **Discord webhooks**, **e-mail**,
**ntfy**, **Gotify**, **Matrix**, **Apprise** and **generic webhooks**
(notify-only). Every enabled channel gets every notification, in parallel —
there is no per-channel filter yet.

![Discord Notifications](https://raw.githubusercontent.com/amayer1983/docksentry/main/docs/images/discord.png)

## Channel Comparison

| Channel | Updates Available | Update Results | Interactive Commands |
|---------|:-:|:-:|:-:|
| **Telegram** | with buttons | detailed | full control |
| **Discord bot** | rich embeds | rich embeds | 35 slash commands |
| **Discord webhook** | rich embeds | rich embeds | — |
| **E-mail (SMTP)** | text | text | — |
| **ntfy** | text | text | — |
| **Gotify** | text | text | — |
| **Matrix** | text | text | — |
| **Apprise** | text | text | — |
| **Webhook** | JSON | JSON | — |

## Startup Notification

When Docksentry starts, it sends a startup message to all configured channels. This is useful to detect server reboots or container restarts.

## Quiet Hours

Set `QUIET_HOURS_START` and `QUIET_HOURS_END` (both `HH:MM`) to silence **auto-notifications** during a window — for example overnight:

```yaml
environment:
  - QUIET_HOURS_START=22:00
  - QUIET_HOURS_END=07:00
```

What's affected:

- **Suppressed during the window:** scheduled update notifications, auto-update results, cleanup results, disk warnings — across Telegram, Discord, and generic webhook
- **Always sent (regardless of the clock):** replies to manual commands you trigger yourself (`/status`, `/check`, Web UI button clicks). You're actively asking, you get an answer.

Notes:

- The window can wrap midnight — `22:00`–`07:00` works as expected
- Drops are silent — Docksentry doesn't queue and replay them later. The user explicitly opted into "leave me alone during these hours"
- Both empty = feature off

## When the network is down

A notification that fails on a network error is not lost. It is held and
tried again on the next scheduler pass — within 30 seconds of the
connection coming back. The same goes for an answer that means "later"
rather than "no": a rate limit, a gateway error, a greylisting mail server.

| | Alert | Updates available | Update result | Weekly report |
|---|---|---|---|---|
| Telegram | held | held | held | held |
| Discord webhook | held | held | held | held |
| Discord bot | held | held | held | held |
| Generic webhook | held | held | held | held |
| E-mail | held | held | held | held |
| ntfy | held | held | held | held |
| Gotify | held | held | held | held |
| Apprise | held | held | held | held |
| Matrix | held | held | held | held |

"Alert" is every plain-text message: a container that died, a disk warning,
a host that went away, a rollback, a restart notice. "Update result" is one
card per container on eight of the channels; Telegram gets one message per
batch instead, and that message is the one held there.

What is not held:

- **A refusal.** A rejected token, a wrong address, a mail server that says
  no: the same answer would come back in 30 seconds, so it is logged and
  dropped.
- **Telegram's running status message.** While a batch runs, Telegram shows
  one message that is edited as each container finishes. It is a snapshot
  and gets one attempt; the message that closes the batch is held.
- **A test message** from the settings page. A test asks about now, so it
  leaves nothing behind to arrive later.

Three limits keep the queue from becoming a second problem. Nothing is
delivered more than 15 minutes late, because a crash alert arriving two hours
on reads as something happening now. At most 20 messages are held at once,
and when it overflows the oldest goes first — it is the one closest to being
a lie anyway. Nothing is written to disk, so a restart clears the queue.

A late message says so, above whatever it was going to say:

```
⏳ Delayed 12m — could not be delivered when this fired. It happened at 15:35:03.
```

On Discord the line stands above the embed. In a generic webhook event it is
one more field, `delayed`, next to the fields the event always has; an event
that was not late has no such field.

This is not quiet hours. A quiet-hours drop is a decision you made and stays
dropped; only delivery failures are replayed.

## Disk Space Warning

`DISK_WARN_PERCENT` (default `85`, range `1..100`) — when the data directory's filesystem usage exceeds this percentage, Docksentry sends a warning across all configured channels. Rate-limited to **one notification per 23-hour window** to prevent log floods.

```yaml
environment:
  - DISK_WARN_PERCENT=85
  - DISK_WARN_AUTO_CLEANUP=false   # set true to also trigger image cleanup
```

When `DISK_WARN_AUTO_CLEANUP=true`, crossing the threshold also runs `docker image prune` (using the configured `CLEANUP_GRACE_HOURS` and `CLEANUP_BACKUP_LOCAL_ONLY` settings). The cleanup result is sent as a follow-up notification.

> **Note:** the warning is based on the filesystem hosting the [data directory](configuration.md#where-the-data-lives). In typical setups this shares the same disk as `/var/lib/docker`. If you're running with a separate Docker storage driver mount, the percentage may not reflect Docker's actual disk usage.

## Discord

Add a webhook URL to receive notifications as rich embeds in a Discord channel:

1. In Discord: **Server Settings** -> **Integrations** -> **Webhooks** -> **New Webhook**
2. Copy the webhook URL
3. Add to your container:

```yaml
environment:
  - DISCORD_WEBHOOK=https://discord.com/api/webhooks/123456/abcdef...
```

You can also configure or change the Discord webhook URL via the Web UI settings page.

A webhook only pushes notifications one way. If you also want to *drive*
Docksentry from Discord — slash commands, and a channel the bot posts into
itself — that's the bot, and [docs/discord-bot.md](discord-bot.md) walks the
whole setup with screenshots.

### Discord Notifications Include

- **Update available** — blue embed with container list, image sizes, and creation dates
- **Update successful** — green embed with container name and details
- **Update failed** — red embed with error details
- **Startup message** — notification when the bot starts

## ntfy

Set `NTFY_URL` (a full topic URL) or `NTFY_SERVER` + `NTFY_TOPIC`.

For a protected topic — a self-hosted ntfy with `auth-default-access: deny`,
or a reserved topic on ntfy.sh:

```yaml
environment:
  - NTFY_TOKEN=tk_...            # an ntfy access token
  # or
  - NTFY_USER=me
  - NTFY_PASSWORD=...
```

Titles containing emoji or umlauts are encoded properly. If you use a
`BOT_LABEL` like `🖥 pve1` — which the README suggests — versions before
1.69.0 dropped every ntfy notification silently; upgrade if that sounds
familiar.

## Generic Webhook

For integration with Ntfy, Gotify, Home Assistant, or any service that accepts JSON POST requests:

```yaml
environment:
  - WEBHOOK_URL=https://your-service/webhook
```

### Payload Format

```json
{
  "event": "updates_available",
  "source": "docksentry",
  "bot_label": "nas",
  "count": 2,
  "containers": [
    {
      "name": "nginx",
      "image": "nginx:latest",
      "size": "141 MB",
      "created": "2026-03-15",
      "compose": false,
      "old_version": "1.27.3",
      "new_version": "1.27.4",
      "source_url": "https://github.com/nginx/nginx/releases"
    }
  ]
}
```

`bot_label` appears only when `BOT_LABEL` is set, and `old_version` /
`new_version` / `source_url` are empty strings when the image carries no
such label.

### Event Types

| Event | Description |
|-------|-------------|
| `updates_available` | New updates found during check |
| `update_result` | Single container update completed (success or failure) |
| `weekly_report` | The weekly summary, with its stats and the rendered text |
| `message` | General text message (startup, etc.) |
