# DATA-Ops: How It Works

This explains the four pages under the **DATA-Ops** menu in Arya FinGroup-Ops Portal:
**Logs Transfer**, **Market Stats Data**, **Capture Data**, and **Alerts**.

## The one-line version

The Portal does not produce, move, or store any of this data itself. It only **looks** at
folders that already exist on the NAS (via SSH to a server that has the NAS mounted),
remembers what it saw in its own small database, and shows that as a calendar of
green/red dots. It never touches the NAS files themselves (no writes, no deletes).

---

## Architecture

```mermaid
flowchart LR
    subgraph Browser
        U[Ops team member]
    end

    subgraph Portal["Arya FinGroup-Ops Portal (Flask app)"]
        R[DATA-Ops routes<br/>logs_transfer / mkt_stats_transfer /<br/>capture_data / alerts]
        DB[(SQLite cache<br/>LogTransferCheck<br/>MktStatsCheck<br/>CaptureCheck)]
    end

    subgraph Net["Trading network"]
        J["Jump server<br/>e.g. SENSEX-1-LINUX<br/>(has /mnt/nas mounted)"]
    end

    subgraph NAS["NAS (172.16.4.21)"]
        F1["/mnt/nas/data/daily_logs/&lt;server&gt;/mkt|oms"]
        F2["/mnt/nas/data/mkt_stats_data/&lt;date&gt;/&lt;exchange&gt;"]
        F3["/mnt/nas/data/capture/&lt;feed&gt;/&lt;date&gt;"]
    end

    U -- "opens a DATA-Ops page" --> R
    R -- "1. read cache first" --> DB
    R -- "2. if stale or missing,\nSSH + run find/ls/du" --> J
    J -- "reads the NFS mount\n(read-only)" --> F1
    J --> F2
    J --> F3
    J -- "plain text result\n(key|count|...)" --> R
    R -- "3. upsert result" --> DB
    DB -- "4. render calendar" --> U
```

Key points:

- **One SSH hop reaches everything.** The NAS share (`172.16.4.21:/volume1/NAS-002`) is
  mounted at `/mnt/nas` on several trading servers. The Portal just needs to reach *one*
  of them (`SENSEX-1-LINUX`, `IFSC-1-LINUX`, ... - tried in that order, first one that
  answers wins) to see every server's / exchange's / feed's folder.
- **Credentials already exist.** It reuses the same SSH username/password already stored
  (encrypted) in Server Inventory - nothing new to configure.
- **The check is read-only.** Every command is a `find`, `ls`, `[ -d ... ]`, or `du` -
  nothing is ever written, moved, or deleted on the NAS.
- **Results are cached**, so the Portal doesn't SSH on every single page view - see
  [Caching rules](#caching-rules) below.

---

## What each page actually checks

### 1. Logs Transfer (`/logs-transfer`)

Watches `/mnt/nas/data/daily_logs/<server>/{mkt,oms}/` for each of
`ifsc-1, ifsc-2, ifsc-3, sensex-1, sensex-2, sensex-3, sensex-4`.

For a given calendar day, it runs (conceptually, for each server):

```bash
find "/mnt/nas/data/daily_logs/sensex-1/mkt" -type f \
     -newermt "2026-10-16 00:00:00" ! -newermt "2026-10-17 00:00:00" | wc -l
```

This counts files **modified within that exact 24-hour window** - not just "any files
present". That's what makes it safe to re-check the same folder on a later day without
old files being mistaken for new ones.

| mkt files | oms files | Status |
|---|---|---|
| >0 | >0 | **OK** (green) |
| >0 or >0 (only one) | | **Partial** (amber) |
| 0 | 0 | **Missing** (red) |

### 2. Market Stats Data (`/mkt-stats-transfer`)

Watches `/mnt/nas/data/mkt_stats_data/<YYYYMMDD>/<exchange>/` for
`BSE, CME, IFSC, MCX, NSE`.

For a given date + exchange, it runs:

```bash
[ -d "/mnt/nas/data/mkt_stats_data/20261016/NSE" ] && echo present || echo missing
# if present, also:
ls "/mnt/nas/data/mkt_stats_data/20261016/NSE"   # e.g. "fo" or "fo,tt"
```

This is a **folder-existence** check (not a file count) - the exchange folder either
exists for that date or it doesn't. If it exists, the Portal also lists which segment
sub-folders (`fo`, `tt`, etc.) are inside, shown on hover.

### 3. Capture Data (`/capture-data`)

Watches `/mnt/nas/data/capture/<feed>/<YYYYMMDD>/` for
`bse, ifsc, mcx, nse, quincy, tt`.

```bash
[ -d "/mnt/nas/data/capture/nse/20261016" ] && \
  find "/mnt/nas/data/capture/nse/20261016" -type f | wc -l
```

Folder exists → count every file inside it (recursively). Folder missing → 0.

### 4. Alerts (`/alerts`)

Not its own data source - it just re-reads the cached results from the three checks
above for whichever month is selected, and shows anything that came back **missing or
partial** as three separate tables. It also:

- Skips **weekends**.
- Skips **exchange holidays** (same holiday list as the Working Days page).
- Skips **today** entirely - today's trading day isn't over yet, so an empty folder
  just means "hasn't arrived yet", not "missed". Today instead shows as **Running**
  (pulsing blue) on the three source pages.
- Skips anything **before the feature existed** (e.g. Logs Transfer only started
  tracking from 16 Oct 2026, when those NAS folders were first created - nothing
  before that is a real gap, there's simply no data to expect).

---

## Status legend (used on all three calendar pages)

| Dot | Meaning |
|---|---|
| 🟢 Green (`ok`) | Data found for that day |
| 🟡 Amber (`partial`) | Only part of the expected data found (Logs Transfer only) |
| 🔴 Red (`missing`) | Checked, nothing found |
| 🔵 Pulsing blue (`running`) | Today - trading day still in progress, not checked as "missing" yet |
| ⬜ Grey (`weekend`) | Saturday/Sunday - not expected to have data |
| 🔷 Blue-grey (`holiday`) | Recorded exchange holiday - not expected to have data |
| White dashed (`unknown`) | Date is in range but hasn't been checked yet |
| White dotted (`not_tracked`) | Before the NAS folder existed - not applicable |
| Very light (`future`) | Date hasn't happened yet |

---

## Caching rules

Every check result is written to one of three small SQLite tables
(`log_transfer_checks`, `mkt_stats_checks`, `capture_checks` - one row per
server/exchange/feed **and** calendar date).

- **A date that was never checked** → always gets checked live via SSH.
- **Today or yesterday** → re-checked if the last check is more than **10 minutes**
  old (since the day may still be filling in).
- **Anything older** → served straight from the cache, no SSH call at all. This is
  safe because history on the NAS doesn't change once written - so browsing back
  through old months (e.g. on Market Stats Data or Capture Data) costs nothing after
  the first visit.

An admin/devops user can also force an immediate re-check with the **"Check Now"**
button on each page.

---

## What this does *not* do

- It does **not** know what script, job, or process actually writes the files onto
  the NAS in the first place (rsync, the trading applications, a capture daemon,
  etc.) - that's entirely outside the Portal, on infrastructure it doesn't manage.
  It only observes the end result: did the expected file(s) show up or not.
- It does **not** modify anything on the NAS.
- It does **not** poll continuously in the background - checks only happen when
  someone opens a page (or clicks "Check Now"), subject to the caching rules above.
