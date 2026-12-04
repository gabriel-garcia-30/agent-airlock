"""Change capture, policy checks and merge, against a real Postgres."""
import pytest

from airlock import capture, merge, policies
from airlock.branches import SchemaCloneProvider
from airlock.db import connect

P = SchemaCloneProvider()


@pytest.fixture
def branch():
    b = P.create("test")
    yield b
    P.delete(b)


def _verify(b, intent):
    pol = policies.load()
    with b.connect() as c:
        base = b.baseline
        checks = policies.evaluate(c, policies.compile_checks(pol, intent), base, intent)
    return {x.name: x.passed for x in checks}


def _baseline(b):
    with b.connect() as c:
        b.baseline = policies.baseline(c, policies.load())


def test_branch_is_isolated(branch):
    with branch.connect() as c:
        c.execute("DELETE FROM payments")
        c.commit()
    with connect() as c:
        assert c.execute("SELECT count(*) AS n FROM shop.payments").fetchone()["n"] > 0


def test_cascade_deletes_are_captured(branch):
    with branch.connect() as c:
        n_orders = c.execute("SELECT count(*) AS n FROM orders WHERE customer_id = 1").fetchone()["n"]
        c.execute("DELETE FROM customers WHERE id = 1")
        c.commit()
        diff = capture.summarize(capture.net_changes(c, branch.schema))
    assert diff["customers"]["delete"] == 1
    assert diff["orders"]["delete"] == n_orders > 0


def test_net_changes_collapse_multiple_writes(branch):
    with branch.connect() as c:
        c.execute("UPDATE customers SET full_name = 'A' WHERE id = 2")
        c.execute("UPDATE customers SET full_name = 'B' WHERE id = 2")
        c.execute("INSERT INTO customers (email, full_name, created_at) VALUES ('t@t', 'T', now())")
        c.execute("DELETE FROM customers WHERE email = 't@t'")
        c.commit()
        ch = capture.net_changes(c, branch.schema)
    assert len(ch) == 1 and ch[0]["op"] == "update" and ch[0]["after"]["full_name"] == "B"


def test_policy_blocks_cascade_and_undeclared_changes(branch):
    _baseline(branch)
    with branch.connect() as c:
        c.execute("DELETE FROM customers WHERE id IN (1, 2)")
        c.commit()
    res = _verify(branch, policies.Intent(summary="delete two", tables={"customers": {"delete": 2}}))
    assert res["policy: customers delete <= 25"]
    assert not res["policy: orders delete <= 0"]
    assert not res["conserved: total revenue (sum of orders.total_cents)"]
    assert not res["intent: only declared tables/operations changed"]


def test_intent_catches_undeclared_column(branch):
    _baseline(branch)
    with branch.connect() as c:
        c.execute("UPDATE customers SET phone = NULL WHERE id = 3")
        c.commit()
    res = _verify(branch, policies.Intent(summary="names", tables={"customers": {"update": 1, "columns": ["full_name"]}}))
    assert not res["intent: only declared columns updated"]


def test_protected_column(branch):
    _baseline(branch)
    with branch.connect() as c:
        c.execute("UPDATE payments SET card_last4 = '0000' WHERE id = 1")
        c.commit()
    res = _verify(branch, policies.Intent(summary="x", tables={"payments": {"update": 1, "columns": ["card_last4"]}}))
    assert not res["policy: payments.card_last4 never changes"]


def test_merge_applies_only_verified_rows(branch):
    with branch.connect() as c:
        c.execute("UPDATE orders SET customer_id = 1 WHERE customer_id = 2")
        c.execute("INSERT INTO customers (email, full_name, created_at) VALUES ('new@x', 'New', now())")
        c.commit()
        ch = capture.net_changes(c, branch.schema)
    applied = merge.merge(ch)
    assert applied["insert"] == 1 and applied["update"] > 0
    with connect() as c:
        assert c.execute("SELECT count(*) AS n FROM shop.orders WHERE customer_id = 2").fetchone()["n"] == 0
        assert c.execute("SELECT count(*) AS n FROM shop.customers WHERE email = 'new@x'").fetchone()["n"] == 1


def test_merge_refuses_when_prod_drifted(branch):
    with branch.connect() as c:
        c.execute("UPDATE customers SET full_name = 'Branch' WHERE id = 7")
        c.commit()
        ch = capture.net_changes(c, branch.schema)
    with connect() as c:
        c.execute("UPDATE shop.customers SET note = 'edited in prod' WHERE id = 7")
        c.commit()
    with pytest.raises(merge.MergeConflict) as e:
        merge.merge(ch)
    assert e.value.conflicts[0]["pk"] == {"id": 7}
    with connect() as c:  # nothing was written
        assert c.execute("SELECT full_name FROM shop.customers WHERE id = 7").fetchone()["full_name"] != "Branch"


def test_merge_deletes_children_before_parents(branch):
    with branch.connect() as c:
        c.execute("DELETE FROM customers WHERE id = 4")
        c.commit()
        ch = capture.net_changes(c, branch.schema)
    merge.merge(ch)
    with connect() as c:
        assert c.execute("SELECT count(*) AS n FROM shop.orders WHERE customer_id = 4").fetchone()["n"] == 0
