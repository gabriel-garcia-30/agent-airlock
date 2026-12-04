"""FastAPI service: REST + server-sent events for the live UI."""
import asyncio
import json
import logging
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import orchestrator as orch
from . import seed
from .config import settings
from .db import connect, fetch_all, fetch_one
from .llm import GeminiClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
app = FastAPI(title="Agent Airlock")
STATIC = Path(__file__).with_name("static")
ACTIVE = {"QUEUED", "BRANCHING", "DECLARING", "RUNNING", "VERIFYING", "RETRYING", "MERGING"}


@app.on_event("startup")
def startup() -> None:
    orch.init_meta()
    with connect() as conn:
        if not fetch_one(conn, "SELECT 1 AS ok FROM information_schema.schemata WHERE schema_name=%s", (settings.data_schema,)):
            seed.build()

    def reaper():
        while True:
            time.sleep(60)
            try:
                orch.pool.reap()
            except Exception:
                logging.getLogger("airlock.reaper").exception("reap failed")
    threading.Thread(target=reaper, daemon=True).start()


class TaskIn(BaseModel):
    request: str = Field(min_length=5, max_length=500)
    agent: str = Field("gemini", pattern="^(gemini|scripted-naive|scripted-careful)$")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/status")
def status():
    s = settings.data_schema
    with connect() as conn:
        prod = fetch_one(conn, f"""SELECT (SELECT count(*) FROM {s}.customers) customers, (SELECT count(*) FROM {s}.orders) orders,
               (SELECT coalesce(sum(total_cents),0) FROM {s}.orders) revenue_cents,
               (SELECT count(*) FROM (SELECT lower(trim(email)) FROM {s}.customers GROUP BY 1 HAVING count(*)>1) d) duplicate_groups""")
        tasks = fetch_all(conn, "SELECT id, created_at, request, agent, state FROM airlock.tasks ORDER BY id DESC LIMIT 10")
    return {"prod": prod, "tasks": tasks, "llm": GeminiClient().available, "model": settings.gemini_model,
            "branching": "neon-branch" if orch.pool.neon else "schema-clone",
            "max_concurrent": settings.max_concurrent_tasks}


@app.post("/api/tasks")
def create_task(body: TaskIn):
    with connect() as conn:
        active = fetch_one(conn, "SELECT count(*) n FROM airlock.tasks WHERE state = ANY(%s)", (list(ACTIVE),))["n"]
    if active >= settings.max_concurrent_tasks:
        raise HTTPException(429, "Airlock is busy with other tasks; try again in a minute.")
    tid = orch.create_task(body.request, body.agent)
    orch.start(tid)
    return {"id": tid}


@app.get("/api/tasks/{tid}")
def get_task(tid: int):
    with connect() as conn:
        t = fetch_one(conn, "SELECT * FROM airlock.tasks WHERE id=%s", (tid,))
    if not t:
        raise HTTPException(404)
    t["data"].pop("changes", None)  # can be large; the diff carries samples
    return t


@app.get("/api/tasks/{tid}/events")
async def events(tid: int, request: Request, after: int = 0):
    async def gen():
        last = after
        while True:
            if await request.is_disconnected():
                return
            with connect() as conn:
                rows = fetch_all(conn, "SELECT id, at, step, payload FROM airlock.events WHERE task_id=%s AND id>%s ORDER BY id", (tid, last))
            for r in rows:
                last = r["id"]
                yield f"id: {r['id']}\ndata: {json.dumps(r, default=str)}\n\n"
            await asyncio.sleep(0.5)
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _guard(fn, *a):
    try:
        return fn(*a)
    except (orch.IllegalTransition, ValueError) as e:
        raise HTTPException(409, str(e))


@app.post("/api/tasks/{tid}/approve")
def approve(tid: int):
    return _guard(orch.approve, tid)


@app.post("/api/tasks/{tid}/discard")
def discard(tid: int):
    _guard(orch.discard, tid)
    return {"ok": True}


@app.post("/api/tasks/{tid}/drift")
def drift(tid: int):
    return _guard(orch.simulate_prod_drift, tid)


@app.post("/api/reset")
def reset():
    with connect() as conn:
        active = fetch_one(conn, "SELECT count(*) n FROM airlock.tasks WHERE state = ANY(%s)", (list(ACTIVE) + ["AWAITING_APPROVAL"],))["n"]
    if active:
        raise HTTPException(409, "Finish or discard open tasks before resetting.")
    seed.build()
    with connect(autocommit=True) as conn:  # drop orphaned clone branches
        for r in fetch_all(conn, "SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE 'br\\_%%'"):
            conn.execute(f'DROP SCHEMA IF EXISTS "{r["schema_name"]}" CASCADE')
    orch.audit(None, "operator", "demo_reset")
    return {"ok": True}


@app.get("/api/audit")
def audit_log():
    with connect() as conn:
        return fetch_all(conn, "SELECT id, at, task_id, actor, action, detail FROM airlock.audit ORDER BY id DESC LIMIT 40")


@app.get("/api/policy", response_class=PlainTextResponse)
def policy():
    return Path(settings.policy_file).read_text()
