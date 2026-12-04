"""psycopg helpers."""
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

from .config import settings


def connect(url: str | None = None, search_path: str | None = None, autocommit: bool = False) -> psycopg.Connection:
    opts = f"-c search_path={search_path}" if search_path else None
    return psycopg.connect(url or settings.database_url, row_factory=dict_row, autocommit=autocommit,
                           **({"options": opts} if opts else {}))


@contextmanager
def tx(url: str | None = None, search_path: str | None = None):
    conn = connect(url, search_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def fetch_all(conn, sql, params=None) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall() if cur.description else []


def fetch_one(conn, sql, params=None) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone() if cur.description else None


def execute(conn, sql, params=None) -> int:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.rowcount
