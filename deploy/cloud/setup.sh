#!/usr/bin/env bash
# One-step setup for UNVEIL on a fresh cloud server.
#
#   git clone https://github.com/unveilzero/UNVEIL.git && cd UNVEIL
#   bash deploy/cloud/setup.sh
#
# Asks for the domain, writes deploy/cloud/.env (readable only by you) with a
# new audit key, asks for the first admin password and starts everything.
set -euo pipefail

cd "$(dirname "$0")/../.."
. deploy/cloud/lib.sh

if [ -e "$ENV_FILE" ]; then
  echo "$ENV_FILE already exists. To start with the existing settings, run:"
  echo "  bash update.sh"
  exit 1
fi
if [ -z "${UNVEIL_SETUP_DRY_RUN:-}" ]; then
  command -v docker >/dev/null 2>&1 || { echo "Docker is not installed on this server."; exit 1; }
  docker compose version >/dev/null 2>&1 || { echo "Docker Compose is not available (need 'docker compose')."; exit 1; }
fi
command -v openssl >/dev/null 2>&1 || { echo "openssl is not installed on this server."; exit 1; }

DOMAIN="${UNVEIL_DOMAIN:-}"
if [ -z "$DOMAIN" ]; then
  read -r -p "Address people will open (for example app.unveilresearch.com): " DOMAIN
fi
DOMAIN="$(printf '%s' "$DOMAIN" | tr '[:upper:]' '[:lower:]' | sed -e 's#^https\?://##' -e 's#/.*$##')"
if ! printf '%s' "$DOMAIN" | grep -Eq '^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$'; then
  echo "That does not look like a domain name: $DOMAIN"
  exit 1
fi

AUDIT_KEY="$(openssl rand -hex 32)"
ROOM_TOKEN="$(openssl rand -hex 32)"

umask 077
# Without an admin account there is nothing to keep: setup can then run again.
trap 'rm -f "$ENV_FILE"' EXIT
cat > "$ENV_FILE" <<ENV
UNVEIL_DOMAIN=$DOMAIN
UNVEIL_AUDIT_KEY=$AUDIT_KEY
UNVEIL_ROOM_TOKEN=$ROOM_TOKEN
ENV
chmod 600 "$ENV_FILE"

echo
echo "Settings written to $ENV_FILE"
if [ -n "${UNVEIL_SETUP_DRY_RUN:-}" ]; then
  trap - EXIT
  echo "This was a dry run. Nothing was started."
  exit 0
fi

echo "Building UNVEIL. The first build takes several minutes. Then you choose the admin password."
compose build
# The container asks for the account on this terminal and stores only a hash
# of the password. The password is in no file and in no container setting.
if ! compose run --rm --no-deps odysseus true; then
  echo "There is no admin account. Nothing was started. Run setup.sh again." >&2
  exit 1
fi
trap - EXIT

cat <<KEY

Write this down now. It is not shown again.
  Audit key:            $AUDIT_KEY

Keep a copy of the audit key somewhere other than this server.

KEY
start_and_wait
cat <<DONE
UNVEIL answers on this server. Open:  https://$DOMAIN
The address must already point at this server, or the HTTPS certificate cannot be issued.
DONE
