"""Tests for chests.py — tenant isolation, alias dictionary, idempotent import."""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest
from httpx import AsyncClient, ASGITransport

from main import app, CREDIT_COST


def test_chest_has_no_flat_price_in_use_credit_table():
    # цена сундуков считается только в /chests/import по числу сундуков (владелец 2026-10-23)
    assert "chest" not in CREDIT_COST


@pytest.mark.parametrize("count,cost", [
    (1, 1), (49, 1), (50, 1), (99, 1), (100, 1), (149, 1), (150, 2), (249, 2), (250, 3),
    (500, 5), (1000, 10), (5000, 50),
])
def test_chest_import_cost_rounds_to_nearest_hundred_min_one(count, cost):
    from chests import chest_import_cost
    assert chest_import_cost(count) == cost


from chest_summary import pivot_summary as _pivot


def test_pivot_leader_exclusion_removes_type_from_leader():
    rows = [
        ("Leader", "Tournament Chest", "Tournament Chest", 50, False, True, 3),
        ("Leader", "Epic Crypt 35",    "Epic Crypt 35",    135, True,  True, 2),
        ("Player2", "Tournament Chest", "Tournament Chest", 50, False, True, 1),
    ]
    result = _pivot("K1", "Clan1", rows,
                    leader_name="Leader",
                    leader_excluded=frozenset(["Tournament Chest"]))
    leader = next(p for p in result["players"] if p["name"] == "Leader")
    assert leader["points"] == 270           # 2 * 135 only
    assert "Tournament Chest" not in leader["counts"]
    assert leader["counts"]["Epic Crypt 35"] == 2
    p2 = next(p for p in result["players"] if p["name"] == "Player2")
    assert p2["points"] == 50                # not affected
    assert result["totals"]["total_points"] == 320  # excluded chests don't count toward clan total


def test_pivot_no_leader_unchanged():
    rows = [("Leader", "Tournament Chest", "Tournament Chest", 50, False, True, 3)]
    result = _pivot("K1", "Clan1", rows)
    assert result["players"][0]["points"] == 150
    assert result["players"][0]["counts"]["Tournament Chest"] == 3


def test_pivot_leader_empty_excluded_no_effect():
    rows = [("Leader", "Tournament Chest", "Tournament Chest", 50, False, True, 3)]
    result = _pivot("K1", "Clan1", rows,
                    leader_name="Leader", leader_excluded=frozenset())
    assert result["players"][0]["points"] == 150


def test_pivot_leader_all_excluded_disappears_from_players():
    rows = [("Leader", "Tournament Chest", "Tournament Chest", 50, False, True, 3)]
    result = _pivot("K1", "Clan1", rows,
                    leader_name="Leader",
                    leader_excluded=frozenset(["Tournament Chest"]))
    assert result["players"] == []
    assert result["totals"]["Tournament Chest"] == 3   # totals still track all


import secrets
from sqlalchemy import select

from models import User, ChestCollector, Chest, PlayerProfile


async def _create_user(db, hwid, is_banned=False, credits=100):
    u = User(hwid=hwid, ref_code=secrets.token_urlsafe(6), is_banned=is_banned, credits=credits)
    db.add(u)
    await db.flush()
    return u


def _payload(hwid, kingdom="K1", clan="ClanA", items=None):
    return {
        "hwid": hwid,
        "kingdom": kingdom,
        "clan": clan,
        "timestamp": "2026-06-18T12:00:00",
        "items": items if items is not None else [
            {"chest_type": "Сундук Эпического Монстра", "sender": "Игрок1",
             "timestamp": "2026-06-18T11:55:00"},
        ],
    }


@pytest.mark.asyncio
async def test_import_unknown_hwid_returns_404():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/v1/chests/import", json=_payload("nohwid000000000"))
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_import_banned_user_returns_403(db_session):
    user = await _create_user(db_session, "banned00000000a", is_banned=True)
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/v1/chests/import", json=_payload(user.hwid))
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_import_empty_items_returns_400(db_session):
    user = await _create_user(db_session, "emptyitems000a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/chests/import", json=_payload(user.hwid, items=[])
        )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_import_creates_collector_and_chest_row(db_session):
    user = await _create_user(db_session, "happypath0000a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/v1/chests/import", json=_payload(user.hwid))
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["count"] == 1
    assert "collector_slug" in body and len(body["collector_slug"]) > 0

    collectors = (await db_session.execute(select(ChestCollector))).scalars().all()
    assert len(collectors) == 1
    assert collectors[0].kingdom == "K1" and collectors[0].clan == "ClanA"
    assert collectors[0].user_id == user.id

    chests = (await db_session.execute(select(Chest))).scalars().all()
    assert len(chests) == 1
    assert chests[0].sender_raw == "Игрок1"
    assert chests[0].sender_canonical == "Игрок1"  # нет алиаса → canonical = raw
    assert chests[0].chest_type_raw == "Сундук Эпического Монстра"


@pytest.mark.asyncio
async def test_import_stamps_last_import_at_even_for_duplicate_batch(db_session):
    """last_import_at — основа автоудаления через 90 дней без заливок. Повторная отправка того же
    батча (count=0) — тоже живой бот, отметка обязана обновиться."""
    from datetime import datetime, timedelta
    user = await _create_user(db_session, "lastimport000a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/api/v1/chests/import", json=_payload(user.hwid))
    collector = (await db_session.execute(select(ChestCollector))).scalar_one()
    assert collector.last_import_at is not None

    collector.last_import_at = datetime.utcnow() - timedelta(days=50)
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/v1/chests/import", json=_payload(user.hwid))
    assert resp.json()["count"] == 0
    await db_session.refresh(collector)
    stamp = collector.last_import_at.replace(tzinfo=None)
    assert stamp > datetime.utcnow() - timedelta(minutes=5)


@pytest.mark.asyncio
async def test_import_same_tenant_twice_reuses_collector(db_session):
    user = await _create_user(db_session, "reuseuser0000a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, items=[{"chest_type": "A", "sender": "S1",
                               "timestamp": "2026-06-18T10:00:00"}]))
        await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, items=[{"chest_type": "B", "sender": "S2",
                               "timestamp": "2026-06-18T10:05:00"}]))

    collectors = (await db_session.execute(select(ChestCollector))).scalars().all()
    assert len(collectors) == 1
    chests = (await db_session.execute(select(Chest))).scalars().all()
    assert len(chests) == 2


@pytest.mark.asyncio
async def test_import_clan_name_case_difference_reuses_collector(db_session):
    user = await _create_user(db_session, "casediffuser0a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, clan="BERS", items=[{"chest_type": "A", "sender": "S1",
                                            "timestamp": "2026-06-18T10:00:00"}]))
        await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, clan="Bers", items=[{"chest_type": "B", "sender": "S2",
                                            "timestamp": "2026-06-18T10:05:00"}]))

    collectors = (await db_session.execute(select(ChestCollector))).scalars().all()
    assert len(collectors) == 1
    chests = (await db_session.execute(select(Chest))).scalars().all()
    assert len(chests) == 2


from models import PlayerAlias, ChestTypeAlias


