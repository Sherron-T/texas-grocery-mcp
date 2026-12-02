"""Texas Grocery MCP Server - FastMCP entry point."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

import structlog
from fastmcp import FastMCP

from texas_grocery_mcp.observability.health import health_live, health_ready
from texas_grocery_mcp.observability.logging import configure_logging
from texas_grocery_mcp.tools.cart import (
    cart_add,
    cart_add_many,
    cart_add_with_retry,
    cart_check_auth,
    cart_get,
    cart_remove,
)
from texas_grocery_mcp.tools.coupon import (
    coupon_categories,
    coupon_clip,
    coupon_clipped,
    coupon_list,
    coupon_search,
)
from texas_grocery_mcp.tools.fulfillment import get_curbside_slots, reserve_curbside_slot
from texas_grocery_mcp.tools.orders import get_order_details, get_order_history
from texas_grocery_mcp.tools.product import product_get, product_search, product_search_batch
from texas_grocery_mcp.tools.session import (
    session_clear,
    session_clear_credentials,
    session_refresh,
    session_save_credentials,
    session_save_instructions,
    session_status,
)
from texas_grocery_mcp.tools.shopping import (
    shopping_history_compare,
    shopping_history_get,
    shopping_history_list,
    shopping_history_save,
    shopping_plan,
)
from texas_grocery_mcp.tools.store import (
    store_change,
    store_get_default,
    store_search,
)
from texas_grocery_mcp.utils.config import get_settings

# Configure logging before anything else
configure_logging()

logger = structlog.get_logger()


async def _reese84_keepwarm_loop(interval_s: int) -> None:
    """Background task: proactively renew reese84 so the session stays warm while
    idle, instead of relying solely on the lazy ensure_session refresh before each
    tool call. Refreshes once shortly after startup (so the MCP is in a good state
    immediately), then every ``interval_s`` seconds.

    ADAPTIVE BACKOFF (critical): HEB's Incapsula anti-bot flags accounts that get
    hammered — once it's hot it returns HTTP 401 to the headless refresh, and
    refreshing on a FIXED cadence into a hot account keeps it hot and prolongs the
    lockout (we caused exactly this during testing). So on any refresh failure we
    back off exponentially (up to ~1h) to let the account cool, and reset to the
    base cadence once a refresh succeeds. A well-behaved client must self-cool, not
    self-cook. The lazy ensure_session refresh still serves on-demand tool calls,
    and a real-Chrome re-capture revives a fully-cooled-but-expired session.
    Never crashes the server.
    """
    from texas_grocery_mcp.auth.browser_refresh import (
        is_playwright_available,
        refresh_session_with_browser,
    )

    settings = get_settings()
    base = interval_s
    cap = max(3600, base)  # max cool-off between attempts when hot (~1h)
    failures = 0
    # Short initial delay so the server finishes coming up; then refresh each
    # iteration (immediate first cycle = good state right away). Background task,
    # never blocks startup.
    await asyncio.sleep(5)
    while True:
        delay = base
        try:
            auth_path = settings.auth_state_path
            if not auth_path.exists() or not is_playwright_available():
                failures = 0  # nothing to do — not a failure, don't back off
            else:
                result = await refresh_session_with_browser(
                    auth_path=auth_path, headless=True, timeout=30000
                )
                failures = 0
                logger.info(
                    "keepwarm: reese84 refreshed",
                    elapsed_seconds=result.get("elapsed_seconds"),
                )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - keep-warm must never crash the server
            # Includes LoginRequiredError / BrowserRefreshError (e.g. HTTP 401 when
            # the account is hot). Back off so we stop feeding the anti-bot flag.
            failures += 1
            delay = min(base * 2**failures, cap)
            logger.warning(
                "keepwarm: refresh failed; backing off to let the account cool",
                error=str(e),
                consecutive_failures=failures,
                next_retry_s=delay,
            )
        await asyncio.sleep(delay)


@asynccontextmanager
async def lifespan(app: FastMCP) -> AsyncIterator[None]:
    """Lifespan hook for startup/shutdown tasks.

    On startup:
    - Checks session status
    - Auto-refreshes if enabled and session needs refresh
    """
    settings = get_settings()

    # Seed the default store from config (HEB_DEFAULT_STORE) so tools that need a
    # store work out of the box — notably the bearer/mobile path, which has no web
    # session to infer a store from. Store tools can still override it at runtime.
    if settings.heb_default_store:
        from texas_grocery_mcp.state import StateManager

        StateManager.set_default_store_id_sync(settings.heb_default_store)
        logger.info("Default store seeded from config", store_id=settings.heb_default_store)

    # Startup: Check and refresh session if needed
    if settings.auto_refresh_on_startup:
        try:
            from texas_grocery_mcp.auth.session import get_session_status

            status = get_session_status()
            logger.info(
                "Startup session check",
                authenticated=status["authenticated"],
                needs_refresh=status["needs_refresh"],
                time_remaining_hours=status["time_remaining_hours"],
            )

            # Auto-refresh if needed
            if status["needs_refresh"] or (
                status["time_remaining_hours"] is not None
                and status["time_remaining_hours"] < settings.auto_refresh_threshold_hours
            ):
                logger.info("Startup auto-refresh triggered")
                try:
                    result = await session_refresh(headless=True)
                    if result.get("success"):
                        logger.info(
                            "Startup session refresh successful",
                            elapsed_seconds=result.get("elapsed_seconds"),
                        )
                    else:
                        logger.warning(
                            "Startup session refresh failed",
                            error=result.get("error"),
                            error_type=result.get("error_type"),
                        )
                except Exception as e:
                    logger.warning("Startup session refresh error", error=str(e))

        except Exception as e:
            logger.warning("Startup session check failed", error=str(e))

    # Background keep-warm: proactively renew reese84 while idle, instead of only
    # the lazy ensure_session refresh before each tool call.
    keepwarm_task: asyncio.Task[None] | None = None
    if settings.reese84_keepwarm_interval_s > 0:
        keepwarm_task = asyncio.create_task(
            _reese84_keepwarm_loop(settings.reese84_keepwarm_interval_s)
        )
        logger.info(
            "reese84 keep-warm loop started",
            interval_s=settings.reese84_keepwarm_interval_s,
        )

    yield  # Server runs here

    # Shutdown
    if keepwarm_task is not None:
        keepwarm_task.cancel()
        with suppress(asyncio.CancelledError):
            await keepwarm_task
    logger.info("MCP server shutting down")


MCP_INSTRUCTIONS = """
## H-E-B groceries from a cookbook

