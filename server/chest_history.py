"""
chest_history.py — Архив закрытых сезонов сундуков.

Авто-цикл: каждый chest_collectors с заданным period_end проверяется
независимо (не общий таймер для всех кланов). Когда "время клана"
(utcnow() + timezone_offset_minutes) переваливает за period_end — сезон
архивируется (готовый summary_json + снимок целей) в chest_season_history,
сырые Chest-строки за период удаляются, и сразу открывается новый период
той же длительности.

Сравнение буквальное (naive), без повторного TZ-сдвига — period_end хранится
как буквальные цифры с клиента (как и Chest.collected_at), не настоящий UTC.
См. ANTI-PATTERNS.md "Время на публичной странице сундуков" — тот же класс
бага воспроизводится здесь, если сравнивать через aware datetime.

Отдельный суточный тик удаляет записи chest_season_history старше
RETENTION_DAYS (3 месяца), считая от closed_at (момент архивации), не от
period_end.
"""
import asyncio

from error_alerts import supervised_loop
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from chest_summary import enrich_with_profiles, pivot_summary, query_summary_rows, quota_slots_of, report_bounds, season_conditions, targets_of
from database import AsyncSessionLocal
from models import (
    AncientCalculation, AncientEditor, AncientInviteCode, AncientNameMapping,
    AncientRoster, Chest, ChestArchivedKey, ChestCollector, ChestConfiguration, ChestManager,
    ChestSeasonHistory, ChestTypeAlias, ClanRosterEntry, PlayerAlias, PlayerProfile,
)

ARCHIVE_MAX_SLEEP_SEC        = 3600   # предохранитель: будильник перечитывает БД не реже раза в час
ARCHIVE_ALARM_MARGIN_SEC     = 2      # будим чуть ПОСЛЕ конца сезона, чтобы is_due точно был True
MAX_CATCHUP_PERIODS          = 60     # предохранитель от бесконечного цикла догона просроченных периодов
LATE_START_WINDOW            = timedelta(days=1)   # позже этого после начала отчёта прошлое не архивируется
RETENTION_DAYS               = 90     # 3 месяца хранения истории
RETENTION_TICK_SEC           = 86400  # раз в сутки
INACTIVE_COLLECTOR_DAYS      = 90     # клан удаляется через 90 дней без заливок сундуков

logger = logging.getLogger(__name__)

_archive_task:            asyncio.Task | None = None
_retention_task:          asyncio.Task | None = None
_inactive_retention_task: asyncio.Task | None = None


def _clan_now(timezone_offset_minutes: int | None) -> datetime:
    return datetime.utcnow() + timedelta(minutes=timezone_offset_minutes or 0)


def _strip_tz(dt: datetime) -> datetime:
    return dt.replace(tzinfo=None) if dt.tzinfo else dt


_archive_wake: asyncio.Event | None = None


def poke_archive() -> None:
    """Сообщить будильнику, что настройки сезона изменились — он пересчитает ближайший конец сезона."""
    if _archive_wake is not None:
        _archive_wake.set()


async def seconds_until_next_close(db: AsyncSession) -> float:
    """Через сколько секунд закончится ближайший сезон любого клана (не больше ARCHIVE_MAX_SLEEP_SEC).
    Один лёгкий SELECT на пробуждение; конец сезона — буквальные цифры времени клана, поэтому
    момент в UTC = period_end − timezone_offset (так же, как в is_due)."""
    rows = (await db.execute(
        select(ChestCollector.period_start, ChestCollector.period_end, ChestCollector.timezone_offset_minutes)
        .where(ChestCollector.period_end.is_not(None), ChestCollector.period_start.is_not(None))
    )).all()
    now = datetime.utcnow()
    best = float(ARCHIVE_MAX_SLEEP_SEC)
    for period_start, period_end, tz_offset in rows:
        offset = timedelta(minutes=tz_offset or 0)
        due_utc = _strip_tz(period_end) - offset
        best = min(best, (due_utc - now).total_seconds() + ARCHIVE_ALARM_MARGIN_SEC)
        starts_utc = _strip_tz(period_start) - offset
        if starts_utc > now:   # начало отчёта тоже событие: полученное до него уходит в свой период
            best = min(best, (starts_utc - now).total_seconds() + ARCHIVE_ALARM_MARGIN_SEC)
    return max(best, 1.0)