@pytest.mark.asyncio
async def test_alias_lookup_corrects_sender_and_chest_type(db_session):
    user = await _create_user(db_session, "aliasuser0000a")
    await db_session.commit()

    # Первый импорт создаёт коллектора без алиасов
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, items=[{"chest_type": "X", "sender": "X",
                               "timestamp": "2026-06-18T09:00:00"}]))

    collector = (await db_session.execute(select(ChestCollector))).scalar_one()
    db_session.add(PlayerAlias(collector_id=collector.id, raw_name="Араiiна",
                               canonical_name="Арахна"))
    db_session.add(ChestTypeAlias(collector_id=collector.id, raw_type="Эпическая Араiiна",
                                  catalog_id="Эпическая Арахна"))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, items=[{"chest_type": "Эпическая Араiiна", "sender": "Араiiна",
                               "timestamp": "2026-06-18T09:05:00"}]))
    assert resp.status_code == 200

    chests = (await db_session.execute(
        select(Chest).where(Chest.sender_raw == "Араiiна")
    )).scalars().all()
    assert len(chests) == 1
    assert chests[0].sender_canonical == "Арахна"
    assert chests[0].chest_type_canonical == "Эпическая Арахна"


@pytest.mark.asyncio
async def test_same_kingdom_clan_different_users_get_isolated_collectors(db_session):
    user_a = await _create_user(db_session, "isoluserA0000")
    user_b = await _create_user(db_session, "isoluserB0000")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/api/v1/chests/import", json=_payload(
            user_a.hwid, kingdom="K9", clan="SameClan",
            items=[{"chest_type": "A", "sender": "S1", "timestamp": "2026-06-18T08:00:00"}]))
        await client.post("/api/v1/chests/import", json=_payload(
            user_b.hwid, kingdom="K9", clan="SameClan",
            items=[{"chest_type": "B", "sender": "S2", "timestamp": "2026-06-18T08:05:00"}]))

    collectors = (await db_session.execute(
        select(ChestCollector).where(
            ChestCollector.kingdom == "K9", ChestCollector.clan == "SameClan"
        )
    )).scalars().all()
    assert len(collectors) == 2
    assert {c.user_id for c in collectors} == {user_a.id, user_b.id}
    assert collectors[0].slug != collectors[1].slug

    collector_a = next(c for c in collectors if c.user_id == user_a.id)
    chests_a = (await db_session.execute(
        select(Chest).where(Chest.collector_id == collector_a.id)
    )).scalars().all()
    assert len(chests_a) == 1
    assert chests_a[0].sender_raw == "S1"


@pytest.mark.asyncio
async def test_resending_same_batch_does_not_duplicate(db_session):
    user = await _create_user(db_session, "resenduser000")
    await db_session.commit()
    payload = _payload(user.hwid, items=[
        {"chest_type": "A", "sender": "S1", "timestamp": "2026-06-18T07:00:00"},
        {"chest_type": "B", "sender": "S2", "timestamp": "2026-06-18T07:01:00"},
    ])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post("/api/v1/chests/import", json=payload)
        second = await client.post("/api/v1/chests/import", json=payload)

    assert first.json()["count"] == 2
    assert second.json()["count"] == 0  # все ключи уже существуют

    chests = (await db_session.execute(select(Chest))).scalars().all()
    assert len(chests) == 2


from models import Hunt, Transaction


def test_dedupe_recognizes_resend_of_already_committed_row():
    """Real Postgres always returns Chest.collected_at as tz-aware UTC on
    read-back (unlike the SQLite test DB, which round-trips it naive), while
    the client sends a naive timestamp string with no offset. If _dedupe
    doesn't normalize both sides to the same representation, every resend of
    an already-committed batch looks 'new', hits the DB unique constraint on
    insert, and — since the one-shot retry reloads the same broken keys —
    surfaces as an uncaught 500 instead of a graceful idempotent 200
    (2026-07-07 production incident: 851-row stuck local queue, batch
    already committed server-side kept getting resent by the client)."""
    from chests import _dedupe, _normalize_ts
    import types

    existing_keys = {
        ("S1", "A", _normalize_ts(datetime(2026, 7, 7, 6, 27, 41, tzinfo=timezone.utc))),
    }
    item = types.SimpleNamespace(sender="S1", chest_type="A",
                                 timestamp="2026-07-07T06:27:41")

    assert _dedupe([item], existing_keys) == []


@pytest.mark.asyncio
async def test_import_charges_by_chest_count_not_flat(db_session):
    user = await _create_user(db_session, "chargeuser000a", credits=100)
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, items=[
                {"chest_type": "A", "sender": "S1", "timestamp": "2026-06-18T05:00:00"},
                {"chest_type": "B", "sender": "S2", "timestamp": "2026-06-18T05:01:00"},
            ]))
    assert resp.status_code == 200
    assert resp.json()["count"] == 2

    await db_session.refresh(user)
    assert user.credits == 99  # 2 сундука → минимум 1 алмаз

    txns = (await db_session.execute(
        select(Transaction).where(Transaction.user_id == user.id)
    )).scalars().all()
    assert len(txns) == 1
    assert txns[0].amount == -1
    assert txns[0].meta["chests"] == 2

    hunts = (await db_session.execute(
        select(Hunt).where(Hunt.user_id == user.id, Hunt.hunt_type == "chest")
    )).scalars().all()
    assert len(hunts) == 1


@pytest.mark.asyncio
async def test_import_insufficient_credits_returns_402(db_session):
    user = await _create_user(db_session, "poorerguy0000", credits=0)
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/v1/chests/import", json=_payload(user.hwid))
    assert resp.status_code == 402
    assert resp.json()["detail"]["required"] == 1
    assert resp.json()["detail"]["credits"] == 0

    await db_session.refresh(user)
    assert user.credits == 0  # не списано

    chests = (await db_session.execute(select(Chest))).scalars().all()
    assert len(chests) == 0  # ничего не записано


@pytest.mark.asyncio
async def test_resend_full_duplicate_does_not_charge_again(db_session):
    user = await _create_user(db_session, "noreuser00000", credits=100)
    await db_session.commit()
    payload = _payload(user.hwid, items=[
        {"chest_type": "A", "sender": "S1", "timestamp": "2026-06-18T04:00:00"},
    ])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post("/api/v1/chests/import", json=payload)
        second = await client.post("/api/v1/chests/import", json=payload)

    assert first.json()["count"] == 1
    assert second.json()["count"] == 0

    await db_session.refresh(user)
    assert user.credits == 99  # 1 сундук = 1 алмаз (минимум); повторная отправка бесплатна


@pytest.mark.asyncio
async def test_partial_duplicate_charges_once_not_per_item(db_session):
    user = await _create_user(db_session, "partialuser00", credits=100)
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, items=[{"chest_type": "A", "sender": "S1",
                               "timestamp": "2026-06-18T03:00:00"}]))
        second = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, items=[
                {"chest_type": "A", "sender": "S1", "timestamp": "2026-06-18T03:00:00"},  # дубль
                {"chest_type": "B", "sender": "S2", "timestamp": "2026-06-18T03:05:00"},  # новый
            ]))

    assert second.json()["count"] == 1
    await db_session.refresh(user)
    assert user.credits == 98  # по 1 алмазу за каждый запрос: платим только за НОВЫЕ сундуки


