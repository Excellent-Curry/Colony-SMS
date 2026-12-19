"""Business-logic tests: the SRS section 9 scenarios, run against an in-memory database."""
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import select

from app.gateway import GatewayResult, StatusResult
from app.models import ANNIVERSARY, BIRTHDAY, Occasion, Resident, SmsLog, utcnow
from app.services import (
    cancel_log, dispatch_pending, find_due_occasions, import_residents_csv, load_settings,
    normalize_mobile, poll_delivery, render_message, resend_log, retry_log, run_daily_job,
    save_settings, sms_info, today_local, upcoming_occasions, validate_template)

TODAY = date(2026, 3, 14)


def add_resident(db, name="Asha Sharma", mobile="+919876543210", consent=True, active=True,
                 occasions=((BIRTHDAY, 14, 3),)):
    r = Resident(full_name=name, mobile_number=mobile, consent_status=consent, is_active=active)
    for kind, day, month in occasions:
        r.occasions.append(Occasion(occasion_type=kind, occasion_day=day, occasion_month=month))
    db.add(r)
    db.commit()
    return r


# ---- residents & validation -------------------------------------------------
def test_add_resident_and_update_mobile(db):
    r = add_resident(db)
    r.mobile_number = normalize_mobile("98765 00000")
    db.commit()
    assert db.get(Resident, r.resident_id).mobile_number == "+919876500000"


@pytest.mark.parametrize("raw,expected", [
    ("9876543210", "+919876543210"), ("09876543210", "+919876543210"),
    ("+91 98765-43210", "+919876543210"), ("919876543210", "+919876543210"),
    ("+14155550123", "+14155550123")])
def test_valid_numbers(raw, expected):
    assert normalize_mobile(raw) == expected


@pytest.mark.parametrize("raw", ["", "12345", "5876543210", "98765abc10", "+91123"])
def test_invalid_numbers(raw):
    with pytest.raises(ValueError):
        normalize_mobile(raw)


# ---- date detection ----------------------------------------------------------
def test_detects_only_matching_occasions(db):
    add_resident(db, "Today Person", occasions=((BIRTHDAY, 14, 3),))
    add_resident(db, "Other Day", "+919876543211", occasions=((BIRTHDAY, 15, 3),))
    assert [o.resident.full_name for o in find_due_occasions(db, TODAY)] == ["Today Person"]


def test_multiple_occasions_same_date(db, gw):
    add_resident(db, "A", occasions=((BIRTHDAY, 14, 3), (ANNIVERSARY, 14, 3)))
    add_resident(db, "B", "+919876543211", occasions=((ANNIVERSARY, 14, 3),))
    summary = run_daily_job(db, gw, today=TODAY)
    assert summary["queued"] == 3 and len(gw.sent) == 3


def test_feb_29_is_celebrated_on_feb_28_in_non_leap_years(db):
    add_resident(db, occasions=((BIRTHDAY, 29, 2),))
    assert len(find_due_occasions(db, date(2027, 2, 28))) == 1   # non-leap year
    assert len(find_due_occasions(db, date(2027, 3, 1))) == 0
    assert len(find_due_occasions(db, date(2028, 2, 29))) == 1   # leap year
    assert len(find_due_occasions(db, date(2028, 2, 28))) == 0


def test_timezone_is_india(db):
    assert load_settings(db).timezone == "Asia/Kolkata"
    # 19:00 UTC on 15 Dec is already 00:30 on 16 Dec in India
    assert today_local("Asia/Kolkata", datetime(2026, 12, 15, 19, 0)) == date(2026, 12, 16)


def test_upcoming_sorted_and_windowed(db):
    add_resident(db, "Soon", occasions=((BIRTHDAY, 20, 3),))
    add_resident(db, "Later", "+919876543211", occasions=((BIRTHDAY, 10, 4),))
    assert [r["name"] for r in upcoming_occasions(db, TODAY, 10)] == ["Soon"]
    assert [r["name"] for r in upcoming_occasions(db, TODAY, 60)] == ["Soon", "Later"]


