"""Shared release decision inputs. No GitHub writes or state mutation in this module."""
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

CORE = os.environ.get("ADW_CORE_REPO", "owner/repo")
APPROVER = os.environ.get("ADW_APPROVER", "human")
STAGE = {}
ENGINEERING_REPOS = tuple(
    x.strip().lower()
    for x in os.environ.get("ADW_ENGINEERING_REPOS", "").split(",")
    if x.strip()
)
SENSITIVE = re.compile(
    r"(^|/)(\.github|manifests|infra|deploy|migrate|migrations|terraform|secrets?|permissions?|policies|workflows)(/|$)|auth|credential|payment|billing|money|\.tf$",
    re.I,
)
REPO = re.compile(r"^[a-z0-9_.-]+/[a-z0-9_.-]+$")
REF = re.compile(r"(?:(?:https://github.com/)?([\w.-]+(?:/[\w.-]+)?)(?:/pull/|#)|#)?(\d+)/?$", re.I)


class Blocked(ValueError):
    pass


def github(path):
    result = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=25)
    if result.returncode:
        raise Blocked("GitHub metadata unavailable. Retry inspection before release.")
    return json.loads(result.stdout)


def slug(value):
    s = str(value or "").lower()
    if s in ("core", "main-repo", CORE.split("/")[-1].lower()):
        return CORE
    return s if REPO.fullmatch(s) else None


def refs(value, default=None):
    if isinstance(value, (tuple, list)):
        return set().union(*(refs(v, default) for v in value))
    out = set()
    for part in re.split(r"[,\s]+", str(value or "")):
        m = REF.fullmatch(part)
        if m:
            repo = m[1] or default
            out.add((slug(repo) or (str(repo).lower() if repo else None), int(m[2])))
    return out


def graph_refs(g, seg):
    repo = seg.get("github") or g.get("github") or seg.get("repo") or g.get("repo")
    return refs(seg.get("pr"), repo) | refs(seg.get("prs"), repo)


def ask_refs(a):
    bound = a.get("target")
    if isinstance(bound, dict) and bound.get("repository") and bound.get("number"):
        return {(bound["repository"].lower(), int(bound["number"]))}
    text = " ".join(str(a.get(f) or "") for f in ("title", "blocks"))
    text += " " + " ".join(str(o.get("label", "")) for o in a.get("options") or [])
    out = refs(a.get("pr"), a.get("github") or a.get("repo") or CORE)
    if not out and not re.search(r"#\d+|/pull/\d+", text):
        text += " " + " ".join(str(a.get(f) or "") for f in ("context", "note", "body"))
    non_pr = re.compile(
        r"\b(?:refund|order|invoice|return|ticket|item|customer|member|payment|card|row|pulse|monday|issue|case|batch|shipment|subscription|autoship|charge|credit|wallet|account|user|payout|line|step|part|wave|phase|round|pass|attempt)\s*$",
        re.I,
    )
    for match in re.finditer(r"(?<![\w./-])(?:https://github.com/[\w.-]+/[\w.-]+/pull/|(?:[\w.-]+(?:/[\w.-]+)?)?#)\d+\b", text):
        if match[0].startswith("#") and non_pr.search(text[max(0, match.start() - 24):match.start()]):
            continue
        out.update(refs(match[0], a.get("github") or a.get("repo") or CORE))
    return out


