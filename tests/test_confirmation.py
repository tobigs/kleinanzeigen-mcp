"""Write confirmation modes: ``approval_required`` (default) and ``approval_not_required``."""

import logging
import os
import sys
from pathlib import Path

import httpx
import pytest
from mcp import Client, StdioServerParameters

from conftest import ToolFailed
from kleinanzeigen import confirmation, server as main
from samples import ad, detail, picture, posting_metadata, search

pytestmark = pytest.mark.anyio

MAIN = Path(__file__).resolve().parent.parent / "main.py"
WRITE_TOOLS = {
    "create_listing", "update_listing", "pause_listing", "activate_listing",
    "delete_listing", "upload_images", "send_message",
}

API = "api.kleinanzeigen.de"
GATEWAY = "gateway.kleinanzeigen.de"
PC = posting_metadata(attributes=[
    ("pc_zubehoer_software.art", "required", [("grafikkarten", "Grafikkarten")]),
    ("pc_zubehoer_software.versand", "required", [("ja", "Ja")]),
])
LISTING = dict(title="Grafikkarte", description="Funktionstüchtig", category=225, location_id=3331,
               price=12.5, price_type="VB",
               attributes={"pc_zubehoer_software.art": "grafikkarten", "pc_zubehoer_software.versand": "ja"},
               shipping=["DHL_001"])


