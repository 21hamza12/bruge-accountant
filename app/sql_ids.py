"""``column`` among a set of ids sent as **one** bound parameter, whatever their number.

``column.in_(ids)`` sends one bound value per id: a list that grows with the agency's history
would one day pass the 65 535 bound values Postgres accepts in a statement. ``among`` sends a
single value instead: an array on Postgres (``column = ANY(CAST(:ids AS BIGINT[]))``), a JSON
text on SQLite (``column IN (SELECT value FROM json_each(:ids))``, SQLite's JSON1, built in).
The ids are read once (for example with the rows that name them) and passed on, so a statement
never recomputes the selection they came from (G5, the home page).
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from sqlalchemy import BigInteger, Boolean, String, bindparam
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Dialect
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.types import TypeDecorator, TypeEngine


class IdList(TypeDecorator[list[int]]):
    """A list of ids as one bound value: an array on Postgres, a JSON text elsewhere."""

    impl = String
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name == "postgresql":
            return dialect.type_descriptor(postgresql.ARRAY(BigInteger()))
        return dialect.type_descriptor(String())

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        ids = sorted({int(v) for v in value or ()})
        return ids if dialect.name == "postgresql" else json.dumps(ids)

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:  # pragma: no cover
        return value  # never selected


class _Among(FunctionElement[bool]):
    type = Boolean()
    inherit_cache = True
    name = "among"


@compiles(_Among)
def _among_postgres(element: _Among, compiler: SQLCompiler, **kw: Any) -> str:
    column, ids = (compiler.process(c, **kw) for c in element.clauses.clauses)
    return f"({column} = ANY(CAST({ids} AS BIGINT[])))"


@compiles(_Among, "sqlite")
def _among_sqlite(element: _Among, compiler: SQLCompiler, **kw: Any) -> str:
    column, ids = (compiler.process(c, **kw) for c in element.clauses.clauses)
    # compiled SQL only: a column name and a bound parameter's placeholder, never a value
    return f"({column} IN (SELECT value FROM json_each({ids})))"  # noqa: S608


def among(column: Any, ids: Iterable[int]) -> Any:
    """SQL condition: ``column`` is one of ``ids``, sent as one bound value (see the module)."""
    return _Among(column, bindparam(None, list(ids), type_=IdList(), unique=True))


__all__ = ["IdList", "among"]
