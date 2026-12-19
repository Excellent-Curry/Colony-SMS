"""FastAPI application: authentication, REST API for the dashboard, and app startup."""
from __future__ import annotations

import logging
import secrets
import time as _time
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload
from starlette.middleware.sessions import SessionMiddleware

from . import services as svc
from .config import get_settings
from .gateway import get_gateway
from .models import (
    LOG_STATUSES, OCCASION_TYPES, AdminUser, AuditLog, MessageTemplate, Occasion, Resident,
    SmsLog, SessionLocal, get_db, init_db, utcnow,
)
from .scheduler import reschedule, start_scheduler, stop_scheduler
from .security import LoginThrottle, hash_password, verify_password

settings = get_settings()
logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("colony_sms")
FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
throttle = LoginThrottle()
_DUMMY_HASH = hash_password("not-a-real-password")


# ---- startup ---------------------------------------------------------------
def ensure_admin() -> None:
    with SessionLocal() as db:
        if db.scalar(select(func.count(AdminUser.admin_id))):
            return
        password = settings.admin_password or secrets.token_urlsafe(9)
        db.add(AdminUser(username=settings.admin_username, password_hash=hash_password(password)))
        db.commit()
        if not settings.admin_password:
            logger.warning("=" * 60)
            logger.warning("First administrator created.  Username: %s   Password: %s",
                           settings.admin_username, password)
            logger.warning("Sign in and change this password (Settings). It is shown only once.")
            logger.warning("=" * 60)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    ensure_admin()
    if settings.secret_key == "dev-only-change-me":
        logger.warning("SECRET_KEY is the development default. Set a long random value in .env")
    if settings.scheduler_enabled:
        start_scheduler()
    yield
    stop_scheduler()


app = FastAPI(title="Colony Greetings", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key,
                   session_cookie="colony_sms_session", max_age=12 * 3600,
                   same_site="lax", https_only=settings.https_only_cookies)


