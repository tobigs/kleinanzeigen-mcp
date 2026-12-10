import argparse
import asyncio
import copy
import functools
import html
import inspect
import json
import logging
import os
from typing import Literal, Optional, Union

import httpx
from mcp.server import MCPServer
from mcp.server.caching import CacheHint
from mcp.server.mcpserver import Image
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from kleinanzeigen import api, categories, confirmation, matching, seller, summaries

HOST = "127.0.0.1"
# geizhals-mcp serves on 8000 and willhaben-mcp on 8010, so all three can run
# side by side
PORT = 8020
MCP_PATH = "/mcp"

MAX_ROWS = 30
# How deep a client-side filter (title_only/require/exclude) may page before
# giving up, so a term that matches nothing can't walk the whole catalogue.
FILTER_MAX_SCAN = 250

# Sent once when a client connects, so what every tool shares is said here
# instead of in each tool's description, which the model reads on every turn.
_INSTRUCTIONS_HEAD = """\
Kleinanzeigen.de, Germany's classifieds site. Prices are in EUR.

Which tool to use:
- something to buy: search_kleinanzeigen. Scope it with a category from \
list_categories and narrow it with the category's attributes from \
get_category_filters; a place comes from search_locations.
- one ad in full: get_ad_detail (full text, attributes, shipping), \
get_ad_images (the photos themselves) or get_seller_info (who sells it).

The category tree stops fairly high up: a finer cut like "Grafikkarten" is an \
attribute value of "PC-Zubehör & Software", not a category.

rows is at most 30; page on with the next_offset a result returns, has_more says \
whether anything is left. total is capped at 10000 by Kleinanzeigen.

Your account (set KLEINANZEIGEN_ACCESS_TOKEN and KLEINANZEIGEN_USER_EMAIL, or run \
python -m kleinanzeigen.login). Reads: get_my_listings, get_messages. \
Writes: create_listing, update_listing, pause_listing, activate_listing, \
delete_listing (permanent), upload_images, send_message. """

_INSTRUCTIONS_MODE = {
    confirmation.APPROVAL_REQUIRED: (
        "Write confirmation mode: approval_required. Call a write without "
        "confirm_token first; that changes nothing and returns a preview and a "
        "confirm_token. Show the preview to the user. Pass the token back, with "
        "the same arguments, only after the user explicitly approves this exact "
        "action; never on your own. A token works once and expires after 10 minutes."
    ),
    confirmation.APPROVAL_NOT_REQUIRED: (
        "Write confirmation mode: approval_not_required. Authorized writes "
        "execute immediately without a preview or confirm_token."
    ),
}

_INSTRUCTIONS_TAIL = """ Do not bypass a \
login page or a CAPTCHA; this server never does.

Fields without a value are left out of results. Every hit and ad has a url: \
whenever you name an ad to the user, give its link.
"""


def build_instructions(mode: str) -> str:
    """Server instructions reflecting the active write confirmation mode."""
    return _INSTRUCTIONS_HEAD + _INSTRUCTIONS_MODE[mode] + _INSTRUCTIONS_TAIL


INSTRUCTIONS = build_instructions(confirmation.APPROVAL_REQUIRED)

# The tool list only changes with a new release, so clients on the 2026-07-28
# protocol may keep it for a day instead of asking again on every connect.
mcp = MCPServer("kleinanzeigen-mcp", instructions=INSTRUCTIONS,
                cache_hints={"tools/list": CacheHint(ttl_ms=24 * 60 * 60 * 1000, scope="public")})

# Base descriptions and schemas for write tools, updated whenever the
# confirmation mode is configured.
_WRITE_TOOL_BASES: dict[str, tuple[str, dict]] = {}


logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s: %(message)s')


def _prune(value):
    """Drop the null fields from every dict in `value`; lists keep their items."""
    if isinstance(value, dict):
        return {k: _prune(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_prune(v) for v in value]
    return value


# Discovery tools only read. Seller writes are marked separately and, on top of
# that hint, refuse to call the mutating endpoint without a confirm_token from
# an earlier preview of the same call (see kleinanzeigen/confirmation.py).
ONLINE = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
LOCAL = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
UPDATE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True)
DELETE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)
STATE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True)


