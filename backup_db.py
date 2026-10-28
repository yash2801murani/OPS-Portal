"""
Backs up the Portal's databases to a network share.

Takes a safe, consistent snapshot of both SQLite databases (using SQLite's own
online backup API, so it's safe to run while the app is live and actively being
written to - no corruption risk from copying a half-written file) plus the
Fernet encryption key, and writes them into a timestamped folder on the
network share. Also prunes old backups beyond the retention count.

Run manually:
    venv\\Scripts\\python.exe backup_db.py        (Windows)
    venv/bin/python backup_db.py                  (Linux)

Set up as a weekly scheduled job - Windows Task Scheduler or a Linux systemd
timer (see docs/WINDOWS-SERVER-STARTUP-GUIDE.md / docs/LINUX-SERVER-STARTUP-GUIDE.md).
This is a standalone script - it does not import or touch the running Flask app.

BACKUP_ROOT defaults to the original Windows network share, but can be
overridden per-environment via the BACKUP_ROOT environment variable (e.g. a
local path or an NFS/CIFS mount point on Linux) without editing this file.
"""

import os
import shutil
import sqlite3
import sys
from datetime import datetime

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
INSTANCE_DIR = os.path.join(BASE_DIR, "instance")

BACKUP_ROOT = os.environ.get("BACKUP_ROOT", r"\\172.16.4.15\common\ops-portal-db-backup")
RETENTION_COUNT = 30  # keep this many most-recent backups, delete older ones
                      # (runs weekly - see Task Scheduler setup - so 30 is ~7 months)

SQLITE_FILES = ["arya_devops.db", "deploy_console_users.db"]
PLAIN_COPY_FILES = ["secret.key"]  # not a live-written DB, a plain copy is fine


def _backup_sqlite_file(src_path, dest_path):
    """Uses SQLite's own backup API rather than a plain file copy, so a
    backup taken while the app is mid-write still comes out consistent."""
    src_conn = sqlite3.connect(src_path)
    dest_conn = sqlite3.connect(dest_path)
    try:
        with dest_conn:
            src_conn.backup(dest_conn)
    finally:
        dest_conn.close()
        src_conn.close()


def _prune_old_backups(backup_root, keep):
    entries = [
        d for d in os.listdir(backup_root)
        if os.path.isdir(os.path.join(backup_root, d))
    ]
    entries.sort(reverse=True)  # timestamp-named folders sort newest-first
    for old in entries[keep:]:
        old_path = os.path.join(backup_root, old)
        try:
            shutil.rmtree(old_path)
            print(f"Pruned old backup: {old}")
        except OSError as e:
            print(f"Could not prune {old}: {e}")


def main():
    if not os.path.isdir(INSTANCE_DIR):
        print(f"ERROR: instance folder not found at {INSTANCE_DIR}")
        sys.exit(1)

    try:
        os.makedirs(BACKUP_ROOT, exist_ok=True)
    except OSError as e:
        print(f"ERROR: could not reach/create backup destination {BACKUP_ROOT}: {e}")
        sys.exit(1)

    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    dest_dir = os.path.join(BACKUP_ROOT, stamp)
    os.makedirs(dest_dir, exist_ok=True)

    ok = True
    for filename in SQLITE_FILES:
        src = os.path.join(INSTANCE_DIR, filename)
        if not os.path.exists(src):
            print(f"Skipping {filename} - not found locally")
            continue
        try:
            _backup_sqlite_file(src, os.path.join(dest_dir, filename))
            print(f"Backed up {filename}")
        except sqlite3.Error as e:
            print(f"ERROR backing up {filename}: {e}")
            ok = False

    for filename in PLAIN_COPY_FILES:
        src = os.path.join(INSTANCE_DIR, filename)
        if not os.path.exists(src):
            print(f"Skipping {filename} - not found locally")
            continue
        try:
            shutil.copy2(src, os.path.join(dest_dir, filename))
            print(f"Copied {filename}")
        except OSError as e:
            print(f"ERROR copying {filename}: {e}")
            ok = False

    _prune_old_backups(BACKUP_ROOT, RETENTION_COUNT)

    if ok:
        print(f"Backup complete: {dest_dir}")
    else:
        print(f"Backup completed with errors: {dest_dir}")
        sys.exit(1)


if __name__ == "__main__":
    main()
