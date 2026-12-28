"""Single-writer HTTP daemon (adw-hubd) over local hub SQLite WAL with cryptographic trust boundary."""
import argparse, json, os, secrets, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from . import crypto, db, kaizen, mate_brief, reaper, second_mate, skills_obs

STARTED_AT = time.time()


class HubState:
    def __init__(self, db_path=None, ts_user=None, ts_host=None, human_key=None, hub_key_bytes=None):
        self.db_path = db_path
        self.conn = db.connect(db_path)
        self.lock = threading.RLock()
        self.ts_user = ts_user
        self.ts_host = ts_host
        self.human_key = human_key
        self.hub_key_bytes = hub_key_bytes


def make_handler(state: HubState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def send_json(self, code: int, obj: dict | list):
            raw = (json.dumps(obj, indent=2) + "\n").encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def send_text(self, code: int, txt: str):
            raw = txt.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def read_json(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(n, 2_000_000)) if n > 0 else b"{}"
            try:
                d = json.loads(raw.decode() or "{}")
                return d if isinstance(d, dict) else {}
            except ValueError:
                return {}

        def do_GET(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            with state.lock:
                c = state.conn
                if u.path == "/health":
                    counts = {
                        t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                        for t in ("work_items", "segments", "review_receipts", "alert_fingerprints", "mate_memory", "pilot_metrics", "reaped_sessions", "turn_telemetry", "skill_loads", "papercuts", "verification_stamps", "finding_dispositions")
                    }
                    jm = c.execute("PRAGMA journal_mode").fetchone()[0]
                    return self.send_json(200, {"ok": True, "journal_mode": jm, "uptime_s": round(time.time() - STARTED_AT, 1), "counts": counts})

                if u.path == "/api/brief":
                    txt = mate_brief.render_brief(c)
                    if qs.get("format", [""])[0] == "json":
                        return self.send_json(200, {"brief": txt, "bytes": len(txt.encode())})
                    return self.send_text(200, txt)

                if u.path == "/api/work":
                    status = qs.get("status", [None])[0]
                    if status:
                        rows = c.execute("SELECT * FROM work_items WHERE status=? ORDER BY updated_at DESC LIMIT 200", (status,)).fetchall()
                    else:
                        rows = c.execute("SELECT * FROM work_items ORDER BY updated_at DESC LIMIT 200").fetchall()
                    return self.send_json(200, [dict(r) for r in rows])

                if u.path == "/api/receipts":
                    repo = qs.get("repo", [""])[0]
                    sha = qs.get("sha", [""])[0]
                    pid = qs.get("patch_id", [""])[0]
                    if repo and sha:
                        rows = c.execute(
                            "SELECT * FROM review_receipts WHERE repo=? AND (sha=? OR (patch_id!='' AND patch_id=?)) ORDER BY id DESC",
                            (repo, sha, pid),
                        ).fetchall()
                    else:
                        rows = c.execute("SELECT * FROM review_receipts ORDER BY id DESC LIMIT 100").fetchall()
                    out = []
                    for r in rows:
                        d = dict(r)
                        d["hmac_valid"] = crypto.verify_receipt(d, d.get("hmac_sig", ""), key=state.hub_key_bytes)
                        out.append(d)
                    return self.send_json(200, out)

                if u.path == "/api/segments":
                    rows = c.execute("SELECT * FROM segments ORDER BY updated_at DESC LIMIT 200").fetchall()
                    return self.send_json(200, [dict(r) for r in rows])

                if u.path == "/api/memory":
                    rows = c.execute("SELECT * FROM mate_memory ORDER BY updated_at DESC").fetchall()
                    return self.send_json(200, [dict(r) for r in rows])

                if u.path == "/api/reaped":
                    rows = c.execute("SELECT * FROM reaped_sessions ORDER BY reaped_at DESC LIMIT 100").fetchall()
                    return self.send_json(200, [dict(r) for r in rows])

                if u.path == "/api/telemetry/summary":
                    days = float(qs.get("days", ["7"])[0])
                    since = time.time() - days * 86400.0
                    by_model = [dict(r) for r in c.execute(
                        "SELECT model, COUNT(*) AS turns, ROUND(SUM(cost_usd),2) AS cost_usd, "
                        "SUM(cache_read_tok) AS cache_read_tok FROM turn_telemetry WHERE ts>=? GROUP BY model ORDER BY cost_usd DESC",
                        (since,),
                    ).fetchall()]
                    by_host = [dict(r) for r in c.execute(
                        "SELECT host, COUNT(*) AS turns, ROUND(SUM(cost_usd),2) AS cost_usd "
                        "FROM turn_telemetry WHERE ts>=? GROUP BY host ORDER BY cost_usd DESC",
                        (since,),
                    ).fetchall()]
                    tot = c.execute("SELECT COUNT(*), ROUND(COALESCE(SUM(cost_usd),0),2) FROM turn_telemetry WHERE ts>=?", (since,)).fetchone()
                    return self.send_json(200, {"days": days, "turns": tot[0], "cost_usd": tot[1], "by_model": by_model, "by_host": by_host})

                if u.path == "/api/pilot/report":
                    rows = c.execute(
                        "SELECT mode, COUNT(DISTINCT segment_id) AS segs, COUNT(*) AS stages, "
                        "ROUND(SUM(wall_s),1) AS total_wall_s, ROUND(SUM(cost_usd),4) AS total_cost_usd, "
                        "ROUND(MAX(peak_rss_mb),1) AS max_peak_rss_mb, "
                        "ROUND(AVG(peak_rss_mb),1) AS avg_peak_rss_mb "
                        "FROM pilot_metrics GROUP BY mode"
                    ).fetchall()
                    return self.send_json(200, {"by_mode": [dict(r) for r in rows]})

                if u.path == "/api/skills/report":
                    days = float(qs.get("days", ["7"])[0])
                    return self.send_json(200, skills_obs.skill_report(c, days=days))

                if u.path == "/api/skills/lint":
                    check_hosts = qs.get("hosts", ["1"])[0] not in ("0", "false", "no")
                    hosts = skills_obs.DEFAULT_LINT_HOSTS if check_hosts else None
                    return self.send_json(200, skills_obs.skill_lint(hosts=hosts))

                if u.path == "/api/verify/report":
                    days = float(qs.get("days", ["7"])[0])
                    return self.send_json(200, skills_obs.verify_report(c, days=days))

                if u.path == "/api/kaizen/digest":
                    days = float(qs.get("days", ["7"])[0])
                    return self.send_json(200, kaizen.build_digest(c, days=days))

                if u.path == "/api/mcp/audit":
                    days = float(qs.get("days", ["7"])[0])
                    return self.send_json(200, skills_obs.mcp_bloat_audit(days=days))

                if u.path == "/api/papercuts":
                    if qs.get("summary", ["0"])[0] in ("1", "true", "yes"):
                        days = float(qs.get("days", ["30"])[0])
                        return self.send_json(200, skills_obs.papercut_summary(c, days=days))
                    q = qs.get("q", [""])[0]
                    st = qs.get("status", ["open"])[0]
                    lim = int(qs.get("limit", ["30"])[0])
                    return self.send_json(200, {"papercuts": skills_obs.papercut_search(c, query=q, status=st, limit=lim)})

            return self.send_json(404, {"error": "not found"})

        def do_POST(self):
            u = urlparse(self.path)
            body = self.read_json()
            t = db.now()
            with state.lock:
                c = state.conn

                if u.path == "/api/work":
                    wid = body.get("id") or f"w-{secrets.token_hex(3)}"
                    kind = body.get("kind") or "decision"
                    item = {
                        "id": wid, "kind": kind, "ask_class": body.get("ask_class"),
                        "epic": body.get("epic"), "title": body.get("title") or "(untitled)",
                        "body": body.get("body") or "", "recommend": body.get("recommend"),
                    }
                    routed = second_mate.route_ask(c, item) if kind == "decision" else {"decision": "open", "choice": None, "by": None, "reason": kind}
                    status = routed["decision"]
                    c.execute(
                        "INSERT INTO work_items(id,kind,status,ask_class,epic,title,body,recommend,choice,"
                        "answered_by,note,meta_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (wid, kind, status, item["ask_class"], item["epic"], item["title"], item["body"],
                         item["recommend"], routed["choice"], routed["by"], routed["reason"],
                         json.dumps(body.get("meta") or {}), t, t),
                    )
                    return self.send_json(201, {"id": wid, "status": status, "routing": routed})

                if u.path.startswith("/api/work/") and u.path.endswith("/answer"):
                    wid = u.path.split("/")[3]
                    row = c.execute("SELECT * FROM work_items WHERE id=?", (wid,)).fetchone()
                    if not row:
                        return self.send_json(404, {"error": f"unknown work item {wid}"})
                    by = (body.get("by") or "human").strip()
                    choice = str(body.get("choice") or "").strip()
                    note = str(body.get("note") or "").strip()
                    if not choice:
                        return self.send_json(400, {"error": "choice is required"})
                    proof = "agent"
                    if by in ("human", "relay:human"):
                        ok, proof = crypto.verify_human_approval(
                            dict(self.headers), wid, choice, note,
                            expected_ts_user=state.ts_user, expected_ts_host=state.ts_host,
                            human_key=state.human_key,
                        )
                        if not ok:
                            return self.send_json(403, {"error": proof})
                    c.execute(
                        "UPDATE work_items SET status='answered', choice=?, answered_by=?, trust_proof=?, note=?, updated_at=? WHERE id=?",
                        (choice, by, proof, note, t, wid),
                    )
                    return self.send_json(200, {"id": wid, "status": "answered", "by": by, "trust_proof": proof})

                if u.path == "/api/alerts/ingest":
                    raw = body.get("raw") or body.get("message") or ""
                    if not raw:
                        return self.send_json(400, {"error": "raw alert text required"})
                    res = second_mate.ingest_alert(
                        c, raw, count=int(body.get("count") or 1),
                        source=body.get("source") or "logwatch", service=body.get("service") or "",
                    )
                    return self.send_json(200, res)

                if u.path == "/api/receipts":
                    # Only runners holding the hub HMAC proof (or hub-internal callers) may mint verified receipts
                    sig_hdr = (self.headers.get("X-ADW-Hub-Sig") or "").strip()
                    payload = {
                        "repo": body.get("repo") or "", "branch": body.get("branch") or "",
                        "sha": body.get("sha") or "", "patch_id": body.get("patch_id") or "",
                        "reviewer": body.get("reviewer") or "", "verdict": body.get("verdict") or "",
                        "run_id": body.get("run_id") or "",
                    }
                    if not (payload["repo"] and payload["sha"] and payload["reviewer"] in ("codex", "neon", "claude")
                            and payload["verdict"] in ("pass", "fail", "skip")):
                        return self.send_json(400, {"error": "invalid receipt fields"})
                    if not crypto.verify_receipt(payload, sig_hdr, key=state.hub_key_bytes):
                        return self.send_json(403, {"error": "forbidden: invalid or missing X-ADW-Hub-Sig; runners must sign receipts"})
                    c.execute(
                        "INSERT INTO review_receipts(repo,branch,sha,patch_id,reviewer,verdict,tier,found,sev,wall_s,"
                        "run_id,report_path,verified,hmac_sig,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
                        (payload["repo"], payload["branch"], payload["sha"], payload["patch_id"], payload["reviewer"],
                         payload["verdict"], body.get("tier") or "", int(body.get("found") or 0),
                         body.get("sev") or "none", float(body.get("wall_s") or 0), payload["run_id"],
                         body.get("report_path") or "", sig_hdr, t),
                    )
                    return self.send_json(201, {"ok": True, "verified": True, "hmac_sig": sig_hdr[:16]})

                if u.path == "/api/segments":
                    sid = body.get("id")
                    if not sid or not body.get("epic") or not body.get("repo") or not body.get("branch"):
                        return self.send_json(400, {"error": "id, epic, repo, branch required"})
                    c.execute(
                        "INSERT OR REPLACE INTO segments(id,epic,repo,branch,worktree,head_sha,tier,status,mode,"
                        "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (sid, body["epic"], body["repo"], body["branch"], body.get("worktree"),
                         body.get("head_sha"), body.get("tier") or "med", body.get("status") or "init",
                         body.get("mode") or "ephemeral", t, t),
                    )
                    return self.send_json(201, {"id": sid, "status": body.get("status") or "init"})

                if u.path.startswith("/api/segments/") and u.path.endswith("/transition"):
                    sid = "/".join(u.path.split("/")[3:-1])
                    row = c.execute("SELECT * FROM segments WHERE id=?", (sid,)).fetchone()
                    if not row:
                        return self.send_json(404, {"error": f"unknown segment {sid}"})
                    new_st = body.get("status")
                    if new_st not in ("init", "build", "codex_review", "second_review", "fix", "push", "ci_wait", "ship", "done", "blocked"):
                        return self.send_json(400, {"error": f"invalid status {new_st}"})
                    c.execute(
                        "UPDATE segments SET status=?, head_sha=COALESCE(?,head_sha), session_id=COALESCE(?,session_id), "
                        "pr_number=COALESCE(?,pr_number), rounds=rounds+?, wall_s=wall_s+?, cost_usd=cost_usd+?, "
                        "peak_rss_mb=MAX(peak_rss_mb, ?), handoff_json=?, updated_at=? WHERE id=?",
                        (new_st, body.get("head_sha"), body.get("session_id"), body.get("pr_number"),
                         int(body.get("add_round") or 0), float(body.get("add_wall_s") or 0),
                         float(body.get("add_cost_usd") or 0), float(body.get("peak_rss_mb") or 0),
                         json.dumps(body.get("handoff") or json.loads(row["handoff_json"] or "{}")), t, sid),
                    )
                    if body.get("stage"):
                        db.log_pilot_stage(
                            c, sid, row["mode"], body["stage"], model=body.get("model") or "",
                            wall_s=float(body.get("add_wall_s") or 0), cost_usd=float(body.get("add_cost_usd") or 0),
                            peak_rss_mb=float(body.get("peak_rss_mb") or 0), exit_code=int(body.get("exit_code") or 0),
                        )
                    return self.send_json(200, {"id": sid, "status": new_st})

                if u.path == "/api/memory":
                    key = body.get("key")
                    cat = body.get("category") or "context"
                    val = body.get("value")
                    if not key or val is None:
                        return self.send_json(400, {"error": "key and value required"})
                    rec = mate_brief.set_memory(c, key, cat, str(val), ttl_hours=body.get("ttl_hours"))
                    return self.send_json(200, rec)

                if u.path == "/api/reap":
                    res = reaper.reap_idle(
                        c, idle_hours=float(body.get("idle_hours") or 4.0),
                        apply=bool(body.get("apply")), include_leads=bool(body.get("include_leads")),
                    )
                    return self.send_json(200, res)

                if u.path == "/api/telemetry/turns":
                    turns = body.get("turns") or []
                    ins = 0
                    for r in turns:
                        cur = c.execute(
                            "INSERT OR IGNORE INTO turn_telemetry(msg_id,host,session_id,role,model,input_tok,"
                            "cache_read_tok,cache_write_tok,output_tok,cost_usd,ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (r["msg_id"], r["host"], r["session_id"], r["role"], r["model"],
                             int(r.get("input_tok") or 0), int(r.get("cache_read_tok") or 0),
                             int(r.get("cache_write_tok") or 0), int(r.get("output_tok") or 0),
                             float(r.get("cost_usd") or 0), float(r.get("ts") or t)),
                        )
                        ins += cur.rowcount
                    return self.send_json(200, {"received": len(turns), "inserted": ins})

                if u.path == "/api/telemetry/skill-loads":
                    items = body.get("skill_loads") or []
                    up = skills_obs.record_skill_loads(c, items)
                    return self.send_json(200, {"received": len(items), "upserted": up})

                if u.path == "/api/verify/stamp":
                    if not body.get("repo") or not body.get("sha"):
                        return self.send_json(400, {"error": "repo and sha required"})
                    return self.send_json(201, skills_obs.record_verification_stamp(c, body))

                if u.path == "/api/verify/disposition":
                    if not body.get("repo") or not body.get("reviewer") or not body.get("disposition"):
                        return self.send_json(400, {"error": "repo, reviewer, disposition required"})
                    try:
                        return self.send_json(201, skills_obs.record_finding_disposition(c, body))
                    except ValueError as e:
                        return self.send_json(400, {"error": str(e)})

                if u.path == "/api/papercuts":
                    tool = (body.get("tool_or_skill") or "").strip()
                    sym = (body.get("symptom") or "").strip()
                    if not tool or not sym:
                        return self.send_json(400, {"error": "tool_or_skill and symptom required"})
                    res = skills_obs.papercut_log(
                        c, tool, sym,
                        workaround=body.get("workaround") or "",
                        host=body.get("host") or "",
                        agent=body.get("agent") or "",
                    )
                    return self.send_json(201, res)

                if u.path == "/api/shadow-sync":
                    counts = second_mate.import_live_snapshot(c)
                    return self.send_json(200, {"synced": counts})

            return self.send_json(404, {"error": "not found"})

    return Handler


def run_server(host: str = "127.0.0.1", port: int = 4519, db_path: str | None = None):
    state = HubState(db_path=db_path)
    srv = ThreadingHTTPServer((host, port), make_handler(state))
    print(f"adw-hubd listening on http://{host}:{port} (db={db_path or db.DEFAULT_DB_PATH})", flush=True)
    srv.serve_forever()


def main():
    ap = argparse.ArgumentParser(description="adw-hubd single-writer local SQLite daemon")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("ADW_HUBD_PORT", "4519")))
    ap.add_argument("--db", default=None)
    a = ap.parse_args()
    run_server(a.host, a.port, a.db)


if __name__ == "__main__":
    main()
