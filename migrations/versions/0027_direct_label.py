"""agencies.direct_label: what each agency calls a direct sale (the AG column)

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-20 10:00:00.000000

EXPAND-ONLY: one nullable column, no default, no backfill. NULL means BRUGE
(``app.models.AG_LABEL_DIRECT``), so the pilot agency and every agency added before keep
their label, and the previous release keeps working on this database (it never reads the
column). The platform owner sets it when adding an agency (``app.owner.agencies``); the
application validates it (``app.direct_label.clean_label``: upper-case ASCII letters, digits
and single spaces, at most ``MAX_LABEL`` characters).

Row-level security, policies and grants are unchanged: the policies of ``agencies`` are per
row, and the grants on it are per table (SELECT, INSERT, UPDATE since 0026), so the new column
is covered by both as they stand. ``lock_timeout`` is 5 s (the ALTER takes a brief lock).

The downgrade drops the column and forgets the labels chosen (those agencies show BRUGE
again); take a backup first.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMN = "direct_label"
MAX_LABEL = 20  # frozen copy of app.models.MAX_DIRECT_LABEL (tests/test_migration_0027.py)


def _add_column() -> None:
    op.add_column("agencies", sa.Column(COLUMN, sa.String(length=MAX_LABEL), nullable=True))


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")  # never queue behind a long transaction
    _add_column()


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
        op.drop_column("agencies", COLUMN)
    else:  # SQLite 3.35+ drops a column in place (no table rebuild under the foreign keys)
        op.execute(f"ALTER TABLE agencies DROP COLUMN {COLUMN}")