def _slim_schema(node):
    """Cut what pydantic adds to every parameter but no model needs: a
    ``title`` that repeats the name, and for an optional parameter the
    ``"default": null`` and the ``null`` branch of its ``anyOf`` (leaving it out
    is how it is omitted). Validation still runs on the full Python signature,
    so this only shortens what the model reads on every turn."""
    if not isinstance(node, dict):
        return node
    node.pop("title", None)
    if "default" in node and node["default"] is None:
        del node["default"]
        branches = [b for b in node.get("anyOf", []) if b != {"type": "null"}]
        if branches:
            del node["anyOf"]
            if len(branches) == 1:
                node.update(branches[0])
            else:
                node["anyOf"] = branches
    for key in ("properties", "$defs"):
        for child in node.get(key, {}).values():
            _slim_schema(child)
    for key in ("items", "additionalProperties"):
        _slim_schema(node.get(key))
    for branch in node.get("anyOf", []):
        _slim_schema(branch)
    return node


def _format_write_description(name: str, base_doc: str, mode: str) -> str:
    """Insert the active confirmation mode explanation into a write tool's
    docstring while preserving dedented formatting."""
    if mode == confirmation.APPROVAL_REQUIRED:
        prefix = "Preview shows old and new values. " if name == "update_listing" else ""
        note = (
            f"{prefix}Mode: approval_required. Omit ``confirm_token`` to preview; "
            "pass it with the same args after explicit user approval."
        )
    else:
        note = (
            "Mode: approval_not_required. Executes immediately without a preview "
            "or confirmation token."
        )
    marker = "\n\nArgs:"
    if marker in base_doc:
        head, tail = base_doc.split(marker, 1)
        return inspect.cleandoc(f"{head}\n{note}{marker}{tail}")
    return inspect.cleandoc(f"{base_doc}\n{note}")


def _format_write_parameters(base_params: dict, mode: str) -> dict:
    """Expose ``confirm_token`` only when the active mode uses preview tokens."""
    params = copy.deepcopy(base_params)
    if mode == confirmation.APPROVAL_NOT_REQUIRED:
        props = params.get("properties")
        if isinstance(props, dict):
            props.pop("confirm_token", None)
        if isinstance(params.get("required"), list):
            params["required"] = [item for item in params["required"] if item != "confirm_token"]
    return params


def _register(fn, annotations: ToolAnnotations):
    """Register `fn` (its docstring dedented, since only Python 3.13+ does that
    itself) and slim its parameter schema."""
    base_doc = inspect.cleandoc(fn.__doc__ or "")
    mcp.tool(description=base_doc, annotations=annotations,
             structured_output=False)(fn)
    tool = mcp._tool_manager.get_tool(fn.__name__)
    tool.parameters = _slim_schema(tool.parameters)
    if annotations.read_only_hint is False:
        _WRITE_TOOL_BASES[fn.__name__] = (base_doc, copy.deepcopy(tool.parameters))
    return fn


def _sync_mode(active: str) -> str:
    """Refresh server instructions and write tool descriptions/schemas to match
    ``active`` without re-parsing configuration."""
    global INSTRUCTIONS
    INSTRUCTIONS = build_instructions(active)
    mcp._lowlevel_server.instructions = INSTRUCTIONS
    for name, (base_doc, base_params) in _WRITE_TOOL_BASES.items():
        tool = mcp._tool_manager.get_tool(name)
        tool.description = _format_write_description(name, base_doc, active)
        tool.parameters = _format_write_parameters(base_params, active)
    return active


def configure_confirmation_mode(mode: Optional[str] = None, *, source: str = confirmation.MODE_ENV) -> str:
    """Configure the active write confirmation mode and refresh server
    instructions and write tool descriptions/schemas to match."""
    return _sync_mode(confirmation.set_mode(mode, source=source))


