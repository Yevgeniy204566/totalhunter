"""
season_report.py — отчёт сезона сундуков в Google-таблицу владельца (владелец 2026-12-13).

Сервер сам создаёт таблицу в момент закрытия сезона (кнопкой или по времени), без опроса.
Пока только для основной таблицы ELDORADO (229). В таблице: 3 призовых места по очкам и
должники по эпическим склепам (норма квоты 1 сезона, 10 млн серебра за каждый недобранный).
Владелец удаляет строки мультов — формулы пересчитывают общий долг и призы по долям 50/30/20
(доли — обычные ячейки, владелец меняет сам).

Доступ к Drive: один раз GET /admin/google-drive/connect (тот же логин, что у /admin), Google
спрашивает разрешение только на файлы, созданные приложением (drive.file), ключ хранится в БД.
"""
import asyncio
import logging
import os
import secrets
import time
import urllib.parse

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import delete, select

from database import AsyncSessionLocal
from models import GoogleDriveToken

logger = logging.getLogger(__name__)

REPORT_CLANS = {("229", "eldorado")}          # (королевство, клан) — только основная таблица (адрес 1)
DEBT_PER_CRYPT_MLN = 10
PRIZE_SHARES = ["50%", "30%", "20%"]
EXCLUDED_RANKS = {"Ветеран", "Рядовой"}      # звания из выпадающего списка публичной страницы

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
DRIVE_REDIRECT_URI = os.environ.get(
    "GOOGLE_DRIVE_REDIRECT_URI", "https://api.total-hunter.com/admin/google-drive/callback")
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"

_background: set = set()   # держим ссылки на задачи, иначе asyncio может собрать их до завершения


def is_report_collector(collector) -> bool:
    key = (str(collector.kingdom).strip().lower(), str(collector.clan).strip().lower())
    return key in REPORT_CLANS and (collector.address_number or 1) == 1


def _epic_norm(quotas) -> int:
    slot1 = next((q for q in (quotas or []) if int(q.get("slot", 0)) == 1), None)
    return int(slot1.get("target") or 0) if slot1 else 0


def build_report_rows(kingdom, clan, period_start, period_end, summary, quotas) -> list[list]:
    """Строки листа сверху вниз. Даты сезона — время клана (так они хранятся у сборщика)."""
    norm = _epic_norm(quotas)
    # Ветераны и рядовые не участвуют ни в призах, ни в штрафах; без звания — обычный участник
    players = sorted((p for p in summary.get("players") or [] if p.get("rank") not in EXCLUDED_RANKS),
                     key=lambda p: -(p.get("points") or 0))
    epic = lambda p: int((p.get("quotas") or {}).get("1") or 0)

    rows: list[list] = [
        [f"{clan} ({kingdom}) — итоги сезона {period_start:%d.%m.%Y} – {period_end:%d.%m.%Y}"],
        [f"Норма эпических склепов: {norm}. Долг — {DEBT_PER_CRYPT_MLN} млн серебра за каждый недобранный "
         f"склеп. Ветераны и рядовые не учитываются. Удалите строки мультов — общий долг и призы "
         f"пересчитаются. Доли призов можно менять."],
        [],
        ["Призовые места"],
        ["Место", "Игрок", "Очки", "Сундуков", "Эпических склепов", "Доля", "Приз, млн серебра"],
    ]
    top_at = len(rows)
    rows += [[i + 1, p["name"], p.get("points") or 0, p.get("total") or 0, epic(p), PRIZE_SHARES[i], None]
             for i, p in enumerate(players[:3])]
    rows.append([])
    total_at = len(rows)
    rows.append(["Общий долг, млн серебра", None])
    rows += [[], ["Должники по эпическим склепам"],
             ["№", "Игрок", "Эпических склепов", "Недобрано", "Долг, млн серебра"]]
    debtors = sorted((p for p in players if epic(p) < norm), key=lambda p: (epic(p), p["name"]))
    first = len(rows) + 1
    rows += [[i + 1, p["name"], epic(p), norm - epic(p), (norm - epic(p)) * DEBT_PER_CRYPT_MLN]
             for i, p in enumerate(debtors)]

    rows[total_at][1] = f"=SUM(E{first}:E{len(rows)})" if debtors else 0
    for i in range(len(players[:3])):
        r = top_at + i
        rows[r][6] = f"=$B${total_at + 1}*F{r + 1}"
    return rows


def schedule_report(collector, summary, period_start, period_end, quotas) -> None:
    """Вызывается после commit закрытия сезона. Ошибка отчёта не трогает закрытие."""
    if not is_report_collector(collector):
        return
    task = asyncio.create_task(create_report(
        str(collector.kingdom), collector.clan, period_start, period_end, summary, quotas))
    _background.add(task)
    task.add_done_callback(_background.discard)


async def _access_token(client: httpx.AsyncClient, refresh_token: str) -> str:
    resp = await client.post("https://oauth2.googleapis.com/token", data={
        "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
        "refresh_token": refresh_token, "grant_type": "refresh_token",
    })
    resp.raise_for_status()
    return resp.json()["access_token"]


