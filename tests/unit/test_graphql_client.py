"""Tests for HEB GraphQL client."""

import pytest
import respx
from httpx import Response

from texas_grocery_mcp.clients.graphql import (
    KNOWN_STORES,
    PERSISTED_QUERIES,
    GraphQLError,
    HEBGraphQLClient,
)


@pytest.fixture
def client():
    """Create test client."""
    return HEBGraphQLClient()


@pytest.mark.asyncio
@respx.mock
async def test_search_stores_returns_result_with_geocoding(client):
    """Should return StoreSearchResult with geocoding info."""
    # Mock the geocoding service
    from unittest.mock import AsyncMock, patch

    from texas_grocery_mcp.services.geocoding import GeocodingResult

    mock_geocoding_result = GeocodingResult(
        latitude=30.2672,
        longitude=-97.7431,
        city="Austin",
        state="TX",
        postcode="78701",
        display_name="Austin, TX, USA",
    )

    # Mock HEB store search API response
    mock_store_response = {
        "data": {
            "storeSearch": {
                "stores": [
                    {
                        "id": "100",
                        "name": "Austin H-E-B",
                        "address1": "123 Congress Ave",
                        "city": "Austin",
                        "state": "TX",
                        "postalCode": "78701",
                        "phone": "(512) 555-0100",
                        "latitude": 30.27,
                        "longitude": -97.74,
                    }
                ]
            }
        }
    }

    respx.post("https://www.heb.com/graphql").mock(
        return_value=Response(200, json=mock_store_response)
    )

    with patch("texas_grocery_mcp.clients.graphql.GeocodingService") as mock_geo_class:
        mock_geo_service = AsyncMock()
        mock_geo_service.geocode = AsyncMock(return_value=mock_geocoding_result)
        mock_geo_service.close = AsyncMock()
        mock_geo_class.return_value = mock_geo_service

        result = await client.search_stores(address="Austin, TX", radius_miles=10)

        # Should return StoreSearchResult
        assert result.count == 1
        assert len(result.stores) == 1
        assert result.stores[0].store_id == "100"
        assert result.stores[0].name == "Austin H-E-B"

        # Should include geocoded info
        assert result.geocoded is not None
        assert result.geocoded.latitude == 30.2672
        assert result.geocoded.display_name == "Austin, TX, USA"

        # Should include attempts
        assert len(result.attempts) >= 1


@pytest.mark.asyncio
@respx.mock
async def test_execute_store_search_uses_store_picker_search(client):
    """StoreSearch was retired; the store picker's op takes only address + Int radius."""
    import json

    # Trimmed from a real StorePickerSearch response (2026-12-01).
    real_response = {
        "data": {
            "searchStoresByAddress": {
                "stores": [
                    {
                        "distanceMiles": 2.7615362816141475,
                        "store": {
                            "storeNumber": 808,
                            "name": "H-E-B Melissa",
                            "address": {
                                "streetAddress": "1230 CENTRAL EXPRESSWAY",
                                "locality": "MELISSA",
                                "region": "TX",
                                "postalCode": "75454",
                                "__typename": "PostalAddress",
                            },
                            "__typename": "Store",
                            "latitude": 33.26765,
                            "longitude": -96.59278,
                        },
                        "__typename": "StoreResult",
                    }
                ],
                "__typename": "StoreSearchResponse",
            }
        }
    }
    route = respx.post("https://www.heb.com/graphql").mock(
        return_value=Response(200, json=real_response)
    )

    stores = await client._execute_store_search("75454", 25.0)  # float in, Int out

    sent = json.loads(route.calls.last.request.content)
    assert sent["operationName"] == "StorePickerSearch"
    assert sent["variables"] == {"address": "75454", "radius": 25}
    assert isinstance(sent["variables"]["radius"], int)
    assert sent["extensions"]["persistedQuery"]["sha256Hash"] == PERSISTED_QUERIES[
        "StorePickerSearch"
    ]

    assert len(stores) == 1
    store = stores[0]
    assert store.store_id == "808"
    assert store.name == "H-E-B Melissa"
    assert store.address == "1230 CENTRAL EXPRESSWAY, MELISSA, TX 75454"
    assert store.latitude == 33.26765
    assert store.distance_miles == pytest.approx(2.76, abs=0.01)