def holds(root, repo, n, branch):
    if any((root / f).exists() for f in ("PAUSED", "PAUSED.json")):
        raise Blocked("fleet paused")
    import owner

    registry = owner.all_records(root)
    asks = {}
    for f in (root / "asks").glob("d-*.json"):
        a = json.loads(f.read_text())
        asks[f.stem] = a
        if (
            a.get("status") == "open"
            and (repo, n) in ask_refs(a)
            and (a.get("class") in ("merge", "scope", "prod-write", "money", "auth", "customer-data", "irreversible") or a.get("blocks"))
        ):
            raise Blocked("open decision " + f.stem)
    allowed_by = (APPROVER, f"relay:{APPROVER}")
    for p in (root / "epics").glob("*/graph.json"):
        g = json.loads(p.read_text())
        segs = g["segments"]
        for s in (segs.values() if isinstance(segs, dict) else segs):
            ids = graph_refs(g, s)
            matches = (repo, n) in ids or (None, n) in ids
            if not matches and not (branch and s.get("branch") == branch and slug(s.get("github") or g.get("github") or g.get("repo")) in (None, repo)):
                continue
            if any((p.parent / x).exists() for x in ("PAUSED", "PAUSED.json", "COMPLETE", "COMPLETE.json")):
                raise Blocked("paused or closed epic " + p.parent.name)
            for key, r in registry.items():
                if r.get("epic") != p.parent.name or r.get("mode") != "owner" or not owner.active(r):
                    continue
                owner.validate_cut(root, p.parent.name)
                if r.get("stage") == "claim" or r["next"] < time.time():
                    raise Blocked("reconcile owner " + key)
                if f"{repo}#{n}" not in r.get("required", {}):
                    raise Blocked("link PR to owner " + key + " before release")
            hold = s.get("hold_merge")
            if hold:
                a = asks.get(str(hold), {})
                answer = a.get("answer") or {}
                if a.get("status") != "answered" or answer.get("by") not in allowed_by:
                    raise Blocked("explicit hold " + str(hold))
                yield str(hold)
            for aid in re.findall(r"d-[a-f0-9]{6}", str(s.get("note", ""))):
                if asks.get(aid, {}).get("status") == "open":
                    raise Blocked("open segment decision " + aid)


