"""Seller tools: your own ads and your own messages.

Reads and writes are separate functions. A write called without
``confirm_token`` returns a preview and a token and does not call the mutating
endpoint; it runs only when the same arguments come back with that token (see
``confirmation``). Field rules are read
from the public posting schema ``GET /api/ads/metadata/{category}.json`` rather
than a fixed list, because that document is what the API publishes and it
differs by category (Verschenken has no price; PC accessories require Art and
Versand).
"""

import hashlib
import os
import re
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional, Union
from urllib.parse import urlsplit
from xml.sax.saxutils import escape, quoteattr

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from . import account, api, categories, confirmation, summaries


MAX_ROWS = 30
MAX_IMAGES = 10
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_MESSAGE_CHARS = 4000
PICTURE_HOST = "img.kleinanzeigen.de"

# Link relations a live Kleinanzeigen ad carries inside each <pic:picture>.
# Verified against live GET /api/ads/{id}.xml, GET /api/ads/{id}.json, and
# GET /api/users/{id}/ads/{adId}.json. Sending only rel="XXL" is accepted with
# 2xx but silently drops the picture.
_PICTURE_RULES = (
    ("thumbnail", "$_0"),
    ("teaser", "$_2"),
    ("large", "$_1"),
    ("extraLarge", "$_59"),
    ("XXL", "$_57"),
    ("canonicalUrl", "$_{imageId}"),
)
_PICTURE_RULE_QUERY = re.compile(r"^rule=\$_(\d+|\{imageId\})\.([A-Za-z0-9]+)$")
_UPLOADED_PICTURES: dict[str, tuple[float, list[tuple[str, str]]]] = {}
_MAX_CACHED_PICTURE_KEYS = 200
_UPLOAD_CACHE_TTL = 1800.0

# Projection the app asks for on ad lists. Search works without it; the account
# list was not called live, so this asks for the same fields the summaries read.
OWNED_FIELDS = (
    "id,title,description,price,ad-status,ad-type,pictures,category.id,"
    "ad-address.state,ad-address.zip-code,user-id,seller-account-type,"
    "start-date-time,shipping-options,attributes,link"
)

# Friendly names a model writes, mapped onto the values the posting schema lists.
PRICE_ALIASES = {
    "SPECIFIED_AMOUNT": "SPECIFIED_AMOUNT",
    "FIXED": "SPECIFIED_AMOUNT",
    "FESTPREIS": "SPECIFIED_AMOUNT",
    "PLEASE_CONTACT": "PLEASE_CONTACT",
    "NEGOTIABLE": "PLEASE_CONTACT",
    "VB": "PLEASE_CONTACT",
    "FREE": "FREE",
    "GIVE_AWAY": "FREE",
}

_NAMESPACES = {
    "types": "types/v1",
    "cat": "category/v1",
    "ad": "ad/v1",
    "loc": "location/v1",
    "attr": "attribute/v1",
    "pic": "picture/v1",
    "shipping": "shipping/v1",
    "payment": "payment/v1",
}

# Carrier codes an ad carries as ``shipping-options.shipping-option[].id``
# (read back from live ads, e.g. DHL_001) and sends as
# ``<shipping:shipping-option id="..."/>``. The list and the sizes come from
# kleinanzeigen-bot's carrier table; they are not published by the posting
# schema, so a code of the same shape that is not listed here is sent and
# reported as unverified instead of being rejected.
SHIPPING_OPTIONS = {
    "DHL_001": "DHL bis 2 kg, klein",
    "DHL_002": "DHL bis 5 kg, mittel",
    "DHL_003": "DHL bis 10 kg, groß",
    "DHL_005": "DHL bis 20 kg, groß",
    "DHL_004": "DHL bis 31,5 kg, groß",
    "HERMES_001": "Hermes Päckchen, klein",
    "HERMES_002": "Hermes S, klein",
    "HERMES_003": "Hermes M, mittel",
    "HERMES_004": "Hermes L, groß",
}
PICKUP = "PICKUP"
_PICKUP_ALIASES = {"PICKUP", "PICKUP_ONLY", "ABHOLUNG", "NUR_ABHOLUNG"}
# kleinanzeigen-bot's names for the same codes
_SHIPPING_ALIASES = {
    "DHL_2": "DHL_001", "DHL_5": "DHL_002", "DHL_10": "DHL_003", "DHL_20": "DHL_005",
    "DHL_31,5": "DHL_004", "DHL_31.5": "DHL_004", "HERMES_PÄCKCHEN": "HERMES_001",
    "HERMES_PAECKCHEN": "HERMES_001", "HERMES_S": "HERMES_002", "HERMES_M": "HERMES_003",
    "HERMES_L": "HERMES_004",
}
_CARRIER_CODE = re.compile(r"[A-Z]+_\d{3}")


def _as_list(node):
    if node is None:
        return []
    if isinstance(node, list):
        return [item for item in node if isinstance(item, dict)]
    return [node] if isinstance(node, dict) else []


def _enum_values(node: dict) -> dict:
    values = {}
    for item in _as_list(node.get("supported-value")):
        if item.get("value"):
            values[str(item["value"])] = item.get("localized-label") or str(item["value"])
    return values


def _dependencies(ad: dict) -> list:
    """Parent value -> allowed child values, from ``dependent-attributes``.

    A live phone schema names the child (``handy_telekom.model``) and then lists
    the models for one parent value per ``dependent-supported-value`` entry.
    The response we fetched only expanded Apple, so a parent with no entry is
    left unchecked rather than rejected.
    """
    found = []

    def collect(nodes, parent_name):
        for node in _as_list(nodes):
            parent = node.get("supported-value")
            child = node.get("dependent-attribute")
            if isinstance(parent, dict) and parent.get("value") and isinstance(child, dict) and child.get("name"):
                found.append({
                    "parent": parent_name,
                    "parent_value": str(parent["value"]),
                    "child": child["name"],
                    "child_write": child.get("write") or "optional",
                    "values": _enum_values(child),
                })
                collect(child.get("dependent-supported-value"), child["name"])

    for block in _as_list((ad.get("dependent-attributes") or {}).get("dependent-attribute")):
        collect(block.get("dependent-supported-value"), block.get("name"))
    return found


def parse_schema(payload: dict) -> dict:
    """The write rules in one posting-metadata document."""
    ad = api.collection(payload, "ad")
    attributes = []
    for attr in _as_list((ad.get("attributes") or {}).get("attribute")):
        if not attr.get("name"):
            continue
        attributes.append({
            "name": attr["name"],
            "label": attr.get("localized-label") or attr["name"],
            "type": attr.get("type") or "STRING",
            "write": attr.get("write") or "unsupported",
            "values": _enum_values(attr),
            "dependent_name": attr.get("dependent-name"),
        })
    price = ad.get("price") if isinstance(ad.get("price"), dict) else None
    price_on = bool(price) and price.get("write") == "required"
    location = (ad.get("locations") or {}).get("location")
    if isinstance(location, list):
        location = location[0] if location else {}
    return {
        "title_required": (ad.get("title") or {}).get("write") == "required",
        "description_required": (ad.get("description") or {}).get("write") == "required",
        "email_required": (ad.get("email") or {}).get("write") == "required",
        "price_required": price_on,
        "price_types": list(_enum_values((price or {}).get("price-type") or {})),
        "ad_types": list(_enum_values(ad.get("ad-type") or {})),
        "poster_types": list(_enum_values(ad.get("poster-type") or {})),
        "location_required": isinstance(location, dict) and location.get("write") == "required",
        "attributes": attributes,
        "dependencies": _dependencies(ad),
    }


