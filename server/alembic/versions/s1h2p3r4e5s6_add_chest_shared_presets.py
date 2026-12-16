"""chest_shared_presets — пресеты учёта сундуков целиком

Revision ID: s1h2p3r4e5s6
Revises: g1d2r3i4v5e6
"""
from alembic import op
import sqlalchemy as sa

revision = "s1h2p3r4e5s6"
down_revision = "g1d2r3i4v5e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chest_shared_presets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(60), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", "name", name="uq_chest_shared_presets_user_name"),
    )


def downgrade() -> None:
    op.drop_table("chest_shared_presets")
