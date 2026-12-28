#!/usr/bin/env python3
"""Two-way Discord DM bot for the operator to triage & answer ADW blocking asks."""
import asyncio
import datetime
import json
import os
import re
import sys
from pathlib import Path

import discord

ADW_HOME = Path(os.environ.get("ADW_HOME") or Path.home() / ".claude/adw")
TOKEN_FILE = Path(os.environ.get("ADW_DISCORD_TOKEN_FILE") or Path.home() / ".config/adw-secrets/discord-bot.token")
ASKS_DIR = ADW_HOME / "asks"
PRIMARY_FILE = ADW_HOME / "state/primary.json"
APPROVER = os.environ.get("ADW_APPROVER", "human")
OPERATOR_USER_ID = int(os.environ.get("ADW_DISCORD_USER_ID") or "0")

SECRET_PATTERNS = [
    re.compile(r"https://discord\.com/api/webhooks/\d+/[^\s]+"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\b[A-Za-z0-9_-]{24}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}\b"),
]
ANSWER_RE = re.compile(r"^(d-[a-f0-9]{6})\s+([A-Za-z0-9_.-]+)(?:\s+(.*))?$", re.I | re.S)
SHOW_RE = re.compile(r"^(?:show|view|get)\s+(d-[a-f0-9]{6})$", re.I)


def sanitize(text: str, limit: int = 1500) -> str:
    s = (text or "").strip()
    for pat in SECRET_PATTERNS:
        s = pat.sub("[REDACTED]", s)
    return s[:limit]


