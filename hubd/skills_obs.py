"""Langfuse + Uber-Engineering-inspired Skill Observability, Papercuts, Lint & MCP Bloat Audit."""
from __future__ import annotations

import hashlib, json, os, re, socket, sqlite3, subprocess, time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Callable

SKILL_PATH_RE = re.compile(
    r"(^|/)(SKILL\.md|CLAUDE\.md|AGENTS\.md)$|/skills/[^/]+/[^/]+\.md$|/\.claude/adw/fleet/(agents|templates)/[^/]+\.md$",
    re.I,
)
RECOVERY_RE = re.compile(
    r"\b(error|fail|fails|failure|fallback|recover|recovery|rollback|block|blocked|retry|if it fails|troubleshoot|guardrail|escalat)\b",
    re.I,
)
LOCAL_PATH_RE = re.compile(r"(?:/home/user|~)/[A-Za-z0-9._/@-]+")
MCP_TOOL_RE = re.compile(r"^mcp__([^_]+(?:-[^_]+)*|[^_]+?)__(.+)$")

DEFAULT_SKILL_ROOTS = (
    Path.home() / ".claude/adw/fleet/skills",
    Path.home() / ".claude/skills",
)
DEFAULT_LINT_HOSTS = tuple(h.strip() for h in os.environ.get("ADW_LINT_HOSTS", "").split(",") if h.strip())


def file_sig(path_str: str, cache: dict[str, tuple[str, int]] | None = None) -> tuple[str, int]:
    if cache is not None and path_str in cache:
        return cache[path_str]
    p = Path(os.path.expanduser(path_str))
    try:
        data = p.read_bytes()
        res = (hashlib.sha256(data).hexdigest()[:8], len(data))
    except OSError:
        res = ("missing", 0)
    if cache is not None:
        cache[path_str] = res
    return res


def resolve_skill_name(name: str, roots: tuple[Path, ...] = DEFAULT_SKILL_ROOTS) -> str:
    clean = name.strip().lstrip("/")
    if not clean:
        return ""
    for root in roots:
        cand = root / clean / "SKILL.md"
        if cand.is_file():
            return str(cand)
    return f"skill:{clean}"


def is_skill_file(path_str: str) -> bool:
    return bool(path_str and SKILL_PATH_RE.search(path_str))


def extract_skill_loads_from_record(
    rec: dict,
    session_id: str,
    ts: float,
    sig_cache: dict[str, tuple[str, int]] | None = None,
    skill_roots: tuple[Path, ...] = DEFAULT_SKILL_ROOTS,
) -> list[dict]:
    if rec.get("type") != "assistant":
        return []
    content = (rec.get("message") or {}).get("content")
    if not isinstance(content, list):
        return []
    out: list[dict] = []
    for blk in content:
        if not isinstance(blk, dict) or blk.get("type") != "tool_use":
            continue
        name = blk.get("name") or ""
        inp = blk.get("input") or {}
        if not isinstance(inp, dict):
            continue
        spath = ""
        if name == "Read":
            fp = str(inp.get("file_path") or inp.get("path") or "").strip()
            if is_skill_file(fp):
                spath = fp
        elif name == "Skill":
            sname = str(inp.get("skill") or inp.get("name") or "").strip()
            if sname:
                spath = resolve_skill_name(sname, roots=skill_roots)
        if not spath:
            continue
        sha8, nbytes = file_sig(spath, cache=sig_cache)
        out.append({
            "session_id": session_id,
            "skill_path": spath,
            "sha8": sha8,
            "bytes_read": nbytes,
            "load_count": 1,
            "ts": ts,
        })
    return out


def aggregate_skill_loads(rows: list[dict]) -> list[dict]:
    agg: dict[tuple[str, str, str], dict] = {}
    for r in rows:
        key = (str(r["session_id"]), str(r["skill_path"]), str(r.get("sha8") or ""))
        cur = agg.get(key)
        if cur is None:
            agg[key] = {
                "session_id": key[0],
                "skill_path": key[1],
                "sha8": key[2],
                "bytes_read": int(r.get("bytes_read") or 0),
                "load_count": int(r.get("load_count") or 1),
                "ts": float(r.get("ts") or time.time()),
            }
        else:
            cur["bytes_read"] += int(r.get("bytes_read") or 0)
            cur["load_count"] += int(r.get("load_count") or 1)
            cur["ts"] = max(cur["ts"], float(r.get("ts") or 0))
    return list(agg.values())


