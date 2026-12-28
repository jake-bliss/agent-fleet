# Lens: test-revert-check

**Actor:** Claude, Codex, and Neon review nodes (and validator) · **Runs:** on diffs that add or edit tests
**Auto-selected for:** diffs touching `test/`, `tests/`, `spec/`, `__tests__/`, `*.test.*`, `*.spec.*`, `*_test.*`, `*_spec.*`.

## What you are looking for

Every new guard, branch, bug fix, or flag path in the diff must have at least one new or updated test that **fails when that hunk is reverted**. A test that still passes on the reverted app code is decorative and hides regressions.

1. **Revert-check each new behavior** — mentally (or in the validator, literally via `git stash` / hunk revert) undo each new guard clause, conditional branch, rescue, lock, or flag check. Would at least one new test fail? If all tests would still pass, report an **Important** finding naming the uncovered hunk and the passing test.
2. **Case-distinguishing assertions** — if a test checks two cases (e.g., allowed vs refused, flag ON vs OFF, same-tenant vs cross-tenant), verify the assertion actually distinguishes them rather than succeeding under the old implementation or a stubbed return value.
3. **No tautological or stub-injected proofs** — a test that stubs the policy/decision it claims to test, asserts its own constants, or runs a query-count assertion against an already-warm association fails this check.

## Output

Per finding: file:line of the uncovered guard/branch and the test that would still pass if it were reverted, plus the minimal assertion change that makes the test fail on the reverted code.
