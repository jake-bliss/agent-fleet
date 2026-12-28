#!/usr/bin/env python3
"""the owner's request queue: ad-hoc asks from coworkers, clients, and direct owner directives, tracked until closed.
Usage: req add "<what>" --who <person> [--client C] [-p P0-P3] [--due YYYY-MM-DD] [--link URL] [--owner t7|epic] [--epic E] [--segment S] [--coalesce] [--json]
       req ls [--all] [--json]       open requests, priority then due then age
       req show <id>
       req set <id> [--title|--who|--client|-p|--due|--link|--owner|--epic|--segment ...]   ("" or --due none clears)
       req note <id> "<text>"
       req doing|wait|done|told|drop <id> ["<note>"]
       req merge <keep-id> <dup-id> ["<note>"]
       req sync-epics [--json]
       req screen --mate add|note|skip [--filed r-<n>] --where "<source>" [--link URL] "<message>"   (shadow Jev screen)
       req screen-report [--days N]
       req alert "<signature>" --count N ...  |  req alert-report  |  req sig ls|add   (watcher gate; see alert_gate.py)
A request stays open until `told` (the asker heard back) or `drop`; `done` means the work is done
and the owner or a tab still owes the asker (or the owner himself) a reply."""
import argparse
import fcntl
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path

STATUSES = ("new", "doing", "waiting", "done", "told", "dropped")
CLOSED = ("told", "dropped")
PRIORITIES = ("P0", "P1", "P2", "P3")
SLACK = os.environ.get("ADW_SLACK_URL", "https://slack.example.com/archives")
SLACK_REF = re.compile(r"slack:(?P<ch>[A-Z0-9]+)/(?P<ts>\d+)\.(?P<frac>\d+)")
STALE_HOURS = {"P0": 4, "P1": 24, "P2": 72, "P3": None}
WAIT_STALE_HOURS = {"P0": 2, "P1": 6, "P2": 12, "P3": 24}
OWNER_NEW_STALE_SEC = 15 * 60
OWNER_DOING_STALE_SEC = 45 * 60
ACTIVE_EPIC_SEG_STATES = ("building", "pr-open", "pr-ready")
DONE_EPIC_SEG_STATES = ("merged", "done")
ALERT_EPIC_SEG_STATES = ("blocked", "parked", "dropped")
ID = re.compile(r"r-\d+")
TICKET_KEY = re.compile(r"\b([A-Z]{2,8}-\d+)\b")
PR_KEY = re.compile(r"(?:\b([a-z0-9_-]+)#(\d+)\b|#(\d{4,6})\b)", re.I)
STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "have", "has", "not",
    "are", "was", "were", "will", "can", "all", "but", "you", "your", "our", "out",
    "about", "after", "before", "when", "what", "where", "how", "make", "needs", "need",
    "item", "launch", "check", "update", "status", "still", "more", "some", "also",
    "should", "could", "would", "just", "there", "their", "them", "they", "been",
})


def state_dir():
    return Path(os.environ.get("ADW_STATE_DIR") or Path.home() / ".claude/adw/state")


def epics_dir():
    return Path(os.environ.get("ADW_EPICS_DIR") or Path.home() / ".claude/adw/epics")


def path():
    return state_dir() / "requests.json"


def read():
    try:
        return json.loads(path().read_text())
    except FileNotFoundError:
        return {"next": 1, "items": []}


@contextmanager
def locked():
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_suffix(".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        d = read()
        yield d
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1) + "\n")
        os.replace(tmp, p)


def actor():
    return os.environ.get("ADW_REQ_BY") or os.environ.get("HC_TERMINAL_ID") or "cli"


def is_open(r):
    return r["status"] not in CLOSED


OWNER_NAMES = tuple(x.strip().lower() for x in os.environ.get("ADW_OWNER_NAMES", "owner,me,human").split(",") if x.strip())


def is_direct_owner(r):
    return (r.get("who") or "").strip().lower() in OWNER_NAMES