def record_skill_loads(conn: sqlite3.Connection, rows: list[dict]) -> int:
    if not rows:
        return 0
    merged = aggregate_skill_loads(rows)
    changed = 0
    for r in merged:
        cur = conn.execute(
            "INSERT INTO skill_loads(session_id, skill_path, sha8, bytes_read, load_count, ts) "
            "VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(session_id, skill_path, sha8) DO UPDATE SET "
            "load_count = load_count + excluded.load_count, "
            "bytes_read = bytes_read + excluded.bytes_read, "
            "ts = MAX(ts, excluded.ts)",
            (r["session_id"], r["skill_path"], r["sha8"], int(r["bytes_read"]), int(r["load_count"]), float(r["ts"])),
        )
        changed += cur.rowcount
    return changed


def discover_installed_skills(roots: tuple[Path, ...] = DEFAULT_SKILL_ROOTS) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            if entry.is_dir():
                sm = entry / "SKILL.md"
                if sm.is_file() and entry.name not in found:
                    found[entry.name] = sm
    return found


def skill_report(
    conn: sqlite3.Connection,
    days: float = 7.0,
    skill_roots: tuple[Path, ...] = DEFAULT_SKILL_ROOTS,
    cpi_window_s: float = 3600.0,
) -> dict:
    since = time.time() - days * 86400.0

    top_rows = conn.execute(
        "SELECT skill_path, COUNT(DISTINCT session_id) AS sessions, SUM(load_count) AS total_loads, "
        "SUM(bytes_read) AS total_bytes, COUNT(DISTINCT sha8) AS versions "
        "FROM skill_loads WHERE ts >= ? GROUP BY skill_path ORDER BY total_loads DESC, sessions DESC LIMIT 25",
        (since,),
    ).fetchall()
    top_skills = [dict(r) for r in top_rows]

    reread_rows = conn.execute(
        "SELECT skill_path, COUNT(*) AS hog_sessions, MAX(load_count) AS max_loads_in_session, "
        "ROUND(AVG(load_count), 2) AS avg_loads, SUM(bytes_read) AS total_bytes "
        "FROM skill_loads WHERE ts >= ? AND load_count >= 2 "
        "GROUP BY skill_path ORDER BY max_loads_in_session DESC, hog_sessions DESC LIMIT 15",
        (since,),
    ).fetchall()
    reread_hogs = [dict(r) for r in reread_rows]

    # Uber-style Cost-Per-Invocation: join skill_loads with turn_telemetry cost_usd in [sl.ts, sl.ts + cpi_window_s]
    cpi_rows = conn.execute(
        """
        WITH per_inv AS (
            SELECT sl.skill_path, sl.sha8, sl.session_id, sl.load_count, sl.bytes_read,
                   COALESCE(SUM(t.cost_usd), 0.0) AS win_cost_usd,
                   COUNT(t.msg_id) AS win_turns
            FROM skill_loads sl
            LEFT JOIN turn_telemetry t
              ON t.session_id = sl.session_id
             AND t.ts >= sl.ts - 60.0
             AND t.ts <= sl.ts + ?
            WHERE sl.ts >= ?
            GROUP BY sl.skill_path, sl.sha8, sl.session_id
        )
        SELECT skill_path, sha8, COUNT(*) AS invocations, SUM(load_count) AS total_loads,
               ROUND(AVG(win_cost_usd), 4) AS avg_cost_usd,
               ROUND(SUM(win_cost_usd), 2) AS total_cost_usd,
               ROUND(AVG(win_turns), 1) AS avg_turns
        FROM per_inv
        GROUP BY skill_path, sha8
        ORDER BY total_cost_usd DESC, invocations DESC
        LIMIT 30
        """,
        (cpi_window_s, since),
    ).fetchall()
    cpi = [dict(r) for r in cpi_rows]

    # Dead skills: installed locally under skill_roots with 0 loads in window
    installed = discover_installed_skills(skill_roots)
    loaded_paths = {
        r["skill_path"]
        for r in conn.execute("SELECT DISTINCT skill_path FROM skill_loads WHERE ts >= ?", (since,)).fetchall()
    }
    dead_skills = []
    for name, sp in sorted(installed.items()):
        s_str = str(sp)
        matched = (
            s_str in loaded_paths
            or f"skill:{name}" in loaded_paths
            or any(lp.endswith(f"/skills/{name}/SKILL.md") for lp in loaded_paths)
        )
        if not matched:
            dead_skills.append({"skill": name, "path": s_str})

    tot = conn.execute(
        "SELECT COUNT(*) AS rows, COUNT(DISTINCT session_id) AS sessions, "
        "COALESCE(SUM(load_count),0) AS loads, COALESCE(SUM(bytes_read),0) AS bytes "
        "FROM skill_loads WHERE ts >= ?",
        (since,),
    ).fetchone()
    return {
        "days": days,
        "totals": dict(tot) if tot else {},
        "top_skills": top_skills,
        "reread_hogs": reread_hogs,
        "dead_skills": dead_skills,
        "cost_per_invocation": cpi,
    }


