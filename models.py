from datetime import datetime
from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from cryptography.fernet import Fernet

db = SQLAlchemy()

COMPONENTS = ["AdminUI", "TraderUI", "Gateway", "Backend"]
ROLES = ["admin", "devops", "dev", "viewer"]
REQUEST_STATUSES = ["pending", "accepted", "rejected", "done", "cancelled"]

TRADER_SERVERS = [
    "IFSC-1", "IFSC-2", "IFSC-3",
    "Sensex-1", "Sensex-2", "Sensex-3", "Sensex-4",
    "MCX-1", "MCX-2", "MCXTEST",
    "NSE-BSE-TEST",
]

EXCHANGES = ["NSE", "BSE", "MCX"]

# Static reference data for the Inventory > Server Config & Mapping page:
# per production trading server, the IP/hostname and (where known) install
# path of each of the 4 COMPONENTS. This is operator-supplied reference
# data (not derived from Server Inventory or any live check) - it's shown
# as-is, including a couple of entries where the Gateway/Admin UI IP
# genuinely differs from that server's Trader UI IP (Sensex-3, IFSC-3) per
# how it was handed over, rather than assumed to be a typo and "corrected".
SERVER_CONFIG_MAPPING_SEED = [
    {
        "name": "SENSEX 1",
        "components": [
            {"role": "TraderUI", "ip": "172.16.250.55", "hostname": "ADMINAQ1", "path": r"D:\AQ\CLIENT"},
            {"role": "Gateway", "ip": "172.16.250.55", "hostname": None, "path": r"D:\ARYAQUANT\GETWAY\AQ-1\gw_1.0.0.11\BIN_GW\Release"},
            {"role": "AdminUI", "ip": "172.16.250.55", "hostname": None, "path": r"D:\ARYAQUANT\ADMIN\AQ-1\Bin_Admin"},
            {"role": "Backend", "ip": "172.16.250.116", "hostname": None, "path": None},
        ],
    },
    {
        "name": "IFSC 1",
        "components": [
            {"role": "TraderUI", "ip": "172.16.5.59", "hostname": None, "path": r"D:\AQ\CLIENT"},
            {"role": "Gateway", "ip": "172.16.5.58", "hostname": None, "path": None},
            {"role": "AdminUI", "ip": "172.16.5.58", "hostname": None, "path": r"D:\AQNFT3\ADMIN\Bin_Admin"},
            {"role": "Backend", "ip": "172.16.5.115", "hostname": None, "path": None},
        ],
    },
    {
        "name": "SENSEX 2",
        "components": [
            {"role": "TraderUI", "ip": "172.16.250.12", "hostname": None, "path": None},
            {"role": "Gateway", "ip": "172.16.250.12", "hostname": "ADMINAQ2", "path": None},
            {"role": "AdminUI", "ip": "172.16.250.12", "hostname": None, "path": r"D:\ARYAQUANT\ADMIN\AQ-2\Bin_Admin"},
            {"role": "Backend", "ip": "172.16.250.112", "hostname": None, "path": None},
        ],
    },
    {
        "name": "SENSEX 3",
        "components": [
            {"role": "TraderUI", "ip": "172.16.250.60", "hostname": None, "path": None},
            {"role": "Gateway", "ip": "172.16.250.12", "hostname": "ADMINAQ4", "path": None},
            {"role": "AdminUI", "ip": "172.16.250.12", "hostname": None, "path": r"D:\ARYAQUANT\ADMIN\AQ-4\Bin_Admin"},
            {"role": "Backend", "ip": "172.16.250.113", "hostname": None, "path": None},
        ],
    },
    {
        "name": "SENSEX 4",
        "components": [
            {"role": "TraderUI", "ip": "172.16.5.56", "hostname": None, "path": None},
            {"role": "Gateway", "ip": "172.16.5.56", "hostname": "ADMIN01", "path": None},
            {"role": "AdminUI", "ip": "172.16.5.56", "hostname": None, "path": r"F:\ARYAQUANT\ADMIN\PROD_RMS1\Bin_Admin"},
            {"role": "Backend", "ip": "172.16.5.47", "hostname": None, "path": None},
        ],
    },
    {
        "name": "IFSC 2",
        "components": [
            {"role": "TraderUI", "ip": "172.16.250.57", "hostname": None, "path": None},
            {"role": "Gateway", "ip": "172.16.250.57", "hostname": "ADMINAQ5", "path": None},
            {"role": "AdminUI", "ip": "172.16.250.57", "hostname": None, "path": r"D:\ARYAAQ5\ADMIN\RMSAQ5"},
            {"role": "Backend", "ip": "172.16.250.117", "hostname": None, "path": None},
        ],
    },
    {
        "name": "IFSC 3",
        "components": [
            {"role": "TraderUI", "ip": "172.16.5.58", "hostname": None, "path": None},
            {"role": "Gateway", "ip": "172.16.5.56", "hostname": "ADMIN02", "path": None},
            {"role": "AdminUI", "ip": "172.16.5.56", "hostname": None, "path": r"F:\ARYAQUANT\ADMIN\PROD_RMS2\Bin_Admin"},
            {"role": "Backend", "ip": "172.16.250.114", "hostname": None, "path": None},
        ],
    },
    {
        "name": "SENSEX 5",
        "components": [
            {"role": "TraderUI", "ip": "172.16.250.9", "hostname": None, "path": None},
            {"role": "Gateway", "ip": "172.16.250.9", "hostname": "ADMIN01", "path": None},
            {"role": "AdminUI", "ip": "172.16.250.9", "hostname": None, "path": r"D:\AQ\ADMIN\SENX05"},
            {"role": "Backend", "ip": "172.16.250.111", "hostname": None, "path": None},
        ],
    },
]