# ---- message generation --------------------------------------------------------
def test_message_is_personalised(db, gw):
    add_resident(db, "Asha Sharma")
    save_settings(db, {"colony_name": "Green Park Colony"})
    run_daily_job(db, gw, today=TODAY)
    to, text = gw.sent[0]
    assert to == "+919876543210"
    assert text.startswith("Happy Birthday, Asha Sharma!") and "Green Park Colony" in text


def test_template_validation_and_length():
    assert render_message("Hi {name} {oops}", name="A", occasion_label="B", colony_name="C") == "Hi A {oops}"
    with pytest.raises(ValueError):
        validate_template("Hello {nmae}")
    with pytest.raises(ValueError):
        validate_template("x" * 700)
    assert sms_info("Happy Birthday")["encoding"] == "GSM-7"
    hindi = sms_info("जन्मदिन मुबारक")
    assert hindi["encoding"] == "UCS-2" and hindi["segments"] == 1
    assert sms_info("a" * 161)["segments"] == 2


# ---- sending, duplicates, consent ------------------------------------------------
def test_sends_and_logs_submission(db, gw):
    add_resident(db)
    run_daily_job(db, gw, today=TODAY)
    log = db.scalar(select(SmsLog))
    assert log.status == "submitted" and log.gateway_message_id == "m1" and log.submitted_at


def test_duplicate_prevention_across_runs_and_restart(db, gw):
    add_resident(db)
    run_daily_job(db, gw, today=TODAY)
    second = run_daily_job(db, gw, today=TODAY)   # scheduler fires twice / app restarted
    assert second["queued"] == 0 and second["duplicates"] == 1
    assert len(gw.sent) == 1 and len(db.scalars(select(SmsLog)).all()) == 1


def test_unique_index_blocks_duplicates_at_database_level(db):
    from sqlalchemy.exc import IntegrityError
    r = add_resident(db)
    occ = r.occasions[0]
    make = lambda: SmsLog(resident_id=r.resident_id, occasion_id=occ.occasion_id, recipient_number="+919876543210",  # noqa: E731
                          message_content="x", scheduled_date=TODAY)
    db.add(make()); db.commit()
    db.add(make())
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_withdrawn_consent_and_inactive_are_excluded(db, gw):
    add_resident(db, "No Consent", consent=False)
    add_resident(db, "Inactive", "+919876543211", active=False)
    s = run_daily_job(db, gw, today=TODAY)
    assert s["skipped_no_consent"] == 1 and s["skipped_inactive"] == 1 and gw.sent == []


def test_consent_withdrawn_after_queueing_cancels_the_message(db, gw):
    r = add_resident(db)
    gw.script(GatewayResult(False, error="Gateway timed out", unreachable=True))
    run_daily_job(db, gw, today=TODAY)           # fails temporarily, retry scheduled
    r.consent_status = False
    db.commit()
    later = utcnow() + timedelta(hours=2)
    dispatch_pending(db, gw, today=TODAY, now=later)
    assert db.scalar(select(SmsLog)).status == "cancelled" and len(gw.sent) == 1


def test_dry_run_sends_and_stores_nothing(db, gw):
    add_resident(db)
    s = run_daily_job(db, gw, today=TODAY, dry_run=True)
    assert len(s["would_send"]) == 1 and gw.sent == [] and db.scalar(select(SmsLog)) is None


# ---- failures and retries -----------------------------------------------------------
def test_disconnected_phone_schedules_retry_then_succeeds(db, gw):
    add_resident(db)
    gw.script(GatewayResult(False, error="Gateway unreachable: ConnectError", unreachable=True))
    run_daily_job(db, gw, today=TODAY)
    log = db.scalar(select(SmsLog))
    assert log.status == "failed" and not log.permanent_failure
    assert log.retry_count == 1 and log.next_retry_at is not None

    dispatch_pending(db, gw, today=TODAY, now=utcnow())          # too early: untouched
    assert len(gw.sent) == 1
    dispatch_pending(db, gw, today=TODAY, now=utcnow() + timedelta(hours=1))
    assert db.scalar(select(SmsLog)).status == "submitted" and len(gw.sent) == 2