def _values_hint(values: dict) -> str:
    keys = list(values)
    shown = ", ".join(keys[:12])
    if len(keys) > 12:
        shown += f", ... ({len(keys) - 12} more)"
    return shown or "a non-empty string"


def _line(name: str, value, *, required: bool) -> Optional[str]:
    text = "" if value is None else str(value).strip()
    if required and not text:
        raise ToolError(f"{name} is required.")
    if not text:
        return None
    if any(ch in text for ch in "\r\n\x00"):
        raise ToolError(f"{name} must be a single line.")
    return text


def _description(value, *, required: bool) -> Optional[str]:
    text = "" if value is None else str(value).strip()
    if required and not text:
        raise ToolError("description is required.")
    if not text:
        return None
    if "\x00" in text:
        raise ToolError("description contains a null character.")
    return text


def _amount(value) -> str:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ToolError(f"price must be a number (got {value!r}).") from None
    if not amount.is_finite() or amount < 0:
        raise ToolError("price must be zero or positive.")
    exponent = amount.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -2:
        raise ToolError("price can have at most two decimal places.")
    return f"{amount.quantize(Decimal('0.01'))}"


def _price_type(value, allowed: list) -> str:
    if not allowed:
        raise ToolError("This category's posting schema has no price. Leave price and price_type out.")
    if value is None:
        raise ToolError("price_type is required: " + ", ".join(allowed) + ".")
    mapped = PRICE_ALIASES.get(str(value).strip().upper().replace(" ", "_"))
    if mapped is None or mapped not in allowed:
        raise ToolError(f"price_type {value!r} is not one of: {', '.join(allowed)}.")
    return mapped


def _choice(name: str, value, allowed: list, default: Optional[str]) -> Optional[str]:
    chosen = default if value is None else str(value).strip().upper()
    if chosen is None:
        return None
    if allowed and chosen not in allowed:
        raise ToolError(f"{name} must be one of: {', '.join(allowed)}.")
    return chosen


def _is_picture_url(url: str) -> bool:
    text = str(url)
    if not text or any(ord(ch) < 32 or ch.isspace() for ch in text):
        return False
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.hostname == PICTURE_HOST
        and parts.username is None
        and parts.password is None
        and parts.port is None
        and bool(parts.path)
    )


def _picture_urls(urls) -> list:
    if not urls:
        return []
    if len(urls) > MAX_IMAGES:
        raise ToolError(f"At most {MAX_IMAGES} pictures (got {len(urls)}).")
    checked = []
    for url in urls:
        if not _is_picture_url(str(url)):
            raise ToolError(
                "picture_urls must be https links on img.kleinanzeigen.de, "
                "the URLs upload_images returns."
            )
        checked.append(str(url))
    return checked


def _picture_base(url: str) -> str:
    parts = urlsplit(url)
    return f"https://{PICTURE_HOST}{parts.path}"


def _remember_picture_links(links: list[tuple[str, str]]) -> None:
    """Keep the exact (rel, href) set returned by /api/pictures.json in memory
    for ``_UPLOAD_CACHE_TTL`` seconds so create_listing and update_listing can
    echo it back verbatim."""
    stored = list(links)
    expires_at = time.monotonic() + _UPLOAD_CACHE_TTL
    for _, href in stored:
        for key in (href, _picture_base(href)):
            _UPLOADED_PICTURES.pop(key, None)
            _UPLOADED_PICTURES[key] = (expires_at, stored)
    while len(_UPLOADED_PICTURES) > _MAX_CACHED_PICTURE_KEYS:
        _UPLOADED_PICTURES.pop(next(iter(_UPLOADED_PICTURES)))


def _cached_picture_links(key: str) -> Optional[list[tuple[str, str]]]:
    entry = _UPLOADED_PICTURES.get(key)
    if entry is None:
        return None
    expires_at, links = entry
    if time.monotonic() >= expires_at:
        _UPLOADED_PICTURES.pop(key, None)
        return None
    return list(links)


def _resolve_picture_links(url: str) -> list[tuple[str, str]]:
    """The ``(rel, href)`` links to put inside one ``<pic:picture>``.

    Uses the exact links ``/api/pictures.json`` returned when this process
    recently uploaded the photo. An explicit CDN ``?rule=...`` URL is expanded
    directly rather than replaced by cached signed upload JWTs. For any
    uncached ``img.kleinanzeigen.de`` URL, expands it to the six relations live
    ads carry instead of sending ``rel="XXL"`` alone.
    """
    cached = _cached_picture_links(url)
    if cached:
        return cached
    parts = urlsplit(url)
    base = _picture_base(url)
    match = _PICTURE_RULE_QUERY.fullmatch(parts.query)
    if match:
        ext = match.group(2)
        return [(rel, f"{base}?rule={rule}.{ext}") for rel, rule in _PICTURE_RULES]
    cached_base = _cached_picture_links(base)
    if cached_base:
        return cached_base
    if "/prod-ads/images/" in parts.path:
        return [(rel, f"{base}?rule={rule}.JPG") for rel, rule in _PICTURE_RULES]
    return [(rel, url) for rel, _ in _PICTURE_RULES]


def _extract_picture_links(raw_links) -> list[tuple[str, str]]:
    links = []
    for link in _as_list(raw_links):
        href = link.get("href")
        rel = link.get("rel")
        if isinstance(href, dict):
            href = api.unwrap(href)
        if isinstance(rel, dict):
            rel = api.unwrap(rel)
        if isinstance(href, str) and href:
            rel_text = str(rel) if rel else "XXL"
            links.append((rel_text, href))
    return links


def _shipping_hint() -> str:
    return '["PICKUP"] for pickup only, or carrier codes: ' + ", ".join(
        f"{code} ({label})" for code, label in SHIPPING_OPTIONS.items())


def _shipping(value) -> tuple:
    """(carrier codes, codes not in ``SHIPPING_OPTIONS``) for the ``shipping``
    argument. ``None`` means not given; an empty list means pickup only."""
    if value is None:
        return None, []
    items = [value] if isinstance(value, str) else list(value)
    items = [str(item).strip().upper().replace(" ", "_") for item in items]
    if not items or not all(items):
        raise ToolError("shipping cannot be empty. Pass " + _shipping_hint() + ".")
    if any(item in _PICKUP_ALIASES for item in items):
        if len(items) > 1:
            raise ToolError("PICKUP means pickup only and cannot be combined with carrier codes.")
        return [], []
    codes, unverified = [], []
    for item in items:
        code = _SHIPPING_ALIASES.get(item, item)
        if code not in SHIPPING_OPTIONS:
            if not _CARRIER_CODE.fullmatch(code):
                raise ToolError(f"Unknown shipping option {item!r}. Pass " + _shipping_hint() + ".")
            unverified.append(code)
        if code not in codes:
            codes.append(code)
    return codes, unverified


