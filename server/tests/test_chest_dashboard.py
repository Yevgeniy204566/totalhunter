"""Tests for chest_dashboard.py — self-service chest mapping for the logged-in user."""
import os
import secrets
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select, text

from main import app
from models import (
    AncientCalculation, Chest, ChestCatalogReference, ChestCollector, ChestConfiguration,
    ChestLocalization, ChestSeasonHistory, ChestTypeAlias, ChestTypeCatalog, ClanRosterEntry,
    PlayerAlias, PlayerProfile, User,
)
from web_routes import create_jwt


async def _create_user_with_token(db, email="owner@example.com"):
    user = User(hwid=secrets.token_urlsafe(8)[:16], ref_code=secrets.token_urlsafe(6),
               email=email)
    db.add(user)
    await db.flush()
    token = create_jwt(user.id, email)
    return user, token


async def _create_collector(db, user_id, slug=None, language=None):
    collector = ChestCollector(kingdom="K1", clan="ClanA", user_id=user_id,
                               slug=slug or secrets.token_urlsafe(16), language=language)
    db.add(collector)
    await db.flush()
    return collector


@pytest.mark.asyncio
async def test_get_chests_no_token_returns_401():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_get_chests_returns_only_own_collectors(db_session):
    user, token = await _create_user_with_token(db_session)
    other_user, _ = await _create_user_with_token(db_session, email="other@example.com")
    mine = await _create_collector(db_session, user.id, slug="mine-slug")
    await _create_collector(db_session, other_user.id, slug="not-mine-slug")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    slugs = [c["slug"] for c in resp.json()["collectors"]]
    assert slugs == ["mine-slug"]


@pytest.mark.asyncio
async def test_get_chests_combines_alias_config_and_unmapped_raw(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="combo-slug", language="ru")
    # mapped + configured
    db_session.add(ChestTypeAlias(collector_id=collector.id, raw_type="Raw1",
                                  catalog_id="Epic Arachne"))
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Epic Arachne",
                                      custom_name="Толстяк", points=40, is_in_pattern=True))
    # configured but never seen by the bot (manually added)
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Common Crypt 5",
                                      points=5, is_in_pattern=True))
    # seen by the bot, never mapped
    db_session.add(Chest(collector_id=collector.id, sender_raw="P1", sender_canonical="P1",
                         chest_type_raw="Raw2", chest_type_canonical="Raw2",
                         collected_at=datetime.fromisoformat("2026-06-20T10:00:00")))
    db_session.add(ChestTypeCatalog(canonical_type="Epic Arachne", pattern="T9", points=40))
    db_session.add(ChestLocalization(canonical_type="Epic Arachne", language="ru",
                                     display_text="Эпическая Арахна"))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    collector_data = resp.json()["collectors"][0]
    rows = {(r["raw_type"], r["catalog_id"]) for r in collector_data["rows"]}
    assert ("Raw1", "Epic Arachne") in rows
    assert (None, "Common Crypt 5") in rows
    assert ("Raw2", None) in rows

    options = {o["catalog_id"]: o["label"] for o in collector_data["catalog_options"]}
    assert options["Epic Arachne"] == "Epic Arachne"


@pytest.mark.asyncio
async def test_unmapped_raw_type_auto_matches_known_localization_and_preset_points(db_session):
    """Регрессия владельца 2026-09-25: загруженный пресет и реально распознанные ботом
    сундуки не объединялись в таблице — пресет матчился только по catalog_id, а у
    нераспознанных строк catalog_id всегда был пуст. Теперь нераспознанная строка,
    чей raw_type ТОЧНО совпадает с уже известным переводом (chest_localizations), сама
    показывается объединённой с этим catalog_id и очками уже заведённой конфигурации —
    без похода к внешнему переводчику, только по локальной таблице."""
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="automatch-slug", language="ru")
    db_session.add(ChestLocalization(canonical_type="Epic Fire Hydra", language="ru",
                                     display_text="Эпическая Огненная Гидра"))
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Epic Fire Hydra",
                                      points=65, is_in_pattern=True))
    db_session.add(Chest(collector_id=collector.id, sender_raw="P1", sender_canonical="P1",
                         chest_type_raw="Эпическая Огненная Гидра",
                         chest_type_canonical="Эпическая Огненная Гидра",
                         collected_at=datetime.fromisoformat("2026-06-20T10:00:00")))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    rows = resp.json()["collectors"][0]["rows"]
    assert len(rows) == 1, "распознанная строка должна слиться с конфигурацией пресета, а не удвоиться"
    row = rows[0]
    assert row["raw_type"] == "Эпическая Огненная Гидра"
    assert row["catalog_id"] == "Epic Fire Hydra"
    assert row["points"] == 65
    assert row["is_in_pattern"] is True
    assert row["total_ever"] == 1


@pytest.mark.asyncio
async def test_unmapped_raw_type_without_localization_stays_unmatched(db_session):
    """Отрицательный случай — не должно ложно матчиться на что попало."""
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="nomatch-slug", language="ko")
    db_session.add(Chest(collector_id=collector.id, sender_raw="P1", sender_canonical="P1",
                         chest_type_raw="불사조의 화염 히드라",
                         chest_type_canonical="불사조의 화염 히드라",
                         collected_at=datetime.fromisoformat("2026-06-20T10:00:00")))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    row = resp.json()["collectors"][0]["rows"][0]
    assert row["catalog_id"] is None
    assert row["points"] == 0


@pytest.mark.asyncio
async def test_catalog_options_include_reference_only_chest(db_session):
    """Sakura of Abundance: a chest with no points/translation configured yet anywhere —
    must still show up in the picker because it's in the master reference list."""
    user, token = await _create_user_with_token(db_session)
    await _create_collector(db_session, user.id, slug="reference-only-slug")
    db_session.add(ChestCatalogReference(catalog_id="Sakura of Abundance"))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    collector_data = resp.json()["collectors"][0]
    options = {o["catalog_id"] for o in collector_data["catalog_options"]}
    assert "Sakura of Abundance" in options