def test_retired_store_search_op_is_gone():
    from texas_grocery_mcp.clients.graphql import DEFAULT_PERSISTED_QUERIES

    assert "StoreSearch" not in DEFAULT_PERSISTED_QUERIES
    assert len(DEFAULT_PERSISTED_QUERIES["StorePickerSearch"]) == 64


def _picker_store(number, name, distance, fulfillments=None, timeslot=None):
    """A StoreResult in the shape both store-picker ops return (2026-12-01)."""
    store = {
        "storeNumber": number,
        "name": name,
        "address": {
            "streetAddress": "1 MAIN ST",
            "locality": "MELISSA",
            "region": "TX",
            "postalCode": "75454",
        },
        "latitude": 33.26,
        "longitude": -96.59,
    }
    if fulfillments is not None:
        store["storeFulfillments"] = [{"name": n} for n in fulfillments]
    result = {"distanceMiles": distance, "store": store}
    if timeslot is not None:
        result["nextAvailableTimeslot"] = timeslot
    return result


class TestStoreSearchDetails:
    """search_stores fills in what StorePickerSearch no longer returns."""

    @pytest.fixture
    def geocoded(self):
        from unittest.mock import AsyncMock, patch

        from texas_grocery_mcp.services.geocoding import GeocodingResult, GeocodingService

        geo = GeocodingResult(
            latitude=33.2890042,
            longitude=-96.5632525,
            city="Melissa",
            state="TX",
            postcode="75454",
            display_name="Melissa, TX",
        )
        with patch("texas_grocery_mcp.clients.graphql.GeocodingService") as cls:
            service = AsyncMock()
            service.geocode = AsyncMock(return_value=geo)
            cls.return_value = service
            cls.haversine_miles = GeocodingService.haversine_miles  # keep real distances
            yield

    @staticmethod
    def _route(picker_stores, nearby):
        """Mock the graphql endpoint, answering by operationName; record requests."""
        import json

        sent = []

        def answer(request):
            body = json.loads(request.content)
            sent.append(body)
            if body["operationName"] == "StorePickerSearch":
                return Response(
                    200, json={"data": {"searchStoresByAddress": {"stores": picker_stores}}}
                )
            return nearby

        respx.post("https://www.heb.com/graphql").mock(side_effect=answer)
        return sent

    @pytest.mark.asyncio
    @respx.mock
    async def test_fills_fulfillment_services_and_timeslot(self, client, geocoded):
        sent = self._route(
            [
                _picker_store(808, "H-E-B Melissa", 2.76),
                _picker_store(794, "H-E-B McKinney", 12.6),
                _picker_store(999, "Not In Nearby", 9.0),
            ],
            Response(
                200,
                json={
                    "data": {
                        "searchStoresByNearbyStore": {
                            "stores": [
                                _picker_store(
                                    808,
                                    "H-E-B Melissa",
                                    0,
                                    ["CURBSIDE_PICKUP", "ALCOHOL_DELIVERY"],
                                    {
                                        "fetched": True,
                                        "timeslot": "2026-12-01T20:00:00.000Z",
                                        "allTimeslotsFull": False,
                                    },
                                ),
                                _picker_store(
                                    794,
                                    "H-E-B McKinney",
                                    10.0,
                                    ["PICK_UP_IN_STORE"],
                                    {"fetched": True, "timeslot": "x", "allTimeslotsFull": True},
                                ),
                            ]
                        }
                    }
                },
            ),
        )

        result = await client.search_stores(address="75454", radius_miles=10)

        nearby_req = [b for b in sent if b["operationName"] == "SearchStoresByNearbyStore"]
        assert len(nearby_req) == 1
        # centered on the nearest result; radius covers 10 mi + its 2.76 mi
        assert nearby_req[0]["variables"] == {"nearbyStoreId": 808, "radius": 13}
        assert nearby_req[0]["extensions"]["persistedQuery"]["sha256Hash"] == PERSISTED_QUERIES[
            "SearchStoresByNearbyStore"
        ]

        by_id = {s.store_id: s for s in result.stores}
        melissa = by_id["808"]
        assert melissa.supports_curbside is True
        assert melissa.supports_delivery is True
        assert melissa.services == ["ALCOHOL_DELIVERY", "CURBSIDE_PICKUP"]
        assert melissa.next_available_timeslot == "2026-12-01T20:00:00.000Z"
        assert melissa.phone is None

        mckinney = by_id["794"]
        assert mckinney.supports_curbside is False  # in-store pickup only
        assert mckinney.supports_delivery is False
        assert mckinney.next_available_timeslot is None  # all slots full

        missing = by_id["999"]  # left out of the nearby results: defaults kept
        assert missing.supports_curbside is True
        assert missing.services == []
        assert missing.next_available_timeslot is None

    @pytest.mark.asyncio
    @respx.mock
    async def test_details_failure_keeps_results_and_skips_self_heal(
        self, client, geocoded, monkeypatch
    ):
        from unittest.mock import AsyncMock

        self_heal = AsyncMock(return_value=True)
        monkeypatch.setattr(client, "_try_self_heal", self_heal)
        self._route(
            [_picker_store(808, "H-E-B Melissa", 2.76)],
            Response(200, json={"errors": [{"message": "PersistedQueryNotFound"}]}),
        )

        result = await client.search_stores(address="75454", radius_miles=10)

        assert [s.store_id for s in result.stores] == ["808"]
        assert result.stores[0].supports_curbside is True  # parser default
        assert result.stores[0].services == []
        assert result.error is None
        self_heal.assert_not_called()

    def test_next_timeslot(self, client):
        ok = {"fetched": True, "timeslot": "2026-12-01T20:00:00.000Z", "allTimeslotsFull": False}
        assert client._next_timeslot({"nextAvailableTimeslot": ok}) == ok["timeslot"]
        for slot in (
            {**ok, "allTimeslotsFull": True},
            {**ok, "fetched": False},
            {**ok, "timeslot": ""},
            None,
            "nope",
        ):
            assert client._next_timeslot({"nextAvailableTimeslot": slot}) is None
        assert client._next_timeslot({}) is None


