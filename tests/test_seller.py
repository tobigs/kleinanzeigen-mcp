"""Seller tools through an MCP client. The account is an env token, never a password."""

import httpx
import pytest

from conftest import ToolFailed
from samples import ad, attribute, detail, picture, posting_metadata, search, wrapped

pytestmark = pytest.mark.anyio

API = "api.kleinanzeigen.de"
GATEWAY = "gateway.kleinanzeigen.de"
PC = posting_metadata(attributes=[
    ("pc_zubehoer_software.art", "required", [("grafikkarten", "Grafikkarten")]),
    ("pc_zubehoer_software.versand", "required", [("ja", "Ja")]),
])
ATTRS = {"pc_zubehoer_software.art": "grafikkarten", "pc_zubehoer_software.versand": "ja"}


@pytest.fixture
def signed_in(monkeypatch):
    monkeypatch.setenv("KLEINANZEIGEN_ACCESS_TOKEN", "tok")
    monkeypatch.setenv("KLEINANZEIGEN_USER_EMAIL", "a@b.de")
    monkeypatch.setenv("KLEINANZEIGEN_USER_ID", "42")
    monkeypatch.setenv("KLEINANZEIGEN_TOKEN_FILE", "/tmp/kleinanzeigen-mcp-test-token-absent.json")


@pytest.fixture
def signed_out(monkeypatch):
    for name in ("KLEINANZEIGEN_ACCESS_TOKEN", "KLEINANZEIGEN_USER_EMAIL", "KLEINANZEIGEN_USER_ID",
                 "KLEINANZEIGEN_REFRESH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KLEINANZEIGEN_TOKEN_FILE", "/tmp/kleinanzeigen-mcp-test-token-absent.json")


async def approved(call, tool, **args):
    """Preview, then send the same call back with the preview's token, as a
    client does after the user approves."""
    preview = await call(tool, **args)
    assert preview["status"] == "confirmation_required", preview
    return await call(tool, confirm_token=preview["confirm_token"], **args)


def _listing(**kwargs):
    base = dict(title="Grafikkarte", description="Funktionstüchtig", category=225, location_id=3331,
                price=12.5, price_type="VB", attributes=ATTRS, shipping=["DHL_001"])
    base.update(kwargs)
    return base


async def test_listing_tools_refuse_without_an_account(ka, call, signed_out):
    with pytest.raises(ToolFailed, match="KLEINANZEIGEN_ACCESS_TOKEN"):
        await call("get_my_listings")
    with pytest.raises(ToolFailed, match="KLEINANZEIGEN_ACCESS_TOKEN"):
        await call("delete_listing", ad_id=7, confirm_token="x")
    assert ka.requests == []


async def test_public_search_does_not_send_the_account_token(ka, call, signed_in):
    ka.on(API, "/api/ads.json", search([]))
    await call("search_kleinanzeigen", query="x")
    headers = ka.sent("/api/ads.json")[0].headers
    assert "x-ecg-authorization-user" not in headers
    assert headers["authorization"].startswith("Basic ")


async def test_my_listings_use_the_account_header(ka, call, signed_in):
    ka.on(API, "/api/users/42/ads.json", search([ad(7, "Bike", description="rot")]))
    result = await call("get_my_listings", rows=10)
    assert result["results"][0]["title"] == "Bike"
    assert result["results"][0]["ad_status"] == "ACTIVE"
    assert result["results"][0]["ships"] is True
    sent = ka.sent("/api/users/42/ads.json")[0]
    assert sent.headers["x-ecg-authorization-user"] == "email=a@b.de,access=tok"
    assert sent.url.params["page"] == "0" and sent.url.params["size"] == "10"
    assert "shipping-options" in sent.url.params["_in"].split(",")


async def test_a_rejected_account_token_is_not_blamed_on_the_app_credential(ka, call, signed_in):
    ka.on(API, "/api/users/42/ads.json", httpx.Response(
        401, text='<?xml version="1.0"?><api-base-error><api-errors><api-error>'
                  "<message>Authentication is mandatory for /users resource. "
                  "check X-ECG-Authorization-User</message></api-error></api-errors></api-base-error>"))
    with pytest.raises(ToolFailed, match="account login"):
        await call("get_my_listings")


async def test_get_retries_and_create_does_not(ka, call, signed_in):
    state = {"n": 0}

    def flaky(_request):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(503, text="busy")
        return search([ad(7, "Bike")])

    ka.on(API, "/api/users/42/ads.json", flaky)
    assert (await call("get_my_listings"))["results"][0]["id"] == "7"
    assert state["n"] == 2

    posts = {"n": 0}

    def once(_request):
        posts["n"] += 1
        return httpx.Response(500, text="<message>nope</message>")

    ka.on(API, "/api/ads/metadata/225.json", PC)
    ka.on(API, "/api/users/42/ads.json", once)
    with pytest.raises(ToolFailed, match="nope"):
        await approved(call, "create_listing", **_listing())
    assert posts["n"] == 1


