"""Postgres ``Driver``: issues what ``backends.sql`` renders for its dialect. Schema
policy — create-if-missing, fail fast on a version-marker mismatch — is in
``rules/backends.md``."""

import asyncio
import json
from datetime import datetime

import asyncpg

from llmbroker.backends import sql
from llmbroker.backends.driver import Key, Row
from llmbroker.backends.spec import SCHEMA_VERSION, TABLES, TableSpec, check_schema_version
from llmbroker.backends.sql import SqlDialect

_DIALECT = SqlDialect(
    types={
        "text": "TEXT",
        "int": "INTEGER",
        "real": "DOUBLE PRECISION",
        "json": "JSONB",
        "timestamp": "TIMESTAMPTZ",
    },
    placeholder=lambda index: f"${index}",
    json_cast="::jsonb",
)

_CREATE_VERSION_TABLE = """\
CREATE TABLE IF NOT EXISTS llmbroker_schema_version (
    id      SMALLINT PRIMARY KEY DEFAULT 1,
    version INTEGER  NOT NULL,
    CHECK (id = 1)
)\
"""

_UPSERT_VERSION = """\
INSERT INTO llmbroker_schema_version (id, version)
VALUES (1, $1)
ON CONFLICT (id) DO UPDATE SET version = EXCLUDED.version\
"""


def _encode(value: object, col_type: str) -> object:
    if value is None:
        return None
    if col_type == "json":
        return json.dumps(value)
    return value


def _decode(value: object, col_type: str) -> object:
    if value is None:
        return None
    if col_type == "json":
        return json.loads(value)  # type: ignore[arg-type]
    return value


def _encode_row(row: Row, spec: TableSpec) -> list[object]:
    return [_encode(row.get(col), ty) for col, ty in spec.columns.items()]


def _decode_row(record: asyncpg.Record, spec: TableSpec) -> Row:
    return {col: _decode(record[col], ty) for col, ty in spec.columns.items()}


async def _apply_ddl(conn: asyncpg.pool.PoolConnectionProxy) -> None:
    await conn.execute(_CREATE_VERSION_TABLE)
    row = await conn.fetchrow("SELECT version FROM llmbroker_schema_version WHERE id = 1")
    current = int(row["version"]) if row else 0
    check_schema_version(current, "tables")
    for spec in TABLES.values():
        for statement in sql.create_statements(spec, _DIALECT):
            await conn.execute(statement)
    if current == 0:
        await conn.execute(_UPSERT_VERSION, SCHEMA_VERSION)


class PostgresDriver:
    """One asyncpg pool backing every ``llmbroker_*`` table. A pre-built ``pool`` stays
    the caller's and ``aclose()`` is a no-op; with ``dsn=`` the driver creates its own
    lazily — pool creation is async and this constructor is not — and closes it."""

    def __init__(self, pool: asyncpg.Pool | None = None, *, dsn: str | None = None) -> None:
        if pool is None and dsn is None:
            raise ValueError("PostgresDriver requires either pool= or dsn=")
        self._pool = pool
        self._dsn = dsn
        self._owns_pool = pool is None
        self._schema_ready = False
        self._schema_lock = asyncio.Lock()

    async def ensure_schema(self) -> None:
        """A plain per-instance flag: one driver per stack is app-lifetime, so this
        gives one check per process under intended usage. Not ``id(pool)``-keyed —
        after GC an id can be reused by a different pool and falsely skip creation."""
        if self._schema_ready:
            return
        async with self._schema_lock:
            if self._schema_ready:
                return
            if self._pool is None:
                self._pool = await asyncpg.create_pool(self._dsn)
            async with self._pool.acquire() as conn, conn.transaction():
                await _apply_ddl(conn)
            self._schema_ready = True

    async def fetch(self, table: str) -> list[Row]:
        spec = TABLES[table]
        await self.ensure_schema()
        async with self._pool.acquire() as conn:
            records = await conn.fetch(sql.select_all(spec))
        return [_decode_row(r, spec) for r in records]

    async def get(self, table: str, key: Key) -> Row | None:
        spec = TABLES[table]
        await self.ensure_schema()
        async with self._pool.acquire() as conn:
            record = await conn.fetchrow(sql.select_by_key(spec, _DIALECT), *key)
        return _decode_row(record, spec) if record is not None else None

    async def upsert(self, table: str, key: Key, row: Row) -> None:  # noqa: ARG002
        """``key`` is part of the Driver contract but unused here: the row already
        carries its own key-column values, which ON CONFLICT matches against."""
        spec = TABLES[table]
        await self.ensure_schema()
        async with self._pool.acquire() as conn:
            await conn.execute(sql.upsert(spec, _DIALECT), *_encode_row(row, spec))

    async def delete(self, table: str, key: Key) -> bool:
        spec = TABLES[table]
        await self.ensure_schema()
        async with self._pool.acquire() as conn:
            result = await conn.execute(sql.delete_by_key(spec, _DIALECT), *key)
        return result.split()[-1] != "0"

    async def append(self, table: str, row: Row) -> None:
        spec = TABLES[table]
        await self.ensure_schema()
        async with self._pool.acquire() as conn:
            await conn.execute(sql.insert(spec, _DIALECT), *_encode_row(row, spec))

    async def journal_view(
        self,
        limit: int,
        match: Row | None = None,
        since: datetime | None = None,
    ) -> list[Row]:
        spec = TABLES["calls"]
        await self.ensure_schema()
        query, params = sql.journal_view(spec, _DIALECT, limit=limit, match=match, since=since)
        async with self._pool.acquire() as conn:
            records = await conn.fetch(query, *params)
        return [{**_decode_row(r, spec), "score": r["score"]} for r in records]

    async def purge(self, table: str, before: datetime) -> int:
        spec = TABLES[table]
        await self.ensure_schema()
        async with self._pool.acquire() as conn:
            result = await conn.execute(sql.purge(spec, _DIALECT), before)
        return int(result.split()[-1])

    async def aclose(self) -> None:
        if self._owns_pool and self._pool is not None:
            pool, self._pool = self._pool, None
            await pool.close()