# NAS folder names (lowercase, as they actually exist under
# /mnt/nas/data/daily_logs/) for the servers whose daily log transfer we track.
LOG_TRANSFER_SERVERS = ["ifsc-1", "ifsc-2", "ifsc-3", "sensex-1", "sensex-2", "sensex-3", "sensex-4"]

# Exchange subfolders that should exist under each date folder in
# /mnt/nas/data/mkt_stats_data/<YYYYMMDD>/.
MKT_STATS_EXCHANGES = ["BSE", "CME", "IFSC", "MCX", "NSE"]

# Feed subfolders under /mnt/nas/data/capture/, each holding its own
# <YYYYMMDD> date folders (plus assorted non-date files/scripts to ignore).
CAPTURE_FEEDS = ["bse", "ifsc", "mcx", "nse", "quincy", "tt"]

# NAS folder names for the servers running config_backups_nas.sh (daily
# 15:45 cron, trading_platform + marketdata config backup) - same key
# convention as LOG_TRANSFER_SERVERS, but sensex-5 is included here since
# it also runs this cron.
CONFIG_BACKUP_SERVERS = ["ifsc-1", "ifsc-2", "ifsc-3", "sensex-1", "sensex-2", "sensex-3", "sensex-4", "sensex-5"]

# Source folders config_backups_nas.sh copies (relative to
# /home/tradesupport/workspace_new/, matching its own SOURCE_PATHS array) -
# checked individually so a day that "succeeded" overall but dropped one
# subfolder's files still shows up as a problem.
CONFIG_BACKUP_SUBPATHS = [
    "trading_platform/Bin/scripts",
    "trading_platform/Bin/config",
    "trading_platform/Bin/ConfigurationFile",
    "marketdata/Bin/Configuration",
    "marketdata/Bin/scripts",
    "prem/marketdata/Bin/Configuration",
    "prem/marketdata/Bin/scripts",
]

CONFIG_BACKUP_SUBPATH_LABELS = {
    "trading_platform/Bin/scripts": "TP scripts",
    "trading_platform/Bin/config": "TP config",
    "trading_platform/Bin/ConfigurationFile": "TP ConfigurationFile",
    "marketdata/Bin/Configuration": "MKT Configuration",
    "marketdata/Bin/scripts": "MKT scripts",
    "prem/marketdata/Bin/Configuration": "PREM MKT Configuration",
    "prem/marketdata/Bin/scripts": "PREM MKT scripts",
}


