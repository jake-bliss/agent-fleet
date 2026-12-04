"""Deterministic ephemeral stage-worker state machine + cgroup runner + automated revert-check."""
import json, os, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path
from . import crypto, db

SCRIPTS = Path(os.environ.get("ADW_BIN_DIR") or Path.home() / ".local/bin")
TIME_BIN = "/usr/bin/time"


def has_systemd_user() -> bool:
    if not shutil.which("systemd-run") or os.environ.get("ADW_NO_CGROUP"):
        return False
    r = subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True, text=True)
    return r.returncode in (0, 1) and r.stdout.strip() in ("running", "degraded")


def run_cgroup_stage(cmd: list[str], cwd: str | Path, mem_high: str = "3G", mem_max: str = "4.5G",
                     timeout_s: int = 1800, env: dict | None = None) -> dict:
    """Run one ephemeral stage process inside a systemd memory cgroup and measure wall time + peak RSS MB."""
    full_cmd = list(cmd)
    if sys.platform == "linux" and Path(TIME_BIN).is_file():
        full_cmd = [TIME_BIN, "-f", "ADW_MAXRSS_KB=%M"] + full_cmd
    if has_systemd_user():
        full_cmd = [
            "systemd-run", "--user", "--scope", "--quiet",
            "-p", f"MemoryHigh={mem_high}", "-p", f"MemoryMax={mem_max}",
            "--",
        ] + full_cmd

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(full_cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout_s, env=env)
        rc = proc.returncode
        out, err = proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        rc = 124
        out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        err = ((exc.stderr or "") if isinstance(exc.stderr, str) else "") + f"\ntimeout after {timeout_s}s"
    wall_s = round(time.perf_counter() - t0, 3)

    peak_rss_mb = 0.0
    m = re.search(r"ADW_MAXRSS_KB=(\d+)", err)
    if m:
        peak_rss_mb = round(int(m.group(1)) / 1024.0, 1)
        err = re.sub(r"\n?ADW_MAXRSS_KB=\d+\n?", "\n", err).strip()
    return {"rc": rc, "wall_s": wall_s, "peak_rss_mb": peak_rss_mb, "stdout": out, "stderr": err}


def diff_stats(worktree: str | Path, base_ref: str = "origin/main") -> dict:
    wt = str(worktree)
    mb = subprocess.check_output(["git", "-C", wt, "merge-base", "HEAD", base_ref], text=True).strip()
    head = subprocess.check_output(["git", "-C", wt, "rev-parse", "HEAD"], text=True).strip()
    numstat = subprocess.check_output(["git", "-C", wt, "diff", "--numstat", f"{mb}..{head}"], text=True)
    app_lines = test_lines = 0
    test_files, app_files = [], []
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or parts[0] == "-":
            continue
        added = int(parts[0])
        path = parts[2]
        is_test = bool(re.search(r"(^|/)(test|tests|spec|__tests__)/|(^|/)test_[^/]+\.py$|(_test\.rb|_spec\.rb|\.test\.[jt]sx?|\.spec\.[jt]sx?)$", path))
        if is_test:
            test_lines += added
            test_files.append(path)
        else:
            app_lines += added
            app_files.append(path)
    ratio = round(test_lines / app_lines, 2) if app_lines > 0 else 0.0
    return {
        "merge_base": mb, "head": head, "app_lines": app_lines, "test_lines": test_lines,
        "total_added": app_lines + test_lines, "test_app_ratio": ratio,
        "test_files": test_files, "app_files": app_files,
    }


