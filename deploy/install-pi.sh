#!/bin/bash
# Install Blackout as a systemd service on Raspberry Pi OS.
# Safe to run again: packages, groups and the unit converge to the same state.
#   ./deploy/install-pi.sh               install or update, then health-check
#   ./deploy/install-pi.sh --print-unit  print the unit file and exit

set -euo pipefail

project_dir="$(cd "$(dirname "$0")/.." && pwd)"
service_user="$(id -un)"
service_group="$(id -gn)"
port="${BLACKOUT_PORT:-8765}"
unit_path=/etc/systemd/system/blackout.service

render_unit() {
  cat <<EOF
[Unit]
Description=Blackout building game
Wants=network-online.target
After=network-online.target sound.target
# Never stop retrying; RestartSec already spaces the attempts.
StartLimitIntervalSec=0

[Service]
Type=simple
User=$service_user
Group=$service_group
SupplementaryGroups=audio dialout
WorkingDirectory=$project_dir
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=BLACKOUT_HOST=0.0.0.0
Environment=BLACKOUT_PORT=$port
ExecStart=/usr/bin/python3 "$project_dir/blackout_game.py"
Restart=always
RestartSec=3
# SIGTERM makes the game post a blank frame before exiting.
TimeoutStopSec=10
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full
ProtectHome=read-only

[Install]
WantedBy=multi-user.target
EOF
}

if [[ "${1:-}" == "--print-unit" ]]; then
  render_unit
  exit 0
fi

if [[ "$(id -u)" -eq 0 ]]; then
  echo "Run this as the regular user that should own the service, not as root or with sudo." >&2
  exit 1
fi

sudo apt-get update
sudo apt-get install -y python3 alsa-utils avahi-daemon curl

if ! /usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
  echo "Blackout needs Python 3.9 or newer at /usr/bin/python3." >&2
  exit 1
fi

sudo usermod -aG audio,dialout "$service_user"

new_unit="$(mktemp)"
trap 'rm -f "$new_unit"' EXIT
render_unit >"$new_unit"
if ! sudo cmp -s "$new_unit" "$unit_path"; then
  sudo install -m 0644 "$new_unit" "$unit_path"
  sudo systemctl daemon-reload
  echo "Installed $unit_path"
fi

sudo systemctl enable --now avahi-daemon blackout.service
# Pick up code changes from a git pull on every run.
sudo systemctl restart blackout.service

echo "Waiting for the game server health check..."
if ! curl --silent --show-error --fail --retry 10 --retry-delay 1 --retry-connrefused \
    "http://127.0.0.1:$port/api/health" >/dev/null; then
  echo "Blackout did not become healthy. Inspect: journalctl -u blackout -n 50" >&2
  exit 1
fi

pi_address="$(hostname -I | awk '{print $1}')"
echo
echo "Blackout is installed and running."
echo "Phone remote: http://blackout.local:$port/controller"
if [[ -n "$pi_address" ]]; then
  echo "IP fallback:  http://$pi_address:$port/controller"
fi
echo "Status: sudo systemctl status blackout"
echo "Logs:   journalctl -u blackout -f"
