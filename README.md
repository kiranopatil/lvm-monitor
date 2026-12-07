# LVM Watch

A small, dependency-free monitor for LVM volumes. It detects LVM volume groups,
logical volumes, thin pools and snapshots on the local machine **and** on
remote hosts over SSH, then alerts when disk usage crosses a threshold.

![LVM Watch dashboard with demo data](docs/dashboard.png)

It is not just a `df` wrapper: it understands the difference between a
filesystem that is 92% full, a thin pool whose data space is nearly exhausted,
a snapshot consuming too much copy-on-write space, and a partial LV with a
missing physical volume.

```
$ lvmon detect
nas (admin@192.168.1.20) - Debian GNU/Linux 13 (trixie)
  2 VG(s), 2 PV(s), 4 LV(s)
  VG vg0: 640.0 GiB, 80.0 GiB free (87.5% allocated)
  PV /dev/sda2 -> vg0: 640.0 GiB
  VOLUME       TYPE       SIZE       MOUNT        USED   STATUS
  vg0/root     lv         32.0 GiB   /            41.6%  ok
  vg0/data     lv         900.0 GiB  /srv/data    91.2%  critical
  vg1/media    thin       2.0 TiB    /srv/media   84.3%  warning
  vg1/pool     thin-pool  3.0 TiB    -            47.5%  ok
```

## Features

- **LVM aware** - detects PVs, VGs, LVs, thin pools, thin volumes, snapshots,
  mirrors and RAID LVs using `lvs`/`vgs`/`pvs` JSON reports.
- **Local + fleet** - checks the machine it runs on and any number of SSH
  hosts, in parallel.
- **Correct alert targets** - filesystem usage, thin-pool data/metadata usage,
  snapshot copy-on-write usage, partial LVs and missing volumes.
- **Alert lifecycle** - sends one alert when a condition appears, reminders
  while it persists, and a recovery notice when it clears. No repeated spam on
  every check.
- **Channels** - email (SMTP), generic JSON webhook, Slack, Discord and ntfy.
- **CLI + dashboard** - `detect`, `check`, `status`, `serve` (a small web UI),
  and Nagios-style exit codes for scripts.
- **Single file state** - JSON state plus a rotating log, bounded history and a
  cross-process lock. No database.
- **Bounded concurrency** - parallel SSH collection, parallel notification
  delivery, retries/timeouts, gzip and paginated dashboard APIs.
- **No pip dependencies** - Python 3.11+ standard library only.

## Requirements

- Python 3.11 or newer (`tomllib` is used).
- LVM2 tools (`lvs`, `vgs`, `pvs`) where you want LVM detection. A host without
  LVM is reported as such and is not treated as an error.
- For remote hosts: SSH key authentication (`BatchMode=yes`) and a user allowed
  to read LVM metadata. Add `sudo` to the inventory line if needed.
- `findmnt` and `df` from util-linux/coreutils (present on Debian/Ubuntu).

## Quick start

```bash
cd lvm-monitor
./bin/lvmon init                 # creates config.toml and hosts.txt
$EDITOR hosts.txt                # add SSH targets
$EDITOR config.toml              # thresholds, email, webhook
./bin/lvmon detect               # see what was detected
./bin/lvmon check                # evaluate and alert
./bin/lvmon serve                # http://127.0.0.1:8787
```

`init` writes a config with local-only monitoring and all alert channels
disabled, so the first check is safe.

To explore the dashboard without LVM or remote hosts:

```bash
./bin/lvmon serve --demo
```

## Inventory

`hosts.txt` has one host per line:

```
<name> <ssh-target> [sudo]
```

```
local local
nas   admin@192.168.1.20
db    admin@db.example.lan sudo
pi    admin@192.168.1.10:2222
```

- `local` targets the machine running `lvmon` (also accepted: `localhost`).
- A non-standard port can be appended as `:2222`.
- `sudo` runs the LVM commands via `sudo -n` on that host.
- Blank lines and `#` comments are ignored.
- Targets are validated and passed to `ssh` as a single argument, never
  interpolated into a shell.

## Configuration