async def _sleep_or_wake(delay: float) -> None:
    global _archive_wake
    if _archive_wake is None:
        _archive_wake = asyncio.Event()
    try:
        await asyncio.wait_for(_archive_wake.wait(), timeout=delay)
    except asyncio.TimeoutError:
        pass


async def _wait_for_next_close() -> None:
    """Будильник: спим до ближайшего конца сезона; смена настроек (poke_archive) будит раньше."""
    global _archive_wake
    if _archive_wake is None:
        _archive_wake = asyncio.Event()
    # clear ДО чтения БД: poke, пришедший во время расчёта, не потеряется (после commit настроек)
    _archive_wake.clear()
    try:
        async with AsyncSessionLocal() as db:
            delay = await seconds_until_next_close(db)
    except Exception:  # noqa: BLE001
        logger.exception("chest_history: alarm calc failed, fallback sleep")
        delay = ARCHIVE_MAX_SLEEP_SEC
    await _sleep_or_wake(delay)


def is_due(collector: ChestCollector) -> bool:
    if collector.period_end is None or collector.period_start is None:
        return False
    return _clan_now(collector.timezone_offset_minutes) >= _strip_tz(collector.period_end)


async def remove_archived_chests(db: AsyncSession, collector_id: int, in_season: list) -> None:
    """Убирает сырые строки закрытого сезона, оставляя их ключи — защита от двойного счёта при повторной отправке."""
    where = (Chest.collector_id == collector_id, *in_season)
    await db.execute(insert(ChestArchivedKey).from_select(
        ["collector_id", "sender_raw", "chest_type_raw", "collected_at"],
        select(Chest.collector_id, Chest.sender_raw, Chest.chest_type_raw, Chest.collected_at).where(*where),
    ))
    # без пересчёта объектов в памяти: сравнение дат в Python ломается на смеси naive/aware
    await db.execute(delete(Chest).where(*where).execution_options(synchronize_session=False))


async def _store_season(db: AsyncSession, collector: ChestCollector, period_start, period_end,
                        in_season: list, closed_at) -> None:
    """Снимок итогов в историю и уборка вошедших в него сундуков."""
    rows = await query_summary_rows(db, collector, conditions=in_season)
    summary = pivot_summary(
        collector.kingdom, collector.clan, rows,
        leader_name=collector.leader_canonical_name,
        leader_excluded=frozenset(collector.leader_excluded_catalog_ids or []),
        quota_slots=quota_slots_of(collector.quotas),
    )
    await enrich_with_profiles(db, collector.id, summary, collector.quotas)

    db.add(ChestSeasonHistory(
        collector_id=collector.id,
        period_start=period_start,
        period_end=period_end,
        target_points_snapshot=collector.target_points,
        target_chests_snapshot=collector.target_chests,
        quotas_snapshot=list(collector.quotas or []),
        summary_json=summary,
        closed_at=closed_at,   # отсюда начинается следующий учёт — без щели и без двойного счёта
    ))
    await remove_archived_chests(db, collector.id, in_season)


async def archive_one(db: AsyncSession, collector: ChestCollector) -> None:
    period_start = collector.period_start
    period_end = collector.period_end
    duration = period_end - period_start
    # Конец сезона по часам сервера: полученное до него — в этот архив, после — в следующий сезон
    # (в том числе при догоне просроченных периодов после простоя).
    boundary = _strip_tz(period_end) - timedelta(minutes=collector.timezone_offset_minutes or 0)
    boundary = min(boundary, datetime.utcnow()).replace(tzinfo=timezone.utc)
    in_season = await season_conditions(db, collector, until=boundary)
    await _store_season(db, collector, period_start, period_end, in_season, boundary)
    collector.period_start = period_end
    collector.period_end = period_end + duration


