"""Отправленный на сервер сундук не пропадает и не задваивается (владелец 2026-11-28): пока сервер не закрыл
учёт — он идёт в него, после закрытия — в новый, какие бы часы и пояса ни стояли. Живой случай ELDORADO:
пояс клана UTC+3, часы ПК UTC+2 — отправленные после закрытия сезона 2275 сундуков получили время раньше начала
нового сезона и не показывались нигде."""
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select

from main import app
from chest_history import archive_one, run_archive_tick
from models import Chest, ChestArchivedKey, ChestSeasonHistory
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
async def test_hand_set_season_keeps_chests_never_archived(db_session):
    # хозяин выставил начало вручную (прошлый учёт не закрывался): отправленное за пару часов до начала, но
    # собранное после него по часам ПК, остаётся в таблице (случай PHOENIX, 764 сундука)
    _, _, c = await _setup(db_session)
    now = datetime.utcnow()
    c.timezone_offset_minutes = -120
    c.period_start, c.period_end = now - timedelta(hours=1), now + timedelta(days=7)
    db_session.add(_chest(c, "Kept", now - timedelta(minutes=30), now - timedelta(minutes=30)))
    c.timezone_offset_minutes = -240   # начало по поясу — позже отправки
    await db_session.commit()

    assert _names(await _public(c)) == {"Kept"}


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


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [False, True])
async def test_resend_after_season_close_is_not_counted_twice(db_session, manual):
    user, token, c = await _setup(db_session)
    user.credits = 100
    c.timezone_offset_minutes = 0
    now = datetime.utcnow().replace(microsecond=0)
    c.period_start, c.period_end = now - timedelta(days=7), now + timedelta(days=7)
    await db_session.commit()
    batch = {"hwid": user.hwid, "kingdom": "K1", "clan": "ClanA", "timestamp": now.isoformat(),
             "items": [{"chest_type": "Epic Arachne", "sender": "P1",
                        "timestamp": (now - timedelta(hours=2)).isoformat()}]}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/api/v1/chests/import", json=batch)).json()["count"] == 1
        if manual:
            await client.post(f"/web/dashboard/chests/{c.slug}/close-season",
                              headers={"Authorization": f"Bearer {token}"})
        else:
            await db_session.refresh(c)
            c.period_end = now - timedelta(seconds=1)
            for chest in (await db_session.execute(select(Chest))).scalars().all():
                chest.created_at = now - timedelta(hours=1)
            await db_session.commit()
            await archive_one(db_session, c)
            await db_session.commit()

        again = await client.post("/api/v1/chests/import", json=batch)

    assert again.json()["count"] == 0
    assert (await db_session.execute(select(Chest))).scalars().all() == []


@pytest.mark.asyncio
async def test_archived_keys_are_purged_with_history(db_session):
    from chest_history import run_retention_tick, purge_collector
    _, _, c = await _setup(db_session)
    old = datetime.utcnow() - timedelta(days=100)
    db_session.add_all([
        ChestArchivedKey(collector_id=c.id, sender_raw="A", chest_type_raw="T", collected_at=old, archived_at=old),
        ChestArchivedKey(collector_id=c.id, sender_raw="B", chest_type_raw="T", collected_at=old),
    ])
    await db_session.commit()

    await run_retention_tick(db_session)
    assert (await db_session.execute(select(ChestArchivedKey.sender_raw))).scalars().all() == ["B"]

    await purge_collector(db_session, c.id)
    await db_session.commit()
    assert (await db_session.execute(select(ChestArchivedKey))).scalars().all() == []


# «Отчёт начинается 1 января»: выложенное в декабре сразу видно и остаётся в декабре, январское — в январе.

@pytest.mark.asyncio
@pytest.mark.parametrize("tz", [-720, 0, 1020])
async def test_sent_before_report_starts_is_shown_at_once(db_session, tz):
    _, _, c = await _setup(db_session)
    now = datetime.utcnow()
    c.timezone_offset_minutes = tz
    c.period_start = now + timedelta(minutes=tz) + timedelta(days=3)   # начнётся через 3 дня в любом поясе
    c.period_end = c.period_start + timedelta(days=7)
    db_session.add(_chest(c, "December", now - timedelta(hours=20), now))
    await db_session.commit()

    assert _names(await _public(c)) == {"December"}


@pytest.mark.asyncio
async def test_when_report_starts_earlier_uploads_stay_in_their_own_period(db_session):
    _, _, c = await _setup(db_session)
    now = datetime.utcnow()
    c.timezone_offset_minutes = 180
    starts = now - timedelta(minutes=1)   # январь начался минуту назад
    c.period_start = starts + timedelta(minutes=180)
    c.period_end = c.period_start + timedelta(days=7)
    db_session.add_all([
        _chest(c, "December", now - timedelta(days=2), now - timedelta(days=2)),
        _chest(c, "PcAhead", c.period_start + timedelta(hours=1), starts - timedelta(minutes=5)),
        _chest(c, "January", now - timedelta(days=1), now),
    ])
    await db_session.commit()

    assert await run_archive_tick(db_session) == 1
    assert await run_archive_tick(db_session) == 0   # повторный тик ничего не добавляет

    row = (await db_session.execute(select(ChestSeasonHistory))).scalar_one()
    assert {p["name"] for p in row.summary_json["players"]} == {"December", "PcAhead"}
    await db_session.refresh(c)
    assert row.period_end == c.period_start
    assert _names(await _public(c)) == {"January"}


@pytest.mark.asyncio
async def test_report_started_long_ago_is_left_untouched(db_session):
    # уже идущие сезоны, выставленные вручную, задним числом не перекраиваются
    _, _, c = await _setup(db_session)
    now = datetime.utcnow()
    c.timezone_offset_minutes = 0
    c.period_start, c.period_end = now - timedelta(days=4), now + timedelta(days=4)
    db_session.add(_chest(c, "Old", now - timedelta(days=10), now - timedelta(days=10)))
    await db_session.commit()

    assert await run_archive_tick(db_session) == 0
    assert (await db_session.execute(select(Chest.sender_raw))).scalars().all() == ["Old"]


@pytest.mark.asyncio
async def test_alarm_wakes_at_report_start(db_session):
    from chest_history import seconds_until_next_close
    _, _, c = await _setup(db_session)
    now = datetime.utcnow()
    c.timezone_offset_minutes = 180
    c.period_start = now + timedelta(minutes=180, seconds=600)
    c.period_end = c.period_start + timedelta(days=7)
    await db_session.commit()

    assert 590 <= await seconds_until_next_close(db_session) <= 610