def _fetch_host_skill_hashes(host: str, local_host: str) -> dict[str, str]:
    py = (
        "import hashlib,json,os,pathlib\nout={}\n"
        "for r in ('~/.claude/adw/fleet/skills','~/.claude/skills','~/.agents/skills'):\n"
        " p=pathlib.Path(os.path.expanduser(r))\n"
        " if not p.is_dir(): continue\n"
        " for d in sorted(p.iterdir()):\n"
        "  sm=d/'SKILL.md'\n"
        "  if sm.is_file() and d.name not in out: out[d.name]=hashlib.sha256(sm.read_bytes()).hexdigest()[:8]\n"
        "print(json.dumps(out))"
    )
    if host == local_host or host in ("localhost", "local"):
        out: dict[str, str] = {}
        for r in ("~/.claude/adw/fleet/skills", "~/.claude/skills", "~/.agents/skills"):
            p = Path(os.path.expanduser(r))
            if not p.is_dir():
                continue
            for d in sorted(p.iterdir()):
                sm = d / "SKILL.md"
                if sm.is_file() and d.name not in out:
                    out[d.name] = hashlib.sha256(sm.read_bytes()).hexdigest()[:8]
        return out
    import base64 as _b64
    b64 = _b64.b64encode(py.encode()).decode()
    try:
        r = subprocess.run(
            ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", host,
             f"python3 -c 'import base64; exec(base64.b64decode(\"{b64}\"))'"],
            capture_output=True, text=True, timeout=12,
        )
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return {}


def skill_lint(
    skill_roots: tuple[Path, ...] = DEFAULT_SKILL_ROOTS,
    hosts: tuple[str, ...] | None = DEFAULT_LINT_HOSTS,
    host_fetcher: Callable[[str], dict[str, str]] | None = None,
    extra_host_hashes: dict[str, dict[str, str]] | None = None,
    max_lines: int = 500,
) -> dict:
    installed = discover_installed_skills(skill_roots)
    findings: list[dict] = []
    for name, sp in sorted(installed.items()):
        txt = sp.read_text(errors="replace")
        lines = txt.splitlines()
        sha8 = hashlib.sha256(txt.encode()).hexdigest()[:8]
        issues: list[dict] = []
        if len(lines) > max_lines:
            issues.append({"code": "body_too_long", "detail": f"{len(lines)} lines (> {max_lines})"})
        if not RECOVERY_RE.search(txt):
            issues.append({"code": "missing_recovery", "detail": "no error/fallback/recovery guidance found"})
        stale_paths: list[str] = []
        for m in LOCAL_PATH_RE.findall(txt):
            cand = m.rstrip(".,;:)`'\"")
            # Ignore placeholders/wildcards/templates
            if any(ch in cand for ch in ("*", "<", ">", "{", "}", "$", "...")):
                continue
            expanded = os.path.expanduser(cand)
            if not os.path.exists(expanded):
                stale_paths.append(cand)
        if stale_paths:
            uniq = sorted(set(stale_paths))
            issues.append({"code": "stale_paths", "count": len(uniq), "paths": uniq[:8]})
        if issues:
            findings.append({"skill": name, "path": str(sp), "sha8": sha8, "lines": len(lines), "issues": issues})

    # Cross-host drift check
    local_host = socket.gethostname()
    host_maps: dict[str, dict[str, str]] = {}
    if hosts:
        for h in hosts:
            hm = host_fetcher(h) if host_fetcher else _fetch_host_skill_hashes(h, local_host)
            if hm:
                host_maps[h] = hm
    if extra_host_hashes:
        for h, hm in extra_host_hashes.items():
            if hm:
                host_maps[h] = hm

    drift: list[dict] = []
    all_names = sorted({n for hm in host_maps.values() for n in hm})
    for name in all_names:
        per_host = {h: hm[name] for h, hm in host_maps.items() if name in hm}
        if len(set(per_host.values())) > 1:
            drift.append({"skill": name, "hashes": per_host})

    return {
        "skills_scanned": len(installed),
        "issues_found": len(findings),
        "findings": findings,
        "hosts_checked": sorted(host_maps.keys()),
        "cross_host_drift": drift,
    }


