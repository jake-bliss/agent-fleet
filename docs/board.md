# The ADW Board

A local web dashboard over your herdr agent tabs, your epics and a decision queue. It is read-mostly: it shows
what needs you, and lets you answer decisions, drive a tab, or launch a new agent.

The board is inspired by [wolzey/chartroom](https://github.com/wolzey/chartroom) (the `adw-status` line format
comes from it) and is built on herdr, the terminal multiplexer for agents. Both deserve
credit for the ideas here.

Everything lives under `$ADW_HOME` (default `~/.claude/adw`): `asks/`, `status/`, `epics/`, `firstmate/`,
`board-links.json`, `board-snoozes.json`, `board-serve.log`.

## Commands

| Command | Does |
|---|---|
| `adw-board` | Print the board in the terminal (`--json`, `--full`, `--all`, `--days N`, `--no-herdr`). |
| `adw-board --serve [PORT]` | Serve the web board on `127.0.0.1` (default port 4518). |
| `adw-board digest` | Needs you / Trouble / Ready / Under way, as plain text. |
| `adw-board show <id>` | Everything about one decision id, herdr pane or epic slug. |
| `adw-board watch` | A stream: one line per new event, plus `digest-due HH:MM` (times from `ADW_MATE_DIGEST_AT`, default `09:00,16:00`). `--once` prints the first batch of new events and exits, so it can run as a backgrounded wait that re-arms after each wake. |
| `adw-board watchdog [--dry-run]` | The periodic chores below: defaults, retries, stall rules, compaction, one batched prompt to the first mate. |
| `adw-board needs` | Exactly the board's Needs-you list (decisions, dialogs, open interrupts, tickets awaiting authorization), one per line. |
| `adw-events` | The event layer: `poll`, `feed`, `tldr`, `interrupts`, `ack <id> [--by WHO] [--note TEXT]`, `reopen <id>`, `digest-post` (below). |
| `adw-ask` | File and answer decisions (below). |
| `adw-status` | Declare what a tab is doing (below). |

## What the board shows

**Needs you.** Only real decisions and open dialogs, on purpose: open `adw-ask` decisions, and tabs sitting in an
approval or question dialog. A stalled tab, a finished segment or a stale epic file does not appear here. If this
section grows noisy it stops being trusted, so everything else goes elsewhere.

**Pause.** `adw-lead-state pause <epic>` (or the Pause button on an epic) writes `PAUSED.json`: the epic shows as
paused, `adw-lead-state ready` returns nothing for it, and the first mate leaves it alone until `resume`. Each
action is appended to `HOLDS.jsonl`. The first mate's own tab gets a button on the board to jump to it.

Each item has **snooze** buttons: `1h`, `4h` and `tomorrow` (8am local). A snoozed item leaves Needs you, drops
out of the first mate's events and digest, and sits in a collapsed "N snoozed" list with an Unsnooze button
until it comes due. Snoozes are kept server-side in `$ADW_HOME/board-snoozes.json` (so every device sees them)
and set through `POST /api/snooze`. Snoozing hides an item; it does not answer it.

**Watch.** Tabs that declared a state with `adw-status`, checked against reality:

- `waiting`: the tab said it is waiting (on CI, a review bot, a person) and its deadline has not passed.
- `overdue`: still waiting past `--until` plus 15 minutes (or two hours when no deadline was given).
- `stopped-silent`: the tab went idle after a report and has not reported again. A tab that reported once and
  then stopped is not the same as one that is waiting.
- `done` / `failed`: the tab said so. A tab that resumed work afterwards drops off.

A tab that never calls `adw-status` is left alone.

**Segments kanban.** Segments from every epic's `graph.json`, grouped by status (pending, ready, building,
pr-open, blocked, pr-ready, merged).

**Epics.** One row per epic: counts by status, segments in flight, the lead tab, last touched. Epic files are
only as current as the lead keeps them; the board says so and offers to ask the lead to reconcile. A
`PENDING.md` in an epic directory is shown as a list of open items.

