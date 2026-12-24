import calendar
import os
import re
import shlex
import threading
from datetime import datetime, date, time, timedelta
from functools import wraps

import paramiko
from flask import Flask, render_template, redirect, url_for, request, flash, abort, send_file, jsonify
from flask_login import (
    LoginManager, login_user, logout_user, login_required, current_user
)
from sqlalchemy import inspect, text
from werkzeug.datastructures import MultiDict

from config import Config
from models import (
    db, User, Server, Deployment, DeploymentRequest, DeploymentRequestItem, ConfigChange, Trader,
    ExchangeHoliday, LogTransferCheck, MktStatsCheck, CaptureCheck, ConfigBackupCheck,
    NasStorageCheck, NasCleanupCandidate, NasDataPresence, NAS_STORAGE_FOLDERS,
    ServerStorageSnapshot, SERVER_STORAGE_TARGETS, ServerLogDeletionLog, ScriptRunStatus,
    COMPONENTS, ROLES, REQUEST_STATUSES, COMPONENT_BRANCH_FIELDS, TRADER_SERVERS, EXCHANGES,
    LOG_TRANSFER_SERVERS, MKT_STATS_EXCHANGES, CAPTURE_FEEDS,
    CONFIG_BACKUP_SERVERS, CONFIG_BACKUP_SUBPATHS,
    ServerConfigEntry, SERVER_CONFIG_ROLES, SERVER_CONFIG_MAPPING_SEED,
    RosterEntry, ConfigFileVersion,
)
from deploy_console import init_deploy_console
from exports import build_history_excel, build_history_pdf, build_health_report_pdf
from zabbix_client import (
    ZabbixAPIError,
    build_report as build_zabbix_report,
    format_metric_value,
    format_window_label,
)

ZABBIX_API_URL = "http://172.16.4.16/zabbix/api_jsonrpc.php"

app = Flask(__name__)
app.config.from_object(Config)
db.init_app(app)

login_manager = LoginManager()
login_manager.login_view = "login"
login_manager.init_app(app)

init_deploy_console(app)

DEFAULT_PASSWORD = "Change@me"


@app.template_filter("zabbix_dt")
def _jinja_zabbix_dt(unix_ts):
    return datetime.fromtimestamp(unix_ts).strftime("%d %b, %H:%M")


@app.template_filter("zabbix_val")
def _jinja_zabbix_val(value, units):
    return format_metric_value(value, units)


@app.template_filter("zabbix_window")
def _jinja_zabbix_window(hours):
    return format_window_label(hours)


IST_OFFSET = timedelta(hours=5, minutes=30)


@app.template_filter("ist")
def _jinja_ist(utc_dt):
    """Convert a naive UTC datetime (as stored in the DB) to IST for display."""
    if not utc_dt:
        return None
    return utc_dt + IST_OFFSET


@app.template_filter("filesize")
def _jinja_filesize(num_bytes):
    if num_bytes is None:
        return "-"
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(value) < 1024 or unit == "PB":
            return f"{value:,.2f} {unit}" if unit != "B" else f"{value:,.0f} {unit}"
        value /= 1024


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            abort(403)
        return f(*args, **kwargs)
    return wrapper


def dev_or_admin_required(f):
    """Deployment requests can be raised by devs (and admins, who have full control)."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or current_user.role not in ("dev", "admin"):
            abort(403)
        return f(*args, **kwargs)
    return wrapper


def devops_required(f):
    """Accepting/rejecting/completing deployment requests is a devops (or admin) job."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or current_user.role not in ("devops", "admin"):
            abort(403)
        return f(*args, **kwargs)
    return wrapper


def not_viewer_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or current_user.role == "viewer":
            abort(403)
        return f(*args, **kwargs)
    return wrapper


@app.context_processor
def inject_dev_banner():
    return {
        "show_dev_banner": app.config["SHOW_DEV_BANNER"],
        "production_url": app.config["PRODUCTION_URL"],
    }


@app.context_processor
def inject_pending_requests_count():
    if current_user.is_authenticated and current_user.role in ("devops", "admin"):
        return {"pending_requests_count": DeploymentRequest.query.filter_by(status="pending").count()}
    return {"pending_requests_count": 0}


@app.context_processor
def inject_alerts_count():
    """Cheap DB-only count for the nav badge - reads whatever's already
    cached from the last check, never triggers an SSH call itself (that only
    happens when the Alerts page, or one of the three source pages, is
    actually visited)."""
    if not current_user.is_authenticated:
        return {"alerts_count": 0}
    today = date.today()
    relevant_dates = [d for d in _alerts_relevant_dates() if d != today]
    if not relevant_dates:
        return {"alerts_count": 0}
    count = LogTransferCheck.query.filter(
        LogTransferCheck.check_date.in_(relevant_dates),
        LogTransferCheck.status.in_(["missing", "partial"]),
        LogTransferCheck.check_date >= LOG_TRANSFER_START_DATE,
    ).count()
    count += MktStatsCheck.query.filter(
        MktStatsCheck.check_date.in_(relevant_dates), MktStatsCheck.present.is_(False)
    ).count()
    count += CaptureCheck.query.filter(
        CaptureCheck.check_date.in_(relevant_dates), CaptureCheck.present.is_(False)
    ).count()
    return {"alerts_count": count}


# ---------- Auth ----------

@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = User.query.filter_by(username=username).first()
        if user and user.check_password(password):
            login_user(user)
            user.last_login_at = datetime.utcnow()
            user.last_login_ip = request.remote_addr
            db.session.commit()
            return redirect(url_for("dashboard"))
        flash("Invalid username or password.", "danger")
    return render_template("login.html")


@app.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("login"))


@app.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "POST":
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if len(new_password) < 6:
            flash("New password must be at least 6 characters.", "danger")
            return redirect(url_for("change_password"))
        if new_password != confirm_password:
            flash("Passwords do not match.", "danger")
            return redirect(url_for("change_password"))

        current_user.set_password(new_password)
        current_user.must_change_password = False
        db.session.commit()
        flash("Password updated.", "success")
        return redirect(url_for("dashboard"))
    return render_template("change_password.html", forced=current_user.must_change_password)


@app.before_request
def enforce_password_change():
    # The Run Deployment console is its own separate login system - leave it alone.
    if request.blueprint == "deploy_console":
        return
    if not current_user.is_authenticated or not current_user.must_change_password:
        return
    if request.endpoint in ("change_password", "logout", "static"):
        return
    return redirect(url_for("change_password"))


# ---------- Home / Dashboard ----------

@app.route("/")
@login_required
def dashboard():
    server_count = Server.query.count()
    deployment_count = Deployment.query.count()
    component_counts = {
        c: Deployment.query.filter_by(component=c).count() for c in COMPONENTS
    }
    servers, status = _server_status_data()
    last_logins = User.query.order_by(User.last_login_at.is_(None), User.last_login_at.desc()).all()

    current_week_start = _week_start(date.today())
    roster_entry = RosterEntry.query.filter_by(week_start=current_week_start).first()

    return render_template(
        "dashboard.html",
        server_count=server_count,
        deployment_count=deployment_count,
        component_counts=component_counts,
        servers=servers,
        status=status,
        last_logins=last_logins,
        roster_entry=roster_entry,
        current_week_start=current_week_start,
        current_week_end=current_week_start + timedelta(days=5),
    )


# ---------- Server Inventory ----------

@app.route("/inventory")
@login_required
def inventory():
    search = request.args.get("q", "").strip()
    query = Server.query
    if search:
        like = f"%{search}%"
        query = query.filter(
            db.or_(
                Server.name.ilike(like),
                Server.ip_address.ilike(like),
                Server.login_username.ilike(like),
                Server.environment.ilike(like),
            )
        )
    servers = query.order_by(Server.name).all()
    return render_template("inventory.html", servers=servers, search=search)


def _server_config_servers_data():
    entries = ServerConfigEntry.query.order_by(ServerConfigEntry.sort_order, ServerConfigEntry.server_name).all()
    by_name = {}
    order_by_name = {}
    for e in entries:
        by_name.setdefault(e.server_name, []).append(e)
        order_by_name.setdefault(e.server_name, e.sort_order)
    role_rank = {r: i for i, r in enumerate(SERVER_CONFIG_ROLES)}
    servers_data = []
    for name in sorted(by_name, key=lambda n: order_by_name[n]):
        components = sorted(by_name[name], key=lambda e: role_rank.get(e.role, 99))
        servers_data.append({"name": name, "components": components})
    return servers_data


@app.route("/inventory/server-config")
@login_required
def server_config_mapping():
    return render_template("server_config_mapping.html", servers=_server_config_servers_data())


@app.route("/inventory/server-config/add", methods=["GET", "POST"])
@login_required
@devops_required
def server_config_add():
    if request.method == "POST":
        name = request.form.get("server_name", "").strip()
        if not name:
            flash("Server name is required.", "danger")
            return redirect(url_for("server_config_add"))
        if ServerConfigEntry.query.filter_by(server_name=name).first():
            flash(f"Server '{name}' already exists - use Edit instead.", "danger")
            return redirect(url_for("server_config_add"))

        max_order = db.session.query(db.func.max(ServerConfigEntry.sort_order)).scalar()
        next_order = (max_order or 0) + 1

        added_any = False
        for role in SERVER_CONFIG_ROLES:
            ip = request.form.get(f"ip_{role}", "").strip()
            if not ip:
                continue
            db.session.add(ServerConfigEntry(
                server_name=name,
                role=role,
                ip_address=ip,
                hostname=request.form.get(f"hostname_{role}", "").strip() or None,
                install_path=request.form.get(f"path_{role}", "").strip() or None,
                sort_order=next_order,
                updated_by=current_user.username,
            ))
            added_any = True

        if not added_any:
            flash("Enter at least one component's IP address.", "danger")
            return redirect(url_for("server_config_add"))

        db.session.commit()
        flash(f"Server '{name}' added.", "success")
        return redirect(url_for("server_config_mapping"))

    return render_template("server_config_form.html", server_name=None, roles=SERVER_CONFIG_ROLES, entries_by_role={})


@app.route("/inventory/server-config/<server_name>/edit", methods=["GET", "POST"])
@login_required
@devops_required
def server_config_edit(server_name):
    entries = ServerConfigEntry.query.filter_by(server_name=server_name).all()
    if not entries:
        abort(404)
    entries_by_role = {e.role: e for e in entries}

    if request.method == "POST":
        existing_sort_order = entries[0].sort_order
        for role in SERVER_CONFIG_ROLES:
            ip = request.form.get(f"ip_{role}", "").strip()
            hostname = request.form.get(f"hostname_{role}", "").strip() or None
            path = request.form.get(f"path_{role}", "").strip() or None
            existing = entries_by_role.get(role)
            if ip:
                if existing:
                    existing.ip_address = ip
                    existing.hostname = hostname
                    existing.install_path = path
                    existing.updated_by = current_user.username
                else:
                    db.session.add(ServerConfigEntry(
                        server_name=server_name,
                        role=role,
                        ip_address=ip,
                        hostname=hostname,
                        install_path=path,
                        sort_order=existing_sort_order,
                        updated_by=current_user.username,
                    ))
            elif existing:
                # IP cleared - this component no longer applies to this server.
                db.session.delete(existing)

        db.session.commit()
        flash(f"Server '{server_name}' updated.", "success")
        return redirect(url_for("server_config_mapping"))

    return render_template("server_config_form.html", server_name=server_name, roles=SERVER_CONFIG_ROLES, entries_by_role=entries_by_role)


# ---------- Config File Versioning (per-server/component config file upload + history) ----------
# version_number is a single sequence shared by every server for the same
# file name - matched case-insensitively via canonical_file_name - so the Nth
# time anyone uploads a new "configuration.json" (to any server/component),
# it becomes vN system-wide. Nothing is ever overwritten: every upload is
# kept so any past version stays viewable.

@app.route("/inventory/config-versions")
@login_required
def config_versions():
    all_rows = ConfigFileVersion.query.order_by(ConfigFileVersion.version_number.desc()).all()
    latest = {}
    for row in all_rows:
        key = (row.server_name, row.component, row.canonical_file_name)
        if key not in latest:
            latest[key] = row
    current_entries = sorted(latest.values(), key=lambda r: (r.server_name, r.component, r.canonical_file_name))
    return render_template(
        "config_versions.html",
        current_entries=current_entries,
        server_config_roles=SERVER_CONFIG_ROLES,
        server_name_suggestions=TRADER_SERVERS,
    )


@app.route("/inventory/config-versions/upload", methods=["POST"])
@login_required
@not_viewer_required
def config_versions_upload():
    server_name = request.form.get("server_name", "").strip()
    component = request.form.get("component", "").strip()
    file = request.files.get("file")

    if not server_name or not component:
        flash("Server name and component are required.", "danger")
        return redirect(url_for("config_versions"))
    if not file or not file.filename:
        flash("Choose a file to upload.", "danger")
        return redirect(url_for("config_versions"))

    original_name = file.filename
    canonical_name = original_name.lower()
    raw = file.read()
    content = raw.decode("utf-8", errors="replace")

    max_version = (
        db.session.query(db.func.max(ConfigFileVersion.version_number))
        .filter(ConfigFileVersion.canonical_file_name == canonical_name)
        .scalar()
    )
    next_version = (max_version or 0) + 1

    db.session.add(ConfigFileVersion(
        server_name=server_name,
        component=component,
        file_name=original_name,
        canonical_file_name=canonical_name,
        version_number=next_version,
        content=content,
        content_size=len(raw),
        uploaded_by=current_user.username,
    ))
    db.session.commit()
    flash(f"Uploaded {original_name} for {server_name} / {component} as v{next_version}.", "success")
    return redirect(url_for("config_versions"))


@app.route("/inventory/config-versions/<int:version_id>")
@login_required
def config_version_view(version_id):
    version = db.session.get(ConfigFileVersion, version_id) or abort(404)
    history = (
        ConfigFileVersion.query
        .filter_by(
            server_name=version.server_name,
            component=version.component,
            canonical_file_name=version.canonical_file_name,
        )
        .order_by(ConfigFileVersion.version_number.desc())
        .all()
    )
    return render_template("config_version_detail.html", version=version, history=history)


@app.route("/inventory/<int:server_id>/reveal")
@login_required
@admin_required
def inventory_reveal_password(server_id):
    server = db.session.get(Server, server_id) or abort(404)
    password = server.get_password(app.config["FERNET_KEY"])
    return {"password": password}


@app.route("/inventory/add", methods=["GET", "POST"])
@login_required
@admin_required
def inventory_add():
    if request.method == "POST":
        server = Server(
            name=request.form["name"].strip(),
            ip_address=request.form["ip_address"].strip(),
            login_username=request.form["login_username"].strip(),
            environment=request.form.get("environment", "").strip(),
            notes=request.form.get("notes", "").strip(),
            created_by=current_user.username,
        )
        server.set_password(request.form["password"], app.config["FERNET_KEY"])
        db.session.add(server)
        db.session.commit()
        flash(f"Server '{server.name}' added.", "success")
        return redirect(url_for("inventory"))
    return render_template("inventory_form.html", server=None)


@app.route("/inventory/<int:server_id>/edit", methods=["GET", "POST"])
@login_required
@admin_required
def inventory_edit(server_id):
    server = db.session.get(Server, server_id) or abort(404)
    if request.method == "POST":
        server.name = request.form["name"].strip()
        server.ip_address = request.form["ip_address"].strip()
        server.login_username = request.form["login_username"].strip()
        server.environment = request.form.get("environment", "").strip()
        server.notes = request.form.get("notes", "").strip()
        new_password = request.form.get("password", "").strip()
        if new_password:
            server.set_password(new_password, app.config["FERNET_KEY"])
        server.updated_at = datetime.utcnow()
        db.session.commit()
        flash(f"Server '{server.name}' updated.", "success")
        return redirect(url_for("inventory"))
    return render_template("inventory_form.html", server=server)


@app.route("/inventory/<int:server_id>/delete", methods=["POST"])
@login_required
@admin_required
def inventory_delete(server_id):
    server = db.session.get(Server, server_id) or abort(404)
    db.session.delete(server)
    db.session.commit()
    flash(f"Server '{server.name}' deleted.", "info")
    return redirect(url_for("inventory"))


# ---------- Deployments ----------

@app.route("/deployments")
@login_required
def deployments():
    component_filter = request.args.get("component", "")
    query = Deployment.query
    if component_filter in COMPONENTS:
        query = query.filter_by(component=component_filter)
    deploys = query.order_by(Deployment.deployment_date.desc()).all()
    return render_template(
        "deployments.html",
        deployments=deploys,
        components=COMPONENTS,
        active_filter=component_filter,
    )