@pytest.mark.asyncio
@respx.mock
async def test_typeahead_success(client):
    """Should parse typeahead response."""
    mock_response = {
        "data": {
            "typeaheadContent": {
                "verticalStack": [
                    {
                        "terms": ["Milk", "Milk 2%", "Whole milk"],
                        "__typename": "TypeaheadTypingSuggestedSearches",
                    }
                ],
                "__typename": "TypeaheadContentResponse",
            }
        }
    }

    respx.post("https://www.heb.com/graphql").mock(return_value=Response(200, json=mock_response))

    suggestions = await client.get_typeahead("milk")

    assert len(suggestions) == 3
    assert "Milk" in suggestions
    assert "Milk 2%" in suggestions


@pytest.mark.asyncio
@respx.mock
async def test_search_products_uses_typeahead(client, monkeypatch):
    """Should use typeahead for product search."""
    # Mock as not authenticated to force typeahead fallback
    monkeypatch.setattr(
        "texas_grocery_mcp.clients.graphql.is_authenticated",
        lambda: False,
    )

    mock_response = {
        "data": {
            "typeaheadContent": {
                "verticalStack": [
                    {
                        "terms": ["Milk", "Milk 2%"],
                        "__typename": "TypeaheadTypingSuggestedSearches",
                    }
                ],
                "__typename": "TypeaheadContentResponse",
            }
        }
    }

    respx.post("https://www.heb.com/graphql").mock(return_value=Response(200, json=mock_response))

    result = await client.search_products(query="milk", store_id="590")

    # Products are created from typeahead suggestions
    assert result.count == 2
    assert result.products[0].name == "Milk"
    assert result.products[0].price == 0.0  # Price not available from typeahead
    assert result.data_source == "typeahead_suggestions"
    assert result.authenticated is False


@pytest.mark.asyncio
@respx.mock
async def test_get_categories_success(client):
    """Should parse shop navigation response."""
    mock_response = {
        "data": {
            "shopNavigation": [
                {
                    "id": "490020",
                    "displayName": "Fruit & vegetables",
                    "href": "/category/shop/fruit-vegetables/2863/490020",
                    "subCategories": [
                        {"id": "sub1", "displayName": "Fresh Fruit"},
                    ],
                }
            ]
        }
    }

    respx.post("https://www.heb.com/graphql").mock(return_value=Response(200, json=mock_response))

    categories = await client.get_categories()

    assert len(categories) == 1
    assert categories[0]["name"] == "Fruit & vegetables"
    assert len(categories[0]["subcategories"]) == 1


@pytest.mark.asyncio
@respx.mock
async def test_handles_graphql_error(client):
    """Should raise on GraphQL errors in persisted queries."""
    mock_response = {
        "errors": [{"message": "Invalid query"}],
        "data": None,
    }

    respx.post("https://www.heb.com/graphql").mock(return_value=Response(200, json=mock_response))

    # Test the underlying method directly (get_typeahead catches errors)
    with pytest.raises(GraphQLError, match="Invalid query"):
        await client._execute_persisted_query(
            "typeaheadContent",
            {"term": "test", "searchMode": "MAIN_SEARCH"},
        )


