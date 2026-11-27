"""Rotating check-in codes (TOTP-style).

Each session has a random secret. The 6-digit code changes every STEP seconds,
so a code (or a photo of the QR) shared in a group chat stops working quickly.
The previous window is also accepted to give students a short grace period.
"""
from __future__ import annotations

import hashlib
import hmac
import time

STEP = 30  # seconds per code


def _code(secret: str, window: int) -> str:
    digest = hmac.new(secret.encode(), str(window).encode(), hashlib.sha256).digest()
    return f"{int.from_bytes(digest[:4], 'big') % 1_000_000:06d}"


def current_code(secret: str, now: float | None = None) -> str:
    now = time.time() if now is None else now
    return _code(secret, int(now // STEP))


def seconds_left(now: float | None = None) -> int:
    now = time.time() if now is None else now
    return STEP - int(now % STEP)


def verify_code(secret: str, code: str, now: float | None = None) -> bool:
    code = (code or "").strip()
    if len(code) != 6:
        return False
    now = time.time() if now is None else now
    window = int(now // STEP)
    return any(hmac.compare_digest(code, _code(secret, w)) for w in (window, window - 1))
