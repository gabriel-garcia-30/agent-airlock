"""End-to-end task flow with the scripted agent (no LLM needed)."""
from airlock import orchestrator as o
from airlock.db import connect
from airlock.llm import GeminiClient


class NoLLM(GeminiClient):
    def __init__(self):
        super().__init__(api_key="")
        self._client = None


def _task(tid):
    with connect() as c:
        return c.execute("SELECT state, data FROM airlock.tasks WHERE id = %s", (tid,)).fetchone()


def test_naive_agent_is_blocked_then_corrected_and_merged():
    tid = o.create_task("Merge duplicate customer accounts.", "scripted-naive")
    o.run_task(tid, NoLLM())
    t = _task(tid)
    assert t["state"] == "AWAITING_APPROVAL" and t["data"]["attempt"] == 1
    assert o.approve(tid)["merged"]
    with connect() as c:
        dups = c.execute("SELECT count(*) AS n FROM (SELECT lower(trim(email)) FROM shop.customers GROUP BY 1 HAVING count(*) > 1) d").fetchone()["n"]
        orders = c.execute("SELECT count(*) AS n FROM shop.orders").fetchone()["n"]
    assert dups == 0 and orders == 562


def test_conflict_refuses_merge():
    tid = o.create_task("Merge duplicate customer accounts.", "scripted-careful")
    o.run_task(tid, NoLLM())
    o.simulate_prod_drift(tid)
    res = o.approve(tid)
    assert not res["merged"] and _task(tid)["state"] == "CONFLICT"


def test_audit_log_is_append_only():
    o.audit(None, "test", "x")
    with connect() as c:
        try:
            c.execute("DELETE FROM airlock.audit")
            raise AssertionError("delete should fail")
        except Exception as e:
            assert "append-only" in str(e)


class DownLLM(GeminiClient):
    """Pretends to have a key, then fails every call like an overloaded API."""
    def __init__(self):
        super().__init__(api_key="")
        self._client = object()

    def call_json(self, *a, **k):
        from airlock.llm import LLMUnavailable
        raise LLMUnavailable("503 UNAVAILABLE (simulated)")


def test_llm_outage_falls_back_to_scripted_agent():
    tid = o.create_task("Merge duplicate customer accounts.", "gemini")
    o.run_task(tid, DownLLM())
    assert _task(tid)["state"] == "AWAITING_APPROVAL"
    with connect() as c:
        steps = [r["step"] for r in c.execute("SELECT step FROM airlock.events WHERE task_id = %s", (tid,)).fetchall()]
    assert "llm_fallback" in steps