def revert_check(worktree: str | Path, base_ref: str = "origin/main", test_cmd_fn=None) -> dict:
    """Mechanized revert-check: reverse-apply non-test diff in a scratch detached worktree and verify changed tests FAIL."""
    stats = diff_stats(worktree, base_ref)
    if not stats["app_files"] or not stats["test_files"]:
        return {"ok": True, "skipped": True, "reason": "no app+test pair in diff", **stats}

    wt = str(worktree)
    app_patch = subprocess.check_output(
        ["git", "-C", wt, "diff", f"{stats['merge_base']}..{stats['head']}", "--"] + stats["app_files"],
        text=True,
    )
    scratch = tempfile.mkdtemp(prefix="adw-revchk-")
    try:
        subprocess.run(["git", "-C", wt, "worktree", "add", "--detach", "--quiet", scratch, stats["head"]], check=True)
        ap = subprocess.run(["git", "-C", scratch, "apply", "-R"], input=app_patch, text=True, capture_output=True)
        if ap.returncode != 0:
            return {"ok": False, "error": f"reverse apply failed: {ap.stderr.strip()[:200]}", **stats}
        if test_cmd_fn is None:
            return {"ok": True, "reverted_cleanly": True, "note": "pass test_cmd_fn to execute changed test files", **stats}
        passed_without_app = []
        failed_as_expected = []
        for tf in stats["test_files"]:
            cmd = test_cmd_fn(tf)
            if not cmd:
                continue
            res = run_cgroup_stage(cmd, cwd=scratch, timeout_s=300)
            if res["rc"] == 0:
                passed_without_app.append(tf)
            else:
                failed_as_expected.append(tf)
        return {
            "ok": len(passed_without_app) == 0,
            "passed_without_app": passed_without_app,
            "failed_as_expected": failed_as_expected,
            **stats,
        }
    finally:
        subprocess.run(["git", "-C", wt, "worktree", "remove", "--force", scratch], capture_output=True)
        shutil.rmtree(scratch, ignore_errors=True)


def needs_second_review(tier: str, total_added: int) -> bool:
    """Empirically backtested cascade rule (5,466 shared SHAs): 2nd review ONLY after Codex passes AND (high/flag-check OR >500 lines)."""
    return tier in ("high", "flag-check") or total_added > 500


