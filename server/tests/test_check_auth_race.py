"""Гонка авторегистрации: два одновременных /check_auth с нового ПК.

Живой случай 2026-12-11 15:57 UTC (HWID EBDE7D4D0AC01EEA): оба запроса
сделали SELECT, оба не нашли пользователя, первый вставил строку, второй
упал UniqueViolation на ix_users_hwid → 500. Второй запрос обязан получить
ту же строку, которую создал первый.
"""
import pytest
from sqlalchemy import func, select

import main
from models import User


class _EmptyResult:
    def scalar_one_or_none(self):
        return None


@pytest.mark.asyncio
async def test_get_or_create_user_survives_concurrent_insert(db_session):
    # Первый запрос уже создал пользователя и закоммитил.
    db_session.add(User(hwid="RACEHWID00000001", ref_code="RACE0001"))
    await db_session.commit()
    existing_id = (await db_session.execute(
        select(User.id).where(User.hwid == "RACEHWID00000001"))).scalar_one()

    from database import get_db
    async for db in main.app.dependency_overrides[get_db]():
        # Второй запрос сделал SELECT до коммита первого — увидел пустоту.
        real_execute = db.execute
        calls = {"n": 0}

        async def execute_with_stale_first_select(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return _EmptyResult()
            return await real_execute(*args, **kwargs)

        db.execute = execute_with_stale_first_select
        async with db.begin():
            user = await main._get_or_create_user("RACEHWID00000001", db, ip="1.2.3.4")
            assert user.id == existing_id
            assert user.ip_address == "1.2.3.4"

    count = (await db_session.execute(
        select(func.count(User.id)).where(User.hwid == "RACEHWID00000001"))).scalar()
    assert count == 1