@app.route("/deployments/add", methods=["GET", "POST"])
@login_required
@admin_required
def deployment_add():
    servers = Server.query.order_by(Server.name).all()
    if request.method == "POST":
        deployment = Deployment(
            component=request.form["component"],
            server_id=request.form.get("server_id") or None,
            deployment_date=datetime.strptime(request.form["deployment_date"], "%Y-%m-%dT%H:%M"),
            branch_name=request.form["branch_name"].strip(),
            version=request.form["version"].strip(),
            last_commit_username=request.form["last_commit_username"].strip(),
            notes=request.form.get("notes", "").strip(),
            created_by=current_user.username,
        )
        db.session.add(deployment)
        db.session.commit()
        flash("Deployment record added.", "success")
        return redirect(url_for("deployments"))
    return render_template(
        "deployment_form.html",
        deployment=None,
        components=COMPONENTS,
        servers=servers,
        prefill_server_id=request.args.get("server_id", ""),
        prefill_component=request.args.get("component", ""),
    )


@app.route("/deployments/<int:deployment_id>/edit", methods=["GET", "POST"])
@login_required
@admin_required
def deployment_edit(deployment_id):
    deployment = db.session.get(Deployment, deployment_id) or abort(404)
    servers = Server.query.order_by(Server.name).all()
    if request.method == "POST":
        deployment.component = request.form["component"]
        deployment.server_id = request.form.get("server_id") or None
        deployment.deployment_date = datetime.strptime(
            request.form["deployment_date"], "%Y-%m-%dT%H:%M"
        )
        deployment.branch_name = request.form["branch_name"].strip()
        deployment.version = request.form["version"].strip()
        deployment.last_commit_username = request.form["last_commit_username"].strip()
        deployment.notes = request.form.get("notes", "").strip()
        db.session.commit()
        flash("Deployment record updated.", "success")
        return redirect(url_for("deployments"))
    return render_template(
        "deployment_form.html",
        deployment=deployment,
        components=COMPONENTS,
        servers=servers,
        prefill_server_id="",
        prefill_component="",
    )


@app.route("/deployments/<int:deployment_id>/delete", methods=["POST"])
@login_required
@admin_required
def deployment_delete(deployment_id):
    deployment = db.session.get(Deployment, deployment_id) or abort(404)
    db.session.delete(deployment)
    db.session.commit()
    flash("Deployment record deleted.", "info")
    return redirect(url_for("deployments"))


# ---------- Deployment History ----------

def _filtered_history():
    """Shared by the page itself and both export routes, so exports always
    reflect exactly the same filters currently applied on screen."""
    server_id = request.args.get("server_id", "")
    component_filter = request.args.get("component", "")

    query = Deployment.query
    if server_id:
        query = query.filter_by(server_id=int(server_id))
    if component_filter in COMPONENTS:
        query = query.filter_by(component=component_filter)
    history = query.order_by(Deployment.deployment_date.desc()).all()

    server_name = None
    if server_id:
        server = db.session.get(Server, int(server_id))
        server_name = server.name if server else None

    filters = {"server_name": server_name, "component": component_filter or None}
    return history, server_id, component_filter, filters


@app.route("/deployment-history")
@login_required
def deployment_history():
    history, server_id, component_filter, _ = _filtered_history()
    servers = Server.query.order_by(Server.name).all()

    return render_template(
        "deployment_history.html",
        history=history,
        servers=servers,
        components=COMPONENTS,
        active_server=server_id,
        active_component=component_filter,
    )


@app.route("/deployment-history/export/excel")
@login_required
def deployment_history_export_excel():
    history, _, _, filters = _filtered_history()
    buf = build_history_excel(history, filters, current_user.username)
    filename = f"deployment-history-{datetime.utcnow().strftime('%Y%m%d-%H%M%S')}.xlsx"
    return send_file(
        buf,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=filename,
    )


@app.route("/deployment-history/export/pdf")
@login_required
def deployment_history_export_pdf():
    history, _, _, filters = _filtered_history()
    buf = build_history_pdf(history, filters, current_user.username)
    filename = f"deployment-history-{datetime.utcnow().strftime('%Y%m%d-%H%M%S')}.pdf"
    return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=filename)


# ---------- Server Live Deployment Status ----------

def _server_status_data():
    """Shared by the Dashboard (embedded) and the standalone Live Status
    page, so both always show exactly the same data."""
    servers = Server.query.order_by(Server.name).all()
    status = {}
    for server in servers:
        status[server.id] = {}
        for component in COMPONENTS:
            status[server.id][component] = (
                Deployment.query
                .filter_by(server_id=server.id, component=component)
                .order_by(Deployment.deployment_date.desc())
                .first()
            )
    return servers, status


@app.route("/server-status")
@login_required
def server_status():
    servers, status = _server_status_data()
    return render_template(
        "server_status.html",
        servers=servers,
        status=status,
        components=COMPONENTS,
    )


# ---------- Traders ----------

TRADER_RANGE_MAX = 500
# Matches "AQALL1-10", "AQALL1 - AQALL10", "AQALL1 to AQALL10", etc.
TRADER_RANGE_RE = re.compile(r"^([A-Za-z_]+)\s*(\d+)\s*(?:-|to)\s*(?:\1)?\s*(\d+)$", re.IGNORECASE)


def expand_trader_names(raw_name):
    """Expand a range like "AQALL1 - AQALL10" into ["AQALL1", ..., "AQALL10"].
    Returns None if the range is too large. Falls back to [raw_name] unchanged
    if it isn't a recognizable range (a single trader name)."""
    match = TRADER_RANGE_RE.match(raw_name)
    if not match:
        return [raw_name]
    prefix, start_str, end_str = match.groups()
    start, end = int(start_str), int(end_str)
    if start > end:
        start, end = end, start
    if end - start + 1 > TRADER_RANGE_MAX:
        return None
    return [f"{prefix}{n}" for n in range(start, end + 1)]


@app.route("/traders")
@login_required
def traders():
    search = request.args.get("q", "").strip()

    query = Trader.query
    if search:
        query = query.filter(Trader.name.ilike(f"%{search}%"))
    trader_list = query.order_by(Trader.name).all()

    traders_by_server = {s: [] for s in TRADER_SERVERS}
    for t in trader_list:
        traders_by_server.setdefault(t.server, []).append(t)

    return render_template(
        "traders.html",
        traders_by_server=traders_by_server,
        servers=TRADER_SERVERS,
        search=search,
    )


@app.route("/traders/add", methods=["GET", "POST"])
@login_required
@devops_required
def trader_add():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        server = request.form.get("server", "")
        notes = request.form.get("notes", "").strip()

        if not name:
            flash("Trader name is required.", "danger")
            return redirect(url_for("trader_add"))
        if server not in TRADER_SERVERS:
            flash("Invalid server.", "danger")
            return redirect(url_for("trader_add"))

        names = expand_trader_names(name)
        if names is None:
            flash(f"That range is too large (max {TRADER_RANGE_MAX} at once) - please narrow it.", "danger")
            return redirect(url_for("trader_add"))

        for trader_name in names:
            db.session.add(Trader(name=trader_name, server=server, notes=notes, updated_by=current_user.username))
        db.session.commit()

        if len(names) == 1:
            flash(f"Trader '{names[0]}' added on {server}.", "success")
        else:
            flash(f"Added {len(names)} traders ({names[0]} to {names[-1]}) on {server}.", "success")
        return redirect(url_for("traders"))
    return render_template("trader_form.html", trader=None, servers=TRADER_SERVERS)


@app.route("/traders/<int:trader_id>/edit", methods=["GET", "POST"])
@login_required
@devops_required
def trader_edit(trader_id):
    trader = db.session.get(Trader, trader_id) or abort(404)
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        server = request.form.get("server", "")
        notes = request.form.get("notes", "").strip()

        if not name:
            flash("Trader name is required.", "danger")
            return redirect(url_for("trader_edit", trader_id=trader_id))
        if server not in TRADER_SERVERS:
            flash("Invalid server.", "danger")
            return redirect(url_for("trader_edit", trader_id=trader_id))

        trader.name = name
        trader.server = server
        trader.notes = notes
        trader.updated_by = current_user.username
        db.session.commit()
        flash(f"Trader '{name}' updated.", "success")
        return redirect(url_for("traders"))
    return render_template("trader_form.html", trader=trader, servers=TRADER_SERVERS)


@app.route("/traders/<int:trader_id>/delete", methods=["POST"])
@login_required
@devops_required
def trader_delete(trader_id):
    trader = db.session.get(Trader, trader_id) or abort(404)
    db.session.delete(trader)
    db.session.commit()
    flash(f"Trader '{trader.name}' removed.", "info")
    return redirect(url_for("traders"))


# ---------- Working Days (next trading date per exchange) ----------

def _next_working_day(exchange, holiday_dates, start_from=None):
    """The next date, strictly after start_from (defaults to today), that is
    not a Saturday/Sunday and not in holiday_dates for this exchange."""
    d = (start_from or date.today()) + timedelta(days=1)
    while d.weekday() >= 5 or d in holiday_dates:
        d += timedelta(days=1)
    return d


def _is_working_day(d, holiday_dates):
    return d.weekday() < 5 and d not in holiday_dates


def _last_n_working_days(n, end_date, holiday_dates):
    """The last n working days (Mon-Fri, excluding holiday_dates) up to and
    including end_date, oldest first."""
    days = []
    d = end_date
    while len(days) < n:
        if _is_working_day(d, holiday_dates):
            days.append(d)
        d -= timedelta(days=1)
    return list(reversed(days))


@app.route("/working-days")
@login_required
def working_days():
    today = date.today()
    summary = []
    upcoming_holidays = {}
    for exchange in EXCHANGES:
        holidays = ExchangeHoliday.query.filter_by(exchange=exchange).order_by(ExchangeHoliday.holiday_date).all()
        holiday_dates = {h.holiday_date for h in holidays}
        next_day = _next_working_day(exchange, holiday_dates, start_from=today)
        summary.append({
            "exchange": exchange,
            "today_is_working_day": _is_working_day(today, holiday_dates),
            "next_working_day": next_day,
        })
        upcoming_holidays[exchange] = [h for h in holidays if h.holiday_date >= today]

    return render_template(
        "working_days.html",
        today=today,
        summary=summary,
        upcoming_holidays=upcoming_holidays,
        exchanges=EXCHANGES,
    )


@app.route("/api/working-days")
def api_working_days():
    """Read-only JSON API, intentionally not behind login - meant to be
    called by other internal servers/scripts, not just browsers."""
    today = date.today()
    result = {"date": today.isoformat(), "exchanges": {}}
    for exchange in EXCHANGES:
        holiday_dates = {h.holiday_date for h in ExchangeHoliday.query.filter_by(exchange=exchange).all()}
        next_day = _next_working_day(exchange, holiday_dates, start_from=today)
        result["exchanges"][exchange] = {
            "today_is_working_day": _is_working_day(today, holiday_dates),
            "next_working_day": next_day.isoformat(),
            "next_working_day_name": next_day.strftime("%A"),
        }
    return jsonify(result)


@app.route("/api/working-days/<exchange>")
def api_working_days_single(exchange):
    exchange = exchange.upper()
    if exchange not in EXCHANGES:
        return jsonify({"error": f"Unknown exchange '{exchange}'. Valid options: {EXCHANGES}"}), 404

    today = date.today()
    holiday_dates = {h.holiday_date for h in ExchangeHoliday.query.filter_by(exchange=exchange).all()}
    next_day = _next_working_day(exchange, holiday_dates, start_from=today)
    return jsonify({
        "exchange": exchange,
        "date": today.isoformat(),
        "today_is_working_day": _is_working_day(today, holiday_dates),
        "next_working_day": next_day.isoformat(),
        "next_working_day_name": next_day.strftime("%A"),
    })


@app.route("/working-days/holidays/add", methods=["POST"])
@login_required
@admin_required
def working_day_holiday_add():
    exchange = request.form.get("exchange", "")
    holiday_date_raw = request.form.get("holiday_date", "").strip()
    description = request.form.get("description", "").strip()

    if exchange not in EXCHANGES:
        flash("Invalid exchange.", "danger")
        return redirect(url_for("working_days"))
    if not holiday_date_raw:
        flash("A date is required.", "danger")
        return redirect(url_for("working_days"))

    try:
        holiday_date = datetime.strptime(holiday_date_raw, "%Y-%m-%d").date()
    except ValueError:
        flash("Invalid date.", "danger")
        return redirect(url_for("working_days"))

    if ExchangeHoliday.query.filter_by(exchange=exchange, holiday_date=holiday_date).first():
        flash(f"{exchange} already has a holiday recorded for {holiday_date.strftime('%d %b %Y')}.", "danger")
        return redirect(url_for("working_days"))

    db.session.add(ExchangeHoliday(
        exchange=exchange,
        holiday_date=holiday_date,
        description=description,
        created_by=current_user.username,
    ))
    db.session.commit()
    flash(f"Holiday added for {exchange}.", "success")
    return redirect(url_for("working_days"))


@app.route("/working-days/holidays/<int:holiday_id>/delete", methods=["POST"])
@login_required
@admin_required
def working_day_holiday_delete(holiday_id):
    holiday = db.session.get(ExchangeHoliday, holiday_id) or abort(404)
    db.session.delete(holiday)
    db.session.commit()
    flash("Holiday removed.", "info")
    return redirect(url_for("working_days"))


# ---------- Roster (devops support schedule, Monday-Saturday) ----------
# Anyone logged in can update this - it's not restricted to devops/admin like
# most other Portal features, since any team member may need to update who's
# covering support.

def _week_start(d):
    """The Monday of the week containing d."""
    return d - timedelta(days=d.weekday())


@app.route("/roster")
@login_required
def roster():
    today = date.today()
    current_week_start = _week_start(today)
    weeks_start = [current_week_start + timedelta(weeks=i) for i in range(-2, 2)]
    entries_by_week = {
        e.week_start: e
        for e in RosterEntry.query.filter(RosterEntry.week_start.in_(weeks_start)).all()
    }
    weeks = []
    for ws in weeks_start:
        weeks.append({
            "week_start": ws,
            "week_end": ws + timedelta(days=5),
            "entry": entries_by_week.get(ws),
            "is_current": ws == current_week_start,
        })
    return render_template(
        "roster.html",
        weeks=weeks,
        current_week_start=current_week_start,
    )


@app.route("/roster/update", methods=["POST"])
@login_required
def roster_update():
    week_start_str = request.form.get("week_start", "")
    try:
        week_start = date.fromisoformat(week_start_str)
    except ValueError:
        flash("Invalid week.", "danger")
        return redirect(url_for("roster"))
    if week_start != _week_start(week_start):
        flash("Invalid week start date.", "danger")
        return redirect(url_for("roster"))

    morning = request.form.get("morning_support", "").strip()
    afternoon = request.form.get("afternoon_support", "").strip()

    entry = RosterEntry.query.filter_by(week_start=week_start).first()
    if not entry:
        entry = RosterEntry(week_start=week_start)
        db.session.add(entry)
    entry.morning_support = morning or None
    entry.afternoon_support = afternoon or None
    entry.updated_by = current_user.username
    db.session.commit()
    flash(f"Roster updated for week of {week_start.strftime('%d %b %Y')}.", "success")
    return redirect(url_for("roster"))


# ---------- Daily Logs Transfer (NAS /mnt/nas/data/daily_logs health check) ----------

NAS_BASE_PATH = "/mnt/nas/data/daily_logs"
LOG_TRANSFER_SUBFOLDERS = ["mkt", "oms"]
# All of these Linux boxes have the same NAS share mounted, so a single SSH
# hop into any ONE of them can see every server's folder - tried in order,
# falling back if a box happens to be down.
NAS_JUMP_SERVER_NAMES = [
    "SENSEX-1-LINUX", "IFSC-1-LINUX", "SENSEX-2-LINUX", "SENSEX-3-LINUX",
    "SENSEX-4-LINUX", "IFSC-2-LINUX", "IFSC-3-LINUX",
]
LOG_TRANSFER_CALENDAR_DAYS = 21
# The /mnt/nas/data/daily_logs/<server>/ folders were only created on this
# date - there's no real data (and nothing to alert on) before it, so every
# day before this is shown/treated as "not tracked yet", not "missing".
LOG_TRANSFER_START_DATE = date(2026, 10, 16)

# A check that runs mid-day can catch a folder before that day's transfer has
# finished (e.g. mkt lands before oms) and cache that snapshot as "missing"/
# "partial". Any day within this many days of today still gets rechecked on
# page view (subject to the usual 10-minute cooldown) so it gets a chance to
# self-correct once the data actually finishes landing - older days are
# treated as settled history and never rechecked automatically.
RECENT_RECHECK_DAYS = 3


