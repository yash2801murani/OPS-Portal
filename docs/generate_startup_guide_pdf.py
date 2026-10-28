"""
One-off generator for the branded Windows Server Startup / Migration Guide PDF.
Run this manually whenever docs/WINDOWS-SERVER-STARTUP-GUIDE.md is updated and
you want a refreshed PDF copy:

    venv\\Scripts\\python.exe docs\\generate_startup_guide_pdf.py

This is a documentation tool, not part of the running app.
"""

import os
from datetime import datetime

from fpdf import FPDF

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
PROJECT_DIR = os.path.dirname(BASE_DIR)
LOGO_PATH = os.path.join(PROJECT_DIR, "static", "img", "logo.png")
OUTPUT_PATH = os.path.join(BASE_DIR, "Arya-FinGroup-Ops-Portal-Windows-Startup-Guide.pdf")

NAVY_RGB = (15, 31, 61)
GOLD_RGB = (201, 162, 75)
GRAY_RGB = (110, 110, 110)


class _GuidePDF(FPDF):
    def header(self):
        text_x = 15
        if os.path.exists(LOGO_PATH):
            info = self.image(LOGO_PATH, x=15, y=10, h=12)
            text_x = 15 + info.rendered_width + 6
        self.set_xy(text_x, 10)
        self.set_font("Helvetica", "B", 14)
        self.set_text_color(*NAVY_RGB)
        self.cell(0, 6, "Arya FinGroup-Ops Portal", new_x="LMARGIN", new_y="NEXT")
        self.set_x(text_x)
        self.set_font("Helvetica", "B", 10)
        self.set_text_color(*GOLD_RGB)
        self.cell(0, 5, "Windows Server Startup / Migration Guide", new_x="LMARGIN", new_y="NEXT")

        self.set_draw_color(*GOLD_RGB)
        self.set_line_width(0.8)
        self.line(15, 27, 195, 27)
        self.ln(12)

    def footer(self):
        self.set_y(-15)
        self.set_font("Helvetica", "", 8)
        self.set_text_color(*GRAY_RGB)
        self.cell(0, 8, f"Page {self.page_no()} - Generated {datetime.now().strftime('%d %b %Y')}", align="C")