def config_backup_pretty_file_label(relpath):
    """'trading_platform/Bin/config/Configuration.json' -> 'TP config/Configuration.json' -
    just swaps the long subpath prefix for its short label, for display."""
    for sp in CONFIG_BACKUP_SUBPATHS:
        prefix = sp + "/"
        if relpath.startswith(prefix):
            return f"{CONFIG_BACKUP_SUBPATH_LABELS.get(sp, sp)}/{relpath[len(prefix):]}"
    return relpath

# Per-component extra fields collected on a deployment request.
COMPONENT_VERSION_FIELDS = ["AdminUI", "TraderUI", "Gateway"]  # version + comment
COMPONENT_BRANCH_FIELDS = ["Backend"]  # branch name, last commit user/time + comment


class User(db.Model, UserMixin):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="viewer")
    must_change_password = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_login_at = db.Column(db.DateTime)
    last_login_ip = db.Column(db.String(64))

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def is_admin(self):
        return self.role == "admin"

    @property
    def is_devops(self):
        return self.role == "devops"

    @property
    def is_dev(self):
        return self.role == "dev"


class Server(db.Model):
    __tablename__ = "servers"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    ip_address = db.Column(db.String(64), nullable=False)
    login_username = db.Column(db.String(120), nullable=False)
    encrypted_password = db.Column(db.LargeBinary, nullable=False)
    environment = db.Column(db.String(50))  # e.g. Production / UAT / Dev
    notes = db.Column(db.Text)
    created_by = db.Column(db.String(80))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def set_password(self, plain_password, fernet_key):
        f = Fernet(fernet_key)
        self.encrypted_password = f.encrypt(plain_password.encode())

    def get_password(self, fernet_key):
        f = Fernet(fernet_key)
        return f.decrypt(self.encrypted_password).decode()


# Component role order used throughout Server Config & Mapping (display
# order and the add/edit form) - independent of COMPONENTS' order above
# since this page follows how the mapping data was originally handed over.
SERVER_CONFIG_ROLES = ["TraderUI", "Gateway", "AdminUI", "Backend"]


class ServerConfigEntry(db.Model):
    """One row per (server, component role) on the Inventory > Server
    Config & Mapping page - IP/hostname/install path for a server's
    TraderUI, Gateway, AdminUI or Backend. Seeded once from
    SERVER_CONFIG_MAPPING_SEED (defined above); from then on this table is
    the source of truth, editable only by devops/admin."""
    __tablename__ = "server_config_entries"

    id = db.Column(db.Integer, primary_key=True)
    server_name = db.Column(db.String(50), nullable=False)
    role = db.Column(db.String(30), nullable=False)  # one of SERVER_CONFIG_ROLES
    ip_address = db.Column(db.String(64), nullable=False)
    hostname = db.Column(db.String(100))
    install_path = db.Column(db.String(255))
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    updated_by = db.Column(db.String(80))
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint("server_name", "role", name="uq_server_config_server_role"),
    )


class Deployment(db.Model):
    __tablename__ = "deployments"

    id = db.Column(db.Integer, primary_key=True)
    component = db.Column(db.String(50), nullable=False)  # AdminUI/TraderUI/Gateway/Backend
    server_id = db.Column(db.Integer, db.ForeignKey("servers.id"), nullable=True)
    deployment_date = db.Column(db.DateTime, nullable=False)
    branch_name = db.Column(db.String(120), nullable=False)
    version = db.Column(db.String(60), nullable=False)
    last_commit_username = db.Column(db.String(120), nullable=False)
    notes = db.Column(db.Text)
    created_by = db.Column(db.String(80))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    server = db.relationship("Server", backref="deployments")


# Association table for the many-to-many between a deployment request and
# the servers it targets (a dev can request the same deployment to several
# servers at once).
deployment_request_servers = db.Table(
    "deployment_request_servers",
    db.Column("request_id", db.Integer, db.ForeignKey("deployment_requests.id"), primary_key=True),
    db.Column("server_id", db.Integer, db.ForeignKey("servers.id"), primary_key=True),
)


