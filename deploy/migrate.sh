#!/usr/bin/env bash
# Run on your dev machine to ship code to the server and (re)start the service.
# Target is read from deploy/deploy.env (or the environment / arg 1):
#   BALLAST_DEPLOY_HOST  - server ip or hostname (required)
#   BALLAST_DEPLOY_USER  - ssh user (default: root)
# The data/ directory is NEVER synced - the server's database is the live one.
set -euo pipefail

SRC="$(cd "$(dirname "$0")/.." && pwd)"
[ -f "$SRC/deploy/deploy.env" ] && . "$SRC/deploy/deploy.env"

HOST="${1:-${BALLAST_DEPLOY_HOST:-}}"
USER="${BALLAST_DEPLOY_USER:-root}"
: "${HOST:?set BALLAST_DEPLOY_HOST in deploy/deploy.env (or pass the host as arg 1)}"
TARGET="$USER@$HOST"

ssh-keyscan -H "$HOST" >> ~/.ssh/known_hosts 2>/dev/null || true

echo "== preparing server (rsync/python) =="
ssh "$TARGET" "command -v rsync >/dev/null || (apt-get update -q && apt-get install -y -q rsync)"
ssh "$TARGET" "mkdir -p /home/ballast/ballast/data"

echo "== syncing project to $TARGET =="
# excludes are root-anchored (leading /) so src/ballast/data is NOT excluded
rsync -az --delete \
  --exclude '/.venv' --exclude '/data' --exclude '/.git' \
  "$SRC/" "$TARGET:/home/ballast/ballast/"

echo "== running server setup =="
ssh "$TARGET" "bash /home/ballast/ballast/deploy/server-setup.sh"

echo
echo "view dashboard:  ssh -N -L 8787:localhost:8787 $TARGET   then open http://localhost:8787"
