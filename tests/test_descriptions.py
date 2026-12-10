"""What every client loads up front: the server instructions and tool listing."""

import inspect
import json

import pytest
from mcp import Client

from kleinanzeigen import confirmation, server as main

pytestmark = pytest.mark.anyio

WRITE_TOOLS = {
    "create_listing", "update_listing", "pause_listing", "activate_listing",
    "delete_listing", "upload_images", "send_message",
}


@pytest.mark.parametrize("mode", [confirmation.APPROVAL_REQUIRED, confirmation.APPROVAL_NOT_REQUIRED])
async def test_instructions_reach_the_client_and_name_every_tool(mode):
    main.configure_confirmation_mode(mode)
    async with Client(main.mcp) as client:
        instructions = client.instructions
        tools = (await client.list_tools()).tools
    assert instructions == main.INSTRUCTIONS
    assert f"Write confirmation mode: {mode}." in instructions
    for tool in tools:
        assert tool.name in instructions, tool.name


@pytest.mark.parametrize("mode", [confirmation.APPROVAL_REQUIRED, confirmation.APPROVAL_NOT_REQUIRED])
async def test_descriptions_are_dedented_and_the_listing_stays_small(mode):
    main.configure_confirmation_mode(mode)
    async with Client(main.mcp) as client:
        tools = (await client.list_tools()).tools
    for tool in tools:
        assert tool.description == inspect.cleandoc(tool.description), tool.name
        assert not tool.description.startswith(" ")
    listing = json.dumps([tool.model_dump(exclude_none=True) for tool in tools], ensure_ascii=False)
    # Discovery tools sit just under 8k. The seller tools add their own schemas;
    # the cap still rejects a listing that has grown by another large tool.
    assert len(listing) < 15000


def _schema_titles(node) -> bool:
    """True when a schema node carries pydantic's ``title`` metadata. A property
    that is itself named title is the parameter, not that metadata."""
    if isinstance(node, dict):
        if "title" in node:
            return True
        for key, child in node.items():
            if key == "properties" and isinstance(child, dict):
                if any(_schema_titles(prop) for prop in child.values()):
                    return True
            elif _schema_titles(child):
                return True
    elif isinstance(node, list):
        return any(_schema_titles(item) for item in node)
    return False


@pytest.mark.parametrize("mode", [confirmation.APPROVAL_REQUIRED, confirmation.APPROVAL_NOT_REQUIRED])
async def test_schemas_carry_no_titles_or_null_branches(mode):
    main.configure_confirmation_mode(mode)
    async with Client(main.mcp) as client:
        tools = (await client.list_tools()).tools
    for tool in tools:
        text = json.dumps(tool.input_schema)
        assert not _schema_titles(tool.input_schema) and '"null"' not in text, tool.name


async def test_write_tool_descriptions_and_schemas_reflect_active_mode_and_reads_stay_identical():
    main.configure_confirmation_mode(confirmation.APPROVAL_REQUIRED)
    async with Client(main.mcp) as client:
        req_tools = {t.name: t for t in (await client.list_tools()).tools}

    main.configure_confirmation_mode(confirmation.APPROVAL_NOT_REQUIRED)
    async with Client(main.mcp) as client:
        direct_tools = {t.name: t for t in (await client.list_tools()).tools}

    assert set(req_tools) == set(direct_tools)
    for name in req_tools:
        req_tool, direct_tool = req_tools[name], direct_tools[name]
        assert req_tool.annotations == direct_tool.annotations, name
        if name not in WRITE_TOOLS:
            assert req_tool.description == direct_tool.description, name
            assert req_tool.input_schema == direct_tool.input_schema, name
            assert "confirm_token" not in (req_tool.input_schema.get("properties") or {}), name
            continue

        assert "Mode: approval_required." in req_tool.description, name
        assert "confirm_token" in req_tool.description, name
        assert "confirm_token" in req_tool.input_schema["properties"], name
        assert "confirm_token" not in (req_tool.input_schema.get("required") or []), name

        assert "Mode: approval_not_required." in direct_tool.description, name
        assert "Executes immediately" in direct_tool.description, name
        assert "Preview shows old and new values" not in direct_tool.description, name
        assert "confirm_token" not in direct_tool.input_schema["properties"], name
        assert direct_tool.input_schema.get("required") == req_tool.input_schema.get("required"), name
