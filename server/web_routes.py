"""
web_routes.py — Web Platform API (Module 2).

All /web/* endpoints. JWT auth for protected routes.
Bot calls /web/link/generate (no JWT). Frontend calls everything else.
"""

import asyncio
import os
import random
import string
import time

_REF_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
from datetime import datetime, timedelta, timezone
from typing import Optional

import urllib.parse

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.oauth2 import id_token as google_id_token
from google.auth.transport import requests as google_requests
from sqlalchemy import select, update, func, and_
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models import (AncientEditor, AncientInviteCode, BlackSeaSale, ChestCollector, ChestManager, ChestSharedPreset, CrashReport,
                    Feedback, Hunt, HwidHistory, LinkCode, Order, Transaction, User)
from tg_channel import send_security_alert
from schemas import ChestLinksPayload, GameNickPayload
from schemas import (
    BasicResponse,
    CrashReportRequest,
    FeedbackRequest,
    GlobalStatsResponse,
    GoogleAuthRequest,
    HuntsResponse,
    HuntEntry,
    HwidResetResponse,
    LinkGenerateRequest,
    LinkGenerateResponse,
    LinkVerifyRequest,
    ReferralTreeResponse,
    TransactionEntry,
    TransactionsResponse,
    TreeNodeL1,
    TreeNodeL2,
    TreeNodeL3,
    WebAuthResponse,
    WebMeResponse,
)

router = APIRouter(prefix="/web", tags=["web"])

JWT_SECRET    = os.environ.get("JWT_SECRET_KEY", "")
if not JWT_SECRET:
    raise ValueError("JWT_SECRET_KEY is not set in environment variables — server refuses to start without it")
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_DAYS = 30
GOOGLE_CLIENT_ID     = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI  = os.environ.get("GOOGLE_REDIRECT_URI", "https://api.total-hunter.com/web/auth/google/callback")
FRONTEND_URL         = os.environ.get("FRONTEND_URL", "https://total-hunter.com")

# state → ref_code; consumed on use; safe for single-process deployment
_oauth_states: dict[str, str] = {}

_bearer = HTTPBearer()


# ─────────────────────────────────────────────────────────────────────────────
# JWT helpers
# ─────────────────────────────────────────────────────────────────────────────

def create_jwt(user_id: int, email: str) -> str:
    payload = {
        "sub": str(user_id),
        "email": email,
        "exp": datetime.now(timezone.utc) + timedelta(days=JWT_EXPIRE_DAYS),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_jwt(token: str) -> dict:
    return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])


async def get_web_user(
    credentials: HTTPAuthorizationCredentials = Depends(_bearer),
    db: AsyncSession = Depends(get_db),
) -> User:
    try:
        payload = decode_jwt(credentials.credentials)
        user_id = int(payload["sub"])
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user or user.is_banned:
        raise HTTPException(status_code=401, detail="User not found or banned")
    return user


def _generate_link_code() -> str:
    # secrets, а не random: код — единственный секрет привязки устройства (аудит 2026-10-23)
    return "".join(_secrets.choice(string.digits) for _ in range(6))


# Лимит неверных кодов на /link/verify — по аккаунту сайта. По IP нельзя: запросы сайта идут через прокси Vercel, у всех
# пользователей общие адреса. Срок жизни кода (10 лет) по решению владельца не меняется, поэтому защита — лимит попыток
# и одноразовость: после успешной привязки код удаляется.
LINK_FAIL_LIMIT  = 10
LINK_FAIL_WINDOW = 3600  # секунд
_link_fails: dict[int, list[float]] = {}
_alert_tasks: set = set()


def _link_recent_fails(user_id: int, now: float) -> list[float]:
    stamps = [t for t in _link_fails.get(user_id, []) if now - t < LINK_FAIL_WINDOW]
    _link_fails[user_id] = stamps
    return stamps


def _link_error(status: int, code: str, message: str) -> HTTPException:
    # code — для перевода сообщения на сайте (DevicesPage), message — запасной английский текст
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _verify_google_token(token: str) -> dict:
    """Verify Google ID token. Returns claims dict with 'email', 'name', 'sub'."""
    return google_id_token.verify_oauth2_token(
        token, google_requests.Request(), GOOGLE_CLIENT_ID
    )


import secrets as _secrets


