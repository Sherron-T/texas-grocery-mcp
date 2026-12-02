"""Recipe shopping plans, product matching, coupons, and completed-list history."""

import re
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from texas_grocery_mcp.auth.session import ensure_session, is_authenticated
from texas_grocery_mcp.models.product import Product, ProductSearchResult
from texas_grocery_mcp.state import StateManager
from texas_grocery_mcp.tools.cart import _cart_data, _cart_store_id, _extract_sku_from_cart_item
from texas_grocery_mcp.tools.params import StoreIdStr
from texas_grocery_mcp.utils.config import get_settings
from texas_grocery_mcp.utils.secure_file import write_secure_json

if TYPE_CHECKING:
    from texas_grocery_mcp.clients.graphql import HEBGraphQLClient

_ALIASES = (
    {"chickpea", "chickpeas", "garbanzo", "garbanzos"},
    {"cilantro", "coriander"},
    {"scallion", "scallions", "green onion", "green onions"},
    {"eggplant", "aubergine"},
    {"zucchini", "courgette"},
    {"powdered sugar", "confectioners sugar", "icing sugar"},
    {"heavy cream", "heavy whipping cream"},
)
_STOP_WORDS = {"and", "for", "from", "fresh", "large", "small", "the", "with"}
_IRREGULAR_PLURALS = {"leaves": "leaf", "loaves": "loaf", "halves": "half", "knives": "knife"}
# Below the 0.58 needed for an automatic recommendation, so the user picks.
_UNCERTAIN_TYPE_MAX_SCORE = 0.5
_PRODUCT_ID = re.compile(r"^suggestion-", re.IGNORECASE)


class ShoppingIngredient(BaseModel):
    """One combined ingredient from one or more selected recipes."""

    # Reject unknown fields: a removed or misspelled one (e.g. "allergies") must
    # not be dropped silently as if it had been checked.
    model_config = ConfigDict(extra="forbid")

    ingredient: str = Field(min_length=1, description="Ingredient name and form")
    quantity: int = Field(default=1, ge=1, le=99, description="Packages needed")
    search_query: str | None = Field(default=None, description="More specific H-E-B search")
    preferred_brands: list[str] = Field(default_factory=list)
    preferred_size: str | None = None
    required_terms: list[str] = Field(default_factory=list)
    excluded_terms: list[str] = Field(default_factory=list)
    dietary_preferences: list[str] = Field(default_factory=list)
    recipe_names: list[str] = Field(default_factory=list)
    alternatives: list[str] = Field(default_factory=list)


def _get_client() -> "HEBGraphQLClient":
    return StateManager.get_graphql_client_sync()


def _normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", normalized.lower()).strip()


def _singular(token: str) -> str:
    """Reduce a plural to a shared form so "egg" matches "eggs".

    Only has to be consistent: singular and plural must map to the same string.
    """
    if token in _IRREGULAR_PLURALS:
        return _IRREGULAR_PLURALS[token]
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 4 and token.endswith("ie"):  # cookie(s) -> cooky
        return token[:-2] + "y"
    if len(token) > 4 and token.endswith(("oes", "shes", "ches", "xes", "sses")):
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
        return token[:-1]
    return token


def _words(value: str) -> list[str]:
    return [
        _singular(token)
        for token in _normalize_text(value).split()
        if len(token) > 1 and token not in _STOP_WORDS
    ]


def _tokens(value: str) -> set[str]:
    return set(_words(value))


def _product_type(name: str) -> str | None:
    """The product's main noun: "cereal" in "Rice Krispies Cereal, 12 oz"."""
    head = re.split(r",|\s[-\u2013]\s|\s(?:in|with|for|from)\s", name, maxsplit=1, flags=re.I)[0]
    words = [word for word in _words(head) if not any(char.isdigit() for char in word)]
    return words[-1] if words else None


def _expanded_tokens(value: str) -> set[str]:
    tokens = _tokens(value)
    expanded = set(tokens)
    normalized = _normalize_text(value)
    for alias_group in _ALIASES:
        if any(_normalize_text(alias) in normalized for alias in alias_group):
            for alias in alias_group:
                expanded.update(_tokens(alias))
    return expanded


def _product_text(product: Product) -> str:
    return " ".join(value for value in (product.name, product.brand, product.size) if value)