1. Read the cookbook attachment in your conversation. Use the recipes and servings requested,
   combine shared ingredients, and honor the user's pantry and dietary preferences. The MCP tools
   take product searches and selected SKUs. Keep the cookbook in the conversation.
2. Use `store_get_default` or the store the user specified. Use `store_search` to find a store ID.
   Convert recipe amounts to package counts, combine duplicates, and pass each ingredient with
   its form, requested size, recipe names, and applicable restrictions to `shopping_plan`.
   Review its ranked product options. Use `cart_eligible` products from the selected store only.
   When top products are close or the match is uncertain, show a couple of options for the user.
   Treat availability as unknown after suggestions or a blocked search.
3. Use `shopping_plan(view="pickup")` for curbside and its `in_store_view` for an aisle trip.
   The pickup view checks current cart quantities when signed in. The in-store view groups only
   locations H-E-B returned and leaves missing locations unknown. Pass household allergies and
   dietary preferences to `shopping_plan`. It suppresses recommendations when details conflict
   with or cannot verify a restriction. Ask the user to check product labels for allergy safety.
   Alternative products are searched only when `allow_substitutions=true`. Show them as choices
   and add one only when the user has opted into that substitution.
   `shopping_plan` checks digital coupons. Set `clip_matched_coupons=true` only when asked to clip
   eligible coupons. Report coupons as clipped, already clipped, or failed.
4. For an available MCP cart session, check `cart_check_auth`, then use `cart_add_many` with
   `confirm: true`, `ensure_minimum: true`, and the search `store_id` when the user has asked you to
   add items. Pass each item's `product_id`, `sku_id` (the search `sku`), and `quantity`.
   With `ensure_minimum`, existing quantities count toward the requested package total. The
   user's request to add groceries authorizes that cart action. Leave checkout and pickup
   reservations for the user unless they ask for them separately.
