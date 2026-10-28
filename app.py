import calendar
import re
from datetime import datetime, date, timedelta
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
    ExchangeHoliday, LogTransferCheck, MktStatsCheck, CaptureCheck,
    COMPONENTS, ROLES, REQUEST_STATUSES, COMPONENT_BRANCH_FIELDS, TRADER_SERVERS, EXCHANGES,
    LOG_TRANSFER_SERVERS, MKT_STATS_EXCHANGES, CAPTURE_FEEDS,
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
    return render_template(
        "dashboard.html",
        server_count=server_count,
        deployment_count=deployment_count,
        component_counts=component_counts,
        servers=servers,
        status=status,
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
    all_users = User.query.order_by(User.username).all()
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