class DeploymentRequest(db.Model):
    __tablename__ = "deployment_requests"

    id = db.Column(db.Integer, primary_key=True)
    deployment_date = db.Column(db.DateTime, nullable=False)
    notes = db.Column(db.Text)
    status = db.Column(db.String(20), nullable=False, default="pending")

    requested_by = db.Column(db.String(80), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    reviewed_by = db.Column(db.String(80))
    reviewed_at = db.Column(db.DateTime)
    reject_reason = db.Column(db.Text)

    cancelled_by = db.Column(db.String(80))
    cancelled_at = db.Column(db.DateTime)

    completed_at = db.Column(db.DateTime)

    servers = db.relationship("Server", secondary=deployment_request_servers, backref="deployment_requests")
    items = db.relationship(
        "DeploymentRequestItem", backref="request", cascade="all, delete-orphan", order_by="DeploymentRequestItem.id"
    )

    @property
    def component_names(self):
        return ", ".join(item.component for item in self.items)


class DeploymentRequestItem(db.Model):
    __tablename__ = "deployment_request_items"

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("deployment_requests.id"), nullable=False)
    component = db.Column(db.String(50), nullable=False)

    # AdminUI / TraderUI / Gateway
    version = db.Column(db.String(60))

    # Backend
    branch_name = db.Column(db.String(120))
    last_commit_username = db.Column(db.String(120))
    last_commit_time = db.Column(db.DateTime)

    # Available on every component type. The single config_file_name/config_content
    # columns below are kept only so any old data stays readable - new config
    # changes are stored as multiple ConfigChange rows via the relationship.
    has_config_change = db.Column(db.Boolean, nullable=False, default=False)
    config_file_name = db.Column(db.String(255))
    config_content = db.Column(db.Text)

    config_changes = db.relationship(
        "ConfigChange", backref="item", cascade="all, delete-orphan", order_by="ConfigChange.id"
    )

    comment = db.Column(db.Text, nullable=False)


class ConfigChange(db.Model):
    __tablename__ = "config_changes"

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey("deployment_request_items.id"), nullable=False)
    file_name = db.Column(db.String(255), nullable=False)
    content = db.Column(db.Text, nullable=False)


class Trader(db.Model):
    __tablename__ = "traders"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)  # e.g. "AQALL1 - 10" or a single trader code
    server = db.Column(db.String(50), nullable=False)  # one of TRADER_SERVERS
    notes = db.Column(db.Text)
    updated_by = db.Column(db.String(80))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ExchangeHoliday(db.Model):
    __tablename__ = "exchange_holidays"

    id = db.Column(db.Integer, primary_key=True)
    exchange = db.Column(db.String(20), nullable=False)  # one of EXCHANGES
    holiday_date = db.Column(db.Date, nullable=False)
    description = db.Column(db.String(255))
    created_by = db.Column(db.String(80))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class LogTransferCheck(db.Model):
    """One row per (server, calendar day): whether that day's mkt/oms log
    files actually showed up under /mnt/nas/data/daily_logs/<server>/ on the
    NAS. Built up daily going forward - there's no history before the NAS
    folders were created, so this isn't backfilled."""
    __tablename__ = "log_transfer_checks"

    id = db.Column(db.Integer, primary_key=True)
    server_key = db.Column(db.String(50), nullable=False)  # one of LOG_TRANSFER_SERVERS
    check_date = db.Column(db.Date, nullable=False)
    mkt_file_count = db.Column(db.Integer, nullable=False, default=0)
    oms_file_count = db.Column(db.Integer, nullable=False, default=0)
    status = db.Column(db.String(20), nullable=False, default="missing")  # ok / partial / missing
    checked_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint("server_key", "check_date", name="uq_log_transfer_server_date"),
    )


class MktStatsCheck(db.Model):
    """One row per (exchange, calendar day): whether that exchange's folder
    exists under /mnt/nas/data/mkt_stats_data/<YYYYMMDD>/<exchange>/, and
    which segment subfolders (fo, tt, etc.) it contains when it does."""
    __tablename__ = "mkt_stats_checks"

    id = db.Column(db.Integer, primary_key=True)
    check_date = db.Column(db.Date, nullable=False)
    exchange = db.Column(db.String(20), nullable=False)  # one of MKT_STATS_EXCHANGES
    present = db.Column(db.Boolean, nullable=False, default=False)
    segments = db.Column(db.String(255))  # comma-separated subfolder names, e.g. "fo,cm"
    checked_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint("check_date", "exchange", name="uq_mkt_stats_date_exchange"),
    )


