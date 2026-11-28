"""add chest_archived_keys

Revision ID: a1r2c3h4k5e6
Revises: m1s2g3t4h5r6
Create Date: 2026-11-28 22:00:00.000000

Ключи сундуков, ушедших в архив сезона: сырые строки удаляются, и без этих ключей повторная отправка того же
пакета после закрытия сезона засчиталась бы второй раз — уже в новом сезоне.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a1r2c3h4k5e6'
down_revision: Union[str, Sequence[str], None] = 'm1s2g3t4h5r6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'chest_archived_keys',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('collector_id', sa.Integer(), sa.ForeignKey('chest_collectors.id', ondelete='CASCADE'),
                  nullable=False),
        sa.Column('sender_raw', sa.String(length=100), nullable=False),
        sa.Column('chest_type_raw', sa.String(length=200), nullable=False),
        sa.Column('collected_at', sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column('archived_at', sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_chest_archived_keys_collector_collected', 'chest_archived_keys',
                    ['collector_id', 'collected_at'])


def downgrade() -> None:
    op.drop_index('ix_chest_archived_keys_collector_collected', table_name='chest_archived_keys')
    op.drop_table('chest_archived_keys')