def _epic_actively_moving(r):
    es = r.get("epic_state") or {}
    return bool(r.get("epic")) and es.get("status") in ACTIVE_EPIC_SEG_STATES


def stale(r, now=None):
    now = now or time.time()
    if not is_open(r):
        return False
    if r["status"] == "waiting":
        wh = WAIT_STALE_HOURS.get(r["priority"])
        return bool(wh) and (now - r["updated"] >= wh * 3600)
    if is_direct_owner(r):
        if r["status"] == "new":
            return now - r["updated"] >= OWNER_NEW_STALE_SEC
        if r["status"] == "doing":
            if _epic_actively_moving(r):
                return False
            return now - r["updated"] >= OWNER_DOING_STALE_SEC
        return False
    hours = STALE_HOURS.get(r["priority"])
    if not hours:
        return False
    if r["status"] == "doing" and _epic_actively_moving(r):
        return False
    return now - r["updated"] >= hours * 3600


def overdue(r, today=None, now=None):
    if not is_open(r) or r["status"] == "done":
        return False
    if r.get("due_at") and (now or time.time()) > float(r["due_at"]):
        return True
    return bool(r.get("due")) and r["due"] < (today or date.today().isoformat())


def ordered(items):
    return sorted(items, key=lambda r: (PRIORITIES.index(r["priority"]), r.get("due") or "9999", r["created"]))


def open_items():
    return ordered([r for r in read()["items"] if is_open(r)])


def find(d, rid):
    r = next((r for r in d["items"] if r["id"] == rid), None)
    if not r:
        raise SystemExit(f"req: no request {rid}")
    return r


def touch(r, note=None):
    r["updated"] = time.time()
    if note:
        r["notes"].append({"at": r["updated"], "by": actor(), "text": note})


def extract_keys(text, link=None):
    s = text or ""
    keys = {m.group(1).upper() for m in TICKET_KEY.finditer(s)}
    for m in PR_KEY.finditer(s):
        if m.group(2):
            keys.add(f"{m.group(1).lower()}#{m.group(2)}")
            keys.add(f"#{m.group(2)}")
        elif m.group(3):
            keys.add(f"#{m.group(3)}")
    if link:
        keys.add(link.split("?")[0].split("#")[0].rstrip("/").lower())
    return keys


def title_tokens(text):
    toks = re.findall(r"[a-z0-9][a-z0-9_-]{2,}", (text or "").lower())
    return {t for t in toks if t not in STOPWORDS and not t.isdigit()}


def match_open_request(items, title, link=None, epic=None, segment=None, client=None):
    """Find an open request that should be coalesced with the incoming title/metadata."""
    in_keys = extract_keys(title, link)
    in_toks = title_tokens(title)
    best = (None, 0.0, None)
    for r in items:
        if not is_open(r):
            continue
        if epic and segment and r.get("epic") == epic and r.get("segment") == segment:
            return r, f"epic:{epic}/{segment}"
        r_keys = extract_keys(r.get("title", ""), r.get("link"))
        shared_keys = in_keys & r_keys
        if shared_keys:
            return r, f"key:{sorted(shared_keys)[0]}"
        r_toks = title_tokens(r.get("title", ""))
        if not in_toks or not r_toks:
            continue
        inter = in_toks & r_toks
        union = in_toks | r_toks
        sim = len(inter) / len(union)
        same_scope = bool(
            (client and r.get("client") and client.lower() == r["client"].lower())
            or (epic and r.get("epic") and epic.lower() == r["epic"].lower())
        )
        thresh = 0.35 if same_scope else 0.45
        if len(inter) >= 3 and sim >= thresh and sim > best[1]:
            best = (r, sim, f"similarity:{sim:.2f}")
    return best[0], best[2]


