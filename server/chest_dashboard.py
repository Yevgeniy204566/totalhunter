"""
chest_dashboard.py — self-service Web Dashboard for chest mapping/scoring.

Auth: site session (JWT Bearer via get_web_user) — any logged-in user manages only their
own ChestCollector rows (collector.user_id == current_user.id), no ADMIN_TOKEN involved.

Phase 4: replaces the Google Sheets + ADMIN_TOKEN workflow for chest_type_aliases/
chest_configurations with a UI any clan can use without owner involvement. Player Aliases
and the global Chest Catalog/Localizations Sheets are untouched (see design doc).
"""
import re
import secrets
from datetime import datetime, timedelta
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from chest_history import build_history_list, build_history_detail, purge_collector, remove_archived_chests
from chest_slug import clan_to_slug, public_url
from chest_summary import enrich_with_profiles, pivot_summary, query_summary_rows, quota_slots_of, season_conditions, stale_player_names
from database import get_db
from models import (
    Chest, ChestCatalogReference, ChestCollector, ChestConfiguration, ChestLocalization,
    ChestSeasonHistory, ChestTypeAlias, ChestTypeCatalog, PlayerAlias, PlayerProfile, User, ChestManager,
)
from web_routes import get_web_user

router = APIRouter(prefix="/web/dashboard/chests", tags=["chest-dashboard"])

# Global ready-made point/preset templates. Maintained by hand (Claude, on request) —
# not editable through the UI. T9 mirrors clan 229/BERS's live working configuration
# as of 2026-06-22, used as the reference template. New tiers (T8, ...) are added here
# as new dict keys, no API/schema changes required.
_T5_T8 = [
    {"catalog_id": "Common Crypt 25",   "points": 15,  "is_in_pattern": True},
    {"catalog_id": "Cursed Citadel 25", "points": 25,  "is_in_pattern": True},
    {"catalog_id": "Elven Citadel 25",  "points": 25,  "is_in_pattern": True},
    {"catalog_id": "Elven Citadel 30",  "points": 40,  "is_in_pattern": True},
    {"catalog_id": "Epic Crypt 20",     "points": 25,  "is_in_pattern": True},
    {"catalog_id": "Epic Crypt 25",     "points": 45,  "is_in_pattern": True},
    {"catalog_id": "Epic Crypt 30",     "points": 80,  "is_in_pattern": True},
    {"catalog_id": "Epic Crypt 35",     "points": 135, "is_in_pattern": True},
    {"catalog_id": "Rare Crypt 25",     "points": 35,  "is_in_pattern": True},
    {"catalog_id": "Rare Crypt 30",     "points": 65,  "is_in_pattern": True},
]

# T7 — стена Феникса (Герой 298): очки за сундук клана. Типы те же, что в шаблоне, плюс Rare/Common 20 (у Феникса
# они засчитываются, у ЭДО нет).
_T7_PHOENIX = [
    {"catalog_id": "Common Crypt 20",   "points": 20,  "is_in_pattern": True},
    {"catalog_id": "Common Crypt 25",   "points": 40,  "is_in_pattern": True},
    {"catalog_id": "Cursed Citadel 25", "points": 35,  "is_in_pattern": True},
    {"catalog_id": "Elven Citadel 25",  "points": 35,  "is_in_pattern": True},
    {"catalog_id": "Elven Citadel 30",  "points": 50,  "is_in_pattern": True},
    {"catalog_id": "Epic Crypt 20",     "points": 30,  "is_in_pattern": True},
    {"catalog_id": "Epic Crypt 25",     "points": 50,  "is_in_pattern": True},
    {"catalog_id": "Epic Crypt 30",     "points": 90,  "is_in_pattern": True},
    {"catalog_id": "Epic Crypt 35",     "points": 150, "is_in_pattern": True},
    {"catalog_id": "Rare Crypt 20",     "points": 25,  "is_in_pattern": True},
    {"catalog_id": "Rare Crypt 25",     "points": 45,  "is_in_pattern": True},
    {"catalog_id": "Rare Crypt 30",     "points": 80,  "is_in_pattern": True},
]

# T6 — Старт (Герой 279). Стена Старта по очкам за сундук не записана (известны только норма 5000 и 50 эпик-склепов),
# поэтому очки — расчёт шкалы пульта (web/src/lib/heroQuota.js) для Героя 279: как у Феникса, эпик 35 уровня 155.
_T6_START = [dict(x, points=155) if x["catalog_id"] == "Epic Crypt 35" else dict(x) for x in _T7_PHOENIX]

CHEST_PRESETS = {
    "T5": _T5_T8,
    "T6": _T6_START,
    "T7": _T7_PHOENIX,
    "T8": _T5_T8,
    "T9": [
        {"catalog_id": "Epic Crypt 35", "points": 135, "is_in_pattern": True},
        {"catalog_id": "Epic Crypt 30", "points": 80, "is_in_pattern": True},
        {"catalog_id": "Rare Crypt 30", "points": 65, "is_in_pattern": True},
        {"catalog_id": "Epic Shadow City", "points": 55, "is_in_pattern": True},
        {"catalog_id": "Epic Crypt 25", "points": 45, "is_in_pattern": True},
        {"catalog_id": "Dark Omens Chest", "points": 45, "is_in_pattern": True},
        {"catalog_id": "Epic Briareus", "points": 45, "is_in_pattern": True},
        {"catalog_id": "Epic Arachne", "points": 40, "is_in_pattern": True},
        {"catalog_id": "Elven Citadel 30", "points": 40, "is_in_pattern": True},
        {"catalog_id": "Yogwai", "points": 40, "is_in_pattern": True},
        {"catalog_id": "Epic Fire Hydra", "points": 30, "is_in_pattern": True},
        {"catalog_id": "Epic Basilisk", "points": 30, "is_in_pattern": True},
        {"catalog_id": "Epic Undead", "points": 25, "is_in_pattern": True},
        {"catalog_id": "Epic Chimera", "points": 20, "is_in_pattern": True},
        {"catalog_id": "Rare Crypt 25", "points": 20, "is_in_pattern": True},
        {"catalog_id": "Epic Hellforge", "points": 20, "is_in_pattern": True},
        {"catalog_id": "Common Crypt 25", "points": 5, "is_in_pattern": True},
        {"catalog_id": "Epic Jormungander", "points": 5, "is_in_pattern": True},
        {"catalog_id": "Epic Fenrir", "points": 5, "is_in_pattern": True},
    ],
}


async def _load_known_catalog_ids(db: AsyncSession) -> set:
    reference_ids = (await db.execute(select(ChestCatalogReference.catalog_id))).scalars().all()
    catalog_ids = (await db.execute(select(ChestTypeCatalog.canonical_type))).scalars().all()
    localization_ids = (await db.execute(select(ChestLocalization.canonical_type))).scalars().all()
    return set(reference_ids) | set(catalog_ids) | set(localization_ids)


