"""Safe 4h idle-tab reaper: closes long-idle non-mate Claude tabs and records session_id in hubd SQLite for 2s --resume."""
import json, os, subprocess, sys, time
from pathlib import Path
from . import db

EXEMPT_NAMES = frozenset({"first-mate", "second-mate"})
EXEMPT_MACHINES = frozenset({"mac"})
ADW_DIR = Path.home() / ".claude/adw"


def transcript_mtime(session_id: str) -> float | None:
    """Return timestamp of the last actual assistant/user turn (not file mtime, which shifts on internal metadata)."""
    import datetime as _dt
    if not session_id:
        return None
    proj = Path.home() / ".claude/projects"
    for p in proj.glob(f"*/{session_id}.jsonl"):
        try:
            sz = p.stat().st_size
            with open(p, "rb") as fh:
                fh.seek(max(0, sz - 131072))
                lines = fh.read().decode("utf-8", "ignore").splitlines()
            for line in reversed(lines):
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("type") in ("assistant", "user") and r.get("timestamp"):
                    return _dt.datetime.fromisoformat(r["timestamp"].replace("Z", "+00:00")).timestamp()
            return p.stat().st_mtime
        except OSError:
            pass
    return None


def active_lead_sessions() -> set[str]:
    """Return session_ids of leads registered in lead.json for any active (non-complete, non-paused) epic."""
    out = set()
    epics_dir = ADW_DIR / "epics"
    if not epics_dir.exists():
        return out
    for lp in epics_dir.glob("*/lead.json"):
        ed = lp.parent
        if (ed / "COMPLETE.json").exists() or (ed / "PAUSED.json").exists():
            continue
        try:
            d = json.loads(lp.read_text())
        except Exception:
            continue
        sid = (d.get("session") or "").strip()
        if sid:
            out.add(sid)
    return out


def find_candidates(idle_hours: float = 4.0, include_leads: bool = False, agents: list[dict] | None = None) -> list[dict]:
    if agents is None:
        sys.path.insert(0, str(ADW_DIR))
        import asks
        agents = asks.list_agents() or []
    now = time.time()
    cutoff = idle_hours * 3600.0
    protected_leads = set() if include_leads else active_lead_sessions()
    cands = []
    for a in agents:
        if a.get("agent") != "claude":
            continue
        name = (a.get("name") or "").strip()
        mach = (a.get("machine") or "local").strip()
        status = (a.get("agent_status") or "").strip().lower()
        sid = ((a.get("agent_session") or {}).get("value") or "").strip()
        pane = a.get("pane_id") or ""
        cwd = a.get("cwd") or ""
        if name in EXEMPT_NAMES or mach in EXEMPT_MACHINES:
            continue
        if status in ("working", "blocked"):
            continue
        if not sid or sid in protected_leads:
            continue
        mt = transcript_mtime(sid)
        if mt is None:
            continue
        age_s = now - mt
        if age_s < cutoff:
            continue
        cands.append({
            "pane_id": pane, "machine": mach, "name": name, "cwd": cwd,
            "session_id": sid, "status": status, "idle_hours": round(age_s / 3600.0, 2),
        })
    return sorted(cands, key=lambda x: -x["idle_hours"])


def reap_idle(conn, idle_hours: float = 4.0, apply: bool = False, include_leads: bool = False,
              agents: list[dict] | None = None, killer=None) -> dict:
    cands = find_candidates(idle_hours=idle_hours, include_leads=include_leads, agents=agents)
    reaped = []
    errors = []
    if apply:
        for c in cands:
            try:
                if killer is not None:
                    killer(c["pane_id"])
                else:
                    subprocess.run(["hc", "kill", c["pane_id"]], check=True, capture_output=True, text=True, timeout=15)
                cur = conn.execute(
                    "INSERT INTO reaped_sessions(pane_id,machine,name,cwd,session_id,epic,idle_hours,reaped_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (c["pane_id"], c["machine"], c["name"], c["cwd"], c["session_id"], "", c["idle_hours"], db.now()),
                )
                reaped.append({**c, "reaped_id": cur.lastrowid})
            except Exception as exc:
                errors.append({"pane_id": c["pane_id"], "error": str(exc)})
    return {"dry_run": not apply, "idle_hours": idle_hours, "candidates": cands, "reaped": reaped, "errors": errors}


def resume_cmd(conn, reaped_id: int) -> list[str]:
    row = conn.execute("SELECT * FROM reaped_sessions WHERE id=?", (reaped_id,)).fetchone()
    if not row:
        raise SystemExit(f"adw-hub resume: unknown reaped_id {reaped_id}")
    cmd = ["hc", "run"]
    if row["machine"] and row["machine"] not in ("local", "hub"):
        cmd += ["--on", row["machine"]]
    cmd += ["--cwd", row["cwd"], "--name", row["name"] or f"resumed-{reaped_id}",
            "claude", "--dangerously-skip-permissions",
            "--settings", str(ADW_DIR / "spawned-settings.json"),
            "--resume", row["session_id"]]
    return cmd
