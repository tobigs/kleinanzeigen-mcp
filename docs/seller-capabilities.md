# Seller capabilities

Initially probed on 2026-11-27 from this repository's httpx client (`kleinanzeigen/api.py`),
using the app Basic credential the search tools already send (no password, no CAPTCHA,
no browser fingerprint). On 2026-11-29, `get_my_listings`, `upload_images`,
`create_listing` (with photos and shipping options), `update_listing` (photo-only
updates preserving shipping options), and `delete_listing` were verified live against
a signed-in account using a temporary duplicate listing that was deleted afterward.

Status codes below reflect both the initial probe and the 2026-11-29 live run.
"Partial" means the route exists, and the part we have not watched succeed with a
real account is named in the limitation column.

## Capability matrix

| Tool | Support | Auth | Evidence | Limitation |
|---|---|---|---|---|
| `get_my_listings` | supported | user token | `GET /api/users/{id}/ads.json` → 200 with a real token (2026-11-29). Returns active, pending and paused ads with status, price and pictures | The request asks for the app's `_in` field list so paused ads still carry status, price and pictures |
| `create_listing` | supported | user token | `POST /api/users/{id}/ads.json` → 201 with photo and shipping options (`HERMES_001`, `HERMES_002`, `DHL_001`), verified via read-back (`image_count: 1`, `get_my_listings`, `get_ad_images`) on 2026-11-29 | Shipping options are sent as described under [Shipping options](#shipping-options); a create whose Versand attribute is `ja` without one is refused before any token. Optional `buy_now` (`true`/`false`) sends `<payment:buy-now selected="..."/>` for "Direkt kaufen". Pictures are sent as full `<pic:link>` sets (see [Pictures](#pictures)) and verified on read-back |
| `update_listing` | supported | user token | `PUT /api/users/{id}/ads/{adId}.json` → 200 on photo-only updates (uncached `.AUTO` CDN URL and bare `/prod-ads/images/` URL), verified via read-back (`image_count: 1`, shipping options preserved) on 2026-11-29 | Read-modify-write: the tool GETs `/api/users/{id}/ads/{adId}.json`, applies your changes and PUTs the whole ad (title, description, contact name, email, phone, poster and ad type, category, location, price, every picture link and every attribute), so a full-replace PUT keeps what you did not change. The preview shows old and new values. The ad's shipping options and its buy-now flag are sent back as read (see [Shipping options](#shipping-options)); `shipping` replaces the options and `buy_now` (`true`/`false`) toggles "Direkt kaufen". An ad whose shipping options cannot be read back, or that has Versand `ja` but no shipping option, is refused until `shipping` is passed. An ad read back without a location id is refused. When `picture_urls` is updated, the tool verifies `image_count` on read-back and warns if fewer images attached than requested |
| `delete_listing` | supported | user token | `DELETE /api/users/{id}/ads/{adId}` → 204 on a temporary duplicate test ad on 2026-11-29, verified gone in `get_my_listings` | A `confirm_token` from the preview is required, and the tool reads the ad first so the preview shows its title |
| `pause_listing` | partial | user token | `PUT /api/users/{id}/ads/paused/{adId}.json` → 401 | The route exists. A real pause was not performed |
| `activate_listing` | partial | user token | `PUT /api/users/{id}/ads/active/{adId}.json` → 401 | The route exists. A real activation was not performed |
| `upload_images` | supported | app Basic credential (plus user token when signed in) | `POST /api/pictures.json` with a JPEG → 201 and a `{...}picture` document with 6 `link[]` entries (`thumbnail`, `teaser`, `large`, `extraLarge`, `XXL` as signed `AccessKeyId`/`jwt` URLs, plus `canonicalUrl` as `?rule=$_{imageId}.JPG`). Attached live to a created ad on 2026-11-29 | Works without a user token, and attaches `X-ECG-Authorization-User` when signed in (matching the Android app). Returns both `url` and the full `links` list, and caches the exact links in-process for `create_listing` / `update_listing`. Non-images are rejected locally |
| `get_messages` | partial | user token | `GET /messagebox/api/users/{id}/conversations` → 401. `GET .../conversations/{id}` → 401 | Both a missing token and a wrong token came back as an empty 401, so which header the gateway checks was not distinguishable. This tool uses GET. It does not call the PUT other clients use to open a thread, because that PUT also marks the thread loaded |
| `send_message` | partial | user token | `POST .../conversations/{id}` on the gateway → 401. `POST /api/users/{id}/conversations` → 401 | Bodies were not submitted. The first-contact body is `{"message", "adId", "contactName"}`, which is the shape published app clients send. Query flags that suppress phone-number and email warnings are not sent, so Kleinanzeigen can still refuse those messages |

Login, which the tools need and which is not itself one of the nine tools:

| Step | Support | Evidence |
|---|---|---|
| Auth0 authorize URL | supported | `GET https://login.kleinanzeigen.de/authorize` with the app's public client id → 302 to the real login page (`/u/login/identifier`). OpenID configuration → 200 |
| Token exchange | supported as a normal OAuth code exchange | `POST https://login.kleinanzeigen.de/oauth/token`. Tested against a fake server. Not exercised with a real code in this probe |
| Password login | not supported | The API challenge also allows a password (`supported-secret="password,token"`). This server never sends one |

## What a signed-in call sends

On `api.kleinanzeigen.de` the user header is:

```
X-ECG-Authorization-User: email=<email>,access=<token>
```

A live call with `email=nobody@example.com,access=invalid` changed the error
from "authentication is mandatory" to "the passed authentication does not match
the user in the URL". The same call with only `x-ebayk-userid-token: invalid`
stayed on "authentication is mandatory", so that header is not sufficient.

On the message gateway the client sends `Authorization: Bearer <token>` and the
same user header. See the matrix for why that pair is still partial.

The numeric user id has to be the account that owns the token.
`GET /api/users/{email}/profile.json` is the lookup (401 without a token, "unknown
user" for a token that does not belong to that email). `python -m kleinanzeigen.login`
does this lookup and stores the id.

## How create decides which fields are required

`GET /api/ads/metadata/{categoryId}.json` is public and is the source of the
rules. Checked live:

- Title, description, email and category are `write=required`.
- Location's own node is `write=required` (type LONG). Latitude, longitude,
  city and postcode are `write=unsupported`, so the XML sends the location id
  and not coordinates.
- Price is `write=required` on categories that have a price (225 PC accessories,
  173 phones) and is absent on 192 Verschenken. Price types published there are
  `FREE`, `PLEASE_CONTACT`, `SPECIFIED_AMOUNT`. Amount is marked optional because
  a free listing has none; this server still requires an amount for the other
  two types.
- Attributes with `write=required` must be present and, for an ENUM, one of
  `supported-value`. Optional attributes may be omitted. Anything marked
  `write=unsupported` is rejected.
- Dependent attributes (phone model under phone brand) are checked when the
  metadata response includes that parent value. The phone document returned
  models for Apple and no other brand. A model for a brand the document does
  not expand is sent and reported as `unverified_attributes` instead of being
  invented or rejected.
- The schema publishes no maximum length for title, description or message
  text. Empty values are rejected. Message text is also capped at 4000
  characters by this client, because the API did not publish a limit.

`picture_urls` have to be `https` links on `img.kleinanzeigen.de`, which is
where `upload_images` points.

## Pictures

Sending only `<pic:link rel="XXL" href="..."/>` inside `<pic:picture>` caused
Kleinanzeigen to accept `POST /ads.json` (201) and `PUT /ads/{id}.json` (200)
while silently storing `image_count: 0`. Verified live on 2026-11-29:

| Part | What the server does | Source | Confidence |
|---|---|---|---|
| Upload response | `POST /api/pictures.json` returns 6 `link[]` entries: `thumbnail`, `teaser`, `large`, `extraLarge`, `XXL` (signed `?AccessKeyId=...&jwt=...` URLs) and `canonicalUrl` (`?rule=$_{imageId}.JPG`) | Live `upload_images` on 2026-11-29; matches `mchlkan/Advanced_ML` Android capture and archived ECG v1.8 `pictures.html` docs | Verified live |
| Create/update XML | `<pic:pictures><pic:picture>…</pic:picture></pic:pictures>` must carry the full `<pic:link rel="..." href="..."/>` set. Fresh uploads are echoed verbatim from the in-process cache; uncached `img.kleinanzeigen.de` URLs (e.g., `?rule=$_59.AUTO`, `?rule=$_57.JPG`, signed `AccessKeyId`/`jwt`, or bare `/prod-ads/images/...`) are expanded to all 6 relations (`$_0`, `$_2`, `$_1`, `$_59`, `$_57`, `$_{imageId}`) | Live `create_listing` (upload → 201 → `image_count: 1` in `get_my_listings` & `get_ad_images`) and live photo-only `update_listing` (uncached `.AUTO` and bare URL → 200 → `image_count: 1`) on 2026-11-29 | Verified live |
| Read-back check | `create_listing` (when `picture_urls` is non-empty) and `update_listing` (when `picture_urls` changes) inspect the response or read back `GET /users/{id}/ads/{adId}.json`, returning `image_count` and a `warning` if fewer pictures attached than submitted | Implemented and verified against live create/update and offline tests | Verified live |

## Shipping options

A user-approved create was rejected because Kleinanzeigen wanted at least one
shipping option, and the tool had no field for it. On 2026-11-29, creating and
updating a listing with `HERMES_001`, `HERMES_002`, and `DHL_001` round-tripped
live (`201`/`200` with all three options preserved on read-back); other carrier
codes and pickup-only remain as documented below.

| Part | What the server does | Source | Confidence |
|---|---|---|---|
| Read shape | An ad carries `shipping-options.shipping-option[].id`, e.g. `DHL_001`, and `buy-now.selected` (`"true"`/`"false"`) | Live public ad JSON (`GET /api/ads/{id}.json`, see `search_api.md`), mirrored in `tests/samples.py` | Verified for public ads. Assumed the same on `GET /api/users/{id}/ads/{adId}.json` |
| Pickup vs. shipping | A category attribute `<category>.versand`, `ja` = Versand möglich, `nein` = Nur Abholung. `shipping=["PICKUP"]` sets `nein`, carrier codes set `ja` | Live posting schema for category 225 (`pc_zubehoer_software.versand`, required, ja/nein). Same reading in SecondHandler and Advanced_ML | Verified that the attribute exists and is required in 225. That `ja` needs an option is from the next row |
| `ja` needs an option | Refused locally before a token | Advanced_ML commit `aefff21f`: the app API answered 400 `shippingOptions` to `versand=ja` with an empty `<shipping:shipping-options/>`; the reported failed create | Reported twice, not reproduced here |
| Write element | `<shipping:shipping-options><shipping:shipping-option id="DHL_001"/>…</shipping:shipping-options>` after `<attr:attributes>`, namespace `xmlns:shipping="http://www.ebayclassifiedsgroup.com/schema/shipping/v1"`. Pickup sends the element empty | Advanced_ML `build_ad_xml` (built from a capture of the Android app, 201 on create) | Inferred from one third-party client |
| Carrier codes | `DHL_001` 2 kg, `DHL_002` 5 kg, `DHL_003` 10 kg, `DHL_005` 20 kg, `DHL_004` 31.5 kg, `HERMES_001` Päckchen, `HERMES_002` S, `HERMES_003` M, `HERMES_004` L | kleinanzeigen-bot `CARRIER_CODE_BY_OPTION` (the web form's codes); `DHL_001` also seen on live ads | `DHL_001` verified, the others inferred. A code of the same shape (`DHL_009`) is sent and reported as `unverified_shipping`; anything else is refused |
| Shipping price | Not sent. The price follows from the carrier code | kleinanzeigen-bot marks individual shipping costs as no longer supported | Inferred |
| Buy-now | Both `create_listing` and `update_listing` accept optional `buy_now` (`true`/`false`, "Direkt kaufen") and emit `<payment:buy-now selected="true\|false"/>` (namespace `payment/v1`). When omitted on `create_listing`, the element is not sent; when omitted on `update_listing`, the value read back from the ad is preserved | Advanced_ML and monkrel/kleinanzeigen-api both send `<payment:buy-now selected="false"/>` on create; live ads read back `buy-now.selected` | `false` inferred from two clients; `true` depends on account/category eligibility (any 4xx refusal returns the full server response) |

A category without a Versand attribute takes `shipping` as given and adds no
attribute. An ad whose read-back JSON has no `shipping-options` node at all is
sent back without the element. A node with no entries (`{}` or an empty
`shipping-option` list) is read as pickup only and sent back empty. A node
`update_listing` cannot read (not an object, unknown keys and no entries, or
any entry without an `id` string, such as `{"code": ...}` or a bare string)
makes the update refuse until `shipping` is passed explicitly, so the PUT never
sends an empty element that would clear the options.

When Kleinanzeigen answers an account write tool (create, update, pause,
activate, delete, upload, send) with a 4xx other than 401, 403, 404 or 429, the
error carries the parsed `message` texts and the server's whole answer (compact
JSON or collapsed text, up to 4000 characters), so a refused field such as
`shippingOptions` is visible to the caller. Read and search tools keep the
short form: top-level messages only, at most 300 characters, so an HTML or CDN
error page does not fill the model's context.

## Read and write

`get_my_listings` and `get_messages` are read-only and unaffected by
confirmation mode. Write confirmation for all seven mutating tools
(`create_listing`, `update_listing`, `pause_listing`, `activate_listing`,
`delete_listing`, `upload_images`, `send_message`) is configured explicitly via
`KLEINANZEIGEN_CONFIRMATION_MODE` (or `--confirmation-mode`, which overrides the
environment variable):

- `approval_required` (default, and fallback when missing or invalid): Every
  write tool called without `confirm_token` returns
  `status: "confirmation_required"`, the preview and a `confirm_token`, and does
  not call the mutating endpoint. The write runs only when the same tool is
  called again with the same arguments and that token. The token is an HMAC over
  the action and its normalized arguments, keyed by a random secret that lives
  only in this server process; it expires after 10 minutes and works once. A
  token for one action, ad, text or file set is rejected for any other, and
  `upload_images` binds the file contents, so a file changed after the preview
  is refused. The model is told to pass the token only after the user explicitly
  approved that exact preview. The token cannot prove that a person read it, so
  leave the account tools on "ask" in your client.
- `approval_not_required`: Authorized write tools execute directly without a
  preview or `confirm_token`, and `confirm_token` is removed from their exposed
  tool schemas. Authentication, `KA_UPLOAD_ROOTS`, posting-schema validation,
  shipping guards, and non-retry rules are unchanged.

Delete, pause and activate read the ad first (verifying ownership and, in
`approval_required` mode, naming it in the preview). Create, and an update of
price or attributes, read the posting schema first so an invalid attribute fails
before any token is issued or any write is sent. Restart the MCP server (or MCP
host/gateway) after changing `KLEINANZEIGEN_CONFIRMATION_MODE` or
`--confirmation-mode`.

POST and DELETE are not retried. A retry can publish a second ad, send a
second message, or store a second picture. When a create, a message or a delete
times out or gets a 5xx, the tool says it may have gone through and to check
`get_my_listings` or `get_messages` before trying again. GET and PUT retry
timeouts and HTTP 429/5xx,
with the same backoff search already uses. Every call, including those retries,
waits at least 0.4 seconds after the previous one.

Public search does not attach the user token, even when the environment has one.

## Not supported, on purpose

- Another person's ads, drafts, or messages. The user id in the URL is always
  the signed-in account, and the server rejected a token that did not match
  that id.
- Password login, CAPTCHA solving, and TLS or browser impersonation. If a
  network blocks this client, the call fails.
- A browser bot. None of the nine tools was a 404, so there is no gap here that
  a browser has to fill. If a route disappears later, the person can do that
  one action on kleinanzeigen.de themselves. An automated browser would still
  have to stop at a login challenge or a CAPTCHA, and this repository does not
  ship one.
- Renewing an ad (`/ads/extend`) and the watchlist. They were not part of the
  requested tools, and extend eligibility was not probed.
- Suppressing Kleinanzeigen's warnings when a message contains a phone number,
  an email address, or bank details.

## Operational notes

Automating a logged-in Kleinanzeigen account can conflict with their terms and
can get the account limited. Keep the volume personal. The refresh token in
`~/.kleinanzeigen-mcp/token.json` is a password; the file is mode 0600.
`KLEINANZEIGEN_ACCESS_TOKEN`, `KLEINANZEIGEN_USER_EMAIL`, `KLEINANZEIGEN_USER_ID`
and `KLEINANZEIGEN_REFRESH_TOKEN` override that file.
`KA_UPLOAD_ROOTS` limits which directories `upload_images` may read.
`KLEINANZEIGEN_CONFIRMATION_MODE` (or `--confirmation-mode`) sets the write
confirmation mode (`approval_required` by default, or `approval_not_required`);
restart the server after changing it.
