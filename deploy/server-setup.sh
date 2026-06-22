#!/usr/bin/env bash
# Run ON the server (as root) after migrate.sh has rsynced the project to
# /home/ballast/ballast. Idempotent - safe to re-run.
set -euo pipefail

echo "== Ballast server setup =="

id -u ballast >/dev/null 2>&1 || useradd -m -s /bin/bash ballast

apt-get update -q
apt-get install -y -q python3 python3-venv >/dev/null

cd /home/ballast/ballast
rm -rf .venv
python3 -m venv .venv
.venv/bin/pip install -q anthropic
mkdir -p data
chown -R ballast:ballast /home/ballast/ballast

cp deploy/ballast.service /etc/systemd/system/ballast.service
systemctl daemon-reload
systemctl enable ballast >/dev/null
systemctl restart ballast
sleep 3
systemctl --no-pager -l status ballast | head -8

echo
echo "== health check =="
curl -s http://127.0.0.1:8787/healthz && echo "  <- ballast is alive"
echo "Done. Dashboard reachable via: ssh -L 8787:localhost:8787 <user>@<host>"
