import json
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from src.services.price_filter import is_price_response
from src.services.search_pagination import SEARCH_RESULTS_API_FRAGMENT


def response(search_filter, *, nested=False):
    props = {"searchFilter": search_filter}
    data = {"propValueStr": json.dumps(props) if nested else props}
    request = SimpleNamespace(method="POST", post_data=urlencode({"data": json.dumps(data)}))
    return SimpleNamespace(url="https://example.invalid" + SEARCH_RESULTS_API_FRAGMENT, request=request)


@pytest.mark.parametrize("nested", [True, False])
def test_delayed_lower_only_response_cannot_win(nested):
    initial = response("personal:1;priceRange:2200,;age:3", nested=nested)
    final = response("personal:1;priceRange:2200,2700;age:3", nested=nested)
    accepted = [r for r in (initial, final) if is_price_response(r, "2200", "2700")]
    assert accepted == [final]
    assert is_price_response(initial, 2200, None)
    assert is_price_response(response("priceRange:,2700.00"), "", "2700")


@pytest.mark.parametrize("bad", [
    "", "notpriceRange:2200,2700", "priceRange:2200,27000", "priceRange:2200,2700,9",
    "priceRange:2200,2700;priceRange:2200,", "priceRange:NaN,2700", "priceRange:2200,",
])
def test_malformed_or_partial_range_is_not_accepted(bad):
    assert not is_price_response(response(bad), "2200", "2700")


def test_post_and_exact_endpoint_are_required_and_body_is_not_logged(capsys):
    item = response("priceRange:2200,2700")
    item.request.method = "OPTIONS"
    assert not is_price_response(item, "2200", "2700")
    item.request.method = "POST"
    item.request.post_data = "data=SECRET"
    assert not is_price_response(item, "2200", "2700")
    assert "SECRET" not in str(capsys.readouterr())
