"""Время одно и линейное — часы сервера (владелец 2026-11-28, «без других трактовок»): сундук попадает в тот
учёт, который идёт в момент, когда сервер его получил. Часы ПК бота, пояс и время сбора на выбор сезона не
влияют. Живой случай ELDORADO: пояс клана UTC+3, часы ПК UTC+2 — отправленные после закрытия сезона 2275
сундуков получили время раньше начала нового сезона и не показывались нигде."""
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select

from main import app
from chest_history import archive_one, run_archive_tick
from models import Chest, ChestSeasonHistory
from tests.test_chest_stale_players import _setup, _cabinet_names, _names


def _chest(c, name, collected_at, created_at):
    return Chest(collector_id=c.id, chest_type_raw="Epic Arachne", chest_type_canonical="Epic Arachne",
                 sender_raw=name, sender_canonical=name, collected_at=collected_at, created_at=created_at)


async def _public(c):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(f"/api/v1/chests/summary/{c.slug}")


async def _rolled_season(db, c, closed_ago=timedelta(minutes=30), tz=180):
    """Сезон, открытый сервером closed_ago назад: начало (цифры клана) = конец прошлого."""
    opened = datetime.utcnow().replace(microsecond=0) - closed_ago
    start = opened + timedelta(minutes=tz)
    c.timezone_offset_minutes = tz
    c.period_start, c.period_end = start, start + timedelta(days=14)
    db.add(ChestSeasonHistory(collector_id=c.id, period_start=start - timedelta(days=14), period_end=start,
                              summary_json={"players": []}, closed_at=opened))
    return start, opened


@pytest.mark.asyncio
async def test_chests_sent_after_close_with_earlier_pc_time_are_shown(db_session):
    _, token, c = await _setup(db_session)
    start, opened = await _rolled_season(db_session, c)
    db_session.add_all([
        _chest(c, "OtherZone", start - timedelta(minutes=30), opened + timedelta(minutes=8)),
        _chest(c, "Late", start - timedelta(days=2), opened + timedelta(minutes=9)),
    ])
    await db_session.commit()

    r = await _public(c)

    assert _names(r) == {"OtherZone", "Late"}
    assert r.json()["updated_at"] is not None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert await _cabinet_names(client, token) == {"OtherZone", "Late"}


@pytest.mark.asyncio
async def test_late_chests_stay_visible_after_owner_changes_timezone(db_session):
    _, _, c = await _setup(db_session)
    start, opened = await _rolled_season(db_session, c)
    c.timezone_offset_minutes = 120
    db_session.add(_chest(c, "Late", start - timedelta(minutes=30), opened + timedelta(minutes=8)))
    await db_session.commit()

    assert _names(await _public(c)) == {"Late"}


@pytest.mark.asyncio
async def test_leftover_received_before_season_opened_is_not_shown(db_session):
    _, _, c = await _setup(db_session)
    start, opened = await _rolled_season(db_session, c)
    db_session.add_all([
        _chest(c, "Leftover", start - timedelta(days=20), opened - timedelta(days=20)),
        _chest(c, "New", start + timedelta(minutes=1), opened + timedelta(minutes=1)),
    ])
    await db_session.commit()

    assert _names(await _public(c)) == {"New"}


@pytest.mark.asyncio
async def test_pc_clock_ahead_of_clan_zone_chests_after_end_are_shown(db_session):
    _, _, c = await _setup(db_session)
    now = datetime.utcnow()
    c.timezone_offset_minutes = -120
    c.period_start, c.period_end = now - timedelta(days=7), now - timedelta(minutes=60)   # ещё не закрыт: -120
    db_session.add(_chest(c, "Ahead", now, now))
    await db_session.commit()

    assert _names(await _public(c)) == {"Ahead"}


