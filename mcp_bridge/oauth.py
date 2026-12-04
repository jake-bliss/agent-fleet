"""Minimal, strict OAuth 2.1 Authorization Server (PKCE S256 + DCR + CIMD + rotating refresh tokens)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

ACCESS_TTL = 12 * 3600
REFRESH_TTL = 90 * 24 * 3600
CODE_TTL = 300
CSRF_TTL = 600
MAX_FAILS = 5
FAIL_WINDOW = 600

_PASSPHRASE_WORDS = (
    "anchor", "beacon", "bridge", "canyon", "cedar", "cipher", "cobalt", "comet",
    "copper", "coral", "delta", "ember", "falcon", "fjord", "flint", "forest",
    "glacier", "granite", "harbor", "horizon", "indigo", "jasper", "kelp", "lantern",
    "lumen", "marble", "meadow", "meteor", "nebula", "nickel", "north", "obsidian",
    "ochre", "orbit", "osprey", "pebble", "photon", "pilot", "prism", "quartz",
    "radar", "ridge", "river", "saffron", "sailor", "signal", "slate", "solar",
    "spruce", "summit", "timber", "topaz", "vector", "velvet", "vertex", "zephyr",
)


def _sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _valid_redirect_uri(uri: str) -> bool:
    try:
        u = urllib.parse.urlsplit(uri)
    except ValueError:
        return False
    if u.fragment:
        return False
    if u.scheme == "https" and u.netloc:
        return True
    if u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1"):
        return True
    return False


def _scrypt_hash(passphrase: str, salt: bytes) -> bytes:
    return hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)


def ensure_passphrase(state_dir: Path) -> Path:
    """Create a high-entropy login passphrase if none exists. Never prints the passphrase."""
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    hash_file = state_dir / "passphrase.json"
    plain_file = state_dir / "passphrase.txt"
    if hash_file.exists():
        return hash_file
    words = [secrets.choice(_PASSPHRASE_WORDS) for _ in range(4)]
    suffix = secrets.token_hex(2)
    passphrase = "-".join(words) + "-" + suffix
    salt = secrets.token_bytes(16)
    dk = _scrypt_hash(passphrase, salt)
    fd = os.open(plain_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(passphrase + "\n")
    fd2 = os.open(hash_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd2, "w", encoding="utf-8") as f:
        json.dump(
            {
                "salt_b64": base64.b64encode(salt).decode("ascii"),
                "hash_b64": base64.b64encode(dk).decode("ascii"),
                "created_at": int(time.time()),
            },
            f,
        )
    return hash_file


def verify_passphrase(state_dir: Path, candidate: str) -> bool:
    hash_file = state_dir / "passphrase.json"
    if not hash_file.exists() or not candidate:
        return False
    try:
        data = json.loads(hash_file.read_text(encoding="utf-8"))
        salt = base64.b64decode(data["salt_b64"])
        expected = base64.b64decode(data["hash_b64"])
    except (OSError, ValueError, KeyError):
        return False
    actual = _scrypt_hash(candidate.strip(), salt)
    return hmac.compare_digest(actual, expected)


class OAuthStore:
    def __init__(self, state_dir: Path, issuer: str, resource_url: str):
        self.state_dir = Path(state_dir)
        self.issuer = issuer.rstrip("/")
        self.resource_url = resource_url.rstrip("/")
        ensure_passphrase(self.state_dir)
        self.db_path = self.state_dir / "oauth.db"
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        os.chmod(self.db_path, 0o600)
        self._init_schema()
        self._csrf: dict[str, float] = {}
        self._fails: list[float] = []

    def _init_schema(self) -> None:
        with self.lock:
            self.conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS clients (
                    client_id TEXT PRIMARY KEY,
                    client_secret_hash TEXT,
                    client_name TEXT,
                    redirect_uris TEXT NOT NULL,
                    token_auth_method TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS auth_codes (
                    code_hash TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    code_challenge TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    resource TEXT,
                    expires_at INTEGER NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS tokens (
                    token_hash TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    resource TEXT,
                    expires_at INTEGER NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL
                );
                """
            )
            self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def protected_resource_metadata(self) -> dict:
        return {
            "resource": self.resource_url,
            "authorization_servers": [self.issuer],
            "bearer_methods_supported": ["header"],
            "scopes_supported": ["adw:voice"],
        }

    def auth_server_metadata(self) -> dict:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/oauth/authorize",
            "token_endpoint": f"{self.issuer}/oauth/token",
            "registration_endpoint": f"{self.issuer}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": [
                "none",
                "client_secret_post",
                "client_secret_basic",
            ],
            "scopes_supported": ["adw:voice"],
            "client_id_metadata_document_supported": True,
        }

    def register_client(self, payload: dict) -> dict:
        uris = payload.get("redirect_uris")
        if not isinstance(uris, list) or not uris or not all(isinstance(u, str) and _valid_redirect_uri(u) for u in uris):
            raise ValueError("redirect_uris must be a non-empty list of valid https/localhost URIs")
        name = str(payload.get("client_name") or "MCP Client")[:120]
        auth_method = str(payload.get("token_endpoint_auth_method") or "none")
        if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
            auth_method = "none"
        client_id = "adw_" + secrets.token_urlsafe(18)
        client_secret = None
        secret_hash = None
        if auth_method != "none":
            client_secret = "adws_" + secrets.token_urlsafe(24)
            secret_hash = _sha256_hex(client_secret)
        now = int(time.time())
        with self.lock:
            self.conn.execute(
                "INSERT INTO clients(client_id, client_secret_hash, client_name, redirect_uris, token_auth_method, created_at) VALUES(?,?,?,?,?,?)",
                (client_id, secret_hash, name, json.dumps(uris), auth_method, now),
            )
            self.conn.commit()
        resp = {
            "client_id": client_id,
            "client_name": name,
            "redirect_uris": uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
            "client_id_issued_at": now,
        }
        if client_secret:
            resp["client_secret"] = client_secret
            resp["client_secret_expires_at"] = 0
        return resp

    def resolve_client(self, client_id: str) -> dict | None:
        if not client_id:
            return None
        with self.lock:
            row = self.conn.execute("SELECT * FROM clients WHERE client_id=?", (client_id,)).fetchone()
        if row:
            return {
                "client_id": row["client_id"],
                "client_secret_hash": row["client_secret_hash"],
                "client_name": row["client_name"],
                "redirect_uris": json.loads(row["redirect_uris"]),
                "token_auth_method": row["token_auth_method"],
            }
        # Support Client ID Metadata Documents (CIMD): https://... JSON client doc
        if client_id.startswith("https://") and len(client_id) < 300:
            try:
                req = urllib.request.Request(client_id, headers={"Accept": "application/json", "User-Agent": "adw-mcp/1.0"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    doc = json.loads(resp.read(32768).decode("utf-8"))
                uris = doc.get("redirect_uris")
                if doc.get("client_id") == client_id and isinstance(uris, list) and uris and all(_valid_redirect_uri(u) for u in uris):
                    now = int(time.time())
                    name = str(doc.get("client_name") or urllib.parse.urlsplit(client_id).hostname or "CIMD Client")[:120]
                    with self.lock:
                        self.conn.execute(
                            "INSERT OR REPLACE INTO clients(client_id, client_secret_hash, client_name, redirect_uris, token_auth_method, created_at) VALUES(?,?,?,?,?,?)",
                            (client_id, None, name, json.dumps(uris), "none", now),
                        )
                        self.conn.commit()
                    return {
                        "client_id": client_id,
                        "client_secret_hash": None,
                        "client_name": name,
                        "redirect_uris": uris,
                        "token_auth_method": "none",
                    }
            except Exception:
                return None
        return None

    def new_csrf(self) -> str:
        now = time.time()
        with self.lock:
            self._csrf = {k: v for k, v in self._csrf.items() if v > now}
            tok = secrets.token_urlsafe(24)
            self._csrf[tok] = now + CSRF_TTL
        return tok

    def consume_csrf(self, tok: str) -> bool:
        now = time.time()
        with self.lock:
            exp = self._csrf.pop(tok, 0.0)
        return exp > now

    def check_rate_limit(self) -> bool:
        now = time.time()
        with self.lock:
            self._fails = [t for t in self._fails if now - t < FAIL_WINDOW]
            return len(self._fails) < MAX_FAILS

    def record_failure(self) -> None:
        with self.lock:
            self._fails.append(time.time())

    def mint_auth_code(
        self,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        scope: str,
        resource: str | None,
    ) -> str:
        code = secrets.token_urlsafe(32)
        exp = int(time.time()) + CODE_TTL
        with self.lock:
            self.conn.execute(
                "INSERT INTO auth_codes(code_hash, client_id, redirect_uri, code_challenge, scope, resource, expires_at, used) VALUES(?,?,?,?,?,?,?,0)",
                (_sha256_hex(code), client_id, redirect_uri, code_challenge, scope or "adw:voice", resource or self.resource_url, exp),
            )
            self.conn.commit()
        return code

    def _verify_client_secret(self, client: dict, secret: str | None) -> bool:
        expected = client.get("client_secret_hash")
        if not expected:
            return True
        if not secret:
            return False
        return hmac.compare_digest(_sha256_hex(secret), expected)

    def _mint_token_pair(self, client_id: str, scope: str, resource: str) -> dict:
        now = int(time.time())
        access = "adwa_" + secrets.token_urlsafe(36)
        refresh = "adwr_" + secrets.token_urlsafe(40)
        with self.lock:
            self.conn.execute(
                "INSERT INTO tokens(token_hash, kind, client_id, scope, resource, expires_at, revoked, created_at) VALUES(?,?,?,?,?,?,0,?)",
                (_sha256_hex(access), "access", client_id, scope, resource, now + ACCESS_TTL, now),
            )
            self.conn.execute(
                "INSERT INTO tokens(token_hash, kind, client_id, scope, resource, expires_at, revoked, created_at) VALUES(?,?,?,?,?,?,0,?)",
                (_sha256_hex(refresh), "refresh", client_id, scope, resource, now + REFRESH_TTL, now),
            )
            self.conn.commit()
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": ACCESS_TTL,
            "refresh_token": refresh,
            "scope": scope,
        }

    def exchange_code(
        self,
        code: str,
        client_id: str,
        client_secret: str | None,
        redirect_uri: str,
        code_verifier: str,
        resource: str | None = None,
    ) -> dict:
        if not code or not code_verifier:
            raise ValueError("missing code or code_verifier")
        ch = _sha256_hex(code)
        now = int(time.time())
        with self.lock:
            row = self.conn.execute("SELECT * FROM auth_codes WHERE code_hash=?", (ch,)).fetchone()
            if not row or row["used"] or row["expires_at"] < now:
                raise ValueError("invalid or expired authorization code")
            self.conn.execute("UPDATE auth_codes SET used=1 WHERE code_hash=?", (ch,))
            self.conn.commit()
        if row["client_id"] != client_id:
            raise ValueError("client_id mismatch")
        if row["redirect_uri"] != redirect_uri:
            raise ValueError("redirect_uri mismatch")
        client = self.resolve_client(client_id)
        if not client or not self._verify_client_secret(client, client_secret):
            raise ValueError("invalid client credentials")
        if not hmac.compare_digest(_pkce_s256(code_verifier), row["code_challenge"]):
            raise ValueError("PKCE verification failed")
        aud = resource or row["resource"] or self.resource_url
        if aud.rstrip("/") not in (self.resource_url, self.issuer):
            raise ValueError("invalid resource indicator")
        return self._mint_token_pair(client_id, row["scope"], self.resource_url)

    def refresh_access(
        self,
        refresh_token: str,
        client_id: str | None,
        client_secret: str | None,
    ) -> dict:
        if not refresh_token:
            raise ValueError("missing refresh_token")
        th = _sha256_hex(refresh_token)
        now = int(time.time())
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM tokens WHERE token_hash=? AND kind='refresh'", (th,)
            ).fetchone()
            if not row or row["revoked"] or row["expires_at"] < now:
                raise ValueError("invalid or expired refresh_token")
            cid = client_id or row["client_id"]
            if cid != row["client_id"]:
                raise ValueError("client_id mismatch")
            self.conn.execute("UPDATE tokens SET revoked=1 WHERE token_hash=?", (th,))
            self.conn.commit()
        client = self.resolve_client(cid)
        if not client or not self._verify_client_secret(client, client_secret):
            raise ValueError("invalid client credentials")
        return self._mint_token_pair(cid, row["scope"], row["resource"] or self.resource_url)

    def validate_access_token(self, token: str) -> dict | None:
        if not token:
            return None
        th = _sha256_hex(token)
        now = int(time.time())
        with self.lock:
            row = self.conn.execute(
                "SELECT client_id, scope, resource, expires_at, revoked FROM tokens WHERE token_hash=? AND kind='access'",
                (th,),
            ).fetchone()
        if not row or row["revoked"] or row["expires_at"] < now:
            return None
        return {
            "client_id": row["client_id"],
            "scope": row["scope"],
            "resource": row["resource"],
        }