def _connect_to_nas_jump_host():
    """Connects to whichever NAS-mounted Linux box (from NAS_JUMP_SERVER_NAMES)
    answers first and returns the open paramiko client - caller must close it.
    Raises RuntimeError if every jump server is unreachable."""
    jump_servers = {s.name: s for s in Server.query.filter(Server.name.in_(NAS_JUMP_SERVER_NAMES)).all()}

    errors = []
    for name in NAS_JUMP_SERVER_NAMES:
        server = jump_servers.get(name)
        if not server:
            continue
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(
                hostname=server.ip_address,
                port=22,
                username=server.login_username,
                password=server.get_password(app.config["FERNET_KEY"]),
                timeout=10,
                look_for_keys=False,
                allow_agent=False,
            )
            return client
        except Exception as e:
            errors.append(f"{name}: {e}")
            try:
                client.close()
            except Exception:
                pass

    raise RuntimeError("Could not reach the NAS via any jump server - " + "; ".join(errors))


def _all_exchange_holidays():
    """Union of every exchange's recorded holiday dates (from the Working
    Days feature) with a tooltip-friendly label, e.g. {date: ["NSE - Diwali",
    "BSE - Diwali"]}. Used by the NAS health-check pages (Logs Transfer,
    Market Stats Data, Capture Data) so a day the stock market was legitimately
    closed shows as a holiday, not a false "missing data" alert."""
    holidays = {}
    for h in ExchangeHoliday.query.order_by(ExchangeHoliday.holiday_date).all():
        label = h.exchange + (f" - {h.description}" if h.description else "")
        holidays.setdefault(h.holiday_date, []).append(label)
    return holidays


def _log_transfer_display_name(server_key):
    prefix, _, number = server_key.partition("-")
    return f"{prefix.upper()}-{number}"


def _run_log_transfer_check(check_date):
    """SSHes into whichever NAS-mounted jump server answers first and counts,
    for the given calendar day, how many files landed in each tracked
    server's mkt/ and oms/ folders. Upserts one LogTransferCheck row per
    server. Raises RuntimeError if every jump server is unreachable."""
    start = check_date.strftime("%Y-%m-%d 00:00:00")
    end = (check_date + timedelta(days=1)).strftime("%Y-%m-%d 00:00:00")

    script_lines = []
    for server_key in LOG_TRANSFER_SERVERS:
        counts = []
        for subfolder in LOG_TRANSFER_SUBFOLDERS:
            path = f"{NAS_BASE_PATH}/{server_key}/{subfolder}"
            counts.append(f'$(find "{path}" -type f -newermt "{start}" ! -newermt "{end}" 2>/dev/null | wc -l)')
        script_lines.append(f'echo "{server_key}|{counts[0]}|{counts[1]}"')
    script = "\n".join(script_lines)

    client = _connect_to_nas_jump_host()
    try:
        stdin, stdout, stderr = client.exec_command(script, timeout=30)
        output = stdout.read().decode(errors="replace")
    finally:
        client.close()

    results_by_key = {}
    for line in output.splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        parts = line.split("|")
        if len(parts) != 3:
            continue
        server_key, mkt_raw, oms_raw = parts
        try:
            mkt_count, oms_count = int(mkt_raw), int(oms_raw)
        except ValueError:
            continue
        results_by_key[server_key] = (mkt_count, oms_count)

    for server_key in LOG_TRANSFER_SERVERS:
        mkt_count, oms_count = results_by_key.get(server_key, (0, 0))
        if mkt_count > 0 and oms_count > 0:
            status = "ok"
        elif mkt_count > 0 or oms_count > 0:
            status = "partial"
        else:
            status = "missing"

        row = LogTransferCheck.query.filter_by(server_key=server_key, check_date=check_date).first()
        if not row:
            row = LogTransferCheck(server_key=server_key, check_date=check_date)
            db.session.add(row)
        row.mkt_file_count = mkt_count
        row.oms_file_count = oms_count
        row.status = status
        row.checked_at = datetime.utcnow()

    db.session.commit()


@app.route("/logs-transfer")
@login_required
def logs_transfer():
    today = date.today()
    holidays = _all_exchange_holidays()

    # Re-verify any recent day whose last check is missing coverage or stale,
    # not just "today" - a mid-day check can freeze an incomplete snapshot
    # (see RECENT_RECHECK_DAYS) that otherwise never gets corrected.
    now = datetime.utcnow()
    recheck_candidates = [today - timedelta(days=i) for i in range(RECENT_RECHECK_DAYS + 1)]
    recheck_candidates = [
        d for d in recheck_candidates
        if d >= LOG_TRANSFER_START_DATE and d.weekday() < 5 and d not in holidays
    ]
    for d in recheck_candidates:
        rows_for_date = LogTransferCheck.query.filter_by(check_date=d).all()
        covered = {r.server_key for r in rows_for_date}
        stale = not rows_for_date or (now - min(r.checked_at for r in rows_for_date)) > timedelta(minutes=10)
        if covered != set(LOG_TRANSFER_SERVERS) or stale:
            try:
                _run_log_transfer_check(d)
            except RuntimeError as e:
                flash(str(e), "danger")
                break  # one jump-host outage will fail every date identically

    start_date = today - timedelta(days=LOG_TRANSFER_CALENDAR_DAYS - 1)
    rows = LogTransferCheck.query.filter(LogTransferCheck.check_date >= start_date).all()
    by_server = {key: {} for key in LOG_TRANSFER_SERVERS}
    for row in rows:
        by_server[row.server_key][row.check_date] = row

    calendar_dates = [start_date + timedelta(days=i) for i in range(LOG_TRANSFER_CALENDAR_DAYS)]

    servers_data = []
    for server_key in LOG_TRANSFER_SERVERS:
        days = []
        for d in calendar_dates:
            row = by_server[server_key].get(d)
            if d < LOG_TRANSFER_START_DATE:
                cell_status = "not_tracked"
            elif d.weekday() >= 5:
                cell_status = "weekend"
            elif d in holidays:
                cell_status = "holiday"
            elif d > today:
                cell_status = "future"
            elif d == today and (not row or row.status != "ok"):
                cell_status = "running"
            elif row:
                cell_status = row.status
            else:
                cell_status = "unknown"
            days.append({"date": d, "row": row, "status": cell_status, "holiday_label": ", ".join(holidays.get(d, []))})
        servers_data.append({
            "key": server_key,
            "display_name": _log_transfer_display_name(server_key),
            "days": days,
        })

    return render_template(
        "logs_transfer.html",
        servers_data=servers_data,
        calendar_dates=calendar_dates,
        today=today,
        nas_base_path=NAS_BASE_PATH,
    )


@app.route("/logs-transfer/check-now", methods=["POST"])
@login_required
def logs_transfer_check_now():
    try:
        _run_log_transfer_check(date.today())
        flash("Logs transfer check refreshed.", "success")
    except RuntimeError as e:
        flash(str(e), "danger")
    return redirect(url_for("logs_transfer"))


# ---------- Config Backups (NAS /mnt/nas/data/config_backups health check) ----------
#
# config_backups_nas.sh runs at 15:45 on every SENSEX/IFSC server (see its
# crontab line), rsyncing 7 config/script folders from trading_platform and
# marketdata into /mnt/nas/data/config_backups/<YYYY-MM-DD>/<server>/, then
# deleting anything older than ~2 days. The script logs "N/N successful"
# based only on rsync's own exit code - that doesn't guarantee every file
# that should be there actually was, which is how a day can show "success"
# in the script's own log while quietly dropping a file ops still need
# (Configuration.json has been seen doing this, but it's not the only one
# that could). This check reads the NAS directly and compares the exact
# file list against the last known-good day, instead of trusting that log.
CONFIG_BACKUP_BASE_PATH = "/mnt/nas/data/config_backups"
# Only trading days are shown/checked - Sat/Sun and NSE market holidays
# (ExchangeHoliday) don't get a config backup run at all, so there's nothing
# to check on those days. Today itself is excluded - this is history of
# completed days, not an in-progress one.
CONFIG_BACKUP_HISTORY_WORKING_DAYS = 3
CONFIG_BACKUP_HOLIDAY_EXCHANGE = "NSE"
# Earliest date still present on the NAS when this check was first added -
# anything before it was already rotated out by the script's own cleanup
# step before it could ever be observed, so it's shown as "not tracked"
# rather than a false "missing".
CONFIG_BACKUP_START_DATE = date(2026, 12, 9)
# The backup script itself doesn't run until 15:45 IST (10:15 UTC). If a page
# view is the first thing to check a given day before that time, it will
# correctly find nothing yet - and once that day becomes history, whatever
# was last recorded is permanent. So a day is only allowed to "freeze" once
# it has been checked at/after this cutoff - a check that only ever happened
# before the cutoff gets one more real recheck (while NAS data is still
# recent enough to trust) instead of being stuck as a false "missing".
CONFIG_BACKUP_CUTOFF_UTC_HOUR = 10
CONFIG_BACKUP_CUTOFF_UTC_MINUTE = 15


def _run_config_backup_check(check_date):
    """SSHes into whichever NAS-mounted jump server answers first and lists
    every file each tracked server's config_backups_nas.sh backup actually
    produced that day (across all CONFIG_BACKUP_SUBPATHS folders). A day is
    "ok" only if it contains every file that was present on the most recent
    earlier day this server was "ok" - anything missing relative to that
    baseline marks the day "partial" and is recorded so the gap is visible,
    not just guessed at from one hardcoded filename. Upserts one
    ConfigBackupCheck row per server. Raises RuntimeError if every jump
    server is unreachable."""
    date_dir = f"{CONFIG_BACKUP_BASE_PATH}/{check_date.isoformat()}"
    subpaths_bash = " ".join(f'"{sp}"' for sp in CONFIG_BACKUP_SUBPATHS)
    servers_bash = " ".join(CONFIG_BACKUP_SERVERS)
    script = f'''set -u
SUBPATHS=({subpaths_bash})
for server in {servers_bash}; do
  echo "###SERVER $server"
  sbase="{date_dir}/$server"
  for sp in "${{SUBPATHS[@]}}"; do
    find "$sbase/$sp" -type f -printf "$sp/%P\\n" 2>/dev/null
  done
  echo "###END"
done
'''
    client = _connect_to_nas_jump_host()
    try:
        stdin, stdout, stderr = client.exec_command(script, timeout=30)
        output = stdout.read().decode(errors="replace")
    finally:
        client.close()

    files_by_server = {}
    current_server = None
    current_files = []
    for line in output.splitlines():
        if line.startswith("###SERVER "):
            current_server = line[len("###SERVER "):].strip()
            current_files = []
        elif line == "###END":
            if current_server:
                files_by_server[current_server] = current_files
            current_server = None
        elif current_server is not None and line.strip():
            current_files.append(line.strip())

    for server_key in CONFIG_BACKUP_SERVERS:
        current_list = files_by_server.get(server_key, [])
        current_set = set(current_list)
        total_files = len(current_list)

        baseline_row = (
            ConfigBackupCheck.query
            .filter(
                ConfigBackupCheck.server_key == server_key,
                ConfigBackupCheck.check_date < check_date,
                ConfigBackupCheck.status == "ok",
            )
            .order_by(ConfigBackupCheck.check_date.desc())
            .first()
        )
        baseline_set = baseline_row.file_set if baseline_row else set()
        missing = sorted(baseline_set - current_set)

        if total_files == 0:
            status = "missing"
        elif missing:
            status = "partial"
        else:
            status = "ok"

        row = ConfigBackupCheck.query.filter_by(server_key=server_key, check_date=check_date).first()
        if not row:
            row = ConfigBackupCheck(server_key=server_key, check_date=check_date)
            db.session.add(row)
        row.file_list = "\n".join(current_list)
        row.total_files = total_files
        row.missing_files = "\n".join(missing) if missing else None
        row.status = status
        row.checked_at = datetime.utcnow()

    db.session.commit()


@app.route("/config-backups")
@login_required
def config_backups():
    today = date.today()
    now = datetime.utcnow()

    holiday_dates = {
        h.holiday_date for h in ExchangeHoliday.query.filter_by(exchange=CONFIG_BACKUP_HOLIDAY_EXCHANGE).all()
    }
    calendar_dates = _last_n_working_days(CONFIG_BACKUP_HISTORY_WORKING_DAYS, today - timedelta(days=1), holiday_dates)
    calendar_dates = [d for d in calendar_dates if d >= CONFIG_BACKUP_START_DATE]

    for d in calendar_dates:
        rows_for_date = ConfigBackupCheck.query.filter_by(check_date=d).all()
        cutoff_dt = datetime.combine(d, time(CONFIG_BACKUP_CUTOFF_UTC_HOUR, CONFIG_BACKUP_CUTOFF_UTC_MINUTE))
        if rows_for_date and d != today:
            checked_only_before_cutoff = all(r.checked_at < cutoff_dt for r in rows_for_date)
            if checked_only_before_cutoff and now < cutoff_dt + timedelta(days=2):
                pass  # only ever checked pre-cutoff - allow one real recheck before freezing
            else:
                continue  # already captured once (post-cutoff) - don't let later NAS rotation overwrite real history with a false "missing"
        covered = {r.server_key for r in rows_for_date}
        stale = not rows_for_date or (now - min(r.checked_at for r in rows_for_date)) > timedelta(minutes=10)
        if covered != set(CONFIG_BACKUP_SERVERS) or stale:
            try:
                _run_config_backup_check(d)
            except RuntimeError as e:
                flash(str(e), "danger")
                break  # one jump-host outage will fail every date identically

    rows = ConfigBackupCheck.query.filter(ConfigBackupCheck.check_date.in_(calendar_dates)).all()
    by_server = {key: {} for key in CONFIG_BACKUP_SERVERS}
    for row in rows:
        by_server[row.server_key][row.check_date] = row

    servers_data = []
    for server_key in CONFIG_BACKUP_SERVERS:
        days = []
        for d in calendar_dates:
            row = by_server[server_key].get(d)
            if d < CONFIG_BACKUP_START_DATE:
                cell_status = "not_tracked"
            elif d > today:
                cell_status = "future"
            elif d == today and (not row or row.status != "ok"):
                cell_status = "running"
            elif row:
                cell_status = row.status
            else:
                cell_status = "unknown"
            days.append({"date": d, "row": row, "status": cell_status})
        servers_data.append({
            "key": server_key,
            "display_name": _log_transfer_display_name(server_key),
            "days": days,
        })

    return render_template(
        "config_backups.html",
        servers_data=servers_data,
        calendar_dates=calendar_dates,
        today=today,
        nas_base_path=CONFIG_BACKUP_BASE_PATH,
    )


@app.route("/config-backups/check-now", methods=["POST"])
@login_required
def config_backups_check_now():
    try:
        _run_config_backup_check(date.today())
        flash("Config backups check refreshed.", "success")
    except RuntimeError as e:
        flash(str(e), "danger")
    return redirect(url_for("config_backups"))


# ---------- Market Stats Data (NAS /mnt/nas/data/mkt_stats_data health check) ----------

MKT_STATS_BASE_PATH = "/mnt/nas/data/mkt_stats_data"
MKT_STATS_WINDOW_DAYS = 30


def _run_mkt_stats_check(dates):
    """SSHes into whichever NAS-mounted jump server answers first and, for
    each given date, checks whether the date folder exists and which
    exchange subfolders it contains - then, for each exchange present,
    lists its segment subfolders (fo, tt, etc.). Upserts one MktStatsCheck
    row per (date, exchange). Raises RuntimeError if every jump server is
    unreachable."""
    if not dates:
        return

    script_lines = []
    for d in dates:
        d_str = d.strftime("%Y%m%d")
        date_dir = f"{MKT_STATS_BASE_PATH}/{d_str}"
        script_lines.append(f'if [ -d "{date_dir}" ]; then')
        for exchange in MKT_STATS_EXCHANGES:
            ex_dir = f"{date_dir}/{exchange}"
            script_lines.append(
                f'  if [ -d "{ex_dir}" ]; then '
                f'echo "{d_str}|{exchange}|1|$(ls "{ex_dir}" 2>/dev/null | paste -sd, -)"; '
                f'else echo "{d_str}|{exchange}|0|"; fi'
            )
        script_lines.append("else")
        for exchange in MKT_STATS_EXCHANGES:
            script_lines.append(f'  echo "{d_str}|{exchange}|0|"')
        script_lines.append("fi")
    script = "\n".join(script_lines)

    client = _connect_to_nas_jump_host()
    try:
        stdin, stdout, stderr = client.exec_command(script, timeout=60)
        output = stdout.read().decode(errors="replace")
    finally:
        client.close()

    for line in output.splitlines():
        line = line.rstrip("\n")
        if not line or line.count("|") < 2:
            continue
        parts = line.split("|", 3)
        d_str, exchange, present_raw = parts[0], parts[1], parts[2]
        segments = parts[3] if len(parts) > 3 else ""
        if exchange not in MKT_STATS_EXCHANGES:
            continue
        try:
            check_date = datetime.strptime(d_str, "%Y%m%d").date()
        except ValueError:
            continue

        row = MktStatsCheck.query.filter_by(check_date=check_date, exchange=exchange).first()
        if not row:
            row = MktStatsCheck(check_date=check_date, exchange=exchange)
            db.session.add(row)
        row.present = present_raw == "1"
        row.segments = segments
        row.checked_at = datetime.utcnow()

    db.session.commit()