def _score_product(
    ingredient: ShoppingIngredient,
    product: Product,
    search: ProductSearchResult,
    dietary: dict[str, Any],
    query: str,
) -> dict[str, Any]:
    requested_terms = _expanded_tokens(" ".join([query, *ingredient.required_terms]))
    product_text = _product_text(product)
    product_terms = _expanded_tokens(product_text)
    matched = requested_terms & product_terms
    coverage = len(matched) / len(requested_terms) if requested_terms else 0.0
    score = coverage * 0.72
    reasons = [f"Matches {len(matched)} of {len(requested_terms)} search terms"]

    if ingredient.preferred_brands:
        preferred = [_normalize_text(brand) for brand in ingredient.preferred_brands]
        if any(
            brand and brand in _normalize_text(product.brand or product.name) for brand in preferred
        ):
            score += 0.16
            reasons.append("Preferred brand matches")

    if ingredient.preferred_size:
        requested_size = _tokens(ingredient.preferred_size)
        size_terms = _tokens(product.size or "")
        if requested_size and requested_size <= size_terms:
            score += 0.12
            reasons.append("Preferred package size matches")

    product_type = _product_type(product.name)
    if product_type and product_type not in requested_terms:
        score = min(score, _UNCERTAIN_TYPE_MAX_SCORE)
        reasons.append(f"Looks like a different product type ({product_type})")

    blocked_terms = _tokens(" ".join(ingredient.excluded_terms)) & product_terms
    if blocked_terms:
        score = 0.0
        reasons.append("Contains an excluded product term")

    missing_required = [
        term for term in ingredient.required_terms if not _tokens(term) <= product_terms
    ]
    if missing_required:
        score = 0.0
        reasons.append("Does not meet all required product terms")

    availability = _availability(product, search)
    if availability == "unavailable":
        score = max(0.0, score - 0.4)
        reasons.append("H-E-B reports unavailable at this store")
    elif availability == "unknown":
        score = max(0.0, score - 0.2)
        reasons.append("Store availability could not be verified")

    if dietary["status"] != "compatible":
        score = 0.0
        reasons.append(dietary["message"])

    if not product.product_id or not product.sku or _PRODUCT_ID.match(product.product_id or ""):
        score = 0.0
        reasons.append("Product identifiers are incomplete")

    unit_price = _unit_price(product.price_per_unit)
    cart_eligible = (
        bool(product.product_id)
        and bool(product.sku)
        and not _PRODUCT_ID.match(product.product_id or "")
        and availability == "available"
        and dietary["status"] == "compatible"
    )
    return {
        "product_id": product.product_id,
        "sku": product.sku,
        "name": product.name,
        "brand": product.brand,
        "size": product.size,
        "price": product.price,
        "price_per_unit": product.price_per_unit,
        "unit_price_value": unit_price,
        "available": product.available,
        "availability": availability,
        "cart_eligible": cart_eligible,
        "aisle": product.aisle,
        "section": product.section,
        "has_coupon": product.has_coupon,
        "match_score": round(min(score, 1.0), 3),
        "match_reasons": reasons,
        "dietary": dietary,
    }


def _availability(product: Product, search: ProductSearchResult) -> str:
    if search.security_challenge_detected or search.data_source == "typeahead_suggestions":
        return "unknown"
    return "available" if product.available else "unavailable"


def _unit_price(value: str | None) -> float | None:
    if not value:
        return None
    match = re.search(r"\$\s*(\d+(?:\.\d+)?)", value)
    return float(match.group(1)) if match else None


def _location_sort_key(value: str) -> tuple[int, int, str]:
    match = re.search(r"\baisle\s+(\d+)\b(.*)", value, flags=re.IGNORECASE)
    if match:
        return (0, int(match.group(1)), match.group(2).strip().lower())
    return (1, 0, value.lower())


def _dietary_result(ingredient: ShoppingIngredient, details: Any | None) -> dict[str, Any]:
    """Whether H-E-B's dietary labels cover every requested preference."""
    if not ingredient.dietary_preferences:
        return {"status": "compatible", "message": "No dietary preferences"}
    attributes = (getattr(details, "dietary_attributes", None) if details else None) or []
    unknown = [
        preference
        for preference in ingredient.dietary_preferences
        if not any(_normalize_text(preference) in _normalize_text(label) for label in attributes)
    ]
    if unknown:
        return {
            "status": "unknown",
            "message": "Product labels do not confirm all dietary preferences",
            "needs_review": unknown,
        }
    return {"status": "compatible", "message": "Dietary preferences match product labels"}


