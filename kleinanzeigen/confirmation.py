"""Confirmation gate for account writes (including photo uploads).

Two explicit server-configured modes are supported via
``KLEINANZEIGEN_CONFIRMATION_MODE`` (or ``--confirmation-mode``):

- ``approval_required`` (default): A write tool called without ``confirm_token``
  only previews. The preview carries an HMAC-SHA256 token over the action name,
  a canonical JSON form of the normalized arguments, an expiry and a nonce,
  keyed by a secret that is random per process. The write runs only when the
  same action comes back with the same arguments and that token before it
  expires. Each token works once.
- ``approval_not_required``: Authorized writes execute directly without a
  preview or confirmation token.

Missing or invalid configuration always falls back to ``approval_required``.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from typing import Optional

from mcp.server.mcpserver.exceptions import ToolError


MODE_ENV = "KLEINANZEIGEN_CONFIRMATION_MODE"
APPROVAL_REQUIRED = "approval_required"
APPROVAL_NOT_REQUIRED = "approval_not_required"
VALID_MODES = (APPROVAL_REQUIRED, APPROVAL_NOT_REQUIRED)

TTL_SECONDS = 600
_KEY = secrets.token_bytes(32)
_spent: dict = {}  # nonce -> expiry, so a token works once
_NONCE = re.compile(r"[0-9a-f]{16}")

logger = logging.getLogger(__name__)

NEXT_STEP = (
    "Nothing was changed. Show this preview to the user. Only after they explicitly "
    "approve this exact action, call the tool again with the same arguments and this "
    "confirm_token."
)
_AGAIN = " Call the tool again without confirm_token for a fresh preview."


def parse_mode(value: Optional[str], *, source: str = MODE_ENV) -> str:
    """Resolve an explicit confirmation mode, falling back to ``approval_required``
    when the value is missing, blank, or invalid."""
    if value is None:
        return APPROVAL_REQUIRED
    cleaned = str(value).strip()
    if not cleaned:
        return APPROVAL_REQUIRED
    if cleaned in VALID_MODES:
        return cleaned
    logger.warning(
        "Invalid %s=%r; falling back to safe default %r (valid values: %s).",
        source,
        value,
        APPROVAL_REQUIRED,
        ", ".join(VALID_MODES),
    )
    return APPROVAL_REQUIRED


_mode: str = parse_mode(os.environ.get(MODE_ENV))


def get_mode() -> str:
    """Return the active write confirmation mode."""
    return _mode


def set_mode(value: Optional[str], *, source: str = MODE_ENV) -> str:
    """Set and return the active write confirmation mode."""
    global _mode
    _mode = parse_mode(value, source=source)
    return _mode


def requires_approval() -> bool:
    """True when write tools require a preview and one-use confirm_token."""
    return _mode == APPROVAL_REQUIRED


def _now() -> float:
    return time.time()


def _mac(action: str, params, expires: int, nonce: str) -> str:
    canonical = json.dumps({"action": action, "params": params}, sort_keys=True,
                           separators=(",", ":"), ensure_ascii=False, default=str)
    message = f"{expires}.{nonce}.".encode() + canonical.encode("utf-8")
    return hmac.new(_KEY, message, hashlib.sha256).hexdigest()


def issue(action: str, params) -> str:
    """A token for exactly this action and these arguments."""
    expires = int(_now()) + TTL_SECONDS
    nonce = secrets.token_hex(8)
    return f"{expires}.{nonce}.{_mac(action, params, expires, nonce)}"


def redeem(token: str, action: str, params) -> None:
    """Accept ``token`` once for this action and these arguments, or raise."""
    parts = str(token).strip().split(".")
    if len(parts) != 3 or not parts[0].isdigit() or not _NONCE.fullmatch(parts[1]):
        raise ToolError("confirm_token is not a token this server issued." + _AGAIN)
    expires, nonce, mac = int(parts[0]), parts[1], parts[2]
    if not hmac.compare_digest(mac.encode("utf-8"), _mac(action, params, expires, nonce).encode("ascii")):
        raise ToolError(
            "confirm_token does not match this action and these arguments, or was altered." + _AGAIN)
    now = _now()
    if now >= expires:
        raise ToolError("confirm_token has expired." + _AGAIN)
    for key, until in list(_spent.items()):
        if until <= now:
            del _spent[key]
    if nonce in _spent:
        raise ToolError("confirm_token was already used." + _AGAIN)
    _spent[nonce] = expires


def hold(confirm_token, action: str, params, preview: dict):
    """In ``approval_required`` mode, return the preview plus a fresh token when
    no token was passed, or ``None`` once a passed token is accepted (a rejected
    token raises). In ``approval_not_required`` mode, allow the write directly."""
    if not requires_approval():
        return None
    if confirm_token is None or not str(confirm_token).strip():
        return {
            "status": "confirmation_required",
            "action": action,
            **preview,
            "confirm_token": issue(action, params),
            "expires_in_seconds": TTL_SECONDS,
            "next_step": NEXT_STEP,
        }
    redeem(confirm_token, action, params)
    return None
