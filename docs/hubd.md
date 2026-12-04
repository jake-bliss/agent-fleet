# `adw-hubd` — Local SQLite WAL Coordination & Telemetry Daemon

`adw-hubd` (`bin/adw-hub`, `hubd/`) is a zero-dependency Python 3.11+ daemon backed by SQLite in WAL mode (`~/.local/share/adw-hubd/adw.db`, ~10 MB RSS, ~10 ms `/api/brief`).

## What it provides
- **SQLite WAL state (`hubd/db.py`):** stores work items, epic segments, signed review receipts, alert fingerprints, mate memory, reaped sessions, and per-turn token/cost telemetry (`turn_telemetry`).
- **Incremental multi-provider telemetry (`hubd/telemetry_shipper.py`):** runs every 2 minutes via `systemd/adw-telemetry-ship.timer`, using fast `os.scandir` byte-offset cursors to ingest Claude JSONL turns plus Antigravity (`agy`) review, shadow-A/B, and worker runs.
- **Codified second mate (`hubd/second_mate.py`):** deterministic structural alert fingerprinting (collapsing noisy alert variants and escalating only on true spikes) and empirical ask routing with hard-gate protections.
- **Cryptographic trust plane (`hubd/crypto.py`):** verifies human approvals (`Tailscale-User-Login` or HMAC signature) and hub-signed review receipts.
- **Cgroup runner & automated revert-check (`hubd/runner.py`):** runs ephemeral stages inside systemd memory limits (on Linux) and verifies new tests actually fail when the app change is reverted.

## Running
```bash
adw-hub serve --port 4519
adw-hub ship-telemetry --hours 168
```
Or install `systemd/adw-hubd.service` and `systemd/adw-telemetry-ship.{service,timer}`.
