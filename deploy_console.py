"""
Run Deployment console - merged in from the standalone Deploymemnt app.

Runs on a machine that has SSH/network access to the trading servers. Lets
a devops user pick a server, username, and password, SSHes in, runs a
deployment script, and streams the live output back over a WebSocket.

This keeps its OWN separate login system (its own users.db, its own
session keys) rather than reusing the main Portal's admin/devops accounts -
that separation was a deliberate choice, not an oversight. It shares the
main app's secret key (so it rides on the same session cookie), but the two
login systems don't otherwise interact.

IMPORTANT:
  - The SSH password typed into the form is sent once to this server, used
    immediately for the SSH login, and never stored.
  - The login accounts for THIS console are stored, as salted password
    hashes, in instance/deploy_console_users.db.
"""

import json
import os
import secrets
import sqlite3
import threading
from functools import wraps

import paramiko
from flask import Blueprint, jsonify, redirect, render_template, request, session, url_for
from flask_sock import Sock
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DB_PATH = os.path.join(BASE_DIR, "instance", "deploy_console_users.db")

DEPLOY_DIR = "/home/tradesupport/scripts/devops"
TRADING_DIR = "/home/tradesupport/workspace_new/trading_platform"
CLEANUP_SCRIPT = f"{DEPLOY_DIR}/cleanup_old_backups.sh"
DEPLOYMENT_LOG_DIR = f"{DEPLOY_DIR}/logs"
DEFAULT_SSH_PORT = 22


def _parse_port(raw_value):
    """Most servers use the default SSH port, but not all do (e.g. a Windows
    box with sshd reconfigured to listen on 2222) - fall back to 22 for
    anything blank or not a valid integer."""
    raw_value = str(raw_value or "").strip()
    if not raw_value:
        return DEFAULT_SSH_PORT
    try:
        return int(raw_value)
    except ValueError:
        return DEFAULT_SSH_PORT

deploy_bp = Blueprint(
    "deploy_console",
    __name__,
    url_prefix="/run-deployment",
    template_folder="templates/deploy_console",
)
sock = Sock()


def _get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _init_db():
    conn = _get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.commit()
    existing = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
    if existing == 0:
        default_password = secrets.token_urlsafe(9)
        conn.execute(
            "INSERT INTO users (username, password_hash, is_admin) VALUES (?, ?, 1)",
            ("admin", generate_password_hash(default_password)),
        )
        conn.commit()
        print("=" * 60)
        print("  Run Deployment console: no accounts existed yet, created a default admin:")
        print(f"    username: admin")
        print(f"    password: {default_password}")
        print("  Log in at /run-deployment/login and create real accounts via /run-deployment/admin.")
        print("=" * 60)
    conn.close()


def console_login_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not session.get("deploy_console_username"):
            return redirect(url_for("deploy_console.login"))
        return f(*args, **kwargs)
    return wrapped


def console_admin_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not session.get("deploy_console_username"):
            return redirect(url_for("deploy_console.login"))
        if not session.get("deploy_console_is_admin"):
            return "Forbidden - admin access required.", 403
        return f(*args, **kwargs)
    return wrapped


# ---------- Auth routes ----------
@deploy_bp.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        conn = _get_db()
        user = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        conn.close()
        if user and check_password_hash(user["password_hash"], password):
            session["deploy_console_username"] = user["username"]
            session["deploy_console_is_admin"] = bool(user["is_admin"])
            return redirect(url_for("deploy_console.index"))
        error = "Invalid username or password."
    return render_template("deploy_console/login.html", error=error)


@deploy_bp.route("/logout")
def logout():
    session.pop("deploy_console_username", None)
    session.pop("deploy_console_is_admin", None)
    return redirect(url_for("deploy_console.login"))


@deploy_bp.route("/admin", methods=["GET"])
@console_admin_required
def admin_page():
    conn = _get_db()
    users = conn.execute("SELECT id, username, is_admin FROM users ORDER BY username").fetchall()
    conn.close()
    return render_template(
        "deploy_console/admin.html", users=users, current_user=session.get("deploy_console_username")
    )


