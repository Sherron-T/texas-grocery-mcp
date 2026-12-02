"""Coupons, coupon clipping and add-to-cart over the mobile (bearer) API."""

from __future__ import annotations

import json

import pytest
import respx
from httpx import Response

MOBILE = "https://api-edge.heb-ecom-api.hebdigital-prd.com/graphql"
PQNF = {"errors": [{"message": "PersistedQueryNotFound"}]}

# Trimmed from a live searchCouponsV2 response (2026-12-01).
COUPON = {
    "__typename": "CouponV2",
    "id": 84063562,
    "shortDescription": "75¢ off",
    "description": "75¢ off H-E-B Pimiento Cheese Spread, 20 oz.",
    "couponType": "NORMAL",
    "printStatuses": ["PAPERLESS"],
    "redemptionLimit": 1,
    "imageUrl": "https://images.heb.com/is/image/HEBGrocery/cpn-large/coupon-00084063562.jpg",
    "lastValidCSTRedemptionDate": "2026-12-31",
    "clippedStatus": "UNCLIPPED",
}
SEARCH_RESPONSE = {
    "searchCouponsV2": {
        "couponPage": {"coupons": [COUPON, {"not": "a coupon"}]},
        "info": {
            "total": 31,
            "filterCounts": {
                "productCategories": [
                    {"filter": 490024, "displayName": "Pantry"},
                    {"filter": "bad", "displayName": "skipped"},
                ]
            },
        },
    }
}


@pytest.fixture
def client():
    import texas_grocery_mcp.clients.graphql as gql

    return gql.HEBGraphQLClient()


@pytest.fixture
def bearer(monkeypatch, client):
    """Pretend tokens exist; record what _execute_bearer_query is asked to run."""
    calls: list[tuple[str, dict, dict | None]] = []
    replies: list[object] = []

    async def fake(web_operation, variables, web_variables=None):
        calls.append((web_operation, variables, web_variables))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(client, "_bearer_available", lambda: True)
    monkeypatch.setattr(client, "_execute_bearer_query", fake)
    return calls, replies


class TestCouponSearch:
    @pytest.mark.asyncio
    async def test_filters_and_parsing(self, client, bearer):
        from texas_grocery_mcp.state import StateManager

        calls, replies = bearer
        replies.append(SEARCH_RESPONSE)
        StateManager.set_default_store_id_sync("808")

        result = await client.get_coupons(category_id=490024, search_query=" cheese ", limit=500)

        op, variables, _ = calls[0]
        assert op == "searchCouponsV2"
        assert variables == {
            "searchRequests": [
                {"filters": {"storeIds": [808], "productCategories": [490024], "text": ["cheese"]}}
            ],
            "isAuthenticated": True,
            "limit": 60,  # capped
        }
        assert result.total == 31 and result.count == 1 and result.error is None
        coupon = result.coupons[0]
        assert coupon.coupon_id == 84063562
        assert coupon.headline == "75¢ off"
        assert coupon.expires == "2026-12-31" and coupon.expires_display == "12/31/2026"
        assert coupon.digital_only is True and coupon.usage_limit == "Limit 1"
        assert coupon.clipped is False and coupon.redeemable is True
        assert [(c.id, c.name, c.count) for c in result.categories] == [(490024, "Pantry", None)]

    @pytest.mark.asyncio
    async def test_clipped_filter(self, client, bearer):
        calls, replies = bearer
        replies.append(SEARCH_RESPONSE)

        await client.get_clipped_coupons(limit=10)

        filters = calls[0][1]["searchRequests"][0]["filters"]
        assert filters["clippedStatus"] == "CLIPPED"
        assert calls[0][1]["limit"] == 10

    @pytest.mark.asyncio
    async def test_error_is_reported_not_swallowed(self, client, bearer):
        import texas_grocery_mcp.clients.graphql as gql
        from texas_grocery_mcp.tools.coupon import _with_error

        _, replies = bearer
        replies.append(gql.GraphQLError([{"message": "PersistedQueryNotFound: ..."}]))

        result = await client.get_coupons(search_query="milk")

        assert result.coupons == [] and "PersistedQueryNotFound" in (result.error or "")
        response = _with_error({"coupons": []}, result)
        assert response["error"] is True
        assert "PersistedQueryNotFound" in response["message"]


class TestCouponClip:
    @pytest.mark.asyncio
    async def test_clip_success_returns_description(self, client, bearer):
        calls, replies = bearer
        replies.append({"clip": {"id": 1, "clippedStatus": "CLIPPED", "description": "Free X"}})

        result = await client.clip_coupon(1)

        assert calls[0][:2] == ("CouponClip", {"userIsLoggedIn": True, "id": 1})
        assert result == {
            "success": True,
            "coupon_id": 1,
            "message": "Coupon clipped successfully!",
            "description": "Free X",
        }

    @pytest.mark.asyncio
    async def test_clip_not_clipped_is_an_error(self, client, bearer):
        _, replies = bearer
        replies.append({"clip": {"id": 1, "clippedStatus": "UNCLIPPED"}})

        result = await client.clip_coupon(1)

        assert result["error"] is True and result["code"] == "CLIP_FAILED"


class TestAddToCartFallback:
    """The app's addItemToCartV2 and the website's cartItemV2 take different variables."""

    @pytest.fixture(autouse=True)
    def tokens(self, monkeypatch, client):
        import texas_grocery_mcp.clients.graphql as gql
        from texas_grocery_mcp.auth import oauth

        monkeypatch.setattr(oauth, "ensure_access_token", lambda auth_dir: "tok")
        monkeypatch.setattr(gql, "_BEARER_PQ_RETRY_DELAY_S", 0)
        monkeypatch.setattr(client, "_bearer_available", lambda: True)

    @pytest.mark.asyncio
    @respx.mock
    async def test_website_hash_gets_website_variables(self, client):
        import texas_grocery_mcp.clients.graphql as gql

        sent: list[dict] = []
        replies = [PQNF, {"data": {"addItemToCartV2": {"id": "CART", "itemCount": 2}}}]

        def answer(request):
            sent.append(json.loads(request.content))
            return Response(200, json=replies.pop(0))

        respx.post(MOBILE).mock(side_effect=answer)

        result = await client.add_to_cart(product_id="16068057", sku_id="19787008233", quantity=2)

        assert result == {"addItemToCartV2": {"id": "CART", "itemCount": 2}}
        app, web = sent
        assert app["operationName"] == "addItemToCartV2"
        assert app["variables"] == {
            "includeTax": False,
            "isAuthenticated": True,
            "parentOrderId": None,
            "productId": "16068057",
            "quantity": 2,
            "skuId": "19787008233",
        }
        assert web["operationName"] == "cartItemV2"
        assert web["extensions"]["persistedQuery"]["sha256Hash"] == (
            gql.DEFAULT_PERSISTED_QUERIES["cartItemV2"]
        )
        # Shape captured from www.heb.com (2026-12-01).
        assert web["variables"] == {
            "userIsLoggedIn": True,
            "productId": "16068057",
            "skuId": "19787008233",
            "quantity": 2,
        }
