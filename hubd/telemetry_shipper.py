"""Incremental Claude + AGY JSONL turn-telemetry shipper -> adw-hubd SQLite (local + remote fleet hosts)."""
import base64, datetime as dt, json, os, socket, subprocess, time, urllib.request
from pathlib import Path

PRICE = {
    "opus": (5, 25, 0.5, 6.25),
    "sonnet": (3, 15, 0.3, 3.75),
    "haiku": (1, 5, 0.1, 1.25),
    "hydrogen": (0, 0, 0, 0),
    "neon": (0, 0, 0, 0),
    "carbon": (0, 0, 0, 0),
}
CURSOR_FILE = Path.home() / ".local/state/adw-telemetry-cursors.json"
# Note: ~/.claude/projects is NFS-shared across hub/workers, so local scan already captures all 3 hosts; set ADW_TELEMETRY_REMOTES only for non-NFS boxes.
REMOTE_HOSTS = tuple(h.strip() for h in os.environ.get("ADW_TELEMETRY_REMOTES", "").split(",") if h.strip())


def price_of(model: str):
    m = (model or "").lower()
    if m.startswith("agy-"):
        return (0, 0, 0, 0)
    return next((v for k, v in PRICE.items() if k in m), PRICE["opus"])


def parse_ts(s) -> float:
    if isinstance(s, (int, float)) and s > 0:
        return float(s)
    if not s:
        return time.time()
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return time.time()


def infer_role(path: Path) -> str:
    return "subagent" if "/subagents/" in str(path) else "main"


def _scan_claude_dir(pdir: Path, cutoff: float, max_files: int) -> list[tuple[float, int, Path]]:
    files: list[tuple[float, int, Path]] = []
    if not pdir.is_dir():
        return files
    try:
        for proj in os.scandir(pdir):
            if not proj.is_dir(follow_symlinks=False):
                continue
            try:
                for entry in os.scandir(proj.path):
                    if entry.is_file(follow_symlinks=False) and entry.name.endswith(".jsonl"):
                        st = entry.stat(follow_symlinks=False)
                        if st.st_mtime >= cutoff:
                            files.append((st.st_mtime, st.st_size, Path(entry.path)))
                    elif entry.is_dir(follow_symlinks=False):
                        sub_dir = os.path.join(entry.path, "subagents")
                        if os.path.isdir(sub_dir):
                            try:
                                for sub in os.scandir(sub_dir):
                                    if sub.is_file(follow_symlinks=False) and sub.name.endswith(".jsonl"):
                                        st = sub.stat(follow_symlinks=False)
                                        if st.st_mtime >= cutoff:
                                            files.append((st.st_mtime, st.st_size, Path(sub.path)))
                            except OSError:
                                pass
            except OSError:
                pass
    except OSError:
        pass
    files.sort(reverse=True)
    return files[:max_files]


def collect_new_turns(projects_dir: Path | None = None, cursor_path: Path | None = None,
                      since_hours: float = 168.0, max_files: int = 500) -> tuple[list[dict], dict]:
    pdir = projects_dir or (Path.home() / ".claude/projects")
    cpath = cursor_path or CURSOR_FILE
    try:
        cursors = json.loads(cpath.read_text()) if cpath.exists() else {}
    except Exception:
        cursors = {}

    cutoff = time.time() - since_hours * 3600.0
    host = socket.gethostname()
    files = _scan_claude_dir(pdir, cutoff, max_files)

    rows = []
    new_cursors = dict(cursors)
    for _, size, p in files:
        key = str(p)
        off = int(cursors.get(key, 0))
        if size <= off:
            continue
        role = infer_role(p)
        sid = p.stem
        try:
            with open(p, "rb") as fh:
                fh.seek(off)
                chunk = fh.read()
                new_off = fh.tell()
        except OSError:
            continue
        for line in chunk.decode("utf-8", "ignore").splitlines():
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("type") != "assistant":
                continue
            m = r.get("message") or {}
            mid = m.get("id")
            model = m.get("model") or ""
            u = m.get("usage") or {}
            if not mid or not u or model == "<synthetic>":
                continue
            i = int(u.get("input_tokens") or 0)
            cr = int(u.get("cache_read_input_tokens") or 0)
            cw = int(u.get("cache_creation_input_tokens") or 0)
            o = int(u.get("output_tokens") or 0)
            pi, po, pcr, pcw = price_of(model)
            cost = (i * pi + o * po + cr * pcr + cw * pcw) / 1e6
            rows.append({
                "msg_id": mid, "host": host, "session_id": sid, "role": role,
                "model": model.replace("claude-", ""), "input_tok": i, "cache_read_tok": cr,
                "cache_write_tok": cw, "output_tok": o, "cost_usd": round(cost, 6),
                "ts": parse_ts(r.get("timestamp") or ""),
            })
        new_cursors[key] = new_off
    return rows, new_cursors