@deploy_bp.route("/admin/create_user", methods=["POST"])
@console_admin_required
def admin_create_user():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    is_admin = 1 if request.form.get("is_admin") == "on" else 0

    if not username or not password:
        return redirect(url_for("deploy_console.admin_page"))

    conn = _get_db()
    try:
        conn.execute(
            "INSERT INTO users (username, password_hash, is_admin) VALUES (?, ?, ?)",
            (username, generate_password_hash(password), is_admin),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        pass  # username already exists - silently ignore, as before
    conn.close()
    return redirect(url_for("deploy_console.admin_page"))


@deploy_bp.route("/admin/delete_user", methods=["POST"])
@console_admin_required
def admin_delete_user():
    user_id = request.form.get("user_id")
    conn = _get_db()
    target = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    if target and target["username"] != session.get("deploy_console_username"):
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
    conn.close()
    return redirect(url_for("deploy_console.admin_page"))


@deploy_bp.route("/")
@console_login_required
def index():
    return render_template(
        "deploy_console/index.html",
        username=session.get("deploy_console_username"),
        is_admin=session.get("deploy_console_is_admin"),
        cleanup_script=CLEANUP_SCRIPT,
        deployment_log_dir=DEPLOYMENT_LOG_DIR,
    )


@deploy_bp.route("/list_scripts", methods=["POST"])
@console_login_required
def list_scripts():
    """
    Briefly SSHes into the given server and lists .sh files in
    /home/tradesupport/scripts/devops, so the browser can show a
    dropdown of real deployment scripts instead of a free-text path.
    """
    data = request.get_json(force=True)
    host = data.get("host", "").strip()
    username = data.get("username", "").strip()
    password = data.get("password", "")
    port = _parse_port(data.get("port"))

    if not host or not username:
        return jsonify({"success": False, "error": "Host and username are required."}), 400

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    try:
        client.connect(
            hostname=host,
            port=port,
            username=username,
            password=password,
            timeout=10,
            look_for_keys=False,
            allow_agent=False,
        )
        stdin, stdout, stderr = client.exec_command(f"ls -1 {DEPLOY_DIR}/*.sh 2>/dev/null")
        output = stdout.read().decode(errors="replace").strip()
        client.close()

        if not output:
            return jsonify({"success": True, "scripts": [], "dir": DEPLOY_DIR})

        scripts = [line.strip() for line in output.splitlines() if line.strip()]
        return jsonify({"success": True, "scripts": scripts, "dir": DEPLOY_DIR})

    except Exception as e:
        try:
            client.close()
        except Exception:
            pass
        return jsonify({"success": False, "error": str(e)}), 200


@deploy_bp.route("/list_branches", methods=["POST"])
@console_login_required
def list_branches():
    """
    Briefly SSHes into the given server, cd's into the trading_platform
    repo, and runs `git branch -a` - so the browser can show the current
    branch and all available branches (local AND remote-tracking, so a
    branch fetched via /fetch_branches but never checked out locally still
    shows up) instead of a free-text guess.
    """
    data = request.get_json(force=True)
    host = data.get("host", "").strip()
    username = data.get("username", "").strip()
    password = data.get("password", "")
    port = _parse_port(data.get("port"))

    if not host or not username:
        return jsonify({"success": False, "error": "Host and username are required."}), 400

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    try:
        client.connect(
            hostname=host,
            port=port,
            username=username,
            password=password,
            timeout=10,
            look_for_keys=False,
            allow_agent=False,
        )
        cmd = f"cd {TRADING_DIR} 2>&1 && git branch -a 2>&1"
        stdin, stdout, stderr = client.exec_command(cmd)
        exit_status = stdout.channel.recv_exit_status()
        output = stdout.read().decode(errors="replace")
        client.close()

        if exit_status != 0:
            return jsonify({"success": False, "error": output.strip() or "Command failed."})

        branches = []
        seen = set()
        current = None
        for line in output.splitlines():
            line = line.rstrip()
            if not line.strip():
                continue
            is_current = line.startswith("*")
            name = line[1:].strip() if is_current else line.strip()

            if name.startswith("remotes/"):
                if " -> " in name:
                    continue  # e.g. "remotes/origin/HEAD -> origin/main"
                parts = name.split("/", 2)
                if len(parts) < 3:
                    continue
                name = parts[2]  # strip "remotes/<remote>/" down to the branch name

            if name in seen:
                continue
            seen.add(name)
            branches.append(name)
            if is_current:
                current = name

        return jsonify({"success": True, "branches": branches, "current": current, "dir": TRADING_DIR})

    except Exception as e:
        try:
            client.close()
        except Exception:
            pass
        return jsonify({"success": False, "error": str(e)}), 200


@deploy_bp.route("/fetch_branches", methods=["POST"])
@console_login_required
def fetch_branches():
    """
    Briefly SSHes into the given server and runs `git fetch --all --prune`
    in the trading_platform repo, so a branch created after the last fetch
    becomes available - it still won't appear as a local branch, but will
    show up via list_branches (git branch -a) once fetched.
    """
    data = request.get_json(force=True)
    host = data.get("host", "").strip()
    username = data.get("username", "").strip()
    password = data.get("password", "")
    port = _parse_port(data.get("port"))

    if not host or not username:
        return jsonify({"success": False, "error": "Host and username are required."}), 400

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    try:
        client.connect(
            hostname=host,
            port=port,
            username=username,
            password=password,
            timeout=20,
            look_for_keys=False,
            allow_agent=False,
        )
        cmd = f"cd {TRADING_DIR} 2>&1 && git fetch --all --prune 2>&1"
        stdin, stdout, stderr = client.exec_command(cmd)
        exit_status = stdout.channel.recv_exit_status()
        output = stdout.read().decode(errors="replace")
        client.close()

        if exit_status != 0:
            return jsonify({"success": False, "error": output.strip() or "git fetch failed."})

        return jsonify({"success": True, "output": output.strip(), "dir": TRADING_DIR})

    except Exception as e:
        try:
            client.close()
        except Exception:
            pass
        return jsonify({"success": False, "error": str(e)}), 200


@deploy_bp.route("/check_cleanup_script", methods=["POST"])
@console_login_required
def check_cleanup_script():
    """
    Quick SSH check for whether cleanup_old_backups.sh actually exists on this
    server - most servers don't have it yet, so the browser only offers to
    run it (see the post-deployment prompt) when it's really there.
    """
    data = request.get_json(force=True)
    host = data.get("host", "").strip()
    username = data.get("username", "").strip()
    password = data.get("password", "")
    port = _parse_port(data.get("port"))

    if not host or not username:
        return jsonify({"success": False, "error": "Host and username are required."}), 400

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    try:
        client.connect(
            hostname=host,
            port=port,
            username=username,
            password=password,
            timeout=10,
            look_for_keys=False,
            allow_agent=False,
        )
        cmd = f"test -f {CLEANUP_SCRIPT} && echo EXISTS || echo MISSING"
        stdin, stdout, stderr = client.exec_command(cmd)
        output = stdout.read().decode(errors="replace").strip()
        client.close()
        return jsonify({"success": True, "exists": output == "EXISTS"})

    except Exception as e:
        try:
            client.close()
        except Exception:
            pass
        return jsonify({"success": False, "error": str(e)}), 200


@sock.route("/ssh", bp=deploy_bp)
def ssh_ws(ws):
    """
    Expects the first WebSocket message to be JSON:
      {"host": "...", "username": "...", "password": "...",
       "branch": "...", "command": "..."}

    After that, relays bytes both ways between the browser and a real
    SSH interactive shell on the target server.
    """
    if not session.get("deploy_console_username"):
        ws.send("\r\n[ERROR] Not logged in. Please refresh and log in again.\r\n")
        return

    try:
        first_msg = ws.receive()
        params = json.loads(first_msg)
    except Exception as e:
        ws.send(f"\r\n[ERROR] Could not read connection parameters: {e}\r\n")
        return

    host = params.get("host", "").strip()
    username = params.get("username", "").strip()
    password = params.get("password", "")
    branch = params.get("branch", "").strip()
    command = params.get("command", "").strip()
    port = _parse_port(params.get("port"))

    if not host or not username or not command:
        ws.send("\r\n[ERROR] Host, username, and command are all required.\r\n")
        return

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    port_suffix = f":{port}" if port != DEFAULT_SSH_PORT else ""
    ws.send(f"\r\n[*] Connecting to {username}@{host}{port_suffix} ...\r\n")

    try:
        client.connect(
            hostname=host,
            port=port,
            username=username,
            password=password,
            timeout=15,
            look_for_keys=False,
            allow_agent=False,
        )
    except Exception as e:
        ws.send(f"\r\n[ERROR] SSH connection failed: {e}\r\n")
        return

    ws.send("[*] Connected. Starting command...\r\n\r\n")

    try:
        channel = client.invoke_shell(term="xterm", width=120, height=40)
    except Exception as e:
        ws.send(f"\r\n[ERROR] Could not open shell: {e}\r\n")
        client.close()
        return

    stop_flag = threading.Event()

    def reader():
        try:
            while not stop_flag.is_set():
                if channel.recv_ready():
                    data = channel.recv(4096)
                    if not data:
                        break
                    try:
                        ws.send(data.decode(errors="replace"))
                    except Exception:
                        break
                else:
                    if channel.exit_status_ready():
                        break
                    stop_flag.wait(0.05)
        except Exception:
            pass

    reader_thread = threading.Thread(target=reader, daemon=True)
    reader_thread.start()

    channel.send(command + "\n")
    if branch:
        stop_flag.wait(0.5)
        channel.send(branch + "\n")

    try:
        while True:
            msg = ws.receive()
            if msg is None:
                break
            channel.send(msg)
    except Exception:
        pass
    finally:
        stop_flag.set()
        try:
            channel.close()
        except Exception:
            pass
        try:
            client.close()
        except Exception:
            pass


def init_deploy_console(app):
    """Wire the Run Deployment console into the main Flask app."""
    _init_db()
    app.register_blueprint(deploy_bp)
