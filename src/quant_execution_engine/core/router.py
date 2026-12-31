"""``OrderRouter`` — the submit/cancel/get orchestration over the frozen rules.

Pipeline order (reconciled in the Phase 2 plan): kill-switch FIRST (hard rule
3 — precedes even dedupe), then the frozen validation sequence: dedupe →
capability gate → PTRM → stage gate → venue-class hook (no-op Phase 2) →
single-flight insert + place. A duplicate ``client_order_id`` is never an
error: it returns the prior result (ADR §A).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

import asyncpg
from pydantic import ValidationError

from src.quant_execution_engine.adapters.base import (
    AccountInfo,
    AmendAck,
    BrokerAdapter,
    OrderPathOutcome,
    OrderPathProbe,
    Position,
    VenueOrderView,
)
from src.quant_execution_engine.adapters.errors import (
    AdapterError,
    BrokerOutcomeUnknown,
    BrokerTransportError,
    CancelNotConfirmed,
)
from src.quant_execution_engine.adapters.market_data import MarketDataClient
from src.quant_execution_engine.adapters.sim import FillPriceSource, SimAdapter
from src.quant_execution_engine.adapters.text import safe_text
from src.quant_execution_engine.cache.single_flight import single_flight
from src.quant_execution_engine.config.settings import Settings
from src.quant_execution_engine.contracts import capabilities
from src.quant_execution_engine.contracts.enums import (
    Broker,
    HandleResolution,
    Market,
    OrderState,
    OrderType,
    PositionEffect,
    Side,
    Tif,
    to_public_status,
)
from src.quant_execution_engine.contracts.errors import (
    AmendRejected,
    ConcurrentSubmit,
    IllegalTransition,
    OrderNotFound,
)
from src.quant_execution_engine.contracts.orders import NormalizedOrder, NormalizedOrderResult
from src.quant_execution_engine.core import state_machine
from src.quant_execution_engine.core.handle_recovery import HandleResolver, recover_handle
from src.quant_execution_engine.core.kill_switch import KillSwitch
from src.quant_execution_engine.core.price_band import PriceBandCheck
from src.quant_execution_engine.core.risk import RiskGate
from src.quant_execution_engine.core.routing_authority import assert_may_route_real
from src.quant_execution_engine.core.stage import AdapterIntent, resolve_adapter
from src.quant_execution_engine.db import repositories
from src.quant_execution_engine.db.errors import DuplicateOrderSignal
from src.quant_execution_engine.db.models import FillRow, OrderResultRow, OrderRow

logger = logging.getLogger(__name__)

# The order-path probe's clock (GH #468). A module-level name so a test can move it without
# touching time.monotonic, which the event loop also reads.
_monotonic = time.monotonic

# The order-path probe's rate-bound state (GH #468), PROCESS-WIDE on purpose. 🔴 It lived on the
# OrderRouter instance until 2026-12-01, and `api/deps.py` `get_router_dep` builds a NEW router
# for EVERY request, so the cache and the locks were thrown away after each call and the
# "one venue call per (broker, account, market) per window" bound never held in production.
# Found on the AWS deploy of 2026-12-01: a repeat call one second later reached the venue
# (cached=False). Tests now build two routers, as production does.
_PROBE_LAST: dict[tuple[Broker, str, Market], tuple[float, OrderPathProbe, datetime]] = {}
_PROBE_LOCKS: dict[tuple[Broker, str, Market], asyncio.Lock] = {}

_POLL_INTERVAL_SECONDS = 0.05


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class SubmitOutcome:
    """The result, whether it was served from the dedupe path, and how much we KNOW.

    ``resolution`` is transient per-submit knowledge, not order state, which is why
    it rides here and not on the persisted :class:`NormalizedOrderResult`. It answers
    the question the state cannot: *did we read the venue, or are we guessing?*
    """

    result: NormalizedOrderResult
    duplicate: bool
    resolution: HandleResolution = HandleResolution.CONFIRMED


def _amended_order(
    row: OrderRow,
    client_order_id: str,
    *,
    new_price: Decimal | None,
    new_qty: int | None,
) -> NormalizedOrder:
    """Rebuild a NormalizedOrder from a stored row with overridden price/qty.

    Shared by both amend branches: native re-uses the same ``client_order_id``,
    cancel_replace supplies the fresh replacement id.
    """
    return NormalizedOrder(
        client_order_id=client_order_id,
        broker=row.broker,
        account=row.account,
        market=row.market,
        symbol=row.symbol,
        side=row.side,
        order_type=row.order_type,
        price=new_price if new_price is not None else row.price,
        stop_price=row.stop_price,
        quantity=new_qty if new_qty is not None else row.quantity,
        display_qty=row.display_qty,
        tif=row.tif,
        position_effect=row.position_effect,
    )


@dataclass(frozen=True)
class OrderPathResult:
    """One order-path probe answer, and whether it came from the rate-bound window (GH #468)."""

    probe: OrderPathProbe
    checked_at: datetime
    cached: bool


class OrderRouter:
    """Per-request orchestrator (cheap to build; backed by process singletons)."""

    def __init__(
        self,
        *,
        settings: Settings,
        pool: asyncpg.Pool,
        redis: Any | None,
        liberator_adapter: BrokerAdapter | None = None,
        streaming_pro_adapter: BrokerAdapter | None = None,
        sim_price_source: FillPriceSource | None = None,
        market_data_client: MarketDataClient | None = None,
        handle_resolver: HandleResolver | None = None,
    ) -> None:
        self._settings = settings
        self._pool = pool
        self._redis = redis
        self._sim = SimAdapter(
            default_fill_price=settings.sim_default_fill_price,
            price_source=sim_price_source,
        )
        # Injected process singletons (api/deps.py / runtime); None = not configured.
        self._liberator = liberator_adapter
        self._streaming_pro = streaming_pro_adapter
        # TK-0423: recovers a venue handle the place-ack did not carry. None => the
        # submit path reports UNKNOWN rather than guessing (it never raises again).
        self._handle_resolver = handle_resolver
        self._risk = RiskGate(settings, redis)
        # The price-band check (A2) is advisory + default-off: with no market-data
        # client injected it runs against an unconfigured client, so .enabled is
        # False and check() is a no-op. The shared singleton is borrowed, not owned.
        self._price_band = PriceBandCheck(
            settings, market_data_client or MarketDataClient(None, None)
        )
        self.kill_switch = KillSwitch(settings, redis)

    def _resolve_adapter(
        self,
        broker: Broker,
        *,
        account: str,
        intent: AdapterIntent = AdapterIntent.TRADE,
    ) -> BrokerAdapter:
        """Thread every injected adapter through the stage ladder (one call site).

        EH6 is enforced here, immediately after resolution, because this is the **only**
        production path to a real adapter — ``resolve_adapter`` itself never sees the account
        (it takes stage and broker only), so the check has to sit where both are in hand.
        """
        adapter = resolve_adapter(
            self._settings.stage,
            broker,
            sim_adapter=self._sim,
            liberator_adapter=self._liberator,
            streaming_pro_adapter=self._streaming_pro,
            intent=intent,
        )
        assert_may_route_real(
            settings=self._settings,
            account=account,
            broker=broker,
            adapter=adapter,
            sim_adapter=self._sim,
        )
        return adapter

    # ------------------------------------------------------------------ submit
    async def submit(self, order: NormalizedOrder, strategy_id: str | None = None) -> SubmitOutcome:
        """The full frozen submit pipeline.

        ``strategy_id`` (the ``X-Strategy-Id`` header, D16) is persisted with the
        order and echoed on every order-update event — it is transport metadata,
        not part of the frozen ``NormalizedOrder`` contract, so it threads
        alongside the order, never inside it.
        """
        await self.kill_switch.assert_disengaged()  # FIRST (hard rule 3)

        existing = await repositories.fetch_order_result(self._pool, order.client_order_id)
        if existing is not None:
            return SubmitOutcome(result=self._to_result(existing), duplicate=True)

        caps = capabilities.lookup(order.broker, order.market)
        caps.assert_supports(order.order_type, order.tif, order.position_effect)

        await self._risk.check(order)
        # Advisory price-band check (A2), AFTER the PTRM gate and BEFORE any
        # adapter routing — a capped/malformed order is rejected before any
        # market-data hop, and the kill-switch-first invariant is preserved.
        await self._price_band.check(order)

        adapter = self._resolve_adapter(order.broker, account=order.account)
        adapter.breaker.guard()
        # Venue-class field validation hook: per-(broker, market, order_type)
        # strict rules plug in here in Phases 3/4 (ADR §G); no-op in Phase 2.

        lock_key = f"exe:submit:{order.client_order_id}"
        async with single_flight(
            self._redis, lock_key, ttl_seconds=self._settings.submit_lock_ttl_seconds
        ) as acquired:
            if not acquired:
                return await self._await_concurrent(order.client_order_id)
            try:
                await repositories.insert_order(self._pool, order, strategy_id)
            except DuplicateOrderSignal:
                row = await repositories.fetch_order_result(self._pool, order.client_order_id)
                if row is None:  # pragma: no cover - PK fired, row must exist
                    raise ConcurrentSubmit(
                        "submit raced and no durable row is visible yet",
                        client_order_id=order.client_order_id,
                    ) from None
                return SubmitOutcome(result=self._to_result(row), duplicate=True)
            resolution = await self._place_and_settle(adapter, order)

        row = await repositories.fetch_order_result(self._pool, order.client_order_id)
        if row is None:  # pragma: no cover - we just inserted it
            raise OrderNotFound("order vanished mid-submit", client_order_id=order.client_order_id)
        return SubmitOutcome(result=self._to_result(row), duplicate=False, resolution=resolution)

    async def _place_and_settle(
        self, adapter: BrokerAdapter, order: NormalizedOrder
    ) -> HandleResolution:
        """Route to the adapter and persist the resulting lifecycle.

        Returns how much the engine actually KNOWS afterwards — see
        :class:`HandleResolution`. A venue that answered (ack or reject) is
        ``CONFIRMED``; only the handle-recovery path can degrade that.
        """
        try:
            ack = await adapter.place(order)
        except BrokerTransportError as exc:
            # The request may have reached the venue. The row stays PENDING_NEW and the
            # reconciler settles it; the caller must not read this as "nothing was sent".
            logger.error(
                "submit %s: %s bridge failed in flight, outcome unknown: %s",
                order.client_order_id,
                order.broker.value,
                safe_text(exc),
            )
            raise BrokerOutcomeUnknown(
                "the broker bridge failed while this order was in flight: it MAY BE LIVE. Do not "
                "resubmit it under a new client_order_id; read GET /orders/{client_order_id}",
                client_order_id=order.client_order_id,
            ) from exc
        if ack.rejected:
            await repositories.update_status(self._pool, order.client_order_id, OrderState.REJECTED)
            await repositories.set_reject_reason(
                self._pool, order.client_order_id, ack.reject_reason or "rejected by adapter"
            )
            return HandleResolution.CONFIRMED
        if ack.broker_order_id is None:
            # 🔴 This used to `raise AdapterError(...)`, which surfaced as HTTP 500 for an
            # order the venue had ACCEPTED ([[TK-0424]]) — the caller could not tell "it
            # failed" from "it is live and I lost the handle". The Liberator place-ack
            # carries no orderNo AT ALL (measured 2026-08-25 on both a terminal-on-arrival
            # FOK and a resting DAY limit), so this is the normal path for that venue, not
            # a contract violation. Recover the handle from venue truth instead.
            return await self._recover_handle(order)
        # ONE statement: status -> NEW + broker_order_id (§B atomic; trigger audits).
        await repositories.ack_order(self._pool, order.client_order_id, ack.broker_order_id)
        for fill in ack.fills:
            await repositories.apply_fill(
                self._pool,
                order.client_order_id,
                broker_fill_id=fill.broker_fill_id,
                price=fill.price,
                quantity=fill.quantity,
                exec_ts=fill.exec_ts,
                total_quantity=order.quantity,
            )
        if ack.remainder_cancelled:
            await repositories.update_status(
                self._pool, order.client_order_id, OrderState.PENDING_CANCEL
            )
            await adapter.cancel(order.client_order_id)
            await repositories.update_status(
                self._pool, order.client_order_id, OrderState.CANCELLED
            )
        return HandleResolution.CONFIRMED

    async def _recover_handle(self, order: NormalizedOrder) -> HandleResolution:
        """Burst against venue truth to recover a handle the ack did not carry.

        With no resolver injected this does NOT raise and does NOT invent state: the
        row stays ``PENDING_NEW`` and the caller is told ``UNKNOWN``, which is the
        honest reading — the order is at the venue and we hold no handle. The steady
        reconcile loop repairs the row on its next pass either way.
        """
        cid = order.client_order_id
        if self._handle_resolver is None:
            logger.error(
                "submit %s: ack carried no broker_order_id and no handle resolver is "
                "configured for %s — the order MAY BE LIVE at the venue; never resubmit",
                cid,
                order.broker.value,
            )
            return HandleResolution.UNKNOWN
        row = await repositories.fetch_order(self._pool, cid)
        submitted_at = row.created_at if row is not None else _utc_now()
        return await recover_handle(
            self._handle_resolver,
            client_order_id=cid,
            submitted_at=submitted_at,
            cadence_seconds=self._settings.handle_recovery_cadence_ms / 1000.0,
            deadline_seconds=self._settings.handle_recovery_deadline_ms / 1000.0,
            min_polls=self._settings.handle_recovery_min_polls,
        )

    async def _await_concurrent(self, client_order_id: str) -> SubmitOutcome:
        """Lock-miss: an identical submit is mid-flight — wait briefly for its row."""
        budget = self._settings.submit_lock_wait_ms / 1000.0
        waited = 0.0
        while True:
            row = await repositories.fetch_order_result(self._pool, client_order_id)
            if row is not None:
                return SubmitOutcome(result=self._to_result(row), duplicate=True)
            if waited >= budget:
                raise ConcurrentSubmit(
                    "an identical submit is in flight; retry shortly",
                    client_order_id=client_order_id,
                )
            await asyncio.sleep(_POLL_INTERVAL_SECONDS)
            waited += _POLL_INTERVAL_SECONDS

    # ------------------------------------------------------------------ cancel
    async def cancel(self, client_order_id: str) -> NormalizedOrderResult:
        """NEW/PARTIALLY_FILLED -> PENDING_CANCEL -> CANCELLED (frozen edges only).

        Deliberately NOT blocked by the kill-switch: cancels reduce risk and
        the mass-cancel sweep uses this same path.
        """
        row = await repositories.fetch_order(self._pool, client_order_id)
        if row is None:
            raise OrderNotFound("unknown client_order_id", client_order_id=client_order_id)
        if state_machine.is_terminal(row.status):
            raise IllegalTransition(
                f"order is already terminal ({row.status})", client_order_id=client_order_id
            )
        if row.status is OrderState.PENDING_CANCEL:
            return await self.get(client_order_id)  # idempotent re-cancel
        if row.status in (OrderState.PENDING_NEW, OrderState.PENDING_REPLACE):
            raise IllegalTransition(
                f"no frozen cancel edge from {row.status} (transient pending state)",
                client_order_id=client_order_id,
            )
        adapter = self._resolve_adapter(row.broker, account=row.account)
        adapter.breaker.guard()
        await repositories.update_status(self._pool, client_order_id, OrderState.PENDING_CANCEL)
        ack = await adapter.cancel(client_order_id)
        if not ack.ok:
            # The row stays PENDING_CANCEL. Reconciliation confirms a cancel the venue shows;
            # a fill that beat the cancel is NOT recorded (GH #378), so say so here.
            raise CancelNotConfirmed(
                "the venue did not confirm this cancel: the order may still be live, or may have "
                "filled. Read the venue's order list before acting on it",
                client_order_id=client_order_id,
                detail={"reason": safe_text(ack.reason or "no reason given")},
            )
        await repositories.update_status(self._pool, client_order_id, OrderState.CANCELLED)
        return await self.get(client_order_id)

    # ------------------------------------------------------------------- amend
    async def amend(
        self,
        client_order_id: str,
        *,
        new_client_order_id: str | None = None,
        new_price: Decimal | None = None,
        new_qty: int | None = None,
    ) -> SubmitOutcome:
        """Amend price/qty; branches on the order's declared amend semantics.

        The branch key is the ORDER's ``capabilities.lookup(broker, market).amend``:
        ``native`` (sim) amends in place via PENDING_REPLACE; ``cancel_replace``
        (Liberator + Streaming Pro, which have no amend route, R2) cancels then
        resubmits. After the broker-023 removal no REAL broker declares ``native``
        — the in-place path is exercised only by the ``sim`` broker.

        Kill-switch FIRST (asymmetric with the un-gated cancel path): amends can
        *increase* exposure, so the switch precedes everything in the amend path
        — a cancel reduces risk and stays un-gated, an amend must not slip a
        larger order past an engaged kill-switch.
        """
        await self.kill_switch.assert_disengaged()  # FIRST — amends can raise exposure
        if new_price is None and new_qty is None:
            raise AmendRejected(
                "amend requires new_price and/or new_qty", client_order_id=client_order_id
            )
        row = await repositories.fetch_order(self._pool, client_order_id)
        if row is None:
            raise OrderNotFound("unknown client_order_id", client_order_id=client_order_id)
        semantics = capabilities.lookup(row.broker, row.market).amend
        if semantics == "native":
            return await self._amend_native(
                row, new_client_order_id, new_price=new_price, new_qty=new_qty
            )
        return await self._amend_cancel_replace(
            row, new_client_order_id, new_price=new_price, new_qty=new_qty
        )

    async def _amend_cancel_replace(
        self,
        row: OrderRow,
        new_client_order_id: str | None,
        *,
        new_price: Decimal | None,
        new_qty: int | None,
    ) -> SubmitOutcome:
        """Cancel+replace orchestration (Liberator has no amend route, R2).

        The old order ends CANCELLED via the frozen PENDING_CANCEL path
        (PENDING_REPLACE is reserved for native amends); the replacement enters
        the FULL frozen submit pipeline under the caller-supplied fresh
        ``client_order_id``. Declared consequences of ``cancel_replace``
        semantics: queue priority is lost and a brief no-resting-order window
        exists. Under an engaged kill-switch the amend is rejected up front (see
        :meth:`amend`). The replacement gets NO PTRM exemption: a price-only
        amend re-using the same quantity inside the duplicate-burst window is
        risk-rejected (old order already cancelled — flat, retry after window).
        """
        if new_client_order_id is None:
            raise AmendRejected(
                "cancel_replace amend requires new_client_order_id",
                client_order_id=row.client_order_id,
            )
        await self.cancel(row.client_order_id)
        replacement = _amended_order(row, new_client_order_id, new_price=new_price, new_qty=new_qty)
        # The replacement inherits the original's strategy attribution (D16) so
        # the stream keeps both legs under one strategy_id.
        return await self.submit(replacement, row.strategy_id)

    async def _amend_native(
        self,
        row: OrderRow,
        new_client_order_id: str | None,
        *,
        new_price: Decimal | None,
        new_qty: int | None,
    ) -> SubmitOutcome:
        """Native amend over the frozen PENDING_REPLACE -> NEW edge (sim only).

        The amend rides one atomic ``replace_order`` UPDATE (status + price +
        quantity in one statement, so the audit trigger snapshots the amended
        values). A venue amend-reject (e.g. a partial fill raced the amend) is a
        NON-terminal restore: PENDING_REPLACE -> NEW (+ PARTIALLY_FILLED when
        already partly filled), then ``AmendRejected`` (409). The order is still
        LIVE — ``reject_reason`` is deliberately NOT written (it would imply the
        order is dead); the two audit rows + the typed envelope are the evidence.
        """
        cid = row.client_order_id
        if new_client_order_id is not None:
            raise AmendRejected(
                "native amend keeps the same client_order_id; omit new_client_order_id",
                client_order_id=cid,
            )
        if row.status not in (OrderState.NEW, OrderState.PARTIALLY_FILLED):
            detail = (
                "amend already in flight"
                if row.status is OrderState.PENDING_REPLACE
                else f"no amend edge from {row.status}"
            )
            raise IllegalTransition(detail, client_order_id=cid)

        result = await repositories.fetch_order_result(self._pool, cid)
        if result is None:  # pragma: no cover - row was just fetched
            raise OrderNotFound("order vanished mid-amend", client_order_id=cid)
        filled_qty = result.filled_qty
        self._assert_amend_quantities(cid, row, new_qty, filled_qty)

        amended = _amended_order(row, cid, new_price=new_price, new_qty=new_qty)
        await self._risk.check(amended)  # NO exemption (E17): a reject leaves the original resting

        adapter = self._resolve_adapter(row.broker, account=row.account)
        adapter.breaker.guard()

        await repositories.update_status(self._pool, cid, OrderState.PENDING_REPLACE)
        ack = await self._venue_amend(adapter, cid, new_price=new_price, new_qty=new_qty)
        if ack.ok:
            await repositories.replace_order(self._pool, cid, new_price, new_qty)
            await self._restore_partial(cid, filled_qty)
            return SubmitOutcome(result=await self.get(cid), duplicate=False)
        # Venue amend-reject: restore non-terminally; the order is still live.
        await repositories.update_status(self._pool, cid, OrderState.NEW)
        await self._restore_partial(cid, filled_qty)
        logger.warning("native amend rejected for %s: %s", cid, ack.reason)
        raise AmendRejected(ack.reason or "amend rejected by venue", client_order_id=cid)

    @staticmethod
    def _assert_amend_quantities(
        cid: str,
        row: OrderRow,
        new_qty: int | None,
        filled_qty: int,
    ) -> None:
        """Pre-flight the DB column CHECKs (quantity>0, display_qty<=quantity)."""
        if new_qty is None:
            return
        if new_qty <= filled_qty:
            raise AmendRejected("new_qty <= filled quantity; cancel instead", client_order_id=cid)
        if row.display_qty is not None and new_qty < row.display_qty:
            raise AmendRejected(
                "new_qty < display_qty (would violate display_qty <= quantity)",
                client_order_id=cid,
            )

    async def _venue_amend(
        self,
        adapter: BrokerAdapter,
        cid: str,
        *,
        new_price: Decimal | None,
        new_qty: int | None,
    ) -> AmendAck:
        """Call the adapter amend; any AdapterError is treated as ack-not-ok."""
        try:
            return await adapter.amend(cid, new_price=new_price, new_qty=new_qty)
        except AdapterError as exc:
            return AmendAck(ok=False, semantics="native", reason=str(exc))

    async def _restore_partial(self, cid: str, filled_qty: int) -> None:
        """Two-step restore: NEW -> PARTIALLY_FILLED when the order is partly filled."""
        if filled_qty > 0:
            await repositories.update_status(self._pool, cid, OrderState.PARTIALLY_FILLED)

    async def mass_cancel(self) -> tuple[list[str], list[str]]:
        """Flatten-and-halt sweep: best-effort cancel of every open order."""
        cancelled: list[str] = []
        failed: list[str] = []
        for row in await repositories.fetch_open_orders(self._pool):
            try:
                adapter = self._resolve_adapter(row.broker, account=row.account)
                await repositories.update_status(
                    self._pool, row.client_order_id, OrderState.PENDING_CANCEL
                )
                ack = await adapter.cancel(row.client_order_id)
                if not ack.ok:
                    raise AdapterError(f"cancel not confirmed: {ack.reason}")
                await repositories.update_status(
                    self._pool, row.client_order_id, OrderState.CANCELLED
                )
                cancelled.append(row.client_order_id)
            except Exception:  # noqa: BLE001 - the sweep must never stop early
                logger.exception("mass-cancel failed for %s", row.client_order_id)
                failed.append(row.client_order_id)
        return cancelled, failed

    # --------------------------------------------------------------------- get
    async def get(self, client_order_id: str) -> NormalizedOrderResult:
        """Aggregate read: order row + fill sums -> NormalizedOrderResult."""
        row = await repositories.fetch_order_result(self._pool, client_order_id)
        if row is None:
            raise OrderNotFound("unknown client_order_id", client_order_id=client_order_id)
        return self._to_result(row)

    # ------------------------------------------------------------- broker reads
    # These exist so a strategy never has to know WHICH broker it is talking to.
    # Liberator and Streaming Pro have nothing in common at the wire — different
    # URLs, different payloads, different money-field names — and a strategy that
    # reads them directly learns both dialects and grows a third when a third
    # broker lands. That is an abstraction leak which COMPOUNDS per broker rather
    # than staying constant, which is why it is worth a route even though the
    # direct read is safe (GH #234, operator ruling 2026-08-27).
    #
    # ⚠️ Both resolve through ``_resolve_adapter``, so the stage ladder AND EH6
    # apply. EH6 refusing a READ is arguably over-broad — it exists to stop two
    # nodes routing one account into double fills, and a read cannot double-fill —
    # but it fails CLOSED and does not block the actual consumer (AWS declares both
    # accounts it reads). Decoupling reads from EH6 would be a new decision; it is
    # recorded here rather than taken quietly.
    #
    # ⚠️ Deliberately NO ``breaker.guard()``. A tripped breaker refuses placements;
    # a read is exactly what an operator wants DURING a trip, to see venue state.
    # Guarding would remove visibility at the moment it is most needed. A genuinely
    # dead session surfaces as a transport error, which has no typed handler, so the
    # caller gets a bare 500, not a 503 (TK-0553, measured in the pre-open window).

    async def get_account(self, broker: Broker, account: str) -> AccountInfo:
        """Normalized balance/buying-power for one account, from venue truth.

        🔴 Every optional field on :class:`AccountInfo` means *"this broker did not
        report it"*, **never zero** — see [[TK-0396]], where a ``0`` invented for an
        unreported field was returned for accounts holding real five-figure balances.
        Callers must not re-collapse ``None`` into ``0``.
        """
        adapter = self._resolve_adapter(broker, account=account, intent=AdapterIntent.READ)
        return await adapter.get_account(account)

    async def get_open_orders(self, broker: Broker, account: str) -> list[NormalizedOrder]:
        """VENUE-TRUTH resting orders for one account — not the durable store.

        ⚠️ This answers *"what is live at the venue right now"*, which is a different
        question from *"what happened to my orders"*. It is RESTING-only, carries the
        venue's view rather than ours, and for Liberator the venue list is TODAY-only.
        The durable store — which carries the caller's own ``client_order_id`` and all
        history — is read through ``get``/``GET /orders/{client_order_id}``.
        """
        adapter = self._resolve_adapter(broker, account=account, intent=AdapterIntent.READ)
        return await adapter.get_open_orders(account)

    async def get_positions(self, broker: Broker, account: str) -> list[Position]:
        """VENUE-TRUTH holdings for one account.

        Resolved through ``_resolve_adapter(intent=READ)`` like the other broker reads, so
        EH6 applies: an account this node is not the router for is refused, read or write.

        ⚠️ Coverage is **asymmetric by broker and by market**, and callers must not read an
        empty list as "flat" without knowing which they asked:

        * ``liberator`` — SET and TFEX both parse (schema observed 2026-08-28).
        * ``streaming_pro`` — SET parses; a TFEX account that actually holds something
          raises ``streaming_pro_positions_uncaptured`` rather than guessing, because that
          element schema has never been seen non-empty.

        No ``breaker.guard()``, matching the other reads: a read is what an operator wants
        most when the breaker has tripped.
        """
        adapter = self._resolve_adapter(broker, account=account, intent=AdapterIntent.READ)
        return await adapter.get_positions(account)

    async def get_venue_orders(self, broker: Broker, account: str) -> list[VenueOrderView]:
        """The venue's OWN order list for one account — any state, any origin (GH #398).

        The one place an order placed by hand appears: the venue lists by account, not by client.
        Resolved exactly like the other broker reads (stage ladder + EH6).
        """
        adapter = self._resolve_adapter(broker, account=account, intent=AdapterIntent.READ)
        return await adapter.get_venue_orders(account)

    async def probe_order_path(
        self, broker: Broker, account: str, market: Market, symbol: str, price: Decimal
    ) -> OrderPathResult:
        """Probe the venue's ORDER path for one account WITHOUT placing an order (GH #468).

        Resolved exactly like the broker reads (stage ladder + EH6), because it makes no order.
        A real, valid :class:`NormalizedOrder` is built (BUY LIMIT DAY; 100 shares on SET, one
        contract OPEN on TFEX) so the venue sees the body a real place would send. At most one
        probe per ``(broker, account, market)`` per ``order_path_probe_min_interval_seconds``, and
        a probe is at most two venue calls (the adapter's one retry after the bridge discards a
        refused session); a repeat inside the window gets the last answer, marked cached. No
        ``breaker.guard()`` and no breaker feed: a refused probe is a finding, and a breaker trip
        would mass-cancel.
        """
        adapter = self._resolve_adapter(broker, account=account, intent=AdapterIntent.READ)
        try:
            order = NormalizedOrder(
                client_order_id=str(uuid4()),
                broker=broker,
                account=account,
                market=market,
                symbol=symbol,
                side=Side.BUY,
                order_type=OrderType.LIMIT,
                price=price,
                quantity=100 if market is Market.SET else 1,
                tif=Tif.DAY,
                position_effect=PositionEffect.OPEN if market is Market.TFEX else None,
            )
        except ValidationError as exc:
            # The route's own query validation makes this unreachable from HTTP today; kept so a
            # direct caller gets a finding, not a 500. No venue call, so nothing is cached.
            probe = OrderPathProbe(
                outcome=OrderPathOutcome.INPUT_REJECTED,
                message=f"not a valid order: {exc.errors()[0].get('msg', 'invalid')}"[:200],
            )
            return OrderPathResult(probe=probe, checked_at=datetime.now(UTC), cached=False)
        key = (broker, account, market)
        async with _PROBE_LOCKS.setdefault(key, asyncio.Lock()):
            last = _PROBE_LAST.get(key)
            now = _monotonic()
            window = self._settings.order_path_probe_min_interval_seconds
            if last is not None and now - last[0] < window:
                return OrderPathResult(probe=last[1], checked_at=last[2], cached=True)
            probe = await adapter.probe_order_path(order)
            checked_at = datetime.now(UTC)
            _PROBE_LAST[key] = (now, probe, checked_at)
        return OrderPathResult(probe=probe, checked_at=checked_at, cached=False)

    async def get_order_history(
        self,
        broker: Broker,
        account: str,
        *,
        since: datetime,
        until: datetime,
        before: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[list[OrderResultRow], dict[str, list[FillRow]], datetime | None]:
        """One page of the account's orders FROM THE STORE — engine-routed only (GH #398).

        🔑 The adapter is resolved and then NOT used. That is deliberate: it applies the SAME
        gating as every other account read (stage ladder + EH6), so this route cannot show an
        account the node could not otherwise read. The store itself is never a venue call.
        """
        self._resolve_adapter(broker, account=account, intent=AdapterIntent.READ)
        rows = await repositories.fetch_account_orders(
            self._pool,
            account=account,
            broker=broker,
            since=since,
            until=until,
            before=before,
            limit=limit,
        )
        fills = await repositories.fetch_fills_for_orders(
            self._pool, [r.client_order_id for r in rows]
        )
        return rows, fills, await repositories.fetch_first_order_at(self._pool)

    def _to_result(self, row: OrderResultRow) -> NormalizedOrderResult:
        return NormalizedOrderResult(
            client_order_id=row.client_order_id,
            broker_order_id=row.broker_order_id,
            broker=row.broker,
            status=to_public_status(row.status, row.filled_qty),
            engine_state=row.status,
            filled_qty=row.filled_qty,
            remaining_qty=row.quantity - row.filled_qty,
            avg_fill_price=row.avg_fill_price,
            reject_reason=row.reject_reason,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
