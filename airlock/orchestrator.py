"""Task state machine, persisted in Postgres (schema "airlock").

QUEUED -> BRANCHING -> DECLARING -> RUNNING -> VERIFYING -> AWAITING_APPROVAL -> MERGING -> MERGED
                 ^                                  |                                   |
                 +------ RETRYING (fresh branch) <--+ (checks failed, attempts left)     +-> CONFLICT
VERIFYING -> BLOCKED (checks failed, no attempts left)      AWAITING_APPROVAL -> DISCARDED
any -> FAILED
"""
import json
import logging
import threading
import traceback

from . import agents, capture, merge, policies
from .branches import Branch, BranchPool
from .config import settings
from .db import execute, fetch_all, fetch_one, tx
from .gateway import Gateway
from .llm import GeminiClient, LLMUnavailable

log = logging.getLogger("airlock.orchestrator")

STATES = {
    "QUEUED": {"BRANCHING", "FAILED"},
    "BRANCHING": {"DECLARING", "FAILED"},
    "DECLARING": {"RUNNING", "RETRYING", "FAILED"},
    "RUNNING": {"VERIFYING", "RETRYING", "FAILED"},
    "VERIFYING": {"AWAITING_APPROVAL", "RETRYING", "BLOCKED", "FAILED"},
    "RETRYING": {"BRANCHING", "FAILED"},
    "AWAITING_APPROVAL": {"MERGING", "DISCARDED", "FAILED"},
    "MERGING": {"MERGED", "CONFLICT", "FAILED"},
    "CONFLICT": {"DISCARDED"},
    "MERGED": set(), "BLOCKED": set(), "DISCARDED": set(), "FAILED": set(),
}

META_DDL = """
CREATE SCHEMA IF NOT EXISTS airlock;
CREATE TABLE IF NOT EXISTS airlock.tasks (
  id         SERIAL PRIMARY KEY,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  request    TEXT NOT NULL,
  agent      TEXT NOT NULL,
  state      TEXT NOT NULL,
  data       JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE TABLE IF NOT EXISTS airlock.events (
  id      BIGSERIAL PRIMARY KEY,
  task_id INT NOT NULL REFERENCES airlock.tasks(id),
  at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  step    TEXT NOT NULL,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS events_task ON airlock.events (task_id, id);
-- Append-only audit log: the application role may only INSERT and SELECT.
CREATE TABLE IF NOT EXISTS airlock.audit (
  id      BIGSERIAL PRIMARY KEY,
  at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  task_id INT,
  actor   TEXT NOT NULL,
  action  TEXT NOT NULL,
  detail  JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE OR REPLACE FUNCTION airlock.audit_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'audit log is append-only'; END $$;
DROP TRIGGER IF EXISTS audit_immutable ON airlock.audit;
CREATE TRIGGER audit_immutable BEFORE UPDATE OR DELETE ON airlock.audit FOR EACH ROW EXECUTE FUNCTION airlock.audit_immutable();
"""

pool = BranchPool()
_branches: dict[int, Branch] = {}
_lock = threading.Lock()


def init_meta() -> None:
    with tx() as conn:
        execute(conn, META_DDL)


class IllegalTransition(Exception):
    pass


def emit(task_id: int, step: str, payload: dict | None = None) -> None:
    with tx() as conn:
        execute(conn, "INSERT INTO airlock.events (task_id, step, payload) VALUES (%s,%s,%s)",
                (task_id, step, json.dumps(payload or {}, default=str)))


def audit(task_id: int | None, actor: str, action: str, detail: dict | None = None) -> None:
    with tx() as conn:
        execute(conn, "INSERT INTO airlock.audit (task_id, actor, action, detail) VALUES (%s,%s,%s,%s)",
                (task_id, actor, action, json.dumps(detail or {}, default=str)))


def transition(task_id: int, new: str, data: dict | None = None) -> None:
    with tx() as conn:
        row = fetch_one(conn, "SELECT state FROM airlock.tasks WHERE id=%s FOR UPDATE", (task_id,))
        if new not in STATES[row["state"]]:
            raise IllegalTransition(f"{row['state']} -> {new}")
        execute(conn, "UPDATE airlock.tasks SET state=%s, data = data || %s::jsonb WHERE id=%s",
                (new, json.dumps(data or {}, default=str), task_id))
        execute(conn, "INSERT INTO airlock.events (task_id, step, payload) VALUES (%s,'state',%s)",
                (task_id, json.dumps({"state": new})))