async def test_create_previews_then_posts_the_schema_body(ka, call, signed_in):
    ka.on(API, "/api/ads/metadata/225.json", PC)
    preview = await call("create_listing", **_listing())
    assert preview["status"] == "confirmation_required"
    assert preview["price_type"] == "PLEASE_CONTACT"
    assert all(request.method == "GET" for request in ka.requests)

    ka.on(API, "/api/users/42/ads.json", httpx.Response(
        201, headers={"Location": "https://api.kleinanzeigen.de/api/users/42/ads/99.json"}))
    created = await approved(call, "create_listing", **_listing(title="A & B"))
    assert created["id"] == "99"
    sent = [request for request in ka.requests if request.method == "POST"][-1]
    body = sent.content.decode()
    assert "PLEASE_CONTACT" in body and "grafikkarten" in body and "a@b.de" in body
    assert "A &amp; B" in body and "latitude" not in body
    assert sent.headers["content-type"].startswith("application/xml")


async def test_create_rejects_a_bad_attribute_before_posting(ka, call, signed_in):
    ka.on(API, "/api/ads/metadata/225.json", PC)
    with pytest.raises(ToolFailed, match="pc_zubehoer_software.versand"):
        await call("create_listing", **_listing(attributes={"pc_zubehoer_software.art": "grafikkarten"},
                                                shipping=None))
    assert [request.method for request in ka.requests] == ["GET"]


async def test_update_pause_activate_and_delete_need_a_token(ka, call, signed_in):
    ka.on(API, "/api/users/42/ads/paused/", httpx.Response(204))
    ka.on(API, "/api/users/42/ads/active/", httpx.Response(204))
    ka.on(API, "/api/users/42/ads/7", httpx.Response(204))
    ka.on(API, "/api/users/42/ads/7.json", detail(7, "Bike"))
    preview = await call("update_listing", ad_id=7, title="Neu")
    assert preview["status"] == "confirmation_required"
    assert preview["changes"] == {"title": {"old": "Bike", "new": "Neu"}}
    assert all(request.method == "GET" for request in ka.requests)
    updated = await call("update_listing", ad_id=7, title="Neu", confirm_token=preview["confirm_token"])
    assert updated["fields"] == ["title"]
    put = ka.sent("/api/users/42/ads/7.json")[-1]
    assert put.method == "PUT" and "<ad:title>Neu</ad:title>" in put.content.decode()

    paused = await call("pause_listing", ad_id=7)
    assert paused["status"] == "confirmation_required" and paused["title"] == "Bike"
    assert not any(request.method == "PUT" and "paused" in request.url.path for request in ka.requests)
    await call("pause_listing", ad_id=7, confirm_token=paused["confirm_token"])
    assert any(request.method == "PUT" and request.url.path.endswith("/ads/paused/7.json") for request in ka.requests)

    await approved(call, "activate_listing", ad_id=7)
    assert any(request.method == "PUT" and request.url.path.endswith("/ads/active/7.json") for request in ka.requests)

    deleted = await call("delete_listing", ad_id=7)
    assert deleted["permanent"] is True
    assert not any(request.method == "DELETE" for request in ka.requests)
    await call("delete_listing", ad_id=7, confirm_token=deleted["confirm_token"])
    assert any(request.method == "DELETE" and request.url.path.endswith("/ads/7") for request in ka.requests)


async def test_upload_checks_the_file_then_posts_it(ka, call, tmp_path, monkeypatch):
    image = tmp_path / "dot.jpg"
    image.write_bytes(b"\xff\xd8\xff" + b"jpeg-bytes")
    monkeypatch.setenv("KA_UPLOAD_ROOTS", str(tmp_path))
    preview = await call("upload_images", paths=[str(image)])
    assert preview["status"] == "confirmation_required" and ka.requests == []
    ka.on(API, "/api/pictures.json", picture("https://img.kleinanzeigen.de/api/v1/prod-ads/images/ab/abc"))
    uploaded = await call("upload_images", paths=[str(image)], confirm_token=preview["confirm_token"])
    assert uploaded["images"][0]["url"] == (
        "https://img.kleinanzeigen.de/api/v1/prod-ads/images/ab/abc?AccessKeyId=test&jwt=xxl"
    )
    rels = [item["rel"] for item in uploaded["images"][0]["links"]]
    assert rels == ["thumbnail", "teaser", "large", "extraLarge", "XXL", "canonicalUrl"]
    assert uploaded["images"][0]["links"][-1]["href"].endswith("?rule=$_{imageId}.JPG")
    sent = ka.sent("/api/pictures.json")[0]
    assert sent.headers["content-type"].startswith("multipart/form-data")
    assert "x-ecg-authorization-user" not in sent.headers
    assert b"\xff\xd8\xff" in sent.content
    other = tmp_path / "note.txt"
    other.write_bytes(b"hello")
    with pytest.raises(ToolFailed, match="JPEG"):
        await call("upload_images", paths=[str(other)])
    outside = tmp_path.parent / "outside.jpg"
    outside.write_bytes(b"\xff\xd8\xff")
    with pytest.raises(ToolFailed, match="KA_UPLOAD_ROOTS"):
        await call("upload_images", paths=[str(outside)])


