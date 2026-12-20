"""The home pages send the same number of SQL statements whatever the data's shape.

A page that asks the database once per staff sign (or per booking) is fine with two signs and slow
with twenty; this pins that the number of statements does not grow with the number of signs, for a
manager and for a staff member who owns all of them. Every statement the engine executes is
counted (the tenant setting included), after one warm-up request.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event

from tests.builders import build_workbook, ticket_row
from tests.page_support import DAY, Env
from tests.test_sale_pages import accountant
from tests.web_support import WebDb

FEW, MANY = 2, 20
CEILING = 12  # 7 to 10 per page (session, user, agency, signs, days, counts, tickets, ...)
# The home page of the manager and of the accountant adds « Résumé du matin » (H3). Measured with
# the data below: the manager's home sent 15 (was 18 before the report's totals-only path: the
# report's totals of yesterday, five statements at most, and one of counts), the accountant's 12
# (yesterday's sales and one of counts). Phase I2 adds one to every home page: the person's own
# questions of today (« Discussions récentes »), which uses up the last statement of margin.
# « Aujourd'hui » adds one to the manager's home (today's sales); the accountant's comes in the
# statement of her yesterday's sales, so her count does not move.
# The staff home: 10 on SQLite, 12 on Postgres, under CEILING.
MANAGER_HOME_CEILING = 19  # 17 on SQLite, 19 on Postgres (the tenant is bound in SQL there)
ACCOUNTANT_HOME_CEILING = 15  # 13 on SQLite, 15 on Postgres


@pytest.fixture
def env(web_db: WebDb) -> Env:
    return Env(web_db)


@contextmanager
def counting(engine: Engine) -> Iterator[list[str]]:
    seen: list[str] = []

    def listener(*args: Any) -> None:
        seen.append(args[2])

    event.listen(engine, "before_cursor_execute", listener)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", listener)


def statements(env: Env, client: TestClient, path: str) -> list[str]:
    engine: Engine = env.factory.app.state.engine  # type: ignore[attr-defined]
    assert client.get(path).status_code == 200  # warm-up: caches, first-use statements
    with counting(engine) as seen:
        response = client.get(path)
    assert response.status_code == 200
    return list(seen)


def more_signs(env: Env, first: int, last: int) -> list[str]:
    """Tickets of the signs ``first`` to ``last - 1``, same day (3 tickets, 2 bookings each)."""
    signs = [f"{n:04d}XX" for n in range(first, last)]
    rows = []
    for n, sign in enumerate(signs):
        base = 3_950_000_000 + n * 10
        rows += [
            ticket_row(doc=str(base + 1), staff=sign, rloc=f"R{n:04d}A", name=f"ONE/{n}"),
            ticket_row(doc=str(base + 2), staff=sign, rloc=f"R{n:04d}A", name=f"TWO/{n}"),
            ticket_row(doc=str(base + 3), staff=sign, rloc=f"R{n:04d}B", name=f"THREE/{n}"),
        ]
    env.load(data=build_workbook(rows))
    return signs


HOME = ["/", f"/?date={DAY}"]
PAGES = [*HOME, "/chat"]


def check(
    env: Env, client: TestClient, grow: Callable[[], None], home_ceiling: int = CEILING
) -> None:
    for path in PAGES:
        few = statements(env, client, path)
        ceiling = home_ceiling if path in HOME else CEILING
        assert 3 <= len(few) <= ceiling, (path, len(few), few)
    before = {path: len(statements(env, client, path)) for path in PAGES}
    grow()
    for path in PAGES:
        many = statements(env, client, path)
        assert len(many) == before[path], (path, before[path], len(many))


def test_the_manager_pages_send_a_constant_number_of_statements(env: Env) -> None:
    env.load()  # two signs
    with env.manager_a() as c:

        def grow() -> None:
            more_signs(env, 1, MANY - FEW + 1)

        check(env, c, grow, MANAGER_HOME_CEILING)


def test_the_accountant_pages_send_a_constant_number_of_statements(env: Env) -> None:
    env.load()
    with accountant(env) as c:

        def grow() -> None:
            more_signs(env, 1, MANY - FEW + 1)

        check(env, c, grow, ACCOUNTANT_HOME_CEILING)


def test_the_staff_pages_send_a_constant_number_of_statements(env: Env) -> None:
    env.load()
    env.link(env.seeded.staff_a, "0004SV")
    env.link(env.seeded.staff_a, "0009ER")
    with env.staff_a() as c:

        def grow() -> None:
            for sign in more_signs(env, 1, MANY - FEW + 1):
                env.link(env.seeded.staff_a, sign)

        check(env, c, grow)
