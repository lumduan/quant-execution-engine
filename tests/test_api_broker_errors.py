"""A broker-bridge failure is answered with a typed error, never a bare 500 (GH #378, GH #490).

On 2026-12-03 the AWS engine answered 122 requests with a bare 500 while the bridge had no
session. The three codes separate three things a caller must not confuse: nothing was sent,
nobody knows, and the venue did not confirm a cancel.

Every test drives the real route, router, adapter and transport; only the bridge is mocked.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import uuid4

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from src.quant_execution_engine.api import deps
from src.quant_execution_engine.api.main import create_app
from src.quant_execution_engine.contracts.enums import OrderState
from src.quant_execution_engine.core.router import OrderRouter

from tests._fakes import FakeRedis, MemStore, patch_repositories
from tests.conftest import make_settings, order_payload
from tests.unit.adapters.liberator.test_adapter_place import _BASE as _LIB
from tests.unit.adapters.liberator.test_adapter_place import make_adapter as liberator
from tests.unit.adapters.streaming_pro.test_adapter_place import _BASE as _SP
from tests.unit.adapters.streaming_pro.test_adapter_place import make_adapter as streaming_pro

_ACCOUNT = "70000002"
_READS = ("", "/positions", "/open-orders", "/venue-orders")


def _client(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, MemStore]:
    """micro_live and owner mode, with both real adapters.

    ``raise_server_exceptions=False`` makes an unhandled error come back as the bare 500 a real
    caller would get, so these tests can see the old behaviour instead of crashing on it.
    """
    store = MemStore()
    patch_repositories(monkeypatch, store)
    settings = make_settings(
        public_mode=False, stage="micro_live", real_routing_accounts=[_ACCOUNT]
    )
    order_router = OrderRouter(
        settings=settings,
        pool=object(),
        redis=FakeRedis(),
        liberator_adapter=liberator(),
        streaming_pro_adapter=streaming_pro(),
    )
    app = create_app()
    app.dependency_overrides[deps.get_settings_dep] = lambda: settings
    app.dependency_overrides[deps.get_pool_dep] = lambda: object()
    app.dependency_overrides[deps.get_redis_dep] = lambda: FakeRedis()
    app.dependency_overrides[deps.get_router_dep] = lambda: order_router
    client = TestClient(
        app, headers={"X-API-Key": str(settings.api_key)}, raise_server_exceptions=False
    )
    return client, store


def _order(broker: str = "liberator", **overrides: Any) -> dict[str, Any]:
    return order_payload(broker=broker, account=_ACCOUNT, price="30.25", **overrides)


# ---- reads: nothing was sent --------------------------------------------------------------------


@pytest.mark.parametrize("failure", ["timeout", "http_503"])
@pytest.mark.parametrize("read", _READS)
@pytest.mark.parametrize(("broker", "base"), [("liberator", _LIB), ("streaming_pro", _SP)])
@respx.mock
def test_a_failed_read_is_502_broker_unavailable_and_never_shows_the_account(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    broker: str,
    base: str,
    read: str,
    failure: str,
) -> None:
    """502 is deliberate: quant-monitor reads an unrecognised 503 as "no API key configured"."""
    route = respx.route(url__startswith=base)
    if failure == "timeout":
        route.mock(side_effect=httpx.ReadTimeout("slow"))
    else:
        route.respond(status_code=503, json={"detail": f"no session for {_ACCOUNT}"})
    client, _ = _client(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="src.quant_execution_engine.api.error_handlers"):
        response = client.get(f"/accounts/{_ACCOUNT}{read}", params={"broker": broker})
    assert route.called, "the bridge was never asked, so this proves nothing"
    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "broker_unavailable"
    assert _ACCOUNT not in response.text
    ours = [r.getMessage() for r in caplog.records if r.name.endswith("error_handlers")]
    assert len(ours) == 1 and "/accounts/{account}" in ours[0] and _ACCOUNT not in ours[0]


@respx.mock
def test_an_unexpected_error_is_still_a_loud_500(monkeypatch: pytest.MonkeyPatch) -> None:
    """The handler covers bridge failures only: a bug of ours must not read as a broker outage."""

    async def boom(*_: Any, **__: Any) -> Any:
        raise RuntimeError("a defect in the engine")

    monkeypatch.setattr(OrderRouter, "get_account", boom, raising=True)
    client, _ = _client(monkeypatch)
    response = client.get(f"/accounts/{_ACCOUNT}", params={"broker": "liberator"})
    assert response.status_code == 500


# ---- submits: nobody knows ----------------------------------------------------------------------


@pytest.mark.parametrize(("broker", "base"), [("liberator", _LIB), ("streaming_pro", _SP)])
@respx.mock
def test_a_submit_that_fails_in_flight_says_the_order_may_be_live(
    monkeypatch: pytest.MonkeyPatch, broker: str, base: str
) -> None:
    """🔴 Not ``broker_unavailable``: the request may have reached the venue.

    The row stays PENDING_NEW, and re-sending the SAME id returns it without a second venue
    call. That is what makes the message's advice safe.
    """
    place = respx.post(f"{base}/order/place/set").mock(side_effect=httpx.ReadTimeout("slow"))
    client, store = _client(monkeypatch)
    order = _order(broker)
    first = client.post("/orders", json=order)
    assert first.status_code == 502, first.text
    error = first.json()["error"]
    assert error["code"] == "broker_outcome_unknown"
    assert error["client_order_id"] == order["client_order_id"]
    assert "MAY BE LIVE" in error["message"] and _ACCOUNT not in first.text
    assert store.orders[order["client_order_id"]]["status"] is OrderState.PENDING_NEW

    again = client.post("/orders", json=order)
    assert again.status_code == 200 and place.call_count == 1


# ---- cancels: the venue did not confirm ---------------------------------------------------------


@pytest.mark.parametrize("how", ["refused", "timeout"])
@respx.mock
def test_an_unconfirmed_cancel_is_409_and_never_reads_as_cancelled(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """GH #378: a fill that beats the DELETE used to come back as a bare 500."""
    respx.post(f"{_LIB}/order/place/set").respond(
        json={"success": True, "data": {"errorCode": 0, "result": {"orderNo": "3064"}}}
    )
    cancel = respx.post(url__regex=rf"{_LIB}/order/cancel.*")
    if how == "timeout":
        cancel.mock(side_effect=httpx.ReadTimeout("slow"))
    else:
        cancel.respond(
            json={"success": False, "data": {"errorCode": 1, "errMsg": f"{_ACCOUNT} matched"}}
        )
    client, store = _client(monkeypatch)
    order = _order()
    assert client.post("/orders", json=order).status_code == 201
    response = client.delete(f"/orders/{order['client_order_id']}")
    assert cancel.called
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "cancel_not_confirmed"
    assert error["client_order_id"] == order["client_order_id"]
    assert error["detail"]["reason"] and _ACCOUNT not in response.text
    assert store.orders[order["client_order_id"]]["status"] is OrderState.PENDING_CANCEL


def test_no_write_can_be_answered_with_the_nothing_was_sent_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handler's own backstop, should a future write path leak a transport error."""
    from src.quant_execution_engine.adapters.liberator.errors import LiberatorTransportError

    async def leak(*_: Any, **__: Any) -> Any:
        raise LiberatorTransportError(f"liberator POST orders/{_ACCOUNT} failed")

    monkeypatch.setattr(OrderRouter, "cancel", leak, raising=True)
    client, _ = _client(monkeypatch)
    cid = str(uuid4())
    response = client.delete(f"/orders/{cid}")
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "broker_outcome_unknown"
    assert response.json()["error"]["client_order_id"] == cid and _ACCOUNT not in response.text