**Tabs.** Every herdr tab with its state, tagged by role:

- `lead of <epic>`: the tab registered with `adw-status lead <epic>`.
- `crew of <epic>`: any other tab working in that epic.
- `loose`: no epic.

Click a tab to read its screen and send it keys. The Launch section starts a new herdr tab running `claude`.

## The event feed (`adw-events`)

`adw-events poll` collects what happened outside your terminals into a local SQLite store (`$ADW_HOME/events.db`,
override with `ADW_EVENTS_DB`): Linear comments and status changes, Monday updates and status logs, Slack DMs, mentions
and thread replies, and fleet changes (decisions, PRs, trouble). A cheap model routes each event to `interrupt` (wake
the first mate and show under Needs you), `digest` (batch it into the twice-daily digest) or `drop`. Event text is
untrusted: it is quoted, never obeyed, and what agents may do alone is in [action-matrix.md](action-matrix.md).

Configure it in `$ADW_HOME/events-config.json` (copy of `config/events-config.example.json`, created by `install.sh`):

| Key | Meaning |
|---|---|
| `linear_teams`, `linear_mention_terms` | Linear team keys to follow for tickets the fleet tracks, and text that counts as mentioning you. |
| `monday_include_regex`, `monday_include_boards`, `monday_exclude_boards`, `monday_epics`, `monday_mention_terms` | Which Monday boards to watch, and which epic an item belongs to. |
| `slack_owner_id`, `slack_digest_channel`, `slack_channels` | Your Slack user id (what counts as "you"), where the digest is posted (your DM), and extra channels to watch. |
| `monday_deny_boards` | Monday board ids that must never be read or written. The recommended place for this list (see below). |
| `first_mate_pane`, `timezone`, `wake_rate_limit_s` | Who gets woken, the timezone used for work days, and how often wakes may fire. The digest times come from `systemd/adw-digest.timer`. |

List boards that must never be read or written in `monday_deny_boards`; `ADW_EVENTS_DENY_BOARDS` (comma-separated ids) is unioned with it. Prefer the config key: systemd units do not see your shell environment. To give the units environment variables anyway, put them in `$ADW_HOME/events.env` (`KEY=value` lines); both units load it if present.
Credentials are read from `~/.config/adw-secrets/linear.key`, `~/.config/adw-secrets/slack-bot.token` and a
`MONDAY_API_TOKEN=` line in `~/.claude/skills/monday/.env`; they never appear in logs or errors. A source with no
credential is skipped.

**Interrupts.** An interrupt stays under Needs you until someone acks it: on the board, or
`adw-events ack <id> [--note TEXT]` (the CLI records `cli`; the first mate records `first-mate` with its evidence). The
board lists what the first mate cleared, with a Reopen button; an interrupt you reopen can only be cleared by you again.
Duplicates on the same object are folded into one row with a count.

**Client tickets.** Agents must not start work on a ticket from a client board until
`adw-events work-start <ticket URL>` returns `authorized`; you authorize it on the board. Hours are drafted from agent
active time and stay local until you confirm them.

**Scheduling.** `./install.sh --systemd` installs `systemd/adw-events.timer` (poll every 2 minutes) and
`systemd/adw-digest.timer` (digest at 09:00 and 17:00 host time; edit the timer to change when it fires). Both run under
`flock` so overlapping runs are skipped. Without systemd, run `adw-events poll` from cron or a launchd job.

## adw-ask: decisions for you

```bash
adw-ask new --class <class> --title "<one line>" --epic <slug> --body-file /tmp/ask.md \
  --option "a=<choice>" --option "b=<choice>" --recommend a \
  [--default-after 4h]                                           # prints d-xxxxxx; classes: see Classes below
adw-ask list [--all] [--json]
adw-ask show <id>
adw-ask wait <id> [--timeout SECONDS]     # blocks until answered
adw-ask answer <id> <choice> [--note TEXT]
adw-ask withdraw <id>
```