async def test_upload_attaches_account_header_when_signed_in_and_create_echoes_all_links(
    ka, call, tmp_path, monkeypatch, signed_in
):
    image = tmp_path / "photo.jpg"
    image.write_bytes(b"\xff\xd8\xff" + b"jpeg-bytes")
    monkeypatch.setenv("KA_UPLOAD_ROOTS", str(tmp_path))
    base = "https://img.kleinanzeigen.de/api/v1/prod-ads/images/ab/abc"
    ka.on(API, "/api/pictures.json", picture(base))
    uploaded = await approved(call, "upload_images", paths=[str(image)])
    upload_req = ka.sent("/api/pictures.json")[0]
    assert upload_req.headers["x-ecg-authorization-user"] == "email=a@b.de,access=tok"

    ka.on(API, "/api/ads/metadata/225.json", PC)
    ka.on(API, "/api/users/42/ads.json", httpx.Response(
        201,
        headers={"Location": "https://api.kleinanzeigen.de/api/users/42/ads/99.json"},
        json=detail(99, "Grafikkarte", images=1),
    ))
    created = await approved(call, "create_listing", **_listing(picture_urls=[uploaded["images"][0]["url"]]))
    assert created["id"] == "99"
    assert created["image_count"] == 1
    assert "warning" not in created
    post_body = [r for r in ka.requests if r.method == "POST" and r.url.path.endswith("/ads.json")][-1].content.decode()
    for rel, query in (
        ("thumbnail", "AccessKeyId=test&amp;jwt=thumb"),
        ("teaser", "AccessKeyId=test&amp;jwt=teaser"),
        ("large", "AccessKeyId=test&amp;jwt=large"),
        ("extraLarge", "AccessKeyId=test&amp;jwt=xl"),
        ("XXL", "AccessKeyId=test&amp;jwt=xxl"),
        ("canonicalUrl", "rule=$_{imageId}.JPG"),
    ):
        assert f'<pic:link rel="{rel}" href="{base}?{query}"/>' in post_body
    assert '<shipping:shipping-option id="DHL_001"/>' in post_body


async def test_create_read_back_warns_when_server_drops_pictures_despite_201(ka, call, signed_in):
    ka.on(API, "/api/ads/metadata/225.json", PC)
    ka.on(API, "/api/users/42/ads.json", httpx.Response(
        201, headers={"Location": "https://api.kleinanzeigen.de/api/users/42/ads/99.json"}))
    ka.on(API, "/api/users/42/ads/99.json", detail(99, "Grafikkarte", images=0))
    url = "https://img.kleinanzeigen.de/api/v1/prod-ads/images/07/abc?rule=$_59.AUTO"
    created = await approved(call, "create_listing", **_listing(picture_urls=[url]))
    assert created["id"] == "99"
    assert created["image_count"] == 0
    assert "0 of 1 picture(s) attached" in created["warning"]
    assert len(ka.sent("/api/users/42/ads/99.json")) == 1


async def test_photo_only_update_sends_all_links_keeps_shipping_and_verifies_read_back(ka, call, signed_in):
    ka.on(API, "/api/ads/metadata/225.json", posting_metadata(attributes=[
        ("pc_zubehoer_software.art", "required", [("grafikkarten", "Grafikkarten")]),
        ("pc_zubehoer_software.versand", "required", [("ja", "Ja"), ("nein", "Nein")]),
    ]))
    state = {"images": 0}

    def handle_ad(request):
        if request.method == "GET":
            raw = _full_ad()
            ad_val = raw["{http://www.ebayclassifiedsgroup.com/schema/ad/v1}ad"]["value"]
            ad_val["pictures"] = {"picture": ad_val["pictures"]["picture"][:state["images"]]}
            return raw
        state["images"] = 1
        return httpx.Response(200)

    ka.on(API, "/api/users/42/ads/7.json", handle_ad)
    url = "https://img.kleinanzeigen.de/api/v1/prod-ads/images/07/newpic?rule=$_57.JPG"
    updated = await approved(call, "update_listing", ad_id=7, picture_urls=[url])
    assert updated["status"] == "updated"
    assert updated["image_count"] == 1
    assert "warning" not in updated
    body = _put_body(ka)
    for rel, rule in (
        ("thumbnail", "$_0"), ("teaser", "$_2"), ("large", "$_1"),
        ("extraLarge", "$_59"), ("XXL", "$_57"), ("canonicalUrl", "$_{imageId}"),
    ):
        assert f'<pic:link rel="{rel}" href="https://img.kleinanzeigen.de/api/v1/prod-ads/images/07/newpic?rule={rule}.JPG"/>' in body
    assert ('<shipping:shipping-options><shipping:shipping-option id="DHL_001"/>'
            '<shipping:shipping-option id="HERMES_002"/></shipping:shipping-options>') in body
    assert '<payment:buy-now selected="true"/>' in body


