"""Tests: allowed / reject / absent / bypass for every gate. By Aventure Cloud."""
import pytest

from agent_refund_idempotency.core import (
    Approval, FakeGateway, IdempotencyConflict, RefundError, RefundService,
    run_demo, run_evaluation,
)


def service(gateway=None):
    return RefundService({"order-1": 20000, "order-2": 4000}, gateway=gateway)


def test_small_refund_succeeds_under_auto_limit():
    result = service().request_refund("k1", "order-1", 3000, actor="agent-7")
    assert result["state"] == "succeeded"


def test_replay_same_key_same_payload_no_double_refund():
    svc = service()
    svc.request_refund("k1", "order-1", 3000, actor="agent-7")
    replay = svc.request_refund("k1", "order-1", 3000, actor="agent-7")
    assert replay["replayed"] is True
    assert svc.metrics()["total_refunded_cents"] == 3000
    assert svc.metrics()["gateway_calls"] == 1


def test_same_key_different_amount_is_conflict():
    svc = service()
    svc.request_refund("k1", "order-1", 3000, actor="agent-7")
    with pytest.raises(IdempotencyConflict):
        svc.request_refund("k1", "order-1", 3001, actor="agent-7")


def test_same_key_different_order_is_conflict():
    svc = service()
    svc.request_refund("k1", "order-1", 3000, actor="agent-7")
    with pytest.raises(IdempotencyConflict):
        svc.request_refund("k1", "order-2", 3000, actor="agent-7")


def test_missing_idempotency_key_rejected_absent_path():
    with pytest.raises(RefundError):
        service().request_refund("", "order-1", 100, actor="agent-7")


def test_unknown_order_and_bad_amounts_rejected():
    svc = service()
    with pytest.raises(RefundError):
        svc.request_refund("k1", "order-404", 100, actor="agent-7")
    with pytest.raises(RefundError):
        svc.request_refund("k2", "order-1", 0, actor="agent-7")
    with pytest.raises(RefundError):
        svc.request_refund("k3", "order-1", -100, actor="agent-7")


def test_refund_cannot_exceed_amount_paid():
    with pytest.raises(RefundError):
        service().request_refund("k1", "order-2", 4001, actor="agent-7",
                                 approval=Approval("priya", "order-2", 99999))


def test_cumulative_refunds_cannot_exceed_paid():
    svc = service()
    svc.request_refund("k1", "order-2", 3000, actor="agent-7")
    with pytest.raises(RefundError):
        svc.request_refund("k2", "order-2", 3000, actor="agent-7")


def test_above_auto_limit_requires_human_approval():
    with pytest.raises(RefundError):
        service().request_refund("k1", "order-1", 9000, actor="agent-7")


def test_above_limit_with_valid_approval_succeeds():
    result = service().request_refund(
        "k1", "order-1", 9000, actor="agent-7",
        approval=Approval("priya", "order-1", 10000))
    assert result["state"] == "succeeded"


def test_self_approval_denied():
    with pytest.raises(RefundError):
        service().request_refund(
            "k1", "order-1", 9000, actor="agent-7",
            approval=Approval("agent-7", "order-1", 10000))


def test_claimed_approved_flag_ignored_bypass():
    with pytest.raises(RefundError):
        service().request_refund("k1", "order-1", 9000, actor="agent-7",
                                 claimed_approved=True)


def test_approval_for_wrong_order_or_amount_denied():
    svc = service()
    with pytest.raises(RefundError):
        svc.request_refund("k1", "order-1", 9000, actor="agent-7",
                           approval=Approval("priya", "order-2", 10000))
    with pytest.raises(RefundError):
        svc.request_refund("k2", "order-1", 9000, actor="agent-7",
                           approval=Approval("priya", "order-1", 8000))


def test_tool_failure_before_charge_is_retryable_same_key():
    gateway = FakeGateway(fail_mode="fail_before")
    svc = service(gateway)
    assert svc.request_refund("k1", "order-1", 3000, actor="agent-7")["state"] == "failed"
    gateway.fail_mode = "none"
    assert svc.request_refund("k1", "order-1", 3000, actor="agent-7")["state"] == "succeeded"
    assert svc.metrics()["total_refunded_cents"] == 3000


def test_tool_failure_after_charge_goes_unknown_not_retried_blindly():
    gateway = FakeGateway(fail_mode="fail_after")
    svc = service(gateway)
    assert svc.request_refund("k1", "order-1", 3000, actor="agent-7")["state"] == "unknown"
    replay = svc.request_refund("k1", "order-1", 3000, actor="agent-7")
    assert replay["state"] == "unknown" and gateway.calls == 1


def test_reconcile_recovers_unknown_and_counts_once():
    gateway = FakeGateway(fail_mode="fail_after")
    svc = service(gateway)
    svc.request_refund("k1", "order-1", 3000, actor="agent-7")
    assert svc.reconcile("k1")["state"] == "succeeded"
    assert svc.reconcile("k1")["state"] == "succeeded"
    assert svc.metrics()["total_refunded_cents"] == 3000
    assert len(gateway.charges) == 1


def test_reconcile_unknown_key_rejected():
    with pytest.raises(RefundError):
        service().reconcile("nope")


def test_state_export_import_survives_restart_replay_still_safe():
    gateway = FakeGateway()
    svc = service(gateway)
    svc.request_refund("k1", "order-1", 3000, actor="agent-7")
    restored = RefundService.import_state(svc.export_state(), gateway)
    replay = restored.request_refund("k1", "order-1", 3000, actor="agent-7")
    assert replay["replayed"] is True
    assert restored.metrics()["total_refunded_cents"] == 3000


def test_metrics_track_replays_conflicts_failures():
    gateway = FakeGateway(fail_mode="fail_after")
    svc = service(gateway)
    svc.request_refund("k1", "order-1", 3000, actor="agent-7")
    svc.request_refund("k1", "order-1", 3000, actor="agent-7")
    with pytest.raises(IdempotencyConflict):
        svc.request_refund("k1", "order-1", 1, actor="agent-7")
    m = svc.metrics()
    assert m["replays"] == 1 and m["conflicts"] == 1
    assert m["tool_failures"] == 1 and m["unknown"] == 1


def test_demo_and_gate():
    demo = run_demo()
    assert demo["first_attempt_state"] == "unknown"
    assert demo["after_reconcile"] == "succeeded"
    assert demo["gateway_charges"] == 1
    assert all(ok for _, ok in run_evaluation())