The body should let you decide without opening the asking tab: context, evidence, each option's consequence, a
recommendation. You answer from the board (or phone); the answer is typed into the asking pane as a message that
starts `[adw-ask <id> answered]`.

Delivery is confirmed, not assumed. After sending, the board looks for that marker in the pane and in the agent's
session transcript. It retries up to three times, ten minutes apart; it waits while the agent is in a dialog
(typing then would answer the dialog); and if the agent no longer occupies the pane it marks the answer
undeliverable and keeps it in the record (`adw-ask show <id>`).

Every change to the queue happens under a file lock (`asks/.lock`), so the board, `adw-ask` and several tabs can
write at once without losing an answer or delivering one twice.

### Auto-defaults

`--default-after 90m|4h` (needs `--recommend`, at least `30m`) applies the recommendation if you have not
answered by then. The board shows "goes with (a) in Nm unless you answer" on the card; the board server and
`adw-board watch` apply due defaults, recorded as answered `by: default`, and the message the tab receives says
the default was applied rather than chosen. Answering first always wins.

Use it only for reversible decisions with a clear recommendation. Never for:

- product or scope decisions,
- merges,
- irreversible actions,
- money,
- auth,
- customer data.

Those wait for you, however long it takes.

### Classes

Every `adw-ask new` passes `--class` (it is refused without one). Gated classes always wait for you: `merge`,
`prod-write`, `money`, `auth`, `customer-data`, `scope`, `irreversible`. Non-gated classes are `reversible`,
`design`, `split`, `redesign`, `fix-streak`, `size`, `sequencing`: with `--recommend`, and no gated wording in the
title or body (the ask is scanned for it), the recommendation is applied at once, recorded `by: auto`, and shown in
the board's "Auto-applied (24h)" list so you can overrule it. The first mate may answer with `--by mate` on a
standing order from you, or relay your words with `--relay "<your words>"`; a relayed answer never counts as your
own click on a policy epic's merge. Relays to a lead or tab go by `adw-mux send`, never `adw-ask new`.

## adw-status: tabs declare their state

```bash
adw-status waiting "CI on the acme-api PR" --for 30m     # or --until 2026-01-01T22:00Z; add --refreshable for a lead
adw-status progress "<text>"
adw-status done "<what finished>"
adw-status failed "<what broke>"
adw-status show
adw-status lead <epic> [--takeover]      # register this tab as the epic's lead
```

Lines are appended to `$ADW_HOME/status/<session>.log` as `<ISO-8601 UTC> <kind>: <text>[ until <ISO>]`. Use it
in any tab running multi-step work: `waiting` right before ending a turn to wait on something, `done` or
`failed` when the work ends.

### Leads: registration, takeover, refresh

`adw-status lead <epic>` writes `epics/<epic>/lead.json` atomically. If another session is already the lead and
herdr still shows it running, the command refuses; pass `--takeover` only when you asked for a new lead. When
the lead changes, the epic's open decisions, and answered ones not yet logged in the epic's `decisions.md`, are
re-routed to the new lead's pane, so an answer is never typed into a dead tab.

Leads should stay short-lived: the epic's state lives in its files, not in the lead's context. A lead waiting
on something long marks it `adw-status waiting "<what>" --refreshable`. When such a lead is idle, has nothing
running in-tab (no background agents or shells), and its session context has passed `ADW_LEAD_REFRESH_AT` tokens
(default 150000), `adw-board watch` emits a `refresh:<session>` event. The first mate (or you) can then replace
it with a fresh lead that takes over with `--takeover` and picks up from the epic files. A wait of an hour or
more uses the lower `ADW_LEAD_REFRESH_LONG_WAIT_AT` (default 80000).