# ─────────────────────────────────────────────────────────────────────────────
# POST /web/auth/google
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/auth/google", response_model=WebAuthResponse)
async def auth_google(req: GoogleAuthRequest, db: AsyncSession = Depends(get_db)):
    try:
        claims = _verify_google_token(req.id_token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid Google token")

    email    = claims["email"]
    username = claims.get("name")

    async with db.begin():
        result = await db.execute(select(User).where(User.email == email))
        user = result.scalar_one_or_none()
        if user is None:
            new_ref_code = "".join(_secrets.choice(_REF_ALPHABET) for _ in range(8))
            invited_by_id = None
            if req.ref_code:
                ref_row = await db.execute(
                    select(User).where(User.ref_code == req.ref_code)
                )
                referrer = ref_row.scalar_one_or_none()
                if referrer:
                    invited_by_id = referrer.id
            user = User(
                email=email,
                username=username,
                ref_code=new_ref_code,
                invited_by_id=invited_by_id,
            )
            db.add(user)
            await db.flush()

            # Бонусы НЕ начисляем здесь — только после подтверждения HWID в /link/verify
            # invited_by_id сохранён, ref_bonus_claimed=False (default)

        elif username and user.username != username:
            user.username = username

    return WebAuthResponse(
        jwt=create_jwt(user.id, email),
        email=email,
        username=user.username,
    )


# ─────────────────────────────────────────────────────────────────────────────
# GET /web/auth/google/start  — мобильный OAuth redirect flow
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/auth/google/start")
async def auth_google_start(ref_code: str = ""):
    state = _secrets.token_urlsafe(16)
    _oauth_states[state] = ref_code
    params = urllib.parse.urlencode({
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "online",
    })
    return RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")


# ─────────────────────────────────────────────────────────────────────────────
# GET /web/auth/google/callback  — Google возвращает code сюда
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/auth/google/callback")
async def auth_google_callback(
    code: str = None,
    state: str = None,
    error: str = None,
    db: AsyncSession = Depends(get_db),
):
    if error or not code or not state:
        return RedirectResponse(f"{FRONTEND_URL}/login?error=cancelled")

    ref_code = _oauth_states.pop(state, None)
    if ref_code is None:
        return RedirectResponse(f"{FRONTEND_URL}/login?error=invalid_state")

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": GOOGLE_REDIRECT_URI,
                "grant_type": "authorization_code",
            },
        )

    if resp.status_code != 200:
        return RedirectResponse(f"{FRONTEND_URL}/login?error=token_exchange")

    id_token_str = resp.json().get("id_token", "")
    try:
        claims = _verify_google_token(id_token_str)
    except Exception:
        return RedirectResponse(f"{FRONTEND_URL}/login?error=invalid_token")

    email    = claims["email"]
    username = claims.get("name")

    async with db.begin():
        result = await db.execute(select(User).where(User.email == email))
        user = result.scalar_one_or_none()
        if user is None:
            new_ref = "".join(_secrets.choice(_REF_ALPHABET) for _ in range(8))
            invited_by_id = None
            if ref_code:
                ref_row = await db.execute(select(User).where(User.ref_code == ref_code))
                referrer = ref_row.scalar_one_or_none()
                if referrer:
                    invited_by_id = referrer.id
            user = User(
                email=email,
                username=username,
                ref_code=new_ref,
                invited_by_id=invited_by_id,
            )
            db.add(user)
            await db.flush()
        elif username and user.username != username:
            user.username = username

    return RedirectResponse(f"{FRONTEND_URL}/login?token={create_jwt(user.id, email)}")


# ─────────────────────────────────────────────────────────────────────────────
# GET /web/me
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/me", response_model=WebMeResponse)
async def web_me(user: User = Depends(get_web_user), db: AsyncSession = Depends(get_db)):
    l1_ids = (await db.execute(
        select(User.id).where(User.invited_by_id == user.id)
    )).scalars().all()
    l1 = len(l1_ids)
    l2_ids = (await db.execute(
        select(User.id).where(User.invited_by_id.in_(l1_ids))
    )).scalars().all() if l1_ids else []
    l2 = len(l2_ids)
    l3 = (await db.execute(
        select(func.count(User.id)).where(User.invited_by_id.in_(l2_ids))
    )).scalar() or 0 if l2_ids else 0

    return WebMeResponse(
        id=user.id,
        email=user.email or "",
        username=user.username,
        credits=user.credits,
        ref_credits=user.ref_credits,
        ref_code=user.ref_code,
        hwid=user.hwid,
        hwid_reset_at=user.hwid_reset_at.isoformat() if user.hwid_reset_at else None,
        trial_used=user.trial_used,
        created_at=user.created_at.isoformat() if user.created_at else "",
        referrals={"l1": l1, "l2": l2, "l3": l3},
        invited_by_id=user.invited_by_id,
        game_nick=user.game_nick,
    )