The full annotated file is `lvmon/config.example.toml`. The important keys:

| Key | Default | Meaning |
| --- | --- | --- |
| `monitor.warning_percent` | `80` | Filesystem warning threshold |
| `monitor.critical_percent` | `90` | Filesystem critical threshold |
| `monitor.thin_pool_warning_percent` | `80` | Thin pool data/metadata warning |
| `monitor.thin_pool_critical_percent` | `90` | Thin pool data/metadata critical |
| `monitor.snapshot_warning_percent` | `80` | Snapshot COW warning |
| `monitor.snapshot_critical_percent` | `90` | Snapshot COW critical |
| `monitor.renotify_minutes` | `360` | Reminder interval for active alerts |
| `monitor.alert_on_missing` | `true` | Alert when a known LV disappears |
| `monitor.include_local` | `true` | Add the local machine automatically |
| `monitor.include_non_lvm` | `false` | Also monitor non-LVM mounted filesystems |
| `monitor.inventory` | `hosts.txt` | Inventory path, relative to the config |
| `monitor.state_file` | `state.json` | Saved state and alert history |
| `monitor.log_file` | `lvmon.log` | Rotating log file |
| `monitor.parallel` | `8` | Concurrent SSH collections |
| `monitor.command_timeout` | `30` | Per-host collector timeout (seconds) |
| `monitor.connect_timeout` | `10` | SSH connect timeout (seconds) |
| `monitor.history_size` | `200` | Maximum alert events kept in state |
| `monitor.lock_timeout` | `10` | Seconds to wait for the state lock |
| `monitor.notify_workers` | `4` | Parallel email/webhook deliveries |
| `ssh.multiplex` | `false` | Reuse SSH connections with ControlMaster |
| `ssh.control_persist` | `60` | SSH multiplex idle lifetime (seconds) |
| `web.refresh_seconds` | `30` | Browser refresh interval |
| `web.min_check_interval` | `10` | Minimum seconds between manual checks (`0` disables) |

Per-volume overrides are supported with either `vg/lv` or `host/vg/lv` keys:

```toml
[overrides."vg0/root"]
warning_percent = 75
critical_percent = 85

[overrides."nas/vg1/pool"]
warning_percent = 70
critical_percent = 80
```

### Performance and concurrency

The check pipeline is designed for small fleets without adding a database:

- A cross-process `flock` on `state.json.lock` covers the whole read, collect,
  evaluate, notify and save cycle. A timer, the dashboard scheduler and a
  manual check cannot overwrite each other. `lock_timeout = 0` fails fast.
- SSH collection uses a bounded thread pool (`monitor.parallel`); email and
  webhooks use a separate bounded pool (`monitor.notify_workers`).
- Webhooks and SMTP have short timeouts plus optional exponential-backoff
  retries (`retries`, `retry_backoff`).
- Alert history is capped at `monitor.history_size`, and the dashboard API
  paginates it so large states are not sent on every refresh.
- The dashboard reads `index.html` once at startup, caches the parsed state
  until the file changes, and gzips JSON/HTML responses when the client
  accepts it.
- Manual checks run in a background worker; the HTTP request returns `202`
  immediately and the UI polls `/api/check`.
- `state.metrics` records collection, evaluation, notification and save
  timings for each check; per-host durations are in each report.

Deliberately deferred for now: splitting state into multiple files/SQLite and
building dashboard indexes. With history capped at `history_size` and payloads
paginated, those add migration and consistency cost without a measurable win
on typical homelab fleets. The collector still gathers LVM and mount data in a
single SSH round trip to avoid extra connection latency.

### Email

```toml
[email]
enabled = true
host = "smtp.example.com"
port = 587
starttls = true
from = "lvmon@example.com"
to = ["admin@example.com"]
username = "lvmon@example.com"
password_env = "LVMON_SMTP_PASSWORD"
timeout = 15
retries = 1
retry_backoff = 1.0
```

Prefer `password_env` over putting a password in the file. The config is
created with mode `0600`. Delivery retries use exponential backoff and short
timeouts so a slow SMTP server cannot stall the whole check.

### Webhook

