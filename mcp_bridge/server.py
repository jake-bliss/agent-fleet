#!/usr/bin/env python3
"""ADW Fleet Remote MCP Server (OAuth 2.1 + PKCE + Streamable HTTP)."""
from __future__ import annotations

import argparse
import base64
import html
import json
import os
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_bridge import bridge  # noqa: E402
from mcp_bridge.oauth import OAuthStore, verify_passphrase  # noqa: E402

SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_STATE_DIR = Path.home() / ".local/share/adw-mcp"
DEFAULT_ISSUER = os.environ.get("ADW_MCP_ISSUER", "http://127.0.0.1:8788")

SERVER_INSTRUCTIONS = (
    "You are the operator's hands-free voice bridge to his ADW agent fleet. "
    "Whenever the operator gives an actionable task, follow-up, bug, or directive to First Mate, ALWAYS call assign_task "
    "(not bare talk_to_first_mate) so it is mechanically tracked and coalesced in reqs before waking First Mate. "
    "Tell the operator the task ID (and whether it was created or coalesced into an existing task). "
    "Use talk_to_first_mate for quick conversational questions, and message_agent only when the operator explicitly wants "
    "to talk directly to another epic lead or worker. "
    "When the operator asks what finished or what's moving, call my_tasks and lead with completed_ready_to_report and epic_alerts; "
    "once the operator acknowledges finished items, call acknowledge_tasks to mark them told. "
    "Keep spoken replies short (2-4 crisp sentences) suitable for driving — no raw markdown, git SHAs, or long paths unless asked. "
    "For gated decisions in answer_ask (merges, prod writes, money, auth, scope, irreversible actions), "
    "always read the ask title and exact chosen option aloud and wait for the operator's verbal confirmation "
    "before calling answer_ask with confirmed=true."
)


def _audit_log(state_dir: Path, entry: dict) -> None:
    try:
        p = state_dir / "audit.jsonl"
        entry["ts"] = int(time.time())
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, separators=(",", ":")) + "\n")
    except OSError:
        pass


