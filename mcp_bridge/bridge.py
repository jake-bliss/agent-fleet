"""Voice-optimized unified Herdr bridge: Primary fleet, secondary fleet (in-memory), and Mac/personal tabs."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

REPO_DIR = Path(__file__).resolve().parent.parent
for _p in (Path(os.environ.get("ADW_HOME") or Path.home() / ".claude/adw"), REPO_DIR, REPO_DIR / "board"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import asks  # noqa: E402
import board  # noqa: E402
import reqs  # noqa: E402

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")
CLAUDE_PROJECTS = Path.home() / ".claude/projects"
HUBD_BRIEF_URL = "http://127.0.0.1:4519/api/brief"

# Dedicated in-memory secondary bridge config (never writes Remote data to disk on hub;
# isolated from Primary's ~/.ssh defaults and global hc daemon).
REMOTE_HOST = os.environ.get("ADW_MCP_REMOTE_HOST") or ""
REMOTE_KEY = Path(os.environ.get("ADW_MCP_REMOTE_KEY") or Path.home() / ".local/share/adw-mcp/remote_bridge_ed25519")
REMOTE_KNOWN_HOSTS = Path(os.environ.get("ADW_MCP_REMOTE_KNOWN_HOSTS") or Path.home() / ".local/share/adw-mcp/known_hosts")
REMOTE_PATH_PREFIX = "PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

_BOARD_CACHE: dict = {"at": 0.0, "data": None}
_LOCAL_HC_CACHE: dict = {"at": 0.0, "data": None}
_Remote_HC_CACHE: dict = {"at": 0.0, "data": None}
_Remote_BOARD_CACHE: dict = {"at": 0.0, "data": None}
BOARD_CACHE_TTL = 5.0
HC_CACHE_TTL = 4.0


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def _clean_text(text: str, max_chars: int = 3500) -> str:
    s = strip_ansi(text).strip()
    if len(s) > max_chars:
        s = "...\n" + s[-max_chars:]
    return s


def _get_board(force: bool = False) -> dict:
    now = time.time()
    if not force and _BOARD_CACHE["data"] is not None and (now - _BOARD_CACHE["at"]) < BOARD_CACHE_TTL:
        return _BOARD_CACHE["data"]
    args = SimpleNamespace(days=14, all=False, no_herdr=False)
    data = board.build(args)
    _BOARD_CACHE["at"] = now
    _BOARD_CACHE["data"] = data
    return data


def _remote_ssh(remote_cmd: str, stdin_text: str | None = None, timeout: int = 8) -> tuple[int, str, str]:
    if not REMOTE_HOST or not REMOTE_KEY.is_file():
        return 1, "", "secondary bridge key not configured"
    cmd = [
        "ssh",
        "-i", str(REMOTE_KEY),
        "-o", f"UserKnownHostsFile={REMOTE_KNOWN_HOSTS}",
        "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=4",
        REMOTE_HOST,
        f"{REMOTE_PATH_PREFIX} {remote_cmd}",
    ]
    try:
        r = subprocess.run(cmd, input=stdin_text, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout or "", r.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "secondary SSH timeout"
    except OSError as e:
        return 1, "", str(e)


def _split_where(where: str | None) -> tuple[str, str]:
    w = (where or "").strip()
    if " / " in w:
        sp, tab = w.split(" / ", 1)
        return sp.strip(), tab.strip()
    return "", w


def _classify_group(machine: str, where: str, cwd: str) -> str:
    if machine == "remote-host":
        return "secondary"
    if machine == "mac":
        if "personal-projects" in (where or "").lower() or "personal-projects" in (cwd or "").lower():
            return "personal"
        return "mac"
    return "primary"


def _local_hc_ls(force: bool = False) -> list[dict]:
    now = time.time()
    if not force and _LOCAL_HC_CACHE["data"] is not None and (now - _LOCAL_HC_CACHE["at"]) < HC_CACHE_TTL:
        return _LOCAL_HC_CACHE["data"]
    out: list[dict] = []
    try:
        r = subprocess.run(["hc", "ls", "--json"], capture_output=True, text=True, timeout=8)
        if r.returncode == 0 and r.stdout.strip():
            data = json.loads(r.stdout)
            for t in data.get("terminals") or []:
                if t.get("state") == "finished":
                    continue
                addr = str(t.get("address") or "").strip()
                if not addr:
                    continue
                machine = addr.split("/", 1)[0] if "/" in addr else "hub"
                where = (t.get("where") or "").strip()
                cwd = (t.get("cwd") or "").strip()
                space, tab = _split_where(where)
                st = (t.get("status") or {}).get("state") if isinstance(t.get("status"), dict) else t.get("state")
                out.append({
                    "pane": addr,
                    "machine": machine,
                    "group": _classify_group(machine, where, cwd),
                    "space": space,
                    "tab": tab,
                    "where": where,
                    "name": t.get("name"),
                    "title": tab or t.get("name") or addr,
                    "kind": t.get("agent") or "shell",
                    "cwd": cwd,
                    "status": st or "live",
                    "turn": t.get("turn"),
                    "epic": None,
                    "session": None,
                    "remote_remote": False,
                })
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    _LOCAL_HC_CACHE["at"] = now
    _LOCAL_HC_CACHE["data"] = out
    return out


def _remote_hc_ls(force: bool = False) -> list[dict]:
    now = time.time()
    if not force and _Remote_HC_CACHE["data"] is not None and (now - _Remote_HC_CACHE["at"]) < HC_CACHE_TTL:
        return _Remote_HC_CACHE["data"]
    out: list[dict] = []
    rc, stdout, _ = _remote_ssh("hc ls --json", timeout=8)
    if rc == 0 and stdout.strip():
        try:
            data = json.loads(stdout)
            for t in data.get("terminals") or []:
                if t.get("state") == "finished":
                    continue
                raw_addr = str(t.get("address") or "").strip()
                if not raw_addr:
                    continue
                addr = raw_addr if raw_addr.startswith("remote-host/") else f"remote-host/{raw_addr}"
                where = (t.get("where") or "").strip()
                cwd = (t.get("cwd") or "").strip()
                space, tab = _split_where(where)
                st = (t.get("status") or {}).get("state") if isinstance(t.get("status"), dict) else t.get("state")
                nm = t.get("name")
                epic = nm.removeprefix("epic-") if isinstance(nm, str) and nm.startswith("epic-") else None
                out.append({
                    "pane": addr,
                    "machine": "remote-host",
                    "group": "secondary",
                    "space": space or "secondary",
                    "tab": tab,
                    "where": where or f"secondary / {nm or raw_addr}",
                    "name": nm or ("secondary-first-mate" if raw_addr == "t2" else None),
                    "title": tab or nm or raw_addr,
                    "kind": t.get("agent") or "shell",
                    "cwd": cwd,
                    "status": st or "live",
                    "turn": t.get("turn"),
                    "epic": epic,
                    "session": None,
                    "remote_remote": True,
                    "is_secondary_mate": raw_addr == "t2" or "first mate" in where.lower(),
                })
        except ValueError:
            pass
    _Remote_HC_CACHE["at"] = now
    _Remote_HC_CACHE["data"] = out
    return out


def _remote_board_state(force: bool = False) -> dict:
    now = time.time()
    if not force and _Remote_BOARD_CACHE["data"] is not None and (now - _Remote_BOARD_CACHE["at"]) < BOARD_CACHE_TTL:
        return _Remote_BOARD_CACHE["data"]
    data: dict = {}
    rc, stdout, _ = _remote_ssh("cat ~/.claude/adw/board/state.json 2>/dev/null", timeout=6)
    if rc == 0 and stdout.strip():
        try:
            data = json.loads(stdout)
        except ValueError:
            data = {}
    _Remote_BOARD_CACHE["at"] = now
    _Remote_BOARD_CACHE["data"] = data
    return data


def _all_herdr_agents(b: dict, force: bool = False) -> list[dict]:
    """Unified in-memory view of ALL live Herdr terminals: Primary + Mac/personal + secondary."""
    local_hc = _local_hc_ls(force=force)
    local_by_pane = {x["pane"]: x for x in local_hc}
    seen: set[str] = set()
    unified: list[dict] = []

    for a in b.get("agents") or []:
        pane = str(a.get("pane") or "").strip()
        if not pane:
            continue
        hc_meta = local_by_pane.get(pane) or local_by_pane.get(pane.removeprefix("hub/")) or {}
        machine = pane.split("/", 1)[0] if "/" in pane else "hub"
        where = hc_meta.get("where") or ""
        cwd = hc_meta.get("cwd") or a.get("cwd") or ""
        space, tab = _split_where(where)
        entry = dict(a)
        entry.update({
            "pane": pane,
            "machine": machine,
            "group": _classify_group(machine, where, cwd),
            "space": space or ("Primary" if machine.startswith("adw-") else ""),
            "tab": tab or a.get("title") or a.get("name") or pane,
            "where": where,
            "cwd": cwd,
            "remote_remote": False,
        })
        unified.append(entry)
        seen.add(pane)
        seen.add(pane.removeprefix("hub/"))

    for item in local_hc:
        p = item["pane"]
        if p in seen or f"hub/{p}" in seen:
            continue
        unified.append(item)
        seen.add(p)

    for item in _remote_hc_ls(force=force):
        if item["pane"] not in seen:
            unified.append(item)
            seen.add(item["pane"])

    return unified


def _find_claude_jsonl(sid: str | None) -> Path | None:
    if not sid:
        return None
    for p in CLAUDE_PROJECTS.glob(f"*/{sid}.jsonl"):
        if p.is_file():
            return p
    return None


def _extract_assistant_messages(jsonl_path: Path, limit: int = 5) -> list[dict]:
    """Return the last `limit` non-empty assistant text messages from a Claude session JSONL."""
    try:
        with open(jsonl_path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 524288))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    msgs = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") != "assistant":
            continue
        content = (e.get("message") or {}).get("content")
        parts = []
        if isinstance(content, str) and content.strip():
            parts.append(content.strip())
        elif isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "text":
                    t = (blk.get("text") or "").strip()
                    if t:
                        parts.append(t)
        if not parts:
            continue
        ts_raw = e.get("timestamp") or ""
        ts = 0.0
        if ts_raw:
            try:
                ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
        msgs.append({"ts": ts, "timestamp": ts_raw, "text": "\n".join(parts)})
    return msgs[-limit:]


def _pane_read(agent: dict, lines: int = 80) -> tuple[str | None, str | None]:
    pane = agent["pane"]
    n = max(20, min(int(lines or 80), 200))
    if agent.get("remote_remote") or pane.startswith("remote-host/"):
        local_id = pane.removeprefix("remote-host/")
        rc, out, err = _remote_ssh(f"hc read {local_id}", timeout=8)
        if rc != 0:
            return None, (err or out or f"rc={rc}").strip()
        return "\n".join(out.splitlines()[-n:]), None
    # Use hc read directly for mac/* or non-board panes; asks.read_pane for Primary board panes
    if pane.startswith("mac/") or agent.get("group") in ("mac", "personal"):
        try:
            r = subprocess.run(["hc", "read", pane], capture_output=True, text=True, timeout=8)
            if r.returncode != 0:
                return None, (r.stderr or r.stdout or f"rc={r.returncode}").strip()
            return "\n".join((r.stdout or "").splitlines()[-n:]), None
        except (OSError, subprocess.TimeoutExpired) as e:
            return None, str(e)
    return asks.read_pane(pane, n)


def _pane_send(agent: dict, text: str) -> tuple[bool, str | None]:
    pane = agent["pane"]
    if agent.get("remote_remote") or pane.startswith("remote-host/"):
        local_id = pane.removeprefix("remote-host/")
        rc, out, err = _remote_ssh(
            f"python3 -c 'import subprocess,sys; r=subprocess.run([\"hc\",\"send\",sys.argv[1],sys.stdin.read()],capture_output=True,text=True); print(r.stdout.strip() or r.stderr.strip()); sys.exit(r.returncode)' {local_id}",
            stdin_text=text,
            timeout=10,
        )
        if rc != 0:
            return False, (err or out or f"rc={rc}").strip()
        return True, None
    if pane.startswith("mac/") or agent.get("group") in ("mac", "personal"):
        try:
            r = subprocess.run(["hc", "send", pane, text], capture_output=True, text=True, timeout=10)
            if r.returncode != 0:
                return False, (r.stderr or r.stdout or f"rc={r.returncode}").strip()
            return True, None
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, str(e)
    _, perr = asks.prompt(pane, text)
    if perr:
        return False, str(perr)
    return True, None


def _pane_status(agent: dict) -> str:
    pane = agent["pane"]
    if agent.get("remote_remote") or pane.startswith("remote-host/"):
        local_id = pane.removeprefix("remote-host/")
        rc, out, _ = _remote_ssh(f"hc get {local_id} --json", timeout=6)
        if rc == 0 and out.strip():
            try:
                d = json.loads(out)
                return ((d.get("status") or {}).get("state") or d.get("state") or "").lower()
            except ValueError:
                return ""
        return ""
    if pane.startswith("mac/") or agent.get("group") in ("mac", "personal"):
        try:
            r = subprocess.run(["hc", "get", pane, "--json"], capture_output=True, text=True, timeout=6)
            if r.returncode == 0 and r.stdout.strip():
                d = json.loads(r.stdout)
                return ((d.get("status") or {}).get("state") or d.get("state") or "").lower()
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return ""
        return ""
    info = asks.agent_info(pane) or {}
    return (info.get("status") or "").lower()


def _resolve_agent(b: dict, target: str | None) -> tuple[dict | None, str | None]:
    """Resolve target across ALL live Herdr terminals (Primary, secondary, Mac/personal)."""
    agents = _all_herdr_agents(b)
    t = (target or "first-mate").strip()
    tl = t.lower()

    if tl in ("first-mate", "first mate", "mate", "first", "first-mate-agy", "firstmate agy", "primary", "primary first mate", "primary-mate"):
        for a in agents:
            if (a.get("name") or "").lower() == "first-mate-agy":
                return a, None
        mp = b.get("mate_pane")
        if mp:
            for a in agents:
                if a.get("pane") == mp:
                    return a, None
        for a in agents:
            if (a.get("name") or "").lower() == "first-mate":
                return a, None
        return None, "Primary First Mate is not currently running."

    if tl in ("secondary", "secondary first mate", "secondary-mate", "secondary-first-mate", "remote", "remote-mate", "remote first mate"):
        for a in agents:
            if a.get("is_secondary_mate") or a.get("pane") == "remote-host/t2":
                return a, None
        return None, "secondary First Mate (remote-host/t2) is not currently reachable."

    if tl in ("second-mate", "second mate", "second"):
        sp = b.get("second_mate_pane")
        if sp:
            for a in agents:
                if a.get("pane") == sp:
                    return a, None
        for a in agents:
            if (a.get("name") or "").lower() == "second-mate":
                return a, None
        return None, "Second Mate is not currently running."

    # 1. Exact pane address match (e.g., mac/t4f, remote-host/t2, hub/t8j, t8j)
    for a in agents:
        p = (a.get("pane") or "").lower()
        if p == tl or p == f"hub/{tl}":
            return a, None

    # 2. Exact Primary epic lead match
    for e in b.get("epics") or []:
        if (e.get("epic") or "").lower() == tl and e.get("lead_pane"):
            lp = e["lead_pane"]
            for a in agents:
                if a.get("pane") == lp:
                    return a, None

    # 3. Exact secondary epic lead match
    remote_board = _remote_board_state()
    for ek, ev in (remote_board.get("epics") or {}).items():
        if ek.lower() == tl and ev.get("lead_pane"):
            lp = f"remote-host/{ev['lead_pane']}"
            for a in agents:
                if a.get("pane") == lp:
                    return a, None

    # 4. Exact name or exact Herdr tab title match (e.g. "Home", "Docs", "Infra", "Backend")
    exact_hits = []
    for a in agents:
        nm = (a.get("name") or "").strip().lower()
        tab = (a.get("tab") or "").strip().lower()
        wh = (a.get("where") or "").strip().lower()
        if tl in (nm, tab, wh):
            exact_hits.append(a)
    if len(exact_hits) == 1:
        return exact_hits[0], None
    if len(exact_hits) > 1:
        opts = ", ".join(f"{a.get('where') or a.get('name')} ({a.get('pane')})" for a in exact_hits[:6])
        return None, f"Multiple tabs match '{target}': {opts}. Specify the pane address."

    # 5. Substring match across pane, name, where, epic, cwd
    hits = []
    for a in agents:
        hay = " ".join(str(a.get(k) or "") for k in ("pane", "name", "title", "where", "epic", "cwd")).lower()
        if tl in hay:
            hits.append(a)
    if len(hits) == 1:
        return hits[0], None
    if len(hits) > 1:
        leads = [a for a in hits if a.get("lead_pane") and a.get("pane") == a.get("lead_pane")]
        if len(leads) == 1:
            return leads[0], None
        opts = ", ".join(f"{a.get('where') or a.get('name') or a.get('title')} ({a.get('pane')})" for a in hits[:8])
        return None, f"Multiple tabs match '{target}': {opts}. Specify the pane address or fuller name."
    return None, f"No live Herdr terminal matched '{target}'."


def tool_fleet_status(scope: str = "all") -> dict:
    sc = (scope or "all").strip().lower()
    b = _get_board(force=True)
    all_agents = _all_herdr_agents(b, force=True)
    res: dict = {"scope": sc, "total_herdr_tabs": len(all_agents)}

    if sc in ("all", "primary"):
        agents = b.get("agents") or []
        epics = b.get("epics") or []
        open_asks = [d for d in asks.all_asks() if d.get("status") == "open"]
        first_mate = second_mate = None
        working, blocked = [], []
        for a in agents:
            name = (a.get("name") or "").lower()
            st = a.get("status") or "unknown"
            entry = {"pane": a.get("pane"), "name": a.get("name") or a.get("title"), "epic": a.get("epic"), "status": st}
            if a.get("pane") == b.get("mate_pane") or name in ("first-mate", "first-mate-agy"):
                first_mate = entry
            elif a.get("pane") == b.get("second_mate_pane") or name == "second-mate":
                second_mate = entry
            if st == "working":
                working.append(entry)
            elif st in ("blocked", "waiting_input", "error"):
                blocked.append(entry)
        active_epics = [
            {"epic": e.get("epic"), "stage": e.get("stage"), "lead_pane": e.get("lead_pane"), "counts": e.get("counts") or {}}
            for e in epics if not e.get("complete")
        ]
        res["primary"] = {
            "first_mate": first_mate,
            "second_mate": second_mate,
            "active_epics_count": len(active_epics),
            "active_epics": active_epics[:12],
            "open_asks_count": len(open_asks),
            "open_asks_preview": [
                {"id": d.get("id"), "epic": d.get("epic"), "title": (d.get("title") or "")[:100], "recommend": d.get("recommend"), "gated": bool(asks.gate_reason(d))}
                for d in open_asks[:8]
            ],
            "working_agents_count": len(working),
            "blocked_agents": blocked[:8],
            "total_live_agents": len(agents),
            "owner_tasks_done_ready_to_report": [
                {"id": r["id"], "title": r["title"][:100], "latest_note": (r.get("notes") or [{}])[-1].get("text", "")[:140]}
                for r in reqs.open_items() if reqs.is_direct_owner(r) and r.get("status") == "done"
            ],
            "owner_tasks_open_count": len([r for r in reqs.open_items() if reqs.is_direct_owner(r)]),
            "req_epic_alerts": [
                {"id": r["id"], "alert": r["epic_alert"], "title": r["title"][:90]}
                for r in reqs.open_items() if r.get("epic_alert")
            ],
        }
        # Preserve top-level Primary shortcuts for backwards compatibility
        res["first_mate"] = first_mate
        res["second_mate"] = second_mate
        res["open_asks_count"] = len(open_asks)

    if sc in ("all", "secondary", "remote"):
        remote_agents = [a for a in all_agents if a.get("group") == "secondary"]
        remote_mate = next((a for a in remote_agents if a.get("is_secondary_mate")), None)
        remote_board = _remote_board_state(force=True)
        remote_epics = [
            {"epic": k, "stage": v.get("stage"), "lead_pane": f"remote-host/{v['lead_pane']}" if v.get("lead_pane") else None, "paused": bool(v.get("paused"))}
            for k, v in (remote_board.get("epics") or {}).items()
            if v.get("stage") != "live" or not v.get("completed_at")
        ]
        raw_reqs = remote_board.get("requests") or []
        req_list = raw_reqs if isinstance(raw_reqs, list) else list(raw_reqs.values())
        remote_open_reqs = [
            {"id": r.get("id"), "priority": r.get("priority"), "status": r.get("status"), "title": (r.get("title") or "")[:110], "owner": r.get("owner")}
            for r in req_list if r.get("status") not in ("told", "done", "closed", "dropped")
        ]
        res["secondary"] = {
            "reachable": len(remote_agents) > 0,
            "first_mate": {"pane": remote_mate["pane"], "where": remote_mate["where"], "status": remote_mate["status"]} if remote_mate else None,
            "live_tabs_count": len(remote_agents),
            "active_epics": remote_epics[:10],
            "open_requests_count": len(remote_open_reqs),
            "open_requests_preview": remote_open_reqs[:8],
        }

    if sc in ("all", "mac", "personal"):
        mac_agents = [a for a in all_agents if a.get("machine") == "mac"]
        by_space: dict[str, list[dict]] = {}
        for a in mac_agents:
            sp = a.get("space") or "mac"
            by_space.setdefault(sp, []).append({
                "pane": a["pane"],
                "tab": a.get("tab") or a.get("name") or a["pane"],
                "kind": a.get("kind"),
                "status": a.get("status"),
            })
        res["mac_and_personal"] = {
            "live_tabs_count": len(mac_agents),
            "spaces": by_space,
        }

    return res


def tool_list_asks() -> dict:
    open_asks = [d for d in asks.all_asks() if d.get("status") == "open"]
    items = []
    for d in open_asks:
        opts = []
        raw_opts = d.get("options") or {}
        if isinstance(raw_opts, dict):
            for k, v in raw_opts.items():
                opts.append({"key": str(k), "label": str(v)[:140]})
        elif isinstance(raw_opts, list):
            for idx, v in enumerate(raw_opts):
                if isinstance(v, dict):
                    opts.append({"key": str(v.get("key", idx)), "label": str(v.get("label", ""))[:140]})
                else:
                    opts.append({"key": str(idx), "label": str(v)[:140]})
        why = asks.gate_reason(d)
        items.append({
            "id": d.get("id"),
            "epic": d.get("epic"),
            "title": d.get("title"),
            "recommend": d.get("recommend"),
            "options": opts,
            "gated": bool(why),
            "gate_reason": why or None,
        })
    return {"count": len(items), "asks": items}


def tool_get_ask_details(ask_id: str) -> dict:
    ask_id = (ask_id or "").strip()
    if not ask_id:
        return {"error": "ask_id is required"}
    try:
        d = asks.load(ask_id)
    except (SystemExit, ValueError, FileNotFoundError) as e:
        return {"error": str(e)}
    why = asks.gate_reason(d)
    return {
        "id": d.get("id"),
        "status": d.get("status"),
        "epic": d.get("epic"),
        "title": d.get("title"),
        "body": _clean_text(str(d.get("body") or ""), max_chars=2500),
        "options": d.get("options"),
        "recommend": d.get("recommend"),
        "gated": bool(why),
        "gate_reason": why or None,
    }


def tool_list_agents(group: str = "all", query: str = "") -> dict:
    b = _get_board(force=True)
    all_agents = _all_herdr_agents(b, force=True)
    grp = (group or "all").strip().lower()
    q = (query or "").strip().lower()
    out = []
    for a in all_agents:
        ag = a.get("group") or "primary"
        if grp != "all":
            if grp == "mac" and a.get("machine") != "mac":
                continue
            elif grp == "personal" and ag != "personal":
                continue
            elif grp in ("primary", "secondary") and ag != grp:
                continue
            elif grp == "remote" and ag != "secondary":
                continue
        if q:
            hay = " ".join(str(a.get(k) or "") for k in ("pane", "machine", "where", "space", "tab", "name", "epic", "cwd", "kind")).lower()
            if q not in hay:
                continue
        out.append({
            "pane": a.get("pane"),
            "machine": a.get("machine"),
            "group": ag,
            "where": a.get("where") or a.get("title"),
            "name": a.get("name"),
            "kind": a.get("kind"),
            "epic": a.get("epic"),
            "status": a.get("status"),
            "cwd": a.get("cwd"),
            "is_first_mate": a.get("pane") == b.get("mate_pane") or (a.get("name") or "").lower() in ("first-mate", "first-mate-agy"),
            "is_second_mate": a.get("pane") == b.get("second_mate_pane") or (a.get("name") or "").lower() == "second-mate",
            "is_secondary_mate": bool(a.get("is_secondary_mate")),
        })
    return {"group": grp, "query": q or None, "count": len(out), "agents": out}


def tool_read_agent(target: str = "first-mate", lines: int = 80) -> dict:
    b = _get_board(force=True)
    agent, err = _resolve_agent(b, target)
    if err or not agent:
        return {"error": err or "agent not found"}
    pane = agent["pane"]
    sid = agent.get("session")
    jp = _find_claude_jsonl(sid) if not agent.get("remote_remote") else None
    if jp:
        msgs = _extract_assistant_messages(jp, limit=4)
        if msgs:
            return {
                "pane": pane,
                "machine": agent.get("machine"),
                "group": agent.get("group"),
                "where": agent.get("where"),
                "name": agent.get("name") or agent.get("title"),
                "epic": agent.get("epic"),
                "status": agent.get("status"),
                "source": "claude_transcript",
                "latest_reply": _clean_text(msgs[-1]["text"], max_chars=3000),
                "recent_messages": [
                    {"timestamp": m["timestamp"], "text": _clean_text(m["text"], max_chars=900)}
                    for m in msgs[:-1]
                ],
            }
    raw, rerr = _pane_read(agent, lines)
    if raw is None:
        return {"error": f"Could not read pane {pane}: {rerr}"}
    return {
        "pane": pane,
        "machine": agent.get("machine"),
        "group": agent.get("group"),
        "where": agent.get("where"),
        "name": agent.get("name") or agent.get("title"),
        "epic": agent.get("epic"),
        "status": agent.get("status"),
        "source": "terminal_pane",
        "output": _clean_text(raw, max_chars=3000),
    }


def _send_and_maybe_wait(agent: dict, message: str, wait_seconds: int = 20) -> dict:
    pane = agent["pane"]
    name = agent.get("where") or agent.get("name") or agent.get("title") or pane
    sid = agent.get("session")
    jp = _find_claude_jsonl(sid) if not agent.get("remote_remote") else None

    pre_ts = 0.0
    if jp:
        pre_msgs = _extract_assistant_messages(jp, limit=2)
        if pre_msgs:
            pre_ts = pre_msgs[-1]["ts"]
    pre_pane, _ = _pane_read(agent, 40)
    pre_pane = _clean_text(pre_pane or "", max_chars=2000)

    kind = (agent.get("kind") or "").lower()
    is_shell = kind in ("zsh", "bash", "sh", "fish", "shell")
    payload = message.strip() if is_shell else f"[via voice] {message.strip()}"
    ok, perr = _pane_send(agent, payload)
    if not ok:
        return {"status": "error", "pane": pane, "name": name, "error": str(perr)}

    wait = max(0, min(int(wait_seconds or 0), 25))
    if wait == 0:
        return {
            "status": "sent",
            "pane": pane,
            "name": name,
            "note": f"Delivered to {name}. Call read_agent('{pane}') shortly to check the output.",
        }

    deadline = time.time() + wait
    seen_new_at = 0.0
    latest_new = ""
    while time.time() < deadline:
        time.sleep(1.5 if agent.get("remote_remote") else 1.0)
        st = _pane_status(agent)
        if jp:
            msgs = _extract_assistant_messages(jp, limit=4)
            newer = [m for m in msgs if m["ts"] > pre_ts]
            if newer:
                latest_new = "\n\n".join(m["text"] for m in newer)
                if not seen_new_at:
                    seen_new_at = time.time()
                if st not in ("working", "running", "busy") and (time.time() - seen_new_at) >= 1.5:
                    return {"status": "replied", "pane": pane, "name": name, "reply": _clean_text(latest_new, max_chars=3000)}
        else:
            cur_pane, _ = _pane_read(agent, 50)
            cur_clean = _clean_text(cur_pane or "", max_chars=2000)
            if cur_clean != pre_pane and st not in ("working", "running", "busy"):
                return {"status": "replied", "pane": pane, "name": name, "reply": cur_clean}

    res = {
        "status": "working",
        "pane": pane,
        "name": name,
        "note": f"Delivered to {name}, still working after {wait}s. Ask me in a moment and I'll call read_agent to get the answer.",
    }
    if latest_new:
        res["partial_reply"] = _clean_text(latest_new, max_chars=1500)
    return res


def tool_talk_to_first_mate(message: str, fleet: str = "primary", wait_seconds: int = 20) -> dict:
    if not (message or "").strip():
        return {"error": "message is required"}
    fl = (fleet or "primary").strip().lower()
    target = "secondary" if fl in ("secondary", "remote") else "first-mate"
    b = _get_board(force=True)
    agent, err = _resolve_agent(b, target)
    if err or not agent:
        return {"error": err or f"{fl} First Mate not running"}
    return _send_and_maybe_wait(agent, message, wait_seconds=wait_seconds)


def tool_message_agent(target: str, message: str, wait_seconds: int = 15) -> dict:
    if not (target or "").strip() or not (message or "").strip():
        return {"error": "target and message are required"}
    b = _get_board(force=True)
    agent, err = _resolve_agent(b, target)
    if err or not agent:
        return {"error": err or f"Tab/agent '{target}' not found"}
    return _send_and_maybe_wait(agent, message, wait_seconds=wait_seconds)


def tool_answer_ask(ask_id: str, choice: str = "", note: str = "", confirmed: bool = False) -> dict:
    ask_id = (ask_id or "").strip()
    choice = (choice or "").strip()
    note = (note or "").strip()
    if not ask_id:
        return {"error": "ask_id is required"}
    if not choice and not note:
        return {"error": "Provide a choice key (e.g. 'a', 'b') or a note."}
    try:
        d = asks.load(ask_id)
    except (SystemExit, ValueError, FileNotFoundError) as e:
        return {"error": str(e)}
    if d.get("status") != "open":
        return {"error": f"Ask {ask_id} is already {d.get('status')}."}

    why = asks.gate_reason(d)
    if why and not confirmed:
        opt_label = asks.option_label(d, choice) if choice else note
        return {
            "status": "confirmation_required",
            "ask_id": ask_id,
            "title": d.get("title"),
            "epic": d.get("epic"),
            "gate_reason": why,
            "selected_choice": choice or "note",
            "selected_label": opt_label,
            "instruction": (
                "This is a gated decision. Read the ask title and exact chosen option aloud to the operator, "
                "ask for explicit verbal confirmation, and only then call answer_ask again with confirmed=true."
            ),
        }

    try:
        delivery = asks.record_answer(ask_id, choice, note=note, by="human", relay="voice")
    except (SystemExit, ValueError) as e:
        return {"error": str(e)}
    return {"status": "answered", "ask_id": ask_id, "choice": choice or "note", "note": note, "delivered": bool(delivery)}


def _summarize_req(r: dict) -> dict:
    notes = r.get("notes") or []
    return {
        "id": r["id"],
        "priority": r["priority"],
        "status": r["status"],
        "who": r["who"],
        "title": r["title"],
        "owner": r.get("owner"),
        "epic": r.get("epic"),
        "segment": r.get("segment"),
        "epic_state": r.get("epic_state"),
        "epic_alert": r.get("epic_alert"),
        "due": r.get("due"),
        "stale": reqs.stale(r),
        "latest_note": notes[-1]["text"][:220] if notes else None,
    }


def tool_assign_task(
    title: str,
    details: str = "",
    priority: str = "P1",
    epic: str = "",
    segment: str = "",
    wait_seconds: int = 15,
) -> dict:
    title = (title or "").strip()
    if not title:
        return {"error": "title is required"}
    prio = (priority or "P1").upper()
    if prio not in reqs.PRIORITIES:
        prio = "P1"
    r, action, reason, epic_matches = reqs.add_or_coalesce(
        title=title,
        who="owner",
        priority=prio,
        epic=(epic or "").strip() or None,
        segment=(segment or "").strip() or None,
        coalesce=True,
    )
    if (details or "").strip():
        with reqs.locked() as d:
            item = reqs.find(d, r["id"])
            reqs.touch(item, f"details: {details.strip()}")
            r = item

    b = _get_board(force=True)
    agent, err = _resolve_agent(b, "first-mate")
    if err or not agent:
        return {
            "task_id": r["id"],
            "action": action,
            "coalesce_reason": reason,
            "epic_matches": epic_matches,
            "first_mate_status": "offline",
            "warning": f"Task saved durably as {r['id']}, but First Mate is not running ({err}).",
        }

    em_hint = ""
    if epic_matches:
        top = epic_matches[0]
        em_hint = f" Possible epic match: {top['epic']}/{top['segment']} ({top['status']})."
    handoff = (
        f"[TRACKED {r['id']} ({action.upper()})] {title}"
        + (f" — {details.strip()}" if (details or "").strip() else "")
        + em_hint
        + f" Conductor instructions: categorize/delegate (use a subagent if needed), link --epic/--segment or --owner on {r['id']}, "
        + f"and track through `req done {r['id']}` so the operator gets the completion report."
    )
    fm_res = _send_and_maybe_wait(agent, handoff, wait_seconds=wait_seconds)
    return {
        "task_id": r["id"],
        "action": action,
        "coalesce_reason": reason,
        "epic_matches": epic_matches,
        "task": _summarize_req(r),
        "first_mate": fm_res,
    }


def tool_my_tasks(scope: str = "owner") -> dict:
    sc = (scope or "owner").strip().lower()
    out: dict = {"scope": sc}
    if sc in ("owner", "all", "primary"):
        synced = reqs.sync_epics()
        items = reqs.open_items()
        if sc == "owner":
            items = [r for r in items if reqs.is_direct_owner(r) or r.get("status") == "done" or r.get("epic_alert")]
        out.update({
            "synced_epic_updates": len(synced),
            "completed_ready_to_report": [_summarize_req(r) for r in items if r["status"] == "done"],
            "epic_alerts": [_summarize_req(r) for r in items if r.get("epic_alert") and r["status"] != "done"],
            "in_progress": [_summarize_req(r) for r in items if r["status"] == "doing" and not r.get("epic_alert")][:15],
            "queued_or_waiting": [_summarize_req(r) for r in items if r["status"] in ("new", "waiting") and not r.get("epic_alert")][:15],
        })
    if sc in ("all", "secondary", "remote"):
        remote_board = _remote_board_state(force=True)
        raw_reqs = remote_board.get("requests") or []
        req_list = raw_reqs if isinstance(raw_reqs, list) else list(raw_reqs.values())
        out["secondary_requests"] = [
            {"id": r.get("id"), "priority": r.get("priority"), "status": r.get("status"), "title": (r.get("title") or "")[:140], "owner": r.get("owner")}
            for r in req_list if r.get("status") not in ("told", "closed", "dropped")
        ][:20]
    return out


def tool_acknowledge_tasks(task_ids: list) -> dict:
    if not isinstance(task_ids, list) or not task_ids:
        return {"error": "task_ids must be a non-empty list of r-<n> IDs"}
    closed, errors = [], []
    with reqs.locked() as d:
        for tid in task_ids:
            tid = str(tid).strip()
            if not reqs.ID.fullmatch(tid):
                errors.append(f"bad id {tid}")
                continue
            item = next((x for x in d["items"] if x["id"] == tid), None)
            if not item:
                errors.append(f"not found {tid}")
                continue
            item["status"] = "told"
            reqs.touch(item, "acknowledged by the operator via voice")
            closed.append(tid)
    return {"acknowledged": closed, "errors": errors}


def tool_check_work_email(query: str = "", unread_only: bool = False, limit: int = 8) -> dict:
    p = Path(os.environ.get("ADW_MAIL_PATH") or Path.home() / ".local/share/adw-mail/work-inbox.json")
    if not p.exists():
        return {"error": "Primary email cache not synced yet (adw-spark-sync on Mac hasn't run)."}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return {"error": f"Could not read Primary email cache: {e}"}
    if data.get("account_domain") != "example.com":
        return {"error": "Refusing non-example.com email cache."}
    q = (query or "").strip().lower()
    cap = max(1, min(int(limit or 8), 20))
    rows = []
    for m in data.get("messages") or []:
        if m.get("noise") and not q:
            continue
        if unread_only and not m.get("unread"):
            continue
        if q:
            hay = " ".join(str(m.get(k) or "") for k in ("subject", "from", "snippet")).lower()
            if q not in hay:
                continue
        rows.append({
            "id": m.get("id"),
            "from": m.get("from"),
            "subject": m.get("subject"),
            "date": m.get("date"),
            "unread": m.get("unread"),
            "snippet": (m.get("snippet") or "")[:220],
        })
        if len(rows) >= cap:
            break
    return {
        "account": data.get("account"),
        "synced_at": data.get("synced_at"),
        "count": len(rows),
        "messages": rows,
    }


TOOLS: list[dict] = [
    {
        "name": "fleet_status",
        "description": "High-level status across ALL Herdr environments: Primary fleet (First Mate, Second Mate, epics, open asks, operator tasks), secondary fleet (remote-host First Mate, active epics, requests), and the operator's Mac & personal-projects tabs. Use scope='all'|'primary'|'secondary'|'mac'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["all", "primary", "secondary", "mac"], "default": "all"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "list_asks",
        "description": "List all open Primary decisions/asks (d-*) waiting on the operator, with options, recommendations, and whether each is gated.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "get_ask_details",
        "description": "Read the full context, options, recommendation, and gate status for a specific open Primary ask ID (e.g. d-abremote23).",
        "inputSchema": {
            "type": "object",
            "properties": {"ask_id": {"type": "string", "description": "Ask ID such as d-abremote23"}},
            "required": ["ask_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "list_agents",
        "description": "List ALL live terminals and agents in Herdr across Primary (hub/workers), secondary (remote-host), and the operator's Mac (personal-projects, projects), with exact Herdr Space/Tab names and pane addresses.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": "string", "enum": ["all", "primary", "secondary", "mac", "personal"], "default": "all", "description": "Filter by fleet/group ('personal' shows Mac personal-projects tabs)."},
                "query": {"type": "string", "default": "", "description": "Optional substring filter matching space, tab title, name, epic, or cwd."},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "read_agent",
        "description": "Read the latest reply or terminal output of ANY live Herdr tab across Primary, secondary, or the operator's Mac (by alias like 'first-mate', 'secondary', 'second-mate', tab title like 'project-a'/'project-b'/'orchestrator', epic name, or pane address like 'mac/t4f' or 'remote-host/t2').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Alias ('first-mate', 'secondary', 'second-mate'), Herdr tab title ('project-a', 'project-b', 'orchestrator'), epic name, or pane address ('mac/t4f', 'remote-host/t2').", "default": "first-mate"},
                "lines": {"type": "integer", "description": "Terminal lines to return (20-200, default 80).", "default": 80},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "assign_task",
        "description": "Create or coalesce a durable Primary task (r-<n>) assigned by the operator and hand it to Primary First Mate to delegate and track to completion.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Concise task title."},
                "details": {"type": "string", "description": "Extra context or constraints.", "default": ""},
                "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"], "default": "P1"},
                "epic": {"type": "string", "default": ""},
                "segment": {"type": "string", "default": ""},
                "wait_seconds": {"type": "integer", "default": 15},
            },
            "required": ["title"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "my_tasks",
        "description": "Check the operator's tracked tasks across Primary (completed ready to report, epic alerts, in progress, queued) and/or secondary board requests.",
        "inputSchema": {
            "type": "object",
            "properties": {"scope": {"type": "string", "enum": ["owner", "all", "primary", "secondary"], "default": "owner"}},
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "check_work_email",
        "description": "Read-only search of the operator's Primary work inbox (you@example.com ONLY — strictly excludes personal email accounts).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "unread_only": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 8},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "acknowledge_tasks",
        "description": "Mark completed Primary tasks (r-<n>) as 'told' once the operator has heard the report.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_ids": {"type": "array", "items": {"type": "string"}}},
            "required": ["task_ids"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "talk_to_first_mate",
        "description": "Send an instruction or question to either the Primary First Mate (default, hub/t8j) or the secondary First Mate (fleet='secondary', remote-host/t2) and wait briefly for a reply.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "Clear instruction or question for the First Mate."},
                "fleet": {"type": "string", "enum": ["primary", "secondary"], "default": "primary", "description": "Which fleet's First Mate to talk to ('primary' or 'secondary')."},
                "wait_seconds": {"type": "integer", "description": "Seconds to wait for reply (0-25, default 20).", "default": 20},
            },
            "required": ["message"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "message_agent",
        "description": "Send a message or command directly to ANY live Herdr tab across Primary, secondary (remote-host), or the operator's Mac (personal-projects, projects, etc.) by tab title, epic name, agent name, or pane address.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Tab title ('project-a', 'project-b', 'orchestrator'), alias ('secondary', 'second-mate'), epic name, or pane address ('mac/t4f', 'remote-host/t2')."},
                "message": {"type": "string", "description": "Message to send to that agent or tab."},
                "wait_seconds": {"type": "integer", "description": "Seconds to wait for a reply (0-25, default 15).", "default": 15},
            },
            "required": ["target", "message"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "answer_ask",
        "description": "Record the operator's answer to an open Primary ask (d-*). For gated asks (merges, prod writes, money, auth, scope, irreversible actions), first call with confirmed=false or read the exact choice aloud and get the operator's explicit verbal confirmation before calling with confirmed=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ask_id": {"type": "string", "description": "Ask ID such as d-abremote23"},
                "choice": {"type": "string", "default": ""},
                "note": {"type": "string", "default": ""},
                "confirmed": {"type": "boolean", "default": False},
            },
            "required": ["ask_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "list_drafts",
        "description": "List queued Slack and Gmail reply drafts staged in Executor awaiting operator review/send.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "default": "all", "description": "Configured source name or 'all'."},
                "query": {"type": "string", "default": "", "description": "Optional substring filter."},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "send_draft",
        "description": "Send a queued Slack or Gmail draft from Executor. Always call first with confirmed=false to inspect recipient and text, then confirmed=true only after explicit operator confirmation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Source name from list_drafts"},
                "draft_id": {"type": "string", "description": "draft_id from list_drafts"},
                "confirmed": {"type": "boolean", "default": False},
            },
            "required": ["source", "draft_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "delete_draft",
        "description": "Discard a queued Slack draft from Executor. Call with confirmed=false first, then confirmed=true after operator confirms.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Slack source name from list_drafts"},
                "draft_id": {"type": "string"},
                "confirmed": {"type": "boolean", "default": False},
            },
            "required": ["source", "draft_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    },
]


DRAFT_SLACK_SOURCES = tuple(
    x.strip() for x in os.environ.get("ADW_EXECUTOR_SLACK_SOURCES", "slack-primary").split(",") if x.strip()
)
DRAFT_GMAIL_SOURCE = os.environ.get("ADW_EXECUTOR_GMAIL_SOURCE", "gmail-primary").strip()
DRAFT_ALL_SOURCES = (*DRAFT_SLACK_SOURCES, *((DRAFT_GMAIL_SOURCE,) if DRAFT_GMAIL_SOURCE else ()))


def _exec_call(tool_path: str, payload: dict, *, accept_pause: bool = False, timeout: int = 30) -> dict:
    proc = subprocess.run(
        ["executor", "call", tool_path, "--input", json.dumps(payload)],
        capture_output=True, text=True, timeout=timeout,
    )
    raw = (proc.stdout or "").strip()
    if not raw:
        return {"ok": False, "error": (proc.stderr or f"executor exit {proc.returncode}").strip()[:300]}
    try:
        data = json.loads(raw)
    except ValueError:
        return {"ok": False, "error": f"non-json executor output: {raw[:200]}"}
    if accept_pause and data.get("status") == "paused":
        req = data.get("request") or {}
        req_id = req.get("requestId") or req.get("id") or data.get("requestId")
        if not req_id:
            return {"ok": False, "error": "executor paused without requestId", "raw": data}
        rproc = subprocess.run(
            ["executor", "resume", str(req_id), "--action", "accept"],
            capture_output=True, text=True, timeout=timeout,
        )
        rraw = (rproc.stdout or "").strip()
        try:
            data = json.loads(rraw) if rraw else {"ok": False, "error": (rproc.stderr or f"resume exit {rproc.returncode}").strip()}
        except ValueError:
            return {"ok": False, "error": f"non-json resume output: {rraw[:200]}"}
    if data.get("status") == "completed":
        ev = (data.get("execution") or {}).get("value") or {}
        if ev.get("ok"):
            return {"ok": True, "value": ev.get("value")}
        return {"ok": False, "error": str(ev.get("error") or data)[:300]}
    return {"ok": False, "status": data.get("status"), "error": str(data.get("error") or data)[:300]}


def _fetch_drafts(source: str = "all") -> tuple[list[dict], list[str]]:
    sources = list(DRAFT_ALL_SOURCES) if source in ("", "all") else [source]
    drafts, errors = [], []
    for src in sources:
        if src not in DRAFT_ALL_SOURCES:
            errors.append(f"unknown source {src!r}")
            continue
        if DRAFT_GMAIL_SOURCE and src == DRAFT_GMAIL_SOURCE:
            res = _exec_call(f'tools["{src}"].drafts.list', {"maxResults": 20})
            if not res.get("ok"):
                errors.append(f"{src}: {res.get('error')}")
                continue
            for d in (res.get("value") or {}).get("drafts") or []:
                drafts.append({
                    "source": src,
                    "draft_id": d.get("draftId"),
                    "target": f"To: {d.get('to') or '?'}" + (f" (cc: {d.get('cc')})" if d.get("cc") else ""),
                    "subject": d.get("subject") or "",
                    "summary": d.get("subject") or "",
                    "text": (d.get("snippet") or "")[:1200],
                    "date": d.get("date") or "",
                })
        else:
            res = _exec_call(f'tools["{src}"].drafts.list', {})
            if not res.get("ok"):
                errors.append(f"{src}: {res.get('error')}")
                continue
            for d in (res.get("value") or {}).get("drafts") or []:
                ch_name = d.get("channelName") or d.get("channel") or "?"
                drafts.append({
                    "source": src,
                    "draft_id": d.get("draftId"),
                    "target": f"{ch_name} ({d.get('channel') or '?'})",
                    "thread_ts": d.get("threadTs") or "",
                    "summary": d.get("summary") or "",
                    "text": (d.get("text") or "")[:1200],
                    "updated_at": d.get("updatedAt"),
                })
    return drafts, errors


def tool_list_drafts(source: str = "all", query: str = "") -> dict:
    drafts, errors = _fetch_drafts(source or "all")
    q = (query or "").strip().lower()
    if q:
        drafts = [
            d for d in drafts
            if q in " ".join(str(d.get(k) or "") for k in ("source", "draft_id", "target", "subject", "summary", "text")).lower()
        ]
    out = {"count": len(drafts), "drafts": drafts}
    if errors:
        out["errors"] = errors
    return out


def tool_send_draft(source: str, draft_id: str, confirmed: bool = False) -> dict:
    src = (source or "").strip()
    did = (draft_id or "").strip()
    if src not in DRAFT_ALL_SOURCES:
        return {"error": f"Unknown source {src!r}. Use one of: {', '.join(DRAFT_ALL_SOURCES)}"}
    if not did:
        return {"error": "draft_id is required"}
    drafts, errors = _fetch_drafts(src)
    match = next((d for d in drafts if d.get("draft_id") == did), None)
    if not match:
        return {"error": f"Draft {did!r} not found in {src}", "errors": errors}
    if not confirmed:
        return {
            "status": "needs_confirmation",
            "source": src,
            "draft_id": did,
            "target": match.get("target"),
            "subject": match.get("subject", ""),
            "text": match.get("text"),
            "instruction": "Read the recipient and draft text aloud to the operator and call send_draft again with confirmed=true ONLY after explicit confirmation.",
        }
    if DRAFT_GMAIL_SOURCE and src == DRAFT_GMAIL_SOURCE:
        res = _exec_call(f'tools["{src}"].drafts.send', {"draftId": did}, accept_pause=True)
    else:
        res = _exec_call(f'tools["{src}"].messages.post', {"draftId": did}, accept_pause=True)
    if not res.get("ok"):
        return {"status": "error", "source": src, "draft_id": did, "error": res.get("error")}
    return {"status": "sent", "source": src, "draft_id": did, "target": match.get("target"), "result": res.get("value")}


def tool_delete_draft(source: str, draft_id: str, confirmed: bool = False) -> dict:
    src = (source or "").strip()
    did = (draft_id or "").strip()
    if src not in DRAFT_SLACK_SOURCES:
        return {"error": f"delete_draft supports Slack sources only: {', '.join(DRAFT_SLACK_SOURCES)}"}
    if not did:
        return {"error": "draft_id is required"}
    drafts, _ = _fetch_drafts(src)
    match = next((d for d in drafts if d.get("draft_id") == did), None)
    if not match:
        return {"error": f"Draft {did!r} not found in {src}"}
    if not confirmed:
        return {
            "status": "needs_confirmation",
            "source": src,
            "draft_id": did,
            "target": match.get("target"),
            "text": match.get("text"),
            "instruction": "Confirm with the operator before calling delete_draft with confirmed=true.",
        }
    res = _exec_call(f'tools["{src}"].drafts.delete', {"draftId": did}, accept_pause=True)
    if not res.get("ok"):
        return {"status": "error", "source": src, "draft_id": did, "error": res.get("error")}
    return {"status": "deleted", "source": src, "draft_id": did}


def call_tool(name: str, arguments: dict) -> dict:
    args = arguments or {}
    if name == "fleet_status":
        return tool_fleet_status(args.get("scope", "all"))
    if name == "list_asks":
        return tool_list_asks()
    if name == "get_ask_details":
        return tool_get_ask_details(args.get("ask_id", ""))
    if name == "list_agents":
        return tool_list_agents(args.get("group", "all"), args.get("query", ""))
    if name == "read_agent":
        return tool_read_agent(args.get("target", "first-mate"), args.get("lines", 80))
    if name == "assign_task":
        return tool_assign_task(
            args.get("title", ""),
            args.get("details", ""),
            args.get("priority", "P1"),
            args.get("epic", ""),
            args.get("segment", ""),
            args.get("wait_seconds", 15),
        )
    if name == "my_tasks":
        return tool_my_tasks(args.get("scope", "owner"))
    if name == "check_work_email":
        return tool_check_work_email(args.get("query", ""), bool(args.get("unread_only", False)), args.get("limit", 8))
    if name == "acknowledge_tasks":
        return tool_acknowledge_tasks(args.get("task_ids") or [])
    if name == "talk_to_first_mate":
        return tool_talk_to_first_mate(args.get("message", ""), args.get("fleet", "primary"), args.get("wait_seconds", 20))
    if name == "message_agent":
        return tool_message_agent(args.get("target", ""), args.get("message", ""), args.get("wait_seconds", 15))
    if name == "answer_ask":
        return tool_answer_ask(
            args.get("ask_id", ""),
            args.get("choice", ""),
            args.get("note", ""),
            bool(args.get("confirmed", False)),
        )
    if name == "list_drafts":
        return tool_list_drafts(args.get("source", "all"), args.get("query", ""))
    if name == "send_draft":
        return tool_send_draft(args.get("source", ""), args.get("draft_id", ""), bool(args.get("confirmed", False)))
    if name == "delete_draft":
        return tool_delete_draft(args.get("source", ""), args.get("draft_id", ""), bool(args.get("confirmed", False)))
    raise KeyError(f"Unknown tool: {name}")
