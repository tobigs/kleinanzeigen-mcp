"""Browser login stores a token. It never submits a password."""

import asyncio
import base64
import json
import os
import stat

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from kleinanzeigen import account

pytestmark = pytest.mark.anyio


def _jwt(email: str) -> str:
    def part(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return ".".join([part({"alg": "none"}), part({"email": email}), "sig"])


@pytest.fixture
def token_file(monkeypatch, tmp_path):
    path = tmp_path / "token.json"
    monkeypatch.setenv("KLEINANZEIGEN_TOKEN_FILE", str(path))
    for name in ("KLEINANZEIGEN_ACCESS_TOKEN", "KLEINANZEIGEN_USER_EMAIL", "KLEINANZEIGEN_USER_ID",
                 "KLEINANZEIGEN_REFRESH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return path


def test_the_login_url_is_the_real_authorize_endpoint():
    url = account.build_login("verifier", "challenge", "state")
    assert url.startswith("https://login.kleinanzeigen.de/authorize?")
    assert "client_id=uV5j90myVPc2XzEOFuWUD2At17OACEGQ" in url
    assert "code_challenge=challenge" in url and "code_challenge_method=S256" in url
    assert "password" not in url


async def test_complete_login_exchanges_the_code_and_stores_the_account(ka, token_file):
    ka.on("login.kleinanzeigen.de", "/oauth/token", {
        "access_token": "access-1", "refresh_token": "refresh-1", "expires_in": 3600,
        "id_token": _jwt("a@b.de"),
    })
    ka.on("api.kleinanzeigen.de", "/api/users/", {"id": 42, "contactName": "Ada"})
    signed_in = await account.complete_login(
        "https://login.kleinanzeigen.de/android/com.ebay.kleinanzeigen/callback?code=abc&state=st",
        "verifier", "st")
    assert (signed_in.user_id, signed_in.email, signed_in.token) == ("42", "a@b.de", "access-1")
    saved = json.loads(token_file.read_text())
    assert saved["refresh_token"] == "refresh-1" and saved["user_id"] == "42"
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    profile = ka.sent("/api/users/")[0]
    assert profile.headers["x-ecg-authorization-user"] == "email=a@b.de,access=access-1"
    assert "code" not in token_file.read_text()


async def test_a_state_mismatch_does_not_call_the_token_endpoint(ka, token_file):
    with pytest.raises(ToolError, match="state"):
        await account.complete_login("https://login.kleinanzeigen.de/callback?code=abc&state=other", "v", "st")
    assert ka.requests == []


async def test_an_expired_refresh_token_is_exchanged_once(ka, token_file):
    token_file.write_text(json.dumps({
        "access_token": "old", "refresh_token": "refresh-1", "expires_at": 0,
        "email": "a@b.de", "user_id": "42",
    }))
    os.chmod(token_file, 0o600)
    ka.on("login.kleinanzeigen.de", "/oauth/token", {
        "access_token": "new", "refresh_token": "refresh-2", "expires_in": 120,
    })
    signed_in = await account.require_account()
    assert signed_in.token == "new"
    assert json.loads(token_file.read_text())["refresh_token"] == "refresh-2"
    assert len(ka.sent("/oauth/token")) == 1


async def test_concurrent_calls_with_an_expired_token_refresh_once(monkeypatch, token_file):
    token_file.write_text(json.dumps({
        "access_token": "old", "refresh_token": "refresh-1", "expires_at": 0,
        "email": "a@b.de", "user_id": "42",
    }))
    os.chmod(token_file, 0o600)
    spent = []

    async def token_request(payload):
        spent.append(payload["refresh_token"])
        # hand the loop to the other call while this exchange is in flight
        loop = asyncio.get_running_loop()
        waiter = loop.create_future()
        loop.call_soon(waiter.set_result, None)
        await waiter
        return {"access_token": "new", "refresh_token": "refresh-2", "expires_in": 3600}

    monkeypatch.setattr(account, "_token_request", token_request)
    first, second = await asyncio.gather(account.require_account(), account.require_account())
    assert first.token == second.token == "new"
    assert spent == ["refresh-1"]
    assert json.loads(token_file.read_text())["refresh_token"] == "refresh-2"


def test_the_token_file_is_written_owner_only_without_touching_a_named_folder(monkeypatch, tmp_path):
    named = tmp_path / "mine"
    named.mkdir()
    named.chmod(0o755)
    monkeypatch.setenv("KLEINANZEIGEN_TOKEN_FILE", str(named / "token.json"))
    account.write_store({"access_token": "a"})
    account.write_store({"access_token": "b"})
    assert stat.S_IMODE(named.stat().st_mode) == 0o755
    assert stat.S_IMODE((named / "token.json").stat().st_mode) == 0o600
    assert json.loads((named / "token.json").read_text()) == {"access_token": "b"}
    assert [item.name for item in named.iterdir()] == ["token.json"]

    created = tmp_path / "new" / "deeper"
    monkeypatch.setenv("KLEINANZEIGEN_TOKEN_FILE", str(created / "token.json"))
    account.write_store({"access_token": "c"})
    assert stat.S_IMODE(created.stat().st_mode) == 0o700
    assert stat.S_IMODE((created / "token.json").stat().st_mode) == 0o600


def test_a_failed_token_write_leaves_no_temp_file(monkeypatch, tmp_path):
    monkeypatch.setenv("KLEINANZEIGEN_TOKEN_FILE", str(tmp_path / "token.json"))
    with pytest.raises(TypeError):
        account.write_store({"bad": object()})
    assert list(tmp_path.iterdir()) == []