def _shipping_view(codes):
    """What the preview shows for the shipping options that will be sent."""
    if codes is None:
        return None
    if not codes:
        return "PICKUP (Nur Abholung)"
    return [f"{code} ({SHIPPING_OPTIONS[code]})" if code in SHIPPING_OPTIONS else code for code in codes]


def _versand_attr(schema: dict) -> Optional[dict]:
    """The category's Versand attribute (``<category>.versand``: ja = shipping
    possible, nein = pickup only), if its posting schema has one."""
    for attr in schema["attributes"]:
        if attr["name"].rsplit(".", 1)[-1] == "versand" and attr["write"] in {"required", "optional"}:
            return attr
    return None


def _with_versand(schema: dict, attributes: dict, codes: list) -> dict:
    """``attributes`` with the Versand attribute set to match ``codes``: ja
    with carrier codes, nein for pickup only."""
    attr = _versand_attr(schema)
    if attr is None:
        return attributes
    name = attr["name"]
    want = "ja" if codes else "nein"
    given = attributes.get(name)
    if given is not None and str(given).strip() != want:
        raise ToolError(
            f"{name}={given!r} contradicts shipping, which sets it to {want!r}. Leave {name} out.")
    if attr["values"] and want not in attr["values"]:
        raise ToolError(
            f"This category's {name} has no value {want!r} (values: {_values_hint(attr['values'])}), "
            "so shipping cannot be " + ("carrier codes." if codes else "PICKUP."))
    return {**attributes, name: want}


def _check_shipping(attributes: dict, codes, *, pickup_with_options: bool = True) -> None:
    """Refuse a body Kleinanzeigen rejects: Versand ja with no shipping option
    (a 400 on ``shippingOptions``), or Versand nein that still carries some."""
    for name, value in attributes.items():
        if name.rsplit(".", 1)[-1] != "versand":
            continue
        values = [value] if isinstance(value, str) else list(value)
        if "ja" in values and not codes:
            raise ToolError(
                f"{name} is ja (Versand möglich), and Kleinanzeigen then requires at least one "
                "shipping option. Pass shipping: " + _shipping_hint() + ".")
        if pickup_with_options and "nein" in values and codes:
            raise ToolError(
                f"{name} is nein (pickup only) but the ad would still carry shipping options "
                f"{', '.join(codes)}. Pass shipping=[\"PICKUP\"] to drop them, or leave {name} out.")


def _check_attributes(schema: dict, provided: dict, *, partial: bool = False) -> tuple:
    """Return (checked attributes, names we could not check against a value list)."""
    known = {attr["name"]: attr for attr in schema["attributes"] if attr["write"] in {"required", "optional"}}
    children: dict = {}
    for rule in schema["dependencies"]:
        children.setdefault(rule["child"], []).append(rule)
    provided = {str(key): "" if value is None else str(value).strip() for key, value in provided.items()}
    if any(not value for value in provided.values()):
        raise ToolError("Attribute values cannot be empty.")

    for name, attr in known.items():
        if not partial and attr["write"] == "required" and name not in provided:
            raise ToolError(
                f"Attribute {attr['label']} ({name}) is required. Values: {_values_hint(attr['values'])}."
            )
        if name in provided and attr["values"] and provided[name] not in attr["values"]:
            raise ToolError(
                f"{provided[name]!r} is not a value of {name}. Values: {_values_hint(attr['values'])}."
            )
        if name in provided and attr["type"] not in {"ENUM", "STRING", "DECIMAL"}:
            raise ToolError(f"Attribute {name} has type {attr['type']}, which this server does not send.")

    unverified = []
    for name, value in provided.items():
        if name in known:
            continue
        rules = children.get(name) or []
        if not rules:
            known_names = ", ".join(list(known) + list(children)) or "none"
            raise ToolError(f"Unknown attribute {name!r}. This category accepts: {known_names}.")
        parent_name = rules[0]["parent"]
        if parent_name not in provided:
            raise ToolError(f"Set {parent_name} before {name}.")
        matched = [rule for rule in rules if rule["parent_value"] == provided[parent_name]]
        if not matched:
            unverified.append(name)
            continue
        allowed = matched[0]["values"]
        if allowed and value not in allowed:
            raise ToolError(
                f"{value!r} is not a {name} for {parent_name}={provided[parent_name]!r}. "
                f"Values: {_values_hint(allowed)}."
            )
    for rules in children.values():
        for rule in rules:
            if (rule["child_write"] == "required" and rule["parent"] in provided
                    and rule["parent_value"] == provided[rule["parent"]]
                    and rule["child"] not in provided):
                raise ToolError(
                    f"Attribute {rule['child']} is required when {rule['parent']} is "
                    f"{rule['parent_value']}. Values: {_values_hint(rule['values'])}."
                )
    return provided, unverified


def _buy_now(value) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    raise ToolError(f"buy_now must be true or false (got {value!r}).")


def prepare_listing(schema: dict, *, title, description, category_id, location_id, price,
                    price_type, attributes, picture_urls, ad_type, poster_type, contact_name,
                    phone, email, shipping=None, buy_now=None) -> dict:
    """Validate one new ad against ``schema`` and return the normalized fields."""
    if schema["email_required"] and not email:
        raise ToolError("This category requires an account email. Set KLEINANZEIGEN_USER_EMAIL.")
    if not schema["price_required"] and (price is not None or price_type is not None):
        raise ToolError("This category's posting schema has no price. Leave price and price_type out.")
    amount = None
    chosen_price = None
    if schema["price_required"]:
        chosen_price = _price_type(price_type, schema["price_types"])
        if chosen_price == "FREE":
            if price not in (None, 0, 0.0):
                raise ToolError("A FREE listing (zu verschenken) does not take a price.")
        else:
            if price is None:
                raise ToolError(f"price_type {chosen_price} needs a price.")
            amount = _amount(price)
    if schema["location_required"] and location_id is None:
        raise ToolError("location_id is required. Look one up with search_locations.")
    if location_id is not None and int(location_id) < 1:
        raise ToolError("location_id must be a positive id from search_locations.")
    codes, unverified_shipping = _shipping(shipping)
    attributes = dict(attributes or {})
    versand = _versand_attr(schema)
    if codes is not None:
        attributes = _with_versand(schema, attributes, codes)
    elif versand and versand["write"] == "required" and versand["name"] not in attributes:
        raise ToolError(
            f"This category requires shipping (its {versand['name']} attribute). Pass shipping: "
            + _shipping_hint() + ".")
    checked, unverified = _check_attributes(schema, attributes)
    _check_shipping(checked, codes)
    return {
        "title": _line("title", title, required=schema["title_required"]),
        "description": _description(description, required=schema["description_required"]),
        "category_id": str(category_id),
        "location_id": None if location_id is None else str(int(location_id)),
        "price_type": chosen_price,
        "price": amount,
        "attributes": checked,
        "unverified_attributes": unverified,
        "picture_urls": _picture_urls(picture_urls),
        "shipping_options": codes,
        "unverified_shipping": unverified_shipping,
        "buy_now": _buy_now(buy_now),
        "ad_type": _choice("ad_type", ad_type, schema["ad_types"], "OFFERED"),
        "poster_type": _choice("poster_type", poster_type, schema["poster_types"], "PRIVATE"),
        "contact_name": _line("contact_name", contact_name, required=False),
        "phone": _line("phone", phone, required=False),
        "email": email,
    }