@pytest.mark.asyncio
async def test_season_set_by_hand_shows_chests_received_after_its_real_start(db_session):
    # истории нет: начало выставил хозяин в поясе клана UTC+3, часы бота отстают на час
    _, _, c = await _setup(db_session)
    now = datetime.utcnow()
    c.timezone_offset_minutes = 180
    c.period_start = now + timedelta(minutes=180) - timedelta(minutes=30)   # реально открыт 30 минут назад
    c.period_end = c.period_start + timedelta(days=7)
    db_session.add_all([
        _chest(c, "Skewed", c.period_start - timedelta(minutes=40), now - timedelta(minutes=5)),
        _chest(c, "Before", c.period_start - timedelta(days=3), now - timedelta(days=3)),
    ])
    await db_session.commit()

    assert _names(await _public(c)) == {"Skewed"}


@pytest.mark.asyncio
async def test_sent_before_season_start_is_not_in_it_whatever_the_pc_clock_says(db_session):
    _, _, c = await _setup(db_session)
    start, opened = await _rolled_season(db_session, c)
    db_session.add(_chest(c, "SentEarlier", start + timedelta(hours=1), opened - timedelta(minutes=1)))
    await db_session.commit()

    assert _names(await _public(c)) == set()


@pytest.mark.asyncio
async def test_archive_splits_chests_exactly_at_season_end_by_send_time(db_session):
    _, _, c = await _setup(db_session)
    start, opened = await _rolled_season(db_session, c, closed_ago=timedelta(days=14, minutes=5))
    end = c.period_end
    boundary = opened + timedelta(days=14)   # конец сезона по часам сервера, 5 минут назад
    db_session.add_all([
        _chest(c, "Late", start - timedelta(minutes=30), opened + timedelta(minutes=8)),
        _chest(c, "Ahead", end + timedelta(minutes=30), boundary - timedelta(minutes=1)),
        _chest(c, "AfterEnd", end - timedelta(hours=5), boundary + timedelta(minutes=1)),
        _chest(c, "Leftover", start - timedelta(days=20), opened - timedelta(days=20)),
    ])
    await db_session.commit()

    await archive_one(db_session, c)
    await db_session.commit()

    new_row = (await db_session.execute(select(ChestSeasonHistory).where(
        ChestSeasonHistory.period_end == end))).scalar_one()
    assert {p["name"] for p in new_row.summary_json["players"]} == {"Late", "Ahead"}
    left = (await db_session.execute(select(Chest.sender_raw))).scalars().all()
    assert set(left) == {"AfterEnd", "Leftover"}
    assert _names(await _public(c)) == {"AfterEnd"}   # отправлен после конца — идёт в новый сезон


@pytest.mark.asyncio
async def test_catch_up_keeps_later_periods_chests_for_their_period(db_session):
    _, _, c = await _setup(db_session)
    now = datetime.utcnow()
    start = now - timedelta(days=16)
    c.timezone_offset_minutes = 0
    c.period_start, c.period_end = start, start + timedelta(days=7)
    db_session.add_all([
        _chest(c, "First", start + timedelta(days=1), start + timedelta(days=1)),
        _chest(c, "Second", start + timedelta(days=8), start + timedelta(days=8)),
        _chest(c, "Current", now - timedelta(hours=1), now - timedelta(hours=1)),
    ])
    await db_session.commit()

    assert await run_archive_tick(db_session) == 2

    rows = (await db_session.execute(
        select(ChestSeasonHistory).order_by(ChestSeasonHistory.period_start))).scalars().all()
    assert [[p["name"] for p in r.summary_json["players"]] for r in rows] == [["First"], ["Second"]]
    await db_session.refresh(c)
    assert _names(await _public(c)) == {"Current"}


@pytest.mark.asyncio
async def test_manual_close_takes_every_chest_of_open_season(db_session):
    _, token, c = await _setup(db_session)
    now = datetime.utcnow()
    c.timezone_offset_minutes = 180
    c.period_start, c.period_end = now - timedelta(days=3), now + timedelta(days=3)
    db_session.add(_chest(c, "Ahead", now + timedelta(hours=3), now))   # часы ПК впереди UTC
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post(f"/web/dashboard/chests/{c.slug}/close-season",
                              headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    row = (await db_session.execute(select(ChestSeasonHistory))).scalar_one()
    assert [p["name"] for p in row.summary_json["players"]] == ["Ahead"]
    assert (await db_session.execute(select(Chest))).scalars().all() == []