def _tool(fn=None, *, annotations: ToolAnnotations = ONLINE):
    """Register `fn` as a tool whose result goes out as compact JSON with its
    null fields left out. Left to the SDK, a dict is pretty-printed with a
    two-space indent and a list becomes one text block per item.
    structured_output stays off: it would send every result a second time as
    structuredContent and add an output schema to the tool listing."""
    if fn is None:
        return functools.partial(_tool, annotations=annotations)

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        result = await fn(*args, **kwargs)
        return json.dumps(_prune(result), ensure_ascii=False, separators=(",", ":"))
    return _register(wrapper, annotations)


def _content_tool(fn):
    """Register `fn` as is, for a tool that returns content blocks rather than a
    dict."""
    return _register(fn, ONLINE)


def _rows(rows: int, offset: int = 0) -> int:
    """Validate a page size rather than quietly clamping 0 up to 1, and the
    offset that goes with it."""
    rows = int(rows)
    if rows < 1:
        raise ToolError(f"rows must be at least 1 (got {rows}).")
    if offset < 0:
        raise ToolError(f"offset must not be negative (got {offset}).")
    return min(rows, MAX_ROWS)


def _limit(limit: int, most: int) -> int:
    """`limit` clamped to 1..most, so a list tool cannot flood the context."""
    if limit < 1:
        raise ToolError(f"limit must be at least 1 (got {limit}).")
    return min(limit, most)


def _check_range(name: str, low, high) -> None:
    """Reject an inverted range instead of letting Kleinanzeigen drop the filter
    and quietly answer with everything."""
    if low is not None and high is not None and low > high:
        raise ToolError(
            f"min_{name} ({low}) is above max_{name} ({high}) -- an inverted range is "
            f"ignored by Kleinanzeigen and would silently return unfiltered results. Swap them."
        )


def _pagination(total, position: int, returned: int, exhausted: bool) -> dict:
    """Where the caller stands in the result set, so paging can be stopped on a
    signal instead of on a repeated page. ``position`` is the index of the
    first ad not looked at yet (which post-filtering can push past what was
    returned), so the next call resumes exactly there, even mid-page."""
    total = int(total) if str(total or "").isdigit() else None
    more = position < total if total is not None else not exhausted
    return {
        "total": total,
        "rows_returned": returned,
        "next_offset": position if more else None,
        "has_more": more,
    }


_CONTENT_TYPE_FORMAT = {
    "image/webp": "webp",
    "image/jpeg": "jpeg",
    "image/jpg": "jpeg",
    "image/png": "png",
    "image/gif": "gif",
}