def _xml(parts: list) -> str:
    ns = " ".join(
        f'xmlns:{prefix}="http://www.ebayclassifiedsgroup.com/schema/{path}"'
        for prefix, path in _NAMESPACES.items()
    )
    return "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>" + f"<ad:ad {ns}>" + "".join(parts) + "</ad:ad>"


def build_ad_xml(fields: dict) -> str:
    """The whole ad document, for create and for the full-replace update.
    Latitude and longitude are left out: the live schema marks them
    write=unsupported, and the location id carries the place.

    ``pictures`` (each a list of ``(rel, href)`` links, as read from an ad)
    wins over ``picture_urls`` (resolved to full link sets from the upload
    cache or CDN rules). An attribute value may be a list, for an ad that
    already holds several.

    ``shipping_options`` is sent when it is a list; an empty list is pickup
    only. ``buy_now`` ("Direkt kaufen") is sent when set to ``True`` or
    ``False`` (explicitly passed or read back from an ad)."""
    parts = []
    if fields.get("title"):
        parts.append(f"<ad:title>{escape(fields['title'])}</ad:title>")
    if fields.get("description"):
        parts.append(f"<ad:description>{escape(fields['description'])}</ad:description>")
    if fields.get("contact_name"):
        parts.append(f"<ad:contact-name>{escape(fields['contact_name'])}</ad:contact-name>")
    if fields.get("email"):
        parts.append(f"<ad:email>{escape(fields['email'])}</ad:email>")
    if fields.get("phone"):
        parts.append(f"<ad:phone>{escape(fields['phone'])}</ad:phone>")
    if fields.get("poster_type"):
        parts.append(f"<ad:poster-type><ad:value>{escape(fields['poster_type'])}</ad:value></ad:poster-type>")
    if fields.get("ad_type"):
        parts.append(f"<ad:ad-type><ad:value>{escape(fields['ad_type'])}</ad:value></ad:ad-type>")
    parts.append(f"<cat:category id={quoteattr(fields['category_id'])}/>")
    if fields.get("location_id"):
        parts.append(
            f"<loc:locations><loc:location id={quoteattr(fields['location_id'])}/></loc:locations>"
        )
    if fields.get("price_type"):
        price = [f"<types:price-type><types:value>{escape(fields['price_type'])}</types:value></types:price-type>"]
        if fields.get("price") is not None:
            price.append(f"<types:amount>{escape(fields['price'])}</types:amount>")
        parts.append("<ad:price>" + "".join(price) + "</ad:price>")
    links = fields.get("pictures")
    if links is None:
        links = [_resolve_picture_links(url) for url in fields.get("picture_urls") or []]
    pictures = "".join(
        "<pic:picture>"
        + "".join(f"<pic:link rel={quoteattr(rel)} href={quoteattr(href)}/>" for rel, href in picture)
        + "</pic:picture>"
        for picture in links
    )
    if links or fields.get("pictures") is not None:
        # an update that read the ad always says which pictures it keeps
        parts.append(f"<pic:pictures>{pictures}</pic:pictures>")
    attrs = "".join(
        f"<attr:attribute name={quoteattr(key)}>"
        + "".join(f"<attr:value>{escape(item)}</attr:value>" for item in ([value] if isinstance(value, str) else value))
        + "</attr:attribute>"
        for key, value in (fields.get("attributes") or {}).items()
    )
    if fields.get("attributes"):
        parts.append(f"<attr:attributes>{attrs}</attr:attributes>")
    if fields.get("shipping_unreadable"):
        # never guess: an empty element here would clear the ad's options
        raise ToolError("The ad's shipping options could not be read. Pass shipping explicitly.")
    if fields.get("shipping_options") is not None:
        options = "".join(f"<shipping:shipping-option id={quoteattr(code)}/>"
                          for code in fields["shipping_options"])
        parts.append(f"<shipping:shipping-options>{options}</shipping:shipping-options>")
    if fields.get("buy_now") is not None:
        parts.append(f'<payment:buy-now selected="{"true" if fields["buy_now"] else "false"}"/>')
    return _xml(parts)


def _scalar(ad: dict, key: str) -> Optional[str]:
    value = api.unwrap(ad.get(key))
    return None if value is None or value == "" else str(value)


def _location_of(ad: dict) -> Optional[str]:
    node = (ad.get("locations") or {}).get("location")
    if isinstance(node, list):
        node = node[0] if node else None
    location_id = node.get("id") if isinstance(node, dict) else None
    if isinstance(location_id, dict):
        location_id = api.unwrap(location_id)
    return str(location_id) if str(location_id or "").isdigit() else None


def _shipping_of(ad: dict) -> tuple:
    """(carrier codes, readable) for the ad's shipping-options node.

    No node gives ``(None, True)``: nothing is sent back. A node with no
    entries (``{}`` or ``{"shipping-option": []}``) is pickup only, ``([],
    True)``. A node of another shape, or any entry without an ``id`` string,
    gives ``(None, False)``: the options are there but cannot be read, so an
    update must not send an empty element that would clear them."""
    if "shipping-options" not in ad or ad["shipping-options"] is None:
        return None, True
    node = ad["shipping-options"]
    if not isinstance(node, dict):
        return None, False
    raw = node.get("shipping-option")
    entries = raw if isinstance(raw, list) else ([] if raw is None else [raw])
    if not entries and set(node) - {"shipping-option"}:
        return None, False
    codes = []
    for option in entries:
        code = option.get("id") if isinstance(option, dict) else None
        code = api.unwrap(code) if isinstance(code, dict) else code
        if not isinstance(code, str) or not code.strip():
            return None, False
        if code.strip() not in codes:
            codes.append(code.strip())
    return codes, True


def _buy_now_of(ad: dict) -> Optional[bool]:
    node = ad.get("buy-now")
    if not isinstance(node, dict):
        return None
    selected = node.get("selected")
    if isinstance(selected, dict):
        selected = api.unwrap(selected)
    if selected is None:
        return None
    if isinstance(selected, bool):
        return selected
    return str(selected).strip().lower() == "true"


def ad_fields(ad: dict, email: Optional[str]) -> dict:
    """Every field the create body carries, read back from one of your ads, so
    a full-replace PUT sends them unchanged."""
    price = ad.get("price") if isinstance(ad.get("price"), dict) else {}
    amount = api.unwrap(price.get("amount"))
    poster_type = _scalar(ad, "poster-type")
    if poster_type is None and _scalar(ad, "seller-account-type") in {"PRIVATE", "COMMERCIAL"}:
        poster_type = _scalar(ad, "seller-account-type")
    pictures = []
    for picture in _as_list((ad.get("pictures") or {}).get("picture")):
        links = _extract_picture_links(picture.get("link"))
        if links:
            pictures.append(links)
    shipping_options, shipping_readable = _shipping_of(ad)
    attributes = {}
    for attr in _as_list((ad.get("attributes") or {}).get("attribute")):
        values = [str(item["value"]) for item in _as_list(attr.get("value")) if item.get("value") is not None]
        if attr.get("name") and values:
            attributes[str(attr["name"])] = values
    return {
        "title": _scalar(ad, "title"),
        "description": _scalar(ad, "description"),
        "contact_name": _scalar(ad, "contact-name"),
        "email": _scalar(ad, "email") or email,
        "phone": _scalar(ad, "phone"),
        "poster_type": poster_type,
        "ad_type": _scalar(ad, "ad-type"),
        "category_id": str(_category_of(ad)),
        "location_id": _location_of(ad),
        "price_type": api.unwrap(price.get("price-type")),
        "price": None if amount is None or amount == "" else _amount(amount),
        "pictures": pictures,
        "attributes": attributes,
        "shipping_options": shipping_options,
        "shipping_unreadable": not shipping_readable,
        "buy_now": _buy_now_of(ad),
    }