def collect_agy_turns(cursors: dict, adw_dir: Path | None = None) -> tuple[list[dict], dict]:
    """Collect structured Antigravity (Hydrogen shadow, agy Sonnet overflow/worker, neon-review) records."""
    base = adw_dir or (Path.home() / ".claude/adw")
    host = socket.gethostname()
    sources = [
        (base / "shadow-ab.jsonl", "shadow", "agy-gemini-4-hydrogen-medium"),
        (base / "sonnet-overflow.jsonl", "agy-overflow", "agy-claude-sonnet-5-5-medium"),
        (base / "agy-worker-runs.jsonl", "agy-worker", "agy-claude-sonnet-5-5-medium"),
        (base / "neon-review.log.jsonl", "review", "agy-gemini-4-neon"),
    ]
    rows: list[dict] = []
    new_cursors = dict(cursors)
    for path, role, default_model in sources:
        if not path.is_file():
            continue
        key = f"agy:{path}"
        try:
            size = path.stat().st_size
        except OSError:
            continue
        off = int(cursors.get(key, 0))
        if size <= off:
            continue
        try:
            with open(path, "rb") as fh:
                fh.seek(off)
                chunk = fh.read()
                new_off = fh.tell()
        except OSError:
            continue
        for idx, line in enumerate(chunk.decode("utf-8", "ignore").splitlines()):
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            u = r.get("usage") or {}
            in_tok = int(u.get("input_tokens") or 0)
            out_tok = int(u.get("output_tokens") or 0)
            cr_tok = int(u.get("cache_read_tokens") or u.get("cache_read_input_tokens") or 0)
            if role == "shadow":
                mid = f"r293-shadow-{r.get('event_id')}"
                sid = f"shadow-{r.get('kind', 'ev')}"
                model = default_model
                ts = parse_ts(r.get("ts"))
            elif role == "review":
                rid = r.get("run_id") or f"nr-{off}-{idx}"
                mid = f"neon-rev-{rid}"
                sid = str(r.get("mode") or "diff")
                model = f"agy-{r['model']}" if r.get("model") else default_model
                ts = parse_ts(r.get("at") or r.get("ts"))
            else:
                cid = r.get("conversation_id") or f"{off}-{idx}"
                mid = f"agy-{role}-{cid}-{r.get('ts', '')}"
                sid = str(r.get("caller") or role)
                model = f"agy-{r['model']}" if r.get("model") else default_model
                ts = parse_ts(r.get("ts"))
            rows.append({
                "msg_id": mid,
                "host": str(r.get("host") or host),
                "session_id": sid,
                "role": role,
                "model": model,
                "input_tok": in_tok,
                "cache_read_tok": cr_tok,
                "cache_write_tok": 0,
                "output_tok": out_tok,
                "cost_usd": 0.0,
                "ts": ts,
            })
        new_cursors[key] = new_off
    return rows, new_cursors