async def _load_catalog_options(db: AsyncSession, own_rows: list | None = None) -> list:
    known = await _load_known_catalog_ids(db)
    # свои типы клана (не из общего каталога) — только в списке этого клана
    custom = {r["catalog_id"] for r in (own_rows or []) if r.get("is_custom")}
    return [{"catalog_id": cid, "label": cid} for cid in sorted(known | custom)]


@router.get("/presets")
async def get_presets(user: User = Depends(get_web_user)):
    return CHEST_PRESETS


@router.get("/my-custom-names")
async def get_my_custom_names(user: User = Depends(get_web_user),
                              db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(
        select(ChestTypeAlias.custom_name)
        .join(ChestCollector, ChestCollector.id == ChestTypeAlias.collector_id)
        .where(
            ChestCollector.user_id == user.id,
            ChestTypeAlias.custom_name.isnot(None),
            ChestTypeAlias.custom_name != "",
        )
        .distinct()
        .order_by(ChestTypeAlias.custom_name)
    )).scalars().all()
    return {"names": rows}


async def _raw_type_counts(db: AsyncSession, collector_id: int) -> dict:
    rows = (await db.execute(
        select(Chest.chest_type_raw, func.count())
        .where(Chest.collector_id == collector_id)
        .group_by(Chest.chest_type_raw)
    )).all()
    return {raw: count for raw, count in rows}


async def _load_localization_lookup(db: AsyncSession) -> dict:
    """display_text (нормализованный) -> canonical_type — глобальная таблица переводов
    (не per-collector), источник авто-сопоставления нераспознанных названий (владелец
    2026-09-25: пресет и реально увиденные в игре сундуки не объединялись — пресет
    матчился только по catalog_id, а у нераспознанных строк catalog_id всегда пуст)."""
    rows = (await db.execute(select(ChestLocalization.display_text, ChestLocalization.canonical_type))).all()
    return {text.strip().lower(): canonical for text, canonical in rows}


async def _collector_rows(db: AsyncSession, collector: ChestCollector) -> list:
    aliases = (await db.execute(
        select(ChestTypeAlias).where(ChestTypeAlias.collector_id == collector.id)
    )).scalars().all()
    configs = (await db.execute(
        select(ChestConfiguration).where(ChestConfiguration.collector_id == collector.id)
    )).scalars().all()
    config_by_catalog_id = {c.catalog_id: c for c in configs}
    raw_counts = await _raw_type_counts(db, collector.id)
    localization_lookup = await _load_localization_lookup(db)

    # Одна строка на сундук каталога (владелец 2026-12-10, как «Игроки» 2026-12-05): кривые написания
    # одного сундука (окно игры открыто чуть не так) занимали по строке, и общий итог «Всего» считал
    # сундук столько раз, сколько у него написаний. Видно написание самого свежего сундука; все
    # написания уходят в raw_types — «Сохранить» заменяет словарь целиком, и не отправленное сайтом
    # написание стёрлось бы из базы.
    last_seen = dict((await db.execute(
        select(Chest.chest_type_raw, func.max(Chest.collected_at))
        .where(Chest.collector_id == collector.id)
        .group_by(Chest.chest_type_raw)
    )).all())
    raws_by_catalog: dict[str, list] = {}
    for alias in aliases:
        raws_by_catalog.setdefault(alias.catalog_id, []).append(alias.raw_type)

    # Авто-сопоставление нераспознанных строк (владелец 2026-09-25: загруженный пресет и
    # реально увиденные ботом сундуки не объединялись — пресет матчился только по
    # catalog_id, а у нераспознанных строк catalog_id всегда пуст). Точное совпадение
    # (без учёта регистра/пробелов по краям) с уже известным переводом эталонного типа
    # (_load_localization_lookup) — без внешнего переводчика, только локальная таблица.
    # Ничего не пишем в БД здесь (это GET) — реальную связь (alias) создаёт, как обычно,
    # «Сохранить» (POST /rows), когда в строке уже проставлен catalog_id.
    # Без сундука каталога написание остаётся своей строкой: его привязывают по отдельности.
    mapped_raw_types = {a.raw_type for a in aliases}
    unmatched_raws = []
    for raw_type in raw_counts:
        if raw_type in mapped_raw_types:
            continue
        matched_catalog_id = localization_lookup.get(raw_type.strip().lower()) if raw_type else None
        if matched_catalog_id:
            raws_by_catalog.setdefault(matched_catalog_id, []).append(raw_type)
        else:
            unmatched_raws.append(raw_type)

    rows = []
    for catalog_id, raws in raws_by_catalog.items():
        raws.sort(key=lambda r: (last_seen.get(r) is not None, last_seen.get(r) or datetime.min),
                  reverse=True)
        config = config_by_catalog_id.get(catalog_id)
        rows.append({
            "raw_type": raws[0], "raw_types": raws, "catalog_id": catalog_id,
            "custom_name": config.custom_name if config else None,
            "points": config.points if config else 0,
            "is_in_pattern": config.is_in_pattern if config else False,
            "quota_slot": config.quota_slot if config else None,
            "total_ever": sum(raw_counts.get(r, 0) for r in raws),
        })
    for raw_type in unmatched_raws:
        rows.append({"raw_type": raw_type, "raw_types": [raw_type], "catalog_id": None,
                     "custom_name": None, "points": 0, "is_in_pattern": False, "quota_slot": None,
                     "total_ever": raw_counts.get(raw_type, 0)})

    for config in configs:
        if config.catalog_id in raws_by_catalog:
            continue
        rows.append({
            "raw_type": None, "raw_types": [], "catalog_id": config.catalog_id,
            "custom_name": config.custom_name, "points": config.points,
            "is_in_pattern": config.is_in_pattern,
            "quota_slot": config.quota_slot,
            "total_ever": 0,
        })

    known_ids = await _load_known_catalog_ids(db)
    for r in rows:
        r["is_custom"] = bool(r["catalog_id"]) and r["catalog_id"] not in known_ids
    return rows