def _mkt_stats_window(offset):
    today = date.today()
    end_date = today - timedelta(days=offset)
    start_date = end_date - timedelta(days=MKT_STATS_WINDOW_DAYS - 1)
    calendar_dates = [start_date + timedelta(days=i) for i in range(MKT_STATS_WINDOW_DAYS)]
    return today, start_date, end_date, calendar_dates


@app.route("/mkt-stats-transfer")
@login_required
def mkt_stats_transfer():
    offset = request.args.get("offset", default=0, type=int)
    today, start_date, end_date, calendar_dates = _mkt_stats_window(offset)

    def _load_cache():
        return {
            (row.check_date, row.exchange): row
            for row in MktStatsCheck.query.filter(
                MktStatsCheck.check_date >= start_date, MktStatsCheck.check_date <= end_date
            ).all()
        }

    cache = _load_cache()
    holidays = _all_exchange_holidays()

    # History doesn't change once written, so only dates we've never checked
    # (or the last couple of days, which may still be mid-transfer) get a
    # fresh SSH check - everything older is served straight from the cache.
    now = datetime.utcnow()
    dates_needing_check = []
    for d in calendar_dates:
        if d > today or d.weekday() >= 5 or d in holidays:
            continue
        rows_for_date = [cache.get((d, ex)) for ex in MKT_STATS_EXCHANGES]
        if not all(rows_for_date):
            dates_needing_check.append(d)
        elif (today - d).days <= RECENT_RECHECK_DAYS and (now - min(r.checked_at for r in rows_for_date)) > timedelta(minutes=10):
            dates_needing_check.append(d)

    if dates_needing_check:
        try:
            _run_mkt_stats_check(dates_needing_check)
            cache = _load_cache()
        except RuntimeError as e:
            flash(str(e), "danger")

    exchanges_data = []
    for exchange in MKT_STATS_EXCHANGES:
        days = []
        for d in calendar_dates:
            row = cache.get((d, exchange))
            if d > today:
                cell_status = "future"
            elif d.weekday() >= 5:
                cell_status = "weekend"
            elif d in holidays:
                cell_status = "holiday"
            elif d == today and not (row and row.present):
                cell_status = "running"
            elif row:
                cell_status = "ok" if row.present else "missing"
            else:
                cell_status = "unknown"
            days.append({"date": d, "row": row, "status": cell_status, "holiday_label": ", ".join(holidays.get(d, []))})
        exchanges_data.append({"name": exchange, "days": days})

    return render_template(
        "mkt_stats_transfer.html",
        exchanges_data=exchanges_data,
        calendar_dates=calendar_dates,
        today=today,
        offset=offset,
        base_path=MKT_STATS_BASE_PATH,
    )


@app.route("/mkt-stats-transfer/check-now", methods=["POST"])
@login_required
def mkt_stats_transfer_check_now():
    offset = request.form.get("offset", default=0, type=int)
    today, start_date, end_date, calendar_dates = _mkt_stats_window(offset)
    dates = [d for d in calendar_dates if d <= today]
    try:
        _run_mkt_stats_check(dates)
        flash("Market stats data check refreshed.", "success")
    except RuntimeError as e:
        flash(str(e), "danger")
    return redirect(url_for("mkt_stats_transfer", offset=offset))


# ---------- Capture Data (NAS /mnt/nas/data/capture health check) ----------

CAPTURE_BASE_PATH = "/mnt/nas/data/capture"


def _run_capture_check(feed_key, dates):
    """SSHes into whichever NAS-mounted jump server answers first and, for
    the given feed and dates, checks whether each date folder exists and
    counts how many files it contains. Upserts one CaptureCheck row per
    date. Raises RuntimeError if every jump server is unreachable."""
    if not dates:
        return

    script_lines = []
    for d in dates:
        d_str = d.strftime("%Y%m%d")
        path = f"{CAPTURE_BASE_PATH}/{feed_key}/{d_str}"
        script_lines.append(
            f'if [ -d "{path}" ]; then echo "{d_str}|1|$(find "{path}" -type f 2>/dev/null | wc -l)"; '
            f'else echo "{d_str}|0|0"; fi'
        )
    script = "\n".join(script_lines)

    client = _connect_to_nas_jump_host()
    try:
        stdin, stdout, stderr = client.exec_command(script, timeout=60)
        output = stdout.read().decode(errors="replace")
    finally:
        client.close()

    for line in output.splitlines():
        line = line.strip()
        if not line or line.count("|") < 2:
            continue
        d_str, present_raw, count_raw = line.split("|", 2)
        try:
            check_date = datetime.strptime(d_str, "%Y%m%d").date()
            file_count = int(count_raw)
        except ValueError:
            continue

        row = CaptureCheck.query.filter_by(feed_key=feed_key, check_date=check_date).first()
        if not row:
            row = CaptureCheck(feed_key=feed_key, check_date=check_date)
            db.session.add(row)
        row.present = present_raw == "1"
        row.file_count = file_count
        row.checked_at = datetime.utcnow()

    db.session.commit()


def _run_capture_check_all_feeds(dates):
    """Same as _run_capture_check, but checks every feed in CAPTURE_FEEDS for
    the given dates in a single SSH session - used by the Alerts page, which
    needs a cross-feed picture rather than one feed at a time."""
    if not dates:
        return

    script_lines = []
    for feed_key in CAPTURE_FEEDS:
        for d in dates:
            d_str = d.strftime("%Y%m%d")
            path = f"{CAPTURE_BASE_PATH}/{feed_key}/{d_str}"
            script_lines.append(
                f'if [ -d "{path}" ]; then echo "{feed_key}|{d_str}|1|$(find "{path}" -type f 2>/dev/null | wc -l)"; '
                f'else echo "{feed_key}|{d_str}|0|0"; fi'
            )
    script = "\n".join(script_lines)

    client = _connect_to_nas_jump_host()
    try:
        stdin, stdout, stderr = client.exec_command(script, timeout=90)
        output = stdout.read().decode(errors="replace")
    finally:
        client.close()

    for line in output.splitlines():
        line = line.strip()
        if not line or line.count("|") < 3:
            continue
        feed_key, d_str, present_raw, count_raw = line.split("|", 3)
        if feed_key not in CAPTURE_FEEDS:
            continue
        try:
            check_date = datetime.strptime(d_str, "%Y%m%d").date()
            file_count = int(count_raw)
        except ValueError:
            continue

        row = CaptureCheck.query.filter_by(feed_key=feed_key, check_date=check_date).first()
        if not row:
            row = CaptureCheck(feed_key=feed_key, check_date=check_date)
            db.session.add(row)
        row.present = present_raw == "1"
        row.file_count = file_count
        row.checked_at = datetime.utcnow()

    db.session.commit()


def _capture_resolve_month(year, month):
    today = date.today()
    if (year, month) > (today.year, today.month):
        return today.year, today.month
    return year, month


@app.route("/capture-data")
@login_required
def capture_data():
    feed = request.args.get("feed", CAPTURE_FEEDS[0])
    if feed not in CAPTURE_FEEDS:
        feed = CAPTURE_FEEDS[0]

    today = date.today()
    year, month = _capture_resolve_month(
        request.args.get("year", default=today.year, type=int),
        request.args.get("month", default=today.month, type=int),
    )
    first_of_month = date(year, month, 1)
    days_in_month = calendar.monthrange(year, month)[1]
    last_of_month = date(year, month, days_in_month)

    def _load_cache():
        return {
            row.check_date: row
            for row in CaptureCheck.query.filter(
                CaptureCheck.feed_key == feed,
                CaptureCheck.check_date >= first_of_month,
                CaptureCheck.check_date <= last_of_month,
            ).all()
        }

    cache = _load_cache()

    # History doesn't change once written, so only dates we've never checked
    # (or the last couple of days, which may still be mid-transfer) get a
    # fresh SSH check - everything older is served straight from the cache.
    now = datetime.utcnow()
    dates_needing_check = []
    for day in range(1, days_in_month + 1):
        d = date(year, month, day)
        if d > today:
            continue
        row = cache.get(d)
        if not row:
            dates_needing_check.append(d)
        elif (today - d).days <= RECENT_RECHECK_DAYS and (now - row.checked_at) > timedelta(minutes=10):
            dates_needing_check.append(d)

    if dates_needing_check:
        try:
            _run_capture_check(feed, dates_needing_check)
            cache = _load_cache()
        except RuntimeError as e:
            flash(str(e), "danger")

    holidays = _all_exchange_holidays()

    weeks = []
    for week in calendar.Calendar(firstweekday=6).monthdatescalendar(year, month):
        week_cells = []
        for d in week:
            if d.month != month:
                week_cells.append(None)
                continue
            row = cache.get(d)
            if d > today:
                cell_status = "future"
            elif d.weekday() >= 5:
                cell_status = "weekend"
            elif d in holidays:
                cell_status = "holiday"
            elif d == today and not (row and row.present):
                cell_status = "running"
            elif row:
                cell_status = "ok" if row.present else "missing"
            else:
                cell_status = "unknown"
            week_cells.append({
                "date": d, "row": row, "status": cell_status,
                "holiday_label": ", ".join(holidays.get(d, [])),
            })
        weeks.append(week_cells)

    prev_month_date = first_of_month - timedelta(days=1)
    next_month_date = last_of_month + timedelta(days=1)
    has_next = (next_month_date.year, next_month_date.month) <= (today.year, today.month)

    return render_template(
        "capture_data.html",
        feeds=CAPTURE_FEEDS,
        feed=feed,
        year=year,
        month=month,
        month_label=first_of_month.strftime("%B %Y"),
        weeks=weeks,
        today=today,
        prev_year=prev_month_date.year,
        prev_month=prev_month_date.month,
        next_year=next_month_date.year,
        next_month=next_month_date.month,
        has_next=has_next,
        base_path=CAPTURE_BASE_PATH,
    )


@app.route("/capture-data/check-now", methods=["POST"])
@login_required
def capture_data_check_now():
    feed = request.form.get("feed", CAPTURE_FEEDS[0])
    if feed not in CAPTURE_FEEDS:
        feed = CAPTURE_FEEDS[0]
    today = date.today()
    year, month = _capture_resolve_month(
        request.form.get("year", default=today.year, type=int),
        request.form.get("month", default=today.month, type=int),
    )
    days_in_month = calendar.monthrange(year, month)[1]
    dates = [date(year, month, day) for day in range(1, days_in_month + 1) if date(year, month, day) <= today]
    try:
        _run_capture_check(feed, dates)
        flash("Capture data check refreshed.", "success")
    except RuntimeError as e:
        flash(str(e), "danger")
    return redirect(url_for("capture_data", feed=feed, year=year, month=month))


# ---------- Alerts (rolled-up missing-data feed across Logs Transfer, Market
# Stats Data, and Capture Data) ----------

ALERTS_LOOKBACK_DAYS = 4  # enough calendar days to cover a weekend/holiday gap


def _alerts_relevant_dates():
    """Short recent lookback used only for the nav badge count - the Alerts
    page itself lets you browse any month instead (see _alerts_resolve_month /
    _alerts_dates_for_month)."""
    today = date.today()
    holidays = _all_exchange_holidays()
    lookback_dates = [today - timedelta(days=i) for i in range(ALERTS_LOOKBACK_DAYS)]
    return [d for d in lookback_dates if d.weekday() < 5 and d not in holidays]


def _alerts_resolve_month(year, month):
    today = date.today()
    if (year, month) > (today.year, today.month):
        return today.year, today.month
    return year, month


def _alerts_dates_for_month(year, month):
    """All business days (weekends and exchange holidays excluded) in the
    given month, up to today if it's the current month."""
    today = date.today()
    holidays = _all_exchange_holidays()
    days_in_month = calendar.monthrange(year, month)[1]
    last_day = min(days_in_month, today.day) if (year, month) == (today.year, today.month) else days_in_month
    all_dates = [date(year, month, day) for day in range(1, last_day + 1)]
    return [d for d in all_dates if d.weekday() < 5 and d not in holidays]


def _refresh_alerts_data(relevant_dates):
    """Makes sure each relevant date has full, reasonably fresh coverage
    across all three NAS checks before the Alerts page reads from the DB -
    mirrors the staleness rule each individual page already uses (an
    unchecked date always gets checked; today/yesterday get rechecked if the
    last check is more than 10 minutes old)."""
    today = date.today()
    now = datetime.utcnow()

    def _is_stale(rows, d):
        if not rows:
            return True
        return (today - d).days <= RECENT_RECHECK_DAYS and (now - min(r.checked_at for r in rows)) > timedelta(minutes=10)

    for d in relevant_dates:
        if d < LOG_TRANSFER_START_DATE:
            continue
        rows = LogTransferCheck.query.filter_by(check_date=d).all()
        if {r.server_key for r in rows} != set(LOG_TRANSFER_SERVERS) or _is_stale(rows, d):
            try:
                _run_log_transfer_check(d)
            except RuntimeError as e:
                flash(str(e), "danger")

    mkt_dates_needed = [
        d for d in relevant_dates
        if {r.exchange for r in MktStatsCheck.query.filter_by(check_date=d).all()} != set(MKT_STATS_EXCHANGES)
        or _is_stale(MktStatsCheck.query.filter_by(check_date=d).all(), d)
    ]
    if mkt_dates_needed:
        try:
            _run_mkt_stats_check(mkt_dates_needed)
        except RuntimeError as e:
            flash(str(e), "danger")

    cap_dates_needed = [
        d for d in relevant_dates
        if {r.feed_key for r in CaptureCheck.query.filter_by(check_date=d).all()} != set(CAPTURE_FEEDS)
        or _is_stale(CaptureCheck.query.filter_by(check_date=d).all(), d)
    ]
    if cap_dates_needed:
        try:
            _run_capture_check_all_feeds(cap_dates_needed)
        except RuntimeError as e:
            flash(str(e), "danger")


def _collect_alert_items(relevant_dates):
    """Returns the three alert types separately (not merged into one feed) so
    each can be rendered as its own properly-columned table: Logs Transfer
    errors, Market Stats Data gaps, and Capture Data gaps. Today is never
    flagged here - the trading day isn't over yet, so an empty folder just
    means the transfer hasn't run yet, not that it was missed."""
    if not relevant_dates:
        return {"logs_transfer": [], "mkt_stats": [], "capture": []}
    today = date.today()

    logs_transfer_items = [
        {
            "date": row.check_date,
            "server": _log_transfer_display_name(row.server_key),
            "mkt_file_count": row.mkt_file_count,
            "oms_file_count": row.oms_file_count,
            "status": row.status,
        }
        for row in LogTransferCheck.query.filter(LogTransferCheck.check_date.in_(relevant_dates)).all()
        if row.status in ("missing", "partial") and row.check_date >= LOG_TRANSFER_START_DATE and row.check_date != today
    ]
    logs_transfer_items.sort(key=lambda r: (r["date"], r["server"]), reverse=True)

    mkt_stats_items = [
        {"date": row.check_date, "exchange": row.exchange}
        for row in MktStatsCheck.query.filter(MktStatsCheck.check_date.in_(relevant_dates)).all()
        if not row.present and row.check_date != today
    ]
    mkt_stats_items.sort(key=lambda r: (r["date"], r["exchange"]), reverse=True)

    capture_items = [
        {"date": row.check_date, "feed": row.feed_key.upper()}
        for row in CaptureCheck.query.filter(CaptureCheck.check_date.in_(relevant_dates)).all()
        if not row.present and row.check_date != today
    ]
    capture_items.sort(key=lambda r: (r["date"], r["feed"]), reverse=True)

    return {
        "logs_transfer": logs_transfer_items,
        "mkt_stats": mkt_stats_items,
        "capture": capture_items,
    }


@app.route("/alerts")
@login_required
def alerts():
    today = date.today()
    year, month = _alerts_resolve_month(
        request.args.get("year", default=today.year, type=int),
        request.args.get("month", default=today.month, type=int),
    )
    relevant_dates = _alerts_dates_for_month(year, month)
    _refresh_alerts_data(relevant_dates)
    alerts_by_type = _collect_alert_items(relevant_dates)
    total_count = sum(len(v) for v in alerts_by_type.values())

    first_of_month = date(year, month, 1)
    days_in_month = calendar.monthrange(year, month)[1]
    prev_month_date = first_of_month - timedelta(days=1)
    next_month_date = date(year, month, days_in_month) + timedelta(days=1)
    has_next = (next_month_date.year, next_month_date.month) <= (today.year, today.month)

    return render_template(
        "alerts.html",
        alerts_by_type=alerts_by_type,
        total_count=total_count,
        year=year,
        month=month,
        month_label=first_of_month.strftime("%B %Y"),
        prev_year=prev_month_date.year,
        prev_month=prev_month_date.month,
        next_year=next_month_date.year,
        next_month=next_month_date.month,
        has_next=has_next,
    )


