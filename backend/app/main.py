from __future__ import annotations

import base64
import json
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import httpx
import stripe
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .encoder import STORE_PRESETS, encode_loyalty_code
from .models import Device, LoyaltyCard, PendingAction, get_db, init_db, utcnow
from .search import rank_card_matches, sort_cards_for_device
from .security import (
    InMemoryRateLimiter,
    extract_uid_from_input,
    generate_confirm_code,
    generate_opaque_id,
    generate_uid,
    hash_confirm_code,
    hash_for_log,
    is_valid_uid,
    mask_card_value,
    sanitize_color,
    sanitize_text,
    verify_confirm_code,
)

logger = logging.getLogger("watchcards")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
rate_limiter = InMemoryRateLimiter()


def _client_ip(request: Request) -> str:
    cf_ip = request.headers.get("cf-connecting-ip", "").strip()
    if cf_ip:
        return cf_ip
    real_ip = request.headers.get("x-real-ip", "").strip()
    if real_ip:
        return real_ip
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        parts = [p.strip() for p in fwd.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "unknown"


def _rate_bucket(method: str, path: str) -> tuple[str, int]:
    if path.startswith("/w/") or path == "/api/pair/claim" or path.startswith("/api/web/actions/") and path.endswith("/confirm"):
        return "auth", settings.rate_limit_auth_per_min
    if method in ("POST", "PATCH", "PUT", "DELETE"):
        return "write", settings.rate_limit_write_per_min
    return "read", settings.rate_limit_read_per_min


def _normalize_dt(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _generate_unique_uid(db: Session) -> str:
    for _ in range(40):
        candidate = generate_uid(settings.uid_length)
        exists = db.scalar(select(Device.id).where(Device.uid == candidate))
        if not exists:
            return candidate
    raise HTTPException(status_code=500, detail="Could not generate unique session UID")


def _generate_unique_card_uid(db: Session) -> str:
    for _ in range(25):
        candidate = generate_opaque_id(10)
        exists = db.scalar(select(LoyaltyCard.id).where(LoyaltyCard.card_uid == candidate))
        if not exists:
            return candidate
    raise HTTPException(status_code=500, detail="Could not generate unique card ID")


def _generate_unique_action_uid(db: Session) -> str:
    for _ in range(25):
        candidate = generate_opaque_id(12)
        exists = db.scalar(select(PendingAction.id).where(PendingAction.action_uid == candidate))
        if not exists:
            return candidate
    raise HTTPException(status_code=500, detail="Could not generate unique action ID")


def _expire_stale_actions(db: Session, device: Device) -> None:
    now = utcnow()
    changed = False
    for act in device.pending_actions:
        if act.status == "pending":
            exp = _normalize_dt(act.expires_at)
            if exp and exp < now:
                act.status = "expired"
                act.confirm_code_watch_cache = None
                act.resolved_at = now
                changed = True
    if changed:
        db.commit()


_DEFAULT_CARD_COLORS = [
    "#0058A3",  # blue
    "#10B981",  # emerald
    "#F59E0B",  # amber
    "#EF4444",  # red
    "#8B5CF6",  # violet
    "#06B6D4",  # cyan
    "#EC4899",  # pink
]


def _card_to_watch_dict(card: LoyaltyCard) -> dict:
    # Watch receives only pre-encoded bit matrix (never plaintext card number)
    return {
        "card_uid": card.card_uid,
        "store": card.store_id,
        "label": card.label,
        "format": card.resolved_format,
        "symbology": card.symbology,
        "color": card.color_hex,
        "size": card.matrix_size,
        "bits": card.encoded_bits or "",
        "sort_order": card.sort_order or 0,
        "manual_rank": card.manual_rank,
        "use_count": card.use_count or 0,
        "last_used_at": card.last_used_at.isoformat() if card.last_used_at else None,
    }


def _card_to_web_dict(card: LoyaltyCard) -> dict:
    # Strict least privilege: NEVER expose plaintext code_value, encoded_bits, matrix_size, or internal DB id
    return {
        "card_uid": card.card_uid,
        "store_id": card.store_id,
        "label": card.label,
        "masked_value": card.masked_value,
        "format": card.resolved_format,
        "symbology": card.symbology,
        "color_hex": card.color_hex,
        "sort_order": card.sort_order or 0,
        "manual_rank": card.manual_rank,
        "use_count": card.use_count or 0,
        "last_used_at": card.last_used_at.isoformat() if card.last_used_at else None,
        "created_at": card.created_at.isoformat() if card.created_at else None,
    }


def _action_to_web_dict(act: PendingAction) -> dict:
    return {
        "action_uid": act.action_uid,
        "action_type": act.action_type,
        "target_card_uid": act.target_card_uid,
        "summary": act.summary,
        "status": act.status,
        "expires_at": act.expires_at.isoformat() if act.expires_at else None,
        "created_at": act.created_at.isoformat() if act.created_at else None,
    }


def _action_to_watch_dict(act: PendingAction) -> dict:
    return {
        "action_uid": act.action_uid,
        "action_type": act.action_type,
        "summary": act.summary,
        "confirm_code": act.confirm_code_watch_cache,
        "expires_at": act.expires_at.isoformat() if act.expires_at else None,
    }


def _get_web_device(
    db: Session = Depends(get_db),
    x_web_token: Optional[str] = Header(default=None),
) -> Device:
    token = (x_web_token or "").strip()
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing web session token")
    device = db.scalar(select(Device).where(Device.web_token == token))
    if not device:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid web session token")
    return device


def _get_watch_device(
    db: Session = Depends(get_db),
    x_device_token: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
) -> Device:
    dev_token = (x_device_token or token or "").strip()
    if not dev_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing device token")
    device = db.scalar(select(Device).where(Device.device_token == dev_token))
    if not device:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unknown device token")
    return device


def _resolve_base_url(request: Request) -> str:
    base_url = settings.public_base_url.rstrip("/")
    if base_url == "http://localhost:8000" and request.headers.get("host"):
        scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
        base_url = f"{scheme}://{request.headers['host']}"
    if settings.force_https and base_url.startswith("http://"):
        base_url = "https://" + base_url.removeprefix("http://")
    return base_url


def _build_pair_response(device: Device, request: Request) -> dict:
    base_url = _resolve_base_url(request)
    pair_url = f"{base_url}/w/{device.uid}"
    qr = encode_loyalty_code(pair_url, requested_type="qr")
    return {
        "uid": device.uid,
        "pairing_code": device.uid,  # backward compatibility with older watch builds
        "device_token": device.device_token,
        "pair_url": pair_url,
        "host_display": base_url.replace("https://", "").replace("http://", ""),
        "qr_size": qr.matrix_size,
        "qr_bits": qr.bits,
    }


def _create_pending_action(
    db: Session,
    device: Device,
    action_type: str,
    summary: str,
    target_card_uid: Optional[str] = None,
    payload: Optional[dict] = None,
) -> PendingAction:
    _expire_stale_actions(db, device)
    action_uid = _generate_unique_action_uid(db)
    code = generate_confirm_code()
    now = utcnow()
    expires_at = now + timedelta(minutes=settings.action_ttl_minutes)
    act = PendingAction(
        action_uid=action_uid,
        device_id=device.id,
        action_type=action_type,
        target_card_uid=target_card_uid,
        payload_json=json.dumps(payload or {}, ensure_ascii=False),
        summary=sanitize_text(summary, 96),
        confirm_code_hash=hash_confirm_code(code, action_uid),
        confirm_code_watch_cache=code,
        status="pending",
        expires_at=expires_at,
        created_at=now,
    )
    db.add(act)
    db.commit()
    db.refresh(act)
    logger.info(
        "pending_action_created type=%s act=%s dev_h=%s",
        action_type,
        action_uid[:6],
        hash_for_log(device.uid),
    )
    return act


def _apply_action(db: Session, device: Device, act: PendingAction) -> dict:
    payload = json.loads(act.payload_json or "{}")
    result: dict = {"action_uid": act.action_uid, "action_type": act.action_type, "status": "applied"}

    if act.action_type == "delete_card":
        card = db.scalar(
            select(LoyaltyCard).where(
                LoyaltyCard.card_uid == act.target_card_uid,
                LoyaltyCard.device_id == device.id,
            )
        )
        if card:
            db.delete(card)
            device.sync_version += 1
        result["deleted"] = bool(card)

    elif act.action_type == "update_card":
        card = db.scalar(
            select(LoyaltyCard).where(
                LoyaltyCard.card_uid == act.target_card_uid,
                LoyaltyCard.device_id == device.id,
            )
        )
        if card:
            if "label" in payload and payload["label"]:
                card.label = sanitize_text(str(payload["label"]), 48)
            if "sort_order" in payload and payload["sort_order"] is not None:
                card.sort_order = int(payload["sort_order"])
            device.sync_version += 1
        result["updated"] = bool(card)

    elif act.action_type == "rotate_uid":
        old_uid = device.uid
        new_uid = _generate_unique_uid(db)
        device.uid = new_uid
        # Rotate web_token so any old browser sessions on the revoked link stop working immediately
        device.web_token = secrets.token_urlsafe(32)
        device.sync_version += 1
        result["new_uid"] = new_uid
        result["new_web_token"] = device.web_token
        logger.info("uid_rotated old_h=%s new_h=%s", hash_for_log(old_uid), hash_for_log(new_uid))

    elif act.action_type == "unpair_watch":
        new_uid = _generate_unique_uid(db)
        device.uid = new_uid
        device.web_token = secrets.token_urlsafe(32)
        device.last_claimed_at = None
        device.sync_version += 1
        result["unpaired"] = True
        result["new_uid"] = new_uid

    act.status = "applied"
    act.confirm_code_watch_cache = None
    act.confirm_code_hash = None
    act.resolved_at = utcnow()
    db.commit()
    return result


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title=settings.app_name, lifespan=lifespan)

_cors_origins = [o.strip().rstrip("/") for o in settings.cors_allow_origins.split(",") if o.strip()]
if not _cors_origins and settings.public_base_url:
    _cors_origins = [settings.public_base_url.rstrip("/")]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_and_rate_limit_middleware(request: Request, call_next):
    path = request.url.path

    # 1. Optional strict HTTPS enforcement (enabled in production)
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip().lower()
    if settings.force_https and proto != "https" and path not in ("/health", "/robots.txt"):
        if request.method in ("GET", "HEAD"):
            https_url = str(request.url.replace(scheme="https"))
            return RedirectResponse(url=https_url, status_code=301)
        return JSONResponse(status_code=403, content={"detail": "HTTPS required"})

    # 2. Rate limiting by IP (and UID when present in /w/<uid>)
    if path != "/health":
        ip = _client_ip(request)
        bucket, limit = _rate_bucket(request.method, path)
        allowed, retry_after = rate_limiter.check(f"{bucket}:ip:{ip}", limit=limit, window_seconds=60)
        if allowed and path.startswith("/w/"):
            raw_uid = path.removeprefix("/w/").split("/")[0]
            if raw_uid:
                allowed, retry_after = rate_limiter.check(
                    f"uid:{hash_for_log(raw_uid)}", limit=max(limit * 2, 30), window_seconds=60
                )
        if not allowed:
            logger.warning("rate_limit_hit bucket=%s ip_h=%s path_prefix=%s", bucket, hash_for_log(ip), path[:16])
            return JSONResponse(
                status_code=429,
                content={"detail": "Слишком много запросов. Повторите позже."},
                headers={
                    "Retry-After": str(retry_after),
                    "X-Robots-Tag": "noindex, nofollow",
                    "Referrer-Policy": "no-referrer",
                },
            )

    response: Response = await call_next(request)

    # 3. Security & anti-indexing headers on every response
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    if path.startswith("/w/") or path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, private"
    if settings.force_https or proto == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


class PairStartRequest(BaseModel):
    device_name: str = Field(default="Garmin Watch", max_length=80)


class PairClaimRequest(BaseModel):
    code: str = Field(min_length=4, max_length=128)


class CardCreateRequest(BaseModel):
    store_id: str = Field(default="custom", max_length=32)
    label: str = Field(min_length=1, max_length=48)
    code_value: str = Field(min_length=1, max_length=512)
    requested_type: str = Field(default="auto", max_length=16)
    color_hex: Optional[str] = Field(default=None, max_length=12)


class CardUpdateRequest(BaseModel):
    label: Optional[str] = Field(default=None, min_length=1, max_length=48)
    sort_order: Optional[int] = Field(default=None, ge=0, le=1000)


class CardPreviewRequest(BaseModel):
    store_id: str = "custom"
    code_value: str = Field(min_length=1, max_length=512)
    requested_type: str = "auto"


class PromoRequest(BaseModel):
    code: str = Field(min_length=1, max_length=64)


class VerifyCheckoutRequest(BaseModel):
    session_id: str = Field(min_length=4, max_length=128)


class ActionCodeConfirmRequest(BaseModel):
    confirm_code: str = Field(min_length=6, max_length=6)


class WatchActionConfirmRequest(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")


class WatchAckRequest(BaseModel):
    card_uids: list[str] = Field(default_factory=list, max_length=100)


class UsageEventItem(BaseModel):
    card_uid: str = Field(min_length=4, max_length=32)
    delta: int = Field(default=1, ge=1, le=500)
    last_used_at: Optional[datetime] = None


class WatchUsageRequest(BaseModel):
    events: list[UsageEventItem] = Field(default_factory=list, max_length=100)


class ReorderCardsRequest(BaseModel):
    card_uids: list[str] = Field(min_length=1, max_length=200)
    sort_mode: Optional[str] = Field(default="manual", pattern="^(auto|manual)$")


class SortModeRequest(BaseModel):
    sort_mode: str = Field(pattern="^(auto|manual)$")


class VoiceMatchRequest(BaseModel):
    query: Optional[str] = Field(default=None, max_length=200)
    audio_base64: Optional[str] = Field(default=None, max_length=2_000_000)
    mime_type: str = Field(default="audio/wav", max_length=64)


@app.get("/health")
def health():
    return {"status": "ok", "app": settings.app_name}


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots_txt():
    return "User-agent: *\nDisallow: /\n"


@app.get("/api/presets")
def get_presets():
    return {"presets": STORE_PRESETS}


@app.post("/api/pair/start")
def pair_start(payload: PairStartRequest, request: Request, db: Session = Depends(get_db)):
    uid = _generate_unique_uid(db)
    device_token = secrets.token_urlsafe(32)
    web_token = secrets.token_urlsafe(32)

    device = Device(
        uid=uid,
        device_token=device_token,
        web_token=web_token,
        pairing_code=None,
        pairing_expires_at=None,
        device_name=sanitize_text(payload.device_name, 80) or "Garmin Watch",
    )
    db.add(device)
    db.commit()
    db.refresh(device)
    logger.info("device_created uid_h=%s", hash_for_log(uid))
    return _build_pair_response(device, request)


@app.post("/api/pair/relink")
def pair_relink(
    request: Request,
    device: Device = Depends(_get_watch_device),
    db: Session = Depends(get_db),
):
    if not device.uid:
        device.uid = _generate_unique_uid(db)
    device.last_seen_at = utcnow()
    db.commit()
    db.refresh(device)
    return _build_pair_response(device, request)


@app.post("/api/pair/claim")
def pair_claim(payload: PairClaimRequest, db: Session = Depends(get_db)):
    uid = extract_uid_from_input(payload.code, length=settings.uid_length)
    if not uid:
        raise HTTPException(status_code=404, detail="Сессия не найдена")

    # Strictly case-sensitive lookup by persistent UID
    device = db.scalar(select(Device).where(Device.uid == uid))
    if not device:
        raise HTTPException(status_code=404, detail="Сессия не найдена")

    device.last_claimed_at = utcnow()
    device.last_seen_at = utcnow()
    db.commit()
    db.refresh(device)

    return {
        "web_token": device.web_token,
        "uid": device.uid,
        "device_name": device.device_name,
        "is_pro": device.is_pro,
        "free_limit": settings.free_card_limit,
    }


def _apply_reorder(db: Session, device: Device, card_uids: list[str], sort_mode: Optional[str] = "manual") -> list[str]:
    by_uid = {c.card_uid: c for c in device.cards}
    ordered: list[LoyaltyCard] = []
    seen: set[str] = set()
    for uid in card_uids:
        if uid in by_uid and uid not in seen:
            ordered.append(by_uid[uid])
            seen.add(uid)
    for card in sort_cards_for_device(list(device.cards), device.sort_mode or "auto"):
        if card.card_uid not in seen:
            ordered.append(card)
            seen.add(card.card_uid)

    for idx, card in enumerate(ordered):
        card.sort_order = idx
        card.manual_rank = idx
    device.sort_mode = "manual"
    device.sync_version += 1
    db.commit()
    return [c.card_uid for c in ordered]


async def _transcribe_audio_bytes(audio_bytes: bytes, mime_type: str) -> str:
    provider = (settings.stt_provider or "disabled").strip().lower()
    if provider == "disabled" or not settings.stt_api_key.strip():
        raise HTTPException(
            status_code=503,
            detail="Серверное распознавание голоса (STT) не настроено. Используйте текстовый поиск или Web Speech.",
        )

    ext = "ogg" if "ogg" in mime_type or "opus" in mime_type else "wav"
    filename = f"voice.{ext}"
    headers = {"Authorization": f"Bearer {settings.stt_api_key.strip()}"}
    files = {"file": (filename, audio_bytes, mime_type or f"audio/{ext}")}
    data = {"model": settings.stt_model or "whisper-1"}

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(settings.stt_api_url, headers=headers, files=files, data=data)
    except httpx.HTTPError as exc:
        logger.warning("stt_request_error err=%s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Ошибка соединения со службой распознавания речи") from exc

    if resp.status_code >= 400:
        logger.warning("stt_provider_status status=%s", resp.status_code)
        raise HTTPException(status_code=502, detail="Служба распознавания речи вернула ошибку")

    payload = resp.json()
    text_out = str(payload.get("text") or "").strip()
    if not text_out:
        raise HTTPException(status_code=422, detail="Не удалось распознать речь")
    return text_out


@app.get("/api/watch/cards")
def watch_get_cards(device: Device = Depends(_get_watch_device), db: Session = Depends(get_db)):
    device.last_seen_at = utcnow()
    _expire_stale_actions(db, device)
    db.commit()

    sort_mode = device.sort_mode or "auto"
    cards = [c for c in sort_cards_for_device(list(device.cards), sort_mode) if c.encoded_bits is not None]
    if not device.is_pro:
        cards = cards[: settings.free_card_limit]

    pending = [a for a in device.pending_actions if a.status == "pending"]

    return {
        "paired": device.last_claimed_at is not None or len(device.cards) > 0,
        "uid": device.uid,
        "device_name": device.device_name,
        "is_pro": device.is_pro,
        "free_limit": settings.free_card_limit,
        "sort_mode": sort_mode,
        "version": device.sync_version,
        "cards": [_card_to_watch_dict(c) for c in cards],
        "pending_actions": [_action_to_watch_dict(a) for a in pending],
    }


@app.post("/api/watch/cards/usage")
def watch_record_usage(
    payload: WatchUsageRequest,
    device: Device = Depends(_get_watch_device),
    db: Session = Depends(get_db),
):
    now = utcnow()
    by_uid = {c.card_uid: c for c in device.cards}
    updated = 0
    for ev in payload.events:
        card = by_uid.get(ev.card_uid)
        if not card:
            continue
        card.use_count = (card.use_count or 0) + ev.delta
        ev_dt = _normalize_dt(ev.last_used_at) or now
        cur_dt = _normalize_dt(card.last_used_at)
        if cur_dt is None or ev_dt > cur_dt:
            card.last_used_at = ev_dt
        updated += 1

    if updated > 0:
        device.sync_version += 1
        device.last_seen_at = now
        db.commit()

    ordered = sort_cards_for_device(list(device.cards), device.sort_mode or "auto")
    return {
        "updated": updated,
        "sort_mode": device.sort_mode or "auto",
        "version": device.sync_version,
        "card_uids": [c.card_uid for c in ordered],
    }


@app.post("/api/watch/cards/reorder")
def watch_reorder_cards(
    payload: ReorderCardsRequest,
    device: Device = Depends(_get_watch_device),
    db: Session = Depends(get_db),
):
    ordered_uids = _apply_reorder(db, device, payload.card_uids, payload.sort_mode)
    return {
        "sort_mode": device.sort_mode or "auto",
        "version": device.sync_version,
        "card_uids": ordered_uids,
    }


@app.patch("/api/watch/sort-mode")
def watch_set_sort_mode(
    payload: SortModeRequest,
    device: Device = Depends(_get_watch_device),
    db: Session = Depends(get_db),
):
    device.sort_mode = payload.sort_mode
    device.sync_version += 1
    db.commit()
    ordered = sort_cards_for_device(list(device.cards), device.sort_mode)
    return {
        "sort_mode": device.sort_mode,
        "version": device.sync_version,
        "card_uids": [c.card_uid for c in ordered],
    }


@app.post("/api/watch/voice-match")
async def watch_voice_match(
    payload: VoiceMatchRequest,
    device: Device = Depends(_get_watch_device),
):
    query = (payload.query or "").strip()
    transcript = query

    if not query and payload.audio_base64:
        try:
            audio_bytes = base64.b64decode(payload.audio_base64, validate=True)
        except Exception as exc:
            raise HTTPException(status_code=422, detail="Некорректные аудиоданные base64") from exc
        if len(audio_bytes) > settings.voice_max_audio_bytes:
            raise HTTPException(status_code=413, detail="Аудиофайл превышает допустимый размер")
        transcript = await _transcribe_audio_bytes(audio_bytes, payload.mime_type)
    elif not query:
        raise HTTPException(status_code=422, detail="Укажите текст запроса (query) или аудио")

    ranked = rank_card_matches(transcript, list(device.cards))
    matches = [
        {
            "card_uid": card.card_uid,
            "label": card.label,
            "symbology": card.symbology,
            "color": card.color_hex,
            "score": score,
            "match_type": match_type,
        }
        for card, score, match_type in ranked
    ]
    return {
        "query": transcript,
        "transcript": transcript,
        "top_match": matches[0] if matches else None,
        "matches": matches,
    }


@app.post("/api/watch/cards/ack")
def watch_ack_cards(
    payload: WatchAckRequest,
    device: Device = Depends(_get_watch_device),
    db: Session = Depends(get_db),
):
    now = utcnow()
    acked = 0
    wanted = set(payload.card_uids)
    for card in device.cards:
        if not wanted or card.card_uid in wanted:
            card.delivered_at = now
            if settings.clear_bits_after_watch_ack:
                card.encoded_bits = None
                card.matrix_size = 0
            acked += 1
    db.commit()
    return {"acked": acked, "bits_cleared": settings.clear_bits_after_watch_ack}


@app.post("/api/watch/actions/{action_uid}/confirm")
def watch_confirm_action(
    action_uid: str,
    payload: WatchActionConfirmRequest,
    device: Device = Depends(_get_watch_device),
    db: Session = Depends(get_db),
):
    _expire_stale_actions(db, device)
    act = db.scalar(
        select(PendingAction).where(
            PendingAction.action_uid == action_uid,
            PendingAction.device_id == device.id,
        )
    )
    if not act:
        raise HTTPException(status_code=404, detail="Запрос не найден")
    if act.status == "expired":
        raise HTTPException(status_code=410, detail="Срок подтверждения истёк")
    if act.status != "pending":
        raise HTTPException(status_code=409, detail="Запрос уже обработан")

    if payload.decision == "reject":
        act.status = "rejected"
        act.confirm_code_watch_cache = None
        act.confirm_code_hash = None
        act.resolved_at = utcnow()
        db.commit()
        logger.info("pending_action_rejected type=%s act=%s", act.action_type, act.action_uid[:6])
        return {"action_uid": act.action_uid, "status": "rejected"}

    result = _apply_action(db, device, act)
    result.pop("new_web_token", None)  # Watch never needs web_token
    logger.info("pending_action_applied_by_watch type=%s act=%s", act.action_type, act.action_uid[:6])
    return result


@app.get("/api/web/state")
def web_state(request: Request, device: Device = Depends(_get_web_device), db: Session = Depends(get_db)):
    _expire_stale_actions(db, device)
    base_url = _resolve_base_url(request)
    pending = [a for a in device.pending_actions if a.status == "pending"]
    sort_mode = device.sort_mode or "auto"
    sorted_cards = sort_cards_for_device(list(device.cards), sort_mode)
    return {
        "device": {
            "uid": device.uid,
            "session_url": f"{base_url}/w/{device.uid}",
            "device_name": device.device_name,
            "is_pro": device.is_pro,
            "free_limit": settings.free_card_limit,
            "card_count": len(device.cards),
            "sort_mode": sort_mode,
            "sync_version": device.sync_version,
            "last_seen_at": device.last_seen_at.isoformat() if device.last_seen_at else None,
        },
        "cards": [_card_to_web_dict(c) for c in sorted_cards],
        "pending_actions": [_action_to_web_dict(a) for a in pending],
        "presets": STORE_PRESETS,
        "voice": {
            "stt_enabled": (settings.stt_provider or "disabled").lower() != "disabled" and bool(settings.stt_api_key.strip()),
        },
        "billing": {
            "stripe_enabled": bool(settings.stripe_secret_key and settings.stripe_price_id),
            "demo_unlock_enabled": settings.allow_demo_unlock,
            "promo_enabled": bool(settings.promo_codes.strip()) or settings.allow_demo_unlock,
            "pro_price_label": settings.pro_price_label,
        },
    }


@app.post("/api/web/cards/reorder")
def web_reorder_cards(
    payload: ReorderCardsRequest,
    device: Device = Depends(_get_web_device),
    db: Session = Depends(get_db),
):
    # Direct drag-and-drop reorder from paired browser session (no 2FA confirmation required)
    ordered_uids = _apply_reorder(db, device, payload.card_uids, payload.sort_mode)
    return {
        "sort_mode": device.sort_mode or "auto",
        "version": device.sync_version,
        "card_uids": ordered_uids,
    }


@app.post("/api/web/sort-mode")
def web_set_sort_mode(
    payload: SortModeRequest,
    device: Device = Depends(_get_web_device),
    db: Session = Depends(get_db),
):
    device.sort_mode = payload.sort_mode
    device.sync_version += 1
    db.commit()
    ordered = sort_cards_for_device(list(device.cards), device.sort_mode)
    return {
        "sort_mode": device.sort_mode,
        "version": device.sync_version,
        "card_uids": [c.card_uid for c in ordered],
    }


@app.post("/api/web/cards/preview")
def preview_card(payload: CardPreviewRequest):
    """Preview QR/barcode strictly BEFORE saving; does not persist or echo plaintext value."""
    try:
        encoded = encode_loyalty_code(
            value=payload.code_value,
            requested_type=payload.requested_type,
            store_id=payload.store_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {
        "format": encoded.resolved_format,
        "symbology": encoded.symbology,
        "size": encoded.matrix_size,
        "bits": encoded.bits,
        "masked_value": mask_card_value(encoded.normalized_value),
    }


@app.post("/api/web/cards", status_code=status.HTTP_201_CREATED)
def create_card(
    payload: CardCreateRequest,
    device: Device = Depends(_get_web_device),
    db: Session = Depends(get_db),
):
    if not device.is_pro and len(device.cards) >= settings.free_card_limit:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail=f"Бесплатный лимит — {settings.free_card_limit} карты. Разблокируйте Pro для безлимита.",
        )

    store_id = payload.store_id if payload.store_id in STORE_PRESETS else "custom"
    label = sanitize_text(payload.label, 48)
    if not label:
        raise HTTPException(status_code=422, detail="Укажите корректное название карты")

    try:
        encoded = encode_loyalty_code(
            value=payload.code_value,
            requested_type=payload.requested_type,
            store_id=store_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if store_id == "custom" and not payload.color_hex:
        default_color = _DEFAULT_CARD_COLORS[len(device.cards) % len(_DEFAULT_CARD_COLORS)]
    else:
        default_color = STORE_PRESETS[store_id]["color"]
    color_hex = sanitize_color(payload.color_hex, default_color)
    next_order = max((c.sort_order for c in device.cards), default=-1) + 1
    masked = mask_card_value(encoded.normalized_value)

    card = LoyaltyCard(
        card_uid=_generate_unique_card_uid(db),
        device_id=device.id,
        store_id=store_id,
        label=label,
        masked_value=masked,
        code_value=None,  # NEVER store plaintext card number in DB
        requested_type=payload.requested_type.lower(),
        resolved_format=encoded.resolved_format,
        symbology=encoded.symbology,
        color_hex=color_hex,
        sort_order=next_order,
        matrix_size=encoded.matrix_size,
        encoded_bits=encoded.bits,
    )
    device.sync_version += 1
    db.add(card)
    db.commit()
    db.refresh(card)

    # Strict one-time policy: after save, browser receives ONLY label + masked_value (no bits, no raw code)
    return {"card": _card_to_web_dict(card), "sync_version": device.sync_version}


@app.patch("/api/web/cards/{card_uid}", status_code=status.HTTP_202_ACCEPTED)
def request_update_card(
    card_uid: str,
    payload: CardUpdateRequest,
    device: Device = Depends(_get_web_device),
    db: Session = Depends(get_db),
):
    card = db.scalar(
        select(LoyaltyCard).where(LoyaltyCard.card_uid == card_uid, LoyaltyCard.device_id == device.id)
    )
    if not card:
        raise HTTPException(status_code=404, detail="Карта не найдена")

    changes: dict = {}
    if payload.label is not None:
        new_label = sanitize_text(payload.label, 48)
        if not new_label:
            raise HTTPException(status_code=422, detail="Некорректное название")
        changes["label"] = new_label
    if payload.sort_order is not None:
        changes["sort_order"] = payload.sort_order
    if not changes:
        raise HTTPException(status_code=422, detail="Нет изменений для сохранения")

    summary = f"Edit: {card.label} -> {changes.get('label', card.label)}"
    act = _create_pending_action(
        db=db,
        device=device,
        action_type="update_card",
        target_card_uid=card.card_uid,
        payload=changes,
        summary=summary,
    )
    return {
        "action": _action_to_web_dict(act),
        "message": "Ожидает подтверждения на часах или по одноразовому коду.",
    }


@app.delete("/api/web/cards/{card_uid}", status_code=status.HTTP_202_ACCEPTED)
def request_delete_card(
    card_uid: str,
    device: Device = Depends(_get_web_device),
    db: Session = Depends(get_db),
):
    card = db.scalar(
        select(LoyaltyCard).where(LoyaltyCard.card_uid == card_uid, LoyaltyCard.device_id == device.id)
    )
    if not card:
        raise HTTPException(status_code=404, detail="Карта не найдена")

    act = _create_pending_action(
        db=db,
        device=device,
        action_type="delete_card",
        target_card_uid=card.card_uid,
        payload={},
        summary=f"Delete: {card.label}",
    )
    return {
        "action": _action_to_web_dict(act),
        "message": "Удаление ожидает подтверждения владельцем (на часах или кодом).",
    }


@app.post("/api/web/actions/rotate-uid", status_code=status.HTTP_202_ACCEPTED)
def request_rotate_uid(
    device: Device = Depends(_get_web_device),
    db: Session = Depends(get_db),
):
    act = _create_pending_action(
        db=db,
        device=device,
        action_type="rotate_uid",
        payload={},
        summary="Reset link / new UID",
    )
    return {
        "action": _action_to_web_dict(act),
        "message": "Перевыпуск UID ожидает подтверждения на часах или одноразовым кодом.",
    }


@app.post("/api/web/actions/{action_uid}/confirm")
def confirm_action_with_code(
    action_uid: str,
    payload: ActionCodeConfirmRequest,
    device: Device = Depends(_get_web_device),
    db: Session = Depends(get_db),
):
    _expire_stale_actions(db, device)
    act = db.scalar(
        select(PendingAction).where(
            PendingAction.action_uid == action_uid,
            PendingAction.device_id == device.id,
        )
    )
    if not act:
        raise HTTPException(status_code=404, detail="Запрос не найден")
    if act.status == "expired":
        raise HTTPException(status_code=410, detail="Срок подтверждения истёк")
    if act.status != "pending":
        raise HTTPException(status_code=409, detail="Запрос уже обработан")

    if act.attempts >= settings.action_max_attempts:
        act.status = "rejected"
        act.confirm_code_watch_cache = None
        act.confirm_code_hash = None
        act.resolved_at = utcnow()
        db.commit()
        raise HTTPException(status_code=429, detail="Превышено число попыток. Создайте новый запрос.")

    if not verify_confirm_code(payload.confirm_code, act.action_uid, act.confirm_code_hash):
        act.attempts += 1
        db.commit()
        raise HTTPException(status_code=403, detail="Неверный код подтверждения")

    result = _apply_action(db, device, act)
    logger.info("pending_action_applied_by_code type=%s act=%s", act.action_type, act.action_uid[:6])
    return result


@app.delete("/api/web/actions/{action_uid}")
def cancel_pending_action(
    action_uid: str,
    device: Device = Depends(_get_web_device),
    db: Session = Depends(get_db),
):
    act = db.scalar(
        select(PendingAction).where(
            PendingAction.action_uid == action_uid,
            PendingAction.device_id == device.id,
        )
    )
    if not act:
        raise HTTPException(status_code=404, detail="Запрос не найден")
    if act.status == "pending":
        act.status = "rejected"
        act.confirm_code_watch_cache = None
        act.confirm_code_hash = None
        act.resolved_at = utcnow()
        db.commit()
    return {"cancelled": True}


@app.post("/api/billing/checkout")
def create_checkout(request: Request, device: Device = Depends(_get_web_device)):
    if device.is_pro:
        return {"already_pro": True}

    if not settings.stripe_secret_key or not settings.stripe_price_id:
        raise HTTPException(
            status_code=503,
            detail="Stripe не настроен на сервере (задайте STRIPE_SECRET_KEY и STRIPE_PRICE_ID).",
        )

    stripe.api_key = settings.stripe_secret_key
    base_url = _resolve_base_url(request)

    session = stripe.checkout.Session.create(
        mode="payment",
        line_items=[{"price": settings.stripe_price_id, "quantity": 1}],
        client_reference_id=str(device.id),
        metadata={"device_id": str(device.id)},
        success_url=f"{base_url}/w/{device.uid}?paid=1&session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{base_url}/w/{device.uid}?canceled=1",
    )
    return {"checkout_url": session.url, "session_id": session.id}


@app.post("/api/billing/verify")
def verify_checkout(
    payload: VerifyCheckoutRequest,
    device: Device = Depends(_get_web_device),
    db: Session = Depends(get_db),
):
    if device.is_pro:
        return {"is_pro": True, "pro_source": device.pro_source}
    if not settings.stripe_secret_key:
        raise HTTPException(status_code=503, detail="Stripe не настроен на сервере")

    stripe.api_key = settings.stripe_secret_key
    try:
        session_obj = stripe.checkout.Session.retrieve(payload.session_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Ошибка проверки платежа: {exc}") from exc

    ref_id = session_obj.get("client_reference_id") or (session_obj.get("metadata") or {}).get("device_id")
    if str(ref_id) != str(device.id):
        raise HTTPException(status_code=403, detail="Платёж относится к другому устройству")

    if session_obj.get("payment_status") == "paid":
        device.is_pro = True
        device.pro_source = "stripe"
        device.stripe_session_id = session_obj.get("id")
        device.sync_version += 1
        db.commit()
        return {"is_pro": True, "pro_source": device.pro_source}

    return {"is_pro": False, "payment_status": session_obj.get("payment_status")}


@app.post("/api/billing/promo")
def apply_promo(
    payload: PromoRequest,
    device: Device = Depends(_get_web_device),
    db: Session = Depends(get_db),
):
    code = payload.code.strip().upper()
    valid_codes = {c.strip().upper() for c in settings.promo_codes.split(",") if c.strip()}
    if settings.allow_demo_unlock:
        valid_codes.add("DEMO")

    if code not in valid_codes:
        raise HTTPException(status_code=400, detail="Неверный промокод")

    device.is_pro = True
    device.pro_source = f"promo:{code}"
    device.sync_version += 1
    db.commit()
    return {"is_pro": True, "pro_source": device.pro_source}


@app.post("/api/billing/webhook")
async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
    if not settings.stripe_secret_key or not settings.stripe_webhook_secret:
        raise HTTPException(status_code=503, detail="Stripe webhook not configured")

    raw_body = await request.body()
    sig_header = request.headers.get("stripe-signature", "")
    stripe.api_key = settings.stripe_secret_key

    try:
        event = stripe.Webhook.construct_event(raw_body, sig_header, settings.stripe_webhook_secret)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid signature: {exc}") from exc

    if event["type"] == "checkout.session.completed":
        session_obj = event["data"]["object"]
        device_id_raw = session_obj.get("client_reference_id") or session_obj.get("metadata", {}).get("device_id")
        if device_id_raw and str(device_id_raw).isdigit():
            device = db.scalar(select(Device).where(Device.id == int(device_id_raw)))
            if device:
                device.is_pro = True
                device.pro_source = "stripe"
                device.stripe_session_id = session_obj.get("id")
                device.sync_version += 1
                db.commit()

    return JSONResponse({"received": True})


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.api_route("/w/{uid}", methods=["GET", "HEAD"])
def serve_session_page(uid: str, db: Session = Depends(get_db)):
    index_file = STATIC_DIR / "index.html"
    if not is_valid_uid(uid, length=settings.uid_length):
        if index_file.exists():
            return FileResponse(index_file, status_code=404)
        raise HTTPException(status_code=404, detail="Session not found")

    device = db.scalar(select(Device.id).where(Device.uid == uid))
    if not device:
        if index_file.exists():
            return FileResponse(index_file, status_code=404)
        raise HTTPException(status_code=404, detail="Session not found")

    if not index_file.exists():
        return {"app": settings.app_name, "uid": uid}
    return FileResponse(index_file)


@app.api_route("/", methods=["GET", "HEAD"])
def serve_index():
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        return {"app": settings.app_name, "docs": "/docs"}
    return FileResponse(index_file)
