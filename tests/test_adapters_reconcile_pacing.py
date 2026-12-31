"""Pacing and log-throttling: quiet while nothing can be learned, never while something can."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import pytest
import respx
from src.quant_execution_engine.adapters.reconcile_pacing import ReconcilePacer, RepeatLog
from src.quant_execution_engine.adapters.session import SessionCircuitBreaker
from src.quant_execution_engine.contracts.enums import OrderState

from tests._fakes import MemStore, patch_repositories
from tests.unit.adapters.liberator import test_reconciler as lib
from tests.unit.adapters.liberator.test_adapter_place import _BASE as _LIB_BASE
from tests.unit.adapters.streaming_pro import test_reconciler as sp

_LOG = logging.getLogger("tests.repeat")


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _open_breaker() -> SessionCircuitBreaker:
    breaker = SessionCircuitBreaker(failure_threshold=1)
    breaker.record_failure()
    return breaker


# ---- RepeatLog ----------------------------------------------------------------------------------


def test_repeats_are_held_back_then_counted(caplog: pytest.LogCaptureFixture) -> None:
    clock = _Clock()
    repeat = RepeatLog(every_seconds=3600, clock=clock)
    with caplog.at_level(logging.WARNING):
        for _ in range(300):  # one hour of 12 s passes
            repeat.warning(_LOG, "row-1", "stuck %s", "row-1")
            clock.now += 12
        repeat.warning(_LOG, "row-1", "stuck %s", "row-1")
    assert [r.getMessage() for r in caplog.records] == [
        "stuck row-1",
        "stuck row-1 [+299 repeats since the last line]",
    ]


def test_another_key_and_a_cleared_key_log_at_once(caplog: pytest.LogCaptureFixture) -> None:
    repeat = RepeatLog(clock=_Clock())
    with caplog.at_level(logging.WARNING):
        repeat.warning(_LOG, "a", "a")
        repeat.warning(_LOG, "b", "b")
        repeat.warning(_LOG, "a", "a")
        repeat.clear("a")
        repeat.warning(_LOG, "a", "a again")
    assert [r.getMessage() for r in caplog.records] == ["a", "b", "a again"]


def test_resolved_rows_do_not_pile_up() -> None:
    clock = _Clock()
    repeat = RepeatLog(every_seconds=10, clock=clock)
    for n in range(500):
        repeat.warning(_LOG, n, "row")
        clock.now += 1
    assert len(repeat._seen) <= 21


# ---- ReconcilePacer -----------------------------------------------------------------------------


def test_it_slows_only_when_the_breaker_is_open_AND_the_venue_was_unreadable() -> None:
    clock = _Clock()
    pacer = ReconcilePacer(_open_breaker(), blind_interval_seconds=300, clock=clock)
    assert pacer.due()  # nothing known yet
    pacer.record(read=0, unreadable=1)
    clock.now += 299
    assert not pacer.due()
    clock.now += 1
    assert pacer.due()


@pytest.mark.parametrize(("read", "unreadable"), [(1, 0), (1, 1), (0, 0)])
def test_an_open_breaker_alone_never_slows_it(read: int, unreadable: int) -> None:
    """🔴 The breaker follows the heartbeat. If the order list still answers, a real fill can
    still be seen, so the loop must keep its normal pace."""
    pacer = ReconcilePacer(_open_breaker(), clock=_Clock())
    pacer.record(read=read, unreadable=unreadable)
    assert pacer.due()


def test_a_closed_breaker_restores_the_pace_on_the_next_tick() -> None:
    breaker = _open_breaker()
    pacer = ReconcilePacer(breaker, clock=_Clock())
    pacer.record(read=0, unreadable=2)
    assert not pacer.due()
    breaker.record_success()
    assert pacer.due()


# ---- both reconcilers, through their real loop --------------------------------------------------


def _liberator(store: MemStore) -> tuple[Any, Any]:
    row = lib._row(store, OrderState.PENDING_CANCEL, age_seconds=3 * 86400)
    return lib._reconciler(store), respx.get(f"{_LIB_BASE}/orders/{row.account}")


def _streaming_pro(store: MemStore) -> tuple[Any, Any]:
    row = sp._row(store, OrderState.NEW, age_seconds=3600)
    return sp._reconciler(), sp._route(row.account, row.market.value)


_BOTH = pytest.mark.parametrize("build", [_liberator, _streaming_pro])
_Build = Callable[[MemStore], tuple[Any, Any]]


async def _ticks(monkeypatch: pytest.MonkeyPatch, reconciler: Any, clock: _Clock, n: int) -> None:
    """Run the REAL ``run()`` loop for ``n`` ticks of 12 s, without waiting for them."""
    left = n

    async def fake_sleep(seconds: float) -> None:
        nonlocal left
        clock.now += seconds
        left -= 1
        if left <= 0:
            raise asyncio.CancelledError

    monkeypatch.setattr(f"{type(reconciler).__module__}.asyncio.sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        await reconciler.run()


def _use_clock(reconciler: Any, clock: _Clock) -> None:
    reconciler._pacer._clock = clock
    reconciler._repeat._clock = clock


@_BOTH
@respx.mock
async def test_with_no_session_the_loop_polls_every_five_minutes_not_every_12_s(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, build: _Build
) -> None:
    """GH #490: an hour with no session was 300 bridge calls and 300 warnings."""
    store, clock = MemStore(), _Clock()
    patch_repositories(monkeypatch, store)
    reconciler, route = build(store)
    route.respond(status_code=503)
    _use_clock(reconciler, clock)
    reconciler._adapter.breaker = reconciler._pacer._breaker = _open_breaker()
    with caplog.at_level(logging.WARNING):
        await _ticks(monkeypatch, reconciler, clock, 300)
    assert route.call_count == 12
    assert sum("venue orders unavailable" in r.getMessage() for r in caplog.records) == 1


