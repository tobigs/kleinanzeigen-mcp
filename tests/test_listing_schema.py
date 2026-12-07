"""Posting rules taken from a category schema, with no network."""

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from kleinanzeigen import seller
from samples import posting_metadata

PC = posting_metadata(attributes=[
    ("pc_zubehoer_software.art", "required", [("grafikkarten", "Grafikkarten"), ("mainboards", "Mainboards")]),
    ("pc_zubehoer_software.versand", "required", [("ja", "Ja"), ("nein", "Nein")]),
    ("pc_zubehoer_software.condition", "optional", [("neu", "Neu")]),
])
GIFT = posting_metadata(price=False)
PHONE = posting_metadata(attributes=[
    ("phones.brand", "required", [("apple", "Apple"), ("samsung", "Samsung")]),
], dependencies=[{
    "name": "phones.brand",
    "dependent-name": "phones.model",
    "write": "required",
    "dependent-supported-value": [{
        "supported-value": {"value": "apple", "localized-label": "Apple"},
        "dependent-attribute": {
            "name": "phones.model", "write": "optional", "type": "ENUM",
            "supported-value": [{"value": "iphone_16", "localized-label": "iPhone 16"}],
        },
    }],
}])


def fields(schema, **overrides):
    base = dict(title="Grafikkarte", description="Funktionstüchtig", category_id=225, location_id=3331,
                price=12.5, price_type="FIXED", attributes={
                    "pc_zubehoer_software.art": "grafikkarten",
                    "pc_zubehoer_software.versand": "ja",
                }, picture_urls=None, ad_type=None, poster_type=None, contact_name=None, phone=None,
                email="a@b.de", shipping=["DHL_001"])
    base.update(overrides)
    return seller.prepare_listing(seller.parse_schema(schema), **base)


def test_a_category_schema_requires_its_attributes_and_normalizes_price():
    prepared = fields(PC)
    assert prepared["price"] == "12.50"
    assert prepared["price_type"] == "SPECIFIED_AMOUNT"
    xml = seller.build_ad_xml(prepared)
    assert "grafikkarten" in xml and 'id="225"' in xml and "a@b.de" in xml
    assert "latitude" not in xml and "FIXED" not in xml


def test_title_markup_is_escaped():
    prepared = fields(PC, title="A & B <c>")
    assert "A &amp; B &lt;c&gt;" in seller.build_ad_xml(prepared)


def test_missing_required_attribute_names_the_allowed_values():
    with pytest.raises(ToolError, match="pc_zubehoer_software.versand"):
        fields(PC, attributes={"pc_zubehoer_software.art": "grafikkarten"}, shipping=None)


def test_an_unknown_attribute_value_is_rejected():
    with pytest.raises(ToolError, match="not a value"):
        fields(PC, attributes={
            "pc_zubehoer_software.art": "drucker",
            "pc_zubehoer_software.versand": "ja",
        })


def test_a_category_without_a_price_rejects_one():
    schema = seller.parse_schema(GIFT)
    assert schema["price_required"] is False
    with pytest.raises(ToolError, match="no price"):
        fields(GIFT, price=0, price_type="FREE", attributes={})


def test_free_omits_the_amount_and_a_priced_free_listing_is_rejected():
    prepared = fields(PC, price=None, price_type="FREE")
    assert prepared["price"] is None
    assert "<types:amount>" not in seller.build_ad_xml(prepared)
    with pytest.raises(ToolError, match="does not take a price"):
        fields(PC, price=5, price_type="FREE")


def test_picture_urls_must_be_on_the_image_host():
    with pytest.raises(ToolError, match="img.kleinanzeigen.de"):
        fields(PC, picture_urls=["https://example.com/a.jpg"])


def test_a_dependent_model_is_checked_only_when_the_schema_lists_it():
    ok = fields(PHONE, attributes={"phones.brand": "apple", "phones.model": "iphone_16"})
    assert ok["unverified_attributes"] == []
    unknown = fields(PHONE, attributes={"phones.brand": "samsung", "phones.model": "galaxy"})
    assert unknown["unverified_attributes"] == ["phones.model"]
    with pytest.raises(ToolError, match="iphone_16"):
        fields(PHONE, attributes={"phones.brand": "apple", "phones.model": "galaxy"})