async def _details_for_restricted_product(
    client: "HEBGraphQLClient",
    product: Product,
    store_id: str,
    ingredient: ShoppingIngredient,
) -> Any | None:
    if not ingredient.dietary_preferences or not product.product_id:
        return None
    try:
        return await client.get_product_details(product.product_id, store_id)
    except Exception:
        return None


async def _rank_search(
    client: "HEBGraphQLClient",
    ingredient: ShoppingIngredient,
    query: str,
    store_id: str,
    limit: int,
) -> list[dict[str, Any]]:
    search = await client.search_products(query=query, store_id=store_id, limit=limit)
    ranked = []
    for product in search.products:
        details = await _details_for_restricted_product(client, product, store_id, ingredient)
        dietary = _dietary_result(ingredient, details)
        ranked.append(_score_product(ingredient, product, search, dietary, query))
    ranked.sort(
        key=lambda candidate: (
            candidate["match_score"],
            candidate["availability"] == "available",
            candidate["unit_price_value"] is not None,
            -(candidate["unit_price_value"] or 0),
        ),
        reverse=True,
    )
    return ranked


def _coupon_tokens(coupon: Any) -> set[str]:
    return _tokens(
        " ".join(
            [
                getattr(coupon, "headline", ""),
                getattr(coupon, "description", ""),
            ]
        )
    )


