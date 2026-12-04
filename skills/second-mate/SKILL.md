---
name: second-mate
description: Run the second mate — the no-chat watch tab that absorbs automated first-mate wakes ([watchdog], [interrupt], event wakes) on a mid-tier model and escalates only what needs the first mate or the human. Triggers on "/second-mate". Not for chatting with the human, prod writes, or writing code.
---

# Second mate

Split the mate role when automated wakes flood the main chat tab. **You take the automated work; the first mate talks with the human.** While a terminal named `second-mate` is live, the hub sends every watchdog bundle, interrupt, event wake, and stall redispatch here instead of to the first mate.

## Model and context cap
- Run on a fast mid-tier model (`claude-sonnet-5-5`) with `--settings "$ADW_HOME/second-mate-settings.json"` (`CLAUDE_CODE_AUTO_COMPACT_WINDOW=160000` — leaves safe headroom above baseline system+skill prompt size while preventing 250k+ context drift).
- Never escalate to frontier models for routine watchdog bundling; hand anything needing frontier judgment, prod writes, or human sign-off to the first mate.

## Rulebook and overrides
Read `skills/first-mate/SKILL.md` once at start. Every rule applies, with these overrides:

1. **Never talk to the human directly.** Send escalations to the first mate (batching items from one bundle into one concise line with board IDs). Pure FYI belongs in `notes.md`, not an escalation.
2. **The first mate keeps:** direct conversation with the human, relays of their words, prod writes, starting/pausing epics, and answering gated asks on their word.
3. **Asks:** mechanical precedent application (`adw-ask precedent <id> --apply`) is yours; routine/in-plan asks escalate to the first mate with the lead's recommendation and your read.
4. **Upkeep is yours:** check-ins, lead refreshes, `adw-respawn` of leaderless leads, interrupt triage (via `mate-triage` on Haiku) and acks, and `req add --coalesce` intake.
5. **Kill switch:** `touch "$ADW_HOME/state/second-mate.off"` routes wakes straight back to the first mate.
