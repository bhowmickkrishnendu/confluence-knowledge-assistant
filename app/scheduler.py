"""
app/scheduler.py
----------------
Runs the incremental reindex on a cron schedule using APScheduler.
The scheduler starts automatically when the FastAPI app starts.

Default schedule: every day at 2 AM (configurable via REINDEX_CRON in .env)

Cron format: minute hour day-of-month month day-of-week
  Examples:
    "0 2 * * *"     ->  2:00 AM every day
    "0 */6 * * *"   ->  every 6 hours
    "30 1 * * 1"    ->  1:30 AM every Monday
"""

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.config import settings
from app.logger import logger


_scheduler: BackgroundScheduler = None


def _run_incremental():
    """Wrapper called by the scheduler  -  catches all exceptions so the
    scheduler keeps running even if a single run fails."""
    from app.indexer import run_incremental_index
    try:
        logger.info("Scheduled incremental reindex starting...")
        result = run_incremental_index()
        logger.info(
            f"Scheduled reindex done  -  "
            f"{result.get('last_incremental_pages', 0)} pages updated"
        )
    except Exception as e:
        logger.error(f"Scheduled reindex error: {e}")


def start_scheduler():
    """Start the background scheduler. Called once at app startup."""
    global _scheduler

    if _scheduler and _scheduler.running:
        logger.warning("Scheduler already running  -  skipping")
        return

    _scheduler = BackgroundScheduler(timezone="UTC")

    # Parse the cron expression from config
    # Format: "minute hour day month day_of_week"
    parts = settings.reindex_cron.strip().split()
    if len(parts) != 5:
        logger.error(
            f"Invalid REINDEX_CRON '{settings.reindex_cron}'  -  "
            "must be 5-part cron expression. Using default: 0 2 * * *"
        )
        parts = ["0", "2", "*", "*", "*"]

    trigger = CronTrigger(
        minute      = parts[0],
        hour        = parts[1],
        day         = parts[2],
        month       = parts[3],
        day_of_week = parts[4],
        timezone    = "UTC",
    )

    _scheduler.add_job(
        _run_incremental,
        trigger  = trigger,
        id       = "incremental_reindex",
        name     = "Confluence Incremental Reindex",
        replace_existing = True,
        misfire_grace_time = 3600,   # if the job misses its time, run within 1 hour
    )

    _scheduler.start()
    logger.info(
        f"Scheduler started  -  incremental reindex cron: '{settings.reindex_cron}' UTC"
    )


def stop_scheduler():
    """Gracefully stop the scheduler. Called on app shutdown."""
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("Scheduler stopped")


def get_scheduler_status() -> dict:
    """Return current scheduler state for the /status endpoint."""
    global _scheduler
    if not _scheduler:
        return {"running": False, "jobs": []}

    jobs = []
    for job in _scheduler.get_jobs():
        next_run = job.next_run_time
        jobs.append({
            "id":       job.id,
            "name":     job.name,
            "next_run": next_run.isoformat() if next_run else None,
        })

    return {
        "running": _scheduler.running,
        "cron":    settings.reindex_cron,
        "jobs":    jobs,
    }
