"""
main.py — Total Hunter SaaS API (FastAPI + async SQLAlchemy).

Запуск:
    uvicorn main:app --host 0.0.0.0 --port 8000 --reload

Эндпоинты Модуля 1 (Cloud API):
    POST /check_auth            — лицензия, баланс, broadcast, version check
    POST /use_credit            — списание кредитов за находку
    POST /claim_trial           — 300 пробных кредитов (один раз)
    POST /heartbeat             — онлайн-счётчик (каждые 2-3 мин от бота)
    POST /log_error             — телеметрия ошибок
    POST /activate_referral     — привязка реф. кода при первом запуске
    POST /transfer_referral_balance — перевод ref_credits → credits

Эндпоинты Модуля 3 (Admin Panel) — защищены Bearer токеном:
    GET  /admin/stats           — агрегированная статистика (карточки)
    GET  /admin/users           — список пользователей с поиском и пагинацией
    POST /admin/ban             — бан/разбан пользователя
    POST /admin/adjust_credits  — ручная корректировка баланса
    POST /admin/broadcast       — отправить broadcast всем ботам
    GET  /admin/logs            — последние 50 записей телеметрии
    GET  /admin/activity/{metric} — по-игрочная разбивка (crypt/exchange/chest/roulette/ancient)
    GET  /admin                 — HTML-страница Admin Panel
"""

import os
import re
import secrets
import time as _time
from datetime import datetime, timedelta, timezone
from typing import Optional

# Простой in-memory rate limit для /use_credit: max 1 запрос на HWID каждые 2 секунды.
# Защита от retry-шторма при потере пакета и от случайного двойного клика.
_credit_ratelimit: dict[str, float] = {}
_CREDIT_COOLDOWN_SEC = 2.0

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBasic, HTTPBasicCredentials, HTTPBearer
from sqlalchemy import Integer, case, func, select, update, delete as sa_delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models import AppSetting, Broadcast, CrashReport, Feedback, Hunt, HwidHistory, LinkCode, Log, Transaction, User
from web_routes import router as web_router
from payments import router as payments_router
from blacksea import router as blacksea_router
from vault import router as vault_router
from earn import router as earn_router
from roy import router as roy_router
from debug_router import router as debug_router
from chests import router as chests_router
from chest_aliases import router as chest_aliases_router
from chest_catalog import router as chest_catalog_router
from chest_dashboard import router as chest_dashboard_router
from chest_presets import router as chest_presets_router
from ancients_dashboard import router as ancients_dashboard_router
from ancients_public import router as ancients_public_router
from tournaments import router as tournaments_router
from season_report import router as season_report_router
import chest_history
import ancient_retention
from schemas import (
    BasicResponse,
    CheckAuthResponse,
    FeedbackReplyRequest,
    HwidRequest,
    LeaderboardEntry,
    LeaderboardResponse,
    LogErrorRequest,
    ReferralRequest,
    UseCreditsRequest,
)

app = FastAPI(
    title="Total Hunter API",
    description="SaaS backend для бота Total Hunter",
    version="1.0.0",
)


def _as_aware_utc(dt):
    """sqlite (тесты) теряет tzinfo при чтении TIMESTAMP — трактуем naive как UTC,
    чтобы сравнение с datetime.now(timezone.utc) не падало и не давало неверный результат."""
    if dt and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://total-hunter.com",
        "https://www.total-hunter.com",
        # "https://totalhunter.vercel.app",  — удалён, миграция завершена 2026-05-19
        "http://localhost:5173",
        "http://localhost:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.exception_handler(Exception)
async def _unhandled_error(request, exc):
    # Starlette после этого обработчика всё равно пишет traceback в журнал; здесь — только уведомление владельцу
    from error_alerts import notify_server_error
    await notify_server_error(request.method, request.url.path, exc)
    return JSONResponse({"detail": "Internal Server Error"}, status_code=500)


app.include_router(web_router)
app.include_router(payments_router)
app.include_router(blacksea_router)
app.include_router(vault_router)
app.include_router(earn_router)
app.include_router(roy_router)
app.include_router(debug_router)
app.include_router(chests_router)
app.include_router(chest_aliases_router)
app.include_router(chest_catalog_router)
app.include_router(chest_dashboard_router)
app.include_router(chest_presets_router)
app.include_router(ancients_dashboard_router)
app.include_router(ancients_public_router)
app.include_router(tournaments_router)
app.include_router(season_report_router)


@app.on_event("startup")
async def _start_background_tasks() -> None:
    chest_history.ensure_background_tasks()
    ancient_retention.ensure_background_tasks()

# Статика для админки (иконка)
from fastapi.staticfiles import StaticFiles as _SF
import os as _os
_static_dir = _os.path.join(_os.path.dirname(__file__), "admin")
app.mount("/static", _SF(directory=_static_dir, html=False), name="static")

# Стоимость действий в кредитах
CREDIT_COST = {
    "exchange": 10,
    "crypt": 1,
}


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

_REF_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # без 0,1,I,L,O — не перепутать при вводе

def _generate_ref_code() -> str:
    """Генерирует 8-символьный реф-код из читаемых символов (Crockford-подобный)."""
    return "".join(secrets.choice(_REF_ALPHABET) for _ in range(8))