HTML_BODY = """
<p>This covers moving or standing up the Portal on a <b>new Windows Server</b>. There are
two scenarios - read the one that applies:</p>
<ul>
<li><b>A. Fresh install</b> - a brand-new server with no existing Portal data.</li>
<li><b>B. Migration</b> - moving the live, already-in-use Portal (with its real users,
server inventory, deployment history, etc.) to a new machine.</li>
</ul>
<p>Scenario B has one critical extra step (copying the <code>instance/</code> folder) that, if
skipped, <b>permanently breaks every encrypted server password already saved</b>.
Read the "Critical: the instance folder" section either way.</p>

<h2>Prerequisites</h2>
<table width="100%">
<tr><th width="30%">Requirement</th><th width="70%">Notes</th></tr>
<tr><td>Windows Server</td><td>Any version that can run Python 3.11+ (built/tested on Python 3.13)</td></tr>
<tr><td>Python 3.11+</td><td>Install from python.org - check "Add Python to PATH" during install</td></tr>
<tr><td>Network access</td><td>Outbound SSH (port 22, or whatever port each server uses) from this machine to the trading servers listed in Server Inventory</td></tr>
<tr><td>Administrator access</td><td>Needed for the firewall rule and (optionally) the Windows Service setup</td></tr>
<tr><td>The project files</td><td>A copy of the working Portal folder (zipped, or a git clone if this is ever put in source control)</td></tr>
</table>

<h2>A. Fresh install (new server, no existing data)</h2>
<p>Run these in <b>PowerShell</b> from the folder where you've copied the project
(e.g. <code>C:\\Apps\\Portal</code>):</p>
<pre># 1. Create and activate a virtual environment
cd C:\\Apps\\Portal
python -m venv venv
.\\venv\\Scripts\\Activate.ps1

# 2. Install dependencies
pip install -r requirements.txt

# 3. First run - creates instance\\, the SQLite databases,
#    the encryption key, and a default admin account
python app.py</pre>

<p>On first run you'll see output similar to:</p>
<pre>Created default admin -&gt; username: admin / password: ChangeMe123!
------------------------------------------------------------
  Run Deployment console: no accounts existed yet, created a default admin:
    username: admin
    password: &lt;a random generated password&gt;
------------------------------------------------------------</pre>

<p><b>Copy that Run Deployment console password down immediately</b> - it is randomly
generated and only ever shown once, in this console output.</p>

<p>Then: open the firewall port (see below), browse to
<code>http://localhost:5000</code>, log in as admin, change the password, add real
Server Inventory entries and user accounts, and set the app up to run persistently
(see "Running it persistently").</p>

<h2>B. Migration (moving an existing, live Portal)</h2>
<h3>Critical: the instance folder</h3>
<p>Everything that makes this your data instead of a blank install lives in one
folder: <code>instance\\</code>. It contains:</p>
<table width="100%">
<tr><th width="30%">File</th><th width="35%">What it is</th><th width="35%">What breaks if lost</th></tr>
<tr><td>arya_devops.db</td><td>Main SQLite database - users, servers, deployments, requests, Working Days, DATA-Ops history</td><td>All of it - back to a blank app</td></tr>
<tr><td>secret.key</td><td>The Fernet key used to encrypt every server's SSH password</td><td>Every saved server password becomes permanently undecryptable - no recovery, all would need re-entry</td></tr>
<tr><td>deploy_console_users.db</td><td>Separate login accounts for the Run Deployment console</td><td>Everyone's console login is lost; a new default admin auto-creates on next start</td></tr>
</table>
<p><b>You must copy this entire folder byte-for-byte to the new server</b>, before
ever running <code>python app.py</code> on it. If the app runs first and creates a
fresh instance folder, your old one will not match it.</p>

<h3>Migration steps</h3>
<pre># On the OLD server: stop the app first (Ctrl+C, or stop the service/task)

# Copy the whole project folder, excluding the old virtual environment
# (rebuild venv fresh on the new machine instead):
robocopy "\\\\OLD-SERVER\\C$\\Apps\\Portal" "C:\\Apps\\Portal" /MIR /XD venv __pycache__</pre>

<p>On the <b>new server</b>, with the full project folder (including its original
<code>instance\\</code> folder) already in place:</p>
<pre>cd C:\\Apps\\Portal
python -m venv venv
.\\venv\\Scripts\\Activate.ps1
pip install -r requirements.txt

# Do NOT delete or recreate instance\\ - it already has your real data.
python app.py</pre>

<p>You should <b>not</b> see the "Created default admin" messages this time - that
only fires when the databases are empty. If you do see them, stop and check that
the instance folder actually came across correctly before going further.</p>

<h2>Opening the firewall</h2>
<p>Flask needs to be reachable from other machines on the network, and by default
Windows Firewall blocks inbound connections to a new port. Run this <b>as
Administrator</b>, adjusting the port if you changed it from the default 5000:</p>
<pre>New-NetFirewallRule -DisplayName "Arya FinGroup-Ops Portal (TCP 5000)" `
    -Direction Inbound -Protocol TCP -LocalPort 5000 -Action Allow -Profile Any</pre>

<p>Verify it took effect:</p>
<pre>Get-NetFirewallRule -DisplayName "Arya FinGroup-Ops Portal (TCP 5000)" | Get-NetFirewallPortFilter</pre>

<p>If the server also needs to reach the NAS jump servers over SSH, make sure
outbound TCP 22 (or whichever port those boxes use) isn't blocked.</p>

<h2>Backing up the database</h2>
<p><code>backup_db.py</code> (in the project root) takes a safe, consistent
snapshot of both SQLite databases plus the Fernet encryption key, and writes them
to a timestamped folder on the network share:</p>
<pre>\\\\172.16.4.15\\common\\ops-portal-db-backup\\&lt;YYYY-MM-DD_HH-MM-SS&gt;\\
    arya_devops.db
    deploy_console_users.db
    secret.key</pre>
<p>It uses SQLite's own online backup API (not a plain file copy), so it is
<b>safe to run while the app is live</b> and actively being written to. It also
automatically prunes old backups, keeping the most recent 30 by default.</p>
<p>Run it manually any time:</p>
<pre>cd C:\\Apps\\Portal
.\\venv\\Scripts\\python.exe backup_db.py</pre>

<h3>Scheduling it to run weekly</h3>
<ol>
<li>Open Task Scheduler -&gt; Create Task.</li>
<li>General tab: name it "Arya Ops Portal - DB Backup".</li>
<li>Triggers tab: New -&gt; Weekly, check only Friday, at 5:00 PM (this is what's
actually configured on the production server - one backup per week, not daily).</li>
<li>Actions tab: New -&gt; Start a program:
Program/script: <code>C:\\Apps\\Portal\\venv\\Scripts\\python.exe</code>,
Arguments: <code>backup_db.py</code>,
Start in: <code>C:\\Apps\\Portal</code></li>
</ol>

<h3>Restoring from a backup</h3>
<p>Stop the app, copy the three files from the chosen timestamped backup folder
back into <code>instance\\</code> on the target server (overwriting what's there),
and start the app again. <b>Never restore arya_devops.db from one backup and
secret.key from a different one</b> - they must come from the same backup folder,
or encrypted server passwords become unreadable.</p>

<h2>Running it persistently</h2>
<p>Running <code>python app.py</code> in a console window only lasts until that
window closes or the server reboots. For a real deployment, pick one:</p>

<h3>Option 1 - Task Scheduler (simplest)</h3>
<ol>
<li>Open Task Scheduler -&gt; Create Task.</li>
<li>General tab: name it "Arya FinGroup-Ops Portal", check "Run whether user is
logged on or not", check "Run with highest privileges".</li>
<li>Triggers tab: New -&gt; At startup.</li>
<li>Actions tab: New -&gt; Start a program:
Program/script: <code>C:\\Apps\\Portal\\venv\\Scripts\\python.exe</code>,
Arguments: <code>app.py</code>,
Start in: <code>C:\\Apps\\Portal</code></li>
<li>Settings tab: uncheck "Stop the task if it runs longer than", since this task
should run indefinitely.</li>
</ol>

<h3>Option 2 - NSSM (runs as a real Windows Service)</h3>
<pre># Download nssm.exe from https://nssm.cc/ and place it on PATH, then:
nssm install "AryaOpsPortal" "C:\\Apps\\Portal\\venv\\Scripts\\python.exe" "app.py"
nssm set "AryaOpsPortal" AppDirectory "C:\\Apps\\Portal"
nssm set "AryaOpsPortal" Start SERVICE_AUTO_START
nssm start "AryaOpsPortal"</pre>

<h2>Verifying everything works</h2>
<ol>
<li>From the server itself: <code>http://localhost:5000</code> loads the login page.</li>
<li>From another machine on the network: <code>http://&lt;server-ip&gt;:5000</code> loads
the login page (confirms the firewall rule worked).</li>
<li>Log in, open Server Inventory - your real servers should all be there.</li>
<li>Open DATA-Ops -&gt; Logs Transfer / Market Stats Data / Capture Data - if these
load without a red "Could not reach the NAS" banner, SSH connectivity from this new
server is confirmed working.</li>
<li>If other internal servers call <code>/api/working-days</code>, re-test that from
one of them now that the app is running on its new IP address.</li>
</ol>

<h2>Quick command reference</h2>
<pre># Set up
python -m venv venv
.\\venv\\Scripts\\Activate.ps1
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
nssm restart "AryaOpsPortal"</pre>

<h2>If something goes wrong</h2>
<ul>
<li><b>"Could not reach the NAS via any jump server"</b> on the DATA-Ops pages -
the servers listed in NAS_JUMP_SERVER_NAMES (in app.py) must exist in Server
Inventory with working SSH credentials, and this machine must be able to reach
them over the network.</li>
<li><b>Server passwords won't decrypt / errors referencing Fernet</b> -
instance\\secret.key doesn't match the key that encrypted the passwords in
arya_devops.db. The instance folder wasn't migrated correctly - see the Critical
section above.</li>
<li><b>Port already in use</b> - something else (often IIS, via the W3SVC service)
is already bound to that port. Either stop that service, or change the port in the
last line of app.py (app.run(..., port=5000, ...)) and update the firewall rule to
match.</li>
</ul>
"""


def main():
    pdf = _GuidePDF(orientation="P", format="A4")
    pdf.set_title("Arya FinGroup-Ops Portal - Windows Server Startup Guide")
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.set_margins(15, 15, 15)
    pdf.add_page()
    pdf.set_font("Helvetica", size=10)
    pdf.set_text_color(20, 20, 20)
    pdf.write_html(HTML_BODY, table_line_separators=True)
    pdf.output(OUTPUT_PATH)
    print(f"Written: {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