def metadata(repo, n, info, *, monitor=False):
    if not REPO.fullmatch(repo) or not str(n).isdigit():
        raise Blocked("invalid target")
    path = f"repos/{repo}/pulls/{n}"

    def read():
        v = github(path)
        if (
            v["state"] != "open"
            or v["draft"]
            or v["head"]["sha"] != info["head"]
            or v["base"]["ref"] != info["base"]
            or v["base"]["repo"]["full_name"].lower() != repo
        ):
            raise Blocked("PR changed or draft. Refresh first.")
        info["head_repo"] = ((v["head"].get("repo") or {}).get("full_name") or "").lower()
        if monitor:
            arm = v.get("auto_merge") or {}
            if arm.get("merge_method", "").lower() != "squash":
                raise Blocked("managed auto-merge changed")
        elif v.get("auto_merge"):
            raise Blocked("existing GitHub auto-merge. Reconcile before proceeding.")
        return v["base"]["sha"], v["changed_files"]

    base, count = read()
    if not 0 < count <= 3000:
        raise Blocked("incomplete file inventory")
    changes = []
    for page in range(1, (count + 99) // 100 + 1):
        changes.extend(github(path + f"/files?per_page=100&page={page}"))
    if len(changes) != count or read() != (base, count):
        raise Blocked("file inventory changed or incomplete")
    paths = set()
    for row in changes:
        paths.add(row["filename"])
        if row.get("status") == "renamed":
            paths.add(row["previous_filename"])
    if not all(isinstance(p, str) and p for p in paths):
        raise Blocked("invalid file inventory")
    return base, paths


def destination(repo, info, base, paths):
    if not info.get("base") or info["base"] != info.get("default_branch"):
        raise Blocked("unknown or non-default destination")
    if repo.lower() in ENGINEERING_REPOS:
        return "engineering"
    if repo != CORE or info["base"] != "main":
        return "production-capable"
    if paths and all(p.startswith(("manifests/stage/", "manifests/configs/stage/")) and ".." not in p for p in paths):
        return "stage"
    workflows = set()
    for path in paths:
        match = next((wf for prefix, wf in STAGE.items() if path.startswith(prefix)), None)
        if not match or SENSITIVE.search(path):
            return "production-capable"
        workflows.add(match)
    if not workflows:
        raise Blocked("no component")
    switch = github("repos/" + repo + "/actions/variables/PROD_DEPLOY_ON_MERGE")
    if switch.get("value") != "false":
        return "production-capable"
    for name, digest in workflows:
        wf_info = github(f"repos/{repo}/contents/.github/workflows/{name}?ref={base}")
        if wf_info.get("sha") != digest:
            raise Blocked("unreviewed deployment workflow")
    return "stage"


def grant(ask, repo, n, head, environment, carried=False):
    """Structured or clear-language ship options. Preserves human notes, timing, and extra conditions."""
    a = ask.get("answer") or {}
    chosen = [o["label"] for o in ask.get("options", []) if o.get("key") == a.get("choice")]
    allowed_by = (APPROVER, f"relay:{APPROVER}")
    if (
        ask.get("status") != "answered"
        or len(chosen) != 1
        or a.get("by") not in allowed_by
        or (a.get("by") == f"relay:{APPROVER}" and not (a.get("relay") or "").strip())
    ):
        raise Blocked("a verified merge decision is required")
    bound = ask.get("target")
    if bound and (bound["repository"] != repo or bound["number"] != n or (bound["head"] != head and not carried)):
        raise Blocked("decision binding changed")
    label = chosen[0].strip()
    low_lbl = label.lower()
    refuse = bool(re.search(r"\b(?:hold|cancel|wait|reject|stop|don't|do not|fix first|block|scrap|close)\b", low_lbl))
    if ask.get("class") != "merge":
        explicit_ship = (
            bool(re.search(r"\b(?:ship|merge|land|release)\b", low_lbl))
            and bool(re.match(r"^(?:ship|merge|arm\s*(?:&|and)\s*merge|approve|yes|accept|land|release|go ahead)\b", low_lbl))
            and not refuse
        )
        if not explicit_ship:
            raise Blocked("a verified merge decision is required")
    note_txt = (a.get("note") or "").strip()
    if note_txt and re.search(
        r"\b(?:hold|wait|don't|do not|only if|unless|stop|block|fix first|check first|not yet|pause|cancel|reject|after we|before we)\b",
        note_txt,
        re.I,
    ):
        raise Blocked("conditions in human note require First Mate reconciliation")
    m = re.fullmatch(
        r"ship ([\w.-]+(?:/[\w.-]+)?)#(\d+)@([0-9a-f]{7,40})(?: (production|stage|engineering))?(?: after=([0-9]+))?(?: until=([0-9]+))?",
        label,
        re.I,
    )
    if m:
        if slug(m[1]) != repo or int(m[2]) != n or not (head.startswith(m[3]) or carried):
            raise Blocked("wrong target or nonstandard conditions. Reconcile with First Mate.")
        target = (m[4] or "").lower()
        if environment == "production-capable" and (target != "production" or len(m[3]) != 40):
            raise Blocked("requires explicit production effect, never scope approval")
        if target and target != environment.split("-")[0]:
            raise Blocked("destination differs from approval")
        if not int(m[5] or 0) <= time.time() < int(m[6] or 2**62):
            raise Blocked("outside authorized window")
        return label
    approve_ok = bool(re.match(r"^(?:ship|merge|arm\s*(?:&|and)\s*merge|approve|yes|accept|land|release|go ahead)\b", low_lbl)) and not refuse
    names_num = bool(re.search(rf"(?:#|\b){n}\b", label + " " + (ask.get("title") or "")))
    if not (approve_ok and (bound or names_num)):
        raise Blocked("wrong target or nonstandard conditions. Reconcile with First Mate.")
    return label


def proof_record(path, head, base):
    if path.is_symlink() or path.resolve() != path.absolute():
        raise Blocked("unsafe evidence path")
    body = path.read_text()
    has_head = bool(head and (head in body or head[:7] in body))
    has_pass = bool(re.search(r"(?im)(^Result:\s*PASS\b|\b(passed|0 failed|OK|PASS)\b)", body))
    has_cmd = bool(
        re.search(r"(?im)(^Command:\s*\S|`|\b(test|spec|pytest|unittest|go test|vitest|pnpm|bundle exec|rubocop|eslint|tsc)\b)", body)
    )
    if not (has_head and has_pass and has_cmd):
        raise Blocked("evidence.md needs current HEAD sha (7+ chars), verification command, and passing result")
    return dict(head=head, base=base, digest=hashlib.sha256(body.encode()).hexdigest(), version=1)