@app.middleware("http")
async def no_store_for_api(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api"):
        response.headers["Cache-Control"] = "no-store"
    return response


# ---- auth ------------------------------------------------------------------
def current_admin(request: Request, db: Session = Depends(get_db)) -> AdminUser:
    admin_id = request.session.get("admin_id")
    admin = db.get(AdminUser, admin_id) if admin_id else None
    if admin is None or not admin.is_active:
        request.session.clear()
        raise HTTPException(401, "Please sign in")
    return admin


Admin = Depends(current_admin)


class LoginIn(BaseModel):
    username: str
    password: str


class PasswordIn(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8, max_length=200)


@app.post("/api/auth/login")
def login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
    key = f"{request.client.host if request.client else '?'}|{body.username.lower()}"
    if throttle.is_locked(key):
        raise HTTPException(429, "Too many failed attempts. Try again in 15 minutes.")
    admin = db.scalar(select(AdminUser).where(AdminUser.username == body.username))
    ok = verify_password(body.password, admin.password_hash if admin else _DUMMY_HASH)
    if not (admin and admin.is_active and ok):
        throttle.record_failure(key)
        raise HTTPException(401, "Wrong username or password")
    throttle.clear(key)
    request.session["admin_id"] = admin.admin_id
    svc.audit(db, admin.username, "login")
    db.commit()
    return {"username": admin.username}


@app.post("/api/auth/logout")
def logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.get("/api/auth/me")
def me(admin: AdminUser = Admin, db: Session = Depends(get_db)):
    return {"username": admin.username, "timezone": svc.load_settings(db).timezone}


@app.post("/api/auth/change-password")
def change_password(body: PasswordIn, admin: AdminUser = Admin, db: Session = Depends(get_db)):
    if not verify_password(body.current_password, admin.password_hash):
        raise HTTPException(422, "Current password is wrong")
    admin.password_hash = hash_password(body.new_password)
    svc.audit(db, admin.username, "change_password")
    db.commit()
    return {"ok": True}


# ---- helpers ---------------------------------------------------------------
def iso(dt) -> Optional[str]:
    return dt.isoformat() + "Z" if dt else None


def bad_request(exc: Exception) -> HTTPException:
    return HTTPException(422, str(exc))


def occasion_out(o: Occasion) -> dict:
    return {"occasion_id": o.occasion_id, "resident_id": o.resident_id,
            "occasion_type": o.occasion_type, "occasion_day": o.occasion_day,
            "occasion_month": o.occasion_month, "occasion_year": o.occasion_year,
            "is_active": o.is_active}


def resident_out(r: Resident, shared_numbers: set[str]) -> dict:
    return {"resident_id": r.resident_id, "full_name": r.full_name,
            "mobile_number": r.mobile_number, "house_number": r.house_number,
            "consent_status": r.consent_status, "is_active": r.is_active,
            "created_at": iso(r.created_at), "shared_number": r.mobile_number in shared_numbers,
            "occasions": [occasion_out(o) for o in r.occasions]}


def shared_numbers(db: Session) -> set[str]:
    rows = db.execute(select(Resident.mobile_number).group_by(Resident.mobile_number)
                      .having(func.count() > 1)).all()
    return {row[0] for row in rows}


def log_out(log: SmsLog) -> dict:
    return {"log_id": log.log_id, "resident_id": log.resident_id,
            "resident_name": log.resident.full_name if log.resident else None,
            "occasion_id": log.occasion_id, "message_type": log.message_type,
            "recipient_number": log.recipient_number, "message_content": log.message_content,
            "encoding": log.encoding, "segments": log.segments,
            "scheduled_date": log.scheduled_date.isoformat(), "status": log.status,
            "gateway_message_id": log.gateway_message_id, "failure_reason": log.failure_reason,
            "permanent_failure": log.permanent_failure, "retry_count": log.retry_count,
            "next_retry_at": iso(log.next_retry_at), "submitted_at": iso(log.submitted_at),
            "delivered_at": iso(log.delivered_at), "created_at": iso(log.created_at)}


# ---- residents & occasions -------------------------------------------------
class OccasionIn(BaseModel):
    occasion_id: Optional[int] = None
    occasion_type: Literal["birthday", "anniversary"]
    occasion_day: int
    occasion_month: int
    occasion_year: Optional[int] = None
    is_active: bool = True


class ResidentIn(BaseModel):
    full_name: str = Field(min_length=1, max_length=120)
    mobile_number: str
    house_number: Optional[str] = Field(default=None, max_length=40)
    consent_status: bool = False
    is_active: bool = True
    occasions: Optional[list[OccasionIn]] = None  # when given, replaces the resident's occasions


def check_occasion(o: OccasionIn) -> None:
    if not svc.is_valid_day_month(o.occasion_day, o.occasion_month):
        raise ValueError(f"{o.occasion_day}/{o.occasion_month} is not a valid day and month")
    if o.occasion_year is not None and not 1900 <= o.occasion_year <= date.today().year:
        raise ValueError("Year looks wrong (leave it empty if unknown)")


def apply_resident(r: Resident, body: ResidentIn) -> None:
    r.full_name = body.full_name.strip()
    r.mobile_number = svc.normalize_mobile(body.mobile_number)
    r.house_number = (body.house_number or "").strip() or None
    if body.consent_status != r.consent_status or r.consent_updated_at is None:
        r.consent_updated_at = utcnow()
    r.consent_status = body.consent_status
    r.is_active = body.is_active
    if body.occasions is not None:
        existing = {o.occasion_id: o for o in r.occasions}
        keep = set()
        for item in body.occasions:
            check_occasion(item)
            target = existing.get(item.occasion_id) if item.occasion_id else None
            if target is None:
                target = Occasion()
                r.occasions.append(target)
            else:
                keep.add(target.occasion_id)
            target.occasion_type, target.occasion_day = item.occasion_type, item.occasion_day
            target.occasion_month, target.occasion_year = item.occasion_month, item.occasion_year
            target.is_active = item.is_active
        for occ_id, occ in existing.items():
            if occ_id not in keep:
                r.occasions.remove(occ)


@app.get("/api/residents")
def list_residents(q: str = "", include_inactive: bool = True, admin=Admin,
                   db: Session = Depends(get_db)):
    stmt = select(Resident).options(joinedload(Resident.occasions)).order_by(Resident.full_name)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(Resident.full_name.ilike(like) | Resident.mobile_number.like(like)
                          | Resident.house_number.ilike(like))
    if not include_inactive:
        stmt = stmt.where(Resident.is_active.is_(True))
    shared = shared_numbers(db)
    return [resident_out(r, shared) for r in db.scalars(stmt).unique()]


@app.post("/api/residents", status_code=201)
def create_resident(body: ResidentIn, admin=Admin, db: Session = Depends(get_db)):
    r = Resident()
    try:
        apply_resident(r, body)
    except ValueError as exc:
        raise bad_request(exc)
    db.add(r)
    svc.audit(db, admin.username, "create_resident", body.full_name)
    db.commit()
    return resident_out(r, shared_numbers(db))


@app.get("/api/residents/{resident_id}")
def get_resident(resident_id: int, admin=Admin, db: Session = Depends(get_db)):
    r = db.get(Resident, resident_id)
    if not r:
        raise HTTPException(404, "Resident not found")
    return resident_out(r, shared_numbers(db))


@app.put("/api/residents/{resident_id}")
def update_resident(resident_id: int, body: ResidentIn, admin=Admin,
                    db: Session = Depends(get_db)):
    r = db.get(Resident, resident_id)
    if not r:
        raise HTTPException(404, "Resident not found")
    try:
        apply_resident(r, body)
    except ValueError as exc:
        db.rollback()
        raise bad_request(exc)
    svc.audit(db, admin.username, "update_resident", f"#{resident_id} {r.full_name}")
    db.commit()
    return resident_out(r, shared_numbers(db))


@app.delete("/api/residents/{resident_id}")
def delete_resident(resident_id: int, permanent: bool = False, admin=Admin,
                    db: Session = Depends(get_db)):
    """Default: deactivate. permanent=true erases the resident, their occasions and message history."""
    r = db.get(Resident, resident_id)
    if not r:
        raise HTTPException(404, "Resident not found")
    if permanent:
        svc.audit(db, admin.username, "delete_resident_permanently", f"#{resident_id}")
        db.delete(r)
    else:
        r.is_active = False
        svc.audit(db, admin.username, "deactivate_resident", f"#{resident_id} {r.full_name}")
    db.commit()
    return {"ok": True}


class ImportIn(BaseModel):
    csv: str = Field(max_length=2_000_000)


@app.post("/api/residents/import")
def import_residents(body: ImportIn, admin=Admin, db: Session = Depends(get_db)):
    result = svc.import_residents_csv(db, body.csv)
    svc.audit(db, admin.username, "import_residents", f"created {result['created']}")
    db.commit()
    return result


@app.get("/api/occasions")
def list_occasions(resident_id: Optional[int] = None, admin=Admin, db: Session = Depends(get_db)):
    stmt = select(Occasion).order_by(Occasion.occasion_month, Occasion.occasion_day)
    if resident_id:
        stmt = stmt.where(Occasion.resident_id == resident_id)
    return [occasion_out(o) for o in db.scalars(stmt)]


@app.get("/api/occasions/upcoming")
def upcoming(days: int = 30, admin=Admin, db: Session = Depends(get_db)):
    cfg = svc.load_settings(db)
    return svc.upcoming_occasions(db, svc.today_local(cfg.timezone), max(1, min(days, 366)))


class OccasionCreate(OccasionIn):
    resident_id: int


@app.post("/api/occasions", status_code=201)
def create_occasion(body: OccasionCreate, admin=Admin, db: Session = Depends(get_db)):
    if not db.get(Resident, body.resident_id):
        raise HTTPException(404, "Resident not found")
    try:
        check_occasion(body)
    except ValueError as exc:
        raise bad_request(exc)
    o = Occasion(resident_id=body.resident_id, occasion_type=body.occasion_type,
                 occasion_day=body.occasion_day, occasion_month=body.occasion_month,
                 occasion_year=body.occasion_year, is_active=body.is_active)
    db.add(o)
    svc.audit(db, admin.username, "create_occasion", f"resident #{body.resident_id}")
    db.commit()
    return occasion_out(o)


@app.put("/api/occasions/{occasion_id}")
def update_occasion(occasion_id: int, body: OccasionIn, admin=Admin, db: Session = Depends(get_db)):
    o = db.get(Occasion, occasion_id)
    if not o:
        raise HTTPException(404, "Occasion not found")
    try:
        check_occasion(body)
    except ValueError as exc:
        raise bad_request(exc)
    o.occasion_type, o.occasion_day, o.occasion_month = (
        body.occasion_type, body.occasion_day, body.occasion_month)
    o.occasion_year, o.is_active = body.occasion_year, body.is_active
    svc.audit(db, admin.username, "update_occasion", f"#{occasion_id}")
    db.commit()
    return occasion_out(o)


@app.delete("/api/occasions/{occasion_id}")
def delete_occasion(occasion_id: int, admin=Admin, db: Session = Depends(get_db)):
    o = db.get(Occasion, occasion_id)
    if not o:
        raise HTTPException(404, "Occasion not found")
    db.delete(o)
    svc.audit(db, admin.username, "delete_occasion", f"#{occasion_id}")
    db.commit()
    return {"ok": True}


# ---- templates -------------------------------------------------------------
class TemplateIn(BaseModel):
    occasion_type: Literal["birthday", "anniversary"]
    template_name: str = Field(min_length=1, max_length=80)
    message_content: str = Field(min_length=1, max_length=1000)
    is_active: bool = True


class PreviewIn(BaseModel):
    message_content: str
    occasion_type: Literal["birthday", "anniversary"] = "birthday"


def template_out(t: MessageTemplate) -> dict:
    return {"template_id": t.template_id, "occasion_type": t.occasion_type,
            "template_name": t.template_name, "message_content": t.message_content,
            "is_active": t.is_active}


@app.get("/api/templates")
def list_templates(admin=Admin, db: Session = Depends(get_db)):
    return [template_out(t) for t in db.scalars(
        select(MessageTemplate).order_by(MessageTemplate.occasion_type, MessageTemplate.template_id))]


@app.post("/api/templates/preview")
def preview_template(body: PreviewIn, admin=Admin, db: Session = Depends(get_db)):
    cfg = svc.load_settings(db)
    text = svc.render_message(body.message_content, name="Asha Sharma",
                              occasion_label=svc.OCCASION_LABELS[body.occasion_type],
                              colony_name=cfg.colony_name)
    return {"text": text, "info": svc.sms_info(text),
            "unknown_placeholders": svc.unknown_placeholders(body.message_content)}


@app.post("/api/templates", status_code=201)
def create_template(body: TemplateIn, admin=Admin, db: Session = Depends(get_db)):
    try:
        svc.validate_template(body.message_content)
    except ValueError as exc:
        raise bad_request(exc)
    t = MessageTemplate(occasion_type=body.occasion_type, template_name=body.template_name.strip(),
                        message_content=body.message_content.strip(), is_active=body.is_active)
    db.add(t)
    svc.audit(db, admin.username, "create_template", body.template_name)
    db.commit()
    return template_out(t)


@app.put("/api/templates/{template_id}")
def update_template(template_id: int, body: TemplateIn, admin=Admin, db: Session = Depends(get_db)):
    t = db.get(MessageTemplate, template_id)
    if not t:
        raise HTTPException(404, "Template not found")
    try:
        svc.validate_template(body.message_content)
    except ValueError as exc:
        raise bad_request(exc)
    t.occasion_type, t.template_name = body.occasion_type, body.template_name.strip()
    t.message_content, t.is_active = body.message_content.strip(), body.is_active
    svc.audit(db, admin.username, "update_template", f"#{template_id}")
    db.commit()
    return template_out(t)


@app.delete("/api/templates/{template_id}")
def delete_template(template_id: int, admin=Admin, db: Session = Depends(get_db)):
    t = db.get(MessageTemplate, template_id)
    if not t:
        raise HTTPException(404, "Template not found")
    db.delete(t)
    svc.audit(db, admin.username, "delete_template", f"#{template_id}")
    db.commit()
    return {"ok": True}


# ---- dashboard, runs, gateway ----------------------------------------------
_gateway_cache: dict = {"at": 0.0, "value": None}


@app.get("/api/gateway/status")
def gateway_status(admin=Admin):
    if _time.monotonic() - _gateway_cache["at"] > 20 or _gateway_cache["value"] is None:
        gw = get_gateway()
        ok, detail = gw.is_available()
        _gateway_cache.update(at=_time.monotonic(), value={"mode": gw.name, "ok": ok, "detail": detail})
    return _gateway_cache["value"]


@app.get("/api/dashboard")
def dashboard(admin=Admin, db: Session = Depends(get_db)):
    return svc.build_dashboard(db)


class RunIn(BaseModel):
    dry_run: bool = False


@app.post("/api/run-now")
def run_now(body: RunIn, admin=Admin, db: Session = Depends(get_db)):
    """Manual execution. Respects duplicate prevention; use a message's Send again for a deliberate resend."""
    summary = svc.run_daily_job(db, get_gateway(), dry_run=body.dry_run)
    if not body.dry_run:
        svc.audit(db, admin.username, "run_now", f"queued {summary['queued']}")
        db.commit()
    return summary


# ---- message logs -----------------------------------------------------------
@app.get("/api/logs")
def list_logs(status: Optional[str] = None, scheduled_date: Optional[date] = None,
              limit: int = 100, offset: int = 0, admin=Admin, db: Session = Depends(get_db)):
    if status and status not in LOG_STATUSES:
        raise HTTPException(422, "Unknown status")
    stmt = select(SmsLog).options(joinedload(SmsLog.resident))
    count = select(func.count(SmsLog.log_id))
    for cond in ([SmsLog.status == status] if status else []) + (
            [SmsLog.scheduled_date == scheduled_date] if scheduled_date else []):
        stmt, count = stmt.where(cond), count.where(cond)
    rows = db.scalars(stmt.order_by(SmsLog.log_id.desc()).limit(min(limit, 500)).offset(offset))
    return {"total": db.scalar(count), "items": [log_out(l) for l in rows.unique()]}


def _log_action(fn, db, admin, action, log_id):
    try:
        log = fn()
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise bad_request(exc)
    svc.audit(db, admin.username, action, f"message #{log_id}")
    db.commit()
    return log_out(log)


@app.post("/api/logs/retry-failed")
def retry_failed(admin=Admin, db: Session = Depends(get_db)):
    result = svc.retry_all_failed(db, get_gateway())
    svc.audit(db, admin.username, "retry_all_failed", str(result["retried"]))
    db.commit()
    return result


@app.post("/api/logs/{log_id}/retry")
def retry(log_id: int, admin=Admin, db: Session = Depends(get_db)):
    return _log_action(lambda: svc.retry_log(db, get_gateway(), log_id), db, admin, "retry_message", log_id)


@app.post("/api/logs/{log_id}/resend")
def resend(log_id: int, admin=Admin, db: Session = Depends(get_db)):
    return _log_action(lambda: svc.resend_log(db, get_gateway(), log_id), db, admin, "resend_message", log_id)


@app.post("/api/logs/{log_id}/cancel")
def cancel(log_id: int, admin=Admin, db: Session = Depends(get_db)):
    return _log_action(lambda: svc.cancel_log(db, log_id), db, admin, "cancel_message", log_id)


# ---- settings & audit --------------------------------------------------------
class SettingsIn(BaseModel):
    colony_name: Optional[str] = None
    send_time: Optional[str] = None
    timezone: Optional[str] = None
    automation_enabled: Optional[bool] = None
    max_retries: Optional[int] = None
    retry_delay_minutes: Optional[int] = None


def settings_out(cfg: svc.AppSettings) -> dict:
    return {"colony_name": cfg.colony_name, "send_time": cfg.send_time.strftime("%H:%M"),
            "timezone": cfg.timezone, "automation_enabled": cfg.automation_enabled,
            "max_retries": cfg.max_retries, "retry_delay_minutes": cfg.retry_delay_minutes}


@app.get("/api/settings")
def get_app_settings(admin=Admin, db: Session = Depends(get_db)):
    return settings_out(svc.load_settings(db))


@app.put("/api/settings")
def update_app_settings(body: SettingsIn, admin=Admin, db: Session = Depends(get_db)):
    try:
        cfg = svc.save_settings(db, body.model_dump(exclude_none=True))
    except ValueError as exc:
        db.rollback()
        raise bad_request(exc)
    svc.audit(db, admin.username, "update_settings", ", ".join(body.model_dump(exclude_none=True)))
    db.commit()
    reschedule()
    return settings_out(cfg)


@app.get("/api/audit")
def audit_trail(limit: int = 50, admin=Admin, db: Session = Depends(get_db)):
    rows = db.scalars(select(AuditLog).order_by(AuditLog.audit_id.desc()).limit(min(limit, 200)))
    return [{"admin": a.admin_username, "action": a.action, "detail": a.detail,
             "created_at": iso(a.created_at)} for a in rows]


# ---- frontend ---------------------------------------------------------------
app.mount("/static", StaticFiles(directory=FRONTEND), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(FRONTEND / "index.html")
