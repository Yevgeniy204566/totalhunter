"""Привязка нового устройства сборщика eternals legend к аккаунту хозяина таблицы (владелец 2026-12-01)

Повторяет /web/link/verify (слияние бот-аккаунта #316 в аккаунт сайта #247): баланс, история и устройство
переходят хозяину. Пустой второй ростер #46 удаляется — двух ростеров одного клана у аккаунта быть не может.

Revision ID: o1l2i3n4k5x6
Revises: n1a2m3e4f5x6
"""
from alembic import op

revision = "o1l2i3n4k5x6"
down_revision = "n1a2m3e4f5x6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    DO $$
    DECLARE
        bot users%ROWTYPE;
        t text;
    BEGIN
        SELECT * INTO bot FROM users WHERE id = 316 AND email IS NULL;
        IF NOT FOUND OR NOT EXISTS (SELECT 1 FROM users WHERE id = 247) THEN
            RETURN;   -- чистая или уже обработанная база
        END IF;

        -- всё, что успело прийти во второй ростер после переноса, — в таблицу клана
        UPDATE chests SET collector_id = 35 WHERE collector_id = 46;
        FOREACH t IN ARRAY ARRAY['chest_archived_keys', 'chest_type_aliases', 'chest_configurations',
            'player_aliases', 'clan_roster', 'player_profiles', 'chest_season_history', 'ancient_roster',
            'ancient_calculations', 'ancient_name_mappings', 'ancient_editors', 'ancient_invite_codes',
            'chest_managers']
        LOOP
            EXECUTE format('DELETE FROM %I WHERE collector_id = 46', t);
        END LOOP;
        DELETE FROM chest_collectors WHERE id = 46;

        DELETE FROM link_codes WHERE hwid = bot.hwid;
        UPDATE hunts SET user_id = 247 WHERE user_id = 316;
        UPDATE transactions SET user_id = 247 WHERE user_id = 316;
        UPDATE hwid_history SET user_id = 247 WHERE user_id = 316;
        UPDATE feedback SET user_id = 247 WHERE user_id = 316;
        UPDATE orders SET user_id = 247 WHERE user_id = 316;
        UPDATE blacksea_sales SET user_id = 247 WHERE user_id = 316;
        UPDATE chest_collectors SET user_id = 247 WHERE user_id = 316;
        UPDATE users SET invited_by_id = 247 WHERE invited_by_id = 316 AND id <> 247;
        UPDATE ancient_invite_codes SET used_by_user_id = 247 WHERE used_by_user_id = 316;
        DELETE FROM chest_managers WHERE user_id = 316
            AND collector_id IN (SELECT collector_id FROM chest_managers WHERE user_id = 247);
        UPDATE chest_managers SET user_id = 247 WHERE user_id = 316;
        DELETE FROM ancient_editors WHERE user_id = 316
            AND collector_id IN (SELECT collector_id FROM ancient_editors WHERE user_id = 247);
        UPDATE ancient_editors SET user_id = 247 WHERE user_id = 316;

        DELETE FROM users WHERE id = 316;   -- раньше, чем hwid перейдёт хозяину: hwid уникален
        UPDATE users SET hwid = bot.hwid,
               credits = credits + bot.credits,
               ref_credits = ref_credits + bot.ref_credits,
               trial_used = trial_used OR bot.trial_used,
               bot_version = bot.bot_version,
               last_seen = bot.last_seen,
               ref_bonus_claimed = TRUE
         WHERE id = 247;
        INSERT INTO hwid_history (hwid, user_id) VALUES (bot.hwid, 247);
    END $$;
    """)


def downgrade() -> None:
    pass   # слияние аккаунтов необратимо, как и привязка на сайте