@pytest.mark.asyncio
async def test_post_rows_accepts_reference_only_catalog_id(db_session):
    user, token = await _create_user_with_token(db_session)
    await _create_collector(db_session, user.id, slug="accepts-reference-slug")
    db_session.add(ChestCatalogReference(catalog_id="Sakura of Abundance"))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/web/dashboard/chests/rows",
            json={"collector_slug": "accepts-reference-slug",
                 "rows": [{"raw_type": "X", "catalog_id": "Sakura of Abundance",
                           "custom_name": None, "points": 5, "is_in_pattern": True}]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_post_rows_rejects_unknown_catalog_id(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="bad-catalog-slug")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/web/dashboard/chests/rows",
            json={"collector_slug": "bad-catalog-slug",
                 "rows": [{"raw_type": "X", "catalog_id": "Not A Real Chest",
                           "custom_name": None, "points": 5, "is_in_pattern": True}]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_post_rows_rejects_other_users_collector(db_session):
    user, token = await _create_user_with_token(db_session)
    other_user, _ = await _create_user_with_token(db_session, email="other2@example.com")
    await _create_collector(db_session, other_user.id, slug="someone-elses-slug")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/web/dashboard/chests/rows",
            json={"collector_slug": "someone-elses-slug", "rows": []},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_post_rows_upserts_alias_and_configuration(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="upsert-slug")
    db_session.add(ChestTypeCatalog(canonical_type="Epic Arachne", pattern="T9", points=40))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/web/dashboard/chests/rows",
            json={"collector_slug": "upsert-slug",
                 "rows": [{"raw_type": "RawAB", "catalog_id": "Epic Arachne",
                           "custom_name": "Толстяк", "points": 99, "is_in_pattern": True}]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200

    alias = (await db_session.execute(
        select(ChestTypeAlias).where(ChestTypeAlias.collector_id == collector.id)
    )).scalar_one()
    assert alias.raw_type == "RawAB" and alias.catalog_id == "Epic Arachne"

    config = (await db_session.execute(
        select(ChestConfiguration).where(ChestConfiguration.collector_id == collector.id)
    )).scalar_one()
    assert config.points == 99 and config.is_in_pattern is True
    assert config.custom_name == "Толстяк"


@pytest.mark.asyncio
async def test_post_rows_two_raw_types_sharing_one_catalog_id_does_not_duplicate_config(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="shared-catalog-slug")
    db_session.add(ChestTypeCatalog(canonical_type="Yogwai", pattern="T9", points=40))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/web/dashboard/chests/rows",
            json={"collector_slug": "shared-catalog-slug",
                 "rows": [{"raw_type": "Exan", "catalog_id": "Yogwai",
                           "custom_name": None, "points": 40, "is_in_pattern": True,
                           "counts_toward_quota": False},
                          {"raw_type": "Ёкай", "catalog_id": "Yogwai",
                           "custom_name": None, "points": 40, "is_in_pattern": True,
                           "counts_toward_quota": False}]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200

    aliases = (await db_session.execute(
        select(ChestTypeAlias).where(ChestTypeAlias.collector_id == collector.id)
    )).scalars().all()
    assert {a.raw_type for a in aliases} == {"Exan", "Ёкай"}

    configs = (await db_session.execute(
        select(ChestConfiguration).where(ChestConfiguration.collector_id == collector.id)
    )).scalars().all()
    assert len(configs) == 1
    assert configs[0].catalog_id == "Yogwai" and configs[0].points == 40


@pytest.mark.asyncio
async def test_post_rows_full_replace_removes_omitted_rows(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="full-replace-slug")
    db_session.add(ChestTypeCatalog(canonical_type="Epic Arachne", pattern="T9", points=40))
    db_session.add(ChestTypeCatalog(canonical_type="Common Crypt 5", pattern="T5", points=5))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/web/dashboard/chests/rows",
            json={"collector_slug": "full-replace-slug",
                 "rows": [{"raw_type": "RawA", "catalog_id": "Epic Arachne",
                           "custom_name": "Толстяк", "points": 40, "is_in_pattern": True},
                          {"raw_type": "RawB", "catalog_id": "Common Crypt 5",
                           "custom_name": None, "points": 5, "is_in_pattern": False}]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200

    aliases = (await db_session.execute(
        select(ChestTypeAlias).where(ChestTypeAlias.collector_id == collector.id)
    )).scalars().all()
    assert {a.catalog_id for a in aliases} == {"Epic Arachne", "Common Crypt 5"}
    configs = (await db_session.execute(
        select(ChestConfiguration).where(ChestConfiguration.collector_id == collector.id)
    )).scalars().all()
    assert {c.catalog_id for c in configs} == {"Epic Arachne", "Common Crypt 5"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/web/dashboard/chests/rows",
            json={"collector_slug": "full-replace-slug",
                 "rows": [{"raw_type": "RawA", "catalog_id": "Epic Arachne",
                           "custom_name": "Толстяк", "points": 40, "is_in_pattern": True}]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200

    alias_b = (await db_session.execute(
        select(ChestTypeAlias).where(ChestTypeAlias.collector_id == collector.id,
                                     ChestTypeAlias.catalog_id == "Common Crypt 5")
    )).scalar_one_or_none()
    assert alias_b is None
    config_b = (await db_session.execute(
        select(ChestConfiguration).where(ChestConfiguration.collector_id == collector.id,
                                          ChestConfiguration.catalog_id == "Common Crypt 5")
    )).scalar_one_or_none()
    assert config_b is None

    alias_a = (await db_session.execute(
        select(ChestTypeAlias).where(ChestTypeAlias.collector_id == collector.id,
                                     ChestTypeAlias.catalog_id == "Epic Arachne")
    )).scalar_one()
    assert alias_a.raw_type == "RawA"
    config_a = (await db_session.execute(
        select(ChestConfiguration).where(ChestConfiguration.collector_id == collector.id,
                                          ChestConfiguration.catalog_id == "Epic Arachne")
    )).scalar_one()
    assert config_a.points == 40 and config_a.is_in_pattern is True
    assert config_a.custom_name == "Толстяк"


@pytest.mark.asyncio
async def test_patch_language_updates_own_collector(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="lang-slug")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            "/web/dashboard/chests/lang-slug/language",
            json={"language": "en"},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200
    await db_session.refresh(collector)
    assert collector.language == "en"


@pytest.mark.asyncio
async def test_patch_language_rejects_other_users_collector(db_session):
    owner, _ = await _create_user_with_token(db_session, email="c@example.com")
    intruder, intruder_token = await _create_user_with_token(db_session, email="d@example.com")
    await _create_collector(db_session, owner.id, slug="protected-slug")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            "/web/dashboard/chests/protected-slug/language",
            json={"language": "en"},
            headers={"Authorization": f"Bearer {intruder_token}"},
        )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_get_chests_includes_unmapped_sender_as_player_alias_row(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="player-rows-slug")
    db_session.add(Chest(collector_id=collector.id, sender_raw="Araiina",
                         sender_canonical="Araiina", chest_type_raw="X",
                         chest_type_canonical="X",
                         collected_at=datetime.utcnow() - timedelta(hours=1)))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    collector_data = resp.json()["collectors"][0]
    assert collector_data["player_alias_rows"] == [
        {"raw_name": "Araiina", "canonical_name": "Araiina", "raw_names": ["Araiina"],
         "rank": None, "troop_level": None, "hero_level": None}
    ]


@pytest.mark.asyncio
async def test_get_chests_includes_existing_player_alias_with_canonical_name(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="player-alias-slug")
    db_session.add(Chest(collector_id=collector.id, sender_raw="Araiina",
                         sender_canonical="Arahna", chest_type_raw="X",
                         chest_type_canonical="X",
                         collected_at=datetime.utcnow() - timedelta(hours=1)))
    db_session.add(PlayerAlias(collector_id=collector.id, raw_name="Araiina",
                               canonical_name="Arahna"))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    collector_data = resp.json()["collectors"][0]
    assert collector_data["player_alias_rows"] == [
        {"raw_name": "Araiina", "canonical_name": "Arahna", "raw_names": ["Araiina"],
         "rank": None, "troop_level": None, "hero_level": None}
    ]


@pytest.mark.asyncio
async def test_player_rows_one_per_player_with_latest_spelling(db_session):
    """Владелец 2026-12-05: все когда-либо распознанные написания одного игрока занимали по строке
    (ELDORADO: 171 строка на 114 игроков). Строка одна, видно последнее написание (по самому свежему
    сундуку), остальные — в raw_names, чтобы «Сохранить» отправил их обратно и они не стёрлись."""
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="one-row-slug")
    now = datetime.utcnow()
    for raw, hours in (("Дерэль_", 50), ("Дерэл b", 1), ("Дерэль", 20)):
        db_session.add(Chest(collector_id=collector.id, sender_raw=raw, sender_canonical=raw,
                             chest_type_raw="X", chest_type_canonical="X",
                             collected_at=now - timedelta(hours=hours)))
        db_session.add(PlayerAlias(collector_id=collector.id, raw_name=raw, canonical_name="Дерэль"))
    # написание в словаре без единого сундука — тоже в списке, но не «последнее»
    db_session.add(PlayerAlias(collector_id=collector.id, raw_name="Дeрэль old", canonical_name="Дерэль"))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    rows = resp.json()["collectors"][0]["player_alias_rows"]
    assert len(rows) == 1
    assert rows[0]["canonical_name"] == "Дерэль"
    assert rows[0]["raw_name"] == "Дерэл b"
    assert rows[0]["raw_names"][0] == "Дерэл b"
    assert set(rows[0]["raw_names"]) == {"Дерэль_", "Дерэл b", "Дерэль", "Дeрэль old"}


@pytest.mark.asyncio
async def test_player_rows_unmapped_spelling_stays_separate_row(db_session):
    """Новое написание, ещё не сопоставленное, — отдельной строкой: иначе его нельзя привязать."""
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="unmapped-sep-slug")
    for raw in ("Engel", "Engel i"):
        db_session.add(Chest(collector_id=collector.id, sender_raw=raw, sender_canonical=raw,
                             chest_type_raw="X", chest_type_canonical="X",
                             collected_at=datetime.utcnow() - timedelta(hours=1)))
    db_session.add(PlayerAlias(collector_id=collector.id, raw_name="Engel", canonical_name="Engel"))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    rows = resp.json()["collectors"][0]["player_alias_rows"]
    assert sorted((r["raw_name"], r["raw_names"]) for r in rows) == [
        ("Engel", ["Engel"]), ("Engel i", ["Engel i"])]


@pytest.mark.asyncio
async def test_saving_grouped_row_keeps_hidden_spellings(db_session):
    """Сайт отправляет каждое написание из raw_names с правильным именем — смена имени уводит
    за собой все скрытые написания, ни одно не удаляется."""
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="save-grouped-slug")
    cid = collector.id
    for raw in ("Дерэль_", "Дерэль"):
        db_session.add(Chest(collector_id=collector.id, sender_raw=raw, sender_canonical=raw,
                             chest_type_raw="X", chest_type_canonical="X",
                             collected_at=datetime.utcnow() - timedelta(hours=1)))
        db_session.add(PlayerAlias(collector_id=collector.id, raw_name=raw, canonical_name="Дерэль"))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/web/dashboard/chests/player-aliases",
                                 headers={"Authorization": f"Bearer {token}"},
                                 json={"collector_slug": "save-grouped-slug", "rows": [
                                     {"raw_name": "Дерэль_", "canonical_name": "Дерель"},
                                     {"raw_name": "Дерэль", "canonical_name": "Дерель"}]})
    assert resp.status_code == 200
    saved = (await db_session.execute(
        select(PlayerAlias.raw_name, PlayerAlias.canonical_name)
        .where(PlayerAlias.collector_id == cid))).all()
    assert sorted(saved) == [("Дерэль", "Дерель"), ("Дерэль_", "Дерель")]


@pytest.mark.asyncio
async def test_post_player_aliases_rejects_other_users_collector(db_session):
    user, token = await _create_user_with_token(db_session)
    other_user, _ = await _create_user_with_token(db_session, email="other3@example.com")
    await _create_collector(db_session, other_user.id, slug="not-mine-pa-slug")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/web/dashboard/chests/player-aliases",
            json={"collector_slug": "not-mine-pa-slug", "rows": []},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_post_player_aliases_creates_and_skips_empty_canonical(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="pa-create-slug")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/web/dashboard/chests/player-aliases",
            json={"collector_slug": "pa-create-slug",
                 "rows": [{"raw_name": "Araiina", "canonical_name": "Arahna"},
                          {"raw_name": "Unfixed", "canonical_name": None},
                          {"raw_name": "AlsoUnfixed", "canonical_name": "  "}]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200

    aliases = (await db_session.execute(
        select(PlayerAlias).where(PlayerAlias.collector_id == collector.id)
    )).scalars().all()
    assert len(aliases) == 1
    assert aliases[0].raw_name == "Araiina" and aliases[0].canonical_name == "Arahna"


@pytest.mark.asyncio
async def test_post_player_aliases_full_replace_removes_omitted_rows(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="pa-replace-slug")
    db_session.add(PlayerAlias(collector_id=collector.id, raw_name="OldRaw",
                               canonical_name="OldCanon"))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/web/dashboard/chests/player-aliases",
            json={"collector_slug": "pa-replace-slug",
                 "rows": [{"raw_name": "NewRaw", "canonical_name": "NewCanon"}]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200

    aliases = (await db_session.execute(
        select(PlayerAlias).where(PlayerAlias.collector_id == collector.id)
    )).scalars().all()
    assert len(aliases) == 1
    assert aliases[0].raw_name == "NewRaw"


@pytest.mark.asyncio
async def test_collector_and_configuration_persist_new_season_columns(db_session):
    from datetime import datetime
    from models import ChestConfiguration

    user, _ = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="season-columns-slug")
    collector.timezone_offset_minutes = 180
    collector.period_start = datetime.fromisoformat("2026-06-21T00:00:00")
    collector.period_end = datetime.fromisoformat("2026-07-05T00:00:00")
    collector.target_points = 5000
    collector.target_chests = 50
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Epic Crypt 30",
                                      points=80, is_in_pattern=True, counts_toward_quota=True))
    await db_session.commit()

    reloaded = (await db_session.execute(
        select(ChestCollector).where(ChestCollector.slug == "season-columns-slug")
    )).scalar_one()
    assert reloaded.timezone_offset_minutes == 180
    assert reloaded.period_start == datetime.fromisoformat("2026-06-21T00:00:00")
    assert reloaded.period_end == datetime.fromisoformat("2026-07-05T00:00:00")
    assert reloaded.target_points == 5000
    assert reloaded.target_chests == 50

    config = (await db_session.execute(
        select(ChestConfiguration).where(ChestConfiguration.collector_id == collector.id)
    )).scalar_one()
    assert config.counts_toward_quota is True


@pytest.mark.asyncio
async def test_new_season_columns_default_to_none_and_quota_defaults_to_false(db_session):
    from models import ChestConfiguration

    user, _ = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="season-defaults-slug")
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Rare Crypt 25",
                                      points=20, is_in_pattern=True))
    await db_session.commit()

    reloaded = (await db_session.execute(
        select(ChestCollector).where(ChestCollector.slug == "season-defaults-slug")
    )).scalar_one()
    assert reloaded.timezone_offset_minutes is None
    assert reloaded.period_start is None
    assert reloaded.period_end is None
    assert reloaded.target_points is None
    assert reloaded.target_chests is None

    config = (await db_session.execute(
        select(ChestConfiguration).where(ChestConfiguration.collector_id == collector.id)
    )).scalar_one()
    assert config.counts_toward_quota is False