@pytest.mark.asyncio
@respx.mock
async def test_persisted_query_not_found_error(client):
    """Should raise PersistedQueryNotFoundError when hash is invalid.

    The fork adds self-heal-on-stale-hash: on PersistedQueryNotFound,
    the client invokes hash_rediscover to refresh the hash and retries
    once. This test asserts the error STILL propagates when rediscovery
    can't recover (returns empty), so we mock the rediscovery call.
    Live Playwright must NOT be invoked in unit tests.
    """
    from unittest.mock import AsyncMock, patch

    mock_response = {
        "errors": [
            {
                "message": "PersistedQueryNotFound",
                "extensions": {"code": "PERSISTED_QUERY_NOT_FOUND"},
            }
        ],
        "data": None,
    }

    respx.post("https://www.heb.com/graphql").mock(return_value=Response(200, json=mock_response))

    from texas_grocery_mcp.clients.graphql import PersistedQueryNotFoundError

    with (
        patch(
            "texas_grocery_mcp.clients.hash_rediscover.rediscover_hashes",
            AsyncMock(return_value={}),
        ),
        pytest.raises(PersistedQueryNotFoundError),
    ):
        await client._execute_persisted_query(
            "typeaheadContent",
            {"term": "test", "searchMode": "MAIN_SEARCH"},
        )


def test_known_stores_exist():
    """Should have known stores configured."""
    assert len(KNOWN_STORES) >= 1
    for store_id, store in KNOWN_STORES.items():
        assert store.store_id == store_id
        assert store.name is not None
        assert store.address is not None


def test_persisted_queries_exist():
    """Should have persisted query hashes configured."""
    expected_queries = ["ShopNavigation", "typeaheadContent", "cartEstimated"]
    for query in expected_queries:
        assert query in PERSISTED_QUERIES
        assert len(PERSISTED_QUERIES[query]) == 64  # SHA-256 is 64 hex chars


def test_client_has_throttlers():
    """Should initialize with SSR and GraphQL throttlers."""
    client = HEBGraphQLClient()

    # Should have SSR throttler
    assert hasattr(client, "_ssr_throttler")
    assert client._ssr_throttler is not None
    assert client._ssr_throttler.config.max_concurrent == 3  # default

    # Should have GraphQL throttler
    assert hasattr(client, "_graphql_throttler")
    assert client._graphql_throttler is not None
    assert client._graphql_throttler.config.max_concurrent == 5  # default


def test_client_throttlers_use_settings(monkeypatch):
    """Should configure throttlers from settings."""
    # Set environment variables FIRST
    monkeypatch.setenv("MAX_CONCURRENT_SSR_SEARCHES", "7")
    monkeypatch.setenv("MAX_CONCURRENT_GRAPHQL", "10")
    monkeypatch.setenv("THROTTLING_ENABLED", "false")

    # Then reload config module to pick up new env vars
    import importlib

    import texas_grocery_mcp.utils.config as config_module

    importlib.reload(config_module)

    # Also reload the graphql module so it uses fresh settings
    import texas_grocery_mcp.clients.graphql as graphql_module

    importlib.reload(graphql_module)

    try:
        client = graphql_module.HEBGraphQLClient()

        assert client._ssr_throttler.config.max_concurrent == 7
        assert client._graphql_throttler.config.max_concurrent == 10
        assert client._ssr_throttler.config.enabled is False
        assert client._graphql_throttler.config.enabled is False
    finally:
        # Restore modules to original state
        importlib.reload(config_module)
        importlib.reload(graphql_module)