def merge_update(current: dict, changes: dict) -> dict:
    """``current`` (from ``ad_fields``) with ``changes`` applied. New
    ``picture_urls`` replace the pictures; attributes are changed one by one."""
    merged = dict(current)
    for key in ("title", "description"):
        if key in changes:
            merged[key] = changes[key]
    if "price_type" in changes:
        merged["price_type"] = changes["price_type"]
        merged["price"] = changes["price"]
    if "picture_urls" in changes:
        merged["pictures"] = [_resolve_picture_links(url) for url in changes["picture_urls"]]
    if "attributes" in changes:
        merged["attributes"] = {**current["attributes"], **changes["attributes"]}
    if "shipping_options" in changes:
        merged["shipping_options"] = changes["shipping_options"]
        merged["shipping_unreadable"] = False
    if "buy_now" in changes:
        merged["buy_now"] = changes["buy_now"]
    return merged


def _best_link(links: list) -> str:
    by_rel = dict(links)
    return (by_rel.get("XXL") or by_rel.get("extraLarge") or by_rel.get("large")
            or by_rel.get("canonicalUrl") or links[0][1])


def _one(values):
    if values is None:
        return None
    return values[0] if len(values) == 1 else values


def update_diff(current: dict, changes: dict) -> dict:
    """Old and new value of every changed field, for the preview."""
    diff = {}
    for key in ("title", "description"):
        if key in changes:
            diff[key] = {"old": current[key], "new": changes[key]}
    if "price_type" in changes:
        diff["price"] = {
            "old": {"price_type": current["price_type"], "amount": current["price"]},
            "new": {"price_type": changes["price_type"], "amount": changes["price"]},
        }
    if "picture_urls" in changes:
        diff["picture_urls"] = {"old": [_best_link(links) for links in current["pictures"]],
                                "new": changes["picture_urls"]}
    if "attributes" in changes:
        diff["attributes"] = {name: {"old": _one(current["attributes"].get(name)), "new": value}
                              for name, value in changes["attributes"].items()}
    if "shipping_options" in changes:
        diff["shipping"] = {"old": _shipping_view(current["shipping_options"]),
                            "new": _shipping_view(changes["shipping_options"])}
    if "buy_now" in changes:
        diff["buy_now"] = {"old": current.get("buy_now"), "new": changes["buy_now"]}
    return diff


def _ad_id(value) -> str:
    text = str(value).strip()
    if not text.isdigit():
        raise ToolError(f"ad id must be numeric (got {value!r}).")
    return text


_PATH_ID = re.compile(r"[A-Za-z0-9_-]+")


def _path_id(value, name: str) -> str:
    text = str(value).strip()
    if not _PATH_ID.fullmatch(text):
        raise ToolError(f"{name} may only contain letters, digits, '_' and '-'.")
    return text


async def _send_once(what: str, check: str, method: str, url: str, **kwargs) -> httpx.Response:
    """A call that is not retried. When the answer is a timeout, a dropped
    connection or a 5xx, the write may still have landed, so say that and
    what to check instead of inviting a blind retry."""
    hint = f"The {what} may have gone through. {check} before trying again."
    try:
        return await api.send(method, url, **kwargs)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code < 500:
            raise
        raise ToolError(
            f"{api.upstream_message(exc.response.status_code, what, exc.response.text)}. {hint}") from exc
    except httpx.TransportError as exc:
        raise ToolError(f"No clear answer from Kleinanzeigen for the {what} ({type(exc).__name__}). {hint}") from exc


async def _schema(category_id: int) -> dict:
    try:
        payload = await api.get(f"ads/metadata/{category_id}.json")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise ToolError(
                f"No posting schema for category {category_id}. Use list_categories for an id."
            ) from exc
        raise
    return parse_schema(payload)


def _owned(ad: dict) -> dict:
    hit = summaries.summarize_ad_hit(ad)
    hit["ad_status"] = api.unwrap(ad.get("ad-status"))
    hit["ad_type"] = api.unwrap(ad.get("ad-type"))
    return hit


async def _owned_ad(user, ad_id: str) -> dict:
    payload = await api.get(f"users/{user.user_id}/ads/{ad_id}.json", account=user)
    return api.collection(payload, "ad") if isinstance(payload, dict) else {}


def _category_of(ad: dict) -> int:
    category_id = (ad.get("category") or {}).get("id")
    if not str(category_id or "").isdigit():
        raise ToolError("The ad has no category id, so its posting schema cannot be loaded.")
    return int(category_id)


def _response_ad(response: httpx.Response) -> dict:
    if not response.content:
        return {}
    try:
        payload = response.json()
    except (ValueError, UnicodeError):
        return {}
    return api.collection(payload, "ad") if isinstance(payload, dict) else {}


def _created_id(response: httpx.Response) -> Optional[str]:
    location = response.headers.get("location") or ""
    tail = location.rstrip("/").split("/")[-1].split(".")[0]
    if tail.isdigit():
        return tail
    ad = _response_ad(response)
    ad_id = ad.get("id")
    if isinstance(ad_id, dict):
        ad_id = api.unwrap(ad_id)
    return str(ad_id) if str(ad_id or "").isdigit() else None


def _picture_count(ad: dict, *, missing_is_zero: bool = False) -> Optional[int]:
    if not isinstance(ad, dict) or not ad:
        return None
    if "pictures" not in ad:
        return 0 if missing_is_zero else None
    pictures = ad.get("pictures")
    if pictures is None:
        return 0
    if not isinstance(pictures, dict):
        return None
    return len(_as_list(pictures.get("picture")))


async def _verify_pictures(user, ad_id: Optional[str], response: httpx.Response,
                           expected: int) -> tuple[Optional[int], Optional[str]]:
    """Confirm how many pictures Kleinanzeigen actually attached, rather than
    inferring attachment from HTTP 2xx alone."""
    count = _picture_count(_response_ad(response))
    if ad_id and (count is None or count != expected):
        try:
            read_back = _picture_count(await _owned_ad(user, ad_id), missing_is_zero=True)
            if read_back is not None:
                count = read_back
        except (httpx.HTTPError, ValueError, UnicodeError):
            pass
    if count is None:
        return None, (
            "Kleinanzeigen accepted the request, but picture attachment could not be "
            "verified on read-back."
        )
    if expected > 0 and count != expected:
        return count, (
            f"Kleinanzeigen accepted the request, but read-back shows {count} of "
            f"{expected} picture(s) attached."
        )
    if expected == 0 and count > 0:
        return count, (
            f"Kleinanzeigen accepted the request, but read-back still shows {count} "
            "picture(s) attached."
        )
    return count, None


