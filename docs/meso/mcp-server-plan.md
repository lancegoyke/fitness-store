# Meso — MCP server for importing templates (spike)

Research spike for #754, written 2026-12-03. No code changed. Everything below
was checked against primary sources on that date; anything that could not be
confirmed from one is marked **unverified**.

## Summary of recommendations

1. **Transport and hosting: a stateless, JSON-response Streamable HTTP endpoint
   written as an ordinary Django view under the existing gunicorn.** No new
   container, no ASGI move, no Caddy change. Hand-roll the small JSON-RPC
   surface (`initialize`, `notifications/initialized`, `ping`, `tools/list`,
   `tools/call`) and use the `mcp-types` package (pydantic wire types, 2 deps) if
   typed models help. Do not use `django-mcp-server` (last release Oct 2025, needs
   DRF). Keep the official-SDK-on-uvicorn sidecar as the fallback if v2 needs
   streaming, sampling or elicitation.
2. **Authorization server: `django-oauth-toolkit` 3.4.x**, not `allauth.idp`.
   DOT 3.4 was written for the MCP authorization-server role (RFC 8414 and 9728
   metadata, DCR, CIMD, RFC 8707 audience binding, rotating refresh tokens, a
   per-user granted-tokens view). allauth 65.22 (already installed) has an OIDC
   provider with DCR and RFC 8707, but no protected-resource metadata, no CIMD
   advertisement, no user-facing authorized-apps page, and anonymous DCR is off
   by default.
3. **claude.ai needs:** a public HTTPS URL on port 443 with a public IPv4 A
   record and no cross-host redirect; a `401` with `WWW-Authenticate: Bearer
   resource_metadata=...` to start sign-in; RFC 9728 metadata whose `resource`
   equals the URL the coach types; RFC 8414 or OIDC discovery advertising S256
   PKCE and either `registration_endpoint` (DCR) or CIMD; redirect URI
   `https://claude.ai/api/mcp/auth_callback`; a `/token` endpoint that answers
   in under 10 s and accepts form-encoded bodies; refresh-token rotation.
   Tool results up to ~150,000 characters, 240 s per call.
4. **Rollout:** gate on an allowlist at two points (before the consent screen
   issues a code, and on every MCP request), test with a named cloudflared tunnel
   plus an explicit issuer setting, and use Claude Code and MCP Inspector for
   protocol-level checks before touching claude.ai.

Decisions needed from the owner are listed at the end.

---

## 1. What claude.ai requires of a custom connector

### Transports

- Streamable HTTP is the recommended transport; the legacy HTTP+SSE transport is
  still supported but "being deprecated". A URL ending in `/sse` selects SSE.
- A JSON-only response is allowed by the MCP spec (a POSTed request may be
  answered with `application/json` instead of `text/event-stream`; GET may return
  405). Anthropic's own lazy-auth example server runs with
  `sessionIdGenerator: undefined, enableJsonResponse: true`, i.e. stateless JSON.
- Claude follows the 2025-03-26, 2025-06-18 and 2025-11-25 MCP authorization
  specs. The 2026-07-28 revision is not in Anthropic's list; whether claude.ai
  sends it is **unverified**. Serve the 2025-11-25 era.
- Not supported by Claude: resource subscriptions, sampling. Not needed for v1.

### Authentication (OAuth)

- Supported types: OAuth with DCR (RFC 7591), OAuth with Client ID Metadata
  Documents (CIMD), a static header credential, none, plus two Anthropic-gated
  types. For a custom connector, Claude identifies itself in one of three ways:
  Anthropic's hosted CIMD, DCR ("Register automatically"), or a client id the
  coach registered and types into the dialog.
- **DCR is not required**, but without DCR or CIMD the only option is each coach
  entering a pre-registered client id (secret optional). Claude picks CIMD only if
  the authorization server metadata advertises both
  `client_id_metadata_document_supported: true` and `"none"` in
  `token_endpoint_auth_methods_supported`; otherwise it falls back to DCR. Claude
  registers a new DCR client on every fresh connection, so client rows grow.
- **Fixed client id/secret: yes.** The add dialog has "Use your own OAuth client";
  the secret is optional (public client if blank). Settings cannot be edited after
  the connector is added; changing them or the URL means remove and re-add.
- **Redirect URIs to allow:** `https://claude.ai/api/mcp/auth_callback` for
  claude.ai web, Desktop, mobile and Cowork. Claude Code uses a loopback redirect
  on an ephemeral port (`http://localhost:PORT/callback`, also `127.0.0.1`), so
  match loopback with the port ignored. A Claude support article snippet seen in
  search results says the hosted callback may later change to
  `https://claude.com/api/mcp/auth_callback`; I could not open that article, so
  treat that as **unverified** and allow both hosts.
- PKCE: Claude always sends `code_challenge_method=S256`. The server should
  advertise `code_challenge_methods_supported: ["S256"]`.
- Scopes: Claude uses the `scope` in the 401 `WWW-Authenticate`, else the
  resource metadata `scopes_supported`; it appends `offline_access` only when the
  authorization server metadata lists it in `scopes_supported`.
- Discovery: Claude needs a `401` (it ignores `WWW-Authenticate` on a `200`).
  It uses only the first entry of `authorization_servers`. The metadata `resource`
  must equal the URL as the coach enters it, including path. Claude sends the
  RFC 8707 `resource` in canonical form (lowercase host, no trailing slash, no
  fragment). Discovery results are cached globally for about five minutes.
- Token refresh: Claude refreshes on a `401` and proactively up to five minutes
  before expiry. Return `invalid_grant` (not `invalid_request`) for a dead refresh
  token. Rotate refresh tokens for public clients (DCR and CIMD register Claude
  as public). `/token` must accept `application/x-www-form-urlencoded`; `/register`
  takes JSON.
- Latency: discovery, registration and token endpoints get 10 s; refresh gets
  30 s.
- Other server-side traps documented by Anthropic: the hostname must resolve to a
  public IPv4 address (IPv4-only; AAAA-only fails; any private address in the
  answer fails); a redirect of the connector URL to another host drops the
  `Authorization` header (the apex/`www` redirect in our Caddy file matters: the
  coach must use the apex URL); strict `Origin` checks can reject Anthropic's
  requests.

