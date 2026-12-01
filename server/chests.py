"""
chests.py — Сундуки (Chests) import endpoint.

POST /api/v1/chests/import — принимает батч сундуков от бота, изолирует данные по
тенанту [kingdom, clan, user_id] (ChestCollector), применяет alias-словари сборщика
к имени игрока и типу сундука перед записью, и атомарно списывает кредиты за батч
(только если в батче есть хотя бы одна новая запись — повторная отправка уже
сохранённого батча бесплатна, это и есть смысл идемпотентности).

Auth: hwid в payload → User (как /use_credit), НЕ Bearer ADMIN_TOKEN — вызывается
рядовыми платящими пользователями бота, а не админ-скриптами.
"""
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from chest_history import build_history_list, build_history_detail
from chest_slug import SITE, clan_to_slug, public_url
from chest_summary import enrich_with_profiles, pivot_summary, query_summary_rows, quota_slots_of, season_conditions, targets_of
from database import get_db
from models import (
    Chest, ChestArchivedKey, ChestCollector, ChestTypeAlias, Hunt,
    PlayerAlias, PlayerProfile, Transaction, User,
)

from vault import notify_balance_changed

router = APIRouter(prefix="/api/v1/chests", tags=["chests"])

# Тариф (владелец 2026-10-23): 1 алмаз = 100 сундуков, считается по числу НОВЫХ (реально записанных)
# сундуков в запросе. Округление до ближайшего (149 → 1, 150 → 2), но не меньше 1 алмаза за любую отправку,
# иначе мелкие порции уходили бы бесплатно. Повторная отправка того же пакета новых записей не даёт — не списывается.
CHESTS_PER_DIAMOND = 100


