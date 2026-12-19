"""Core business logic: validation, date matching, message generation, queueing,
dispatch with retries, delivery tracking, dashboard queries and CSV import."""
from __future__ import annotations

import calendar
import csv
import io
import json
import logging
import math
import random
import re
import threading
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from .config import get_settings
from .gateway import GatewayResult, SmsGateway
from .models import (
    ANNIVERSARY, AUTOMATIC, BIRTHDAY, CANCELLED, DELIVERED, FAILED, MANUAL_RESEND,
    OCCASION_LABELS, OCCASION_TYPES, PENDING, QUEUED, SENT, SUBMITTED, AuditLog,
    MessageTemplate, Occasion, Resident, SmsLog, SystemSetting, utcnow,
)

logger = logging.getLogger("colony_sms")

# One lock for every operation that can send SMS, so a manual run, the scheduler
# and a retry click can never overlap inside this process.
_send_lock = threading.RLock()


# ===========================================================================
# Settings
# ===========================================================================
@dataclass(frozen=True)
class AppSettings:
    colony_name: str
    send_time: time
    timezone: str
    automation_enabled: bool
    max_retries: int
    retry_delay_minutes: int


def get_setting(db: Session, key: str, default: str = "") -> str:
    row = db.get(SystemSetting, key)
    return row.value if row else default


def set_setting(db: Session, key: str, value: str) -> None:
    row = db.get(SystemSetting, key)
    if row:
        row.value = value
    else:
        db.add(SystemSetting(key=key, value=value))


def _parse_hhmm(value: str) -> time:
    try:
        hour, minute = value.strip().split(":")
        return time(int(hour), int(minute))
    except (ValueError, AttributeError):
        raise ValueError("Send time must look like 09:00 (24-hour)")


def load_settings(db: Session) -> AppSettings:
    g = lambda k, d: get_setting(db, k, d) or d  # noqa: E731
    return AppSettings(
        colony_name=g("colony_name", "Our Colony"),
        send_time=_parse_hhmm(g("send_time", "09:00")),
        timezone=g("timezone", "Asia/Kolkata"),
        automation_enabled=g("automation_enabled", "true").lower() == "true",
        max_retries=int(g("max_retries", "4")),
        retry_delay_minutes=int(g("retry_delay_minutes", "30")),
    )


def save_settings(db: Session, values: dict) -> AppSettings:
    """Validate and store any subset of the settings."""
    if "colony_name" in values:
        name = str(values["colony_name"]).strip()
        if not 1 <= len(name) <= 60:
            raise ValueError("Colony name must be 1 to 60 characters")
        set_setting(db, "colony_name", name)
    if "send_time" in values:
        set_setting(db, "send_time", _parse_hhmm(str(values["send_time"])).strftime("%H:%M"))
    if "timezone" in values:
        try:
            ZoneInfo(str(values["timezone"]))
        except Exception:
            raise ValueError("Unknown timezone (example: Asia/Kolkata)")
        set_setting(db, "timezone", str(values["timezone"]))
    if "automation_enabled" in values:
        set_setting(db, "automation_enabled", "true" if values["automation_enabled"] else "false")
    if "max_retries" in values:
        if not 0 <= int(values["max_retries"]) <= 10:
            raise ValueError("Retry limit must be between 0 and 10")
        set_setting(db, "max_retries", str(int(values["max_retries"])))
    if "retry_delay_minutes" in values:
        if not 1 <= int(values["retry_delay_minutes"]) <= 1440:
            raise ValueError("Retry delay must be between 1 and 1440 minutes")
        set_setting(db, "retry_delay_minutes", str(int(values["retry_delay_minutes"])))
    db.commit()
    return load_settings(db)


def today_local(tz_name: str, now_utc: datetime | None = None) -> date:
    now_utc = now_utc or utcnow()
    return now_utc.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tz_name)).date()


def audit(db: Session, admin: str, action: str, detail: str = "") -> None:
    db.add(AuditLog(admin_username=admin, action=action, detail=detail[:500]))