@pytest.mark.asyncio
async def test_concurrent_duplicate_recovers_without_500(db_session, monkeypatch):
    import chests as chests_module

    user = await _create_user(db_session, "raceuser00000", credits=100)
    await db_session.commit()
    payload = _payload(user.hwid, items=[
        {"chest_type": "A", "sender": "S1", "timestamp": "2026-06-18T02:00:00"},
    ])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post("/api/v1/chests/import", json=payload)
    assert first.json()["count"] == 1

    # Simulate the race window: the in-memory existing-keys snapshot is stale on its
    # first read (as if another concurrent request had just committed the same row),
    # forcing our commit() to hit the DB unique constraint instead of catching it
    # via the pre-check.
    real_load = chests_module._load_existing_keys
    calls = {"n": 0}

    async def flaky_load(collector_id, db, lo=None, hi=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return set()
        return await real_load(collector_id, db, lo, hi)

    monkeypatch.setattr(chests_module, "_load_existing_keys", flaky_load)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        second = await client.post("/api/v1/chests/import", json=payload)

    assert second.status_code == 200
    assert second.json()["count"] == 0

    await db_session.refresh(user)
    assert user.credits == 99  # заряжен один раз за первый (настоящий) импорт, не за гонку


@pytest.mark.asyncio
async def test_summary_unknown_slug_returns_404():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/v1/chests/summary/does-not-exist")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_summary_aggregates_players_and_chest_types(db_session):
    from models import ChestConfiguration

    user = await _create_user(db_session, "summarytest00a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K9", clan="ClanSummary",
            items=[
                {"chest_type": "Сундук Эпического Монстра", "sender": "Игрок1",
                 "timestamp": "2026-06-18T11:00:00"},
                {"chest_type": "Сундук Эпического Монстра", "sender": "Игрок1",
                 "timestamp": "2026-06-18T11:05:00"},
                {"chest_type": "Малый Сундук", "sender": "Игрок1",
                 "timestamp": "2026-06-18T11:10:00"},
                {"chest_type": "Сундук Эпического Монстра", "sender": "Игрок2",
                 "timestamp": "2026-06-18T11:15:00"},
            ],
        ))
        assert import_resp.status_code == 200
        slug = import_resp.json()["collector_slug"]

        collector_id = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one().id
        db_session.add(ChestConfiguration(collector_id=collector_id,
                                          catalog_id="Сундук Эпического Монстра",
                                          points=0, is_in_pattern=True))
        db_session.add(ChestConfiguration(collector_id=collector_id,
                                          catalog_id="Малый Сундук",
                                          points=0, is_in_pattern=True))
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["kingdom"] == "K9"
    assert body["clan"] == "ClanSummary"
    assert sorted(body["chest_types"]) == ["Малый Сундук", "Сундук Эпического Монстра"]

    players_by_name = {p["name"]: p for p in body["players"]}
    assert players_by_name["Игрок1"]["counts"]["Сундук Эпического Монстра"] == 2
    assert players_by_name["Игрок1"]["counts"]["Малый Сундук"] == 1
    assert players_by_name["Игрок1"]["total"] == 3
    assert players_by_name["Игрок2"]["counts"]["Сундук Эпического Монстра"] == 1
    assert players_by_name["Игрок2"]["total"] == 1

    # sorted by total descending
    assert body["players"][0]["name"] == "Игрок1"

    assert body["totals"]["Сундук Эпического Монстра"] == 3
    assert body["totals"]["Малый Сундук"] == 1
    assert body["totals"]["grand_total"] == 4


@pytest.mark.asyncio
async def test_summary_chest_types_sorted_by_total_count_descending(db_session):
    from models import ChestConfiguration

    user = await _create_user(db_session, "sortbytotal0a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K12", clan="SortClan",
            items=[
                {"chest_type": "Beta", "sender": "P1", "timestamp": "2026-06-18T13:00:00"},
                {"chest_type": "Zulu", "sender": "P1", "timestamp": "2026-06-18T13:01:00"},
                {"chest_type": "Zulu", "sender": "P1", "timestamp": "2026-06-18T13:02:00"},
                {"chest_type": "Zulu", "sender": "P1", "timestamp": "2026-06-18T13:03:00"},
                {"chest_type": "Alpha", "sender": "P1", "timestamp": "2026-06-18T13:04:00"},
                {"chest_type": "Alpha", "sender": "P1", "timestamp": "2026-06-18T13:05:00"},
            ],
        ))
        assert import_resp.status_code == 200
        slug = import_resp.json()["collector_slug"]

        collector_id = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one().id
        for catalog_id in ("Zulu", "Alpha", "Beta"):
            db_session.add(ChestConfiguration(collector_id=collector_id, catalog_id=catalog_id,
                                              points=0, is_in_pattern=True))
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    assert resp.status_code == 200
    body = resp.json()
    # Zulu=3, Alpha=2, Beta=1 -> descending order, NOT alphabetical (Alpha, Beta, Zulu)
    assert body["chest_types"] == ["Zulu", "Alpha", "Beta"]


@pytest.mark.asyncio
async def test_summary_empty_collector_returns_empty_lists(db_session):
    from models import ChestConfiguration

    user = await _create_user(db_session, "emptysummary0a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K10", clan="EmptyClan",
            items=[{"chest_type": "Малый Сундук", "sender": "Соло",
                    "timestamp": "2026-06-18T12:00:00"}],
        ))
        slug = import_resp.json()["collector_slug"]

        collector_id = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one().id
        db_session.add(ChestConfiguration(collector_id=collector_id,
                                          catalog_id="Малый Сундук",
                                          points=0, is_in_pattern=True))
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["chest_types"] == ["Малый Сундук"]
    assert body["players"][0]["total"] == 1


@pytest.mark.asyncio
async def test_summary_collector_with_zero_chests_returns_empty_lists(db_session):
    import secrets as _secrets
    user = await _create_user(db_session, "zerochests000a")
    collector = ChestCollector(kingdom="K11", clan="ZeroClan", user_id=user.id,
                               slug=_secrets.token_urlsafe(16))
    db_session.add(collector)
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/v1/chests/summary/{collector.slug}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["chest_types"] == []
    assert body["players"] == []
    assert body["totals"] == {"grand_total": 0, "total_points": 0}


@pytest.mark.asyncio
async def test_summary_applies_alias_added_after_import_without_reimport(db_session):
    from models import PlayerAlias, ChestTypeAlias, ChestConfiguration

    user = await _create_user(db_session, "aliasafterimp0a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K12", clan="AliasClan",
            items=[
                {"chest_type": "Эпический отр", "sender": "Machet",
                 "timestamp": "2026-06-18T13:00:00"},
                {"chest_type": "Эпический отр", "sender": "Machet",
                 "timestamp": "2026-06-18T13:05:00"},
            ],
        ))
        assert import_resp.status_code == 200
        slug = import_resp.json()["collector_slug"]

        collector_id = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one().id

        # Alias added AFTER the import already happened — no re-import follows.
        db_session.add(PlayerAlias(collector_id=collector_id, raw_name="Machet",
                                    canonical_name="MACHETE"))
        db_session.add(ChestTypeAlias(collector_id=collector_id, raw_type="Эпический отр",
                                      catalog_id="Эпический отряд"))
        db_session.add(ChestConfiguration(collector_id=collector_id,
                                          catalog_id="Эпический отряд",
                                          points=0, is_in_pattern=True))
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["chest_types"] == ["Эпический отряд"]
    assert body["players"][0]["name"] == "MACHETE"
    assert body["players"][0]["counts"]["Эпический отряд"] == 2