async def create_report(kingdom, clan, period_start, period_end, summary, quotas,
                        session_factory=AsyncSessionLocal) -> None:
    try:
        async with session_factory() as db:
            token = (await db.execute(select(GoogleDriveToken).order_by(GoogleDriveToken.id.desc()))
                     ).scalars().first()
        if token is None:
            logger.warning("season_report: Google Drive не подключён — отчёт %s (%s) не создан", clan, kingdom)
            return
        rows = build_report_rows(kingdom, clan, period_start, period_end, summary, quotas)
        title = f"{clan} — итоги сезона {period_start:%d.%m}–{period_end:%d.%m.%Y}"
        async with httpx.AsyncClient(timeout=30) as client:
            headers = {"Authorization": f"Bearer {await _access_token(client, token.refresh_token)}"}
            resp = await client.post("https://sheets.googleapis.com/v4/spreadsheets", headers=headers, json={
                "properties": {"title": title, "locale": "ru_RU"},
                "sheets": [{"properties": {"title": "Итоги"}}],
            })
            resp.raise_for_status()
            sheet_id = resp.json()["spreadsheetId"]
            resp = await client.put(
                f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/"
                f"{urllib.parse.quote('Итоги!A1')}",
                params={"valueInputOption": "USER_ENTERED"}, headers=headers,
                json={"values": [["" if v is None else v for v in r] for r in rows]},
            )
            resp.raise_for_status()
        logger.info("season_report: отчёт %s (%s) создан, spreadsheet %s", clan, kingdom, sheet_id)
    except Exception:
        logger.exception("season_report: отчёт %s (%s) не создан", clan, kingdom)


# ── Подключение Google Drive (один раз) ──────────────────────────────────────

router = APIRouter(prefix="/admin/google-drive", tags=["season-report"])
_basic = HTTPBasic()
_states: dict[str, float] = {}
STATE_TTL_SEC = 600


def _require_basic_auth(credentials: HTTPBasicCredentials = Depends(_basic)):
    """Тот же логин, что у /admin (ADMIN_USER / ADMIN_TOKEN)."""
    user_ok = secrets.compare_digest(credentials.username.encode(),
                                     os.environ.get("ADMIN_USER", "admin").encode())
    pass_ok = secrets.compare_digest(credentials.password.encode(),
                                     os.environ.get("ADMIN_TOKEN", "").encode())
    if not (user_ok and pass_ok and os.environ.get("ADMIN_TOKEN")):
        raise HTTPException(status_code=401, detail="Unauthorized",
                            headers={"WWW-Authenticate": 'Basic realm="Total Hunter Admin"'})


@router.get("/connect", dependencies=[Depends(_require_basic_auth)])
async def drive_connect():
    now = time.time()
    for s, t in list(_states.items()):
        if now - t > STATE_TTL_SEC:
            _states.pop(s, None)
    state = secrets.token_urlsafe(24)
    _states[state] = now
    params = urllib.parse.urlencode({
        "client_id": GOOGLE_CLIENT_ID, "redirect_uri": DRIVE_REDIRECT_URI, "response_type": "code",
        "scope": f"openid email {DRIVE_SCOPE}", "state": state,
        "access_type": "offline", "prompt": "consent",   # prompt=consent — иначе Google не отдаст refresh_token повторно
    })
    return RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")


def _page(text: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(f"<html><body style='font:20px sans-serif;padding:40px'>{text}</body></html>",
                        status_code=status)


@router.get("/callback")
async def drive_callback(code: str = None, state: str = None, error: str = None):
    # без Basic Auth: возврат от Google, защита — одноразовый state из /connect
    issued = _states.pop(state, None) if state else None
    if error or not code or issued is None or time.time() - issued > STATE_TTL_SEC:
        return _page("Подключение не выполнено. Откройте /admin/google-drive/connect ещё раз.", 400)
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post("https://oauth2.googleapis.com/token", data={
            "code": code, "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
            "redirect_uri": DRIVE_REDIRECT_URI, "grant_type": "authorization_code",
        })
    data = resp.json() if resp.status_code == 200 else {}
    refresh = data.get("refresh_token")
    if not refresh:
        logger.warning("season_report: обмен кода не дал refresh_token, HTTP %s", resp.status_code)
        return _page("Google не выдал доступ. Откройте /admin/google-drive/connect ещё раз.", 400)
    email = None
    try:
        from google.oauth2 import id_token as google_id_token
        from google.auth.transport import requests as google_requests
        email = google_id_token.verify_oauth2_token(
            data.get("id_token", ""), google_requests.Request(), GOOGLE_CLIENT_ID).get("email")
    except Exception:
        pass
    async with AsyncSessionLocal() as db:
        await db.execute(delete(GoogleDriveToken))
        db.add(GoogleDriveToken(email=email, refresh_token=refresh))
        await db.commit()
    return _page(f"Google Drive подключён{f' ({email})' if email else ''}. "
                 f"Отчёты сезона ELDORADO будут появляться в вашем Drive.")
