"""MCP server: lets ANY MCP-capable agent (Claude Desktop, IDE agents, custom
agents) route its database work through Airlock.

Flow for the external agent:
  1. airlock_begin(request, intent)  -> task id + schema (a branch is created)
  2. airlock_query / airlock_execute -> work on the branch through the gateway
  3. airlock_submit(task_id)         -> deterministic checks; on pass the task
                                        waits for a human to approve the merge
                                        in the Airlock UI. The agent can never merge.

Run:  python -m airlock.mcp_server            (stdio)
      python -m airlock.mcp_server --http     (streamable HTTP on :8765)
"""
import sys

from mcp.server.mcpserver import MCPServer

from . import capture, policies
from . import orchestrator as orch
from .gateway import Gateway

server = MCPServer("agent-airlock", instructions=(
    "Use Airlock for any write to the production database. Declare your intent first; changes beyond it are rejected. "
    "You work on an isolated branch; a human approves the merge."))
_gateways: dict[int, Gateway] = {}


@server.tool()
def airlock_begin(request: str, intent: dict) -> dict:
    """Start a task. `intent` = {"summary": str, "tables": {table: {"insert": n, "update": n, "delete": n, "columns": [..]}}}."""
    parsed = policies.Intent.model_validate(intent)
    tid = orch.create_task(request, "mcp")
    orch.transition(tid, "BRANCHING")
    branch = orch.pool.create(f"mcp{tid}")
    orch._branches[tid] = branch
    with branch.connect() as c:
        branch.baseline = policies.baseline(c, policies.load())
    orch.emit(tid, "branch_created", {"branch": branch.id, "provider": branch.provider, "attempt": 0})
    orch.transition(tid, "DECLARING", {"intent": parsed.model_dump()})
    orch.emit(tid, "intent", {"agent": "mcp", **parsed.model_dump()})
    orch.audit(tid, "agent:mcp", "intent_declared", parsed.model_dump())
    orch.transition(tid, "RUNNING")
    gw = _gateways[tid] = Gateway(branch)
    return {"task_id": tid, "branch": branch.id, "schema": gw.describe_schema()}


def _call(task_id: int, tool: str, sql: str | None = None) -> dict:
    gw = _gateways.get(task_id)
    if not gw:
        return {"ok": False, "error": f"task {task_id} is not running"}
    res = gw.call(tool, {"sql": sql} if sql else {})
    orch.emit(task_id, "tool_call", {"thought": "external MCP agent", **{k: v for k, v in res.items() if k != "result"}})
    return res


@server.tool()
def airlock_query(task_id: int, sql: str) -> dict:
    """Run one read-only SELECT on the task branch (max 50 rows)."""
    return _call(task_id, "query", sql)


@server.tool()
def airlock_execute(task_id: int, sql: str) -> dict:
    """Run one INSERT, UPDATE or DELETE on the task branch."""
    return _call(task_id, "execute", sql)


@server.tool()
def airlock_submit(task_id: int) -> dict:
    """Finish the task: Airlock verifies the change set. On pass, a human must approve the merge in the Airlock UI."""
    gw = _gateways.pop(task_id, None)
    if gw:
        gw.close()
    branch = orch._branches[task_id]
    with orch.tx() as conn:
        task = orch.fetch_one(conn, "SELECT * FROM airlock.tasks WHERE id=%s", (task_id,))
    intent = policies.Intent.model_validate(task["data"]["intent"])
    orch.transition(task_id, "VERIFYING")
    with branch.connect() as c:
        changes = capture.net_changes(c, branch.schema)
        diff = capture.summarize(changes)
        checks = [x.as_dict() for x in policies.evaluate(c, policies.compile_checks(policies.load(), intent), branch.baseline, intent)]
    failed = [x for x in checks if not x["passed"]]
    orch.emit(task_id, "verified", {"diff": diff, "checks": checks, "passed": not failed, "changes": len(changes)})
    payload = {"diff": diff, "checks": checks, "changes": changes, "branch": branch.id, "provider": branch.provider}
    if failed:
        orch.transition(task_id, "BLOCKED", payload)
        orch.audit(task_id, "airlock", "blocked", {"failed": [x["name"] for x in failed]})
        orch._cleanup(task_id)
        return {"passed": False, "failed_checks": [{"name": x["name"], "detail": x["detail"]} for x in failed],
                "next": "Start a new task with airlock_begin and stay within policy and your declared intent."}
    orch.transition(task_id, "AWAITING_APPROVAL", payload)
    orch.audit(task_id, "airlock", "verified", {"changes": len(changes)})
    return {"passed": True, "changes": {t: {k: d[k] for k in ("insert", "update", "delete")} for t, d in diff.items()},
            "next": "Waiting for a human to approve the merge in the Airlock UI."}


if __name__ == "__main__":
    orch.init_meta()
    if "--http" in sys.argv:
        server.run(transport="streamable-http")
    else:
        server.run()