@_tool
@api.tool_errors("search")
async def search_kleinanzeigen(
    query: Optional[str] = None,
    *,
    category: Optional[Union[int, str]] = None,
    attributes: Optional[dict[str, Union[str, list[str]]]] = None,
    location_id: Optional[int] = None,
    zip_code: Optional[str] = None,
    distance_km: Optional[int] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    price_currency: str = "EUR",
    ad_type: Optional[api.AdType] = None,
    poster_type: Optional[api.PosterType] = None,
    sort: api.Sort = "RECOMMENDED",
    title_only: bool = False,
    require: Optional[list[str]] = None,
    exclude: Optional[list[str]] = None,
    rows: int = 5,
    offset: int = 0,
    picture_required: bool = False,
    buy_now_only: bool = False,
    shippable: bool = False,
    include_top_ads: bool = False,
) -> dict:
    """Search Kleinanzeigen listings. Needs a ``query``, a
    ``category`` or both.

    Kleinanzeigen matches descriptions and relaxes long queries, dragging in
    older generations, other variants and accessories. Scope to a category (and
    ``attributes``) when you can; for exact models or price comps, put only the
    model in ``query`` with ``title_only=True`` and ``ad_type="OFFERED"``, put
    required specs in ``require``, and drop sibling variants in ``exclude``.

    Client-side filters (page up to 250 ads, reported in ``scanned``):
    - ``title_only``: every query word must be in the title (``47mm``/``47 mm``
      match either way).
    - ``require``: every term must be in title or description; ``a|b`` matches
      either spelling (e.g. ``"sapphire|saphir"``), and number+unit matches
      fused or split (``"128gb"``/``"128 GB"``).
    - ``exclude``: drop titles carrying any term, e.g. ``["pro", "max"]``.
      Alphabetic words (3+ chars) also hit German compound tails ("kabel" in
      "Ladekabel"), never prefixes ("pro" spares "Prozessor"). Avoid ordinary
      nouns like "akku" or "display".

    A missing ``price_amount`` is normal: ``price_type`` then says "FREE" (zu
    verschenken) or "PLEASE_CONTACT" (VB); with a price, PLEASE_CONTACT means
    negotiable.

    Args:
        query: Search words.
        category: Category id or name; includes its subcategories.
        attributes: Category filters, e.g. ``{"pc_zubehoer_software.art":
            "grafikkarten"}``; a ``multi_select`` one also takes a list. Keys
            and values come from ``get_category_filters``.
        location_id: From ``search_locations``.
        zip_code: A German postcode, instead of ``location_id``.
        distance_km: Radius around the location or postcode.
        min_price / max_price: Price bounds.
        ad_type: "OFFERED" (Ich biete) or "WANTED" (Ich suche).
        poster_type: "PRIVATE" or "COMMERCIAL".
        sort: Default "RECOMMENDED"; "DISTANCE_ASCENDING" needs a location.
        picture_required / buy_now_only / shippable: Only ads with photos /
            "Direkt kaufen" / shipping.
        include_top_ads: Also return paid "TOP" placements (``is_top_ad``).
            They are pinned above any sort order and mostly repair shops and
            buyers, so they are left out by default.
    """
    if not query and category is None:
        raise ToolError("Provide 'query' and/or 'category'.")
    _check_range("price", min_price, max_price)
    rows = _rows(rows, offset)

    wanted = matching.query_forms(query) if (title_only and query) else []
    required = [f for t in (require or []) if (f := matching.term_forms(t))]
    excluded = [f for t in (exclude or []) if (f := matching.term_forms(t))]
    post_filtered = bool(wanted or required or excluded)

    params: list[tuple[str, str]] = [
        ("sortType", sort),
        ("pictureRequired", str(picture_required).lower()),
        ("buyNowOnly", str(buy_now_only).lower()),
        ("shippable", str(shippable).lower()),
        ("includeTopAds", str(include_top_ads).lower()),
        ("limitTotalResultCount", "true"),
    ]
    if query:
        params.append(("q", query))
    if category is not None:
        params.append(("categoryId", str(categories.resolve(category))))
    if location_id is not None:
        params.append(("locationId", str(location_id)))
    if zip_code is not None:
        params.append(("zipcode", zip_code))
    if distance_km is not None:
        params.append(("distance", str(distance_km)))
        params.append(("distanceUnit", "KM"))
    if min_price is not None:
        params.append(("minPrice", str(min_price)))
    if max_price is not None:
        params.append(("maxPrice", str(max_price)))
    if min_price is not None or max_price is not None:
        params.append(("priceCurrency", price_currency))
    if ad_type is not None:
        params.append(("adType", ad_type))
    if poster_type is not None:
        params.append(("posterType", poster_type))
    for key, value in (attributes or {}).items():
        joined = ",".join(value) if isinstance(value, list) else value
        params.append((f"attr[{key}]", joined))

    def keep(hit: dict) -> bool:
        tokens = matching.tokens(hit["title"])
        if wanted and not all(any(form <= tokens for form in forms) for forms in wanted):
            return False
        if any(matching.has_term(tokens, forms) for forms in excluded):
            return False
        if required:
            # a spec is written wherever the seller felt like it, so look at the
            # whole ad rather than demanding it in the title
            text = tokens | matching.tokens(hit["description"])
            if not all(matching.has_term(text, forms) for forms in required):
                return False
        return True

    # Kleinanzeigen pages by page index and size, while a caller resumes at an
    # ad offset. A client-side filter has to page deeper than asked and can stop
    # mid-page, so it pulls full pages and skips into the first one; a plain
    # search on a page boundary asks for exactly ``rows``.
    page_size = rows if not post_filtered and offset % rows == 0 else MAX_ROWS
    cursor, skip = divmod(offset, page_size)
    results: list = []
    position, total, exhausted = offset, None, False
    while True:
        page_params = params + [("page", str(cursor)), ("size", str(page_size))]
        payload = api.collection(await api.get("ads.json", params=page_params), "ads")
        page_ads = payload.get("ad", [])
        ads = page_ads[skip:]
        skip = 0
        total = (payload.get("paging") or {}).get("numFound", total)
        if not ads:
            exhausted = True
            break
        for ad in ads:
            position += 1
            hit = summaries.summarize_ad_hit(ad)
            if keep(hit):
                results.append(hit)
                if len(results) >= rows:
                    break
        if len(results) >= rows or (post_filtered and position - offset >= FILTER_MAX_SCAN):
            break
        if len(page_ads) < page_size:
            # likely the last page; has_more still goes by total, since a page
            # can come back short with paid placements filtered out
            break
        cursor += 1

    result = {**_pagination(total, position, len(results), exhausted), "results": results}
    if post_filtered:
        result["scanned"] = position - offset
    return result


