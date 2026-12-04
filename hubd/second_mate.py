"""Codified Second Mate: deterministic alert fingerprinting, empirical ask router, and shadow snapshot sync."""
import glob, hashlib, json, os, re, time
from pathlib import Path
from . import crypto, db

# Empirically validated against 3,683 historical human asks (2026-12-01 backtest):
# - ZERO_OVERRIDE_CLASSES: 0 overrides out of 117 historical human asks (0.00%)
# - HARD_GATE_CLASSES: 6-67% override rates (always escalate to First Mate / human)
ZERO_OVERRIDE_CLASSES = frozenset({"fix-streak", "redesign", "design", "size", "split"})
HARD_GATE_CLASSES = frozenset({"customer-data", "money", "irreversible", "prod-write", "scope", "manual", "sequencing", "auth"})

# Machine-detectable red flags observed across all 15 historical `merge` overrides (out of 597 merges):
RISKY_MERGE_TOKENS = (
    "ota", "mobile-app", "payment", "money", "billing", "human_review_required",
    "open warning", "review warning", "critical", "not approved",
    "teammate", "coworker", "cannot merge", "can't bot-approve", "bot self-approval",
    "allowlist", "sso", "wallet", "jwt", "unflagged", "backfill", "gsm secret",
    "needs secret", "high-risk",
)

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
HEX_RE = re.compile(r"\b[0-9a-f]{12,}\b", re.I)
VER_RE = re.compile(r"/v\d{4}-\d{2}/|/v\d+/")
NUM_SEG_RE = re.compile(r"/\d+(?=/|\b)")
IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
HTTP_CODE_RE = re.compile(r"\b([45]\d\d)\b")
ROUTE_RE = re.compile(r"(/[a-z0-9_./:-]+)", re.I)


def fingerprint_alert(raw: str, source: str = "logwatch", service: str = "") -> dict:
    """Derive a deterministic structural fingerprint (source, service, route, status_code, error_class)."""
    text = (raw or "").strip()
    low = text.lower()

    if not service:
        if "caddy" in low or "certificate-authorization" in low or "tls-ask" in low:
            service = "caddy"
        elif "identity" in low or "sso" in low or "pass_kind" in low:
            service = "identity"
        elif "fraud" in low or "/webhooks/" in low:
            service = "webhooks"
        elif "integrations" in low or "erp" in low or "crm" in low:
            service = "integrations"
        else:
            service = "rails-api"

    m_code = HTTP_CODE_RE.search(low)
    code = m_code.group(1) if m_code else "none"

    # Canonicalize the top known noisy families first (76.4% of 475,762 observed events)
    if service == "caddy" or "certificate-authorization" in low or "tls-ask" in low:
        route, err_cls = "/api/caddy/:ver/certificate-authorization", "cert_authz"
    elif "metafields" in low:
        service, route, err_cls = "rails-api", "/api/:ver/metafields/show", "not_found"
    elif "fraud" in low:
        service, route, err_cls = "webhooks", "/webhooks/kount", "signature_invalid" if "sig" in low else "auth_error"
    elif service == "identity" and "unmatched" in low:
        route, err_cls = "/identity/:unmatched", "unmatched_route"
    else:
        m_route = ROUTE_RE.search(low)
        if m_route:
            r = m_route.group(1)
            r = UUID_RE.sub(":uuid", r)
            r = VER_RE.sub("/:ver/", r)
            r = NUM_SEG_RE.sub("/:id", r)
            r = HEX_RE.sub(":hex", r)
            route = r[:80]
        else:
            route = "-"
        cleaned = IP_RE.sub("", UUID_RE.sub("", low))
        cleaned = re.sub(r"\b(prod|stage|api|web|worker|known|baseline|repeat|watch|benign|get|post|put|patch|delete)\b", " ", cleaned)
        tokens = [t for t in re.findall(r"[a-z][a-z0-9_:-]{2,}", cleaned) if not t.startswith("/")]
        err_cls = "_".join(sorted(set(tokens))[:3]) or "generic"

    fp = f"{source}:{service}:{route}:{code}:{err_cls}"
    return {
        "fingerprint": fp,
        "source": source,
        "service": service,
        "route": route,
        "status_code": code,
        "error_class": err_cls,
    }


