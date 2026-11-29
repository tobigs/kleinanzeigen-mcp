"""Failures reach the model as is_error results that say what went wrong."""

import re
from pathlib import Path

import httpx
import pytest

from conftest import ToolFailed
from kleinanzeigen import api

pytestmark = pytest.mark.anyio

API = "api.kleinanzeigen.de"
ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("tool, args, message", [
    ("search_kleinanzeigen", {}, "Provide 'query'"),
    ("search_kleinanzeigen", {"query": "x", "rows": 0}, "rows must be at least 1"),
    ("search_kleinanzeigen", {"query": "x", "offset": -1}, "offset must not be negative"),
    ("search_kleinanzeigen", {"query": "x", "min_price": 500, "max_price": 10}, "min_price .* is above max_price"),
    ("search_kleinanzeigen", {"query": "x", "category": "Grafikkarten"}, "Unknown category"),
    ("get_category_filters", {"category": "Gibtsnicht"}, "Unknown category"),
])
async def test_bad_arguments_explain_themselves(ka, call, tool, args, message):
    with pytest.raises(ToolFailed, match=message):
        await call(tool, **args)


async def test_upstream_failures_are_phrased(ka, call):
    ka.on(API, "/api/ads/1.json", httpx.Response(404))
    with pytest.raises(ToolFailed, match="no ad found"):
        await call("get_ad_detail", ad_id=1)
    with pytest.raises(ToolFailed, match="no ad found"):
        await call("get_ad_images", ad_id=1)
    ka.on(API, "/api/ads.json", httpx.Response(503))
    with pytest.raises(ToolFailed, match=r"failed on the search request \(HTTP 503\)"):
        await call("search_kleinanzeigen", query="x")


async def test_a_seller_with_both_halves_failing_is_an_error(ka, call):
    ka.on(API, "/api/users/public/", httpx.Response(403, text="Ihre IP wurde gesperrt"))
    ka.on("gateway.kleinanzeigen.de", "/", httpx.Response(500))
    with pytest.raises(ToolFailed, match="profile: .*blocked this IP range.*; reputation: "):
        await call("get_seller_info", seller_id=1)


async def test_a_refused_credential_names_the_file_that_holds_it(ka, call):
    ka.on(API, "/api/ads/1.json", httpx.Response(401))
    with pytest.raises(ToolFailed, match="client credential") as failed:
        await call("get_ad_detail", ad_id=1)
    path = re.search(r"credential in (\S+) \(KA_BASIC_AUTH\)", str(failed.value)).group(1)
    assert "KA_BASIC_AUTH = " in (ROOT / path).read_text()


async def test_a_read_tool_keeps_4xx_errors_short(ka, call):
    error = {"{http://www.ebayclassifiedsgroup.com/schema/types/v1}api-base-error": {"value": {
        "api-errors": {"api-error": [{"message": "bad field", "field": "shippingOptions", "detail": "y" * 500}]}}}}
    ka.on(API, "/api/ads/1.json", httpx.Response(400, json=error))
    with pytest.raises(ToolFailed) as failed:
        await call("get_ad_detail", ad_id=1)
    text = str(failed.value)
    assert "rejected the ad request (400); check the arguments you passed" in text
    assert "shippingOptions" not in text and "Server response" not in text

    ka.on(API, "/api/ads/1.json", httpx.Response(400, json={"errors": [{"message": "m" * 1000}]}))
    with pytest.raises(ToolFailed) as failed:
        await call("get_ad_detail", ad_id=1)
    assert "m" * 300 in str(failed.value) and "m" * 301 not in str(failed.value)

    page = "<html><body>" + "<p>CDN error</p>" * 400 + "</body></html>"
    ka.on(API, "/api/ads.json", httpx.Response(422, text=page))
    with pytest.raises(ToolFailed) as failed:
        await call("search_kleinanzeigen", query="x")
    assert "CDN error" not in str(failed.value) and len(str(failed.value)) < 400


def test_a_write_4xx_carries_the_whole_server_answer():
    error = ('{"{http://www.ebayclassifiedsgroup.com/schema/types/v1}api-base-error": {"value": {"api-errors": '
             '{"api-error": [{"message": "bad field", "field": "shippingOptions", "detail": "' + "y" * 500 + '"}]}}}}')
    text = api.upstream_message(400, "listing", error, full=True)
    assert "rejected the listing request (400): bad field. Server response: {" in text
    assert '"field":"shippingOptions"' in text and "y" * 500 in text
    assert api.upstream_message(422, "listing", "<html>\n  <p>nope</p>\n</html>", full=True) == (
        "Kleinanzeigen rejected the listing request (422). Server response: <html> <p>nope</p> </html>")
    assert api.upstream_message(400, "listing", "z" * 5000, full=True).endswith(
        "z" * 4000 + "... (1000 more characters)")
    # the special cases keep their own wording
    assert "account login" in api.upstream_message(401, "listing", "mandatory for /users", full=True)
    assert "no listing found" in api.upstream_message(404, "listing", "x", full=True)
