# adw

`adw` is a way of working with coding agents, plus the scripts and skills that make it run. One
command (`/adw`) takes a written brief to a merged PR: a strong model orchestrates, a cheaper model
builds in an isolated git worktree, two models from different vendors review, the repo's full CI runs
locally before anything is pushed, and a pre-push hook refuses pushes that skipped any of that. A
second command (`/adw-lead`) plans an epic into a dependency graph of such segments and dispatches
them, stopping only at the decisions you have to make. A small local web board shows every agent tab,
every epic and every open decision, and lets you answer those decisions from your phone.

This is a personal setup shared as-is. It reflects one person's repos, models and habits. Adapt it
rather than adopt it: read `docs/way-of-working.md`, take the parts that fit, and change the rest.

## Who it's for

People already running many Claude Code (and Codex) agents at once in
herdr (the TUI CLI or the herdr app, `hc`), who want those agents to carry work to a reviewed,
merged PR without being supervised turn by turn — and who want one place to see what needs them.

## Requirements

- macOS for `cow-worktree`'s copy-on-write cloning (APFS `clonefile`); elsewhere it falls back to a
  plain `git worktree add`, and `--launchd` is macOS-only
- Python 3.11+ (stdlib only)
- git, the GitHub CLI (`gh`), herdr (CLI) and/or the herdr app's `hc`, Claude Code
- Claude Code subagents named `worker`, `reviewer`, `codex`, `adw-conductor`, `validator` and `ui-qa`
  (plus the top-level `templates/coder.md` herdr template); copy or link the examples in `agents/` into `~/.claude/agents/`
- Codex CLI — optional, but the cross-model review assumes it (`codex-review` also needs `gtimeout` or `timeout`)
- `$ADW_HOME/pr-tools.json` (from `config/pr-tools.example.json`) for the PR tools. Without
  it `pr-ship` refuses every merge
- Tailscale — optional, to reach the board from your phone and other devices (setup in `docs/board.md`)

## Quick start

```bash
git clone <this repo> ~/src/adw && cd ~/src/adw
./install.sh                    # links commands into ~/.local/bin, skills into ~/.claude/skills,
                                # creates $ADW_HOME (default ~/.claude/adw), links review/, board/
                                # and docs/ into it, and copies example configs
$EDITOR ~/.claude/adw/manifest.json   # list your repos: path, base branch, verify commands
$EDITOR ~/.claude/adw/ci-parity.json  # each repo's CI jobs, mirrored by ci-preflight
$EDITOR ~/.claude/adw/spawned-settings.json  # settings passed to agents the board launches (from config/spawned-settings.example.json)
adw-board --serve 4518          # or ./install.sh --launchd to keep it running
```

Paste what you want from `docs/CLAUDE.snippet.md` into `~/.claude/CLAUDE.md`. Install the pre-push
gate in each repo you want guarded (`install-prepush-gate`, see `docs/ci-gate.md`). Then, in a herdr
tab inside Claude Code:

```
/adw-lead orders "Add partial refunds to the orders API"
```

or, for a single scoped change, `/adw <repo-key> <brief.md>`. Open http://127.0.0.1:4518/ to watch.

## Map