5. Use the H-E-B aisle or department returned for the selected store. If it is missing, use
   `product_get` and check that the product's returned `store_id` matches the selected store, or
   view the product page with that store selected in H-E-B. Report verified additions, items
   already present, items skipped or unavailable, and any results or locations you could not
   verify. Re-read `cart_get` or the H-E-B Cart before retrying an uncertain mutation or
   switching to the browser.
6. After the trip or pickup is complete, call `shopping_history_save` with the recipe names,
   combined ingredients, quantities, and selected products. Use `shopping_history_list` and
   `shopping_history_get` to repeat a saved week, and `shopping_history_compare` to compare lists.

### H-E-B website workflow

If an MCP search or cart action is unavailable, use ordinary navigation on HEB.com with the browser
tool when available. Check the store shown in the site header and the cart's Curbside store for the
requested location. If the cart uses a different store, report the mismatch to the user. Search for
each needed ingredient, open the matching product page, and check that it can be added for
Curbside at that store. Read any aisle, bay, or department on the product page. Check existing cart
quantities before adding and verify the final quantities in the Cart. Use the site’s normal sign-in
screen if needed and pause for the user to sign in. Stop and report an access denial. If a browser
is unavailable, return H-E-B search links with the ingredients that need manual follow-up.
"""

mcp = FastMCP(
    name="texas-grocery-mcp",
    version="0.2.0",
    instructions=MCP_INSTRUCTIONS,
    lifespan=lifespan,
)

# Register store tools
mcp.tool(annotations={"readOnlyHint": True})(store_search)
mcp.tool(annotations={"readOnlyHint": True})(store_get_default)
mcp.tool()(store_change)  # Changes store on HEB.com when authenticated, or sets local default

# Register product tools
mcp.tool(annotations={"readOnlyHint": True})(product_search)
mcp.tool(annotations={"readOnlyHint": True})(product_search_batch)
mcp.tool(annotations={"readOnlyHint": True})(product_get)
mcp.tool(annotations={"destructiveHint": True})(shopping_plan)
mcp.tool(annotations={"readOnlyHint": True})(shopping_history_list)
mcp.tool(annotations={"readOnlyHint": True})(shopping_history_get)
mcp.tool(annotations={"readOnlyHint": True})(shopping_history_compare)
mcp.tool()(shopping_history_save)

# Register curbside checkout tools (mobile/bearer): list pickup slots + reserve one.
mcp.tool(annotations={"readOnlyHint": True})(get_curbside_slots)
mcp.tool(annotations={"destructiveHint": True})(reserve_curbside_slot)

# Register order history tools (mobile/bearer, read-only): past/active orders + detail.
mcp.tool(annotations={"readOnlyHint": True})(get_order_history)
mcp.tool(annotations={"readOnlyHint": True})(get_order_details)

# Register coupon tools
mcp.tool(annotations={"readOnlyHint": True})(coupon_list)
mcp.tool(annotations={"readOnlyHint": True})(coupon_search)
mcp.tool(annotations={"readOnlyHint": True})(coupon_categories)
mcp.tool(annotations={"destructiveHint": True})(coupon_clip)
mcp.tool(annotations={"readOnlyHint": True})(coupon_clipped)

# Register cart tools (destructive operations require confirmation)
mcp.tool(annotations={"readOnlyHint": True})(cart_check_auth)
mcp.tool(annotations={"readOnlyHint": True})(cart_get)
mcp.tool(annotations={"destructiveHint": True})(cart_add)
mcp.tool(annotations={"destructiveHint": True})(cart_add_many)
mcp.tool(annotations={"destructiveHint": True})(cart_add_with_retry)
mcp.tool(annotations={"destructiveHint": True})(cart_remove)

# Register session tools
mcp.tool(annotations={"readOnlyHint": True})(session_status)
mcp.tool(annotations={"readOnlyHint": True})(session_save_instructions)
mcp.tool()(session_refresh)  # Uses embedded Playwright when available, falls back to commands
mcp.tool()(session_clear)
mcp.tool()(session_save_credentials)  # Store HEB credentials for auto-login
mcp.tool()(session_clear_credentials)  # Remove stored credentials

# Register health check tools
mcp.tool(annotations={"readOnlyHint": True})(health_live)
mcp.tool(annotations={"readOnlyHint": True})(health_ready)


def main() -> None:
    """Run the MCP server."""
    mcp.run()


if __name__ == "__main__":
    main()
