"""add warmup_sets and exercises.warmup_goal_weight

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-12-02

Hand-written: autogenerate doesn't pick up CheckConstraints. Warm-up sets live
in their own table (not `sets`) so they never count towards progress, PRs,
volume or set counts. Both additions are optional, so existing rows need no
backfill.
"""

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision = "f6a7b8c9d0e1"
down_revision = "e5f6a7b8c9d0"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("exercises", sa.Column("warmup_goal_weight", sa.Float(), nullable=True))
    op.create_check_constraint(
        "ck_exercises_warmup_goal_weight_positive",
        "exercises",
        "warmup_goal_weight IS NULL OR warmup_goal_weight > 0",
    )

    op.create_table(
        "warmup_sets",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("exercise_id", sa.Integer(), nullable=False),
        sa.Column("set_number", sa.Integer(), nullable=False),
        sa.Column("percent", sa.Integer(), nullable=False),
        sa.Column("reps_min", sa.Integer(), nullable=False),
        sa.Column("reps_max", sa.Integer(), nullable=False),
        sa.Column("weight", sa.Float(), nullable=True),
        sa.ForeignKeyConstraint(["exercise_id"], ["exercises.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("set_number > 0", name="ck_warmup_sets_set_number_positive"),
        sa.CheckConstraint("percent > 0 AND percent <= 100", name="ck_warmup_sets_percent_range"),
        sa.CheckConstraint("reps_min > 0 AND reps_max >= reps_min", name="ck_warmup_sets_reps_range"),
        sa.CheckConstraint("weight IS NULL OR weight >= 0", name="ck_warmup_sets_weight_non_negative"),
    )
    op.create_index("ix_warmup_sets_exercise_id", "warmup_sets", ["exercise_id"])


def downgrade():
    op.drop_index("ix_warmup_sets_exercise_id", table_name="warmup_sets")
    op.drop_table("warmup_sets")
    op.drop_constraint("ck_exercises_warmup_goal_weight_positive", "exercises", type_="check")
    op.drop_column("exercises", "warmup_goal_weight")
