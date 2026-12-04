# Remote Voice MCP Bridge (`mcp_bridge/`)

`mcp_bridge/` is a pure-stdlib Streamable HTTP MCP server implementing **OAuth 2.1 + PKCE (`S256`) + Dynamic Client Registration (DCR) + rotating refresh tokens** so voice clients (such as ChatGPT Voice) can supervise your entire Herdr fleet from anywhere.

## Capabilities
- **Unified Herdr visibility (`fleet_status`, `list_agents`, `read_agent`, `message_agent`):** reads and steers all live Herdr terminals across your hub, worker machines, local Mac/personal-projects spaces, and an optional isolated secondary host (`ADW_MCP_REMOTE_HOST` + `ADW_MCP_REMOTE_KEY`, accessed strictly in-memory with zero disk persistence on the hub).
- **Closed-loop task & ask control (`assign_task`, `my_tasks`, `acknowledge_tasks`, `list_asks`, `get_ask_details`, `answer_ask`):** creates/coalesces durable `req` items and enforces a mandatory verbal confirmation step (`confirmed=false` → read exact option aloud → `confirmed=true`) on gated decisions.

## Setup
```bash
# 1. Create a strong passphrase (never commit it)
mkdir -p ~/.local/share/adw-mcp && chmod 700 ~/.local/share/adw-mcp
openssl rand -base64 24 > ~/.local/share/adw-mcp/passphrase.txt && chmod 600 ~/.local/share/adw-mcp/passphrase.txt

# 2. Start locally (expose over HTTPS port 443 via Cloudflare Named Tunnel or reverse proxy)
ADW_MCP_PUBLIC_URL="https://adw-mcp.example.com" python3 -m mcp_bridge.server
```
See `systemd/adw-mcp.service` for a ready-to-use user unit.