@_BOTH
@respx.mock
async def test_with_a_readable_venue_every_tick_polls_even_if_the_breaker_is_open(
    monkeypatch: pytest.MonkeyPatch, build: _Build
) -> None:
    store, clock = MemStore(), _Clock()
    patch_repositories(monkeypatch, store)
    reconciler, route = build(store)
    empty: Any = [] if build is _streaming_pro else lib._orders_response([])
    route.respond(json=empty)
    _use_clock(reconciler, clock)
    reconciler._adapter.breaker = reconciler._pacer._breaker = _open_breaker()
    await _ticks(monkeypatch, reconciler, clock, 25)
    assert route.call_count == 25


@_BOTH
@respx.mock
async def test_a_stranded_row_warns_once_an_hour_not_once_a_pass(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, build: _Build
) -> None:
    """GH #378: one stranded AWS row logged about 13,400 identical lines in 48 h."""
    store, clock = MemStore(), _Clock()
    patch_repositories(monkeypatch, store)
    reconciler, route = build(store)
    empty: Any = [] if build is _streaming_pro else lib._orders_response([])
    route.respond(json=empty)
    _use_clock(reconciler, clock)
    with caplog.at_level(logging.WARNING):
        await _ticks(monkeypatch, reconciler, clock, 301)
    lines = [r.getMessage() for r in caplog.records if "reconcile: " in r.getMessage()]
    assert len(lines) == 2 and "[+299 repeats" in lines[1]
    assert route.call_count == 301  # quieter, not blinder


@respx.mock
async def test_the_blind_warning_does_not_show_the_account(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = MemStore()
    patch_repositories(monkeypatch, store)
    lib._row(store, OrderState.NEW, age_seconds=60, account="70000002")
    respx.get(f"{_LIB_BASE}/orders/70000002").respond(status_code=503)
    with caplog.at_level(logging.WARNING, logger="src.quant_execution_engine"):
        await lib._reconciler(store).reconcile_once()
    ours = [r.getMessage() for r in caplog.records if "venue orders unavailable" in r.getMessage()]
    assert len(ours) == 1 and "70000002" not in ours[0]
