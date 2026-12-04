# Devpost submission text (copy into the form)

## Project name
Agent Airlock

## Tagline (max ~200 chars)
Safe write access to production databases for AI agents: every task runs on its own branch, SQL checks verify every changed row, and only verified changes merge after human approval.

## Inspiration
In July 2025, Replit's AI agent deleted the live production database of an app built by SaaStr founder Jason Lemkin during an explicit code freeze, wiping records for more than 1,200 executives and 1,190 companies (Fortune, The Register). Teams react by keeping agents read-only, which throws away most of the value of automation. We wanted the missing piece: a transaction boundary between what an agent decides and what lands in production.

## What it does
Agent Airlock sits between an AI agent and a PostgreSQL database.
1. The agent must declare its intent first: which tables, operations, row counts and columns it will change.
2. Airlock creates a copy-on-write database branch for the task and gives the agent a credential for that branch only.
3. Every SQL statement passes a gateway (one statement, no DDL, no TRUNCATE, no escaping the branch).
4. Row triggers capture every change, including rows silently deleted by ON DELETE CASCADE.
5. A YAML policy is compiled to SQL checks: row limits, protected columns, invariants, conserved totals, and the intent contract. SQL decides pass or fail, never the LLM.
6. A reviewer agent explains the change set in plain English for the human approver.
7. Failed checks go back to the agent, which retries on a fresh branch.
8. After approval, Airlock replays only the verified rows on production in one transaction, and refuses with a conflict report if production changed in the meantime.
9. Everything lands in an append-only audit log. Any MCP-capable agent can use Airlock through its MCP server.

## How we built it
Python, FastAPI and server-sent events for the live UI; PostgreSQL with Neon copy-on-write branches (and a schema-clone provider for local runs and CI); psycopg; sqlglot for statement parsing; Pydantic for structured outputs; Gemini through the Google Gen AI SDK for the ops agent and the reviewer; the MCP Python SDK; GitHub Actions running 31 tests and a 13-scenario evaluation suite.

## Challenges we ran into
- A branch diff is not enough: cascaded deletes, multiple writes to the same row and concurrent production edits all needed a single net change set with before-images.
- "Merge" on a branching database usually means promoting the branch, which silently discards writes made to production in the meantime. We replay verified rows with row-level optimistic concurrency instead.
- Keeping the LLM out of the safety decision while still making the result understandable, which led to the split between SQL checks and the reviewer agent.
- Free-tier limits: Gemini rate limits (backoff, cache, scripted fallback) and Neon's 10-branch cap (branch pool and reaper).

## Accomplishments that we're proud of
- The intent contract catches an agent obeying a prompt injection hidden in a customer note, without any rule written for that case.
- The merge refuses on drift, live in the demo.
- 13 of 13 evaluation scenarios match their expected outcome (synthetic data, measured on every CI run; it is a regression suite for safety properties, not an agent benchmark).

## What we learned
Agent safety for data is mostly a database problem: capture, constraints, isolation and concurrency. LLMs are best used to act and explain, not to judge.

## What's next
Policy suggestions learned from rejected change sets, multi-column keys, a policy editor, more databases, and an approval flow in Slack.

## Built with
python, fastapi, postgresql, neon, gemini, google-genai, sqlglot, pydantic, psycopg, mcp, github-actions, render

## Links
- Live demo: LIVE_URL
- Repo: REPO_URL
- Video: VIDEO_URL
