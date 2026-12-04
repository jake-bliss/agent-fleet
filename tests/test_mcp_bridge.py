"""Tests for mcp_bridge OAuth 2.1 PKCE store and tool schemas."""
import base64, hashlib, tempfile, unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mcp_bridge import bridge, oauth


class TestMcpBridge(unittest.TestCase):
    def test_oauth_dcr_pkce_and_token_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            store = oauth.OAuthStore(
                tdir / "oauth.db",
                issuer="https://mcp.example.com",
                resource_url="https://mcp.example.com/mcp",
            )
            try:
                client = store.register_client({"client_name": "Voice Client", "redirect_uris": ["https://client.example.com/cb"]})
                cid = client["client_id"]
                csec = client.get("client_secret")

                verifier = "v" * 48
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
                code = store.mint_auth_code(
                    client_id=cid,
                    redirect_uri="https://client.example.com/cb",
                    code_challenge=challenge,
                    scope="adw:voice",
                    resource="https://mcp.example.com/mcp",
                )
                self.assertTrue(code)

                tok = store.exchange_code(
                    code=code,
                    client_id=cid,
                    client_secret=csec,
                    redirect_uri="https://client.example.com/cb",
                    code_verifier=verifier,
                    resource="https://mcp.example.com/mcp",
                )
                self.assertIn("access_token", tok)
                self.assertIn("refresh_token", tok)
                self.assertIsNotNone(store.validate_access_token(tok["access_token"]))

                tok2 = store.refresh_access(tok["refresh_token"], client_id=cid, client_secret=csec)
                self.assertNotEqual(tok2["access_token"], tok["access_token"])
            finally:
                store.close()

    def test_tools_schema_integrity(self):
        names = {t["name"] for t in bridge.TOOLS}
        for expected in ("fleet_status", "list_agents", "read_agent", "message_agent", "talk_to_first_mate", "assign_task", "my_tasks", "list_asks", "answer_ask"):
            self.assertIn(expected, names)


if __name__ == "__main__":
    unittest.main()