def test_parse_store_result_with_curbside_support():
    """Should parse storeFulfillments and set supports_curbside=True."""
    client = HEBGraphQLClient()

    # Store with curbside/pickup fulfillment (actual API format)
    store_result = {
        "distanceMiles": 0.83,
        "store": {
            "storeNumber": 699,
            "name": "Nogalitos H-E-B",
            "address": {
                "streetAddress": "1601 NOGALITOS",
                "locality": "SAN ANTONIO",
                "region": "TX",
                "postalCode": "78204-2427",
            },
            "latitude": 29.3978,
            "longitude": -98.5150,
            "storeFulfillments": [
                {"name": "ALCOHOL_DELIVERY", "__typename": "FulfillmentChannel"},
                {"name": "CURBSIDE_DELIVERY", "__typename": "FulfillmentChannel"},
                {"name": "CURBSIDE_PICKUP", "__typename": "FulfillmentChannel"},
                {"name": "PICK_UP_IN_STORE", "__typename": "FulfillmentChannel"},
            ],
        },
    }

    store = client._parse_store_result(store_result)

    assert store is not None
    assert store.store_id == "699"
    assert store.supports_curbside is True
    assert store.supports_delivery is True  # ALCOHOL_DELIVERY counts


def test_parse_store_result_without_curbside_support():
    """Should set supports_curbside=False when store is in-store only."""
    client = HEBGraphQLClient()

    # Store without curbside (in-store only) - actual API format
    store_result = {
        "distanceMiles": 1.1,
        "store": {
            "storeNumber": 718,
            "name": "South Flores Market H-E-B",
            "address": {
                "streetAddress": "516 S FLORES STREET",
                "locality": "SAN ANTONIO",
                "region": "TX",
                "postalCode": "78204-1217",
            },
            "latitude": 29.4195,
            "longitude": -98.4939,
            "storeFulfillments": [
                {"name": "PICK_UP_IN_STORE", "__typename": "FulfillmentChannel"},
            ],
        },
    }

    store = client._parse_store_result(store_result)

    assert store is not None
    assert store.store_id == "718"
    assert store.supports_curbside is False
    assert store.supports_delivery is False


def test_parse_store_result_missing_fulfillment_defaults_true():
    """Should default supports_curbside=True when fulfillmentChannels missing."""
    client = HEBGraphQLClient()

    # Store without fulfillmentChannels field (legacy API response)
    store_result = {
        "distanceMiles": 2.5,
        "store": {
            "storeNumber": "737",
            "name": "The Heights H-E-B",
            "address": {
                "streetAddress": "2300 N. SHEPHERD DR.",
                "locality": "HOUSTON",
                "region": "TX",
                "postalCode": "77008",
            },
            "latitude": 29.8028,
            "longitude": -95.4103,
            # No fulfillmentChannels field
        },
    }

    store = client._parse_store_result(store_result)

    assert store is not None
    # Default to True when field is missing (most stores support curbside)
    assert store.supports_curbside is True
    assert store.supports_delivery is False  # Delivery still defaults False


