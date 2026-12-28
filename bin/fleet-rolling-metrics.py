#!/usr/bin/env python3
"""Read-only rolling 24h & 7d fleet KPI metrics for Fleet Stats dashboard and live scorecard."""
import json
import os
import re
import statistics
import subprocess
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(os.environ.get("ADW_HOME") or Path.home() / ".claude/adw")
REPO = os.environ.get("ADW_CORE_REPO", "owner/repo")
PR_AUTHOR = os.environ.get("ADW_PR_AUTHOR", "")
PR_CACHE = ROOT / "state/fleet-pr-cache.json"
PR_CACHE_TTL = 300
PR_RE = re.compile(r"#(\d{1,6})\b")


def load_aggression():
    out = {}
    ep_dir = ROOT / "epics"
    if not ep_dir.exists():
        return out
    for g in ep_dir.glob("*/graph.json"):
        try:
            lvl = str(json.loads(g.read_text()).get("aggression") or "").strip().lower()
            if lvl in ("low", "moderate", "high"):
                out[g.parent.name] = lvl
        except (OSError, ValueError):
            continue
    return out


def load_merged_prs(now):
    if PR_CACHE.exists():
        try:
            cached = json.loads(PR_CACHE.read_text())
            if now - (cached.get("at") or 0) < PR_CACHE_TTL:
                return cached
        except (OSError, ValueError):
            pass
    since = (datetime.fromtimestamp(now, timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
    search_q = f"merged:>={since}" + (f" author:{PR_AUTHOR}" if PR_AUTHOR else "")
    try:
        r = subprocess.run(
            ["gh", "pr", "list", "-R", REPO, "--state", "merged", "--search", search_q, "--limit", "250", "--json", "number,mergedAt"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        prs = json.loads(r.stdout) if r.returncode == 0 else []
    except (OSError, ValueError, subprocess.SubprocessError):
        prs = []
    if not prs and PR_CACHE.exists():
        try:
            return json.loads(PR_CACHE.read_text())
        except (OSError, ValueError):
            pass
    c24 = now - 86400
    c7d = now - 7 * 86400
    n24 = 0
    n7d = 0
    by_day = Counter()
    for pr in prs:
        m_at = pr.get("mergedAt") or ""
        try:
            ts = datetime.fromisoformat(m_at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        if ts >= c7d:
            n7d += 1
            by_day[m_at[:10]] += 1
        if ts >= c24:
            n24 += 1
    days = []
    for i in range(6, -1, -1):
        dstr = (datetime.fromtimestamp(now, timezone.utc) - timedelta(days=i)).strftime("%Y-%m-%d")
        days.append({"day": dstr[5:], "n": by_day.get(dstr, 0)})
    res = {"at": int(now), "n24": n24, "n7d": n7d, "days": days}
    try:
        PR_CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PR_CACHE.with_suffix(".tmp")
        tmp.write_text(json.dumps(res))
        tmp.replace(PR_CACHE)
    except OSError:
        pass
    return res


def load_efficiency():
    p = ROOT / "efficiency/history.jsonl"
    rows = []
    if p.exists():
        for ln in p.read_text().splitlines()[-14:]:
            try:
                rows.append(json.loads(ln))
            except ValueError:
                continue
    if not rows:
        return None
    last = rows[-1]
    recent = rows[-7:]
    tot_cost = sum(float(r.get("cost") or 0) for r in recent)
    tot_prs = sum(int(r.get("prs_merged") or 0) for r in recent)
    return {
        "latest_day": (last.get("start") or "")[:10],
        "latest_cost_per_pr": round(float(last.get("cost_per_pr") or 0), 2),
        "avg_cost_per_pr": round(tot_cost / tot_prs, 2) if tot_prs else 0.0,
        "avg_cost_per_day": round(tot_cost / len(recent), 1),
        "reread_pct": round(100.0 * float(last.get("reread_share") or 0), 1),
        "auto_ask_pct": round(100.0 * float(last.get("asks_auto_share") or 0), 1),
        "days_sampled": len(recent),
    }


def load_queue_health():
    reqs = {}
    rp = ROOT / "state/requests.json"
    if rp.exists():
        try:
            items = json.loads(rp.read_text()).get("items") or []
            reqs = dict(Counter(r.get("status") for r in items if r.get("status") not in ("told", "dropped")))
        except (OSError, ValueError):
            pass
    owners = {}
    op = ROOT / "state/owners.json"
    if op.exists():
        try:
            db = json.loads(op.read_text())
            owners = dict(
                Counter(r.get("stage") for r in db.values() if r.get("mode") == "owner" and r.get("stage") not in ("reported", "cancelled"))
            )
        except (OSError, ValueError):
            pass
    return {"requests": reqs, "owners": owners}


def window_metrics(now, hours, aggr, prs_merged):
    cutoff = now - hours * 3600

    rb_dir = ROOT / "review-budget"
    if not rb_dir.exists():
        rb_dir = ROOT / "state/review-budget"
    launches = 0
    kinds = Counter()
    results = Counter()
    models = Counter()
    branches = set()
    tokens = 0
    if rb_dir.exists():
        for f in rb_dir.glob("*.jsonl"):
            try:
                lines = f.read_text().splitlines()
            except OSError:
                continue
            for ln in lines:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if (r.get("at") or 0) < cutoff:
                    continue
                ev = r.get("event")
                if ev == "launch":
                    launches += 1
                    kinds[r.get("kind") or "other"] += 1
                    models[r.get("model") or "other"] += 1
                    branches.add(f.stem)
                elif ev == "finish":
                    results[r.get("result") or "other"] += 1
                    tokens += int(r.get("tokens") or 0)

    asks_dir = ROOT / "asks"
    total_asks = 0
    ship_asks = 0
    active_blockers = 0
    ship_by_pr = Counter()
    by_aggr = defaultdict(lambda: {"asks": 0, "ship": 0, "open": 0})
    if asks_dir.exists():
        for p in asks_dir.glob("d-*.json"):
            try:
                d = json.loads(p.read_text())
            except (OSError, ValueError):
                continue
            if d.get("class") == "blocker" and d.get("status") == "open":
                active_blockers += 1
            if (d.get("created") or 0) < cutoff:
                continue
            total_asks += 1
            cls = d.get("class") or "other"
            title = d.get("title") or ""
            is_ship = cls == "merge" or title.lower().startswith("ship ")
            if is_ship:
                ship_asks += 1
                num = (d.get("target") or {}).get("number")
                if not num:
                    m = PR_RE.search(title)
                    num = int(m.group(1)) if m else None
                if num:
                    ship_by_pr[str(num)] += 1
            ep = d.get("epic") or ""
            lvl = aggr.get(ep, "unset") if ep else "unset"
            by_aggr[lvl]["asks"] += 1
            if is_ship:
                by_aggr[lvl]["ship"] += 1
            if d.get("status") == "open":
                by_aggr[lvl]["open"] += 1

    repeat_prs = sum(1 for c in ship_by_pr.values() if c >= 2)
    extra_repeat_asks = sum(c - 1 for c in ship_by_pr.values() if c >= 2)
    done_runs = results["pass"] + results["fail"]
    return {
        "hours": hours,
        "prs_merged": prs_merged,
        "launches": launches,
        "branches": len(branches),
        "launches_per_pr": round(launches / prs_merged, 2) if prs_merged else 0.0,
        "launches_per_branch": round(launches / len(branches), 2) if branches else 0.0,
        "exceptions": kinds["exception"],
        "exception_pct": round(100.0 * kinds["exception"] / launches, 1) if launches else 0.0,
        "fail_pct": round(100.0 * results["fail"] / done_runs, 1) if done_runs else 0.0,
        "models": dict(models),
        "tokens": tokens,
        "tokens_per_pr": int(tokens / prs_merged) if prs_merged else 0,
        "asks": total_asks,
        "ship_asks": ship_asks,
        "ship_pct": round(100.0 * ship_asks / total_asks, 1) if total_asks else 0.0,
        "unique_ship_prs": len(ship_by_pr),
        "repeat_ship_prs": repeat_prs,
        "repeat_ship_extra": extra_repeat_asks,
        "active_blockers": active_blockers,
        "by_aggression": {k: by_aggr[k] for k in ("low", "moderate", "high", "unset") if k in by_aggr},
    }


def load_task_stats(now):
    rp = ROOT / "state/requests.json"
    if not rp.is_file():
        return None
    try:
        items = json.loads(rp.read_text()).get("items", [])
    except Exception:
        return None

    def _is_epic_linked(r):
        if r.get("epic"):
            return True
        t = (r.get("title") or "").lower()
        return (" for epic " in t) or ("take over epic-" in t)

    def _due_ts(r):
        d = r.get("due")
        if not d:
            return None
        if isinstance(d, (int, float)):
            return float(d)
        try:
            s = str(d).strip()
            if len(s) == 10:
                return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() + 86400
            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except Exception:
            return None

    ne = [r for r in items if not _is_epic_linked(r)]
    active = [r for r in ne if r.get("status") in ("doing", "waiting", "new")]
    stuck = []
    waiting_parked = 0
    active_ages = []
    for r in active:
        st = r.get("status")
        age = max(0.0, now - (r.get("created") or now))
        idle = max(0.0, now - (r.get("updated") or r.get("created") or now))
        active_ages.append(age)
        if st == "waiting":
            due = _due_ts(r)
            if due is not None and due > now:
                waiting_parked += 1
                continue
            if due is not None and due <= now:
                stuck.append(r.get("id"))
            elif idle > 7 * 86400:
                stuck.append(r.get("id"))
            else:
                waiting_parked += 1
        elif (not r.get("owner") and age > 6 * 3600) or idle > 12 * 3600:
            stuck.append(r.get("id"))
    comp_30d = [
        r
        for r in ne
        if r.get("status") in ("done", "told")
        and r.get("created")
        and r.get("updated")
        and (r["updated"] - r["created"]) >= 120
        and (now - r["updated"]) <= 30 * 86400
    ]
    comp_7d = [
        r for r in ne if r.get("status") in ("done", "told") and r.get("updated") and (now - r["updated"]) <= 7 * 86400
    ]
    durs = sorted(r["updated"] - r["created"] for r in comp_30d)
    med_h = round(statistics.median(durs) / 3600.0, 1) if durs else None
    p75_h = round(durs[int(len(durs) * 0.75)] / 3600.0, 1) if durs else None
    med_age_h = round(statistics.median(active_ages) / 3600.0, 1) if active_ages else 0.0
    return {
        "active_standalone": len(active),
        "stuck_standalone": len(stuck),
        "waiting_standalone": waiting_parked,
        "completed_7d": len(comp_7d),
        "completed_30d_real": len(comp_30d),
        "median_cycle_h": med_h,
        "p75_cycle_h": p75_h,
        "median_active_age_h": med_age_h,
    }


def main():
    now = time.time()
    aggr = load_aggression()
    prs = load_merged_prs(now)
    out = {
        "at": int(now),
        "prs_daily": prs.get("days") or [],
        "w24h": window_metrics(now, 24, aggr, prs.get("n24") or 0),
        "w7d": window_metrics(now, 168, aggr, prs.get("n7d") or 0),
        "efficiency": load_efficiency(),
        "queue": load_queue_health(),
        "tasks": load_task_stats(now),
        "epic_aggression_counts": dict(Counter(aggr.values())),
    }
    print(json.dumps(out))


if __name__ == "__main__":
    main()
