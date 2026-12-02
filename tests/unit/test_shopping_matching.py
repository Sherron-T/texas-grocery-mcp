"""Product matching in shopping_plan, and session_status with app tokens."""

import time
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from texas_grocery_mcp.auth import oauth
from texas_grocery_mcp.models.product import Product, ProductSearchResult
from texas_grocery_mcp.tools import shopping

RECOMMEND_AT = 0.58  # shopping_plan's threshold for an automatic recommendation
NO_DIET = {"status": "compatible", "message": ""}


def score(ingredient: str, name: str, **fields) -> dict:
    item = shopping.ShoppingIngredient(ingredient=ingredient, **fields)
    product = Product(sku="1", product_id="2", name=name, price=1.0, available=True)
    search = ProductSearchResult(
        products=[product], count=1, query=ingredient, store_id="808", data_source="bearer"
    )
    return shopping._score_product(item, product, search, NO_DIET, ingredient)


@pytest.mark.parametrize(
    ("ingredient", "product"),
    [
        ("egg", "H-E-B Grade A Large Eggs, 12 ct"),
        ("eggs", "H-E-B Grade A Large Eggs, 12 ct"),
        ("carrot", "Fresh Carrots, 1 lb"),
        ("tomatoes", "Fresh Roma Tomato"),
        ("cookie", "H-E-B Bakery Cookies, 12 ct"),
        ("cherry", "Fresh Red Cherries"),
        ("radish", "Fresh Radishes, 1 bunch"),
        ("rice", "Hill Country Fare Long Grain White Rice, 5 lb"),
        ("tuna", "H-E-B Chunk Light Tuna in Water, 5 oz"),
        ("scallions", "Fresh Green Onions"),
    ],
)
def test_singular_plural_and_plain_matches_can_be_recommended(ingredient, product):
    assert score(ingredient, product)["match_score"] >= RECOMMEND_AT


@pytest.mark.parametrize(
    ("ingredient", "product"),
    [
        ("rice", "Kellogg's Rice Krispies Cereal, 12 oz"),
        ("rice", "Marukan Rice Vinegar"),
        ("milk", "Hershey's Milk Chocolate Bar"),
    ],
)
def test_different_product_type_is_an_option_not_a_recommendation(ingredient, product):
    result = score(ingredient, product, preferred_brands=["Kellogg's", "Marukan", "Hershey's"])
    assert 0 < result["match_score"] < RECOMMEND_AT
    assert result["cart_eligible"] is True  # still offered for the user to choose


@pytest.mark.parametrize("word", ["hummus", "couscous", "asparagus", "swiss", "peas", "leaves"])
def test_singular_is_stable(word):
    once = shopping._singular(word)
    assert shopping._singular(once) == once


def test_excluded_term_matches_plural():
    assert score("trail mix", "Trail Mix with Almonds", excluded_terms=["almond"])[
        "match_score"
    ] == 0


def test_allergies_are_rejected_not_silently_ignored():
    with pytest.raises(ValidationError):
        shopping.ShoppingIngredient(ingredient="bread", allergies=["dairy"])


def test_dietary_preference_needs_a_matching_label():
    item = shopping.ShoppingIngredient(ingredient="bread", dietary_preferences=["gluten-free"])
    labelled = SimpleNamespace(dietary_attributes=["Gluten Free"])
    assert shopping._dietary_result(item, labelled)["status"] == "compatible"
    assert shopping._dietary_result(item, None)["status"] == "unknown"


class TestSessionStatusWithTokens:
    @pytest.fixture
    def auth_dir(self, tmp_path, monkeypatch):
        # Patch each module's own reference: other tests reload the config module,
        # so a fresh get_settings import may not be the one these modules hold.
        settings = SimpleNamespace(auth_state_path=tmp_path / "auth.json")
        for module in ("tools.session", "auth.session"):
            monkeypatch.setattr(f"texas_grocery_mcp.{module}.get_settings", lambda: settings)
        return tmp_path

    @staticmethod
    def save(auth_dir, *, expired: bool, refresh: str | None):
        tokens = {"access_token": "a", "expires_in": 1800}
        if refresh:
            tokens["refresh_token"] = refresh
        oauth.save_tokens(
            auth_dir, oauth.stamp_tokens(tokens, now=time.time() - (7200 if expired else 0))
        )

    async def test_tokens_mean_signed_in_without_a_website_session(self, auth_dir):
        from texas_grocery_mcp.tools.session import session_status

        self.save(auth_dir, expired=True, refresh="r")  # renewable
        status = await session_status()

        assert status["authenticated"] is True and status["needs_refresh"] is False
        assert status["sign_in_method"] == "app_tokens"
        assert status["website_session_valid"] is False
        assert "store_change" in status["message"]
        assert status["expires_at"] is None

    async def test_dead_tokens_do_not_count(self, auth_dir):
        from texas_grocery_mcp.tools.session import session_status

        self.save(auth_dir, expired=True, refresh=None)
        status = await session_status()

        assert status["authenticated"] is False and status["needs_refresh"] is True
        assert status["sign_in_method"] is None

    async def test_no_tokens_keeps_website_status(self, auth_dir):
        from texas_grocery_mcp.tools.session import session_status

        assert (await session_status())["authenticated"] is False
