"""Row-level change capture installed on a task branch.

Every INSERT/UPDATE/DELETE on a data table, including rows removed by
ON DELETE CASCADE, is recorded with its primary key and full before/after
images. The _airlock_net view collapses many writes to the same row into one
net change, which is what the verifier, the diff and the merge all read.
"""
from .db import execute, fetch_all

CAPTURE_SQL = """
CREATE TABLE {s}._airlock_changes (
  seq    BIGSERIAL PRIMARY KEY,
  tbl    TEXT  NOT NULL,
  op     TEXT  NOT NULL,
  pk     JSONB NOT NULL,
  before JSONB,
  after  JSONB,
  at     TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE FUNCTION {s}._airlock_capture() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  img JSONB := CASE WHEN TG_OP = 'DELETE' THEN to_jsonb(OLD) ELSE to_jsonb(NEW) END;
BEGIN
  EXECUTE format('INSERT INTO %I._airlock_changes (tbl, op, pk, before, after) VALUES ($1,$2,$3,$4,$5)', TG_TABLE_SCHEMA)
  USING TG_TABLE_NAME, TG_OP, jsonb_build_object(TG_ARGV[0], img -> TG_ARGV[0]),
        CASE WHEN TG_OP = 'INSERT' THEN NULL ELSE to_jsonb(OLD) END,
        CASE WHEN TG_OP = 'DELETE' THEN NULL ELSE to_jsonb(NEW) END;
  RETURN NULL;
END $$;
CREATE VIEW {s}._airlock_net AS
WITH w AS (
  SELECT tbl, pk,
         first_value(before) OVER win AS before,
         last_value(after)   OVER win AS after,
         row_number()        OVER (PARTITION BY tbl, pk ORDER BY seq DESC) AS rn,
         min(seq)            OVER (PARTITION BY tbl, pk) AS first_seq
  FROM {s}._airlock_changes
  WINDOW win AS (PARTITION BY tbl, pk ORDER BY seq ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING)
)
SELECT tbl, pk, before, after, first_seq,
       CASE WHEN before IS NULL AND after IS NOT NULL THEN 'insert'
            WHEN before IS NOT NULL AND after IS NULL THEN 'delete'
            WHEN before IS DISTINCT FROM after THEN 'update' END AS op
FROM w
WHERE rn = 1 AND before IS DISTINCT FROM after;
"""


def data_tables(conn, schema: str) -> list[dict]:
    """Tables of the data schema with their single-column primary key."""
    return fetch_all(conn, """
        SELECT c.relname AS tbl, a.attname AS pk
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_index i ON i.indrelid = c.oid AND i.indisprimary
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = i.indkey[0]
        WHERE n.nspname = %s AND c.relkind = 'r' AND c.relname NOT LIKE '\\_airlock%%'
        ORDER BY c.relname""", (schema,))


def install(conn, schema: str) -> None:
    execute(conn, CAPTURE_SQL.format(s=schema))
    for t in data_tables(conn, schema):
        # Identifiers come from the catalog, not from user input.
        execute(conn, f'CREATE TRIGGER _airlock AFTER INSERT OR UPDATE OR DELETE ON {schema}."{t["tbl"]}" '
                      f"FOR EACH ROW EXECUTE FUNCTION {schema}._airlock_capture('{t['pk']}')")


def net_changes(conn, schema: str) -> list[dict]:
    return fetch_all(conn, f"SELECT tbl, pk, op, before, after FROM {schema}._airlock_net ORDER BY first_seq")


def summarize(changes: list[dict]) -> dict:
    """Semantic diff: counts per table/op, columns touched, samples."""
    out: dict = {}
    for c in changes:
        t = out.setdefault(c["tbl"], {"insert": 0, "update": 0, "delete": 0, "columns": set(), "samples": []})
        t[c["op"]] += 1
        if c["op"] == "update":
            t["columns"] |= {k for k in c["after"] if c["before"].get(k) != c["after"].get(k)}
        if len(t["samples"]) < 5:
            t["samples"].append({"op": c["op"], "pk": c["pk"], "before": c["before"], "after": c["after"]})
    for t in out.values():
        t["columns"] = sorted(t["columns"])
    return out
