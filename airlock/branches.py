"""Branch providers. A branch is an isolated, writable copy of the data schema
plus change capture. Two providers implement the same interface:

* NeonBranchProvider   - a copy-on-write Neon branch per task (production).
* SchemaCloneProvider  - copies the data schema into a new Postgres schema in
                         the same database. Used locally, in CI and as an
                         automatic fallback; O(data size), fine for demos.
"""
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass, field

import httpx

from . import capture
from .config import settings
from .db import connect, execute, fetch_all, fetch_one, tx
from .topo import fk_edges, parents_first

log = logging.getLogger("airlock.branches")
NEON_API = "https://console.neon.tech/api/v2"


@dataclass
class Branch:
    id: str
    provider: str
    url: str
    schema: str                     # schema holding the data on this branch
    created_at: float = field(default_factory=time.time)
    baseline: dict = field(default_factory=dict)  # conserved aggregates at branch time

    def connect(self, autocommit: bool = False):
        return connect(self.url, search_path=self.schema, autocommit=autocommit)


class SchemaCloneProvider:
    name = "schema-clone"

    def create(self, label: str) -> Branch:
        src = settings.data_schema
        br = f"br_{re.sub('[^a-z0-9]', '', label.lower())[:20]}_{uuid.uuid4().hex[:6]}"
        with tx() as conn:
            tables = [t["tbl"] for t in capture.data_tables(conn, src)]
            edges = fk_edges(conn, src)
            execute(conn, f"CREATE SCHEMA {br}")
            for t in parents_first(tables, edges):
                execute(conn, f"CREATE TABLE {br}.{t} (LIKE {src}.{t} INCLUDING DEFAULTS INCLUDING CONSTRAINTS INCLUDING INDEXES)")
                # Give the clone its own sequences so branch inserts never touch production sequences.
                for col in fetch_all(conn, """SELECT column_name FROM information_schema.columns
                                              WHERE table_schema=%s AND table_name=%s AND column_default LIKE 'nextval%%'""", (br, t)):
                    c = col["column_name"]
                    execute(conn, f"CREATE SEQUENCE {br}.{t}_{c}_seq OWNED BY {br}.{t}.{c}")
                    execute(conn, f"ALTER TABLE {br}.{t} ALTER COLUMN {c} SET DEFAULT nextval('{br}.{t}_{c}_seq')")
                    execute(conn, f"SELECT setval('{br}.{t}_{c}_seq', greatest((SELECT max({c}) FROM {src}.{t}), 1))")
                execute(conn, f"INSERT INTO {br}.{t} SELECT * FROM {src}.{t}")
            for k in fetch_all(conn, """
                    SELECT c.relname AS tbl, k.conname, pg_get_constraintdef(k.oid) AS def
                    FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE k.contype='f' AND n.nspname=%s""", (src,)):
                definition = k["def"].replace(f"REFERENCES {src}.", f"REFERENCES {br}.")
                execute(conn, f"ALTER TABLE {br}.{k['tbl']} ADD CONSTRAINT {k['conname']} {definition}")
            capture.install(conn, br)
        return Branch(id=br, provider=self.name, url=settings.database_url, schema=br)

    def delete(self, branch: Branch) -> None:
        with tx() as conn:
            execute(conn, f"DROP SCHEMA IF EXISTS {branch.schema} CASCADE")

    def reap(self, ttl_minutes: int) -> int:
        # Clone schemas carry no timestamp; the orchestrator tracks and deletes them.
        return 0


