"""Diff review admission budget and measurements. No push or release authority."""
import collections
import contextlib
import fcntl
import hashlib
import json
import os
import re
import runpy
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(os.environ.get("ADW_HOME") or Path.home() / ".claude/adw")
STATE = ROOT / "state/review-budget"
REPO = os.environ.get("ADW_CORE_REPO", "owner/repo")
HUB = os.environ.get("ADW_HUB_SSH", "")
APPROVER = os.environ.get("ADW_APPROVER", "human")
PR_AUTHOR = os.environ.get("ADW_PR_AUTHOR", "")
MODELS = ("codex", "neon", "agy-opus", "claude")
HASH = re.compile("[0-9a-f]{40}")
KEY = re.compile("[0-9a-f]{64}")
REASONS = ("reproducer", "design", "required", "infrastructure", "decision", "first-mate")
TTL = 3600


class Stop(Exception):
    pass


def git(cwd, *args):
    return subprocess.check_output(["git", "-C", cwd, *args], text=True).strip()


def matches_budgeted_repo(cwd):
    r = subprocess.run(["git", "-C", cwd, "remote", "get-url", "origin"], capture_output=True, text=True)
    return bool(re.search(rf"[:/]{re.escape(REPO)}(?:\.git)?/?$", r.stdout.strip(), re.I))


def context(cwd, base="origin/main", expected="", since=""):
    if not matches_budgeted_repo(cwd):
        return None
    branch = git(cwd, "branch", "--show-current")
    if not branch:
        raise Stop("Review the named source branch, not a detached checkout.")
    sha = git(cwd, "rev-parse", "HEAD")
    if expected and expected != sha:
        raise Stop("HEAD changed during preparation. Recompute evidence.")
    mb = git(cwd, "merge-base", base, sha)
    if since:
        since = git(cwd, "rev-parse", "--verify", since + "^{commit}")
        if since in (sha, mb) or git(cwd, "merge-base", since, sha) != since:
            raise Stop("Use the previously reviewed ancestor as --since.")
    if git(cwd, "status", "--porcelain", "--untracked-files=no"):
        raise Stop("Commit the changes before review.")
    tier_path = Path(__file__).resolve().parent.parent / "bin/review-tier"
    if not tier_path.is_file():
        tier_path = ROOT / "fleet/scripts/review-tier"
    tier = runpy.run_path(str(tier_path))
    rng = mb + ".." + sha
    level, _ = tier["tier"](cwd, rng)
    required = tier["second_model"](cwd, rng)[0] == "required"
    proof, why = tier["proof_only"](cwd, rng)
    agg_lvl = "low"
    try:
        sys.path.insert(0, str(ROOT))
        import aggression as _agg
        agg_lvl, _ = _agg.for_worktree(cwd)
    except Exception:
        agg_lvl = "low"
    if agg_lvl == "high":
        route = "proof"
    elif agg_lvl == "moderate":
        route = "proof" if proof == "proof-only" else "one"
    else:
        route = "pair" if required or level == "flag-check" else "proof" if proof == "proof-only" else "one"
        if level == "low" and proof != "proof-only" and "non-test lines >" not in why:
            route = "evidence"
    if route == "proof" and level != "low" and "aggression=high" not in why and agg_lvl != "high":
        raise Stop("Inconsistent risk classification.")
    return dict(
        branch=branch,
        head=sha,
        base=mb,
        since=since,
        route=route,
        tier=level,
        aggression=agg_lvl,
        flagged=bool(tier["flag_key"](cwd)),
        host=socket.gethostname().split(".")[0],
        evidence=why[:180],
        repo=REPO,
    )


def key_for(branch):
    return hashlib.sha256((REPO + "\0" + branch).encode()).hexdigest()


@contextlib.contextmanager
def journal(key):
    if not KEY.fullmatch(key):
        raise Stop("Invalid review key.")
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (STATE / (key + ".jsonl")).open("a+", encoding="utf8") as f:
        deadline = time.monotonic() + 2
        while True:
            try:
                fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Stop("Review journal busy. Check the existing run before retrying.")
                time.sleep(0.05)
        f.seek(0)
        rows = [json.loads(line) for line in f]

        def append(row):
            f.seek(0, 2)
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())

        yield rows, append