### Plans and surfaces

- Custom connectors by URL work on Free, Pro, Max, Ultra, Team and Enterprise.
  Free is limited to one custom connector. On Team, only Owners and Primary
  Owners add them (members then connect with their own account); on Enterprise a
  custom role with library management can too. Connectors work across claude.ai,
  Claude Desktop, Cowork and the mobile apps. The documented add steps are on the
  web connectors page; whether a connector can be *added* from the mobile app is
  **unverified**.

### Limits that affect tool design

| Item | Value | Source status |
| --- | --- | --- |
| Tool result size, claude.ai and Desktop | ~150,000 characters | verified |
| Tool call timeout, claude.ai and Desktop | 240 s | verified |
| Tool name length | 64 characters or fewer | verified (directory checklist) |
| Tool name allowed characters | not found | **unverified** |
| Tool description / input schema size caps | not found | **unverified** |
| Per-call approval | Claude may ask before calling; read-only tools can run without confirmation, destructive ones may require it, depending on user, org and conversation permission settings | verified |
| Annotations | Anthropic's directory checklist requires a `title` and `readOnlyHint: true` for read-only tools and `destructiveHint: true` for tools that modify or delete data | verified for the directory; custom connectors are not reviewed |

Tool-description rules from the directory checklist are worth following anyway:
describe what the tool does, not how Claude should behave; split reads and writes
into separate tools; return actionable errors, not a bare "Bad Request". Coaches
can set any tool to Blocked, and "Always allow" per tool, in their connector
settings.

### Egress IPs

Anthropic's outbound MCP traffic comes from fixed ranges. The authentication page
gives `160.79.104.0/21`; the IP-address reference lists `160.79.104.0/21` and
`153.61.208.0/20` as outbound (and says old `34.162.*` addresses are phased out).
The two pages disagree, so use the IP-address reference. Our Caddy has no WAF or
IP filter, so nothing needs allowlisting today; this only matters if we add rate
limiting or a CDN.

Sources:
- https://claude.com/docs/connectors/building/index.md
- https://claude.com/docs/connectors/building/authentication.md
- https://claude.com/docs/connectors/building/lazy-authentication.md
- https://claude.com/docs/connectors/building/troubleshooting.md
- https://claude.com/docs/connectors/building/review-criteria.md
- https://claude.com/docs/connectors/custom/add-unlisted.md
- https://support.claude.com/en/articles/11175166-custom-connectors
- https://platform.claude.com/docs/en/api/ip-addresses

---

## 2. What the MCP spec requires of our server

Compared revisions: **2026-07-28** (latest) and **2025-11-25**; 2025-06-18 checked
for the delta. Our server is both a resource server (the `/meso/mcp` endpoint) and,
through the library in section 4, the authorization server.

Mandatory for the resource server:

- **Protected resource metadata (RFC 9728): MUST.** Include `authorization_servers`
  (at least one). Serve at `/.well-known/oauth-protected-resource/<path>` and/or
  `/.well-known/oauth-protected-resource`, and/or point to it from the 401.
- **`WWW-Authenticate` on 401: MUST** (2025-06-18) / MUST implement either the
  header or the well-known URI (2025-11-25 and later). Do both: Claude needs the
  header. Include `resource_metadata="..."` and, per SHOULD, a `scope`.
- **Token validation: MUST.** Validate per OAuth 2.1 §5.2 and check the token was
  issued for this server (audience, RFC 8707). Invalid or expired token: 401.
  Insufficient scope: 403 with `error="insufficient_scope"`. No token passthrough.
  Token only in the `Authorization: Bearer` header, never the query string, on
  every request.
- **Streamable HTTP transport:** validate `Origin` (403 if present and invalid);
  POST-only is fine (GET may answer 405); one JSON object per request; 202 with no
  body for notifications; `MCP-Protocol-Version` header, 400 if invalid.

Mandatory for the authorization server:

- **Metadata: MUST provide RFC 8414 or OIDC Discovery** (clients MUST try both).
  Must include `code_challenge_methods_supported` (clients refuse to proceed
  without it). Serve over HTTPS.
- **PKCE: MUST** be supported (S256); clients MUST verify support via metadata.
- **Resource indicators (RFC 8707):** clients MUST send `resource` on authorization
  and token requests; servers MUST validate audience. An AS that supports the
  parameter should bind `aud`.
- **Redirect URIs:** exact match against registered values; HTTPS or localhost.
- **Refresh tokens for public clients: MUST rotate.** Short-lived access tokens
  SHOULD be issued.
- **Client registration:** CIMD SHOULD, DCR MAY. In 2025-06-18 DCR was SHOULD and
  CIMD did not exist; the latest revision calls DCR deprecated, retained for
  backward compatibility. Claude supports both, so DCR remains necessary today
  unless CIMD works end to end.
- **New in 2026-07-28:** RFC 9207 `iss` in authorization responses (SHOULD,
  advertised via `authorization_response_iss_parameter_supported`); a Refresh
  Tokens section (servers SHOULD NOT list `offline_access` in resource scopes);
  per-request `_meta` protocol fields instead of an initialize handshake (the
  "modern era"). Neither affects Claude today (see section 1).

Sources:
- https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization
- https://modelcontextprotocol.io/specification/2025-06-18/basic/authorization
- https://modelcontextprotocol.io/specification/latest/basic/authorization
- https://modelcontextprotocol.io/specification/2025-11-25/basic/transports

---

## 3. How to serve the endpoint in this deployment