async def test_photo_only_update_warns_when_read_back_still_has_zero_images(ka, call, signed_in):
    def handle_ad(request):
        if request.method == "GET":
            raw = _full_ad()
            raw["{http://www.ebayclassifiedsgroup.com/schema/ad/v1}ad"]["value"]["pictures"] = {"picture": []}
            return raw
        return httpx.Response(200)

    ka.on(API, "/api/users/42/ads/7.json", handle_ad)
    url = "https://img.kleinanzeigen.de/api/v1/prod-ads/images/07/newpic?rule=$_57.JPG"
    updated = await approved(call, "update_listing", ad_id=7, picture_urls=[url])
    assert updated["image_count"] == 0
    assert "0 of 1 picture(s) attached" in updated["warning"]


async def test_photo_update_handles_clear_extra_pictures_and_malformed_read_back(ka, call, signed_in):
    # 1. Clearing pictures succeeds cleanly when read-back shows 0
    state = {"count": 2}

    def clear_ok(request):
        if request.method == "GET":
            raw = _full_ad()
            val = raw["{http://www.ebayclassifiedsgroup.com/schema/ad/v1}ad"]["value"]
            val["pictures"] = {"picture": val["pictures"]["picture"][:state["count"]]}
            return raw
        state["count"] = 0
        return httpx.Response(204)

    ka.on(API, "/api/users/42/ads/7.json", clear_ok)
    cleared = await approved(call, "update_listing", ad_id=7, picture_urls=[])
    assert cleared["image_count"] == 0 and "warning" not in cleared

    # 2. Clearing pictures warns when read-back still shows images
    ka.on(API, "/api/users/42/ads/7.json", lambda req: _full_ad() if req.method == "GET" else httpx.Response(204))
    still_there = await approved(call, "update_listing", ad_id=7, picture_urls=[])
    assert still_there["image_count"] == 2 and "still shows 2 picture(s)" in still_there["warning"]

    # 3. Replacing 2 photos with 1 warns if read-back still has 2 (count > expected)
    url = "https://img.kleinanzeigen.de/api/v1/prod-ads/images/07/one?rule=$_57.JPG"
    mismatch = await approved(call, "update_listing", ad_id=7, picture_urls=[url])
    assert mismatch["image_count"] == 2 and "2 of 1 picture(s)" in mismatch["warning"]

    # 4. Malformed non-JSON read-back after 201 create preserves ad_id with an unverifiable warning
    ka.on(API, "/api/ads/metadata/225.json", PC)
    ka.on(API, "/api/users/42/ads.json", httpx.Response(
        201, headers={"Location": "https://api.kleinanzeigen.de/api/users/42/ads/99.json"}))
    ka.on(API, "/api/users/42/ads/99.json", httpx.Response(200, text="not-json"))
    created = await approved(call, "create_listing", **_listing(picture_urls=[url]))
    assert created["id"] == "99"
    assert "image_count" not in created
    assert "could not be verified on read-back" in created["warning"]


