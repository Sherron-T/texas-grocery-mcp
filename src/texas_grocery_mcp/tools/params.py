"""Shared parameter types for MCP tools."""

from typing import Annotated, Any

from pydantic import BeforeValidator


def _store_id_to_str(value: Any) -> Any:
    """Accept a store ID sent as a JSON number.

    Some MCP clients drop the ``anyOf: [string, null]`` schema of an optional
    parameter and send a numeric-looking value such as ``"808"`` as the number
    ``808``, which plain ``str`` validation rejects. Store IDs are numeric, so
    convert whole numbers back to their string form before validation.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value


# Validates as ``str`` (and advertises ``"type": "string"``) but also takes 808.
StoreIdStr = Annotated[str, BeforeValidator(_store_id_to_str)]
