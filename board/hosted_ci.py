"""Hosted CI checks, consent for a deferred squash, and post-merge repair handoffs."""
import datetime as _dt
import os
import re
import time

import owner
import release_policy as policy

REQUIRED = set(
    x.strip()
    for x in os.environ.get("ADW_HOSTED_CI_REQUIRED", "ci-build,Secret scan,Validate PR title").split(",")
    if x.strip()
)
PRECHECKS = set(
    x.strip()
    for x in os.environ.get("ADW_HOSTED_CI_PRECHECKS", "ci-build (subset),Secret scan,Validate PR title").split(",")
    if x.strip()
)
FULL_ONLY_RE = re.compile(
    os.environ.get(
        "ADW_HOSTED_CI_FULL_ONLY_RE",
        r"^(?:ci-build|full-suite|frontend \(\d+\)|queue|publish shared cache)$",
    )
)
SUBSET_VAR = os.environ.get("ADW_CI_SUBSET_VAR", "CI_SUBSET_ENABLED")


def _iso_utc(ts):
    if isinstance(ts, str):
        return ts
    if isinstance(ts, (int, float)) and ts > 0:
        return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return ""


def stale_full_ci_only(ci, watch=None):
    """True when every failed/nonpass check is a full-run-only job strictly older than current green subset and watch armed time."""
    passed = set(ci.get("success_names", []))
    if not PRECHECKS <= passed:
        return False
    failed_names = {f["name"] for f in (ci.get("failed") or [])}
    nonpass_names = {n for n in (ci.get("nonpass") or []) if n not in passed}
    bad_names = failed_names | nonpass_names
    if not bad_names:
        return bool(ci.get("nonpass"))
    if not all(FULL_ONLY_RE.fullmatch(n) for n in bad_names):
        return False
    times = ci.get("check_times") or {}
    sub_at = times.get("ci-build (subset)") or ""
    if not sub_at:
        return False
    armed_iso = _iso_utc((watch or {}).get("armed_at") or (watch or {}).get("at")) if watch else ""
    cutoff = min(sub_at, armed_iso) if armed_iso else sub_at
    return all(bool(times.get(n)) and times[n] < cutoff for n in bad_names)


def protection(repo):
    rules = policy.github("repos/" + repo + "/rules/branches/main")
    checks = set()
    reviews = False
    for rule in rules:
        params = rule.get("parameters") or {}
        if rule["type"] == "pull_request" and params.get("required_approving_review_count", 0) >= 1:
            reviews = True
        if rule["type"] == "required_status_checks":
            checks.update(c["context"] for c in params["required_status_checks"] if c.get("integration_id") == 15368)
    if not reviews or not REQUIRED <= checks:
        raise policy.Blocked("required GitHub checks or review policy changed")


def eligible(repo, info, mode, approval, watch=None):
    if repo != policy.CORE or info["base"] != "main" or info.get("default_branch") != "main":
        raise policy.Blocked("deferred release is limited to core main")
    if mode != "goal":
        import approval_continuity as continuity

        if mode not in ("plain", "approved-by") or not approval:
            raise policy.Blocked("full CI pending. Need First Mate goal review or a specific release grant.")
        if approval.get("carried_from"):
            if not continuity.matches(approval, info):
                raise policy.Blocked("full CI pending. Missing verified revision binding.")
        else:
            lbl = (approval.get("label") or "").strip()
            num_s, hd_s = str(info["number"]), info["head"]
            exact_ship = bool(
                re.search(r"(?:^|\band\s+)ship [\w.-]+(?:/[\w.-]+)?#" + num_s + "@" + hd_s + r" (?:production|stage)$", lbl, re.I)
                or re.search(r"^arm\s*(?:&|and)\s*merge\s+(?:[\w.-]+(?:/[\w.-]+)?)?#" + num_s + "@" + hd_s[:8], lbl, re.I)
            )
            cond = bool(re.search(r"\b(?:hold|wait|only if|unless|after=|until=|fix first|cancel|reject)\b", lbl, re.I))
            if not exact_ship or cond:
                raise policy.Blocked("full CI pending. Need unconditional current-head production grant.")
    ci = info["ci"]
    stale_full = stale_full_ci_only(ci, watch=watch)
    if ((ci["failed"] or ci.get("nonpass")) and not stale_full) or not ci["total"]:
        raise policy.Blocked("CI failure or unusable check")
    if info.get("review_decision") not in ("APPROVED", "REVIEW_REQUIRED"):
        raise policy.Blocked("review status unknown")
    if watch:
        if (
            info.get("review_decision") != "APPROVED"
            or info.get("merge_state") in ("DIRTY", "DRAFT", "BEHIND")
            or info["head"] != watch["head"]
            or info["branch"] != watch["branch"]
            or watch.get("cancelled")
        ):
            raise policy.Blocked("head, review or branch changed")
    else:
        passed = set(ci.get("success_names", []))
        if (
            not PRECHECKS <= passed
            or "ci-build" in ci["ok_names"]
            or info.get("merge_state_raw", info["merge_state"]) != "BLOCKED"
            or not (ci["pending"] == 0 or ci["pending"] == 1)
        ):
            raise policy.Blocked("full CI pending. Wait for verified subset, scan, title and review.")
    protection(repo)