def group(model):
    return "codex" if model == "codex" else "specialist"


def reduce_rows(rows):
    runs = {}
    for row in rows:
        if row["event"] == "launch":
            runs[row["id"]] = row.copy()
        elif row["event"] == "finish":
            runs[row["id"]].update(result=row["result"], seconds=row["seconds"], tokens=row.get("tokens"))
    return list(runs.values())


def admit(c, model, runs, grant, now, mode=""):
    if mode not in ("", "flag-check"):
        raise Stop("Unsupported review mode.")
    family = group(model)
    for r in runs:
        if "result" not in r and now - r["at"] < TTL:
            raise Stop("A review is already running. Check the existing run " + r["id"])
    complete = [r for r in runs if r.get("result") != "infra"]
    prev = [r for r in complete if group(r["model"]) == family]
    same_rev_pass = [
        r
        for r in prev
        if r["head"] == c["head"]
        and r["base"] == c["base"]
        and r.get("result") == "pass"
        and ((r.get("kind") == "flag-check" or r.get("mode") == "flag-check") == (mode == "flag-check"))
    ]
    flag_check_ok = (
        model == "claude"
        and mode == "flag-check"
        and (c.get("flagged") or c.get("tier") == "flag-check")
        and not any(r["model"] == "claude" for r in same_rev_pass)
    )
    if same_rev_pass and not flag_check_ok:
        raise Stop("Already passed on this revision. Reuse its verdict.")
    if flag_check_ok:
        return "flag-check"
    if grant:
        return "exception"
    if c["route"] == "evidence":
        raise Stop("Record current targeted proof in .adw/evidence.md before requesting a model. Check review-tier --proof-only.")
    if c["route"] == "proof":
        raise Stop("Owner proof qualifies. Record both proof-only and low-tier skips, then rely on CI / review bot.")
    if (
        runs
        and runs[-1].get("result") == "infra"
        and sum(r.get("result") == "infra" and r["head"] == c["head"] and group(r["model"]) == family for r in runs) >= 2
    ):
        raise Stop("Repeated infrastructure failure. Diagnose and record an exception before retrying.")
    if family == "specialist":
        if c["route"] != "pair":
            raise Stop("No specialist required. Record the applicable second-model skip.")
        if prev:
            raise Stop("Specialist already used. Consolidate fixes or document a required exception.")
        codex = [r for r in complete if r["model"] == "codex"]
        if not codex or codex[-1].get("result") != "pass" or codex[-1]["head"] != c["head"] or codex[-1]["base"] != c["base"]:
            raise Stop("Wait for a passing Codex review on this revision before the specialist.")
        if c["since"]:
            raise Stop("Initial specialist review must cover the full diff.")
        return "specialist"
    if not prev and not c["since"]:
        return "initial"
    if len(prev) >= 2:
        raise Stop("Review budget spent (max 2 local Codex passes per PR). Consolidate fixes, rely on review bot, or escalate.")
    if prev and (not c["since"] or c["since"] != prev[-1]["head"]):
        raise Stop("Use a consolidated --since " + prev[-1]["head"] + " delta or record why a new pass is required.")
    if not prev:
        raise Stop("No prior budgeted review. Use a full review or document the earlier reviewed revision.")
    return "delta"


