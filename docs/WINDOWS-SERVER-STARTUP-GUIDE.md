# Arya FinGroup-Ops Portal - Windows Server Startup / Migration Guide

This covers moving or standing up the Portal on a **new Windows Server**. There are
two scenarios - read the one that applies:

- **A. Fresh install** - a brand-new server with no existing Portal data.
- **B. Migration** - moving the *live, already-in-use* Portal (with its real users,
  server inventory, deployment history, etc.) to a new machine.

Scenario B has one critical extra step (copying the `instance/` folder) that, if
skipped, **permanently breaks every encrypted server password already saved**. Read
the [Critical: the `instance/` folder](#critical-the-instance-folder) section either
way.

---

## Prerequisites

| Requirement | Notes |
|---|---|
| Windows Server | Any version that can run Python 3.11+ (this app was built/tested on Python 3.13) |
| Python 3.11+ | Install from python.org, **check "Add Python to PATH"** during install |
| Network access | Outbound SSH (port 22, or whatever port each server uses) from this machine to the trading servers listed in Server Inventory |
| Administrator access | Needed for the firewall rule and (optionally) the Windows Service setup |
| The project files | Either a zipped copy of the working `Portal` folder, or a fresh git clone if this project is ever put in source control |

---

## A. Fresh install (new server, no existing data)

Run these in **PowerShell** from the folder where you've copied the project
(e.g. `C:\Apps\Portal`):

```powershell
# 1. Create and activate a virtual environment
cd C:\Apps\Portal
python -m venv venv
.\venv\Scripts\Activate.ps1

# 2. Install dependencies
pip install -r requirements.txt

# 3. First run - this creates the instance\ folder, the SQLite databases,
#    the encryption key, and a default admin account
python app.py
```

On first run you'll see something like:

```
Created default admin -> username: admin / password: ChangeMe123!
Please log in and change this immediately (or create a new admin and delete this one).
------------------------------------------------------------
  Run Deployment console: no accounts existed yet, created a default admin:
    username: admin
    password: <a random generated password>
  Log in at /run-deployment/login and create real accounts via /run-deployment/admin.
------------------------------------------------------------
```

**Copy that Run Deployment console password down immediately** - it's randomly
generated and only ever shown once, in this console output.

Then:

```powershell
# 4. Open the port in Windows Firewall (see section below) - required before
#    anyone else on the network can reach it
# 5. Browse to http://localhost:5000, log in as admin, change the password
# 6. Add real Server Inventory entries, create real user accounts for your team
# 7. Set this up to run persistently (see "Running it persistently" below)
```

---

## B. Migration (moving an existing, live Portal)

### Critical: the `instance/` folder

Everything that makes this *your* data instead of a blank install lives in one
folder: `instance\`. It contains:

| File | What it is | What breaks if you lose it |
|---|---|---|
| `arya_devops.db` | Main SQLite database - users, servers, deployments, requests, Working Days holidays, Logs Transfer / Market Stats / Capture Data / Alerts history | All of it - back to a blank app |
| `secret.key` | The Fernet encryption key used to encrypt every server's SSH password | **Every saved server password becomes permanently undecryptable.** There is no recovery - passwords would all need to be re-entered manually. |
| `deploy_console_users.db` | Separate login accounts for the Run Deployment console (intentionally a separate system from the main app's users) | Everyone's Run Deployment console login is lost; a new default admin gets auto-created on next start |

**You must copy this entire folder byte-for-byte to the new server.** Don't
regenerate it, don't run `python app.py` on the new server *before* copying it in -
if `app.py` runs first and creates a fresh `instance\` folder, your old one will not
match it.

### Migration steps

```powershell
# On the OLD server: stop the app first (Ctrl+C if running in a console,
# or stop the Windows Service / scheduled task if set up that way)

# Copy the whole project folder to the new server, however you prefer:
#   - a zipped copy over the network / a USB drive
#   - robocopy over SMB, e.g.:
robocopy "\\OLD-SERVER\C$\Apps\Portal" "C:\Apps\Portal" /MIR /XD venv __pycache__

# ^ /XD venv excludes the old virtual environment - rebuild it fresh on the
#   new machine instead (safer than copying a venv between machines).
```

On the **new server**, with the full project folder (including its original
`instance\` folder) in place:

```powershell
cd C:\Apps\Portal
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt

# Do NOT delete or recreate instance\ - it already has your real data.
# Just start the app - it will reuse the existing database and key as-is.
python app.py
```

You should **not** see the "Created default admin" messages this time - that only
fires when the databases are empty. If you do see them, stop and check that the
`instance\` folder actually came across correctly before going further.

---

## Opening the firewall

Flask needs to be reachable from other machines on the network, and by default
Windows Firewall blocks inbound connections to a new port. Run this **as
Administrator**, adjusting the port if you changed it from the default 5000:

```powershell
New-NetFirewallRule -DisplayName "Arya FinGroup-Ops Portal (TCP 5000)" `
    -Direction Inbound -Protocol TCP -LocalPort 5000 -Action Allow -Profile Any
```

Verify it took effect:

```powershell
Get-NetFirewallRule -DisplayName "Arya FinGroup-Ops Portal (TCP 5000)" | Get-NetFirewallPortFilter
```

If the server also needs to reach the NAS jump servers over SSH, make sure outbound
TCP 22 (or whichever port those boxes use) isn't blocked - outbound is rarely
restricted by default, but worth a quick check if the DATA-Ops pages can't connect.

---

## Backing up the database

`backup_db.py` (in the project root) takes a safe, consistent snapshot of both
SQLite databases plus the Fernet encryption key, and writes them to a timestamped
folder on the network share:

```
\\172.16.4.15\common\ops-portal-db-backup\<YYYY-MM-DD_HH-MM-SS>\
    arya_devops.db
    deploy_console_users.db
    secret.key
```

It uses SQLite's own online backup API (not a plain file copy), so it's **safe to
run while the app is live** and actively being written to - no risk of grabbing a
half-written file mid-save. It also automatically prunes old backups, keeping the
most recent 30 by default (`RETENTION_COUNT` at the top of the script).

Run it manually any time:

```powershell
cd C:\Apps\Portal
.\venv\Scripts\python.exe backup_db.py
```

### Scheduling it to run daily

Set this up once via Task Scheduler (similar to running the app itself):

1. Open **Task Scheduler** -> *Create Task*.
2. **General** tab: name it `Arya Ops Portal - DB Backup`.
3. **Triggers** tab: *New* -> *Weekly*, check only **Friday**, at **5:00 PM** (this
   is what's actually configured on the production server as of this writing - one
   backup per week, not daily).
4. **Actions** tab: *New* -> *Start a program*:
   - Program/script: `C:\Apps\Portal\venv\Scripts\python.exe`
   - Arguments: `backup_db.py`
   - Start in: `C:\Apps\Portal`
5. Optionally, on the **Actions** tab add `>> C:\Apps\Portal\backup.log 2>&1` style
   redirection via a small wrapper `.bat` file if you want a persistent log of each
   run's output, since Task Scheduler only keeps limited history by default.

### Restoring from a backup

Stop the app, then copy the three files from the chosen timestamped backup folder
back into `instance\` on the target server (overwriting what's there), and start the
app again. Because `secret.key` is backed up alongside the databases, restoring all
three together keeps encrypted server passwords readable - **never restore
`arya_devops.db` from one backup and `secret.key` from a different one.**

---

## Running it persistently

Running `python app.py` in a console window only lasts until that window closes or
the server reboots. For a real deployment, pick one:

### Option 1 - Task Scheduler (simplest)

1. Open **Task Scheduler** -> *Create Task*.
2. **General** tab: name it `Arya FinGroup-Ops Portal`, check *Run whether user is
   logged on or not*, check *Run with highest privileges*.
3. **Triggers** tab: *New* -> *At startup*.
4. **Actions** tab: *New* -> *Start a program*:
   - Program/script: `C:\Apps\Portal\venv\Scripts\python.exe`
   - Arguments: `app.py`
   - Start in: `C:\Apps\Portal`
5. **Settings** tab: uncheck *Stop the task if it runs longer than*, since this task
   should run indefinitely.

### Option 2 - NSSM (Non-Sucking Service Manager) - runs as a real Windows Service

```powershell
# Download nssm.exe from https://nssm.cc/ and place it somewhere on PATH, then:
nssm install "AryaOpsPortal" "C:\Apps\Portal\venv\Scripts\python.exe" "app.py"
nssm set "AryaOpsPortal" AppDirectory "C:\Apps\Portal"
nssm set "AryaOpsPortal" Start SERVICE_AUTO_START
nssm start "AryaOpsPortal"
```

A real service is generally more robust for production (auto-restarts on crash,
proper service management via `services.msc`), but Task Scheduler is perfectly fine
and much simpler to set up.

---

## Verifying everything works

1. From the server itself: `http://localhost:5000` loads the login page.
2. From another machine on the network: `http://<server-ip>:5000` loads the login
   page (confirms the firewall rule worked).
3. Log in, open **Server Inventory** - your real servers should all be there
   (migration) or you can start adding them (fresh install).
4. Open **DATA-Ops -> Logs Transfer / Market Stats Data / Capture Data** - these
   SSH out to the trading servers via Server Inventory credentials, so if they load
   without a red "Could not reach the NAS" banner, SSH connectivity from this new
   server is confirmed working.
5. If other internal servers call `/api/working-days`, re-test that from one of
   them now that the app is running on its new IP address.

---

## Quick command reference

```powershell
# Set up
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt

# Run (foreground, for testing)
python app.py

# Open the firewall (as Administrator, adjust port if changed)
New-NetFirewallRule -DisplayName "Arya FinGroup-Ops Portal (TCP 5000)" `
    -Direction Inbound -Protocol TCP -LocalPort 5000 -Action Allow -Profile Any

# Check what's listening on a port
Get-NetTCPConnection -LocalPort 5000 -State Listen

# NSSM service management (if used)
nssm start "AryaOpsPortal"
nssm stop "AryaOpsPortal"
nssm restart "AryaOpsPortal"
```

---

## If something goes wrong

- **"Could not reach the NAS via any jump server"** on the DATA-Ops pages -> the
  servers listed in `NAS_JUMP_SERVER_NAMES` (in `app.py`) must exist in Server
  Inventory with working SSH credentials, and this machine must be able to reach
  them over the network.
- **Server passwords won't decrypt / errors referencing Fernet** -> `instance\secret.key`
  doesn't match the key that encrypted the passwords in `arya_devops.db`. This means
  the `instance\` folder wasn't migrated correctly - see the Critical section above.
- **Port already in use** -> something else (often IIS, via the `W3SVC` service) is
  already bound to that port. Either stop that service, or change the port in the
  last line of `app.py` (`app.run(..., port=5000, ...)`) and update the firewall
  rule to match.
