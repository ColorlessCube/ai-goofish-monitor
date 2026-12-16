"""Match the submitted price range, not an earlier partial edit of the two inputs."""
import json
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs

from src.services.search_pagination import is_search_results_response


def _same_price(actual, expected):
    if expected is None or str(expected).strip() == "":
        return True
    try:
        amount = Decimal(actual.strip())
        return amount.is_finite() and amount == Decimal(str(expected).strip())
    except (InvalidOperation, ValueError):
        return False


def is_price_response(response, minimum, maximum) -> bool:
    """Inspect only the local request body. Never log or retain request fields."""
    if not is_search_results_response(response):
        return False
    try:
        fields = parse_qs(response.request.post_data or "", max_num_fields=64)
        values = fields.get("data", [])
        if len(values) != 1:
            return False
        props = json.loads(values[0])["propValueStr"]
        if isinstance(props, str):
            props = json.loads(props)
        filters = props["searchFilter"].split(";")
        ranges = [part.split(":", 1)[1] for part in filters if part.startswith("priceRange:")]
        if len(ranges) != 1:
            return False
        low, high = ranges[0].split(",")
        return _same_price(low, minimum) and _same_price(high, maximum)
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return False
