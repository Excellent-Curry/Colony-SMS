"""Background scheduling (FR-06). Runs in its own thread, independent of web requests.

Jobs are rebuilt from the database settings at every start, so a restart resumes
automatically. If the server was down at the send time, a catch-up run fires on
startup; duplicate prevention makes extra runs harmless."""
from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from .gateway import get_gateway
from .models import SessionLocal
from .services import get_setting, load_settings, process_queue, run_daily_job

logger = logging.getLogger("colony_sms.scheduler")
scheduler = BackgroundScheduler(job_defaults={"coalesce": True, "max_instances": 1,
                                              "misfire_grace_time": 3600})
DAILY_JOB, QUEUE_JOB, CATCH_UP_JOB = "daily_greetings", "queue_worker", "catch_up"


def _daily_job() -> None:
    with SessionLocal() as db:
        if not load_settings(db).automation_enabled:
            logger.info("Automation is paused; daily run skipped")
            return
        summary = run_daily_job(db, get_gateway())
        logger.info("Daily run finished: %s", {k: v for k, v in summary.items() if k != "would_send"})


def _queue_job() -> None:
    with SessionLocal() as db:
        if load_settings(db).automation_enabled:
            process_queue(db, get_gateway())


def _daily_trigger(db) -> CronTrigger:
    cfg = load_settings(db)
    return CronTrigger(hour=cfg.send_time.hour, minute=cfg.send_time.minute,
                       timezone=ZoneInfo(cfg.timezone))


def start_scheduler() -> None:
    with SessionLocal() as db:
        scheduler.add_job(_daily_job, _daily_trigger(db), id=DAILY_JOB, replace_existing=True)
        scheduler.add_job(_queue_job, IntervalTrigger(minutes=5), id=QUEUE_JOB,
                          replace_existing=True)
        cfg = load_settings(db)
        now = datetime.now(ZoneInfo(cfg.timezone))
        missed = (cfg.automation_enabled and now.time() >= cfg.send_time
                  and get_setting(db, "last_run_date") != now.date().isoformat())
    scheduler.start()
    if missed:
        logger.info("Send time already passed today and nothing ran yet: catching up")
        scheduler.add_job(_daily_job, id=CATCH_UP_JOB, replace_existing=True)


def reschedule() -> None:
    """Apply a changed send time or timezone immediately."""
    if scheduler.running:
        with SessionLocal() as db:
            scheduler.reschedule_job(DAILY_JOB, trigger=_daily_trigger(db))


def stop_scheduler() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