# ─────────────────────────────────────────────────────────────────────────────
# GET /web/stats/global  (no auth required)
# ─────────────────────────────────────────────────────────────────────────────

_STATS_BASE_EXCHANGES = 300    # накопительная основа за историю проекта
_STATS_BASE_CRYPTS    = 5_000  # накопительная основа за историю проекта

@router.get("/stats/global", response_model=GlobalStatsResponse)
async def global_stats(db: AsyncSession = Depends(get_db)):
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    rows = await db.execute(
        select(Hunt.hunt_type, func.count().label("cnt"))
        .where(Hunt.created_at >= today_start)
        .group_by(Hunt.hunt_type)
    )
    counts = {row.hunt_type: row.cnt for row in rows}

    active_row = await db.execute(
        select(func.count(func.distinct(Hunt.user_id)))
        .where(Hunt.created_at >= today_start)
    )
    active_hunters = active_row.scalar() or 0

    total_rows = await db.execute(
        select(Hunt.hunt_type, func.count().label("cnt"))
        .group_by(Hunt.hunt_type)
    )
    totals = {row.hunt_type: row.cnt for row in total_rows}

    return GlobalStatsResponse(
        exchanges_today=counts.get("exchange", 0),
        crypts_today=counts.get("crypt", 0),
        active_hunters=active_hunters,
        total_exchanges=_STATS_BASE_EXCHANGES + totals.get("exchange", 0),
        total_crypts=_STATS_BASE_CRYPTS    + totals.get("crypt", 0),
    )


# ─────────────────────────────────────────────────────────────────────────────
# POST /web/feedback
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/feedback", response_model=BasicResponse)
async def send_feedback(
    req: FeedbackRequest,
    db: AsyncSession = Depends(get_db),
    web_user: User = Depends(get_web_user),
):
    async with db.begin_nested():
        db.add(Feedback(user_id=web_user.id, text=req.text.strip()))
    await db.commit()
    return BasicResponse(success=True, message="Thank you for your feedback!")


@router.get("/feedback/unread")
async def feedback_unread_for_user(db: AsyncSession = Depends(get_db),
                                   web_user: User = Depends(get_web_user)):
    """Сколько ответов администратора игрок ещё не открыл (бейдж у пункта «Идеи»)."""
    cnt = (await db.execute(
        select(func.count()).select_from(Feedback).where(
            Feedback.user_id == web_user.id, Feedback.sender == "admin", Feedback.read_at.is_(None))
    )).scalar() or 0
    return {"count": cnt}


@router.get("/feedback/thread")
async def feedback_thread_for_user(db: AsyncSession = Depends(get_db),
                                   web_user: User = Depends(get_web_user)):
    """«Входящие»: вся переписка игрока с администратором. Открытие помечает ответы прочитанными;
    is_new в этом ответе показывает, что было не прочитано ДО открытия."""
    rows = (await db.execute(
        select(Feedback).where(Feedback.user_id == web_user.id).order_by(Feedback.created_at, Feedback.id)
    )).scalars().all()
    messages = [{
        "id": m.id, "sender": m.sender, "text": m.text,
        "created_at": m.created_at.isoformat() if m.created_at else None,
        "is_new": m.sender == "admin" and m.read_at is None,
    } for m in rows]
    now = datetime.now(timezone.utc)
    changed = False
    for m in rows:
        if m.sender == "admin" and m.read_at is None:
            m.read_at = now
            changed = True
    if changed:
        await db.commit()
    return {"messages": messages}


# ─────────────────────────────────────────────────────────────────────────────
# PUT /web/game-nick — игровой ник аккаунта (Профиль кабинета)
# ─────────────────────────────────────────────────────────────────────────────

@router.put("/game-nick")
async def put_game_nick(req: GameNickPayload, db: AsyncSession = Depends(get_db),
                        web_user: User = Depends(get_web_user)):
    # Пустая строка — убрать ник. Длину проверяем уже после strip, как видят другие.
    nick = (req.game_nick or "").strip()
    web_user.game_nick = nick or None
    await db.commit()
    return {"game_nick": web_user.game_nick}


