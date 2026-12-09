# `adw-hubd` — Local SQLite WAL Coordination, Telemetry & Observability Daemon

`adw-hubd` (`bin/adw-hub`, `hubd/`) is a lightweight Python 3.11+ daemon backed by SQLite in WAL mode (`~/.local/share/adw-hubd/adw.db`, ~10 MB RSS, ~10 ms `/api/brief`).

## What it provides
- **SQLite WAL state (`hubd/db.py`):** stores work items, epic segments, signed review receipts, alert fingerprints, mate memory, reaped sessions, per-turn token/cost telemetry (`turn_telemetry`), skill invocation costs (`skill_loads`), recurring friction notes (`papercuts`), pre-push `verification_stamps`, and reviewer `finding_dispositions`.
- **Incremental multi-provider telemetry (`hubd/telemetry_shipper.py`):** runs every 2 minutes via `systemd/adw-telemetry-ship.timer`, using fast `os.scandir` byte-offset cursors to ingest Claude JSONL turns, skill loads, Antigravity (`agy`) runs, and fallback `verification-stamps.jsonl` records written from non-hub worker boxes.
- **Skill observability, papercuts & MCP bloat audit (`hubd/skills_obs.py`, `bin/adw-papercut`):**
  - `adw-hub skill-report --days 7` — invocation counts, sessions, and cost-per-invocation per skill.
  - `adw-hub skill-lint` — flags bloated `SKILL.md` bodies (>500 lines), missing recovery sections, stale local paths, and cross-host hash drift (`ADW_LINT_HOSTS`).
  - `adw-hub mcp-audit --days 7` — identifies unused inherited global MCP servers/plugins and measures Turn-1 context token p50/p90.
  - `adw-papercut add|search|list` — deduplicated friction log across hosts.
- **Verification stamps & reviewer precision (`hubd/skills_obs.py`):**
  - `POST /api/verify/stamp` (non-blocking emit from `prepush-gate`, JSONL fallback on non-hub hosts).
  - `adw-hub record-disposition` (`fixed`, `false_positive`, `pre_existing`, `flag_dark`, `accepted_risk`, `ignored`).
  - `adw-hub verify-report --days 7` — `.adw/evidence.md` coverage, auto fix-delta usage, tamper signals, and per-reviewer precision (`fixed / (fixed + false_positive)`).
- **Diff-triggered reliability checklist (`hubd/checklist.py`):** filters `$ADW_HOME/review/reliability-checklist.yml` against each diff and injects at most 8 matched incident-backed checks into `codex-review` and `neon-review`.
- **Read-only Phase 1 Kaizen digest (`hubd/kaizen.py`):**
  - `adw-hub kaizen-digest --days 7 --md --save` — `$0`-LLM 5-pillar diagnostic scorecard comparing live telemetry against `$ADW_HOME/baseline.json` and emitting at most 2 ranked, read-only improvement proposals.
- **Codified second mate (`hubd/second_mate.py`):** deterministic structural alert fingerprinting and empirical ask routing with hard-gate protections.
- **Safe idle-tab reaper (`hubd/reaper.py`):** guards active leads, `awaiting*` segments, open asks, active `adw-status --until` timers, and live non-MCP child processes before reaping, and notifies the parent lead with a `reaped_id` for `adw-hub resume`.
- **Cryptographic trust plane (`hubd/crypto.py`):** verifies human approvals (`Tailscale-User-Login` or HMAC signature) and hub-signed review receipts.
- **Cgroup runner & automated revert-check (`hubd/runner.py`):** runs ephemeral stages inside systemd memory limits (on Linux) and verifies new tests actually fail when the app change is reverted.

## Running
```bash
adw-hub serve --port 4519
adw-hub health
adw-hub ship-telemetry --hours 168
adw-hub verify-report --days 7
adw-hub kaizen-digest --days 7 --md --save
```
Or install `systemd/adw-hubd.service` and `systemd/adw-telemetry-ship.{service,timer}`.