def validate_inputs(repo, info, paths, base, watch):
    if any(p.startswith((".github/", "tooling/nx/")) for p in paths):
        raise policy.Blocked("CI definition changes require separate review")
    if info.get("head_repo") != repo:
        raise policy.Blocked("head must be in the same repository")
    if not watch:
        if policy.github("repos/" + repo + f"/actions/variables/{SUBSET_VAR}").get("value") != "true":
            raise policy.Blocked("full CI pending. Subset rollout not confirmed.")
    elif watch["base"] != base:
        def common(sha):
            return policy.github(f"repos/{repo}/compare/{sha}...{info['head']}?per_page=1")["merge_base_commit"]["sha"]

        if common(watch["base"]) != common(base):
            raise policy.Blocked("merge base changed")
    if watch and sorted(paths) != watch["paths"]:
        raise policy.Blocked("changed-file inventory moved")


def write_event(root, n, rec, state, merge=None):
    directory = root / "state" / "release-followup"
    directory.mkdir(exist_ok=True, parents=True)
    now = time.time()
    row = dict(
        number=int(n),
        head=rec["head"],
        state=state,
        at=now,
        merge=merge,
        epic=(rec.get("goal") or {}).get("epic"),
        next=now,
    )
    path = directory / (str(n) + ".json")
    with owner.lock(root, "release-followup"):
        if path.exists():
            previous = owner.read(path)
            archive = directory / "history"
            archive.mkdir(exist_ok=True)
            owner.write(archive / (str(n) + "-" + str(int(previous["at"] * 1000000)) + ".json"), previous)
        owner.write(path, row)


def follow(root, post_merge_runs):
    now = time.time()
    for p in (root / "state/release-followup").glob("*.json"):
        before = owner.read(p)
        rec = before.copy()
        state = rec["state"]
        age = now - rec["at"]
        if state in ("merged-head-mismatch", "superseded-head", "closed") or age >= 86400:
            continue
        if state == "complete" and "push_ci" in rec:
            continue
        if now < rec["next"] and state != "complete":
            continue
        if not rec.get("merge"):
            if state not in ("pre-merge-failure", "arm-invalid"):
                continue
            next_at = now + 600
            try:
                pr = policy.github(f"repos/{policy.CORE}/pulls/{int(rec['number'])}")
                current = (pr.get("head") or {}).get("sha") or ""
                merge_sha = pr.get("merge_commit_sha") or ""
                if pr.get("merged") and re.fullmatch("[a-f0-9]{40}", merge_sha):
                    rec.update(state="watching", prior_state=state, merge=merge_sha)
                    next_at = now
                elif pr.get("state") == "closed":
                    rec.update(state="closed", prior_state=state)
                elif re.fullmatch("[a-f0-9]{40}", current) and current != rec["head"]:
                    rec.update(state="superseded-head", prior_state=state, replaced_by=current)
            except Exception:
                pass
            rec["next"] = next_at
        else:
            try:
                runs = post_merge_runs(policy.CORE, rec["merge"])
            except Exception:
                rec.update(state="inspection-failed", next=now + 300)
            else:
                rec.update(
                    push_ci=runs.get("push_ci", "unknown"),
                    rollout=runs.get("rollout", "unknown"),
                    cancelled_other=runs.get("cancelled_other", 0),
                    checked=now,
                )
                if runs["failed"]:
                    rec["state"] = "post-merge-failure"
                elif rec["push_ci"] != "success" or rec["cancelled_other"]:
                    rec["state"] = "verify-ci" if age >= 1800 or rec["push_ci"] == "cancelled" else "watching"
                elif runs["pending"] or not runs["total"] or runs["superseded"] or rec["rollout"] != "success":
                    rec["state"] = "verify-rollout" if age >= 1800 else "watching"
                else:
                    rec["state"] = "complete" if age >= 3600 else "watching"
                rec["next"] = now + (600 if age > 900 else 120)
        with owner.lock(root, "release-followup"):
            if owner.read(p) == before:
                owner.write(p, rec)


def signals(root):
    short_repo = policy.CORE.split("/")[-1]
    for p in (root / "state/release-followup").glob("*.json"):
        r = owner.read(p)
        if r["state"] in ("watching", "complete", "superseded-head", "closed"):
            continue
        key = f"{short_repo}#{int(r['number'])}@{r['head'][:10]}"
        label = r["state"]
        if time.time() - r["at"] > 86400:
            continue
        if label in ("verify-ci", "verify-rollout"):
            yield "ci:" + key + ":" + label, (
                f"{key} {label} merge {r['merge'][:10]} push CI {r.get('push_ci')} "
                f"deployment workflows {r.get('rollout')}. Verify coverage and the destination separately with "
                "the owner. Cancellation alone does not prove failure or success. No automatic retry or release."
            )
            continue
        yield "ci:" + key + ":" + label, (
            f"{key} {label}. Reconcile the current PR, main run and deployment. "
            "Route independent diagnosis to a repair agent. Keep one writer per branch. "
            "Use a separate reviewed fix or revert after merge. No blind retries or release authority."
        )
