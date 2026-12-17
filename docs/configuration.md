# Configuration Reference

`LxtMtxMonitor` separates **secrets** (stored in `.env` or OS environment variables) from **operational behavior** (stored in JSON under `config/`).

> **Security Note:** `.gitignore` ignores `.env` and all `config/*.json` files except `config/config.example.json`. Never commit real credentials, hostnames, IPs, or internal file paths.

## 1. Environment Variables (`.env`)

Config JSON fields ending in `_env_var` specify the environment variable name to read at runtime:

- `SFTP_PASSWORD`: Password for SFTP flows using `auth_type = "password"`.
- `NETWORK_USERNAME`: SMB share username (e.g., `DOMAIN\service_account`).
- `NETWORK_PASSWORD`: SMB share password.
- `SMTP_USERNAME` / `SMTP_PASSWORD`: SMTP credentials when `auth_mode = "login"`.
- `SMTP_FROM` *(optional)*: Default sender address when `from_address` is blank in JSON.

## 2. JSON Sections (`config/config.example.json`)

### `general`
- `environment`: Display label shown in logs and reports.
- `monitor_interval_minutes`: Default polling interval used by `--loop`.
- `log_directory`: Directory for date-wise `monitor_YYYY-MM-DD.log` files.
- `log_level`: `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`.
- `max_log_retention_days`: Days to retain rotated logs.
- `state_file_path`: JSON file tracking active alerts, cooldowns, and last-seen activity.

### `sftp_flows` (list)
Each entry represents one logical SFTP flow (e.g., `LXT`, `MTX`). Flows sharing the same `(host, port, username, remote_directory)` are inspected in a single SFTP session; to split a flow to a different server or directory, edit its `connection` or `remote_directory`.

- `name`, `enabled`, `remote_directory`
- `connection`: `host`, `port`, `username`, `auth_type` (`"password"` or `"key"`), `password_env_var`, `ssh_key_path`, `host_key_policy` (`"strict"` or `"auto_add"`), `known_hosts_path`, `timeout_seconds`.
- `file_rules`:
  - `allowed_extensions`: Extensions allowed in the directory (e.g., `[".zip"]`).
  - `filename_pattern`: Regex matching valid filenames for this flow:
    - LXT (`^LrfDataFile_[A-Za-z0-9]+_\d{6}\.zip$`): matches e.g. `LrfDataFile_BFS19_010826.zip`.
    - MTX (`^\d+_EXP_\d{8}_V\d+_[A-Za-z0-9]+\.zip$`): matches e.g. `28301453_EXP_20251130_V0208_IRE.zip`.
  - `ignore_patterns`: Optional regexes for files to skip.
- `thresholds`:
  - `stuck_minutes`: Alert if a matching file sits on SFTP longer than this.
  - `inactivity_minutes`: Rolling window (or `null` to disable) to alert when no new files appear.
  - `inactivity_active_days` & `inactivity_active_hours`: Optional weekday/time window for rolling inactivity.
  - `expected_schedule`: Daily cutoff (`enabled`, `days_of_week`, `expected_by_time` in `HH:MM`).

### `network_share`
- `enabled`, `name`
- `connection`: `mode` (`"smb"` or `"local"`), `host`, `share_path`, `username_env_var`, `password_env_var`, `timeout_seconds`.
- `patterns`: Regexes for `inbound_zip` (e.g. `LrfDataFile_BFS19_010826.zip`), `extracted_xml` (e.g. `LrfDataFile_18263221_010826.xml`), `date_folder` (e.g. `261125`), `lxt_file` (e.g. `8263221.lxt`), `archive_subfolder` (`"read"`), `ignored_root_files` (e.g., `["done", "thumbs.db"]`), `ignored_root_extensions` (e.g., `[".bat"]`).
- `thresholds`: `zip_stuck_minutes`, `xml_stuck_minutes`, `lxt_unprocessed_minutes`, `zero_byte_grace_minutes`, `zip_inactivity_minutes`, `inactivity_active_days`, `inactivity_active_hours`, `expected_schedule`.

### `alerting`
- `enabled`, `subject_prefix`, `cooldown_minutes`, `send_recovery_alert`
- `dry_run_mailbox_dir`: Optional directory to write `.html` alert/report files instead of sending real SMTP emails (useful in test environments).
- `smtp`: `host`, `port`, `security` (`"starttls"`, `"ssl"`, `"none"`), `auth_mode` (`"login"`, `"none"`), `username_env_var`, `password_env_var`, `from_address`, `from_address_env_var`, `envelope_from`, `timeout_seconds`.
- `recipient_groups`: Named lists of email addresses.
- `routing_rules`: Maps issue codes to group names or literal emails (with `"*"` as default fallback).

#### Supported Issue Codes
- `SFTP_CONNECTION_ERROR`, `SFTP_DISALLOWED_FILE`, `SFTP_FILE_STUCK_<FLOW>`, `SFTP_NO_ACTIVITY_<FLOW>`
- `SHARE_CONNECTION_ERROR`, `SHARE_ZIP_STUCK`, `SHARE_XML_STUCK`, `SHARE_UNEXPECTED_FILE`, `SHARE_LXT_UNPROCESSED`, `SHARE_CORRUPT_FILE`, `SHARE_NO_ACTIVITY_ZIP`

### `reporting`
- `enabled`
- `save_local`: `enabled`, `directory`, `formats` (any subset of `["html", "json", "csv"]`), `retention_days`. Files are saved under `<directory>/YYYY-MM-DD/monitor_report_YYYYMMDD_HHMMSS.<ext>` and auto-deleted after `retention_days`.
- `send_email`: `enabled`, `recipients`, `subject_prefix`, `schedule_mode` (`"every_run"` or `"daily_at"`), `send_at_time` (`HH:MM`).
