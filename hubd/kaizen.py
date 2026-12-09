"""Read-only adw-kaizen Phase 1 5-pillar diagnostic digest (E6)."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Any

from . import skills_obs

ADW_DIR = Path(os.environ.get("ADW_HOME") or Path.home() / ".claude/adw")
DIGESTS_DIR = ADW_DIR / "kaizen/digests"


def _parse_ts(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    try:
        return float(val)
    except (TypeError, ValueError):
        pass
    try:
        import datetime as _dt
        return _dt.datetime.fromisoformat(str(val).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _read_jsonl(path: Path, since_ts: float) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows = []
    for ln in path.read_text(errors="ignore").splitlines():
        if not ln.strip():
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        ts = _parse_ts(d.get("at") if d.get("at") is not None else d.get("ts"))
        if ts >= since_ts:
            rows.append(d)
    return rows


def _scan_asks(asks_dir: Path, since_ts: float) -> dict[str, Any]:
    if not asks_dir.is_dir():
        return {"answered": 0, "open": 0, "by_kind": {}, "rec_accepted": 0, "rec_overrides": 0, "rec_accept_pct": None}
    answered = open_cnt = rec_acc = rec_ov = 0
    by_kind: Counter = Counter()
    for p in asks_dir.glob("d-*.json"):
        try:
            st = p.stat()
            if st.st_mtime < since_ts:
                continue
            d = json.loads(p.read_text())
        except Exception:
            continue
        status = d.get("status") or ""
        kind = d.get("kind") or "general"
        if status == "open":
            open_cnt += 1
            by_kind[kind] += 1
            continue
        if status == "answered":
            answered += 1
            by_kind[kind] += 1
            ans = d.get("answer") or {}
            choice = ans.get("choice")
            opts = d.get("options") or []
            rec_key = opts[0].get("key") if opts and isinstance(opts[0], dict) else "a"
            if choice:
                if choice == rec_key:
                    rec_acc += 1
                else:
                    rec_ov += 1
    return {
        "answered": answered,
        "open": open_cnt,
        "by_kind": dict(by_kind.most_common(10)),
        "rec_accepted": rec_acc,
        "rec_overrides": rec_ov,
        "rec_accept_pct": round(rec_acc / (rec_acc + rec_ov) * 100.0, 1) if (rec_acc + rec_ov) else None,
    }


def build_digest(
    conn: sqlite3.Connection,
    days: float = 7.0,
    adw_dir: Path | None = None,
    baseline_path: Path | None = None,
) -> dict[str, Any]:
    now = time.time()
    since = now - days * 86400.0
    base_dir = adw_dir or ADW_DIR
    bpath = baseline_path or (base_dir / "baseline.json")

    # Pillar 1: Escaped defects / overrides / tamper signals
    overrides = [r for r in _read_jsonl(base_dir / "merge-overrides.jsonl", since) if r.get("stage", "merged") == "merged"]
    alerts_row = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_events), 0) AS hits FROM alert_fingerprints WHERE last_seen >= ?",
        (since,),
    ).fetchone()
    vrep = skills_obs.verify_report(conn, days=days)

    # Pillar 2 & 3: Product intent & human interrupts
    asks = _scan_asks(base_dir / "asks", since)
    asks_per_day = round((asks["answered"] + asks["open"]) / max(days, 0.1), 2)

    # Pillar 4: Review & verification efficiency
    ledger = _read_jsonl(base_dir / "review-ledger.jsonl", since)
    runs = [e for e in ledger if e.get("verdict") != "skip"]
    skips = [e for e in ledger if e.get("verdict") == "skip"]
    branches = {f"{e.get('repo', '')}:{e.get('branch', '')}" for e in runs if e.get("branch")}
    runs_per_branch = round(len(runs) / len(branches), 2) if branches else 0.0
    strike_halts = [e for e in runs if e.get("strike_halt")]
    by_who = Counter(e.get("who") or "unknown" for e in runs)

    # High-FP reviewer detection (>30% FP with >=3 graded findings)
    high_fp_reviewers = []
    for rev, stats in (vrep.get("reviewer_precision") or {}).items():
        cnts = stats.get("counts") or {}
        fixed = int(cnts.get("fixed") or 0)
        fp = int(cnts.get("false_positive") or 0)
        if fixed + fp >= 3 and (fp / (fixed + fp)) > 0.30:
            high_fp_reviewers.append({"reviewer": rev, "fp_pct": round(fp / (fixed + fp) * 100.0, 1), "n": fixed + fp})

    # Pillar 5: Cost, skills & papercuts
    trow = conn.execute(
        "SELECT COUNT(*) AS turns, COALESCE(SUM(cost_usd), 0.0) AS spend_usd FROM turn_telemetry WHERE ts >= ?",
        (since,),
    ).fetchone()
    srow = conn.execute(
        "SELECT COUNT(*) AS loads FROM skill_loads WHERE ts >= ?",
        (since,),
    ).fetchone()
    top_papercuts = [
        dict(r) for r in conn.execute(
            "SELECT id, tool_or_skill, occurrences, symptom FROM papercuts WHERE status='open' ORDER BY occurrences DESC LIMIT 5"
        ).fetchall()
    ]

    # Optional before/after comparison vs wave1 baseline
    baseline_delta = None
    if bpath.is_file():
        try:
            b = json.loads(bpath.read_text())
            b_rpb = b.get("runs_per_branch")
            b_spend = b.get("claude_spend_7d_usd")
            baseline_delta = {
                "baseline_file": str(bpath),
                "baseline_runs_per_branch": b_rpb,
                "current_runs_per_branch": runs_per_branch,
                "runs_per_branch_delta": round(runs_per_branch - float(b_rpb), 2) if b_rpb is not None and branches else None,
                "baseline_spend_7d_usd": b_spend,
                "current_spend_usd": round(float(trow["spend_usd"]), 2),
            }
        except Exception:
            baseline_delta = None

    # Ranked read-only proposals (max 2)
    proposals: list[dict[str, Any]] = []
    if branches and runs_per_branch > 2.2:
        proposals.append({
            "priority": 1,
            "plane": "review",
            "title": "Tighten review convergence on high-churn branches",
            "evidence": f"runs/branch is {runs_per_branch} over {len(branches)} branches (target <= 2.0); {len(strike_halts)} strike-halts recorded.",
            "action": "Inspect branches with >3 runs in review-ledger.jsonl and expand E5 reliability-checklist rules or E4 incident cases for recurring fail classes.",
        })
    if vrep["stamps"]["total"] >= 5 and (vrep["stamps"]["evidence_pct"] or 0.0) < 60.0:
        proposals.append({
            "priority": 2,
            "plane": "verification",
            "title": "Raise .adw/evidence.md coverage before review",
            "evidence": f"evidence_pct is {vrep['stamps']['evidence_pct']}% across {vrep['stamps']['total']} stamped pushes.",
            "action": "Verify coder panes invoke validator before review-tier --proof-only so Tier-0 skips activate.",
        })
    if high_fp_reviewers and len(proposals) < 2:
        proposals.append({
            "priority": len(proposals) + 1,
            "plane": "review",
            "title": "Prune high-FP reviewer/checklist rules (>30% FP)",
            "evidence": f"High-FP reviewers detected: {high_fp_reviewers}",
            "action": "Audit false_positive rows in finding_dispositions and tighten/prune noisy checklist items.",
        })
    recurring_pc = [p for p in top_papercuts if int(p.get("occurrences") or 0) >= 3]
    if recurring_pc and len(proposals) < 2:
        p0 = recurring_pc[0]
        proposals.append({
            "priority": len(proposals) + 1,
            "plane": "harness",
            "title": f"Fix recurring fleet papercut ({p0['tool_or_skill']})",
            "evidence": f"{p0['occurrences']}x occurrences: {p0['symptom']}",
            "action": "Convert workaround into a deterministic script/config fix.",
        })

    return {
        "generated_at": int(now),
        "window_days": days,
        "mode": "read_only_phase1",
        "pillars": {
            "1_escaped_defects_and_integrity": {
                "merge_overrides": len(overrides),
                "alert_fingerprints": int(alerts_row["cnt"]),
                "alert_hits": int(alerts_row["hits"]),
                "tamper_flagged_pushes": vrep["stamps"]["tamper_flagged"],
                "top_tamper_signals": vrep["stamps"]["top_tamper_signals"],
            },
            "2_product_intent_and_asks": {
                "asks_answered": asks["answered"],
                "asks_open": asks["open"],
                "rec_accept_pct": asks["rec_accept_pct"],
                "asks_by_kind": asks["by_kind"],
            },
            "3_human_interrupt_load": {
                "asks_per_day": asks_per_day,
                "strike_halts": len(strike_halts),
            },
            "4_review_and_verification_efficiency": {
                "review_runs": len(runs),
                "review_skips": len(skips),
                "branches": len(branches),
                "runs_per_branch": runs_per_branch,
                "runs_by_reviewer": dict(by_who),
                "stamps": vrep["stamps"],
                "reviewer_precision": vrep["reviewer_precision"],
                "high_fp_reviewers": high_fp_reviewers,
            },
            "5_throughput_cost_and_hygiene": {
                "turns": int(trow["turns"]),
                "spend_usd": round(float(trow["spend_usd"]), 2),
                "spend_per_day_usd": round(float(trow["spend_usd"]) / max(days, 0.1), 2),
                "skill_loads": int(srow["loads"]),
                "top_papercuts": top_papercuts,
            },
        },
        "baseline_delta": baseline_delta,
        "proposals": proposals[:2],
    }


def format_markdown(d: dict[str, Any]) -> str:
    p = d["pillars"]
    p1, p2, p3, p4, p5 = (
        p["1_escaped_defects_and_integrity"],
        p["2_product_intent_and_asks"],
        p["3_human_interrupt_load"],
        p["4_review_and_verification_efficiency"],
        p["5_throughput_cost_and_hygiene"],
    )
    lines = [
        f"# ADW Kaizen Diagnostic Digest ({d['window_days']:g}d — Read-Only Phase 1)",
        "",
        "| Pillar | Key Measured Signals |",
        "|---|---|",
        f"| 1. Escaped Defects & Integrity | overrides={p1['merge_overrides']}, alert_fps={p1['alert_fingerprints']} ({p1['alert_hits']} hits), tamper_flagged={p1['tamper_flagged_pushes']} |",
        f"| 2. Product Intent & Asks | answered={p2['asks_answered']}, open={p2['asks_open']}, rec_accept={p2['rec_accept_pct']}% |",
        f"| 3. Human Interrupts | asks/day={p3['asks_per_day']}, strike_halts={p3['strike_halts']} |",
        f"| 4. Review & Verification | runs/br={p4['runs_per_branch']} ({p4['review_runs']} runs / {p4['branches']} br, {p4['review_skips']} skips), stamps={p4['stamps']['total']} (ev={p4['stamps']['evidence_pct']}%, auto_fd={p4['stamps']['auto_fix_delta_used']}) |",
        f"| 5. Cost & Hygiene | ${p5['spend_usd']:.2f} (${p5['spend_per_day_usd']:.2f}/d), turns={p5['turns']}, skill_loads={p5['skill_loads']} |",
    ]
    bd = d.get("baseline_delta")
    if bd:
        lines.extend([
            "",
            f"**Baseline Delta:** runs/br `{bd.get('baseline_runs_per_branch')} -> {bd.get('current_runs_per_branch')}` (`{bd.get('runs_per_branch_delta')}`); spend `${bd.get('baseline_spend_7d_usd')} -> ${bd.get('current_spend_usd')}`",
        ])
    props = d.get("proposals") or []
    lines.append("")
    lines.append("## Ranked Read-Only Proposals (max 2)")
    if not props:
        lines.append("- None — all tracked guardrails are within target or still collecting baseline samples.")
    else:
        for pr in props:
            lines.append(f"- **P{pr['priority']} [{pr['plane']}] {pr['title']}** — {pr['evidence']} -> *{pr['action']}*")
    return "\n".join(lines) + "\n"


def save_digest(digest: dict[str, Any], out_dir: Path | None = None) -> dict[str, str]:
    od = out_dir or DIGESTS_DIR
    od.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S", time.gmtime(digest["generated_at"]))
    jp = od / f"digest-{ts}.json"
    mp = od / f"digest-{ts}.md"
    jp.write_text(json.dumps(digest, indent=2) + "\n")
    mp.write_text(format_markdown(digest))
    return {"json": str(jp), "md": str(mp)}