async def _player_alias_rows(db: AsyncSession, collector: ChestCollector,
                             global_alias_map: dict | None = None) -> list:
    aliases = (await db.execute(
        select(PlayerAlias).where(PlayerAlias.collector_id == collector.id)
    )).scalars().all()

    profiles = (await db.execute(
        select(PlayerProfile).where(PlayerProfile.collector_id == collector.id)
    )).scalars().all()
    profile_map = {p.canonical_name: p for p in profiles}

    hidden = set(collector.hidden_players or [])
    stale = await stale_player_names(db, collector)   # 7 дней без сундуков — только прячем из списка
    # Одна строка на игрока (владелец 2026-12-05: ELDORADO — 171 строка на 114 игроков из-за старых
    # ошибок распознавания). Видно написание самого свежего сундука; все написания уходят в raw_names —
    # «Сохранить» заменяет словарь целиком, и не отправленное сайтом написание стёрлось бы из базы.
    last_seen = dict((await db.execute(
        select(Chest.sender_raw, func.max(Chest.collected_at))
        .where(Chest.collector_id == collector.id)
        .group_by(Chest.sender_raw)
    )).all())
    by_canonical: dict[str, list[str]] = {}
    for a in aliases:
        if a.canonical_name in hidden or a.canonical_name in stale:
            continue
        by_canonical.setdefault(a.canonical_name, []).append(a.raw_name)
    rows = []
    for canonical, raws in by_canonical.items():
        raws.sort(key=lambda r: (last_seen.get(r) is not None, last_seen.get(r) or datetime.min),
                  reverse=True)
        profile = profile_map.get(canonical)
        rows.append({
            "raw_name": raws[0],
            "canonical_name": canonical,
            "raw_names": raws,
            "rank": profile.rank if profile else None,
            "troop_level": profile.troop_level if profile else None,
            "hero_level": profile.hero_level if profile else None,
        })

    mapped_raw_names = {a.raw_name for a in aliases}
    unmapped = (await db.execute(
        select(Chest.sender_raw).distinct()
        .where(Chest.collector_id == collector.id)
    )).scalars().all()
    for raw_name in unmapped:
        if raw_name in mapped_raw_names:
            continue
        canonical = (global_alias_map or {}).get(raw_name)
        if (canonical or raw_name) in hidden or (canonical or raw_name) in stale or raw_name in stale:
            continue
        profile = profile_map.get(canonical or raw_name)
        rows.append({
            "raw_name": raw_name,
            "canonical_name": canonical or raw_name,  # fallback so POST can always save
            "raw_names": [raw_name],
            "rank": profile.rank if profile else None,
            "troop_level": profile.troop_level if profile else None,
            "hero_level": profile.hero_level if profile else None,
        })

    return rows


@router.get("")
async def get_dashboard_chests(user: User = Depends(get_web_user),
                               db: AsyncSession = Depends(get_db)):
    last_chest_sub = (
        select(Chest.collector_id, func.max(Chest.created_at).label("last_chest"))
        .group_by(Chest.collector_id)
        .subquery()
    )
    collectors = (await db.execute(
        select(ChestCollector)
        .outerjoin(last_chest_sub, ChestCollector.id == last_chest_sub.c.collector_id)
        .where(ChestCollector.user_id == user.id)
        .order_by(last_chest_sub.c.last_chest.desc().nulls_last())
    )).scalars().all()
    # Ростеры, где пользователь — руководитель (хозяин пригласил кодом); идут после своих.
    managed = (await db.execute(
        select(ChestCollector, User.game_nick)
        .join(ChestManager, ChestManager.collector_id == ChestCollector.id)
        .join(User, User.id == ChestCollector.user_id)
        .where(ChestManager.user_id == user.id)
        .order_by(ChestCollector.id.desc())
    )).all()
    # Почта не показывается никому (владелец 2026-09-27) — только игровой ник, None если не задан
    owner_label_by_id = {row.ChestCollector.id: row.game_nick for row in managed}
    collectors = list(collectors) + [row.ChestCollector for row in managed]
    own_ids = {c.id for c in collectors if c.user_id == user.id}
    managers_by_collector: dict[int, list[dict]] = {cid: [] for cid in own_ids}
    if own_ids:
        for m_row in (await db.execute(
            select(ChestManager.collector_id, ChestManager.user_id, ChestManager.created_at, User.game_nick)
            .join(User, User.id == ChestManager.user_id)
            .where(ChestManager.collector_id.in_(own_ids))
            .order_by(ChestManager.created_at)
        )).all():
            managers_by_collector[m_row.collector_id].append({
                "user_id": m_row.user_id, "nick": m_row.game_nick, "added_at": m_row.created_at,
            })

    global_alias_rows = (await db.execute(
        select(PlayerAlias.raw_name, PlayerAlias.canonical_name)
        .join(ChestCollector, ChestCollector.id == PlayerAlias.collector_id)
        .where(
            ChestCollector.user_id == user.id,
            PlayerAlias.canonical_name.isnot(None),
            PlayerAlias.canonical_name != "",
        )
        .order_by(PlayerAlias.id)
    )).all()
    global_alias_map = {r.raw_name: r.canonical_name for r in global_alias_rows}

    result = []
    for collector in collectors:
        # Регрессия владельца 2026-09-25: клан на кириллице ("Феникс") давал ПУСТОЙ слаг
        # (/c/229/ без хвоста) — clan_to_slug теперь транслитерирует. Владелец явно
        # потребовал: ОСНОВНАЯ публичная ссылка (public_url, кнопка «🔗») должна САМА
        # быть в красивом виде /c/{kingdom}/{slug}, а не мелкой второй ссылкой снизу.
        # Для языков вне таблицы транслитерации (иероглифы и т.п.) слаг всё ещё может
        # быть пустым — тогда откатываемся на старую (гарантированно рабочую) ссылку
        # по случайному slug, вместо битой /c/{kingdom}/ с пустым хвостом.
        _raw_url = f"https://total-hunter.com/chests/{collector.slug}"
        _public = public_url(collector.kingdom, collector.clan, collector.custom_slug, collector.slug,
                             collector.address_number)
        _nice_url = _public if _public != _raw_url else None
        own_rows = await _collector_rows(db, collector)
        result.append({
            "slug": collector.slug, "kingdom": collector.kingdom, "clan": collector.clan,
            "language": collector.language,
            "public_url": _nice_url or _raw_url,
            "short_url": _raw_url if _nice_url else None,
            "rows": own_rows,
            "player_alias_rows": await _player_alias_rows(db, collector, global_alias_map),
            "catalog_options": await _load_catalog_options(db, own_rows),
            "timezone_offset_minutes": collector.timezone_offset_minutes,
            "period_start": collector.period_start,
            "period_end": collector.period_end,
            "target_points": collector.target_points,
            "target_chests": collector.target_chests,
            "quotas": collector.quotas or [],
            "personal_scale": collector.personal_scale,
            "leader_canonical_name": collector.leader_canonical_name,
            "leader_excluded_catalog_ids": collector.leader_excluded_catalog_ids or [],
            "hidden_players": sorted(collector.hidden_players or []),
            # Руководители (2026-09-27): кабинет прячет у руководителя настройки хозяина
            "role": "owner" if collector.id in own_ids else "manager",
            "owner_label": None if collector.id in own_ids else owner_label_by_id.get(collector.id),
            "managers": managers_by_collector.get(collector.id) if collector.id in own_ids else None,
        })
    return {"collectors": result, "my_nick": user.game_nick}


