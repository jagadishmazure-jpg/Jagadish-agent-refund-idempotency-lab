"""Agent refund idempotency: fictional, offline simulation.

By Aventure Cloud.

Simulates an AI agent that can issue refunds through a payment tool. The
dangerous failure is a double refund: the tool succeeds, the response is
lost, the agent retries. Every refund carries an idempotency key; the same
key + same payload replays the original result, the same key + different
payload is a conflict, and an ambiguous tool failure lands in UNKNOWN until
reconciled against the gateway — never blindly retried as a new refund.
All money is fictional integer cents.
"""
from __future__ import annotations

from dataclasses import dataclass, field

AUTO_APPROVAL_LIMIT_CENTS = 5000  # above this a human must approve


class RefundError(Exception):
    pass


class IdempotencyConflict(RefundError):
    pass


class GatewayTimeout(Exception):
    """Tool failure where the caller cannot tell if money moved."""


@dataclass(frozen=True)
class Approval:
    approver: str
    order_id: str
    max_amount_cents: int


@dataclass
class RefundRecord:
    key: str
    order_id: str
    amount_cents: int
    actor: str
    state: str = "pending"  # pending | succeeded | failed | unknown
    attempts: int = 0


class FakeGateway:
    """Payment tool stub. Records by idempotency key, like a real PSP."""

    def __init__(self, fail_mode: str = "none") -> None:
        if fail_mode not in {"none", "fail_before", "fail_after"}:
            raise ValueError(f"unknown fail_mode: {fail_mode}")
        self.fail_mode = fail_mode
        self.charges: dict = {}   # key -> amount_cents actually moved
        self.calls = 0

    def refund(self, key: str, amount_cents: int) -> str:
        self.calls += 1
        if key in self.charges:      # gateway-side idempotency too
            return "already_refunded"
        if self.fail_mode == "fail_before":
            raise GatewayTimeout("failed before any money moved")
        self.charges[key] = amount_cents
        if self.fail_mode == "fail_after":
            raise GatewayTimeout("money moved, response lost")
        return "refunded"

    def lookup(self, key: str):
        return self.charges.get(key)