def papercut_log(
    conn: sqlite3.Connection,
    tool_or_skill: str,
    symptom: str,
    workaround: str = "",
    host: str = "",
    agent: str = "",
) -> dict:
    ts = time.time()
    host = host or socket.gethostname()
    tool_or_skill = tool_or_skill.strip()
    symptom = symptom.strip()
    workaround = workaround.strip()
    row = conn.execute(
        "SELECT id, occurrences, workaround FROM papercuts WHERE lower(tool_or_skill)=lower(?) AND lower(symptom)=lower(?) AND status='open'",
        (tool_or_skill, symptom),
    ).fetchone()
    if row:
        new_occ = int(row["occurrences"]) + 1
        new_wa = workaround or row["workaround"]
        conn.execute(
            "UPDATE papercuts SET occurrences=?, workaround=?, host=?, agent=?, updated_at=? WHERE id=?",
            (new_occ, new_wa, host, agent, ts, row["id"]),
        )
        return {"id": row["id"], "deduped": True, "occurrences": new_occ, "tool_or_skill": tool_or_skill}
    cur = conn.execute(
        "INSERT INTO papercuts(tool_or_skill, symptom, workaround, host, agent, occurrences, status, created_at, updated_at) "
        "VALUES (?,?,?,?,?,1,'open',?,?)",
        (tool_or_skill, symptom, workaround, host, agent, ts, ts),
    )
    return {"id": cur.lastrowid, "deduped": False, "occurrences": 1, "tool_or_skill": tool_or_skill}