@router.get("/view")
async def get_view_only_chests(user: User = Depends(get_web_user),
                               db: AsyncSession = Depends(get_db)):
    """Нормы кланов из «Профиля» (saved_chest_links) — только чтение (владелец 2026-10-28).

    Цель — показать игрокам, как считаются нормы, без имён: отдаём только настройки (типы сундуков и очки, квоты, шкала
    Героя). Игроков, привязок ников, руководителей, токенов, слага и счётчиков сундуков здесь нет. Доступ не проверяет
    «из этого ли клана»: нормы и так открыты на публичной странице клана. Свой/управляемый ростер пропускаем — он в полном
    кабинете."""
    from chests import find_collector_by_kingdom_name

    mine_ids = set((await db.execute(
        select(ChestCollector.id).where(ChestCollector.user_id == user.id)
    )).scalars().all()) | set((await db.execute(
        select(ChestManager.collector_id).where(ChestManager.user_id == user.id)
    )).scalars().all())

    out, seen = [], set()
    for link in user.saved_chest_links or []:
        c = await find_collector_by_kingdom_name(db, link.get("kingdom", ""), link.get("clan", ""))
        if not c or c.id in mine_ids or c.id in seen:
            continue
        seen.add(c.id)
        rows = [
            {k: r[k] for k in ("catalog_id", "custom_name", "points", "is_in_pattern", "quota_slot")}
            for r in await _collector_rows(db, c) if r.get("catalog_id")
        ]
        out.append({
            "kingdom": c.kingdom, "clan": c.clan,
            "public_url": public_url(c.kingdom, c.clan, c.custom_slug, c.slug, c.address_number),
            "rows": rows,
            "catalog_options": await _load_catalog_options(db, rows),
            "quotas": c.quotas or [],
            "personal_scale": c.personal_scale,
            "target_points": c.target_points,
        })
    return {"collectors": out}


class RowIn(BaseModel):
    raw_type: Optional[str] = None
    catalog_id: Optional[str] = None
    custom_name: Optional[str] = None
    points: int = 0
    is_in_pattern: bool = False
    counts_toward_quota: bool = False   # устарело (старый сайт в окне деплоя) — игнорируется
    quota_slot: Optional[int] = Field(default=None, ge=1, le=2)
    # свой тип клана: канонического английского имени нет в общем каталоге (владелец 2026-10-20,
    # «Тыква»). Без флага неизвестный catalog_id по-прежнему отклоняется — защита от опечаток.
    is_custom: bool = False


# Английское имя своего типа: латиница, цифры, пробел, дефис, апостроф; не пустое, до 60 знаков.
_CUSTOM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 '\-]{0,59}$")


class RowsPayload(BaseModel):
    collector_slug: str
    rows: List[RowIn] = []


async def _get_own_collector(db: AsyncSession, slug: str, user: User) -> ChestCollector:
    collector = (await db.execute(
        select(ChestCollector).where(ChestCollector.slug == slug)
    )).scalar_one_or_none()
    if not collector:
        raise HTTPException(status_code=404, detail="Collector not found")
    if collector.user_id != user.id:
        raise HTTPException(status_code=403, detail="Not your collector")
    return collector


async def _get_collector_access(db: AsyncSession, slug: str, user: User) -> tuple[ChestCollector, str]:
    """(ростер, роль «owner»|«manager») для действий, разрешённых руководителю: участники,
    очки/учёт сундуков, язык, история/CSV. Всё остальное — _get_own_collector (только хозяин)."""
    collector = (await db.execute(
        select(ChestCollector).where(ChestCollector.slug == slug)
    )).scalar_one_or_none()
    if not collector:
        raise HTTPException(status_code=404, detail="Collector not found")
    if collector.user_id == user.id:
        return collector, "owner"
    manager = (await db.execute(
        select(ChestManager.id).where(ChestManager.collector_id == collector.id,
                                      ChestManager.user_id == user.id)
    )).scalar_one_or_none()
    if manager is None:
        raise HTTPException(status_code=403, detail="Not your collector")
    return collector, "manager"




def _lock_collector_stmt(collector_id: int):
    return select(ChestCollector.id).where(ChestCollector.id == collector_id).with_for_update()


async def _lock_collector(db: AsyncSession, collector_id: int) -> None:
    """Сохранения «удалить всё и вставить заново» одного клана идут по очереди. Без этого серия
    одновременных запросов (2026-11-13 22:10 UTC: три «Сохранить имена» в одну секунду) падала в
    UniqueViolation (collector_id, raw_name): второй запрос удалял строки до того, как первый вставил свои."""
    await db.execute(_lock_collector_stmt(collector_id))


@router.post("/rows")
async def post_dashboard_rows(payload: RowsPayload, user: User = Depends(get_web_user),
                              db: AsyncSession = Depends(get_db)):
    collector, _ = await _get_collector_access(db, payload.collector_slug, user)
    await _lock_collector(db, collector.id)

    known_ids = await _load_known_catalog_ids(db)
    for row in payload.rows:
        if row.is_custom and row.catalog_id is not None:
            row.catalog_id = " ".join(row.catalog_id.split())   # «Pumpkin  Chest » → «Pumpkin Chest»
        if row.catalog_id is not None and row.catalog_id not in known_ids:
            if not (row.is_custom and _CUSTOM_ID_RE.match(row.catalog_id)):
                raise HTTPException(status_code=400,
                                    detail=f"Unknown catalog_id: {row.catalog_id!r}")

    await db.execute(delete(ChestTypeAlias).where(ChestTypeAlias.collector_id == collector.id))
    await db.execute(delete(ChestConfiguration).where(
        ChestConfiguration.collector_id == collector.id))

    seen_catalog_ids = set()
    for row in payload.rows:
        if row.raw_type is not None and row.catalog_id is not None:
            db.add(ChestTypeAlias(collector_id=collector.id, raw_type=row.raw_type,
                                  catalog_id=row.catalog_id))

        if row.catalog_id is not None and row.catalog_id not in seen_catalog_ids:
            seen_catalog_ids.add(row.catalog_id)
            db.add(ChestConfiguration(collector_id=collector.id, catalog_id=row.catalog_id,
                                      custom_name=row.custom_name, points=row.points,
                                      # квота ⇒ в учёте (CHECK ck_chest_config_slot_in_account)
                                      is_in_pattern=row.is_in_pattern or row.quota_slot is not None,
                                      quota_slot=row.quota_slot))

    # Квот две всегда: сундук, отнесённый к слоту, которого у клана ещё нет, создаёт квоту
    # со стандартным названием — иначе pivot молча игнорирует слот (quota_slots)
    used = {r.quota_slot for r in payload.rows if r.quota_slot}
    have = {q["slot"] for q in (collector.quotas or [])}
    missing = used - have
    if missing:
        defaults = {1: "Crypts", 2: "EMC"}
        collector.quotas = sorted(
            [*(collector.quotas or []),
             *({"slot": sl, "name": defaults[sl], "target": None, "mode": "fixed"} for sl in missing)],
            key=lambda q: q["slot"])

    await db.commit()
    return {"ok": True}