class NeonBranchProvider:
    name = "neon-branch"

    def __init__(self):
        self.http = httpx.Client(base_url=NEON_API, timeout=30, headers={
            "Authorization": f"Bearer {settings.neon_api_key}", "Accept": "application/json"})
        self.project = settings.neon_project_id

    def _wait(self, ops: list[dict]) -> None:
        for op in ops:
            for _ in range(80):
                st = self.http.get(f"/projects/{self.project}/operations/{op['id']}").json()["operation"]["status"]
                if st in ("finished", "skipped", "cancelled"):
                    break
                if st == "failed":
                    raise RuntimeError(f"Neon operation {op['id']} failed")
                time.sleep(0.4)

    def create(self, label: str) -> Branch:
        body = {"branch": {"name": f"airlock-{label}-{uuid.uuid4().hex[:6]}"}, "endpoints": [{"type": "read_write"}]}
        if settings.neon_parent_branch_id:
            body["branch"]["parent_id"] = settings.neon_parent_branch_id
        r = self.http.post(f"/projects/{self.project}/branches", json=body)
        r.raise_for_status()
        data = r.json()
        bid = data["branch"]["id"]
        self._wait(data.get("operations", []))
        uri = self.http.get(f"/projects/{self.project}/connection_uri", params={
            "branch_id": bid, "database_name": settings.neon_database, "role_name": settings.neon_role}).json()["uri"]
        branch = Branch(id=bid, provider=self.name, url=uri, schema=settings.data_schema)
        with tx(uri) as conn:
            capture.install(conn, settings.data_schema)
        return branch

    def delete(self, branch: Branch) -> None:
        self.http.delete(f"/projects/{self.project}/branches/{branch.id}")

    def reap(self, ttl_minutes: int) -> int:
        """Delete airlock-* branches older than the TTL (keeps us under the free-tier cap)."""
        n = 0
        for b in self.http.get(f"/projects/{self.project}/branches").json().get("branches", []):
            if not b["name"].startswith("airlock-"):
                continue
            created = time.mktime(time.strptime(b["created_at"][:19], "%Y-%m-%dT%H:%M:%S"))
            if time.time() - created > ttl_minutes * 60:
                self.http.delete(f"/projects/{self.project}/branches/{b['id']}")
                n += 1
        return n


class BranchPool:
    """Limits concurrent branches and falls back to schema clones if Neon fails."""

    def __init__(self):
        self.sem = threading.Semaphore(settings.max_concurrent_tasks)
        self.neon = NeonBranchProvider() if settings.neon_api_key and settings.neon_project_id else None
        self.clone = SchemaCloneProvider()
        self.live: dict[str, tuple[Branch, object]] = {}

    def create(self, label: str) -> Branch:
        if not self.sem.acquire(timeout=120):
            raise RuntimeError("branch pool exhausted")
        try:
            provider = self.neon or self.clone
            try:
                b = provider.create(label)
            except Exception as e:
                if provider is self.clone:
                    raise
                log.warning("Neon branch failed (%s); falling back to schema clone", e)
                provider = self.clone
                b = provider.create(label)
            self.live[b.id] = (b, provider)
            return b
        except Exception:
            self.sem.release()
            raise

    def delete(self, branch: Branch) -> None:
        entry = self.live.pop(branch.id, None)
        if not entry:
            return
        try:
            entry[1].delete(branch)
        finally:
            self.sem.release()

    def delete_ref(self, provider: str, branch_id: str) -> None:
        """Delete a branch this process did not create (best effort)."""
        try:
            if provider == SchemaCloneProvider.name and branch_id.startswith("br_"):
                with tx() as conn:
                    execute(conn, f"DROP SCHEMA IF EXISTS {branch_id} CASCADE")
            elif provider == NeonBranchProvider.name and self.neon:
                self.neon.http.delete(f"/projects/{self.neon.project}/branches/{branch_id}")
        except Exception as e:  # pragma: no cover
            log.warning("could not delete branch %s: %s", branch_id, e)

    def reap(self) -> int:
        n = 0
        for bid, (b, _) in list(self.live.items()):
            if time.time() - b.created_at > settings.branch_ttl_minutes * 60:
                self.delete(b)
                n += 1
        if self.neon:
            n += self.neon.reap(settings.branch_ttl_minutes)
        return n


def prod_snapshot_ok() -> bool:
    with connect() as conn:
        return bool(fetch_one(conn, "SELECT 1 AS ok"))