async def archive_before_start(db: AsyncSession, collector: ChestCollector) -> bool:
    """Начался отчёт, выставленный вручную: всё полученное сервером до его начала остаётся в своём периоде —
    уходит в историю отдельной записью. Только вблизи самого начала: давно идущие сезоны не перекраиваются."""
    if collector.period_start is None or collector.period_end is None:
        return False
    opened, auto, last_closed = await report_bounds(db, collector)
    if auto or not (opened <= datetime.now(timezone.utc) < opened + LATE_START_WINDOW):
        return False
    before = [Chest.created_at < opened]
    if last_closed is not None:
        before.append(Chest.created_at >= last_closed)
    first = (await db.execute(
        select(func.min(Chest.created_at)).where(Chest.collector_id == collector.id, *before)
    )).scalar_one_or_none()
    if first is None:
        return False
    first_in_clan_time = first + timedelta(minutes=collector.timezone_offset_minutes or 0)
    await _store_season(db, collector, first_in_clan_time, collector.period_start, before, opened)
    return True


async def run_archive_tick(db: AsyncSession) -> int:
    """Проходит по всем коллекторам с заданным period_end, архивирует просроченные.
    Возвращает количество заархивированных сезонов."""
    collector_ids = (await db.execute(
        select(ChestCollector.id).where(ChestCollector.period_end.is_not(None))
    )).scalars().all()
    archived = 0
    for collector_id in collector_ids:
        try:
            # читаем каждый клан заново: откат после сбоя обесценивает уже загруженные объекты
            collector = await db.get(ChestCollector, collector_id, populate_existing=True)
            moved = await archive_before_start(db, collector)
            await db.commit()   # и закрывает транзакцию чтения: откат ниже не трогает чужие объекты
            archived += int(moved)
        except Exception:
            await db.rollback()
            logger.exception("chest_history: archive_before_start failed for collector_id=%s", collector_id)
            continue
        try:
            if not is_due(collector):
                continue
            # Догон: если просрочено несколько периодов (простой сервера), закрываем все, чтобы новый сезон
            # встал в будущее с той же длительностью.
            for _ in range(MAX_CATCHUP_PERIODS):
                # длительность ≤ 0 (кривые данные) не сдвигает период вперёд — повтор бессмыслен, ровно один шаг
                positive = collector.period_end > collector.period_start
                await archive_one(db, collector)
                await db.commit()
                archived += 1
                if not positive or not is_due(collector):
                    break
        except Exception:
            await db.rollback()
            logger.exception(
                "chest_history: archive_one failed for collector_id=%s, skipping",
                collector_id,
            )
    return archived


async def run_retention_tick(db: AsyncSession) -> int:
    cutoff = datetime.utcnow() - timedelta(days=RETENTION_DAYS)
    result = await db.execute(
        delete(ChestSeasonHistory).where(ChestSeasonHistory.closed_at < cutoff)
    )
    await db.execute(delete(ChestArchivedKey).where(ChestArchivedKey.archived_at < cutoff))
    await db.commit()
    return result.rowcount or 0


# Все таблицы с collector_id. Один список на ручное удаление и автоудаление: clan_roster на проде
# без ON DELETE CASCADE, и его пропуск в одной из копий списка ронял удаление клана навсегда.
_COLLECTOR_CHILD_MODELS = (
    Chest, ChestArchivedKey, ChestTypeAlias, ChestConfiguration, PlayerAlias, ClanRosterEntry, PlayerProfile,
    ChestSeasonHistory, AncientRoster, AncientCalculation, AncientNameMapping, AncientEditor,
    AncientInviteCode, ChestManager,
)