def _page(rows: int, offset: int) -> tuple:
    rows = int(rows)
    offset = int(offset)
    if rows < 1:
        raise ToolError(f"rows must be at least 1 (got {rows}).")
    if offset < 0:
        raise ToolError(f"offset must not be negative (got {offset}).")
    return min(rows, MAX_ROWS), offset


async def get_my_listings(rows: int = 25, offset: int = 0, query: Optional[str] = None) -> dict:
    """Your own ads, paused ones included. Needs your account token.

    Args:
        rows: At most 30.
        offset: Where to resume; pass the ``next_offset`` you got back.
        query: Optional keyword among your ads.
    """
    user = await account.require_account()
    rows, offset = _page(rows, offset)
    if offset % rows:
        raise ToolError(f"offset must be a multiple of rows ({rows}). Use next_offset.")
    page = offset // rows
    params = {"_in": OWNED_FIELDS, "page": page, "size": rows}
    if query:
        params["q"] = query
    payload = api.collection(
        await api.get(f"users/{user.user_id}/ads.json", params=params, account=user), "ads")
    ads = _as_list(payload.get("ad"))
    total = (payload.get("paging") or {}).get("numFound")
    total = int(total) if str(total or "").isdigit() else None
    position = offset + len(ads)
    more = position < total if total is not None else len(ads) == rows
    return {
        "total": total,
        "rows_returned": len(ads),
        "next_offset": position if more else None,
        "has_more": more,
        "results": [_owned(ad) for ad in ads],
    }


async def create_listing(
    title: str,
    description: str,
    category: Union[int, str],
    location_id: int,
    *,
    price: Optional[float] = None,
    price_type: Optional[str] = None,
    attributes: Optional[dict[str, str]] = None,
    picture_urls: Optional[list[str]] = None,
    ad_type: Optional[str] = None,
    poster_type: Optional[str] = None,
    contact_name: Optional[str] = None,
    phone: Optional[str] = None,
    shipping: Optional[list[str]] = None,
    buy_now: Optional[bool] = None,
    confirm_token: Optional[str] = None,
) -> dict:
    """Publish one ad. Required fields are whatever that category's posting
    schema marks required. ``price_type`` is SPECIFIED_AMOUNT, PLEASE_CONTACT or
    FREE when the category has a price. ``attributes`` maps a schema key to one
    value. ``picture_urls`` come from ``upload_images``.
    Call without ``confirm_token`` first for a preview and a token; pass the
    token back with the same arguments only after the user explicitly approves.

    Args:
        category: Category id or name.
        location_id: From ``search_locations``.
        shipping: ["PICKUP"] for pickup only, or carrier codes DHL_001 (2 kg),
            DHL_002 (5), DHL_003 (10), DHL_005 (20), DHL_004 (31.5),
            HERMES_001 (Päckchen), HERMES_002/003/004 (S/M/L). Needed when the
            category has a Versand attribute, which it sets.
        buy_now: Enable/disable "Direkt kaufen".
    """
    user = await account.require_account()
    category_id = categories.resolve(category)
    schema = await _schema(category_id)
    fields = prepare_listing(
        schema, title=title, description=description, category_id=category_id,
        location_id=location_id, price=price, price_type=price_type,
        attributes=attributes, picture_urls=picture_urls, ad_type=ad_type,
        poster_type=poster_type, contact_name=contact_name, phone=phone, email=user.email,
        shipping=shipping, buy_now=buy_now,
    )
    preview = {key: fields[key] for key in (
        "title", "category_id", "location_id", "price_type", "price", "attributes", "picture_urls")}
    preview["shipping"] = _shipping_view(fields["shipping_options"])
    if fields["buy_now"] is not None:
        preview["buy_now"] = fields["buy_now"]
    if fields["unverified_attributes"]:
        preview["unverified_attributes"] = fields["unverified_attributes"]
    if fields["unverified_shipping"]:
        preview["unverified_shipping"] = fields["unverified_shipping"]
    held = confirmation.hold(confirm_token, "create_listing", {"user": user.user_id, **fields}, preview)
    if held:
        return held
    response = await _send_once(
        "listing", "Check get_my_listings", "POST", f"{api.BASE_URL}/users/{user.user_id}/ads.json",
        content=build_ad_xml(fields).encode("utf-8"), content_type="application/xml; charset=utf-8",
        account=user,
    )
    ad_id = _created_id(response)
    result = {"status": "created" if ad_id else "created_unconfirmed", "id": ad_id, "url": summaries.ad_url(ad_id)}
    warnings = []
    if not ad_id:
        warnings.append("The ad was accepted but no id came back. Check get_my_listings before posting again.")
    if fields["picture_urls"]:
        image_count, image_warning = await _verify_pictures(
            user, ad_id, response, len(fields["picture_urls"]))
        if image_count is not None:
            result["image_count"] = image_count
        if image_warning:
            warnings.append(image_warning)
    if warnings:
        result["warning"] = " ".join(warnings)
    if fields["unverified_attributes"]:
        result["unverified_attributes"] = fields["unverified_attributes"]
    if fields["unverified_shipping"]:
        result["unverified_shipping"] = fields["unverified_shipping"]
    return result