MAX_DETAILS = 10


async def _details(ad_ids: list[int]) -> dict:
    """Several ads at once, fetched side by side. One that fails (deleted,
    blocked) is listed under ``failed`` rather than failing the rest."""
    fetch = api.tool_errors("ad")(lambda ad_id: api.get(f"ads/{ad_id}.json"))

    async def one(ad_id):
        try:
            return summaries.summarize_ad_detail(api.collection(await fetch(ad_id), "ad")), None
        except ToolError as exc:
            return None, {"id": str(ad_id), "error": str(exc)}

    done = await asyncio.gather(*(one(i) for i in ad_ids))
    ads = [ad for ad, _ in done if ad]
    failed = [err for _, err in done if err]
    return {"count": len(ads), "ads": ads, "failed": failed or None}


@_tool
@api.tool_errors("ad")
async def get_ad_detail(ad_id: Optional[int] = None, ids: Optional[list[int]] = None) -> dict:
    """One ad in full: the complete description, attributes by their
    label ("Zustand", "Versand", ...), category, location, shipping options,
    seller and ``image_count``. To compare several, pass up to 10 ``ids``
    instead; they come back as ``{count, ads, failed}``.

    Args:
        ad_id: The ad id from a search.
        ids: Several ad ids, instead of ``ad_id``.
    """
    if (ad_id is None) == (not ids):
        raise ToolError("Pass either 'ad_id' or 'ids'.")
    if ids:
        if len(ids) > MAX_DETAILS:
            raise ToolError(f"At most {MAX_DETAILS} ids per call (got {len(ids)}).")
        return await _details(list(dict.fromkeys(ids)))
    data = await api.get(f"ads/{ad_id}.json")
    return summaries.summarize_ad_detail(api.collection(data, "ad"))


@_content_tool
@api.tool_errors("ad")
async def get_ad_images(ad_id: int, max_images: int = 4,
                        detail: Literal["low", "high"] = "low") -> list:
    """The ad's photos as images you can look at, up to
    ``max_images`` (at most 10). Use them whenever the answer depends on what
    the item looks like: condition, damage, completeness, or details only a
    picture shows, such as a label or a screen.

    Args:
        ad_id: The ad id from a search.
        max_images: How many photos to fetch. Default 4.
        detail: "low" (300x400, enough for condition and completeness) or
            "high" (720x960, about six times the tokens) to read small print
            such as a label, serial number or screen.
    """
    max_images = max(1, min(int(max_images), 10))
    data = await api.get(f"ads/{ad_id}.json")

    ad = api.collection(data, "ad")
    size = "extraLarge" if detail == "high" else "large"
    urls = summaries.image_urls(ad.get("pictures"), size)[:max_images]
    if not urls:
        return [f"No images found for ad {ad_id}."]

    async def fetch(url: str):
        try:
            response = await api.client.get(url, headers={"user-agent": api.KA_CLIENT})
            response.raise_for_status()
            ctype = response.headers.get("content-type", "").split(";")[0].strip().lower()
            return Image(data=response.content, format=_CONTENT_TYPE_FORMAT.get(ctype, "jpeg"))
        except Exception as exc:  # a single broken image shouldn't fail the tool
            logger.warning("image download failed (%s): %s", url, exc)
            return None

    fetched = await asyncio.gather(*(fetch(u) for u in urls))
    pictures = [img for img in fetched if img is not None]
    title = html.unescape(api.unwrap(ad.get("title")) or "") or f"ad {ad_id}"
    return [f'{len(pictures)} image(s) for "{title}" (ad {ad_id}):', *pictures]


