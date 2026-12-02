"""Exercise recipe shopping through the registered MCP tools with a mock retailer."""

from unittest.mock import AsyncMock, patch

from fastmcp import Client

from texas_grocery_mcp.models.product import Product, ProductSearchResult
from texas_grocery_mcp.server import mcp


def cart_snapshot(*items, store_id=808):
    return {"cartV2": {"items": list(items), "fulfillment": {"store": {"id": store_id}}}}


def cart_item(product_id, sku, quantity):
    return {"product": {"id": product_id}, "sku": {"id": sku}, "quantity": quantity}


async def test_recipe_search_and_add_at_least_requested_quantities():
    store_id = "808"
    chickpeas = Product(
        product_id="123", sku="50123", name="Canned chickpeas", price=1.29,
        available=True, aisle="Aisle 8, B3", size="15 oz",
    )
    lemons = Product(
        product_id="456", sku="50456", name="Lemons", price=0.59,
        available=True, section="Produce",
    )
    search_suggestion = Product(
        sku="suggestion-1", name="Tahini", price=0.0, available=False,
    )
    provider = AsyncMock()
    provider.search_products.side_effect = [
        ProductSearchResult(
            products=[chickpeas], count=1, query="canned chickpeas", store_id=store_id,
            data_source="ssr",
        ),
        ProductSearchResult(
            products=[lemons], count=1, query="lemons", store_id=store_id, data_source="ssr",
        ),
        ProductSearchResult(
            products=[search_suggestion], count=1, query="tahini", store_id=store_id,
            data_source="typeahead_suggestions", search_url="https://www.heb.com/search?q=tahini",
        ),
    ]
    before = cart_snapshot(cart_item("123", "50123", 1), cart_item("456", "50456", 3))
    after = cart_snapshot(cart_item("123", "50123", 2), cart_item("456", "50456", 3))
    provider.get_cart.side_effect = [before, after, after]
    provider.add_to_cart.return_value = {"success": True}

    with (
        patch("texas_grocery_mcp.tools.product._get_client", return_value=provider),
        patch("texas_grocery_mcp.tools.cart._get_client", return_value=provider),
        patch("texas_grocery_mcp.tools.cart.is_authenticated", return_value=True),
    ):
        async with Client(mcp) as session:
            search = (await session.call_tool("product_search_batch", {
                "queries": ["canned chickpeas", "lemons", "tahini"], "store_id": 808,
            })).structured_content
            assert search is not None
            chickpea_result, lemon_result, tahini_result = search["results"]
            assert chickpea_result["products"][0]["aisle"] == "Aisle 8, B3"
            assert lemon_result["products"][0]["section"] == "Produce"
            assert tahini_result["products"][0]["cart_eligible"] is False
            assert tahini_result["search_url"] == "https://www.heb.com/search?q=tahini"

            cart_items = [
                {"product_id": p["product_id"], "sku_id": p["sku"], "quantity": quantity}
                for result, quantity in zip(search["results"], (2, 1, 1), strict=True)
                for p in result["products"]
                if p["cart_eligible"]
            ]
            args = {
                "items": cart_items, "confirm": True, "ensure_minimum": True, "store_id": 808,
            }
            first = (await session.call_tool("cart_add_many", args)).structured_content
            retry = (await session.call_tool("cart_add_many", args)).structured_content

    assert first is not None and first["success"]
    assert first["added"][0]["cart_quantity"] == 2
    assert first["added"][0]["quantity_added"] == 1
    assert first["already_in_cart"][0]["cart_quantity"] == 3
    assert retry is not None and retry["success"]
    assert retry["summary"]["already_in_cart"] == 2
    provider.add_to_cart.assert_awaited_once_with(product_id="123", sku_id="50123", quantity=2)


async def test_cart_add_many_keeps_uncertain_writes_out_of_added_list():
    from texas_grocery_mcp.tools.cart import cart_add_many

    provider = AsyncMock()
    provider.get_cart.side_effect = [cart_snapshot(), TimeoutError()]
    provider.add_to_cart.return_value = {"success": True}
    item = {"product_id": "123", "sku_id": "50123", "quantity": 2}

    with (
        patch("texas_grocery_mcp.tools.cart._get_client", return_value=provider),
        patch("texas_grocery_mcp.tools.cart.is_authenticated", return_value=True),
    ):
        response = await cart_add_many([item], confirm=True, ensure_minimum=True, store_id="808")

    assert response["success"] is False
    assert response["code"] == "VERIFICATION_UNAVAILABLE"
    assert response["unverified"] == [item]
    assert response["added"] == []


async def test_cart_add_many_requires_the_requested_cart_store():
    from texas_grocery_mcp.tools.cart import cart_add_many

    provider = AsyncMock()
    provider.get_cart.return_value = cart_snapshot(store_id=590)

    with (
        patch("texas_grocery_mcp.tools.cart._get_client", return_value=provider),
        patch("texas_grocery_mcp.tools.cart.is_authenticated", return_value=True),
    ):
        response = await cart_add_many(
            [{"product_id": "123", "sku_id": "50123", "quantity": 2}],
            confirm=True, ensure_minimum=True, store_id="808",
        )

    assert response["code"] == "CART_STORE_MISMATCH"
    provider.add_to_cart.assert_not_awaited()