@pytest.mark.asyncio
async def test_get_chests_includes_season_settings_fields(db_session):
    from datetime import datetime

    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="season-get-slug")
    collector.timezone_offset_minutes = 180
    collector.period_start = datetime.fromisoformat("2026-06-21T00:00:00")
    collector.period_end = datetime.fromisoformat("2026-07-05T00:00:00")
    collector.target_points = 5000
    collector.target_chests = 50
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    collector_data = resp.json()["collectors"][0]
    assert collector_data["timezone_offset_minutes"] == 180
    assert collector_data["period_start"] == "2026-06-21T00:00:00"
    assert collector_data["period_end"] == "2026-07-05T00:00:00"
    assert collector_data["target_points"] == 5000
    assert collector_data["target_chests"] == 50


@pytest.mark.asyncio
async def test_get_chests_season_settings_are_null_when_unconfigured(db_session):
    user, token = await _create_user_with_token(db_session)
    await _create_collector(db_session, user.id, slug="season-null-slug")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    collector_data = resp.json()["collectors"][0]
    assert collector_data["timezone_offset_minutes"] is None
    assert collector_data["period_start"] is None
    assert collector_data["period_end"] is None
    assert collector_data["target_points"] is None
    assert collector_data["target_chests"] is None


@pytest.mark.asyncio
async def test_patch_season_updates_own_collector(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="season-patch-slug")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            "/web/dashboard/chests/season-patch-slug/season",
            json={"timezone_offset_minutes": 180,
                 "period_start": "2026-06-21T00:00:00",
                 "period_end": "2026-07-05T00:00:00",
                 "target_points": 5000, "target_chests": 50},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200
    await db_session.refresh(collector)
    assert collector.timezone_offset_minutes == 180
    assert collector.target_points == 5000
    assert collector.target_chests == 50


