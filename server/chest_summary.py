"""
chest_summary.py — shared pivot/query logic for chest summaries.

Used by both the live GET /chests/summary/{slug} endpoint (chests.py) and the
season archiver (chest_history.py). Lives in its own module — neither of those
two may import from the other without creating a circular import, since
chests.py needs chest_history.py's history endpoints helpers and
chest_history.py needs this module's summary-building logic.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import Integer, and_, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models import (
    Chest, ChestConfiguration, ChestCollector, ChestLocalization, ChestSeasonHistory, ChestTypeAlias,
    PlayerAlias,
)


def pivot_summary(kingdom: str, clan: str, rows, *,
                  leader_name: str | None = None,
                  leader_excluded: frozenset = frozenset(),
                  quota_slots: frozenset = frozenset({1})) -> dict:
    """rows: iterable of (sender, chest_type_en, display_name, points_per_unit,
    counts_toward_quota, is_in_pattern, count).

    is_in_pattern gates whether a chest type counts toward the clan tally at all —
    types never configured (is_in_pattern NULL from the LEFT JOIN) or explicitly
    marked out of pattern are skipped entirely: no column, no totals, no grand_total.

    chest_type_en is used as the internal dedup/grouping key (stable, language-
    independent) — display_name is only substituted in at the very end, so two
    different chest types that happen to share an identical translation can never be
    merged into one row by mistake.

    leader_name / leader_excluded: when a collector marks certain catalog IDs as
    excluded for the clan leader, those chest types still count toward clan totals
    and grand_total (the raw numbers are real) but are stripped from the leader's
    per_player row and point tally so they don't distort the ranking table.
    """
    chest_type_order: list[str] = []
    seen_types = set()
    display_names: dict[str, str] = {}
    type_slot: dict[str, int] = {}   # квота типа — для порядка столбцов
    type_points: dict[str, int] = {}  # очки клана за тип — запасной вес квоты hero_points
    per_player: dict[str, dict[str, int]] = {}
    player_points: dict[str, int] = {}
    # Квоты (2026-09-26): слот конфига засчитывается, только если такая квота есть у
    # коллектора (quota_slots) — сундук удалённой квоты остаётся в очках, но не в столбцах.
    player_quota: dict[str, dict[int, int]] = {}
    totals: dict[str, int] = {}
    grand_total = 0
    total_points = 0

    for sender, chest_type_en, display_name, points, quota_slot, is_in_pattern, count in rows:
        if not is_in_pattern:
            continue
        if quota_slot and int(quota_slot) in quota_slots:
            type_slot[chest_type_en] = int(quota_slot)
        type_points[chest_type_en] = points or 0
        if leader_name and sender == leader_name and chest_type_en in leader_excluded:
            # Excluded from leader score but still tracked in clan totals
            grand_total += count
            totals[chest_type_en] = totals.get(chest_type_en, 0) + count
            if chest_type_en not in seen_types:
                seen_types.add(chest_type_en)
                chest_type_order.append(chest_type_en)
                display_names[chest_type_en] = display_name
            continue
        if chest_type_en not in seen_types:
            seen_types.add(chest_type_en)
            chest_type_order.append(chest_type_en)
            display_names[chest_type_en] = display_name
        per_player.setdefault(sender, {})
        per_player[sender][chest_type_en] = per_player[sender].get(chest_type_en, 0) + count
        player_points[sender] = player_points.get(sender, 0) + count * (points or 0)
        slot = int(quota_slot) if quota_slot else None
        if slot in quota_slots:
            q = player_quota.setdefault(sender, {})
            q[slot] = q.get(slot, 0) + count
        totals[chest_type_en] = totals.get(chest_type_en, 0) + count
        grand_total += count
        total_points += count * (points or 0)

    # Владелец 2026-09-28: сундуки квоты 1, потом 2, потом 3, потом просто «в учёте»;
    # внутри группы — по количеству, как раньше.
    chest_type_order_sorted = sorted(
        seen_types, key=lambda t: (type_slot.get(t, 99), -totals[t], display_names[t])
    )
    chest_types = [display_names[t] for t in chest_type_order_sorted]
    players = []
    for sender, counts_by_en in per_player.items():
        counts = {display_names[t]: c for t, c in counts_by_en.items()}
        players.append({
            "name": sender,
            "counts": counts,
            "total": sum(counts_by_en.values()),
            "points": player_points[sender],
            "quotas": {str(s): player_quota.get(sender, {}).get(s, 0) for s in sorted(quota_slots)},
            # совместимость со старым сайтом/архивом: один столбец = квота 1
            "quota_chests": player_quota.get(sender, {}).get(1, 0),
        })
    players.sort(key=lambda p: (-p["points"], p["name"]))

    totals_out = {display_names[t]: c for t, c in totals.items()}
    totals_out["grand_total"] = grand_total
    totals_out["total_points"] = total_points

    return {
        "kingdom": kingdom,
        "clan": clan,
        "chest_types": chest_types,
        # id каталога и очки клана по отображаемому имени: по ним страница считает «Общий учёт
        # по Герою» (веса шкалы привязаны к id, столбцы — к локализованному имени)
        "chest_type_meta": {display_names[t]: {"id": t, "points": type_points.get(t, 0), "slot": type_slot.get(t)}
                            for t in chest_type_order_sorted},
        "players": players,
        "totals": totals_out,
    }


def _aware(d: datetime) -> datetime:
    """naive — это UTC (тестовая SQLite); боевой PostgreSQL отдаёт aware."""
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


async def report_bounds(db: AsyncSession, collector: ChestCollector):
    """(opened, auto, last_closed) для сезона с заданным началом. opened — начало по часам сервера; auto — сезон
    начат ровно там, где сервер закончил прошлый; last_closed — когда сервер последний раз закрыл учёт."""
    start = collector.period_start
    last_closed, same_end = (await db.execute(
        select(func.max(ChestSeasonHistory.closed_at),
               func.max(case((ChestSeasonHistory.period_end == start, ChestSeasonHistory.closed_at))))
        .where(ChestSeasonHistory.collector_id == collector.id)
    )).one()
    auto = same_end is not None
    if auto:
        opened = same_end if isinstance(same_end, datetime) else datetime.fromisoformat(same_end)
    else:   # сезон выставлен вручную: переводим его начало из пояса клана в UTC
        opened = start - timedelta(minutes=collector.timezone_offset_minutes or 0)
    return _aware(opened), auto, (_aware(last_closed) if last_closed else None)


async def season_conditions(db: AsyncSession, collector: ChestCollector, *, until=None) -> list:
    """Условия WHERE «сундук принадлежит открытому учёту» — одни для таблиц, кабинета и архива.

    Время линейное (владелец 2026-11-28): когда выложил, тогда и появилось. Пока сервер не закрыл учёт, всё
    полученное идёт в него. Часы ПК бота (collected_at) расходятся с поясом клана, поэтому засчитывается и всё,
    что сервер ПОЛУЧИЛ после открытия сезона (created_at), и собранное не раньше начала (сезон, выставленный
    вручную без закрытия прошлого). Начало отчёта ещё впереди — показывается всё полученное после прошлого
    закрытия; в момент начала это уходит в архив (chest_history.archive_before_start). until — конец сезона по
    часам сервера, нужен только при архивации."""
    conditions = []
    start = collector.period_start
    if start is not None:
        opened, _, last_closed = await report_bounds(db, collector)
        if opened > datetime.now(timezone.utc):
            if last_closed is not None:
                conditions.append(Chest.created_at >= last_closed)
        else:
            conditions.append(or_(Chest.collected_at >= start, Chest.created_at >= opened))
    if until is not None:
        conditions.append(Chest.created_at < _aware(until))
    return conditions


STALE_PLAYER_DAYS = 7


async def stale_player_names(db: AsyncSession, collector: ChestCollector,
                             days: int = STALE_PLAYER_DAYS) -> set:
    """Канонические имена игроков, у которых последний сундук старше `days` дней (владелец 2026-11-01:
    люди приходят и уходят, за всеми следить нельзя). Не удаление — имя вернётся с новым сундуком.
    Отсчёт — от последнего сундука клана: заливок не было — не скрывается никто. Если задан текущий
    сезон, точка отсчёта не раньше его начала (в таблице сезона только его сундуки). Имена из словаря,
    у которых в базе сундуков нет совсем (сезон ушёл в историю, имя осталось), тоже скрываются — иначе
    список кабинета разрастается именами прошлых сезонов (ELDORADO: 131 имя против 68 на странице).
    Клан без единого сундука не скрывается целиком: новый ростер собирают вручную до первой заливки."""
    sender_expr = func.coalesce(PlayerAlias.canonical_name, Chest.sender_raw)
    rows = (await db.execute(
        select(sender_expr, func.max(Chest.collected_at))
        .select_from(Chest)
        .outerjoin(PlayerAlias, and_(PlayerAlias.collector_id == Chest.collector_id,
                                     PlayerAlias.raw_name == Chest.sender_raw))
        .where(Chest.collector_id == collector.id)
        .group_by(sender_expr)
    )).all()
    lasts = {name: _aware(last) for name, last in rows if last is not None}
    if not lasts:
        return set()
    # Отсчёт от последнего сундука клана, а не от «сегодня» (владелец 2026-11-01): если бот неделю
    # не заливал, таблица не пустеет — скрываются только отставшие от самых свежих игроков.
    reference = min(max(lasts.values()), datetime.now(timezone.utc))
    cutoff = reference - timedelta(days=days)
    stale = {name for name, last in lasts.items() if last < cutoff}
    if collector.period_start is not None:   # в таблице сезона только его сундуки — как и в списке кабинета
        in_season = set((await db.execute(
            select(sender_expr)
            .select_from(Chest)
            .outerjoin(PlayerAlias, and_(PlayerAlias.collector_id == Chest.collector_id,
                                         PlayerAlias.raw_name == Chest.sender_raw))
            .where(Chest.collector_id == collector.id, *await season_conditions(db, collector))
            .distinct()
        )).scalars().all())
        stale |= set(lasts) - in_season
    alias_names = (await db.execute(
        select(PlayerAlias.canonical_name).where(PlayerAlias.collector_id == collector.id).distinct()
    )).scalars().all()
    stale |= {n for n in alias_names if n and n not in lasts}
    return stale


async def query_summary_rows(db: AsyncSession, collector: ChestCollector, *,
                             until=None, conditions=None, hide_stale: bool = False):
    sender_expr = func.coalesce(PlayerAlias.canonical_name, Chest.sender_raw)
    chest_type_expr = func.coalesce(ChestTypeAlias.catalog_id, Chest.chest_type_raw)
    display_expr = func.coalesce(ChestConfiguration.custom_name,
                                 ChestLocalization.display_text, chest_type_expr)

    rows_query = (
        select(sender_expr, chest_type_expr, display_expr,
               func.max(ChestConfiguration.points).label("points"),
               func.max(ChestConfiguration.quota_slot).label("quota_slot"),
               func.max(cast(ChestConfiguration.is_in_pattern, Integer)).label("is_in_pattern"),
               func.count())
        .select_from(Chest)
        .outerjoin(
            PlayerAlias,
            and_(PlayerAlias.collector_id == Chest.collector_id,
                 PlayerAlias.raw_name == Chest.sender_raw),
        )
        .outerjoin(
            ChestTypeAlias,
            and_(ChestTypeAlias.collector_id == Chest.collector_id,
                 ChestTypeAlias.raw_type == Chest.chest_type_raw),
        )
        .outerjoin(
            ChestConfiguration,
            and_(ChestConfiguration.collector_id == Chest.collector_id,
                 ChestConfiguration.catalog_id == chest_type_expr),
        )
        .outerjoin(
            ChestLocalization,
            and_(ChestLocalization.canonical_type == chest_type_expr,
                 ChestLocalization.language == collector.language),
        )
        .where(Chest.collector_id == collector.id)
    )
    if conditions is None:
        conditions = await season_conditions(db, collector, until=until)
    rows_query = rows_query.where(*conditions)

    rows_query = rows_query.group_by(sender_expr, chest_type_expr, display_expr)
    rows = (await db.execute(rows_query)).all()
    hidden = set(collector.hidden_players or [])
    if hide_stale:   # только живая публичная сводка: архивы и снимки сезонов остаются полными
        hidden |= await stale_player_names(db, collector)
    # строка = (игрок по каноническому имени, тип, ...): скрытые игроки убираются целиком
    return [r for r in rows if r[0] not in hidden] if hidden else rows



def quota_slots_of(quotas) -> frozenset:
    """Слоты квот коллектора (или снимка архива) для pivot_summary."""
    return frozenset(int(q["slot"]) for q in (quotas or []))


def targets_of(target_points, quotas, personal=None) -> dict:
    """targets для публичной страницы: общая цель по очкам + квоты; chests — цель квоты 1
    для старого сайта/кэша (один столбец «Epic-склепы»)."""
    quotas = quotas or []
    slot1 = next((q for q in quotas if int(q["slot"]) == 1), None)
    return {"points": target_points, "chests": slot1["target"] if slot1 else None, "quotas": quotas,
            "personal": personal if personal and (personal.get("crypts") or personal.get("emc")) else None}


async def enrich_with_profiles(db, collector_id: int, result: dict, quotas=None) -> None:
    """Звание, войска и уровень Героя — в каждого игрока сводки. Вызывается для живой сводки И
    перед снимком сезона: архив хранит профили на момент закрытия. (Личные цели считает
    страница по уровню Героя; серверная формула per_player убрана 2026-10-20.)"""
    from models import PlayerProfile
    profiles = (await db.execute(
        select(PlayerProfile).where(PlayerProfile.collector_id == collector_id)
    )).scalars().all()
    profile_map = {p.canonical_name: p for p in profiles}
    for player in result["players"]:
        profile = profile_map.get(player["name"])
        player["rank"] = profile.rank if profile else None
        player["troop_level"] = profile.troop_level if profile else None
        player["hero_level"] = profile.hero_level if profile else None