@pytest.mark.asyncio
@respx.mock
async def test_select_store_verifies_actual_change():
    """select_store should verify the store actually changed via get_cart."""
    client = HEBGraphQLClient()

    from unittest.mock import AsyncMock, MagicMock, patch

    # Mock the mutation response (empty but not error)
    mock_mutation_response = {"data": {"selectPickupFulfillment": {}}}

    # Mock the cart response that shows the store actually changed
    mock_cart_response = {"data": {"cartV2": {"fulfillment": {"store": {"id": "699"}}}}}

    with patch.object(client, "_get_authenticated_client") as mock_get_auth:
        mock_auth_client = MagicMock()

        # Track which call we're on (mutation vs cart)
        call_count = [0]

        def mock_post(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                # First call is the mutation
                return MagicMock(
                    json=MagicMock(return_value=mock_mutation_response),
                    raise_for_status=MagicMock(),
                )
            else:
                # Second call is get_cart for verification
                return MagicMock(
                    json=MagicMock(return_value=mock_cart_response),
                    raise_for_status=MagicMock(),
                )

        mock_auth_client.post = AsyncMock(side_effect=mock_post)
        mock_get_auth.return_value = mock_auth_client

        result = await client.select_store("699")

        # Should report success=True when verified
        assert result.get("success") is True
        assert result.get("store_id") == "699"
        assert result.get("verified") is True


@pytest.mark.asyncio
@respx.mock
async def test_select_store_detects_verification_failure():
    """select_store should detect when store didn't actually change."""
    client = HEBGraphQLClient()

    from unittest.mock import AsyncMock, MagicMock, patch

    # Mock the mutation response (appears successful)
    mock_mutation_response = {"data": {"selectPickupFulfillment": {}}}

    # Mock the cart response showing store DIDN'T change (cart conflict scenario)
    mock_cart_response = {
        "data": {
            "cartV2": {
                "fulfillment": {
                    "store": {
                        "id": "737"  # Different store - change didn't happen
                    }
                }
            }
        }
    }

    with patch.object(client, "_get_authenticated_client") as mock_get_auth:
        mock_auth_client = MagicMock()

        call_count = [0]

        def mock_post(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                return MagicMock(
                    json=MagicMock(return_value=mock_mutation_response),
                    raise_for_status=MagicMock(),
                )
            else:
                return MagicMock(
                    json=MagicMock(return_value=mock_cart_response),
                    raise_for_status=MagicMock(),
                )

        mock_auth_client.post = AsyncMock(side_effect=mock_post)
        mock_get_auth.return_value = mock_auth_client

        result = await client.select_store("699")

        # Should report error because verification failed
        assert result.get("error") is True
        assert result.get("code") == "CART_CONFLICT"
        assert result.get("expected_store") == "699"
        assert result.get("actual_store") == "737"


@pytest.mark.asyncio
@respx.mock
async def test_select_store_reports_error_on_graphql_error():
    """select_store should report error when GraphQL returns errors."""
    client = HEBGraphQLClient()

    from unittest.mock import AsyncMock, MagicMock, patch

    from texas_grocery_mcp.clients.graphql import GraphQLError

    with patch.object(client, "_get_authenticated_client") as mock_get_auth:
        mock_auth_client = MagicMock()

        # Simulate GraphQL error being raised
        async def raise_graphql_error(*args, **kwargs):
            raise GraphQLError([{"message": "Store not found"}])

        mock_auth_client.post = AsyncMock(side_effect=raise_graphql_error)
        mock_get_auth.return_value = mock_auth_client

        # Use a valid numeric store_id to avoid INVALID_STORE_ID error
        result = await client.select_store("999")

        # Should report error
        assert result.get("error") is True
        assert result.get("code") == "STORE_CHANGE_FAILED"


@pytest.mark.asyncio
async def test_select_store_handles_invalid_store_id():
    """select_store should handle non-numeric store IDs gracefully."""
    client = HEBGraphQLClient()

    from unittest.mock import MagicMock, patch

    with patch.object(client, "_get_authenticated_client") as mock_get_auth:
        mock_auth_client = MagicMock()
        mock_get_auth.return_value = mock_auth_client

        result = await client.select_store("invalid_id")

        # Should report INVALID_STORE_ID error
        assert result.get("error") is True
        assert result.get("code") == "INVALID_STORE_ID"


@pytest.mark.asyncio
async def test_pickup_search_reports_availability_and_location(client, monkeypatch):
    from unittest.mock import AsyncMock

    pickup = {"id": "402", "productAvailability": ["CURBSIDE_PICKUP"]}
    delivery = {"id": "401", "productAvailability": ["DELIVERY"]}
    product = {"displayName": "White Rice", "productId": "123"}
    items = [
        {
            **product,
            "skus": [delivery, pickup],
            "isAvailableForCheckout": True,
            "productLocation": {"location": "Aisle 7"},
        },
        {**product, "skus": [delivery], "isAvailableForCheckout": True},
        {**product, "skus": [pickup], "isAvailableForCheckout": False},
        {**product, "skus": [pickup]},
    ]
    data = {
        "productSearchPageV2": {
            "layout": {"visualComponents": [{"__typename": "SearchGridV2", "items": items}]}
        }
    }
    monkeypatch.setattr(client, "_bearer_available", lambda: True)
    monkeypatch.setattr(client, "_execute_bearer_query", AsyncMock(return_value=data))

    result = await client.search_products("rice & beans", "808")

    assert result.authenticated is True
    assert result.search_url == "https://www.heb.com/search?q=rice+%26+beans"
    assert [product.available for product in result.products] == [True, False, False, False]
    assert result.products[0].sku == "402"
    assert result.products[0].aisle == "Aisle 7"
    assert result.products[1].aisle is None


@pytest.mark.asyncio
async def test_product_details_keep_store_location_and_availability(client, monkeypatch):
    from unittest.mock import AsyncMock

    product = {
        "displayName": "White Rice",
        "productId": "123",
        "skus": [{"id": "402", "productAvailability": ["CURBSIDE_PICKUP"]}],
        "inventory": {"inventoryState": "IN_STOCK"},
        "aisleBayDetails": {"description": "Aisle 7"},
    }
    monkeypatch.setattr(client, "_bearer_available", lambda: True)
    monkeypatch.setattr(
        client,
        "_execute_bearer_query",
        AsyncMock(return_value={"productDetailsPage": {"product": product}}),
    )

    details = await client.get_product_details("123", "808")

    assert details is not None
    assert details.store_id == 808
    assert details.available is True
    assert details.location == "Aisle 7"


# --- order history (mobile/bearer) ------------------------------------------


@pytest.mark.asyncio
async def test_get_order_history_maps_and_dedupes(client, monkeypatch):
    """Should merge ACTIVE+COMPLETED, dedupe by orderId, and flatten each order."""
    from unittest.mock import AsyncMock

    history_data = {
        "orderHistory": {
            "orders": [
                {
                    "orderId": "HEB123",
                    "status": "COMPLETED",
                    "fulfillmentType": "PICKUP",
                    "store": {"name": "Leander H-E-B"},
                    "orderTimeslot": {
                        "startTime": "2026-05-20T12:00:00Z",
                        "endTime": "2026-05-20T12:30:00Z",
                        "formattedDate": "May 20",
                    },
                    "totalPrice": {"formattedAmount": "$42.50"},
                    "productCount": 7,
                }
            ]
        }
    }
    monkeypatch.setattr(client, "_bearer_available", lambda: True)
    # Same payload for both status calls -> dedupe to a single order.
    monkeypatch.setattr(client, "_execute_bearer_query", AsyncMock(return_value=history_data))

    result = await client.get_order_history()

    assert result["count"] == 1
    order = result["orders"][0]
    assert order["order_id"] == "HEB123"
    assert order["status"] == "COMPLETED"
    assert order["store"] == "Leander H-E-B"
    assert order["total"] == "$42.50"
    assert order["item_count"] == 7
    assert order["date"] == "May 20"


@pytest.mark.asyncio
async def test_get_order_history_requires_bearer(client, monkeypatch):
    """Without bearer tokens it returns an honest auth error, not a crash."""
    monkeypatch.setattr(client, "_bearer_available", lambda: False)
    result = await client.get_order_history()
    assert result["error"] is True
    assert result["code"] == "NOT_AUTHENTICATED"
    assert result["orders"] == []


@pytest.mark.asyncio
async def test_get_order_details_maps_items_and_totals(client, monkeypatch):
    """Should flatten line items + subtotal/tax/total from orderDetails."""
    from unittest.mock import AsyncMock

    details_data = {
        "orderDetails": {
            "orderId": "HEB123",
            "status": "COMPLETED",
            "fulfillmentType": "PICKUP",
            "orderPlacedOnDateTime": "2026-05-19T10:00:00Z",
            "store": {"name": "Leander H-E-B"},
            "orderTimeslot": {
                "startDateTime": "2026-05-20T12:00:00Z",
                "endDateTime": "2026-05-20T12:30:00Z",
                "formattedDate": "May 20",
            },
            "priceDetails": {
                "subtotal": {"formattedAmount": "$40.00"},
                "tax": {"formattedAmount": "$2.50"},
                "total": {"formattedAmount": "$42.50"},
            },
            "orderItems": [
                {
                    "quantity": 2,
                    "product": {"id": "p1", "fullDisplayName": "H-E-B Whole Milk"},
                    "totalUnitPrice": {"amount": 8.62, "formattedAmount": "$8.62"},
                }
            ],
        }
    }
    monkeypatch.setattr(client, "_bearer_available", lambda: True)
    monkeypatch.setattr(client, "_execute_bearer_query", AsyncMock(return_value=details_data))

    result = await client.get_order_details("HEB123")

    assert result["order_id"] == "HEB123"
    assert result["subtotal"] == "$40.00"
    assert result["tax"] == "$2.50"
    assert result["total"] == "$42.50"
    assert result["item_count"] == 1
    item = result["items"][0]
    assert item["name"] == "H-E-B Whole Milk"
    assert item["product_id"] == "p1"
    assert item["quantity"] == 2
    assert item["price"] == "$8.62"


@pytest.mark.asyncio
async def test_get_order_details_not_found(client, monkeypatch):
    """An empty/missing order object yields a NOT_FOUND error."""
    from unittest.mock import AsyncMock

    monkeypatch.setattr(client, "_bearer_available", lambda: True)
    monkeypatch.setattr(client, "_execute_bearer_query", AsyncMock(return_value={}))
    result = await client.get_order_details("HEBZZZ")
    assert result["error"] is True
    assert result["code"] == "NOT_FOUND"


class TestBearerHashFallback:
    """HEB's persisted-query hashes act like a per-server APQ cache.

    A hash may be 'not found' on one request and fine on the next, and the
    website's hash for the same query (kept warm by web traffic) works on the
    mobile endpoint too. _execute_bearer_query tries both, in rounds.
    """

    MOBILE = "https://api-edge.heb-ecom-api.hebdigital-prd.com/graphql"
    PQNF = {"errors": [{"message": "PersistedQueryNotFound"}]}

    @pytest.fixture(autouse=True)
    def bearer(self, monkeypatch):
        import texas_grocery_mcp.clients.graphql as gql
        from texas_grocery_mcp.auth import oauth

        monkeypatch.setattr(oauth, "ensure_access_token", lambda auth_dir: "tok")
        monkeypatch.setattr(gql, "_BEARER_PQ_RETRY_DELAY_S", 0)

    def _route(self, *responses):
        import json

        sent: list[dict] = []
        queue = list(responses)

        def answer(request):
            sent.append(json.loads(request.content))
            assert request.headers["authorization"] == "Bearer tok"
            return Response(200, json=queue.pop(0))

        respx.post(self.MOBILE).mock(side_effect=answer)
        return sent

    @pytest.mark.asyncio
    @respx.mock
    async def test_stale_app_hash_falls_back_to_website_hash(self, client):
        from texas_grocery_mcp.clients.graphql import MOBILE_OPS

        slots = {"data": {"listPickupTimeslotsV2": {"slotsByDay": []}}}
        sent = self._route(self.PQNF, slots)

        data = await client._execute_bearer_query("listPickupTimeslotsV2", {"storeNumber": 808})

        assert data == slots["data"]
        assert [b["extensions"]["persistedQuery"]["sha256Hash"] for b in sent] == [
            MOBILE_OPS["listPickupTimeslotsV2"][1],
            PERSISTED_QUERIES["listPickupTimeslotsV2"],
        ]
        assert all(b["variables"] == {"storeNumber": 808} for b in sent)

    @pytest.mark.asyncio
    @respx.mock
    async def test_cart_falls_back_to_website_query_name(self, client):
        cart = {"data": {"cartV2": {"id": "C1", "itemCount": 1}}}
        sent = self._route(self.PQNF, cart)

        data = await client._execute_bearer_query("cartEstimated", {"includeTax": False})

        assert data["cartV2"]["id"] == "C1"
        assert [b["operationName"] for b in sent] == ["cartV2", "cartEstimated"]
        assert sent[1]["extensions"]["persistedQuery"]["sha256Hash"] == PERSISTED_QUERIES[
            "cartEstimated"
        ]

    @pytest.mark.asyncio
    @respx.mock
    async def test_retries_a_round_when_every_hash_misses(self, client):
        orders = {"data": {"orderHistory": {"orders": []}}}
        # orderHistory has no website hash: one candidate, so round 2 is the retry.
        sent = self._route(self.PQNF, orders)

        data = await client._execute_bearer_query("orderHistory", {})

        assert data == orders["data"]
        assert len(sent) == 2

    @pytest.mark.asyncio
    @respx.mock
    async def test_gives_up_with_actionable_error(self, client):
        import texas_grocery_mcp.clients.graphql as gql

        sent = self._route(*([self.PQNF] * 10))

        # gql.GraphQLError, not the top-level import: another test reloads the module.
        with pytest.raises(gql.GraphQLError, match="capture_session.py"):
            await client._execute_bearer_query("orderHistory", {})

        assert len(sent) == gql._BEARER_PQ_ROUNDS  # 1 candidate x rounds
        assert client.circuit_breaker._failure_count == 1  # one failure, not one per miss

    @pytest.mark.asyncio
    @respx.mock
    async def test_other_errors_are_not_retried(self, client):
        import texas_grocery_mcp.clients.graphql as gql

        sent = self._route({"errors": [{"message": "Variable $storeNumber is required"}]})

        with pytest.raises(gql.GraphQLError, match="storeNumber"):
            await client._execute_bearer_query("listPickupTimeslotsV2", {})

        assert len(sent) == 1

    def test_candidates_skip_duplicates(self, monkeypatch):
        import texas_grocery_mcp.clients.graphql as gql

        monkeypatch.setattr(gql.PERSISTED_QUERIES, "get", lambda op, default=None: "same")
        assert HEBGraphQLClient._bearer_hash_candidates("webOp", "appOp", "same") == [
            ("appOp", "same")
        ]
