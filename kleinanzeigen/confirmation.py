"""Two-step confirmation for account writes.

A write tool called without ``confirm_token`` only previews. The preview
carries a token: an HMAC-SHA256 over the action name, a canonical JSON form of
the normalized arguments, an expiry and a nonce, keyed by a secret that is
random per process. The write runs only when the same action comes back with
the same arguments and that token before it expires. Each token works once.

This forces a preview round trip, so one tool call can never mutate. It cannot
prove that a person read the preview; the tool descriptions tell the model to
pass the token only after the user approved, and the MCP client's own approval
prompt is the human gate.
"""

import hashlib
import hmac
import json
import re
import secrets
import time

from mcp.server.mcpserver.exceptions import ToolError


TTL_SECONDS = 600
_KEY = secrets.token_bytes(32)
_spent: dict = {}  # nonce -> expiry, so a token works once
_NONCE = re.compile(r"[0-9a-f]{16}")

NEXT_STEP = (
    "Nothing was changed. Show this preview to the user. Only after they explicitly "
    "approve this exact action, call the tool again with the same arguments and this "
    "confirm_token."
)
_AGAIN = " Call the tool again without confirm_token for a fresh preview."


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
    """The preview plus a fresh token when no token was passed; ``None`` once a
    passed token is accepted. A rejected token raises."""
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
