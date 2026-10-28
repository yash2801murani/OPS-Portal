"""
Bulk-imports servers from a CSV file (columns: name, ip_address) into the
Arya FinGroup-Ops Portal database, using one shared username/password
for all of them.

Usage (from the project folder, with venv active):
    python bulk_import_hosts.py hosts_to_import.csv

Safe to re-run: existing servers with the same name+IP are skipped, not duplicated.
"""

import sys
import csv

from app import app
from models import db, Server

DEFAULT_USERNAME = "tradesupport"
DEFAULT_PASSWORD = "C@pture$321"


def main(csv_path):
    added, skipped = 0, 0
    with app.app_context():
        fernet_key = app.config["FERNET_KEY"]
        with open(csv_path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                name = row["name"].strip()
                ip = row["ip_address"].strip()
                if not name or not ip:
                    continue

                existing = Server.query.filter_by(name=name, ip_address=ip).first()
                if existing:
                    skipped += 1
                    continue

                server = Server(
                    name=name,
                    ip_address=ip,
                    login_username=DEFAULT_USERNAME,
                    environment="Production",
                    notes="Bulk imported from Zabbix export",
                    created_by="bulk_import_script",
                )
                server.set_password(DEFAULT_PASSWORD, fernet_key)
                db.session.add(server)
                added += 1

        db.session.commit()

    print(f"Done. Added: {added}, skipped (already existed): {skipped}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python bulk_import_hosts.py <path-to-csv>")
        sys.exit(1)
    main(sys.argv[1])