@pytest.mark.asyncio
async def test_summary_collapses_many_raw_senders_aliased_to_same_canonical(db_session):
    """Two different raw sender names aliased to one canonical name must
    collapse into a single player row in the summary, with combined total —
    this is the entire reason GROUP BY runs on the coalesced expression
    rather than on the raw sender column."""
    from models import PlayerAlias, ChestConfiguration

    user = await _create_user(db_session, "manytoone0000a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K13", clan="ManyToOneClan",
            items=[
                {"chest_type": "Сундук Эпического Монстра", "sender": "Araiina",
                 "timestamp": "2026-06-18T14:00:00"},
                {"chest_type": "Сундук Эпического Монстра", "sender": "Araiina",
                 "timestamp": "2026-06-18T14:05:00"},
                {"chest_type": "Сундук Эпического Монстра", "sender": "Arahna_OCR_typo",
                 "timestamp": "2026-06-18T14:10:00"},
            ],
        ))
        assert import_resp.status_code == 200
        slug = import_resp.json()["collector_slug"]

        collector_id = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one().id

        # Two different raw sender names, both aliased to the same canonical name.
        db_session.add(PlayerAlias(collector_id=collector_id, raw_name="Araiina",
                                    canonical_name="Арахна"))
        db_session.add(PlayerAlias(collector_id=collector_id, raw_name="Arahna_OCR_typo",
                                    canonical_name="Арахна"))
        db_session.add(ChestConfiguration(collector_id=collector_id,
                                          catalog_id="Сундук Эпического Монстра",
                                          points=0, is_in_pattern=True))
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    assert resp.status_code == 200
    body = resp.json()

    arahna_entries = [p for p in body["players"] if p["name"] == "Арахна"]
    assert len(arahna_entries) == 1, (
        f"expected exactly one collapsed 'Арахна' entry, got {arahna_entries}"
    )
    assert arahna_entries[0]["total"] == 3


@pytest.mark.asyncio
async def test_summary_with_pattern_excludes_offcatalog_chests_entirely(db_session):
    from models import ChestConfiguration

    user = await _create_user(db_session, "withpattern00a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K21", clan="PatternClan",
            items=[
                {"chest_type": "Epic Fenrir", "sender": "P1",
                 "timestamp": "2026-06-18T14:00:00"},
                {"chest_type": "Epic Fenrir", "sender": "P1",
                 "timestamp": "2026-06-18T14:05:00"},
                {"chest_type": "Off Catalog Chest", "sender": "P1",
                 "timestamp": "2026-06-18T14:10:00"},
            ],
        ))
        slug = import_resp.json()["collector_slug"]
        collector = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one()
        db_session.add(ChestConfiguration(collector_id=collector.id,
                                          catalog_id="Epic Fenrir",
                                          points=5, is_in_pattern=True))
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["chest_types"] == ["Epic Fenrir"]
    assert body["players"][0]["name"] == "P1"
    assert body["players"][0]["total"] == 2
    assert body["players"][0]["points"] == 10
    assert body["totals"]["grand_total"] == 2
    assert body["totals"]["total_points"] == 10


@pytest.mark.asyncio
async def test_summary_player_with_only_offcatalog_chests_is_excluded(db_session):
    from models import ChestConfiguration

    user = await _create_user(db_session, "onlyoffcat000a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K22", clan="OffCatClan",
            items=[
                {"chest_type": "Epic Fenrir", "sender": "Scored",
                 "timestamp": "2026-06-18T15:00:00"},
                {"chest_type": "Off Catalog Chest", "sender": "Excluded",
                 "timestamp": "2026-06-18T15:05:00"},
            ],
        ))
        slug = import_resp.json()["collector_slug"]
        collector = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one()
        db_session.add(ChestConfiguration(collector_id=collector.id,
                                          catalog_id="Epic Fenrir",
                                          points=5, is_in_pattern=True))
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    body = resp.json()
    names = {p["name"] for p in body["players"]}
    assert names == {"Scored"}


@pytest.mark.asyncio
async def test_summary_uses_localization_when_present(db_session):
    from models import ChestLocalization, ChestConfiguration

    user = await _create_user(db_session, "withlocaliz00a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K23", clan="LocalizedClan",
            items=[{"chest_type": "Epic Fenrir", "sender": "P1",
                    "timestamp": "2026-06-18T16:00:00"}],
        ))
        slug = import_resp.json()["collector_slug"]
        collector = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one()
        collector.language = "ru"
        db_session.add(ChestConfiguration(collector_id=collector.id,
                                          catalog_id="Epic Fenrir",
                                          points=5, is_in_pattern=True))
        db_session.add(ChestLocalization(canonical_type="Epic Fenrir", language="ru",
                                         display_text="Эпический Фенрир"))
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    body = resp.json()
    assert body["chest_types"] == ["Эпический Фенрир"]
    assert "Эпический Фенрир" in body["players"][0]["counts"]


@pytest.mark.asyncio
async def test_summary_falls_back_to_english_when_no_localization(db_session):
    from models import ChestConfiguration

    user = await _create_user(db_session, "nolocaliz0000a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K24", clan="NoLocalizationClan",
            items=[{"chest_type": "Epic Fenrir", "sender": "P1",
                    "timestamp": "2026-06-18T17:00:00"}],
        ))
        slug = import_resp.json()["collector_slug"]
        collector = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one()
        collector.language = "ru"
        db_session.add(ChestConfiguration(collector_id=collector.id,
                                          catalog_id="Epic Fenrir",
                                          points=5, is_in_pattern=True))
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    body = resp.json()
    assert body["chest_types"] == ["Epic Fenrir"]


@pytest.mark.asyncio
async def test_summary_uses_chest_configuration_points_and_custom_name(db_session):
    from models import ChestConfiguration, ChestTypeAlias, Chest

    user = await _create_user(db_session, hwid="hwid-cfg")
    collector = ChestCollector(kingdom="K1", clan="ClanCfg", user_id=user.id,
                               slug=secrets.token_urlsafe(16), language="ru")
    db_session.add(collector)
    await db_session.flush()

    db_session.add(ChestTypeAlias(collector_id=collector.id, raw_type="RawX",
                                  catalog_id="Epic Arachne"))
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Epic Arachne",
                                      custom_name="Толстяк", points=40, is_in_pattern=True))
    db_session.add(Chest(collector_id=collector.id, sender_raw="P1", sender_canonical="P1",
                         chest_type_raw="RawX", chest_type_canonical="RawX",
                         collected_at=datetime.fromisoformat("2026-06-20T10:00:00")))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/v1/chests/summary/{collector.slug}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["chest_types"] == ["Толстяк"]
    assert body["totals"] == {"Толстяк": 1, "grand_total": 1, "total_points": 40}
    assert body["players"][0] == {"name": "P1", "counts": {"Толстяк": 1}, "total": 1, "quotas": {},
                                  "points": 40, "quota_chests": 0,
                                  "rank": None, "troop_level": None, "hero_level": None}


