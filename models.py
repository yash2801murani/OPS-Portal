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

# NAS folder names (lowercase, as they actually exist under
# /mnt/nas/data/daily_logs/) for the servers whose daily log transfer we track.
LOG_TRANSFER_SERVERS = ["ifsc-1", "ifsc-2", "ifsc-3", "sensex-1", "sensex-2", "sensex-3", "sensex-4"]

# Exchange subfolders that should exist under each date folder in
# /mnt/nas/data/mkt_stats_data/<YYYYMMDD>/.
MKT_STATS_EXCHANGES = ["BSE", "CME", "IFSC", "MCX", "NSE"]

# Feed subfolders under /mnt/nas/data/capture/, each holding its own
# <YYYYMMDD> date folders (plus assorted non-date files/scripts to ignore).
CAPTURE_FEEDS = ["bse", "ifsc", "mcx", "nse", "quincy", "tt"]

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
