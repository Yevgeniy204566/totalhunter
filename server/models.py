"""
models.py — SQLAlchemy ORM models for Total Hunter SaaS backend.

DB: PostgreSQL
Framework: FastAPI + SQLAlchemy 2.0 (async)
Timestamps: server_default=func.now() — DB sets time, not Python.
Naming convention: предсказуемые имена для индексов и ключей (Alembic gold standard).
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Column, DateTime, Float, ForeignKey, Index, Integer,
    JSON, MetaData, Numeric, String, Text, UniqueConstraint, text,
)
from sqlalchemy.orm import DeclarativeBase, relationship
from sqlalchemy.sql import func

# Use timezone-aware DateTime — works with both PostgreSQL and SQLite (tests)
TIMESTAMP = DateTime


# ── Naming convention — предсказуемые имена индексов/ключей для Alembic ──────
convention = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=convention)


# ─────────────────────────────────────────────
# Users
# ─────────────────────────────────────────────

class User(Base):
    """
    Главная таблица пользователей.

    credits      — основной баланс (тратится на поиски)
    ref_credits  — реферальный баланс (% от покупок реферала,
                   переводится в credits через /transfer_referral_balance)
    ref_code     — уникальный код пользователя (раздаёт друзьям)
    invited_by_id — self-referential FK: L1 = invited_by,
                    L2 = invited_by.invited_by, L3 = ...
    last_seen    — обновляется при /heartbeat и /vault/sync (онлайн-счётчик в админке)
    session_started_at — момент перехода оффлайн→онлайн; не трогается повторными
                   пингами внутри одной сессии (админка: "Онлайн с HH:MM")

    CheckConstraint: credits и ref_credits не могут уйти в минус —
    последний рубеж защиты от race condition при двойном списании.
    """
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint('credits >= 0',     name='credits_positive'),
        CheckConstraint('ref_credits >= 0', name='ref_credits_positive'),
    )

    id            = Column(Integer, primary_key=True)
    hwid          = Column(String(16),  unique=True, nullable=True,  index=True)
    email         = Column(String(255), unique=True, index=True)
    # Игровой ник (владелец 2026-09-27): показывается другим вместо почты — в руководителях
    # ростера хозяин и руководители видят друг друга только по нику. username — имя из Google.
    game_nick     = Column(String(32), nullable=True)
    username      = Column(String(50))
    credits       = Column(Integer, nullable=False, server_default=text('0'))
    ref_credits   = Column(Integer, nullable=False, server_default=text('0'))
    ref_code      = Column(String(12), unique=True, nullable=False, index=True)
    invited_by_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    trial_used        = Column(Boolean, nullable=False, server_default=text('false'))
    ref_bonus_claimed = Column(Boolean, nullable=False, server_default=text('false'))
    is_banned         = Column(Boolean, nullable=False, server_default=text('false'))
    # Звёздочка в админке: личная пометка владельца «свои игроки», на бота/лицензии не влияет.
    is_favorite       = Column(Boolean, nullable=False, server_default=text('false'))
    bot_version   = Column(String(20))
    ip_address    = Column(String(45))   # последний IP (IPv4 до 15, IPv6 до 45 символов)
    last_seen     = Column(TIMESTAMP(timezone=True))
    session_started_at = Column(TIMESTAMP(timezone=True), nullable=True)
    hwid_reset_at = Column(TIMESTAMP(timezone=True), nullable=True)
    # Сохранённые в «Профиле» кабинета таблицы сундуков кланов: [{"kingdom", "clan"}, ...]
    saved_chest_links = Column(JSON, nullable=False, server_default=text("'[]'"))
    created_at    = Column(TIMESTAMP(timezone=True), nullable=False,
                           server_default=func.now())

    invited_by   = relationship("User", remote_side=[id], backref="referrals")
    transactions = relationship("Transaction", back_populates="user")
    hunts        = relationship("Hunt", back_populates="user")


# ─────────────────────────────────────────────
# Transactions
# ─────────────────────────────────────────────

class Transaction(Base):
    """
    Все движения кредитов — единый источник правды.

    type:
        purchase        — покупка пакета Lite/Pro/Ultra
        credit_use      — списание за поиск (exchange=5кр, crypt=1кр)
        trial           — 300 пробных кредитов
        ref_welcome     — бонус при первой привязке реф. кода
        ref_earning     — % от покупки реферала → ref_credits
        ref_transfer    — перевод ref_credits → credits
        manual_adjust   — ручная корректировка из админки

    meta (JSONB):
        {"ref_from_user_id": 42, "level": 2}      — ref_earning
        {"hunt_type": "exchange"}                  — credit_use
        {"admin_note": "компенсация"}              — manual_adjust
        {"freekassa_order_id": "FK-12345"}         — purchase
    """
    __tablename__ = "transactions"

    id         = Column(Integer, primary_key=True)
    user_id    = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    type       = Column(String(30), nullable=False, index=True)
    amount     = Column(Integer, nullable=False)
    usd_amount = Column(Numeric(10, 2))
    package    = Column(String(10))
    meta       = Column(JSON)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False,
                        server_default=func.now(), index=True)

    user = relationship("User", back_populates="transactions")


# ─────────────────────────────────────────────
# Hunts
# ─────────────────────────────────────────────

class Hunt(Base):
    """
    Каждая успешная находка = одна запись.
    Отдельно от transactions — чтобы финансовые и статистические
    запросы не мешали друг другу.

    hunt_type: exchange (5 кр.) / crypt (1 кр.)
    created_at индексируется — фильтры today/week/month.
    """
    __tablename__ = "hunts"

    id         = Column(Integer, primary_key=True)
    user_id    = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    hunt_type  = Column(String(20), nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False,
                        server_default=func.now(), index=True)

    user = relationship("User", back_populates="hunts")


# ─────────────────────────────────────────────
# Logs
# ─────────────────────────────────────────────

class Log(Base):
    """Телеметрия ошибок от клиентов → /log_error."""
    __tablename__ = "logs"

    id         = Column(Integer, primary_key=True)
    hwid       = Column(String(16), index=True)
    event_type = Column(String(50))
    payload    = Column(Text)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False,
                        server_default=func.now(), index=True)


# ─────────────────────────────────────────────
# Broadcasts
# ─────────────────────────────────────────────

class Broadcast(Base):
    """Глобальные уведомления: админка → все боты при /check_auth."""
    __tablename__ = "broadcasts"

    id         = Column(Integer, primary_key=True)
    message    = Column(Text, nullable=False)
    is_active  = Column(Boolean, nullable=False, server_default=text('true'))
    created_at = Column(TIMESTAMP(timezone=True), nullable=False,
                        server_default=func.now())


# ─────────────────────────────────────────────
# AppSettings
# ─────────────────────────────────────────────

class AppSetting(Base):
    """
    Ключ-значение для глобальных настроек платформы.

    Стандартные ключи:
        current_version — '1.0.0'
        min_version     — '1.0.0'
        force_update    — 'false' / 'true'
    """
    __tablename__ = "app_settings"

    key        = Column(String(50), primary_key=True)
    value      = Column(Text, nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False,
                        server_default=func.now(), onupdate=func.now())


# ─────────────────────────────────────────────
# LinkCodes — HWID linking via 6-digit code
# ─────────────────────────────────────────────

class LinkCode(Base):
    __tablename__ = "link_codes"

    id         = Column(Integer, primary_key=True)
    hwid       = Column(String(16), nullable=False, index=True)
    code       = Column(String(6), nullable=False, unique=True)
    expires_at = Column(TIMESTAMP(timezone=True), nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False,
                        server_default=func.now())


# ─────────────────────────────────────────────
# HwidHistory — anti-abuse: one trial per hardware
# ─────────────────────────────────────────────

class HwidHistory(Base):
    __tablename__ = "hwid_history"

    id        = Column(Integer, primary_key=True)
    hwid      = Column(String(16), nullable=False, index=True)
    user_id   = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    linked_at = Column(TIMESTAMP(timezone=True), nullable=False,
                       server_default=func.now())


# ─────────────────────────────────────────────
# Feedback — user suggestions & ideas
# ─────────────────────────────────────────────

class Feedback(Base):
    """User-submitted suggestions stored for analysis."""
    __tablename__ = "feedback"

    id         = Column(Integer, primary_key=True)
    user_id    = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    text       = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False,
                        server_default=func.now())
    # Переписка (владелец 2026-11-07): одна ветка на пользователя, user_id — связь с обращением.
    # sender: 'user' — написал игрок, 'admin' — ответил администратор.
    # read_at: когда сообщение прочитал получатель (админ — для 'user', игрок — для 'admin').
    sender     = Column(String(8), nullable=False, server_default="user")
    read_at    = Column(TIMESTAMP(timezone=True), nullable=True)


# ─────────────────────────────────────────────
# Orders — payment records
# ─────────────────────────────────────────────

class CrashReport(Base):
    """Автоматические отчёты о падениях бота — Protocol «Silent Observer»."""
    __tablename__ = "crash_reports"

    id         = Column(Integer, primary_key=True)
    hwid       = Column(String(16), nullable=True, index=True)
    version    = Column(String(20), nullable=True)
    os_info    = Column(String(150), nullable=True)
    traceback  = Column(Text, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False,
                        server_default=func.now(), index=True)


# ─────────────────────────────────────────────
# Roy — Swarm exchange coordinate pool
# ─────────────────────────────────────────────

class RoyPool(Base):
    """
    Активные координаты бирж от участников Роя.
    TTL 20 минут — обновляется при каждом новом репорте по тем же K:X:Y.
    percent >= 90 считается выкупленной — не показывается другим.
    UniqueConstraint(kingdom, x, y) — одна живая запись на координату.
    """
    __tablename__ = "roy_pool"
    __table_args__ = (
        UniqueConstraint('kingdom', 'x', 'y', name='uq_roypool_kingdom_x_y'),
    )

    id            = Column(Integer, primary_key=True)
    kingdom       = Column(Integer, nullable=False, index=True)
    x             = Column(Integer, nullable=False)
    y             = Column(Integer, nullable=False)
    percent       = Column(Integer, nullable=False)
    reporter_hwid = Column(String(16), nullable=False, index=True)
    created_at    = Column(TIMESTAMP(timezone=True), nullable=False,
                           server_default=func.now())
    updated_at    = Column(TIMESTAMP(timezone=True), nullable=False,
                           server_default=func.now())
    expires_at    = Column(TIMESTAMP(timezone=True), nullable=False, index=True)


class RoyBalance(Base):
    """
    Накопленное время доступа к Рою (в секундах).
    +45 сек за каждые 30 сек активного сканирования (1.5x).
    """
    __tablename__ = "roy_balance"

    hwid        = Column(String(16), primary_key=True)
    balance_sec = Column(Integer, nullable=False, server_default=text('0'))
    updated_at  = Column(TIMESTAMP(timezone=True), nullable=False,
                         server_default=func.now())


class RoyKingdomStatus(Base):
    """
    Статус активности Роя по каждому Королевству.
    active_count — сколько ботов сейчас сканирует этот ГОС.
    last_seen_at — время последнего /roy/scan с этим kingdom.
    Если last_seen_at > 5 мин назад — ГОС считается неактивным (cleanup task).
    """
    __tablename__ = "roy_kingdom_status"

    kingdom      = Column(Integer, primary_key=True)
    active_count = Column(Integer, nullable=False, server_default=text('0'))
    last_seen_at = Column(TIMESTAMP(timezone=True), nullable=False,
                          server_default=func.now())


class RoyKingdomMember(Base):
    """
    Намерение охотника: в каком королевстве он будет искать биржи.
    Одна строка на hwid (PK). Без TTL — хранится постоянно до смены.
    Даёт registered_count на сайте (серый кружок).
    """
    __tablename__ = "roy_kingdom_members"

    hwid       = Column(String(16), primary_key=True)
    kingdom    = Column(Integer, nullable=False, index=True)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False,
                        server_default=func.now())


class RoyScoutFind(Base):
    """
    Находка Биржи 2.0 (Exchange Scout), выложенная на сайт в разделе РОЙ.
    x, y — позиция экрана бота в момент кадра (OCR), НЕ точные координаты биржи.
    kingdom вводит участник добровольно. Живёт SCOUT_FIND_TTL_MIN минут (roy.py).
    reporter_hwid наружу не отдаётся. Без UNIQUE: дедупликация не нужна (решение владельца).
    reporter_hwid: String(16) — тот же тип/размер, что User.hwid (models.py:65) и одноимённое
    поле RoyPool.reporter_hwid (models.py:284, образец этой модели).
    found_at — ЕДИНСТВЕННЫЙ индекс таблицы (architecture-04.md:12,14): kingdom БЕЗ индекса,
    т.к. GET /roy/scout-finds не фильтрует по kingdom — индексировать нечего, только лишняя
    запись при INSERT/DELETE.
    """
    __tablename__ = "roy_scout_finds"

    id            = Column(Integer, primary_key=True)
    kingdom       = Column(Integer, nullable=False)
    x             = Column(Integer, nullable=False)
    y             = Column(Integer, nullable=False)
    reporter_hwid = Column(String(16), nullable=False)
    found_at      = Column(TIMESTAMP(timezone=True), nullable=False,
                           server_default=func.now(), index=True)


# ─────────────────────────────────────────────
# Orders — payment records
# ─────────────────────────────────────────────

class Order(Base):
    """
    One row per payment attempt.
    status: pending → paid (or failed/expired).
    nowpayments_payment_id — ID returned by NOWPayments invoice API.
    Idempotency: webhook checks status == 'paid' before crediting.
    """
    __tablename__ = "orders"

    id                  = Column(Integer, primary_key=True)
    user_id             = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    package             = Column(String(10), nullable=False)
    usd_amount          = Column(Numeric(10, 2), nullable=False)
    credits_total       = Column(Integer, nullable=False)
    nowpayments_payment_id = Column(String(50), unique=True, nullable=True)
    status                 = Column(String(10), nullable=False, server_default=text("'pending'"))
    idempotency_key        = Column(String(36), unique=True, nullable=False)
    created_at             = Column(TIMESTAMP(timezone=True), nullable=False,
                                    server_default=func.now())

    user = relationship("User", backref="orders")


# ─────────────────────────────────────────────
# BlackSeaSale — идемпотентность фиатных продаж BlackSea
# ─────────────────────────────────────────────

class BlackSeaSale(Base):
    """
    Одна строка на УСПЕШНО начисленную продажу BlackSea.

    Стадии pending нет (в отличие от Order): заказ у нас заранее не создаётся —
    покупатель уходит на фиксированную ссылку товара, единственный сигнал это
    вебхук. Само наличие строки по sale_id и есть идемпотентность, а
    UNIQUE(sale_id) — последний рубеж при двух конкурентных вебхуках.
    """
    __tablename__ = "blacksea_sales"

    id            = Column(Integer, primary_key=True)
    sale_id       = Column(String(50), unique=True, nullable=False, index=True)
    user_id       = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    credits_total = Column(Integer, nullable=False)
    uah_amount    = Column(Numeric(10, 2), nullable=False)
    created_at    = Column(TIMESTAMP(timezone=True), nullable=False,
                           server_default=func.now())

    user = relationship("User", backref="blacksea_sales")


# ─────────────────────────────────────────────
# ClanMember — клан-ростер (Фаза 0 ERP)
# ─────────────────────────────────────────────

class ClanMember(Base):
    """
    Актуальный состав клана, собранный ботом из «Мой клан → Участники».
    PK = name (уникальное имя игрока). UPSERT при каждом сканировании.
    might — BigInteger: значения могут превышать 4 млрд (Integer max ~2.1B).
    """
    __tablename__ = "clan_members"

    name       = Column(String(100), primary_key=True)
    rank       = Column(String(20),  nullable=False)
    might      = Column(BigInteger,  nullable=True)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False,
                        server_default=func.now())


# ─────────────────────────────────────────────
# Сундуки — tenant isolation + alias dictionary
# ─────────────────────────────────────────────

class ChestCollector(Base):
    """
    Один сборщик внутри одного клана/королевства — единица тенант-изоляции.
    slug — непредсказуемый публичный идентификатор публичной страницы /chests/{slug}.
    management_token — одноразовый код приглашения РУКОВОДИТЕЛЯ (ChestManager); хозяин (user_id)
    при этом не меняется — ростер наполняет только его бот (владелец 2026-09-27).
    """
    __tablename__ = "chest_collectors"
    __table_args__ = (
        UniqueConstraint("kingdom", "clan", "user_id", name="uq_chest_collectors_tenant"),
        UniqueConstraint("kingdom", "custom_slug", name="uq_chest_collectors_kingdom_custom_slug"),
    )

    id                = Column(Integer, primary_key=True)
    kingdom           = Column(String(50),  nullable=False)
    clan              = Column(String(100), nullable=False)
    user_id           = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    slug              = Column(String(32), nullable=False, unique=True)
    pattern           = Column(String(8),  nullable=True)
    language          = Column(String(8),  nullable=True)
    management_token  = Column(String(32), nullable=True, unique=True)
    custom_slug       = Column(String(100), nullable=True)
    # номер в адресе среди таблиц с тем же адресом в королевстве: 1 — /c/229/eldorado, 2 — …/eldorado/2
    address_number    = Column(Integer, nullable=False, server_default="1")
    created_at        = Column(TIMESTAMP(timezone=True), nullable=False,
                               server_default=func.now())
    timezone_offset_minutes = Column(Integer, nullable=True)
    period_start            = Column(TIMESTAMP(timezone=True), nullable=True)
    period_end              = Column(TIMESTAMP(timezone=True), nullable=True)
    target_points           = Column(Integer, nullable=True)
    target_chests           = Column(Integer, nullable=True)   # устарело: цель теперь в quotas[slot 1]
    # До 3 квот сезона: [{"slot": 1, "name": "Склепы", "target": 200, "mode": "fixed"}, ...]
    quotas                  = Column(JSON, nullable=False, server_default=text("'[]'"))
    # «Персонализированный учёт по Герою» — один тумблер клана: {"enabled", "norm", "weights",
    # "ranges"}; NULL = выключено. Саму шкалу считает страница (web/src/lib/heroQuota.js).
    personal_scale          = Column(JSON, nullable=True)
    stopped_at              = Column(TIMESTAMP(timezone=True), nullable=True)
    # Последняя отправка сундуков из бота. Не Chest.collected_at: сырые сундуки удаляются при
    # архивации сезона, а collected_at — игровое время клиента, не момент заливки.
    last_import_at          = Column(TIMESTAMP(timezone=True), nullable=True)
    leader_canonical_name   = Column(String(200), nullable=True)
    leader_excluded_catalog_ids = Column(JSON, nullable=False, server_default=text("'[]'"))
    # Скрытые из учёта игроки (канонические имена): их сундуки остаются в базе, но не попадают
    # в сводку, историю и список «Игроки» кабинета (владелец 2026-10-24). Вернуть можно из кабинета.
    hidden_players          = Column(JSON, nullable=False, server_default=text("'[]'"))
    ancient_hidden          = Column(Boolean, nullable=False, server_default=text("false"))
    ancient_hidden_at       = Column(TIMESTAMP(timezone=True), nullable=True)
    ancient_shortfall_light_pct    = Column(Float, nullable=True)
    ancient_shortfall_medium_pct   = Column(Float, nullable=True)
    ancient_shortfall_critical_pct = Column(Float, nullable=True)



class ChestManager(Base):
    """Руководитель ростера (владелец 2026-09-27): помогает хозяину вести ЕГО ростер на сайте —
    участники, звания/войска/Герой, очки и учёт сундуков, Древний, история. Сезон, квоты сезона,
    закрытие, удаление ростера и список руководителей — только хозяину. Хозяин всегда один;
    роль постоянная, пока хозяин не уберёт или руководитель не выйдет сам."""
    __tablename__ = "chest_managers"
    __table_args__ = (
        UniqueConstraint("collector_id", "user_id", name="uq_chest_manager"),
    )

    id           = Column(Integer, primary_key=True)
    collector_id = Column(Integer, ForeignKey("chest_collectors.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    user_id      = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at   = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())

class Chest(Base):
    """
    Одна открытая сундук-запись. Уникальность по содержимому+времени защищает от
    дублей при повторной отправке одного батча после обрыва сети.
    """
    __tablename__ = "chests"
    __table_args__ = (
        UniqueConstraint("collector_id", "sender_raw", "chest_type_raw", "collected_at",
                         name="uq_chests_idempotent"),
    )

    id                    = Column(Integer, primary_key=True)
    collector_id          = Column(Integer, ForeignKey("chest_collectors.id"),
                                   nullable=False, index=True)
    chest_type_raw        = Column(String(200), nullable=False)
    chest_type_canonical  = Column(String(200), nullable=False)
    sender_raw            = Column(String(100), nullable=False)
    sender_canonical       = Column(String(100), nullable=False)
    collected_at          = Column(TIMESTAMP(timezone=True), nullable=False)
    created_at            = Column(TIMESTAMP(timezone=True), nullable=False,
                                   server_default=func.now())


class ChestSeasonHistory(Base):
    """Архив закрытого сезона сборщика сундуков — готовый снимок итогов и целей на
    момент закрытия. Не пересчитывается при будущих изменениях ChestConfiguration
    или chest_collectors.target_points/target_chests — числа зафиксированы навсегда."""
    __tablename__ = "chest_season_history"

    id                      = Column(Integer, primary_key=True)
    collector_id            = Column(Integer, ForeignKey("chest_collectors.id"),
                                     nullable=False, index=True)
    period_start            = Column(TIMESTAMP(timezone=True), nullable=False)
    period_end              = Column(TIMESTAMP(timezone=True), nullable=False)
    target_points_snapshot  = Column(Integer, nullable=True)
    target_chests_snapshot  = Column(Integer, nullable=True)
    quotas_snapshot         = Column(JSON, nullable=True)   # NULL у сезонов, закрытых до квот
    summary_json            = Column(JSON, nullable=False)
    closed_at               = Column(TIMESTAMP(timezone=True), nullable=False,
                                     server_default=func.now())


class ChestArchivedKey(Base):
    """Ключ сундука, ушедшего в архив сезона. Сырые строки удаляются при закрытии, а ключ остаётся, чтобы
    повторная отправка того же пакета не засчиталась второй раз в новом сезоне."""
    __tablename__ = "chest_archived_keys"
    __table_args__ = (
        Index("ix_chest_archived_keys_collector_collected", "collector_id", "collected_at"),
    )

    id             = Column(Integer, primary_key=True)
    collector_id   = Column(Integer, ForeignKey("chest_collectors.id", ondelete="CASCADE"), nullable=False)
    sender_raw     = Column(String(100), nullable=False)
    chest_type_raw = Column(String(200), nullable=False)
    collected_at   = Column(TIMESTAMP(timezone=True), nullable=False)
    archived_at    = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())


class PlayerAlias(Base):
    """Словарь исправлений OCR для имён игроков, отдельно на каждого сборщика."""
    __tablename__ = "player_aliases"
    __table_args__ = (
        UniqueConstraint("collector_id", "raw_name", name="uq_player_aliases_raw_name"),
    )

    id             = Column(Integer, primary_key=True)
    collector_id   = Column(Integer, ForeignKey("chest_collectors.id"),
                            nullable=False, index=True)
    raw_name       = Column(String(100), nullable=False)
    canonical_name = Column(String(100), nullable=False)


class ClanRosterEntry(Base):
    """Список участников клана из клан-чата (OCR) с ручной правкой лидером.
    raw_name — как распознал OCR, canonical_name — правильное имя.
    Привязан к коллектору (клан-чат = источник для одного клана)."""
    __tablename__ = "clan_roster"
    __table_args__ = (
        UniqueConstraint("collector_id", "raw_name", name="uq_clan_roster_raw_name"),
    )

    id             = Column(Integer, primary_key=True)
    collector_id   = Column(Integer, ForeignKey("chest_collectors.id"),
                            nullable=False, index=True)
    raw_name       = Column(String(100), nullable=False)
    canonical_name = Column(String(100), nullable=False)


class PlayerProfile(Base):
    """Звание и состав войск игрока — один профиль на (collector, canonical_name).
    Источников два: лидер правит в кабинете, игрок — на публичной странице.
    Лидерский dashboard-сейв авторитетен (delete+insert весь список),
    публичный upsert — select+update/insert одной строки."""
    __tablename__ = "player_profiles"
    __table_args__ = (
        UniqueConstraint("collector_id", "canonical_name", name="uq_player_profile"),
    )

    id             = Column(Integer, primary_key=True)
    collector_id   = Column(Integer, ForeignKey("chest_collectors.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    canonical_name = Column(String(100), nullable=False)
    rank           = Column(String(20), nullable=True)
    troop_level    = Column(String(20), nullable=True)
    # Уровень Героя (1..999) — задел для квоты EM: цель будет зависеть от войск и Героя.
    hero_level     = Column(Integer, nullable=True)
    updated_at     = Column(TIMESTAMP(timezone=True), nullable=False,
                            server_default=func.now())


class ChestTypeAlias(Base):
    """Словарь маппинга сырого OCR-текста на официальный catalog_id, отдельно на каждого
    сборщика. Очки/кастомное имя/включение в подсчёт — в ChestConfiguration, не здесь."""
    __tablename__ = "chest_type_aliases"
    __table_args__ = (
        UniqueConstraint("collector_id", "raw_type", name="uq_chest_type_aliases_raw_type"),
    )

    id             = Column(Integer, primary_key=True)
    collector_id   = Column(Integer, ForeignKey("chest_collectors.id"),
                            nullable=False, index=True)
    raw_type       = Column(String(200), nullable=False)
    catalog_id     = Column(String(200), nullable=False)


class ChestConfiguration(Base):
    """Per-collector настройка одного официального сундука: свои очки, своё имя, входит ли
    в подсчёт клана. Заменяет глобальный ChestTypeCatalog как источник очков в summary."""
    __tablename__ = "chest_configurations"
    __table_args__ = (
        UniqueConstraint("collector_id", "catalog_id", name="uq_chest_config_collector_catalog"),
        # Несколько квот (2026-09-26): сундук — не более одной квоты, и квота ⇒ «в учёте».
        CheckConstraint("quota_slot IS NULL OR quota_slot IN (1, 2, 3)", name="ck_chest_config_quota_slot"),
        CheckConstraint("quota_slot IS NULL OR is_in_pattern", name="ck_chest_config_slot_in_account"),
    )

    id            = Column(Integer, primary_key=True)
    collector_id  = Column(Integer, ForeignKey("chest_collectors.id"),
                           nullable=False, index=True)
    catalog_id    = Column(String(200), nullable=False)
    custom_name   = Column(String(200), nullable=True)
    points        = Column(Integer, nullable=False, server_default=text("0"))
    is_in_pattern = Column(Boolean, nullable=False, server_default=text("false"))
    # Номер квоты сундука (1..3) или NULL; заменяет counts_toward_quota (колонка оставлена для отката).
    quota_slot    = Column(Integer, nullable=True)
    counts_toward_quota = Column(Boolean, nullable=False, server_default=text("false"))


class ChestSharedPreset(Base):
    """Пресет учёта сундуков целиком (владелец 2026-12-16): копия методики клана — сундуки в учёте, очки, квоты,
    цель, «Пульт». К ростеру не привязан: удаление клана пресет не трогает."""
    __tablename__ = "chest_shared_presets"
    __table_args__ = (
        UniqueConstraint("user_id", "name", name="uq_chest_shared_presets_user_name"),
    )

    id         = Column(Integer, primary_key=True)
    user_id    = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name       = Column(String(60), nullable=False)
    data       = Column(JSON, nullable=False)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())


class ChestTypeCatalog(Base):
    """Глобальная таблица очков: один сундук стоит разное количество очков в разных
    паттернах, общая для всех кланов (не per-collector)."""
    __tablename__ = "chest_type_catalog"
    __table_args__ = (
        UniqueConstraint("canonical_type", "pattern", name="uq_chest_catalog_type_pattern"),
    )

    id             = Column(Integer, primary_key=True)
    canonical_type = Column(String(200), nullable=False)
    pattern        = Column(String(8),   nullable=False)
    points         = Column(Integer,     nullable=False)


class ChestLocalization(Base):
    """Глобальная таблица переводов: одна запись на (сундук, язык), общая для всех
    кланов на этом языке (не per-collector)."""
    __tablename__ = "chest_localizations"
    __table_args__ = (
        UniqueConstraint("canonical_type", "language", name="uq_chest_localizations_type_lang"),
    )

    id             = Column(Integer, primary_key=True)
    canonical_type = Column(String(200), nullable=False)
    language       = Column(String(8),   nullable=False)
    display_text   = Column(String(200), nullable=False)


class ChestCatalogReference(Base):
    """Полный эталонный список всех известных в игре типов сундуков (canonical_id),
    общий для всех кланов. Единственный источник для дропдауна выбора сундука в личном
    кабинете — независимо от того, заведены ли для сундука очки/перевод."""
    __tablename__ = "chest_catalog_reference"

    id         = Column(Integer, primary_key=True)
    catalog_id = Column(String(200), nullable=False, unique=True)


class AncientRoster(Base):
    """Один игрок клана в текущем ростере «Древнего» — полностью перезаписывается
    каждым импортом турнира, кроме troop_level (ручной ввод лидера, переживает
    реимпорт для оставшихся игроков, удаляется вместе со строкой для выпавших)."""
    __tablename__ = "ancient_roster"
    __table_args__ = (
        UniqueConstraint("collector_id", "player_name", name="uq_ancient_roster_player"),
    )

    id                 = Column(Integer, primary_key=True)
    collector_id       = Column(Integer, ForeignKey("chest_collectors.id"),
                                nullable=False, index=True)
    player_name        = Column(String(100), nullable=False)
    raw_ocr_name       = Column(String(200), nullable=True)
    place              = Column(Integer, nullable=True)
    points             = Column(BigInteger, nullable=True)
    troop_level        = Column(String(20), nullable=True)
    source             = Column(String(8), nullable=False, server_default=text("'ocr'"))
    manual_expires_at  = Column(TIMESTAMP(timezone=True), nullable=True)
    rank               = Column(String(20), nullable=True)
    updated_at        = Column(TIMESTAMP(timezone=True), nullable=False,
                               server_default=func.now())


class AncientCalculation(Base):
    """История расчётов калькулятора «Древний» — максимум 5 на collector_id, старая
    запись удаляется при вставке 6-й. Пишется только по кнопке «Рассчитать»."""
    __tablename__ = "ancient_calculations"

    id                    = Column(Integer, primary_key=True)
    collector_id          = Column(Integer, ForeignKey("chest_collectors.id"),
                                   nullable=False, index=True)
    computed_at           = Column(TIMESTAMP(timezone=True), nullable=False,
                                   server_default=func.now())
    strategy              = Column(String(1), nullable=False)
    clan_preset           = Column(String(8), nullable=True)
    summon_levels         = Column(JSON, nullable=False)
    amplification_coef    = Column(Float, nullable=False)
    officer_count         = Column(Integer, nullable=True)
    veteran_count         = Column(Integer, nullable=True)
    total_quota_millions  = Column(Float, nullable=False)
    result_json           = Column(JSON, nullable=False)


class AncientNameMapping(Base):
    __tablename__ = "ancient_name_mappings"
    __table_args__ = (
        UniqueConstraint("collector_id", "raw_ocr_name",
                         name="uq_ancient_name_mapping"),
        Index("ix_ancient_name_mappings_lookup", "collector_id", "raw_ocr_name"),
    )
    id             = Column(Integer, primary_key=True)
    collector_id   = Column(Integer, ForeignKey("chest_collectors.id", ondelete="CASCADE"),
                            nullable=False)
    raw_ocr_name   = Column(String(200), nullable=False)
    canonical_name = Column(String(200), nullable=False)
    confirmed      = Column(Boolean, nullable=False, server_default="false")
    created_at     = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
    updated_at     = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now(),
                            onupdate=func.now())


class AncientInviteCode(Base):
    __tablename__ = "ancient_invite_codes"
    __table_args__ = (
        UniqueConstraint("code", name="uq_ancient_invite_code"),
        Index("ix_ancient_invite_codes_collector", "collector_id"),
    )
    id               = Column(Integer, primary_key=True)
    collector_id     = Column(Integer, ForeignKey("chest_collectors.id", ondelete="CASCADE"),
                              nullable=False)
    code             = Column(String(64), nullable=False)
    created_at       = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
    expires_at       = Column(TIMESTAMP(timezone=True), nullable=False)
    used_at          = Column(TIMESTAMP(timezone=True), nullable=True)
    used_by_user_id  = Column(Integer, ForeignKey("users.id"), nullable=True)


class AncientEditor(Base):
    __tablename__ = "ancient_editors"
    __table_args__ = (
        UniqueConstraint("collector_id", "user_id", name="uq_ancient_editor"),
        Index("ix_ancient_editors_user", "user_id"),
    )
    id           = Column(Integer, primary_key=True)
    collector_id = Column(Integer, ForeignKey("chest_collectors.id", ondelete="CASCADE"),
                          nullable=False)
    user_id      = Column(Integer, ForeignKey("users.id"), nullable=False)
    granted_at   = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
    expires_at   = Column(TIMESTAMP(timezone=True), nullable=False)


class GoogleDriveToken(Base):
    """Доступ сервера к Google Drive владельца (только файлы, созданные приложением) — для отчётов
    сезона в Google-таблицу. Одна строка: подключение заново заменяет ключ."""
    __tablename__ = "google_drive_tokens"

    id            = Column(Integer, primary_key=True)
    email         = Column(String(255), nullable=True)
    refresh_token = Column(Text, nullable=False)
    created_at    = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