def transact(action, data):
    now = int(time.time())
    if action == "finish":
        key, rid = data["ticket"].split(".")
        with journal(key) as (rows, append):
            run = next((r for r in reduce_rows(rows) if r["id"] == rid), None)
            if not run or "result" in run or data["result"] not in ("infra", "fail", "pass", "unscored"):
                raise Stop("Invalid or finished run.")
            tokens = data.get("tokens")
            append(
                dict(
                    event="finish",
                    at=now,
                    id=rid,
                    result=data["result"],
                    seconds=max(0, now - run["at"]),
                    tokens=int(tokens) if tokens is not None else None,
                )
            )
        return ""
    c = data["context"]
    if (
        c["repo"] != REPO
        or c["route"] not in ("proof", "one", "pair", "evidence")
        or not c["branch"]
        or not all(HASH.fullmatch(s) for s in (c["head"], c["base"], c["since"] or c["head"]))
    ):
        raise Stop("Invalid change metadata.")
    key = key_for(c["branch"])
    with journal(key) as (rows, append):
        runs = reduce_rows(rows)
        if action == "status":
            return json.dumps(dict(context=c, runs=runs, exceptions=[r for r in rows if r["event"] == "allow"]))
        if action == "gate":
            if not any(r["event"] == "gate" and r["head"] == c["head"] for r in rows):
                append(dict(c, event="gate", at=now, proof=data["proof"]))
            return ""
        model = data["model"]
        if model not in MODELS:
            raise Stop("Unknown reviewer.")
        used = {r.get("grant") for r in runs}
        grant = next(
            (
                r
                for r in reversed(rows)
                if r["event"] == "allow"
                and r["id"] not in used
                and r["model"] == model
                and r["head"] == c["head"]
                and r["base"] == c["base"]
                and now - r["at"] < 3600
            ),
            None,
        )
        if action == "allow":
            reason, ref = data["reason"], data["ref"]
            if reason not in REASONS or not re.fullmatch(r"[A-Za-z0-9_./#-]{8,140}", ref):
                raise Stop("Use reproducer, design, required, infrastructure, first-mate or decision and a specific evidence reference.")
            if grant or any(r.get("ref") == ref and r.get("head") == c["head"] and r.get("model") == model for r in rows):
                raise Stop("Exception already recorded. Check status.")
            if reason == "decision":
                m_ask = re.search(r"\b(d-[a-f0-9]{6})\b", ref)
                if not m_ask:
                    raise Stop("decision exception requires a human-answered ask ID (d-xxxxxx) in --ref.")
                ask_id = m_ask.group(1)
                ask_path = ROOT / "asks" / f"{ask_id}.json"
                if not ask_path.is_file():
                    raise Stop(f"decision ask {ask_id} not found.")
                try:
                    ask_doc = json.loads(ask_path.read_text())
                except Exception:
                    raise Stop(f"decision ask {ask_id} unreadable.")
                if ask_doc.get("status") != "answered" or (ask_doc.get("answer") or {}).get("by") != APPROVER:
                    raise Stop(f"decision ask {ask_id} is not answered by {APPROVER}.")
                if any(
                    r.get("event") == "allow" and r.get("reason") == "decision" and r.get("model") == model and ask_id in (r.get("ref") or "")
                    for r in rows
                ):
                    raise Stop(f"decision ask {ask_id} already used for {model} on this branch.")
            if reason == "first-mate":
                if os.environ.get("SSH_CONNECTION"):
                    raise Stop("Workers cannot self-grant --reason first-mate. Ask hub First Mate or Second Mate.")
                prior_fm = [
                    r
                    for r in rows
                    if r.get("event") == "allow"
                    and r.get("reason") == "first-mate"
                    and r.get("base") == c["base"]
                    and (now - (r.get("at") or 0)) < 86400
                ]
                if len(prior_fm) >= 3:
                    raise Stop("first-mate exception cap reached (max 3 per base/24h). Consolidate fixes or rely on review bot.")
            prior_allows = [r for r in rows if r.get("event") == "allow" and r.get("reason") not in ("decision", "infrastructure", "first-mate")]
            if reason not in ("decision", "infrastructure", "first-mate") and len(prior_allows) >= 2:
                raise Stop("Exception cap reached (max 2 self-granted exceptions per branch). Ask First Mate (--reason first-mate) or push via fix-delta.")
            append(dict(c, event="allow", at=now, model=model, reason=reason, ref=ref, id=uuid.uuid4().hex))
            return "One review only, expires in one hour. All release checks still apply."
        if action != "start":
            raise Stop("Unknown action.")
        mode = data.get("mode") or ""
        try:
            kind = admit(c, model, runs, grant, now, mode=mode)
        except Stop as exc:
            append(dict(event="denied", at=now, model=model, head=c["head"], reason=str(exc)))
            raise
        rid = uuid.uuid4().hex
        append(dict(c, event="launch", kind=kind, at=now, model=model, mode=mode, grant=grant["id"] if grant else None, id=rid))
        return key + "." + rid