def run_review_cascade(conn, seg_id: str, repo: str, branch: str, worktree: str | Path,
                       base_ref: str = "origin/main", tier: str = "med",
                       dry_run: bool = False, hub_key_bytes: bytes | None = None) -> dict:
    """Execute serial Codex-first review -> conditional detached Neon review, recording hub-signed receipts + pilot metrics."""
    stats = diff_stats(worktree, base_ref)
    head = stats["head"]
    t = db.now()
    conn.execute(
        "INSERT OR REPLACE INTO segments(id,epic,repo,branch,worktree,head_sha,tier,status,mode,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (seg_id, seg_id.split("/")[0], repo, branch, str(worktree), head, tier, "codex_review", "ephemeral", t, t),
    )

    if dry_run:
        second = needs_second_review(tier, stats["total_added"])
        return {
            "dry_run": True, "segment": seg_id, "head": head, "tier": tier,
            "stats": stats, "plan": ["codex_review"] + (["second_review(detached-neon)"] if second else ["skip_second_review(cascade)"]),
        }

    # Stage 1: Codex-first (always, inside cgroup)
    codex_bin = str(SCRIPTS / "codex-review")
    c_res = run_cgroup_stage([codex_bin, "diff", str(worktree), "--base", base_ref], cwd=worktree)
    c_verdict = "pass" if c_res["rc"] == 0 else "fail"
    db.log_pilot_stage(conn, seg_id, "ephemeral", "codex_review", model="codex",
                       wall_s=c_res["wall_s"], peak_rss_mb=c_res["peak_rss_mb"], exit_code=c_res["rc"])
    _record_signed_receipt(conn, repo, branch, head, "codex", c_verdict, c_res["wall_s"], f"hub-{int(t)}", hub_key_bytes)

    if c_verdict != "pass":
        conn.execute("UPDATE segments SET status='fix', rounds=rounds+1, wall_s=wall_s+?, peak_rss_mb=MAX(peak_rss_mb,?), updated_at=? WHERE id=?",
                     (c_res["wall_s"], c_res["peak_rss_mb"], db.now(), seg_id))
        return {"status": "fix", "codex": c_verdict, "second_review": "skipped_codex_failed", "codex_wall_s": c_res["wall_s"]}

    # Stage 2: Conditional detached Neon review (only if high tier or >500 lines)
    if not needs_second_review(tier, stats["total_added"]):
        _record_signed_receipt(conn, repo, branch, head, "neon", "skip", 0.0, f"cascade-{int(t)}", hub_key_bytes)
        conn.execute("UPDATE segments SET status='push', wall_s=wall_s+?, peak_rss_mb=MAX(peak_rss_mb,?), updated_at=? WHERE id=?",
                     (c_res["wall_s"], c_res["peak_rss_mb"], db.now(), seg_id))
        return {"status": "push", "codex": "pass", "second_review": "skipped_cascade_policy", "codex_wall_s": c_res["wall_s"]}

    conn.execute("UPDATE segments SET status='second_review', updated_at=? WHERE id=?", (db.now(), seg_id))
    neon_bin = str(SCRIPTS / "neon-review")
    n_res = run_cgroup_stage([neon_bin, "diff", str(worktree), "--base", base_ref], cwd=worktree, timeout_s=2400)
    n_verdict = "pass" if n_res["rc"] == 0 else "fail"
    db.log_pilot_stage(conn, seg_id, "ephemeral", "second_review", model="neon",
                       wall_s=n_res["wall_s"], peak_rss_mb=n_res["peak_rss_mb"], exit_code=n_res["rc"])
    if n_res["rc"] in (0, 1):
        _record_signed_receipt(conn, repo, branch, head, "neon", n_verdict, n_res["wall_s"], f"hub-neon-{int(t)}", hub_key_bytes)
    next_st = "push" if n_res["rc"] == 0 else ("fix" if n_res["rc"] == 1 else "blocked")
    conn.execute("UPDATE segments SET status=?, wall_s=wall_s+?, peak_rss_mb=MAX(peak_rss_mb,?), updated_at=? WHERE id=?",
                 (next_st, c_res["wall_s"] + n_res["wall_s"], max(c_res["peak_rss_mb"], n_res["peak_rss_mb"]), db.now(), seg_id))
    return {"status": next_st, "codex": "pass", "second_review": n_verdict if n_res["rc"] in (0, 1) else "infra_error",
            "codex_wall_s": c_res["wall_s"], "neon_wall_s": n_res["wall_s"]}


def _record_signed_receipt(conn, repo, branch, sha, reviewer, verdict, wall_s, run_id, key=None):
    payload = {"repo": repo, "branch": branch, "sha": sha, "patch_id": "", "reviewer": reviewer, "verdict": verdict, "run_id": run_id}
    sig = crypto.sign_receipt(payload, key=key)
    conn.execute(
        "INSERT INTO review_receipts(repo,branch,sha,patch_id,reviewer,verdict,wall_s,run_id,verified,hmac_sig,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,1,?,?)",
        (repo, branch, sha, "", reviewer, verdict, wall_s, run_id, sig, db.now()),
    )


def attach_segment(conn, seg_id: str) -> list[str]:
    """Build the on-demand `hc run` command to resume a blocked segment interactively."""
    row = conn.execute("SELECT worktree, session_id FROM segments WHERE id=?", (seg_id,)).fetchone()
    if not row or not row["worktree"]:
        raise SystemExit(f"adw-run-stage: unknown segment or missing worktree: {seg_id}")
    cmd = ["hc", "run", "--cwd", row["worktree"], "--name", f"attach-{seg_id.replace('/', '-')}",
           "claude", "--dangerously-skip-permissions", "--settings", str(Path.home() / ".claude/adw/spawned-settings.json")]
    if row["session_id"]:
        cmd += ["--resume", row["session_id"]]
    return cmd
