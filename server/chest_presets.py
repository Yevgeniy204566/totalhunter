"""
chest_presets.py — пресет учёта сундуков целиком (владелец 2026-12-16).

Хозяин ростера сохраняет всю методику клана (сундуки, очки, квоты, цель, «Пульт») под названием; другой хозяин
загружает её одной кнопкой. Пресет — копия: после загрузки клан от него не зависит.
Пресеты владельца сервиса (OWNER_EMAIL) видят все, остальные — только свои.
"""
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from chest_dashboard import PersonalScale, _get_own_collector, _lock_collector
from database import get_db
from models import ChestConfiguration, ChestSharedPreset, ChestTypeAlias, User
from web_routes import get_web_user

router = APIRouter(prefix="/web/dashboard/chests", tags=["chest-presets"])

OWNER_EMAIL = os.environ.get("OWNER_EMAIL", "")
MAX_PRESETS_PER_USER = 20


class SavePresetPayload(BaseModel):
    name: str = Field(max_length=60)

    @field_validator("name")
    @classmethod
    def _clean(cls, v):
        v = " ".join(v.split())
        if not v:
            raise ValueError("empty preset name")
        return v


class LoadPresetPayload(BaseModel):
    preset_id: int


def _is_public_author(user: User) -> bool:
    return bool(OWNER_EMAIL) and user.email == OWNER_EMAIL


def _visible_to(user: User):
    own = ChestSharedPreset.user_id == user.id
    if not OWNER_EMAIL:
        return own
    return or_(own, ChestSharedPreset.user_id.in_(select(User.id).where(User.email == OWNER_EMAIL)))


async def _collector_parts(db: AsyncSession, collector_id: int) -> tuple[list, list]:
    configs = (await db.execute(select(ChestConfiguration).where(
        ChestConfiguration.collector_id == collector_id))).scalars().all()
    aliases = (await db.execute(select(ChestTypeAlias).where(
        ChestTypeAlias.collector_id == collector_id))).scalars().all()
    return configs, aliases


@router.get("/shared-presets")
async def list_shared_presets(user: User = Depends(get_web_user), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(
        select(ChestSharedPreset.id, ChestSharedPreset.name, ChestSharedPreset.user_id)
        .where(_visible_to(user)).order_by(ChestSharedPreset.name))).all()
    return {"public_author": _is_public_author(user),
            "presets": [{"id": r.id, "name": r.name, "mine": r.user_id == user.id} for r in rows]}


@router.post("/{slug}/save-preset")
async def save_preset(slug: str, payload: SavePresetPayload, user: User = Depends(get_web_user),
                      db: AsyncSession = Depends(get_db)):
    collector = await _get_own_collector(db, slug, user)
    configs, aliases = await _collector_parts(db, collector.id)
    counted = [c for c in configs if c.is_in_pattern]
    counted_ids = {c.catalog_id for c in counted}
    data = {
        "chests": [{"catalog_id": c.catalog_id, "custom_name": c.custom_name, "points": c.points,
                    "quota_slot": c.quota_slot} for c in counted],
        "aliases": {a.raw_type: a.catalog_id for a in aliases if a.catalog_id in counted_ids},
        "quotas": collector.quotas or [],
        "target_points": collector.target_points,
        # три личных набора пульта — черновики автора, в методику не входят
        "personal_scale": {k: v for k, v in collector.personal_scale.items() if k != "presets"}
                          if collector.personal_scale else None,
    }
    preset = (await db.execute(select(ChestSharedPreset).where(
        ChestSharedPreset.user_id == user.id, ChestSharedPreset.name == payload.name))).scalar_one_or_none()
    if preset:
        preset.data = data
        preset.updated_at = datetime.now(timezone.utc)
    else:
        count = (await db.execute(select(func.count()).select_from(ChestSharedPreset).where(
            ChestSharedPreset.user_id == user.id))).scalar_one()
        if count >= MAX_PRESETS_PER_USER:
            raise HTTPException(status_code=400, detail=f"Too many presets (max {MAX_PRESETS_PER_USER})")
        preset = ChestSharedPreset(user_id=user.id, name=payload.name, data=data)
        db.add(preset)
    try:
        await db.commit()
    except IntegrityError:   # два одновременных сохранения под одним названием
        await db.rollback()
        raise HTTPException(status_code=409, detail="Preset is being saved, try again")
    return {"ok": True, "id": preset.id}


@router.post("/{slug}/load-preset")
async def load_preset(slug: str, payload: LoadPresetPayload, user: User = Depends(get_web_user),
                      db: AsyncSession = Depends(get_db)):
    collector = await _get_own_collector(db, slug, user)
    preset = (await db.execute(select(ChestSharedPreset).where(
        ChestSharedPreset.id == payload.preset_id, _visible_to(user)))).scalar_one_or_none()
    if not preset:
        raise HTTPException(status_code=404, detail="Preset not found")
    await _lock_collector(db, collector.id)
    data = preset.data
    configs, aliases = await _collector_parts(db, collector.id)

    by_id = {c.catalog_id: c for c in configs}
    for config in configs:   # сундук вне пресета выходит из учёта, но его название и очки остаются
        config.is_in_pattern, config.quota_slot = False, None
    for item in data["chests"]:
        config = by_id.get(item["catalog_id"])
        if config is None:
            config = ChestConfiguration(collector_id=collector.id, catalog_id=item["catalog_id"])
            db.add(config)
        config.custom_name, config.points = item["custom_name"], item["points"]
        config.is_in_pattern, config.quota_slot = True, item["quota_slot"]

    known_raw = {a.raw_type for a in aliases}   # собственная привязка клана главнее привязки из пресета
    for raw_type, catalog_id in data["aliases"].items():
        if raw_type not in known_raw:
            db.add(ChestTypeAlias(collector_id=collector.id, raw_type=raw_type, catalog_id=catalog_id))

    collector.quotas = data["quotas"]
    collector.target_points = data["target_points"]
    own_sets = (collector.personal_scale or {}).get("presets")
    scale = data["personal_scale"]
    if own_sets:   # персональный учёт в пресете выключен — полный набор полей нужен странице, чтобы хранить наборы
        scale = {**(scale or PersonalScale().model_dump(by_alias=True)), "presets": own_sets}
    collector.personal_scale = scale
    await db.commit()
    return {"ok": True}


@router.delete("/shared-presets/{preset_id}")
async def delete_shared_preset(preset_id: int, user: User = Depends(get_web_user),
                               db: AsyncSession = Depends(get_db)):
    preset = (await db.execute(select(ChestSharedPreset).where(
        ChestSharedPreset.id == preset_id, ChestSharedPreset.user_id == user.id))).scalar_one_or_none()
    if not preset:
        raise HTTPException(status_code=404, detail="Preset not found")
    await db.delete(preset)
    await db.commit()
    return {"ok": True}