# ─────────────────────────────────────────────────────────────────────────────
# GET/PUT /web/chest-links — сохранённые таблицы сундуков кланов (Профиль кабинета)
# ─────────────────────────────────────────────────────────────────────────────

async def _chest_links_with_urls(db: AsyncSession, links: list) -> list:
    # Ссылка — готовая читаемая с сервера (/c/229/feniks), сайт её не собирает сам.
    from chests import find_collector_by_kingdom_name
    from chest_slug import public_url
    out = []
    for l in links:
        c = await find_collector_by_kingdom_name(db, l["kingdom"], l["clan"])
        out.append({**l, "url": public_url(c.kingdom, c.clan, c.custom_slug, c.slug, c.address_number) if c else None})
    return out


@router.get("/chest-links")
async def get_chest_links(db: AsyncSession = Depends(get_db),
                          web_user: User = Depends(get_web_user)):
    return {"links": await _chest_links_with_urls(db, web_user.saved_chest_links or [])}


@router.put("/chest-links")
async def put_chest_links(
    req: ChestLinksPayload,
    db: AsyncSession = Depends(get_db),
    web_user: User = Depends(get_web_user),
):
    # Полная замена списка; повтор того же клана (без учёта регистра/пробелов) отбрасывается.
    seen, links = set(), []
    for item in req.links:
        kingdom, clan = item.kingdom.strip(), item.clan.strip()
        key = (kingdom, clan.lower())
        if not clan or key in seen:
            continue
        seen.add(key)
        links.append({"kingdom": kingdom, "clan": clan})
    web_user.saved_chest_links = links
    await db.commit()
    return {"links": await _chest_links_with_urls(db, links)}


# ─────────────────────────────────────────────────────────────────────────────
# POST /web/link/generate + /web/link/verify
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/link/generate", response_model=LinkGenerateResponse)
async def link_generate(req: LinkGenerateRequest, db: AsyncSession = Depends(get_db)):
    code = _generate_link_code()
    # Раньше код жил 10 минут — юзеры не успевали зайти на сайт и залогиниться
    # через Google, код истекал, повторный клик в боте был заблокирован
    # (см. handle_login) → люди застревали без возможности привязать аккаунт.
    # Код теперь живёт, пока не будет использован или не сгенерирован новый
    # для того же HWID (generate уже удаляет старые коды этого HWID выше).
    expires_at = datetime.now(timezone.utc) + timedelta(days=3650)

    async with db.begin():
        existing = await db.execute(select(LinkCode).where(LinkCode.hwid == req.hwid))
        for row in existing.scalars().all():
            await db.delete(row)
        await db.flush()
        # код уникален (unique=True): при совпадении с чужим живым кодом берём другой, а не отвечаем 500
        for _ in range(20):
            taken = (await db.execute(select(LinkCode.id).where(LinkCode.code == code))).first()
            if taken is None:
                break
            code = _generate_link_code()
        db.add(LinkCode(hwid=req.hwid, code=code, expires_at=expires_at))

    return LinkGenerateResponse(code=code, expires_in_seconds=int(timedelta(days=3650).total_seconds()))


TRIAL_CREDITS    = 300  # как кнопка «Получить 300 попыток» в боте (владелец 2026-09-26)
REFERRAL_REWARD  = 50

# Все колонки с внешним ключом на users.id, которые слияние бот-аккаунта обязано переносить (hunts/transactions
# переносятся в link_verify, остальные — в _absorb_bot_rows). Сторож tests/test_link_verify_merge.py падает, если
# в моделях появилась новая ссылка на users, которой здесь нет.
MERGE_USER_FKS = {
    "hunts.user_id", "transactions.user_id", "hwid_history.user_id", "feedback.user_id", "orders.user_id",
    "blacksea_sales.user_id", "chest_collectors.user_id", "chest_managers.user_id", "ancient_editors.user_id",
    "ancient_invite_codes.used_by_user_id", "users.invited_by_id", "chest_shared_presets.user_id",
}