def test_an_update_body_is_the_whole_ad_with_the_change_applied():
    current = {
        "title": "Alt", "description": "Text", "contact_name": "Max", "email": "a@b.de", "phone": None,
        "poster_type": "PRIVATE", "ad_type": "OFFERED", "category_id": "225", "location_id": "3331",
        "price_type": "SPECIFIED_AMOUNT", "price": "10.00",
        "pictures": [[("large", "https://img.kleinanzeigen.de/a?rule=1"), ("XXL", "https://img.kleinanzeigen.de/a")]],
        "attributes": {"pc_zubehoer_software.art": ["grafikkarten"], "multi": ["x", "y"]},
    }
    xml = seller.build_ad_xml(seller.merge_update(current, {"title": "Neu"}))
    assert "<ad:title>Neu</ad:title>" in xml and "<ad:description>Text</ad:description>" in xml
    assert '<loc:location id="3331"/>' in xml and 'id="225"' in xml and "10.00" in xml
    assert 'rel="large" href="https://img.kleinanzeigen.de/a?rule=1"' in xml
    assert "<attr:value>x</attr:value><attr:value>y</attr:value>" in xml
    cleared = seller.build_ad_xml(seller.merge_update(current, {"picture_urls": []}))
    assert "<pic:pictures></pic:pictures>" in cleared and "Alt" in cleared


ART = {"pc_zubehoer_software.art": "grafikkarten"}


def test_pickup_only_sets_versand_nein_and_sends_no_option():
    prepared = fields(PC, attributes=ART, shipping=["PICKUP"])
    assert prepared["shipping_options"] == []
    assert prepared["attributes"]["pc_zubehoer_software.versand"] == "nein"
    xml = seller.build_ad_xml(prepared)
    assert "<shipping:shipping-options></shipping:shipping-options>" in xml
    assert "<attr:value>nein</attr:value>" in xml and "buy-now" not in xml
    assert 'xmlns:shipping="http://www.ebayclassifiedsgroup.com/schema/shipping/v1"' in xml


def test_several_options_are_sent_in_order_once_each():
    prepared = fields(PC, attributes=ART, shipping=["HERMES_001", "dhl_2", "DHL_001", "Hermes_L"])
    assert prepared["shipping_options"] == ["HERMES_001", "DHL_001", "HERMES_004"]
    assert prepared["attributes"]["pc_zubehoer_software.versand"] == "ja"
    assert prepared["unverified_shipping"] == []
    xml = seller.build_ad_xml(prepared)
    assert ('<shipping:shipping-options><shipping:shipping-option id="HERMES_001"/>'
            '<shipping:shipping-option id="DHL_001"/><shipping:shipping-option id="HERMES_004"/>'
            "</shipping:shipping-options>") in xml
    # after the attributes, where the app's own body puts it
    assert xml.index("<attr:attributes>") < xml.index("<shipping:shipping-options>")


def test_a_code_of_the_known_shape_is_sent_but_marked_unverified():
    prepared = fields(PC, attributes=ART, shipping=["DHL_009"])
    assert prepared["shipping_options"] == ["DHL_009"]
    assert prepared["unverified_shipping"] == ["DHL_009"]


def test_a_category_without_versand_takes_options_without_the_attribute():
    prepared = fields(GIFT, price=None, price_type=None, attributes={}, shipping=["DHL_001"])
    assert prepared["attributes"] == {}
    assert '<shipping:shipping-option id="DHL_001"/>' in seller.build_ad_xml(prepared)
    assert fields(GIFT, price=None, price_type=None, attributes={}, shipping=None)["shipping_options"] is None
    assert "shipping-options" not in seller.build_ad_xml(
        fields(GIFT, price=None, price_type=None, attributes={}, shipping=None))


