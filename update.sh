#!/usr/bin/env bash
# Update a cloud-hosted UNVEIL to the latest code and restart it.
#   bash update.sh
# It copies the database to backups/ before the new version starts.
set -euo pipefail
cd "$(dirname "$0")"
if [ "${1:-}" != "--pulled" ]; then
  git pull --ff-only
  # Carry on with the version of this script that was just pulled.
  exec bash "$0" --pulled
fi
. deploy/cloud/lib.sh
if [ ! -f "$ENV_FILE" ]; then
  echo "$ENV_FILE not found. Run deploy/cloud/setup.sh first." >&2
  exit 1
fi
# The app and the command room share a secret. Make one the first time.
if ! grep -Eq '^UNVEIL_ROOM_TOKEN=.{32,}' "$ENV_FILE"; then
  token="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  printf '\n# Shared secret between the app and the command room.\nUNVEIL_ROOM_TOKEN=%s\n' "$token" >> "$ENV_FILE"
  echo "Created the command room secret."
fi
compose build

mkdir -p backups
chmod 700 backups
if ! compose run --rm --no-deps -T -v "$PWD/backups:/backups:z" --entrypoint python \
  odysseus docker/backup_database.py; then
  echo "The database backup failed. The update stops here. The running app was not changed." >&2
  exit 1
fi

start_and_wait
echo "UNVEIL is updated and the app answers."