@pytest.mark.asyncio
async def test_patch_season_partial_update_leaves_other_fields_untouched(db_session):
    from datetime import datetime

    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="season-partial-slug")
    collector.timezone_offset_minutes = 180
    collector.target_points = 5000
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            "/web/dashboard/chests/season-partial-slug/season",
            json={"target_chests": 50},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200
    await db_session.refresh(collector)
    assert collector.timezone_offset_minutes == 180
    assert collector.target_points == 5000
    assert collector.target_chests == 50


@pytest.mark.asyncio
async def test_patch_season_rejects_end_before_start_same_request(db_session):
    user, token = await _create_user_with_token(db_session)
    await _create_collector(db_session, user.id, slug="season-badorder-slug")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            "/web/dashboard/chests/season-badorder-slug/season",
            json={"period_start": "2026-07-05T00:00:00",
                 "period_end": "2026-06-21T00:00:00"},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_patch_season_rejects_new_end_conflicting_with_stored_start(db_session):
    from datetime import datetime

    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="season-conflict-slug")
    collector.period_start = datetime.fromisoformat("2026-06-21T00:00:00")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            "/web/dashboard/chests/season-conflict-slug/season",
            json={"period_end": "2026-06-01T00:00:00"},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_patch_season_rejects_other_users_collector(db_session):
    owner, _ = await _create_user_with_token(db_session, email="seasonowner@example.com")
    intruder, intruder_token = await _create_user_with_token(db_session, email="seasonintruder@example.com")
    await _create_collector(db_session, owner.id, slug="season-protected-slug")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            "/web/dashboard/chests/season-protected-slug/season",
            json={"target_points": 100},
            headers={"Authorization": f"Bearer {intruder_token}"},
        )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_get_chests_rows_include_quota_slot(db_session):
    from models import ChestConfiguration, ChestTypeAlias

    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="quota-get-slug")
    db_session.add(ChestTypeAlias(collector_id=collector.id, raw_type="RawEpic",
                                  catalog_id="Epic Crypt 30"))
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Epic Crypt 30",
                                      points=80, is_in_pattern=True, quota_slot=1))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    rows = resp.json()["collectors"][0]["rows"]
    row = next(r for r in rows if r["catalog_id"] == "Epic Crypt 30")
    assert row["quota_slot"] == 1