# ===========================================================================
# Validation helpers
# ===========================================================================
def normalize_mobile(raw: str, default_cc: str | None = None) -> str:
    """Return the number in +<country><digits> form or raise ValueError."""
    default_cc = default_cc or get_settings().default_country_code
    cleaned = re.sub(r"[\s\-().]", "", raw or "")
    if not cleaned:
        raise ValueError("Mobile number is required")
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    if cleaned.startswith("+"):
        digits = cleaned[1:]
        if not digits.isdigit() or not 8 <= len(digits) <= 15:
            raise ValueError("Enter the number with country code, e.g. +919876543210")
        number = "+" + digits
    else:
        if not cleaned.isdigit():
            raise ValueError("Mobile numbers can only contain digits")
        digits = cleaned
        if len(digits) == 12 and digits.startswith("91"):
            digits = digits[2:]
        elif len(digits) == 11 and digits.startswith("0"):
            digits = digits[1:]
        if len(digits) != 10:
            raise ValueError("Enter a 10-digit mobile number")
        number = default_cc + digits
    if number.startswith("+91") and not re.fullmatch(r"\+91[6-9]\d{9}", number):
        raise ValueError("Indian mobile numbers have 10 digits and start with 6, 7, 8 or 9")
    return number


def is_valid_day_month(day: int, month: int) -> bool:
    # 2024 is a leap year, so 29 February is accepted.
    return 1 <= month <= 12 and 1 <= day <= calendar.monthrange(2024, month)[1]


# ---- SMS length and encoding ----------------------------------------------
_GSM_BASIC = set("@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?¡"
                 "ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà")
_GSM_EXTENDED = set("^{}\\[~]|€")


def sms_info(text: str) -> dict:
    """Encoding, length and number of SMS segments the text will use."""
    if all(c in _GSM_BASIC or c in _GSM_EXTENDED for c in text):
        encoding, single, multi = "GSM-7", 160, 153
        length = sum(2 if c in _GSM_EXTENDED else 1 for c in text)
    else:  # e.g. Hindi (Devanagari) or emoji
        encoding, single, multi = "UCS-2", 70, 67
        length = sum(2 if ord(c) > 0xFFFF else 1 for c in text)
    segments = 1 if length <= single else math.ceil(length / multi)
    return {"encoding": encoding, "length": length, "segments": segments,
            "per_segment": single if segments == 1 else multi}


MAX_SEGMENTS = 3
PLACEHOLDERS = ("name", "occasion", "colony_name")
_PH_RE = re.compile(r"\{(\w+)\}")


def unknown_placeholders(content: str) -> list[str]:
    return sorted({m for m in _PH_RE.findall(content) if m not in PLACEHOLDERS})


def render_message(content: str, *, name: str, occasion_label: str, colony_name: str) -> str:
    values = {"name": name, "occasion": occasion_label, "colony_name": colony_name}
    return _PH_RE.sub(lambda m: values.get(m.group(1), m.group(0)), content)


def validate_template(content: str) -> None:
    content = content.strip()
    if not content:
        raise ValueError("Message cannot be empty")
    bad = unknown_placeholders(content)
    if bad:
        raise ValueError("Unknown placeholder(s): " + ", ".join("{%s}" % b for b in bad)
                         + ". Supported: {name}, {occasion}, {colony_name}")
    # Check with a long sample name so the saved template is safe for real residents.
    sample = render_message(content, name="Ramakrishnan Venkataraghavan",
                            occasion_label="Wedding Anniversary", colony_name="A" * 30)
    if sms_info(sample)["segments"] > MAX_SEGMENTS:
        raise ValueError(f"Message is too long (over {MAX_SEGMENTS} SMS segments). Please shorten it.")


# ===========================================================================
# Date matching
# ===========================================================================
def observed_date(day: int, month: int, year: int) -> date:
    """29 February is celebrated on 28 February in non-leap years."""
    if (day, month) == (29, 2) and not calendar.isleap(year):
        return date(year, 2, 28)
    return date(year, month, day)


def occurs_on(occ: Occasion, d: date) -> bool:
    return observed_date(occ.occasion_day, occ.occasion_month, d.year) == d


def next_occurrence(occ: Occasion, today: date) -> date:
    this_year = observed_date(occ.occasion_day, occ.occasion_month, today.year)
    if this_year >= today:
        return this_year
    return observed_date(occ.occasion_day, occ.occasion_month, today.year + 1)