def dispatch(action, **data):
    if HUB and sys.platform == "darwin":
        result = subprocess.run(
            ["ssh", "-oBatchMode=yes", "-oConnectTimeout=5", "-oStrictHostKeyChecking=yes", HUB, "python3 -I ~/.claude/adw/review_budget.py rpc"],
            input=json.dumps([action, data]),
            text=True,
            stdout=subprocess.PIPE,
            timeout=15,
        )
        if result.returncode:
            raise Stop("Hub did not admit this operation. Check status before retrying.")
        return result.stdout.strip()
    return transact(action, data)


def adjudications(runs):
    candidates = collections.defaultdict(list)
    for r in runs:
        if r.get("result") in ("pass", "fail", "unscored"):
            who = "neon" if r["model"] == "agy-opus" else r["model"]
            candidates[r["branch"], r["head"], who].append(r)
    ledger = ROOT / "review-ledger.jsonl"
    if not candidates or not ledger.is_file():
        return {}
    short_repo = REPO.split("/")[-1]
    matched = {}
    with ledger.open() as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            key = row.get("branch"), row.get("sha"), row.get("who")
            rs = candidates.get(key, [])
            if len(rs) != 1 or row.get("repo") not in (REPO, short_repo):
                continue
            if row.get("unverified") or row.get("verdict") not in ("pass", "fail") or row.get("at", 0) < rs[0]["at"]:
                continue
            found, unique = row.get("found"), row.get("unique")
            if type(found) is int and type(unique) is int and 0 <= unique <= found:
                matched[key] = (rs[0]["kind"], found, unique)
    out = {}
    for kind, found, unique in matched.values():
        bucket = out.setdefault(kind, dict(measured=0, found=0, unique=0))
        bucket["measured"] += 1
        bucket["found"] += found
        bucket["unique"] += unique
    return out


def summary():
    stats = collections.Counter()
    changes = []
    observed = []
    for path in STATE.glob("*.jsonl"):
        with journal(path.stem) as (rows, _):
            launches = reduce_rows(rows)
            observed.extend(launches)
            gates = [r for r in rows if r["event"] == "gate"]
            stats["denied"] += sum(r["event"] == "denied" for r in rows)
            if not launches and not gates:
                continue
            first = (launches or gates)[0]
            for r in launches:
                stats["launches"] += 1
                stats[r["kind"]] += 1
                stats[r.get("result", "pending")] += 1
                stats["seconds"] += r.get("seconds", 0)
                if r.get("tokens") is not None:
                    stats["tokens"] += r["tokens"]
                    stats["metered"] += 1
            stats["branches"] += 1
            stats["proof"] += bool(gates and gates[-1]["proof"] and not launches)
            changes.append(
                dict(
                    branch=first["branch"],
                    first=first["at"],
                    count=len(launches),
                    gated=bool(gates),
                    heads=[r["head"] for r in gates],
                    last=max(r["at"] for r in rows),
                    tier=first["tier"],
                    exceptions=sum(r["kind"] == "exception" for r in launches),
                )
            )
    return dict(stats=dict(stats), yield_by_pass=adjudications(observed), changes=sorted(changes, key=lambda r: r["first"]))