class PlayerAliasRowIn(BaseModel):
    raw_name: str
    canonical_name: Optional[str] = None


class PlayerAliasesPayload(BaseModel):
    collector_slug: str
    rows: List[PlayerAliasRowIn] = []


@router.post("/player-aliases")
async def post_player_aliases(payload: PlayerAliasesPayload, user: User = Depends(get_web_user),
                              db: AsyncSession = Depends(get_db)):
    collector, _ = await _get_collector_access(db, payload.collector_slug, user)
    await _lock_collector(db, collector.id)

    # скрытые вручную и скрытые за 7 дней без сундуков в списке кабинета не видны — их записи не трогаем
    # Имя, которое владелец ввёл сейчас, не «скрытое»: правильное написание часто уже лежит в словаре
    # без сундуков (считается устаревшим) — раньше такая правка молча выбрасывалась (Мест Two → Megin Two).
    submitted = {(r.canonical_name or "").strip() for r in payload.rows}
    hidden = list((set(collector.hidden_players or []) | await stale_player_names(db, collector)) - submitted)
    submitted_raw = [r.raw_name for r in payload.rows]
    await db.execute(delete(PlayerAlias).where(
        PlayerAlias.collector_id == collector.id,
        or_(PlayerAlias.canonical_name.notin_(hidden), PlayerAlias.raw_name.in_(submitted_raw))))

    seen_raw: set[str] = set()
    for row in payload.rows:
        canonical = (row.canonical_name or "").strip()
        if not canonical or row.raw_name in seen_raw:
            continue
        seen_raw.add(row.raw_name)
        db.add(PlayerAlias(collector_id=collector.id, raw_name=row.raw_name,
                           canonical_name=canonical))

    await db.commit()
    return {"ok": True}


class PlayerProfileRowIn(BaseModel):
    canonical_name: str
    rank: Optional[str] = None
    troop_level: Optional[str] = None
    # Кабинет сохраняет профили целиком (delete+insert) — поле обязано приходить, иначе затрётся.
    hero_level: Optional[int] = Field(default=None, ge=1, le=999)


class PlayerProfilesPayload(BaseModel):
    collector_slug: str
    rows: List[PlayerProfileRowIn] = []


@router.post("/player-profiles")
async def post_player_profiles(payload: PlayerProfilesPayload,
                               user: User = Depends(get_web_user),
                               db: AsyncSession = Depends(get_db)):
    collector, _ = await _get_collector_access(db, payload.collector_slug, user)
    await _lock_collector(db, collector.id)

    # скрытые вручную и скрытые за 7 дней без сундуков в списке кабинета не видны — их записи не трогаем
    # то же, что в player-aliases: вводимое сейчас имя не считается скрытым
    submitted = {(r.canonical_name or "").strip() for r in payload.rows}
    hidden = list((set(collector.hidden_players or []) | await stale_player_names(db, collector)) - submitted)
    await db.execute(delete(PlayerProfile).where(PlayerProfile.collector_id == collector.id,
                                                 PlayerProfile.canonical_name.notin_(hidden)))

    seen: set[str] = set(hidden)
    for row in payload.rows:
        canonical = (row.canonical_name or "").strip()
        if not canonical or canonical in seen:
            continue
        seen.add(canonical)
        db.add(PlayerProfile(
            collector_id=collector.id,
            canonical_name=canonical,
            rank=row.rank or None,
            troop_level=row.troop_level or None,
            hero_level=row.hero_level,
        ))

    await db.commit()
    return {"ok": True}


class PlayerHidePayload(BaseModel):
    collector_slug: str
    canonical_name: str
    hidden: bool = True


@router.post("/player-hide")
async def post_player_hide(payload: PlayerHidePayload, user: User = Depends(get_web_user),
                           db: AsyncSession = Depends(get_db)):
    """Скрыть игрока из учёта (hidden=true) или вернуть (hidden=false). Сундуки не удаляются:
    скрытый игрок не попадает в сводку, историю и список «Игроки»; новые сундуки под этим именем
    продолжают приходить, но тоже скрыты. Доступно хозяину и руководителю, как правка участников."""
    collector, _ = await _get_collector_access(db, payload.collector_slug, user)
    name = (payload.canonical_name or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="canonical_name is empty")
    current = list(collector.hidden_players or [])
    if payload.hidden and name not in current:
        current.append(name)
    elif not payload.hidden:
        current = [n for n in current if n != name]
    collector.hidden_players = current   # новый список: JSON-колонка не видит правку «на месте»
    await db.commit()
    return {"ok": True, "hidden_players": sorted(current)}


class CollectorSlugPayload(BaseModel):
    collector_slug: str


@router.post("/{slug}/managers/invite")
async def invite_manager(slug: str, user: User = Depends(get_web_user),
                         db: AsyncSession = Depends(get_db)):
    """Хозяин получает одноразовый код; кто введёт его — станет РУКОВОДИТЕЛЕМ этого ростера.
    Хозяин не меняется (раньше этот код передавал ростер целиком — заменено 2026-09-27)."""
    collector = await _get_own_collector(db, slug, user)
    code = secrets.token_urlsafe(16)
    collector.management_token = code
    await db.commit()
    return {"code": code}


class JoinManagerPayload(BaseModel):
    code: str
    # Ник обязателен, если у аккаунта его ещё нет: хозяин видит руководителей только по нику
    game_nick: Optional[str] = Field(default=None, max_length=32)


@router.post("/managers/join")
async def join_as_manager(payload: JoinManagerPayload, user: User = Depends(get_web_user),
                          db: AsyncSession = Depends(get_db)):
    collector = (await db.execute(
        select(ChestCollector).where(ChestCollector.management_token == payload.code)
    )).scalar_one_or_none()
    if not collector:
        raise HTTPException(status_code=404, detail="Invalid code")
    if collector.user_id == user.id:
        raise HTTPException(status_code=400, detail="This is your own roster")
    nick = (payload.game_nick or "").strip()
    if nick:
        user.game_nick = nick
    elif not user.game_nick:
        raise HTTPException(status_code=400, detail="nick_required")
    exists = (await db.execute(
        select(ChestManager.id).where(ChestManager.collector_id == collector.id,
                                      ChestManager.user_id == user.id)
    )).scalar_one_or_none()
    if exists is None:
        db.add(ChestManager(collector_id=collector.id, user_id=user.id))
    collector.management_token = None
    await db.commit()
    return {"ok": True, "slug": collector.slug}