class CaptureCheck(db.Model):
    """One row per (feed, calendar day): whether that day's capture folder
    exists under /mnt/nas/data/capture/<feed>/<YYYYMMDD>/, and how many
    files it contains."""
    __tablename__ = "capture_checks"

    id = db.Column(db.Integer, primary_key=True)
    feed_key = db.Column(db.String(20), nullable=False)  # one of CAPTURE_FEEDS
    check_date = db.Column(db.Date, nullable=False)
    present = db.Column(db.Boolean, nullable=False, default=False)
    file_count = db.Column(db.Integer, nullable=False, default=0)
    checked_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint("feed_key", "check_date", name="uq_capture_feed_date"),
    )


class ConfigBackupCheck(db.Model):
    """One row per (server, calendar day): the exact set of files
    config_backups_nas.sh's 15:45 cron produced under
    /mnt/nas/data/config_backups/<date>/<server>/, checked directly against
    the NAS rather than trusting the script's own log (which only reflects
    rsync's exit code, not whether a given file actually existed in the
    source at backup time). A day is "ok" only if every file present on the
    most recent earlier "ok" day for that server is still present today -
    any file that drops out (e.g. Configuration.json, but not hardcoded to
    just that one) marks the day "partial", listing exactly what's missing.
    The script's own cleanup step deletes backup folders older than ~2
    days, so a date is only ever checked once (see the recheck rule in the
    route) - once captured, that result is kept as permanent history even
    after the NAS folder itself is gone."""
    __tablename__ = "config_backup_checks"

    id = db.Column(db.Integer, primary_key=True)
    server_key = db.Column(db.String(50), nullable=False)  # one of CONFIG_BACKUP_SERVERS
    check_date = db.Column(db.Date, nullable=False)
    file_list = db.Column(db.Text)  # newline-separated "<subpath>/<relative file>" entries
    total_files = db.Column(db.Integer, nullable=False, default=0)
    missing_files = db.Column(db.Text)  # newline-separated entries present on the baseline day but not today
    status = db.Column(db.String(20), nullable=False, default="missing")  # ok / partial / missing
    checked_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint("server_key", "check_date", name="uq_config_backup_server_date"),
    )

    @property
    def file_set(self):
        return set(self.file_list.splitlines()) if self.file_list else set()

    @property
    def missing_file_set(self):
        return set(self.missing_files.splitlines()) if self.missing_files else set()

    @property
    def detail_text(self):
        if self.status == "missing":
            return "No backup found for this day"
        missing = sorted(self.missing_file_set)
        if missing:
            shown = [config_backup_pretty_file_label(p) for p in missing[:6]]
            label = "; ".join(shown)
            if len(missing) > 6:
                label += f"; +{len(missing) - 6} more"
            return f"{self.total_files} file(s) present. Missing vs last successful day: {label}"
        return f"{self.total_files} file(s) present - matches last successful day"


# The 4 folders the NAS2 Data Retention & Storage Monitoring policy actually
# documents, under /mnt/nas/data/ - the real share has ~15 top-level folders,
# but only these are in scope for the storage/cleanup-candidate feature.
NAS_STORAGE_FOLDERS = ["daily_logs", "capture", "mkt_stats_data", "contracts"]


class NasStorageCheck(db.Model):
    """Singleton cache of the last NAS2 (/mnt/nas, the 172.16.4.21 Synology
    share) usage snapshot - df totals plus a per-folder du breakdown for the
    4 policy-documented folders. There's deliberately only ever one row:
    du across a 229TB+ share is far too slow to run on every page view, so a
    background check overwrites this row on a cooldown/manual trigger
    instead of history being kept per check."""
    __tablename__ = "nas_storage_checks"

    id = db.Column(db.Integer, primary_key=True)
    checked_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    total_bytes = db.Column(db.BigInteger, nullable=False, default=0)
    used_bytes = db.Column(db.BigInteger, nullable=False, default=0)
    free_bytes = db.Column(db.BigInteger, nullable=False, default=0)
    daily_logs_bytes = db.Column(db.BigInteger)
    capture_bytes = db.Column(db.BigInteger)
    mkt_stats_data_bytes = db.Column(db.BigInteger)
    contracts_bytes = db.Column(db.BigInteger)

    @property
    def pct_used(self):
        if not self.total_bytes:
            return 0.0
        return round(self.used_bytes / self.total_bytes * 100, 1)

    def folder_bytes(self, folder):
        return getattr(self, f"{folder}_bytes", None)


