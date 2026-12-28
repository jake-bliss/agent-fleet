"""Read-only eligibility and exact review binding for First Mate's delegated goal releases."""
import hashlib
import json
import os
import re
import time

import owner
import release_policy as policy

# Configure per-app deployment workflow pins via ADW_GOAL_APPS_JSON (e.g. {"web": ["deploy-web.yml", "<sha>"]})
APPS = json.loads(os.environ.get("ADW_GOAL_APPS_JSON") or "{}")
CODE = re.compile(
    r"(?:apps/([a-z-]+)/(?:app|src|cmd|internal|pkg|packages|components|pages|styles|features|networking|hooks|utils|types|services|stores|contexts|providers|constants|helpers|__tests__|test|tests|spec|visual|e2e|fixtures|mocks|lib|bin|script|scripts|config|images|assets|docs|doc|public|db/seeds)/"
    r"|(?:packages|services|tooling)/([a-z0-9_-]+)/)[\w./@+\[\] -]+\.(?:rb|erb|slim|jbuilder|rake|go|sh|py|js|mjs|cjs|jsx|ts|tsx|css|scss|vue|html|json|ya?ml|md|sql|txt|svg|png|jpg|jpeg|webp|ico|gitkeep|gitignore|golden)"
    r"|apps/([a-z-]+)/(?:Gemfile(?:\.lock)?|package\.json|pnpm-lock\.yaml|next\.config\.[cm]?[jt]s|jest\.(?:setup|config)\.[cm]?[jt]s|vitest\.config\.[cm]?[jt]s|\.rubocop[^/]*\.ya?ml|[^/]+\.json)$"
    r"|(?:pnpm-lock\.yaml|package\.json)$"
    r"|scripts/[\w./@+\[\] -]+\.(?:rb|sh|py|js|mjs|ts|go|sql|json|ya?ml|md|txt)$"
    r"|(?:apps/([a-z-]+)/)?bin/[\w./-]+$"
    r"|manifests/(?:configs/)?stage/[\w./@+\[\] -]+\.(?:ya?ml|json|txt|md)$"
    r"|[\w./@+\[\] -]+\.md$"
)
# Hard boundaries that ALWAYS stay with the human's Decide Queue (never delegated):
# - DB migrations & schema changes
# - Prod manifests, infra, CI workflows, secrets/credentials
# - Auth / OAuth / password / crypto core
# - Harness / gate tooling & destructive purge/wipe scripts
HARD_BLOCK = re.compile(
    r"(^|/)db/(?:migrate|commerce_migrate)/"
    r"|(^|/)db/(?:schema\.rb|structure\.sql)$"
    r"|(^|/)manifests/(?!(?:configs/)?stage/)"
    r"|(^|/)(?:terraform|deploy|infra|\.github/workflows|secrets?|credentials?)/"
    r"|\.tf$|(^|/)\.env"
    r"|(?:^|/)(?:scripts|lib/tasks)/.*(?:purge|wipe|destruct|drop|backfill)"
    r"|oauth|password|access.?control|crypto|(?:^|/)(?:admin/auth|services/identity/auth)/"
    r"|prepush-gate|review-tier|review-receipt|goal_release|release_policy",
    re.I,
)
RISK = HARD_BLOCK


def require(ok, reason):
    if not ok:
        raise policy.Blocked("goal release: " + reason)


def component(paths):
    apps = set()
    require(bool(paths), "empty change set")
    for path in paths:
        match = CODE.fullmatch(path)
        app = (match.group(1) or match.group(3) or match.group(4)) if match else None
        pkg = match.group(2) if match else None
        is_app_test = bool(app) and bool(
            re.search(r"(?:^|/)(?:__tests__|tests?|spec)/|\.(?:test|spec)\.[jt]sx?$|_(?:test|spec)\.(?:rb|go)$", path)
        )
        valid_root = (
            (app in APPS)
            or (not APPS and bool(app))
            or is_app_test
            or bool(pkg)
            or path in ("pnpm-lock.yaml", "package.json")
            or path.lower().endswith(".md")
            or path.startswith(("scripts/", "bin/", "manifests/stage/", "manifests/configs/stage/"))
        )
        require(
            bool(match) and valid_root and ".." not in path and not HARD_BLOCK.search(path),
            f"hard-blocked or unclassified path ({path}). Use the specific decision route.",
        )
        if app in APPS:
            apps.add(app)
        elif pkg:
            apps.add("packages")
    return tuple(sorted(apps)) or ("docs",)


