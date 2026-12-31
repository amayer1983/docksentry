# Container Monitoring

Updating containers is only half of it. The other half is noticing when one
dies — and being told something you can act on rather than "it restarted".

Monitoring is on by default (`MONITOR=false` turns it off) and watches
**every managed host**, not just the local one. A remote host that stops
answering is not asked on every pass: like every read, the monitor leaves
it alone for a minute, doubling with each failure up to 15 minutes, and
the wait starts from the beginning once the host answers again.

## What raises an alert

| Event | When |
|---|---|
| **unhealthy** | a healthcheck flips healthy → unhealthy and is *still* unhealthy on the next pass (or for [`HEALTH_ALERT_DELAY`](#waiting-before-the-unhealthy-alert) minutes) |
| **recovered** | it goes back to healthy |
| **exited** | a container stops on its own with a non-zero exit code |
| **crash_restart** | its restart policy brought it back — `RestartCount` went up |
| **oom** | the kernel's OOM killer took it |

A healthy → unhealthy flip does not alert on its own. It becomes *pending*
and only fires if the container is still unhealthy on the next sweep, which
is what keeps a container that wobbles for ten seconds during startup from
paging you. Each `(container, event)` pair is then quiet for 30 minutes — and longer if it
keeps happening: the wait doubles per repeat, up to six hours. A container in a
restart loop tells you once, then less and less often, instead of every half
hour all night.

## Waiting before the unhealthy alert

Some containers are unhealthy for a minute or two every time — a stack
behind a VPN that has just reconnected, say. `HEALTH_ALERT_DELAY`
(minutes, 0–1440, also in the Web UI next to the check interval, no
restart needed) says: only tell me if it lasts.

With a value above 0 a container has to be unhealthy at every pass for
that many minutes, counted from the first pass that saw it, before the one
alert goes out. If it recovers earlier you hear nothing, neither the alert
nor a recovery. The default `0` alerts at the next pass. Crash, exit and
OOM alerts are never delayed.

The count starts again after a pause for updates, after maintenance mode
and after monitoring was switched off: what nobody looked at does not
count as unbroken. The same goes for a container that was paused or
stopped for a moment while the count ran; it starts again when the
container is found running and still unhealthy. That has a price: where
updates on a host come more often than the wait, each one starts the
count again and the alert can be postponed without end. A restart of Docksentry forgets it altogether,
and a container that is already unhealthy when monitoring starts is not
announced, with or without a delay. A remote host that does not answer for
a while is different: the time goes on counting from the first pass that saw
the container unhealthy.

A clean exit — code 0 — says nothing. That is a container finishing its
job, not dying.

**Your own `docker stop` usually is not that case.** Measured on
17.10.2026, four shapes, Docker 29.5.3:

| the container | `docker stop` gives |
|---|---|
| `alpine sleep 300` — no signal handler, the ordinary shape | **137** after the 10 s grace |
| a shell that traps SIGTERM and exits 0 | 0, immediately |
| a shell that ignores SIGTERM | **137** after the grace |
| started with `--init` | **143**, immediately |

PID 1 has no default signal disposition, so a process that installs no
handler simply ignores SIGTERM and Docker kills it when the grace runs
out. Most images are that shape. So stopping a container by hand *does*
normally produce an alert, and only a container that shuts itself down
properly is silent.

An earlier version of this page said the opposite, on the strength of
one measurement taken against a container that did have a handler.

## What an alert tells you

```
🔁 unifi crashed (exit 137) and was restarted by its restart policy at 16:14:47 (restart #1).
Host memory (used/total): 14.8/15.6 GB · Swap 3.9/4.0 GB
Host load (1 min / cores): 6.41 / 4
unifi itself, in the check right after: 214MiB · 4%
Not an OOM kill — the exit code came from something else.
Top memory when it died: some-new-app 9.1GiB · unifi 2.2GiB
Top CPU when it died: some-new-app 198%
Last logs:
…
```

**The log lines end at the death.** The alert is built after the restart, so the tail is cut at the time the container died (`logs --until`, from `State.FinishedAt`) and shows what led up to it, not the new start-up. Where that cannot be done, the label says the lines may be from after the restart.

**Two moments, and the alert says which is which.** The top lists come from
the runtime's event stream, so they are the instant of death, while the
culprit still held the memory. The line about the container itself is read
in the sweep *after* that — it is already booting again by then, which is
why its numbers can look small. Where the event stream wasn't there to see
it, the lists say `in the check right after` too, and then everything in the
block is the same later moment.

The OOM line is only there when the event stream saw the death. A bare "not
an OOM kill" that actually meant "nobody looked" would send you hunting in
the wrong direction.

**The exit code is real.** `docker inspect` cannot supply it for a
crash-restart — the policy has the container running again by the time
anything looks, and a running container reports `ExitCode: 0`. It comes
from the runtime's live event stream instead.

**The resource lines name the culprit, not just the victim.** A container
squeezed out by a neighbour frequently dies *without* the kernel flagging
an OOM, so these are attached to every death rather than only to OOM kills.

The host lines come first on purpose — memory, then load. `docker stats`
only sees containers, so an image pull or a backup job burning the processor
shows up in the load line and nowhere else. A list of top consumers on its own
invites you to blame whoever is at the top — and if there were eight
gigabytes free, that is just your biggest container minding its own
business.

**The CPU line is always there, even when the answer is "nobody".** Below
50 % of one core there is no list to print, and it says so —
`Top CPU when it died: nothing was above 50% of one core.` It used to drop
the line instead, which made a quiet host look like a failed measurement.
The line exists because CPU starvation kills in a way that looks exactly like
running out of memory. Measured: the same container, the same shutdown
handler, the same `docker stop -t 5` —

```
--cpus=1.0    → exit 0, clean
--cpus=0.005  → exit 137, OOMKilled false
```

Starved of CPU it could not answer SIGTERM inside its grace period, so
Docker escalated to SIGKILL. Exit 137 with no OOM flag: indistinguishable
from a kernel OOM kill unless something tells you who was holding the CPU.

## Taken at the moment of death

The monitor polls every `MONITOR_INTERVAL` seconds (60 by default). If the
resource snapshot were taken then, it could be a full minute stale — by
which time the container that ate the memory may have released it, been
restarted, or be the one you killed in a panic.

So Docksentry also watches the runtime's live event stream. The `die` event
arrives essentially instantly, and the snapshot is taken there: measured at
**0.08 seconds** after the death rather than at the next sweep.

```yaml
environment:
  - MONITOR_EVENTS=false     # turn the watcher off; polling still works
```

The watcher never sends anything itself. Alerting stays with the poller,
which owns the debounce, the cooldown and the event log — the watcher only
records evidence the poller picks up. If it cannot start, Docksentry falls
back to polling exactly as before.

One measured difference worth knowing if you run Podman: rootless Podman
reported **no OOM event at all** for a container the kernel killed at its
own 20 MB ceiling, and `OOMKilled` was false in `inspect` too — the same
death Docker reported as an OOM twice over. That is why the resource
snapshot hangs off every death rather than off the OOM flag.

## Where events go

Everything is written to a persistent log, so "what happened last night?"
is answerable without scrollback:

- Web UI → the **History** page, which carries the events alongside the update history
- Telegram / Discord → `/events`

Alerts respect quiet hours and maintenance mode.

## While updates run

Containers bounce legitimately during an update, so monitoring pauses on
the host that is being updated. With several hosts the others are watched
as usual. The scheduled run holds every host while it updates containers,
and so do a cleanup while it removes images and a self-update; monitoring
pauses everywhere then.

What dies during the scheduled run's updates is reported right after, once
the host is free again, also when a queued update follows the run at once.
What dies during an update you started yourself, or during a cleanup, may not be
announced: the monitor starts from a fresh picture afterwards.

## Host memory

The status page shows host memory beside host storage. It reads
`/proc/meminfo`, which inside a container still reports the *host's*
figures.

Shown for the local host only. That file describes the machine Docksentry
runs on, so printing it under a remote host's name would be a plain lie —
remote monitors leave the line out rather than show a number from the wrong
machine.

## When Docksentry itself keeps crashing

After a start that finds no recorded stop (killed, out of memory, power
gone), Docksentry says that the previous run ended without a clean
shutdown. In a crash loop that would be a message per restart, so it is
limited: twice as usual, on the third such start within an hour once more as
"this keeps happening", then nothing until Docksentry has been stopped
cleanly once. The container log has the line every time.

## Who watches Docksentry

When Docksentry itself stops, its alerts stop with it. Give it the push URL
of an uptime monitor (healthchecks.io, Uptime Kuma, Better Stack, …), in the
Web UI under Settings → Notifications → Monitoring or as `HEARTBEAT_URL`, and
the scheduler's loop pings it every `HEARTBEAT_INTERVAL` seconds (60 by
default); the monitor raises the alarm when the pings stop. Off unless set.

A ping means "the scheduler's loop is alive". The pings go on while a
scheduled update pass runs, with one exception: once a single pass has been
running for more than two hours, they stop until it ends, so that a hung pass
shows. A pass that really needs longer than that reads as "down" at the
monitor until it is done. See
[configuration](configuration.md#monitoring--events).
