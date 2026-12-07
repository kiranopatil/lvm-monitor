#!/usr/bin/env bash
# Install LVM Watch systemd units and a launcher.
#
#   ./install.sh            # user units (~/.config/systemd/user)
#   sudo ./install.sh --system   # system units (/etc/systemd/system)
#
set -euo pipefail

DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SCOPE="user"
ENABLE=1

usage() {
  cat <<'EOF'
Usage: ./install.sh [--user|--system] [--no-enable]

  --user        Install user-level systemd units (default)
  --system      Install system-wide units (requires root)
  --no-enable   Install units but do not enable/start them
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user) SCOPE="user" ;;
    --system) SCOPE="system" ;;
    --no-enable) ENABLE=0 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage; exit 1 ;;
  esac
  shift
done

PYTHON_BIN="${PYTHON:-$(command -v python3 || true)}"
if [[ -z "$PYTHON_BIN" ]]; then
  echo "python3 is required" >&2
  exit 1
fi
if ! "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "Python 3.11 or newer is required (found $("$PYTHON_BIN" --version 2>&1))" >&2
  exit 1
fi

export PYTHONPATH="$DIR${PYTHONPATH:+:$PYTHONPATH}"

if [[ ! -f "$DIR/config.toml" ]]; then
  "$PYTHON_BIN" -m lvmon --config "$DIR/config.toml" init
fi
chmod 600 "$DIR/config.toml" 2>/dev/null || true
chmod +x "$DIR/bin/lvmon"

render() {
  sed -e "s|@DIR@|$DIR|g" \
      -e "s|@PYTHON@|$PYTHON_BIN|g" \
      -e "s|@USER@|$TARGET_USER|g" \
      "$1"
}

if [[ "$SCOPE" == "user" ]]; then
  TARGET_USER="$USER"
  UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  BIN_DIR="$HOME/.local/bin"
else
  if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "--system requires root (try: sudo ./install.sh --system)" >&2
    exit 1
  fi
  TARGET_USER="${SUDO_USER:-root}"
  UNIT_DIR="/etc/systemd/system"
  BIN_DIR="/usr/local/bin"
fi

install -d "$UNIT_DIR" "$BIN_DIR"
if [[ "$SCOPE" == "system" && "$TARGET_USER" != "root" ]]; then
  chown "$TARGET_USER":"$TARGET_USER" "$DIR/config.toml" "$DIR/hosts.txt" 2>/dev/null || true
  chown "$TARGET_USER":"$TARGET_USER" "$DIR/state.json" "$DIR/lvmon.log" 2>/dev/null || true
fi
render "$DIR/deploy/lvmon-check.service" > "$UNIT_DIR/lvmon-check.service"
render "$DIR/deploy/lvmon-check.timer" > "$UNIT_DIR/lvmon-check.timer"
render "$DIR/deploy/lvmon-web.service" > "$UNIT_DIR/lvmon-web.service"

if [[ "$SCOPE" == "user" ]]; then
  sed -i -e '/^User=/d' -e '/^Group=/d' "$UNIT_DIR/lvmon-check.service" "$UNIT_DIR/lvmon-web.service"
fi
chmod 644 "$UNIT_DIR"/lvmon-*.service "$UNIT_DIR"/lvmon-check.timer
ln -sfn "$DIR/bin/lvmon" "$BIN_DIR/lvmon"

echo "Installed units in $UNIT_DIR"
echo "Launcher: $BIN_DIR/lvmon"
if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
  echo "Note: add $BIN_DIR to PATH to call 'lvmon' directly."
fi

if [[ "$ENABLE" -eq 1 ]]; then
  if [[ "$SCOPE" == "user" ]]; then
    if systemctl --user daemon-reload 2>/dev/null; then
      systemctl --user enable --now lvmon-check.timer lvmon-web.service
      echo "Enabled lvmon-check.timer and lvmon-web.service (user scope)."
      echo "Dashboard: http://127.0.0.1:8787 (LAN IP too if web.host = 0.0.0.0)"
      echo "If this is a headless SSH session, run: loginctl enable-linger $USER"
    else
      echo "systemd user manager is not available; units installed but not enabled." >&2
      exit 1
    fi
  else
    systemctl daemon-reload
    systemctl enable --now lvmon-check.timer lvmon-web.service
    echo "Enabled lvmon-check.timer and lvmon-web.service (system scope)."
    echo "Dashboard: http://127.0.0.1:8787 (LAN IP too if web.host = 0.0.0.0)"
  fi
else
  echo "Units installed but not enabled (--no-enable)."
fi