@pytest.mark.asyncio
async def test_summary_excludes_chest_not_in_pattern(db_session):
    from models import ChestConfiguration, ChestTypeAlias, Chest

    user = await _create_user(db_session, hwid="hwid-cfg2")
    collector = ChestCollector(kingdom="K1", clan="ClanCfg2", user_id=user.id,
                               slug=secrets.token_urlsafe(16))
    db_session.add(collector)
    await db_session.flush()

    db_session.add(ChestTypeAlias(collector_id=collector.id, raw_type="RawY",
                                  catalog_id="Common Crypt 5"))
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Common Crypt 5",
                                      points=5, is_in_pattern=False))
    db_session.add(Chest(collector_id=collector.id, sender_raw="P1", sender_canonical="P1",
                         chest_type_raw="RawY", chest_type_canonical="RawY",
                         collected_at=datetime.fromisoformat("2026-06-20T10:00:00")))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/v1/chests/summary/{collector.slug}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["chest_types"] == []
    assert body["totals"] == {"grand_total": 0, "total_points": 0}
    assert body["players"] == []


@pytest.mark.asyncio
async def test_summary_no_configuration_returns_empty(db_session):
    from models import Chest

    user = await _create_user(db_session, hwid="hwid-cfg3")
    collector = ChestCollector(kingdom="K1", clan="ClanCfg3", user_id=user.id,
                               slug=secrets.token_urlsafe(16))
    db_session.add(collector)
    await db_session.flush()
    db_session.add(Chest(collector_id=collector.id, sender_raw="P1", sender_canonical="P1",
                         chest_type_raw="Unconfigured", chest_type_canonical="Unconfigured",
                         collected_at=datetime.fromisoformat("2026-06-20T10:00:00")))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/v1/chests/summary/{collector.slug}")
    assert resp.status_code == 200
    assert resp.json()["totals"] == {"grand_total": 0, "total_points": 0}


@pytest.mark.asyncio
async def test_summary_includes_updated_at_as_latest_chest_timestamp(db_session):
    from models import ChestConfiguration

    user = await _create_user(db_session, "updatedattest")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K13", clan="UpdatedAtClan",
            items=[
                {"chest_type": "Common", "sender": "P1", "timestamp": "2026-06-18T09:00:00"},
                {"chest_type": "Common", "sender": "P1", "timestamp": "2026-06-18T14:30:00"},
            ],
        ))
        assert import_resp.status_code == 200
        slug = import_resp.json()["collector_slug"]

        collector_id = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one().id
        db_session.add(ChestConfiguration(collector_id=collector_id, catalog_id="Common",
                                          points=0, is_in_pattern=True))
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    assert resp.status_code == 200
    assert resp.json()["updated_at"] == "2026-06-18T14:30:00"


@pytest.mark.asyncio
async def test_summary_updated_at_is_none_for_collector_with_zero_chests(db_session):
    import secrets as _secrets
    user = await _create_user(db_session, "noupdatedat0a")
    collector = ChestCollector(kingdom="K14", clan="NoChestsClan", user_id=user.id,
                               slug=_secrets.token_urlsafe(16))
    db_session.add(collector)
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/v1/chests/summary/{collector.slug}")
    assert resp.status_code == 200
    assert resp.json()["updated_at"] is None


@pytest.mark.asyncio
async def test_summary_season_starts_inclusive_and_has_no_upper_bound_while_open(db_session):
    from models import ChestConfiguration

    user = await _create_user(db_session, "perioduser000a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K15", clan="PeriodClan",
            items=[
                {"chest_type": "Common", "sender": "P1", "timestamp": "2026-06-20T23:59:59"},
                {"chest_type": "Common", "sender": "P1", "timestamp": "2026-06-21T00:00:00"},
                {"chest_type": "Common", "sender": "P1", "timestamp": "2026-06-30T12:00:00"},
                {"chest_type": "Common", "sender": "P1", "timestamp": "2026-07-05T00:00:00"},
                {"chest_type": "Common", "sender": "P1", "timestamp": "2026-07-05T00:00:01"},
            ],
        ))
        assert import_resp.status_code == 200
        slug = import_resp.json()["collector_slug"]

        collector = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one()
        collector.period_start = datetime.fromisoformat("2026-06-21T00:00:00")
        collector.period_end = datetime.fromisoformat("2026-07-05T00:00:00")
        db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Common",
                                          points=0, is_in_pattern=True))
        for chest in (await db_session.execute(select(Chest))).scalars().all():
            chest.created_at = chest.collected_at   # получены сервером сразу после сбора
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    assert resp.status_code == 200
    body = resp.json()
    # Всё с 06-21T00:00:00 включительно; 06-20T23:59:59 получен до начала — не входит. Конца у открытого
    # сезона нет: он открыт, пока сервер его не закрыл (владелец 2026-11-28).
    assert body["players"][0]["total"] == 4
    assert body["updated_at"] == "2026-07-05T00:00:01"


@pytest.mark.asyncio
async def test_summary_unconfigured_period_applies_no_filter(db_session):
    from models import ChestConfiguration

    user = await _create_user(db_session, "noperioduser0a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K16", clan="NoPeriodClan",
            items=[
                {"chest_type": "Common", "sender": "P1", "timestamp": "2020-01-01T00:00:00"},
                {"chest_type": "Common", "sender": "P1", "timestamp": "2030-12-31T23:59:59"},
            ],
        ))
        assert import_resp.status_code == 200
        slug = import_resp.json()["collector_slug"]

        collector = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one()
        db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Common",
                                          points=0, is_in_pattern=True))
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["players"][0]["total"] == 2
    assert body["updated_at"] == "2030-12-31T23:59:59"


@pytest.mark.asyncio
async def test_summary_quota_chests_counts_only_quota_marked_types(db_session):
    from models import ChestConfiguration

    user = await _create_user(db_session, "quotauser0000a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K17", clan="QuotaClan",
            items=[
                {"chest_type": "EpicCrypt", "sender": "P1", "timestamp": "2026-06-18T10:00:00"},
                {"chest_type": "EpicCrypt", "sender": "P1", "timestamp": "2026-06-18T10:01:00"},
                {"chest_type": "Common", "sender": "P1", "timestamp": "2026-06-18T10:02:00"},
                {"chest_type": "Common", "sender": "P1", "timestamp": "2026-06-18T10:03:00"},
                {"chest_type": "Common", "sender": "P1", "timestamp": "2026-06-18T10:04:00"},
            ],
        ))
        assert import_resp.status_code == 200
        slug = import_resp.json()["collector_slug"]

        collector = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one()
        collector.quotas = [{"slot": 1, "name": "Epic Crypts", "target": None, "mode": "fixed"}]
        collector_id = collector.id
        db_session.add(ChestConfiguration(collector_id=collector_id, catalog_id="EpicCrypt",
                                          points=80, is_in_pattern=True,
                                          quota_slot=1))
        db_session.add(ChestConfiguration(collector_id=collector_id, catalog_id="Common",
                                          points=5, is_in_pattern=True,
                                          quota_slot=None))
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    assert resp.status_code == 200
    player = resp.json()["players"][0]
    assert player["quota_chests"] == 2
    assert player["total"] == 5
    assert player["points"] == 2 * 80 + 3 * 5