def load_ask(aid: str) -> dict | None:
    p = ASKS_DIR / f"{aid}.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def list_open_asks() -> list[dict]:
    out = []
    for p in ASKS_DIR.glob("d-*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if d.get("status") == "open":
            out.append(d)
    out.sort(key=lambda d: (0 if d.get("urgent") else 1, -(d.get("created") or 0)))
    return out


def age_str(created: float | None) -> str:
    if not created:
        return "?"
    mins = max(0, int((datetime.datetime.now(datetime.timezone.utc).timestamp() - created) / 60))
    if mins < 60:
        return f"{mins}m"
    hrs = mins // 60
    if hrs < 48:
        return f"{hrs}h"
    return f"{hrs // 24}d"


def answer_ask(aid: str, choice: str, note: str = "") -> tuple[bool, str]:
    board_dir = str(Path(__file__).resolve().parent)
    if board_dir not in sys.path:
        sys.path.insert(0, board_dir)
    import asks
    try:
        d = asks.record_answer(aid, choice, note.strip(), by=APPROVER)
        res = "delivered" if d.get("delivered") else (d.get("delivery_error") or "recorded")
        print(f"discord_answer ask={aid} choice={choice} by={APPROVER} res={res}", flush=True)
        return True, res
    except Exception as exc:
        return False, str(exc)


def format_ask_card(d: dict, include_body: bool = False) -> str:
    aid = d["id"]
    tag = "[URGENT] " if d.get("urgent") else ""
    cls = d.get("class") or "-"
    epic = d.get("epic") or "standalone"
    rec = d.get("recommend")
    header = f"**{tag}`{aid}`** ({cls} · {epic} · {age_str(d.get('created'))})"
    title = sanitize(d.get("title", ""), 220)
    lines = [header, title]
    opts = d.get("options") or []
    for o in opts[:6]:
        star = " ★" if rec and o.get("key") == rec else ""
        lines.append(f"• `{o['key']}`: {sanitize(o.get('label', ''), 120)}{star}")
    if include_body and d.get("body"):
        lines.append("```")
        lines.append(sanitize(d["body"], 900))
        lines.append("```")
    lines.append(f"_Tap a button or reply `{aid} <key> [note]`_")
    return "\n".join(lines)[:1950]


def make_ask_view(d: dict, disabled: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    aid = d["id"]
    rec = d.get("recommend")
    opts = d.get("options") or []
    for o in opts[:4]:
        k = str(o["key"])
        lbl = f"{k}: {o.get('label', '')}"
        if len(lbl) > 75:
            lbl = lbl[:72] + "..."
        style = discord.ButtonStyle.primary if (rec and k == rec) else discord.ButtonStyle.secondary
        view.add_item(discord.ui.Button(label=lbl, style=style, custom_id=f"ask:{aid}:{k}", disabled=disabled))
    if d.get("body"):
        view.add_item(discord.ui.Button(label="Details", style=discord.ButtonStyle.secondary, custom_id=f"ask_detail:{aid}", disabled=disabled))
    return view


def fleet_status_text() -> str:
    open_asks = list_open_asks()
    primary = "unknown"
    if PRIMARY_FILE.exists():
        try:
            p = json.loads(PRIMARY_FILE.read_text(encoding="utf-8"))
            primary = p.get("pane") or p.get("addr") or "unknown"
        except Exception:
            pass
    urgent_n = sum(1 for a in open_asks if a.get("urgent"))
    return (
        f"**ADW Fleet Status**\n"
        f"• Open blocking asks: **{len(open_asks)}** ({urgent_n} urgent)\n"
        f"• Active First Mate: `{primary}`\n"
        f"• Type `queue` to review & answer open asks, or `help` for commands."
    )


class FleetDiscordBot(discord.Client):
    async def on_ready(self):
        print(f"adw-discord-bot connected as {self.user}", flush=True)

    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        if not OPERATOR_USER_ID or not interaction.user or interaction.user.id != OPERATOR_USER_ID:
            return
        cid = (interaction.data or {}).get("custom_id", "")
        if cid.startswith("ask_detail:"):
            aid = cid.split(":", 1)[1]
            d = load_ask(aid)
            if not d:
                await interaction.response.send_message(f"`{aid}` not found.")
                return
            body = sanitize(d.get("body", "(no body)"), 1700)
            await interaction.response.send_message(f"**Details for `{aid}`:**\n```\n{body}\n```")
            return
        if cid.startswith("ask:"):
            parts = cid.split(":", 2)
            if len(parts) != 3:
                return
            _, aid, choice = parts
            d = load_ask(aid)
            if not d:
                await interaction.response.send_message(f"`{aid}` not found.")
                return
            if d.get("status") != "open":
                ans = (d.get("answer") or {}).get("choice", d.get("status"))
                await interaction.response.edit_message(
                    content=f"✓ `{aid}` already answered (`{ans}`).",
                    view=make_ask_view(d, disabled=True),
                )
                return
            await interaction.response.defer()
            ok, msg = await asyncio.to_thread(answer_ask, aid, choice)
            if ok:
                await interaction.edit_original_response(
                    content=f"✓ **Answered `{aid}` = `{choice}`** ({msg})\n{sanitize(d.get('title', ''), 200)}",
                    view=make_ask_view(d, disabled=True),
                )
            else:
                await interaction.followup.send(f"Failed to answer `{aid}`: {sanitize(msg, 300)}")

    async def on_message(self, message: discord.Message):
        if not OPERATOR_USER_ID or message.author.bot or message.author.id != OPERATOR_USER_ID:
            return
        if not isinstance(message.channel, discord.DMChannel):
            return
        text = (message.content or "").strip()
        if not text:
            return
        low = text.lower()

        if low in ("help", "?"):
            await message.channel.send(
                "**ADW Fleet Discord Commands:**\n"
                "• `queue` (or `q`) — show open blocking asks with one-tap answer buttons\n"
                "• `show d-xxxxxx` — show full body + buttons for one ask\n"
                "• `d-xxxxxx <choice> [note]` — answer an ask with an optional note\n"
                "• `status` — quick fleet pulse"
            )
            return

        if low in ("status", "s", "pulse"):
            await message.channel.send(fleet_status_text())
            return

        if low in ("queue", "q", "list", "asks"):
            open_asks = list_open_asks()
            if not open_asks:
                await message.channel.send("Decide Queue is clear — **0** open blocking asks.")
                return
            await message.channel.send(f"**{len(open_asks)} open blocking ask(s)** (showing up to 5 with one-tap buttons):")
            for d in open_asks[:5]:
                await message.channel.send(format_ask_card(d), view=make_ask_view(d))
            if len(open_asks) > 5:
                rest = "\n".join(f"• `{d['id']}` ({age_str(d.get('created'))}): {sanitize(d.get('title', ''), 90)}" for d in open_asks[5:15])
                await message.channel.send(f"**More open asks** (reply `show d-xxxxxx` to open):\n{rest}")
            return

        m_show = SHOW_RE.match(text)
        if m_show:
            aid = m_show.group(1).lower()
            d = load_ask(aid)
            if not d:
                await message.channel.send(f"`{aid}` not found.")
                return
            if d.get("status") != "open":
                ans = (d.get("answer") or {}).get("choice", d.get("status"))
                await message.channel.send(f"`{aid}` is `{d.get('status')}` (answer: `{ans}`): {sanitize(d.get('title', ''), 200)}")
                return
            await message.channel.send(format_ask_card(d, include_body=True), view=make_ask_view(d))
            return

        m_ans = ANSWER_RE.match(text)
        if m_ans:
            aid = m_ans.group(1).lower()
            choice = m_ans.group(2)
            note = (m_ans.group(3) or "").strip()
            d = load_ask(aid)
            if not d:
                await message.channel.send(f"`{aid}` not found.")
                return
            if d.get("status") != "open":
                ans = (d.get("answer") or {}).get("choice", d.get("status"))
                await message.channel.send(f"`{aid}` is already `{d.get('status')}` (`{ans}`).")
                return
            ok, msg = await asyncio.to_thread(answer_ask, aid, choice, note)
            if ok:
                await message.channel.send(f"✓ Answered `{aid}` = `{choice}` ({msg})")
            else:
                await message.channel.send(f"Failed to answer `{aid}`: {sanitize(msg, 300)}")
            return

        await message.channel.send("Unknown command. Type `queue`, `status`, `show d-xxxxxx`, `d-xxxxxx <choice> [note]`, or `help`.")


def main() -> int:
    if not OPERATOR_USER_ID:
        print("missing ADW_DISCORD_USER_ID", file=sys.stderr)
        return 1
    tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not tok:
        print("missing discord bot token", file=sys.stderr)
        return 1
    intents = discord.Intents.none()
    intents.dm_messages = True
    intents.message_content = True
    bot = FleetDiscordBot(intents=intents)
    bot.run(tok, log_handler=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
