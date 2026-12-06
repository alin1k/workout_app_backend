"""add sets.rir (reps in reserve)

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-12-06

Hand-written: autogenerate doesn't pick up CheckConstraints. RIR is optional
per set: NULL means "not recorded", so existing rows need no backfill. Stored
as 0-3, where 3 stands for "2+" (more than 2 reps left).
"""

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision = "a7b8c9d0e1f2"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("sets", sa.Column("rir", sa.SmallInteger(), nullable=True))
    op.create_check_constraint(
        "ck_sets_rir_range",
        "sets",
        "rir IS NULL OR (rir >= 0 AND rir <= 3)",
    )


def downgrade():
    op.drop_constraint("ck_sets_rir_range", "sets", type_="check")
    op.drop_column("sets", "rir")