def review(root, repo, n, info, base, paths, goal, *, reviewed_base=None):
    """Re-evaluate live facts every time, including immediately before the write."""
    require(repo == policy.CORE and info["base"] == info["default_branch"] == "main", "core main only")
    apps = component(paths)
    raw_epic = (goal.get("epic") or "").strip()
    ref = f"{repo}#{n}"
    if raw_epic == "standalone":
        for path in (root / "asks").glob("d-*.json"):
            a = owner.read(path)
            if (repo, n) not in policy.ask_refs(a):
                continue
            if a.get("status") == "open" and (
                a.get("blocks") or a.get("class") in ("scope", "merge", "money", "auth", "irreversible", "customer-data", "prod-write")
            ):
                raise policy.Blocked("open decision " + path.stem)
            if a.get("class") in ("merge", "prod-write", "money", "auth", "irreversible", "customer-data") and a.get("status") == "answered":
                raise policy.Blocked("use the specific decision and its conditions " + path.stem)
        switch = policy.github(f"repos/{repo}/actions/variables/PROD_DEPLOY_ON_MERGE")["value"]
        require(switch == "true", "production route unconfirmed")
        pins = []
        for app in apps:
            if app in APPS:
                name, pin = APPS[app]
                require(
                    policy.github(f"repos/{repo}/contents/.github/workflows/{name}?ref={base}")["sha"] == pin,
                    f"deployment workflow changed ({name})",
                )
                pins.append(pin)
        data = ["standalone", ref, info["branch"], info["head"], reviewed_base or base, sorted(paths), pins, switch]
        digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        if "confirmation" in goal:
            require(goal["confirmation"] == digest, "preview changed. Recheck alignment.")
            for field in ("alignment", "rollback"):
                require(re.fullmatch(r"[^\r\n]{12,480}", (goal.get(field) or "").strip()), "record " + field)
        return digest
    epic = owner.check(raw_epic)
    folder = owner.validate_epic(root, epic)
    registry = owner.all_records(root)
    now = time.time()

    def _eligible_owner(k, r):
        if not isinstance(r, dict) or r.get("mode") != "owner":
            return False
        if r.get("stage") not in ("progressing", "waiting") or (r.get("next") or 0) <= now:
            return False
        if r.get("pane", "").split("/")[0] not in owner.WORKERS:
            return False
        if r.get("required", {}).get(ref) not in ("production", "stage"):
            return False
        if k == "epic-" + epic:
            return r.get("epic") == epic
        return k.startswith("job-") and r.get("epic") in (None, "", epic)

    matches = [(k, r) for k, r in registry.items() if _eligible_owner(k, r)]
    require(len(matches) == 1, "ambiguous owner" if len(matches) > 1 else "bind the active owner and its deliverable")
    key, record = matches[0]
    require(not any(k != key and owner.active(r) and ref in r.get("required", {}) for k, r in registry.items()), "ambiguous owner")
    ready = owner.read(folder / "READY.json", {})
    cut = owner.read(folder / "approved-cut.json", {})
    has_direction = bool(cut.get("decision") or (ready.get("by") == policy.APPROVER and ready.get("ready_at")))
    if not has_direction:
        for ap in (root / "asks").glob("d-*.json"):
            a = owner.read(ap, {})
            if a.get("epic") == epic and a.get("status") == "answered" and (a.get("answer") or {}).get("by") == policy.APPROVER:
                has_direction = True
                break
    require(has_direction, "no recorded operator direction")
    plan = (folder / "plan.md").read_bytes()
    require(plan.strip() and b"(fill at Frame gate)" not in plan, "missing plan")
    graph = owner.read(folder / "graph.json")
    segments = graph["segments"]
    segments = list(segments.values()) if isinstance(segments, dict) else segments
    linked = [s for s in segments if (repo, n) in policy.graph_refs(graph, s)]
    done = {s.get("id") for s in segments if s.get("status") in ("merged", "done")}
    require(linked, "PR absent from the approved goal graph")
    for seg in linked:
        require(
            seg.get("id")
            and seg.get("status") == "pr-open"
            and not seg.get("hold_merge")
            and (not seg.get("branch") or seg["branch"] == info["branch"])
            and set(seg.get("deps") or seg.get("depends_on") or []) <= done,
            "segment on hold, changed or prerequisites incomplete",
        )
    for path in (root / "asks").glob("d-*.json"):
        a = owner.read(path)
        if (repo, n) not in policy.ask_refs(a):
            continue
        if a.get("status") == "open" and (
            a.get("blocks") or a.get("class") in ("scope", "merge", "money", "auth", "irreversible", "customer-data", "prod-write")
        ):
            raise policy.Blocked("open decision " + path.stem)
        if a.get("class") in ("merge", "prod-write", "money", "auth", "irreversible", "customer-data") and a.get("status") == "answered":
            raise policy.Blocked("use the specific decision and its conditions " + path.stem)
    switch = policy.github(f"repos/{repo}/actions/variables/PROD_DEPLOY_ON_MERGE")["value"]
    require(switch == "true", "production route unconfirmed")
    pins = []
    for app in apps:
        if app in APPS:
            name, pin = APPS[app]
            require(
                policy.github(f"repos/{repo}/contents/.github/workflows/{name}?ref={base}")["sha"] == pin,
                f"deployment workflow changed ({name})",
            )
            pins.append(pin)
    decisions = folder / "decisions.md"
    require(decisions.is_file() and decisions.stat().st_size, "missing direction history")
    data = [
        key,
        record["pane"],
        record.get("session"),
        ref,
        info["branch"],
        info["head"],
        reviewed_base or base,
        sorted(paths),
        linked,
        ready,
        cut,
        hashlib.sha256(plan).hexdigest(),
        pins,
        switch,
    ]
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    if "confirmation" in goal:
        require(goal["confirmation"] == digest, "preview changed. Recheck alignment.")
        for field in ("alignment", "rollback"):
            require(re.fullmatch(r"[^\r\n]{12,480}", (goal.get(field) or "").strip()), "record " + field)
    return digest
