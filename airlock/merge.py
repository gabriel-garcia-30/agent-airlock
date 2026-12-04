"""Merge = replay the verified net change set on production, in one transaction.

We never promote the branch: that would silently discard writes made to
production after the branch was taken. Instead, for every changed row we lock
it in production and compare it with the before-image captured on the branch
(optimistic concurrency at row level). Any mismatch means production drifted
and the whole merge is refused with a conflict report.

Ordering follows the foreign-key graph: inserts and updates parent-first,
deletes child-first (so cascades are not double-counted).
"""
import json

from .config import settings
from .db import connect, execute, fetch_one
from .topo import fk_edges, parents_first


class MergeConflict(Exception):
    def __init__(self, conflicts: list[dict]):
        super().__init__(f"{len(conflicts)} conflicting rows")
        self.conflicts = conflicts


def _pk(change: dict) -> tuple[str, object]:
    (col, val), = change["pk"].items()
    return col, val


def merge(changes: list[dict]) -> dict:
    s = settings.data_schema
    conn = connect(search_path=s)
    try:
        tables = sorted({c["tbl"] for c in changes})
        order = parents_first(tables, fk_edges(conn, s)) if tables else []
        rank = {t: i for i, t in enumerate(order)}
        upserts = sorted([c for c in changes if c["op"] != "delete"], key=lambda c: rank[c["tbl"]])
        deletes = sorted([c for c in changes if c["op"] == "delete"], key=lambda c: -rank[c["tbl"]])

        conflicts = []
        # Phase 1: lock and compare every row we are about to touch.
        for c in upserts + deletes:
            col, val = _pk(c)
            cur = fetch_one(conn, f'SELECT to_jsonb(t) AS row FROM "{c["tbl"]}" t WHERE "{col}" = %s FOR UPDATE', (val,))
            current = cur["row"] if cur else None
            if c["op"] == "insert" and current is not None:
                conflicts.append({"tbl": c["tbl"], "pk": c["pk"], "reason": "row with this key now exists in production"})
            elif c["op"] in ("update", "delete") and current != c["before"]:
                conflicts.append({"tbl": c["tbl"], "pk": c["pk"],
                                  "reason": "row changed in production since the branch was taken" if current else "row no longer exists in production",
                                  "expected": c["before"], "found": current})
        if conflicts:
            conn.rollback()
            raise MergeConflict(conflicts)

        # Phase 2: apply.
        applied = {"insert": 0, "update": 0, "delete": 0}
        for c in upserts:
            col, val = _pk(c)
            img = json.dumps(c["after"])
            if c["op"] == "insert":
                execute(conn, f'INSERT INTO "{c["tbl"]}" SELECT * FROM jsonb_populate_record(NULL::"{c["tbl"]}", %s::jsonb)', (img,))
            else:
                cols = [k for k in c["after"] if c["after"][k] != c["before"].get(k)]
                collist = ", ".join(f'"{k}"' for k in cols)
                execute(conn, f'UPDATE "{c["tbl"]}" SET ({collist}) = (SELECT {collist} FROM jsonb_populate_record(NULL::"{c["tbl"]}", %s::jsonb)) '
                              f'WHERE "{col}" = %s', (img, val))
            applied[c["op"]] += 1
        for c in deletes:
            col, val = _pk(c)
            execute(conn, f'DELETE FROM "{c["tbl"]}" WHERE "{col}" = %s', (val,))
            applied["delete"] += 1
        # Keep sequences ahead of any inserted keys.
        for t in {c["tbl"] for c in upserts if c["op"] == "insert"}:
            col, _ = _pk(next(c for c in upserts if c["tbl"] == t))
            execute(conn, f"SELECT setval(pg_get_serial_sequence('{s}.{t}', '{col}'), (SELECT max(\"{col}\") FROM \"{t}\"))")
        conn.commit()
        return applied
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