class NasDataPresence(db.Model):
    """Which calendar dates actually have data under a NAS2 category -
    derived cheaply from each folder's own YYYYMMDD-named date folders/files
    (a quick listing, not a slow file-by-file scan), so unlike
    NasCleanupCandidate this is fast enough to refresh on every page view.
    Answers 'how far back does this data go' at a glance, independent of
    the retention/cleanup question."""
    __tablename__ = "nas_data_presence"

    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(64), nullable=False)
    subgroup = db.Column(db.String(128), nullable=False, default="")
    oldest_date = db.Column(db.String(10))  # 'YYYY-MM-DD'
    newest_date = db.Column(db.String(10))
    checked_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint("category", "subgroup", name="uq_nas_presence_category_subgroup"),
    )


class NasCleanupCandidate(db.Model):
    """Cached, read-only cleanup-candidate summary for one retention
    category/subgroup on NAS2 - file count + reclaimable size for data past
    its retention window, per the NAS2 Data Retention & Storage Monitoring
    policy. This app never deletes or archives anything itself; a human
    (the Data Owner, per the policy's roles section) acts on what's shown
    here. Refreshed by the same background check as NasStorageCheck."""
    __tablename__ = "nas_cleanup_candidates"

    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(64), nullable=False)    # one of NAS_STORAGE_FOLDERS
    subgroup = db.Column(db.String(128), nullable=False, default="")  # e.g. "prod_server2 / GW_log"
    retention_days = db.Column(db.Integer, nullable=False)
    file_count = db.Column(db.Integer, nullable=False, default=0)
    total_bytes = db.Column(db.BigInteger, nullable=False, default=0)
    checked_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint("category", "subgroup", name="uq_nas_cleanup_category_subgroup"),
    )