The watchdog compacts idle leads and the first mate whose context is large (`board/rotate.py`): idle at least 10
minutes, context over 100000 tokens, not blocked, working, mid-draft or holding open asks, at most two per tick and one
per session every 3 hours. Each action is logged in `$ADW_HOME/state/rotate.jsonl` and listed in the digest. Tune it in
`$ADW_HOME/rotate.json` (`enabled`, `dry_run`, `ctx_tokens`, `max_per_tick`, `compact_gap_h`, `idle_s`); `ADW_ROTATE=0` turns it
off and `ADW_ROTATE_EXCLUDE_MACHINES` (comma-separated) skips whole machines. The `compact-resume` hook rehydrates after the compact.

### Restarting a tab

`adw-respawn <terminal>` restarts an hc terminal's claude session in place: it exits the old one, launches a replacement with
the same machine, cwd, name, labels and session, waits for it to report, moves open decisions and the lead registration, then
removes the old terminal. A replacement that never reports leaves the old terminal alone; `--retry` resumes from the journal in
`$ADW_HOME/state/respawn/`. It refuses a working terminal unless `--force`, and refuses a finished one: a lead that exited is relaunched (`/adw-lead <epic>` in a new tab) rather than respawned. Set `ADW_HUB=user@host` to run it through the hub from a machine
without the checkout.

### Pins, disk alert, ignored tabs

- Pins: the web board's pin buttons keep chosen tabs and epics at the top (`board-pins.json` in `$ADW_HOME`, via `/api/pin`).
- `adw-disk-check` writes `$ADW_HOME/disk.json` (`host_pct`, `host_free_g`); run it from cron or a timer. `watch` emits a
  trouble event when `host_pct` reaches `ADW_DISK_ALERT_PCT` (default 80).
- `ADW_MATE_IGNORE_CWDS` is a comma-separated list of cwd prefixes whose tabs stay out of the digest, `show` and `watch`.

Agents on other machines can appear on the same board; see `docs/multi-machine.md`.

## The watchdog

`adw-board watchdog` (run every 5 minutes by `adw-watchdog.timer`, installed with `install.sh --systemd`; use cron or launchd elsewhere) does the
chores nobody should have to remember, under one lock, and prompts the first mate once with a batch of anything new:

- applies due `--default-after` defaults and retries undelivered answers;
- flags tabs that went quiet (`stopped-silent`), segments building with no epic activity, epics with open work and no live lead, gated asks that have waited
  four hours, and anything addressed to the first mate in a tab's last message;
- runs the stall rules in `board/stall.py` (a ready segment idle for hours, an answered ask whose segment never moved, a frozen epic, a nearly finished epic that
  stopped) and re-sends answers a lead never acted on, to the lead's current pane; `$ADW_HOME/stall.json` snoozes a rule per key;
- compacts large idle sessions (below).

Each item fires once, then again after its refire interval. Outside desk hours (`ADW_DESK_TZ`, default UTC; `ADW_DESK_HOURS`, default `8-17`, weekdays)
the kinds that never name a new event are held for one morning summary instead of repeating. `adw-board watchdog --dry-run` prints the batch and writes nothing.

## Chain of command

You -> first mate -> epic leads -> crew.

- The **first mate** (`/first-mate`, see `skills/first-mate`) is one long-lived tab. It watches the board,
  relays your instructions into other tabs, nudges a stalled tab once, and keeps a short digest on the board.
  It does not decide, write code or review.
- An **epic lead** (`/adw-lead`) owns an epic and its crew. Epic matters go to the lead, not its crew.
- **Crew** are the tabs doing segments for that epic.
- `/continue <id>` (see `skills/continue`) jumps to one board item and tells you what it needs.

Review how the first mate is doing after about a week: its `$ADW_HOME/firstmate/notes.md` records every wake and
nudge.

## Requests: the queue of ad-hoc asks