Facts about the current deployment: gunicorn sync workers (`WEB_CONCURRENCY=2`,
default 30 s timeout), 512 MB container limit, WSGI only (`config/wsgi.py`, no
`asgi.py`), Caddy proxies everything to `fitness-store-web:8000` with no per-path
rules, `ATOMIC_REQUESTS` is inert (so explicit `transaction.atomic()` in
`create_template`, as #754 already says), and the `deploy` CLI owns the compose
file.

SDK facts (checked 2026-12-03): the official `mcp` package is at 2.3.0 (v1.30.0
is the last 1.x, Sep 2026). v2 is async/ASGI. Its Streamable HTTP app is a
Starlette app; the SDK docs say behind a TLS proxy run uvicorn with
`--proxy-headers --forwarded-allow-ips`, and non-localhost hosts need
`TransportSecuritySettings(allowed_hosts=..., allowed_origins=...)` or the SDK
answers 421. v2 serves both protocol eras; `stateless_http=True` is the
legacy-era no-session mode. `mcp` 2.3.0 pulls starlette, uvicorn, sse-starlette,
pydantic>=2.12, httpx2, opentelemetry-api, jsonschema, pyjwt[crypto] and
python-multipart. Server-side auth is a `TokenVerifier` plus `AuthSettings`; the SDK
generates the RFC 9728 document and the 401 challenge.

### (a) SDK ASGI app as a separate container (uvicorn), Caddy routes `/meso/mcp`

- Complexity: highest. New compose service and image command, a Caddy `handle`
  for `/meso/mcp*` and `/.well-known/oauth-*` ahead of the catch-all, health
  check, memory budget (Postgres 256M + Redis 128M + web 512M + qcluster 256M is
  already tight on a shared box), deploy-CLI changes, a second place to set
  `DJANGO_SETTINGS_MODULE`, env and secrets.
- Sync ORM: tools must run through `sync_to_async(thread_sensitive=True)` or the
  SDK's sync-handler threadpool (whether v2 runs sync tool functions in a
  threadpool is **unverified**); each thread needs `close_old_connections`.
- Auth: the SDK `TokenVerifier` calls into Django to look up the token
  (introspection function in the same codebase, or HTTP to the Django app).
- Testing: async tests (`anyio`), SDK in-memory `Client(mcp)` skips HTTP and
  therefore skips auth; HTTP-level tests need an ASGI test client. Separate from
  the existing sync pytest-django style.
- Risk to production app: low for the web container (separate process) but adds a
  new always-on process and deploy surface.

### (b) Move the whole app to ASGI

- Complexity and risk: highest. Replaces gunicorn with uvicorn/daphne for every
  page, WhiteNoise and middleware run under ASGI (sync middleware gets threadpool
  adapters), `qcluster`, the SES webhook, Stripe webhooks and sessions all change
  runtime. No benefit for three short request/response tools. Rejected.

### (c) Stateless JSON-response Django view under gunicorn

- Complexity: lowest. One `csrf_exempt` view at `meso/mcp` (no trailing slash; see
  section 5), a metadata view, and the library's OAuth urls. Roughly 150 lines
  for the protocol: parse JSON-RPC, answer `initialize` (negotiate
  2025-03-26/2025-06-18/2025-11-25, advertise `tools` only, no session id),
  `notifications/*` -> 202, `ping`, `tools/list`, `tools/call`; GET/DELETE -> 405;
  unknown method -> JSON-RPC `-32601`; tool exceptions -> `isError` results with
  readable text. Return the 401 before parsing the body (Anthropic's example does
  the same).
- Sync ORM: native. Tools run in the request thread with the existing connection
  handling and an explicit `transaction.atomic()`.
- Auth: plain function that reads the bearer token, validates it with the library
  validator (including audience), loads the user, applies the allowlist and rate
  limit; returns 401/403 with the right `WWW-Authenticate`.
- Testing: the existing pytest-django `client.post(..., content_type=...)`, fully
  sync, no event loop. Add one conformance test that drives the endpoint with the
  official SDK client against `live_server` as a dev-only dependency (whether the
  v2 client works against a non-ASGI server this way is **unverified**; confirm in
  Phase 2).
- Risk: the one real cost is owning a protocol subset. Mitigate with the SDK
  conformance test and by pinning to the 2025-11-25 era. Worker budget: with two
  sync workers, a slow tool blocks 50 percent of the site, so keep tools short and
  raise `--timeout` only if a call can exceed 30 s. (Importing a 4-week template is
  one transaction; it should run in well under a second.) If Claude may fire
  concurrent tool calls, sizing workers is **unverified**.
- Risk to the existing app: low; the only shared surface is the URLconf and two
  well-known routes at the site root.

### `django-mcp-server` (gts360)

- Latest release 0.5.7 on 2025-10-10, 14 months old; 393 stars; MIT.
- Requires `djangorestframework` (not in our dependencies) and `mcp>=1.8.0`
  (uncapped; compatibility with `mcp` 2.x is **unverified**).
- Streamable HTTP, "stateless" implemented; its README contradicts itself on
  whether the default is stateful; JSON-response mode is not mentioned; WSGI
  works but the README warns tool instances are not kept across calls.
- Auth: DRF authentication classes; the README points to DOT and notes Claude
  needs DCR. No mention of RFC 9728 metadata or the 401 `resource_metadata` header,
  which Claude requires.
- Verdict: more dependencies than the hand-rolled view, with the OAuth part left
  to us anyway. Not recommended.

### Recommendation