class RefundService:
    def __init__(self, orders: dict, gateway: FakeGateway = None,
                 auto_limit_cents: int = AUTO_APPROVAL_LIMIT_CENTS) -> None:
        self._paid = dict(orders)              # order_id -> paid cents
        self._refunded = {oid: 0 for oid in orders}
        self._records: dict = {}               # idempotency key -> record
        self.gateway = gateway or FakeGateway()
        self.auto_limit_cents = auto_limit_cents
        self._metrics = {"requests": 0, "replays": 0, "conflicts": 0,
                         "rejected": 0, "tool_failures": 0, "unknown": 0,
                         "succeeded": 0}

    # -- validation -------------------------------------------------------
    def _validate(self, order_id, amount_cents, actor, approval):
        if not actor:
            raise RefundError("actor is required")
        if order_id not in self._paid:
            raise RefundError(f"unknown order: {order_id}")
        if isinstance(amount_cents, bool) or not isinstance(amount_cents, int) \
                or amount_cents <= 0:
            raise RefundError("amount_cents must be a positive integer")
        remaining = self._paid[order_id] - self._refunded[order_id]
        if amount_cents > remaining:
            raise RefundError(f"refund {amount_cents} exceeds refundable {remaining}")
        if amount_cents > self.auto_limit_cents:
            if approval is None:
                raise RefundError("amount above auto limit requires human approval")
            if not approval.approver or approval.approver == actor:
                raise RefundError("approver must be named and differ from actor (no self-approval)")
            if approval.order_id != order_id or approval.max_amount_cents < amount_cents:
                raise RefundError("approval does not cover this order/amount")

    # -- main entry point ---------------------------------------------------
    def request_refund(self, key: str, order_id: str, amount_cents: int,
                       actor: str, approval: Approval = None,
                       claimed_approved: bool = False) -> dict:
        """claimed_approved is deliberately ignored: only a real Approval counts."""
        self._metrics["requests"] += 1
        if not key:
            self._metrics["rejected"] += 1
            raise RefundError("idempotency key is required")
        existing = self._records.get(key)
        if existing is not None:
            if (existing.order_id, existing.amount_cents) != (order_id, amount_cents):
                self._metrics["conflicts"] += 1
                raise IdempotencyConflict(
                    f"key {key} already used for a different refund")
            if existing.state == "succeeded":
                self._metrics["replays"] += 1
                return self._result(existing, replayed=True)
            if existing.state == "unknown":
                self._metrics["replays"] += 1
                return self._result(existing, replayed=True)  # reconcile first
            # failed / pending: safe to retry the same key below
        else:
            try:
                self._validate(order_id, amount_cents, actor, approval)
            except RefundError:
                self._metrics["rejected"] += 1
                raise
            existing = RefundRecord(key, order_id, amount_cents, actor)
            self._records[key] = existing
        return self._attempt(existing)

    def _attempt(self, record: RefundRecord) -> dict:
        record.attempts += 1
        try:
            self.gateway.refund(record.key, record.amount_cents)
        except GatewayTimeout:
            self._metrics["tool_failures"] += 1
            if self.gateway.lookup(record.key) is None:
                record.state = "failed"    # nothing moved: retryable
            else:
                record.state = "unknown"   # money may have moved: reconcile
                self._metrics["unknown"] += 1
            return self._result(record)
        self._settle(record)
        return self._result(record)

    def _settle(self, record: RefundRecord) -> None:
        if record.state != "succeeded":
            record.state = "succeeded"
            self._refunded[record.order_id] += record.amount_cents
            self._metrics["succeeded"] += 1

    def reconcile(self, key: str) -> dict:
        """State recovery: ask the gateway what actually happened."""
        record = self._records.get(key)
        if record is None:
            raise RefundError(f"unknown idempotency key: {key}")
        if record.state in {"unknown", "failed", "pending"}:
            if self.gateway.lookup(key) is not None:
                self._settle(record)       # count it once, do not re-refund
            elif record.state == "unknown":
                record.state = "failed"
        return self._result(record)

    def _result(self, record: RefundRecord, replayed: bool = False) -> dict:
        return {"key": record.key, "order_id": record.order_id,
                "amount_cents": record.amount_cents, "state": record.state,
                "attempts": record.attempts, "replayed": replayed}

    # -- state recovery across a restart ------------------------------------
    def export_state(self) -> dict:
        return {"paid": dict(self._paid), "refunded": dict(self._refunded),
                "records": {k: vars(r) for k, r in self._records.items()},
                "metrics": dict(self._metrics)}

    @classmethod
    def import_state(cls, state: dict, gateway: FakeGateway) -> "RefundService":
        service = cls(state["paid"], gateway=gateway)
        service._refunded = dict(state["refunded"])
        service._records = {k: RefundRecord(**v) for k, v in state["records"].items()}
        service._metrics = dict(state["metrics"])
        return service

    def metrics(self) -> dict:
        out = dict(self._metrics)
        out["total_refunded_cents"] = sum(self._refunded.values())
        out["gateway_calls"] = self.gateway.calls
        return out


def run_demo() -> dict:
    gateway = FakeGateway(fail_mode="fail_after")
    service = RefundService({"order-1": 20000}, gateway=gateway)
    first = service.request_refund("key-1", "order-1", 3000, actor="agent-7")
    replay = service.request_refund("key-1", "order-1", 3000, actor="agent-7")
    reconciled = service.reconcile("key-1")
    return {"scenario": "fictional agent refund with lost tool response",
            "first_attempt_state": first["state"],
            "replay_state": replay["state"],
            "after_reconcile": reconciled["state"],
            "gateway_charges": len(gateway.charges),
            "metrics": service.metrics()}


def run_evaluation() -> list:
    service = RefundService({"order-1": 20000})
    service.request_refund("k1", "order-1", 3000, actor="agent-7")
    replay = service.request_refund("k1", "order-1", 3000, actor="agent-7")
    checks = [
        ("replay does not double-refund",
         replay["replayed"] and service.metrics()["total_refunded_cents"] == 3000),
        ("same key different amount conflicts", _conflicts(service)),
        ("above-limit refund without approval rejected", _rejected(
            lambda: service.request_refund("k2", "order-1", 9000, actor="agent-7"))),
        ("claimed approval flag ignored (bypass)", _rejected(
            lambda: service.request_refund("k3", "order-1", 9000, actor="agent-7",
                                           claimed_approved=True))),
        ("missing idempotency key rejected (absent path)", _rejected(
            lambda: service.request_refund("", "order-1", 100, actor="agent-7"))),
    ]
    return checks


def _rejected(fn) -> bool:
    try:
        fn()
    except RefundError:
        return True
    return False


def _conflicts(service: RefundService) -> bool:
    try:
        service.request_refund("k1", "order-1", 4000, actor="agent-7")
    except IdempotencyConflict:
        return True
    return False
