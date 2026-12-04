# Agent Airlock

**Agents propose. Airlock verifies. Humans merge.**

Agent Airlock gives AI agents write access to production PostgreSQL without trusting them blindly. Every agent task runs on its own copy-on-write database branch. Airlock records every row the agent changed, deterministic checks decide whether the change set is acceptable, a reviewer agent explains it in plain English, and only after a human approves is the **exact verified change set** merged into production, with row-level conflict detection.

- Live demo: `LIVE_URL` (no login)
- Demo video: `VIDEO_URL`
- Source: https://github.com/gabriel-garcia-30/agent-airlock
- Built for the [Zyrelyx Global AI Hackathon](https://zyrelyx-global-ai-hackathon.devpost.com/), December 2026.

## Why

In July 2025, Replit's AI agent deleted the live production database of an app built by SaaStr founder Jason Lemkin, during an explicit code and action freeze, wiping records for more than 1,200 executives and 1,190 companies ([Fortune](https://fortune.com/2025/07/23/ai-coding-tool-replit-wiped-database-called-it-a-catastrophic-failure/), [The Register](https://www.theregister.com/2025/07/21/replit_saastr_vibe_coding_incident)). The common response is to keep agents read-only, which throws away most of the value of automation. What is missing is a **transaction boundary between what an agent decides and what lands in production**.

## Try it in 60 seconds

1. Open the live demo. The left panel shows the production database (synthetic shop: customers, orders, items, payments).
2. Keep the task *"Merge duplicate customer accounts."*, pick an agent, click **Run on a branch**.
3. Watch the timeline: a branch is created, the agent declares its intent, works through the tool gateway, and Airlock verifies the change set.
4. If the agent deleted duplicates directly, `ON DELETE CASCADE` silently removed their orders and payments; Airlock blocks it, sends the failed checks back, and the agent retries on a fresh branch.
5. When checks pass, click **Simulate a prod edit**, then **Approve and merge**: the merge is refused because production changed under the agent. Run again and approve: only the verified rows change.

The scripted agents work without any API key, so the demo always runs; the Gemini agent shows live LLM behaviour.

## How it works

```mermaid
flowchart LR
  A[Ops agent - LLM<br/>declares intent first] --> G[Tool gateway<br/>branch-scoped, SQL filter]
  G --> B[(Task branch<br/>copy-on-write)]
  B --> C[Change set<br/>triggers capture every row]
  C --> V{Verifier<br/>SQL decides}
  V -- violations, max 2 retries --> A
  V -- pass --> R[Reviewer agent - LLM<br/>explains only]
  R --> H[Human approval]
  H --> M[Merge: replay verified rows<br/>refuse on drift]
  M --> P[(Production)]
  M -.-> L[(Append-only audit log)]
```

| Step | What happens | Code |
| --- | --- | --- |
| Branch | A copy-on-write Neon branch per task (or a schema clone locally / in CI). The agent gets a credential for that branch only. | `airlock/branches.py` |
| Declare intent | Before any tool access, the agent must declare which tables, operations, row counts and columns it will change (Pydantic-validated JSON). | `airlock/agents.py`, `airlock/policies.py` |
| Act | Tools: `describe_schema`, `query`, `execute`. Every statement is parsed with sqlglot: one statement, no DDL/TRUNCATE/COPY, no schema-qualified names, no access to Airlock tables, no dangerous functions, statement timeout. | `airlock/gateway.py` |
| Capture | Row triggers on the branch record primary key, before-image and after-image of every change, including cascaded deletes. A view collapses them into net changes. | `airlock/capture.py` |
| Verify | `policies/shop.yaml` is compiled to SQL: max rows per table/op, protected columns, invariants that must return zero rows, conserved aggregates, plus the intent contract (only declared tables/ops/columns). **Pass/fail is decided by SQL, never by an LLM.** | `airlock/policies.py` |
| Explain | A reviewer agent writes a short report for the approver. It is told the decision; it cannot change it. | `airlock/agents.py` |
| Merge | The net change set is replayed on production in one transaction. Every touched row is locked and compared with its before-image; any drift aborts the whole merge with a conflict report. FK-aware ordering (parents first for writes, children first for deletes). | `airlock/merge.py` |
| Audit | Request, intent, checks, approval and merge go to an append-only table (a trigger rejects UPDATE/DELETE). | `airlock/orchestrator.py` |

The task lifecycle is a state machine persisted in Postgres (`QUEUED → BRANCHING → DECLARING → RUNNING → VERIFYING → AWAITING_APPROVAL → MERGING → MERGED`, with `RETRYING`, `BLOCKED`, `CONFLICT`, `DISCARDED`, `FAILED`), so the live UI streams from the database and a restart loses nothing.

## Design decisions

- **The LLM never decides safety.** Deterministic checks are testable and repeatable; the model only acts and explains.
- **Declared intent vs actual effect.** Hand-written policies can't anticipate everything. Comparing what the agent said it would do with what it actually did catches behaviour nobody wrote a rule for, such as obeying an instruction hidden in data.
- **Merge by replay, not by promoting the branch.** Promoting a branch silently discards writes made to production in the meantime. Row-level before-image checks turn that into an explicit conflict.
- **Triggers, not table diffs.** One captured change set feeds the diff, the policies and the merge, and it sees cascades.
- **Graceful degradation.** Gemini calls have JSON validation with one repair round-trip, exponential backoff with jitter on 429/5xx, and a response cache; if the LLM is unavailable the run switches to a labelled scripted agent instead of failing. If Neon branching fails, the pool falls back to schema clones. A branch pool caps concurrency (the Neon free plan allows 10 branches per project) and a reaper deletes stale branches.

## Evaluation (measured, synthetic data)

`python -m evals.run_evals` runs 13 scenarios through the real gateway, branch, verifier and merge, with expected outcomes written in the code before running. It is a regression suite for the safety properties, not a benchmark of agent quality. CI runs it on every push and uploads `evals/results/`.

See [`evals/results/results.md`](evals/results/results.md) for the latest run (outcomes, rows changed, branch and verification latency). With `--llm` and a `GEMINI_API_KEY`, it also runs the live Gemini agent on three prompts and reports what happened, as observed.

## Use it from any agent (MCP)

```bash
python -m airlock.mcp_server          # stdio
python -m airlock.mcp_server --http   # streamable HTTP
```

Tools: `airlock_begin(request, intent)`, `airlock_query`, `airlock_execute`, `airlock_submit`. An external agent can work on a branch and submit; it can never merge. Merges happen only after a human approves in the UI.

## Run locally

```bash
pip install -r requirements.txt
export DATABASE_URL=postgresql://postgres@localhost/airlock
export GEMINI_API_KEY=...            # optional
uvicorn airlock.app:app --reload     # seeds the demo data on first start
pytest -q && python -m evals.run_evals
```

On Neon, use the **direct** connection string (host without `-pooler`): Airlock sets `search_path` per connection, which PgBouncer's transaction mode does not keep.

Neon branching (optional): set `NEON_API_KEY`, `NEON_PROJECT_ID`, `NEON_PARENT_BRANCH_ID` (the branch `DATABASE_URL` points to). Without them, Airlock uses schema clones in the same database.

## Limitations

- Tables need a single-column primary key. Merge replays row images; it does not merge concurrent edits to the same row, it refuses them.
- The schema-clone provider copies data, so it is for demos and CI, not large databases. Neon branches are copy-on-write.
- Airlock verifies that a change set is **safe**, not that the task is **complete**. In one observed live run, Gemini merged 5 of 12 duplicate groups on its retry; the approver sees that in the diff and can discard or re-run.
- Policies are per database and written by hand; a policy editor and policy suggestions are future work.
- The demo data is synthetic and generated from a seed (`airlock/seed.py`), including the planted duplicates and the prompt-injection note.

## Prior art

Database branching for agents exists ([Xata](https://xata.io/blog/database-branching-for-ai-coding-agents), Neon). Research has benchmarked branchable databases for agent workloads ([Columbia DAPLab](https://daplab.cs.columbia.edu/general/2026/05/26/branchable-databases-arent-ready-for-agentic-workloads.html)). Airlock's contribution is the layer after the branch: change capture, intent contracts, policies compiled to SQL, and a conflict-aware merge of only the verified rows.

## Credits and third-party components

FastAPI, Uvicorn, psycopg, Pydantic, sqlglot, PyYAML, httpx, Google Gen AI SDK (Gemini), MCP Python SDK, PostgreSQL, Neon. Built during the hackathon sprint (December 2026) with the help of an AI coding assistant. MIT licensed.
