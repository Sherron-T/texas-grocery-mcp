# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- `scripts/capture_session.py` — capture a live, human-authenticated HEB session
  (cookies + localStorage, incl. the `reese84` anti-bot token) from a real Chrome
  started with `--remote-debugging-port`, into Playwright `storageState` JSON. This
  is the reliable recovery when HEB's anti-bot blocks automated/headless re-login.
- `capture_session.py --hashes-out` (default `hash_overrides.json` next to `--out`):
  while attached, records `operationName -> persistedQuery.sha256Hash` from the
  GraphQL POSTs your real Chrome sends (batched bodies and new tabs included),
  prompts you to open the cart / change store / use store search, then merges the
  hashes into the `HashStore` overrides file and lists which
  `DEFAULT_PERSISTED_QUERIES` ops are still missing. Recovers rotated hashes when
  the headless self-heal is blocked.
- `scripts/oauth_login.py` — the missing one-time sign-in for the mobile (bearer)
  API path: opens HEB's OAuth/PKCE sign-in in your remote-debugging Chrome, catches
  the `com.heb.myheb://oauth2redirect` app-link redirect (302, JS, or popup), checks
  `state`, exchanges the code and writes `tokens.json` (0600). Falls back to pasting
  the redirect URL. New `oauth.parse_redirect` / `oauth.stamp_tokens` helpers.
- Bearer token refresh is serialized across processes (`tokens.json.lock`) and
  re-reads the file under the lock: HEB rotates the refresh token on every use, so
  two server processes refreshing at once would replay a used refresh token.
- `capture_session.py --dump-ops OP[,OP...]` (`--dump-out`, default `op_dump.json`
  next to `--out`, mode 0600): also saves the request variables and response of the
  named GraphQL operations, matched up in batched requests, for adapting the client
  when HEB renames or reshapes an operation.
- `session_refresh` returns `status: "blocked"` / `error: "heb_hard_block"` when HEB
  serves its "Error 15" page to the automated browser, instead of asking for a human
  check that can't clear it.

- **Background reese84 keep-warm loop:** the server now proactively renews the
  reese84 anti-bot token on a timer (new `reese84_keepwarm_interval_s` setting, env
  `REESE84_KEEPWARM_INTERVAL_S`, default `540`s / ~9 min; `0` disables). HEB's token
  renews ~every 11 min via page-load JS; previously the MCP only refreshed *lazily*
  before a tool call, so an idle MCP let the token expire and clustered refreshes
  into op bursts (more anti-bot heat + first-call latency). The loop also fires
  **once shortly after startup**, so the MCP gets itself into a good state right
  away instead of sitting idle until the first tool call. Runs as a background task
  (never blocks startup) and never crashes the server (all failures logged + retried
  next cycle).

### Changed
- `session_save_instructions` now documents the **real-Chrome CDP recapture** flow
  instead of the Playwright-MCP `browser_navigate`/`browser_run_code` flow (which
  HEB's reese84/Incapsula anti-bot blocks — you can't complete a human login in an
  automated browser).

### Fixed
- `session_status` no longer reports "expired" when saved app tokens are in use. It
  reports `sign_in_method` and `website_session_valid` separately; `store_change`
  still needs the website session.
- `shopping_plan` matching treats singular and plural alike ("egg" / "Large Eggs"),
  and offers a different product type (Rice Krispies Cereal for "rice") as an option
  rather than recommending it.
- `shopping_plan` no longer accepts `allergies`: its text check called milk compatible
  with a dairy allergy. Unknown ingredient fields are now rejected instead of ignored.