async def purge_collector(db: AsyncSession, collector_id: int) -> None:
    """Удаляет клан со всеми связанными записями. Не коммитит — это делает вызывающий."""
    for model in _COLLECTOR_CHILD_MODELS:
        await db.execute(delete(model).where(model.collector_id == collector_id))
    await db.execute(delete(ChestCollector).where(ChestCollector.id == collector_id))


async def run_inactive_collector_tick(db: AsyncSession) -> int:
    """Удаляет кланы без заливок сундуков дольше INACTIVE_COLLECTOR_DAYS — идёт сезон или на
    паузе, не важно; ни разу не заливавшие считаются от создания (владелец 2026-09-28)."""
    cutoff = datetime.utcnow() - timedelta(days=INACTIVE_COLLECTOR_DAYS)
    collector_ids = (await db.execute(
        select(ChestCollector.id).where(
            func.coalesce(ChestCollector.last_import_at, ChestCollector.created_at) < cutoff,
        )
    )).scalars().all()
    deleted = 0
    for cid in collector_ids:
        try:
            await purge_collector(db, cid)
            await db.commit()
            deleted += 1
        except Exception:
            await db.rollback()
            logger.exception(
                "chest_history: inactive_collector_tick failed for collector_id=%s, skipping", cid,
            )
    return deleted


async def build_history_list(db: AsyncSession, collector_id: int) -> list[dict]:
    rows = (await db.execute(
        select(ChestSeasonHistory)
        .where(ChestSeasonHistory.collector_id == collector_id)
        .order_by(ChestSeasonHistory.period_end.desc())
    )).scalars().all()
    return [
        {
            "id": r.id,
            "period_start": r.period_start.isoformat(),
            "period_end": r.period_end.isoformat(),
            "total_points": r.summary_json.get("totals", {}).get("total_points", 0),
        }
        for r in rows
    ]


async def build_history_detail(db: AsyncSession, collector_id: int,
                               season_id: int) -> dict | None:
    season = (await db.execute(
        select(ChestSeasonHistory).where(
            ChestSeasonHistory.id == season_id,
            ChestSeasonHistory.collector_id == collector_id,
        )
    )).scalar_one_or_none()
    if not season:
        return None
    result = dict(season.summary_json)
    result["period_start"] = season.period_start.isoformat()
    result["period_end"] = season.period_end.isoformat()
    if season.quotas_snapshot is None:
        # сезон закрыт до появления квот — старый формат, сайт покажет один столбец
        result["targets"] = {"points": season.target_points_snapshot,
                             "chests": season.target_chests_snapshot}
    else:
        result["targets"] = targets_of(season.target_points_snapshot, season.quotas_snapshot)
    return result


def ensure_background_tasks() -> None:
    """Запускается раз за жизнь процесса из main.py при старте приложения."""
    global _archive_task, _retention_task, _inactive_retention_task
    if _archive_task is None or _archive_task.done():
        _archive_task = asyncio.create_task(_archive_loop())
    if _retention_task is None or _retention_task.done():
        _retention_task = asyncio.create_task(_retention_loop())
    if _inactive_retention_task is None or _inactive_retention_task.done():
        _inactive_retention_task = asyncio.create_task(_inactive_collector_retention_loop())


async def _archive_loop() -> None:
    async def tick() -> None:
        async with AsyncSessionLocal() as db:
            await run_archive_tick(db)
    await supervised_loop("chest_history.archive", ARCHIVE_MAX_SLEEP_SEC, tick,
                          run_first=True, waiter=_wait_for_next_close)


async def _retention_loop() -> None:
    async def tick() -> None:
        async with AsyncSessionLocal() as db:
            await run_retention_tick(db)
    await supervised_loop("chest_history.retention", RETENTION_TICK_SEC, tick)


async def _inactive_collector_retention_loop() -> None:
    async def tick() -> None:
        async with AsyncSessionLocal() as db:
            await run_inactive_collector_tick(db)
    await supervised_loop("chest_history.inactive_collectors", RETENTION_TICK_SEC, tick)
