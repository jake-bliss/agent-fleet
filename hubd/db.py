import json, os, sqlite3, time
from pathlib import Path

DEFAULT_STATE_DIR = Path.home() / ".local/share/adw-hubd"
DEFAULT_DB_PATH = DEFAULT_STATE_DIR / "adw.db"

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS work_items (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('decision','todo','request','interrupt','browser_job')),
    status TEXT NOT NULL CHECK (status IN ('open','auto_approved','answered','escalated','done','cancelled')),
    ask_class TEXT,
    epic TEXT,
    title TEXT NOT NULL,
    body TEXT DEFAULT '',
    recommend TEXT,
    choice TEXT,
    answered_by TEXT,
    trust_proof TEXT,
    note TEXT DEFAULT '',
    meta_json TEXT DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_work_status_kind ON work_items(status, kind);
CREATE INDEX IF NOT EXISTS idx_work_epic ON work_items(epic);

CREATE TABLE IF NOT EXISTS segments (
    id TEXT PRIMARY KEY,
    epic TEXT NOT NULL,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    worktree TEXT,
    head_sha TEXT,
    pr_number INTEGER,
    tier TEXT NOT NULL DEFAULT 'med' CHECK (tier IN ('low','med','high','flag-check')),
    status TEXT NOT NULL CHECK (status IN (
        'init','build','codex_review','second_review','fix','push','ci_wait','ship','done','blocked'
    )),
    mode TEXT NOT NULL DEFAULT 'ephemeral' CHECK (mode IN ('ephemeral','legacy')),
    session_id TEXT,
    rounds INTEGER NOT NULL DEFAULT 0,
    wall_s REAL NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    peak_rss_mb REAL NOT NULL DEFAULT 0,
    handoff_json TEXT DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_seg_epic_status ON segments(epic, status);

CREATE TABLE IF NOT EXISTS review_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    sha TEXT NOT NULL,
    patch_id TEXT DEFAULT '',
    reviewer TEXT NOT NULL CHECK (reviewer IN ('codex','neon','claude')),
    verdict TEXT NOT NULL CHECK (verdict IN ('pass','fail','skip')),
    tier TEXT DEFAULT '',
    found INTEGER DEFAULT 0,
    sev TEXT DEFAULT 'none',
    wall_s REAL DEFAULT 0,
    run_id TEXT DEFAULT '',
    report_path TEXT DEFAULT '',
    verified INTEGER NOT NULL DEFAULT 1 CHECK (verified IN (0,1)),
    hmac_sig TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_receipt_repo_sha ON review_receipts(repo, sha, reviewer);
CREATE INDEX IF NOT EXISTS idx_receipt_repo_pid ON review_receipts(repo, patch_id, reviewer);

CREATE TABLE IF NOT EXISTS alert_fingerprints (
    fingerprint TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    service TEXT NOT NULL,
    route TEXT NOT NULL,
    status_code TEXT NOT NULL,
    error_class TEXT NOT NULL,
    disposition TEXT NOT NULL DEFAULT 'watch' CHECK (disposition IN ('watch','suppress','escalate')),
    total_events INTEGER NOT NULL DEFAULT 0,
    occurrences INTEGER NOT NULL DEFAULT 0,
    sample_msg TEXT DEFAULT '',
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS mate_memory (
    key TEXT PRIMARY KEY,
    category TEXT NOT NULL CHECK (category IN ('standing_rule','hold','relay','context','escalation')),
    value TEXT NOT NULL,
    expires_at REAL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS pilot_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    segment_id TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('ephemeral','legacy')),
    stage TEXT NOT NULL,
    model TEXT DEFAULT '',
    wall_s REAL NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    peak_rss_mb REAL NOT NULL DEFAULT 0,
    exit_code INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pilot_seg ON pilot_metrics(segment_id);

CREATE TABLE IF NOT EXISTS reaped_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pane_id TEXT NOT NULL,
    machine TEXT NOT NULL,
    name TEXT DEFAULT '',
    cwd TEXT NOT NULL,
    session_id TEXT NOT NULL,
    epic TEXT DEFAULT '',
    idle_hours REAL NOT NULL,
    reaped_at REAL NOT NULL,
    resumed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_reaped_sid ON reaped_sessions(session_id);

CREATE TABLE IF NOT EXISTS turn_telemetry (
    msg_id TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tok INTEGER NOT NULL DEFAULT 0,
    cache_read_tok INTEGER NOT NULL DEFAULT 0,
    cache_write_tok INTEGER NOT NULL DEFAULT 0,
    output_tok INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turn_ts ON turn_telemetry(ts);
CREATE INDEX IF NOT EXISTS idx_turn_role ON turn_telemetry(role, ts);


CREATE TABLE IF NOT EXISTS skill_loads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    skill_path TEXT NOT NULL,
    sha8 TEXT NOT NULL DEFAULT '',
    bytes_read INTEGER NOT NULL DEFAULT 0,
    load_count INTEGER NOT NULL DEFAULT 1,
    ts REAL NOT NULL,
    UNIQUE(session_id, skill_path, sha8)
);
CREATE INDEX IF NOT EXISTS idx_skill_loads_path ON skill_loads(skill_path, sha8);
CREATE INDEX IF NOT EXISTS idx_skill_loads_ts ON skill_loads(ts);

CREATE TABLE IF NOT EXISTS papercuts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tool_or_skill TEXT NOT NULL,
    symptom TEXT NOT NULL,
    workaround TEXT DEFAULT '',
    host TEXT DEFAULT '',
    agent TEXT DEFAULT '',
    occurrences INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','fixed','wontfix')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_papercuts_tool ON papercuts(tool_or_skill, status);

CREATE TABLE IF NOT EXISTS verification_stamps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    sha TEXT NOT NULL,
    ci_status TEXT NOT NULL DEFAULT 'none',
    evidence_present INTEGER NOT NULL DEFAULT 0,
    codex_verdict TEXT DEFAULT 'none',
    second_verdict TEXT DEFAULT 'none',
    tamper_flags TEXT DEFAULT '[]',
    tamper_mode TEXT DEFAULT 'observe',
    auto_fix_delta INTEGER NOT NULL DEFAULT 0,
    bypass_reason TEXT DEFAULT '',
    host TEXT DEFAULT '',
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vstamps_repo_ts ON verification_stamps(repo, ts);

CREATE TABLE IF NOT EXISTS finding_dispositions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    branch TEXT DEFAULT '',
    pr_number INTEGER,
    reviewer TEXT NOT NULL,
    disposition TEXT NOT NULL CHECK (disposition IN ('fixed','false_positive','pre_existing','flag_dark','accepted_risk','ignored')),
    sev TEXT DEFAULT '',
    file_line TEXT DEFAULT '',
    note TEXT DEFAULT '',
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fdisp_rev_ts ON finding_dispositions(reviewer, ts);
"""


def assert_not_nfs(path: Path) -> None:
    """Refuse to open SQLite WAL on an NFS mount (prevents silent cross-host corruption)."""
    resolved = str(path.resolve())
    try:
        mounts = Path("/proc/mounts").read_text().splitlines()
    except OSError:
        return
    best_mp, best_fs = "", ""
    for line in mounts:
        parts = line.split()
        if len(parts) < 3:
            continue
        mp, fstype = parts[1], parts[2]
        if resolved == mp or resolved.startswith(mp.rstrip("/") + "/"):
            if len(mp) > len(best_mp):
                best_mp, best_fs = mp, fstype
    if best_fs.startswith("nfs"):
        raise RuntimeError(f"refusing to open SQLite WAL on NFS mount {best_mp} ({best_fs}): {resolved}")


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    p = Path(db_path or os.environ.get("ADW_HUBD_DB") or DEFAULT_DB_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    assert_not_nfs(p)
    conn = sqlite3.connect(str(p), timeout=10.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def row_dict(row) -> dict | None:
    return dict(row) if row is not None else None


def now() -> float:
    return time.time()


def log_pilot_stage(conn: sqlite3.Connection, segment_id: str, mode: str, stage: str,
                    model: str = "", wall_s: float = 0.0, cost_usd: float = 0.0,
                    peak_rss_mb: float = 0.0, exit_code: int = 0, meta: dict | None = None) -> None:
    conn.execute(
        "INSERT INTO pilot_metrics(segment_id,mode,stage,model,wall_s,cost_usd,peak_rss_mb,exit_code,meta_json,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (segment_id, mode, stage, model, wall_s, cost_usd, peak_rss_mb, exit_code, json.dumps(meta or {}), now()),
    )