def chest_import_cost(count: int) -> int:
    return max(1, (count + CHESTS_PER_DIAMOND // 2) // CHESTS_PER_DIAMOND)


class ChestItemIn(BaseModel):
    chest_type: str
    sender: str
    timestamp: str


class ChestImportPayload(BaseModel):
    hwid: str
    kingdom: str
    clan: str
    timestamp: str
    items: List[ChestItemIn]


async def next_address_number(db: AsyncSession, kingdom: str, clan: str) -> int:
    """Номер адреса новой таблицы (владелец 2026-12-01): первая таблица клана в королевстве — без номера,
    следующие с тем же адресом — 2, 3, … Выдаётся один раз и не пересчитывается, ссылки не перепутываются."""
    rows = (await db.execute(
        select(ChestCollector.clan, ChestCollector.address_number)
        .where(func.lower(ChestCollector.kingdom) == kingdom.lower())
    )).all()
    wanted = clan_to_slug(clan)
    return max((number for name, number in rows if clan_to_slug(name) == wanted), default=0) + 1


async def _get_or_create_collector(kingdom: str, clan: str, user_id: int,
                                   db: AsyncSession) -> ChestCollector:
    existing = (await db.execute(
        select(ChestCollector).where(
            func.lower(ChestCollector.kingdom) == kingdom.lower(),
            func.lower(ChestCollector.clan) == clan.lower(),
            ChestCollector.user_id == user_id,
        )
    )).scalar_one_or_none()
    if existing:
        return existing

    collector = ChestCollector(
        kingdom=kingdom, clan=clan, user_id=user_id,
        slug=secrets.token_urlsafe(16),
        address_number=await next_address_number(db, kingdom, clan),
    )
    db.add(collector)
    await db.flush()
    return collector


async def _load_aliases(collector_id: int, db: AsyncSession):
    player_aliases = {
        row.raw_name: row.canonical_name
        for row in (await db.execute(
            select(PlayerAlias).where(PlayerAlias.collector_id == collector_id)
        )).scalars().all()
    }
    type_aliases = {
        row.raw_type: row.catalog_id
        for row in (await db.execute(
            select(ChestTypeAlias).where(ChestTypeAlias.collector_id == collector_id)
        )).scalars().all()
    }
    return player_aliases, type_aliases


def _normalize_ts(value) -> datetime:
    """Приводит collected_at к naive UTC-эквиваленту для сравнения ключей.

    Postgres (в отличие от тестовой SQLite) всегда возвращает `collected_at`
    (TIMESTAMP WITH TIME ZONE) как tz-aware UTC datetime, а клиент шлёт
    naive-строку без смещения. Без нормализации оба представления никогда не
    совпадают как ключи → повторная отправка уже сохранённого батча всегда
    доходит до реального unique constraint в БД вместо тихого no-op.
    """
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


# Запас вокруг диапазона батча: шире любого часового пояса (максимум ±14 ч), чтобы расхождение
# между _normalize_ts и тем, как драйвер сохраняет naive-время в timestamptz, не выкинуло дубль из выборки.
IMPORT_RANGE_MARGIN = timedelta(hours=24)


def _as_utc(value: datetime) -> datetime:
    """naive граница — это UTC (так её дала _normalize_ts); aware-значение для timestamptz однозначно."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _batch_range(items):
    """(lo, hi) — самая ранняя и самая поздняя метки батча в naive UTC (та же нормализация, что у ключей
    дедупликации, поэтому aware и naive формы одного момента дают одну границу), плюс запас."""
    stamps = [_normalize_ts(item.timestamp) for item in items]
    return min(stamps) - IMPORT_RANGE_MARGIN, max(stamps) + IMPORT_RANGE_MARGIN


async def _load_existing_keys(collector_id: int, db: AsyncSession, lo=None, hi=None):
    """Ключи уже сохранённых сундуков клана. С lo/hi читает только этот интервал (основной путь импорта);
    без них — весь реестр (путь повтора после IntegrityError). Три колонки без ORM-объектов:
    у крупного клана реестр — тысячи строк."""
    keys = set()
    for model in (Chest, ChestArchivedKey):   # живые сундуки и ушедшие в архив — повтор не засчитывается
        query = select(model.sender_raw, model.chest_type_raw, model.collected_at).where(
            model.collector_id == collector_id)
        if lo is not None:
            query = query.where(model.collected_at >= _as_utc(lo))
        if hi is not None:
            query = query.where(model.collected_at <= _as_utc(hi))
        keys.update(
            (sender, chest_type, _normalize_ts(collected_at))
            for sender, chest_type, collected_at in (await db.execute(query)).all()
        )
    return keys


def _dedupe(items, existing_keys):
    """Возвращает только те items, ключ которых ещё не встречался — ни в existing_keys,
    ни среди уже отобранных в этом же вызове (защита от дублей внутри одного батча)."""
    new_items = []
    seen = set(existing_keys)
    for item in items:
        key = (item.sender, item.chest_type, _normalize_ts(item.timestamp))
        if key in seen:
            continue
        seen.add(key)
        new_items.append(item)
    return new_items


def _build_chest_rows(collector_id: int, items, player_aliases, type_aliases):
    return [
        Chest(
            collector_id=collector_id,
            chest_type_raw=item.chest_type,
            chest_type_canonical=type_aliases.get(item.chest_type, item.chest_type),
            sender_raw=item.sender,
            sender_canonical=player_aliases.get(item.sender, item.sender),
            collected_at=datetime.fromisoformat(item.timestamp),
        )
        for item in items
    ]


async def _charge_chest_import(user_id: int, db: AsyncSession, chests: int):
    """Атомарно списывает chest_import_cost(chests). Поднимает 402, если кредитов не хватает."""
    cost = chest_import_cost(chests)
    row = (await db.execute(
        update(User)
        .where(User.id == user_id, User.credits >= cost)
        .values(credits=User.credits - cost)
        .returning(User.id, User.credits)
    )).first()
    if not row:
        current = (await db.execute(
            select(User.credits).where(User.id == user_id)
        )).scalar_one()
        raise HTTPException(
            status_code=402,
            detail={
                "message": "Недостаточно кредитов. Пополни баланс.",
                "credits": current,
                "required": cost,
            },
        )
    db.add(Transaction(user_id=user_id, type="credit_use", amount=-cost,
                       meta={"hunt_type": "chest", "chests": chests}))
    db.add(Hunt(user_id=user_id, hunt_type="chest"))


@router.post("/import")
async def import_chests(payload: ChestImportPayload, db: AsyncSession = Depends(get_db)):
    if not payload.items:
        raise HTTPException(status_code=400, detail="items is empty")

    user = (await db.execute(
        select(User).where(User.hwid == payload.hwid)
    )).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_banned:
        raise HTTPException(status_code=403, detail="Banned")
    user_id = user.id

    collector = await _get_or_create_collector(payload.kingdom, payload.clan, user_id, db)
    # Любая отправка сундуков (в т.ч. повтор уже отправленного батча) держит клан живым для
    # автоудаления через 90 дней без заливок. Турниры Древнего сюда не входят (владелец 2026-09-28).
    collector.last_import_at = datetime.utcnow()
    collector_id = collector.id
    collector_slug = collector.slug

    player_aliases, type_aliases = await _load_aliases(collector_id, db)
    lo, hi = _batch_range(payload.items)
    existing_keys = await _load_existing_keys(collector_id, db, lo, hi)
    new_items = _dedupe(payload.items, existing_keys)

    if not new_items:
        await db.commit()   # сохранить last_import_at
        return {"ok": True, "count": 0, "collector_slug": collector_slug}

    await _charge_chest_import(user_id, db, len(new_items))
    for row in _build_chest_rows(collector_id, new_items, player_aliases, type_aliases):
        db.add(row)

    try:
        await db.commit()
    except IntegrityError:
        # Конкурентная повторная отправка того же батча успела закоммититься между
        # нашим pre-check и нашим commit(). Откатываем (отменяет и списание), пересчитываем
        # коллектора (на случай если это был его первый импорт — INSERT коллектора тоже
        # откатился) и существующие ключи по-настоящему, и пробуем один раз заново.
        await db.rollback()
        collector = await _get_or_create_collector(payload.kingdom, payload.clan, user_id, db)
        collector.last_import_at = datetime.utcnow()
        collector_id = collector.id
        collector_slug = collector.slug
        existing_keys = await _load_existing_keys(collector_id, db)
        new_items = _dedupe(new_items, existing_keys)
        if not new_items:
            await db.commit()   # сохранить last_import_at
            return {"ok": True, "count": 0, "collector_slug": collector_slug}
        await _charge_chest_import(user_id, db, len(new_items))
        for row in _build_chest_rows(collector_id, new_items, player_aliases, type_aliases):
            db.add(row)
        await db.commit()

    notify_balance_changed(payload.hwid)  # только после commit: бот сразу увидит новый баланс
    return {"ok": True, "count": len(new_items), "collector_slug": collector_slug}


def _set_public_link(result: dict, collector, neutral: bool) -> None:
    """Ссылка на публичную таблицу. Для нейтрального домена (?neutral=1, владелец 2026-10-28) — только путь: полный
    адрес сервиса во вкладке Network связал бы страницу с Total Hunter."""
    url = public_url(collector.kingdom, collector.clan, collector.custom_slug, collector.slug,
                     collector.address_number)
    if neutral:
        result["public_path"] = url.removeprefix(SITE)
    else:
        result["public_url"] = url


@router.get("/summary/{slug}")
async def get_chest_summary(slug: str, neutral: bool = False, db: AsyncSession = Depends(get_db)):
    collector = (await db.execute(
        select(ChestCollector).where(ChestCollector.slug == slug)
    )).scalar_one_or_none()
    if not collector:
        raise HTTPException(status_code=404, detail="Collector not found")

    rows = await query_summary_rows(db, collector, hide_stale=True)

    updated_at_query = select(func.max(Chest.collected_at)).where(
        Chest.collector_id == collector.id, *await season_conditions(db, collector))
    updated_at = (await db.execute(updated_at_query)).scalar_one_or_none()

    result = pivot_summary(
        collector.kingdom, collector.clan, rows,
        leader_name=collector.leader_canonical_name,
        leader_excluded=frozenset(collector.leader_excluded_catalog_ids or []),
        quota_slots=quota_slots_of(collector.quotas),
    )

    await enrich_with_profiles(db, collector.id, result, collector.quotas)

    result["collector_slug"] = collector.slug
    _set_public_link(result, collector, neutral)
    result["updated_at"] = updated_at.isoformat() if updated_at else None
    result["period_start"] = collector.period_start.isoformat() if collector.period_start else None
    result["period_end"] = collector.period_end.isoformat() if collector.period_end else None
    result["stopped_at"] = collector.stopped_at.isoformat() if collector.stopped_at else None
    result["timezone_offset_minutes"] = collector.timezone_offset_minutes
    result["targets"] = targets_of(collector.target_points, collector.quotas, collector.personal_scale)
    return result


_PUBLIC_PROFILE_COOLDOWN = timedelta(minutes=15)

_VALID_RANKS = {"Глава", "Старший", "Офицер", "Ветеран", "Рядовой"}
# G/S/M + тир 1-9 каждый, через пробел: "G8 S7 M8"
_TROOP_RE = re.compile(r'^G[1-9] S[1-9] M[1-9]$')


class PublicPlayerProfileIn(BaseModel):
    collector_slug: str
    canonical_name: str
    rank: Optional[str] = None
    troop_level: Optional[str] = None
    hero_level: Optional[int] = Field(default=None, ge=1, le=999)


@router.post("/public/player-profile")
async def public_upsert_player_profile(payload: PublicPlayerProfileIn,
                                       db: AsyncSession = Depends(get_db)):
    collector = (await db.execute(
        select(ChestCollector).where(ChestCollector.slug == payload.collector_slug)
    )).scalar_one_or_none()
    if not collector:
        raise HTTPException(status_code=404, detail="Collector not found")

    canonical = (payload.canonical_name or "").strip()
    if not canonical:
        raise HTTPException(status_code=400, detail="canonical_name required")

    rank = (payload.rank or "").strip() or None
    troop = (payload.troop_level or "").strip() or None
    if rank and rank not in _VALID_RANKS:
        raise HTTPException(status_code=422, detail="Недопустимое звание")
    if troop and not _TROOP_RE.match(troop):
        raise HTTPException(status_code=422, detail="Недопустимый состав войск")

    existing = (await db.execute(
        select(PlayerProfile).where(
            PlayerProfile.collector_id == collector.id,
            PlayerProfile.canonical_name == canonical,
        )
    )).scalar_one_or_none()

    if existing:
        # Anti-flood: публичный эндпоинт анонимный, кулдаун защищает от перебивания чужих данных
        now = datetime.now(timezone.utc)
        updated = existing.updated_at
        if updated is not None:
            # SQLite (тесты) возвращает naive datetime — нормализуем
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            elapsed = now - updated
            if elapsed < _PUBLIC_PROFILE_COOLDOWN:
                wait_min = int((_PUBLIC_PROFILE_COOLDOWN - elapsed).total_seconds() / 60) + 1
                raise HTTPException(status_code=429,
                                    detail=f"Повторное сохранение доступно через {wait_min} мин.")
        existing.rank = rank
        existing.troop_level = troop
        existing.hero_level = payload.hero_level
        existing.updated_at = now
    else:
        db.add(PlayerProfile(
            collector_id=collector.id,
            canonical_name=canonical,
            rank=rank,
            troop_level=troop,
            hero_level=payload.hero_level,
        ))

    await db.commit()
    return {"ok": True}


async def find_collector_by_kingdom_name(db: AsyncSession, kingdom: str, name: str, number: int = 1):
    """Клан по королевству + названию «как ввели» или слагу из ссылки: оба сводятся к
    одному виду той же транслитерацией (clan_to_slug('feniks') == 'feniks')."""
    collectors = (await db.execute(
        select(ChestCollector).where(
            func.lower(ChestCollector.kingdom) == kingdom.strip().lower(),
        )
    )).scalars().all()
    wanted = clan_to_slug(name)
    return next(
        (c for c in collectors if
         (number == 1 and c.custom_slug and c.custom_slug.lower() == name.strip().lower()) or
         (c.address_number == number and wanted and clan_to_slug(c.clan) == wanted)),
        None
    )


@router.get("/by/{kingdom}/{custom_slug}")
@router.get("/by/{kingdom}/{custom_slug}/{number}")
async def get_chest_by_kingdom_slug(kingdom: str, custom_slug: str, number: int = 1, neutral: bool = False,
                                    db: AsyncSession = Depends(get_db)):
    collector = await find_collector_by_kingdom_name(db, kingdom, custom_slug, number)
    if not collector:
        raise HTTPException(status_code=404, detail="Collector not found")

    rows = await query_summary_rows(db, collector, hide_stale=True)

    updated_at_query = select(func.max(Chest.collected_at)).where(
        Chest.collector_id == collector.id, *await season_conditions(db, collector))
    updated_at = (await db.execute(updated_at_query)).scalar_one_or_none()

    result = pivot_summary(
        collector.kingdom, collector.clan, rows,
        leader_name=collector.leader_canonical_name,
        leader_excluded=frozenset(collector.leader_excluded_catalog_ids or []),
        quota_slots=quota_slots_of(collector.quotas),
    )

    await enrich_with_profiles(db, collector.id, result, collector.quotas)

    result["collector_slug"] = collector.slug
    _set_public_link(result, collector, neutral)
    result["updated_at"] = updated_at.isoformat() if updated_at else None
    result["period_start"] = collector.period_start.isoformat() if collector.period_start else None
    result["period_end"] = collector.period_end.isoformat() if collector.period_end else None
    result["stopped_at"] = collector.stopped_at.isoformat() if collector.stopped_at else None
    result["timezone_offset_minutes"] = collector.timezone_offset_minutes
    result["targets"] = targets_of(collector.target_points, collector.quotas, collector.personal_scale)
    return result


@router.get("/history/{slug}")
async def list_chest_history(slug: str, db: AsyncSession = Depends(get_db)):
    collector = (await db.execute(
        select(ChestCollector).where(ChestCollector.slug == slug)
    )).scalar_one_or_none()
    if not collector:
        raise HTTPException(status_code=404, detail="Collector not found")
    return {"seasons": await build_history_list(db, collector.id)}


@router.get("/history/{slug}/{season_id}")
async def get_chest_history_detail(slug: str, season_id: int, db: AsyncSession = Depends(get_db)):
    collector = (await db.execute(
        select(ChestCollector).where(ChestCollector.slug == slug)
    )).scalar_one_or_none()
    if not collector:
        raise HTTPException(status_code=404, detail="Collector not found")
    detail = await build_history_detail(db, collector.id, season_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Season not found")
    return detail