@pytest.mark.parametrize("shipping, attributes, message", [
    ([], ART, "shipping cannot be empty"),
    ([""], ART, "shipping cannot be empty"),
    (["PICKUP", "DHL_001"], ART, "cannot be combined"),
    (["UPS"], ART, "Unknown shipping option 'UPS'.*DHL_001 \\(DHL bis 2 kg"),
    (["DHL_001"], {**ART, "pc_zubehoer_software.versand": "nein"}, "contradicts shipping"),
    (["PICKUP"], {**ART, "pc_zubehoer_software.versand": "ja"}, "contradicts shipping"),
    (None, {**ART, "pc_zubehoer_software.versand": "ja"}, "requires at least one shipping option"),
    (None, ART, "requires shipping .*pc_zubehoer_software.versand"),
])
def test_bad_shipping_is_refused_before_anything_is_sent(shipping, attributes, message):
    with pytest.raises(ToolError, match=message):
        fields(PC, attributes=attributes, shipping=shipping)


def test_pickup_is_refused_where_versand_has_no_nein():
    only_ja = posting_metadata(attributes=[("x.versand", "required", [("ja", "Ja")])])
    with pytest.raises(ToolError, match="has no value 'nein'"):
        fields(only_ja, attributes={}, shipping=["PICKUP"])


def test_an_update_body_keeps_shipping_and_buy_now_and_skips_what_it_could_not_read():
    base = {"title": "Alt", "category_id": "225", "location_id": "3331", "attributes": {}, "pictures": []}
    xml = seller.build_ad_xml({**base, "shipping_options": ["DHL_001"], "buy_now": False})
    assert '<shipping:shipping-option id="DHL_001"/>' in xml and '<payment:buy-now selected="false"/>' in xml
    unread = seller.build_ad_xml({**base, "shipping_options": None, "buy_now": None})
    assert "shipping-options" not in unread and "buy-now" not in unread


def test_buy_now_is_sent_when_set_and_rejected_when_non_bool():
    omitted = fields(PC)
    assert omitted["buy_now"] is None
    assert "buy-now" not in seller.build_ad_xml(omitted)

    enabled = fields(PC, buy_now=True)
    assert enabled["buy_now"] is True
    assert '<payment:buy-now selected="true"/>' in seller.build_ad_xml(enabled)

    disabled = fields(PC, buy_now=False)
    assert disabled["buy_now"] is False
    assert '<payment:buy-now selected="false"/>' in seller.build_ad_xml(disabled)

    with pytest.raises(ToolError, match="buy_now must be true or false"):
        fields(PC, buy_now="yes")


def test_buy_now_unwraps_jaxb_and_merges_on_update():
    assert seller._buy_now_of({"buy-now": {"selected": {"value": "true"}}}) is True
    assert seller._buy_now_of({"buy-now": {"selected": False}}) is False
    assert seller._buy_now_of({}) is None
    current = {"title": "Alt", "category_id": "225", "location_id": "3331", "attributes": {},
               "pictures": [], "buy_now": True}
    merged = seller.merge_update(current, {"buy_now": False})
    assert merged["buy_now"] is False
    assert '<payment:buy-now selected="false"/>' in seller.build_ad_xml(merged)
    assert seller.update_diff(current, {"buy_now": False}) == {"buy_now": {"old": True, "new": False}}


@pytest.mark.parametrize("node, expected", [
    (None, (None, True)),
    ({}, ([], True)),
    ({"shipping-option": []}, ([], True)),
    ({"shipping-option": {"id": "DHL_001"}}, (["DHL_001"], True)),
    ({"shipping-option": [{"id": {"value": "DHL_001"}}, {"id": "DHL_001"}]}, (["DHL_001"], True)),
    ({"shipping-option": [{"code": "DHL_001"}]}, (None, False)),
    ({"shipping-option": ["DHL_001"]}, (None, False)),
    ({"shipping-option": [{"id": "DHL_001"}, {"id": ""}]}, (None, False)),
    ({"other": 1}, (None, False)),
    ("DHL_001", (None, False)),
])
def test_shipping_is_read_back_only_when_every_entry_has_an_id(node, expected):
    ad = {} if node is None else {"shipping-options": node}
    assert seller._shipping_of(ad) == expected


