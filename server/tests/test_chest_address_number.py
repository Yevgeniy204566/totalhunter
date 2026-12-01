"""
Адреса таблиц одного клана (владелец 2026-12-01): кто первым завёл учёт — адрес без номера (/c/229/eldorado),
следующие — /c/229/eldorado/2, /3 и дальше. Номер закрепляется за таблицей навсегда.
"""
import os
import secrets
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select

from main import app
from models import ChestCollector, User


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _bot(db):
    u = User(hwid=secrets.token_hex(8), ref_code=secrets.token_urlsafe(6), credits=100)
    db.add(u)
    await db.commit()
    return u.hwid


async def _send(c, hwid, clan="Eldorado", kingdom="229"):
    r = await c.post("/api/v1/chests/import", json={
        "hwid": hwid, "kingdom": kingdom, "clan": clan, "timestamp": "2026-12-01T10:00:00",
        "items": [{"chest_type": "Bank", "sender": "Ann", "timestamp": "2026-12-01T10:00:00"}]})
    assert r.status_code == 200, r.text
    return r.json()["collector_slug"]


@pytest.mark.asyncio
async def test_each_owner_of_same_clan_gets_own_numbered_address(db_session):
    bots = [await _bot(db_session) for _ in range(3)]
    async with _client() as c:
        slugs = [await _send(c, bots[0]), await _send(c, bots[1], clan="ELDORADO"), await _send(c, bots[2])]
        for slug, tail in zip(slugs, ["", "/2", "/3"]):
            page = (await c.get(f"/api/v1/chests/by/229/eldorado{tail}")).json()
            assert page["collector_slug"] == slug
            assert page["public_url"] == f"https://total-hunter.com/c/229/eldorado{tail}"
            by_slug = (await c.get(f"/api/v1/chests/summary/{slug}?neutral=1")).json()
            assert by_slug["public_path"] == f"/c/229/eldorado{tail}"
        assert (await c.get("/api/v1/chests/by/229/eldorado/4")).status_code == 404


@pytest.mark.asyncio
async def test_number_stays_with_table_and_repeat_upload_keeps_it(db_session):
    bots = [await _bot(db_session) for _ in range(4)]
    async with _client() as c:
        slugs = [await _send(c, b) for b in bots[:3]]
        await _send(c, bots[2])   # повторная отправка не заводит новый номер
        second = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slugs[1]))).scalar_one()
        from chest_history import purge_collector
        await purge_collector(db_session, second.id)
        await db_session.commit()
        assert (await c.get("/api/v1/chests/by/229/eldorado/2")).status_code == 404
        assert (await c.get("/api/v1/chests/by/229/eldorado/3")).json()["collector_slug"] == slugs[2]
        fourth = await _send(c, bots[3])
        assert (await c.get("/api/v1/chests/by/229/eldorado/4")).json()["collector_slug"] == fourth


@pytest.mark.asyncio
async def test_numbering_is_per_kingdom_and_per_address(db_session):
    a, b, c_ = [await _bot(db_session) for _ in range(3)]
    async with _client() as c:
        await _send(c, a, clan="Феникс")
        other_kingdom = await _send(c, b, clan="Феникс", kingdom="346")
        same_address = await _send(c, c_, clan="Feniks")   # тот же адрес латиницей
        assert (await c.get("/api/v1/chests/by/346/feniks")).json()["collector_slug"] == other_kingdom
        assert (await c.get("/api/v1/chests/by/229/feniks/2")).json()["collector_slug"] == same_address