async def test_upload_falls_back_to_anonymous_when_token_refresh_fails(ka, call, tmp_path, monkeypatch):
    import json
    token_file = tmp_path / "token.json"
    token_file.write_text(json.dumps({
        "access_token": "expired", "refresh_token": "rtok", "expires_at": 0,
        "email": "a@b.de", "user_id": "42",
    }))
    monkeypatch.setenv("KLEINANZEIGEN_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("KA_UPLOAD_ROOTS", str(tmp_path))
    ka.on("login.kleinanzeigen.de", "/oauth/token", lambda req: (_ for _ in ()).throw(
        httpx.ConnectError("offline", request=req)))
    base = "https://img.kleinanzeigen.de/api/v1/prod-ads/images/ab/anon"
    ka.on(API, "/api/pictures.json", picture(base))
    image = tmp_path / "dot.jpg"
    image.write_bytes(b"\xff\xd8\xff" + b"jpeg")
    uploaded = await approved(call, "upload_images", paths=[str(image)])
    assert uploaded["status"] == "uploaded"
    assert "x-ecg-authorization-user" not in ka.sent("/api/pictures.json")[0].headers


async def test_messages_read_with_get_and_send_only_when_confirmed(ka, call, signed_in):
    ka.on(GATEWAY, "/messagebox/api/users/42/conversations", {
        "conversations": [{
            "id": "c1", "adId": "7", "adTitle": "Bike", "role": "SELLER", "buyerName": "Ada",
            "unread": True, "unreadMessagesCount": 2, "textShortTrimmed": "Noch da?",
            "receivedDate": "2026-11-01T10:00:00",
        }],
    })
    inbox = await call("get_messages")
    assert inbox["conversations"][0]["counterparty"] == "Ada"
    assert ka.sent("/messagebox/")[0].method == "GET"

    ka.on(GATEWAY, "/messagebox/api/users/42/conversations/c1", {
        "messages": [{"text": "Noch da?", "boundness": "INBOUND", "receivedDate": "2026-11-01T10:00:00"}],
    })
    thread = await call("get_messages", conversation_id="c1")
    assert thread["messages"][0]["direction"] == "received"
    assert all(request.method == "GET" for request in ka.sent("/messagebox/"))

    preview = await call("send_message", text="Ja", conversation_id="c1")
    assert preview["status"] == "confirmation_required"
    assert not any(request.method == "POST" for request in ka.requests)
    await call("send_message", text="Ja", conversation_id="c1", confirm_token=preview["confirm_token"])
    reply = [request for request in ka.requests if request.method == "POST"][-1]
    assert reply.url.path.endswith("/conversations/c1")
    assert reply.headers["authorization"] == "Bearer tok"
    assert b'"message":"Ja"' in reply.content or b'"message": "Ja"' in reply.content

    ka.on(API, "/api/users/42/conversations", httpx.Response(201, json={"id": "c9"}))
    opened = await approved(call, "send_message", text="Hallo", ad_id=7, contact_name="Max")
    assert opened["conversation_id"] == "c9"
    first = [request for request in ka.requests if request.url.host == API and request.method == "POST"][-1]
    assert b"contactName" in first.content and first.headers["authorization"].startswith("Basic ")
    with pytest.raises(ToolFailed, match="conversation_id to reply"):
        await call("send_message", text="Hallo")


async def test_a_failed_later_upload_reports_the_urls_already_stored(ka, call, tmp_path, monkeypatch):
    monkeypatch.setenv("KA_UPLOAD_ROOTS", str(tmp_path))
    first, second = tmp_path / "a.jpg", tmp_path / "b.jpg"
    first.write_bytes(b"\xff\xd8\xffa")
    second.write_bytes(b"\xff\xd8\xffb")
    calls = {"n": 0}

    def answer(_request):
        calls["n"] += 1
        if calls["n"] == 1:
            return picture("https://img.kleinanzeigen.de/api/v1/prod-ads/images/ab/one")
        return httpx.Response(500, text="<message>full</message>")

    ka.on(API, "/api/pictures.json", answer)
    with pytest.raises(ToolFailed, match="Already stored"):
        await approved(call, "upload_images", paths=[str(first), str(second)])
    assert calls["n"] == 2


# One of your ads as the account route returns it: every field the update has
# to send back, so a test can see which ones a full-replace PUT would drop.
def _full_ad():
    full = ad(7, "Grafikkarte", price=80, description="Wie neu", category="225", attributes=[
        attribute("pc_zubehoer_software.art", "Art", "grafikkarten", "Grafikkarten"),
        attribute("pc_zubehoer_software.versand", "Versand", "ja", "Ja"),
    ], shipping=("DHL_001", "HERMES_002"))
    full.update({"email": {"value": "a@b.de"}, "phone": {"value": "0151"}, "poster-type": {"value": "PRIVATE"},
                 "buy-now": {"selected": "true"}})
    return wrapped("ad", full)


def _kept(body, *, title="Grafikkarte", amount="80.00", art="grafikkarten"):
    """Assert the PUT body still carries every field of ``_full_ad``."""
    assert f"<ad:title>{title}</ad:title>" in body
    assert "<ad:description>Wie neu</ad:description>" in body
    assert '<cat:category id="225"/>' in body
    assert '<loc:locations><loc:location id="3331"/></loc:locations>' in body
    assert "<ad:contact-name>Max</ad:contact-name>" in body
    assert "<ad:email>a@b.de</ad:email>" in body and "<ad:phone>0151</ad:phone>" in body
    assert "<ad:poster-type><ad:value>PRIVATE</ad:value></ad:poster-type>" in body
    assert "<ad:ad-type><ad:value>OFFERED</ad:value></ad:ad-type>" in body
    assert f"<types:amount>{amount}</types:amount>" in body
    for i in range(2):
        assert f"images/7-{i}?rule=$_59.AUTO" in body and f"images/7-{i}?rule=$_1.AUTO" in body
    assert ('<attr:attribute name="pc_zubehoer_software.art">'
            f"<attr:value>{art}</attr:value></attr:attribute>") in body
    assert ('<attr:attribute name="pc_zubehoer_software.versand">'
            "<attr:value>ja</attr:value></attr:attribute>") in body


@pytest.fixture
def full_ad(ka, signed_in):
    ka.on(API, "/api/ads/metadata/225.json", posting_metadata(attributes=[
        ("pc_zubehoer_software.art", "required", [("grafikkarten", "Grafikkarten"), ("speicher", "Speicher")]),
        ("pc_zubehoer_software.versand", "required", [("ja", "Ja"), ("nein", "Nein")]),
    ]))
    ka.on(API, "/api/users/42/ads/7.json", lambda request: (
        _full_ad() if request.method == "GET" else httpx.Response(204)))
    return ka


def _put_body(ka):
    puts = [request for request in ka.sent("/api/users/42/ads/7.json") if request.method == "PUT"]
    assert len(puts) == 1
    return puts[0].content.decode()


async def test_a_title_only_update_puts_the_whole_ad(full_ad, call):
    preview = await call("update_listing", ad_id=7, title="Neu & gut")
    assert preview["changes"] == {"title": {"old": "Grafikkarte", "new": "Neu & gut"}}
    assert preview["keeps_omitted_fields"] == "read from the ad and sent back unchanged"
    await approved(call, "update_listing", ad_id=7, title="Neu & gut")
    body = _put_body(full_ad)
    _kept(body, title="Neu &amp; gut")
    assert "<types:value>SPECIFIED_AMOUNT</types:value>" in body


async def test_a_price_only_update_puts_the_whole_ad(full_ad, call):
    preview = await call("update_listing", ad_id=7, price=65, price_type="VB")
    assert preview["changes"] == {"price": {
        "old": {"price_type": "SPECIFIED_AMOUNT", "amount": "80.00"},
        "new": {"price_type": "PLEASE_CONTACT", "amount": "65.00"},
    }}
    await approved(call, "update_listing", ad_id=7, price=65, price_type="VB")
    body = _put_body(full_ad)
    _kept(body, amount="65.00")
    assert "<types:value>PLEASE_CONTACT</types:value>" in body and "SPECIFIED_AMOUNT" not in body


async def test_an_attribute_only_update_puts_the_whole_ad(full_ad, call):
    preview = await call("update_listing", ad_id=7, attributes={"pc_zubehoer_software.art": "speicher"})
    assert preview["changes"] == {"attributes": {
        "pc_zubehoer_software.art": {"old": "grafikkarten", "new": "speicher"}}}
    await approved(call, "update_listing", ad_id=7, attributes={"pc_zubehoer_software.art": "speicher"})
    body = _put_body(full_ad)
    _kept(body, art="speicher")
    assert "grafikkarten" not in body


async def test_an_update_shows_old_and_new_pictures_and_keeps_shipping(ka, call, signed_in):
    ka.on(API, "/api/users/42/ads/7.json", detail(7, "Bike"))
    preview = await call("update_listing", ad_id=7, picture_urls=["https://img.kleinanzeigen.de/new"])
    old = preview["changes"]["picture_urls"]["old"]
    assert len(old) == 2 and old[0].endswith("7-0?rule=$_59.AUTO")
    assert preview["changes"]["picture_urls"]["new"] == ["https://img.kleinanzeigen.de/new"]
    assert preview["shipping"] == ["DHL_001 (DHL bis 2 kg, klein)"]
    assert "not_resent" not in preview and "warning" not in preview


async def test_an_update_sends_back_the_shipping_options_and_buy_now(full_ad, call):
    preview = await call("update_listing", ad_id=7, title="Neu")
    assert preview["changes"] == {"title": {"old": "Grafikkarte", "new": "Neu"}}
    assert preview["shipping"] == ["DHL_001 (DHL bis 2 kg, klein)", "HERMES_002 (Hermes S, klein)"]
    assert preview["buy_now"] == "kept (Direkt kaufen)"
    await approved(call, "update_listing", ad_id=7, title="Neu")
    body = _put_body(full_ad)
    _kept(body, title="Neu")
    assert ('<shipping:shipping-options><shipping:shipping-option id="DHL_001"/>'
            '<shipping:shipping-option id="HERMES_002"/></shipping:shipping-options>') in body
    assert '<payment:buy-now selected="true"/>' in body
    assert 'xmlns:shipping="http://www.ebayclassifiedsgroup.com/schema/shipping/v1"' in body
    assert 'xmlns:payment="http://www.ebayclassifiedsgroup.com/schema/payment/v1"' in body


async def test_an_update_replaces_the_shipping_options(full_ad, call):
    preview = await call("update_listing", ad_id=7, shipping=["HERMES_003"])
    assert preview["changes"]["shipping"] == {
        "old": ["DHL_001 (DHL bis 2 kg, klein)", "HERMES_002 (Hermes S, klein)"],
        "new": ["HERMES_003 (Hermes M, mittel)"]}
    await approved(call, "update_listing", ad_id=7, shipping=["HERMES_003"])
    body = _put_body(full_ad)
    _kept(body)
    assert ('<shipping:shipping-options><shipping:shipping-option id="HERMES_003"/>'
            '</shipping:shipping-options>') in body and "DHL_001" not in body


async def test_an_update_to_pickup_only_clears_the_options_and_sets_versand(full_ad, call):
    preview = await call("update_listing", ad_id=7, shipping=["PICKUP"])
    assert preview["changes"]["shipping"]["new"] == "PICKUP (Nur Abholung)"
    assert preview["changes"]["attributes"] == {
        "pc_zubehoer_software.versand": {"old": "ja", "new": "nein"}}
    await approved(call, "update_listing", ad_id=7, shipping=["PICKUP"])
    body = _put_body(full_ad)
    assert "<shipping:shipping-options></shipping:shipping-options>" in body
    assert ('<attr:attribute name="pc_zubehoer_software.versand">'
            "<attr:value>nein</attr:value></attr:attribute>") in body


async def test_an_update_refuses_versand_nein_that_keeps_options(full_ad, call):
    with pytest.raises(ToolFailed, match=r'shipping=\["PICKUP"\]'):
        await call("update_listing", ad_id=7, attributes={"pc_zubehoer_software.versand": "nein"})
    with pytest.raises(ToolFailed, match="contradicts shipping"):
        await call("update_listing", ad_id=7, shipping=["DHL_001"],
                   attributes={"pc_zubehoer_software.versand": "nein"})
    assert all(request.method == "GET" for request in full_ad.requests)


async def test_an_update_of_a_shipping_ad_without_readable_options_asks_for_them(ka, call, signed_in):
    broken = ad(7, "Bike", category="225", attributes=[
        attribute("pc_zubehoer_software.versand", "Versand", "ja", "Ja")])
    del broken["shipping-options"]
    ka.on(API, "/api/users/42/ads/7.json", wrapped("ad", broken))
    with pytest.raises(ToolFailed, match="requires at least one shipping option"):
        await call("update_listing", ad_id=7, title="Neu")
    assert all(request.method == "GET" for request in ka.requests)


@pytest.mark.parametrize("node", [
    {"shipping-option": [{"code": "DHL_001"}]},
    {"shipping-option": ["DHL_001", "HERMES_002"]},
    {"shipping-option": [{"id": "DHL_001"}, {"code": "HERMES_002"}]},
    {"shipping-option": "DHL_001"},
    {"options": [{"id": "DHL_001"}]},
    ["DHL_001"],
])
async def test_an_update_refuses_shipping_options_it_cannot_read(ka, call, signed_in, node):
    unreadable = ad(7, "Bike", category="225")
    unreadable["shipping-options"] = node
    ka.on(API, "/api/ads/metadata/225.json", posting_metadata(attributes=[
        ("pc_zubehoer_software.versand", "optional", [("ja", "Ja"), ("nein", "Nein")])]))
    ka.on(API, "/api/users/42/ads/7.json", lambda request: (
        wrapped("ad", unreadable) if request.method == "GET" else httpx.Response(204)))
    with pytest.raises(ToolFailed, match="could not be read back.*Pass shipping explicitly"):
        await call("update_listing", ad_id=7, title="Neu")
    assert all(request.method == "GET" for request in ka.requests)

    # an explicit shipping replaces what could not be read
    await approved(call, "update_listing", ad_id=7, title="Neu", shipping=["HERMES_001"])
    body = _put_body(ka)
    assert ('<shipping:shipping-options><shipping:shipping-option id="HERMES_001"/>'
            "</shipping:shipping-options>") in body


async def test_an_update_of_an_ad_with_an_empty_shipping_node_keeps_it_pickup(ka, call, signed_in):
    pickup = ad(7, "Bike", shipping=())
    ka.on(API, "/api/users/42/ads/7.json", lambda request: (
        wrapped("ad", pickup) if request.method == "GET" else httpx.Response(204)))
    preview = await call("update_listing", ad_id=7, title="Neu")
    assert preview["shipping"] == "PICKUP (Nur Abholung)"
    await approved(call, "update_listing", ad_id=7, title="Neu")
    assert "<shipping:shipping-options></shipping:shipping-options>" in _put_body(ka)


async def test_create_previews_and_posts_the_shipping_options(ka, call, signed_in):
    ka.on(API, "/api/ads/metadata/225.json", PC)
    args = _listing(shipping=["dhl_001", "Hermes_S"], attributes={"pc_zubehoer_software.art": "grafikkarten"})
    preview = await call("create_listing", **args)
    assert preview["shipping"] == ["DHL_001 (DHL bis 2 kg, klein)", "HERMES_002 (Hermes S, klein)"]
    assert preview["attributes"]["pc_zubehoer_software.versand"] == "ja"
    ka.on(API, "/api/users/42/ads.json", httpx.Response(
        201, headers={"Location": "https://api.kleinanzeigen.de/api/users/42/ads/99.json"}))
    await call("create_listing", confirm_token=preview["confirm_token"], **args)
    body = [request for request in ka.requests if request.method == "POST"][-1].content.decode()
    assert ('<shipping:shipping-options><shipping:shipping-option id="DHL_001"/>'
            '<shipping:shipping-option id="HERMES_002"/></shipping:shipping-options>') in body
    assert "buy-now" not in body


@pytest.mark.parametrize("buy_now, expected", [(True, "true"), (False, "false")])
async def test_create_previews_and_posts_buy_now(ka, call, signed_in, buy_now, expected):
    ka.on(API, "/api/ads/metadata/225.json", PC)
    ka.on(API, "/api/users/42/ads.json", httpx.Response(
        201, headers={"Location": "https://api.kleinanzeigen.de/api/users/42/ads/99.json"}))
    args = _listing(buy_now=buy_now)
    preview = await call("create_listing", **args)
    assert preview["buy_now"] is buy_now
    await call("create_listing", confirm_token=preview["confirm_token"], **args)
    body = [request for request in ka.requests if request.method == "POST"][-1].content.decode()
    assert f'<payment:buy-now selected="{expected}"/>' in body


async def test_an_update_toggles_buy_now(full_ad, call):
    preview = await call("update_listing", ad_id=7, buy_now=False)
    assert preview["changes"] == {"buy_now": {"old": True, "new": False}}
    assert preview["buy_now"] is False
    await approved(call, "update_listing", ad_id=7, buy_now=False)
    body = _put_body(full_ad)
    _kept(body)
    assert '<payment:buy-now selected="false"/>' in body


async def test_a_rejected_create_shows_the_whole_server_answer(ka, call, signed_in):
    ka.on(API, "/api/ads/metadata/225.json", PC)
    error = {"{http://www.ebayclassifiedsgroup.com/schema/types/v1}api-base-error": {"value": {
        "api-errors": {"api-error": [{"message": "may not be empty", "field": "shippingOptions",
                                      "detail": "x" * 600}]}}}}
    ka.on(API, "/api/users/42/ads.json", httpx.Response(400, json=error))
    with pytest.raises(ToolFailed) as failed:
        await approved(call, "create_listing", **_listing())
    text = str(failed.value)
    assert "rejected the listing request (400): may not be empty" in text
    assert '"field":"shippingOptions"' in text and "x" * 600 in text


async def test_every_write_tool_shows_the_whole_4xx_answer(ka, call, signed_in):
    answer = httpx.Response(400, json={"errors": [{"message": "no"}], "field": "adId", "pad": "p" * 400})
    ka.on(API, "/api/users/42/ads/7.json", detail(7, "Bike"))
    ka.on(API, "/api/users/42/ads/paused/7.json", answer)
    ka.on(API, "/api/users/42/conversations", answer)
    with pytest.raises(ToolFailed, match=r'\(400\): no\. Server response: .*"field":"adId".*p{400}'):
        await approved(call, "pause_listing", ad_id=7)
    with pytest.raises(ToolFailed, match=r'\(400\): no\. Server response: .*"field":"adId".*p{400}'):
        await approved(call, "send_message", text="Hallo", ad_id=7, contact_name="Max")
    ka.on(API, "/api/users/42/ads.json", answer)
    with pytest.raises(ToolFailed) as listed:
        await call("get_my_listings")
    assert "Server response" not in str(listed.value) and "p" * 301 not in str(listed.value)


async def test_an_update_without_a_location_is_refused(ka, call, signed_in):
    broken = ad(7, "Bike")
    del broken["locations"]
    ka.on(API, "/api/users/42/ads/7.json", wrapped("ad", broken))
    with pytest.raises(ToolFailed, match="location id"):
        await call("update_listing", ad_id=7, title="Neu")
    assert all(request.method == "GET" for request in ka.requests)


async def test_a_failed_delete_is_not_retried_and_says_to_check_first(ka, call, signed_in):
    ka.on(API, "/api/users/42/ads/7.json", detail(7, "Bike"))
    deletes = {"n": 0}

    def busy(request):
        deletes["n"] += 1
        return httpx.Response(503, text="<message>busy</message>")

    def slow(request):
        deletes["n"] += 1
        raise httpx.ReadTimeout("timed out", request=request)

    for answer in (busy, slow):
        deletes["n"] = 0
        ka.on(API, "/api/users/42/ads/7", lambda request, answer=answer: (
            detail(7, "Bike") if request.method == "GET" else answer(request)))
        with pytest.raises(ToolFailed, match="may have gone through. Check get_my_listings"):
            await approved(call, "delete_listing", ad_id=7)
        assert deletes["n"] == 1

    ka.on(API, "/api/users/42/ads/7", lambda request: (
        detail(7, "Bike") if request.method == "GET" else httpx.Response(404)))
    with pytest.raises(ToolFailed) as missing:
        await approved(call, "delete_listing", ad_id=7)
    assert "may have gone through" not in str(missing.value)


async def test_an_ambiguous_create_or_message_says_to_check_first(ka, call, signed_in):
    def slow(request):
        raise httpx.ReadTimeout("timed out", request=request)

    ka.on(API, "/api/ads/metadata/225.json", PC)
    ka.on(API, "/api/users/42/ads.json", slow)
    with pytest.raises(ToolFailed, match="ReadTimeout.*may have gone through. Check get_my_listings"):
        await approved(call, "create_listing", **_listing())

    ka.on(GATEWAY, "/messagebox/api/users/42/conversations/c1", httpx.Response(502))
    with pytest.raises(ToolFailed, match="may have gone through. Check the thread with get_messages"):
        await approved(call, "send_message", text="Ja", conversation_id="c1")
    ka.on(API, "/api/users/42/conversations", slow)
    with pytest.raises(ToolFailed, match="may have gone through. Check your inbox with get_messages"):
        await approved(call, "send_message", text="Hallo", ad_id=7, contact_name="Max")
    assert len([request for request in ka.requests if request.method == "POST"]) == 3


async def test_a_conversation_id_is_letters_digits_dash_and_underscore(ka, call, signed_in):
    ka.on(GATEWAY, "/messagebox/api/users/42/conversations/", {"messages": []})
    assert (await call("get_messages", conversation_id="ab_C-9"))["id"] == "ab_C-9"
    for bad in ("..", "a.b", "a/b", "a%2Fb", "a b", "a?x=1", "ä"):
        with pytest.raises(ToolFailed, match="letters, digits"):
            await call("get_messages", conversation_id=bad)
        with pytest.raises(ToolFailed, match="letters, digits"):
            await call("send_message", text="Ja", conversation_id=bad)
    assert len(ka.requests) == 1
