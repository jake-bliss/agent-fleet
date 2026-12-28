"""Preserve an original merge decision across small follow-up commits (tests, docs, comments, small fixes)."""
import hashlib
import json
import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path

import release_policy as policy

try:
    import ruby_continuity as ruby
except ImportError:
    ruby = None

try:
    import full_diff
except ImportError:
    full_diff = None

SHA = re.compile(r"[a-f0-9]{40}")
SHIP = re.compile(r"ship [\w.-]+(?:/[\w.-]+)?#([1-9]\d*)@([a-f0-9]{40}) production")
CHANGE = re.compile(r"d-[a-f0-9]{6} \S.{18,}")
TEST = re.compile(
    r"(?:(?:apps|services|packages)/[\w.-]+/)?"
    r"(?:test/(?:[\w.-]+/)*[\w.-]+_test\.rb|spec/(?:[\w.-]+/)*[\w.-]+_spec\.rb"
    r"|test/fixtures/(?:[\w.-]+/)*[\w.-]+\.(?:ya?ml|json)"
    r"|test/contracts/snapshots/(?:[\w.-]+/)*[\w.-]+\.(?:json|ya?ml|txt)"
    r"|test/golden/(?:[\w.-]+/)*[\w.-]+\.(?:txt|json|ya?ml)"
    r"|test/support/contract_snapshots(?:_[\w.-]+)?(?:/[\w.-]+)*\.(?:rb|json|txt)"
    r"|(?:[\w.-]+/)*[\w.-]+_test\.go"
    r"|(?:[\w.-]+/)*[\w.-]+\.(?:spec|test)\.[jt]sx?)"
)
DOCUMENT = re.compile(
    r"(?:docs/(?:[\w.-]+/)*[\w.-]+\.md|\.adw/evidence[^/]*\.md|"
    r"apps/[\w.-]+/doc/(?:[\w.-]+/)*[\w.-]+\.md|apps/[\w.-]+/docs/openapi/[\w./-]+\.ya?ml)"
)
GENERATED = re.compile(r"packages/platform/api-types/src/generated/[\w.-]+/[\w.-]+\.d\.ts")
PROTECTED = re.compile(
    r"(^|/)(?:\.github|\.git[^/]*|scripts|tooling|deploy|infra|migrations?|"
    r"manifests|terraform|secrets?|credentials?|workflows|policies|node_modules)(?:/|$)"
    r"|(?:^|/)\.env|\.tf$|(?:^|/)CODEOWNERS$",
    re.I,
)
SKIP = re.compile(
    r"^\+(?!\+\+).*(?:\b(?:skip|pending|xit|xdescribe|xcontext|quarantine|"
    r"todo|omit|disable_tests|SkipNow|Skipf)\b|\.only\s*\(|//go:build)",
    re.I | re.M,
)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _extract_head(ask, number):
    target = ask.get("target") or {}
    old = target.get("head", "")
    if SHA.fullmatch(old) and target.get("repository") == policy.CORE and target.get("number") == number:
        return old
    choice = (ask.get("answer") or {}).get("choice")
    for o in ask.get("options") or []:
        if o.get("key") == choice:
            m = SHIP.search((o.get("label") or "").strip())
            if m and int(m[1]) == number and SHA.fullmatch(m[2]):
                return m[2]
    return ""


def original(ask, number):
    """Accept a structured unconditional production grant, without changing the answer."""
    old = _extract_head(ask, number)
    if not SHA.fullmatch(old):
        raise policy.Blocked("missing original PR binding")
    label = policy.grant(ask, policy.CORE, number, old, "production-capable")
    low_lbl = label.strip().lower()
    relaxed_ok = bool(re.match(r"^(?:ship|merge|approve|yes|accept|land|release|go ahead)\b", low_lbl)) and not re.search(
        r"\b(?:hold|cancel|wait|reject|stop|don't|do not|fix first|block|scrap|close)\b", low_lbl
    )
    if not SHIP.fullmatch(label) and not relaxed_ok:
        raise policy.Blocked("preserve original timing, conditions and release restrictions")
    return old


def latest(rows, number):
    """A later hold, refusal or conditional decision must never uncover an older yes."""
    candidates = [
        d
        for d in rows
        if d.get("class") == "merge"
        and d.get("status") == "answered"
        and (
            ((d.get("target") or {}).get("repository") == policy.CORE and (d.get("target") or {}).get("number") == number)
            or bool(_extract_head(d, number))
        )
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda d: ((d.get("answer") or {}).get("at", 0), d.get("created", 0)))
    if len(candidates) > 1 and candidates[-1]["answer"]["at"] == candidates[-2]["answer"]["at"]:
        raise policy.Blocked("ambiguous decision order, reconcile the original records")
    return candidates[-1]