@pytest.mark.asyncio
async def test_summary_includes_season_metadata_when_configured(db_session):
    from models import ChestConfiguration

    user = await _create_user(db_session, "seasonmetauser")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K18", clan="SeasonMetaClan",
            items=[{"chest_type": "Common", "sender": "P1",
                    "timestamp": "2026-06-25T00:00:00"}],
        ))
        assert import_resp.status_code == 200
        slug = import_resp.json()["collector_slug"]

        collector = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one()
        collector.period_start = datetime.fromisoformat("2026-06-21T00:00:00")
        collector.period_end = datetime.fromisoformat("2026-07-05T00:00:00")
        collector.timezone_offset_minutes = 180
        collector.target_points = 5000
        collector.quotas = [{"slot": 1, "name": "Epic Crypts", "target": 50, "mode": "fixed"}]
        db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Common",
                                          points=0, is_in_pattern=True))
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["period_start"] == "2026-06-21T00:00:00"
    assert body["period_end"] == "2026-07-05T00:00:00"
    assert body["timezone_offset_minutes"] == 180
    assert body["targets"] == {"points": 5000, "chests": 50,
                               "quotas": [{"slot": 1, "name": "Epic Crypts", "target": 50, "mode": "fixed"}],
                               "personal": None}


@pytest.mark.asyncio
async def test_summary_season_metadata_is_null_when_unconfigured(db_session):
    from models import ChestConfiguration

    user = await _create_user(db_session, "noseasonmeta0a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K19", clan="NoSeasonMetaClan",
            items=[{"chest_type": "Common", "sender": "P1",
                    "timestamp": "2026-06-25T00:00:00"}],
        ))
        assert import_resp.status_code == 200
        slug = import_resp.json()["collector_slug"]

        collector_id = (await db_session.execute(
            select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one().id
        db_session.add(ChestConfiguration(collector_id=collector_id, catalog_id="Common",
                                          points=0, is_in_pattern=True))
        await db_session.commit()

        resp = await client.get(f"/api/v1/chests/summary/{slug}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["period_start"] is None
    assert body["period_end"] is None
    assert body["timezone_offset_minutes"] is None
    assert body["targets"] == {"points": None, "chests": None, "quotas": [], "personal": None}


@pytest.mark.asyncio
async def test_history_list_unknown_slug_returns_404():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/v1/chests/history/does-not-exist")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_history_list_returns_archived_seasons(db_session):
    from datetime import datetime, timedelta
    from models import ChestCollector, ChestSeasonHistory
    collector = ChestCollector(kingdom="K1", clan="ClanA", user_id=1, slug="hist-public-1")
    db_session.add(collector)
    await db_session.flush()
    db_session.add(ChestSeasonHistory(
        collector_id=collector.id,
        period_start=datetime.utcnow() - timedelta(days=14),
        period_end=datetime.utcnow(),
        summary_json={"totals": {"total_points": 555}, "players": []},
    ))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/v1/chests/history/{collector.slug}")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["seasons"]) == 1
    assert body["seasons"][0]["total_points"] == 555


@pytest.mark.asyncio
async def test_history_detail_unknown_season_returns_404(db_session):
    from models import ChestCollector
    collector = ChestCollector(kingdom="K1", clan="ClanA", user_id=1, slug="hist-public-2")
    db_session.add(collector)
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/v1/chests/history/{collector.slug}/99999")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_history_detail_returns_full_summary(db_session):
    from datetime import datetime, timedelta
    from models import ChestCollector, ChestSeasonHistory
    collector = ChestCollector(kingdom="K1", clan="ClanA", user_id=1, slug="hist-public-3")
    db_session.add(collector)
    await db_session.flush()
    row = ChestSeasonHistory(
        collector_id=collector.id,
        period_start=datetime.utcnow() - timedelta(days=14),
        period_end=datetime.utcnow(),
        target_points_snapshot=100,
        summary_json={"totals": {"total_points": 555}, "players": [], "chest_types": []},
    )
    db_session.add(row)
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/v1/chests/history/{collector.slug}/{row.id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["targets"]["points"] == 100
    assert body["totals"]["total_points"] == 555


@pytest.mark.asyncio
async def test_public_upsert_player_profile_creates(db_session):
    from models import User, ChestCollector
    user = User(hwid="a" * 16, ref_code="z" * 6, email="pub1@test.com")
    db_session.add(user)
    await db_session.flush()
    collector = ChestCollector(kingdom="K1", clan="Clan1", user_id=user.id, slug="pub-slug-1")
    db_session.add(collector)
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/v1/chests/public/player-profile", json={
            "collector_slug": "pub-slug-1",
            "canonical_name": "Alice",
            "rank": "Ветеран",
            "troop_level": "G7 S7 M7",
        })
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

    profile = (await db_session.execute(
        select(PlayerProfile).where(
            PlayerProfile.collector_id == collector.id,
            PlayerProfile.canonical_name == "Alice",
        )
    )).scalar_one()
    assert profile.rank == "Ветеран"
    assert profile.troop_level == "G7 S7 M7"


@pytest.mark.asyncio
async def test_public_upsert_player_profile_updates(db_session):
    from datetime import datetime, timedelta, timezone
    from models import User, ChestCollector
    user = User(hwid="b" * 16, ref_code="y" * 6, email="pub2@test.com")
    db_session.add(user)
    await db_session.flush()
    collector = ChestCollector(kingdom="K1", clan="Clan2", user_id=user.id, slug="pub-slug-2")
    db_session.add(collector)
    await db_session.flush()
    # Set updated_at > 6h ago so cooldown does not block the update
    old = datetime.now(timezone.utc) - timedelta(hours=7)
    db_session.add(PlayerProfile(collector_id=collector.id, canonical_name="Bob",
                                 rank="Рядовой", troop_level="G5 S5 M5",
                                 updated_at=old))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/v1/chests/public/player-profile", json={
            "collector_slug": "pub-slug-2",
            "canonical_name": "Bob",
            "rank": "Офицер",
            "troop_level": "G8 S7 M8",
        })
    assert resp.status_code == 200

    # expunge_all clears the identity map so the next SELECT hits SQLite fresh
    db_session.expunge_all()
    profile = (await db_session.execute(
        select(PlayerProfile).where(
            PlayerProfile.collector_id == collector.id,
            PlayerProfile.canonical_name == "Bob",
        )
    )).scalar_one()
    assert profile.rank == "Офицер"
    assert profile.troop_level == "G8 S7 M8"


@pytest.mark.asyncio
async def test_summary_includes_rank_and_troop_level(db_session):
    from datetime import datetime
    from models import User, ChestCollector, Chest, ChestConfiguration, PlayerProfile
    user = User(hwid="c" * 16, ref_code="x" * 6, email="sum1@test.com")
    db_session.add(user)
    await db_session.flush()
    collector = ChestCollector(kingdom="K1", clan="SumClan", user_id=user.id, slug="sum-slug-1")
    db_session.add(collector)
    await db_session.flush()
    db_session.add(Chest(
        collector_id=collector.id, sender_raw="Alice", sender_canonical="Alice",
        chest_type_raw="Epic Crypt 25", chest_type_canonical="Epic Crypt 25",
        collected_at=datetime.fromisoformat("2026-06-27T10:00:00"),
    ))
    db_session.add(ChestConfiguration(
        collector_id=collector.id, catalog_id="Epic Crypt 25",
        points=45, is_in_pattern=True, counts_toward_quota=True,
    ))
    db_session.add(PlayerProfile(
        collector_id=collector.id, canonical_name="Alice",
        rank="Старший", troop_level="G8 S8 M9",
    ))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/v1/chests/summary/sum-slug-1")
    assert resp.status_code == 200
    players = resp.json()["players"]
    assert len(players) == 1
    assert players[0]["name"] == "Alice"
    assert players[0]["rank"] == "Старший"
    assert players[0]["troop_level"] == "G8 S8 M9"


