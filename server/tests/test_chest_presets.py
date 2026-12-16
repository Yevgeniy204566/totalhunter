"""Пресет учёта сундуков целиком (владелец 2026-12-16): сохранить методику клана и загрузить её в другой."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest
from sqlalchemy import select

import chest_presets
from models import ChestCollector, ChestConfiguration, ChestManager, ChestTypeAlias
from tests.test_chest_managers import BASE, _client, _collector, _user

OWNER = "boss@x.com"
PERSONAL = {"crypts": True, "emc": True, "norm": 1.2, "tier_presets": {"T9": {"norm": 14000}},
            "presets": {"1": {"name": "личный набор автора"}}}
QUOTAS = [{"slot": 1, "name": "Склепы", "target": 200, "mode": "fixed"},
          {"slot": 2, "name": "EMC", "target": None, "mode": "emc_table", "emc": {"global": 1.5}}]


@pytest.fixture(autouse=True)
def _owner_email(monkeypatch):
    monkeypatch.setattr(chest_presets, "OWNER_EMAIL", OWNER)


async def _setup(db):
    boss, boss_h = await _user(db, OWNER)
    other, other_h = await _user(db, "other@x.com")
    src = await _collector(db, boss.id, "src", clan="ELDORADO")
    dst = await _collector(db, other.id, "dst", clan="Feniks")
    src.quotas, src.target_points, src.personal_scale = QUOTAS, 14000, PERSONAL
    for cid, pts, name, on, slot in (("Epic Crypt 35", 135, "Эпик 35", True, 1), ("Pumpkin Chest", 7, None, True, None),
                                     ("Rare Crypt 25", 20, None, False, None)):
        db.add(ChestConfiguration(collector_id=src.id, catalog_id=cid, points=pts, custom_name=name,
                                  is_in_pattern=on, quota_slot=slot))
    for raw, cid in (("Тыква", "Pumpkin Chest"), ("Эпик35", "Epic Crypt 35"), ("Редкий", "Rare Crypt 25")):
        db.add(ChestTypeAlias(collector_id=src.id, raw_type=raw, catalog_id=cid))
    dst.personal_scale = {"crypts": False, "presets": {"2": {"name": "мой"}}}
    dst.target_points, dst.timezone_offset_minutes = 500, 120
    db.add(ChestConfiguration(collector_id=dst.id, catalog_id="Epic Crypt 35", points=1, is_in_pattern=False))
    db.add(ChestConfiguration(collector_id=dst.id, catalog_id="Elven Citadel 25", points=25, custom_name="Цит",
                              is_in_pattern=True, quota_slot=1))
    db.add(ChestTypeAlias(collector_id=dst.id, raw_type="Эпик35", catalog_id="Elven Citadel 25"))
    await db.commit()
    return boss, boss_h, other, other_h, src, dst


async def _save(c, h, slug="src", name="ELDORADO"):
    return await c.post(f"{BASE}/{slug}/save-preset", json={"name": name}, headers=h)


async def _list(c, h):
    return (await c.get(f"{BASE}/shared-presets", headers=h)).json()


@pytest.mark.asyncio
async def test_other_clan_loads_whole_method(db_session):
    _, boss_h, _, other_h, src, dst = await _setup(db_session)
    async with _client() as c:
        assert (await _save(c, boss_h)).status_code == 200
        p = (await _list(c, other_h))["presets"][0]
        assert (p["name"], p["mine"]) == ("ELDORADO", False)
        r = await c.post(f"{BASE}/dst/load-preset", json={"preset_id": p["id"]}, headers=other_h)
        assert r.status_code == 200, r.text

    await db_session.refresh(dst)
    cfg = {x.catalog_id: (x.points, x.custom_name, x.is_in_pattern, x.quota_slot) for x in (await db_session.execute(
        select(ChestConfiguration).where(ChestConfiguration.collector_id == dst.id)
        .execution_options(populate_existing=True))).scalars()}
    assert cfg == {"Epic Crypt 35": (135, "Эпик 35", True, 1), "Pumpkin Chest": (7, None, True, None),
                   "Elven Citadel 25": (25, "Цит", False, None)}       # вне пресета: не в учёте, но не удалён
    aliases = {a.raw_type: a.catalog_id for a in (await db_session.execute(
        select(ChestTypeAlias).where(ChestTypeAlias.collector_id == dst.id))).scalars()}
    assert aliases == {"Эпик35": "Elven Citadel 25", "Тыква": "Pumpkin Chest"}   # своя привязка главнее
    assert dst.quotas == QUOTAS and dst.target_points == 14000
    assert dst.personal_scale["norm"] == 1.2 and dst.personal_scale["tier_presets"] == PERSONAL["tier_presets"]
    assert dst.personal_scale["presets"] == {"2": {"name": "мой"}}
    assert dst.timezone_offset_minutes == 120 and dst.clan == "Feniks"


@pytest.mark.asyncio
async def test_preset_is_a_copy_and_same_name_updates_it(db_session):
    _, boss_h, _, _, src, _ = await _setup(db_session)
    async with _client() as c:
        await _save(c, boss_h)
        src.target_points = 99
        await db_session.commit()
        pid = (await _list(c, boss_h))["presets"][0]["id"]
        await c.post(f"{BASE}/src/load-preset", json={"preset_id": pid}, headers=boss_h)
        await db_session.refresh(src)
        assert src.target_points == 14000
        await _save(c, boss_h, name="  ELDORADO ")
        assert len((await _list(c, boss_h))["presets"]) == 1


@pytest.mark.asyncio
async def test_ordinary_player_preset_is_private(db_session):
    _, boss_h, _, other_h, _, _ = await _setup(db_session)
    async with _client() as c:
        assert (await _save(c, other_h, "dst", "Мой")).status_code == 200
        mine, boss = await _list(c, other_h), await _list(c, boss_h)
        assert mine["public_author"] is False and boss["public_author"] is True
        assert boss["presets"] == []
        pid = mine["presets"][0]["id"]
        assert (await c.post(f"{BASE}/src/load-preset", json={"preset_id": pid}, headers=boss_h)).status_code == 404
        assert (await c.delete(f"{BASE}/shared-presets/{pid}", headers=boss_h)).status_code == 404
        assert (await c.delete(f"{BASE}/shared-presets/{pid}", headers=other_h)).status_code == 200
        assert (await _list(c, other_h))["presets"] == []


@pytest.mark.asyncio
async def test_only_roster_owner_saves_and_loads(db_session):
    _, boss_h, other, other_h, src, _ = await _setup(db_session)
    db_session.add(ChestManager(collector_id=src.id, user_id=other.id))
    await db_session.commit()
    async with _client() as c:
        await _save(c, boss_h)
        pid = (await _list(c, boss_h))["presets"][0]["id"]
        assert (await _save(c, other_h, "src", "x")).status_code == 403
        assert (await c.post(f"{BASE}/src/load-preset", json={"preset_id": pid}, headers=other_h)).status_code == 403
        assert (await _save(c, boss_h, name="   ")).status_code == 422