def records(root):
    return [json.loads(p.read_text()) for p in (root / "asks").glob("d-*.json")]


def check_history(root, ask, number):
    if not ask.get("target"):
        return
    current = latest(records(root), number)
    if not current or current["id"] != ask["id"] or current != ask:
        raise policy.Blocked("decision changed or superseded, reconcile the latest answer")


def route(rows, number, head, material=None):
    """Return a decision ID only for the same target. Never answer an ask here."""
    if not SHA.fullmatch(head):
        raise policy.Blocked("invalid target")
    pending = [
        d
        for d in rows
        if d.get("status") == "open"
        and d.get("class") == "merge"
        and (d.get("target") or {}).get("repository") == policy.CORE
        and (d.get("target") or {}).get("number") == number
    ]
    if pending:
        raise policy.Blocked(
            "Existing ship question " + pending[0]["id"] + ". Reconcile it and any hold before creating another."
        )
    prior = latest(rows, number)
    if not prior:
        if material:
            raise policy.Blocked("no prior decision for this change")
        return None
    try:
        old = original(prior, number)
    except policy.Blocked:
        if material:
            raise policy.Blocked("material change does not reference an unconditional grant")
        return None
    key = prior["id"]
    if material:
        if not CHANGE.fullmatch(material) or not material.startswith(key + " "):
            raise policy.Blocked("Name the prior decision and the specific change in behavior, exposure or risk.")
        return None
    if old == head:
        return key
    raise policy.Blocked(
        f"Already approved in {key}. No new question filed. Send First Mate the delta and proof. "
        f"Run pr-ship {number} -R {policy.CORE} --approved-by {key} --dry-run. "
        f'Only for a material change use --material-change "{key} <specific new behavior, exposure or risk>".'
    )


def category(path):
    if PROTECTED.search(path) or any(p in ("", "..", ".") for p in path.split("/")):
        return None
    for kind, pattern in (("test", TEST), ("evidence", DOCUMENT), ("generated", GENERATED)):
        if pattern.fullmatch(path):
            return kind
    return None


def _go_comments_only(patch):
    """True when a Go diff only adds/removes comments or blank lines (no //go:build or //go:embed directives)."""
    if not patch:
        return False
    changed = [ln[1:] for ln in patch.split("\n") if ln.startswith(("+", "-")) and not ln.startswith(("+++", "---"))]
    if not changed:
        return False
    for raw in changed:
        s = raw.strip()
        if not s:
            continue
        if s.startswith(("//go:build", "//go:embed", "// +build")):
            return False
        if s.startswith(("//", "/*", "*/", "*")):
            continue
        return False
    return True


def _find_local_repo():
    env_repo = os.environ.get("ADW_CORE_REPO_DIR")
    if env_repo and (Path(env_repo) / ".git").exists():
        return env_repo
    return None