def test_an_unreadable_shipping_node_is_never_sent_as_an_empty_element():
    base = {"title": "Alt", "category_id": "225", "location_id": "3331", "attributes": {}, "pictures": []}
    with pytest.raises(ToolError, match="could not be read"):
        seller.build_ad_xml({**base, "shipping_options": None, "shipping_unreadable": True})
    merged = seller.merge_update({**base, "shipping_options": None, "shipping_unreadable": True},
                                 {"shipping_options": ["DHL_001"]})
    assert '<shipping:shipping-option id="DHL_001"/>' in seller.build_ad_xml(merged)


@pytest.mark.parametrize("url, expected_ext", [
    ("https://img.kleinanzeigen.de/api/v1/prod-ads/images/07/abc?rule=$_59.AUTO", "AUTO"),
    ("https://img.kleinanzeigen.de/api/v1/prod-ads/images/07/abc?rule=$_57.JPG", "JPG"),
    ("https://img.kleinanzeigen.de/api/v1/prod-ads/images/07/abc?rule=$_{imageId}.JPG", "JPG"),
    ("https://img.kleinanzeigen.de/api/v1/prod-ads/images/07/abc?AccessKeyId=key&jwt=tok", "JPG"),
    ("https://img.kleinanzeigen.de/api/v1/prod-ads/images/07/abc", "JPG"),
])
def test_uncached_picture_urls_expand_to_all_six_live_relations(url, expected_ext):
    prepared = fields(PC, picture_urls=[url])
    xml = seller.build_ad_xml(prepared)
    base = "https://img.kleinanzeigen.de/api/v1/prod-ads/images/07/abc"
    for rel, rule in (
        ("thumbnail", "$_0"),
        ("teaser", "$_2"),
        ("large", "$_1"),
        ("extraLarge", "$_59"),
        ("XXL", "$_57"),
        ("canonicalUrl", "$_{imageId}"),
    ):
        assert f'<pic:link rel="{rel}" href="{base}?rule={rule}.{expected_ext}"/>' in xml
    # shipping options remain intact alongside pictures
    assert '<shipping:shipping-option id="DHL_001"/>' in xml


def test_cached_upload_links_are_emitted_verbatim_for_create_and_update():
    base = "https://img.kleinanzeigen.de/api/v1/prod-ads/images/ab/xyz"
    server_links = [
        ("thumbnail", f"{base}?rule=$_0.JPG&set=1"),
        ("large", f"{base}?rule=$_1.JPG&set=1"),
        ("XXL", f"{base}?rule=$_57.JPG&set=1"),
        ("canonicalUrl", f"{base}?rule=$_canon.JPG&set=1"),
    ]
    seller._remember_picture_links(server_links)
    # passing any returned variant (or base URL) recovers the exact server link list
    for passed in (f"{base}?rule=$_57.JPG&set=1", f"{base}?rule=$_1.JPG&set=1", base):
        xml = seller.build_ad_xml(fields(PC, picture_urls=[passed]))
        assert f'<pic:link rel="thumbnail" href="{base}?rule=$_0.JPG&amp;set=1"/>' in xml
        assert f'<pic:link rel="canonicalUrl" href="{base}?rule=$_canon.JPG&amp;set=1"/>' in xml
        assert 'rel="teaser"' not in xml

    current = {
        "title": "Alt", "description": "Text", "contact_name": "Max", "email": "a@b.de", "phone": None,
        "poster_type": "PRIVATE", "ad_type": "OFFERED", "category_id": "225", "location_id": "3331",
        "price_type": "SPECIFIED_AMOUNT", "price": "10.00", "pictures": [],
        "attributes": {"pc_zubehoer_software.versand": ["ja"]},
        "shipping_options": ["DHL_001"], "shipping_unreadable": False, "buy_now": True,
    }
    updated_xml = seller.build_ad_xml(seller.merge_update(current, {"picture_urls": [f"{base}?rule=$_57.JPG&set=1"]}))
    assert f'<pic:link rel="canonicalUrl" href="{base}?rule=$_canon.JPG&amp;set=1"/>' in updated_xml
    assert '<shipping:shipping-option id="DHL_001"/>' in updated_xml
    assert '<payment:buy-now selected="true"/>' in updated_xml


