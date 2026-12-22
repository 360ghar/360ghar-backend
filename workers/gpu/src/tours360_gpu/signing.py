"""HMAC signatures of GPU contract bodies (``X-Tours-GPU-Signature``).

The header value is ``t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>." + body)>``.
The receiver accepts it when ``|now - t| <= 300`` and a ``v1`` value matches.
The same header signs the API to worker submit body and the worker to API
event body. ``contract/signing-vector.json`` holds a fixed vector that the
worker and the API tests both check.

The API keeps a copy of these functions in ``app/services/compute/contract.py``.
"""

from __future__ import annotations

import hashlib
import hmac
import re

DEFAULT_TOLERANCE_S = 300
# ASCII only: str.isdigit() accepts other digits, which int() refuses, and
# hmac.compare_digest() raises TypeError for a non-ASCII str.
_TIMESTAMP_RE = re.compile(r"[0-9]{1,15}")
_HEX_RE = re.compile(r"[0-9a-f]+")


def _digest(secret: str, body: bytes, timestamp: int) -> str:
    message = f"{timestamp}.".encode() + body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def sign_body(secret: str, body: bytes, *, timestamp: int) -> str:
    """The header value that signs ``body`` at ``timestamp``.

    An empty secret raises ``ValueError``.
    """
    if not secret:
        raise ValueError("the signing secret is empty")
    return f"t={timestamp},v1={_digest(secret, body, timestamp)}"


def parse_signature_header(header: str) -> tuple[int, list[str]] | None:
    """``(t, [v1, ...])`` of a header value, or ``None`` when it has no valid ``t`` or no ``v1``."""
    timestamp: int | None = None
    signatures: list[str] = []
    for part in header.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            continue
        if key == "t" and _TIMESTAMP_RE.fullmatch(value):
            timestamp = int(value)
        elif key == "v1" and _HEX_RE.fullmatch(value):
            signatures.append(value)
    if timestamp is None or not signatures:
        return None
    return timestamp, signatures


def verify_signature(
    secret: str,
    body: bytes,
    header: str | None,
    *,
    now: int,
    tolerance_s: int = DEFAULT_TOLERANCE_S,
) -> bool:
    """True when ``header`` signs ``body`` with ``secret`` within ``tolerance_s`` seconds."""
    if not secret or not header:
        return False
    parsed = parse_signature_header(header)
    if parsed is None:
        return False
    timestamp, signatures = parsed
    if abs(now - timestamp) > tolerance_s:
        return False
    expected = _digest(secret, body, timestamp)
    return any(hmac.compare_digest(expected, candidate) for candidate in signatures)