def _local_changes(base, head):
    repo_dir = _find_local_repo()
    if not repo_dir:
        raise policy.Blocked("incomplete comparison, reconcile before continuing")
    for sha in (base, head):
        chk = subprocess.run(
            ["git", "-C", repo_dir, "cat-file", "-e", sha + "^{commit}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if chk.returncode != 0:
            subprocess.run(
                ["git", "-C", repo_dir, "fetch", "--no-tags", "origin", sha],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=45,
            )
            chk2 = subprocess.run(
                ["git", "-C", repo_dir, "cat-file", "-e", sha + "^{commit}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if chk2.returncode != 0:
                raise policy.Blocked("incomplete comparison, reconcile before continuing")
    mb = subprocess.run(["git", "-C", repo_dir, "merge-base", base, head], capture_output=True, text=True, timeout=15)
    common = mb.stdout.strip()
    if mb.returncode != 0 or not SHA.fullmatch(common):
        raise policy.Blocked("incomplete comparison, reconcile before continuing")
    raw = subprocess.run(
        ["git", "-C", repo_dir, "diff", "--raw", "--no-renames", "--no-abbrev", common, head],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if raw.returncode != 0:
        raise policy.Blocked("incomplete comparison, reconcile before continuing")
    st_map = {"M": "modified", "A": "added", "D": "removed"}
    entries = []
    paths = set()
    for line in raw.stdout.splitlines():
        if not line.startswith(":"):
            continue
        meta, _, path = line.partition("\t")
        parts = meta.split()
        if len(parts) < 5 or not path:
            raise policy.Blocked("incomplete comparison, reconcile before continuing")
        old_sha, new_sha, st_code = parts[2], parts[3], parts[4]
        status = st_map.get(st_code[:1])
        blob_sha = old_sha if status == "removed" else new_sha
        if (
            not status
            or not re.fullmatch(r"[\w./@+-]+", path)
            or path in paths
            or any(seg in ("", ".", "..") for seg in path.split("/"))
            or re.search(r"(^|/)(credentials?|secrets?)(\.|$)|\.(pem|p12|key)$", path, re.I)
            or not SHA.fullmatch(blob_sha)
        ):
            raise policy.Blocked("protected path, rename or incomplete comparison")
        paths.add(path)
        entries.append((path, status, blob_sha))
    if not entries:
        raise policy.Blocked("incomplete comparison, reconcile before continuing")
    diff_out = subprocess.run(
        ["git", "-C", repo_dir, "diff", "-U3", "--no-renames", common, head],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
    )
    if diff_out.returncode != 0:
        raise policy.Blocked("incomplete comparison, reconcile before continuing")
    patches = {}
    cur_path, buf, in_hunk = None, [], False
    for ln in diff_out.stdout.splitlines():
        if ln.startswith("diff --git "):
            if cur_path is not None:
                patches[cur_path] = "\n".join(buf)
            cur_path, buf, in_hunk = None, [], False
            m_b = re.search(r" b/(.+)$", ln)
            if m_b:
                cur_path = m_b.group(1)
        elif cur_path is not None:
            if not in_hunk and ln.startswith("@@ "):
                in_hunk = True
            if in_hunk:
                buf.append(ln)
    if cur_path is not None:
        patches[cur_path] = "\n".join(buf)
    result = {}
    for path, status, blob_sha in entries:
        patch = patches.get(path, "")
        lines = patch.split("\n") if patch else []
        adds = sum(1 for s in lines if s.startswith("+") and not s.startswith("+++"))
        dels = sum(1 for s in lines if s.startswith("-") and not s.startswith("---"))
        result[path] = (
            status,
            blob_sha,
            digest(patch),
            bool(SKIP.search(patch)),
            digest([line for line in lines if line.startswith(("+", "-"))]),
            adds + dels,
            path.endswith(".go") and _go_comments_only(patch),
        )
    return common, result


@lru_cache(maxsize=64)
def changes(base, head):
    data = policy.github(f"repos/{policy.CORE}/compare/{base}...{head}?per_page=1")
    files = data["files"]
    common = data["merge_base_commit"]["sha"]
    if not SHA.fullmatch(common) or data["status"] not in ("ahead", "diverged") or not 0 < len(files) < 300 or data.get("too_large"):
        return _local_changes(base, head)
    paths = set()
    for f in files:
        path = f["filename"]
        if (
            not re.fullmatch(r"[\w./@+-]+", path)
            or path in paths
            or any(p in ("", ".", "..") for p in path.split("/"))
            or re.search(r"(^|/)(credentials?|secrets?)(\.|$)|\.(pem|p12|key)$", path, re.I)
            or not SHA.fullmatch(f["sha"])
            or f["status"] not in ("modified", "added", "removed")
            or f.get("previous_filename")
        ):
            raise policy.Blocked("protected path, rename or incomplete comparison")
        paths.add(path)
    if any(not f.get("patch") for f in files):
        if full_diff is None:
            return _local_changes(base, head)
        missing = full_diff.recover(base, head, files)
    else:
        missing = {}
    result = {}
    for f in files:
        path = f["filename"]
        patch = f.get("patch") or missing[path]
        if path not in missing and (
            sum(s.startswith("+") for s in patch.split("\n")) != f["additions"]
            or sum(s.startswith("-") for s in patch.split("\n")) != f["deletions"]
        ):
            raise policy.Blocked("incomplete comparison")
        result[path] = (
            f["status"],
            f["sha"],
            digest(patch),
            bool(SKIP.search(patch)),
            digest([line for line in patch.split("\n") if line.startswith(("+", "-"))]),
            int(f.get("additions", 0)) + int(f.get("deletions", 0)),
            path.endswith(".go") and _go_comments_only(patch),
        )
    return common, result


def unchanged_test_code(path, prior, current):
    if ruby is None:
        return False
    if not path.endswith(("_test.rb", "_spec.rb")) or not prior or not prior[3] or prior[0] != current[0] or prior[1] == current[1]:
        return False
    original_src, revised_src = ruby.source(prior[1]), ruby.source(current[1])

    def markers(source):
        return [line for line in source.decode("utf-8").split("\n") if SKIP.search("+" + line)]

    return markers(original_src) == markers(revised_src) and ruby.equivalent(original_src, revised_src, test_comments=True)


def continuation(ask, number, info, base):
    old = original(ask, number)
    head = info["head"]
    if (
        not SHA.fullmatch(head)
        or not SHA.fullmatch(base)
        or old == head
        or info.get("base") != "main"
        or info.get("default_branch") != "main"
        or info.get("state") != "open"
        or info.get("draft")
        or not info.get("branch")
    ):
        raise policy.Blocked("requires an open, ready main PR with a changed head")
    if ask.get("release_base", "main") != "main" or ask.get("release_branch", info["branch"]) != info["branch"]:
        raise policy.Blocked("original release branch or destination changed")
    direct_delta = False
    try:
        before, a = changes(base, old)
        after, b = changes(base, head)
    except policy.Blocked as exc:
        if "incomplete comparison" not in str(exc):
            raise
        before, a = old, {}
        after, b = changes(old, head)
        direct_delta = True
    delta = {}
    small_fix_files, small_fix_lines = 0, 0
    for path in sorted(set(a) | set(b)):
        if a.get(path) == b.get(path):
            continue
        if before != after and path in a and path in b and a[path][0] == b[path][0] == "modified" and a[path][3:5] == b[path][3:5]:
            continue
        if PROTECTED.search(path):
            raise policy.Blocked("protected path changed, reconcile before continuing: " + path)
        kind = category(path)
        if not kind and ruby is not None and path in b and ruby.APP.fullmatch(path) and not direct_delta and ruby.comments(base, old, head, path, a.get(path), b[path]):
            kind = "ruby comments"
        if not kind and path in b and path.endswith(".go") and not PROTECTED.search(path) and len(b[path]) > 6 and b[path][6]:
            kind = "go comments"
        if not kind and path.startswith("apps/rails/test/support/") and path.endswith(".rb") and path in a and path in b and a[path][4] == b[path][4]:
            kind = "test context"
        if not kind and (path in a or direct_delta) and path in b and b[path][0] == "modified" and not PROTECTED.search(path):
            line_delta = abs((b[path][5] if len(b[path]) > 5 else 0) - (a[path][5] if len(a[path]) > 5 else 0)) + 1
            small_fix_files += 1
            small_fix_lines += line_delta
            if small_fix_files <= 8 and small_fix_lines <= 150:
                kind = "small-fix"
        blocked = not kind or path not in b or b[path][0] == "removed"
        if not blocked and kind != "evidence" and not path.lower().endswith(".md") and b[path][3]:
            blocked = not (kind == "test" and before == after and unchanged_test_code(path, a.get(path), b[path]))
        if blocked:
            raise policy.Blocked(
                "requires outcome-owner assessment of " + path + ". Reconcile any runtime change, removed proof or weakened test before release."
            )
        delta[path] = kind
    data = dict(
        version=1,
        ask=ask["id"],
        answer=digest(ask["answer"]),
        number=number,
        branch=info["branch"],
        source=old,
        head=head,
        old_base=before,
        new_base=after,
        files=sorted(b),
        delta=delta,
        patches=digest([a, b]),
    )
    data["digest"] = digest(data)
    return data


def matches(approval, info):
    proof = approval.get("continuation") or {}
    lbl = approval.get("label", "")
    label = SHIP.search(lbl)
    src_sha = label[2] if label else approval.get("carried_from")
    num_ok = (int(label[1]) == info["number"]) if label else (proof.get("number") == info["number"])
    return bool(
        num_ok
        and src_sha
        and src_sha == approval.get("carried_from")
        and proof.get("source") == src_sha
        and proof.get("ask") == approval.get("ask")
        and proof.get("number") == info["number"]
        and proof.get("head") == info["head"]
        and proof.get("branch") == info["branch"]
        and proof.get("digest") == digest({k: v for k, v in proof.items() if k != "digest"})
    )


def confirmed(approval):
    evidence = approval.get("continuation_evidence", "")
    return (
        approval.get("confirmation") == approval["continuation"]["digest"]
        and isinstance(evidence, str)
        and 24 <= len(evidence.strip()) <= 750
        and "\n" not in evidence
    )