# ---------- NAS2 Storage Monitoring (/mnt/nas, the 172.16.4.21 NAS2 share) ----------
#
# Implements the read-only parts of the NAS2 Data Retention & Storage
# Monitoring policy (Confluence): overall usage + the 70/75/85% alert
# levels, a per-folder size breakdown for the 4 documented folders, and a
# cleanup-candidate list for a human (the Data Owner) to act on. This app
# never deletes, archives, or moves anything on the NAS itself.
#
# du/find over a 229TB+ NFS share are far too slow to run inline on a page
# view (confirmed live: capture/mkt_stats_data/daily_logs each take well
# over a minute) - every check here runs in a background thread kicked off
# by "Check Now", and the page just renders whatever's currently cached.

NAS_DATA_PATH = "/mnt/nas/data"
NAS_DU_TIMEOUT_SECONDS = 300

NAS_ALERT_THRESHOLDS = [(85, "escalate"), (75, "critical"), (70, "warning")]

# "capture" and "mkt_stats_data" both use 24 months per section 6's text -
# section 3's table says 60 months for mkt_stats_data, which is treated as
# the stale/wrong value here (confirmed with the user 2026-11-30).
NAS_CLEANUP_RETENTION_DAYS = {
    "capture": 24 * 30,
    "mkt_stats_data": 24 * 30,
    "contracts": 60 * 30,
}
# daily_logs doesn't get the general multi-year treatment above - section 10
# carves out a much shorter 30-day retention for the specific log/CSV
# patterns it names, and that's the only daily_logs rule this feature
# automates (candidate-listing only, same as everything else here).
DAILY_LOGS_RETENTION_DAYS = 30

_nas_check_lock = threading.Lock()
_nas_check_running = False
_nas_check_error = None


def _nas_alert_level(pct_used):
    for threshold, level in NAS_ALERT_THRESHOLDS:
        if pct_used >= threshold:
            return level
    return "ok"


def _run_nas_storage_check():
    """SSHes into the NAS jump host, reads df for /mnt/nas and du -sb for
    each of the 4 policy-documented top-level folders, and overwrites the
    single cached NasStorageCheck row. Raises RuntimeError if every jump
    server is unreachable."""
    client = _connect_to_nas_jump_host()
    try:
        stdin, stdout, stderr = client.exec_command(
            "df -B1 --output=size,used,avail /mnt/nas | tail -1", timeout=30
        )
        total_bytes, used_bytes, free_bytes = (int(p) for p in stdout.read().decode().split()[:3])

        folder_bytes = {}
        for folder in NAS_STORAGE_FOLDERS:
            cmd = f"timeout {NAS_DU_TIMEOUT_SECONDS} du -sb {NAS_DATA_PATH}/{folder} 2>/dev/null | cut -f1"
            stdin, stdout, stderr = client.exec_command(cmd, timeout=NAS_DU_TIMEOUT_SECONDS + 30)
            out = stdout.read().decode().strip()
            folder_bytes[folder] = int(out) if out.isdigit() else None
    finally:
        client.close()

    row = NasStorageCheck.query.first()
    if not row:
        row = NasStorageCheck()
        db.session.add(row)
    row.checked_at = datetime.utcnow()
    row.total_bytes = total_bytes
    row.used_bytes = used_bytes
    row.free_bytes = free_bytes
    row.daily_logs_bytes = folder_bytes["daily_logs"]
    row.capture_bytes = folder_bytes["capture"]
    row.mkt_stats_data_bytes = folder_bytes["mkt_stats_data"]
    row.contracts_bytes = folder_bytes["contracts"]
    db.session.commit()


_NAS_DATE_RE = re.compile(r"^\d{8}$")


def _build_data_presence_script():
    """One combined bash script (single SSH round trip) that lists each
    category's own date-named folders/files and picks the oldest/newest -
    cheap (just `ls` + `sort`, no per-file stat), so this runs synchronously
    on every page view rather than needing the slow background check."""
    # A folder/filename being 8 digits doesn't mean it's a real calendar
    # date (e.g. a stray "20262605" - month 26 - was found sorting in as a
    # bogus "newest" date before this was added) - this pattern rules out
    # impossible months/days so garbage like that can't win head/tail sort.
    date8 = r"(19|20)[0-9]{2}(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])"
    return f'''set -u
DATE8='{date8}'

for feed in {" ".join(CAPTURE_FEEDS)}; do
  dates=$(ls "{NAS_DATA_PATH}/capture/$feed/" 2>/dev/null | grep -E "^${{DATE8}}$" | sort)
  o=$(echo "$dates" | head -1)
  n=$(echo "$dates" | tail -1)
  echo "CAPTURE|$feed|$o|$n"
done

find "{NAS_DATA_PATH}/mkt_stats_data" -mindepth 2 -maxdepth 2 -type d 2>/dev/null | while IFS= read -r p; do
  d=$(basename "$(dirname "$p")")
  if ! echo "$d" | grep -qE "^${{DATE8}}$"; then continue; fi
  ex=$(basename "$p")
  echo "MKTSTATS|$ex|$d"
done

# contracts/<exchange>/<YYYYMMDD>/ - same shape as capture, but the real
# exchange list isn't fixed (there's a stray "ifse" duplicate of "ifsc" and
# other oddities like all_contracts/OLD/upload/testfile2) - discovered
# live rather than hardcoded, so nothing here is silently hidden either.
for entry in $(ls "{NAS_DATA_PATH}/contracts/" 2>/dev/null); do
  dates=$(ls "{NAS_DATA_PATH}/contracts/$entry/" 2>/dev/null | grep -E "^${{DATE8}}$" | sort)
  o=$(echo "$dates" | head -1)
  n=$(echo "$dates" | tail -1)
  echo "CONTRACTS|$entry|$o|$n"
done

for entry in $(ls "{NAS_DATA_PATH}/daily_logs/" 2>/dev/null); do
  if [ "$entry" = "bse-bolt-backups" ]; then continue; fi
  base="{NAS_DATA_PATH}/daily_logs/$entry"

  if [ -d "$base/GW_log" ]; then
    dates=$(ls "$base/GW_log/" 2>/dev/null | grep -E "^${{DATE8}}$" | sort)
    o=$(echo "$dates" | head -1)
    n=$(echo "$dates" | tail -1)
    echo "GWLOG|$entry|$o|$n"
    continue
  fi

  # Older/flat-layout folders (e.g. sensex-*/ifsc-*, or oddities like MOCK/
  # NSE_BACKUP_51/nse_mkt_capture_server) aren't described by section 10 at
  # all, so no cleanup-candidate rule applies here - but they still get
  # listed (best-effort date range from any YYYYMMDD in a filename/folder
  # name 2 levels down) so nothing under daily_logs/ is silently hidden.
  dates=$(find "$base" -maxdepth 2 2>/dev/null | grep -oE "${{DATE8}}" | sort)
  o=$(echo "$dates" | head -1)
  n=$(echo "$dates" | tail -1)
  echo "OTHER|$entry|$o|$n"
done

bdates=$(ls "{NAS_DATA_PATH}/daily_logs/bse-bolt-backups/" 2>/dev/null | grep -oE '[0-9]{{2}}-[0-9]{{2}}-[0-9]{{4}}' | sort -t'-' -k3,3 -k2,2 -k1,1)
bo=$(echo "$bdates" | head -1)
bn=$(echo "$bdates" | tail -1)
echo "BSEBOLT||$bo|$bn"
'''


def _ymd_to_iso(raw):
    """'20261127' -> '2026-11-27'. Returns None for anything that isn't a
    real calendar date (blank ls output, stray non-date entries like a
    build number that happens to be 8 digits)."""
    if not raw or not _NAS_DATE_RE.match(raw):
        return None
    try:
        return datetime.strptime(raw, "%Y%m%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def _dmy_to_iso(raw):
    """'13-04-2026' -> '2026-04-13'. Returns None if blank/malformed."""
    if not raw or len(raw.split("-")) != 3:
        return None
    d, m, y = raw.split("-")
    return f"{y}-{m}-{d}"


def _run_nas_data_presence_check():
    """Fast, synchronous (runs on every /nas-storage page view): lists each
    category's own date-named folders/files to find the oldest and newest
    date actually present, and overwrites NasDataPresence accordingly.
    Raises RuntimeError if every jump server is unreachable."""
    client = _connect_to_nas_jump_host()
    try:
        stdin, stdout, stderr = client.exec_command(_build_data_presence_script(), timeout=60)
        output = stdout.read().decode(errors="replace")
    finally:
        client.close()

    rows = []
    gw_log_dates = []
    mkt_stats_dates_by_exchange = {}
    contracts_dates = []
    for line in output.splitlines():
        parts = line.strip().split("|")
        if not parts:
            continue
        kind = parts[0]
        if kind == "CAPTURE" and len(parts) == 4:
            sub, oldest, newest = parts[1], _ymd_to_iso(parts[2]), _ymd_to_iso(parts[3])
            if oldest and newest:
                rows.append(("capture", sub, oldest, newest))
        elif kind == "CONTRACTS" and len(parts) == 4:
            sub, oldest, newest = parts[1], _ymd_to_iso(parts[2]), _ymd_to_iso(parts[3])
            # Always listed, even with no recognizable date (all_contracts/
            # OLD/upload/testfile2 etc. aren't exchange-dated folders), so
            # nothing under contracts/ is silently hidden either.
            rows.append(("contracts", sub, oldest, newest))
            if oldest and newest:
                contracts_dates.append((oldest, newest))
        elif kind == "MKTSTATS" and len(parts) == 3:
            exchange, iso_date = parts[1], _ymd_to_iso(parts[2])
            if iso_date:
                mkt_stats_dates_by_exchange.setdefault(exchange, []).append(iso_date)
        elif kind == "GWLOG" and len(parts) == 4:
            sub, oldest, newest = parts[1], _ymd_to_iso(parts[2]), _ymd_to_iso(parts[3])
            # Always listed, even when GW_log itself is empty so far (the
            # server's other trading folders still show up in Cleanup
            # Candidates) - nothing under daily_logs/ should be silently
            # dropped just because one specific subfolder has no data yet.
            rows.append(("daily_logs", f"{sub} / GW_log", oldest, newest))
            if oldest and newest:
                gw_log_dates.append((oldest, newest))
        elif kind == "OTHER" and len(parts) == 4:
            sub = parts[1]
            oldest, newest = _ymd_to_iso(parts[2]), _ymd_to_iso(parts[3])
            # Always listed, even with no recognizable date, so every real
            # folder under daily_logs/ shows up somewhere on the page.
            rows.append(("daily_logs", sub, oldest, newest))
        elif kind == "BSEBOLT" and len(parts) == 4:
            oldest, newest = _dmy_to_iso(parts[2]), _dmy_to_iso(parts[3])
            if oldest and newest:
                rows.append(("daily_logs", "bse-bolt-backups", oldest, newest))

    if gw_log_dates:
        rows.append(("daily_logs", "GW_log (all servers)", min(o for o, n in gw_log_dates), max(n for o, n in gw_log_dates)))

    if contracts_dates:
        rows.append(("contracts", "(all exchanges)", min(o for o, n in contracts_dates), max(n for o, n in contracts_dates)))

    all_mkt_stats_dates = []
    for exchange, dates in sorted(mkt_stats_dates_by_exchange.items()):
        rows.append(("mkt_stats_data", exchange, min(dates), max(dates)))
        all_mkt_stats_dates.extend(dates)
    if all_mkt_stats_dates:
        rows.append(("mkt_stats_data", "(all exchanges)", min(all_mkt_stats_dates), max(all_mkt_stats_dates)))

    NasDataPresence.query.delete()
    for category, subgroup, oldest, newest in rows:
        db.session.add(NasDataPresence(
            category=category, subgroup=subgroup, oldest_date=oldest, newest_date=newest,
            checked_at=datetime.utcnow(),
        ))
    db.session.commit()


def _scan_folder_candidates(client, path, retention_days, timeout):
    """Runs one find over `path` for files older than retention_days using
    an already-open SSH client, returns (file_count, total_bytes)."""
    cmd = (
        f"timeout {timeout} find {path} -type f -mtime +{retention_days} -printf '%s\\n' 2>/dev/null "
        f"| awk '{{c++; s+=$1}} END {{print c+0, s+0}}'"
    )
    stdin, stdout, stderr = client.exec_command(cmd, timeout=timeout + 30)
    parts = stdout.read().decode().strip().split()
    if len(parts) == 2:
        return int(parts[0]), int(parts[1])
    return 0, 0


def _build_daily_logs_scan_script(retention_days):
    """One combined bash script (single SSH round trip) implementing
    section 10 of the NAS2 policy. Server folders are discovered live, not
    hardcoded - only ones with the newer GW_log/prod_trading/mock_trading/
    paper_trading layout are covered (confirmed live: the older ifsc-*/
    sensex-* folders are just flat mkt/oms and aren't described by section
    10 at all, so they're skipped rather than guessed at). mirim_csv only
    exists under prod_trading. ConfigurationFile is never touched."""
    return f'''set -u
for entry in $(ls {NAS_DATA_PATH}/daily_logs/); do
  if [ "$entry" = "bse-bolt-backups" ]; then continue; fi
  base="{NAS_DATA_PATH}/daily_logs/$entry"
  if [ ! -d "$base/GW_log" ]; then continue; fi

  gw_out=$(find "$base/GW_log" -type f -mtime +{retention_days} -printf '%s\\n' 2>/dev/null | awk '{{c++; s+=$1}} END {{print c+0, s+0}}')
  echo "GWLOG|$entry|$gw_out"

  for sub in prod_trading mock_trading paper_trading; do
    oms_out=$(find "$base/$sub/oms" -type f -mtime +{retention_days} \\( -iname '*ExchangeAdapter*' -o -iname '*VittaQuant_Application*' -o -iname '*Strategy_Output*' \\) -printf '%s\\n' 2>/dev/null | awk '{{c++; s+=$1}} END {{print c+0, s+0}}')
    echo "OMS|$entry|$sub|$oms_out"

    mkt_out=$(find "$base/$sub/mkt" -type f -mtime +{retention_days} -iname '*Strategy_Output*.gz' -printf '%s\\n' 2>/dev/null | awk '{{c++; s+=$1}} END {{print c+0, s+0}}')
    echo "MKT|$entry|$sub|$mkt_out"

    if [ "$sub" = "prod_trading" ]; then
      mirim_out=$(find "$base/$sub/mirim_csv" -type f -mtime +{retention_days} -iname '*mirim_gaps*.csv' -printf '%s\\n' 2>/dev/null | awk '{{c++; s+=$1}} END {{print c+0, s+0}}')
      echo "MIRIM|$entry|$sub|$mirim_out"
    fi
  done
done

bse_out=$(find {NAS_DATA_PATH}/daily_logs/bse-bolt-backups -type f -mtime +{retention_days} -printf '%s\\n' 2>/dev/null | awk '{{c++; s+=$1}} END {{print c+0, s+0}}')
echo "BSEBOLT||$bse_out"
'''


def _run_nas_cleanup_candidate_check():
    """Rebuilds every NasCleanupCandidate row from scratch against the live
    NAS - daily_logs via section 10's 30-day rule, capture/mkt_stats_data/
    contracts via a flat whole-folder age cutoff. Raises RuntimeError if
    every jump server is unreachable."""
    client = _connect_to_nas_jump_host()
    rows = []
    try:
        script = _build_daily_logs_scan_script(DAILY_LOGS_RETENTION_DAYS)
        stdin, stdout, stderr = client.exec_command(script, timeout=600)
        output = stdout.read().decode(errors="replace")

        sub_labels = {"OMS": "oms", "MKT": "mkt", "MIRIM": "mirim_csv"}
        for line in output.splitlines():
            parts = line.strip().split("|")
            if not parts or not parts[0]:
                continue
            if parts[0] == "GWLOG" and len(parts) == 3:
                entry, counts = parts[1], parts[2].split()
                if len(counts) == 2 and int(counts[0]) > 0:
                    rows.append(("daily_logs", f"{entry} / GW_log", DAILY_LOGS_RETENTION_DAYS, int(counts[0]), int(counts[1])))
            elif parts[0] in sub_labels and len(parts) == 4:
                entry, sub, counts = parts[1], parts[2], parts[3].split()
                if len(counts) == 2 and int(counts[0]) > 0:
                    label = f"{entry} / {sub}/{sub_labels[parts[0]]}"
                    rows.append(("daily_logs", label, DAILY_LOGS_RETENTION_DAYS, int(counts[0]), int(counts[1])))
            elif parts[0] == "BSEBOLT" and len(parts) == 3:
                counts = parts[2].split()
                if len(counts) == 2:
                    rows.append(("daily_logs", "bse-bolt-backups", DAILY_LOGS_RETENTION_DAYS, int(counts[0]), int(counts[1])))

        for category, retention_days in NAS_CLEANUP_RETENTION_DAYS.items():
            count, size = _scan_folder_candidates(client, f"{NAS_DATA_PATH}/{category}", retention_days, timeout=NAS_DU_TIMEOUT_SECONDS)
            rows.append((category, "", retention_days, count, size))
    finally:
        client.close()

    NasCleanupCandidate.query.delete()
    for category, subgroup, retention_days, file_count, total_bytes in rows:
        db.session.add(NasCleanupCandidate(
            category=category, subgroup=subgroup, retention_days=retention_days,
            file_count=file_count, total_bytes=total_bytes, checked_at=datetime.utcnow(),
        ))
    db.session.commit()


@app.route("/nas-storage")
@login_required
def nas_storage():
    view = request.args.get("view", "nas")
    if view not in ("nas", "scripts"):
        view = "nas"

    if view == "scripts":
        server_key = request.args.get("server") or next(iter(SERVER_STORAGE_TARGETS), None)
        server_error = None
        if server_key and server_key in SERVER_STORAGE_TARGETS:
            try:
                _run_script_run_status_check(server_key)
            except RuntimeError as e:
                server_error = str(e)
        target = SERVER_STORAGE_TARGETS.get(server_key)
        today = date.today()
        script_days = [(today - timedelta(days=i)).isoformat() for i in range(SCRIPT_RUN_LOOKBACK_DAYS + 1)]
        status_by_day = {}
        if server_key:
            rows = ScriptRunStatus.query.filter_by(server_key=server_key).all()
            for r in rows:
                status_by_day.setdefault(r.run_date, {})[r.script_key] = r
        return render_template(
            "nas_storage.html",
            view=view,
            server_targets=SERVER_STORAGE_TARGETS,
            server_key=server_key,
            server_target=target,
            server_error=server_error,
            script_days=script_days,
            script_status_by_day=status_by_day,
        )

    try:
        _run_nas_data_presence_check()
    except RuntimeError as e:
        flash(f"Couldn't refresh data-present dates: {e}", "warning")

    storage = NasStorageCheck.query.first()
    candidates = NasCleanupCandidate.query.order_by(
        NasCleanupCandidate.category, NasCleanupCandidate.subgroup
    ).all()
    candidates_by_category = {folder: [] for folder in NAS_STORAGE_FOLDERS}
    for c in candidates:
        candidates_by_category.setdefault(c.category, []).append(c)

    presence = NasDataPresence.query.order_by(NasDataPresence.category, NasDataPresence.subgroup).all()
    presence_by_category = {folder: [] for folder in NAS_STORAGE_FOLDERS}
    for p in presence:
        presence_by_category.setdefault(p.category, []).append(p)

    # One simple summary per documented folder (size/candidates/date-range
    # rolled up into a single line) so the page reads at a glance - the
    # exhaustive per-server/per-feed/per-exchange breakdowns stay available,
    # just tucked behind a "show details" toggle in the template.
    category_summary = {}
    for folder in NAS_STORAGE_FOLDERS:
        cand_items = candidates_by_category.get(folder, [])
        dated = [p for p in presence_by_category.get(folder, []) if p.oldest_date and p.newest_date]
        category_summary[folder] = {
            "candidate_files": sum(c.file_count for c in cand_items),
            "candidate_bytes": sum(c.total_bytes for c in cand_items),
            "retention_days": cand_items[0].retention_days if cand_items else None,
            "oldest": min((p.oldest_date for p in dated), default=None),
            "newest": max((p.newest_date for p in dated), default=None),
        }

    return render_template(
        "nas_storage.html",
        view=view,
        storage=storage,
        alert_level=_nas_alert_level(storage.pct_used) if storage else None,
        candidates_by_category=candidates_by_category,
        presence_by_category=presence_by_category,
        category_summary=category_summary,
        storage_folders=NAS_STORAGE_FOLDERS,
        running=_nas_check_running,
        error=_nas_check_error,
        server_targets=SERVER_STORAGE_TARGETS,
    )


@app.route("/nas-storage/check-now", methods=["POST"])
@login_required
def nas_storage_check_now():
    global _nas_check_running
    with _nas_check_lock:
        if _nas_check_running:
            flash("A check is already running in the background - give it a few minutes.", "warning")
            return redirect(url_for("nas_storage"))
        _nas_check_running = True

    def _worker():
        global _nas_check_running, _nas_check_error
        try:
            with app.app_context():
                _run_nas_storage_check()
                _run_nas_cleanup_candidate_check()
            _nas_check_error = None
        except Exception as e:
            _nas_check_error = str(e)
        finally:
            _nas_check_running = False

    threading.Thread(target=_worker, daemon=True).start()
    flash("NAS2 check started in the background (du over this share is slow) - refresh in a few minutes.", "success")
    return redirect(url_for("nas_storage"))


# ---------- Server-side storage (the "Servers" side of Data Retention & Cleanup) ----------
#
# Separate from the NAS2 section above: this looks at local disk usage on
# the trading servers themselves (Server Inventory SSH creds, not the NAS
# jump-host path) - specifically the folders named in SERVER_STORAGE_TARGETS.
# Scoped to a handful of known folders on one server at a time, so (unlike
# the whole-NAS du) this is cheap enough to run synchronously on page view.

SERVER_STORAGE_SCAN_TIMEOUT = 60

# Anything still sitting in these folders after a week should already have
# been transferred to NAS and cleaned up by morning_log_cleanup.sh - this is
# the "delete candidate" cutoff, deliberately much shorter than the NAS-side
# multi-month retention windows since this is just a daily hand-off folder.
SERVER_STORAGE_RETENTION_DAYS = 7


def _connect_to_server(server_name):
    """Opens a direct SSH connection to one named Server Inventory entry
    (not the NAS-jump-host pool) using its own stored credentials. Caller
    must close it. Raises RuntimeError if the server isn't in inventory or
    isn't reachable."""
    server = Server.query.filter_by(name=server_name).first()
    if not server:
        raise RuntimeError(f"{server_name} isn't in Server Inventory")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            hostname=server.ip_address,
            port=22,
            username=server.login_username,
            password=server.get_password(app.config["FERNET_KEY"]),
            timeout=10,
            look_for_keys=False,
            allow_agent=False,
        )
        return client
    except Exception as e:
        client.close()
        raise RuntimeError(f"Could not reach {server_name}: {e}")


