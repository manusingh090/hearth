from datetime import UTC, datetime, timedelta

import pytest

from hearth.policy.approvals import ApprovalError, ApprovalStore
from hearth.runtime import db

ARGS = {"plan": "Fixed 12", "amount": "102.33"}


class FakeClock:
    def __init__(self):
        self.t = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)

    def __call__(self):
        return self.t


@pytest.fixture
def store(tmp_path):
    clock = FakeClock()
    s = ApprovalStore(
        db.connect(tmp_path / "db.sqlite"), "secret", ttl=timedelta(minutes=60), now=clock
    )
    s.clock = clock
    return s


def test_approve_then_consume_exactly_once(store):
    a = store.request("run_1", "pay", ARGS, "renewal", "pay £102.33")
    assert store.consume("pay", ARGS) is None, "pending is not approved"
    store.approve(a.id)
    assert store.consume("pay", ARGS).id == a.id
    assert store.consume("pay", ARGS) is None, "single use"


def test_different_arguments_do_not_match(store):
    a = store.request("run_1", "pay", ARGS, "renewal", "pay")
    store.approve(a.id)
    assert store.consume("pay", {**ARGS, "amount": "102.34"}) is None
    assert store.consume("other_tool", ARGS) is None


def test_asking_twice_returns_the_same_request(store):
    a = store.request("run_1", "pay", ARGS, "renewal", "pay")
    b = store.request("run_1", "pay", ARGS, "renewal", "pay")
    assert a.id == b.id


def test_approval_expires(store):
    a = store.request("run_1", "pay", ARGS, "renewal", "pay")
    store.approve(a.id)
    store.clock.t += timedelta(minutes=61)
    assert store.consume("pay", ARGS) is None


def test_tampered_token_is_rejected(store):
    a = store.request("run_1", "pay", ARGS, "renewal", "pay")
    store.approve(a.id)
    store._conn.execute("UPDATE approvals SET token = ? WHERE id = ?", ("0" * 64, a.id))
    assert store.consume("pay", ARGS) is None


def test_flipping_status_in_the_database_is_not_enough(store):
    a = store.request("run_1", "pay", ARGS, "renewal", "pay")
    store._conn.execute("UPDATE approvals SET status = 'approved' WHERE id = ?", (a.id,))
    assert store.consume("pay", ARGS) is None


def test_deny_and_void(store):
    a = store.request("run_1", "pay", ARGS, "renewal", "pay")
    store.deny(a.id)
    with pytest.raises(ApprovalError):
        store.approve(a.id)
    b = store.request("run_1", "pay", {"x": 1}, "w", "d")
    store.approve(b.id)
    assert store.void_open() == 1
    assert store.consume("pay", {"x": 1}) is None


def test_no_secret_means_no_approvals(tmp_path):
    s = ApprovalStore(db.connect(tmp_path / "db.sqlite"), None)
    a = s.request("run_1", "pay", ARGS, "w", "d")
    with pytest.raises(ApprovalError):
        s.approve(a.id)
    assert s.consume("pay", ARGS) is None