# Per-server, per-folder targets for the "Servers" side of Data Retention &
# Cleanup - how much log data is sitting on the trading server's own local
# disk, not the NAS. Only sensex-1 is wired up so far (confirmed live against
# its real crontab/transfer scripts on 2026-12-03); more servers get added
# here as they're worked through.
#
# Scoped deliberately to just the folders that are part of the daily NAS
# transfer: the LOG_PATH values the server's own daily_logs_nas_transfer.sh /
# morning_log_cleanup.sh configs point at. This is the data that's supposed
# to get shipped to NAS and cleaned up locally every day - growth here means
# that cleanup is silently failing (confirmed live: sensex-1 had
# Strategy_Output files from February 2026 still sitting in marketdata/Bin,
# ~10 months after morning_log_cleanup.sh should have deleted them once NAS
# receipt was verified).
SERVER_STORAGE_TARGETS = {
    "SENSEX-1-LINUX": {
        "label": "sensex-1",
        "folders": [
            {
                "key": "mkt_logs",
                "label": "Market Data Logs (marketdata/Bin)",
                "path": "/home/tradesupport/workspace_new/marketdata/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/sensex-1/mkt",
            },
            {
                "key": "oms_logs",
                "label": "OMS/Trading Platform Logs (trading_platform/Bin)",
                "path": "/home/tradesupport/workspace_new/trading_platform/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/sensex-1/oms",
            },
        ],
    },
    "SENSEX-2-LINUX": {
        "label": "sensex-2",
        "folders": [
            {
                "key": "mkt_logs",
                "label": "Market Data Logs (marketdata/Bin)",
                "path": "/home/tradesupport/workspace_new/marketdata/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/sensex-2/mkt",
            },
            {
                "key": "oms_logs",
                "label": "OMS/Trading Platform Logs (trading_platform/Bin)",
                "path": "/home/tradesupport/workspace_new/trading_platform/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/sensex-2/oms",
            },
        ],
    },
    "SENSEX-3-LINUX": {
        "label": "sensex-3",
        "folders": [
            {
                "key": "mkt_logs",
                "label": "Market Data Logs (marketdata/Bin)",
                "path": "/home/tradesupport/workspace_new/marketdata/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/sensex-3/mkt",
            },
            {
                "key": "oms_logs",
                "label": "OMS/Trading Platform Logs (trading_platform/Bin)",
                "path": "/home/tradesupport/workspace_new/trading_platform/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/sensex-3/oms",
            },
        ],
    },
    "SENSEX-4-LINUX": {
        "label": "sensex-4",
        "folders": [
            {
                "key": "mkt_logs",
                "label": "Market Data Logs (marketdata/Bin)",
                "path": "/home/tradesupport/workspace_new/marketdata/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/sensex-4/mkt",
            },
            {
                "key": "oms_logs",
                "label": "OMS/Trading Platform Logs (trading_platform/Bin)",
                "path": "/home/tradesupport/workspace_new/trading_platform/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/sensex-4/oms",
            },
        ],
    },
    "SENSEX-5-LINUX": {
        "label": "sensex-5",
        "folders": [
            {
                "key": "mkt_logs",
                "label": "Market Data Logs (marketdata/Bin)",
                "path": "/home/tradesupport/workspace_new/marketdata/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/sensex-5/mkt",
            },
            {
                "key": "oms_logs",
                "label": "OMS/Trading Platform Logs (trading_platform/Bin)",
                "path": "/home/tradesupport/workspace_new/trading_platform/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/sensex-5/oms",
            },
        ],
    },
    "IFSC-1-LINUX": {
        "label": "ifsc-1",
        "folders": [
            {
                "key": "mkt_logs",
                "label": "Market Data Logs (marketdata/Bin)",
                "path": "/home/tradesupport/workspace_new/marketdata/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/ifsc-1/mkt",
            },
            {
                "key": "oms_logs",
                "label": "OMS/Trading Platform Logs (trading_platform/Bin)",
                "path": "/home/tradesupport/workspace_new/trading_platform/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/ifsc-1/oms",
            },
        ],
    },
    "IFSC-2-LINUX": {
        "label": "ifsc-2",
        "folders": [
            {
                "key": "mkt_logs",
                "label": "Market Data Logs (marketdata/Bin)",
                "path": "/home/tradesupport/workspace_new/marketdata/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/ifsc-2/mkt",
            },
            {
                "key": "oms_logs",
                "label": "OMS/Trading Platform Logs (trading_platform/Bin)",
                "path": "/home/tradesupport/workspace_new/trading_platform/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/ifsc-2/oms",
            },
        ],
    },
    "IFSC-3-LINUX": {
        "label": "ifsc-3",
        "folders": [
            {
                "key": "mkt_logs",
                "label": "Market Data Logs (marketdata/Bin)",
                "path": "/home/tradesupport/workspace_new/marketdata/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/ifsc-3/mkt",
            },
            {
                "key": "oms_logs",
                "label": "OMS/Trading Platform Logs (trading_platform/Bin)",
                "path": "/home/tradesupport/workspace_new/trading_platform/Bin",
                "nas_path": "/mnt/nas/data/daily_logs/ifsc-3/oms",
            },
        ],
    },
}


class ServerStorageSnapshot(db.Model):
    """Cached, read-only local-disk snapshot for one (server, folder) target
    under SERVER_STORAGE_TARGETS - size, file count, and oldest/newest date
    found in filenames/dirnames. This is the "Servers" side of Data Retention
    & Cleanup, separate from NasStorageCheck/NasDataPresence which cover the
    NAS2 share itself."""
    __tablename__ = "server_storage_snapshots"

    id = db.Column(db.Integer, primary_key=True)
    server_key = db.Column(db.String(50), nullable=False)  # key into SERVER_STORAGE_TARGETS
    folder_key = db.Column(db.String(50), nullable=False)  # e.g. "mkt_logs"
    total_bytes = db.Column(db.BigInteger, nullable=False, default=0)
    file_count = db.Column(db.Integer, nullable=False, default=0)
    oldest_date = db.Column(db.String(10))  # 'YYYY-MM-DD'
    newest_date = db.Column(db.String(10))
    dates_csv = db.Column(db.Text)  # every distinct 'YYYY-MM-DD' found, comma-separated, oldest first
    # Files older than SERVER_STORAGE_RETENTION_DAYS (1 week) - these should
    # have already been transferred+cleaned up by morning_log_cleanup.sh, so
    # anything counted here is stuck/delete-candidate data, not normal churn.
    candidate_file_count = db.Column(db.Integer, nullable=False, default=0)
    candidate_bytes = db.Column(db.BigInteger, nullable=False, default=0)
    checked_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint("server_key", "folder_key", name="uq_server_storage_server_folder"),
    )

    @property
    def dates(self):
        return self.dates_csv.split(",") if self.dates_csv else []