def find_due_occasions(db: Session, d: date) -> list[Occasion]:
    days = {d.day}
    if (d.month, d.day) == (2, 28) and not calendar.isleap(d.year):
        days.add(29)
    stmt = (select(Occasion).options(joinedload(Occasion.resident))
            .where(Occasion.is_active.is_(True), Occasion.occasion_month == d.month,
                   Occasion.occasion_day.in_(days)).order_by(Occasion.occasion_id))
    return [o for o in db.scalars(stmt).unique() if occurs_on(o, d)]


def upcoming_occasions(db: Session, today: date, days: int = 30) -> list[dict]:
    stmt = (select(Occasion).options(joinedload(Occasion.resident))
            .where(Occasion.is_active.is_(True)))
    end = today + timedelta(days=days)
    rows = []
    for occ in db.scalars(stmt).unique():
        if not occ.resident.is_active:
            continue
        nxt = next_occurrence(occ, today)
        if today <= nxt <= end:
            rows.append({
                "occasion_id": occ.occasion_id, "resident_id": occ.resident_id,
                "name": occ.resident.full_name, "house_number": occ.resident.house_number,
                "occasion_type": occ.occasion_type, "date": nxt.isoformat(),
                "days_away": (nxt - today).days, "consent": occ.resident.consent_status,
                "observed_early": (occ.occasion_day, occ.occasion_month) == (29, 2) and nxt.day == 28,
            })
    rows.sort(key=lambda r: (r["date"], r["name"]))
    return rows


# ===========================================================================
# Daily job: detect, generate, queue
# ===========================================================================
def run_daily_job(db: Session, gateway: SmsGateway, *, today: date | None = None,
                  dry_run: bool = False, now: datetime | None = None) -> dict:
    with _send_lock:
        return _run_daily_job(db, gateway, today, dry_run, now)


def _run_daily_job(db, gateway, today, dry_run, now) -> dict:
    cfg = load_settings(db)
    now = now or utcnow()
    today = today or today_local(cfg.timezone, now)
    summary = {"date": today.isoformat(), "dry_run": dry_run, "matched": 0, "queued": 0,
               "duplicates": 0, "skipped_inactive": 0, "skipped_no_consent": 0,
               "skipped_no_template": 0, "skipped_bad_number": 0, "would_send": []}

    templates: dict[str, list[MessageTemplate]] = {}
    for tpl in db.scalars(select(MessageTemplate).where(MessageTemplate.is_active.is_(True))):
        templates.setdefault(tpl.occasion_type, []).append(tpl)

    for occ in find_due_occasions(db, today):
        resident = occ.resident
        summary["matched"] += 1
        if not resident.is_active:
            summary["skipped_inactive"] += 1
            continue
        if not resident.consent_status:
            summary["skipped_no_consent"] += 1
            continue
        choices = templates.get(occ.occasion_type)
        if not choices:
            summary["skipped_no_template"] += 1
            continue
        try:
            number = normalize_mobile(resident.mobile_number)
        except ValueError:
            summary["skipped_bad_number"] += 1
            continue

        text = render_message(random.choice(choices).message_content, name=resident.full_name,
                              occasion_label=OCCASION_LABELS[occ.occasion_type],
                              colony_name=cfg.colony_name)
        already = db.scalar(select(SmsLog.log_id).where(
            SmsLog.occasion_id == occ.occasion_id, SmsLog.scheduled_date == today,
            SmsLog.message_type == AUTOMATIC))
        if dry_run:
            summary["would_send"].append({
                "name": resident.full_name, "number": number, "message": text,
                "occasion_type": occ.occasion_type, "already_sent": already is not None})
            continue
        if already:
            summary["duplicates"] += 1
            continue

        info = sms_info(text)
        log = SmsLog(resident_id=resident.resident_id, occasion_id=occ.occasion_id,
                     message_type=AUTOMATIC, recipient_number=number, message_content=text,
                     encoding=info["encoding"], segments=info["segments"],
                     scheduled_date=today, status=PENDING)
        try:
            db.add(log)
            db.commit()
            summary["queued"] += 1
        except IntegrityError:  # the unique index caught a race: someone else queued it
            db.rollback()
            summary["duplicates"] += 1

    if not dry_run:
        summary["dispatch"] = _dispatch_pending(db, gateway, cfg, today, now)
        set_setting(db, "last_run_date", today.isoformat())
        set_setting(db, "last_run_summary", json.dumps(summary))
        db.commit()
    return summary


