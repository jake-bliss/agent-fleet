"""Safe 4h idle-tab reaper: closes long-idle non-mate Claude tabs and records session_id in hubd SQLite for 2s --resume."""
import importlib.util, json, os, re, subprocess, sys, time
from pathlib import Path
from . import db

EXEMPT_NAMES = frozenset({"first-mate", "first-mate-agy", "second-mate"})
EXEMPT_MACHINES = frozenset({"mac"})
ADW_DIR = Path.home() / ".claude/adw"
PANE_RE = re.compile(r"\b[a-z][a-z0-9-]+/t[0-9a-z]+\b")
PASSIVE_CHILD_RE = re.compile(r"\b(?:mcp|playwright|bridge\.py)\b", re.I)
TERMINAL_SEG = frozenset({"merged", "done", "superseded", "skipped", "dropped"})


def _load_status():
    root = Path(__file__).resolve().parent.parent
    for cand in (root / "board/status.py", root / "status.py", ADW_DIR / "status.py"):
        if cand.is_file():
            spec = importlib.util.spec_from_file_location("adw_status_reaper", cand)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    return None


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


def _epic_and_ask_refs() -> tuple[set[str], dict[str, tuple[str, str]]]:
    """Return (protected_refs_from_awaiting_or_open_asks, pane_to_(epic, lead_pane))."""
    protected: set[str] = set()
    pane_leads: dict[str, tuple[str, str]] = {}
    epics_dir = ADW_DIR / "epics"
    if epics_dir.is_dir():
        for gd in epics_dir.glob("*/graph.json"):
            ed = gd.parent
            if (ed / "COMPLETE.json").exists() or (ed / "PAUSED.json").exists():
                continue
            lead_pane = ""
            lp = ed / "lead.json"
            if lp.is_file():
                try:
                    lead_pane = (json.loads(lp.read_text()).get("pane") or "").strip()
                except Exception:
                    pass
            try:
                g = json.loads(gd.read_text())
            except Exception:
                continue
            segs = g.get("segments") or []
            if isinstance(segs, dict):
                segs = list(segs.values())
            for s in segs:
                st = str(s.get("status") or "").strip().lower()
                refs = set(PANE_RE.findall(str(s.get("note") or "")))
                for k in ("pane", "worker", "session"):
                    v = (s.get(k) or "").strip()
                    if v:
                        refs.add(v)
                if st.startswith("awaiting"):
                    protected.add(ed.name)
                    protected.update(refs)
                if lead_pane and st not in TERMINAL_SEG:
                    for r in refs:
                        pane_leads.setdefault(r, (ed.name, lead_pane))
    asks_dir = ADW_DIR / "asks"
    if asks_dir.is_dir():
        for ap in asks_dir.glob("d-*.json"):
            try:
                ad = json.loads(ap.read_text())
            except Exception:
                continue
            if ad.get("status") != "open":
                continue
            for k in ("pane", "session"):
                v = (ad.get(k) or "").strip()
                if v:
                    protected.add(v)
            protected.update(PANE_RE.findall(str(ad.get("blocks") or "")))
    return protected, pane_leads


def _has_active_status_timer(sid: str, now: float) -> bool:
    status_dir = ADW_DIR / "status"
    if not sid or not (status_dir / f"{sid}.log").is_file():
        return False
    try:
        mod = _load_status()
        ev = mod.last_event(sid, status_dir) if mod else None
        return bool(ev and ev.get("kind") == "waiting" and ev.get("until") and ev["until"] > now)
    except Exception:
        return False


def inspect_pane(pane_id: str) -> dict:
    if not pane_id:
        return {}
    try:
        r = subprocess.run(["hc", "get", pane_id, "--json"], capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout)
    except Exception:
        pass
    return {}


def has_active_children(machine: str, pid: int | None) -> bool:
    """Return True if the Claude process tree under pid still has active non-MCP child jobs."""
    if not pid:
        return False
    cmd = ["ps", "-eo", "pid=,ppid=,comm=,args="]
    if machine and machine not in ("local", "hub"):
        cmd = ["hc", "exec", "--on", machine, "--"] + cmd
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return True
    except Exception:
        return True
    children: dict[int, list[tuple[int, str, str]]] = {}
    for line in r.stdout.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 3:
            continue
        try:
            cpid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        comm = parts[2]
        args = parts[3] if len(parts) > 3 else comm
        children.setdefault(ppid, []).append((cpid, comm, args))
    root = int(pid)
    direct = children.get(root, [])
    if len(direct) == 1 and direct[0][1].startswith("claude"):
        root = direct[0][0]
    for _cpid, comm, args in children.get(root, []):
        if PASSIVE_CHILD_RE.search(comm) or PASSIVE_CHILD_RE.search(args):
            continue
        return True
    return False


def find_candidates(idle_hours: float = 4.0, include_leads: bool = False, agents: list[dict] | None = None,
                    pane_inspector=None, child_checker=None) -> list[dict]:
    if agents is None:
        sys.path.insert(0, str(ADW_DIR))
        import asks
        agents = asks.list_agents() or []
    now = time.time()
    cutoff = idle_hours * 3600.0
    protected_leads = set() if include_leads else active_lead_sessions()
    protected_refs, pane_leads = _epic_and_ask_refs()
    inspector = pane_inspector or inspect_pane
    checker = child_checker or has_active_children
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
        if pane in protected_refs or sid in protected_refs or name in protected_refs:
            continue
        if _has_active_status_timer(sid, now):
            continue
        mt = transcript_mtime(sid)
        if mt is None:
            continue
        age_s = now - mt
        if age_s < cutoff:
            continue
        info = inspector(pane) or {}
        if checker(mach, info.get("pid")):
            continue
        epic, lead_pane = pane_leads.get(pane, ("", ""))
        parent = (info.get("parent") or a.get("parent") or lead_pane or "").strip()
        cands.append({
            "pane_id": pane, "machine": mach, "name": name, "cwd": cwd,
            "session_id": sid, "status": status, "idle_hours": round(age_s / 3600.0, 2),
            "parent": parent, "epic": epic,
        })
    return sorted(cands, key=lambda x: -x["idle_hours"])


def _notify_parent(parent: str, msg: str) -> None:
    try:
        subprocess.run(["hc", "send", parent, msg], check=False, capture_output=True, text=True, timeout=15)
    except Exception:
        pass


def reap_idle(conn, idle_hours: float = 4.0, apply: bool = False, include_leads: bool = False,
              agents: list[dict] | None = None, killer=None, notifier=None,
              pane_inspector=None, child_checker=None) -> dict:
    cands = find_candidates(
        idle_hours=idle_hours, include_leads=include_leads, agents=agents,
        pane_inspector=pane_inspector, child_checker=child_checker,
    )
    reaped = []
    errors = []
    notify = notifier or _notify_parent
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
                    (c["pane_id"], c["machine"], c["name"], c["cwd"], c["session_id"], c.get("epic") or "", c["idle_hours"], db.now()),
                )
                rid = cur.lastrowid
                parent = (c.get("parent") or "").strip()
                notified = False
                if parent and parent != c["pane_id"]:
                    label = c["name"] or c["pane_id"]
                    notify(parent, f"[adw-reaper] reaped idle worker {label} ({c['pane_id']}, idle {c['idle_hours']}h, reaped_id={rid}); run `adw-hub resume {rid}` if still needed.")
                    notified = True
                reaped.append({**c, "reaped_id": rid, "notified_parent": notified})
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