- **Coupons work again (mobile API).** `coupon_list`, `coupon_search`,
  `coupon_categories` and `coupon_clipped` read the website's server-rendered coupon
  pages, which www.heb.com blocks for scripted clients ("Error 15"). With
  `tokens.json` they now use the app's `searchCouponsV2` (filters `storeIds`,
  `productCategories`, `text`, `clippedStatus`; input schema read from HEB's own
  validation errors). `coupon_clip` sends the website's `CouponClip` (fresh hash,
  `{userIsLoggedIn, id}`, returns `data.clip`) to the mobile endpoint and checks the
  returned `clippedStatus`. Lookup failures now come back as `error`/`message`
  instead of an empty list or "No categories available".
- **`cart_add` / `cart_remove` / `cart_add_many` over the mobile API.** The app's
  `addItemToCartV2` hash is only intermittently cached; the fallback is the website's
  `cartItemV2` (fresh hash), which takes different variables
  (`{userIsLoggedIn, productId, skuId, quantity}`, captured 2026-12-01).
  `_execute_bearer_query` takes `web_variables` for that case.
- Default web hashes refreshed from a live capture: `cartItemV2`, `CouponClip`,
  `typeaheadContent`, `ShopNavigation`.
- **Mobile (bearer) calls failing with `PersistedQueryNotFound`.** HEB's persisted
  queries behave like an Apollo APQ cache, not a fixed registry: whether a hash
  resolves varies request to request (live: orderHistory 4 of 5, cartV2 0 of 5, the
  hard-coded mobile hashes from heb-sdk-unofficial included). The website's hash for
  the same query works on the mobile endpoint and stays cached by web traffic. Bearer
  calls now try the app hash, then the web hash for that operation from
  `PERSISTED_QUERIES` (captured hashes included), for up to 3 rounds, and finally
  raise an error saying to capture the action with `capture_session.py`. Pickup slots
  and order history work again; `cart_get` no longer depends on luck.
- Default web hashes updated from a live capture: `cartEstimated`,
  `SelectPickupFulfillment`, and new `listPickupTimeslotsV2` (the slots fallback).
- Unit tests no longer read the developer's real `~/.texas-grocery-mcp`
  (`auth.json`, `tokens.json`, `hash_overrides.json`): with real OAuth tokens present,
  12 tests took the bearer path and hit unmocked live requests. `conftest.py` points
  the run at a temp auth dir before the package is imported (not with
  `--run-integration`).