# ===========================================================================
# Dispatch, retries, delivery
# ===========================================================================
def _cancel(db: Session, log: SmsLog, reason: str, now: datetime) -> str:
    log.status, log.failure_reason, log.next_retry_at = CANCELLED, reason, None
    log.permanent_failure = False
    log.updated_at = now
    db.commit()
    return "cancelled"


def _register_failure(log: SmsLog, reason: str, temporary: bool, cfg: AppSettings,
                      now: datetime) -> str:
    log.status = FAILED
    log.failure_reason = reason[:500]
    if temporary and log.retry_count < cfg.max_retries:
        log.retry_count += 1
        log.permanent_failure = False
        log.next_retry_at = now + timedelta(minutes=cfg.retry_delay_minutes)
        return "retry_scheduled"
    log.permanent_failure = True
    log.next_retry_at = None
    if temporary:
        log.failure_reason = f"Gave up after {log.retry_count} retries. Last error: {reason}"[:500]
    return "failed"


def _send_log(db: Session, gateway: SmsGateway, log: SmsLog, cfg: AppSettings,
              now: datetime) -> tuple[str, bool]:
    """Send one log row. Returns (outcome, gateway_unreachable)."""
    resident = db.get(Resident, log.resident_id)
    if resident is None or not resident.is_active or not resident.consent_status:
        return _cancel(db, log, "Cancelled: resident is inactive or has withdrawn SMS consent",
                       now), False
    log.recipient_number = resident.mobile_number
    try:
        result = gateway.send(log.recipient_number, log.message_content)
    except Exception as exc:  # a faulty adapter must not stop the whole run
        logger.exception("Gateway adapter raised an exception")
        result = GatewayResult(False, error=f"Gateway error: {exc.__class__.__name__}")
    log.gateway_response = (result.raw or "")[:2000]
    if result.ok:
        log.status = result.state if result.state in (SUBMITTED, SENT, DELIVERED) else SUBMITTED
        log.gateway_message_id = result.message_id
        log.submitted_at = now
        log.failure_reason, log.next_retry_at, log.permanent_failure = None, None, False
        if log.status == DELIVERED:
            log.delivered_at = now
        outcome = "submitted"
    else:
        outcome = _register_failure(log, result.error or "Unknown gateway error",
                                    result.temporary, cfg, now)
    log.updated_at = now
    db.commit()
    return outcome, result.unreachable


def dispatch_pending(db: Session, gateway: SmsGateway, *, today: date | None = None,
                     now: datetime | None = None) -> dict:
    with _send_lock:
        cfg = load_settings(db)
        now = now or utcnow()
        return _dispatch_pending(db, gateway, cfg, today or today_local(cfg.timezone, now), now)


def _dispatch_pending(db, gateway, cfg, today, now) -> dict:
    # Rows left "queued" by a crash are put back in line.
    db.execute(update(SmsLog).where(SmsLog.status == QUEUED,
                                    SmsLog.updated_at < now - timedelta(minutes=10))
               .values(status=PENDING))
    db.commit()
    due = db.scalars(select(SmsLog).where(or_(
        SmsLog.status == PENDING,
        and_(SmsLog.status == FAILED, SmsLog.permanent_failure.is_(False),
             SmsLog.next_retry_at <= now))).order_by(SmsLog.log_id)).all()

    result = {"submitted": 0, "retry_scheduled": 0, "failed": 0, "cancelled": 0}
    for log in due:
        if log.scheduled_date < today:
            _cancel(db, log, "Cancelled: the occasion date passed before this could be sent", now)
            result["cancelled"] += 1
            continue
        claimed = db.execute(update(SmsLog).where(
            SmsLog.log_id == log.log_id, SmsLog.status == log.status)
            .values(status=QUEUED, updated_at=now)).rowcount
        db.commit()
        if not claimed:
            continue
        db.refresh(log)
        outcome, unreachable = _send_log(db, gateway, log, cfg, now)
        result[outcome] += 1
        if unreachable:
            break  # phone is offline: don't stack up timeouts, try again next pass
    return result