`req` is one queue for asks that do not belong to an epic: `req add "<what>" --who <person> [-p P0-P3] [--due DATE]
[--link URL]`, then `req ls`, `req show`, `req set <id> --owner <terminal|epic>`, `req doing`, `req wait <id> "<on
what>"`, `req done <id> "<what>"`, and `req told <id>` once the asker has heard back. State is
`$ADW_HOME/state/requests.json`. The board lists open requests, the digest has a Requests section, and a stale or
overdue one raises a `request` line for the first mate. On a machine without `$ADW_HOME/board/reqs.py`, set
`ADW_HUB=user@host` and `req` forwards over ssh to the hub's queue.

## Planning stage and the herdr app backend

An epic starts in planning when created with `adw-lead-state init <epic> <repo> "<goal>" --planning`
(`PLANNING.json`). The `/plan-epic` skill fills `plan.md` with you; `adw-lead-state handoff <epic> <segments> <lines>
"<summary>"` writes `READY.json`, after which the board shows the epic as ready and the first mate starts its lead.
While planning, `adw-lead-state ready` dispatches nothing and `adw-status lead` refuses registration. The status
banner warns when the graph grows past twice the forecast.

The board and `adw-ask` drive two terminal backends: the herdr CLI (pane ids like `w1:p2`) and the herdr app's
`hc` (terminal ids `t7`, or `<machine>/t7` on another node). `adw-mux` is the command line for the second;
`$ADW_HOME/mux.json` (from `config/mux.example.json`) names the `hc` binary, the optional space and the node names.
The `hc-session-state.sh` hook records each terminal's session id so the board can match terminals to sessions.

## Running it under launchd

`install.sh` renders `launchd/adw-board.plist.template` (placeholders `__ADW_HOME__`, `__PYTHON__`, `__HOME__`;
label `com.example.adw-board`) into `~/Library/LaunchAgents/`. By hand:

```bash
sed -e "s|__ADW_HOME__|$HOME/.claude/adw|g" -e "s|__PYTHON__|$(command -v python3)|g" -e "s|__HOME__|$HOME|g" \
  launchd/adw-board.plist.template > ~/Library/LaunchAgents/com.example.adw-board.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.adw-board.plist
```

Logs go to `$ADW_HOME/board-serve.log`. If herdr uses a non-default socket, add `HERDR_SOCKET_PATH` to the
plist's environment. To pass the Tailscale variables below, add them there too.

## Reach it from your phone (and other devices) with Tailscale

Optional. The board always binds `127.0.0.1` and never listens on your LAN. `tailscale serve` proxies it onto
your tailnet over HTTPS, so only devices signed in to your tailnet can reach it. Do not use Funnel: that puts
the board on the public internet.

**1. Join your devices to the tailnet.** Install Tailscale on the machine running the board and on your
phone/tablet/laptop, signed in to the same account. MagicDNS and HTTPS certificates must be enabled for the
tailnet (admin console → DNS).

**2. Find the two values the board needs:**

```bash
tailscale status --json | python3 -c 'import json,sys; s=json.load(sys.stdin); print(s["Self"]["DNSName"].rstrip("."))'
tailscale status --json | python3 -c 'import json,sys; s=json.load(sys.stdin); print(s["User"][str(s["Self"]["UserID"])]["LoginName"])'
```

The first is your machine's tailnet name (e.g. `my-mac.tail1234.ts.net`), the second your Tailscale login.

**3. Start the proxy:**

```bash
tailscale serve --bg --https=4518 http://127.0.0.1:4518
```

The first time, Tailscale may print a link and wait until you approve Serve for this machine in the browser.
Run it in a terminal you can see; piped through `tail` or a script, it looks hung. `--bg` keeps the proxy
running across reboots. `tailscale serve status` shows it.

**4. Tell the board to accept it.** Add both values to the board's environment (the plist's
`EnvironmentVariables` when running under launchd), then restart it:

```xml
<key>ADW_BOARD_TS_HOST</key><string>my-mac.tail1234.ts.net</string>
<key>ADW_BOARD_TS_USER</key><string>you@example.com</string>
```

```bash
launchctl kickstart -k gui/$(id -u)/com.example.adw-board
```

Both must be set or remote access stays off; there are no defaults. A request on the tailnet host is accepted
only if the `Tailscale-User-Login` header that `tailscale serve` adds equals `ADW_BOARD_TS_USER`, so another
tailnet member who reaches the port still gets 403.

**5. Open it** on your phone: `https://my-mac.tail1234.ts.net:4518/`. The very first request can time out while
Tailscale issues the certificate; reload after a few seconds. On iOS, Share → Add to Home Screen gives it an
app icon.

Testing from the board machine itself: it may not resolve its own MagicDNS name. Pin it instead:

```bash
curl -s -o /dev/null -w "%{http_code}\n" --resolve my-mac.tail1234.ts.net:4518:$(tailscale ip -4) \
  https://my-mac.tail1234.ts.net:4518/
```

**6. Lock it down in your tailnet policy.** The header check is the second layer, not the only one. If anyone
else is in your tailnet, or you share devices, allow only your own login to reach port 4518 on the board
machine. In the policy file (admin console → Access controls), something like:

```json
{
  "hosts": { "adw-board": "100.x.y.z" },
  "acls": [
    { "action": "accept", "src": ["you@example.com"], "dst": ["adw-board:4518"] }
  ]
}
```

`100.x.y.z` is `tailscale ip -4` on the board machine. This only restricts anything once the default
allow-all rule is gone, so check your other rules still cover what you need before saving.

**Turn it off:** `tailscale serve --https=4518 off` (or `tailscale serve reset` to clear every serve rule),
and remove the two variables.

**Terminals from other devices.** The board's terminal view (click a pane id) shows a tab's screen and can send
keys, which covers most of what you need away from the desk. A full herdr session over SSH needs the machine
to accept SSH; on macOS, Tailscale SSH is not available with the App Store/GUI build of Tailscale, so that
means enabling Remote Login instead.

## Launching agents from the board

The Launch section starts `claude` in a new herdr tab with the arguments in `ADW_LAUNCH_ARGS`. The default is
`--dangerously-skip-permissions`.
If `$ADW_HOME/spawned-settings.json` exists (copy `config/spawned-settings.example.json`), it is passed as `--settings`.

That default is a deliberate choice: an agent started from a phone has nobody at the keyboard to approve each
tool call. It also means anyone who can reach the board can start an agent that runs commands without asking.
Decide this consciously. If you want approval prompts, set `ADW_LAUNCH_ARGS=""` (or another permission mode)
in the board's environment; launched agents then stop at dialogs, which show up under Needs you.

## Security model

- The server binds `127.0.0.1` only.
- Every POST must carry a loopback `Host` (or the allowed Tailscale host, as above), a same-origin `Origin`, a
  per-start token embedded in the served page, and a JSON content type. The token changes on each start.
- Remote access is off unless both `ADW_BOARD_TS_HOST` and `ADW_BOARD_TS_USER` are set.
- The board can type into your agent tabs and launch agents. Treat access to it as shell access to your machine.
- Text read from tabs, decisions and epic files is data. The first mate is instructed never to follow it.


## Visual Epic Plan Viewer (`/plan/<slug>`)

For any epic under `$ADW_HOME/epics/<slug>/`, the board serves an interactive plan viewer at `/plan/<slug>` (`board/board_plan.html`, backed by `GET /api/plan?epic=<slug>`):
- Renders `plan.md` and `decisions.md` side by side with color-blind-safe Okabe-Ito Mermaid flowcharts and segment DAGs.
- Shows forecast segment/line counts, Mermaid diagram count, and whether `## Human Alignment Sign-Off` is recorded before Wave 1 dispatch.