- **`auth.json` corruption when two server processes save at once.** Each MCP client
  (e.g. the Claude desktop app's chat and code sessions) runs its own server and
  keep-warm loop. Session saves used Playwright's `storage_state(path=...)`, which
  writes straight into the file, so simultaneous saves interleaved into a complete
  JSON object plus leftover bytes ("Extra data" on load), and every auth-dependent
  tool, refresh and self-heal then failed until a manual fix. All saves now go
  through `write_secure_json`, which writes a unique temp file and renames it into
  place (its temp name used to be shared, which let concurrent writers rename each
  other's half-written file). `capture_session.py` writes `auth.json` the same way,
  mode 0600.
- Optional `store_id` parameters (`product_search`, `product_search_batch`,
  `product_get`, `get_curbside_slots`, `reserve_curbside_slot`) accept a number.
  Clients that drop the `anyOf: [string, null]` schema sent `808` as a JSON number
  and got a validation error.
- `store_search`: HEB retired the `StoreSearch` persisted query (every call failed
  with "hash is no longer valid"). Store search now uses the store picker's
  `StorePickerSearch` operation (`address: String!`, `radius: Int!`), which returns
  the same `searchStoresByAddress` shape but without `storeFulfillments` or phone.
  One follow-up `SearchStoresByNearbyStore` call, centered on the nearest result
  with a radius that reaches every result, fills curbside/delivery support back in,
  and each store now also reports `services` (HEB's fulfillment channels, e.g.
  `DELIVERY_TO_HOME`) and `next_available_timeslot` (store-local clock time, despite
  HEB's trailing `Z`). That lookup is best effort and
  skips hash self-heal; if it fails, stores keep the old defaults. Missing phone
  numbers are now `null` instead of `""`.
- **Keep-warm now backs off when the account is hot (self-cool, not self-cook):**
  HEB's Incapsula flags accounts that get hammered — once hot it returns HTTP 401
  to the headless refresh, and refreshing on a FIXED cadence into a hot account
  keeps it hot and prolongs the lockout. The keep-warm loop now backs off
  exponentially on any refresh failure (up to ~1h) to let the account cool, and
  resets to the base cadence once a refresh succeeds. The lazy `ensure_session`
  refresh still serves on-demand tool calls; a real-Chrome re-capture revives a
  fully-cooled-but-expired session. This is what keeps the session healthy *over
  time* instead of the proactive refresher becoming the thing that breaks it.
- **Refresh now retries with a reload before giving up:** HEB's Incapsula reese84
  renewal is probabilistic under anti-bot heat — a given page load may not issue a
  fresh token, but a reload frequently does. The headless refresh now loads, polls
  ~15s for renewal, and if the token is still stale **reloads and retries** (up to
  3 attempts) instead of honest-failing on the first uncooperative load. This is
  what lets both the keep-warm loop and the per-call lazy `ensure_session` refresh
  keep the session alive across HEB's flaky renewal (the "logged-in semantics are
  invisible to the agent, tools just work" guarantee).
- **Container-hardened the refresh browser (the reliability linchpin):** the
  Playwright Chromium launch lacked `--no-sandbox` / `--disable-dev-shm-usage`, so
  in a container it used the default 64 MB `/dev/shm` and crashed under memory
  pressure — leaving defunct Chrome zombies and a refresh that launched but never
  renewed reese84 (so keep-warm + the lazy `ensure_session` refresh silently did
  nothing and the session died on idle). Added `--no-sandbox`,
  `--disable-dev-shm-usage`, and `--disable-gpu` to all browser launches. This is
  what makes the in-container refresh reliable, which both keep-warm and the
  per-call lazy refresh depend on.
- **Account-mismatch guard:** `session_refresh` no longer auto-logs-in with stored
  credentials when they belong to a *different* account than the saved session.
  Previously a mismatched auto-login that happened to succeed would overwrite the
  existing account's `auth.json` with the wrong account's session. Added
  `get_session_account_email()` (reads the `loginEmail` cookie) and a guard that
  returns an `account_mismatch` error instead of clobbering the session.
- **Headed auto-refresh (`auto_refresh_headless`):** the background session
  auto-refresh hardcoded `headless=True`. HEB's Incapsula anti-bot returns HTTP
  401 to the *headless* refresh browser, so it could never renew the reese84
  token and the session silently died (every tool call then failed with "login
  required"). New `auto_refresh_headless` setting (env `AUTO_REFRESH_HEADLESS`,
  default `true` for compatibility) — set it `false` where a virtual display is
  available (e.g. `xvfb` in a container) to refresh via a headed browser that
  passes the anti-bot, keeping the session self-sustaining. When headed mode
  hits a fully-expired session it now cleans up the handoff browser and returns
  `LOGIN_REQUIRED` instead of leaving it hanging.
- **User-Agent now matches the captured session (reese84-renewal fix):** the
  refresh browser **and** the httpx API client hardcoded a `Mac Chrome 120` UA,
  but sessions captured from a real browser carry that browser's UA (e.g. Windows
  Chrome). HEB's Incapsula **binds the reese84 token to the browser UA and
  silently refuses to renew it for a mismatched UA** — every refresh returned
  HTTP 200 but the token's `renewTime` froze, so the session died with no error.
  Added `heb_browser_user_agent` setting + `get_browser_user_agent()` which
  prefers `<auth_dir>/browser_ua.txt` (written by `capture_session.py` from the
  real capture browser). All 3 Playwright contexts + the API client now use it,
  so refresh/API always match the captured fingerprint.
- **Headless refresh no longer false-aborts on a normal page (the real fix):** the
  content-heuristic `_detect_security_challenge` mis-flags HEB's normal page (served
  behind an Incapsula JS shell) as a "security challenge" and aborted refreshes that
  would have succeeded — verified: a raw page load renews reese84 with HTTP 200 in the
  exact conditions where the refresh reported a challenge. The headless refresh now keys
  success off **reese84 actually renewing** (its `renewTime` advancing) and only checks
  for a real challenge/login if it did NOT renew. Note this supersedes the
  `auto_refresh_headless` workaround above: **headless is the working mode for HEB**; the
  headed/xvfb path draws a real hCaptcha — keep `AUTO_REFRESH_HEADLESS` unset/`true`.
- **`session_refresh` no longer reports false success on a stale token:** the
  headless refresh did a single 5s wait then fell through to "save + success" even
  when reese84 hadn't actually renewed — so it would persist a stale token, report
  success, and the *next* operation would fail with "login required". It now (a)
  **polls** for renewal (~21s, since under load HEB's reese84 JS can take well over
  5s to issue a fresh token) instead of a one-shot check, and (b) **raises
  `BrowserRefreshError`** ("reese84 did not renew … retry shortly") when the page
  loaded fine and we're still authenticated but the token stayed stale — rather than
  lying about success. Callers/keep-warm retry shortly instead of trusting a dead
  session.

## [0.1.2] - 2026-02-02

### Changed
- README redesign with emojis and improved formatting
- Feature tables for better readability
- Tools organized in clean tables

### Fixed
- Placeholder link in TROUBLESHOOTING.md

### Removed
- firebase-debug.log from repository

## [0.1.1] - 2026-02-02

### Added
- Project URLs in PyPI metadata (homepage, repository, issues, changelog)
- PyPI, license, and CI badges in README
- CONTRIBUTING.md, SECURITY.md documentation

### Fixed
- GitHub repository URL in README

## [0.1.0] - 2026-02-02

### Added

- Initial public release
- **Store Tools**
  - `store_search` - Find HEB stores by address or zip code
  - `store_change` - Set preferred store (syncs with HEB.com when authenticated)
  - `store_get_default` - Get current default store
- **Product Tools**
  - `product_search` - Search products by name with pricing and availability
  - `product_search_batch` - Search multiple products at once (up to 20 queries)
  - `product_get` - Get comprehensive product details (ingredients, nutrition, warnings, dietary attributes)
- **Cart Tools**
  - `cart_check_auth` - Check authentication status
  - `cart_get` - View cart contents
  - `cart_add` - Add item with human-in-the-loop confirmation
  - `cart_add_many` - Bulk add multiple items
  - `cart_add_with_retry` - Add item with automatic retry on failure
  - `cart_remove` - Remove item with confirmation
- **Coupon Tools**
  - `coupon_list` - List available digital coupons
  - `coupon_search` - Search coupons by keyword
  - `coupon_categories` - Get coupon category list
  - `coupon_clip` - Clip a coupon to your account
  - `coupon_clipped` - List your clipped coupons
- **Session Tools**
  - `session_status` - Check session health and token expiration
  - `session_refresh` - Refresh/login with embedded browser or Playwright MCP
  - `session_save_credentials` - Save credentials for auto-login (secure keyring storage)
  - `session_clear_credentials` - Remove saved credentials
  - `session_clear` - Clear saved session (logout)
- **Health Tools**
  - `health_live` - Liveness probe
  - `health_ready` - Readiness probe with component status
- Fast session refresh with embedded Playwright (~15 seconds)
- Human-in-the-loop confirmation for cart and coupon operations
- Request throttling to prevent rate limiting
- In-memory and Redis caching support
- Docker support with docker-compose
- CI/CD with GitHub Actions

[0.1.1]: https://github.com/mgwalkerjr95/texas-grocery-mcp/releases/tag/v0.1.1
[0.1.0]: https://github.com/mgwalkerjr95/texas-grocery-mcp/releases/tag/v0.1.0
