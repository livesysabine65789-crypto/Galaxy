#!/usr/bin/env bash
# Starts the backend in TEST MODE inside GitHub Codespaces. Nothing is emailed.
set -euo pipefail
cd "$(dirname "$0")/backend"
data="$HOME/.autopilot"          # outside the repository, so secrets are never committed
mkdir -p "$data" && chmod 700 "$data"
pip install -q -r requirements.txt
[ -f "$data/secret" ] || python -c "import secrets;print(secrets.token_hex(32))" > "$data/secret"
[ -f "$data/password" ] || python -c "import secrets;print(secrets.token_hex(8))" > "$data/password"
export AUTOPILOT_MODE=test
export AUTOPILOT_SECRET="$(cat "$data/secret")"
export AUTOPILOT_DB_PATH="$data/autopilot.db"
export DEMO_PASSWORD="$(cat "$data/password")"
url="http://localhost:8080"
if [ -n "${CODESPACE_NAME:-}" ]; then
  url="https://${CODESPACE_NAME}-8080.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN}"
fi
export AUTOPILOT_PUBLIC_URL="$url"
[ -f "$data/autopilot.db" ] || python -m autopilot seed-demo

if [ -n "${CODESPACE_NAME:-}" ]; then
  # The port can only be made public once the server is listening.
  ( for _ in $(seq 1 30); do
      sleep 2
      gh codespace ports visibility 8080:public -c "$CODESPACE_NAME" >/dev/null 2>&1 && { echo "Port 8080 is now public."; exit 0; }
    done
    echo "Could not make the port public. Open the PORTS tab, long-press 8080, choose Port Visibility > Public." ) &
fi

cat <<INFO

  Type these into the app:
    Server:   $url
    Email:    demo@autopilot-demo.test
    Password: $DEMO_PASSWORD

  Keep this page open. Press Ctrl+C to stop.

INFO
exec python -m autopilot dev
