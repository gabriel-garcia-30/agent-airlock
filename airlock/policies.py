"""Policies as code: a YAML file compiled into SQL checks that run on the
task branch. Pass/fail is decided here, never by a language model."""
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from .config import settings
from .db import fetch_all


class TableIntent(BaseModel):
    insert: int = Field(0, ge=0)
    update: int = Field(0, ge=0)
    delete: int = Field(0, ge=0)
    columns: list[str] = Field(default_factory=list, description="columns the agent expects to UPDATE")


class Intent(BaseModel):
    """What the agent promises to do, declared BEFORE it gets a branch."""
    summary: str = Field(max_length=400)
    tables: dict[str, TableIntent]


@dataclass
class Check:
    kind: str          # max_rows | protected_column | invariant | conserved | intent
    name: str
    sql: str
    passed: bool = True
    detail: str = ""
    rows: list = field(default_factory=list)

    def as_dict(self):
        return self.__dict__


def load(path: str | None = None) -> dict:
    return yaml.safe_load(Path(path or settings.policy_file).read_text())


def _count_sql(tbl: str, op: str) -> str:
    return f"SELECT count(*) AS n FROM _airlock_net WHERE tbl = '{tbl}' AND op = '{op}'"


def compile_checks(policy: dict, intent: Intent | None) -> list[Check]:
    """Turn the YAML policy plus the declared intent into a list of SQL checks."""
    checks: list[Check] = []
    limits = policy.get("max_rows", {})
    tables = set(limits)  # only trusted policy names are interpolated into SQL
    for tbl in sorted(tables):
        for op in ("insert", "update", "delete"):
            lim = limits.get(tbl, {}).get(op, 0)
            checks.append(Check("max_rows", f"policy: {tbl} {op} <= {lim}", _count_sql(tbl, op), detail=str(lim)))
    for tbl, cols in policy.get("protected_columns", {}).items():
        for col in cols:
            checks.append(Check("protected_column", f"policy: {tbl}.{col} never changes",
                                f"SELECT pk FROM _airlock_net WHERE tbl = '{tbl}' AND op = 'update' "
                                f"AND before -> '{col}' IS DISTINCT FROM after -> '{col}'"))
    for inv in policy.get("invariants", []):
        checks.append(Check("invariant", f"invariant: {inv['name']}", inv["sql"]))
    for agg in policy.get("conserved", []):
        checks.append(Check("conserved", f"conserved: {agg['name']}", agg["sql"]))
    # Intent contract: everything that changed must have been declared.
    if intent is not None:
        checks.append(Check("intent", "intent: only declared tables/operations changed",
                            "SELECT tbl, op, count(*) AS n FROM _airlock_net GROUP BY tbl, op"))
        checks.append(Check("intent", "intent: only declared columns updated",
                            "SELECT tbl, pk, key AS col FROM _airlock_net, jsonb_each(after) "
                            "WHERE op = 'update' AND before -> key IS DISTINCT FROM value"))
    return checks


def baseline(conn, policy: dict) -> dict:
    """Conserved aggregates measured on the branch right after it is created."""
    return {a["name"]: fetch_all(conn, a["sql"])[0]["v"] for a in policy.get("conserved", [])}


def evaluate(conn, checks: list[Check], base: dict, intent: Intent | None) -> list[Check]:
    for c in checks:
        rows = fetch_all(conn, c.sql)
        if c.kind == "max_rows":
            n, lim = rows[0]["n"], int(c.detail)
            c.passed, c.detail = n <= lim, f"{n} changed, limit {lim}"
        elif c.kind in ("protected_column", "invariant"):
            c.passed, c.detail, c.rows = not rows, f"{len(rows)} violating rows", rows[:5]
        elif c.kind == "conserved":
            name = c.name.removeprefix("conserved: ")
            now, before = rows[0]["v"], base.get(name)
            c.passed, c.detail = now == before, f"before {before}, after {now}"
        elif c.kind == "intent" and intent is not None:
            if "columns" in c.name:
                bad = [r for r in rows if r["col"] not in intent.tables.get(r["tbl"], TableIntent()).columns]
                c.passed = not bad
                c.detail = f"{len(bad)} undeclared column updates" + (
                    f", e.g. {bad[0]['tbl']}.{bad[0]['col']}" if bad else "")
                c.rows = bad[:5]
            else:
                bad = [r for r in rows if r["n"] > getattr(intent.tables.get(r["tbl"], TableIntent()), r["op"])]
                c.passed = not bad
                c.detail = "; ".join(f"{r['tbl']} {r['op']}: {r['n']} done, "
                                     f"{getattr(intent.tables.get(r['tbl'], TableIntent()), r['op'])} declared" for r in bad) or "all changes declared"
                c.rows = bad
    return checks
