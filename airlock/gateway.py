"""Tool gateway: the only way an agent touches data.

* The agent gets a connection to its task branch only; it never sees the
  production URL.
* Every statement is parsed with sqlglot before it reaches Postgres:
  exactly one statement, SELECT for `query`, INSERT/UPDATE/DELETE for
  `execute`; no DDL, TRUNCATE (bypasses row triggers), COPY, DO, SET;
  no schema-qualified names (no escaping the branch); no access to
  Airlock's own _airlock_* tables; no dangerous functions.
* statement_timeout bounds every call.
"""
import json

import sqlglot
from sqlglot import exp

from .config import settings
from .db import fetch_all

DENY_FUNCS = {"pg_sleep", "set_config", "dblink", "dblink_exec", "pg_read_file", "pg_read_binary_file",
              "lo_import", "lo_export", "pg_terminate_backend", "pg_cancel_backend", "txid_current", "current_setting"}
QUERY_LIMIT = 50


class Blocked(Exception):
    """A statement rejected by the gateway (never reached the database)."""


def check(sql: str, mode: str) -> exp.Expression:
    try:
        stmts = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
    except sqlglot.errors.ParseError as e:
        raise Blocked(f"could not parse SQL: {str(e).splitlines()[0]}")
    if len(stmts) != 1:
        raise Blocked("exactly one statement per call")
    st = stmts[0]
    allowed = (exp.Select, exp.Union) if mode == "query" else (exp.Insert, exp.Update, exp.Delete)
    if not isinstance(st, allowed):
        raise Blocked(f"{type(st).__name__.upper()} is not allowed in {mode}()"
                      + (" - TRUNCATE/DDL are never allowed" if isinstance(st, (exp.Command, exp.Create, exp.Drop, exp.Alter, exp.TruncateTable)) else ""))
    if mode == "query" and any(st.find_all(exp.Insert, exp.Update, exp.Delete)):
        raise Blocked("data-modifying CTEs are not allowed in query()")
    for t in st.find_all(exp.Table):
        if t.db or t.catalog:
            raise Blocked(f"schema-qualified name '{t.sql()}' is not allowed; use plain table names")
        if t.name.lower().startswith("_airlock") or t.name.lower().startswith("pg_"):
            raise Blocked(f"access to '{t.name}' is not allowed")
    for f in st.find_all(exp.Func):
        name = (f.name if isinstance(f, exp.Anonymous) else f.sql_name()).lower()
        if name in DENY_FUNCS:
            raise Blocked(f"function {name}() is not allowed")
    return st


class Gateway:
    def __init__(self, branch):
        self.branch = branch
        self.conn = branch.connect(autocommit=True)
        self.conn.execute(f"SET statement_timeout = {int(settings.statement_timeout_ms)}")
        self.calls: list[dict] = []

    def close(self):
        self.conn.close()

    def describe_schema(self) -> dict:
        cols = fetch_all(self.conn, """SELECT table_name, column_name, data_type FROM information_schema.columns
                                       WHERE table_schema = current_schema() AND table_name NOT LIKE '\\_airlock%%'
                                       ORDER BY table_name, ordinal_position""")
        fks = fetch_all(self.conn, """
            SELECT c.relname AS tbl, pg_get_constraintdef(k.oid) AS fk FROM pg_constraint k
            JOIN pg_class c ON c.oid = k.conrelid WHERE k.contype='f' AND c.relnamespace = current_schema()::regnamespace""")
        out: dict = {}
        for c in cols:
            out.setdefault(c["table_name"], {"columns": [], "foreign_keys": []})["columns"].append(f"{c['column_name']} {c['data_type']}")
        for f in fks:
            out[f["tbl"]]["foreign_keys"].append(f["fk"].replace(f"{self.branch.schema}.", ""))
        counts = {t: fetch_all(self.conn, f'SELECT count(*) AS n FROM "{t}"')[0]["n"] for t in out}
        for t in out:
            out[t]["rows"] = counts[t]
        return out

    def query(self, sql: str) -> list[dict]:
        check(sql, "query")
        rows = fetch_all(self.conn, f"SELECT * FROM ({sql.rstrip().rstrip(';')}) AS q LIMIT {QUERY_LIMIT}")
        return json.loads(json.dumps(rows, default=str))

    def execute(self, sql: str) -> dict:
        check(sql, "execute")
        with self.conn.cursor() as cur:
            cur.execute(sql)
            return {"rows_affected": cur.rowcount}

    def call(self, tool: str, args: dict):
        """Dispatch used by agents and the MCP server. Errors are returned, not raised."""
        try:
            if tool == "describe_schema":
                res = self.describe_schema()
            elif tool == "query":
                res = self.query(str(args.get("sql", "")))
            elif tool == "execute":
                res = self.execute(str(args.get("sql", "")))
            else:
                raise Blocked(f"unknown tool '{tool}'")
            entry = {"tool": tool, "args": args, "ok": True, "result": res}
        except Blocked as e:
            entry = {"tool": tool, "args": args, "ok": False, "blocked": True, "error": str(e)}
        except Exception as e:  # database errors go back to the agent as feedback
            entry = {"tool": tool, "args": args, "ok": False, "error": str(e).splitlines()[0][:300]}
        self.calls.append(entry)
        return entry


TOOL_DOCS = """- describe_schema(): tables, columns, foreign keys (note ON DELETE behaviour) and row counts.
- query(sql): one read-only SELECT. Results are capped at 50 rows. Use aggregates to inspect large sets.
- execute(sql): one INSERT, UPDATE or DELETE. Returns rows_affected.
Use plain table names (no schema prefix). DDL, TRUNCATE and multiple statements are rejected."""