@router.delete("/{slug}/managers/{manager_user_id}")
async def remove_manager(slug: str, manager_user_id: int, user: User = Depends(get_web_user),
                         db: AsyncSession = Depends(get_db)):
    collector = await _get_own_collector(db, slug, user)
    await db.execute(delete(ChestManager).where(ChestManager.collector_id == collector.id,
                                                ChestManager.user_id == manager_user_id))
    await db.commit()
    return {"ok": True}


@router.post("/{slug}/managers/leave")
async def leave_managers(slug: str, user: User = Depends(get_web_user),
                         db: AsyncSession = Depends(get_db)):
    collector, role = await _get_collector_access(db, slug, user)
    if role != "manager":
        raise HTTPException(status_code=400, detail="Owner cannot leave own roster")
    await db.execute(delete(ChestManager).where(ChestManager.collector_id == collector.id,
                                                ChestManager.user_id == user.id))
    await db.commit()
    return {"ok": True}


class LanguagePayload(BaseModel):
    language: str


@router.patch("/{slug}/language")
async def update_language(slug: str, payload: LanguagePayload,
                          user: User = Depends(get_web_user),
                          db: AsyncSession = Depends(get_db)):
    collector, _ = await _get_collector_access(db, slug, user)
    collector.language = payload.language
    await db.commit()
    return {"ok": True}


class EmcMonsters(BaseModel):
    hydra: float = Field(default=1.0, ge=0.01, le=1000.0)
    undead: float = Field(default=1.0, ge=0.01, le=1000.0)
    arachna: float = Field(default=1.0, ge=0.01, le=1000.0)
    shadow: float = Field(default=1.0, ge=0.01, le=1000.0)


class EmcRange(BaseModel):
    # «from» — зарезервированное слово Python, поэтому через alias (в JSON ключ именно from/to)
    from_level: int = Field(alias="from", ge=100, le=600)
    to_level: int = Field(alias="to", ge=100, le=600)
    k: float = Field(default=1.0, ge=0.01, le=1000.0)
    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def _ordered(self):
        if self.from_level > self.to_level:
            raise ValueError("range from > to")
        return self


_BAND_KEYS = {str(h) for h in range(100, 601, 10)} | {f"L{h}" for h in range(100, 601)}   # «310» = Герой 310–319; «L315» = ровно Герой 315
_MONSTERS = ("hydra", "undead", "arachna", "shadow")


def _check_bands(bands: dict) -> dict:
    for band, k in bands.items():
        if band not in _BAND_KEYS:
            raise ValueError(f"unknown hero band {band!r}")
        if not 0.0 <= k <= 1000.0:
            raise ValueError("band multiplier must be 0…1000")
    return bands


_BAND_KEYS = {str(h) for h in range(100, 601, 10)} | {f"L{h}" for h in range(100, 601)}   # «310» = Герой 310–319; «L315» = ровно Герой 315
_MONSTERS = ("hydra", "undead", "arachna", "shadow")


def _check_bands(bands: dict) -> dict:
    for band, k in bands.items():
        if band not in _BAND_KEYS:
            raise ValueError(f"unknown hero band {band!r}")
        if not 0.0 <= k <= 1000.0:
            raise ValueError("band multiplier must be 0…1000")
    return bands


class EmcSettings(BaseModel):
    """Рычаги квоты emc_table. Саму цель считает страница (web/src/lib/emcQuota.js) — здесь
    только хранение и границы множителей 0.01…1000 (число можно вписать руками; фейдер ходит в 0.1…3)."""
    global_k: float = Field(default=1.0, alias="global", ge=0.01, le=1000.0)
    monsters: EmcMonsters = Field(default_factory=EmcMonsters)
    ranges: List[EmcRange] = Field(default_factory=list, max_length=10)
    # пульт (2026-10-20): множитель монстра на ступень Героя и выключенные монстры
    cells: Dict[str, Dict[str, float]] = Field(default_factory=dict)
    off: List[Literal["hydra", "undead", "arachna", "shadow"]] = Field(default_factory=list, max_length=4)
    model_config = {"populate_by_name": True}

    @field_validator("cells")
    @classmethod
    def _cells_ok(cls, v):
        for monster, bands in v.items():
            if monster not in _MONSTERS:
                raise ValueError(f"unknown monster {monster!r}")
            _check_bands(bands)
        return v


class MixEntry(BaseModel):
    """Фейдер пульта на один тип сундука: on — не mute; all — множитель «на все уровни»;
    bands — поправка отдельных ступеней Героя поверх него."""
    on: bool = True
    all: float = Field(default=1.0, ge=0.01, le=1000.0)
    bands: Dict[str, float] = Field(default_factory=dict, max_length=600)
    # set — число штук, заданное вручную (для типов, у которых клан штук не называет)
    set: Optional[int] = Field(default=None, ge=0, le=9999)

    @field_validator("bands")
    @classmethod
    def _bands_ok(cls, v):
        return _check_bands(v)


class Mix(BaseModel):
    # w — очки за сундук по id шкалы («Epic Crypt 35», «Citadel 25», «Epic Fire Hydra»…);
    # epic — фейдер ориентира по эпик-склепам (режим «Количество» вкладки Crypts)
    w: Dict[str, MixEntry] = Field(default_factory=dict, max_length=80)
    # c — штуки по типам склепов (режим «Количество» вкладки Crypts), те же ключи, что у w
    c: Dict[str, MixEntry] = Field(default_factory=dict, max_length=80)
    epic: Optional[MixEntry] = None
    # g — главный фейдер консоли пульта (владелец 2026-10-26): множитель очков всех типов группы —
    # crypts (склепы и цитадели) или emc (эпические монстры); ключ вне этих двух не принимается
    g: Dict[Literal["crypts", "emc"], MixEntry] = Field(default_factory=dict)

    @field_validator("w", "c")
    @classmethod
    def _keys_ok(cls, v):
        for key in v:
            if not key or len(key) > 60:
                raise ValueError("bad mixer key")
        return v


class TierPreset(BaseModel):
    """Свой вариант пресета T5–T9 в пульте: очки за сундук поверх общего пресета (CHEST_PRESETS),
    норма очков за 2 недели, минимум эпик-склепов и число EMC (None = не задано)."""
    points: Dict[str, float] = Field(default_factory=dict, max_length=60)
    norm: Optional[float] = Field(default=None, ge=0, le=1000000)
    epic: Optional[float] = Field(default=None, ge=0, le=100000)
    emc: Optional[float] = Field(default=None, ge=0, le=100000)
    # сундуки общего пресета, которые клан убрал из своего варианта; добавленные клан хранит прямо в points
    removed: List[str] = Field(default_factory=list, max_length=60)

    @field_validator("removed")
    @classmethod
    def _removed_ok(cls, v):
        if any((not key or len(key) > 60) for key in v):
            raise ValueError("bad preset removed")
        return v

    @field_validator("points")
    @classmethod
    def _points_ok(cls, v):
        for key, val in v.items():
            if not key or len(key) > 60 or not (0 <= val <= 100000):
                raise ValueError("bad preset points")
        return v


