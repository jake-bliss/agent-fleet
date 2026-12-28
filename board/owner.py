#!/usr/bin/env python3
"""Outcome owner bindings. Reuses the outcome ledger and the board's existing epic registration."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(os.environ.get("ADW_HOME") or Path.home() / ".claude/adw")
HUB_HOST = os.environ.get("ADW_HUB_HOST", "hub-host")
WORKERS = tuple(x.strip() for x in os.environ.get("ADW_WORKER_HOSTS", "worker-1,worker-2").split(",") if x.strip())
APPROVER = os.environ.get("ADW_APPROVER", "human")


def check(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", value or ""):
        raise ValueError("Invalid outcome or epic identifier")
    return value


def location():
    return socket.gethostname().split(".")[0]


def self_pane():
    t = os.environ.get("HC_TERMINAL_ID", "")
    if not re.fullmatch("t[a-z0-9]+", t):
        raise ValueError("Run from the owning Herdr terminal")
    return location() + "/" + t if location() != HUB_HOST else t


def read(p, default=None):
    try:
        return json.loads(p.read_text())
    except FileNotFoundError:
        return default


def write(p, value):
    p.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=p.parent, delete=False) as f:
        json.dump(value, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, p)


@contextlib.contextmanager
def lock(root, key):
    p = root / "state"
    p.mkdir(exist_ok=True, parents=True)
    with (p / (key + ".lock")).open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def ledger(root):
    with lock(root, "owners"):
        p = root / "state/owners.json"
        data = all_records(root)
        yield data
        write(p, data)


def all_records(root=ROOT):
    data = read(root / "state/owners.json", {})
    if not isinstance(data, dict) or any(
        not isinstance(r, dict)
        or not isinstance(r.get("next"), (float, int))
        or not r.get("stage")
        or (r.get("mode") == "owner" and r.get("stage") != "claim" and not isinstance(r.get("pane"), str))
        for r in data.values()
    ):
        raise ValueError("Invalid outcome registry")
    return data


def verified_legacy(root, pane, session, epic, name, meta):
    if name != meta.get("name") or not session:
        return False
    if epic:
        lead = read(validate_epic(root, epic) / "lead.json", {})
        if lead:
            return lead.get("pane") == pane and lead.get("session") == session
        return meta.get("template") == "lead" and name == epic
    return meta.get("template") == "coder"


def registered_panes(root):
    panes = {r["pane"] for r in all_records(root).values() if r.get("mode") == "owner" and active(r) and r.get("pane")}
    for p in (root / "epics").glob("*/lead.json"):
        if any((p.parent / s).exists() for s in ("COMPLETE.json", "PAUSED.json", "COMPLETE", "PAUSED")):
            continue
        lead = read(p, {})
        if lead.get("session") and lead.get("pane"):
            panes.add(lead["pane"])
    return panes


def active(r):
    return r.get("stage") not in ("reported", "cancelled")


def event(rec, stage, ref, minutes=60, **fields):
    stamp = time.time()
    e = dict(stage=stage, ref=ref, at=stamp, next=stamp + 60 * minutes, owner=rec["owner"], **fields)
    rec.update(e)
    rec.setdefault("history", []).append(e)


def validate_epic(root, slug):
    d = root / "epics" / check(slug)
    if not (d / "graph.json").exists():
        raise ValueError("Unknown epic. Plan it before dispatch.")
    for marker in ("COMPLETE.json", "PAUSED.json", "PAUSED", "COMPLETE"):
        if (d / marker).exists():
            raise ValueError("Epic held or closed")
    if (d / "PLANNING.json").exists() and not (d / "READY.json").exists():
        raise ValueError("Still planning")
    validate_cut(root, slug)
    return d


def validate_cut(root, slug):
    folder = root / "epics" / check(slug)
    ready = read(folder / "READY.json", {})
    if not isinstance(ready, dict):
        raise ValueError("Invalid readiness record")
    if ready.get("packet") == 2:
        try:
            from epic_packet import validate
            validate(root, slug, ready)
        except ImportError:
            pass
    elif (folder / "READY.json").exists() and (read(folder / "PLANNING.json", {}) or {}).get("packet") == 2:
        raise ValueError("Missing reviewed revision")
    record = read(folder / "approved-cut.json")
    if record is not None:
        if not record.get("decision") or record.get("sha256") != hashlib.sha256((folder / "plan.md").read_bytes()).hexdigest():
            raise ValueError("Approved plan changed. Reconcile scope before dispatch.")
        cut(root, slug, record["decision"], verify=True)


def reserve(root, key, name, box, epic, nonce, task):
    with ledger(root) as db:
        old = db.get(key)
        if any(r.get("owner") == name and active(r) for r in db.values()):
            raise ValueError("Owner name already reserved")
        if old:
            raise ValueError("Outcome exists. Inspect the owner and reconcile before any recovery.")
        rec = dict(
            owner=name,
            epic=epic,
            box=box,
            nonce=nonce,
            mode="owner",
            pane=None,
            scope_sha256=hashlib.sha256(task.encode()).hexdigest(),
        )
        event(rec, "claim", "launch", 10)
        db[key] = rec


def attach(root, key, nonce, pane, accepted=False, session=None):
    with ledger(root) as db:
        rec = db[key]
        if not active(rec) or rec.get("nonce") != nonce or rec.get("box") != pane.split("/")[0]:
            raise ValueError("Obsolete launch")
        if rec.get("pane") and rec["pane"] != pane:
            raise ValueError("Conflicting live terminal")
        rec["pane"] = pane
        if rec.get("epic"):
            validate_epic(root, rec["epic"])
        if accepted and session:
            if rec.get("session") and rec["session"] != session:
                raise ValueError("Reconcile changed session")
            rec["session"] = session
        if accepted and rec["stage"] == "claim":
            event(rec, "progressing", "accepted", 60, pane=pane)
        if key.startswith("r-"):
            if accepted or rec["stage"] == "claim":
                link_request(root, key, pane)


def link_request(root, key, pane, previous=None):
    with lock(root, "requests"):
        p = root / "state/requests.json"
        data = read(p, {"items": []})
        req = next((x for x in data["items"] if x["id"] == key), None)
        if not req or req.get("owner") not in (None, "", pane, previous) or req.get("status") in ("told", "dropped", "done", "waiting"):
            raise ValueError("Request changed. Reconcile before accepting this outcome.")
        if req.get("owner") != pane:
            req.update(owner=pane, updated=time.time())
            write(p, data)


def close_request(root, key, note=None, status="done"):
    if not key.startswith("r-"):
        return
    with lock(root, "requests"):
        path = root / "state/requests.json"
        data = read(path, {"items": []})
        req = next((x for x in data["items"] if x.get("id") == key), None)
        if not req or req.get("status") not in ("new", "doing", "waiting"):
            return
        now = time.time()
        req["status"] = status
        req["updated"] = now
        if note:
            req.setdefault("notes", []).append({"at": int(now), "text": note})
        write(path, data)


def record_for_pane(root, pane):
    return [(k, v) for k, v in all_records(root).items() if v.get("mode") == "owner" and active(v) and v.get("pane") == pane]


def move_requests(root, rid, record, old, new):
    with lock(root, "requests"):
        path = root / "state/requests.json"
        data = read(path, {"items": []})
        changed = False
        for req in data["items"]:
            if req.get("status") in ("told", "dropped") or req.get("owner") != old:
                continue
            if req.get("id") != rid and not (record.get("epic") and req.get("epic") == record["epic"]):
                continue
            req["owner"] = new
            changed = True
        if changed:
            write(path, data)


def rebind(root, old, new, session, *, expected=None):
    with ledger(root) as db:
        bindings = [(key, r) for key, r in db.items() if r.get("mode") == "owner" and active(r) and r.get("pane") in (old, new)]
        if expected and (
            len(bindings) != 1
            or bindings[0][1]["pane"] != old
            or (bindings[0][0], bindings[0][1].get("session")) != expected
        ):
            raise ValueError("Owner changed during handoff")
        for rid, r in bindings:
            if r["pane"] != old:
                continue
            if r.get("session") and r["session"] != session and not expected:
                raise ValueError("Session mismatch on owner recovery")
            prior_session = r.get("session")
            if not session or old.split("/")[0] != new.split("/")[0] or not new.startswith(r["box"] + "/"):
                raise ValueError("Invalid replacement host or session")
            move_requests(root, rid, r, old, new)
            r.update(pane=new, session=session)
            r.setdefault("history", []).append(
                dict(stage="resumed", at=time.time(), pane=new, previous=old, previous_session=prior_session, session=session)
            )


def owned(root, key, pane, db):
    r = db.get(key, {})
    if r.get("mode") != "owner" or not active(r) or r.get("pane") != pane:
        raise ValueError("Wrong or closed owner. Reconcile the prior writer first.")
    if r.get("epic"):
        validate_epic(root, r["epic"])
    if key.startswith("r-"):
        data = read(root / "state/requests.json", {"items": []})
        req = next((x for x in data["items"] if x["id"] == key), None)
        if not req or req.get("owner") != pane or req.get("status") in ("dropped", "waiting"):
            raise ValueError("Request no longer assigned to you")
    return r


def update(root, key, pane, stage, ref, minutes, proof=None):
    if not 1 <= minutes <= 1440:
        raise ValueError("Deadline must be 1..1440 minutes")
    if not re.fullmatch(r"[a-zA-Z0-9:@./#+_-]{1,185}", ref or ""):
        raise ValueError("Use an evidence pointer, dependency or receipt ID")
    with ledger(root) as db:
        rec = owned(root, key, pane, db)
        if rec["stage"] == "claim":
            raise ValueError("Bind to accept the work first")
        if rec["next"] < time.time() and stage != "reconcile":
            raise ValueError("Expired. Reconcile prior effects and checkpoint first.")
        if stage == "reported":
            if not rec.get("proofs"):
                raise ValueError("Verify before reporting")
            if (
                rec.get("proofs") != proof
                or not rec.get("required")
                or any(proof.get(k, {}).get("target") != v for k, v in rec["required"].items())
            ):
                raise ValueError("Proof changed during reporting")
            proof = None
        if stage == "verified" and not proof:
            raise ValueError("Missing evidence")
        if stage == "verified":
            if rec.get("required", {}).get(proof["pr"]) != proof["target"]:
                raise ValueError("Link the delivery target first")
            rec.setdefault("proofs", {})[proof["pr"]] = proof
        if stage == "reconcile":
            stage = "progressing"
        event(rec, stage, ref, minutes, pane=pane, **(proof or {}))
        if stage == "reported":
            close_request(root, key, note=f"adw-owner reported: {ref}")


def evidence(base, proof, pr, checks, cwd=None):
    if not isinstance(checks, str) or len(checks) < 3 or not re.fullmatch("[a-zA-Z0-9_./#:-]{1,110}", pr or ""):
        raise ValueError("Supply PR or local test ID and checks")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True, timeout=10).strip()

    if not re.fullmatch(r"[a-zA-Z0-9_./-]{1,120}", base or "") or base.startswith("-"):
        raise ValueError("Bad base")
    top = Path(git("rev-parse", "--show-toplevel")).resolve()
    path = top / ".adw/evidence.md"
    if path.resolve() != path or not path.is_file() or not path.stat().st_size:
        raise ValueError("Missing worktree evidence")
    head = git("rev-parse", "HEAD")
    if any(
        ln.lstrip().split(None, 1)[-1].strip() != ".adw/evidence.md"
        for ln in git("status", "--porcelain", "--untracked-files=no").splitlines()
        if ln.strip()
    ):
        raise ValueError("Tracked edits after proof")
    body = path.read_bytes()
    base_sha = git("rev-parse", "--verify", base + "^{commit}")
    if not all(v.encode() in body for v in (head, base_sha, checks, proof)) or not re.search(rb"(?im)^result: pass\s*$", body):
        raise ValueError("Require HEAD, base SHA, check ID, evidence reference and Result: PASS")
    return dict(
        head=head,
        base=base_sha,
        proof_sha256=hashlib.sha256(body).hexdigest(),
        branch=git("branch", "--show-current"),
        pr=pr,
        checks=checks,
        worktree=str(top),
    )


def adopt(root, key, pane, name, session, epic=None, minutes=120, reference="adopted", stage="waiting"):
    check(name)
    check(key)
    worker_pat = "|".join(re.escape(w) for w in WORKERS) or r"[\w-]+"
    if not re.fullmatch(rf"(?:{worker_pat})/t[a-z0-9]+", pane):
        raise ValueError("Invalid worker")
    if epic:
        directory = validate_epic(root, epic)
        old = read(directory / "lead.json", {})
        if old and (old.get("pane") != pane or old.get("session") != session):
            raise ValueError("Reconcile previous epic registration first")
    with ledger(root) as db:
        if key in db:
            if db[key].get("pane") == pane and db[key].get("session") == session and active(db[key]):
                return
            raise ValueError("Already assigned")
        if any(v.get("pane") == pane and active(v) for v in db.values()):
            raise ValueError("Pane already owns another outcome")
        r = dict(owner=name, pane=pane, epic=epic, box=pane.split("/")[0], session=session, mode="owner")
        event(r, stage, reference, minutes, pane=pane)
        db[key] = r


def summary(db):
    groups = {}
    for k, r in db.items():
        if r.get("mode") != "owner":
            continue
        events = r.get("history") or []
        group = "adopted" if not events or events[0].get("ref") != "launch" else "launched"
        if r.get("disposition") == "investigated-no-change":
            group = "investigations"
        row = groups.setdefault(group, dict(stages={}, resumes=0, accepted_seconds=[], verified_seconds=[]))
        stage = r["stage"]
        row["stages"][stage] = row["stages"].get(stage, 0) + 1
        row["resumes"] += sum(e.get("stage") == "resumed" for e in events)
        if group == "adopted" or not events:
            continue
        for label, tests in [("accepted", lambda e: e.get("ref") == "accepted"), ("verified", lambda e: e.get("stage") == "verified")]:
            ev = next((e for e in events if tests(e)), None)
            if ev:
                row[label + "_seconds"].append(round(ev["at"] - events[0]["at"], 1))
    for row in groups.values():
        for metric in ("accepted_seconds", "verified_seconds"):
            values = sorted(row[metric])
            row[metric] = dict(n=len(values), p50=values[(len(values) - 1) // 2] if values else None, max=max(values, default=None))
    return groups


def cut(root, epic, decision=None, verify=False):
    """Record a combined plan and cut decision without a second approval prompt."""
    folder = root / "epics" / check(epic)
    if any((folder / f).exists() for f in ("PAUSED", "COMPLETE", "PAUSED.json", "COMPLETE.json")):
        raise ValueError("Epic is held or closed")
    artifact = folder / "plan.md"
    plan = artifact.read_bytes()
    if not re.search(rb"(?im)^## Implementation cut\s*$", plan):
        raise ValueError("Plan must name the implementation cut, dependencies and success criteria")
    digest = hashlib.sha256(plan).hexdigest()
    option = "approve plan and cut " + digest
    if not decision:
        return option
    if not re.fullmatch(r"d-[0-9a-f]{6}", decision):
        raise ValueError("Use a decision ID")
    a = read(root / "asks" / (decision + ".json"), {})
    ans = a.get("answer") or {}
    labels = [o["label"] for o in a.get("options", []) if o["key"] == ans.get("choice")]
    allowed_by = (APPROVER, f"relay:{APPROVER}")
    if (
        a.get("status") != "answered"
        or a.get("class") != "scope"
        or a.get("epic") != epic
        or ans.get("by") not in allowed_by
        or labels != [option]
        or (ans.get("note") or "").strip()
        or (ans.get("by") == f"relay:{APPROVER}" and option != (ans.get("relay") or "").strip())
    ):
        raise ValueError("No exact approved cut. Reconcile the decision and conditions first.")
    if verify:
        return
    with lock(root, "cut-" + epic):
        if plan != artifact.read_bytes():
            raise ValueError("Plan changed. Recheck scope.")
        write(folder / "approved-cut.json", dict(decision=decision, sha256=digest))
    return "Approved cut " + decision


def canonical(pr):
    import release_policy as policy

    if not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)?#[1-9]\d*", pr or ""):
        raise ValueError("Use owner/repository#number")
    name, n = pr.split("#")
    repo = "local" if name == "local" else policy.slug(name)
    if not repo:
        raise ValueError("Use full repository name")
    return repo + "#" + n


def link(root, key, pane, pr, target):
    pr = canonical(pr)
    if target not in ("local", "stage", "production"):
        raise ValueError("Invalid delivery target")
    if pr.startswith("local#") != (target == "local"):
        raise ValueError("Invalid delivery target")
    with ledger(root) as db:
        r = owned(root, key, pane, db)
        if r["stage"] == "claim" or r["next"] < time.time():
            raise ValueError("Bind and reconcile before linking work")
        if any(other != key and active(v) and pr in v.get("required", {}) for other, v in db.items()):
            raise ValueError("Another outcome already owns this PR")
        required = r.setdefault("required", {})
        if pr in required and required[pr] != target:
            raise ValueError("Reconcile the change of destination first")
        if target != "local" and "local" in required.values():
            raise ValueError("Local proof cannot substitute for delivery")
        if target == "local" and (r.get("epic") or key.startswith("r-") or any(v != "local" for v in required.values())):
            raise ValueError("Local proof is restricted to standalone tests")
        required[pr] = target


def deployment(proof):
    import release_policy as policy

    if proof["target"] == "local":
        return
    repo, n = proof["pr"].split("#")
    pr = policy.github(f"repos/{repo}/pulls/{n}")
    if pr["head"]["sha"] != proof["head"] or not pr["merged"] or not pr.get("merge_commit_sha"):
        raise ValueError("PR not merged at the verified head")
    merge = pr["merge_commit_sha"]
    run_id = proof.get("deployment")
    if not re.fullmatch(r"[1-9]\d*", str(run_id or "")):
        raise ValueError("Provide the deployment run ID")
    run = policy.github(f"repos/{repo}/actions/runs/{run_id}")
    sha_ok = run["head_sha"] == merge
    if not sha_ok and run.get("head_sha") and run.get("conclusion") == "success":
        base_ref = (pr.get("base") or {}).get("ref") or "main"
        if run.get("head_branch") in (None, "", base_ref):
            cmp = policy.github(f"repos/{repo}/compare/{merge}...{run['head_sha']}?per_page=1")
            sha_ok = cmp.get("status") in ("ahead", "identical")
    if not sha_ok or run["conclusion"] != "success" or run.get("event") not in ("push", "workflow_run", "workflow_dispatch", "release"):
        raise ValueError("Deployment did not succeed on the merge commit (or a superseding main commit)")
    target = proof["target"]
    job = proof.get("job")
    if not re.fullmatch(r"[1-9]\d*", str(job or "")):
        raise ValueError("Provide a deployment job ID")
    result = policy.github(f"repos/{repo}/actions/jobs/{job}")
    label = result["name"].lower()
    env = r"\bprod(?:uction)?\b" if target == "production" else r"\bstag(?:e|ing)\b"
    if (
        str(result["run_id"]) != str(run_id)
        or result["conclusion"] != "success"
        or not re.search(env, label)
        or not re.search(r"wait|rollout|verify", label)
    ):
        raise ValueError("Missing successful deployment verification job for " + target)
    if proof.get("merge", merge) != merge:
        raise ValueError("Merge commit changed")
    proof["merge"] = merge


def validate_close(record):
    required = record.get("required", {})
    proofs = record.get("proofs", {})
    if not required or set(required) - set(proofs):
        raise ValueError("Verify all linked PRs first")
    for pr, target in required.items():
        proof = proofs[pr]
        if proof["target"] != target or proof["pr"] != pr:
            raise ValueError("Destination changed")
        deployment(proof)
        if target == "local":
            fresh = evidence(proof["base"], proof["proof_id"], pr, proof["checks"], proof["worktree"])
            if any(fresh[k] != proof[k] for k in ("head", "base", "proof_sha256")):
                raise ValueError("Local evidence changed")


def reconcile_merged(root=ROOT):
    """Auto-close active outcomes whose required PRs are all merged on GitHub."""
    closed = []
    with ledger(root) as db:
        for k, r in list(db.items()):
            if r.get("mode") != "owner" or not active(r):
                continue
            reqd = list((r.get("required") or {}).keys())
            if not reqd:
                continue
            pane = r.get("pane")
            stale_lease = (r.get("next") or 0) < (time.time() - 6 * 3600)
            if pane and not _pane_is_dead(pane) and not stale_lease:
                continue
            if k.startswith("epic-"):
                slug = k.removeprefix("epic-")
                ep_dir = root / "epics" / slug
                if not any((ep_dir / s).exists() for s in ("COMPLETE.json", "COMPLETE")):
                    continue
            all_merged = True
            for ref in reqd:
                if "#" not in ref:
                    all_merged = False
                    break
                repo, num = ref.split("#", 1)
                try:
                    out = subprocess.run(
                        ["gh", "pr", "view", num, "-R", repo, "--json", "state"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if out.returncode != 0 or json.loads(out.stdout).get("state") != "MERGED":
                        all_merged = False
                        break
                except (OSError, ValueError, subprocess.SubprocessError):
                    all_merged = False
                    break
            if all_merged:
                event(r, "reported", "merged-reconcile", 0, pane=r.get("pane"))
                close_request(root, k, note="adw-owner merged-reconcile: all linked PRs merged")
                closed.append(k)
    return closed


def _pane_is_dead(pane):
    """Return True if pane is absent from hc ls, not live, or just a bare shell."""
    try:
        out = subprocess.check_output(["hc", "ls", "--json"], text=True, timeout=8)
        terms = json.loads(out).get("terminals") or []
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        raise ValueError(f"Cannot verify pane liveness via hc ls: {e}")
    loc = location()
    target_host = pane.split("/", 1)[0] if "/" in pane else HUB_HOST
    if loc != HUB_HOST and target_host != loc:
        raise ValueError(f"Cannot verify liveness of {pane} from worker host {loc}; run from {HUB_HOST}")
    candidates = {pane, pane.removeprefix(f"{HUB_HOST}/"), pane.removeprefix(f"{loc}/")}
    hit = next((t for t in terms if t.get("address") in candidates), None)
    if not hit or hit.get("state") != "live":
        return True
    agent = (hit.get("agent") or "").strip().lower()
    return agent in ("", "zsh", "bash", "sh")


def release_dead_pane(root, key, ref, cancel=False, caller=None):
    """Release/close an active outcome whose bound pane is dead or bare shell."""
    ref = (ref or "").strip()
    if not ref:
        raise ValueError("Supply --ref with the release reason")
    with ledger(root) as db:
        if key not in db:
            raise ValueError("No outcome")
        r = db[key]
        if not active(r):
            raise ValueError(f"Outcome {key} is already {r.get('stage')}")
        bound = r.get("pane") or ""
        if bound and not _pane_is_dead(bound):
            raise ValueError(f"Bound pane {bound} is still a live agent; reconcile from that pane instead")
        reqd = list((r.get("required") or {}).keys())
        if reqd and not cancel:
            for pr_ref in reqd:
                if "#" not in pr_ref:
                    raise ValueError(f"Unmerged/invalid required ref {pr_ref}; pass --cancel to cancel instead")
                repo, num = pr_ref.split("#", 1)
                out = subprocess.run(
                    ["gh", "pr", "view", num, "-R", repo, "--json", "state"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                st = json.loads(out.stdout).get("state") if out.returncode == 0 else None
                if st not in ("MERGED", "CLOSED"):
                    raise ValueError(f"Linked PR {pr_ref} is still {st or 'unknown'}; pass --cancel to cancel instead")
        new_stage = "cancelled" if cancel else "reported"
        event(r, new_stage, f"dead-pane-release: {ref}", 0, pane=bound, released_by=caller or location())
        close_request(root, key, note=f"adw-owner {new_stage}: {ref}", status="dropped" if cancel else "done")
        return new_stage


def reopen_outcome(root, key, ref, pane=None, minutes=360, caller=None):
    """Hub-only: reopen a reported/cancelled outcome (optionally rebinding to a live pane)."""
    if location() != HUB_HOST:
        raise ValueError(f"adw-owner reopen is hub-only (run from {HUB_HOST})")
    ref = (ref or "").strip()
    if not ref:
        raise ValueError("Supply --ref with the reopen reason")
    with ledger(root) as db:
        if key not in db:
            raise ValueError("No outcome")
        r = db[key]
        if active(r):
            raise ValueError(f"Outcome {key} is already active ({r.get('stage')})")
        target_pane = (pane or r.get("pane") or "").strip()
        if not target_pane:
            raise ValueError("Supply --pane for reopened outcome")
        r["pane"] = target_pane
        r["box"] = target_pane.split("/", 1)[0] if "/" in target_pane else HUB_HOST
        try:
            import mux
            meta = json.loads(subprocess.check_output(["hc", "get", target_pane, "--json"], text=True, timeout=6))
            sid = mux.session_of(target_pane, meta)
            if sid:
                r["session"] = sid
        except Exception:
            pass
        r.pop("released_by", None)
        lease = max(30, int(minutes or 360))
        event(r, "progressing", ref, lease, pane=target_pane)
        if caller and r.get("history"):
            r["history"][-1]["reopened_by"] = caller
        return f"progressing pane={target_pane}"


def run():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "action",
        choices=[
            "cut", "link", "list", "show", "bind", "adopt", "reconcile",
            "progressing", "waiting", "verified", "reported", "scenario", "release", "reopen",
        ],
    )
    ap.add_argument("key", nargs="?")
    ap.add_argument("--ref")
    ap.add_argument("--epic")
    ap.add_argument("--minutes", type=int, default=60)
    ap.add_argument("--base")
    ap.add_argument("--checks")
    ap.add_argument("--pr")
    ap.add_argument("--deployment")
    ap.add_argument("--job")
    ap.add_argument("--target", choices=["local", "stage", "production"])
    ap.add_argument("--cancel", action="store_true")
    ap.add_argument("--pane")
    a = ap.parse_args()
    if a.action == "cut":
        print(cut(ROOT, a.key, a.ref))
        return
    if a.action == "list":
        for k, v in all_records().items():
            if v.get("mode") == "owner":
                print(k, v.get("pane"), v["stage"], v.get("ref"))
        return
    if a.action == "show":
        if a.key not in all_records():
            raise ValueError("No outcome")
        print(json.dumps(all_records()[a.key], indent=2))
        return
    if a.action == "release":
        if not a.key:
            raise ValueError("Supply the outcome ID")
        caller = (
            (location() + "/" + os.environ["HC_TERMINAL_ID"] if location() != HUB_HOST else os.environ["HC_TERMINAL_ID"])
            if os.environ.get("HC_TERMINAL_ID")
            else location()
        )
        st = release_dead_pane(ROOT, a.key, a.ref, cancel=a.cancel, caller=caller)
        print("Released", a.key, st)
        return
    if a.action == "reopen":
        if not a.key:
            raise ValueError("Supply the outcome ID")
        caller = (
            (location() + "/" + os.environ["HC_TERMINAL_ID"] if location() != HUB_HOST else os.environ["HC_TERMINAL_ID"])
            if os.environ.get("HC_TERMINAL_ID")
            else location()
        )
        st = reopen_outcome(ROOT, a.key, a.ref, pane=a.pane, minutes=a.minutes, caller=caller)
        print("Reopened", a.key, st)
        return
    pane = self_pane()
    if a.action == "adopt":
        import mux
        meta = json.loads(subprocess.check_output(["hc", "get", os.environ["HC_TERMINAL_ID"], "--json"], timeout=6))
        sid = mux.session_of(os.environ["HC_TERMINAL_ID"], meta)
        if not sid:
            raise ValueError("Need confirmed session")
        if not verified_legacy(ROOT, pane, sid, a.epic, a.key, meta):
            raise ValueError("Need matching worker registration or compatibility template")
        key = "epic-" + a.epic if a.epic else "job-" + check(a.key)
        adopt(ROOT, key, pane, a.key, sid, a.epic)
        print("Adopted", key, pane)
        return
    if a.action == "bind":
        info = json.loads(subprocess.check_output(["hc", "get", os.environ["HC_TERMINAL_ID"], "--json"], timeout=6))
        labels = info.get("labels", {})
        k = labels.get("adw.outcome")
        nonce = labels.get("adw.run")
        if not k or not nonce:
            records = record_for_pane(ROOT, pane)
            if len(records) == 1 and records[0][1].get("owner") == info.get("name"):
                k, r = records[0]
                owned(ROOT, k, pane, all_records())
                if r.get("session"):
                    import mux
                    if mux.session_of(os.environ["HC_TERMINAL_ID"], info) != r["session"]:
                        raise ValueError("Session mismatch")
                print("adopted", k, pane)
                return
            raise ValueError("No launch binding. Consult owner list before acting.")
        import mux
        attach(ROOT, k, nonce, pane, accepted=True, session=mux.session_of(os.environ["HC_TERMINAL_ID"], info))
        r = owned(ROOT, k, pane, all_records())
        agg_note = "low"
        try:
            import aggression
            agg_note = aggression.epic_level(r["epic"]) if r.get("epic") else "low"
            if r.get("epic") and aggression.git_dir(os.getcwd()):
                aggression.set_worktree(os.getcwd(), agg_note)
        except Exception:
            pass
        print("owner", k, pane, "epic", r.get("epic") or "-", "aggression", agg_note)
        return
    if not a.key:
        raise ValueError("Supply the outcome ID")
    if a.action == "scenario":
        from owner_scenario import challenge
        r = owned(ROOT, a.key, pane, all_records())
        if r["next"] <= time.time():
            raise ValueError("Reconcile expired ownership before scenario work")
        result = challenge(ROOT, a.key, sys.stdin.read(6001))
        update(ROOT, a.key, pane, "progressing", result.name, a.minutes)
        print(result)
        return
    if a.action == "verified" and not a.ref:
        raise ValueError("Need evidence reference")
    if a.checks and not re.fullmatch("[a-zA-Z0-9._-]{1,96}", a.checks):
        raise ValueError("Invalid check ID")
    proof = None
    if a.action in ("link", "verified"):
        pr = canonical(a.pr)
        record = owned(ROOT, a.key, pane, all_records())
        target = a.target or record.get("required", {}).get(pr) or ("local" if pr.startswith("local#") else None)
        if not target:
            raise ValueError("Set --target stage or production")
        link(ROOT, a.key, pane, pr, target)
        if a.action == "link":
            print("Linked", pr, target)
            return
        proof = evidence(a.base, a.ref, pr, a.checks)
        proof.update(target=target, deployment=a.deployment, job=a.job, proof_id=a.ref)
        deployment(proof)
    if a.action == "reported":
        record = owned(ROOT, a.key, pane, all_records())
        validate_close(record)
        proof = record["proofs"]
    update(ROOT, a.key, pane, a.action, a.ref, a.minutes, proof)
    print(a.key, a.action)


if __name__ == "__main__":
    try:
        run()
    except (ValueError, KeyError, subprocess.SubprocessError, OSError) as e:
        print("adw-owner:", e, file=sys.stderr)
        sys.exit(1)