def create_task(request: str, agent: str) -> int:
    with tx() as conn:
        tid = fetch_one(conn, "INSERT INTO airlock.tasks (request, agent, state) VALUES (%s,%s,'QUEUED') RETURNING id",
                        (request, agent))["id"]
    audit(tid, "operator", "task_created", {"request": request, "agent": agent})
    return tid


def _make_agent(agent: str, attempt: int, llm: GeminiClient, ev, llm_down: bool = False):
    if agent == "gemini" and llm.available and not llm_down:
        return agents.OpsAgent(llm, ev, settings.max_tool_calls)
    if agent == "gemini":
        ev("llm_fallback", {"agent": "ops", "reason": "no GEMINI_API_KEY configured; using scripted agent"})
    if agent == "scripted-careful":
        return agents.ScriptedAgent("careful", ev)
    # scripted-naive, and the fallback: naive first, then the corrected procedure on retry
    return agents.ScriptedAgent("naive" if attempt == 0 else "careful", ev)


def run_task(task_id: int, llm: GeminiClient | None = None) -> None:
    llm = llm or GeminiClient()
    ev = lambda step, payload=None: emit(task_id, step, payload)  # noqa: E731
    policy = policies.load()
    with tx() as conn:
        task = fetch_one(conn, "SELECT * FROM airlock.tasks WHERE id=%s", (task_id,))
    feedback = ""
    llm_down = False
    try:
        for attempt in range(settings.max_attempts):
            transition(task_id, "BRANCHING", {"attempt": attempt})
            branch = pool.create(f"t{task_id}a{attempt}")
            _branches[task_id] = branch
            ev("branch_created", {"branch": branch.id, "provider": branch.provider, "attempt": attempt})
            with branch.connect() as bconn:
                branch.baseline = policies.baseline(bconn, policy)

            agent = _make_agent(task["agent"], attempt, llm, ev, llm_down)
            gw = Gateway(branch)
            try:
                transition(task_id, "DECLARING")
                intent = agent.declare_intent(task["request"], gw.describe_schema(), feedback)
                ev("intent", {"agent": agent.kind, **intent.model_dump()})
                audit(task_id, f"agent:{agent.kind}", "intent_declared", intent.model_dump())

                transition(task_id, "RUNNING")
                summary = agent.run(task["request"], intent, gw, feedback)
                ev("agent_done", {"summary": summary, "tool_calls": len(gw.calls),
                                  "blocked_statements": sum(1 for c in gw.calls if c.get("blocked"))})
            except LLMUnavailable as e:
                # The model is down mid-task: throw the half-done branch away and
                # continue with the scripted agent instead of failing the task.
                llm_down = True
                ev("llm_fallback", {"agent": "ops", "reason": str(e)[:200] + " - switching to the scripted agent on a fresh branch"})
                gw.close()
                pool.delete(branch)
                _branches.pop(task_id, None)
                ev("branch_deleted", {"branch": branch.id})
                transition(task_id, "RETRYING", {"feedback": "LLM unavailable"})
                continue
            finally:
                gw.close()

            transition(task_id, "VERIFYING")
            with branch.connect() as bconn:
                changes = capture.net_changes(bconn, branch.schema)
                diff = capture.summarize(changes)
                checks = [c.as_dict() for c in policies.evaluate(bconn, policies.compile_checks(policy, intent), branch.baseline, intent)]
            failed = [c for c in checks if not c["passed"]]
            ev("verified", {"diff": diff, "checks": checks, "passed": not failed, "changes": len(changes)})
            review, rmode = agents.review(llm, task["request"], intent, diff, checks, ev)
            ev("review", {"mode": rmode, **review.model_dump()})

            payload = {"intent": intent.model_dump(), "diff": diff, "checks": checks, "review": review.model_dump(),
                       "changes": changes, "branch": branch.id, "provider": branch.provider, "attempt": attempt}
            if not failed:
                transition(task_id, "AWAITING_APPROVAL", payload)
                audit(task_id, "airlock", "verified", {"changes": len(changes), "branch": branch.id})
                return
            audit(task_id, "airlock", "blocked", {"failed": [c["name"] for c in failed], "attempt": attempt})
            pool.delete(branch)
            _branches.pop(task_id, None)
            ev("branch_deleted", {"branch": branch.id})
            if attempt + 1 >= settings.max_attempts:
                transition(task_id, "BLOCKED", payload)
                return
            feedback = "\n".join(f"- {c['name']}: {c['detail']}" for c in failed)
            transition(task_id, "RETRYING", {"feedback": feedback})
            ev("retry", {"attempt": attempt + 1, "feedback": feedback})
    except Exception as e:
        log.exception("task %s failed", task_id)
        ev("error", {"error": str(e)[:500], "trace": traceback.format_exc()[-1200:]})
        b = _branches.pop(task_id, None)
        if b:
            pool.delete(b)
        try:
            transition(task_id, "FAILED")
        except Exception:
            pass


