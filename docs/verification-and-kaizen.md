# Proof-First Verification, Integrity Gates & Phase 1 Kaizen

This guide summarizes the hardened verification architecture added across `templates/`, `agents/`, `bin/`, `review/`, `evals/`, and `hubd/`.

## 1. Proof-First Opus Coder + Slim Delegation
Rather than nesting an Opus conductor inside a subagent wrapper, each segment launches as a top-level `coder` pane (`adw-launch coder`, defined in `templates/coder.md`):
- **Opus owns design and edits directly** in the isolated worktree.
- **Noisy I/O is delegated to cheaper sub-workers:**
  - `Explore` / read-only scouts always pin `model: "haiku"` or `"sonnet"`.
  - **`validator` (`agents/validator.md`, Sonnet)** is mandatory **before** `review-tier --proof-only` or any LLM review: runs linters, targeted tests, revert-check (stashing app changes to prove new tests fail), and writes `.adw/evidence.md`.
  - **`ui-qa` (`agents/ui-qa.md`, Haiku)** runs at most 1 live-browser verification job per PR when visible UI changes.
- **3-tier review cap (`bin/review-tier`):**
  - **Tier 0 (`--proof-only`):** non-risky diffs `<= 400` counted non-test lines with `.adw/evidence.md` present -> `0` local LLM reviews.
  - **Tier 1 (`--second-model` == `skip-opus-built` or `low`):** 1 Codex pass only.
  - **Tier 2 (critical auth/money/migrations/locks/webhooks/PII):** Codex + at most **one** second-model pass (`neon` or `claude` — never both).

## 2. Verifier Integrity Gates
- **Base-branch rubric pinning (`bin/codex-review`, `bin/neon-review`):** Extracts `AGENTS.md`, `.claude/CLAUDE.md`, and `REVIEW.md` from `$BASE_REF` via `git show "$BASE_REF:<path>"` into temporary files outside the worktree so a PR cannot weaken its own review rules.
- **Tamper detector (`bin/prepush-gate`):** Controlled by `ADW_TAMPER_GATE=observe|enforce|off` (default `observe`). Flags PRs modifying `.rubocop*.yml`, `*_baseline.{txt,yml}`, `*_allowlist.txt`, `AGENTS.md`, `.claude/CLAUDE.md`, `REVIEW.md`, or adding skipped tests (`skip`, `xit`, `it.skip`, `@unittest.skip`, `pytest.mark.skip`). In `enforce` mode, skips/auto-fix-deltas are blocked unless `.adw/evidence.md` contains an explicit `TAMPER_JUSTIFICATION:` line.
- **Verification stamps & precision (`hubd/skills_obs.py`):** Every passing `prepush-gate` run posts a non-blocking verification stamp to `/api/verify/stamp` (with automatic JSONL fallback to `$ADW_HOME/verification-stamps.jsonl` drained by `telemetry_shipper.py`). Finding dispositions (`fixed`, `false_positive`, `pre_existing`, `flag_dark`, `accepted_risk`, `ignored`) feed per-reviewer precision in `adw-hub verify-report`.

## 3. Mechanical Review Convergence
To keep review churn low (`<= 2.0` runs/branch) without sacrificing defect catches:
- **`--prior-report <path>` + bug-class directive (`bin/codex-review`, `bin/neon-review`):** Delta rounds (`--since <sha>`) receive the prior report path and must never repeat already-raised findings unless regressed; every defect must name the entire **bug class** (all sibling occurrences) so it is fixed in one pass.
- **Auto `--fix-delta` (`bin/prepush-gate`, `ADW_AUTO_FIX_DELTA=on|off`):** Clean fix commits `<= 50` counted non-test lines on non-risky paths after a prior Codex pass clear automatically without redundant Codex loops.
- **Duplicate second-model guard (`bin/review-receipt`, `ADW_DUP_REVIEW_GUARD=on|off`):** Blocks stacking a duplicate `claude` pass after `neon` already passed on the branch lineage (and vice versa).
- **3-strike hard halt (`bin/review-receipt`, `ADW_STRIKE_CAP=on|off`):** After 3 consecutive `fail` receipts on a branch, persists `strike_halt: 3` and exits `4` instructing an `adw-ask` (`kind=fix-streak`) architectural reset; clearable via `review-receipt --reset-streak "<decision>"`.
- **Fast frontend formatting (`bin/ci-frontend-fast.mjs`, `ADW_OXFMT_CHECK=on|off`):** Runs changed-file `oxfmt --check` locally before push so formatting errors never reach CI.

## 4. Diff-Triggered Reliability Checklist & Incident-to-Eval Benchmark
- **Hub-pinned checklist (`review/reliability-checklist.example.yml`, `hubd/checklist.py`):** Filtered against changed paths + diff regexes in `codex-review` and `neon-review` (`ADW_RELIABILITY_CHECKLIST=on|off`), injecting at most 8 matched items (`<2 KB` overhead; `0 B` on unrelated PRs).
- **Incident-to-eval harness (`evals/eval-review-incidents.py`, `evals/corpus.example.json`):** Pin verified reverted/incident PRs alongside size-matched clean control PRs:
  ```bash
  python3 evals/eval-review-incidents.py --validate-corpus --check-checklist
  python3 evals/eval-review-incidents.py --run codex --limit 5
  ```
  Scores raw incident recall, clean-PR false-positive rate, and checklist prompt overhead before promoting prompt or tier changes.

## 5. Read-Only Phase 1 Kaizen Digest & Context Hygiene
- **`adw-hub kaizen-digest --days 7 --md --save`:** `$0`-LLM 5-pillar diagnostic snapshot covering (1) escaped defects & tamper integrity, (2) product intent & asks, (3) human interrupts & strike-halts, (4) review efficiency, stamps & reviewer precision, and (5) spend, turns, skill loads & recurring papercuts — plus before/after deltas against `$ADW_HOME/baseline.json` and at most 2 ranked read-only proposals.
- **Context hygiene (`adw-hub mcp-audit`):** Keep worker `spawned-settings.json` slim (unify `session-settings.json` with `spawned-settings.json`, disable unused global MCP servers/plugins) to keep Turn-1 context compact.
