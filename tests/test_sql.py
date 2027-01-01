"""The exact text and parameters the shared SQL renderer gives each SQL driver."""

import subprocess
import sys

import pytest

from llmbroker.backends import sql
from llmbroker.backends.spec import TableSpec
from llmbroker.postgres.driver import _DIALECT as POSTGRES
from llmbroker.sqlite.driver import _DIALECT as SQLITE

SPEC = TableSpec(
    name="llmbroker_t",
    key=("id",),
    columns={"id": "text", "n": "int", "r": "real", "extra": "json", "called_at": "timestamp"},
    indexes=(("called_at",), ("n", "r")),
)


@pytest.mark.parametrize(
    ("dialect", "columns"),
    [
        (SQLITE, "id TEXT, n INTEGER, r REAL, extra TEXT, called_at TEXT"),
        (
            POSTGRES,
            "id TEXT, n INTEGER, r DOUBLE PRECISION, extra JSONB, called_at TIMESTAMPTZ",
        ),
    ],
    ids=["sqlite", "postgres"],
)
def test_create_statements(dialect, columns):
    assert sql.create_statements(SPEC, dialect) == [
        f"CREATE TABLE IF NOT EXISTS llmbroker_t ({columns})",
        "CREATE UNIQUE INDEX IF NOT EXISTS llmbroker_t_unique ON llmbroker_t(id)",
        "CREATE INDEX IF NOT EXISTS llmbroker_t_idx_called_at ON llmbroker_t(called_at)",
        "CREATE INDEX IF NOT EXISTS llmbroker_t_idx_n_r ON llmbroker_t(n, r)",
    ]


def test_select_all_is_ordered_by_key():
    assert sql.select_all(SPEC) == (
        "SELECT id, n, r, extra, called_at FROM llmbroker_t ORDER BY id"
    )


@pytest.mark.parametrize(
    ("dialect", "first"), [(SQLITE, "?"), (POSTGRES, "$1")], ids=["sqlite", "postgres"]
)
def test_single_parameter_statements(dialect, first):
    assert sql.select_by_key(SPEC, dialect) == (
        f"SELECT id, n, r, extra, called_at FROM llmbroker_t WHERE id = {first}"
    )
    assert sql.delete_by_key(SPEC, dialect) == f"DELETE FROM llmbroker_t WHERE id = {first}"
    assert sql.purge(SPEC, dialect) == f"DELETE FROM llmbroker_t WHERE called_at < {first}"


@pytest.mark.parametrize(
    ("dialect", "values"),
    [(SQLITE, "?, ?, ?, ?, ?"), (POSTGRES, "$1, $2, $3, $4::jsonb, $5")],
    ids=["sqlite", "postgres"],
)
def test_insert_and_upsert(dialect, values):
    inserted = f"INSERT INTO llmbroker_t (id, n, r, extra, called_at) VALUES ({values})"
    assert sql.insert(SPEC, dialect) == inserted
    assert sql.upsert(SPEC, dialect) == (
        f"{inserted} ON CONFLICT (id) DO UPDATE SET n = excluded.n, r = excluded.r,"
        " extra = excluded.extra, called_at = excluded.called_at"
    )


_VIEW_COLUMNS = "c.id, c.n, c.r, c.extra, c.called_at"


@pytest.mark.parametrize(
    ("dialect", "rating", "call", "limit"),
    [(SQLITE, "?", "?", "?"), (POSTGRES, "$1", "$2", "$3")],
    ids=["sqlite", "postgres"],
)
@pytest.mark.parametrize("match", [None, {}], ids=["none", "empty"])
def test_journal_view_unfiltered(dialect, rating, call, limit, match):
    query, params = sql.journal_view(SPEC, dialect, limit=7, match=match)
    assert query == (
        f"SELECT {_VIEW_COLUMNS}, (SELECT q.quality_score FROM llmbroker_t q"
        f" WHERE q.kind = {rating} AND q.call_id = c.id"
        " ORDER BY q.called_at DESC LIMIT 1) AS score"
        f" FROM llmbroker_t c WHERE c.kind = {call}"
        f" ORDER BY c.called_at DESC LIMIT {limit}"
    )
    assert params == ["quality", "call", 7]


@pytest.mark.parametrize(
    ("dialect", "where"),
    [
        (
            SQLITE,
            "c.kind = ? AND c.operation = ? AND c.scope IS NULL AND c.trace_id = ?"
            " AND c.called_at >= ? ORDER BY c.called_at DESC LIMIT ?",
        ),
        (
            POSTGRES,
            "c.kind = $2 AND c.operation = $3 AND c.scope IS NULL AND c.trace_id = $4"
            " AND c.called_at >= $5 ORDER BY c.called_at DESC LIMIT $6",
        ),
    ],
    ids=["sqlite", "postgres"],
)
def test_journal_view_null_filter_binds_nothing_and_since_follows_the_filters(dialect, where):
    query, params = sql.journal_view(
        SPEC,
        dialect,
        limit=7,
        match={"operation": "op", "scope": None, "trace_id": "t"},
        since="2030",
    )
    assert query.endswith(f" FROM llmbroker_t c WHERE {where}")
    assert params == ["quality", "call", "op", "t", "2030", 7]


def test_the_renderer_imports_no_database_package():
    code = (
        "import sys, llmbroker.backends.sql\n"
        "print({'aiosqlite', 'sqlite3', 'asyncpg', 'motor', 'pymongo'} & set(sys.modules))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "set()"