@pytest.mark.asyncio
async def test_post_rows_persists_quota_slot(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="quota-post-slug")
    db_session.add(ChestTypeCatalog(canonical_type="Epic Crypt 30", pattern="T9", points=80))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/web/dashboard/chests/rows",
            json={"collector_slug": "quota-post-slug",
                 "rows": [{"raw_type": "RawEpic", "catalog_id": "Epic Crypt 30",
                           "custom_name": None, "points": 80, "is_in_pattern": True,
                           "quota_slot": 1}]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200

    config = (await db_session.execute(
        select(ChestConfiguration).where(ChestConfiguration.collector_id == collector.id)
    )).scalar_one()
    assert config.quota_slot == 1


@pytest.mark.asyncio
async def test_get_chests_total_ever_sums_across_raw_aliases_sharing_catalog_id(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="total-ever-slug")
    # Two different raw OCR strings, both mapped to the same official chest
    db_session.add(ChestTypeAlias(collector_id=collector.id, raw_type="Exan",
                                  catalog_id="Yogwai"))
    db_session.add(ChestTypeAlias(collector_id=collector.id, raw_type="Yokai",
                                  catalog_id="Yogwai"))
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Yogwai",
                                      points=40, is_in_pattern=False,
                                      counts_toward_quota=False))
    for i in range(3):
        db_session.add(Chest(collector_id=collector.id, sender_raw="P1", sender_canonical="P1",
                             chest_type_raw="Exan", chest_type_canonical="Exan",
                             collected_at=datetime.fromisoformat(f"2026-06-2{i}T10:00:00")))
    for i in range(2):
        db_session.add(Chest(collector_id=collector.id, sender_raw="P1", sender_canonical="P1",
                             chest_type_raw="Yokai", chest_type_canonical="Yokai",
                             collected_at=datetime.fromisoformat(f"2026-06-1{i}T10:00:00")))
    # An unrelated unmapped raw type, never aliased
    db_session.add(Chest(collector_id=collector.id, sender_raw="P2", sender_canonical="P2",
                         chest_type_raw="Mystery Box", chest_type_canonical="Mystery Box",
                         collected_at=datetime.fromisoformat("2026-06-01T10:00:00")))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    rows = resp.json()["collectors"][0]["rows"]

    by_raw = {r["raw_type"]: r for r in rows}
    # Both aliases pointing at "Yogwai" are one row (latest spelling "Exan") with the combined
    # total (3 + 2 = 5), regardless of is_in_pattern/counts_toward_quota being False.
    assert "Yokai" not in by_raw
    assert by_raw["Exan"]["total_ever"] == 5
    assert set(by_raw["Exan"]["raw_types"]) == {"Exan", "Yokai"}
    # Unmapped raw type reports just its own count
    assert by_raw["Mystery Box"]["total_ever"] == 1


@pytest.mark.asyncio
async def test_get_presets_requires_auth():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests/presets")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_get_presets_returns_t9_with_valid_entries(db_session):
    _, token = await _create_user_with_token(db_session)
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests/presets",
                                headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    data = resp.json()
    assert "T9" in data
    t9 = data["T9"]
    assert len(t9) > 0
    by_catalog = {item["catalog_id"]: item for item in t9}
    assert by_catalog["Epic Crypt 35"]["points"] == 135
    assert by_catalog["Epic Crypt 35"]["is_in_pattern"] is True
    for item in t9:
        assert set(item.keys()) == {"catalog_id", "points", "is_in_pattern"}