class ServerLogDeletionLog(db.Model):
    """Audit trail for manual, NAS-verified log deletions triggered from the
    Portal (Data Retention & Cleanup -> Servers -> pick dates -> delete).
    Every row here corresponds to files the portal itself confirmed had a
    matching copy on NAS2 immediately before removing them from the server."""
    __tablename__ = "server_log_deletion_log"

    id = db.Column(db.Integer, primary_key=True)
    server_key = db.Column(db.String(50), nullable=False)
    folder_key = db.Column(db.String(50), nullable=False)
    target_date = db.Column(db.String(10), nullable=False)  # 'YYYY-MM-DD'
    deleted_file_count = db.Column(db.Integer, nullable=False, default=0)
    deleted_bytes = db.Column(db.BigInteger, nullable=False, default=0)
    skipped_file_count = db.Column(db.Integer, nullable=False, default=0)
    skipped_bytes = db.Column(db.BigInteger, nullable=False, default=0)
    performed_by = db.Column(db.String(80), nullable=False)
    performed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class ScriptRunStatus(db.Model):
    """Did the daily NAS transfer script (daily_logs_nas_transfer.sh) run on
    a given day for a given server/feed, and did it succeed? Parsed from that
    day's cron_log_<date>.log on the server itself - nothing here is ever
    inferred, it's read straight from what the script actually printed."""
    __tablename__ = "script_run_status"

    id = db.Column(db.Integer, primary_key=True)
    server_key = db.Column(db.String(50), nullable=False)  # key into SERVER_STORAGE_TARGETS
    script_key = db.Column(db.String(20), nullable=False)  # "mkt" or "oms"
    run_date = db.Column(db.String(10), nullable=False)  # 'YYYY-MM-DD'
    status = db.Column(db.String(20), nullable=False)  # success | recovered | failed | error | not_run
    detail = db.Column(db.String(255))
    checked_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint("server_key", "script_key", "run_date", name="uq_script_run_server_script_date"),
    )


class RosterEntry(db.Model):
    """One row per devops support week (Monday-Saturday): who's covering
    morning and afternoon support that week. Free-text names, not tied to a
    User account - anyone logged in can update this, not just devops/admin."""
    __tablename__ = "roster_entries"

    id = db.Column(db.Integer, primary_key=True)
    week_start = db.Column(db.Date, nullable=False, unique=True)  # the Monday of that week
    morning_support = db.Column(db.String(120))
    afternoon_support = db.Column(db.String(120))
    updated_by = db.Column(db.String(80))
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ConfigFileVersion(db.Model):
    """One row per config file uploaded for a server/component (e.g. MCX-1 /
    Backend / Configuration.json). version_number is a single sequence shared
    by every server for the same file name - matched case-insensitively via
    canonical_file_name - so the Nth time anyone uploads a new "configuration
    .json" (to any server), it becomes vN system-wide. Each server/component
    just shows whichever version it last received, and nothing is ever
    overwritten - every upload is kept so past versions stay viewable."""
    __tablename__ = "config_file_versions"

    id = db.Column(db.Integer, primary_key=True)
    server_name = db.Column(db.String(50), nullable=False)
    component = db.Column(db.String(30), nullable=False)  # one of SERVER_CONFIG_ROLES
    file_name = db.Column(db.String(255), nullable=False)  # as uploaded, original case
    canonical_file_name = db.Column(db.String(255), nullable=False, index=True)  # lowercased
    version_number = db.Column(db.Integer, nullable=False)
    content = db.Column(db.Text)
    content_size = db.Column(db.Integer, default=0)
    uploaded_by = db.Column(db.String(80))
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)