@_tool
@api.tool_errors("seller")
async def get_seller_info(seller_id: int) -> dict:
    """Who sells an ad: name, private or commercial, member
    since, ads run, followers, reply speed and reputation score. For a trust
    check the ad itself does not answer.

    The profile half is guarded by IP-range anti-fraud and can fail from VPN or
    datacenter addresses; ``partial`` then says so and the reputation still
    comes back.

    Args:
        seller_id: ``seller_id`` from a search hit or ad detail.
    """
    # two independent services -- report whichever half answers instead of
    # losing a usable trust check to the other one's failure
    async def half(coro, name):
        try:
            return await coro, None
        except httpx.HTTPStatusError as exc:
            return {}, f"{name}: {api.upstream_message(exc.response.status_code, name, exc.response.text)}"
        except httpx.HTTPError as exc:
            return {}, f"{name}: could not reach Kleinanzeigen ({type(exc).__name__})"

    profile, profile_error = await half(
        api.get(f"users/public/{seller_id}/profile.json"), "profile")
    reputation, reputation_error = await half(
        api.get_gateway(f"user-reputation-service/public/users/{seller_id}/reputation-summary"),
        "reputation")
    if profile_error and reputation_error:
        raise ToolError(f"{profile_error}; {reputation_error}")
    counters = profile.get("counters") or {}
    result = {
        "id": profile.get("id") or seller_id,
        "name": profile.get("contactName"),
        "account_type": profile.get("posterType"),
        "member_since": profile.get("userSince"),
        "reply_speed": (profile.get("replyIndicators") or {}).get("replySpeed"),
        "active_ads": counters.get("onlineAds"),
        "total_ads": counters.get("historicalAds"),
        "followers": counters.get("followers"),
        "average_rating": (profile.get("userRatings") or {}).get("averageRating"),
        "reputation_score": (reputation.get("total") or {}).get("averageRating"),
        "reputation_review_count": (reputation.get("total") or {}).get("ratingReviewCount"),
    }
    partial = [e for e in (profile_error, reputation_error) if e]
    if partial:
        result["partial"] = "; ".join(partial)
    return result


@_tool
@api.tool_errors("location")
async def search_locations(query: str, limit: int = 10) -> dict:
    """Find location ids for the ``location_id`` filter of
    ``search_kleinanzeigen`` by name prefix: states, cities and districts. For
    a postcode, pass ``zip_code`` to the search instead.

    Args:
        query: Start of the name, e.g. "berl".
        limit: At most 50. Default 10.
    """
    limit = _limit(limit, 50)
    data = await api.get("locations.json", params={"depth": 1, "q": query})
    payload = api.collection(data, "locations")
    locations = payload.get("location", [])
    out = []
    for loc in locations[:limit]:
        regions = (loc.get("regions") or {}).get("region") or []
        out.append({
            "id": loc.get("id"),
            "name": api.unwrap(loc.get("localized-name")),
            "region": api.unwrap(regions[0].get("localized-name")) if regions else None,
            "radius_km": api.unwrap(loc.get("radius")),
        })
    return {"count": len(locations), "locations": out}


@_tool
@api.tool_errors("category filter")
async def get_category_filters(category: Union[int, str], key: Optional[str] = None) -> list[dict]:
    """The attribute filters of a category, for the ``attributes`` of
    ``search_kleinanzeigen``: ``[{key, label, type, multi_select, values}]``,
    where ``values`` maps each value to its label (``{"bmw": "BMW"}``) and is
    left out for free-form attributes.

    Args:
        category: Category id or name.
        key: Only this attribute (a key or a label, e.g. "autos.marke" or
            "Marke"), when the category has many with long value lists.
    """
    data = await api.get(f"ads/search-metadata/{categories.resolve(category)}.json")
    payload = api.collection(data, "ads-search-options")
    attributes = (payload.get("attributes") or {}).get("attribute", [])
    if key:
        wanted = matching.norm(key)
        picked = [a for a in attributes
                  if wanted in (matching.norm(a.get("name") or ""), matching.norm(a.get("localized-label") or ""))]
        if not picked:
            known = ", ".join(a.get("name") or "" for a in attributes) or "none"
            raise ToolError(f"No filter {key!r} in this category. It has: {known}.")
        attributes = picked
    return [
        {
            "key": attr.get("name"),
            "label": attr.get("localized-label"),
            "type": attr.get("type"),
            "multi_select": attr.get("search-multi-select") == "true",
            "values": {v.get("value"): v.get("localized-label") for v in attr.get("supported-value", [])} or None,
        }
        for attr in attributes
    ]