@pytest.mark.asyncio
async def test_dashboard_history_list_requires_ownership(db_session):
    from datetime import datetime, timedelta
    from models import ChestSeasonHistory

    owner, owner_token = await _create_user_with_token(db_session, email="histowner0a@example.com")
    other, other_token = await _create_user_with_token(db_session, email="histother0a@example.com")
    collector = await _create_collector(db_session, owner.id, slug="hist-dash-1")
    db_session.add(ChestSeasonHistory(
        collector_id=collector.id,
        period_start=datetime.utcnow() - timedelta(days=14),
        period_end=datetime.utcnow(),
        summary_json={"totals": {"total_points": 42}, "players": []},
    ))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/web/dashboard/chests/{collector.slug}/history",
            headers={"Authorization": f"Bearer {other_token}"},
        )
    assert resp.status_code == 403

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/web/dashboard/chests/{collector.slug}/history",
            headers={"Authorization": f"Bearer {owner_token}"},
        )
    assert resp.status_code == 200
    assert resp.json()["seasons"][0]["total_points"] == 42


@pytest.mark.asyncio
async def test_dashboard_history_detail_unknown_season_returns_404(db_session):
    owner, owner_token = await _create_user_with_token(db_session, email="histowner1a@example.com")
    collector = await _create_collector(db_session, owner.id, slug="hist-dash-2")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/web/dashboard/chests/{collector.slug}/history/99999",
            headers={"Authorization": f"Bearer {owner_token}"},
        )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_post_player_profiles_saves_rank_and_troop(db_session):
    user, token = await _create_user_with_token(db_session, email="pp1@test.com")
    collector = await _create_collector(db_session, user.id, slug="pp-slug-1")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/web/dashboard/chests/player-profiles",
            json={"collector_slug": "pp-slug-1", "rows": [
                {"canonical_name": "Alice", "rank": "Офицер", "troop_level": "G8 S8 M8"},
                {"canonical_name": "Bob",   "rank": "Рядовой", "troop_level": None},
            ]},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

    profiles = (await db_session.execute(
        select(PlayerProfile).where(PlayerProfile.collector_id == collector.id)
    )).scalars().all()
    by_name = {p.canonical_name: p for p in profiles}
    assert by_name["Alice"].rank == "Офицер"
    assert by_name["Alice"].troop_level == "G8 S8 M8"
    assert by_name["Bob"].rank == "Рядовой"
    assert by_name["Bob"].troop_level is None


@pytest.mark.asyncio
async def test_post_player_profiles_forbidden_for_other_collector(db_session):
    user, token = await _create_user_with_token(db_session, email="pp2@test.com")
    other_user, _ = await _create_user_with_token(db_session, email="pp3@test.com")
    await _create_collector(db_session, other_user.id, slug="other-slug-pp")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/web/dashboard/chests/player-profiles",
            json={"collector_slug": "other-slug-pp", "rows": []},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_get_chests_player_alias_rows_include_profile_fields(db_session):
    user, token = await _create_user_with_token(db_session, email="pp4@test.com")
    collector = await _create_collector(db_session, user.id, slug="pp-slug-4")
    db_session.add(PlayerAlias(collector_id=collector.id, raw_name="alice_ocr",
                               canonical_name="Alice"))
    db_session.add(PlayerProfile(collector_id=collector.id, canonical_name="Alice",
                                 rank="Глава", troop_level="G9 S9 M9"))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    player_rows = resp.json()["collectors"][0]["player_alias_rows"]
    alice = next(r for r in player_rows if r["raw_name"] == "alice_ocr")
    assert alice["rank"] == "Глава"
    assert alice["troop_level"] == "G9 S9 M9"