```toml
[webhook]
enabled = true
url = "https://ntfy.sh/my-lvm-topic"
format = "ntfy"          # generic | slack | discord | ntfy
timeout = 10
retries = 2
retry_backoff = 0.5
```

A generic payload looks like:

```json
{
  "app": "lvmon",
  "type": "alert",
  "severity": "critical",
  "host": "nas",
  "volume": "vg0/data",
  "percent": 92.4,
  "title": "[CRITICAL] nas vg0/data 92.4%",
  "summary": "filesystem 92.4% used ...",
  "message": "Host:      nas\n...",
  "timestamp": "2026-12-07T14:00:00Z"
}
```

Extra headers can be set under `[webhook.headers]`, e.g. an authorization
token. `format = "slack"` sends `{"text": ...}`, `discord` sends
`{"content": ...}`, and `ntfy` posts plain text with `Title` and `Priority`
headers.

Test the configured channels at any time:

```bash
./bin/lvmon test-alert
```

## What triggers an alert

| Condition | Severity |
| --- | --- |
| Filesystem usage >= warning/critical percent | warning / critical |
| Thin pool data >= threshold | warning / critical |
| Thin pool metadata >= threshold | warning / critical |
| Snapshot COW space >= threshold | warning / critical |
| LV attribute marks it partial (missing PV) | critical |
| Host unreachable / SSH failure | critical |
| Previously seen LV no longer detected | warning |
| Condition clears | recovery event |
| Inactive LV | note only (not an alert) |

Thin pool usage is evaluated even when no filesystem is mounted on the pool,
which is essential for thin-provisioned storage. Snapshot COW usage is checked
separately from the snapshot's own filesystem.

Alerts are de-duplicated per host/volume/severity. A condition that stays
active sends a reminder only after `renotify_minutes`. A severity change sends
a new alert immediately, and returning to normal sends a recovery.

## Dashboard

`lvmon serve` starts a small web dashboard on `127.0.0.1:8787` by default.
It shows host health, every detected volume with a usage bar, thin-pool
data/metadata, missing volumes, and the alert history.

- `GET /api/state?limit=N&offset=N` - current state plus thresholds
- `GET /api/history?limit=N&offset=N` - paginated alert history (`offset`
  counts back from the newest event)
- `POST /api/check` - start a check in the background (`202`); returns `409`
  if one is already running and `429` when the manual-check rate limit is hit
- `GET /api/check` - status of the current/last check
- `GET /api/health` - liveness probe

The page auto-refreshes every `web.refresh_seconds` (default 30) independently
of the collection interval. The dashboard has no authentication, so keep the
default localhost binding or put it behind an SSH tunnel / reverse proxy. To
bind elsewhere:

```bash
./bin/lvmon serve --host 0.0.0.0 --port 8787
```

### Accessing from another device

By default the dashboard only listens on `127.0.0.1`. To open it from another
computer or phone on the same network, set this in `config.toml` and restart
the service:

```toml
[web]
host = "0.0.0.0"
port = 8787
```

Then browse to `http://<server-lan-ip>:8787` (for example
`http://192.168.0.8:8787`). If it still does not load, allow the port in the
host firewall:

```bash
sudo ufw allow 8787/tcp
```

Anyone who can reach that port can view the dashboard and trigger a check, so
only do this on a trusted LAN. If the network is untrusted, keep the localhost
binding and forward the port over SSH from the client instead:

```bash
ssh -N -L 8787:127.0.0.1:8787 admin@192.168.0.8
# then open http://127.0.0.1:8787 on the client
```

For user-level systemd units to keep running after you log out, enable
lingering once:

```bash
loginctl enable-linger "$USER"
```

Set `web.interval = 300` in the config to run checks inside the dashboard
process instead of relying on the systemd timer.

## systemd

```bash
./install.sh               # user units, enables timer + dashboard
sudo ./install.sh --system # system-wide units
./install.sh --no-enable   # install but do not enable
```

The timer runs `lvmon check --quiet` every 15 minutes. The service runs the
dashboard. Check status with:

```bash
systemctl --user status lvmon-check.timer
systemctl --user status lvmon-web.service
journalctl --user -u lvmon-check.service -n 50
```

For a headless user session, enable lingering so the timer runs after logout:

```bash
loginctl enable-linger "$USER"
```

Adjust the schedule in `deploy/lvmon-check.timer` (`OnUnitActiveSec=15min`).

Without systemd, cron works too:

```cron
*/15 * * * * cd /home/admin/lvm-monitor && ./bin/lvmon check --quiet
```

## CLI reference

```
lvmon init [--force]           create config.toml and hosts.txt
lvmon detect [--hosts a,b] [--json]
lvmon check  [--hosts a,b] [--no-notify] [--quiet] [--json]
lvmon status [--json] [--limit N]
lvmon serve  [--host H] [--port P] [--demo] [--interval SEC] [--check-on-start]
lvmon test-alert
```

Exit codes for `check`:

- `0` - all monitored volumes OK
- `1` - at least one warning
- `2` - critical condition, unreachable host, or configuration error
- `3` - another check is already running (the state lock was busy)

`check --json` prints hosts, volumes, events, metrics and the summary, and is
suitable for a cron/automation job. Logging always goes to stderr, so stdout
stays machine-readable.

## How remote collection works

Each host receives one POSIX shell script over SSH stdin. The script runs
`lvs`, `vgs`, `pvs`, `findmnt`, `df` and `cat /etc/os-release`, separating
their output with markers. This means:

- one SSH round trip per host per check;
- optional `ssh.multiplex` reuses connections between frequent checks;
- no agent to install on remote machines;
- warnings printed by LVM do not corrupt the JSON parsing;
- older LVM versions fall back from JSON reports to separator output.

If LVM is not installed, the host is reported as "LVM tools not installed" and
the check does not fail. Unreachable hosts and permission errors do fail the
check so they are visible.

## Security notes

- The dashboard binds to `127.0.0.1` by default and has no login. Do not expose
  it directly to the internet.
- State and config files are written with mode `0600`.
- The SMTP password should come from an environment variable
  (`password_env`), not the config file.
- Inventory targets allow only letters, digits, `. _ @ : [ ] -` and cannot
  start with `-`; the target is never passed through a local shell.
- SSH uses `BatchMode=yes` and `StrictHostKeyChecking=accept-new`; adjust
  `ssh.extra_options` for a custom identity file or known-hosts policy.

## Development

```bash
python3 -m unittest discover -s tests -v   # 38 unit tests
python3 -m compileall lvmon
./bin/lvmon serve --demo                   # dashboard with synthetic data
```

Layout:

```
lvmon/
  cli.py        command line entry points
  config.py     TOML config + inventory parsing
  collect.py    local/SSH LVM + filesystem collection
  evaluate.py   thresholds and severity
  state.py      state, de-duplication, recovery, missing LVs
  notify.py     SMTP + webhook delivery
  web.py        HTTP dashboard server
  demo.py       synthetic dashboard data
  web/index.html
deploy/         systemd unit templates
tests/
```

## Troubleshooting

**`lvs: not found`** - LVM2 is not installed on that host. The host is still
reachable; install `lvm2` if you expected LVs there.

**`permission denied running lvs`** - run as root, add `sudo` to the inventory
line, or grant the user read access to LVM metadata (for example the `disk`
group on some distributions).

**No volumes appear, but LVM exists** - run `lvmon detect` on that host. Check
that the LVs are not hidden internal volumes, and that the mount source matches
the LV device (the collector handles `/dev/mapper`, `/dev/vg/lv`, escaped
hyphens and `dm-*` kernel names).

**A host times out** - increase `monitor.command_timeout` or
`monitor.connect_timeout`, and test `ssh -o BatchMode=yes user@host lvs`.

**State file is corrupt** - `lvmon` moves it to `state.json.corrupt-<epoch>`
and starts fresh. Alert bookkeeping restarts, so expect one initial alert per
active condition.

**Alerts are too noisy** - raise thresholds, increase `renotify_minutes`, or
use per-volume overrides for busy filesystems. A resolved condition always
sends one recovery notice.