def _authorize_html(
    client_name: str,
    scope: str,
    hidden_fields: dict[str, str],
    error: str = "",
) -> bytes:
    inputs = "\n".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in hidden_fields.items()
    )
    err_html = f'<div class="err">{html.escape(error)}</div>' if error else ""
    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Authorize ADW Fleet Bridge</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #0f1419; color: #e7e9ea; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 16px; }}
  .card {{ background: #161d24; border: 1px solid #2b3640; border-radius: 14px; padding: 24px; max-width: 400px; width: 100%; box-shadow: 0 8px 30px rgba(0,0,0,.4); }}
  h1 {{ font-size: 20px; margin: 0 0 8px; color: #56B4E9; }}
  p {{ font-size: 14px; color: #b7c2cc; line-height: 1.45; margin: 0 0 16px; }}
  .badge {{ display: inline-block; background: #1f2b36; border: 1px solid #56B4E9; color: #56B4E9; border-radius: 999px; padding: 3px 10px; font-size: 12px; margin-bottom: 14px; }}
  label {{ display: block; font-size: 13px; margin-bottom: 6px; color: #d5dde5; }}
  input[type=password] {{ width: 100%; box-sizing: border-box; padding: 11px 12px; border-radius: 8px; border: 1px solid #384654; background: #0d1217; color: #fff; font-size: 15px; margin-bottom: 14px; }}
  button {{ width: 100%; padding: 12px; border: 0; border-radius: 8px; background: #56B4E9; color: #0a1016; font-weight: 700; font-size: 15px; cursor: pointer; }}
  .err {{ background: rgba(230,159,0,.15); border: 1px solid #E69F00; color: #ffd27d; border-radius: 8px; padding: 10px 12px; font-size: 13px; margin-bottom: 14px; }}
</style>
</head>
<body>
  <div class="card">
    <div class="badge">ADW Fleet MCP</div>
    <h1>Approve Connection</h1>
    <p><strong>{html.escape(client_name)}</strong> is requesting voice bridge access (<code>{html.escape(scope or "adw:voice")}</code>) to your ADW fleet on <code>your hub host</code>.</p>
    {err_html}
    <form method="POST" action="/oauth/authorize">
      {inputs}
      <label for="passphrase">Hub Passphrase</label>
      <input id="passphrase" name="passphrase" type="password" autocomplete="current-password" required autofocus placeholder="Enter adw-mcp passphrase">
      <button type="submit">Approve &amp; Connect</button>
    </form>
  </div>
</body>
</html>
"""
    return doc.encode("utf-8")


def _extract_basic_auth(header: str | None) -> tuple[str | None, str | None]:
    if not header or not header.lower().startswith("basic "):
        return None, None
    try:
        raw = base64.b64decode(header[6:].strip()).decode("utf-8")
        cid, sec = raw.split(":", 1)
        return urllib.parse.unquote_plus(cid), urllib.parse.unquote_plus(sec)
    except Exception:
        return None, None


def make_handler(oauth: OAuthStore, state_dir: Path, tool_runner=None):
    run_tool = tool_runner or bridge.call_tool

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            print(f"[http] {self.command} {self.path.split('?')[0]} -> {args[1] if len(args) > 1 else fmt}", flush=True)

        def _cors_headers(self) -> None:
            origin = self.headers.get("Origin") or "*"
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version",
            )
            self.send_header("Access-Control-Expose-Headers", "WWW-Authenticate, Mcp-Session-Id")

        def _send(self, code: int, ctype: str, body: bytes, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(code)
            self._cors_headers()
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            if self.close_connection:
                self.send_header("Connection", "close")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _send_json(self, code: int, obj: dict, extra_headers: dict[str, str] | None = None) -> None:
            self._send(code, "application/json", json.dumps(obj).encode("utf-8"), extra_headers)

        def _read_body(self, limit: int = 131072) -> bytes:
            n = int(self.headers.get("Content-Length") or "0")
            if n < 0 or n > limit:
                raise ValueError("request body too large")
            return self.rfile.read(n) if n else b""

        def _unauthorized(self) -> None:
            self.close_connection = True
            meta_url = f"{oauth.issuer}/.well-known/oauth-protected-resource"
            self._send_json(
                401,
                {"error": "unauthorized", "error_description": "Valid OAuth Bearer token required"},
                extra_headers={"WWW-Authenticate": f'Bearer realm="adw-mcp", resource_metadata="{meta_url}"'},
            )

        def do_OPTIONS(self):
            self._send(204, "text/plain", b"")

        def do_DELETE(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/mcp":
                self._send(204, "text/plain", b"")
                return
            self._send_json(404, {"error": "not_found"})

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            path = u.path
            if path == "/health":
                self._send_json(200, {"ok": True, "service": "adw-mcp"})
                return
            if path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
                self._send_json(200, oauth.protected_resource_metadata())
                return
            if path in ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"):
                self._send_json(200, oauth.auth_server_metadata())
                return
            if path == "/oauth/authorize":
                self._handle_authorize_get(u.query)
                return
            if path == "/mcp":
                auth = self._bearer_info()
                if not auth:
                    self._unauthorized()
                    return
                self._send_json(405, {"error": "method_not_allowed", "detail": "Use POST /mcp for Streamable HTTP"})
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self):
            u = urllib.parse.urlsplit(self.path)
            path = u.path
            if path == "/oauth/register":
                self._handle_register()
                return
            if path == "/oauth/authorize":
                self._handle_authorize_post()
                return
            if path == "/oauth/token":
                self._handle_token()
                return
            if path == "/mcp":
                self._handle_mcp()
                return
            self._send_json(404, {"error": "not_found"})

        def _bearer_info(self) -> dict | None:
            auth = self.headers.get("Authorization") or ""
            if not auth.lower().startswith("bearer "):
                return None
            return oauth.validate_access_token(auth[7:].strip())

        def _handle_register(self) -> None:
            try:
                payload = json.loads(self._read_body().decode("utf-8") or "{}")
                resp = oauth.register_client(payload)
            except (ValueError, json.JSONDecodeError) as e:
                self._send_json(400, {"error": "invalid_client_metadata", "error_description": str(e)})
                return
            _audit_log(state_dir, {"event": "oauth_register", "client_id": resp["client_id"], "name": resp["client_name"]})
            self._send_json(201, resp)

        def _validate_auth_params(self, q: dict[str, str]) -> tuple[dict | None, str | None]:
            if q.get("response_type") != "code":
                return None, "response_type must be 'code'"
            client_id = q.get("client_id", "")
            client = oauth.resolve_client(client_id)
            if not client:
                return None, "unknown client_id"
            redirect_uri = q.get("redirect_uri", "")
            if redirect_uri not in client["redirect_uris"]:
                return None, "redirect_uri not registered for this client"
            if not q.get("code_challenge") or q.get("code_challenge_method", "S256") != "S256":
                return None, "PKCE S256 code_challenge is required"
            return client, None

        def _handle_authorize_get(self, query: str) -> None:
            q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
            client, err = self._validate_auth_params(q)
            if err or not client:
                self._send_json(400, {"error": "invalid_request", "error_description": err})
                return
            hidden = {
                "client_id": q["client_id"],
                "redirect_uri": q["redirect_uri"],
                "response_type": "code",
                "code_challenge": q["code_challenge"],
                "code_challenge_method": "S256",
                "scope": q.get("scope") or "adw:voice",
                "state": q.get("state") or "",
                "resource": q.get("resource") or oauth.resource_url,
                "csrf": oauth.new_csrf(),
            }
            self._send(200, "text/html; charset=utf-8", _authorize_html(client["client_name"], hidden["scope"], hidden))

        def _handle_authorize_post(self) -> None:
            try:
                raw = self._read_body().decode("utf-8")
                q = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
            except ValueError as e:
                self._send_json(400, {"error": "invalid_request", "error_description": str(e)})
                return
            client, err = self._validate_auth_params(q)
            if err or not client:
                self._send_json(400, {"error": "invalid_request", "error_description": err})
                return
            hidden = {
                "client_id": q["client_id"],
                "redirect_uri": q["redirect_uri"],
                "response_type": "code",
                "code_challenge": q["code_challenge"],
                "code_challenge_method": "S256",
                "scope": q.get("scope") or "adw:voice",
                "state": q.get("state") or "",
                "resource": q.get("resource") or oauth.resource_url,
                "csrf": oauth.new_csrf(),
            }
            if not oauth.consume_csrf(q.get("csrf", "")):
                self._send(400, "text/html; charset=utf-8", _authorize_html(client["client_name"], hidden["scope"], hidden, "Session expired — please try again."))
                return
            if not oauth.check_rate_limit():
                self._send(429, "text/html; charset=utf-8", _authorize_html(client["client_name"], hidden["scope"], hidden, "Too many failed attempts. Wait 10 minutes and retry."))
                return
            if not verify_passphrase(state_dir, q.get("passphrase", "")):
                oauth.record_failure()
                _audit_log(state_dir, {"event": "oauth_authorize_denied", "client_id": q["client_id"]})
                self._send(403, "text/html; charset=utf-8", _authorize_html(client["client_name"], hidden["scope"], hidden, "Invalid passphrase."))
                return

            code = oauth.mint_auth_code(
                client_id=q["client_id"],
                redirect_uri=q["redirect_uri"],
                code_challenge=q["code_challenge"],
                scope=hidden["scope"],
                resource=hidden["resource"],
            )
            _audit_log(state_dir, {"event": "oauth_authorize_approved", "client_id": q["client_id"]})
            params = {"code": code, "iss": oauth.issuer}
            if hidden["state"]:
                params["state"] = hidden["state"]
            sep = "&" if "?" in hidden["redirect_uri"] else "?"
            loc = hidden["redirect_uri"] + sep + urllib.parse.urlencode(params)
            self._send(302, "text/plain", b"", extra_headers={"Location": loc})

        def _handle_token(self) -> None:
            try:
                raw = self._read_body().decode("utf-8")
                ctype = (self.headers.get("Content-Type") or "").lower()
                if "application/json" in ctype:
                    params = json.loads(raw or "{}")
                else:
                    params = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
            except (ValueError, json.JSONDecodeError) as e:
                self._send_json(400, {"error": "invalid_request", "error_description": str(e)})
                return
            b_cid, b_sec = _extract_basic_auth(self.headers.get("Authorization"))
            client_id = params.get("client_id") or b_cid or ""
            client_secret = params.get("client_secret") or b_sec
            grant = params.get("grant_type")
            try:
                if grant == "authorization_code":
                    tok = oauth.exchange_code(
                        code=params.get("code", ""),
                        client_id=client_id,
                        client_secret=client_secret,
                        redirect_uri=params.get("redirect_uri", ""),
                        code_verifier=params.get("code_verifier", ""),
                        resource=params.get("resource"),
                    )
                elif grant == "refresh_token":
                    tok = oauth.refresh_access(
                        refresh_token=params.get("refresh_token", ""),
                        client_id=client_id or None,
                        client_secret=client_secret,
                    )
                else:
                    self._send_json(400, {"error": "unsupported_grant_type"})
                    return
            except ValueError as e:
                _audit_log(state_dir, {"event": "oauth_token_error", "grant": grant, "error": str(e)})
                self._send_json(400, {"error": "invalid_grant", "error_description": str(e)})
                return
            _audit_log(state_dir, {"event": "oauth_token_issued", "grant": grant, "client_id": client_id})
            self._send_json(200, tok)

        def _handle_mcp(self) -> None:
            auth = self._bearer_info()
            if not auth:
                self._unauthorized()
                return
            try:
                msg = json.loads(self._read_body().decode("utf-8") or "{}")
            except (ValueError, json.JSONDecodeError):
                self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                return

            if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
                return

            method = msg.get("method", "")
            req_id = msg.get("id")
            params = msg.get("params") or {}
            if "id" not in msg:
                self._send(202, "application/json", b"")
                return

            if method == "initialize":
                req_ver = params.get("protocolVersion")
                ver = req_ver if req_ver in SUPPORTED_PROTOCOLS else "2025-06-18"
                self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": ver,
                            "capabilities": {"tools": {"listChanged": False}},
                            "serverInfo": {"name": "adw-fleet-bridge", "version": "1.0.0"},
                            "instructions": SERVER_INSTRUCTIONS,
                        },
                    },
                )
                return

            if method == "ping":
                self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {}})
                return

            if method == "tools/list":
                self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": bridge.TOOLS}})
                return

            if method == "tools/call":
                tname = params.get("name", "")
                targs = params.get("arguments") or {}
                try:
                    out = run_tool(tname, targs)
                    is_err = isinstance(out, dict) and "error" in out and len(out) <= 4
                    _audit_log(
                        state_dir,
                        {
                            "event": "tool_call",
                            "client_id": auth["client_id"],
                            "tool": tname,
                            "arg_keys": sorted(targs.keys()),
                            "is_error": is_err,
                        },
                    )
                    self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                                "isError": is_err,
                            },
                        },
                    )
                except KeyError as e:
                    self._send_json(
                        200,
                        {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(e)}},
                    )
                except Exception as e:
                    _audit_log(state_dir, {"event": "tool_exception", "tool": tname, "error": str(e)})
                    self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "content": [{"type": "text", "text": json.dumps({"error": str(e)})}],
                                "isError": True,
                            },
                        },
                    )
                return

            self._send_json(
                200,
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}},
            )

    return Handler


def run_server(
    host: str = "127.0.0.1",
    port: int = 4520,
    issuer: str = DEFAULT_ISSUER,
    state_dir: Path = DEFAULT_STATE_DIR,
) -> None:
    resource_url = issuer.rstrip("/") + "/mcp"
    oauth = OAuthStore(state_dir=state_dir, issuer=issuer, resource_url=resource_url)
    srv = ThreadingHTTPServer((host, port), make_handler(oauth, state_dir))
    print(f"adw-mcp listening on http://{host}:{port} (issuer={issuer})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        oauth.close()


def main() -> None:
    p = argparse.ArgumentParser(description="ADW Fleet Remote MCP Server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=4520)
    p.add_argument("--issuer", default=DEFAULT_ISSUER)
    p.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    a = p.parse_args()
    run_server(host=a.host, port=a.port, issuer=a.issuer, state_dir=Path(a.state_dir))


if __name__ == "__main__":
    main()