@pytest.mark.asyncio
async def test_delete_collector_removes_all_dependent_rows(db_session):
    """Reproduces the P0 bug: deleting a collector with chest_configurations,
    chest_type_aliases, player_aliases, clan_roster or chest_season_history rows
    used to hit a FK violation (those tables had no ON DELETE CASCADE and were
    never explicitly cleaned up) — the delete silently failed and the collector
    stayed in the list.

    SQLite (used in this test DB) doesn't enforce FK constraints by default —
    turn it on so this test fails the same way production Postgres would if the
    fix regresses, not just silently leave orphans behind."""
    await db_session.execute(text("PRAGMA foreign_keys=ON"))
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="to-delete-slug")
    db_session.add(Chest(collector_id=collector.id, sender_raw="P1", sender_canonical="P1",
                         chest_type_raw="Raw1", chest_type_canonical="Raw1",
                         collected_at=datetime.fromisoformat("2026-06-20T10:00:00")))
    db_session.add(ChestTypeAlias(collector_id=collector.id, raw_type="Raw1",
                                  catalog_id="Epic Arachne"))
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Epic Arachne",
                                      points=40, is_in_pattern=True))
    db_session.add(PlayerAlias(collector_id=collector.id, raw_name="alice_ocr",
                               canonical_name="Alice"))
    db_session.add(ClanRosterEntry(collector_id=collector.id, raw_name="alice_ocr",
                                   canonical_name="Alice"))
    db_session.add(PlayerProfile(collector_id=collector.id, canonical_name="Alice",
                                 rank="Глава", troop_level="G9 S9 M9"))
    db_session.add(ChestSeasonHistory(
        collector_id=collector.id,
        period_start=datetime.fromisoformat("2026-06-01T00:00:00"),
        period_end=datetime.fromisoformat("2026-06-15T00:00:00"),
        target_points_snapshot=1000, target_chests_snapshot=10,
        summary_json={"chest_types": [], "players": []},
    ))
    db_session.add(AncientCalculation(
        collector_id=collector.id,
        strategy="A", clan_preset="G8S8M8",
        summon_levels={"g": 8, "s": 8, "m": 8},
        amplification_coef=1.5,
        officer_count=5, veteran_count=10,
        total_quota_millions=42.0,
        result_json={"days": 10},
    ))
    await db_session.commit()
    collector_id = collector.id

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete("/web/dashboard/chests/to-delete-slug",
                                   headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text

    assert (await db_session.execute(
        select(ChestCollector).where(ChestCollector.id == collector_id)
    )).scalar_one_or_none() is None
    assert (await db_session.execute(
        select(Chest).where(Chest.collector_id == collector_id)
    )).scalar_one_or_none() is None
    assert (await db_session.execute(
        select(ChestTypeAlias).where(ChestTypeAlias.collector_id == collector_id)
    )).scalar_one_or_none() is None
    assert (await db_session.execute(
        select(ChestConfiguration).where(ChestConfiguration.collector_id == collector_id)
    )).scalar_one_or_none() is None
    assert (await db_session.execute(
        select(PlayerAlias).where(PlayerAlias.collector_id == collector_id)
    )).scalar_one_or_none() is None
    assert (await db_session.execute(
        select(ClanRosterEntry).where(ClanRosterEntry.collector_id == collector_id)
    )).scalar_one_or_none() is None
    assert (await db_session.execute(
        select(PlayerProfile).where(PlayerProfile.collector_id == collector_id)
    )).scalar_one_or_none() is None
    assert (await db_session.execute(
        select(ChestSeasonHistory).where(ChestSeasonHistory.collector_id == collector_id)
    )).scalar_one_or_none() is None
    assert (await db_session.execute(
        select(AncientCalculation).where(AncientCalculation.collector_id == collector_id)
    )).scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_delete_collector_rejects_other_users_collector(db_session):
    user, token = await _create_user_with_token(db_session)
    other_user, _ = await _create_user_with_token(db_session, email="other3@example.com")
    await _create_collector(db_session, other_user.id, slug="not-yours-slug")
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete("/web/dashboard/chests/not-yours-slug",
                                   headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 403


# ---- «Скрыть игрока из учёта» (владелец 2026-10-24) ----

async def _add_chest(db, collector_id, sender, ctype="Epic Arachne"):
    db.add(Chest(collector_id=collector_id, sender_raw=sender, sender_canonical=sender,
                 chest_type_raw=ctype, chest_type_canonical=ctype,
                 collected_at=datetime.utcnow() - timedelta(hours=1)))   # свежий: старше 7 дней игрок скрывается


@pytest.mark.asyncio
async def test_player_hide_removes_player_from_list_and_summary_but_keeps_chests(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="hide-slug", language="ru")
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Epic Arachne",
                                      points=40, is_in_pattern=True))
    db_session.add(PlayerAlias(collector_id=collector.id, raw_name="Araiina", canonical_name="Arahna"))
    await _add_chest(db_session, collector.id, "Araiina")   # игрок под псевдонимом
    await _add_chest(db_session, collector.id, "Stayer")    # игрок без псевдонима
    await db_session.commit()
    auth = {"Authorization": f"Bearer {token}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/web/dashboard/chests/player-hide", headers=auth,
                                 json={"collector_slug": "hide-slug", "canonical_name": "Arahna"})
        assert resp.status_code == 200
        assert resp.json()["hidden_players"] == ["Arahna"]

        data = (await client.get("/web/dashboard/chests", headers=auth)).json()["collectors"][0]
        assert data["hidden_players"] == ["Arahna"]
        assert [r["canonical_name"] for r in data["player_alias_rows"]] == ["Stayer"]

        summary = (await client.get("/api/v1/chests/summary/hide-slug")).json()
        assert [p["name"] for p in summary["players"]] == ["Stayer"]

    # сундуки остались в базе — ничего не удалено
    n = (await db_session.execute(select(Chest).where(Chest.collector_id == collector.id))).scalars().all()
    assert len(n) == 2


@pytest.mark.asyncio
async def test_player_hide_restore_brings_player_back(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="unhide-slug", language="ru")
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Epic Arachne",
                                      points=40, is_in_pattern=True))
    await _add_chest(db_session, collector.id, "Stayer")
    await db_session.commit()
    auth = {"Authorization": f"Bearer {token}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/web/dashboard/chests/player-hide", headers=auth,
                          json={"collector_slug": "unhide-slug", "canonical_name": "Stayer"})
        assert (await client.get("/api/v1/chests/summary/unhide-slug")).json()["players"] == []
        resp = await client.post("/web/dashboard/chests/player-hide", headers=auth,
                                 json={"collector_slug": "unhide-slug", "canonical_name": "Stayer", "hidden": False})
        assert resp.json()["hidden_players"] == []
        summary = (await client.get("/api/v1/chests/summary/unhide-slug")).json()
    assert [p["name"] for p in summary["players"]] == ["Stayer"]


@pytest.mark.asyncio
async def test_saving_players_tab_keeps_alias_and_profile_of_hidden_player(db_session):
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="hide-save-slug")
    collector.hidden_players = ["Arahna"]
    db_session.add(PlayerAlias(collector_id=collector.id, raw_name="Araiina", canonical_name="Arahna"))
    db_session.add(PlayerProfile(collector_id=collector.id, canonical_name="Arahna", rank="Офицер", hero_level=350))
    await db_session.commit()
    auth = {"Authorization": f"Bearer {token}"}

    # вкладка «Игроки» скрытого игрока не показывает, поэтому при сохранении его в строках нет
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r1 = await client.post("/web/dashboard/chests/player-aliases", headers=auth,
                               json={"collector_slug": "hide-save-slug",
                                     "rows": [{"raw_name": "Other", "canonical_name": "Other"}]})
        r2 = await client.post("/web/dashboard/chests/player-profiles", headers=auth,
                               json={"collector_slug": "hide-save-slug", "rows": [{"canonical_name": "Other"}]})
    assert r1.status_code == 200 and r2.status_code == 200

    aliases = {(a.raw_name, a.canonical_name) for a in (await db_session.execute(
        select(PlayerAlias).where(PlayerAlias.collector_id == collector.id))).scalars().all()}
    assert aliases == {("Araiina", "Arahna"), ("Other", "Other")}
    profiles = {p.canonical_name: p for p in (await db_session.execute(
        select(PlayerProfile).where(PlayerProfile.collector_id == collector.id))).scalars().all()}
    assert profiles["Arahna"].rank == "Офицер" and profiles["Arahna"].hero_level == 350


