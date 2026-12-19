"""Database layer: engine and session, ORM models, default settings and seed data."""
from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import (
    Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text,
    create_engine, event, select, text,
)
from sqlalchemy.orm import (
    DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker,
)

from .config import get_settings

# ---- constants -------------------------------------------------------------
BIRTHDAY, ANNIVERSARY = "birthday", "anniversary"
OCCASION_TYPES = (BIRTHDAY, ANNIVERSARY)
OCCASION_LABELS = {BIRTHDAY: "Birthday", ANNIVERSARY: "Wedding Anniversary"}

PENDING, QUEUED, SUBMITTED, SENT, DELIVERED, FAILED, CANCELLED = (
    "pending", "queued", "submitted", "sent", "delivered", "failed", "cancelled",
)
LOG_STATUSES = (PENDING, QUEUED, SUBMITTED, SENT, DELIVERED, FAILED, CANCELLED)
AUTOMATIC, MANUAL_RESEND = "automatic", "manual_resend"

DEFAULT_SETTINGS = {
    "colony_name": "Our Colony",
    "send_time": "09:00",
    "timezone": "Asia/Kolkata",
    "automation_enabled": "true",
    "max_retries": "4",
    "retry_delay_minutes": "30",
    "last_run_date": "",
    "last_run_summary": "",
}

DEFAULT_TEMPLATES = [
    (BIRTHDAY, "Birthday - warm wishes",
     "Happy Birthday, {name}! Wishing you happiness, good health and success. "
     "Best wishes from {colony_name}."),
    (ANNIVERSARY, "Anniversary - warm wishes",
     "Happy Wedding Anniversary, {name}! Wishing you both many more years of "
     "happiness and togetherness. Best wishes from {colony_name}."),
]


def utcnow() -> datetime:
    """Naive UTC timestamp. All stored datetimes are UTC; the UI converts to local time."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Resident(Base):
    __tablename__ = "residents"
    resident_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    full_name: Mapped[str] = mapped_column(String(120))
    mobile_number: Mapped[str] = mapped_column(String(20), index=True)
    house_number: Mapped[str | None] = mapped_column(String(40), default=None)
    consent_status: Mapped[bool] = mapped_column(Boolean, default=False)
    consent_updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    occasions: Mapped[list["Occasion"]] = relationship(
        back_populates="resident", cascade="all, delete-orphan", order_by="Occasion.occasion_id")
    logs: Mapped[list["SmsLog"]] = relationship(
        back_populates="resident", cascade="all, delete-orphan")


class Occasion(Base):
    __tablename__ = "occasions"
    occasion_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    resident_id: Mapped[int] = mapped_column(
        ForeignKey("residents.resident_id", ondelete="CASCADE"), index=True)
    occasion_type: Mapped[str] = mapped_column(String(20))
    occasion_day: Mapped[int] = mapped_column(Integer)
    occasion_month: Mapped[int] = mapped_column(Integer)
    occasion_year: Mapped[int | None] = mapped_column(Integer, default=None)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    resident: Mapped[Resident] = relationship(back_populates="occasions")


class MessageTemplate(Base):
    __tablename__ = "message_templates"
    template_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    occasion_type: Mapped[str] = mapped_column(String(20))
    template_name: Mapped[str] = mapped_column(String(80))
    message_content: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class SmsLog(Base):
    """One row per SMS. Also the duplicate-prevention record (FR-07): the partial
    unique index allows only one *automatic* message per occasion per date."""
    __tablename__ = "sms_logs"
    __table_args__ = (
        Index("uq_one_automatic_per_occasion_day", "occasion_id", "scheduled_date",
              "message_type", unique=True,
              sqlite_where=text("message_type = 'automatic'"),
              postgresql_where=text("message_type = 'automatic'")),
        Index("ix_sms_logs_status", "status"),
        Index("ix_sms_logs_scheduled_date", "scheduled_date"),
    )
    log_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    resident_id: Mapped[int] = mapped_column(
        ForeignKey("residents.resident_id", ondelete="CASCADE"))
    occasion_id: Mapped[int | None] = mapped_column(
        ForeignKey("occasions.occasion_id", ondelete="SET NULL"), default=None)
    message_type: Mapped[str] = mapped_column(String(20), default=AUTOMATIC)
    recipient_number: Mapped[str] = mapped_column(String(20))
    message_content: Mapped[str] = mapped_column(Text)
    encoding: Mapped[str] = mapped_column(String(10), default="GSM-7")
    segments: Mapped[int] = mapped_column(Integer, default=1)
    scheduled_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(12), default=PENDING)
    gateway_message_id: Mapped[str | None] = mapped_column(String(80), default=None)
    gateway_response: Mapped[str | None] = mapped_column(Text, default=None)
    failure_reason: Mapped[str | None] = mapped_column(String(500), default=None)
    permanent_failure: Mapped[bool] = mapped_column(Boolean, default=False)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    resident: Mapped[Resident] = relationship(back_populates="logs")


class AdminUser(Base):
    __tablename__ = "admin_users"
    admin_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(60), unique=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class SystemSetting(Base):
    __tablename__ = "system_settings"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class AuditLog(Base):
    """Administrative actions (NFR-03)."""
    __tablename__ = "audit_logs"
    audit_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    admin_username: Mapped[str] = mapped_column(String(60))
    action: Mapped[str] = mapped_column(String(80))
    detail: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---- engine / session ------------------------------------------------------
def configure_sqlite(engine) -> None:
    """Enforce foreign keys and use WAL so the dashboard and scheduler don't block each other."""
    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()


_url = get_settings().database_url
engine = create_engine(
    _url, connect_args={"check_same_thread": False} if _url.startswith("sqlite") else {})
if _url.startswith("sqlite"):
    configure_sqlite(engine)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def get_db():
    with SessionLocal() as db:
        yield db


def seed_defaults(db: Session) -> None:
    for key, value in DEFAULT_SETTINGS.items():
        if db.get(SystemSetting, key) is None:
            db.add(SystemSetting(key=key, value=value))
    if db.scalar(select(MessageTemplate.template_id).limit(1)) is None:
        for occasion_type, name, content in DEFAULT_TEMPLATES:
            db.add(MessageTemplate(occasion_type=occasion_type, template_name=name,
                                   message_content=content))
    db.commit()


def init_db() -> None:
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        seed_defaults(db)
