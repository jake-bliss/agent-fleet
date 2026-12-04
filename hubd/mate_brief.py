"""Compact (~2 KB) First Mate live state briefing from hub SQLite so First Mate can compact cleanly."""
import time
from . import db


def set_memory(conn, key: str, category: str, value: str, ttl_hours: float | None = None) -> dict:
    t = db.now()
    exp = t + ttl_hours * 3600 if ttl_hours else None
    conn.execute(
        "INSERT OR REPLACE INTO mate_memory(key,category,value,expires_at,updated_at) VALUES (?,?,?,?,?)",
        (key, category, value, exp, t),
    )
    return {"key": key, "category": category, "value": value, "expires_at": exp, "updated_at": t}


def render_brief(conn, max_bytes: int = 2400) -> str:
    t = db.now()
    lines = [f"# First Mate Live Brief (adw-hubd, {time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(t))})"]

    # 1. Standing rules & active holds
    mems = conn.execute(
        "SELECT key, category, value FROM mate_memory WHERE expires_at IS NULL OR expires_at > ? "
        "ORDER BY CASE category WHEN 'hold' THEN 1 WHEN 'standing_rule' THEN 2 WHEN 'escalation' THEN 3 ELSE 4 END, updated_at DESC LIMIT 12",
        (t,),
    ).fetchall()
    if mems:
        lines.append("\n## Standing Rules & Holds")
        for m in mems:
            lines.append(f"- [{m['category']}] {m['key']}: {m['value'][:140]}")

    # 2. Open / escalated items awaiting operator or First Mate
    opens = conn.execute(
        "SELECT id, kind, ask_class, epic, title FROM work_items WHERE status IN ('open','escalated') "
        "ORDER BY created_at DESC LIMIT 10"
    ).fetchall()
    lines.append(f"\n## Open Queue ({len(opens)} shown)")
    for o in opens:
        lines.append(f"- {o['id']} [{o['ask_class'] or o['kind']}] ({o['epic'] or '-'}) {o['title'][:85]}")

    # 3. Auto-cleared by codified Second Mate in last 24h
    auto24 = conn.execute(
        "SELECT answered_by, COUNT(*) AS n FROM work_items WHERE status='auto_approved' AND updated_at > ? GROUP BY answered_by",
        (t - 86400,),
    ).fetchall()
    if auto24:
        summary = ", ".join(f"{r['answered_by']}={r['n']}" for r in auto24)
        lines.append(f"\n## Codified 2nd-Mate Auto-Cleared (24h): {summary}")

    # 4. Active segments & pilot summary
    segs = conn.execute(
        "SELECT mode, status, COUNT(*) AS n FROM segments WHERE status != 'done' GROUP BY mode, status ORDER BY mode, status"
    ).fetchall()
    if segs:
        s_txt = ", ".join(f"{r['mode']}:{r['status']}={r['n']}" for r in segs)
        lines.append(f"\n## Active Segments: {s_txt}")

    # 5. Top alert fingerprints (suppressed vs watch)
    af = conn.execute(
        "SELECT disposition, COUNT(*) AS fps, COALESCE(SUM(total_events),0) AS evs FROM alert_fingerprints GROUP BY disposition"
    ).fetchall()
    if af:
        a_txt = ", ".join(f"{r['disposition']}={r['fps']}fps/{r['evs']}ev" for r in af)
        lines.append(f"\n## Alerts: {a_txt}")

    text = "\n".join(lines) + "\n"
    if len(text.encode()) > max_bytes:
        text = text[: max_bytes - 24] + "\n... (truncated)\n"
    return text
