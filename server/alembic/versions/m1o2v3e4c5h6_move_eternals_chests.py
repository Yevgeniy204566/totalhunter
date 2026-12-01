"""eternals legend: сундуки из второго ростера (#46) — в таблицу клана (#35)

С 23.11.2026 бот клана заливал под новым кодом устройства, и сервер складывал сундуки во второй ростер того же
клана. Переносятся только строки, полученные сервером до конца идущего сезона таблицы; имена, типы и время не
меняются (владелец 2026-12-01).

Revision ID: m1o2v3e4c5h6
Revises: a1r2c3h4k5e6
"""
from alembic import op

revision = "m1o2v3e4c5h6"
down_revision = "a1r2c3h4k5e6"
branch_labels = None
depends_on = None

SEASON_END = "2026-12-01 20:57:00+00"      # конец сезона #35 с учётом пояса клана (UTC+3)
FIRST_UPLOAD = "2026-11-23 21:00:00+00"    # раньше этого во втором ростере ничего нет, позже — нет в #35

SAME_CLAN = """EXISTS (SELECT 1 FROM chest_collectors a JOIN chest_collectors b
    ON lower(a.kingdom) = lower(b.kingdom) AND lower(a.clan) = lower(b.clan)
    WHERE a.id = 35 AND b.id = 46)"""


def upgrade() -> None:
    op.execute(f"""
        UPDATE chests c SET collector_id = 35
        WHERE c.collector_id = 46 AND c.created_at < '{SEASON_END}' AND {SAME_CLAN}
          AND NOT EXISTS (SELECT 1 FROM chests d WHERE d.collector_id = 35 AND d.sender_raw = c.sender_raw
                          AND d.chest_type_raw = c.chest_type_raw AND d.collected_at = c.collected_at)
    """)


def downgrade() -> None:
    op.execute(f"""
        UPDATE chests SET collector_id = 46
        WHERE collector_id = 35 AND created_at >= '{FIRST_UPLOAD}' AND created_at < '{SEASON_END}' AND {SAME_CLAN}
    """)
