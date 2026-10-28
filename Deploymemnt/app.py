#!/usr/bin/env python3
"""
Deployment runner with login + admin user management.

Runs on a machine that has SSH/network access to your servers. Serves
a login-protected dashboard: enter server IP, username, password,
branch name, and the command to run. It SSHes in, runs the command,
and streams the live output to your browser. An admin account can
create/remove other login accounts via /admin.

IMPORTANT:
  - The SSH password you type into the form is sent once to this
    server, used immediately for the SSH login, and never stored.
  - The LOGIN accounts (this dashboard's own users) ARE stored, as
    salted password hashes, in users.db next to this file.
  - On first run, a default admin account is created and its
    password printed ONCE to this console. Log in, create real
    accounts, then remove/change that default account.
  - This has NOT been tested against your real internal servers in
    this environment (no network path to them from here).
"""

from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from flask_sock import Sock
from werkzeug.security import generate_password_hash, check_password_hash
import paramiko
import threading
import json
import sqlite3
import secrets
import os
from functools import wraps

app = Flask(__name__)
sock = Sock(app)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "users.db")
SECRET_KEY_PATH = os.path.join(BASE_DIR, "secret_key.txt")

# ---------- Persistent secret key (so sessions survive app restarts) ----------
if os.path.exists(SECRET_KEY_PATH):
    with open(SECRET_KEY_PATH, "r") as f:
        app.secret_key = f.read().strip()
else:
    key = secrets.token_hex(32)
    with open(SECRET_KEY_PATH, "w") as f:
        f.write(key)
    app.secret_key = key


# ---------- User database ----------
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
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
        print("  No users existed yet - created a default admin account:")
        print(f"    username: admin")
        print(f"    password: {default_password}")
        print("  Log in and create real accounts via the Admin page,")
        print("  then consider removing/changing this default account.")
        print("=" * 60)
    conn.close()


init_db()


def login_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not session.get("username"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return wrapped


def admin_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not session.get("username"):
            return redirect(url_for("login"))
        if not session.get("is_admin"):
            return "Forbidden - admin access required.", 403
        return f(*args, **kwargs)
    return wrapped


# ---------- Auth routes ----------
@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        conn.close()
        if user and check_password_hash(user["password_hash"], password):
            session["username"] = user["username"]
            session["is_admin"] = bool(user["is_admin"])
            return redirect(url_for("index"))
        error = "Invalid username or password."
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/admin", methods=["GET"])
@admin_required
def admin_page():
    conn = get_db()
    users = conn.execute("SELECT id, username, is_admin FROM users ORDER BY username").fetchall()
    conn.close()
    return render_template("admin.html", users=users, current_user=session.get("username"))


@app.route("/admin/create_user", methods=["POST"])
@admin_required
def admin_create_user():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    is_admin = 1 if request.form.get("is_admin") == "on" else 0

    if not username or not password:
        return redirect(url_for("admin_page"))

    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO users (username, password_hash, is_admin) VALUES (?, ?, ?)",
            (username, generate_password_hash(password), is_admin),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        pass  # username already exists - silently ignore for now
    conn.close()
    return redirect(url_for("admin_page"))


@app.route("/admin/delete_user", methods=["POST"])
@admin_required
def admin_delete_user():
    user_id = request.form.get("user_id")
    conn = get_db()
    target = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    if target and target["username"] != session.get("username"):
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
    conn.close()
    return redirect(url_for("admin_page"))


DEPLOY_DIR = "/home/tradesupport/scripts/devops"
TRADING_DIR = "/home/tradesupport/workspace_new/trading_platform"


@app.route("/")
@login_required
def index():
    return render_template("index.html", username=session.get("username"), is_admin=session.get("is_admin"))


@app.route("/list_scripts", methods=["POST"])
@login_required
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

    if not host or not username:
        return jsonify({"success": False, "error": "Host and username are required."}), 400

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    try:
        client.connect(
            hostname=host,
            username=username,
            password=password,
            timeout=10,
            look_for_keys=False,
            allow_agent=False,
        )
        stdin, stdout, stderr = client.exec_command(
            f"ls -1 {DEPLOY_DIR}/*.sh 2>/dev/null"
        )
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


@app.route("/list_branches", methods=["POST"])
@login_required
def list_branches():
    """
    Briefly SSHes into the given server, cd's into the trading_platform
    repo, and runs `git branch` - so the browser can show the current
    branch and all available branches instead of a free-text guess.
    """
    data = request.get_json(force=True)
    host = data.get("host", "").strip()
    username = data.get("username", "").strip()
    password = data.get("password", "")

    if not host or not username:
        return jsonify({"success": False, "error": "Host and username are required."}), 400

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    try:
        client.connect(
            hostname=host,
            username=username,
            password=password,
            timeout=10,
            look_for_keys=False,
            allow_agent=False,
        )
        cmd = f"cd {TRADING_DIR} 2>&1 && git branch 2>&1"
        stdin, stdout, stderr = client.exec_command(cmd)
        exit_status = stdout.channel.recv_exit_status()
        output = stdout.read().decode(errors="replace")
        client.close()

        if exit_status != 0:
            return jsonify({"success": False, "error": output.strip() or "Command failed."})

        branches = []
        current = None
        for line in output.splitlines():
            line = line.rstrip()
            if not line.strip():
                continue
            if line.startswith("*"):
                name = line[1:].strip()
                current = name
                branches.append(name)
            else:
                branches.append(line.strip())

        return jsonify({"success": True, "branches": branches, "current": current, "dir": TRADING_DIR})

    except Exception as e:
        try:
            client.close()
        except Exception:
            pass
        return jsonify({"success": False, "error": str(e)}), 200


@sock.route("/ssh")
def ssh_ws(ws):
    """
    Expects the first WebSocket message to be JSON:
      {"host": "...", "username": "...", "password": "...",
       "branch": "...", "command": "..."}

    After that, relays bytes both ways between the browser and a real
    SSH interactive shell on the target server.
    """
    # Require an active login session before allowing this socket to do anything
    if not session.get("username"):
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

    if not host or not username or not command:
        ws.send("\r\n[ERROR] Host, username, and command are all required.\r\n")
        return

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    ws.send(f"\r\n[*] Connecting to {username}@{host} ...\r\n")

    try:
        client.connect(
            hostname=host,
            username=username,
            password=password,
            timeout=15,
            look_for_keys=False,
            allow_agent=False,
        )
    except Exception as e:
        ws.send(f"\r\n[ERROR] SSH connection failed: {e}\r\n")
        return

    ws.send(f"[*] Connected. Starting command...\r\n\r\n")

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


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)