@pytest.mark.asyncio
async def test_player_hide_rejects_other_users_collector_and_empty_name(db_session):
    user, token = await _create_user_with_token(db_session)
    other, _ = await _create_user_with_token(db_session, email="other-hide@example.com")
    await _create_collector(db_session, other.id, slug="not-mine-hide-slug")
    await _create_collector(db_session, user.id, slug="mine-hide-slug")
    await db_session.commit()
    auth = {"Authorization": f"Bearer {token}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r_other = await client.post("/web/dashboard/chests/player-hide", headers=auth,
                                    json={"collector_slug": "not-mine-hide-slug", "canonical_name": "X"})
        r_empty = await client.post("/web/dashboard/chests/player-hide", headers=auth,
                                    json={"collector_slug": "mine-hide-slug", "canonical_name": "  "})
    assert r_other.status_code == 403
    assert r_empty.status_code == 422


@pytest.mark.asyncio
async def test_chest_rows_one_per_catalog_with_latest_spelling(db_session):
    """Владелец 2026-12-10: кривые написания одного сундука (окно игры открыто чуть не так) занимали
    по строке. Строка одна на сундук каталога, видно написание самого свежего сундука, остальные —
    в raw_types, чтобы «Сохранить» отправил их обратно и словарь их не потерял."""
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="chest-one-row-slug")
    now = datetime.utcnow()
    for raw, hours in (("Epic Crypt", 50), ("Epic Cryp1", 1), ("Ep1c Crypt", 20)):
        db_session.add(Chest(collector_id=collector.id, sender_raw="P1", sender_canonical="P1",
                             chest_type_raw=raw, chest_type_canonical=raw,
                             collected_at=now - timedelta(hours=hours)))
        db_session.add(ChestTypeAlias(collector_id=collector.id, raw_type=raw,
                                      catalog_id="Epic Crypt 30"))
    # написание в словаре без единого сундука — тоже в списке, но не «последнее»
    db_session.add(ChestTypeAlias(collector_id=collector.id, raw_type="Epik Crypt old",
                                  catalog_id="Epic Crypt 30"))
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Epic Crypt 30",
                                      points=80, is_in_pattern=True))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    rows = resp.json()["collectors"][0]["rows"]
    assert len(rows) == 1
    row = rows[0]
    assert row["catalog_id"] == "Epic Crypt 30"
    assert row["raw_type"] == "Epic Cryp1"
    assert row["raw_types"][0] == "Epic Cryp1"
    assert set(row["raw_types"]) == {"Epic Crypt", "Epic Cryp1", "Ep1c Crypt", "Epik Crypt old"}
    assert row["points"] == 80
    assert row["total_ever"] == 3


@pytest.mark.asyncio
async def test_chest_rows_auto_matched_spelling_joins_existing_catalog_row(db_session):
    """Нераспознанное написание, которое по таблице переводов само узналось как уже заведённый
    сундук, — не отдельная строка, а ещё одно написание той же строки."""
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="chest-join-slug", language="ru")
    db_session.add(ChestLocalization(canonical_type="Epic Fire Hydra", language="ru",
                                     display_text="Эпическая Огненная Гидра"))
    db_session.add(ChestTypeAlias(collector_id=collector.id, raw_type="Эпическая Огнeнная Гидра",
                                  catalog_id="Epic Fire Hydra"))
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Epic Fire Hydra",
                                      points=65, is_in_pattern=True))
    now = datetime.utcnow()
    for raw, hours in (("Эпическая Огнeнная Гидра", 5), ("Эпическая Огненная Гидра", 1)):
        db_session.add(Chest(collector_id=collector.id, sender_raw="P1", sender_canonical="P1",
                             chest_type_raw=raw, chest_type_canonical=raw,
                             collected_at=now - timedelta(hours=hours)))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    rows = resp.json()["collectors"][0]["rows"]
    assert len(rows) == 1
    assert rows[0]["raw_type"] == "Эпическая Огненная Гидра"
    assert set(rows[0]["raw_types"]) == {"Эпическая Огнeнная Гидра", "Эпическая Огненная Гидра"}
    assert rows[0]["total_ever"] == 2


@pytest.mark.asyncio
async def test_chest_rows_unmapped_spellings_stay_separate(db_session):
    """Написания без сундука из каталога — каждое своей строкой: иначе их нельзя привязать по отдельности."""
    user, token = await _create_user_with_token(db_session)
    collector = await _create_collector(db_session, user.id, slug="chest-sep-slug")
    for raw in ("Mystery Box", "Mystery B0x"):
        db_session.add(Chest(collector_id=collector.id, sender_raw="P1", sender_canonical="P1",
                             chest_type_raw=raw, chest_type_canonical=raw,
                             collected_at=datetime.utcnow() - timedelta(hours=1)))
    db_session.add(ChestConfiguration(collector_id=collector.id, catalog_id="Common Crypt 5",
                                      points=5, is_in_pattern=True))
    await db_session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/web/dashboard/chests",
                                headers={"Authorization": f"Bearer {token}"})
    rows = resp.json()["collectors"][0]["rows"]
    assert sorted((r["raw_type"] or "", r["raw_types"]) for r in rows) == [
        ("", []), ("Mystery B0x", ["Mystery B0x"]), ("Mystery Box", ["Mystery Box"])]