_REMOTE_COLLECT_PY = r"""
import datetime as dt, json, os, socket, sys, time
from pathlib import Path

PRICE = {"opus": (5, 25, 0.5, 6.25), "sonnet": (3, 15, 0.3, 3.75), "haiku": (1, 5, 0.1, 1.25)}
def price_of(m):
    ml = (m or "").lower()
    return next((v for k, v in PRICE.items() if k in ml), PRICE["opus"])
def parse_ts(s):
    if not s: return time.time()
    try: return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception: return time.time()

hours = float(sys.argv[1]) if len(sys.argv) > 1 else 48.0
max_files = int(sys.argv[2]) if len(sys.argv) > 2 else 250
cpath = Path.home() / ".local/state/adw-telemetry-cursors.json"
try: cursors = json.loads(cpath.read_text()) if cpath.exists() else {}
except Exception: cursors = {}

pdir = Path.home() / ".claude/projects"
cutoff = time.time() - hours * 3600.0
files = []
if pdir.is_dir():
    for proj in os.scandir(pdir):
        if not proj.is_dir(follow_symlinks=False): continue
        try:
            for e in os.scandir(proj.path):
                if e.is_file(follow_symlinks=False) and e.name.endswith(".jsonl"):
                    st = e.stat(follow_symlinks=False)
                    if st.st_mtime >= cutoff: files.append((st.st_mtime, st.st_size, e.path))
                elif e.is_dir(follow_symlinks=False):
                    sd = os.path.join(e.path, "subagents")
                    if os.path.isdir(sd):
                        try:
                            for s in os.scandir(sd):
                                if s.is_file(follow_symlinks=False) and s.name.endswith(".jsonl"):
                                    st = s.stat(follow_symlinks=False)
                                    if st.st_mtime >= cutoff: files.append((st.st_mtime, st.st_size, s.path))
                        except OSError: pass
        except OSError: pass
files.sort(reverse=True)
host = socket.gethostname()
rows = []
new_cursors = dict(cursors)
for _, size, key in files[:max_files]:
    off = int(cursors.get(key, 0))
    if size <= off: continue
    role = "subagent" if "/subagents/" in key else "main"
    sid = Path(key).stem
    try:
        with open(key, "rb") as fh:
            fh.seek(off)
            chunk = fh.read()
            new_off = fh.tell()
    except OSError: continue
    for line in chunk.decode("utf-8", "ignore").splitlines():
        if '"usage"' not in line or '"assistant"' not in line: continue
        try: r = json.loads(line)
        except ValueError: continue
        if r.get("type") != "assistant": continue
        m = r.get("message") or {}
        mid, model, u = m.get("id"), m.get("model") or "", m.get("usage") or {}
        if not mid or not u or model == "<synthetic>": continue
        i, cr, cw, o = int(u.get("input_tokens") or 0), int(u.get("cache_read_input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0), int(u.get("output_tokens") or 0)
        pi, po, pcr, pcw = price_of(model)
        rows.append({
            "msg_id": mid, "host": host, "session_id": sid, "role": role,
            "model": model.replace("claude-", ""), "input_tok": i, "cache_read_tok": cr,
            "cache_write_tok": cw, "output_tok": o,
            "cost_usd": round((i * pi + o * po + cr * pcr + cw * pcw) / 1e6, 6),
            "ts": parse_ts(r.get("timestamp") or ""),
        })
    new_cursors[key] = new_off

# Also collect remote agy-worker-runs.jsonl if present
awr = Path.home() / ".claude/adw/agy-worker-runs.jsonl"
if awr.is_file():
    k = f"agy:{awr}"
    off = int(cursors.get(k, 0))
    if awr.stat().st_size > off:
        with open(awr, "rb") as fh:
            fh.seek(off); chunk = fh.read(); new_off = fh.tell()
        for idx, line in enumerate(chunk.decode("utf-8", "ignore").splitlines()):
            if not line.strip(): continue
            try: r = json.loads(line)
            except ValueError: continue
            u = r.get("usage") or {}
            rows.append({
                "msg_id": f"agy-worker-{host}-{r.get('conversation_id') or idx}-{r.get('ts','')}",
                "host": host, "session_id": str(r.get("caller") or "worker"), "role": "agy-worker",
                "model": f"agy-{r.get('model') or 'claude-sonnet-5-5-medium'}",
                "input_tok": int(u.get("input_tokens") or 0),
                "cache_read_tok": int(u.get("cache_read_tokens") or 0),
                "cache_write_tok": 0,
                "output_tok": int(u.get("output_tokens") or 0),
                "cost_usd": 0.0, "ts": parse_ts(r.get("ts") or ""),
            })
        new_cursors[k] = new_off

cpath.parent.mkdir(parents=True, exist_ok=True)
tmp = cpath.with_suffix(".tmp")
tmp.write_text(json.dumps(new_cursors))
os.replace(tmp, cpath)
print(json.dumps({"host": host, "rows": rows, "files_tracked": len(new_cursors)}))
"""


def collect_remote_turns(host: str, since_hours: float = 48.0, max_files: int = 250, timeout: int = 25) -> list[dict]:
    b64 = base64.b64encode(_REMOTE_COLLECT_PY.encode()).decode()
    remote_cmd = f"python3 -c 'import base64,sys; exec(base64.b64decode(\"{b64}\"))' {since_hours} {max_files}"
    try:
        r = subprocess.run(
            ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", host, remote_cmd],
            capture_output=True, text=True, timeout=timeout,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return []
        data = json.loads(r.stdout)
        return data.get("rows") or []
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []


def _post_batches(url: str, rows: list[dict]) -> int:
    inserted = 0
    for i in range(0, len(rows), 500):
        batch = rows[i : i + 500]
        req = urllib.request.Request(url, data=json.dumps({"turns": batch}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            res = json.loads(resp.read().decode())
            inserted += int(res.get("inserted") or 0)
    return inserted


def ship(hub_url: str | None = None, projects_dir: Path | None = None, cursor_path: Path | None = None,
         since_hours: float = 168.0, include_remotes: bool | None = None) -> dict:
    url = (hub_url or os.environ.get("ADW_HUBD_URL") or "http://127.0.0.1:4519").rstrip("/") + "/api/telemetry/turns"
    cpath = cursor_path or CURSOR_FILE
    rows, new_cursors = collect_new_turns(projects_dir=projects_dir, cursor_path=cpath, since_hours=since_hours)

    # When running live (no custom projects_dir override), also ship local AGY telemetry + remote fleet hosts
    do_extra = (projects_dir is None) if include_remotes is None else include_remotes
    agy_count = 0
    remote_counts: dict[str, int] = {}
    if do_extra:
        agy_rows, new_cursors = collect_agy_turns(new_cursors)
        agy_count = len(agy_rows)
        rows.extend(agy_rows)
        for host in REMOTE_HOSTS:
            r_rows = collect_remote_turns(host, since_hours=min(since_hours, 72.0))
            remote_counts[host] = len(r_rows)
            rows.extend(r_rows)

    inserted = _post_batches(url, rows)
    cpath.parent.mkdir(parents=True, exist_ok=True)
    tmp = cpath.with_suffix(".tmp")
    tmp.write_text(json.dumps(new_cursors))
    os.replace(tmp, cpath)
    return {
        "scanned_turns": len(rows),
        "inserted": inserted,
        "agy_turns": agy_count,
        "remote_turns": remote_counts,
        "files_tracked": len(new_cursors),
    }