def test_ad_fields_unwraps_jaxb_picture_links():
    raw_ad = {
        "title": {"value": "Ring"},
        "category": {"id": "405"},
        "locations": {"location": [{"id": "6473"}]},
        "pictures": {"picture": [{"link": [
            {"rel": {"value": "thumbnail"}, "href": {"value": "https://img.kleinanzeigen.de/a?rule=$_0.JPG"}},
            {"rel": "canonicalUrl", "href": "https://img.kleinanzeigen.de/a?rule=$_{imageId}.JPG"},
        ]}]},
    }
    parsed = seller.ad_fields(raw_ad, "a@b.de")
    assert parsed["pictures"] == [[
        ("thumbnail", "https://img.kleinanzeigen.de/a?rule=$_0.JPG"),
        ("canonicalUrl", "https://img.kleinanzeigen.de/a?rule=$_{imageId}.JPG"),
    ]]


@pytest.mark.parametrize("bad_url", [
    "https://img.kleinanzeigen.de",
    "https://user:pass@img.kleinanzeigen.de/api/v1/prod-ads/images/ab/abc",
    "https://img.kleinanzeigen.de:8443/api/v1/prod-ads/images/ab/abc",
    "https://img.kleinanzeigen.de/api/v1/prod-ads/images/ab/abc\n",
    "https://img.kleinanzeigen.de/api/v1/prod-ads/images/ab/abc\x00",
    "https://img.kleinanzeigen.de/api/v1/prod-ads/images/ab/abc def",
])
def test_picture_url_validation_rejects_userinfo_ports_empty_paths_and_control_chars(bad_url):
    with pytest.raises(ToolError, match="img.kleinanzeigen.de"):
        fields(PC, picture_urls=[bad_url])


def test_explicit_cdn_rule_url_is_not_overridden_by_cached_upload_jwts(monkeypatch):
    base = "https://img.kleinanzeigen.de/api/v1/prod-ads/images/ab/xyz"
    seller._remember_picture_links([
        ("XXL", f"{base}?AccessKeyId=key&jwt=oldjwt"),
        ("canonicalUrl", f"{base}?rule=$_{{imageId}}.JPG"),
    ])
    # An explicit ?rule=$_59.AUTO CDN URL expands with .AUTO instead of replaying signed upload JWTs
    resolved = seller._resolve_picture_links(f"{base}?rule=$_59.AUTO")
    assert ("XXL", f"{base}?rule=$_57.AUTO") in resolved
    assert all("oldjwt" not in href for _, href in resolved)

    # Expired cache entries fall back to CDN rule expansion instead of stale JWTs
    now = seller.time.monotonic()
    monkeypatch.setattr(seller.time, "monotonic", lambda: now + seller._UPLOAD_CACHE_TTL + 1)
    expired = seller._resolve_picture_links(f"{base}?AccessKeyId=key&jwt=oldjwt")
    assert ("XXL", f"{base}?rule=$_57.JPG") in expired
    assert ("canonicalUrl", f"{base}?rule=$_{{imageId}}.JPG") in expired


def test_picture_links_filters_non_image_host_and_rejects_empty():
    ns = "{http://www.ebayclassifiedsgroup.com/schema/picture/v1}"
    mixed = {f"{ns}picture": {"value": {"link": [
        {"rel": "thumbnail", "href": "http://evil.example/x.jpg"},
        {"rel": "XXL", "href": "https://img.kleinanzeigen.de/api/v1/prod-ads/images/ab/ok?rule=$_57.JPG"},
    ]}}}
    assert seller._picture_links(mixed) == [
        ("XXL", "https://img.kleinanzeigen.de/api/v1/prod-ads/images/ab/ok?rule=$_57.JPG")
    ]
    bad = {f"{ns}picture": {"value": {"link": [{"rel": "XXL", "href": "https://evil.example/x.jpg"}]}}}
    with pytest.raises(ToolError, match="no image URL"):
        seller._picture_links(bad)