def poll_delivery(db: Session, gateway: SmsGateway, *, now: datetime | None = None,
                  max_age_hours: int = 72) -> dict:
    """Ask the gateway what happened to messages it accepted."""
    with _send_lock:
        cfg = load_settings(db)
        now = now or utcnow()
        logs = db.scalars(select(SmsLog).where(
            SmsLog.status.in_([SUBMITTED, SENT]), SmsLog.gateway_message_id.is_not(None),
            SmsLog.submitted_at >= now - timedelta(hours=max_age_hours))).all()
        result = {"delivered": 0, "sent": 0, "failed": 0}
        for log in logs:
            st = gateway.get_status(log.gateway_message_id)
            if st is None:
                continue
            if st.state == DELIVERED:
                log.status, log.delivered_at = DELIVERED, now
                result["delivered"] += 1
            elif st.state == SENT and log.status != SENT:
                log.status = SENT
                result["sent"] += 1
            elif st.state == "failed":
                _register_failure(log, st.error or "The phone reported that sending failed",
                                  True, cfg, now)
                result["failed"] += 1
        db.commit()
        return result


def process_queue(db: Session, gateway: SmsGateway) -> dict:
    """The recurring worker: send due messages and retries, then refresh delivery states."""
    return {"dispatch": dispatch_pending(db, gateway), "delivery": poll_delivery(db, gateway)}


# ---- administrator actions on single messages -------------------------------
def retry_log(db: Session, gateway: SmsGateway, log_id: int) -> SmsLog:
    with _send_lock:
        log = db.get(SmsLog, log_id)
        if log is None:
            raise LookupError("Message not found")
        if log.status not in (FAILED, PENDING):
            raise ValueError("Only failed or pending messages can be retried")
        cfg, now = load_settings(db), utcnow()
        log.status, log.retry_count, log.permanent_failure, log.next_retry_at = QUEUED, 0, False, None
        db.commit()
        _send_log(db, gateway, log, cfg, now)
        return log


def retry_all_failed(db: Session, gateway: SmsGateway) -> dict:
    with _send_lock:
        cfg = load_settings(db)
        today = today_local(cfg.timezone)
        ids = db.scalars(select(SmsLog.log_id).where(
            SmsLog.status == FAILED, SmsLog.scheduled_date >= today).order_by(SmsLog.log_id)).all()
        count = 0
        for log_id in ids:
            log = retry_log(db, gateway, log_id)
            count += 1
            if log.status == FAILED and "unreachable" in (log.failure_reason or "").lower():
                break
        return {"retried": count}


def resend_log(db: Session, gateway: SmsGateway, log_id: int) -> SmsLog:
    """Explicit, authorised resend: creates a new message and bypasses duplicate prevention."""
    with _send_lock:
        original = db.get(SmsLog, log_id)
        if original is None:
            raise LookupError("Message not found")
        if original.status in (PENDING, QUEUED):
            raise ValueError("This message has not been sent yet")
        cfg, now = load_settings(db), utcnow()
        copy = SmsLog(resident_id=original.resident_id, occasion_id=original.occasion_id,
                      message_type=MANUAL_RESEND, recipient_number=original.recipient_number,
                      message_content=original.message_content, encoding=original.encoding,
                      segments=original.segments, scheduled_date=today_local(cfg.timezone, now),
                      status=QUEUED)
        db.add(copy)
        db.commit()
        _send_log(db, gateway, copy, cfg, now)
        return copy


def cancel_log(db: Session, log_id: int) -> SmsLog:
    with _send_lock:
        log = db.get(SmsLog, log_id)
        if log is None:
            raise LookupError("Message not found")
        if log.status not in (PENDING, FAILED):
            raise ValueError("Only pending or failed messages can be cancelled")
        _cancel(db, log, "Cancelled by an administrator", utcnow())
        return log


