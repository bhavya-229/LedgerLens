"""Cryptographic helpers for Stripe-style webhook HMAC signatures and password token sealing."""

import base64
import hashlib
import hmac
import secrets
import time
from typing import Optional, Tuple

from app.config import settings


def sign_webhook_payload(
    raw_body: str,
    secret: Optional[str] = None,
    timestamp: Optional[int] = None,
) -> Tuple[str, int]:
    """Generate a Stripe-style `X-Signature: t=<unix>,v1=<hmac>` header."""
    ts = int(timestamp if timestamp is not None else time.time())
    signing_secret = (secret or settings.WEBHOOK_SIGNING_SECRET).encode("utf-8")
    signed_content = f"{ts}.{raw_body}".encode("utf-8")
    digest = hmac.new(signing_secret, signed_content, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}", ts


def parse_signature_header(signature_header: Optional[str]) -> Tuple[Optional[int], Optional[str]]:
    """Parse `t=<unix>,v1=<hex>` header into (timestamp, signature_hex)."""
    if not signature_header:
        return None, None
    ts_val: Optional[int] = None
    v1_val: Optional[str] = None
    for part in signature_header.split(","):
        kv = part.strip().split("=", 1)
        if len(kv) != 2:
            continue
        k, v = kv[0].strip(), kv[1].strip()
        if k == "t":
            try:
                ts_val = int(v)
            except ValueError:
                return None, None
        elif k == "v1":
            v1_val = v
    return ts_val, v1_val


def verify_webhook_signature(
    raw_body: str,
    signature_header: Optional[str],
    secret: Optional[str] = None,
    tolerance_seconds: int = settings.WEBHOOK_REPLAY_TOLERANCE_SECONDS,
    now_ts: Optional[int] = None,
) -> Tuple[str, str]:
    """Verify HMAC-SHA256 webhook signature and replay window.

    Returns (status, reason) where status is one of:
    - VALID
    - TAMPERED
    - REPLAY_EXPIRED
    - MISSING
    """
    if not signature_header:
        return "MISSING", "Missing X-Signature header."

    ts_val, provided_sig = parse_signature_header(signature_header)
    if ts_val is None or not provided_sig:
        return "TAMPERED", "Malformed X-Signature header format (expected t=<unix>,v1=<hmac>)."

    current_ts = int(now_ts if now_ts is not None else time.time())
    if abs(current_ts - ts_val) > tolerance_seconds:
        return (
            "REPLAY_EXPIRED",
            f"Signature timestamp drift ({abs(current_ts - ts_val)}s) exceeds tolerance ({tolerance_seconds}s).",
        )

    expected_header, _ = sign_webhook_payload(raw_body, secret=secret, timestamp=ts_val)
    _, expected_sig = parse_signature_header(expected_header)
    if expected_sig and hmac.compare_digest(provided_sig.lower(), expected_sig.lower()):
        return "VALID", "HMAC-SHA256 signature and timestamp window verified."

    return "TAMPERED", "HMAC-SHA256 digest mismatch against raw request body."


def _derive_stream_pad(job_id: str, nonce: bytes, length: int) -> bytes:
    """Derive deterministic HMAC-SHA256 keystream bytes for symmetric sealing."""
    key = settings.SECRET_KEY.encode("utf-8")
    out = bytearray()
    counter = 0
    while len(out) < length:
        block_input = f"{job_id}:{counter}".encode("utf-8") + nonce
        out.extend(hmac.new(key, block_input, hashlib.sha256).digest())
        counter += 1
    return bytes(out[:length])


def seal_password_token(password: str, job_id: str) -> str:
    """Encrypt and authenticate an optional PDF password for worker transit."""
    raw = password.encode("utf-8")
    nonce = secrets.token_bytes(16)
    pad = _derive_stream_pad(job_id, nonce, len(raw))
    ciphertext = bytes(a ^ b for a, b in zip(raw, pad))
    tag = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        job_id.encode("utf-8") + nonce + ciphertext,
        hashlib.sha256,
    ).digest()
    blob = nonce + tag + ciphertext
    return base64.urlsafe_b64encode(blob).decode("ascii")


def unseal_password_token(token: Optional[str], job_id: str) -> Optional[str]:
    """Authenticate and decrypt a sealed PDF password token."""
    if not token:
        return None
    blob = base64.urlsafe_b64decode(token.encode("ascii"))
    if len(blob) < 48:
        raise ValueError("Invalid sealed password token.")
    nonce = blob[:16]
    tag = blob[16:48]
    ciphertext = blob[48:]
    expected_tag = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        job_id.encode("utf-8") + nonce + ciphertext,
        hashlib.sha256,
    ).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise ValueError("Sealed password token integrity check failed.")
    pad = _derive_stream_pad(job_id, nonce, len(ciphertext))
    plaintext = bytes(a ^ b for a, b in zip(ciphertext, pad))
    return plaintext.decode("utf-8")