async def _absorb_bot_rows(db: AsyncSession, bot_user: User, web_user: User) -> None:
    """Переносит на аккаунт сайта ВСЕ строки, ссылающиеся на бот-аккаунт, прежде чем его удалить: иначе внешний
    ключ рвёт DELETE и привязка отвечает 500 (живой случай 2026-10-23: у бот-аккаунта был ростер сундуков).
    Ростер сундуков — единица с уникальностью по клану: отказываем (409) только если у обоих аккаунтов есть ростер
    ОДНОГО клана; ростеры разных кланов спокойно переезжают на аккаунт сайта."""
    b, w = bot_user.id, web_user.id
    if web_user.invited_by_id in (b, w):
        # после слияния приглашение от самого себя бессмысленно (и ссылалось бы на удаляемую строку)
        web_user.invited_by_id = None
    pairs = {}
    for uid in (b, w):
        rows = (await db.execute(
            select(ChestCollector.kingdom, ChestCollector.clan).where(ChestCollector.user_id == uid))).all()
        pairs[uid] = {((k or "").lower(), (c or "").lower()) for k, c in rows}
    if pairs[b] & pairs[w]:
        # один и тот же клан у обоих аккаунтов: какой ростер оставить, решает человек. Разные кланы переносятся.
        raise _link_error(409, "roster_conflict", "Both accounts have a roster of the same clan — contact support")

    for model in (HwidHistory, Feedback, Order, BlackSeaSale, ChestCollector, ChestSharedPreset):
        await db.execute(update(model).where(model.user_id == b).values(user_id=w))
    await db.execute(update(User).where(User.invited_by_id == b).values(invited_by_id=w))
    await db.execute(update(AncientInviteCode).where(AncientInviteCode.used_by_user_id == b)
                     .values(used_by_user_id=w))
    # доступ руководителя/редактора уникален по (ростер, пользователь): повтор у аккаунта сайта не переносим
    for model in (ChestManager, AncientEditor):
        have = select(model.collector_id).where(model.user_id == w)
        await db.execute(model.__table__.delete().where(model.user_id == b, model.collector_id.in_(have)))
        await db.execute(update(model).where(model.user_id == b).values(user_id=w))