@pytest.mark.asyncio
async def test_public_upsert_cooldown_blocks_rapid_update(db_session):
    """Second public update within 6h must return 429; first update (INSERT) is always allowed."""
    from datetime import datetime, timedelta, timezone
    from models import User, ChestCollector
    user = User(hwid="d" * 16, ref_code="w" * 6, email="cool1@test.com")
    db_session.add(user)
    await db_session.flush()
    collector = ChestCollector(kingdom="K1", clan="CoolClan", user_id=user.id, slug="cool-slug-1")
    db_session.add(collector)
    await db_session.flush()
    # Insert a profile with updated_at = now (simulates fresh save)
    recent = datetime.now(timezone.utc)
    db_session.add(PlayerProfile(collector_id=collector.id, canonical_name="Charlie",
                                 rank="Рядовой", troop_level="G5 S5 M5",
                                 updated_at=recent))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/v1/chests/public/player-profile", json={
            "collector_slug": "cool-slug-1",
            "canonical_name": "Charlie",
            "rank": "Офицер",
            "troop_level": "G8 S8 M8",
        })
    assert resp.status_code == 429
    assert "мин." in resp.json()["detail"]


@pytest.mark.asyncio
async def test_public_upsert_cooldown_allows_after_expiry(db_session):
    """Update is allowed when updated_at is older than 6 hours."""
    from datetime import datetime, timedelta, timezone
    from models import User, ChestCollector
    user = User(hwid="e" * 16, ref_code="v" * 6, email="cool2@test.com")
    db_session.add(user)
    await db_session.flush()
    collector = ChestCollector(kingdom="K1", clan="CoolClan2", user_id=user.id, slug="cool-slug-2")
    db_session.add(collector)
    await db_session.flush()
    old = datetime.now(timezone.utc) - timedelta(hours=7)
    db_session.add(PlayerProfile(collector_id=collector.id, canonical_name="Dave",
                                 rank="Рядовой", troop_level="G5 S5 M5",
                                 updated_at=old))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/v1/chests/public/player-profile", json={
            "collector_slug": "cool-slug-2",
            "canonical_name": "Dave",
            "rank": "Ветеран",
            "troop_level": "G7 S7 M8",
        })
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_cooldown_rearms_after_update(db_session):
    """After a successful post-cooldown update, the cooldown re-arms."""
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import text
    from models import User, ChestCollector

    user = User(hwid="f" * 16, ref_code="u" * 6, email="rearm@test.com")
    db_session.add(user)
    await db_session.flush()
    collector = ChestCollector(kingdom="K1", clan="RearmClan", user_id=user.id, slug="rearm-slug-1")
    db_session.add(collector)
    await db_session.commit()
    slug = "rearm-slug-1"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Insert (always free — no cooldown on first write)
        r = await client.post("/api/v1/chests/public/player-profile", json={
            "collector_slug": slug, "canonical_name": "Alice",
            "rank": "Рядовой", "troop_level": "G1 S1 M1",
        })
        assert r.status_code == 200

    # Wind back updated_at so the next update passes the cooldown check
    await db_session.execute(text(
        "UPDATE player_profiles SET updated_at = :ts WHERE canonical_name = 'Alice'"
    ), {"ts": datetime.now(timezone.utc) - timedelta(hours=7)})
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # First update after expiry — should succeed and re-arm the cooldown
        r = await client.post("/api/v1/chests/public/player-profile", json={
            "collector_slug": slug, "canonical_name": "Alice",
            "rank": "Офицер", "troop_level": "G7 S6 M7",
        })
        assert r.status_code == 200

        # Immediate second update — cooldown must have re-armed
        r = await client.post("/api/v1/chests/public/player-profile", json={
            "collector_slug": slug, "canonical_name": "Alice",
            "rank": "Глава", "troop_level": "G8 S8 M8",
        })
        assert r.status_code == 429


@pytest.mark.asyncio
async def test_summary_leader_exclusion_via_model(db_session):
    """Leader's excluded catalog IDs are stripped from their per_player row
    but still counted in clan totals."""
    from datetime import datetime
    from models import User, ChestCollector, Chest, ChestConfiguration

    user = User(hwid="g" * 16, ref_code="t" * 6, email="leaderexcl@test.com")
    db_session.add(user)
    await db_session.flush()
    collector = ChestCollector(
        kingdom="K1", clan="LeaderClan", user_id=user.id, slug="leader-excl-1",
        leader_canonical_name="Leader",
        leader_excluded_catalog_ids=["Tournament Chest"],
    )
    db_session.add(collector)
    await db_session.flush()

    # Leader: 3 Tournament Chests (excluded) + 2 Epic Crypt 35 (counted)
    for ts in ("2026-06-28T10:00:00", "2026-06-28T10:01:00", "2026-06-28T10:02:00"):
        db_session.add(Chest(
            collector_id=collector.id, sender_raw="Leader", sender_canonical="Leader",
            chest_type_raw="Tournament Chest", chest_type_canonical="Tournament Chest",
            collected_at=datetime.fromisoformat(ts),
        ))
    for ts in ("2026-06-28T10:03:00", "2026-06-28T10:04:00"):
        db_session.add(Chest(
            collector_id=collector.id, sender_raw="Leader", sender_canonical="Leader",
            chest_type_raw="Epic Crypt 35", chest_type_canonical="Epic Crypt 35",
            collected_at=datetime.fromisoformat(ts),
        ))
    # Player2: 1 Tournament Chest (not excluded — different player)
    db_session.add(Chest(
        collector_id=collector.id, sender_raw="Player2", sender_canonical="Player2",
        chest_type_raw="Tournament Chest", chest_type_canonical="Tournament Chest",
        collected_at=datetime.fromisoformat("2026-06-28T10:05:00"),
    ))
    db_session.add(ChestConfiguration(
        collector_id=collector.id, catalog_id="Tournament Chest",
        points=50, is_in_pattern=True,
    ))
    db_session.add(ChestConfiguration(
        collector_id=collector.id, catalog_id="Epic Crypt 35",
        points=135, is_in_pattern=True,
    ))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/v1/chests/summary/{collector.slug}")
    assert resp.status_code == 200
    body = resp.json()

    leader = next(p for p in body["players"] if p["name"] == "Leader")
    assert leader["points"] == 270          # 2 * 135 only; 3 * 50 excluded
    assert "Tournament Chest" not in leader["counts"]
    assert leader["counts"]["Epic Crypt 35"] == 2

    p2 = next(p for p in body["players"] if p["name"] == "Player2")
    assert p2["points"] == 50              # unaffected
    assert p2["counts"]["Tournament Chest"] == 1

    # Clan totals include Leader's excluded chests (3 Leader + 1 Player2 = 4)
    assert body["totals"]["Tournament Chest"] == 4