def ingest_alert(conn, raw: str, count: int = 1, source: str = "logwatch", service: str = "",
                 default_disposition: str | None = None) -> dict:
    """Record an alert event under its structural fingerprint and decide: suppress vs escalate."""
    info = fingerprint_alert(raw, source=source, service=service)
    fp = info["fingerprint"]
    t = db.now()
    row = conn.execute("SELECT * FROM alert_fingerprints WHERE fingerprint = ?", (fp,)).fetchone()
    if row is None:
        # Auto-suppress known benign noise families if configured, else watch+escalate once
        disp = default_disposition or (
            "suppress" if info["error_class"] in ("cert_authz", "unmatched_route") or info["route"] == "/api/:ver/metafields/show"
            else "watch"
        )
        conn.execute(
            "INSERT INTO alert_fingerprints(fingerprint,source,service,route,status_code,error_class,"
            "disposition,total_events,occurrences,sample_msg,first_seen,last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (fp, info["source"], info["service"], info["route"], info["status_code"], info["error_class"],
             disp, int(count), 1, raw[:240], t, t),
        )
        action = "suppressed" if disp == "suppress" else "escalate_first_mate"
        return {**info, "disposition": disp, "novel": True, "action": action, "total_events": int(count)}

    new_total = row["total_events"] + int(count)
    new_occ = row["occurrences"] + 1
    avg_prev = row["total_events"] / max(1, row["occurrences"])
    spike = row["occurrences"] >= 3 and int(count) > max(50, avg_prev * 5)
    conn.execute(
        "UPDATE alert_fingerprints SET total_events=?, occurrences=?, last_seen=? WHERE fingerprint=?",
        (new_total, new_occ, t, fp),
    )
    if row["disposition"] == "suppress" and not spike:
        action = "suppressed"
    elif spike or row["disposition"] == "escalate":
        action = "escalate_first_mate"
    else:
        action = "deduped"
    return {**info, "disposition": row["disposition"], "novel": False, "spike": spike,
            "action": action, "total_events": new_total, "occurrences": new_occ}


def is_risky_merge(title: str, body: str = "") -> tuple[bool, list[str]]:
    txt = f"{title} {body}".lower()
    hits = [tok for tok in RISKY_MERGE_TOKENS if tok in txt]
    return bool(hits), hits


def route_ask(conn, item: dict) -> dict:
    """Empirically calibrated ask router: auto-clear zero-override & clean merges, escalate the rest."""
    cls = (item.get("ask_class") or "").strip().lower()
    rec = (item.get("recommend") or "").strip()
    title = item.get("title") or ""
    body = item.get("body") or ""

    # 1. Exact precedent match stored in mate_memory (category='standing_rule')
    if rec:
        title_key = "precedent:" + hashlib.sha1(title.strip().lower().encode()).hexdigest()[:12]
        prec = conn.execute(
            "SELECT value FROM mate_memory WHERE key = ? AND (expires_at IS NULL OR expires_at > ?)",
            (title_key, db.now()),
        ).fetchone()
        if prec:
            return {"decision": "auto_approved", "choice": prec["value"], "by": "hubd:precedent",
                    "reason": f"matched standing precedent {title_key}"}

    # 2. Empirically zero-override classes (0/117 overrides in 56d history)
    if cls in ZERO_OVERRIDE_CLASSES and rec:
        return {"decision": "auto_approved", "choice": rec, "by": "hubd:policy:zero-override",
                "reason": f"class '{cls}' has 0% historical override rate"}

    # 3. Clean merge predicate (1.6% override rate in 14d; all 15 all-time overrides hit RISKY_MERGE_TOKENS)
    if cls == "merge" and rec:
        risky, hits = is_risky_merge(title, body)
        if not risky:
            return {"decision": "auto_approved", "choice": rec, "by": "hubd:policy:clean-merge",
                    "reason": "clean merge with zero risk flags"}
        return {"decision": "escalated", "choice": None, "by": None,
                "reason": f"risky merge flags: {', '.join(hits[:4])}"}

    # 4. High-override or unclassified asks escalate cleanly to First Mate / human
    reason = f"hard-gated class '{cls}'" if cls in HARD_GATE_CLASSES else "no auto-approval rule"
    return {"decision": "escalated", "choice": None, "by": None, "reason": reason}


