import pytest

from buff.buyer import API_BATCH_CHECK_STATE, API_BILL_ORDER_INFO, BuffBuyer
from buff.request_policy import BuffRequestBlocked


@pytest.mark.parametrize(
    "state,mode,progress,expected",
    [
        ("SUCCESS", None, None, True),
        ("TO_DELIVER", 2, None, True),
        ("TO_DELIVER", "5", None, True),
        ("TO_DELIVER", 8, None, False),
        ("PAYING", 5, 305, True),
        ("PAYING", 8, 309, True),
        ("PAYING", 7, 202, True),
        ("PAYING", 7, 305, False),
        ("FAIL", 5, 305, False),
        ("SUCCESS", 2, 104, False),
        ("SUCCESS", 2, 105, False),
        ("SUCCESS", 2, 106, False),
        ("WAIT_PAY", 5, 0, False),
        (None, None, None, False),
    ],
)
def test_single_payment_status_matches_cashier_rules(monkeypatch, state, mode, progress, expected):
    buyer = BuffBuyer("csrf_token=demo")
    requests = []

    def request(method, url, **kwargs):
        requests.append((method, url, kwargs))
        return {"code": "OK", "data": {"items": [
            {"id": "bill-1", "state": state, "mode": mode, "progress": progress},
        ]}}

    monkeypatch.setattr(buyer, "_make_request", request)
    assert buyer.is_order_paid("bill-1", "dota2") is expected
    [(method, url, kwargs)] = requests
    assert (method, url) == ("GET", API_BILL_ORDER_INFO)
    assert kwargs["params"]["bill_orders"] == "bill-1"
    assert kwargs["params"]["game"] == "dota2"


@pytest.mark.parametrize(
    "response",
    [
        {"code": "OK", "data": {"items": [{"id": "other", "state": "SUCCESS"}]}},
        {"code": "OK", "data": {"items": [{"id": "bill-1", "state": "SUCCESS"}, {}]}},
        {"code": "OK", "data": {"items": []}},
        {"code": "OK", "data": {"items": {"id": "bill-1", "state": "SUCCESS"}}},
        {"code": "FAIL", "data": {"items": [{"id": "bill-1", "state": "SUCCESS"}]}},
    ],
)
def test_single_payment_requires_exactly_one_matching_order(monkeypatch, response):
    buyer = BuffBuyer("csrf_token=demo")
    monkeypatch.setattr(buyer, "_make_request", lambda *_args, **_kwargs: response)
    assert buyer.is_order_paid("bill-1") is False


@pytest.mark.parametrize(
    "response,expected",
    [
        ({"code": "OK", "data": {"state": 2}}, True),
        ({"code": "OK", "data": {"state": "2"}}, True),
        ({"code": "OK", "data": {"state": 1}}, False),
        ({"code": "OK", "data": None}, False),
        ({"code": "FAIL", "data": {"state": 2}}, False),
    ],
)
def test_batch_payment_checks_server_state_within_current_session(monkeypatch, response, expected):
    buyer = BuffBuyer("csrf_token=demo")
    buyer._batch_context = {
        "funding_id": "batch-1", "steamid": buyer.steam_id, "game": "csgo", "goods_id": 345,
    }
    requests = []

    def request(method, url, **kwargs):
        requests.append((method, url, kwargs))
        return response

    monkeypatch.setattr(buyer, "_make_request", request)
    assert buyer.is_batch_paid("batch-1") is expected
    [(method, url, kwargs)] = requests
    assert (method, url) == ("GET", API_BATCH_CHECK_STATE)
    assert kwargs["params"]["batch_buy_id"] == "batch-1"
    assert "/goods/345?" in kwargs["headers"]["Referer"]
    with pytest.raises(BuffRequestBlocked):
        buyer.is_batch_paid("batch-1", "dota2")
    with pytest.raises(BuffRequestBlocked):
        buyer.is_batch_paid("other")
    assert len(requests) == 1