@router.post("/link/verify", response_model=BasicResponse)
async def link_verify(
    req: LinkVerifyRequest,
    db: AsyncSession = Depends(get_db),
    web_user: User = Depends(get_web_user),
):
    now = datetime.now(timezone.utc)
    now_ts = time.time()
    fails = _link_recent_fails(web_user.id, now_ts)
    if len(fails) >= LINK_FAIL_LIMIT:
        raise _link_error(429, "too_many_attempts", "Too many wrong codes. Try again in an hour.")

    result = await db.execute(
        select(LinkCode).where(
            LinkCode.code == req.code,
            LinkCode.expires_at > now,
        )
    )
    link = result.scalar_one_or_none()
    if not link:
        fails.append(now_ts)
        if len(fails) == LINK_FAIL_LIMIT:
            # фоновые задачи FastAPI при ответе-ошибке не выполняются, поэтому — отдельная задача (ссылку держим)
            _alert_tasks.add(t := asyncio.create_task(send_security_alert(
                title="Подбор кода привязки?",
                detail=f"Аккаунт сайта #{web_user.id}: {LINK_FAIL_LIMIT} неверных кодов за час — дальше блок на час.")))
            t.add_done_callback(_alert_tasks.discard)
        raise _link_error(404, "code_not_found", "Code not found or expired")

    hwid = link.hwid
    if web_user.hwid and web_user.hwid != hwid:
        # к аккаунту уже привязано другое устройство: сначала «Отвязать» (раз в 7 дней), затем новый код. Код не тратится.
        raise _link_error(409, "device_already_linked",
                          "Another device is already linked. Unlink it first (once per 7 days), then enter the new code.")

    # Check if this HWID has ever been used for bonuses
    history_result = await db.execute(
        select(HwidHistory).where(HwidHistory.hwid == hwid).limit(1)
    )
    hwid_is_new = history_result.scalar_one_or_none() is None

    bot_result = await db.execute(select(User).where(User.hwid == hwid))
    bot_user = bot_result.scalar_one_or_none()
    if bot_user and bot_user.id != web_user.id and bot_user.email:
        # это устройство уже привязано к ДРУГОМУ аккаунту сайта (с email): автоматически сливать два аккаунта сайта нельзя
        raise _link_error(409, "device_linked_to_other_account",
                          "This device is linked to another site account. Sign in with that account or contact support.")

    async with db.begin_nested():
        await db.delete(link)

        # Capture before merge: if web_user already had inviter (set via web signup bonus)
        # → referrer was already paid +100, skip the +50 HWID reward to avoid double-pay
        had_inviter_before_merge = web_user.invited_by_id is not None

        skip_ref_welcome = False
        if bot_user and bot_user.id != web_user.id:
            web_user.credits     += bot_user.credits
            web_user.ref_credits += bot_user.ref_credits
            if bot_user.trial_used:
                web_user.trial_used = True
            # Transfer referral chain — referrer already paid via /activate_referral
            if bot_user.invited_by_id and not web_user.invited_by_id:
                web_user.invited_by_id = bot_user.invited_by_id
                skip_ref_welcome = True
            await db.execute(update(Hunt).where(Hunt.user_id == bot_user.id).values(user_id=web_user.id))
            await db.execute(update(Transaction).where(Transaction.user_id == bot_user.id).values(user_id=web_user.id))
            await _absorb_bot_rows(db, bot_user, web_user)
            await db.delete(bot_user)
            await db.flush()  # DELETE bot_user до UPDATE web_user.hwid — иначе unique constraint падает

        web_user.hwid = hwid
        db.add(HwidHistory(hwid=hwid, user_id=web_user.id))

        if hwid_is_new and not web_user.trial_used:
            # First time this hardware links — grant trial bonus
            web_user.credits    += TRIAL_CREDITS
            web_user.trial_used  = True
            db.add(Transaction(
                user_id=web_user.id,
                type="trial",
                amount=TRIAL_CREDITS,
                meta={"hwid": hwid, "reason": "first_hwid_link"},
            ))

            # Pay ref bonus only if HWID is new and bonus not yet claimed
            if web_user.invited_by_id and not web_user.ref_bonus_claimed and not skip_ref_welcome:
                referrer_result = await db.execute(
                    select(User).where(User.id == web_user.invited_by_id)
                )
                referrer = referrer_result.scalar_one_or_none()
                if referrer:
                    # +50 to invited — unconditional (their bonus, not inviter's)
                    web_user.ref_credits += 50
                    db.add(Transaction(
                        user_id=web_user.id, type="ref_welcome", amount=50,
                        meta={"role": "invited", "hwid": hwid},
                    ))
                    if not referrer.is_banned:
                        referrer.ref_credits += 100
                        db.add(Transaction(
                            user_id=referrer.id, type="ref_welcome", amount=100,
                            meta={"role": "inviter", "ref_from_user_id": web_user.id, "hwid": hwid},
                        ))
            web_user.ref_bonus_claimed = True
        elif not hwid_is_new:
            # Duplicate HWID — link without bonuses, log the attempt
            db.add(Transaction(
                user_id=web_user.id,
                type="hwid_duplicate_blocked",
                amount=0,
                meta={"hwid": hwid, "reason": "duplicate_hwid_bonus_blocked"},
            ))

    await db.commit()
    from vault import notify_balance_changed
    notify_balance_changed(hwid)   # привязка меняет баланс и снимает ожидание в боте — только после commit
    return BasicResponse(success=True, message="HWID linked successfully")


# ─────────────────────────────────────────────────────────────────────────────
# POST /web/hwid/reset
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/hwid/reset", response_model=HwidResetResponse)
async def hwid_reset(
    db: AsyncSession = Depends(get_db),
    web_user: User = Depends(get_web_user),
):
    if not web_user.hwid:
        raise HTTPException(status_code=400, detail="No HWID linked to this account")

    now = datetime.now(timezone.utc)
    if web_user.hwid_reset_at:
        reset_at = web_user.hwid_reset_at
        if reset_at.tzinfo is None:
            reset_at = reset_at.replace(tzinfo=timezone.utc)
        next_allowed = reset_at + timedelta(days=7)
        if now < next_allowed:
            raise HTTPException(
                status_code=429,
                detail={
                    "message": "HWID reset available once per 7 days",
                    "next_reset_available": next_allowed.isoformat(),
                },
            )

    async with db.begin_nested():
        web_user.hwid          = None
        web_user.hwid_reset_at = now

    await db.commit()
    return HwidResetResponse(success=True, message="HWID unlinked. Link new device with a code from the bot.")