# ===========================================================================
# Dashboard
# ===========================================================================
def build_dashboard(db: Session) -> dict:
    cfg = load_settings(db)
    today = today_local(cfg.timezone)
    status_counts = dict(db.execute(select(SmsLog.status, func.count())
                         .where(SmsLog.scheduled_date == today).group_by(SmsLog.status)).all())
    celebrations = []
    for occ in find_due_occasions(db, today):
        r = occ.resident
        log = db.scalar(select(SmsLog).where(
            SmsLog.occasion_id == occ.occasion_id, SmsLog.scheduled_date == today,
            SmsLog.message_type == AUTOMATIC))
        note = None
        if log is None:
            if not r.is_active:
                note = "Resident is inactive"
            elif not r.consent_status:
                note = "No SMS consent"
            else:
                note = f"Waiting for {cfg.send_time.strftime('%H:%M')}"
        celebrations.append({
            "occasion_id": occ.occasion_id, "name": r.full_name, "house_number": r.house_number,
            "occasion_type": occ.occasion_type, "status": log.status if log else None,
            "log_id": log.log_id if log else None,
            "detail": (log.failure_reason if log else None) or note})
    last = get_setting(db, "last_run_summary")
    return {
        "date": today.isoformat(), "colony_name": cfg.colony_name,
        "send_time": cfg.send_time.strftime("%H:%M"), "timezone": cfg.timezone,
        "automation_enabled": cfg.automation_enabled,
        "last_run_date": get_setting(db, "last_run_date") or None,
        "last_run": json.loads(last) if last else None,
        "counts": {
            "residents_total": db.scalar(select(func.count(Resident.resident_id))),
            "residents_active": db.scalar(select(func.count(Resident.resident_id))
                                          .where(Resident.is_active.is_(True))),
            "occasions_active": db.scalar(select(func.count(Occasion.occasion_id))
                                          .join(Resident).where(Occasion.is_active.is_(True),
                                                                Resident.is_active.is_(True))),
            "pending": status_counts.get(PENDING, 0) + status_counts.get(QUEUED, 0),
            "submitted": sum(status_counts.get(s, 0) for s in (SUBMITTED, SENT, DELIVERED)),
            "delivered": status_counts.get(DELIVERED, 0),
            "failed": status_counts.get(FAILED, 0),
        },
        "celebrations": celebrations,
        "upcoming": upcoming_occasions(db, today + timedelta(days=1), 7),
    }


# ===========================================================================
# CSV import
# ===========================================================================
_DM_RE = re.compile(r"^(\d{1,2})[-/.](\d{1,2})(?:[-/.](\d{4}))?$")
_ISO_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")


def parse_day_month(value: str) -> tuple[int, int, int | None]:
    """Accepts DD-MM, DD/MM, DD-MM-YYYY, DD/MM/YYYY or YYYY-MM-DD."""
    value = value.strip()
    if (m := _ISO_RE.match(value)):
        year, month, day = int(m[1]), int(m[2]), int(m[3])
    elif (m := _DM_RE.match(value)):
        day, month, year = int(m[1]), int(m[2]), int(m[3]) if m[3] else None
    else:
        raise ValueError(f"Cannot read date '{value}' (use DD-MM or DD-MM-YYYY)")
    if not is_valid_day_month(day, month):
        raise ValueError(f"'{value}' is not a valid day and month")
    if year is not None and not 1900 <= year <= date.today().year:
        raise ValueError(f"Year in '{value}' looks wrong")
    return day, month, year


def import_residents_csv(db: Session, csv_text: str) -> dict:
    """Columns: name, mobile, house, consent (yes/no), birthday, anniversary. One bad row never blocks the rest."""
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    created, skipped, errors = 0, 0, []
    existing = {(r.mobile_number, r.full_name.lower()) for r in db.scalars(select(Resident))}
    for line_no, raw in enumerate(reader, start=2):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
        if not any(row.values()):
            continue
        try:
            name = row.get("name", "")
            if not name:
                raise ValueError("Name is missing")
            number = normalize_mobile(row.get("mobile", ""))
            if (number, name.lower()) in existing:
                skipped += 1
                continue
            consent = row.get("consent", "").lower() in ("yes", "y", "true", "1")
            resident = Resident(full_name=name, mobile_number=number,
                                house_number=row.get("house") or None, consent_status=consent,
                                consent_updated_at=utcnow() if consent else None)
            for column, kind in (("birthday", BIRTHDAY), ("anniversary", ANNIVERSARY)):
                if row.get(column):
                    day, month, year = parse_day_month(row[column])
                    resident.occasions.append(Occasion(
                        occasion_type=kind, occasion_day=day, occasion_month=month,
                        occasion_year=year))
            db.add(resident)
            existing.add((number, name.lower()))
            created += 1
        except ValueError as exc:
            errors.append({"row": line_no, "error": str(exc)})
    db.commit()
    return {"created": created, "skipped_existing": skipped, "errors": errors}
