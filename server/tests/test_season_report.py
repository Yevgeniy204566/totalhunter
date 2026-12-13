"""Отчёт сезона в Google-таблицу (владелец 2026-12-13): призовые места, должники по эпическим склепам,
долг 10 млн серебра за каждый недобранный склеп, общий долг делится между 1–3 местом по долям."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import season_report
from season_report import build_report_rows, is_report_collector


def _p(name, points, epic, total=10):
    return {"name": name, "points": points, "total": total, "quotas": {"1": epic, "2": 0}}


SUMMARY = {"players": [
    _p("Low", 5, 0), _p("Top2", 900, 300), _p("Top1", 1000, 250),
    _p("Mid", 500, 150), _p("Top3", 800, 200), _p("Near", 400, 199),
]}
QUOTAS = [{"slot": 1, "name": "Epic Crypts", "target": 200, "mode": "fixed"}]
START = datetime(2026, 11, 29, 0, 1, tzinfo=timezone.utc)
END = datetime(2026, 12, 13, 0, 1, tzinfo=timezone.utc)


def _rows():
    return build_report_rows("229", "ELDORADO", START, END, SUMMARY, QUOTAS)


def _find(rows, first_cell):
    return next(i for i, r in enumerate(rows) if r and r[0] == first_cell)


def test_title_has_clan_and_local_dates():
    assert _rows()[0][0] == "ELDORADO (229) — итоги сезона 29.11.2026 – 13.12.2026"


def test_top3_by_points_with_default_shares():
    rows = _rows()
    h = _find(rows, "Место")
    top = rows[h + 1:h + 4]
    assert [r[1] for r in top] == ["Top1", "Top2", "Top3"]
    assert [r[5] for r in top] == ["50%", "30%", "20%"]


def test_debtors_sorted_by_epic_with_debt_10m_each_missing():
    rows = _rows()
    h = _find(rows, "№")
    debtors = rows[h + 1:]
    assert [(r[1], r[2], r[3], r[4]) for r in debtors] == [
        ("Low", 0, 200, 2000), ("Mid", 150, 50, 500), ("Near", 199, 1, 10)]


def test_total_debt_formula_covers_debtor_rows_and_prizes_reference_it():
    rows = _rows()
    total_row = _find(rows, "Общий долг, млн серебра")
    first, last = _find(rows, "№") + 2, len(rows)   # номера строк в таблице с 1
    assert rows[total_row][1] == f"=SUM(E{first}:E{last})"
    h = _find(rows, "Место")
    for i in range(3):
        sheet_row = h + 2 + i
        assert rows[h + 1 + i][6] == f"=$B${total_row + 1}*F{sheet_row}"


def test_report_only_for_main_eldorado_table():
    c = lambda k, clan, n=1: SimpleNamespace(kingdom=k, clan=clan, address_number=n)
    assert is_report_collector(c("229", "ELDORADO"))
    assert is_report_collector(c("229", "eldorado"))
    assert not is_report_collector(c("229", "ELDORADO", 2))
    assert not is_report_collector(c("450", "ELDORADO"))
    assert not is_report_collector(c("229", "Hot"))


def test_schedule_does_nothing_for_other_clans(monkeypatch):
    called = []
    monkeypatch.setattr(season_report, "create_report", lambda *a, **k: called.append(a))
    other = SimpleNamespace(kingdom="450", clan="Hot", address_number=1, timezone_offset_minutes=0)
    season_report.schedule_report(other, SUMMARY, START, END, QUOTAS)
    assert called == []


@pytest.mark.asyncio
async def test_create_report_without_connected_drive_is_silent(db_session):
    # Drive не подключён — закрытие сезона не должно падать
    await season_report.create_report("229", "ELDORADO", START, END, SUMMARY, QUOTAS,
                                      session_factory=lambda: db_session)


@pytest.mark.asyncio
async def test_timed_close_schedules_report_with_closed_season(db_session, monkeypatch):
    from datetime import timedelta
    from models import ChestCollector
    from chest_history import run_archive_tick
    calls = []
    monkeypatch.setattr(season_report, "schedule_report", lambda c, *a: calls.append((c.clan, a)))
    start = datetime.utcnow() - timedelta(days=15)
    end = datetime.utcnow() - timedelta(days=1)
    db_session.add(ChestCollector(kingdom="229", clan="ELDORADO", user_id=1, slug="s-el",
                                  timezone_offset_minutes=0, period_start=start, period_end=end,
                                  quotas=QUOTAS))
    await db_session.flush()
    await run_archive_tick(db_session)
    assert len(calls) == 1
    clan, (summary, p_start, p_end, quotas) = calls[0]
    assert clan == "ELDORADO" and "players" in summary
    assert (p_start, p_end, quotas) == (start, end, QUOTAS)


def test_veterans_and_privates_excluded_from_prizes_and_debtors():
    summary = {"players": [
        dict(_p("Vet", 2000, 0), rank="Ветеран"), dict(_p("Pvt", 1900, 10), rank="Рядовой"),
        dict(_p("Off", 1000, 50), rank="Офицер"), dict(_p("Head", 900, 300), rank="Глава"),
        dict(_p("Sen", 800, 250), rank="Старший"), dict(_p("NoRank", 700, 100), rank=None),
    ]}
    rows = build_report_rows("229", "ELDORADO", START, END, summary, QUOTAS)
    h = _find(rows, "Место")
    assert [r[1] for r in rows[h + 1:h + 4]] == ["Off", "Head", "Sen"]
    assert [r[1] for r in rows[_find(rows, "№") + 1:]] == ["Off", "NoRank"]