def import_live_snapshot(conn, adw_dir: Path | str | None = None) -> dict:
    """Read-only shadow sync from ~/.claude/adw into local hub SQLite for benchmarking & shadow mode."""
    root = Path(adw_dir or Path.home() / ".claude/adw")
    t = db.now()
    counts = {"asks": 0, "receipts": 0, "alerts": 0, "segments": 0}

    # 1. Active asks/*.json
    for p in sorted((root / "asks").glob("d-*.json")):
        try:
            d = json.loads(p.read_text())
        except Exception:
            continue
        aid = d.get("id")
        if not aid:
            continue
        ans = d.get("answer") or {}
        st = d.get("status") or "open"
        mapped_st = {"open": "open", "answered": "answered", "withdrawn": "cancelled"}.get(st, "open")
        kind = "todo" if d.get("class") == "manual" else "decision"
        conn.execute(
            "INSERT OR REPLACE INTO work_items(id,kind,status,ask_class,epic,title,body,recommend,choice,"
            "answered_by,note,meta_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, kind, mapped_st, d.get("class"), d.get("epic"), d.get("title") or "(untitled)",
             (d.get("body") or "")[:4000], d.get("recommend"), ans.get("choice"), ans.get("by"),
             ans.get("note") or "", json.dumps({"pane": d.get("pane")}),
             float(d.get("created") or t), float(ans.get("at") or d.get("updated") or d.get("created") or t)),
        )
        counts["asks"] += 1

    # 2. Recent review-ledger.jsonl tail (last 500 entries)
    ledger = root / "review-ledger.jsonl"
    if ledger.exists():
        lines = ledger.read_text().splitlines()[-500:]
        for line in lines:
            try:
                r = json.loads(line)
            except Exception:
                continue
            who = r.get("who")
            verdict = r.get("verdict")
            if who not in ("codex", "neon", "claude") or verdict not in ("pass", "fail", "skip"):
                continue
            payload = {
                "repo": r.get("repo") or "", "branch": r.get("branch") or "", "sha": r.get("sha") or "",
                "patch_id": r.get("patch_id") or "", "reviewer": who, "verdict": verdict,
                "run_id": r.get("run_id") or "",
            }
            exists = conn.execute(
                "SELECT 1 FROM review_receipts WHERE repo=? AND sha=? AND reviewer=? AND run_id=?",
                (payload["repo"], payload["sha"], who, payload["run_id"]),
            ).fetchone()
            if not exists:
                sig = crypto.sign_receipt(payload)
                conn.execute(
                    "INSERT INTO review_receipts(repo,branch,sha,patch_id,reviewer,verdict,found,sev,"
                    "run_id,report_path,verified,hmac_sig,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (payload["repo"], payload["branch"], payload["sha"], payload["patch_id"], who, verdict,
                     int(r.get("found") or 0), str(r.get("sev") or "none"), payload["run_id"],
                     str(r.get("report") or ""), 0 if r.get("unverified") else 1, sig,
                     float(r.get("at") or t)),
                )
                counts["receipts"] += 1

    # 3. Alert log replay into structural fingerprints (if empty)
    alog = root / "state/alert-log.jsonl"
    if alog.exists() and conn.execute("SELECT COUNT(*) FROM alert_fingerprints").fetchone()[0] == 0:
        for line in alog.read_text().splitlines():
            try:
                r = json.loads(line)
            except Exception:
                continue
            sig_txt = r.get("sig") or r.get("key") or ""
            if sig_txt:
                ingest_alert(conn, sig_txt, count=int(r.get("count") or 1))
                counts["alerts"] += 1

    # 4. Active epics/*/graph.json segments
    epics_dir = root / "epics"
    if epics_dir.exists():
        for gp in sorted(epics_dir.glob("*/graph.json")):
            epic_dir = gp.parent
            if (epic_dir / "COMPLETE.json").exists():
                continue
            try:
                g = json.loads(gp.read_text())
            except Exception:
                continue
            epic = epic_dir.name
            repo = g.get("repo") or g.get("github") or "app"
            segs = g.get("segments") or []
            if isinstance(segs, dict):
                segs = [{"id": k, **v} for k, v in segs.items()]
            for s in segs:
                if not isinstance(s, dict):
                    continue
                sid = f"{epic}/{s.get('id') or s.get('name') or 'seg'}"
                raw_st = str(s.get("status") or "init").lower()
                st_map = {
                    "merged": "done", "done": "done", "deployed": "done", "dropped": "done",
                    "building": "build", "in_progress": "build", "pr-open": "ci_wait", "pr-ready": "ship",
                    "blocked": "blocked", "held": "blocked", "pending": "init", "ready": "init",
                }
                st = st_map.get(raw_st, "init")
                conn.execute(
                    "INSERT OR IGNORE INTO segments(id,epic,repo,branch,worktree,pr_number,status,mode,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (sid, epic, str(repo), str(s.get("branch") or ""), s.get("worktree"),
                     s.get("pr") if isinstance(s.get("pr"), int) else None, st, "legacy", t, t),
                )
                counts["segments"] += 1
    return counts