def _build_server_storage_script(folders):
    """One combined bash script (single SSH round trip): per folder, total
    size + file count + oldest/newest date found in any filename/dirname up
    to 2 levels down (covers both flat log files with embedded dates like
    Strategy_Output_20260214_... and date-named subdirectories like
    tmux_logs/20251210/), plus a delete-candidate count+size for files older
    than SERVER_STORAGE_RETENTION_DAYS (same count/size find+awk shape as
    _scan_folder_candidates, just inlined here to stay a single round trip)."""
    date8 = r"(19|20)[0-9]{2}(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])"
    lines = ["set -u", f"DATE8='{date8}'"]
    for f in folders:
        key, path = f["key"], f["path"]
        lines.append(f'''
size=$(timeout {SERVER_STORAGE_SCAN_TIMEOUT} du -sb "{path}" 2>/dev/null | cut -f1)
count=$(timeout {SERVER_STORAGE_SCAN_TIMEOUT} find "{path}" -type f 2>/dev/null | wc -l)
dates=$(find "{path}" -maxdepth 2 2>/dev/null | grep -oE "$DATE8" | sort -u)
o=$(echo "$dates" | head -1)
n=$(echo "$dates" | tail -1)
all=$(echo "$dates" | tr '\\n' ',')
cand=$(timeout {SERVER_STORAGE_SCAN_TIMEOUT} find "{path}" -type f -mtime +{SERVER_STORAGE_RETENTION_DAYS} -printf '%s\\n' 2>/dev/null | awk '{{c++; s+=$1}} END {{print c+0, s+0}}')
echo "FOLDER|{key}|$size|$count|$o|$n|$all|$cand"''')
    return "\n".join(lines)


def _build_date_calendar(oldest_iso, newest_iso, present_dates):
    """Builds a month-by-month calendar grid (Monday-start weeks, like
    calendar.monthcalendar) from oldest_iso to newest_iso (both
    'YYYY-MM-DD'). Each in-range day is marked 'red' (still present - not
    cleaned up for that date) or 'green' (in range but no longer present -
    cleaned up successfully). Days outside the range are left uncolored."""
    if not oldest_iso or not newest_iso:
        return []
    oldest = datetime.strptime(oldest_iso, "%Y-%m-%d").date()
    newest = datetime.strptime(newest_iso, "%Y-%m-%d").date()
    present = set(present_dates)

    months = []
    y, m = oldest.year, oldest.month
    while (y, m) <= (newest.year, newest.month):
        weeks = []
        for week in calendar.monthcalendar(y, m):
            cells = []
            for day in week:
                if day == 0:
                    cells.append(None)
                    continue
                d = date(y, m, day)
                iso = d.isoformat()
                if d < oldest or d > newest:
                    status = None
                else:
                    status = "red" if iso in present else "green"
                cells.append({"day": day, "status": status, "iso": iso})
            weeks.append(cells)
        months.append({"label": date(y, m, 1).strftime("%b %Y"), "weeks": weeks})
        m += 1
        if m > 12:
            m = 1
            y += 1
    return months


def _run_server_storage_check(server_key):
    """Refreshes every ServerStorageSnapshot row for one server (all its
    folders from SERVER_STORAGE_TARGETS) in a single SSH session. Raises
    RuntimeError if the server is unreachable."""
    target = SERVER_STORAGE_TARGETS[server_key]
    client = _connect_to_server(server_key)
    try:
        script = _build_server_storage_script(target["folders"])
        stdin, stdout, stderr = client.exec_command(
            script, timeout=SERVER_STORAGE_SCAN_TIMEOUT * len(target["folders"]) + 30
        )
        output = stdout.read().decode(errors="replace")
    finally:
        client.close()

    results = {}
    for line in output.splitlines():
        parts = line.strip().split("|")
        if len(parts) != 8 or parts[0] != "FOLDER":
            continue
        _, key, size, count, o, n, all_raw, cand_raw = parts
        all_dates = [_ymd_to_iso(d) for d in all_raw.split(",") if d]
        all_dates = sorted({d for d in all_dates if d})
        cand_parts = cand_raw.split()
        cand_count = int(cand_parts[0]) if len(cand_parts) == 2 and cand_parts[0].isdigit() else 0
        cand_bytes = int(cand_parts[1]) if len(cand_parts) == 2 and cand_parts[1].isdigit() else 0
        results[key] = (
            int(size) if size.isdigit() else 0,
            int(count) if count.isdigit() else 0,
            _ymd_to_iso(o),
            _ymd_to_iso(n),
            all_dates,
            cand_count,
            cand_bytes,
        )

    for f in target["folders"]:
        key = f["key"]
        total_bytes, file_count, oldest, newest, all_dates, cand_count, cand_bytes = results.get(
            key, (0, 0, None, None, [], 0, 0)
        )
        row = ServerStorageSnapshot.query.filter_by(server_key=server_key, folder_key=key).first()
        if not row:
            row = ServerStorageSnapshot(server_key=server_key, folder_key=key)
            db.session.add(row)
        row.total_bytes = total_bytes
        row.file_count = file_count
        row.oldest_date = oldest
        row.newest_date = newest
        row.dates_csv = ",".join(all_dates) if all_dates else None
        row.candidate_file_count = cand_count
        row.candidate_bytes = cand_bytes
        row.checked_at = datetime.utcnow()
    db.session.commit()


# ---------- Daily transfer script run status (did it run, did it succeed) ----------
#
# Separate again from the two sections above: this doesn't look at files at
# all, it just reads that day's cron_log_<date>.log on the server (the file
# daily_logs_nas_transfer.sh's own cron entries already append their output
# to) and reports, per feed (market data / OMS) per day, whether the script
# ran and what it reported about itself. Nothing here is inferred from file
# timestamps - only from what the script actually printed that day.

SCRIPT_RUN_LOOKBACK_DAYS = 14
SCRIPT_RUN_LOG_DIR = "/home/tradesupport/scripts/logs"
SCRIPT_RUN_PREFIX_TO_KEY = {"PROD_MKT": "mkt", "PROD_OMS": "oms"}


def _build_script_run_status_script(days):
    """One combined bash script (single SSH round trip): for each of the
    last `days` days, checks whether that day's cron_log file exists, and if
    so splits it into one block per script run (a run starts with the
    literal line "PROD_MKT" or "PROD_OMS", which is the very first thing
    daily_logs_nas_transfer.sh echoes) and reports, per block, whether the
    main rsync step reported success/failure, what the retry step found, and
    whether the script reached its final line at all."""
    template = r'''set -u
LOG_DIR="__LOG_DIR__"
for i in $(seq 0 __DAYS__); do
  d=$(date -d "-$i day" +'%Y%m%d')
  f="$LOG_DIR/cron_log_$d.log"
  if [ ! -f "$f" ]; then
    echo "DATE|$d|MISSING"
    continue
  fi
  echo "DATE|$d|PRESENT"
  awk '
    /^PROD_MKT$/ || /^PROD_OMS$/ {
      if (prefix != "") { print_block() }
      prefix = $0
      rsync_ok = 0; rsync_fail = 0; retry_sent = -1; retry_failed = -1; completed = 0
      next
    }
    /rsync successful\./ { rsync_ok = 1 }
    /rsync reported a non-zero exit status/ { rsync_fail = 1 }
    /rsync failed\. Log files not deleted\./ { rsync_fail = 1 }
    /Retry step done\./ {
      line = $0
      if (match(line, /Transferred: [0-9]+/)) { retry_sent = substr(line, RSTART+12, RLENGTH-12) + 0 }
      if (match(line, /still failed: [0-9]+/)) { retry_failed = substr(line, RSTART+14, RLENGTH-14) + 0 }
    }
    /Transfer completed successfully\.$/ { completed = 1 }
    END { if (prefix != "") print_block() }
    function print_block() {
      printf "BLOCK|%s|%d|%d|%d|%d|%d\n", prefix, rsync_ok, rsync_fail, retry_sent, retry_failed, completed
    }
  ' "$f"
done
'''
    return template.replace("__LOG_DIR__", SCRIPT_RUN_LOG_DIR).replace("__DAYS__", str(days))


def _run_script_run_status_check(server_key):
    """Refreshes every ScriptRunStatus row (mkt + oms, last
    SCRIPT_RUN_LOOKBACK_DAYS days) for one server in a single SSH session.
    Raises RuntimeError if the server is unreachable."""
    client = _connect_to_server(server_key)
    try:
        script = _build_script_run_status_script(SCRIPT_RUN_LOOKBACK_DAYS)
        stdin, stdout, stderr = client.exec_command(script, timeout=60)
        output = stdout.read().decode(errors="replace")
    finally:
        client.close()

    # Per calendar day: "_missing" if there's no cron_log file at all, plus
    # one entry per script_key ("mkt"/"oms") for the LAST matching block
    # found that day (a block parsed later in the file overwrites an earlier
    # one for the same prefix, so a same-day rerun's result wins).
    days = {}
    current_date_iso = None
    for line in output.splitlines():
        parts = line.strip().split("|")
        if not parts:
            continue
        if parts[0] == "DATE" and len(parts) == 3:
            current_date_iso = _ymd_to_iso(parts[1])
            if current_date_iso:
                days.setdefault(current_date_iso, {})
                if parts[2] == "MISSING":
                    days[current_date_iso]["_missing"] = True
        elif parts[0] == "BLOCK" and len(parts) == 7 and current_date_iso:
            _, prefix, rsync_ok, rsync_fail, retry_sent, retry_failed, completed = parts
            script_key = SCRIPT_RUN_PREFIX_TO_KEY.get(prefix)
            if not script_key:
                continue
            days[current_date_iso][script_key] = {
                "rsync_ok": rsync_ok == "1",
                "rsync_fail": rsync_fail == "1",
                "retry_sent": int(retry_sent),
                "retry_failed": int(retry_failed),
                "completed": completed == "1",
            }

    for run_date, day in days.items():
        for script_key in ("mkt", "oms"):
            block = day.get(script_key)
            if day.get("_missing") or not block:
                status = "not_run"
                detail = "No log file for this day" if day.get("_missing") else "Script did not run that day"
            elif not block["completed"]:
                status = "error"
                detail = "Script did not finish - check the server's cron log directly"
            elif block["rsync_fail"] and block["retry_failed"] > 0:
                status = "failed"
                detail = f"rsync had errors; {block['retry_failed']} file(s) still not on NAS after retry"
            elif block["rsync_fail"]:
                status = "recovered"
                detail = "rsync reported errors, but the retry step sent everything successfully"
            elif block["rsync_ok"]:
                status = "success"
                detail = "Ran and transferred successfully"
            else:
                status = "error"
                detail = "Ran, but no clear success/failure line found in the log"

            row = ScriptRunStatus.query.filter_by(
                server_key=server_key, script_key=script_key, run_date=run_date
            ).first()
            if not row:
                row = ScriptRunStatus(server_key=server_key, script_key=script_key, run_date=run_date)
                db.session.add(row)
            row.status = status
            row.detail = detail
            row.checked_at = datetime.utcnow()
    db.session.commit()


