"""chest_collectors.address_number — свой адрес каждой таблице одного клана (/c/229/eldorado/2)

Revision ID: p1a2d3d4r5n6
Revises: o1l2i3n4k5x6
"""
from alembic import op
import sqlalchemy as sa

from chest_slug import clan_to_slug

revision = "p1a2d3d4r5n6"
down_revision = "o1l2i3n4k5x6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chest_collectors",
                  sa.Column("address_number", sa.Integer(), nullable=False, server_default="1"))
    db = op.get_bind()
    taken: dict = {}
    # уже заведённые таблицы нумеруются по порядку заведения
    for cid, kingdom, clan in db.execute(sa.text(
            "SELECT id, kingdom, clan FROM chest_collectors ORDER BY created_at, id")).fetchall():
        key = (kingdom.lower(), clan_to_slug(clan))
        taken[key] = taken.get(key, 0) + 1
        if taken[key] > 1:
            db.execute(sa.text("UPDATE chest_collectors SET address_number = :n WHERE id = :i"),
                       {"n": taken[key], "i": cid})


def downgrade() -> None:
    op.drop_column("chest_collectors", "address_number")
