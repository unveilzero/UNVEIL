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

# The program reads the database file only. It must not import the app: that
# would change the database before the copy exists.
mkdir -p backups
chmod 700 backups
if ! compose run --rm --no-deps -T -v "$PWD/backups:/backups:z" --entrypoint python odysseus \
  - "app-$(date -u +%Y%m%d-%H%M%S).db" <<'PY'
import os
import sqlite3
import sys
import tempfile
from contextlib import closing

from sqlalchemy.engine import make_url

url = make_url(os.environ["DATABASE_URL"])
source = url.database or ""
if url.get_backend_name() != "sqlite" or source in ("", ":memory:") or source.startswith("file:"):
    sys.exit("DATABASE_URL does not name a SQLite file. This script cannot copy that database.")
if not os.path.exists(source):
    print("There is no database yet, so there is nothing to back up.")
    sys.exit()
os.umask(0o077)
owner = os.stat("/backups")
# Only a complete and checked copy gets its name in backups/.
with tempfile.TemporaryDirectory(dir="/backups") as folder:
    part = os.path.join(folder, "part.db")
    try:
        with closing(sqlite3.connect(source)) as original, closing(sqlite3.connect(part)) as copy:
            original.backup(copy)
            answer = copy.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.Error as error:
        answer = error
    if answer != "ok":
        sys.exit(f"The database was not copied: {answer}")
    os.chown(part, owner.st_uid, owner.st_gid)
    os.replace(part, os.path.join("/backups", sys.argv[1]))
print(f"Database backup: backups/{sys.argv[1]}")
PY
then
  echo "The database backup failed. The update stops here. The running app was not changed." >&2
  exit 1
fi

start_and_wait
echo "UNVEIL is updated and the app answers."
