"""Foreign-key ordering, used by branch cloning and by the merge."""
from .db import fetch_all


def fk_edges(conn, schema: str) -> list[tuple[str, str]]:
    """(child, parent) pairs."""
    rows = fetch_all(conn, """
        SELECT c.relname AS child, p.relname AS parent
        FROM pg_constraint k
        JOIN pg_class c ON c.oid = k.conrelid JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_class p ON p.oid = k.confrelid
        WHERE k.contype = 'f' AND n.nspname = %s""", (schema,))
    return [(r["child"], r["parent"]) for r in rows if r["child"] != r["parent"]]


def parents_first(tables: list[str], edges: list[tuple[str, str]]) -> list[str]:
    order, seen = [], set()

    def visit(t):
        if t in seen:
            return
        seen.add(t)
        for child, parent in edges:
            if child == t and parent in tables:
                visit(parent)
        order.append(t)

    for t in sorted(tables):
        visit(t)
    return order
