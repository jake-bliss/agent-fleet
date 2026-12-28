#!/usr/bin/env python3
"""production Incident-to-Eval Benchmark Runner (E4)."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(os.environ.get("ADW_HOME") or Path.home() / ".claude/adw")))
from hubd import checklist

DEFAULT_CORPUS = Path(os.environ.get("ADW_HOME") or Path.home() / ".claude/adw") / "evals/review-incidents/corpus.json"
RUNS_DIR = Path(os.environ.get("ADW_HOME") or Path.home() / ".claude/adw") / "evals/review-incidents/runs"


def load_corpus(path: Path | str = DEFAULT_CORPUS) -> dict:
    return json.loads(Path(path).read_text())


def _git(repo: str, *args: str) -> str:
    return subprocess.check_output(["git", "-C", repo, *args], text=True, errors="ignore")


def validate_corpus(corpus: dict) -> dict:
    repo = corpus["repo_path"]
    ok = 0
    errors: list[str] = []
    for c in corpus["cases"]:
        cid = c["id"]
        b, h = c["base_sha"], c["head_sha"]
        try:
            _git(repo, "cat-file", "-e", f"{b}^{{commit}}")
            _git(repo, "cat-file", "-e", f"{h}^{{commit}}")
            diff = _git(repo, "diff", "--name-only", f"{b}..{h}").splitlines()
            if not diff:
                errors.append(f"{cid}: empty diff {b[:8]}..{h[:8]}")
                continue
            ok += 1
        except Exception as e:
            errors.append(f"{cid}: {e}")
    return {"total": len(corpus["cases"]), "valid": ok, "errors": errors, "ok": len(errors) == 0}


def check_checklist_coverage(corpus: dict, checklist_path: Path | str | None = None) -> dict:
    repo = corpus["repo_path"]
    inc_total = inc_triggered = inc_exact = 0
    cln_total = cln_triggered = 0
    injected_bytes: list[int] = []
    rows = []
    for c in corpus["cases"]:
        b, h = c["base_sha"], c["head_sha"]
        diff_text = _git(repo, "diff", f"{b}..{h}")
        files = _git(repo, "diff", "--name-only", f"{b}..{h}").splitlines()
        items = checklist.match_checklist(files, diff_text=diff_text, checklist_path=checklist_path, max_items=8)
        ids = [it["id"] for it in items]
        md = checklist.format_markdown(items)
        injected_bytes.append(len(md.encode("utf-8")))
        exp = c.get("expected_checklist_id") or ""
        if c["kind"] == "incident":
            inc_total += 1
            if ids:
                inc_triggered += 1
            if exp and exp in ids:
                inc_exact += 1
        else:
            cln_total += 1
            if ids:
                cln_triggered += 1
        rows.append({
            "id": c["id"], "kind": c["kind"], "pr": c["pr_number"],
            "expected_id": exp, "matched_ids": ids, "prompt_bytes": len(md.encode("utf-8")),
        })
    exp_total = sum(1 for c in corpus["cases"] if c["kind"] == "incident" and c.get("expected_checklist_id"))
    return {
        "incidents_total": inc_total,
        "incidents_triggered": inc_triggered,
        "incidents_expected_rule_hits": f"{inc_exact}/{exp_total}",
        "clean_total": cln_total,
        "clean_triggered": cln_triggered,
        "avg_prompt_bytes": round(sum(injected_bytes) / len(injected_bytes), 1) if injected_bytes else 0.0,
        "max_prompt_bytes": max(injected_bytes) if injected_bytes else 0,
        "rows": rows,
    }


def score_verdict(case: dict, verdict_json: dict) -> dict:
    findings = verdict_json.get("findings") or []
    blocking = [
        f for f in findings
        if f.get("severity") == "critical" or (f.get("severity") == "important" and f.get("confidence") == "high")
    ]
    bug_files = set(case.get("bug_files") or [])
    hit_file = any((f.get("file") or "").lstrip("./") in bug_files for f in blocking)
    if case["kind"] == "incident":
        return {"caught": bool(blocking) and (hit_file or not bug_files), "blocking_count": len(blocking), "hit_bug_file": hit_file}
    return {"false_positive": bool(blocking), "blocking_count": len(blocking)}


def run_replay(corpus: dict, reviewer: str, ids: list[str] | None = None, limit: int = 5,
               checklist_on: bool = True, out_dir: Path | None = None) -> dict:
    repo = corpus["repo_path"]
    tool = Path(__file__).resolve().parent.parent / f"bin/{reviewer}-review"
    if not tool.is_file():
        raise FileNotFoundError(f"missing reviewer script: {tool}")
    selected = [c for c in corpus["cases"] if not ids or c["id"] in ids][:limit]
    results = []
    env = dict(os.environ, ADW_RELIABILITY_CHECKLIST="on" if checklist_on else "off")
    for c in selected:
        wt = Path(tempfile.mkdtemp(prefix=f"adw-eval-{c['id']}-"))
        t0 = time.time()
        try:
            subprocess.check_call(["git", "-C", repo, "worktree", "add", "--detach", "--quiet", str(wt), c["head_sha"]])
            out_md = wt.parent / f"{c['id']}-{reviewer}.md"
            cmd = [str(tool), "diff", str(wt), "--base", c["base_sha"], "-o", str(out_md)] if reviewer == "codex" else [str(tool), str(wt), "--base", c["base_sha"], "-o", str(out_md)]
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=900)
            vpath = Path(str(out_md)[:-3] + ".verdict.json")
            vj = json.loads(vpath.read_text()) if vpath.is_file() else {"verdict": "error", "findings": []}
            sc = score_verdict(c, vj)
            results.append({
                "id": c["id"], "kind": c["kind"], "pr": c["pr_number"],
                "rc": proc.returncode, "wall_s": round(time.time() - t0, 1),
                "verdict": vj.get("verdict"), **sc,
            })
        finally:
            subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", str(wt)], capture_output=True)
            shutil.rmtree(wt, ignore_errors=True)
    inc = [r for r in results if r["kind"] == "incident"]
    cln = [r for r in results if r["kind"] == "clean"]
    summary = {
        "reviewer": reviewer,
        "checklist_on": checklist_on,
        "cases_run": len(results),
        "incident_recall": round(sum(1 for r in inc if r.get("caught")) / len(inc), 3) if inc else None,
        "clean_fp_rate": round(sum(1 for r in cln if r.get("false_positive")) / len(cln), 3) if cln else None,
        "results": results,
    }
    odir = out_dir or RUNS_DIR
    odir.mkdir(parents=True, exist_ok=True)
    snap = odir / f"{time.strftime('%Y%m%d-%H%M%S')}-{reviewer}.json"
    snap.write_text(json.dumps(summary, indent=2) + "\n")
    summary["report_path"] = str(snap)
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="eval-review-incidents")
    ap.add_argument("--corpus", default=str(DEFAULT_CORPUS))
    ap.add_argument("--validate-corpus", action="store_true")
    ap.add_argument("--check-checklist", action="store_true")
    ap.add_argument("--run", choices=("codex", "neon"), default="")
    ap.add_argument("--ids", default="", help="Comma-separated case IDs")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--no-checklist", action="store_true")
    args = ap.parse_args(argv)

    corpus = load_corpus(args.corpus)
    out = {}
    if args.validate_corpus or (not args.check_checklist and not args.run):
        out["validation"] = validate_corpus(corpus)
    if args.check_checklist:
        out["checklist_coverage"] = check_checklist_coverage(corpus)
    if args.run:
        id_list = [x.strip() for x in args.ids.split(",") if x.strip()] or None
        out["replay"] = run_replay(corpus, args.run, ids=id_list, limit=args.limit, checklist_on=not args.no_checklist)
    print(json.dumps(out, indent=2))
    if "validation" in out and not out["validation"]["ok"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