**(c).** It is the smallest change, runs in the same process, DB and test style as
the rest of the app, and v1 does not need streaming, sampling or elicitation.
Revisit (a) if later versions need long-running tools (the spec's tasks feature),
server-initiated requests or the 2026-07-28 modern era. The tool functions being
plain Python taking a `coach` user make that a transport swap, not a rewrite.

Sources:
- https://py.sdk.modelcontextprotocol.io/run/deploy/
- https://py.sdk.modelcontextprotocol.io/run/asgi/
- https://py.sdk.modelcontextprotocol.io/run/authorization/
- https://py.sdk.modelcontextprotocol.io/get-started/testing/
- https://py.sdk.modelcontextprotocol.io/protocol-versions/
- https://pypi.org/project/mcp/ and https://pypi.org/project/mcp-types/
- https://github.com/gts360/django-mcp-server and https://pypi.org/project/django-mcp-server/
- https://claude.com/docs/connectors/building/lazy-authentication.md
- Repo: `Dockerfile`, `docker-compose.production.yml`, `caddy/fitness-store.caddy`,
  `app/config/wsgi.py`, `docker-entrypoint.sh`

---

## 4. Django as the OAuth authorization server

Both candidates run on Django sessions, so the existing allauth login (email,
Google) is what a coach sees when the authorize page needs a login.

Installed: `django-allauth` 65.22.0 (65.23.0 is out), Django 6.0.10, oauthlib
4.0.1, pyjwt 2.15.1. DOT 3.4.2 (released today) requires `django>=4.2`,
`oauthlib>=3.3.0`, `jwcrypto>=1.5.0`, `requests`, `urllib3`, and lists Django 6.0
in its classifiers.

| Requirement | `allauth.idp.oidc` (65.22 installed) | `django-oauth-toolkit` 3.4.x |
| --- | --- | --- |
| Authorization code + PKCE | yes; S256 only, advertised | yes; `PKCE_REQUIRED` default True; metadata example shows `["plain","S256"]`, so confirm S256-only config (RFC 9700 gate exists, default legacy in 3.4) |
| Discovery | `/.well-known/openid-configuration` only (no RFC 8414 path); issuer = site root from the request | RFC 8414 (root or path-suffixed) plus OIDC |
| Protected resource metadata (RFC 9728) | not provided; we write it | provided (`OAUTH2_PROTECTED_RESOURCE_*`, `metadata_urlpatterns`) and a `resource_metadata` challenge mixin |
| DCR (RFC 7591) | since 65.18; `IDP_OIDC_DCR_ENABLED`; **initial access token required by default**, must turn off for Claude; built-in rate limit | since 3.4.0; `DCR_ENABLED`; default permission requires a session, `AllowAllDCRPermission` for open registration; docs say to rate-limit it yourself |
| CIMD | since 65.19; host allowlist from 65.23; does **not** advertise `client_id_metadata_document_supported` in 65.22 (grep of source) | since 3.4.0; `CIMD_ENABLED`, `CIMD_ALLOWED_HOSTS`, SSRF-safe fetcher, advertises the flag |
| Resource indicators (RFC 8707) | `resource` stored on tokens, `aud` set on JWT access tokens; helper `is_resources_subset`; our view must call it | default prefix-match validator (`RESOURCE_SERVER_TOKEN_RESOURCE_VALIDATOR`) |
| Consent screen | overridable template `idp/oidc/authorization_form.html`; `skip_consent` per client | overridable `oauth2_provider/authorize.html`; `REQUEST_APPROVAL_PROMPT` |
| Per-user authorized apps with revoke | none; we write the list and revocation | built-in granted-tokens views at `authorized_tokens/` (lists the user's tokens, delete view; 3.4.1 revokes the paired refresh token); per-token, not per-app, so a grouped "Connected apps" page is still ours |
| Refresh tokens and rotation | `IDP_OIDC_ROTATE_REFRESH_TOKEN` default True; `IDP_OIDC_REFRESH_TOKEN_EXPIRES_IN` (sliding with rotation) | `ROTATE_REFRESH_TOKEN` default True; `REFRESH_TOKEN_GRACE_PERIOD_SECONDS`; `REFRESH_TOKEN_EXPIRE_SECONDS` (default none, idle-based) |
| Access token lifetime | `IDP_OIDC_ACCESS_TOKEN_EXPIRES_IN` default 3600 | `ACCESS_TOKEN_EXPIRE_SECONDS` default 36000 (lower it) |
| Loopback redirects for Claude Code | `is_loopback` handles `127.0.0.1` and `::1`; `localhost` **unverified** | `ALLOW_LOCALHOST_LOOPBACK` for `localhost` |
| Maturity | provider added early 2026; DCR May 2026, CIMD Aug 2026 | OAuth2 provider since 2013; MCP role added July 2026; active (3.4.2 today) |
| New footprint | none (already installed; needs `allauth.idp.oidc` app, migrations, `[idp-oidc]` extra, an RSA key) | new dependency and tables |

Not verified for DOT (read the changelog and settings pages, not the source): the
exact discovery URL paths when mounted under a prefix, whether the metadata
document is S256-only by configuration, and whether token issuance on refresh is
wrapped in its own `transaction.atomic()` (matters because `ATOMIC_REQUESTS` is
inert here; test refresh rotation under Postgres, not SQLite).

### What we would write in either case

- The **allowlist gate** (section 5) on the authorize view and on every MCP call.
- A **consent template** that names the coach account (email), the client's
  display name, and the redirect URI host (the spec requires the host be shown).
- A **"Connected apps" page** on Meso settings that groups grants by client and
  revokes refresh and access tokens together (DOT's views are the starting point;
  allauth has none).
- **DCR abuse control**: Claude's DCR is anonymous. Restrict registrations to
  redirect URIs equal to `https://claude.ai/api/mcp/auth_callback` (and the
  claude.com variant) plus loopback, rate limit the endpoint, and prune stale
  clients with a django-q2 schedule (`cleartokens` for DOT).
- The **MCP view's 401/403 challenges** and the audience check.
- Logging and rate limiting per token (already in #754).

### Recommendation

**django-oauth-toolkit.** It already implements the MCP-specific pieces we would
otherwise build (resource metadata, CIMD advertisement, audience validation,
granted-tokens revoke) and has the longer track record for the OAuth core. The
cost is one new dependency and migration set. If we wanted zero new dependencies,
allauth.idp is viable but we would write RFC 9728 metadata, the authorized-apps
page, CIMD advertisement and DCR gating, and it is the younger codebase.

Sources:
- https://django-oauth-toolkit.readthedocs.io/en/latest/changelog.html
- https://django-oauth-toolkit.readthedocs.io/en/latest/settings.html
- https://django-oauth-toolkit.readthedocs.io/en/latest/views/dynamic_client_registration.html
- https://django-oauth-toolkit.readthedocs.io/en/latest/cimd.html
- https://django-oauth-toolkit.readthedocs.io/en/latest/oauth2_server_metadata.html
- https://django-oauth-toolkit.readthedocs.io/en/latest/protected_resource_metadata.html
- https://django-oauth-toolkit.readthedocs.io/en/latest/views/token.html
- https://pypi.org/project/django-oauth-toolkit/
- https://docs.allauth.org/en/latest/idp/ (and its OpenID Connect configuration,
  DCR and CIMD pages), https://docs.allauth.org/en/latest/release-notes/recent.html
- Installed source: `.venv/lib/python3.13/site-packages/allauth/idp/oidc/`
  (`views.py`, `urls.py`, `models.py`, `adapter.py`, `internal/resources.py`)

---

## 5. Testing and rollout mechanics

### Allowlist during rollout

Enforce at two points so removal is immediate:

1. **Before a code is issued.** Wrap the authorize endpoint with our own view
   (checks the logged-in user, then delegates to the library view). A user not on
   the list gets a plain "not enabled for your account yet" page. Do not rely on
   the consent form alone.
2. **On every MCP request**, after token validation. A revoked or removed coach
   gets 403 even with a live token.

Store the list where it can change without a deploy: a boolean on the coach
profile (or a small model) toggled in the admin, falling back to a
`MESO_MCP_ALLOWED_EMAILS` env setting for the first two accounts (test coach and
owner). Open to all coaches in Phase 5 by flipping the check to "is an active
coach". The check function lives in one place and is covered by tests for both
call sites.

### Testing against claude.ai before production

- Claude connects from Anthropic's servers, so a local dev server needs a public
  HTTPS URL. Anthropic recommends Cloudflare Tunnel or ngrok. A quick tunnel is
  `cloudflared tunnel --url http://localhost:8000`.
- Quick-tunnel limits (Cloudflare): up to 200 in-flight requests, no SSE (fine for
  JSON responses), a new random hostname each run, no uptime guarantee. Because a
  connector's URL and auth settings cannot be edited after it is added, a changing
  hostname means remove and re-add every run. Prefer a **named tunnel on a stable
  hostname** under a domain we control.
- The tunnel hostname must have a public A record (Cloudflare provides it; IPv4 only
  is a Claude requirement). Keep authentication on while the tunnel is up.
- Gotchas with OAuth issuer URLs behind a tunnel:
  - Both libraries derive the issuer from the incoming request (allauth:
    `request.build_absolute_uri("/")`; DOT: request URL plus mount path, or
    `OIDC_ISS_ENDPOINT` verbatim). Django does not set `USE_X_FORWARDED_HOST` in
    this repo, so the issuer follows the `Host` header. Whether cloudflared passes
    the public hostname as `Host` to the origin by default is **unverified**; set
    the issuer, the PRM `resource` and `authorization_servers` from one explicit
    setting (e.g. `MESO_MCP_PUBLIC_URL`) so metadata, `iss` and the 401 challenge
    always agree and are scheme `https`.
  - Add the tunnel hostname to `DJANGO_ALLOWED_HOSTS`; `local.py` settings do not
    redirect to HTTPS, which is what we want behind a tunnel.
  - The PRM `resource` must equal the URL typed into Claude exactly. Pick one form
    and use it everywhere. Claude sends the canonical resource with **no trailing
    slash**, and `/meso/mcp/` with `APPEND_SLASH` would 301 a `POST`. Route
    `meso/mcp` without a trailing slash (accept the slash form too, no redirect) and
    give coaches the slash-less URL.
  - The coach must use the apex host: a redirect to a different host (our
    `www` -> apex rule) drops `Authorization`.
  - Discovery is cached about five minutes by Claude; allow for that after changing
    metadata.
  - CSRF-exempt the MCP, token and registration endpoints; the authorize page keeps CSRF.
- Diagnostics: failures show a reference starting `ofid_` in the page URL; Anthropic
  asks for it when filing an issue. Check metadata with
  `curl -i https://HOST/.well-known/oauth-protected-resource/meso/mcp` and the
  authorization-server metadata paths.

### Protocol-level testing without claude.ai

- **Claude Code** (verified commands): `claude mcp add --transport http meso
  https://HOST/meso/mcp`, then `/mcp` in a session or `claude mcp login meso`
  (`--no-browser` prints the URL). Claude Code connects to `localhost` directly, so
  no tunnel is needed. It uses CIMD and a loopback redirect, so the authorization
  server must accept `http://localhost/callback` and `http://127.0.0.1/callback`
  with the port ignored. `--callback-port` pins the port; `--client-id` supplies a
  pre-registered client (the exact secret flag was cut off in the docs I read:
  **unverified**). `MCP_TOOL_TIMEOUT` and tool-output limits are configurable.
- **MCP Inspector** (verified commands; needs Node 22.23.4+, 24.22.1+ or 26.12.1+):
  `npx @modelcontextprotocol/inspector --cli https://HOST/meso/mcp --transport http
  --method tools/list`, `--method tools/call --tool-name create_template
  --tool-arg ...`; web UI via `npx @modelcontextprotocol/inspector --server-url URL
  --transport http`. The OAuth flow and loopback callbacks are covered on its
  Authorization page, which I did not read (**unverified**). A browser-based
  Inspector calling our server cross-origin needs CORS on the MCP and metadata
  paths; `corsheaders` is installed, restrict it to the Inspector's local origin
  in dev only.
- Order of tests: curl the 401 and metadata, Inspector CLI with a development
  bearer token (Phase 2), Inspector/Claude Code through OAuth (Phase 3), then the
  claude.ai connector (Phase 4).

Sources:
- https://claude.com/docs/connectors/building/testing.md
- https://claude.com/docs/connectors/building/troubleshooting.md
- https://claude.com/docs/connectors/building/lazy-authentication.md
- https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/trycloudflare/
- https://code.claude.com/docs/en/mcp
- https://modelcontextprotocol.io/docs/tools/inspector

---

## Decisions (2026-12-03)

Taken from the open questions this spike raised. The package versions the
recommendations rest on were re-checked against PyPI the same day
(`django-oauth-toolkit` 3.4.2, `mcp` / `mcp-types` 2.3.0, `django-mcp-server`
0.5.7 last released 2025-10-10).

1. **Hosting:** (c), a hand-rolled stateless JSON-response Django view under the
   existing gunicorn. The SDK sidecar stays the fallback.
2. **Authorization library:** django-oauth-toolkit 3.4.x.
3. **Client registration:** anonymous DCR restricted to Claude's callback URLs and
   loopback redirects, rate limited and pruned. No paste-a-client-id step for
   coaches. **CIMD is deferred (amended after review):** with it on, an
   anonymous `/token/` or `/authorize/` request naming a URL `client_id` on an
   allowed host makes the server fetch that URL and persist an Application row,
   with no rate limit. DCR is enough for claude.ai and Claude Code, so
   `CIMD_ENABLED` stays off and the metadata no longer advertises
   `client_id_metadata_document_supported`. Revisit with a rate limit before
   any directory listing.
4. **Token lifetimes:** access token 1 hour; refresh token 90 days idle, rotating.
5. **`create_template` annotation:** `destructiveHint: false`. The tool only
   creates and rejects duplicate titles. Revisit before any directory listing.
6. **Callback hosts:** allow both `claude.ai` and `claude.com` from day one.
7. **Worker budget:** keep `WEB_CONCURRENCY=2`; revisit with real traffic.
8. **Allowlist storage:** decided in Phase 3 with the OAuth work (an
   admin-editable allowlist is preferred over an env list).

## Open questions for the owner

1. **Public hostname for testing.** Which domain and named tunnel for claude.ai
   tests, and which Claude plan and account will add the connector (Free allows one
   custom connector; Team needs an Owner)? Needed at Phase 4.
2. **Directory listing.** Out of scope for v1, but it changes auth choices (CIMD or
   Anthropic-held credentials preferred over DCR for high traffic). Decide before
   Phase 5.

### Items marked unverified in this document

- Claude sending the 2026-07-28 protocol revision.
- Whether the hosted OAuth callback changes to `claude.com`.
- Whether connectors can be added from the mobile apps.
- Tool name character rules; description and schema size caps.
- Whether SDK v2 runs sync tool functions in a threadpool; whether the v2 SDK client
  can test a non-ASGI server.
- `django-mcp-server` compatibility with `mcp` 2.x.
- DOT: path layout under a prefixed mount, S256-only configuration, atomicity of
  refresh rotation.
- allauth: `localhost` loopback redirect handling.
- Whether cloudflared forwards the public `Host` header to the origin.
- Claude Code's client-secret flag name; MCP Inspector's OAuth guide.
- Behaviour of concurrent tool calls from Claude against sync workers.

---

## Connector (MCP) settings

Added with the OAuth authorization server (#754). Code:
`app/store_project/meso/connector/oauth/`; tests:
`meso/tests/test_connector_oauth.py`.

| Setting (env var) | Default | Meaning |
| --- | --- | --- |
| `MESO_MCP_ENABLED` | `false` | Master switch. Off: every URL below answers 404 and `authenticate_request` returns `None`. Nothing else on the site changes. |
| `MESO_MCP_ALLOWED_EMAILS` | empty (nobody) | Comma-separated account emails allowed to connect; `*` = everyone. Case-insensitive. Checked before the consent screen and again on every resource request. |
| `MESO_MCP_PUBLIC_URL` | `DOMAIN_URL` without trailing slash | Public https origin. The issuer, both metadata documents, the `WWW-Authenticate` challenge and the resource identifier (`<origin>/meso/mcp`) all come from it, never from the request. Set it explicitly behind a tunnel. |
| `MESO_MCP_DCR_PER_IP_PER_HOUR` | `30` | Anonymous client registrations per client IP per rolling hour (429 after). |
| `MESO_MCP_REFUSALS_LOGGED_PER_MINUTE` | `60` | Refused token requests, revoke requests and bearer tokens, each per client address per minute, before a warning is logged. Never blocks: Claude's servers share addresses between coaches. |
| `MESO_MCP_CALLS_PER_MINUTE` | `60` | `tools/call` per user per minute on the MCP endpoint (rate limited past it). |

The library's models are not in the Django admin (unregistered in
`MesoConfig.ready`). CIMD is off (see decision 3).

Fixed in `OAUTH2_PROVIDER` (`config/settings/base.py`): scope `meso:templates`;
S256-only PKCE (`COMPLIANT_BCP_RFC9700_PKCE_METHOD`); implicit and password
grants off; tokens stored hashed (`COMPLIANT_BCP_RFC9700_TOKEN_STORAGE`);
access token 3600 s; refresh token rotating, idle expiry 90 days, no grace
period; public clients only.

### URL map

All routes are mounted at the site root by `config/urls.py` (before the
`meso/` include) and answer 404 while the flag is off.

| URL | View | CSRF |
| --- | --- | --- |
| `/.well-known/oauth-authorization-server` | RFC 8414 metadata (library) | n/a (GET) |
| `/.well-known/oauth-protected-resource` and `/.well-known/oauth-protected-resource/meso/mcp` | RFC 9728 metadata (ours, subclass) | n/a (GET) |
| `/meso/oauth/authorize/` | consent screen, allowlist gate (ours, subclass) | enforced |
| `/meso/oauth/token/` | library | exempt |
| `/meso/oauth/revoke_token/` | library (RFC 7009) | exempt |
| `/meso/oauth/register/` | DCR, restricted + rate limited (ours, subclass) | exempt |
| `/meso/oauth/register/<client_id>/` | always 404; the URL name stays mounted only because the library reverses it into `registration_client_uri` | exempt |
| `/meso/settings/connected-apps/` | Connected apps (ours) | n/a (GET) |
| `/meso/settings/connected-apps/<client_id>/revoke/` | Revoke one app (POST) | enforced |
| `/meso/mcp` and `/meso/mcp/` | the MCP endpoint (see "Endpoint" below) | exempt |

Not mounted: introspection, device flow, the library's application and
authorized-token management pages, OIDC discovery.

Resource-server hook for the endpoint:
`store_project.meso.connector.oauth.resource.authenticate_request(request)`
returns the `User` or `None`; `unauthorized_response(request)` is the 401 with
`WWW-Authenticate: Bearer resource_metadata="<PRM url>", scope="meso:templates"`
(plus `error="invalid_token"` when a bad token was presented).

Housekeeping: `manage.py meso_prune_oauth [--dry-run] [--force]` (a no-op while
`MESO_MCP_ENABLED` is off unless `--force`; the scheduled task likewise), scheduled daily by
migration `meso/0068_register_oauth_prune_schedule` (django-q2 `Schedule` row,
no schema change). It deletes only DCR clients older than 24 hours that have no
`ConnectorAuthorisation` row (revoked or not) and no grant or token; selection and delete run in
one transaction with the candidate rows locked. `meso.ConnectorAuthorisation`
(migration `0069_connector_authorisation`, unique per application and user) is
written in the same transaction as an approved consent (the Application row is
locked first) and is the source of truth for whether a connection is live: it has
`valid_from` and a nullable `revoked_at`. Revoke sets `revoked_at` (the row
stays) and deletes grants, refresh and access tokens. A token is honoured only
if its row is unrevoked and the token was created at or after `valid_from`;
`ConnectorValidator.save_bearer_token` re-checks that under a row lock for both
grant types (and the refresh token for refreshes), so a revoke that lands
mid-exchange stores nothing. Approving again after a revoke moves `valid_from`
to now, so stragglers from the old connection stay dead.

### Items from the "unverified" list, resolved against the installed source (DOT 3.4.2)

- **Path layout under a prefixed mount:** the library's metadata views derive
  URLs from `OIDC_ISS_ENDPOINT` when set (scheme and host only), and RFC 8414
  and 9728 documents are served by us at the root regardless of where the
  endpoints sit. Endpoints are under `/meso/oauth/`.
- **S256-only configuration:** `COMPLIANT_BCP_RFC9700_PKCE_METHOD = True`
  removes `plain` from the metadata and refuses it, but only when the code is
  issued (after the consent click); our authorize view also refuses non-S256
  before the consent screen opens.
- **Atomicity of refresh rotation:** `OAuth2Validator.save_bearer_token` wraps
  the whole rotation in its own `transaction.atomic()` and locks the old refresh
  token with `select_for_update`. Not exercised under Postgres here (tests run on
  SQLite), so lock behaviour under concurrency is unverified.
- **`localhost` loopback:** DOT treats `localhost` as loopback (any port) only
  with `ALLOW_LOCALHOST_LOOPBACK = True`, which we set; `127.0.0.1` and `::1`
  always work.
- **Cloudflared `Host` header, Claude's callback host change, 2026-07-28
  revision, mobile add flow, Inspector OAuth guide:** not resolvable from code;
  still unverified.

### Known limits

- "Last used" is the newest access token issued for the app (each refresh
  mints one). The library does not stamp tokens when presented.
- "First authorised" comes from `ConnectorAuthorisation`, so it does not move
  when tokens are pruned.
- The per-IP registration limit is per egress address; Anthropic's connector
  traffic comes from shared ranges, so all Claude users share one budget.


---

## Endpoint

Code: `app/store_project/meso/connector/server.py` (view and protocol),
`tool_specs.py` (tool titles, descriptions, JSON Schemas), `tools.py` and
`validation.py` (the tool functions). Tests:
`meso/tests/test_connector_server.py`. Routes in `config/urls.py`:
`/meso/mcp` (the resource URL) and `/meso/mcp/`, the same view, no redirect in
either direction. Both answer 404 for every method while `MESO_MCP_ENABLED` is
off, before CSRF. The view is CSRF-exempt and never looks at a session cookie.

### Supported

- Transport: Streamable HTTP, stateless, `application/json` responses only. No
  `Mcp-Session-Id`, no SSE stream. GET, DELETE and every other non-POST method
  answer 405 with `Allow: POST`.
- Methods: `initialize`, `ping`, `tools/list`, `tools/call`. Any notification
  (`notifications/initialized`, `notifications/cancelled`, ...) and any client
  response answer 202 with an empty body. Anything else is -32601.
- Revisions: 2025-03-26, 2025-06-18, 2025-11-25. Capabilities advertised:
  `tools` only, without `listChanged`.
- Order of checks: flag (404), bearer auth (`authenticate_request`; `None`
  returns `unauthorized_response` unchanged, `initialize` included), method
  (405), `Accept` (406), body size (413), JSON parse (-32700), message shape
  (-32600), `MCP-Protocol-Version` (400), dispatch. Auth runs before the body is
  read.
- Errors: -32700 parse (also invalid UTF-8 and `RecursionError` from deeply
  nested JSON), -32600 invalid request (HTTP 400), -32601 unknown method,
  -32602 invalid params (unknown tool, non-object `arguments`, missing `name`,
  `params` not an object), -32029 rate limited. Parse and shape errors are HTTP
  400 with `id` null; -32601, -32602 and -32029 are HTTP 200 with a JSON-RPC
  error.
- Tool problems are not protocol errors: a `ConnectorError` becomes a result
  with `isError: true` whose text has the code, the message and every located
  item in `errors`, so the model can fix its input and retry. Missing or unknown
  tool arguments and a non-boolean `dry_run` are handled the same way (code
  `invalid_input`). An unexpected exception is logged with `logger.exception`
  and returned as an `isError` result with a generic message.
- Results: one `content` text block, no `structuredContent` and no
  `outputSchema` (the text is what a model reads; sending both doubled every
  response). `designer_path` is replaced by an absolute `designer_url` built
  from `MESO_MCP_PUBLIC_URL`. The `get_template` text is the JSON itself. One
  cap applies to every tool's text, `MAX_RESULT_CHARS` (100,000); a longer
  result becomes an `isError` result saying it was too large.
- `create_template` returns a compact, bounded summary: goal line when set, one
  line per exercise with `[tempo .., rest .., note]` markers, each cell preview
  the first 60 characters (sub-lines joined), at most 400 lines ending in
  `... and N more rows`. `list_templates` shows the 100 most recently modified
  and says "showing 100 of N" when there are more.
- `get_template` takes an extra optional `block` (1-based) at this layer. If the
  serialised result is over 100,000 characters (`MAX_RESULT_CHARS`; Claude takes
  about 150,000) the call returns `isError` telling the model to request one
  block at a time. A single block that is itself too large is also an error.
- Rate limit: `MESO_MCP_CALLS_PER_MINUTE` (default 60) `tools/call` per user,
  fixed one-minute window counted in the cache; any cache error fails closed.
- Logging: one `logger.info` line per `tools/call` on the `meso.connector`
  logger: user id, tool, outcome (`ok` or the error code), template id when
  there is one, duration in ms. No program content, arguments or tokens. The
  site had no handler for INFO from unconfigured loggers (root has none), so
  `LOGGING` in `settings/base.py` now sends `meso.connector` at INFO to a
  console handler; `production.py` keeps that entry next to its `django` one.
- Body cap: 1 MiB, 413 above it.

### Decisions where the spec left a choice

- **Version negotiation.** An `initialize` naming a supported revision gets that
  revision back; anything else gets 2025-11-25, the newest we serve (the spec:
  answer with another version the server supports, preferably the latest).
  Transports, "Protocol Version Header": if `MCP-Protocol-Version` is present
  and unsupported the server MUST answer 400, so it does; if absent the server
  SHOULD assume 2025-03-26, so it does. The
  header is not checked on `initialize`, where the client has no version yet.
- **Accept.** The client MUST send both `application/json` and
  `text/event-stream`, but we only produce JSON. We answer 406 only when the
  header is present and allows none of `application/json`, `application/*`,
  `*/*`. A missing header is accepted. Being stricter would only reject clients
  that work.
- **Origin.** The transport section says servers MUST validate `Origin` to stop
  DNS rebinding. That attack lets a web page talk to a local server that trusts
  the browser's network position. This server is remote and every request needs
  a bearer token in the `Authorization` header, which a web page can neither
  obtain nor be made to attach, so there is no ambient authority to borrow.
  Section 1 also records that strict `Origin` checks have rejected Anthropic's
  own requests. So `Origin` is not checked; the token is the protection. Revisit
  if the endpoint ever accepts cookies.
- **Batches.** 2025-03-26 requires servers to accept JSON-RPC batch arrays;
  2025-06-18 removed them and 2025-11-25 kept them removed. When the effective
  revision (the header, or 2025-03-26 when it is absent) is 2025-03-26 we accept
  an array of 1 to 20 messages, validate and dispatch each one, and return an
  array of the responses to the requests in order (202 with no body if every
  item was a notification). An empty array, more than 20 items, or `initialize`
  inside a batch (that item only) is -32600. Each `tools/call` counts against
  the rate limit. A batch also shares one result budget of
  `MAX_RESULT_CHARS` across all its tool results: the first call whose result
  would overrun it, and every later `tools/call` (refused before it runs), gets
  an `isError` result telling the model to send the call on its own. A
  `create_template` that overran has already saved; its error says so. For the two newer revisions every array is -32600.
- **Encoding.** Responses are serialised with `ensure_ascii=True`, so nothing a
  client sends can make encoding fail. A request `id` must be an integer or a
  UTF-8-encodable string of at most 256 characters, else -32600. The whole view
  is wrapped: an unexpected error is logged with `logger.exception` and
  answered as JSON-RPC -32603 "Internal error" (HTTP 200, `id` null), never a
  Django 500.
- **Integers.** A float with no fractional part (`4.0`) is accepted where an
  integer is expected (week_count, day_number, template_id, block), up to 2**53;
  anything else is refused.
- **Rate-limit error.** A JSON-RPC error with an implementation-defined code
  (-32029) and HTTP 200, not HTTP 429, so the client shows the message to the
  model instead of treating the transport as failing.

### Try it locally

Start a dev server with the connector on, and a public URL that matches how you
will call it (a token's audience must equal `<public url>/meso/mcp`):

```bash
export MESO_MCP_ENABLED=true MESO_MCP_ALLOWED_EMAILS='you@example.com' \
       MESO_MCP_PUBLIC_URL=http://localhost:8000
just dev
```

Mint a test token in the Django shell (`just shell`, same environment
variables). It stands in for the OAuth flow: a client, the live-connection row
and an access token with the right scope and audience. Tokens are stored
hashed, so `set_token_value` is used. Use an account whose email is on the
allowlist. This is what `db_token()` in `meso/tests/test_connector_oauth.py`
does.

```python
import secrets
from datetime import timedelta
from django.utils import timezone
from oauth2_provider.models import AccessToken, get_application_model, set_token_value
from store_project.meso.connector.oauth.access import SCOPE, resource_url
from store_project.meso.models import ConnectorAuthorisation
from store_project.users.models import User

user = User.objects.get(email="you@example.com")
app = get_application_model().objects.create(
    name="Local test",
    client_type="public",
    authorization_grant_type="authorization-code",
    redirect_uris="http://localhost/callback",
)
ConnectorAuthorisation.objects.create(application=app, user=user)
raw = secrets.token_urlsafe(32)
tok = AccessToken(
    user=user,
    application=app,
    scope=SCOPE,
    resource=[resource_url()],
    expires=timezone.now() + timedelta(hours=1),
)
set_token_value(tok, raw)
tok.save()
print(raw)
```

Then, from a shell:

```bash
export TOKEN=<the printed token>
URL=http://localhost:8000/meso/mcp
H=(-H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json"
   -H "Accept: application/json, text/event-stream")

# 1. initialize (no MCP-Protocol-Version header yet)
curl -s "$URL" "${H[@]}" -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'

# 2. tools/list
curl -s "$URL" "${H[@]}" -H "MCP-Protocol-Version: 2025-11-25" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'

# 3. create_template, dry run (nothing is saved)
curl -s "$URL" "${H[@]}" -H "MCP-Protocol-Version: 2025-11-25" \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"create_template","arguments":{"title":"Curl test","dry_run":true,"blocks":[{"name":"Block 1","week_count":2,"days":[{"day_number":1,"exercises":[{"name":"A) Squat","weeks":[{"text":"4 x 5","lines":["RPE 7"]},"4 x 5"]}]}]}]}}}'
```

Without the `Authorization` header the same calls return 401 with the
`WWW-Authenticate` challenge. Set `dry_run` to false (or drop it) to create the
template for real. The MCP Inspector CLI works too:
`npx @modelcontextprotocol/inspector --cli $URL --transport http --method
tools/list --header "Authorization: Bearer $TOKEN"`.
