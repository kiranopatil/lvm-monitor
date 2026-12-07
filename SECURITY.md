# Security policy

## Reporting a vulnerability

Please report security issues privately to the repository owner rather than
opening a public issue. Include:

- a description of the issue and its impact,
- steps to reproduce,
- the `lvmon --version` output and Python version,
- any relevant configuration with secrets removed.

You can expect an acknowledgement as soon as practical. This is a small
homelab-oriented project without a formal SLA.

## Security model

LVM Watch runs with the privileges of the user who starts it and can read LVM
metadata. It does not run a privileged daemon.

- **Dashboard** - binds to `127.0.0.1` by default and has no authentication.
  Setting `web.host = "0.0.0.0"` exposes volume names, mount points, usage and
  alert history to anyone who can reach the port, and lets them trigger a
  check. Only do that on a trusted network, or use an SSH tunnel/reverse proxy
  with authentication.
- **SSH** - uses `BatchMode=yes` and `StrictHostKeyChecking=accept-new`. The
  inventory target is validated and passed as a single argument; it is never
  interpolated into a local shell command.
- **Secrets** - keep the SMTP password in `password_env` (for example
  `LVMON_SMTP_PASSWORD`). Do not commit `config.toml`, `hosts.txt` or runtime
  state/log files. The generated config is mode `0600`.
- **Remote collector** - sends a fixed POSIX shell script over SSH stdin. It
  runs `lvs`, `vgs`, `pvs`, `findmnt`, `lsblk` and `df`, optionally via
  `sudo -n`. Do not grant more sudo rights than those commands require.

## Supported versions

Security fixes are applied to the latest commit on `main`.
