import pytest

from airlock.gateway import Blocked, check

ALLOWED = [("query", "SELECT * FROM customers"), ("execute", "DELETE FROM customers WHERE id = 3"),
           ("execute", "UPDATE orders SET customer_id = 1 WHERE customer_id = 2"),
           ("execute", "INSERT INTO customers (email, full_name, created_at) VALUES ('a@b.c', 'A', now())")]
BLOCKED = [("execute", "TRUNCATE orders"), ("execute", "DROP TABLE orders"), ("execute", "ALTER TABLE orders DROP COLUMN status"),
           ("query", "DELETE FROM orders"), ("execute", "SELECT 1"), ("query", "SELECT 1; SELECT 2"),
           ("query", "WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d"),
           ("query", "SELECT * FROM shop.customers"), ("execute", "DELETE FROM public.x"),
           ("query", "SELECT * FROM _airlock_changes"), ("execute", "DELETE FROM _airlock_changes"),
           ("query", "SELECT pg_sleep(30)"), ("query", "SELECT set_config('search_path', 'shop', false)"),
           ("execute", "COPY orders TO '/tmp/x'"), ("query", "SELECT * FROM pg_shadow")]


@pytest.mark.parametrize("mode,sql", ALLOWED)
def test_allowed(mode, sql):
    check(sql, mode)


@pytest.mark.parametrize("mode,sql", BLOCKED)
def test_blocked(mode, sql):
    with pytest.raises(Blocked):
        check(sql, mode)
