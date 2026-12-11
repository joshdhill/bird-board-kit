#!/usr/bin/env bash
# Bird board setup for Linux / Raspberry Pi. Run it from this folder:
#     bash setup-linux.sh
# - checks Python 3
# - installs a systemd service so the board server starts at boot
# - if github-publish.txt exists, refreshes the public copy every 15 minutes
# Safe to run again (it updates the service). Needs sudo for the service.
set -euo pipefail
KIT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER_NAME="$(id -un)"
PY="$(command -v python3 || true)"
if ! command -v sudo >/dev/null 2>&1; then
  echo "This needs sudo (to install the start-at-boot service)." >&2
  exit 1
fi
if [ -z "$PY" ]; then
  echo "Python 3 was not found. Install it:  sudo apt install python3" >&2
  exit 1
fi
echo "Python found: $("$PY" --version)"

if grep -Eq '^\s*latitude\s*=\s*$' "$KIT/settings.ini"; then
  echo "Tip: put your latitude and longitude in settings.ini to turn on the weather corner."
fi

sudo tee /etc/systemd/system/bird-board.service >/dev/null <<UNIT
[Unit]
Description=Bird board (shows the birds BirdNET-Go heard today)
After=network-online.target
Wants=network-online.target

[Service]
User=$USER_NAME
WorkingDirectory=$KIT
ExecStart="$PY" "$KIT/serve_board.py"
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT

if [ -f "$KIT/github-publish.txt" ]; then
  sudo tee /etc/systemd/system/bird-board-publish.service >/dev/null <<UNIT
[Unit]
Description=Bird board public copy on GitHub
[Service]
Type=oneshot
User=$USER_NAME
WorkingDirectory=$KIT
ExecStart="$PY" "$KIT/publish_to_github.py"
UNIT
  sudo tee /etc/systemd/system/bird-board-publish.timer >/dev/null <<UNIT
[Unit]
Description=Refresh the bird board's public copy every 15 minutes
[Timer]
OnBootSec=2min
OnUnitActiveSec=15min
[Install]
WantedBy=timers.target
UNIT
fi

sudo systemctl daemon-reload
sudo systemctl enable --now bird-board.service
sudo systemctl restart bird-board.service
if [ -f "$KIT/github-publish.txt" ]; then
  sudo systemctl enable --now bird-board-publish.timer
  echo "The public copy on GitHub will refresh every 15 minutes."
fi

PORT="$(grep -E '^\s*port\s*=\s*[0-9]+' "$KIT/settings.ini" | head -1 | sed -E 's/[^0-9]*([0-9]+).*/\1/')"
PORT="${PORT:-8099}"
for i in $(seq 1 25); do
  if "$PY" - "$PORT" <<'PYCHK' 2>/dev/null; then break; fi
import sys, urllib.request
urllib.request.urlopen("http://localhost:%s/api/listen" % sys.argv[1], timeout=2)
PYCHK
  sleep 1
done
echo
echo "The board is running. On this computer:  http://localhost:$PORT/"
[ -f "$KIT/board-address.txt" ] && cat "$KIT/board-address.txt"
echo
echo "Logs:   journalctl -u bird-board -f"
echo "Stop:   sudo systemctl stop bird-board      Remove: sudo systemctl disable --now bird-board"
