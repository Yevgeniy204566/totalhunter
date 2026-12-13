"""google_drive_tokens — доступ сервера к Google Drive владельца для отчётов сезона

Revision ID: g1d2r3i4v5e6
Revises: p1a2d3d4r5n6
"""
from alembic import op
import sqlalchemy as sa

revision = "g1d2r3i4v5e6"
down_revision = "p1a2d3d4r5n6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "google_drive_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("email", sa.String(255), nullable=True),
        sa.Column("refresh_token", sa.Text(), nullable=False),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("google_drive_tokens")