class MixerPreset(BaseModel):
    """Пресет пульта (слот 1–3): положения всех фейдеров + рычаги EMC, чтобы клан мог переключаться
    между наборами настроек («мягкий», «строгий», «на сезон»…)."""
    name: str = Field(default="", max_length=30)
    norm: float = Field(default=1.0, ge=0.01, le=1000.0)
    weights: float = Field(default=1.0, ge=0.01, le=1000.0)
    mix: "Mix" = Field(default_factory=lambda: Mix())
    emc: Optional[EmcSettings] = None
    # правки пресетов T5–T9 клана на момент сохранения набора (общие пресеты сервера не меняются никогда)
    tier_presets: Dict[Literal["T5", "T6", "T7", "T8", "T9"], TierPreset] = Field(default_factory=dict)
    model_config = {"populate_by_name": True}


class PersonalScale(BaseModel):
    """«Персонализированный учёт по Герою»: тумблер отдельно на каждой квоте (crypts — слот 1,
    emc — слот 2; клан вправе взять только часть) + рычаги шкалы (norm — множитель нормы,
    weights — множитель очков за сундук, ranges — множители нормы по диапазонам Героев).
    Саму шкалу считает страница (web/src/lib/heroQuota.js) — здесь хранение и границы 0.01…1000."""
    crypts: bool = False
    emc: bool = False
    norm: float = Field(default=1.0, ge=0.01, le=1000.0)
    weights: float = Field(default=1.0, ge=0.01, le=1000.0)
    ranges: List[EmcRange] = Field(default_factory=list, max_length=10)
    mix: Mix = Field(default_factory=Mix)
    presets: Dict[Literal["1", "2", "3"], MixerPreset] = Field(default_factory=dict)
    tier_presets: Dict[Literal["T5", "T6", "T7", "T8", "T9"], TierPreset] = Field(default_factory=dict)
    model_config = {"populate_by_name": True}


class QuotaIn(BaseModel):
    # Квот две: слот 1 «Crypts» (склепы и цитадели), слот 2 «EMC» (эпические монстры). «Всего» —
    # производная, не слот. emc_table у слота 2 выставляет тумблер personal (см. PATCH /season);
    # рычаги emc хранятся и при fixed, чтобы выключение тумблера не стирало настройку.
    slot: int = Field(ge=1, le=2)
    name: str = Field(min_length=1, max_length=40)
    target: Optional[int] = Field(default=None, ge=0)
    mode: Literal["fixed", "emc_table"] = "fixed"
    emc: Optional[EmcSettings] = None


def _quota_to_json(q: "QuotaIn") -> dict:
    out = q.model_dump(include={"slot", "name", "target", "mode"})
    if q.emc is not None or q.mode == "emc_table":
        # цели в JSON хранятся под ключами from/to/global — как их читает страница
        out["emc"] = (q.emc or EmcSettings()).model_dump(by_alias=True)
    return out


class SeasonSettingsPayload(BaseModel):
    timezone_offset_minutes: Optional[int] = None
    period_start: Optional[datetime] = None
    period_end: Optional[datetime] = None
    target_points: Optional[int] = None
    target_chests: Optional[int] = None
    quotas: Optional[List[QuotaIn]] = Field(default=None, max_length=2)
    personal: Optional[PersonalScale] = None

    @field_validator("quotas")
    @classmethod
    def _unique_slots(cls, v):
        if v is not None and len({q.slot for q in v}) != len(v):
            raise ValueError("duplicate quota slot")
        return v


class LeaderSettingsPayload(BaseModel):
    leader_canonical_name: Optional[str] = None
    leader_excluded_catalog_ids: List[str] = []


@router.patch("/{slug}/leader")
async def update_leader_settings(slug: str, payload: LeaderSettingsPayload,
                                  user: User = Depends(get_web_user),
                                  db: AsyncSession = Depends(get_db)):
    collector = await _get_own_collector(db, slug, user)
    if payload.leader_canonical_name is not None:
        # Validate name exists: check PlayerAlias first, then raw sender_canonical
        alias_hit = (await db.execute(
            select(PlayerAlias.canonical_name)
            .where(PlayerAlias.collector_id == collector.id,
                   PlayerAlias.canonical_name == payload.leader_canonical_name)
        )).scalar_one_or_none()
        sender_hit = None
        if alias_hit is None:
            sender_hit = (await db.execute(
                select(Chest.sender_canonical)
                .where(Chest.collector_id == collector.id,
                       Chest.sender_canonical == payload.leader_canonical_name)
                .limit(1)
            )).scalar_one_or_none()
        if alias_hit is None and sender_hit is None:
            raise HTTPException(status_code=400, detail="Unknown player")
    collector.leader_canonical_name = payload.leader_canonical_name
    collector.leader_excluded_catalog_ids = payload.leader_excluded_catalog_ids
    await db.commit()
    return {"ok": True}


@router.patch("/{slug}/season")
async def update_season_settings(slug: str, payload: SeasonSettingsPayload,
                                  user: User = Depends(get_web_user),
                                  db: AsyncSession = Depends(get_db)):
    collector = await _get_own_collector(db, slug, user)

    effective_start = (payload.period_start if payload.period_start is not None
                       else collector.period_start)
    effective_end = (payload.period_end if payload.period_end is not None
                     else collector.period_end)
    if (effective_start is not None and effective_end is not None
            and effective_end <= effective_start):
        raise HTTPException(status_code=400, detail="period_end must be after period_start")

    if payload.timezone_offset_minutes is not None:
        collector.timezone_offset_minutes = payload.timezone_offset_minutes
    if payload.period_start is not None:
        collector.period_start = payload.period_start
    if payload.period_end is not None:
        collector.period_end = payload.period_end
    if payload.target_points is not None:
        collector.target_points = payload.target_points
    if payload.target_chests is not None:
        collector.target_chests = payload.target_chests
    if payload.quotas is not None:
        # коэффициенты храним только у персональных квот — у fixed они ни на что не влияют
        collector.quotas = [_quota_to_json(q) for q in sorted(payload.quotas, key=lambda q: q.slot)]
    if payload.personal is not None:
        collector.personal_scale = payload.personal.model_dump(by_alias=True)
    # Тумблер EMC — единственный источник личной цели слота 2: emc_table ⇔ включён (слот
    # создаётся, если его не было; рычаги EMC при выключении сохраняются). Тумблер Crypts
    # хранится только в personal_scale — страница считает личную цель слота 1 сама.
    emc_on = bool((collector.personal_scale or {}).get("emc"))
    quotas = [dict(q) for q in (collector.quotas or [])]
    if emc_on and not any(q["slot"] == 2 for q in quotas):
        quotas.append({"slot": 2, "name": "EMC", "target": None, "mode": "fixed"})
    for q in quotas:
        if q["slot"] == 2:
            q["mode"] = "emc_table" if emc_on else "fixed"
            if emc_on and "emc" not in q:
                q["emc"] = EmcSettings().model_dump(by_alias=True)
    collector.quotas = sorted(quotas, key=lambda q: q["slot"])
    if payload.period_start is not None or payload.period_end is not None:
        collector.stopped_at = None

    await db.commit()
    # будильник закрытия сезонов пересчитывает ближайший конец (после commit, чтобы он увидел новые даты)
    import chest_history
    chest_history.poke_archive()
    return {"ok": True}


