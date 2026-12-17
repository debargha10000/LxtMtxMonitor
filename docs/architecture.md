# Architecture & Beginner's Guide

This guide explains how **LxtMtxMonitor** works from end to end in plain English so anyone new to Python or this codebase can understand, debug, and customize it.

---

## 1. What Pipeline Are We Monitoring?

```text
  [Upstream Source System]
             │
             ▼  drops .zip files
  ┌────────────────────────────────────────────────────────┐
  │  SFTP Server (LXT & MTX share or separate directories) │
  │   - LXT: LrfDataFile_<SITE>_<DDMMYY>.zip               │
  │   - MTX: <ID>_EXP_<YYYYMMDD>_V<VER>_<SITE>.zip         │
  └──────────┬───────────────────────────────┬─────────────┘
             │                               │
    LXT mover picks up              MTX mover picks up
             │                       (external server)
             ▼
  ┌────────────────────────────────────────────────────────┐
  │  Windows SMB Network Share (LXT 3-Phase Batch Flow)    │
  │                                                        │
  │  1. Root folder: LrfDataFile_<SITE>_<DDMMYY>.zip       │
  │     └─ lxtxtrct.bat / lxtxtrct2.bat unzips to XML      │
  │  2. Root folder: LrfDataFile_<ID>_<DDMMYY>.xml         │
  │     └─ lxtxtrct3.bat converts XML & cleans up          │
  │  3. Date folder: YYMMDD/<7-char>.lxt                   │
  │     (ZIP erased, XML moved to "done")                  │
  │  4. Archive:     YYMMDD/read/<7-char>.lxt              │
  │     (moved here once downstream sales app reads it)    │
  └────────────────────────────────────────────────────────┘
```

---

## 2. What Happens in a Single Monitor Run?

When you run `python -m src.main`, [`src/main.py`](../src/main.py) executes these steps in order:

1. **Load Config & Secrets ([`src/config.py`](../src/config.py))**
   - Reads `.env` for passwords (`SFTP_PASSWORD`, `NETWORK_PASSWORD`, `SMTP_PASSWORD`, etc.).
   - Reads `config/config.json` (or `--local` -> `config/config.local.json`), compiles all regexes, checks types/ranges, and verifies every required password exists.
   - If anything is invalid, exits immediately with code **`2`**.

2. **Initialize Logging ([`src/logger.py`](../src/logger.py))**
   - Prints `INFO+` (or configured level) to the console and writes `DEBUG+` logs to `logs/monitor_YYYY-MM-DD.log`.
   - Deletes log files older than `max_log_retention_days`.

3. **Load Persistent State ([`src/state_store.py`](../src/state_store.py))**
   - Reads `data/monitor_state.json`, which remembers:
     - `active_alerts`: Which issues are currently open and when we last emailed about them.
     - `activity`: When each flow/stage last saw a **new** file (using `name|mtime|size` signatures so stuck files do not reset the clock, and empty folders do not trigger false alarms if files moved fast between checks).
     - `reporting.last_email_date`: Prevents sending duplicate `daily_at` summary emails on the same day.

4. **Inspect SFTP ([`src/monitors/sftp_monitor.py`](../src/monitors/sftp_monitor.py))**
   - Groups enabled flows that share the same `(host, port, username, remote_directory)` so it only logs in once.
   - Flags non-allowed extensions or unrecognized filenames (`SFTP_DISALLOWED_FILE`).
   - Flags valid files older than `stuck_minutes` (`SFTP_FILE_STUCK_<FLOW>`).
   - Evaluates rolling inactivity and daily `expected_by_time` cutoffs ([`src/monitors/schedule_checks.py`](../src/monitors/schedule_checks.py)) (`SFTP_NO_ACTIVITY_<FLOW>`).

5. **Inspect Network Share ([`src/monitors/share_monitor.py`](../src/monitors/share_monitor.py))**
   - Uses [`NetworkShareClient`](../src/clients/smb_client.py) (`smb` mode via `smbprotocol`, or `local` mode for offline testing).
   - Scans the share root, `YYMMDD` date folders, and the newest 2 `YYMMDD/read/` archive folders.
   - Checks `is_file_locked()` before alerting so files actively being copied are not falsely flagged.
   - Emits issues for stuck ZIPs (`SHARE_ZIP_STUCK`), stuck XMLs (`SHARE_XML_STUCK`), malformed/unexpected files (`SHARE_UNEXPECTED_FILE`), 0-byte files (`SHARE_CORRUPT_FILE`), unprocessed `.lxt` files (`SHARE_LXT_UNPROCESSED`), and arrival absence (`SHARE_NO_ACTIVITY_ZIP`).

6. **Route Alerts & Recoveries ([`src/alerting/alert_manager.py`](../src/alerting/alert_manager.py))**
   - Skips sending if an issue is still inside `cooldown_minutes`.
   - Routes each issue code to its configured `recipient_groups`, sending **one consolidated email per recipient**.
   - Updates cooldown state **only if delivery succeeds** (so SMTP hiccups retry on the next cycle).
   - Sends a `[RECOVERY]` email when a previously active issue disappears.

7. **Generate & Save Reports ([`src/reporting/report_generator.py`](../src/reporting/report_generator.py))**
   - Saves local reports (`html`, `json`, `csv`) into **date-wise folders**: `reports/YYYY-MM-DD/monitor_report_YYYYMMDD_HHMMSS.<ext>`.
   - Deletes reports and empty date folders older than `retention_days`.
   - Optionally emails a mobile-responsive HTML + plain-text summary (`every_run` or `daily_at`).

8. **Save State & Exit**
   - Atomically writes `data/monitor_state.json` (via a `.tmp` file rename so crashes never corrupt JSON).
   - Exits with **`0`** if `HEALTHY`, or **`1`** if `DEGRADED` / `ERROR`.

---

## 3. Folder & File Cheat Sheet

| Path | Purpose |
| :--- | :--- |
| `src/main.py` | CLI entrypoint (`--check-connections`, `--dry-run`, `--loop`, etc.) |
| `src/config.py` | JSON + `.env` loader, validator, and dataclasses |
| `src/models.py` | Data containers (`FileRecord`, `Issue`, `StageMetrics`, `MonitorReport`) |
| `src/logger.py` | Console + daily rotating file logger (`logs/monitor_YYYY-MM-DD.log`) |
| `src/state_store.py` | Persistent JSON state (`data/monitor_state.json`) |
| `src/clients/` | Protocol wrappers for SFTP (`paramiko`), SMB/local, and SMTP |
| `src/monitors/` | Inspection rules for SFTP, Network Share, and schedules |
| `src/alerting/` | Cooldowns, recovery detection, recipient routing, HTML alert emails |
| `src/reporting/` | Date-wise HTML/JSON/CSV report writer, cleanup, and summary emails |
| `tests/` | Automated unit & end-to-end tests (`unittest`) |
| `config/` | `config.example.json` (template) and `config.json` / `config.local.json` |
| `reports/YYYY-MM-DD/` | Generated monitoring reports grouped by date |