async def update_listing(
    ad_id: int,
    *,
    title: Optional[str] = None,
    description: Optional[str] = None,
    price: Optional[float] = None,
    price_type: Optional[str] = None,
    attributes: Optional[dict[str, str]] = None,
    picture_urls: Optional[list[str]] = None,
    shipping: Optional[list[str]] = None,
    buy_now: Optional[bool] = None,
    confirm_token: Optional[str] = None,
) -> dict:
    """Change one of your ads. Omitted fields (category, location, contact,
    pictures, shipping, buy_now, attributes) are kept. ``picture_urls``
    replaces all pictures; ``shipping`` and ``buy_now`` (as in
    ``create_listing``) replace theirs. Preview shows old and new values.
    Call without ``confirm_token`` first for a preview and a token; pass the
    token back with the same arguments only after the user explicitly approves.

    Args:
        ad_id: One of your ad ids.
    """
    user = await account.require_account()
    target = _ad_id(ad_id)
    changes = {}
    if title is not None:
        changes["title"] = _line("title", title, required=True)
    if description is not None:
        changes["description"] = _description(description, required=True)
    if picture_urls is not None:
        changes["picture_urls"] = _picture_urls(picture_urls)
    if buy_now is not None:
        changes["buy_now"] = _buy_now(buy_now)
    if (price is None) != (price_type is None):
        raise ToolError("Pass price and price_type together.")
    codes, unverified_shipping = _shipping(shipping)
    if price is None and attributes is None and codes is None and not changes:
        raise ToolError(
            "Pass at least one of title, description, price, attributes, picture_urls, shipping, buy_now.")
    # The PUT replaces the whole ad, so it is built from the ad as it is now.
    ad = await _owned_ad(user, target)
    current = ad_fields(ad, user.email)
    if not current["title"] or not current["location_id"]:
        raise ToolError(
            "The ad as read back has no title or no location id, so a complete update body cannot "
            "be built. Change this ad on kleinanzeigen.de instead.")
    if current["shipping_unreadable"] and codes is None:
        seen = repr(ad.get("shipping-options"))
        raise ToolError(
            "The ad's shipping options could not be read back (shipping-options: "
            f"{seen[:200]}{'...' if len(seen) > 200 else ''}), so sending the ad back could clear "
            "them. Pass shipping explicitly: " + _shipping_hint() + ".")
    unverified = []
    if price is not None or attributes is not None or codes is not None:
        schema = await _schema(int(current["category_id"]))
        if price is not None:
            if not schema["price_required"]:
                raise ToolError("This category's posting schema has no price.")
            chosen = _price_type(price_type, schema["price_types"])
            changes["price_type"] = chosen
            changes["price"] = None if chosen == "FREE" else _amount(price)
            if chosen == "FREE" and price not in (None, 0, 0.0):
                raise ToolError("A FREE listing (zu verschenken) does not take a price.")
        if attributes is not None:
            checked, unverified = _check_attributes(schema, attributes, partial=True)
            if not checked:
                raise ToolError("attributes is empty. Omit it to leave attributes unchanged.")
            changes["attributes"] = checked
        if codes is not None:
            versand = _with_versand(schema, changes.get("attributes") or {}, codes)
            if versand:
                changes["attributes"] = versand
            changes["shipping_options"] = codes
    merged = merge_update(current, changes)
    # Versand ja with no option is refused by Kleinanzeigen, so say so before a token.
    _check_shipping(merged["attributes"], merged["shipping_options"],
                    pickup_with_options="attributes" in changes)
    preview = {
        "id": target,
        "title": current["title"],
        "changes": update_diff(current, changes),
        "keeps_omitted_fields": "read from the ad and sent back unchanged",
        "shipping": _shipping_view(merged["shipping_options"]),
    }
    if "buy_now" in changes:
        preview["buy_now"] = merged["buy_now"]
    elif merged["buy_now"]:
        preview["buy_now"] = "kept (Direkt kaufen)"
    if unverified:
        preview["unverified_attributes"] = unverified
    if unverified_shipping:
        preview["unverified_shipping"] = unverified_shipping
    held = confirmation.hold(
        confirm_token, "update_listing", {"user": user.user_id, "id": target, "changes": changes}, preview)
    if held:
        return held
    response = await api.send(
        "PUT", f"{api.BASE_URL}/users/{user.user_id}/ads/{target}.json",
        content=build_ad_xml(merged).encode("utf-8"),
        content_type="application/xml; charset=utf-8", account=user,
    )
    result = {"status": "updated", "id": target, "fields": sorted(changes)}
    if "picture_urls" in changes:
        image_count, image_warning = await _verify_pictures(
            user, target, response, len(changes["picture_urls"]))
        if image_count is not None:
            result["image_count"] = image_count
        if image_warning:
            result["warning"] = image_warning
    if unverified:
        result["unverified_attributes"] = unverified
    return result


async def _state_change(ad_id: int, state: str, action: str, confirm_token: Optional[str]) -> dict:
    user = await account.require_account()
    target = _ad_id(ad_id)
    current = await _owned_ad(user, target)
    preview = {
        "id": target,
        "title": summaries.summarize_ad_hit(current).get("title"),
        "ad_status": api.unwrap(current.get("ad-status")),
        "next_status": state,
    }
    held = confirmation.hold(confirm_token, action, {"user": user.user_id, "id": target, "state": state}, preview)
    if held:
        return held
    # The live routes are PUT .../ads/paused/{id}.json and .../ads/active/{id}.json.
    slug = "paused" if state == "PAUSED" else "active"
    await api.send("PUT", f"{api.BASE_URL}/users/{user.user_id}/ads/{slug}/{target}.json", account=user)
    return {"status": state.lower(), "id": target}


async def pause_listing(ad_id: int, *, confirm_token: Optional[str] = None) -> dict:
    """Take one of your ads offline. Reversible with ``activate_listing``.
    Call without ``confirm_token`` first for a preview and a token; pass the
    token back with the same arguments only after the user explicitly approves.

    Args:
        ad_id: One of your ad ids.
    """
    return await _state_change(ad_id, "PAUSED", "pause_listing", confirm_token)


async def activate_listing(ad_id: int, *, confirm_token: Optional[str] = None) -> dict:
    """Put a paused ad back online.
    Call without ``confirm_token`` first for a preview and a token; pass the
    token back with the same arguments only after the user explicitly approves.

    Args:
        ad_id: One of your ad ids.
    """
    return await _state_change(ad_id, "ACTIVE", "activate_listing", confirm_token)


async def delete_listing(ad_id: int, *, confirm_token: Optional[str] = None) -> dict:
    """Permanently delete one of your ads; it cannot be activated again.
    Call without ``confirm_token`` first for a preview and a token; pass the
    token back with the same arguments only after the user explicitly approves.

    Args:
        ad_id: One of your ad ids.
    """
    user = await account.require_account()
    target = _ad_id(ad_id)
    current = await _owned_ad(user, target)
    preview = {
        "id": target,
        "title": summaries.summarize_ad_hit(current).get("title"),
        "permanent": True,
    }
    held = confirmation.hold(confirm_token, "delete_listing", {"user": user.user_id, "id": target}, preview)
    if held:
        return held
    await _send_once("delete", "Check get_my_listings", "DELETE",
                     f"{api.BASE_URL}/users/{user.user_id}/ads/{target}", account=user)
    return {"status": "deleted", "id": target}


def _image_type(head: bytes) -> Optional[str]:
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def _upload_file(path: str) -> tuple:
    file_path = Path(path).expanduser()
    try:
        resolved = file_path.resolve(strict=True)
    except OSError as exc:
        raise ToolError(f"Cannot read image {path!r}.") from exc
    roots = [Path(item).expanduser().resolve() for item in os.environ.get("KA_UPLOAD_ROOTS", "").split(os.pathsep) if item]
    if roots and not any(resolved == root or root in resolved.parents for root in roots):
        raise ToolError("That image is outside KA_UPLOAD_ROOTS.")
    if not resolved.is_file():
        raise ToolError(f"{path!r} is not a file.")
    size = resolved.stat().st_size
    if size < 1 or size > MAX_IMAGE_BYTES:
        raise ToolError(f"{resolved.name} must be between 1 byte and 8 MB.")
    data = resolved.read_bytes()
    kind = _image_type(data[:16])
    if kind is None:
        raise ToolError(f"{resolved.name} is not a JPEG, PNG, GIF or WebP image.")
    return resolved, kind, data


def _picture_links(payload: dict) -> list[tuple[str, str]]:
    picture = api.collection(payload, "picture") if isinstance(payload, dict) else {}
    links = [
        (rel, href)
        for rel, href in _extract_picture_links(picture.get("link"))
        if _is_picture_url(href)
    ]
    if not links:
        raise ToolError("The picture was stored but the response had no image URL. Do not upload it again blindly.")
    return links