def find_epic_matches(title, root=None):
    """Scan live (non-COMPLETE) epics/*/graph.json segments for ticket, PR, or topic overlap."""
    eroot = Path(root) if root else epics_dir()
    if not eroot.is_dir():
        return []
    in_keys = extract_keys(title)
    in_toks = title_tokens(title)
    hits = []
    for ed in sorted(eroot.iterdir()):
        if not ed.is_dir() or (ed / "COMPLETE.json").exists():
            continue
        gp = ed / "graph.json"
        if not gp.exists():
            continue
        try:
            g = json.loads(gp.read_text())
        except (OSError, ValueError):
            continue
        ename = g.get("epic") or ed.name
        segs = g.get("segments") or []
        if not isinstance(segs, list):
            continue
        for s in segs:
            if not isinstance(s, dict):
                continue
            st = s.get("status") or ""
            if st in ("dropped", "superseded"):
                continue
            sid = s.get("id") or ""
            hay = f"{sid} {s.get('title') or ''} {s.get('note') or ''}"
            s_keys = extract_keys(hay)
            if s.get("pr"):
                s_keys.add(f"#{s['pr']}")
            score = 0.0
            reason = None
            if in_keys & s_keys:
                score = 1.0
                reason = f"key:{sorted(in_keys & s_keys)[0]}"
            elif sid and len(sid) >= 4 and sid.lower() in (title or "").lower():
                score = 0.95
                reason = f"segment:{sid}"
            else:
                s_toks = title_tokens(hay)
                inter = in_toks & s_toks
                if len(inter) >= 3 and in_toks and s_toks:
                    sim = len(inter) / len(in_toks | s_toks)
                    if sim >= 0.35:
                        score = sim
                        reason = f"similarity:{sim:.2f}"
            if score > 0:
                hits.append({
                    "epic": ename,
                    "segment": sid,
                    "status": st,
                    "pr": s.get("pr"),
                    "score": round(score, 2),
                    "reason": reason,
                })
    hits.sort(key=lambda h: (-h["score"], h["epic"], h["segment"]))
    return hits[:3]


def _coalesce_into(target, title, who, client=None, priority=None, due=None, link=None, owner=None, epic=None, segment=None, reason=None):
    notes = [f"coalesced ({reason or 'match'}) from {who}: {title}"]
    if priority and PRIORITIES.index(priority) < PRIORITIES.index(target["priority"]):
        target["priority"] = priority
        notes.append(f"priority->{priority}")
    for k, v in (("client", client), ("due", due), ("link", link), ("owner", owner), ("epic", epic), ("segment", segment)):
        if v and not target.get(k):
            target[k] = v
            notes.append(f"{k}={v}")
    touch(target, "; ".join(notes))
    return target


def add_or_coalesce(title, who, client=None, priority=None, due=None, link=None, owner=None, epic=None, segment=None, coalesce=True, timebox=None):
    """Programmatic entry point: creates or coalesces a request, returning (req, action, reason, epic_matches)."""
    epic_matches = [] if (epic and segment) else find_epic_matches(title)
    with locked() as d:
        if coalesce:
            match, reason = match_open_request(d["items"], title, link=link, epic=epic, segment=segment, client=client)
            if match is not None:
                _coalesce_into(match, title, who, client=client, priority=priority, due=due, link=link,
                               owner=owner, epic=epic, segment=segment, reason=reason)
                return match, "coalesced", reason, epic_matches
        now = time.time()
        r = {
            "id": f"r-{d['next']}",
            "title": title,
            "who": who,
            "client": client,
            "priority": priority or ("P1" if (who or "").strip().lower() in OWNER_NAMES else "P2"),
            "due": due or None,
            "timebox_min": int(timebox) if timebox and int(timebox) > 0 else None,
            "due_at": (now + int(timebox) * 60) if timebox and int(timebox) > 0 else None,
            "status": "new",
            "owner": owner,
            "epic": epic or None,
            "segment": segment or None,
            "link": link,
            "created": now,
            "updated": now,
            "by": actor(),
            "notes": [],
        }
        if epic_matches and not epic:
            top = epic_matches[0]
            r["notes"].append({
                "at": now,
                "by": actor(),
                "text": f"possible epic match: {top['epic']}/{top['segment']} ({top['status']})",
            })
        d["next"] += 1
        d["items"].append(r)
        return r, "created", None, epic_matches


