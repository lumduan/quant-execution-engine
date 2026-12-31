"""Adapter-layer errors."""

from __future__ import annotations

from typing import ClassVar

from src.quant_execution_engine.contracts.errors import OrderRejectedError
from src.quant_execution_engine.errors import ExecutionEngineError


class AdapterError(ExecutionEngineError):
    """Unexpected adapter failure."""


class BrokerTransportError(AdapterError):
    """A broker bridge could not be reached, or did not give a usable answer.

    The shared base of each broker's transport error, so the API can answer all of them in one
    place. 🔴 Its text carries the request path, and with it the account number, so it is never
    returned or logged as is: see :func:`adapters.text.safe_text`.
    """


class BrokerUnavailable(OrderRejectedError):
    """A READ failed at the broker bridge. Nothing was sent that could change an order."""

    code: ClassVar[str] = "broker_unavailable"


class BrokerOutcomeUnknown(OrderRejectedError):
    """The bridge failed while an order request was in flight: the order MAY BE LIVE.

    Kept apart from :class:`BrokerUnavailable` and :class:`CircuitOpenError` on purpose. Those
    mean nothing was sent; this one means nobody knows. The order row stays ``PENDING_NEW`` and
    the reconciler settles it. Re-sending the SAME ``client_order_id`` returns that row; a new
    id could fill twice.
    """

    code: ClassVar[str] = "broker_outcome_unknown"


class CancelNotConfirmed(OrderRejectedError):
    """The venue refused the cancel, or could not be asked.

    The row stays ``PENDING_CANCEL``. The order may still be live, or it may have filled before
    the cancel arrived (GH #378), so this is never a synonym for "cancelled".
    """

    code: ClassVar[str] = "cancel_not_confirmed"


class CircuitOpenError(OrderRejectedError):
    """The adapter's session circuit breaker is OPEN — routing halted (§G).

    Wire code pinned ``broker_circuit_open`` by the Phase 3 spec (renamed from
    the Phase-2 placeholder ``broker_session_down``; nothing consumed it).
    """

    code: ClassVar[str] = "broker_circuit_open"