async def upload_images(paths: list[str], *, confirm_token: Optional[str] = None) -> dict:
    """Upload JPEG, PNG, GIF or WebP files and return their hosted URLs and
    link variants for ``create_listing`` or ``update_listing``. Needs no user
    token. ``KA_UPLOAD_ROOTS`` limits readable directories.
    Call without ``confirm_token`` first for a preview and a token; pass the
    token back with the same arguments only after the user explicitly approves.

    Args:
        paths: Local image files, at most 10.
    """
    if not paths:
        raise ToolError("Pass at least one image path.")
    if len(paths) > MAX_IMAGES:
        raise ToolError(f"At most {MAX_IMAGES} images per call (got {len(paths)}).")
    files = [_upload_file(path) for path in paths]
    preview = {"files": [{"name": path.name, "content_type": kind, "bytes": len(data)}
                         for path, kind, data in files]}
    # The token covers the bytes, so a file changed after the preview is refused.
    bound = [[str(path), hashlib.sha256(data).hexdigest()] for path, _, data in files]
    held = confirmation.hold(confirm_token, "upload_images", bound, preview)
    if held:
        return held
    user = await account.optional_account()
    uploaded = []
    for path, kind, data in files:
        try:
            response = await api.send(
                "POST", f"{api.BASE_URL}/pictures.json",
                files={"file": (path.name, data, kind)},
                account=user,
            )
            links = _picture_links(response.json())
            _remember_picture_links(links)
            uploaded.append({
                "name": path.name,
                "url": _best_link(links),
                "links": [{"rel": rel, "href": href} for rel, href in links],
            })
        except httpx.HTTPStatusError as exc:
            message = api.upstream_message(exc.response.status_code, "picture", exc.response.text, full=True)
            if uploaded:
                kept = ", ".join(item["url"] for item in uploaded)
                message = f"{message} Already stored (do not upload these again): {kept}"
            raise ToolError(message) from exc
        except httpx.HTTPError as exc:
            message = f"could not reach Kleinanzeigen for the picture upload ({type(exc).__name__})"
            if uploaded:
                kept = ", ".join(item["url"] for item in uploaded)
                message = f"{message} Already stored (do not upload these again): {kept}"
            raise ToolError(message) from exc
        except ToolError as exc:
            if not uploaded:
                raise
            kept = ", ".join(item["url"] for item in uploaded)
            raise ToolError(f"{exc} Already stored (do not upload these again): {kept}") from exc
    return {"status": "uploaded", "images": uploaded}


def _conversations(body: dict) -> list:
    items = body.get("conversations") if isinstance(body, dict) else None
    if items is None and isinstance(body, dict):
        data = body.get("data")
        items = data if isinstance(data, list) else (data or {}).get("conversations")
    if isinstance(items, dict):
        items = items.get("conversations") or items.get("items")
    out = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").upper()
        other = item.get("sellerName") if role == "BUYER" else item.get("buyerName")
        out.append({
            "id": str(item.get("id") or ""),
            "ad_id": str(item.get("adId") or "") or None,
            "ad_title": item.get("adTitle") or None,
            "role": role or None,
            "counterparty": other or item.get("sellerName") or item.get("buyerName") or None,
            "unread": bool(item.get("unread")),
            "unread_count": item.get("unreadMessagesCount"),
            "preview": item.get("textShortTrimmed") or None,
            "received": item.get("receivedDate") or None,
        })
    return out


def _thread(body: dict) -> list:
    raw = []
    if isinstance(body, dict):
        raw = body.get("messages") or []
        if not raw and isinstance(body.get("data"), dict):
            raw = body["data"].get("messages") or []
    out = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        bound = str(item.get("boundness") or item.get("direction") or "").upper()
        if "IN" in bound:
            direction = "received"
        elif "OUT" in bound:
            direction = "sent"
        else:
            direction = bound.lower() or None
        out.append({
            "text": item.get("text") or item.get("textShort") or item.get("title") or "",
            "direction": direction,
            "date": item.get("receivedDate") or None,
        })
    return out


async def get_messages(conversation_id: Optional[str] = None, *, rows: int = 20, page: int = 0) -> dict:
    """Your inbox, or one thread when ``conversation_id`` is set. Reading a
    thread uses GET. It does not use the PUT that other clients use to open a
    thread, because that PUT also marks the thread loaded.

    Args:
        conversation_id: One thread. Omit to list the inbox.
        rows: Inbox page size, at most 30.
        page: Inbox page, from 0.
    """
    user = await account.require_account()
    if conversation_id:
        target = _path_id(conversation_id, "conversation_id")
        payload = await api.get_gateway(
            f"messagebox/api/users/{user.user_id}/conversations/{target}", account=user)
        return {"id": target, "messages": _thread(payload if isinstance(payload, dict) else {})}
    rows, _ = _page(rows, 0)
    if int(page) < 0:
        raise ToolError(f"page must not be negative (got {page}).")
    payload = await api.get_gateway(
        f"messagebox/api/users/{user.user_id}/conversations",
        params={"page": int(page), "size": rows}, account=user)
    messages = _conversations(payload if isinstance(payload, dict) else {})
    return {"page": int(page), "count": len(messages), "conversations": messages}


def _message_text(text: str) -> str:
    body = "" if text is None else str(text).strip()
    if not body:
        raise ToolError("text is required.")
    if "\x00" in body:
        raise ToolError("text contains a null character.")
    # No published maximum. 4000 is this client's guard, not a schema limit.
    if len(body) > MAX_MESSAGE_CHARS:
        raise ToolError(f"text is longer than {MAX_MESSAGE_CHARS} characters.")
    return body


async def send_message(
    text: str,
    *,
    conversation_id: Optional[str] = None,
    ad_id: Optional[int] = None,
    contact_name: Optional[str] = None,
    confirm_token: Optional[str] = None,
) -> dict:
    """Reply in a thread, or write the first message on an ad. Kleinanzeigen
    may refuse a message with a phone number or email; that refusal is
    returned as-is.
    Call without ``confirm_token`` first for a preview and a token; pass the
    token back with the same arguments only after the user explicitly approves.

    Args:
        text: The message.
        conversation_id: Reply in this thread.
        ad_id: Start a thread on this ad instead of replying.
        contact_name: Required with ``ad_id``. Your name on the message.
    """
    user = await account.require_account()
    body = _message_text(text)
    if (conversation_id is None) == (ad_id is None):
        raise ToolError("Pass conversation_id to reply, or ad_id to contact the seller of that ad.")
    if conversation_id is not None:
        target = _path_id(conversation_id, "conversation_id")
        preview = {"to": "conversation", "conversation_id": target, "text": body}
        held = confirmation.hold(confirm_token, "send_message", {"user": user.user_id, **preview}, preview)
        if held:
            return held
        await _send_once(
            "message", "Check the thread with get_messages", "POST",
            f"{api.GATEWAY_URL}/messagebox/api/users/{user.user_id}/conversations/{target}",
            json_body={"message": body}, account=user,
        )
        return {"status": "sent", "conversation_id": target}
    target = _ad_id(ad_id)
    name = _line("contact_name", contact_name, required=True)
    preview = {"to": "ad", "ad_id": target, "contact_name": name, "text": body}
    held = confirmation.hold(confirm_token, "send_message", {"user": user.user_id, **preview}, preview)
    if held:
        return held
    response = await _send_once(
        "message", "Check your inbox with get_messages", "POST",
        f"{api.BASE_URL}/users/{user.user_id}/conversations",
        json_body={"message": body, "adId": int(target), "contactName": name}, account=user,
    )
    conversation = None
    if response.content:
        try:
            payload = response.json()
        except (ValueError, UnicodeError):
            payload = None
        if isinstance(payload, dict):
            conversation = payload.get("id") or (payload.get("conversation") or {}).get("id")
    return {
        "status": "sent",
        "ad_id": target,
        "conversation_id": str(conversation) if conversation else None,
    }