@pytest.fixture
def signed_in(monkeypatch):
    monkeypatch.setenv("KLEINANZEIGEN_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("KLEINANZEIGEN_USER_EMAIL", "a@b.de")
    monkeypatch.setenv("KLEINANZEIGEN_USER_ID", "42")
    monkeypatch.setenv("KLEINANZEIGEN_TOKEN_FILE", "/tmp/kleinanzeigen-mcp-test-token-absent.json")


@pytest.fixture
def account_api(ka, signed_in, tmp_path, monkeypatch):
    """Every write route answers, so a test sees any mutation that slips through."""
    ka.on(API, "/api/ads/metadata/", PC)
    ka.on(API, "/api/users/42/ads", httpx.Response(204))
    ka.on(API, "/api/users/42/ads.json", httpx.Response(
        201, headers={"Location": "https://api.kleinanzeigen.de/api/users/42/ads/99.json"}))
    ka.on(API, "/api/users/42/ads/7.json", lambda request: (
        detail(7, "Bike", category="225") if request.method == "GET" else httpx.Response(204)))
    ka.on(API, "/api/users/42/ads/8.json", detail(8, "Helm", category="225"))
    ka.on(API, "/api/users/42/conversations", httpx.Response(201, json={"id": "c9"}))
    ka.on(GATEWAY, "/messagebox/api/users/42/conversations/c1", httpx.Response(204))
    ka.on(API, "/api/pictures.json", picture("https://img.kleinanzeigen.de/api/v1/prod-ads/images/ab/abc"))
    image = tmp_path / "dot.jpg"
    image.write_bytes(b"\xff\xd8\xff" + b"jpeg-bytes")
    monkeypatch.setenv("KA_UPLOAD_ROOTS", str(tmp_path))
    return image


def _writes(ka):
    return [request for request in ka.requests if request.method != "GET"]


def _calls(image):
    return [
        ("create_listing", LISTING),
        ("update_listing", {"ad_id": 7, "title": "Neu"}),
        ("update_listing", {"ad_id": 7, "price": 20, "price_type": "FIXED"}),
        ("pause_listing", {"ad_id": 7}),
        ("activate_listing", {"ad_id": 7}),
        ("delete_listing", {"ad_id": 7}),
        ("upload_images", {"paths": [str(image)]}),
        ("send_message", {"text": "Ja", "conversation_id": "c1"}),
        ("send_message", {"text": "Hallo", "ad_id": 7, "contact_name": "Max"}),
    ]


async def test_a_first_call_never_mutates(ka, call, account_api):
    for tool, args in _calls(account_api):
        preview = await call(tool, **args)
        assert preview["status"] == "confirmation_required", tool
        assert preview["action"] == tool
        assert preview["confirm_token"] and preview["expires_in_seconds"] == 600
        assert "explicitly approve" in preview["next_step"]
        # the retired confirm=true flag is not a way around the preview
        again = await call(tool, confirm=True, **args)
        assert again["status"] == "confirmation_required", tool
        assert again["confirm_token"] != preview["confirm_token"]
    assert _writes(ka) == []


async def test_a_valid_token_mutates_once(ka, call, account_api):
    for tool, args in _calls(account_api):
        preview = await call(tool, **args)
        done = await call(tool, confirm_token=preview["confirm_token"], **args)
        assert done["status"] != "confirmation_required", tool
        count = len(_writes(ka))
        with pytest.raises(ToolFailed, match="already used"):
            await call(tool, confirm_token=preview["confirm_token"], **args)
        assert len(_writes(ka)) == count, tool
    methods = [request.method for request in _writes(ka)]
    assert methods.count("DELETE") == 1 and methods.count("POST") == 4 and methods.count("PUT") == 4


async def test_a_wrong_tampered_or_expired_token_is_rejected(ka, call, account_api, monkeypatch):
    preview = await call("delete_listing", ad_id=7)
    token = preview["confirm_token"]
    expires, nonce, mac = token.split(".")
    flipped = mac[:-1] + ("0" if mac[-1] != "0" else "1")
    for bad, reason in [
        ("x", "not a token"),
        ("1.2.3", "not a token"),
        (f"{expires}.{nonce}.{flipped}", "does not match"),
        (f"{int(expires) + 3600}.{nonce}.{mac}", "does not match"),
        (f"{expires}.{'0' * 16}.{mac}", "does not match"),
        (f"{expires}.{nonce}.{mac.upper()}", "does not match"),
        (f"{expires}.{nonce}.ünicode", "does not match"),
    ]:
        with pytest.raises(ToolFailed, match=reason):
            await call("delete_listing", ad_id=7, confirm_token=bad)

    now = confirmation._now()
    monkeypatch.setattr(confirmation, "_now", lambda: now + confirmation.TTL_SECONDS + 1)
    with pytest.raises(ToolFailed, match="expired"):
        await call("delete_listing", ad_id=7, confirm_token=token)
    assert _writes(ka) == []


async def test_a_token_is_bound_to_its_action_and_arguments(ka, call, account_api):
    delete7 = (await call("delete_listing", ad_id=7))["confirm_token"]
    for tool, args in [
        ("pause_listing", {"ad_id": 7}),
        ("activate_listing", {"ad_id": 7}),
        ("delete_listing", {"ad_id": 8}),
        ("update_listing", {"ad_id": 7, "title": "Neu"}),
    ]:
        with pytest.raises(ToolFailed, match="does not match"):
            await call(tool, confirm_token=delete7, **args)

    pause7 = (await call("pause_listing", ad_id=7))["confirm_token"]
    with pytest.raises(ToolFailed, match="does not match"):
        await call("activate_listing", ad_id=7, confirm_token=pause7)

    title = (await call("update_listing", ad_id=7, title="Neu"))["confirm_token"]
    with pytest.raises(ToolFailed, match="does not match"):
        await call("update_listing", ad_id=7, title="Anders", confirm_token=title)
    with pytest.raises(ToolFailed, match="does not match"):
        await call("update_listing", ad_id=7, title="Neu", description="mehr", confirm_token=title)

    create = (await call("create_listing", **LISTING))["confirm_token"]
    with pytest.raises(ToolFailed, match="does not match"):
        await call("create_listing", confirm_token=create, **{**LISTING, "price": 99})
    for other in (["HERMES_001"], ["DHL_001", "HERMES_001"]):
        with pytest.raises(ToolFailed, match="does not match"):
            await call("create_listing", confirm_token=create, **{**LISTING, "shipping": other})

    ships = (await call("update_listing", ad_id=7, shipping=["DHL_001"]))["confirm_token"]
    with pytest.raises(ToolFailed, match="does not match"):
        await call("update_listing", ad_id=7, shipping=["DHL_002"], confirm_token=ships)

    with pytest.raises(ToolFailed, match="does not match"):
        await call("create_listing", confirm_token=create, **{**LISTING, "buy_now": True})
    buy_now_tok = (await call("update_listing", ad_id=7, buy_now=True))["confirm_token"]
    with pytest.raises(ToolFailed, match="does not match"):
        await call("update_listing", ad_id=7, buy_now=False, confirm_token=buy_now_tok)

    reply = (await call("send_message", text="Ja", conversation_id="c1"))["confirm_token"]
    with pytest.raises(ToolFailed, match="does not match"):
        await call("send_message", text="Nein", conversation_id="c1", confirm_token=reply)
    with pytest.raises(ToolFailed, match="does not match"):
        await call("send_message", text="Ja", ad_id=7, contact_name="Max", confirm_token=reply)

    upload = (await call("upload_images", paths=[str(account_api)]))["confirm_token"]
    account_api.write_bytes(b"\xff\xd8\xff" + b"other-bytes")
    with pytest.raises(ToolFailed, match="does not match"):
        await call("upload_images", paths=[str(account_api)], confirm_token=upload)
    assert _writes(ka) == []

    # the rejected attempts did not spend the token for its own call
    assert (await call("delete_listing", ad_id=7, confirm_token=delete7))["status"] == "deleted"


async def test_a_token_from_another_process_is_rejected(ka, call, account_api, monkeypatch):
    token = (await call("delete_listing", ad_id=7))["confirm_token"]
    monkeypatch.setattr(confirmation, "_KEY", b"\x00" * 32)
    with pytest.raises(ToolFailed, match="does not match"):
        await call("delete_listing", ad_id=7, confirm_token=token)
    assert _writes(ka) == []


@pytest.mark.parametrize("raw", [
    None, "", "   ", "true", "false", "off", "none", "skip", "1",
    "APPROVAL_NOT_REQUIRED", "approval_optional", "invalid",
])
async def test_missing_or_invalid_mode_falls_back_to_approval_required(ka, call, account_api, caplog, raw):
    with caplog.at_level(logging.WARNING, logger="kleinanzeigen.confirmation"):
        active = main.configure_confirmation_mode(raw)
    assert active == confirmation.APPROVAL_REQUIRED
    assert confirmation.get_mode() == confirmation.APPROVAL_REQUIRED
    assert confirmation.requires_approval() is True
    if raw is not None and str(raw).strip():
        assert any("falling back to safe default" in rec.message for rec in caplog.records)

    preview = await call("delete_listing", ad_id=7)
    assert preview["status"] == "confirmation_required"
    assert preview["confirm_token"]
    upload_preview = await call("upload_images", paths=[str(account_api)])
    assert upload_preview["status"] == "confirmation_required"
    assert _writes(ka) == []


async def test_approval_not_required_executes_every_write_directly(ka, call, account_api):
    active = main.configure_confirmation_mode(confirmation.APPROVAL_NOT_REQUIRED)
    assert active == confirmation.APPROVAL_NOT_REQUIRED
    assert confirmation.requires_approval() is False

    for tool, args in _calls(account_api):
        done = await call(tool, **args)
        assert done["status"] != "confirmation_required", tool
        assert "confirm_token" not in done, tool

    methods = [request.method for request in _writes(ka)]
    assert methods.count("DELETE") == 1 and methods.count("POST") == 4 and methods.count("PUT") == 4


async def test_approval_not_required_preserves_auth_safety_checks_and_reads(
    ka, call, tmp_path, monkeypatch
):
    main.configure_confirmation_mode(confirmation.APPROVAL_NOT_REQUIRED)

    # 1. Authentication is still required for account writes.
    for tool, args in [
        ("create_listing", LISTING),
        ("update_listing", {"ad_id": 7, "title": "Neu"}),
        ("pause_listing", {"ad_id": 7}),
        ("activate_listing", {"ad_id": 7}),
        ("delete_listing", {"ad_id": 7}),
        ("send_message", {"text": "Hallo", "conversation_id": "c1"}),
    ]:
        with pytest.raises(ToolFailed, match="KLEINANZEIGEN_ACCESS_TOKEN"):
            await call(tool, **args)
    assert ka.requests == []

    # 2. Upload safety checks (KA_UPLOAD_ROOTS and image magic bytes) remain enforced.
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"\xff\xd8\xff" + b"jpeg")
    not_image = allowed / "notes.txt"
    not_image.write_text("hello", encoding="utf-8")
    monkeypatch.setenv("KA_UPLOAD_ROOTS", str(allowed))

    with pytest.raises(ToolFailed, match="KA_UPLOAD_ROOTS"):
        await call("upload_images", paths=[str(outside)])
    with pytest.raises(ToolFailed, match="not a JPEG, PNG, GIF or WebP"):
        await call("upload_images", paths=[str(not_image)])
    assert ka.requests == []

    # 3. Schema/shipping validation still blocks invalid writes before mutation.
    monkeypatch.setenv("KLEINANZEIGEN_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("KLEINANZEIGEN_USER_EMAIL", "a@b.de")
    monkeypatch.setenv("KLEINANZEIGEN_USER_ID", "42")
    ka.on(API, "/api/ads/metadata/", PC)
    ka.on(API, "/api/users/42/ads.json", search([ad(7, "Bike")]))
    ka.on(GATEWAY, "/messagebox/api/users/42/conversations", {"conversations": []})

    bad_listing = {**LISTING, "shipping": None}
    with pytest.raises(ToolFailed, match="requires at least one shipping option"):
        await call("create_listing", **bad_listing)
    assert _writes(ka) == []

    # 4. Read-only tools remain unaffected.
    assert (await call("get_my_listings"))["results"][0]["id"] == "7"
    assert (await call("get_messages"))["count"] == 0
    assert (await call("list_categories", query="pc-zubehör"))["categories"][0]["id"] == 225


@pytest.mark.parametrize("env_value, cli_args, expected_mode", [
    (None, [], confirmation.APPROVAL_REQUIRED),
    ("invalid_mode", [], confirmation.APPROVAL_REQUIRED),
    (confirmation.APPROVAL_REQUIRED, [], confirmation.APPROVAL_REQUIRED),
    (confirmation.APPROVAL_NOT_REQUIRED, [], confirmation.APPROVAL_NOT_REQUIRED),
    (confirmation.APPROVAL_REQUIRED, ["--confirmation-mode", confirmation.APPROVAL_NOT_REQUIRED],
     confirmation.APPROVAL_NOT_REQUIRED),
    (confirmation.APPROVAL_NOT_REQUIRED, ["--confirmation-mode", confirmation.APPROVAL_REQUIRED],
     confirmation.APPROVAL_REQUIRED),
    (confirmation.APPROVAL_NOT_REQUIRED, ["--confirmation-mode", "bogus"],
     confirmation.APPROVAL_REQUIRED),
])
async def test_stdio_server_configures_mode_via_env_and_cli(env_value, cli_args, expected_mode):
    env = {k: v for k, v in os.environ.items() if k != confirmation.MODE_ENV}
    if env_value is not None:
        env[confirmation.MODE_ENV] = env_value
    server = StdioServerParameters(
        command=sys.executable,
        args=[str(MAIN), "--stdio", *cli_args],
        cwd=str(MAIN.parent),
        env=env,
    )
    async with Client(server) as client:
        instructions = client.instructions
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    assert f"Write confirmation mode: {expected_mode}." in instructions
    for name in WRITE_TOOLS:
        tool = tools[name]
        assert f"Mode: {expected_mode}." in tool.description, name
        has_token = "confirm_token" in tool.input_schema["properties"]
        assert has_token is (expected_mode == confirmation.APPROVAL_REQUIRED), name