| Path | What |
|---|---|
| `skills/*/SKILL.md`, `skills/*/references/` | each skill's operative rules; the rationale behind them sits in `references/` |
| `skills/adw/` | `/adw` — one segment to a merged PR |
| `skills/adw-lead/` | `/adw-lead` — the epic conductor |
| `skills/second-mate/` | no-chat automated watch tab on Sonnet + 160k auto-compact cap (absorbs watchdog/event wakes) |
| `skills/first-mate/`, `skills/continue/` | the fleet overseer tab (watching, requests, planning handoff, triage in a child), and jumping to one board item |
| `skills/plan-epic/` | `/plan-epic`: plan an epic with you in one tab, then hand it to the first mate (`adw-lead-state init --planning`, `handoff`) |
| `skills/retro/`, `skills/efficiency-review/`, `skills/herdr/` | session retrospective, weekly spend review, driving herdr |
| `hubd/` | local SQLite WAL coordination, telemetry, skill observability, verification stamps, reliability checklist matcher, and read-only Phase 1 Kaizen digest (`docs/hubd.md`, `docs/verification-and-kaizen.md`) |
| `mcp_bridge/` | OAuth 2.1 + PKCE Streamable HTTP MCP bridge for ChatGPT Voice across all Herdr machines and spaces, including Executor draft `list_drafts` / `send_draft` / `delete_draft` tools (`docs/voice-mcp.md`) |
| `board/` | the ADW Board (including `/plan/<slug>` Okabe-Ito Mermaid epic plan viewer via `board_plan.html`), `adw-ask` (`--class response`, `blocker`, `--urgent` pager hook), `owner.py` (outcome owners, `reconcile_merged`, `release_dead_pane`, `reopen_outcome`), `goal_release.py`, `approval_continuity.py`, `hosted_ci.py`, `release_policy.py`, `review_budget.py`, `discord_bot.py` (two-way Discord DM ask triage), `adw-status`, `adw-epic-report`, `reqs.py` (`--timebox` & wait-stale tracking), `mux.py`, `terminals.py` |
| `bin/` | `cow-worktree`, `ci-preflight`, `ci-frontend-fast.mjs` (`oxfmt` + `oxlint` + `typecheck` + `jest`), `review-receipt`, `prepush-gate`, `adw-launch`, `adw-work-feeder`, `adw-papercut`, `adw-lead-state`, `adw-page` (urgent Discord DM pager), `fleet-rolling-metrics.py` (24h/7d KPIs, standalone stuck/waiting & aggression tiers), pruning |
| `bin/req` | `req add\|ls\|show\|set\|doing\|wait\|done\|told`: the queue of ad-hoc asks, kept in `$ADW_HOME/state/requests.json`; shown on the board and the digest, stale ones wake the first mate |
| `bin/adw-mux` | `adw-mux list\|get\|send\|read\|keys\|focus\|run` for herdr app terminals (ids `t7` or `<machine>/t7`; config `$ADW_HOME/mux.json` from `config/mux.example.json`) |
| `bin/review-tier`, `mate-cost` | `review-tier` computes 3-tier verification gates (`--proof-only` Tier 0 `<=400` non-test lines + `.adw/evidence.md`, `--second-model` Tier 1/2, `--fix-delta` small fixes); `mate-cost` reports daily context and cost |
| `bin/pr-state`, `pr-ship`, `pr-reply` | PR CI/review/merge state, rule-gated merge (`--approved-by`, `--goal` delegated goal releases, `--residual`, `--flagged`), review-thread replies; configured by `$ADW_HOME/pr-tools.json` |
| `bin/neon-review`, `agy-opus-review`, `agy-claude-worker` | detached sandboxed Antigravity (`agy`) review with base-branch rubric pinning, diff-triggered checklist, `test-revert-check` lens, review budget admission, `--prior-report` dedup, and per-pool quota floor |
| `bin/quota-router`, `shadow-ab-label` | dynamic cross-provider quota-band advisor and strictly read-only shadow A/B event-labeling evaluator |
| `bin/codex-review`, `claude-review`, `efficiency-report` | second-model review (with base-branch rubric pinning, diff-triggered checklist, `test-revert-check` lens, review budget admission, and `--prior-report` bug-class convergence), headless Claude review, context-spend report |
| `bin/adw-tick`, `adw-disk-check` | cheap lead wake check; host disk reading the board alerts on |
| `bin/adw-respawn`, `dev-cleanup` | restart a terminal's claude session in place keeping its labels, cwd and session; prune merged worktrees across `ADW_CLEANUP_REPOS` |
| `hooks/` | `tool-adoption`, `model-pin`, `cross-model-review`, `compact-resume`, `hc-session-state` Claude Code hooks, and herdr's state hook; see `docs/hooks.md` |
| `tests/` | unit tests (`python3 -m unittest discover -s tests` and `tests/test_review_tier.sh`); every test isolates `ADW_HOME` and the `hc` binary |
| `review/` | the shared review contract, lenses (`review/lenses/`), and hub-pinned diff-triggered `reliability-checklist.example.yml` |
| `evals/` | incident-to-eval reviewer benchmark harness (`eval-review-incidents.py`) and `corpus.example.json` |
| `templates/` | herdr pane templates including top-level proof-first `coder.md`, `lead.md`, `mate.md`, `second-mate.md`, `session.md`, and `first-mate-invariants.md` (<5s delegation, human voice, Decide Queue & one-way `--class response` rules) |
| `config/` | example configs, copied into `$ADW_HOME` by the installer |
| `launchd/` | the board's launchd template |
| `agents/` | example subagents: `worker`, `validator`, `ui-qa`, `reviewer`, `codex`, `adw-conductor` |
| `docs/verification-and-kaizen.md` | proof-first coder pattern, 3-tier review caps, verifier integrity, convergence caps, incident evals, and Phase 1 Kaizen digest |
| `docs/hooks.md` | what each hook does and the `settings.json` snippet to register them |
| `docs/way-of-working.md` | the whole method in two pages — start here |
| `docs/board.md` | the fleet layer: board, decisions, status, first mate |
| `docs/ci-gate.md` | local CI parity and the pre-push gate |
| `docs/multi-machine.md` | one hub board over several machines' herdr sockets (optional) |
| `docs/worktrees.md` | copy-on-write worktrees |
| `docs/codex-overnight.md` | handing Codex unattended overnight builds: cutting, the goal prompt, the morning handoff |
| `docs/CLAUDE.snippet.md` | conventions to paste into your own `CLAUDE.md` |

Every path honours `ADW_HOME` (default `$HOME/.claude/adw`). Real config lives there and is never
committed.

## Credits

- [wolzey/chartroom](https://github.com/wolzey/chartroom) — the first-mate / XO idea and the status
  event format `adw-status` writes.
- herdr — the terminal multiplexer for agents the fleet layer is
  built on.

MIT licensed; see `LICENSE`.