def papercut_search(conn: sqlite3.Connection, query: str = "", status: str = "open", limit: int = 30) -> list[dict]:
    q = f"%{query.strip().lower()}%"
    if query.strip():
        rows = conn.execute(
            "SELECT * FROM papercuts WHERE status=? AND ("
            "lower(tool_or_skill) LIKE ? OR lower(symptom) LIKE ? OR lower(workaround) LIKE ?) "
            "ORDER BY occurrences DESC, updated_at DESC LIMIT ?",
            (status, q, q, q, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM papercuts WHERE status=? ORDER BY occurrences DESC, updated_at DESC LIMIT ?",
            (status, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def papercut_summary(conn: sqlite3.Connection, days: float = 30.0) -> dict:
    since = time.time() - days * 86400.0
    by_tool = [
        dict(r)
        for r in conn.execute(
            "SELECT tool_or_skill, COUNT(*) AS distinct_issues, SUM(occurrences) AS total_hits "
            "FROM papercuts WHERE updated_at >= ? AND status='open' "
            "GROUP BY tool_or_skill ORDER BY total_hits DESC LIMIT 20",
            (since,),
        ).fetchall()
    ]
    top_items = [
        dict(r)
        for r in conn.execute(
            "SELECT id, tool_or_skill, symptom, workaround, occurrences, updated_at "
            "FROM papercuts WHERE updated_at >= ? AND status='open' "
            "ORDER BY occurrences DESC, updated_at DESC LIMIT 15",
            (since,),
        ).fetchall()
    ]
    return {"days": days, "by_tool": by_tool, "top_items": top_items}


def mcp_bloat_audit(
    adw_dir: Path | None = None,
    claude_json: Path | None = None,
    claude_settings: Path | None = None,
    projects_dir: Path | None = None,
    days: float = 7.0,
    max_files: int = 250,
) -> dict:
    adw = adw_dir or (Path.home() / ".claude/adw")
    cj = claude_json or (Path.home() / ".claude.json")
    cs = claude_settings or (Path.home() / ".claude/settings.json")
    pdir = projects_dir or (Path.home() / ".claude/projects")

    global_mcps: dict[str, dict] = {}
    if cj.is_file():
        try:
            d = json.loads(cj.read_text())
            for k, v in (d.get("mcpServers") or {}).items():
                if isinstance(v, dict):
                    global_mcps[k] = {"type": v.get("type", "stdio"), "target": v.get("command") or str(v.get("url") or "")[:40]}
        except Exception:
            pass

    global_plugins: dict[str, bool] = {}
    if cs.is_file():
        try:
            global_plugins = {k: bool(v) for k, v in (json.loads(cs.read_text()).get("enabledPlugins") or {}).items()}
        except Exception:
            pass

    profiles: dict[str, dict] = {}
    for name in ("spawned-settings.json", "second-mate-settings.json", "spawned-settings-codemode.json"):
        sp = adw / name
        if not sp.is_file():
            continue
        try:
            cfg = json.loads(sp.read_text())
        except Exception:
            continue
        ep = dict(global_plugins)
        for k, v in (cfg.get("enabledPlugins") or {}).items():
            ep[k] = bool(v)
        enabled_plugins = sorted(k for k, v in ep.items() if v)
        disabled_plugins = sorted(k for k, v in ep.items() if not v)
        env = cfg.get("env") or {}
        profiles[name] = {
            "code_mode": bool(env.get("CLAUDE_CODE_EXPERIMENTAL_CODE_MODE")),
            "auto_compact_window": env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW"),
            "inherited_global_mcp_servers": sorted(global_mcps.keys()),
            "effective_enabled_plugins": enabled_plugins,
            "explicitly_disabled_plugins": disabled_plugins,
        }

    # Scan recent JSONLs for actual MCP tool invocations & turn-1 baseline context tokens
    mcp_calls: Counter = Counter()
    mcp_sessions: dict[str, set[str]] = defaultdict(set)
    turn1_tokens: list[int] = []
    sessions_scanned = 0
    cutoff = time.time() - days * 86400.0
    files: list[tuple[float, Path]] = []
    if pdir.is_dir():
        try:
            for proj in os.scandir(pdir):
                if not proj.is_dir(follow_symlinks=False):
                    continue
                for entry in os.scandir(proj.path):
                    if entry.is_file(follow_symlinks=False) and entry.name.endswith(".jsonl"):
                        st = entry.stat(follow_symlinks=False)
                        if st.st_mtime >= cutoff:
                            files.append((st.st_mtime, Path(entry.path)))
        except OSError:
            pass
    files.sort(reverse=True)
    for _, fp in files[:max_files]:
        sessions_scanned += 1
        sid = fp.stem
        saw_turn1 = False
        try:
            with open(fp, "r", errors="ignore") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    if saw_turn1 and "mcp__" not in line:
                        continue
                    if not saw_turn1 and '"assistant"' not in line and '"mcp__' not in line:
                        continue
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("type") != "assistant":
                        continue
                    m = r.get("message") or {}
                    u = m.get("usage") or {}
                    if not saw_turn1 and u and (m.get("model") or "") != "<synthetic>":
                        tot_in = int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
                        if tot_in > 0:
                            turn1_tokens.append(tot_in)
                            saw_turn1 = True
                    content = m.get("content")
                    if isinstance(content, list):
                        for blk in content:
                            if isinstance(blk, dict) and blk.get("type") == "tool_use":
                                tname = str(blk.get("name") or "")
                                if tname.startswith("mcp__"):
                                    parts = tname.split("__")
                                    srv = parts[1] if len(parts) >= 2 else tname
                                    mcp_calls[srv] += 1
                                    mcp_sessions[srv].add(sid)
        except OSError:
            continue

    turn1_tokens.sort()
    p50_t1 = turn1_tokens[len(turn1_tokens) // 2] if turn1_tokens else 0
    p90_t1 = turn1_tokens[min(len(turn1_tokens) - 1, int(len(turn1_tokens) * 0.9))] if turn1_tokens else 0
    used_servers = set(mcp_calls.keys())

    # Flag unused inherited global MCPs & plugins
    unused_global_mcps = sorted(k for k in global_mcps if k not in used_servers)
    unused_plugins = []
    for p in sorted(k for k, v in global_plugins.items() if v):
        base = p.split("@")[0].lower()
        if not any(base in s.lower() or s.lower() in base for s in used_servers):
            unused_plugins.append(p)

    return {
        "days": days,
        "sessions_scanned": sessions_scanned,
        "turn1_context_tokens": {"n": len(turn1_tokens), "p50": p50_t1, "p90": p90_t1, "max": max(turn1_tokens) if turn1_tokens else 0},
        "global_mcp_servers": global_mcps,
        "profiles": profiles,
        "actual_mcp_usage": [
            {"server": srv, "calls": cnt, "sessions": len(mcp_sessions[srv])}
            for srv, cnt in mcp_calls.most_common()
        ],
        "unused_inherited_global_mcps": unused_global_mcps,
        "unused_enabled_plugins": unused_plugins,
    }


VALID_DISPOSITIONS = ("fixed", "false_positive", "pre_existing", "flag_dark", "accepted_risk", "ignored")


def record_verification_stamp(conn: sqlite3.Connection, payload: dict) -> dict:
    ts = float(payload.get("ts") or time.time())
    tflags = payload.get("tamper_flags") or []
    if not isinstance(tflags, str):
        tflags = json.dumps(tflags)
    cur = conn.execute(
        "INSERT INTO verification_stamps(repo, branch, sha, ci_status, evidence_present, codex_verdict, "
        "second_verdict, tamper_flags, tamper_mode, auto_fix_delta, bypass_reason, host, ts) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            str(payload.get("repo") or ""),
            str(payload.get("branch") or ""),
            str(payload.get("sha") or ""),
            str(payload.get("ci_status") or "none"),
            1 if payload.get("evidence_present") else 0,
            str(payload.get("codex_verdict") or "none"),
            str(payload.get("second_verdict") or "none"),
            tflags,
            str(payload.get("tamper_mode") or "observe"),
            1 if payload.get("auto_fix_delta") else 0,
            str(payload.get("bypass_reason") or ""),
            str(payload.get("host") or socket.gethostname()),
            ts,
        ),
    )
    return {"id": cur.lastrowid, "ts": ts}


def record_finding_disposition(conn: sqlite3.Connection, payload: dict) -> dict:
    disp = str(payload.get("disposition") or "").strip().lower()
    if disp not in VALID_DISPOSITIONS:
        raise ValueError(f"invalid disposition: {disp}")
    ts = float(payload.get("ts") or time.time())
    cur = conn.execute(
        "INSERT INTO finding_dispositions(repo, branch, pr_number, reviewer, disposition, sev, file_line, note, ts) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (
            str(payload.get("repo") or ""),
            str(payload.get("branch") or ""),
            int(payload["pr_number"]) if payload.get("pr_number") is not None else None,
            str(payload.get("reviewer") or "unknown").lower(),
            disp,
            str(payload.get("sev") or ""),
            str(payload.get("file_line") or ""),
            str(payload.get("note") or ""),
            ts,
        ),
    )
    return {"id": cur.lastrowid, "disposition": disp, "ts": ts}


def verify_report(conn: sqlite3.Connection, days: float = 7.0) -> dict:
    since = time.time() - days * 86400.0
    stamps = [dict(r) for r in conn.execute("SELECT * FROM verification_stamps WHERE ts >= ? ORDER BY ts DESC", (since,)).fetchall()]
    total_s = len(stamps)
    ev_cnt = sum(1 for s in stamps if s["evidence_present"])
    afd_cnt = sum(1 for s in stamps if s["auto_fix_delta"])
    tamper_cnt = 0
    tamper_files: Counter = Counter()
    for s in stamps:
        try:
            tf = json.loads(s["tamper_flags"] or "[]")
        except Exception:
            tf = []
        if tf:
            tamper_cnt += 1
            for item in tf:
                tamper_files[str(item)] += 1

    disps = [dict(r) for r in conn.execute(
        "SELECT reviewer, disposition, COUNT(*) AS cnt FROM finding_dispositions WHERE ts >= ? GROUP BY reviewer, disposition",
        (since,),
    ).fetchall()]
    by_rev: dict[str, dict] = {}
    for r in disps:
        rev = r["reviewer"]
        by_rev.setdefault(rev, {})[r["disposition"]] = r["cnt"]
    precision = {}
    for rev, counts in by_rev.items():
        fixed = counts.get("fixed", 0)
        fp = counts.get("false_positive", 0)
        denom = fixed + fp
        precision[rev] = {
            "counts": counts,
            "precision_pct": round(fixed / denom * 100.0, 1) if denom else None,
        }
    return {
        "days": days,
        "stamps": {
            "total": total_s,
            "with_evidence_md": ev_cnt,
            "evidence_pct": round(ev_cnt / total_s * 100.0, 1) if total_s else None,
            "auto_fix_delta_used": afd_cnt,
            "tamper_flagged": tamper_cnt,
            "top_tamper_signals": tamper_files.most_common(10),
        },
        "reviewer_precision": precision,
    }