def test_retry_limit_ends_in_permanent_failure(db, gw):
    add_resident(db)
    save_settings(db, {"max_retries": 2})
    gw.script(*[GatewayResult(False, error="HTTP 503") for _ in range(10)])
    run_daily_job(db, gw, today=TODAY)
    for hours in (1, 2, 3, 4):
        dispatch_pending(db, gw, today=TODAY, now=utcnow() + timedelta(hours=hours))
    log = db.scalar(select(SmsLog))
    assert log.status == "failed" and log.permanent_failure and log.retry_count == 2
    assert len(gw.sent) == 3            # first attempt + 2 retries, then it stops
    assert "Gave up" in log.failure_reason


def test_invalid_recipient_is_a_permanent_failure(db, gw):
    add_resident(db)
    gw.script(GatewayResult(False, error="Gateway rejected the message", temporary=False))
    run_daily_job(db, gw, today=TODAY)
    log = db.scalar(select(SmsLog))
    assert log.status == "failed" and log.permanent_failure and log.retry_count == 0


def test_unreachable_gateway_stops_the_pass_early(db, gw):
    add_resident(db, "A")
    add_resident(db, "B", "+919876543211")
    gw.script(GatewayResult(False, error="Gateway timed out", unreachable=True))
    run_daily_job(db, gw, today=TODAY)
    assert len(gw.sent) == 1            # second message not attempted this pass
    assert {l.status for l in db.scalars(select(SmsLog))} == {"failed", "pending"}


def test_old_occasion_is_cancelled_not_sent_late(db, gw):
    add_resident(db)
    gw.script(GatewayResult(False, error="HTTP 503"))
    run_daily_job(db, gw, today=TODAY)
    dispatch_pending(db, gw, today=TODAY + timedelta(days=1),
                     now=utcnow() + timedelta(days=1))
    assert db.scalar(select(SmsLog)).status == "cancelled"


def test_admin_retry_resend_and_cancel(db, gw):
    add_resident(db)
    gw.script(GatewayResult(False, error="Gateway rejected", temporary=False))
    run_daily_job(db, gw, today=TODAY)
    log = db.scalar(select(SmsLog))
    assert retry_log(db, gw, log.log_id).status == "submitted"
    copy = resend_log(db, gw, log.log_id)
    assert copy.message_type == "manual_resend" and copy.log_id != log.log_id and len(gw.sent) == 3
    with pytest.raises(ValueError):
        cancel_log(db, log.log_id)


def test_delivery_reports_update_status(db, gw):
    add_resident(db)
    run_daily_job(db, gw, today=TODAY)
    gw.statuses["m1"] = StatusResult("delivered")
    poll_delivery(db, gw)
    log = db.scalar(select(SmsLog))
    assert log.status == "delivered" and log.delivered_at


# ---- CSV import ---------------------------------------------------------------------
def test_csv_import_with_bad_rows(db):
    csv_text = ("name,mobile,house,consent,birthday,anniversary\n"
                "Ravi Kumar,9876543210,A-12,yes,14-03,02/11/2010\n"
                "Bad Number,123,B-1,yes,01-01,\n"
                "Bad Date,9876543211,B-2,no,31-02,\n")
    result = import_residents_csv(db, csv_text)
    assert result["created"] == 1 and len(result["errors"]) == 2
    ravi = db.scalar(select(Resident))
    assert ravi.consent_status and len(ravi.occasions) == 2
    assert import_residents_csv(db, csv_text)["skipped_existing"] == 1   # re-import is safe
