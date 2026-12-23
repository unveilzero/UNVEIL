"""Copy the SQLite database to /backups and check the copy.

update.sh and update_windows.bat run this file in the new image, before the new
version of the app starts. It reads the database file only. It must not import
the app: that would change the database before the copy exists.
"""
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone

from sqlalchemy.engine import make_url

url = make_url(os.environ["DATABASE_URL"])
source = url.database or ""
if url.get_backend_name() != "sqlite" or source in ("", ":memory:") or source.startswith("file:"):
    sys.exit("DATABASE_URL does not name a SQLite file. This script cannot copy that database.")
if not os.path.exists(source):
    accounts = os.path.join(os.environ.get("ODYSSEUS_DATA_DIR", "data"), "auth.json")
    if os.path.lexists(accounts):
        sys.exit(
            f"The account file {accounts} exists, but the database {source} is missing. "
            "Put the database back or correct DATABASE_URL, then run the update again.")
    print("There is no database yet, so there is nothing to back up.")
    sys.exit()
os.umask(0o077)
owner = os.stat("/backups")
name = f"app-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.db"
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
    os.replace(part, os.path.join("/backups", name))
print(f"Database backup: backups/{name}")