def merge_requests(keep_id, dup_id, note=None):
    if keep_id == dup_id:
        raise ValueError("keep_id and dup_id must differ")
    with locked() as d:
        keep = find(d, keep_id)
        dup = find(d, dup_id)
        if PRIORITIES.index(dup["priority"]) < PRIORITIES.index(keep["priority"]):
            keep["priority"] = dup["priority"]
        for k in ("client", "due", "link", "owner", "epic", "segment"):
            if dup.get(k) and not keep.get(k):
                keep[k] = dup[k]
        msg = f"merged {dup_id} ({dup['who']}: {dup['title']})"
        if note:
            msg += f" — {note}"
        touch(keep, msg)
        for n in dup.get("notes") or []:
            keep["notes"].append({"at": n["at"], "by": n["by"], "text": f"[from {dup_id}] {n['text']}"})
        dup["status"] = "dropped"
        touch(dup, f"merged into {keep_id}" + (f" — {note}" if note else ""))
        return keep, dup


def sync_epics(root=None):
    """Reconcile open requests linked to an epic/segment against epics/<epic>/graph.json and COMPLETE.json."""
    eroot = Path(root) if root else epics_dir()
    changes = []
    if not eroot.is_dir():
        return changes
    with locked() as d:
        for r in d["items"]:
            if not is_open(r) or r["status"] == "done" or not r.get("epic"):
                continue
            epic = r["epic"]
            seg_id = r.get("segment")
            ed = eroot / epic
            if not ed.is_dir():
                continue
            complete = (ed / "COMPLETE.json").exists()
            seg = None
            gp = ed / "graph.json"
            if seg_id and gp.exists():
                try:
                    g = json.loads(gp.read_text())
                    segs = g.get("segments") or []
                    if isinstance(segs, list):
                        seg = next((s for s in segs if isinstance(s, dict) and s.get("id") == seg_id), None)
                except (OSError, ValueError):
                    seg = None
            if seg is not None:
                st = seg.get("status") or ""
                pr = seg.get("pr")
                prev_state = (r.get("epic_state") or {}).get("status")
                r["epic_state"] = {"status": st, "pr": pr, "checked_at": int(time.time())}
                if st in DONE_EPIC_SEG_STATES:
                    r["status"] = "done"
                    r.pop("epic_alert", None)
                    pr_s = f" (PR #{pr})" if pr else ""
                    touch(r, f"auto-done: epic {epic} / segment {seg_id} is {st}{pr_s}")
                    changes.append({"id": r["id"], "event": "done", "epic": epic, "segment": seg_id, "status": st, "pr": pr})
                elif st in ALERT_EPIC_SEG_STATES:
                    alert_msg = f"{epic}/{seg_id} is {st}"
                    if r.get("epic_alert") != alert_msg:
                        r["epic_alert"] = alert_msg
                        touch(r, f"epic alert: {alert_msg}")
                        changes.append({"id": r["id"], "event": "alert", "epic": epic, "segment": seg_id, "status": st})
                elif st in ACTIVE_EPIC_SEG_STATES:
                    r.pop("epic_alert", None)
                    if r["status"] == "new":
                        r["status"] = "doing"
                        touch(r, f"auto-doing: epic {epic} / segment {seg_id} is {st}")
                        changes.append({"id": r["id"], "event": "doing", "epic": epic, "segment": seg_id, "status": st})
                    elif prev_state != st:
                        changes.append({"id": r["id"], "event": "progress", "epic": epic, "segment": seg_id, "status": st, "pr": pr})
            elif not seg_id and complete:
                r["status"] = "done"
                r.pop("epic_alert", None)
                touch(r, f"auto-done: epic {epic} completed")
                changes.append({"id": r["id"], "event": "done", "epic": epic, "segment": None, "status": "complete"})
    return changes