def _server_folder_config(server_key, folder_key):
    """Looks up one folder's config dict from SERVER_STORAGE_TARGETS, or
    None if the server/folder combo isn't real - used to validate anything
    coming from a submitted form before it's allowed near an SSH command."""
    target = SERVER_STORAGE_TARGETS.get(server_key)
    if not target:
        return None
    return next((f for f in target["folders"] if f["key"] == folder_key), None)


def _scan_server_log_dates(server_key, folder_key, dates):
    """For one (server, folder) and a list of 'YYYY-MM-DD' dates, finds every
    local file whose name contains that date and checks - on the server
    itself, since NAS2 is NFS-mounted there directly at /mnt/nas - whether a
    matching copy already exists on NAS. Single SSH round trip for every
    date requested. Returns a list of dicts: date, rel_path, abs_path,
    size_bytes, on_nas (bool). Raises RuntimeError if the server is
    unreachable."""
    folder = _server_folder_config(server_key, folder_key)
    if not folder:
        raise RuntimeError("Unknown server/folder")

    date8_to_iso = {}
    for iso in dates:
        try:
            date8_to_iso[datetime.strptime(iso, "%Y-%m-%d").strftime("%Y%m%d")] = iso
        except ValueError:
            continue
    if not date8_to_iso:
        return []

    path = folder["path"]
    nas_path = folder["nas_path"]
    date8_list = " ".join(shlex.quote(d) for d in date8_to_iso)
    script = f'''set -u
cd {shlex.quote(path)} || exit 1
for d8 in {date8_list}; do
  find . -type f -iname "*${{d8}}*" 2>/dev/null | while IFS= read -r f; do
    sz=$(stat -c%s "$f" 2>/dev/null || echo 0)
    base=$(basename "$f")
    if [ -f "{nas_path}/${{base}}.gz" ] || [ -f "{nas_path}/${{base}}" ]; then
      st=FOUND
    else
      st=MISSING
    fi
    printf 'LOGFILE|%s|%s|%s|%s\\n' "$d8" "$f" "$sz" "$st"
  done
done'''

    client = _connect_to_server(server_key)
    try:
        stdin, stdout, stderr = client.exec_command(
            script, timeout=SERVER_STORAGE_SCAN_TIMEOUT * len(date8_to_iso) + 30
        )
        output = stdout.read().decode(errors="replace")
    finally:
        client.close()

    results = []
    for line in output.splitlines():
        parts = line.strip().split("|", 4)
        if len(parts) != 5 or parts[0] != "LOGFILE":
            continue
        _, d8, rel_path, size_raw, status = parts
        iso = date8_to_iso.get(d8)
        if not iso:
            continue
        rel_clean = rel_path[2:] if rel_path.startswith("./") else rel_path
        abs_path = f"{path.rstrip('/')}/{rel_clean}"
        results.append({
            "date": iso,
            "rel_path": rel_clean,
            "abs_path": abs_path,
            "size_bytes": int(size_raw) if size_raw.isdigit() else 0,
            "on_nas": status == "FOUND",
        })
    return results


def _delete_server_logs(server_key, folder_key, files):
    """Re-verifies NAS presence (never trusts the browser round trip) and
    deletes only the files still confirmed on NAS, in one SSH round trip.
    `files` is a list of (abs_path, size_bytes) tuples already restricted to
    this folder's configured path prefix by the caller. Returns a list of
    dicts: abs_path, size_bytes, deleted (bool)."""
    folder = _server_folder_config(server_key, folder_key)
    if not folder:
        raise RuntimeError("Unknown server/folder")
    if not files:
        return []

    nas_path = folder["nas_path"]
    lines = ["set -u"]
    for abs_path, _size in files:
        p = shlex.quote(abs_path)
        lines.append(f'''
if [ -f {p} ]; then
  base=$(basename {p})
  if [ -f "{nas_path}/${{base}}.gz" ] || [ -f "{nas_path}/${{base}}" ]; then
    rm -f {p} && echo "DELETED|{abs_path}" || echo "ERROR|{abs_path}"
  else
    echo "SKIPPED|{abs_path}"
  fi
else
  echo "MISSING|{abs_path}"
fi''')
    script = "\n".join(lines)

    client = _connect_to_server(server_key)
    try:
        stdin, stdout, stderr = client.exec_command(
            script, timeout=SERVER_STORAGE_SCAN_TIMEOUT * len(files) + 30
        )
        output = stdout.read().decode(errors="replace")
    finally:
        client.close()

    status_by_path = {}
    for line in output.splitlines():
        parts = line.strip().split("|", 1)
        if len(parts) == 2:
            status_by_path[parts[1]] = parts[0]

    return [
        {"abs_path": abs_path, "size_bytes": size, "deleted": status_by_path.get(abs_path) == "DELETED"}
        for abs_path, size in files
    ]


@app.route("/nas-storage/servers/<server_key>/<folder_key>/cleanup", methods=["POST"])
@login_required
@admin_required
def server_log_cleanup_preview(server_key, folder_key):
    folder = _server_folder_config(server_key, folder_key)
    if not folder:
        abort(404)

    raw_dates = request.form.getlist("dates")
    today = date.today()
    dates = []
    for d in raw_dates:
        try:
            parsed = datetime.strptime(d, "%Y-%m-%d").date()
        except ValueError:
            continue
        if parsed < today:
            dates.append(d)
    dates = sorted(set(dates))

    if not dates:
        flash("Pick at least one past date to preview a cleanup for.", "warning")
        return redirect(url_for("nas_storage", view="servers", server=server_key))

    try:
        files = _scan_server_log_dates(server_key, folder_key, dates)
    except RuntimeError as e:
        flash(f"Couldn't scan {server_key}: {e}", "danger")
        return redirect(url_for("nas_storage", view="servers", server=server_key))

    by_date = {d: {"found": [], "missing": []} for d in dates}
    for f in files:
        bucket = "found" if f["on_nas"] else "missing"
        by_date[f["date"]][bucket].append(f)

    target = SERVER_STORAGE_TARGETS[server_key]

    return render_template(
        "server_log_cleanup_preview.html",
        server_key=server_key,
        server_label=target["label"],
        folder=folder,
        dates=dates,
        by_date=by_date,
    )


@app.route("/nas-storage/servers/<server_key>/<folder_key>/cleanup/confirm", methods=["POST"])
@login_required
@admin_required
def server_log_cleanup_confirm(server_key, folder_key):
    folder = _server_folder_config(server_key, folder_key)
    if not folder:
        abort(404)

    path_prefix = folder["path"].rstrip("/") + "/"
    entries = []  # (date, abs_path, size_bytes)
    for raw in request.form.getlist("files"):
        parts = raw.split("|", 2)
        if len(parts) != 3:
            continue
        iso, abs_path, size_raw = parts
        try:
            datetime.strptime(iso, "%Y-%m-%d")
        except ValueError:
            continue
        if not abs_path.startswith(path_prefix):
            continue  # refuses anything outside this folder's configured path
        entries.append((iso, abs_path, int(size_raw) if size_raw.isdigit() else 0))

    if not entries:
        flash("Nothing to delete - the selection didn't include any NAS-verified files.", "warning")
        return redirect(url_for("nas_storage", view="servers", server=server_key))

    try:
        results = _delete_server_logs(server_key, folder_key, [(e[1], e[2]) for e in entries])
    except RuntimeError as e:
        flash(f"Couldn't reach {server_key} to delete: {e}", "danger")
        return redirect(url_for("nas_storage", view="servers", server=server_key))

    deleted_by_path = {r["abs_path"]: r for r in results}
    totals_by_date = {}
    for iso, abs_path, size_bytes in entries:
        bucket = totals_by_date.setdefault(iso, {"deleted_count": 0, "deleted_bytes": 0, "skipped_count": 0, "skipped_bytes": 0})
        r = deleted_by_path.get(abs_path)
        if r and r["deleted"]:
            bucket["deleted_count"] += 1
            bucket["deleted_bytes"] += size_bytes
        else:
            bucket["skipped_count"] += 1
            bucket["skipped_bytes"] += size_bytes

    for iso, totals in totals_by_date.items():
        db.session.add(ServerLogDeletionLog(
            server_key=server_key,
            folder_key=folder_key,
            target_date=iso,
            deleted_file_count=totals["deleted_count"],
            deleted_bytes=totals["deleted_bytes"],
            skipped_file_count=totals["skipped_count"],
            skipped_bytes=totals["skipped_bytes"],
            performed_by=current_user.username,
            performed_at=datetime.utcnow(),
        ))
    db.session.commit()

    total_deleted = sum(t["deleted_count"] for t in totals_by_date.values())
    total_deleted_bytes = sum(t["deleted_bytes"] for t in totals_by_date.values())
    total_skipped = sum(t["skipped_count"] for t in totals_by_date.values())
    if total_deleted:
        flash(
            f"Deleted {total_deleted} file(s) ({_jinja_filesize(total_deleted_bytes)}), "
            f"all NAS-verified just before deletion. Skipped {total_skipped} file(s) that were no longer NAS-verified.",
            "success",
        )
    else:
        flash(f"Nothing was deleted - {total_skipped} file(s) failed re-verification at delete time.", "warning")

    try:
        _run_server_storage_check(server_key)
    except RuntimeError:
        pass  # deletion already happened and is logged; a stale dashboard cache isn't worth failing this request over

    return redirect(url_for("nas_storage", view="servers", server=server_key))


# ---------- Server Health Report (Zabbix) ----------

HEALTH_REPORT_RANGE_PRESETS = [
    ("1", "Last 1 hour"),
    ("6", "Last 6 hours"),
    ("12", "Last 12 hours"),
    ("24", "Last 24 hours"),
    ("72", "Last 3 days"),
    ("168", "Last 7 days"),
    ("720", "Last 30 days"),
    ("custom", "Custom range"),
]


@app.route("/health-report", methods=["GET", "POST"])
@login_required
def health_report():
    report = None
    target_ip = request.values.get("target_ip", "").strip()
    zabbix_username = request.values.get("zabbix_username", "").strip()
    range_preset = request.values.get("range_preset", "24")
    custom_from = request.values.get("custom_from", "")
    custom_to = request.values.get("custom_to", "")

    if request.method == "POST":
        zabbix_password = request.form.get("zabbix_password", "")
        action = request.form.get("action", "view")

        time_from = time_till = None
        if range_preset == "custom":
            try:
                time_from = int(datetime.strptime(custom_from, "%Y-%m-%dT%H:%M").timestamp())
                time_till = int(datetime.strptime(custom_to, "%Y-%m-%dT%H:%M").timestamp())
                if time_till <= time_from:
                    flash("Custom range: 'To' must be after 'From'.", "danger")
                    time_from = time_till = False  # sentinel: skip the fetch below
            except ValueError:
                flash("Custom range: please pick both a 'From' and 'To' date/time.", "danger")
                time_from = time_till = False
        else:
            try:
                window_hours = float(range_preset)
            except ValueError:
                window_hours = 24
            time_till = int(datetime.now().timestamp())
            time_from = time_till - int(window_hours * 3600)

        if not target_ip or not zabbix_username or not zabbix_password:
            flash("Zabbix username, password, and target server IP are all required.", "danger")
        elif time_from is False:
            pass  # error already flashed above
        else:
            try:
                report = build_zabbix_report(
                    ZABBIX_API_URL, zabbix_username, zabbix_password, target_ip,
                    time_from=time_from, time_till=time_till,
                )
                if report is None:
                    flash(f"No host found in Zabbix with IP {target_ip}.", "danger")
                elif action == "pdf":
                    pdf_buf = build_health_report_pdf(report, current_user.username)
                    filename = f"health-report-{report['host']['host']}-{datetime.now().strftime('%Y%m%d-%H%M')}.pdf"
                    return send_file(pdf_buf, as_attachment=True, download_name=filename, mimetype="application/pdf")
            except ZabbixAPIError as e:
                flash(f"Zabbix error: {e}", "danger")

    return render_template(
        "health_report.html",
        report=report,
        target_ip=target_ip,
        zabbix_username=zabbix_username,
        range_preset=range_preset,
        custom_from=custom_from,
        custom_to=custom_to,
        range_presets=HEALTH_REPORT_RANGE_PRESETS,
    )


# ---------- NIC Daily Reports ----------

NIC_DROPS_FILENAME_RE = re.compile(r"^nic_drops_(\d{4}-\d{2}-\d{2})\.pdf$")


def _list_nic_daily_reports():
    """Reads the NIC drop report PDFs off disk (generated daily on the
    production server). Returns [] rather than erroring when the directory
    doesn't exist - e.g. on a local/dev copy of the app."""
    reports = []
    try:
        filenames = os.listdir(Config.NIC_DROPS_DIR)
    except OSError:
        return reports
    for fname in filenames:
        match = NIC_DROPS_FILENAME_RE.match(fname)
        if match:
            reports.append({"date": match.group(1), "filename": fname})
    reports.sort(key=lambda r: r["date"], reverse=True)
    return reports


@app.route("/nic-daily")
@login_required
def nic_daily():
    return render_template("nic_daily.html", reports=_list_nic_daily_reports())


@app.route("/nic-daily/download/<filename>")
@login_required
def nic_daily_download(filename):
    # Filename is matched against the strict report-name pattern before ever
    # touching the filesystem, so a path-traversal attempt (e.g. "../../etc/passwd")
    # simply won't match and gets a 404.
    if not NIC_DROPS_FILENAME_RE.match(filename):
        abort(404)
    path = os.path.join(Config.NIC_DROPS_DIR, filename)
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, as_attachment=True, download_name=filename, mimetype="application/pdf")


# ---------- Deployment Requests (dev -> devops workflow) ----------

@app.route("/requests")
@login_required
@not_viewer_required
def deployment_requests():
    status_filter = request.args.get("status", "")
    query = DeploymentRequest.query
    if current_user.role == "dev":
        query = query.filter_by(requested_by=current_user.username)
    if status_filter in REQUEST_STATUSES:
        query = query.filter_by(status=status_filter)
    reqs = query.order_by(DeploymentRequest.created_at.desc()).all()
    return render_template(
        "deployment_requests.html",
        requests=reqs,
        statuses=REQUEST_STATUSES,
        active_filter=status_filter,
    )


def _parse_request_form(form):
    """Validate a submitted deployment-request form and, on success, return
    (None, overall_comment, server_ids, items_data) - items_data being plain
    dicts ready to build DeploymentRequestItem objects from. Returns an error
    message as the first element instead if anything required is missing."""
    server_ids = form.getlist("server_ids")
    selected_components = [c for c in COMPONENTS if form.get(f"component_{c}")]
    overall_comment = form.get("notes", "").strip()

    if not server_ids:
        return "Select at least one server.", None, None, None
    if not selected_components:
        return "Select at least one component.", None, None, None
    if not overall_comment:
        return "An overall comment is required.", None, None, None

    items_data = []
    for component in selected_components:
        comment = form.get(f"{component}_comment", "").strip()
        if not comment:
            return f"A comment is required for {component}.", None, None, None

        has_config_change = bool(form.get(f"{component}_has_config_change"))
        config_file_names = form.getlist(f"{component}_config_file_name[]")
        config_contents = form.getlist(f"{component}_config_content[]")
        config_changes_data = []
        if has_config_change:
            for file_name, content in zip(config_file_names, config_contents):
                file_name = file_name.strip()
                content = content.strip()
                if not file_name and not content:
                    continue  # a blank row the user added then didn't fill in - ignore it
                if not file_name or not content:
                    return (
                        f"Each configuration change for {component} needs both a file name and its full content.",
                        None, None, None,
                    )
                config_changes_data.append({"file_name": file_name, "content": content})
            if not config_changes_data:
                return f"Add at least one configuration change for {component}, or turn the toggle off.", None, None, None

        item_data = {
            "component": component,
            "comment": comment,
            "has_config_change": has_config_change,
            "config_changes": config_changes_data,
        }
        if component in COMPONENT_BRANCH_FIELDS:
            item_data["branch_name"] = form.get(f"{component}_branch_name", "").strip()
            item_data["last_commit_username"] = form.get(f"{component}_last_commit_username", "").strip()
            last_commit_time_raw = form.get(f"{component}_last_commit_time", "").strip()
            item_data["last_commit_time"] = (
                datetime.strptime(last_commit_time_raw, "%Y-%m-%dT%H:%M") if last_commit_time_raw else None
            )
        else:
            item_data["version"] = form.get(f"{component}_version", "").strip()
        items_data.append(item_data)

    return None, overall_comment, server_ids, items_data


