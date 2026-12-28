#!/usr/bin/env python3
"""Diff-triggered reliability checklist matcher (E5)."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

DEFAULT_CHECKLIST = Path(os.environ.get("ADW_RELIABILITY_CHECKLIST_PATH") or (Path(os.environ.get("ADW_HOME") or Path.home() / ".claude/adw") / "review/reliability-checklist.yml"))


def _glob_match(path: str, pattern: str) -> bool:
    p = path.lstrip("./")
    pat = pattern.lstrip("./")
    if "**" not in pat:
        return PurePosixPath(p).match(pat)
    # Convert glob with ** to regex
    parts = pat.split("**")
    re_parts = [re.escape(part).replace(r"\*", "[^/]*").replace(r"\?", "[^/]") for part in parts]
    regex = "^" + ".*".join(re_parts) + "$"
    # Also allow leading **/ to match root-level paths
    regex = regex.replace("^.*/", "^(?:.*/)?")
    return bool(re.match(regex, p))


def load_checklist(path: Path | str | None = None) -> dict[str, Any]:
    cp = Path(path) if path else DEFAULT_CHECKLIST
    if not cp.is_file():
        return {"version": 1, "max_items": 8, "rules": []}
    data = yaml.safe_load(cp.read_text()) or {}
    return data if isinstance(data, dict) else {"version": 1, "max_items": 8, "rules": []}


def extract_diff_files_and_hunks(diff_text: str) -> tuple[list[str], dict[str, str]]:
    files: list[str] = []
    by_file: dict[str, list[str]] = {}
    cur: str | None = None
    for ln in diff_text.splitlines():
        if ln.startswith("+++ b/"):
            cur = ln[6:].strip()
            if cur not in by_file:
                files.append(cur)
                by_file[cur] = []
        elif ln.startswith("diff --git "):
            m = re.match(r"^diff --git a/(.+?) b/(.+)$", ln)
            if m:
                cur = m.group(2).strip()
                if cur not in by_file:
                    files.append(cur)
                    by_file[cur] = []
        elif cur is not None and (ln.startswith("+") or ln.startswith("-")) and not ln.startswith(("+++", "---")):
            by_file[cur].append(ln[1:])
    return files, {k: "\n".join(v) for k, v in by_file.items()}


def match_checklist(
    changed_files: list[str],
    diff_text: str = "",
    checklist_path: Path | str | None = None,
    max_items: int | None = None,
) -> list[dict[str, Any]]:
    cfg = load_checklist(checklist_path)
    rules = cfg.get("rules") or []
    cap = max_items if max_items is not None else int(cfg.get("max_items") or 8)

    diff_files, by_file = extract_diff_files_and_hunks(diff_text) if diff_text else ([], {})
    files = list(dict.fromkeys([f.strip() for f in (changed_files or diff_files) if f.strip()]))
    if not files:
        return []

    matched: list[tuple[int, dict[str, Any]]] = []
    for rule in rules:
        globs = rule.get("path_globs") or []
        hit_files = [f for f in files if any(_glob_match(f, g) for g in globs)] if globs else list(files)
        if not hit_files:
            continue
        diff_re = rule.get("diff_regex")
        specificity = 1
        if diff_re:
            haystack = "\n".join(by_file.get(f, "") for f in hit_files) if by_file else diff_text
            if not re.search(diff_re, haystack, re.IGNORECASE | re.MULTILINE):
                continue
            specificity = 2
        matched.append((
            specificity,
            {
                "id": rule.get("id", ""),
                "title": rule.get("title", ""),
                "source_incident": rule.get("source_incident", ""),
                "check_question": rule.get("check_question", ""),
                "matched_files": hit_files[:5],
            },
        ))

    matched.sort(key=lambda x: (-x[0], x[1]["id"]))
    return [m[1] for m in matched[:cap]]


def format_markdown(items: list[dict[str, Any]]) -> str:
    if not items:
        return ""
    lines = [
        "# Diff-Triggered Reliability Checklist (hub-pinned; verify every triggered item below)",
        "",
    ]
    for it in items:
        files_s = ", ".join(it.get("matched_files") or [])
        lines.append(
            f"- **{it['id']} — {it['title']}** *(incident: {it['source_incident']}; matched: `{files_s}`)*: {it['check_question']}"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="checklist")
    ap.add_argument("--checklist", default=str(DEFAULT_CHECKLIST))
    ap.add_argument("--diff", default="")
    ap.add_argument("--files", nargs="*", default=[])
    ap.add_argument("--max-items", type=int, default=8)
    ap.add_argument("--format", choices=("md", "json"), default="md")
    args = ap.parse_args(argv)

    diff_text = Path(args.diff).read_text(errors="ignore") if args.diff and Path(args.diff).is_file() else ""
    items = match_checklist(args.files, diff_text=diff_text, checklist_path=args.checklist, max_items=args.max_items)
    if args.format == "json":
        print(json.dumps(items, indent=2))
    else:
        out = format_markdown(items)
        if out:
            sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