@pytest.mark.asyncio
async def test_summary_leader_no_exclusions_unchanged(db_session):
    """When leader_excluded_catalog_ids is empty, summary is identical to
    having no leader settings at all."""
    from datetime import datetime
    from models import User, ChestCollector, Chest, ChestConfiguration

    user = User(hwid="h" * 16, ref_code="s" * 6, email="leadernoexcl@test.com")
    db_session.add(user)
    await db_session.flush()
    collector = ChestCollector(
        kingdom="K1", clan="LeaderNoExclClan", user_id=user.id, slug="leader-noexcl-1",
        leader_canonical_name="Leader",
        leader_excluded_catalog_ids=[],
    )
    db_session.add(collector)
    await db_session.flush()

    for ts in ("2026-06-28T11:00:00", "2026-06-28T11:01:00"):
        db_session.add(Chest(
            collector_id=collector.id, sender_raw="Leader", sender_canonical="Leader",
            chest_type_raw="Tournament Chest", chest_type_canonical="Tournament Chest",
            collected_at=datetime.fromisoformat(ts),
        ))
    db_session.add(ChestConfiguration(
        collector_id=collector.id, catalog_id="Tournament Chest",
        points=50, is_in_pattern=True,
    ))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/v1/chests/summary/{collector.slug}")
    assert resp.status_code == 200
    body = resp.json()

    assert len(body["players"]) == 1
    leader = body["players"][0]
    assert leader["name"] == "Leader"
    assert leader["points"] == 100          # 2 * 50, no exclusions
    assert leader["counts"]["Tournament Chest"] == 2
    assert body["totals"]["Tournament Chest"] == 2


@pytest.mark.asyncio
async def test_patch_leader_unknown_player_returns_400(db_session):
    """PATCH /leader with a non-existent player name must return 400."""
    from web_routes import create_jwt
    user = await _create_user(db_session, "leaderval1")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K30", clan="ValClan1",
            items=[{"chest_type": "Common", "sender": "RealPlayer",
                    "timestamp": "2026-06-28T12:00:00"}],
        ))
        slug = import_resp.json()["collector_slug"]
        token = create_jwt(user.id, "leaderval1@test.com")
        resp = await client.patch(
            f"/web/dashboard/chests/{slug}/leader",
            json={"leader_canonical_name": "GhostPlayer", "leader_excluded_catalog_ids": []},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 400
    assert "Unknown player" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_patch_leader_null_clears_leader(db_session):
    """PATCH /leader with null leader_canonical_name clears the leader (skips validation)."""
    from web_routes import create_jwt
    user = await _create_user(db_session, "leaderval2")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        import_resp = await client.post("/api/v1/chests/import", json=_payload(
            user.hwid, kingdom="K31", clan="ValClan2",
            items=[{"chest_type": "Common", "sender": "RealPlayer",
                    "timestamp": "2026-06-28T13:00:00"}],
        ))
        slug = import_resp.json()["collector_slug"]
        token = create_jwt(user.id, "leaderval2@test.com")
        # First set a valid leader (RealPlayer exists as sender_canonical)
        set_resp = await client.patch(
            f"/web/dashboard/chests/{slug}/leader",
            json={"leader_canonical_name": "RealPlayer", "leader_excluded_catalog_ids": []},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert set_resp.status_code == 200
        # Then clear it with null
        resp = await client.patch(
            f"/web/dashboard/chests/{slug}/leader",
            json={"leader_canonical_name": None, "leader_excluded_catalog_ids": []},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        # Verify cleared in DB
        from sqlalchemy import select as sa_select
        collector = (await db_session.execute(
            sa_select(ChestCollector).where(ChestCollector.slug == slug)
        )).scalar_one()
        await db_session.refresh(collector)
    assert collector.leader_canonical_name is None


@pytest.mark.asyncio
async def test_by_kingdom_finds_clan_by_name_as_typed(db_session):
    """Форма «Королевство + Клан» в кабинете (владелец 2026-09-26) передаёт название клана
    как его ввёл человек — сервер прогоняет его через ту же транслитерацию, что и слаг."""
    user = await _create_user(db_session, "bykingdomname0a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        imp = await client.post("/api/v1/chests/import",
                                json=_payload(user.hwid, kingdom="777", clan="Феникс"))
        assert imp.status_code == 200
        for typed in ("Феникс", "феникс", " Феникс ", "feniks"):
            resp = await client.get(f"/api/v1/chests/by/777/{typed}")
            assert resp.status_code == 200, typed
            assert resp.json()["clan"] == "Феникс"
        assert (await client.get("/api/v1/chests/by/777/Нет-Такого")).status_code == 404
        assert (await client.get("/api/v1/chests/by/778/Феникс")).status_code == 404


@pytest.mark.asyncio
async def test_by_kingdom_returns_readable_public_url(db_session):
    user = await _create_user(db_session, "bykingdomurl00a")
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/api/v1/chests/import", json=_payload(user.hwid, kingdom="778", clan="Феникс"))
        resp = await client.get("/api/v1/chests/by/778/Феникс")
    assert resp.json()["public_url"] == "https://total-hunter.com/c/778/feniks"


def _many(n, start_minute=0):
    base = datetime(2026, 6, 20, 0, 0, 0)
    return [{"chest_type": "A", "sender": f"P{i}", "timestamp": (base + timedelta(seconds=i + start_minute)).isoformat()}
            for i in range(n)]


@pytest.mark.asyncio
@pytest.mark.parametrize("n,cost", [(149, 1), (150, 2), (500, 5)])
async def test_import_charges_rounded_cost_for_batch(db_session, n, cost):
    user = await _create_user(db_session, f"cnt{n}user000000"[:16], credits=100)
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/v1/chests/import", json=_payload(user.hwid, items=_many(n)))
    assert resp.status_code == 200 and resp.json()["count"] == n
    await db_session.refresh(user)
    assert user.credits == 100 - cost


@pytest.mark.asyncio
async def test_import_insufficient_for_large_batch_returns_402_and_writes_nothing(db_session):
    user = await _create_user(db_session, "bigpoor0000000", credits=1)
    await db_session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/v1/chests/import", json=_payload(user.hwid, items=_many(150)))
    assert resp.status_code == 402
    assert resp.json()["detail"]["required"] == 2 and resp.json()["detail"]["credits"] == 1
    await db_session.refresh(user)
    assert user.credits == 1
    assert (await db_session.execute(select(Chest))).scalars().all() == []


@pytest.mark.asyncio
async def test_resend_of_large_batch_is_free(db_session):
    user = await _create_user(db_session, "resendbig00000", credits=100)
    await db_session.commit()
    payload = _payload(user.hwid, items=_many(250))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post("/api/v1/chests/import", json=payload)
        second = await client.post("/api/v1/chests/import", json=payload)
    assert first.json()["count"] == 250 and second.json()["count"] == 0
    await db_session.refresh(user)
    assert user.credits == 97  # 3 алмаза один раз, повтор бесплатен


@pytest.mark.asyncio
async def test_import_notifies_balance_changed_after_charge(db_session, monkeypatch):
    import chests as chests_module
    user = await _create_user(db_session, "notifychest0000", credits=100)
    await db_session.commit()
    hwid = user.hwid
    seen = []
    monkeypatch.setattr(chests_module, "notify_balance_changed", seen.append)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/api/v1/chests/import", json=_payload(hwid, items=_many(3)))
        await client.post("/api/v1/chests/import", json=_payload(hwid, items=_many(3)))  # повтор: без списания
    assert seen == [hwid]