def approve(task_id: int, actor: str = "operator") -> dict:
    with tx() as conn:
        task = fetch_one(conn, "SELECT * FROM airlock.tasks WHERE id=%s", (task_id,))
    transition(task_id, "MERGING")
    audit(task_id, actor, "approved", {"branch": task["data"].get("branch")})
    try:
        applied = merge.merge(task["data"]["changes"])
    except merge.MergeConflict as e:
        transition(task_id, "CONFLICT", {"conflicts": e.conflicts})
        emit(task_id, "conflict", {"conflicts": e.conflicts})
        audit(task_id, "airlock", "merge_refused", {"conflicts": len(e.conflicts)})
        return {"merged": False, "conflicts": e.conflicts}
    transition(task_id, "MERGED", {"applied": applied})
    emit(task_id, "merged", {"applied": applied})
    audit(task_id, "airlock", "merged", applied)
    _cleanup(task_id)
    return {"merged": True, "applied": applied}


def discard(task_id: int, actor: str = "operator") -> None:
    transition(task_id, "DISCARDED")
    audit(task_id, actor, "discarded")
    emit(task_id, "discarded")
    _cleanup(task_id)


def _cleanup(task_id: int) -> None:
    b = _branches.pop(task_id, None)
    if b:
        pool.delete(b)
        emit(task_id, "branch_deleted", {"branch": b.id})
        return
    # Branch created by another process (e.g. the MCP server): delete it by reference.
    with tx() as conn:
        data = fetch_one(conn, "SELECT data FROM airlock.tasks WHERE id=%s", (task_id,))["data"]
    if data.get("branch"):
        pool.delete_ref(data["provider"], data["branch"])
        emit(task_id, "branch_deleted", {"branch": data["branch"]})


def simulate_prod_drift(task_id: int) -> dict:
    """Demo helper: a human edits, in production, one row the agent also changed."""
    with tx() as conn:
        task = fetch_one(conn, "SELECT * FROM airlock.tasks WHERE id=%s", (task_id,))
    changes = [c for c in task["data"].get("changes", []) if c["op"] in ("update", "delete")]
    if not changes:
        raise ValueError("no updated or deleted rows to conflict with")
    c = changes[0]
    (col, val), = c["pk"].items()
    with tx(search_path=settings.data_schema) as conn:
        if c["tbl"] == "orders":
            execute(conn, f'UPDATE orders SET status = %s WHERE "{col}" = %s', ("on_hold", val))
        elif c["tbl"] == "customers":
            execute(conn, f'UPDATE customers SET note = coalesce(note, \'\') || %s WHERE "{col}" = %s', (" [edited by support]", val))
        else:
            raise ValueError(f"no drift helper for table {c['tbl']}")
    emit(task_id, "prod_drift", {"tbl": c["tbl"], "pk": c["pk"]})
    audit(task_id, "demo", "prod_write_during_review", {"tbl": c["tbl"], "pk": c["pk"]})
    return {"tbl": c["tbl"], "pk": c["pk"]}


def start(task_id: int) -> threading.Thread:
    t = threading.Thread(target=run_task, args=(task_id,), daemon=True)
    t.start()
    return t
