"""the answer « Pas une vente » on a ticket not sent (decision 27)

Revision ID: 0020
Revises: 0019
Create Date: 2026-10-30 10:00:00.000000

EXPAND-ONLY: three CHECKs of ``flag_decisions`` are widened; no table, column, policy or grant
changes. The previous release never writes the new value, so it keeps working.

A ticket the Amadeus report lists but nobody entered as a sale (a ``not_sent`` flag) can be set
aside as "not a sale" with a reason; a manager or the accountant who did not answer validates it.
``flag_decisions.choice`` may now hold ``not_a_sale``, an agent's answer
(``ck_flag_decisions_stage_matches_choice``) that needs a reason of 5 characters or more
(``ck_flag_decisions_reason_required``), like ``mine_right`` and ``void_entry``.
``comparison_flags`` restricts no answer (its CHECKs are on kind, field and status): untouched.

Postgres: each CHECK is dropped and added again with the new list, in this transaction; adding
it validates the rows already stored. RLS, policies and grants are not touched.

SQLite cannot change a CHECK in place: the table is rebuilt (the usual 12-step way: a copy with the
new definition, the rows copied, the old table dropped, the copy renamed), then its two indexes and
its two append-only triggers are created again from their stored definitions.

The downgrade puts the old lists back. It refuses while any ``not_a_sale`` answer exists
(the table is append-only: such a row can never be removed, and the old CHECK would reject it).
On Postgres the count runs under row-level security and may see nothing; adding the old CHECK
back then fails on such a row anyway (a CHECK is validated against every row), so nothing changes.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "flag_decisions"
NEW = "not_a_sale"
OLD_AGENT = "'amadeus_right', 'mine_right', 'void_entry', 'acknowledged'"
NEW_AGENT = f"{OLD_AGENT}, '{NEW}'"
OLD_REASON = "'mine_right', 'rejected', 'void_entry'"
NEW_REASON = f"{OLD_REASON}, '{NEW}'"
VALIDATOR = "'validated', 'rejected'"
REFUSE_DOWN = (
    f"{TABLE} holds '{NEW}' answers: they can never be removed (append-only), "
    "so the old CHECK cannot come back"
)


def _checks(agent: str, reason: str) -> dict[str, str]:
    """The three CHECKs of the table, by name, for the given lists (as in app.models)."""
    return {
        "ck_flag_decisions_choice": f"choice IN ({agent}, {VALIDATOR})",
        "ck_flag_decisions_stage_matches_choice": f"(stage = 'agent') = (choice IN ({agent}))",
        "ck_flag_decisions_reason_required": (
            f"NOT (choice IN ({reason})) OR (reason IS NOT NULL AND length(trim(reason)) >= 5)"
        ),
    }


def _postgres(old: dict[str, str], new: dict[str, str]) -> None:
    for name in old:
        # op.f: the name is complete, the naming convention must not prefix it again
        op.drop_constraint(op.f(name), TABLE, type_="check")
        op.create_check_constraint(op.f(name), TABLE, new[name])


def _sqlite(old: dict[str, str], new: dict[str, str]) -> None:
    bind = op.get_bind()
    create = str(
        bind.execute(
            sa.text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :t"),
            {"t": TABLE},
        ).scalar_one()
    )
    for name in old:
        before = f"CONSTRAINT {name} CHECK ({old[name]})"
        if create.count(before) != 1:
            raise RuntimeError(f"{TABLE}: {name} is not as expected; nothing was changed")
        create = create.replace(before, f"CONSTRAINT {name} CHECK ({new[name]})")
    # SQLite quotes the name once a table was renamed: ``CREATE TABLE "flag_decisions" (``.
    head = create[: create.find("(") + 1]
    if head.replace('"', "").split() != ["CREATE", "TABLE", TABLE, "("]:
        raise RuntimeError(f"{TABLE}: unexpected definition; nothing was changed")
    others = [
        str(sql)
        for sql in bind.execute(
            sa.text(
                "SELECT sql FROM sqlite_master WHERE tbl_name = :t "
                "AND type IN ('index', 'trigger') AND sql IS NOT NULL ORDER BY type, name"
            ),
            {"t": TABLE},
        ).scalars()
    ]
    copy = f"_{TABLE}_0020"
    op.execute(f"CREATE TABLE {copy} (" + create[len(head) :])
    op.execute(f"INSERT INTO {copy} SELECT * FROM {TABLE}")  # noqa: S608 - constant names
    op.execute(f"DROP TABLE {TABLE}")  # drops its indexes and triggers too
    op.execute(f"ALTER TABLE {copy} RENAME TO {TABLE}")
    for sql in others:
        op.execute(sql)


def _change(old: dict[str, str], new: dict[str, str]) -> None:
    if op.get_bind().dialect.name == "postgresql":
        _postgres(old, new)
    else:
        _sqlite(old, new)


def upgrade() -> None:
    _change(_checks(OLD_AGENT, OLD_REASON), _checks(NEW_AGENT, NEW_REASON))


def downgrade() -> None:
    found = op.get_bind().execute(
        sa.text("SELECT count(*) FROM flag_decisions WHERE choice = :c"), {"c": NEW}
    )
    if found.scalar_one():
        raise RuntimeError(REFUSE_DOWN)
    _change(_checks(NEW_AGENT, NEW_REASON), _checks(OLD_AGENT, OLD_REASON))