def _build_item(item_data):
    """Turn one items_data dict (from _parse_request_form) into a
    DeploymentRequestItem with its ConfigChange children attached."""
    item_data = dict(item_data)
    config_changes_data = item_data.pop("config_changes", [])
    item = DeploymentRequestItem(**item_data)
    for cc in config_changes_data:
        item.config_changes.append(ConfigChange(file_name=cc["file_name"], content=cc["content"]))
    return item


def _request_to_formdict(req):
    """Build a MultiDict mirroring what the request form would submit for an
    existing DeploymentRequest, so the edit page can reuse the same template
    prefill logic as an add-page validation redisplay."""
    data = MultiDict()
    for s in req.servers:
        data.add("server_ids", str(s.id))
    data["deployment_date"] = req.deployment_date.strftime("%Y-%m-%dT%H:%M")
    data["notes"] = req.notes or ""
    for item in req.items:
        data[f"component_{item.component}"] = "1"
        if item.component in COMPONENT_BRANCH_FIELDS:
            data[f"{item.component}_branch_name"] = item.branch_name or ""
            data[f"{item.component}_last_commit_username"] = item.last_commit_username or ""
            data[f"{item.component}_last_commit_time"] = (
                item.last_commit_time.strftime("%Y-%m-%dT%H:%M") if item.last_commit_time else ""
            )
        else:
            data[f"{item.component}_version"] = item.version or ""
        if item.has_config_change:
            data[f"{item.component}_has_config_change"] = "1"
            for cc in item.config_changes:
                data.add(f"{item.component}_config_file_name[]", cc.file_name or "")
                data.add(f"{item.component}_config_content[]", cc.content or "")
        data[f"{item.component}_comment"] = item.comment or ""
    return data


@app.route("/requests/new", methods=["GET", "POST"])
@login_required
@dev_or_admin_required
def deployment_request_add():
    servers = Server.query.order_by(Server.name).all()

    def redisplay(error):
        flash(error, "danger")
        return render_template(
            "deployment_request_form.html",
            servers=servers,
            components=COMPONENTS,
            branch_components=COMPONENT_BRANCH_FIELDS,
            form=request.form,
        )

    if request.method == "POST":
        error, overall_comment, server_ids, items_data = _parse_request_form(request.form)
        if error:
            return redisplay(error)

        req = DeploymentRequest(
            deployment_date=datetime.strptime(request.form["deployment_date"], "%Y-%m-%dT%H:%M"),
            notes=overall_comment,
            requested_by=current_user.username,
        )
        for server_id in server_ids:
            server = db.session.get(Server, int(server_id))
            if server:
                req.servers.append(server)
        for item_data in items_data:
            req.items.append(_build_item(item_data))

        db.session.add(req)
        db.session.commit()
        flash("Deployment request submitted to devops for review.", "success")
        return redirect(url_for("deployment_requests"))

    return render_template(
        "deployment_request_form.html",
        servers=servers,
        components=COMPONENTS,
        branch_components=COMPONENT_BRANCH_FIELDS,
        form=None,
    )


@app.route("/requests/<int:request_id>/edit", methods=["GET", "POST"])
@login_required
@not_viewer_required
def deployment_request_edit(request_id):
    req = db.session.get(DeploymentRequest, request_id) or abort(404)
    if current_user.role == "dev" and req.requested_by != current_user.username:
        abort(403)
    if req.status != "pending":
        flash("Only pending requests can be edited.", "danger")
        return redirect(url_for("deployment_request_detail", request_id=request_id))

    servers = Server.query.order_by(Server.name).all()

    def redisplay(error, form):
        flash(error, "danger")
        return render_template(
            "deployment_request_form.html",
            servers=servers,
            components=COMPONENTS,
            branch_components=COMPONENT_BRANCH_FIELDS,
            form=form,
            editing=True,
            request_id=request_id,
        )

    if request.method == "POST":
        error, overall_comment, server_ids, items_data = _parse_request_form(request.form)
        if error:
            return redisplay(error, request.form)

        req.deployment_date = datetime.strptime(request.form["deployment_date"], "%Y-%m-%dT%H:%M")
        req.notes = overall_comment
        req.servers = []
        for server_id in server_ids:
            server = db.session.get(Server, int(server_id))
            if server:
                req.servers.append(server)
        req.items = []
        for item_data in items_data:
            req.items.append(_build_item(item_data))

        db.session.commit()
        flash("Deployment request updated.", "success")
        return redirect(url_for("deployment_request_detail", request_id=request_id))

    return render_template(
        "deployment_request_form.html",
        servers=servers,
        components=COMPONENTS,
        branch_components=COMPONENT_BRANCH_FIELDS,
        form=_request_to_formdict(req),
        editing=True,
        request_id=request_id,
    )


@app.route("/requests/<int:request_id>/cancel", methods=["POST"])
@login_required
@not_viewer_required
def deployment_request_cancel(request_id):
    req = db.session.get(DeploymentRequest, request_id) or abort(404)
    if current_user.role == "dev" and req.requested_by != current_user.username:
        abort(403)
    if req.status not in ("pending", "accepted"):
        flash("Only pending or accepted requests can be cancelled.", "danger")
        return redirect(url_for("deployment_request_detail", request_id=request_id))

    req.status = "cancelled"
    req.cancelled_by = current_user.username
    req.cancelled_at = datetime.utcnow()
    db.session.commit()
    flash("Deployment request cancelled.", "info")
    return redirect(url_for("deployment_request_detail", request_id=request_id))


@app.route("/requests/<int:request_id>")
@login_required
@not_viewer_required
def deployment_request_detail(request_id):
    req = db.session.get(DeploymentRequest, request_id) or abort(404)
    if current_user.role == "dev" and req.requested_by != current_user.username:
        abort(403)
    return render_template(
        "deployment_request_detail.html", req=req, branch_components=COMPONENT_BRANCH_FIELDS
    )


@app.route("/requests/<int:request_id>/accept", methods=["POST"])
@login_required
@devops_required
def deployment_request_accept(request_id):
    req = db.session.get(DeploymentRequest, request_id) or abort(404)
    if req.status != "pending":
        flash("Only pending requests can be accepted.", "danger")
        return redirect(url_for("deployment_request_detail", request_id=request_id))
    req.status = "accepted"
    req.reviewed_by = current_user.username
    req.reviewed_at = datetime.utcnow()
    db.session.commit()
    flash("Request accepted.", "success")
    return redirect(url_for("deployment_request_detail", request_id=request_id))


@app.route("/requests/<int:request_id>/reject", methods=["POST"])
@login_required
@devops_required
def deployment_request_reject(request_id):
    req = db.session.get(DeploymentRequest, request_id) or abort(404)
    if req.status != "pending":
        flash("Only pending requests can be rejected.", "danger")
        return redirect(url_for("deployment_request_detail", request_id=request_id))
    req.status = "rejected"
    req.reviewed_by = current_user.username
    req.reviewed_at = datetime.utcnow()
    req.reject_reason = request.form.get("reject_reason", "").strip()
    db.session.commit()
    flash("Request rejected.", "info")
    return redirect(url_for("deployment_request_detail", request_id=request_id))


@app.route("/requests/<int:request_id>/complete", methods=["POST"])
@login_required
@devops_required
def deployment_request_complete(request_id):
    req = db.session.get(DeploymentRequest, request_id) or abort(404)
    if req.status != "accepted":
        flash("Only accepted requests can be marked done.", "danger")
        return redirect(url_for("deployment_request_detail", request_id=request_id))

    for server in req.servers:
        for item in req.items:
            notes_parts = []
            if item.last_commit_time:
                notes_parts.append(f"Last commit time: {item.last_commit_time.strftime('%d %b %Y, %H:%M')}")
            for cc in item.config_changes:
                notes_parts.append(f"Configuration change to: {cc.file_name}")
                notes_parts.append("--- config file content ---\n" + (cc.content or ""))
            if item.comment:
                notes_parts.append(f"Comment: {item.comment}")
            if req.notes:
                notes_parts.append(f"Request comment: {req.notes}")

            db.session.add(Deployment(
                component=item.component,
                server_id=server.id,
                deployment_date=req.deployment_date,
                branch_name=item.branch_name or "",
                version=item.version or "",
                last_commit_username=item.last_commit_username or "",
                notes="\n".join(notes_parts),
                created_by=req.requested_by,
            ))

    req.status = "done"
    req.completed_at = datetime.utcnow()
    db.session.commit()
    flash("Deployment marked as done and recorded on the Deployments page.", "success")
    return redirect(url_for("deployment_request_detail", request_id=request_id))


# ---------- User Management ----------

@app.route("/users")
@login_required
@admin_required
def users():
    all_users = User.query.order_by(User.last_login_at.is_(None), User.last_login_at.desc()).all()
    return render_template("users.html", users=all_users)


@app.route("/users/add", methods=["GET", "POST"])
@login_required
@admin_required
def user_add():
    if request.method == "POST":
        username = request.form["username"].strip()
        role = request.form["role"]
        password = request.form.get("password", "").strip()
        used_default = not password
        if used_default:
            password = DEFAULT_PASSWORD

        if role not in ROLES:
            flash("Invalid role.", "danger")
            return redirect(url_for("user_add"))

        if User.query.filter_by(username=username).first():
            flash(f"Username '{username}' already exists.", "danger")
            return redirect(url_for("user_add"))

        user = User(username=username, role=role, must_change_password=used_default)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        if used_default:
            flash(f"User '{username}' ({role}) created with the default password '{DEFAULT_PASSWORD}' - they'll be asked to set their own on first login.", "success")
        else:
            flash(f"User '{username}' ({role}) created.", "success")
        return redirect(url_for("users"))
    return render_template("user_form.html", user=None, roles=ROLES, default_password=DEFAULT_PASSWORD)


@app.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@login_required
@admin_required
def user_edit(user_id):
    user = db.session.get(User, user_id) or abort(404)
    if request.method == "POST":
        new_role = request.form["role"]
        new_password = request.form.get("password", "").strip()

        if new_role not in ROLES:
            flash("Invalid role.", "danger")
            return redirect(url_for("user_edit", user_id=user_id))

        # Prevent removing the last remaining admin
        if user.role == "admin" and new_role != "admin":
            remaining_admins = User.query.filter(
                User.role == "admin", User.id != user.id
            ).count()
            if remaining_admins == 0:
                flash("Can't demote the last remaining admin.", "danger")
                return redirect(url_for("users"))

        user.role = new_role
        if new_password:
            user.set_password(new_password)
            user.must_change_password = True
        db.session.commit()
        flash(f"User '{user.username}' updated.", "success")
        return redirect(url_for("users"))
    return render_template("user_form.html", user=user, roles=ROLES, default_password=DEFAULT_PASSWORD)


@app.route("/users/<int:user_id>/delete", methods=["POST"])
@login_required
@admin_required
def user_delete(user_id):
    user = db.session.get(User, user_id) or abort(404)

    if user.id == current_user.id:
        flash("You can't delete your own account while logged in.", "danger")
        return redirect(url_for("users"))

    if user.role == "admin":
        remaining_admins = User.query.filter(
            User.role == "admin", User.id != user.id
        ).count()
        if remaining_admins == 0:
            flash("Can't delete the last remaining admin.", "danger")
            return redirect(url_for("users"))

    db.session.delete(user)
    db.session.commit()
    flash(f"User '{user.username}' deleted.", "info")
    return redirect(url_for("users"))


# ---------- Error handling ----------

@app.errorhandler(403)
def forbidden(e):
    return render_template("403.html"), 403


# ---------- CLI helper to create first admin ----------

@app.cli.command("create-admin")
def create_admin():
    """Usage: flask create-admin"""
    import getpass
    username = input("Admin username: ").strip()
    password = getpass.getpass("Admin password: ")
    if User.query.filter_by(username=username).first():
        print("That username already exists.")
        return
    user = User(username=username, role="admin")
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    print(f"Admin user '{username}' created.")


def _ensure_schema():
    """Create any new tables and, for tables that already existed on disk
    (this app has no migration framework), add any newly introduced
    columns via a plain ALTER TABLE so existing local databases keep working."""
    db.create_all()
    inspector = inspect(db.engine)
    if "deployment_request_items" in inspector.get_table_names():
        existing_cols = {c["name"] for c in inspector.get_columns("deployment_request_items")}
        new_columns = {
            "has_config_change": "BOOLEAN DEFAULT 0",
            "config_file_name": "VARCHAR(255)",
            "config_content": "TEXT",
        }
        with db.engine.begin() as conn:
            for name, ddl in new_columns.items():
                if name not in existing_cols:
                    conn.execute(text(f"ALTER TABLE deployment_request_items ADD COLUMN {name} {ddl}"))

    if "users" in inspector.get_table_names():
        existing_user_cols = {c["name"] for c in inspector.get_columns("users")}
        if "must_change_password" not in existing_user_cols:
            with db.engine.begin() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN must_change_password BOOLEAN NOT NULL DEFAULT 0"))
        new_user_columns = {
            "last_login_at": "DATETIME",
            "last_login_ip": "VARCHAR(64)",
        }
        with db.engine.begin() as conn:
            for name, ddl in new_user_columns.items():
                if name not in existing_user_cols:
                    conn.execute(text(f"ALTER TABLE users ADD COLUMN {name} {ddl}"))

    if "deployment_requests" in inspector.get_table_names():
        existing_req_cols = {c["name"] for c in inspector.get_columns("deployment_requests")}
        new_req_columns = {
            "cancelled_by": "VARCHAR(80)",
            "cancelled_at": "DATETIME",
        }
        with db.engine.begin() as conn:
            for name, ddl in new_req_columns.items():
                if name not in existing_req_cols:
                    conn.execute(text(f"ALTER TABLE deployment_requests ADD COLUMN {name} {ddl}"))

    if "server_storage_snapshots" in inspector.get_table_names():
        existing_snap_cols = {c["name"] for c in inspector.get_columns("server_storage_snapshots")}
        new_snap_columns = {
            "dates_csv": "TEXT",
            "candidate_file_count": "INTEGER DEFAULT 0",
            "candidate_bytes": "BIGINT DEFAULT 0",
        }
        with db.engine.begin() as conn:
            for name, ddl in new_snap_columns.items():
                if name not in existing_snap_cols:
                    conn.execute(text(f"ALTER TABLE server_storage_snapshots ADD COLUMN {name} {ddl}"))

    # One-time import of the original Server Config & Mapping hand-off data
    # into its DB table - only runs while that table is still empty, so it
    # never overwrites anything added/edited afterward through the UI.
    if ServerConfigEntry.query.first() is None:
        order = 0
        for server in SERVER_CONFIG_MAPPING_SEED:
            for c in server["components"]:
                db.session.add(ServerConfigEntry(
                    server_name=server["name"],
                    role=c["role"],
                    ip_address=c["ip"],
                    hostname=c.get("hostname"),
                    install_path=c.get("path"),
                    sort_order=order,
                ))
            order += 1
        db.session.commit()

    # One-time seed of the current week's support roster - only runs while
    # the table is still empty, so it never overwrites anything edited
    # afterward through the UI.
    if RosterEntry.query.first() is None:
        db.session.add(RosterEntry(
            week_start=_week_start(date.today()),
            morning_support="Yash Murani",
            afternoon_support="Prince Vagadiya",
        ))
        db.session.commit()


if __name__ == "__main__":
    with app.app_context():
        _ensure_schema()
        # Bootstrap a default admin only if no users exist yet, so the
        # app is usable immediately after first run.
        if not User.query.first():
            default_admin = User(username="admin", role="admin")
            default_admin.set_password("ChangeMe123!")
            db.session.add(default_admin)
            db.session.commit()
            print("Created default admin -> username: admin / password: ChangeMe123!")
            print("Please log in and change this immediately (or create a new admin and delete this one).")
    # threaded=True matters here: a live Run Deployment SSH session holds its
    # websocket connection open for the whole deployment, and would otherwise
    # block every other request against this server in the meantime.
    # host="0.0.0.0" so other servers on the network can reach this (e.g. the
    # /api/working-days endpoints) - was 127.0.0.1 (loopback only) before,
    # which made the app unreachable from anywhere but this machine itself.
    app.run(debug=True, host="0.0.0.0", port=5000, threaded=True)