async def _get_or_create_user(hwid: str, db: AsyncSession, ip: str | None = None) -> User:
    """
    Возвращает пользователя по HWID.
    Если не существует — создаёт нового (авторегистрация при первом запуске бота).
    Всегда обновляет ip_address последним известным IP.
    """
    result = await db.execute(select(User).where(User.hwid == hwid))
    user = result.scalar_one_or_none()
    if user is None:
        # Бот на новом ПК шлёт два /check_auth одновременно: оба SELECT видят
        # пустоту, второй INSERT падает на ix_users_hwid (500, 2026-12-11).
        # Savepoint откатывает только неудачную вставку, транзакция запроса живёт.
        # ПК, уже бывший привязанным к аккаунту, бонус получил — кнопку не показываем.
        was_linked = (await db.execute(
            select(HwidHistory.id).where(HwidHistory.hwid == hwid).limit(1)
        )).scalar_one_or_none() is not None
        try:
            async with db.begin_nested():
                user = User(hwid=hwid, ref_code=_generate_ref_code(), ip_address=ip,
                            trial_used=was_linked)
                db.add(user)
                await db.flush()
            return user
        except IntegrityError:
            result = await db.execute(select(User).where(User.hwid == hwid))
            user = result.scalar_one()
    if ip and user.ip_address != ip:
        user.ip_address = ip  # обновляем IP при каждом визите
    return user


async def _get_setting(key: str, db: AsyncSession) -> str | None:
    """Читает значение из app_settings по ключу."""
    result = await db.execute(select(AppSetting).where(AppSetting.key == key))
    row = result.scalar_one_or_none()
    return row.value if row else None


async def _get_active_broadcast(db: AsyncSession) -> str | None:
    """Возвращает последнее активное broadcast-сообщение."""
    result = await db.execute(
        select(Broadcast)
        .where(Broadcast.is_active == True)
        .order_by(Broadcast.created_at.desc())
        .limit(1)
    )
    row = result.scalar_one_or_none()
    return row.message if row else None


async def _apply_referral_bonuses(new_user: User, db: AsyncSession) -> None:
    """
    Начисляет Welcome Bonus при первой привязке реферального кода:
      - Новый пользователь:  +50 кредитов
      - L1 (пригласивший):   +100 кредитов
    Записывает транзакции для обеих сторон.
    """
    # Бонус новому пользователю → ref_credits (перевод вручную)
    new_user.ref_credits += 50
    db.add(Transaction(
        user_id=new_user.id,
        type="ref_welcome",
        amount=50,
        meta={"role": "invited", "related_user_id": new_user.invited_by_id},
    ))

    # Бонус пригласившему (L1) → ref_credits
    if new_user.invited_by_id:
        result = await db.execute(
            select(User).where(User.id == new_user.invited_by_id)
        )
        inviter = result.scalar_one_or_none()
        if inviter and not inviter.is_banned:
            inviter.ref_credits += 100
            db.add(Transaction(
                user_id=inviter.id,
                type="ref_welcome",
                amount=100,
                meta={"role": "inviter", "related_user_id": new_user.id, "invited_hwid": new_user.hwid},
            ))