def report():
    from datetime import datetime

    result = summary()
    changes = result.pop("changes")
    result.update(completed=[], unmatched=len(changes))
    cohort = STATE / "completed.json"
    saved = json.loads(cohort.read_text()) if cohort.is_file() else []
    if len(saved) >= 20:
        return dict(result, completed=saved, unmatched=None, frozen=True)
    if not any(c["gated"] for c in changes):
        return result
    cmd = ["gh", "pr", "list", "--repo", REPO, "--state", "merged", "--limit", "100", "--json", "number,headRefName,headRefOid,mergedAt"]
    if PR_AUTHOR:
        cmd.extend(["--author", PR_AUTHOR])
    try:
        merged = json.loads(subprocess.check_output(cmd, text=True, timeout=6, stderr=subprocess.DEVNULL))
    except (OSError, ValueError, subprocess.SubprocessError):
        result.update(unavailable=True, completed=saved, unmatched=None)
        return result
    matches = list(saved)
    for pr in merged:
        if any(r["number"] == pr["number"] for r in saved):
            continue
        for c in changes:
            if pr["headRefName"] != c["branch"] or pr["headRefOid"] not in c["heads"]:
                continue
            matches.append(
                dict(
                    number=pr["number"],
                    count=c["count"],
                    tier=c["tier"],
                    exceptions=c["exceptions"],
                    merged=int(datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00")).timestamp()),
                )
            )
    matches.sort(key=lambda r: (r["merged"], r["number"]))
    if matches != saved:
        with tempfile.NamedTemporaryFile(dir=STATE, mode="w", delete=False) as out:
            json.dump(matches[:20], out)
        os.replace(out.name, cohort)
    result["unmatched"] = len(changes) - len(matches)
    return dict(result, completed=matches[:20])


def main(args):
    action, *args = args
    if action == "rpc":
        action, data = json.load(sys.stdin)
        print(transact(action, data))
    elif action == "report":
        print(json.dumps(report()))
    elif action == "summary":
        print(json.dumps(summary()))
    elif action == "finish":
        ticket, rc, *rest = args
        if ticket == "outside":
            return
        tokens = None
        if rest and rest[0] and Path(rest[0]).is_file() and Path(rest[0]).name == "stderr.txt":
            matches = re.findall(r"(?im)^tokens used\s*\n([0-9,]+)\s*$", Path(rest[0]).read_text(errors="replace"))
            if matches:
                tokens = int(matches[-1].replace(",", ""))
        dispatch(action, ticket=ticket, result={"0": "pass", "1": "fail", "3": "unscored"}.get(rc, "infra"), tokens=tokens)
    elif action == "start":
        mode = ""
        if len(args) == 7 and args[5] == "--mode":
            mode = args[6]
            args = args[:5]
        model, cwd, base, head, since = args
        c = context(cwd, base, head, since)
        print(dispatch(action, context=c, model=model, mode=mode) if c else "outside")
    elif action == "gate":
        base, head, route = args
        c = context(".", base, head)
        if c:
            dispatch(action, context=c, proof=route == "proof-only")
    elif action in ("allow", "status"):
        if action == "allow" and "--branch" in args:
            pos, opts, i = [], {}, 0
            while i < len(args):
                if args[i] in ("--branch", "--head", "--base") and i + 1 < len(args):
                    opts[args[i][2:]] = args[i + 1]
                    i += 2
                else:
                    pos.append(args[i])
                    i += 1
            model, reason, ref = pos
            if not all(opts.get(k) for k in ("branch", "head", "base")):
                raise Stop("Hub allow requires --branch, --head (40-hex), and --base (40-hex).")
            c = dict(repo=REPO, branch=opts["branch"], head=opts["head"], base=opts["base"], since=opts["base"], tier="high", route="pair", flagged=False)
            print(dispatch(action, context=c, model=model, reason=reason, ref=ref))
            return
        c = context(".")
        if not c:
            raise Stop("Not a budgeted checkout.")
        if action == "allow":
            model, reason, ref = args
            print(dispatch(action, context=c, model=model, reason=reason, ref=ref))
        else:
            print(dispatch(action, context=c))
    else:
        raise Stop("Use status, summary, or allow MODEL REASON EVIDENCE-REF.")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (Stop, ValueError, OSError, subprocess.SubprocessError) as exc:
        print("Review budget:", exc, "Use python3 ~/.claude/adw/review_budget.py status in the worktree.", file=sys.stderr)
        sys.exit(4)
