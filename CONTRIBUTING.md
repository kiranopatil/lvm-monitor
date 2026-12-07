# Contributing

Thanks for taking a look at LVM Watch. The project is intentionally small and
dependency-free: Python 3.11+ standard library only.

## Development setup

```bash
git clone https://github.com/kiranopatil/lvm-monitor.git
cd lvm-monitor
./bin/lvmon init
./bin/lvmon serve --demo
```

No virtualenv or `pip install` step is required. The `bin/lvmon` wrapper sets
`PYTHONPATH` to the checkout and runs `python3 -m lvmon`.

## Tests

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q lvmon
```

The test suite uses fixtures for LVM JSON reports, `findmnt`, `df` and
`lsblk`, so it runs on machines without LVM installed. If you change parsing,
add a fixture that covers the new format or fallback.

## Manual checks

```bash
./bin/lvmon detect
./bin/lvmon check --no-notify
./bin/lvmon serve --demo
```

To exercise the collector against fake LVM tools, put executable `lvs`, `vgs`
and `pvs` scripts on `PATH` that print the JSON reports you want to test.

## Style

- Keep the standard library only.
- Keep command output machine-readable on stdout and logs on stderr.
- Add tests for parsing, threshold evaluation or state transitions.
- Update `README.md` when behaviour or configuration changes.
- The dashboard must stay responsive and must not interpolate untrusted data
  with `innerHTML`; use `textContent` or DOM nodes.

## Pull requests

Please include:

1. What changed and why.
2. How it was tested (commands or new tests).
3. Any configuration or migration notes.

## Security

Do not commit `config.toml`, `hosts.txt`, `state.json`, `lvmon.log`, SSH keys,
SMTP passwords or webhook URLs. These are covered by `.gitignore`; keep it that
way. Report security issues as described in [SECURITY.md](SECURITY.md).
