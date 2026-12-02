"""Tests for shared tool parameter types."""

import pytest
from pydantic import TypeAdapter, ValidationError

from texas_grocery_mcp.tools.params import StoreIdStr

optional_store_id = TypeAdapter(StoreIdStr | None)


@pytest.mark.parametrize(
    ("value", "expected"),
    [("808", "808"), (808, "808"), (None, None), ("abc", "abc")],
)
def test_store_id_accepts_string_or_number(value, expected):
    # Clients that drop anyOf send "808" as the JSON number 808.
    assert optional_store_id.validate_python(value) == expected


@pytest.mark.parametrize("value", [True, 8.08, ["808"]])
def test_store_id_rejects_other_types(value):
    with pytest.raises(ValidationError):
        optional_store_id.validate_python(value)


def test_store_id_schema_still_advertises_string():
    schema = optional_store_id.json_schema()
    assert schema == {"anyOf": [{"type": "string"}, {"type": "null"}]}
