"""eternals legend: убрать знаки и цифры в начале имён у сундуков, залитых 23.11–01.12

Область распознавания имени у сборщика была смещена и захватывала знаки перед именем. Имя начинается с первой
буквы; пустые имена и всё залитое раньше не меняются (владелец 2026-12-01).

Revision ID: n1a2m3e4f5x6
Revises: m1o2v3e4c5h6
"""
from alembic import op

revision = "n1a2m3e4f5x6"
down_revision = "m1o2v3e4c5h6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE chests
        SET sender_raw = regexp_replace(sender_raw, '^[^[:alpha:]]+', ''),
            sender_canonical = regexp_replace(sender_canonical, '^[^[:alpha:]]+', '')
        WHERE collector_id = 35
          AND created_at >= '2026-11-23 21:00:00+00' AND created_at < '2026-12-01 20:57:00+00'
          AND sender_raw ~ '^[^[:alpha:]]+[[:alpha:]]'
    """)


def downgrade() -> None:
    pass   # прежние имена сохранены вне базы: docs/backup_eternals_names_2026-12-01.csv на машине владельца
