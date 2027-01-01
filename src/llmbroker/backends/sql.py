"""The SQL text every SQL driver issues, rendered from a ``TableSpec`` and the driver's
``SqlDialect``. Identifiers come from the fixed internal specs; a value is only ever a
bound parameter."""

from collections.abc import Callable
from dataclasses import dataclass

from llmbroker.backends.driver import Row
from llmbroker.backends.spec import TableSpec
from llmbroker.journal_policy import KIND_CALL, KIND_QUALITY


@dataclass(frozen=True)
class SqlDialect:
    """What differs between SQL databases. ``placeholder`` gets the 1-based position of a
    parameter; ``json_cast`` is appended to the placeholder of a JSON column."""

    types: dict[str, str]
    placeholder: Callable[[int], str]
    json_cast: str = ""


def create_statements(spec: TableSpec, dialect: SqlDialect) -> list[str]:
    """The table, its unique key index and its other indexes, in creation order."""
    columns = ", ".join(f"{col} {dialect.types[ty]}" for col, ty in spec.columns.items())
    statements = [f"CREATE TABLE IF NOT EXISTS {spec.name} ({columns})"]
    if spec.key:
        cols = ", ".join(spec.key)
        statements.append(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {spec.name}_unique ON {spec.name}({cols})",
        )
    for idx_cols in spec.indexes:
        idx_name = f"{spec.name}_idx_{'_'.join(idx_cols)}"
        cols = ", ".join(idx_cols)
        statements.append(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {spec.name}({cols})")
    return statements


def _key_condition(spec: TableSpec, dialect: SqlDialect) -> str:
    return " AND ".join(f"{k} = {dialect.placeholder(i)}" for i, k in enumerate(spec.key, 1))


def select_all(spec: TableSpec) -> str:
    cols = ", ".join(spec.columns)
    order = ", ".join(spec.key) if spec.key else cols
    return f"SELECT {cols} FROM {spec.name} ORDER BY {order}"  # noqa: S608


def select_by_key(spec: TableSpec, dialect: SqlDialect) -> str:
    cols = ", ".join(spec.columns)
    return f"SELECT {cols} FROM {spec.name} WHERE {_key_condition(spec, dialect)}"  # noqa: S608


def delete_by_key(spec: TableSpec, dialect: SqlDialect) -> str:
    return f"DELETE FROM {spec.name} WHERE {_key_condition(spec, dialect)}"  # noqa: S608


def insert(spec: TableSpec, dialect: SqlDialect) -> str:
    """Takes one parameter per column, in the spec's column order."""
    placeholders = ", ".join(
        dialect.placeholder(i) + (dialect.json_cast if ty == "json" else "")
        for i, ty in enumerate(spec.columns.values(), 1)
    )
    return f"INSERT INTO {spec.name} ({', '.join(spec.columns)}) VALUES ({placeholders})"  # noqa: S608


def upsert(spec: TableSpec, dialect: SqlDialect) -> str:
    """``insert`` with the same parameters, replacing the row that holds the key."""
    updates = ", ".join(f"{c} = excluded.{c}" for c in spec.columns if c not in spec.key)
    conflict = ", ".join(spec.key)
    return f"{insert(spec, dialect)} ON CONFLICT ({conflict}) DO UPDATE SET {updates}"


def purge(spec: TableSpec, dialect: SqlDialect) -> str:
    return f"DELETE FROM {spec.name} WHERE called_at < {dialect.placeholder(1)}"  # noqa: S608


def journal_view(
    spec: TableSpec,
    dialect: SqlDialect,
    *,
    limit: int,
    match: Row | None = None,
    since: object = None,
) -> tuple[str, list[object]]:
    """The newest-first journal page and its parameters. ``since`` is bound as given, so
    the driver passes it already encoded the way it stores ``called_at``."""
    params: list[object] = []

    # Called in the order the text reads: a "?" placeholder carries no position.
    def bind(value: object) -> str:
        params.append(value)
        return dialect.placeholder(len(params))

    cols = ", ".join(f"c.{col}" for col in spec.columns)
    # The correlated subquery runs once per returned row, so it keeps the page at
    # exactly ``limit`` calls and makes "newest rating wins" free.
    score = (
        f"(SELECT q.quality_score FROM {spec.name} q"  # noqa: S608
        f" WHERE q.kind = {bind(KIND_QUALITY)} AND q.call_id = c.id"
        " ORDER BY q.called_at DESC LIMIT 1) AS score"
    )
    conditions = [f"c.kind = {bind(KIND_CALL)}"]
    for col, value in (match or {}).items():
        # "=" never matches NULL in SQL; a None filter value means "IS NULL".
        conditions.append(f"c.{col} IS NULL" if value is None else f"c.{col} = {bind(value)}")
    if since is not None:
        conditions.append(f"c.called_at >= {bind(since)}")
    query = (
        f"SELECT {cols}, {score} FROM {spec.name} c WHERE {' AND '.join(conditions)}"  # noqa: S608
        f" ORDER BY c.called_at DESC LIMIT {bind(limit)}"
    )
    return query, params