# ─────────────────────────────────────────────────────────────────────────────
# GET /web/hunts
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/hunts", response_model=HuntsResponse)
async def web_hunts(
    db: AsyncSession = Depends(get_db),
    web_user: User = Depends(get_web_user),
):
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start  = now - timedelta(days=7)

    today = (await db.execute(
        select(func.count(Hunt.id)).where(Hunt.user_id == web_user.id, Hunt.created_at >= today_start)
    )).scalar()
    week = (await db.execute(
        select(func.count(Hunt.id)).where(Hunt.user_id == web_user.id, Hunt.created_at >= week_start)
    )).scalar()
    total = (await db.execute(
        select(func.count(Hunt.id)).where(Hunt.user_id == web_user.id)
    )).scalar()

    rows = (await db.execute(
        select(Hunt).where(Hunt.user_id == web_user.id).order_by(Hunt.created_at.desc()).limit(100)
    )).scalars().all()

    # «Собрано» в Профиле: склепы и биржи отдельно за сегодня / 7 дней / всё время.
    by_type = {}
    for period, since in (("today", today_start), ("week", week_start), ("total", None)):
        q = (select(Hunt.hunt_type, func.count(Hunt.id))
             .where(Hunt.user_id == web_user.id, Hunt.hunt_type.in_(("crypt", "exchange")))
             .group_by(Hunt.hunt_type))
        if since is not None:
            q = q.where(Hunt.created_at >= since)
        counts = dict((await db.execute(q)).all())
        by_type[period] = {"crypt": counts.get("crypt", 0), "exchange": counts.get("exchange", 0)}

    return HuntsResponse(
        today=today, week=week, total=total,
        items=[HuntEntry(hunt_type=h.hunt_type, created_at=h.created_at.isoformat()) for h in rows],
        by_type=by_type,
    )


# ─────────────────────────────────────────────────────────────────────────────
# GET /web/transactions
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/transactions", response_model=TransactionsResponse)
async def web_transactions(
    income: bool = False,
    db: AsyncSession = Depends(get_db),
    web_user: User = Depends(get_web_user),
):
    q = select(Transaction).where(Transaction.user_id == web_user.id)
    if income:
        # История в «Балансе»: только поступления (покупки, колесо, триал, бонусы) —
        # списания за каждую находку их бы утопили.
        q = q.where(Transaction.amount > 0)
    rows = (await db.execute(q.order_by(Transaction.created_at.desc()).limit(100))).scalars().all()
    return TransactionsResponse(
        items=[TransactionEntry(
            type=t.type, amount=t.amount, created_at=t.created_at.isoformat(),
            usd_amount=str(t.usd_amount) if t.usd_amount is not None else None,
            package=t.package,
        ) for t in rows]
    )


# ─────────────────────────────────────────────────────────────────────────────
# POST /web/referral/transfer
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/referral/transfer", response_model=BasicResponse)
async def web_referral_transfer(
    db: AsyncSession = Depends(get_db),
    web_user: User = Depends(get_web_user),
):
    if web_user.ref_credits <= 0:
        return BasicResponse(success=False, message="Referral balance is empty", credits=web_user.credits)
    amount = web_user.ref_credits
    async with db.begin_nested():
        web_user.credits    += amount
        web_user.ref_credits = 0
        db.add(Transaction(user_id=web_user.id, type="ref_transfer", amount=amount, meta={"from": "ref_credits"}))
    await db.commit()
    return BasicResponse(success=True, message=f"Transferred {amount} credits", credits=web_user.credits)


# POST /web/referral/activate
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/referral/activate", response_model=BasicResponse)
async def web_referral_activate(
    ref_code: str,
    db: AsyncSession = Depends(get_db),
    web_user: User = Depends(get_web_user),
):
    """Активация кода пригласителя из личного кабинета на сайте."""
    if web_user.invited_by_id is not None:
        return BasicResponse(success=False, message="Referral code already activated.")

    async with db.begin_nested():
        ref_result = await db.execute(select(User).where(User.ref_code == ref_code.upper()))
        inviter = ref_result.scalar_one_or_none()

        if not inviter:
            return BasicResponse(success=False, message="Code not found.")
        if inviter.id == web_user.id:
            return BasicResponse(success=False, message="Cannot use your own code.")

        # Cycle detection: walk up inviter's chain (≤3 hops) to ensure web_user is not an ancestor
        ancestor_id = inviter.invited_by_id
        for _ in range(3):
            if not ancestor_id:
                break
            if ancestor_id == web_user.id:
                return BasicResponse(success=False, message="Referral cycle detected.")
            ancestor_row = await db.execute(select(User.invited_by_id).where(User.id == ancestor_id))
            ancestor_id = ancestor_row.scalar_one_or_none()

        web_user.invited_by_id = inviter.id

        # Pay bonus immediately only if HWID already verified
        # Otherwise bonus will be paid at /link/verify when bot is linked
        paid_now = False
        if web_user.hwid and not web_user.ref_bonus_claimed:
            web_user.ref_credits += 50
            db.add(Transaction(user_id=web_user.id, type="ref_welcome", amount=50,
                               meta={"role": "invited", "via": "web_profile", "related_user_id": inviter.id}))
            if not inviter.is_banned:
                inviter.ref_credits += 100
                db.add(Transaction(user_id=inviter.id, type="ref_welcome", amount=100,
                                   meta={"role": "inviter", "related_user_id": web_user.id}))
            web_user.ref_bonus_claimed = True
            paid_now = True
            msg = "Code activated! +50 added to referral balance."
        else:
            msg = "Code saved! Bonus will be credited after your first device link."

    await db.commit()

    if paid_now:
        from vault import notify_balance_changed
        notify_balance_changed(web_user.hwid)

    return BasicResponse(success=True, message=msg)


