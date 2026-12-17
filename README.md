# LxtMtxMonitor

Modular, configuration-driven monitor for **LXT** and **MTX** file transfer pipelines across SFTP and Windows SMB network shares.

## Key Capabilities

- **Multi-Flow SFTP Monitoring (`LXT` & `MTX`)**:
  - Validates files against allowed extensions and per-flow filename regexes.
  - Flags disallowed or unrecognized files that can block upstream generation/transfer.
  - Flags files stuck on SFTP beyond configurable age thresholds.
  - Supports multiple flows sharing one SFTP directory or pointing to separate SFTP servers/paths purely via configuration.
- **LXT Network Share 3-Phase & Archive Monitoring**:
  - Authenticates to SMB shares via `smbprotocol` (`smbclient`) or runs in `local` mode for offline testing.
  - Tracks inbound `.zip` files, extracted `.xml` files, malformed filenames (e.g., stray spaces), zero-byte corrupt files, `YYMMDD\*.lxt` files waiting for downstream pickup, and `read` archive activity.
- **Dual Prolonged-Absence Detection**:
  - Supports both **rolling inactivity windows** (with configurable active days/hours) and **daily expected-by schedules**, backed by persistent state so fast movers emptying directories do not trigger false alarms.
- **Per-Issue Alert Routing & Cooldowns**:
  - Routes each issue code to configurable recipient groups or email addresses, consolidates alerts per recipient, enforces cooldowns, and sends routed recovery notifications.
- **Transfer Monitoring Reports**:
  - Saves local reports (`html`, `json`, `csv`) in date-wise folders (`reports/YYYY-MM-DD/`) with automatic retention cleanup and optionally emails mobile-responsive summaries (`every_run` or `daily_at`).

## Documentation

- [Architecture & Beginner's Guide](docs/architecture.md) — Plain-English walkthrough of the pipeline, state tracking, and every module.
- [Configuration Reference](docs/configuration.md) — Full JSON and `.env` reference with filename pattern examples.
- [Original Requirements](docs/requirement.md) — Background on the LXT/MTX pipeline and batch scripts.

## Project Layout

```text
LxtMtxMonitor/
├── .env.example                 # Template for secret environment variables
├── config/
│   └── config.example.json      # Placeholder configuration template (copy to config.json)
├── docs/
│   ├── architecture.md          # Beginner-friendly end-to-end walkthrough
│   ├── configuration.md         # Full configuration reference
│   └── requirement.md           # Original pipeline requirements
├── reports/
│   └── YYYY-MM-DD/              # Date-wise generated reports (HTML/JSON/CSV)
├── src/
│   ├── main.py                  # CLI entrypoint
│   ├── config.py                # JSON + .env loader and validator
│   ├── models.py                # FileRecord, Issue, StageMetrics, MonitorReport
│   ├── logger.py                # Console and daily rotating file logger
│   ├── state_store.py           # Atomic JSON state persistence
│   ├── clients/                 # SFTP, SMB/local, and SMTP wrappers
│   ├── monitors/                # SFTPMonitor, NetworkShareMonitor, schedule checks
│   ├── alerting/                # AlertManager (routing, cooldowns, recovery)
│   └── reporting/               # ReportGenerator (HTML, JSON, CSV, email)
└── tests/                       # Unit and integration tests
```

## Quick Start

1. **Create virtual environment and install dependencies**:
   ```powershell
   python -m venv venv
   .\venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
2. **Configure secrets and settings**:
   - Copy `.env.example` to `.env` and set your credentials (`SFTP_PASSWORD`, `NETWORK_USERNAME`, `NETWORK_PASSWORD`, `SMTP_USERNAME`, `SMTP_PASSWORD`).
   - Copy `config/config.example.json` to `config/config.json` (or `config/config.local.json`) and update hosts, paths, regexes, thresholds, and recipients.
3. **Verify live connectivity**:
   ```powershell
   .\venv\Scripts\python.exe -m src.main --config config\config.json --check-connections
   ```
4. **Run a dry-run inspection (no emails, no state changes)**:
   ```powershell
   .\venv\Scripts\python.exe -m src.main --config config\config.json --dry-run
   ```
5. **Run a full monitoring cycle**:
   ```powershell
   .\venv\Scripts\python.exe -m src.main --config config\config.json
   ```
   Or poll continuously for local testing:
   ```powershell
   .\venv\Scripts\python.exe -m src.main --local --loop --interval 60
   ```

## Exit Codes

- `0`: Pipeline `HEALTHY` (or all `--check-connections` checks passed).
- `1`: Pipeline `DEGRADED` / `ERROR` (or a connection check failed).
- `2`: Configuration or environment secret validation error.

## Running Tests

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```
