"""Cryptographic helpers for HMAC unsubscribe tokens and App Password encryption."""
import base64
import hashlib
import hmac
import json
import time
from cryptography.fernet import Fernet

from app.config import get_settings


def _get_fernet() -> Fernet:
    """Derive a valid 32-byte URL-safe base64 Fernet key from ENCRYPTION_KEY."""
    raw_key = get_settings().ENCRYPTION_KEY.encode("utf-8")
    digest = hashlib.sha256(raw_key).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(plain_text: str) -> str:
    if not plain_text:
        return ""
    return _get_fernet().encrypt(plain_text.encode("utf-8")).decode("utf-8")


def decrypt_secret(cipher_text: str) -> str:
    if not cipher_text:
        return ""
    return _get_fernet().decrypt(cipher_text.encode("utf-8")).decode("utf-8")


def _purpose_signature(purpose: str, payload_b64: str) -> str:
    # Each purpose gets its own key, so one kind of token can never be used as another.
    key = hmac.new(get_settings().SECRET_KEY.encode("utf-8"), purpose.encode("utf-8"), hashlib.sha256).digest()
    return hmac.new(key, payload_b64.encode("utf-8"), hashlib.sha256).hexdigest()


def sign_token(purpose: str, payload: dict, ttl_seconds: int) -> str:
    data = json.dumps({**payload, "exp": int(time.time()) + ttl_seconds}).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(data).decode("utf-8")
    return f"{payload_b64}.{_purpose_signature(purpose, payload_b64)}"


def read_token(purpose: str, token: str):
    """Return the payload of a valid, unexpired token for this purpose, otherwise None."""
    try:
        payload_b64, signature = token.split(".", 1)
        if not hmac.compare_digest(signature.encode("utf-8"), _purpose_signature(purpose, payload_b64).encode("utf-8")):
            return None
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
        return payload if payload["exp"] > time.time() else None
    except Exception:
        return None


def generate_unsub_token(email: str, ttl_days: int = 365) -> str:
    """Generate an HMAC-SHA256 signed unsubscribe token."""
    payload = {
        "email": email.strip().lower(),
        "exp": int(time.time()) + ttl_days * 86400,
    }
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("utf-8")
    sig = hmac.new(
        get_settings().SECRET_KEY.encode("utf-8"),
        payload_b64.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload_b64}.{sig}"


def verify_unsub_token(token: str) -> dict:
    """Verify HMAC-SHA256 unsubscribe token and return {valid, email, error}."""
    if not token or "." not in token:
        return {"valid": False, "email": None, "error": "Malformed token"}
    try:
        payload_b64, sig = token.split(".", 1)
        expected = hmac.new(
            get_settings().SECRET_KEY.encode("utf-8"),
            payload_b64.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return {"valid": False, "email": None, "error": "Invalid token signature"}

        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode("utf-8")).decode("utf-8"))
        if payload.get("exp", 0) < int(time.time()):
            return {"valid": False, "email": payload.get("email"), "error": "Token has expired"}
        return {"valid": True, "email": payload.get("email"), "error": None}
    except Exception:
        return {"valid": False, "email": None, "error": "Invalid token"}