# ─────────────────────────────────────────────────────────────────────────────
# GET /web/referral/tree
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/referral/tree", response_model=ReferralTreeResponse)
async def web_referral_tree(
    web_user: User = Depends(get_web_user),
    db: AsyncSession = Depends(get_db),
):
    def _mask(email: str) -> str:
        return email[:3] + "***"

    def _fmt(dt) -> str:
        return dt.strftime("%Y-%m-%d") if dt else ""

    # L1
    l1_rows = (await db.execute(
        select(User.id, User.email, User.credits, User.created_at)
        .where(User.invited_by_id == web_user.id)
    )).all()

    if not l1_rows:
        return ReferralTreeResponse(l1=[])

    l1_ids = [r.id for r in l1_rows]

    # L2
    l2_rows = (await db.execute(
        select(User.id, User.email, User.credits, User.created_at, User.invited_by_id)
        .where(User.invited_by_id.in_(l1_ids))
    )).all()

    l2_by_parent: dict[int, list] = {}
    for r in l2_rows:
        l2_by_parent.setdefault(r.invited_by_id, []).append(r)

    l2_ids = [r.id for r in l2_rows]

    # L3
    l3_by_parent: dict[int, list] = {}
    if l2_ids:
        l3_rows = (await db.execute(
            select(User.id, User.email, User.credits, User.created_at, User.invited_by_id)
            .where(User.invited_by_id.in_(l2_ids))
        )).all()
        for r in l3_rows:
            l3_by_parent.setdefault(r.invited_by_id, []).append(r)

    # Assemble nested structure
    result = []
    for l1 in l1_rows:
        l2_list = []
        for l2 in l2_by_parent.get(l1.id, []):
            l3_list = [
                TreeNodeL3(
                    id=l3.id,
                    email_masked=_mask(l3.email),
                    credits=l3.credits,
                    created_at=_fmt(l3.created_at),
                )
                for l3 in l3_by_parent.get(l2.id, [])
            ]
            l2_list.append(TreeNodeL2(
                id=l2.id,
                email_masked=_mask(l2.email),
                credits=l2.credits,
                created_at=_fmt(l2.created_at),
                l3=l3_list,
            ))
        result.append(TreeNodeL1(
            id=l1.id,
            email_masked=_mask(l1.email),
            credits=l1.credits,
            created_at=_fmt(l1.created_at),
            l2=l2_list,
        ))

    return ReferralTreeResponse(l1=result)


# ── POST /web/crash_report ────────────────────────────────────────────────────

@router.post("/crash_report")
async def crash_report(payload: CrashReportRequest, db: AsyncSession = Depends(get_db)):
    """Принимает отчёт о падении бота. Публичный, без JWT. Rate limit: 3/HWID/час."""
    async with db.begin():
        if payload.hwid:
            since = datetime.now(timezone.utc) - timedelta(hours=1)
            result = await db.execute(
                select(CrashReport.id).where(
                    CrashReport.hwid == payload.hwid,
                    CrashReport.created_at >= since,
                ).limit(3)
            )
            if len(result.scalars().all()) >= 3:
                raise HTTPException(status_code=429, detail="Rate limit: max 3 crash reports per hour")

        db.add(CrashReport(
            hwid=payload.hwid,
            version=payload.version,
            os_info=payload.os_info,
            traceback=(payload.traceback or "")[:8000],
        ))
    return {"ok": True}
