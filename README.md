# Arya FinGroup-Ops Portal (v1)

A simple internal Flask app for your DevOps team with:
- **Login with roles**: `admin` (full control), `devops` (accepts/runs/completes deployment requests), `dev` (raises deployment requests), `viewer` (read-only)
- **Server Inventory**: name, IP, username, password (encrypted at rest)
- **Deployment Tracker**: component (AdminUI / TraderUI / Gateway / Backend), deployment date, branch, version, last commit username
- **Deployment Requests**: devs raise a request (servers, components, version/branch, optional config-file changes); devops accept/reject/complete it
- **Run Deployment console** (`/run-deployment`, devops/admin only): a live SSH terminal for actually running a deployment script on a server and watching it stream — see below
- **Dashboard homepage** with quick stats and recent deployments

Runs fully locally on your Windows machine using SQLite — no separate database server needed.

---

## 1. Prerequisites

Install **Python 3.10+** from https://www.python.org/downloads/ (check "Add Python to PATH" during install).

## 2. Setup (one-time)

Open **Command Prompt** or **PowerShell** in this folder and run:

```bat
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
```

## 3. Run the app

```bat
venv\Scripts\activate
python app.py
```

You'll see something like:
```
Created default admin -> username: admin / password: ChangeMe123!
 * Running on http://127.0.0.1:5000
```

Open your browser to **http://127.0.0.1:5000**

> ⚠️ **First thing to do:** log in with `admin` / `ChangeMe123!`, then create a proper admin account for yourself and change/remove the default one. (You can create more users right now only via the command line — see below — a "Manage Users" screen is a good next feature to add.)

## 4. Creating additional users (admin or viewer)

With the virtual environment active, run:

```bat
flask create-admin
```

This creates an **admin**. To add regular **viewer** accounts for the rest of the team, the quickest way for now is to ask me to add a small "Manage Users" admin screen next — same pattern as Server Inventory/Deployments. Until then, you can create viewer accounts by running this one-off Python snippet (with venv active, in this folder):

```bat
python -c "from app import app, db; from models import User; app.app_context().push(); u=User(username='someviewer', role='viewer'); u.set_password('TempPass123!'); db.session.add(u); db.session.commit(); print('created')"
```

## 5. Where your data lives

Everything is stored in `instance\arya_devops.db` (SQLite file) plus `instance\secret.key` (the encryption key for server passwords).

**Back these two files up** — if you lose `secret.key`, stored server passwords cannot be decrypted.

## 5b. Run Deployment console

`/run-deployment` is a merged-in tool (originally a separate app) that SSHes into a real server and streams a live terminal for actually running a deployment script. It is visible in the nav only to `devops`/`admin` roles.

**It has its own, completely separate login** (its own accounts, stored in `instance/deploy_console_users.db`) — logging into the main Portal does not log you into this console, and vice versa. This was a deliberate choice, not an oversight. The existing accounts (admin and real devops team accounts) were carried over as-is; manage them at `/run-deployment/admin` once logged into the console.

The server list, SSH username/password fields, and deployment-script/branch pickers all work exactly as before — nothing about that part changed.

## 6. Security notes (read this)

- Server passwords are encrypted at rest with Fernet (AES-based) and only decrypted on-screen for **admins**, on demand (click "show").
- Change `SECRET_KEY` in `config.py` (or set the `FLASK_SECRET_KEY` environment variable) before using this for anything beyond local testing.
- This is a **local, single-machine v1**. If you later want the rest of the team to access it (not just on your machine), we should add proper HTTPS, a real server deployment (not `debug=True`), and probably move auth to your company SSO/LDAP.
- Consider disabling the "show password" reveal-in-UI pattern longer term in favor of a "copy to clipboard without displaying" approach, and adding an audit log of who viewed which credential and when.

## 7. Suggested next features

- Manage Users screen (add/edit/deactivate viewers and admins from the UI)
- Audit log (who viewed a password, who edited what, timestamps)
- Search/filter on Server Inventory
- Email/Slack notification on new deployment record
- Export deployment history to Excel/CSV
