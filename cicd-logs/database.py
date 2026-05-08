"""
database.py

Unified database connection handler using connection pooling.
Provides safe execution helpers for SELECT / INSERT / UPDATE.
"""

import logging
import os
import time
from contextlib import contextmanager

from dotenv import load_dotenv
from psycopg2 import OperationalError, pool, sql

load_dotenv()

logger = logging.getLogger(__name__)

DB_CONFIG = {
    "host": os.getenv("DBHOST"),
    "port": os.getenv("DBPORT"),
    "dbname": os.getenv("DB_NAME"),
    "user": os.getenv("DB_USER"),
    "password": os.getenv("PASSWORD"),
}

DB_POOL = None
_LAST_INIT_ATTEMPT_TS = 0.0
_INIT_COOLDOWN_SECONDS = 10


class DatabaseUnavailableError(RuntimeError):
    pass


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("Invalid int for %s=%r; using default=%s", name, raw, default)
        return default


def init_db_pool(minconn=1, maxconn=10, *, strict: bool | None = None) -> bool:
    """
    Initialize database connection pool.

    If `strict` is False (default), failures do not crash the process; callers can
    continue and DB helpers will return safe fallbacks until Postgres is back.
    """
    global DB_POOL, _INIT_COOLDOWN_SECONDS

    _INIT_COOLDOWN_SECONDS = _env_int("DB_RETRY_INTERVAL_SECONDS", _INIT_COOLDOWN_SECONDS)
    if strict is None:
        strict = (os.getenv("DB_STRICT") or "").strip().lower() in {"1", "true", "yes"}

    try:
        DB_POOL = pool.SimpleConnectionPool(minconn, maxconn, **DB_CONFIG)
        logger.info("Database connection pool initialized.")
        return True
    except OperationalError as exc:
        DB_POOL = None
        logger.warning("Failed to initialize DB connection pool: %s", exc)
        if strict:
            raise
        return False


def ensure_db_pool() -> bool:
    """
    Best-effort pool init with cooldown so callers can recover if Postgres comes back.
    """
    global _LAST_INIT_ATTEMPT_TS
    if DB_POOL is not None:
        return True

    now = time.time()
    if (now - _LAST_INIT_ATTEMPT_TS) < _INIT_COOLDOWN_SECONDS:
        return False

    _LAST_INIT_ATTEMPT_TS = now
    return init_db_pool(strict=False)


@contextmanager
def get_db_connection():
    """Provide a pooled DB connection with automatic return."""
    conn = None
    try:
        ensure_db_pool()
        if DB_POOL is None:
            raise DatabaseUnavailableError("Database pool is not initialized")
        conn = DB_POOL.getconn()
        yield conn
    finally:
        if conn and DB_POOL is not None:
            DB_POOL.putconn(conn)


def execute_query(query: str, params=None, fetch: bool = False):
    """
    Safely execute any SQL query.
    fetch=False -> INSERT/UPDATE
    fetch=True  -> SELECT
    """
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            try:
                cur.execute(query, params or ())
                if fetch:
                    rows = cur.fetchall()
                    conn.commit()
                    return rows
                conn.commit()
                return None
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()
    except (DatabaseUnavailableError, OperationalError) as exc:
        logger.warning("DB query skipped (unavailable): %s", exc)
        return [] if fetch else None


def execute_one(query: str, params=None):
    """Fetch exactly one row."""
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            try:
                cur.execute(query, params or ())
                return cur.fetchone()
            finally:
                cur.close()
    except (DatabaseUnavailableError, OperationalError) as exc:
        logger.warning("DB query_one skipped (unavailable): %s", exc)
        return None


def execute_dynamic_create_table(table_name: str, table_definition: str):
    """Create tables dynamically using safe SQL identifiers."""
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            try:
                query = sql.SQL("CREATE TABLE IF NOT EXISTS {table} ({definition})").format(
                    table=sql.Identifier(table_name),
                    definition=sql.SQL(table_definition),
                )
                cur.execute(query)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()
    except (DatabaseUnavailableError, OperationalError) as exc:
        logger.warning("DB create_table skipped (unavailable): %s", exc)


def execute_query_fetchall(query: str, params=None):
    """
    Execute a SELECT query and return *all rows*.
    Uses the same pooled connection handling as execute_query().
    """
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            try:
                cur.execute(query, params or ())
                return cur.fetchall()
            finally:
                cur.close()
    except (DatabaseUnavailableError, OperationalError) as exc:
        logger.warning("DB query_fetchall skipped (unavailable): %s", exc)
        return []