def due_arg(s):
    if s in ("", "none"):
        return ""
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError("due must be YYYY-MM-DD")


def link_arg(s):
    m = SLACK_REF.fullmatch(s or "")
    if m:
        return f"{SLACK}/{m['ch']}/p{m['ts']}{m['frac']}"
    if s and not s.startswith(("https://", "http://")):
        raise argparse.ArgumentTypeError("link must be a URL (or slack:<channel>/<ts>)")
    return s


def age(sec):
    h = sec / 3600
    return f"{int(sec // 60)}m" if h < 1 else f"{int(h)}h" if h < 48 else f"{int(h // 24)}d"


def line(r, now=None):
    now = now or time.time()
    flags = [f for f, on in (("STALE", stale(r, now)), ("OVERDUE", overdue(r)), ("EPIC-ALERT", bool(r.get("epic_alert")))) if on]
    who = r["who"] + (f" ({r['client']})" if r.get("client") else "")
    bits = [r["id"], r["priority"], r["status"], who, r["title"]]
    epic_tag = ""
    if r.get("epic"):
        epic_tag = f"epic {r['epic']}" + (f"/{r['segment']}" if r.get("segment") else "")
        es = (r.get("epic_state") or {}).get("status")
        if es:
            epic_tag += f" [{es}]"
    tail = [f"due {r['due']}" if r.get("due") else "", f"owner {r['owner']}" if r.get("owner") else "",
            epic_tag, f"{age(now - r['created'])} old", " ".join(flags)]
    return "  ".join(bits) + "  ·  " + " · ".join(t for t in tail if t)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] in (["screen"], ["screen-report"]):
        import req_screen
        return req_screen.main(argv)
    if argv[:1] in (["alert"], ["alert-report"], ["sig"]):
        import alert_gate
        return alert_gate.main(argv)
    ap = argparse.ArgumentParser(prog="req", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    fields = argparse.ArgumentParser(add_help=False)
    fields.add_argument("--who")
    fields.add_argument("--client")
    fields.add_argument("-p", "--priority", type=str.upper, choices=PRIORITIES)
    fields.add_argument("--due", type=due_arg)
    fields.add_argument("--timebox", type=int)
    fields.add_argument("--link", type=link_arg)
    fields.add_argument("--owner")
    fields.add_argument("--epic")
    fields.add_argument("--segment")
    a_add = sub.add_parser("add", parents=[fields])
    a_add.add_argument("title")
    a_add.add_argument("--coalesce", action="store_true")
    a_add.add_argument("--json", action="store_true")
    a_ls = sub.add_parser("ls")
    a_ls.add_argument("--all", action="store_true")
    a_ls.add_argument("--json", action="store_true")
    sub.add_parser("show").add_argument("id")
    a_set = sub.add_parser("set", parents=[fields])
    a_set.add_argument("id")
    a_set.add_argument("--title")
    a_set.add_argument("--status", choices=STATUSES)
    a_note = sub.add_parser("note")
    a_note.add_argument("id")
    a_note.add_argument("text")
    a_merge = sub.add_parser("merge")
    a_merge.add_argument("keep_id")
    a_merge.add_argument("dup_id")
    a_merge.add_argument("text", nargs="?")
    a_sync = sub.add_parser("sync-epics")
    a_sync.add_argument("--json", action="store_true")
    for s in ("doing", "wait", "done", "told", "drop"):
        p = sub.add_parser(s)
        p.add_argument("id")
        p.add_argument("text", nargs="?")
    try:
        a = ap.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0

    if a.cmd == "add":
        if not a.who:
            print("req: --who is required (the person who asked)", file=sys.stderr)
            return 2
        try:
            _w = __import__("alert_gate").WATCHERS
        except ImportError:
            _w = ()
        if a.who.lower() in _w:
            print("req: watchers file through `req alert <signature>` (the signature gate), not `req add`", file=sys.stderr)
            return 2
        r, action, reason, epic_matches = add_or_coalesce(
            a.title, a.who, client=a.client, priority=a.priority, due=a.due, link=a.link,
            owner=a.owner, epic=a.epic, segment=a.segment, coalesce=a.coalesce, timebox=a.timebox,
        )
        if a.json:
            print(json.dumps({"action": action, "reason": reason, "request": r, "epic_matches": epic_matches}))
        else:
            prefix = f"COALESCED ({reason}) -> " if action == "coalesced" else ""
            print(prefix + line(r))
        return 0
    if a.cmd == "ls":
        items = ordered(read()["items"]) if a.all else open_items()
        if a.json:
            now = time.time()
            print(json.dumps([{**r, "stale": stale(r, now), "overdue": overdue(r)} for r in items]))
        else:
            print("\n".join(line(r) for r in items) if items else "no open requests")
        return 0
    if a.cmd == "sync-epics":
        changes = sync_epics()
        if a.json:
            print(json.dumps(changes))
        else:
            print(f"synced {len(changes)} epic-linked request(s)" if changes else "no epic-linked changes")
        return 0
    if a.cmd == "merge":
        if not ID.fullmatch(a.keep_id) or not ID.fullmatch(a.dup_id):
            print("req: bad id (want r-<n>)", file=sys.stderr)
            return 2
        try:
            keep, _ = merge_requests(a.keep_id, a.dup_id, note=a.text)
        except ValueError as e:
            print(f"req: {e}", file=sys.stderr)
            return 2
        print("MERGED -> " + line(keep))
        return 0
    if not ID.fullmatch(a.id):
        print(f"req: bad id {a.id!r} (want r-<n>)", file=sys.stderr)
        return 2
    if a.cmd == "show":
        r = find(read(), a.id)
        print(line(r))
        if r.get("link"):
            print(f"link: {r['link']}")
        if r.get("epic"):
            print(f"epic: {r['epic']}" + (f" / {r['segment']}" if r.get("segment") else ""))
        for n in r["notes"]:
            print(f"- {time.strftime('%m-%d %H:%M', time.localtime(n['at']))} {n['by']}: {n['text']}")
        return 0
    with locked() as d:
        r = find(d, a.id)
        if a.cmd == "note":
            touch(r, a.text)
        elif a.cmd == "set":
            given = {k: getattr(a, k) for k in ("title", "who", "client", "priority", "due", "link", "owner", "epic", "segment", "status")
                     if getattr(a, k) is not None}
            given.update({k: None for k in ("client", "due", "link", "owner", "epic", "segment") if given.get(k) == ""})
            if not all(given.get(k, "x") for k in ("title", "who")):
                print("req: --title and --who cannot be empty", file=sys.stderr)
                return 2
            changed = [k for k, v in given.items() if v != r.get(k)]
            for k in changed:
                r[k] = given[k]
            if a.timebox is not None:
                if a.timebox <= 0:
                    r["timebox_min"] = None
                    r["due_at"] = None
                    changed.append("timebox_min")
                else:
                    r["timebox_min"] = int(a.timebox)
                    r["due_at"] = time.time() + int(a.timebox) * 60
                    changed.append("timebox_min")
            if r.get("status") in ("done", "told") and not r.get("completed_at"):
                r["completed_at"] = time.time()
            touch(r, "set " + ", ".join(f"{k}={r.get(k)}" for k in changed) if changed else None)
        else:
            r["status"] = {"wait": "waiting", "drop": "dropped"}.get(a.cmd, a.cmd)
            if r["status"] in ("done", "told") and not r.get("completed_at"):
                r["completed_at"] = time.time()
            touch(r, a.text or a.cmd)
    print(line(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