@ensure_session
async def shopping_plan(
    items: Annotated[list[ShoppingIngredient], Field(description="Combined recipe ingredients")],
    store_id: Annotated[
        StoreIdStr | None, Field(description="H-E-B store. Uses default if omitted.")
    ] = None,
    view: Annotated[
        Literal["pickup", "in_store"], Field(description="Pickup basket or in-store aisle list.")
    ] = "pickup",
    dietary_preferences: Annotated[
        list[str] | None,
        Field(description="Diet labels such as vegan, organic, or gluten-free."),
    ] = None,
    allow_substitutions: Annotated[
        bool, Field(description="Search user-approved alternatives. Defaults off.")
    ] = False,
    find_coupons: Annotated[
        bool, Field(description="Match current digital coupons to chosen items.")
    ] = True,
    clip_matched_coupons: Annotated[
        bool, Field(description="Clip matching coupons to the H-E-B account.")
    ] = False,
    limit_per_query: Annotated[
        int, Field(ge=1, le=10, description="Product options per ingredient.")
    ] = 5,
) -> dict[str, Any]:
    """Rank grocery products, return pickup and aisle views, and match coupons.

    Show a few ranked product options. A product is marked as the recommended
    match only when its ingredient terms, store availability, and restrictions
    support a confident selection. Alternatives are searched only when opted in.
    Product locations are reported only when H-E-B provides them. This tool does
    not check allergens.
    """
    effective_store = str(store_id or StateManager.get_default_store_id() or "").strip()
    if not effective_store:
        return {"error": True, "code": "NO_STORE_SET", "message": "Specify an H-E-B store."}
    if not items:
        return {"error": True, "code": "NO_ITEMS", "message": "Provide recipe ingredients."}
    if len(items) > 100:
        return {
            "error": True,
            "code": "TOO_MANY_ITEMS",
            "message": "Limit a plan to 100 ingredients.",
        }
    if clip_matched_coupons and not is_authenticated():
        return {
            "error": True,
            "code": "AUTH_REQUIRED",
            "message": "Sign in to clip digital coupons.",
        }
    dietary_preferences = dietary_preferences or []

    client = _get_client()
    plan_items: list[dict[str, Any]] = []
    coupon_matches: dict[int, dict[str, Any]] = {}
    skipped_coupons: list[dict[str, Any]] = []

    for ingredient in items:
        ingredient = ingredient.model_copy(
            update={
                "dietary_preferences": list(
                    dict.fromkeys(
                        [
                            *ingredient.dietary_preferences,
                            *dietary_preferences,
                        ]
                    )
                ),
            }
        )
        query = (ingredient.search_query or ingredient.ingredient).strip()
        try:
            candidates = await _rank_search(
                client, ingredient, query, effective_store, limit_per_query
            )
            search_error = None
        except Exception as error:
            candidates = []
            search_error = str(error)

        best = candidates[0] if candidates else None
        runner_up = candidates[1] if len(candidates) > 1 else None
        clear_match = bool(
            best
            and best["match_score"] >= 0.58
            and best["dietary"]["status"] == "compatible"
            and (runner_up is None or best["match_score"] - runner_up["match_score"] >= 0.12)
        )
        recommended = best if clear_match else None
        substitutions: list[dict[str, Any]] = []
        if allow_substitutions:
            for alternative in ingredient.alternatives[:3]:
                try:
                    options = await _rank_search(
                        client, ingredient, alternative, effective_store, limit_per_query
                    )
                except Exception:
                    continue
                substitutions.extend(
                    {**option, "substitution_for": ingredient.ingredient}
                    for option in options[:2]
                    if option["availability"] == "available"
                    and option["dietary"]["status"] == "compatible"
                )

        if find_coupons and is_authenticated():
            coupon_query = query
            try:
                coupon_result = await client.get_coupons(search_query=coupon_query, limit=20)
                if coupon_result.error:
                    skipped_coupons.append(
                        {"ingredient": ingredient.ingredient, "error": coupon_result.error}
                    )
                item_terms = _expanded_tokens(
                    " ".join(
                        [
                            ingredient.ingredient,
                            (recommended or best or {}).get("name") or "",
                            (recommended or best or {}).get("brand") or "",
                        ]
                    )
                )
                for coupon in coupon_result.coupons:
                    overlap = item_terms & _coupon_tokens(coupon)
                    if not overlap:
                        continue
                    coupon_id = int(coupon.coupon_id)
                    if coupon_id in coupon_matches:
                        continue
                    coupon_terms = _coupon_tokens(coupon)
                    recommended_text = recommended or {}
                    product_terms = _expanded_tokens(
                        " ".join(
                            [
                                recommended_text.get("name") or "",
                                recommended_text.get("brand") or "",
                            ]
                        )
                    )
                    product_overlap = product_terms & coupon_terms
                    brand = _tokens(recommended_text.get("brand") or "")
                    coupon_matches_product = bool(product_overlap) and (
                        bool(product_overlap & brand)
                        or len(product_overlap) >= min(2, len(product_terms))
                    )
                    if coupon.clipped:
                        status = "already_clipped"
                    elif not coupon.redeemable:
                        status = "not_redeemable"
                    elif not clip_matched_coupons:
                        status = "available_to_clip"
                    elif (
                        not recommended
                        or recommended["availability"] != "available"
                        or not coupon_matches_product
                    ):
                        status = "review_required"
                    else:
                        try:
                            clip_result = await client.clip_coupon(coupon_id)
                            status = "clipped" if not clip_result.get("error") else "clip_failed"
                            if status == "clip_failed":
                                skipped_coupons.append(
                                    {"coupon_id": coupon_id, "error": clip_result}
                                )
                        except Exception as error:
                            status = "clip_failed"
                            skipped_coupons.append({"coupon_id": coupon_id, "error": str(error)})
                    coupon_matches[coupon_id] = {
                        "coupon_id": coupon_id,
                        "headline": coupon.headline,
                        "description": coupon.description,
                        "expires": coupon.expires_display or coupon.expires,
                        "matches": sorted(overlap),
                        "matched_product": (
                            recommended_text.get("name") if coupon_matches_product else None
                        ),
                        "status": status,
                    }
            except Exception as error:
                skipped_coupons.append({"ingredient": ingredient.ingredient, "error": str(error)})
        elif find_coupons:
            skipped_coupons.append(
                {
                    "ingredient": ingredient.ingredient,
                    "error": "Sign in to check H-E-B digital coupons.",
                }
            )

        plan_items.append(
            {
                "ingredient": ingredient.ingredient,
                "quantity": ingredient.quantity,
                "recipe_names": ingredient.recipe_names,
                "availability": best["availability"] if best else "unknown",
                "recommended_product": recommended,
                "selection_needed": bool(best and not clear_match),
                "options": candidates[:3],
                "substitution_options": substitutions,
                "search_error": search_error,
                "search_url": f"https://www.heb.com/search?q={query.replace(' ', '+')}",
            }
        )

    cart_quantities: dict[str, int] = {}
    cart_status = "not_checked"
    if is_authenticated():
        try:
            cart_response = await client.get_cart()
            cart_data = _cart_data(cart_response)
            if cart_data is not None:
                cart_status = (
                    "verified" if _cart_store_id(cart_data) == effective_store else "store_mismatch"
                )
            if cart_data is not None and cart_status == "verified":
                for cart_item in cart_data.get("items", []):
                    sku_id = _extract_sku_from_cart_item(cart_item)
                    if sku_id is not None:
                        cart_quantities[sku_id] = int(cart_item.get("quantity") or 0)
        except Exception:
            cart_status = "unavailable"

    for item in plan_items:
        product = item["recommended_product"]
        sku = product.get("sku") if product else None
        existing = cart_quantities.get(str(sku), 0) if sku else 0
        item["cart_quantity"] = existing
        item["quantity_to_add"] = max(0, item["quantity"] - existing)
        item["in_store_stock_status"] = "unknown"

    available = [item for item in plan_items if item["availability"] == "available"]
    unavailable = [item for item in plan_items if item["availability"] == "unavailable"]
    unknown = [item for item in plan_items if item["availability"] == "unknown"]
    aisle_groups: dict[str, list[dict[str, Any]]] = {}
    unknown_locations = []
    for item in plan_items:
        product = item["recommended_product"]
        if not product:
            unknown_locations.append(item)
            continue
        location = product["aisle"] or product["section"]
        if not location:
            unknown_locations.append(item)
            continue
        aisle_groups.setdefault(location, []).append(item)

    pickup_cart_items = [
        {
            "ingredient": item["ingredient"],
            "product": item["recommended_product"],
            "quantity_in_cart": item["cart_quantity"],
            "quantity_to_add": item["quantity_to_add"],
        }
        for item in available
        if item["recommended_product"]
    ]
    if cart_status != "verified":
        pickup_cart_items = []

    return {
        "store_id": effective_store,
        "selected_view": view,
        "items": plan_items,
        "pickup_view": {
            "available": available,
            "unavailable": unavailable,
            "availability_unknown": unknown,
            "cart_status": cart_status,
            "cart_items": pickup_cart_items,
        },
        "in_store_view": {
            "locations": dict(
                sorted(aisle_groups.items(), key=lambda entry: _location_sort_key(entry[0]))
            ),
            "location_unknown_or_match_unresolved": unknown_locations,
        },
        "cart_items": [
            {
                "product_id": item["recommended_product"]["product_id"],
                "sku_id": item["recommended_product"]["sku"],
                "quantity": item["quantity"],
            }
            for item in plan_items
            if item["recommended_product"] and item["availability"] == "available"
        ],
        "coupons": {
            "matches": list(coupon_matches.values()),
            "clip_requested": clip_matched_coupons,
            "clip_errors": skipped_coupons,
        }
        if find_coupons
        else {"matches": [], "clip_requested": False},
        "note": (
            "Verify product package sizes. Allergens are not checked. "
            "Missing aisle data is shown as unknown."
        ),
    }