# ─────────────────────────────────────────────────────────────────────────────
# POST /check_auth
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/check_auth", response_model=CheckAuthResponse)
async def check_auth(req: HwidRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """
    Главный эндпоинт — вызывается ботом при каждом старте.

    - Авторегистрация нового HWID
    - Возвращает баланс, broadcast, статус бана
    - Проверяет версию бота (force_update)
    """
    async with db.begin():
        client_ip = request.client.host if request.client else None
        user = await _get_or_create_user(req.hwid, db, ip=client_ip)
        if req.bot_version:
            user.bot_version = req.bot_version
        # last_seen = момент реального входа (check_auth вызывается при каждом
        # старте бота), а не только heartbeat из HuntEngine во время охоты —
        # иначе "Последний вход" в админке не совпадает с фактическим открытием бота.
        now = datetime.now(timezone.utc)
        prev_last_seen = _as_aware_utc(user.last_seen)
        if (prev_last_seen is None or prev_last_seen < now - timedelta(minutes=5)
                or user.session_started_at is None):
            user.session_started_at = now  # оффлайн→онлайн (или ещё не проставлено): новая сессия
        user.last_seen = now

        if user.is_banned:
            return CheckAuthResponse(
                authorized=False,
                credits=0,
                ref_credits=0,
                message="Доступ заблокирован.",
                banned=True,
            )

        broadcast        = await _get_active_broadcast(db)
        current_version  = await _get_setting("current_version", db)
        force_update_val = await _get_setting("force_update", db)

        # L1/L2/L3 referral counts
        l1 = (await db.execute(
            select(func.count(User.id)).where(User.invited_by_id == user.id)
        )).scalar() or 0
        l2_ids = (await db.execute(
            select(User.id).where(User.invited_by_id == user.id)
        )).scalars().all()
        l2 = (await db.execute(
            select(func.count(User.id)).where(User.invited_by_id.in_(l2_ids))
        )).scalar() or 0 if l2_ids else 0
        l3_ids = (await db.execute(
            select(User.id).where(User.invited_by_id.in_(l2_ids))
        )).scalars().all() if l2_ids else []
        l3 = (await db.execute(
            select(func.count(User.id)).where(User.invited_by_id.in_(l3_ids))
        )).scalar() or 0 if l3_ids else 0

        return CheckAuthResponse(
            authorized=True,
            credits=user.credits,
            ref_credits=user.ref_credits,
            message="OK",
            email=user.email,
            username=user.username,
            ref_id=user.ref_code,
            broadcast=broadcast,
            banned=False,
            force_update=(force_update_val == "true"),
            current_version=current_version,
            referrals={"l1": l1, "l2": l2, "l3": l3},
            is_referred=user.invited_by_id is not None,
            trial_used=user.trial_used,
        )


# ─────────────────────────────────────────────────────────────────────────────
# POST /use_credit
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/use_credit", response_model=BasicResponse)
async def use_credit(req: UseCreditsRequest, db: AsyncSession = Depends(get_db)):
    """
    Списывает кредиты за успешную находку.

    Атомарный UPDATE: credits = credits - cost WHERE credits >= cost.
    Исключает race condition без SELECT FOR UPDATE.
    """
    # Цена — только из таблицы CREDIT_COST. Раньше для неизвестного hunt_type бралась сумма из запроса, и
    # отрицательная сумма НАЧИСЛЯЛА алмазы (аудит 2026-10-23). Проверка стоит до rate limit: мусорные типы
    # не должны раздувать таблицу ограничений.
    cost = CREDIT_COST.get(req.hunt_type)
    if cost is None:
        raise HTTPException(status_code=400, detail="Unknown hunt_type")

    # Rate limit: один расход на HWID+тип раз в 2 сек — защита от retry-шторма.
    # Ключ включает hunt_type: если вдруг за 2 с найдены склеп И биржа — оба проходят.
    now = _time.monotonic()
    rl_key = f"{req.hwid}:{req.hunt_type}"
    if now - _credit_ratelimit.get(rl_key, 0.0) < _CREDIT_COOLDOWN_SEC:
        raise HTTPException(status_code=429, detail="Too many requests")
    _credit_ratelimit[rl_key] = now

    async with db.begin():
        # Одна атомарная операция — читаем и списываем одновременно
        row = (await db.execute(
            update(User)
            .where(User.hwid == req.hwid, User.credits >= cost, User.is_banned == False)
            .values(credits=User.credits - cost)
            .returning(User.id, User.credits)
        )).first()

        if not row:
            # Определяем причину отказа
            user = (await db.execute(
                select(User).where(User.hwid == req.hwid)
            )).scalar_one_or_none()
            if not user:
                raise HTTPException(status_code=404, detail="User not found")
            if user.is_banned:
                raise HTTPException(status_code=403, detail="Banned")
            raise HTTPException(
                status_code=402,
                detail={
                    "message": "Недостаточно кредитов. Пополни баланс.",
                    "credits": user.credits,
                    "required": cost,
                },
            )

        user_id, new_credits = row

        db.add(Transaction(
            user_id=user_id,
            type="credit_use",
            amount=-cost,
            meta={"hunt_type": req.hunt_type},
        ))
        db.add(Hunt(user_id=user_id, hunt_type=req.hunt_type))

    return BasicResponse(success=True, message="OK", credits=new_credits)


# ─────────────────────────────────────────────────────────────────────────────
# POST /claim_trial
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/claim_trial", response_model=BasicResponse)
async def claim_trial(req: HwidRequest, db: AsyncSession = Depends(get_db)):
    """
    Выдаёт 300 пробных кредитов — один раз на HWID.
    Повторный вызов возвращает success=False.

    Атомарный UPDATE ... WHERE trial_used = false (тот же паттерн, что в
    /use_credit) — исключает начисление 600 при двух параллельных вызовах
    (двойной клик, два открытых бота на одном HWID).
    """
    async with db.begin():
        await _get_or_create_user(req.hwid, db)  # авторегистрация, если это первый визит

        # Возврат на прежний ПК (2026-12-11): учётка ушла на другой HWID, старый ПК
        # заводит чистую запись — без этой проверки бонус выдавался бы повторно.
        was_linked = (await db.execute(
            select(HwidHistory.id).where(HwidHistory.hwid == req.hwid).limit(1)
        )).scalar_one_or_none() is not None

        row = None if was_linked else (await db.execute(
            update(User)
            .where(User.hwid == req.hwid, User.trial_used == False)
            .values(credits=User.credits + 300, trial_used=True)
            .returning(User.id, User.credits)
        )).first()

        if not row:
            user = (await db.execute(
                select(User).where(User.hwid == req.hwid)
            )).scalar_one_or_none()
            return BasicResponse(
                success=False,
                message="Пробный период уже использован.",
                credits=user.credits if user else 0,
            )

        user_id, new_credits = row
        db.add(Transaction(user_id=user_id, type="trial", amount=300))

    return BasicResponse(success=True, message="300 кредитов зачислено!", credits=new_credits)


# ─────────────────────────────────────────────────────────────────────────────
# POST /heartbeat
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/heartbeat", response_model=BasicResponse)
async def heartbeat(req: HwidRequest, db: AsyncSession = Depends(get_db)):
    """
    Онлайн-пинг от бота — каждые 2-3 минуты пока бот запущен.
    Обновляет last_seen → админка считает онлайн за последние 5 минут.
    session_started_at ставится только на переходе оффлайн→онлайн —
    админка показывает "Онлайн с HH:MM", а не время последнего пинга.
    """
    now = datetime.now(timezone.utc)
    threshold = now - timedelta(minutes=5)
    async with db.begin():
        await db.execute(
            update(User)
            .where(User.hwid == req.hwid)
            .values(
                session_started_at=case(
                    (
                        User.last_seen.is_(None) | (User.last_seen < threshold)
                        | User.session_started_at.is_(None),
                        now,
                    ),
                    else_=User.session_started_at,
                ),
                last_seen=now,
            )
        )
    return BasicResponse(success=True)


# ─────────────────────────────────────────────────────────────────────────────
# POST /log_error
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/log_error", response_model=BasicResponse)
async def log_error(req: LogErrorRequest, db: AsyncSession = Depends(get_db)):
    """Телеметрия ошибок от клиентов → таблица logs → видно в админке."""
    async with db.begin():
        db.add(Log(hwid=req.hwid, event_type="client_error", payload=req.error))
    return BasicResponse(success=True)


# ─────────────────────────────────────────────────────────────────────────────
# POST /activate_referral
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/activate_referral", response_model=BasicResponse)
async def activate_referral(req: ReferralRequest, db: AsyncSession = Depends(get_db)):
    """
    Привязывает реферальный код при первом запуске нового пользователя.

    Условия:
      - Нельзя ввести свой собственный код
      - Нельзя активировать повторно (invited_by_id уже установлен)
      - Код должен существовать в БД
    """
    async with db.begin():
        # Кто вводит код
        result = await db.execute(select(User).where(User.hwid == req.hwid))
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        if user.invited_by_id is not None:
            return BasicResponse(success=False, message="Реферальный код уже активирован.")

        # Чей код
        result = await db.execute(
            select(User).where(User.ref_code == req.ref_code)
        )
        inviter = result.scalar_one_or_none()

        if not inviter:
            return BasicResponse(success=False, message="Код не найден.")
        if inviter.hwid == req.hwid:
            return BasicResponse(success=False, message="Нельзя использовать свой код.")

        user.invited_by_id = inviter.id
        await _apply_referral_bonuses(user, db)

    return BasicResponse(
        success=True,
        message="Code activated! +50 → referral balance. Press Transfer to use.",
        credits=user.ref_credits,
    )


# ─────────────────────────────────────────────────────────────────────────────
# POST /transfer_referral_balance
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/transfer_referral_balance", response_model=BasicResponse)
async def transfer_referral_balance(req: HwidRequest, db: AsyncSession = Depends(get_db)):
    """
    Переводит реферальный баланс (ref_credits) → основной (credits).
    Кнопка «Зачислить на основной баланс» в боте.
    """
    async with db.begin():
        result = await db.execute(select(User).where(User.hwid == req.hwid))
        user = result.scalar_one_or_none()

        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        if user.ref_credits <= 0:
            return BasicResponse(
                success=False,
                message="Реферальный баланс пуст.",
                credits=user.credits,
            )

        amount          = user.ref_credits
        user.credits   += amount
        user.ref_credits = 0

        db.add(Transaction(
            user_id=user.id,
            type="ref_transfer",
            amount=amount,
            meta={"from": "ref_credits"},
        ))

    return BasicResponse(
        success=True,
        message=f"Переведено {amount} кредитов.",
        credits=user.credits,
    )


# ── GET /version/latest ───────────────────────────────────────────────────────

_DL_BASE = "https://github.com/Yevgeniy204566/totalhunter/releases/download"

@app.get("/version/latest")
async def version_latest(db: AsyncSession = Depends(get_db)):
    """Возвращает актуальную версию и ссылку для скачивания (из БД)."""
    version = await _get_setting("latest_version", db) or "1.0.6"
    dl_url  = await _get_setting("latest_download_url", db) or \
              f"{_DL_BASE}/v{version}/TotalHunter.zip"
    return {"version": version, "download_url": dl_url}


# ═════════════════════════════════════════════════════════════════════════════
# МОДУЛЬ 3: ADMIN PANEL
# ═════════════════════════════════════════════════════════════════════════════

# ── Admin Auth ────────────────────────────────────────────────────────────────

ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
if not ADMIN_TOKEN:
    raise ValueError("ADMIN_TOKEN is not set in environment variables — server refuses to start without it")
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
_bearer = HTTPBearer()
_basic = HTTPBasic()


def require_admin(credentials: HTTPAuthorizationCredentials = Depends(_bearer)):
    """FastAPI dependency — проверяет Bearer токен для всех /admin/* API роутов."""
    if credentials.credentials != ADMIN_TOKEN:
        raise HTTPException(status_code=403, detail="Invalid admin token")


def require_basic_auth(credentials: HTTPBasicCredentials = Depends(_basic)):
    """HTTP Basic Auth для GET /admin — браузер показывает системное окно логина."""
    user_ok = secrets.compare_digest(credentials.username.encode(), ADMIN_USER.encode())
    pass_ok = secrets.compare_digest(credentials.password.encode(), ADMIN_TOKEN.encode())
    if not (user_ok and pass_ok):
        raise HTTPException(
            status_code=401,
            detail="Unauthorized",
            headers={"WWW-Authenticate": 'Basic realm="Total Hunter Admin"'},
        )


# ── POST /admin/version/update ───────────────────────────────────────────────

@app.post("/admin/version/update", dependencies=[Depends(require_admin)])
async def admin_update_version(version: str, db: AsyncSession = Depends(get_db)):
    """Обновить текущую версию бота."""
    dl_url = f"{_DL_BASE}/v{version}/TotalHunter.zip"
    async with db.begin():
        for key, val in [("latest_version", version), ("latest_download_url", dl_url)]:
            existing = (await db.execute(
                select(AppSetting).where(AppSetting.key == key)
            )).scalar_one_or_none()
            if existing:
                existing.value = val
            else:
                db.add(AppSetting(key=key, value=val))
    return {"success": True, "version": version, "download_url": dl_url}


# ── GET /admin/stats ──────────────────────────────────────────────────────────

@app.get("/admin/stats", dependencies=[Depends(require_admin)])
async def admin_stats(db: AsyncSession = Depends(get_db)):
    """
    Агрегированная статистика для карточек Dashboard.
    Онлайн = last_seen в последние 5 минут.
    """
    now = datetime.now(timezone.utc)
    online_threshold = now - timedelta(minutes=5)

    total_users  = (await db.execute(select(func.count(User.id)))).scalar()
    online_users = (await db.execute(
        select(func.count(User.id)).where(User.last_seen >= online_threshold)
    )).scalar()
    banned_users = (await db.execute(
        select(func.count(User.id)).where(User.is_banned == True)
    )).scalar()

    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    hunts_today = (await db.execute(
        select(func.count(Hunt.id)).where(Hunt.created_at >= today_start)
    )).scalar()
    hunts_total = (await db.execute(select(func.count(Hunt.id)))).scalar()

    exchanges_total = (await db.execute(
        select(func.count(Hunt.id)).where(Hunt.hunt_type == "exchange")
    )).scalar()
    crypts_total = (await db.execute(
        select(func.count(Hunt.id)).where(Hunt.hunt_type == "crypt")
    )).scalar()

    return {
        "total_users":    total_users,
        "online_users":   online_users,
        "banned_users":   banned_users,
        "hunts_today":    hunts_today,
        "hunts_total":    hunts_total,
        "exchanges_total": exchanges_total,
        "crypts_total":   crypts_total,
    }


# ── GET /admin/users ──────────────────────────────────────────────────────────

ADMIN_USERS_SORT_COLUMNS = {"username", "bot_version", "credits", "last_seen", "is_favorite"}


def _admin_users_sort_key(u: User, sort: str):
    """Значение для сортировки. bot_version сравнивается по частям как числа
    (1.8.9 < 1.8.12), а не лексикографически как строка ('9' > '1' ломало порядок)."""
    if sort == "username":
        return (u.username or "").lower()
    if sort == "bot_version":
        return tuple(int(p) for p in re.findall(r"\d+", u.bot_version))
    if sort == "last_seen":
        return u.last_seen
    if sort == "is_favorite":
        # Внутри группы звёздочек/без — по последнему входу (новые выше), а не случайный порядок.
        return (bool(u.is_favorite), u.last_seen.timestamp() if u.last_seen else 0.0)
    return u.credits  # sort == "credits"


def _admin_users_has_sort_value(u: User, sort: str) -> bool:
    if sort == "username":
        return bool(u.username)
    if sort == "bot_version":
        return bool(u.bot_version)
    if sort == "last_seen":
        return u.last_seen is not None
    return True  # credits всегда числовое поле


@app.get("/admin/users", dependencies=[Depends(require_admin)])
async def admin_users(
    db: AsyncSession = Depends(get_db),
    search: Optional[str] = None,
    online_only: Optional[str] = None,
    favorites_only: Optional[str] = None,
    page: int = 1,
    per_page: int = 50,
    sort: Optional[str] = None,
    sort_dir: str = "desc",
):
    """
    Список пользователей с поиском (HWID / email / username) и пагинацией.
    Возвращает данные для таблицы: баланс, ref_credits, онлайн, IP, версия бота.
    sort — один из ADMIN_USERS_SORT_COLUMNS (кликабельные заголовки в админке),
    по умолчанию — последний вход (как и раньше). Сортировка идёт в Python
    (а не в SQL), т.к. bot_version требует натурального (числового) сравнения
    частей версии, а не строкового ORDER BY.
    """
    now = datetime.now(timezone.utc)
    online_threshold = now - timedelta(minutes=5)

    if sort is not None and sort not in ADMIN_USERS_SORT_COLUMNS:
        raise HTTPException(status_code=400, detail=f"Unknown sort column: {sort}")
    sort = sort or "last_seen"

    query = select(User).order_by(User.created_at.desc())
    if search:
        like = f"%{search}%"
        query = query.where(
            User.hwid.ilike(like) |
            User.email.ilike(like) |
            User.username.ilike(like)
        )
    if online_only == '1':
        query = query.where(User.last_seen >= online_threshold)
    if favorites_only == '1':
        query = query.where(User.is_favorite.is_(True))

    all_users = (await db.execute(query)).scalars().all()

    with_value = [u for u in all_users if _admin_users_has_sort_value(u, sort)]
    without_value = [u for u in all_users if not _admin_users_has_sort_value(u, sort)]
    with_value.sort(key=lambda u: _admin_users_sort_key(u, sort), reverse=(sort_dir != "asc"))
    users_sorted = with_value + without_value  # без значения — всегда в конце, как nulls_last

    total = len(users_sorted)
    users = users_sorted[(page - 1) * per_page: (page - 1) * per_page + per_page]

    # Referral tree counts (L1 / L2 / L3)
    rows = []
    for u in users:
        # L1 — прямые рефералы
        l1 = (await db.execute(
            select(func.count(User.id)).where(User.invited_by_id == u.id)
        )).scalar()

        # L2 — рефералы рефералов
        l2_ids = (await db.execute(
            select(User.id).where(User.invited_by_id == u.id)
        )).scalars().all()
        l2 = 0
        if l2_ids:
            l2 = (await db.execute(
                select(func.count(User.id)).where(User.invited_by_id.in_(l2_ids))
            )).scalar()

        # L3 — глубина 3
        l3_ids = (await db.execute(
            select(User.id).where(User.invited_by_id.in_(l2_ids))
        )).scalars().all() if l2_ids else []
        l3 = 0
        if l3_ids:
            l3 = (await db.execute(
                select(func.count(User.id)).where(User.invited_by_id.in_(l3_ids))
            )).scalar()

        u_last_seen = _as_aware_utc(u.last_seen)
        is_online = bool(u_last_seen and u_last_seen >= online_threshold)

        rows.append({
            "id":          u.id,
            "hwid":        u.hwid,
            "email":       u.email,
            "username":    u.username,
            "game_nick":   u.game_nick,
            "credits":     u.credits,
            "ref_credits": u.ref_credits,
            "ref_code":    u.ref_code,
            "is_banned":   u.is_banned,
            "is_favorite": bool(u.is_favorite),
            "is_online":   is_online,
            "ip_address":  u.ip_address,
            "bot_version": u.bot_version,
            "last_seen":   u.last_seen.isoformat() if u.last_seen else None,
            "session_started_at": u.session_started_at.isoformat() if u.session_started_at else None,
            "created_at":  u.created_at.isoformat() if u.created_at else None,
            "referrals":   {"l1": l1, "l2": l2, "l3": l3},
        })

    return {"total": total, "page": page, "per_page": per_page, "users": rows}


# ── POST /admin/users/{user_id}/favorite ──────────────────────────────────────

@app.post("/admin/users/{user_id}/favorite", dependencies=[Depends(require_admin)])
async def admin_user_favorite(user_id: int, favorite: bool, db: AsyncSession = Depends(get_db)):
    """Поставить/снять звёздочку «свой игрок» (только пометка для админки)."""
    async with db.begin():
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        user.is_favorite = favorite
    return {"success": True, "id": user_id, "is_favorite": favorite}


# ── POST /admin/ban ───────────────────────────────────────────────────────────

@app.post("/admin/ban", dependencies=[Depends(require_admin)])
async def admin_ban(hwid: str, banned: bool, db: AsyncSession = Depends(get_db)):
    """Бан или разбан пользователя по HWID."""
    async with db.begin():
        await db.execute(
            update(User).where(User.hwid == hwid).values(is_banned=banned)
        )
    return {"success": True, "hwid": hwid, "banned": banned}


# ── POST /admin/adjust_credits ────────────────────────────────────────────────

@app.post("/admin/adjust_credits", dependencies=[Depends(require_admin)])
async def admin_adjust_credits(
    amount: int, note: str = "",
    hwid: Optional[str] = None,
    user_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
):
    """Ручная корректировка баланса. Принимает hwid или user_id. amount может быть отрицательным."""
    async with db.begin():
        if hwid:
            result = await db.execute(select(User).where(User.hwid == hwid))
        elif user_id:
            result = await db.execute(select(User).where(User.id == user_id))
        else:
            raise HTTPException(status_code=400, detail="Provide hwid or user_id")
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        user.credits = max(0, user.credits + amount)
        db.add(Transaction(
            user_id=user.id,
            type="manual_adjust",
            amount=amount,
            meta={"admin_note": note},
        ))
    return {"success": True, "credits": user.credits}


# ── POST /admin/delete_user ───────────────────────────────────────────────────

@app.post("/admin/delete_user", dependencies=[Depends(require_admin)])
async def admin_delete_user(hwid: str, db: AsyncSession = Depends(get_db)):
    """Полное удаление пользователя по HWID — для тестирования флоу регистрации."""
    async with db.begin():
        result = await db.execute(select(User).where(User.hwid == hwid))
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        await db.execute(sa_delete(Transaction).where(Transaction.user_id == user.id))
        await db.execute(sa_delete(Hunt).where(Hunt.user_id == user.id))
        await db.execute(sa_delete(HwidHistory).where(HwidHistory.user_id == user.id))
        await db.execute(sa_delete(LinkCode).where(LinkCode.hwid == hwid))
        await db.delete(user)
    return {"success": True, "deleted_hwid": hwid}


# ── POST /admin/broadcast ─────────────────────────────────────────────────────

@app.post("/admin/broadcast", dependencies=[Depends(require_admin)])
async def admin_broadcast(message: str, db: AsyncSession = Depends(get_db)):
    """Отправить broadcast всем ботам (появится при следующем /check_auth)."""
    async with db.begin():
        # Деактивируем старые сообщения
        await db.execute(update(Broadcast).values(is_active=False))
        db.add(Broadcast(message=message, is_active=True))
    return {"success": True, "message": message}


# ── GET /admin/feedback/unread ────────────────────────────────────────────────

@app.get("/admin/feedback/unread", dependencies=[Depends(require_admin)])
async def feedback_unread(db: AsyncSession = Depends(get_db)):
    """Количество непрочитанных сообщений игроков (read_at пуст)."""
    row = await db.execute(
        select(func.count()).select_from(Feedback).where(
            Feedback.sender == "user", Feedback.read_at.is_(None))
    )
    return {"count": row.scalar() or 0}


@app.get("/admin/feedback/threads", dependencies=[Depends(require_admin)])
async def feedback_threads(db: AsyncSession = Depends(get_db)):
    """Список переписок: по игроку, последнее сообщение, число новых; свежие сверху."""
    rows = (await db.execute(
        select(Feedback, User.email, User.username, User.game_nick)
        .outerjoin(User, User.id == Feedback.user_id)
        .order_by(Feedback.created_at, Feedback.id)
    )).all()
    threads: dict = {}
    for f, email, username, nick in rows:
        t = threads.setdefault(f.user_id, {
            "user_id": f.user_id, "email": email, "username": username, "game_nick": nick,
            "unread": 0, "count": 0})
        t["count"] += 1
        t["last_text"] = f.text
        t["last_sender"] = f.sender
        t["last_at"] = f.created_at.isoformat() if f.created_at else None
        if f.sender == "user" and f.read_at is None:
            t["unread"] += 1
    return sorted(threads.values(), key=lambda t: t["last_at"] or "", reverse=True)


@app.get("/admin/feedback/thread/{user_id}", dependencies=[Depends(require_admin)])
async def feedback_thread(user_id: int, db: AsyncSession = Depends(get_db)):
    """Одна переписка: данные игрока из таблицы пользователей + история. Открытие помечает
    сообщения игрока прочитанными."""
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    msgs = (await db.execute(
        select(Feedback).where(Feedback.user_id == user_id).order_by(Feedback.created_at, Feedback.id)
    )).scalars().all()
    purchases = (await db.execute(
        select(func.count(), func.max(Transaction.created_at)).where(
            Transaction.user_id == user_id, Transaction.type == "purchase")
    )).one()
    last_pkg = (await db.execute(
        select(Transaction.package).where(Transaction.user_id == user_id, Transaction.type == "purchase")
        .order_by(Transaction.created_at.desc()).limit(1)
    )).scalar_one_or_none()
    out = {
        "user": {
            "id": user.id, "game_nick": user.game_nick, "username": user.username, "email": user.email,
            "created_at": user.created_at.isoformat() if user.created_at else None,
            "credits": user.credits, "ref_credits": user.ref_credits,
            "purchases": purchases[0] or 0,
            "last_purchase_at": purchases[1].isoformat() if purchases[1] else None,
            "last_package": last_pkg,
            "is_banned": user.is_banned, "hwid": user.hwid, "bot_version": user.bot_version,
            "last_seen": user.last_seen.isoformat() if user.last_seen else None,
        },
        "messages": [{
            "id": m.id, "sender": m.sender, "text": m.text,
            "created_at": m.created_at.isoformat() if m.created_at else None,
            "is_new": m.sender == "user" and m.read_at is None,
            "read": m.read_at is not None,
        } for m in msgs],
    }
    now = datetime.now(timezone.utc)
    changed = False
    for m in msgs:
        if m.sender == "user" and m.read_at is None:
            m.read_at = now
            changed = True
    if changed:
        await db.commit()
    return out


@app.post("/admin/feedback/reply", dependencies=[Depends(require_admin)])
async def feedback_reply(req: FeedbackReplyRequest, db: AsyncSession = Depends(get_db)):
    """Ответ администратора игроку — появится в кабинете: Идеи → Входящие."""
    text = req.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Empty reply")
    user = (await db.execute(select(User).where(User.id == req.user_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    db.add(Feedback(user_id=user.id, text=text, sender="admin"))
    await db.commit()
    return {"success": True}


# ── GET /admin/feedback/export ───────────────────────────────────────────────

@app.get("/admin/feedback/export", dependencies=[Depends(require_admin)])
async def feedback_export(db: AsyncSession = Depends(get_db)):
    """Экспорт всех отзывов в plain-text для анализа нейросетью."""
    from fastapi.responses import PlainTextResponse
    result = await db.execute(
        select(Feedback, User.email, User.username)
        .outerjoin(User, User.id == Feedback.user_id)
        .order_by(Feedback.created_at.asc())
    )
    rows = result.all()
    lines = ["=== Total Hunter — Feedback Export ===\n"]
    for f, email, username in rows:
        ts = f.created_at.strftime("%Y-%m-%d %H:%M") if f.created_at else "—"
        author = email or username or f"user#{f.user_id}"
        if f.sender == "admin":
            author = f"ОТВЕТ АДМИНА → {author}"
        lines.append(f"[{ts}] {author}\n{f.text}\n{'-'*60}")
    return PlainTextResponse("\n".join(lines), media_type="text/plain; charset=utf-8")


# ── GET /admin/leaderboard ────────────────────────────────────────────────────

@app.get("/admin/leaderboard", response_model=LeaderboardResponse,
         dependencies=[Depends(require_admin)])
async def admin_leaderboard(
    period: str = "alltime",
    db: AsyncSession = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    if period == "week":
        period_start = now - timedelta(days=7)
    elif period == "month":
        period_start = now - timedelta(days=30)
    else:
        period_start = None

    hunt_q = (
        select(
            Hunt.user_id,
            func.count(Hunt.id).label("hunts_total"),
            func.sum(
                func.cast(Hunt.hunt_type == "exchange", Integer)
            ).label("exchanges"),
            func.sum(
                func.cast(Hunt.hunt_type == "crypt", Integer)
            ).label("crypts"),
        )
        .group_by(Hunt.user_id)
        .order_by(func.count(Hunt.id).desc())
        .limit(50)
    )
    if period_start:
        hunt_q = hunt_q.where(Hunt.created_at >= period_start)

    rows = (await db.execute(hunt_q)).all()

    items = []
    for rank, row in enumerate(rows, start=1):
        user_result = await db.execute(select(User).where(User.id == row.user_id))
        user = user_result.scalar_one_or_none()
        items.append(LeaderboardEntry(
            rank=rank,
            username=user.username if user else None,
            hwid=user.hwid if user else None,
            hunts_total=row.hunts_total,
            exchanges=row.exchanges or 0,
            crypts=row.crypts or 0,
            last_seen=user.last_seen.isoformat() if user and user.last_seen else None,
        ))

    return LeaderboardResponse(items=items)


# ── GET /admin/logs ───────────────────────────────────────────────────────────

@app.get("/admin/logs", dependencies=[Depends(require_admin)])
async def admin_logs(db: AsyncSession = Depends(get_db), limit: int = 50):
    """Последние N записей телеметрии ошибок."""
    result = await db.execute(
        select(Log).order_by(Log.created_at.desc()).limit(limit)
    )
    logs = result.scalars().all()
    return [
        {
            "id":         l.id,
            "hwid":       l.hwid,
            "event_type": l.event_type,
            "payload":    l.payload,
            "created_at": l.created_at.isoformat() if l.created_at else None,
        }
        for l in logs
    ]


# ── GET /admin/chests/rosters ─────────────────────────────────────────────────

@app.get("/admin/chests/rosters", dependencies=[Depends(require_admin)])
async def admin_chests_rosters(q: str | None = None, owner_id: int | None = None,
                               sort: str = "week", order: str = "desc",
                               db: AsyncSession = Depends(get_db)):
    """Таблица ростеров сундуков: счётчики за сегодня (Киев), 7 суток и «в базе» (см. admin_chests.py)."""
    from admin_chests import rosters_report
    try:
        return await rosters_report(db, q=q, owner_id=owner_id, sort=sort, order=order)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad sort")


# ── GET /admin/activity/{metric} ──────────────────────────────────────────────

async def _activity_finance_summary(db: AsyncSession, user_ids: list) -> dict:
    """Потрачено (credit_use) / куплено (purchase) / заработано бесплатно
    (ad_reward + ref_earning) на пользователя — независимо от вкладки-метрики."""
    if not user_ids:
        return {}
    result = await db.execute(
        select(Transaction.user_id,
               func.sum(case((Transaction.type == "credit_use", -Transaction.amount), else_=0)),
               func.sum(case((Transaction.type == "purchase", Transaction.amount), else_=0)),
               func.sum(case((Transaction.type.in_(("ad_reward", "ref_earning")), Transaction.amount), else_=0)))
        .where(Transaction.user_id.in_(user_ids))
        .group_by(Transaction.user_id)
    )
    return {
        uid: {"spent_total": spent or 0, "purchased_total": purchased or 0, "earned_total": earned or 0}
        for uid, spent, purchased, earned in result.all()
    }


@app.get("/admin/activity/{metric}", dependencies=[Depends(require_admin)])
async def admin_activity(metric: str, db: AsyncSession = Depends(get_db)):
    """По-игрочная разбивка для вкладок Рулетка/Сундуки/Склепы/Биржи/Древний.
    Общие поля (баланс, последний заход, потрачено/куплено/заработано) добавляются
    ко всем вкладкам одинаково — не только к той, где действие произошло."""
    if metric in ("crypt", "exchange", "chest"):
        result = await db.execute(
            select(User.id, User.hwid, User.email, User.username, User.game_nick,
                   User.credits, User.last_seen, func.count(Hunt.id))
            .join(Hunt, Hunt.user_id == User.id)
            .where(Hunt.hunt_type == metric)
            .group_by(User.id)
            .order_by(func.count(Hunt.id).desc())
        )
        rows = [{"user_id": uid, "hwid": h, "email": e, "username": u, "game_nick": gn, "credits": cr,
                 "last_seen": ls.isoformat() if ls else None, "count": c}
                for uid, h, e, u, gn, cr, ls, c in result.all()]
    elif metric == "roulette":
        result = await db.execute(
            select(User.id, User.hwid, User.email, User.username, User.game_nick,
                   User.credits, User.last_seen,
                   func.count(Transaction.id), func.sum(Transaction.amount),
                   func.max(Transaction.created_at))
            .join(Transaction, Transaction.user_id == User.id)
            .where(Transaction.type == "ad_reward")
            .group_by(User.id)
            .order_by(func.count(Transaction.id).desc())
        )
        rows = [{"user_id": uid, "hwid": h, "email": e, "username": u, "game_nick": gn, "credits": cr,
                 "last_seen": ls.isoformat() if ls else None, "count": c, "credits_total": s or 0,
                 "last_spin_at": ts.isoformat() if ts else None}
                for uid, h, e, u, gn, cr, ls, c, s, ts in result.all()]
    elif metric == "ancient":
        result = await db.execute(
            select(User.id, User.hwid, User.email, User.username, User.game_nick,
                   User.credits, User.last_seen,
                   func.sum(case((Log.event_type == "ancient_ocr_import", 1), else_=0)),
                   func.sum(case((Log.event_type == "ancient_quota_calc", 1), else_=0)))
            .join(Log, Log.hwid == User.hwid)
            .where(Log.event_type.in_(["ancient_ocr_import", "ancient_quota_calc"]))
            .group_by(User.id)
        )
        rows = [{"user_id": uid, "hwid": h, "email": e, "username": u, "game_nick": gn, "credits": cr,
                 "last_seen": ls.isoformat() if ls else None, "ocr_imports": oi or 0, "quota_calcs": qc or 0}
                for uid, h, e, u, gn, cr, ls, oi, qc in result.all()]
    else:
        raise HTTPException(status_code=400, detail="unknown metric")

    finance = await _activity_finance_summary(db, [r["user_id"] for r in rows])
    empty_finance = {"spent_total": 0, "purchased_total": 0, "earned_total": 0}
    for r in rows:
        uid = r.pop("user_id")
        r["id"] = uid   # ID рядом с почтой и ником в таблице админки
        r.update(finance.get(uid, empty_finance))

    return {"metric": metric, "rows": rows}


# ── GET /admin/crashes ────────────────────────────────────────────────────────

@app.get("/admin/purchases", dependencies=[Depends(require_admin)])
async def admin_purchases(db: AsyncSession = Depends(get_db), limit: int = 50):
    """Последние N покупок (Transaction.type == 'purchase') с данными покупателя."""
    result = await db.execute(
        select(Transaction, User)
        .join(User, User.id == Transaction.user_id)
        .where(Transaction.type == "purchase")
        .order_by(Transaction.created_at.desc())
        .limit(limit)
    )
    return [
        {
            "id":          t.id,
            "name":        u.username or u.email or f"user#{u.id}",
            "hwid":        u.hwid,
            "package":     t.package,
            "usd_amount":  str(t.usd_amount) if t.usd_amount is not None else None,
            "credits":     t.amount,
            "created_at":  t.created_at.isoformat() if t.created_at else None,
        }
        for t, u in result.all()
    ]


@app.get("/admin/crashes", dependencies=[Depends(require_admin)])
async def admin_crashes(db: AsyncSession = Depends(get_db), limit: int = 50):
    """Последние N crash-отчётов от ботов."""
    result = await db.execute(
        select(CrashReport).order_by(CrashReport.created_at.desc()).limit(limit)
    )
    items = result.scalars().all()
    return [
        {
            "id":         c.id,
            "hwid":       c.hwid,
            "version":    c.version,
            "os_info":    c.os_info,
            "traceback":  c.traceback,
            "created_at": c.created_at.isoformat() if c.created_at else None,
        }
        for c in items
    ]


# ── GET /admin ─────────────────────────────────────────────────────────────────

@app.get("/admin", response_class=HTMLResponse, dependencies=[Depends(require_basic_auth)])
async def admin_panel():
    """Отдаёт HTML-страницу Admin Panel. Защищена HTTP Basic Auth — браузер показывает системное окно."""
    html_path = os.path.join(os.path.dirname(__file__), "admin", "index.html")
    with open(html_path, encoding="utf-8") as f:
        return f.read()