@_tool(annotations=LOCAL)
async def list_categories(query: Optional[str] = None, limit: int = 40) -> dict:
    """Find category ids for ``search_kleinanzeigen`` and
    ``get_category_filters``. Returns ``{count, categories: [{id, path}]}``.

    Args:
        query: Part of the category path, e.g. "pc-zubehör". Omit to list
            everything up to ``limit``.
        limit: At most 100. Default 40.
    """
    limit = _limit(limit, 100)
    flat: list = []
    categories.walk(categories.CATEGORIES, [], flat)
    q = matching.norm(query) if query else None
    rows = [{"id": node.get("id"), "path": path}
            for node, path in flat if not q or q in matching.norm(path)]
    return {"count": len(rows), "categories": rows[:limit]}


_tool(api.tool_errors("listings")(seller.get_my_listings))
# Writes get the server's whole 4xx answer, so a refused field is visible.
_tool(annotations=WRITE)(api.tool_errors("listing", full=True)(seller.create_listing))
_tool(annotations=UPDATE)(api.tool_errors("listing", full=True)(seller.update_listing))
_tool(annotations=STATE)(api.tool_errors("listing", full=True)(seller.pause_listing))
_tool(annotations=STATE)(api.tool_errors("listing", full=True)(seller.activate_listing))
_tool(annotations=DELETE)(api.tool_errors("listing", full=True)(seller.delete_listing))
_tool(annotations=WRITE)(api.tool_errors("picture", full=True)(seller.upload_images))
_tool(api.tool_errors("messages")(seller.get_messages))
_tool(annotations=WRITE)(api.tool_errors("message", full=True)(seller.send_message))

_BOOT_ENV_MODE = os.environ.get(confirmation.MODE_ENV)
_sync_mode(confirmation.get_mode())


def main(argv: Optional[list[str]] = None) -> None:
    """Serve over streamable HTTP, or over stdio with ``--stdio``. The
    ``kleinanzeigen-mcp`` command and ``python main.py`` both end up here."""
    parser = argparse.ArgumentParser(description="Kleinanzeigen MCP server")
    parser.add_argument("--stdio", action="store_true",
                        help="speak MCP over stdin/stdout instead of serving HTTP")
    parser.add_argument(
        "--confirmation-mode",
        default=None,
        help=(
            f"write confirmation mode: {confirmation.APPROVAL_REQUIRED} (default) or "
            f"{confirmation.APPROVAL_NOT_REQUIRED}; overrides {confirmation.MODE_ENV}"
        ),
    )
    args = parser.parse_args(argv)
    if args.confirmation_mode is not None:
        active_mode = configure_confirmation_mode(args.confirmation_mode, source="--confirmation-mode")
    else:
        env_mode = os.environ.get(confirmation.MODE_ENV)
        if env_mode != _BOOT_ENV_MODE:
            active_mode = configure_confirmation_mode(env_mode, source=confirmation.MODE_ENV)
        else:
            active_mode = confirmation.get_mode()
    if args.stdio:
        # stdout carries the protocol; the log already goes to stderr
        logger.info("Starting kleinanzeigen-mcp server on stdio (confirmation_mode=%s)", active_mode)
        mcp.run("stdio")
    else:
        url = f"http://{HOST}:{PORT}{MCP_PATH}"
        logger.info("Starting kleinanzeigen-mcp server on %s (confirmation_mode=%s)", url, active_mode)
        mcp.run("streamable-http", host=HOST, port=PORT, streamable_http_path=MCP_PATH)