def _history_path() -> Path:
    return Path(get_settings().auth_state_path).expanduser().parent / "shopping_history.json"


def _read_history() -> list[dict[str, Any]]:
    path = _history_path()
    if not path.exists():
        return []
    try:
        import json

        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("History root must be an object")
        lists = data.get("lists", [])
        if not isinstance(lists, list) or any(not isinstance(entry, dict) for entry in lists):
            raise ValueError("History entries must be objects")
        return lists
    except (OSError, ValueError, TypeError) as error:
        raise ValueError("Saved shopping history could not be read safely.") from error


def _ingredient_summary(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    summary: dict[str, dict[str, Any]] = {}
    for item in items:
        display_name = str(item.get("ingredient") or item.get("name") or "").strip()
        normalized_name = _normalize_text(display_name)
        if not normalized_name:
            continue
        quantity = item.get("quantity", 1)
        if normalized_name not in summary:
            summary[normalized_name] = {"ingredient": display_name, "quantity": 0, "products": {}}
        summary[normalized_name]["quantity"] += quantity if isinstance(quantity, int) else 1

        product = (
            item.get("product") or item.get("selected_product") or item.get("recommended_product")
        )
        if not isinstance(product, dict):
            product = {
                key: item.get(key)
                for key in ("product_id", "sku", "name", "brand", "size")
                if item.get(key) is not None
            }
        if isinstance(product, dict):
            identity = str(
                product.get("sku")
                or product.get("product_id")
                or _normalize_text(
                    " ".join(str(product.get(key) or "") for key in ("brand", "name", "size"))
                )
            ).strip()
            if identity:
                summary[normalized_name]["products"][identity] = {
                    key: product.get(key)
                    for key in ("product_id", "sku", "name", "brand", "size")
                    if product.get(key) is not None
                }
    return summary


async def shopping_history_save(
    name: Annotated[
        str, Field(min_length=1, max_length=120, description="Recipe week or list name")
    ],
    store_id: Annotated[StoreIdStr, Field(description="Store used for the completed trip")],
    recipes: Annotated[list[str], Field(description="Cookbook recipes included")],
    items: Annotated[
        list[dict[str, Any]],
        Field(description="Purchased list with ingredient, quantity, and optional product"),
    ],
    view: Annotated[Literal["pickup", "in_store"], Field(description="How the list was used")],
) -> dict[str, Any]:
    """Save a completed grocery trip's recipe list for reuse and comparison."""
    clean_name = name.strip()
    if not clean_name or not items or len(items) > 200:
        return {
            "error": True,
            "code": "INVALID_HISTORY_ENTRY",
            "message": "Provide a name and 1 to 200 list items.",
        }
    saved = {
        "id": str(uuid4()),
        "name": clean_name,
        "store_id": str(store_id),
        "recipes": recipes,
        "items": items,
        "view": view,
        "completed_at": datetime.now(UTC).isoformat(),
    }
    try:
        lists = _read_history()
    except ValueError as error:
        return {"error": True, "code": "HISTORY_READ_FAILED", "message": str(error)}
    lists.insert(0, saved)
    try:
        write_secure_json(_history_path(), {"lists": lists[:100]})
    except OSError as error:
        return {"error": True, "code": "HISTORY_SAVE_FAILED", "message": str(error)}
    return {"saved": True, "list_id": saved["id"], "name": clean_name, "item_count": len(items)}


async def shopping_history_list(
    limit: Annotated[int, Field(ge=1, le=50, description="Number of recent completed lists")] = 10,
) -> dict[str, Any]:
    """List saved completed recipe shopping trips."""
    try:
        lists = _read_history()[:limit]
    except ValueError as error:
        return {"error": True, "code": "HISTORY_READ_FAILED", "message": str(error)}
    return {
        "lists": [
            {
                key: entry.get(key)
                for key in ("id", "name", "store_id", "recipes", "view", "completed_at")
            }
            | {"item_count": len(entry.get("items", []))}
            for entry in lists
        ],
        "count": len(lists),
    }


async def shopping_history_get(
    list_id: Annotated[str, Field(description="Saved completed list ID")],
) -> dict[str, Any]:
    """Retrieve a completed recipe list with ingredients and saved product choices."""
    try:
        for entry in _read_history():
            if entry.get("id") == list_id:
                return entry
    except ValueError as error:
        return {"error": True, "code": "HISTORY_READ_FAILED", "message": str(error)}
    return {"error": True, "code": "HISTORY_LIST_NOT_FOUND", "message": "Saved list was not found."}


async def shopping_history_compare(
    first_list_id: Annotated[str, Field(description="Earlier list ID")],
    second_list_id: Annotated[str, Field(description="Later list ID")],
) -> dict[str, Any]:
    """Compare ingredient names and package quantities between saved lists."""
    try:
        lists = {entry.get("id"): entry for entry in _read_history()}
    except ValueError as error:
        return {"error": True, "code": "HISTORY_READ_FAILED", "message": str(error)}
    first = lists.get(first_list_id)
    second = lists.get(second_list_id)
    if first is None or second is None:
        return {
            "error": True,
            "code": "HISTORY_LIST_NOT_FOUND",
            "message": "One or both saved lists were not found.",
        }
    previous = _ingredient_summary(first.get("items", []))
    current = _ingredient_summary(second.get("items", []))
    keys = previous.keys() | current.keys()
    shared_keys = previous.keys() & current.keys()
    return {
        "first": {"id": first_list_id, "name": first.get("name")},
        "second": {"id": second_list_id, "name": second.get("name")},
        "added": [current[key]["ingredient"] for key in sorted(keys - previous.keys())],
        "removed": [previous[key]["ingredient"] for key in sorted(keys - current.keys())],
        "quantity_changes": [
            {
                "ingredient": previous[key]["ingredient"],
                "first_quantity": previous[key]["quantity"],
                "second_quantity": current[key]["quantity"],
            }
            for key in sorted(previous.keys() & current.keys())
            if previous[key]["quantity"] != current[key]["quantity"]
        ],
        "product_changes": [
            {
                "ingredient": previous[key]["ingredient"],
                "first_products": list(previous[key]["products"].values()),
                "second_products": list(current[key]["products"].values()),
            }
            for key in sorted(shared_keys)
            if set(previous[key]["products"]) != set(current[key]["products"])
        ],
    }