@router.post("/{slug}/close-season")
async def close_season_early(slug: str, user: User = Depends(get_web_user),
                              db: AsyncSession = Depends(get_db)):
    collector = await _get_own_collector(db, slug, user)
    if collector.period_start is None or collector.period_end is None:
        raise HTTPException(status_code=400, detail="No active season")

    now = datetime.utcnow()
    in_season = await season_conditions(db, collector)
    rows = await query_summary_rows(db, collector)
    summary = pivot_summary(
        collector.kingdom, collector.clan, rows,
        leader_name=collector.leader_canonical_name,
        leader_excluded=frozenset(collector.leader_excluded_catalog_ids or []),
        quota_slots=quota_slots_of(collector.quotas),
    )
    await enrich_with_profiles(db, collector.id, summary, collector.quotas)

    db.add(ChestSeasonHistory(
        collector_id=collector.id,
        period_start=collector.period_start,
        period_end=now,
        target_points_snapshot=collector.target_points,
        target_chests_snapshot=collector.target_chests,
        quotas_snapshot=list(collector.quotas or []),
        summary_json=summary,
    ))
    await remove_archived_chests(db, collector.id, in_season)
    season_start, quotas = collector.period_start, list(collector.quotas or [])
    collector.period_start = None
    collector.period_end = None
    collector.stopped_at = now
    await db.commit()
    # даты сезона у сборщика — время клана, а now — UTC
    import season_report
    season_report.schedule_report(collector, summary, season_start,
                                  now + timedelta(minutes=collector.timezone_offset_minutes or 0), quotas)
    return {"ok": True}


@router.delete("/{slug}")
async def delete_collector(slug: str, user: User = Depends(get_web_user),
                           db: AsyncSession = Depends(get_db)):
    collector = await _get_own_collector(db, slug, user)
    await purge_collector(db, collector.id)
    await db.commit()
    return {"ok": True}


@router.get("/{slug}/stats.csv")
async def dashboard_stats_csv(slug: str, user: User = Depends(get_web_user),
                              db: AsyncSession = Depends(get_db)):
    """Статистика для подбора коэффициентов квоты EM (спека 02): по строке на игрока в каждом
    закрытом сезоне + текущем — войска G/S/M, Герой, очки, сундуки каждой квоты. Сезоны,
    закрытые до спеки 02, без войск/Героя (пусто) — не падают."""
    import csv
    import io
    from fastapi.responses import Response
    collector, _ = await _get_collector_access(db, slug, user)

    seasons = (await db.execute(
        select(ChestSeasonHistory).where(ChestSeasonHistory.collector_id == collector.id)
        .order_by(ChestSeasonHistory.period_start)
    )).scalars().all()
    blocks = []
    for sn in seasons:
        quotas = sn.quotas_snapshot if sn.quotas_snapshot is not None else (
            [{"slot": 1, "name": "Epic Crypts"}])
        blocks.append((sn.period_start, sn.period_end, sn.summary_json.get("players", []), quotas))
    if collector.period_start is not None:
        rows = await query_summary_rows(db, collector)
        live = pivot_summary(collector.kingdom, collector.clan, rows,
                             leader_name=collector.leader_canonical_name,
                             leader_excluded=frozenset(collector.leader_excluded_catalog_ids or []),
                             quota_slots=quota_slots_of(collector.quotas))
        await enrich_with_profiles(db, collector.id, live, collector.quotas)
        blocks.append((collector.period_start, collector.period_end, live["players"], collector.quotas or []))

    quota_names = []
    for *_, quotas in blocks:
        for q in quotas:
            if q["name"] not in quota_names:
                quota_names.append(q["name"])

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["season_start", "season_end", "player", "G", "S", "M", "hero", "points", *quota_names])
    for start, end, players, quotas in blocks:
        slot_by_name = {q["name"]: str(q["slot"]) for q in quotas}
        for p in players:
            troop = p.get("troop_level") or ""
            gsm = [troop[1:2], troop[4:5], troop[7:8]] if troop else ["", "", ""]
            counts = p.get("quotas") or ({"1": p.get("quota_chests", 0)} if "quota_chests" in p else {})
            w.writerow([
                start.isoformat() if start else "", end.isoformat() if end else "", p["name"], *gsm,
                p.get("hero_level") or "", p.get("points", 0),
                *[counts.get(slot_by_name[n], "") if n in slot_by_name else "" for n in quota_names],
            ])
    # BOM — чтобы Excel сразу открыл кириллицу правильно
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="chests-stats-{collector.kingdom}.csv"'})


@router.get("/{slug}/history")
async def get_dashboard_history(slug: str, user: User = Depends(get_web_user),
                                db: AsyncSession = Depends(get_db)):
    collector, _ = await _get_collector_access(db, slug, user)
    return {"seasons": await build_history_list(db, collector.id)}


@router.get("/{slug}/name-pool")
async def get_name_pool(slug: str, user: User = Depends(get_web_user),
                        db: AsyncSession = Depends(get_db)):
    """Правильные имена клана для подсказок в списке «Игроки»: исправленные имена из словаря и все имена
    из архива закрытых сезонов. Подсказка только предлагает — подставляет имя человек."""
    collector, _ = await _get_collector_access(db, slug, user)
    names: set[str] = set()
    for n in (await db.execute(
        select(PlayerAlias.canonical_name).where(PlayerAlias.collector_id == collector.id)
    )).scalars().all():
        if n and n.strip():
            names.add(n.strip())
    for summary in (await db.execute(
        select(ChestSeasonHistory.summary_json).where(ChestSeasonHistory.collector_id == collector.id)
    )).scalars().all():
        for p in (summary or {}).get("players", []):
            n = (p.get("name") or "").strip()
            if n:
                names.add(n)
    return {"names": sorted(names, key=str.lower)}


@router.get("/{slug}/history/{season_id}")
async def get_dashboard_history_detail(slug: str, season_id: int,
                                       user: User = Depends(get_web_user),
                                       db: AsyncSession = Depends(get_db)):
    collector, _ = await _get_collector_access(db, slug, user)
    detail = await build_history_detail(db, collector.id, season_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Season not found")
    return detail
