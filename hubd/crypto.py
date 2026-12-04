import hashlib, hmac, json, os, secrets
from pathlib import Path

DEFAULT_KEY_DIR = Path.home() / ".local/share/adw-hubd"
HUB_KEY_FILE = DEFAULT_KEY_DIR / "hub.hmac.key"
HUMAN_KEY_FILE = Path.home() / ".config/adw-human/approve.key"


def _load_or_create_key(path: Path, create: bool = True) -> bytes | None:
    if path.exists():
        raw = path.read_bytes().strip()
        return raw if raw else None
    if not create:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    key = secrets.token_hex(32).encode()
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, key + b"\n")
    finally:
        os.close(fd)
    return key


def hub_key(path: Path | None = None) -> bytes:
    p = path or Path(os.environ.get("ADW_HUBD_HMAC_KEY") or HUB_KEY_FILE)
    k = _load_or_create_key(p, create=True)
    assert k is not None
    return k


def canonical(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def sign_receipt(payload: dict, key: bytes | None = None) -> str:
    fields = {k: payload.get(k, "") for k in ("repo", "branch", "sha", "patch_id", "reviewer", "verdict", "run_id")}
    return hmac.new(key or hub_key(), canonical(fields), hashlib.sha256).hexdigest()


def verify_receipt(payload: dict, sig: str, key: bytes | None = None) -> bool:
    if not sig:
        return False
    expected = sign_receipt(payload, key=key)
    return hmac.compare_digest(expected, str(sig))


def sign_human_approval(work_id: str, choice: str, note: str = "", human_key: bytes | None = None) -> str:
    k = human_key
    if k is None:
        kp = Path(os.environ.get("ADW_HUMAN_KEY") or HUMAN_KEY_FILE)
        k = _load_or_create_key(kp, create=False)
    if not k:
        raise RuntimeError(f"missing human approval key at {HUMAN_KEY_FILE}")
    msg = canonical({"work_id": work_id, "choice": choice, "note": note})
    return hmac.new(k, msg, hashlib.sha256).hexdigest()


def verify_human_approval(headers: dict, work_id: str, choice: str, note: str = "",
                          expected_ts_user: str | None = None, expected_ts_host: str | None = None,
                          human_key: bytes | None = None) -> tuple[bool, str]:
    """Verify that an approval claiming by='human' came from Tailscale identity or a signed human key.

    Plain loopback HTTP requests (127.0.0.1) WITHOUT Tailscale identity or human signature are ALWAYS rejected.
    """
    h = {k.lower(): v for k, v in (headers or {}).items()}
    ts_user = expected_ts_user if expected_ts_user is not None else os.environ.get("ADW_BOARD_TS_USER", "")
    ts_host = expected_ts_host if expected_ts_host is not None else os.environ.get("ADW_BOARD_TS_HOST", "")
    got_user = (h.get("tailscale-user-login") or "").strip()
    got_host = (h.get("host") or "").split(":")[0].strip().lower()
    if ts_user and got_user.lower() == ts_user.lower() and (not ts_host or got_host == ts_host.lower()):
        return True, f"tailscale:{got_user}"

    sig = (h.get("x-adw-human-sig") or "").strip()
    if sig:
        k = human_key
        if k is None:
            kp = Path(os.environ.get("ADW_HUMAN_KEY") or HUMAN_KEY_FILE)
            k = _load_or_create_key(kp, create=False)
        if k:
            expected = sign_human_approval(work_id, choice, note, human_key=k)
            if hmac.compare_digest(expected, sig):
                return True, "human-key:hmac-sha256"
    return False, "forbidden: by='human' requires verified Tailscale identity or X-ADW-Human-Sig"
