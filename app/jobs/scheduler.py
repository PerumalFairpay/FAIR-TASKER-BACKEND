from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from app.jobs.attendance_jobs import (
    generate_daily_attendance_records,
    generate_today_preplanned_records,
    generate_night_shift_attendance_records,
    process_uncompensated_permissions
)
from app.services.api.wfh_request import WFHRequestService
from app.services.attendance_reminder_service import AttendanceReminderService
from app.services.vector_store import vector_store_service
import logging

logger = logging.getLogger(__name__)

# Global scheduler instance
scheduler = None

def init_scheduler():
    """
    Initialize and start the background job scheduler.
    This should be called once when the application starts.
    """
    global scheduler
    
    if scheduler is not None:
        logger.warning("Scheduler already initialized")
        return scheduler
    
    logger.info("Initializing background job scheduler")
    
    # Create AsyncIOScheduler for non-blocking execution
    scheduler = AsyncIOScheduler()
    
    # 1. Morning Job: Generate Pre-planned Attendance (Leaves & Holidays)
    # Runs at 06:35 PM UTC (12:05 AM IST)
    scheduler.add_job(
        generate_today_preplanned_records,
        trigger=CronTrigger(hour=18, minute=35),
        id="daily_preplanned_attendance",
        name="Generate Pre-planned Attendance (Leaves/Holidays)",
        replace_existing=True
    )
    
    # 2. Night Job: Generate Full Attendance (Absences)
    # Runs at 06:27 PM UTC (11:57 PM IST)
    scheduler.add_job(
        generate_daily_attendance_records,
        trigger=CronTrigger(hour=18, minute=27),
        id="daily_full_attendance",
        name="Generate Daily Attendance Records (Absences)",
        replace_existing=True
    )
    
    # 3. Night Shift Job: Generate Full Attendance for Night Shift (Mark Absent for Previous Night)
    # Runs at 02:30 AM UTC (08:00 AM IST)
    scheduler.add_job(
        generate_night_shift_attendance_records,
        trigger=CronTrigger(hour=2, minute=30),
        id="night_shift_full_attendance",
        name="Generate Night Shift Attendance (Absences)",
        replace_existing=True
    )
    
    # 4. Monthly Job: Process Uncompensated Permissions
    # Runs on the 1st of every month at 01:00 AM UTC (06:30 AM IST)
    scheduler.add_job(
        process_uncompensated_permissions,
        trigger=CronTrigger(day=1, hour=1, minute=0),
        id="process_uncompensated_permissions",
        name="Convert Uncompensated Permissions to LOP",
        replace_existing=True
    )

    # 5. Daily Job: Revert Expired Temporary Work From Home (WFH)
    # Runs daily at 18:31 UTC (00:01 AM IST, midnight)
    scheduler.add_job(
        WFHRequestService.revert_expired_wfh_requests,
        trigger=CronTrigger(hour=18, minute=31),
        id="revert_expired_wfh_requests",
        name="Revert Expired Temporary WFH Work Mode",
        replace_existing=True
    )

    # 6. Interval Job: Attendance & Shift Push Reminders (every 5 minutes)
    scheduler.add_job(
        AttendanceReminderService.run_reminders,
        trigger=IntervalTrigger(minutes=5),
        id="attendance_shift_reminders",
        name="Attendance & Shift Push Reminders",
        replace_existing=True
    )

    # 7. Daily Job: Qdrant Keep-Alive Ping (every 24 hours at 03:00 AM UTC)
    scheduler.add_job(
        vector_store_service.ping,
        trigger=CronTrigger(hour=3, minute=0),
        id="qdrant_keep_alive",
        name="Qdrant Cluster Keep-Alive Ping",
        replace_existing=True
    )
    
    logger.info("Scheduled all jobs successfully")
    
    # Start the scheduler
    scheduler.start()
    logger.info("Background job scheduler started successfully")
    
    return scheduler


def shutdown_scheduler():
    """
    Gracefully shutdown the scheduler.
    This should be called when the application is shutting down.
    """
    global scheduler
    
    if scheduler is not None:
        logger.info("Shutting down background job scheduler")
        scheduler.shutdown(wait=True)
        scheduler = None
        logger.info("Scheduler shutdown complete")
    else:
        logger.warning("Scheduler not running, nothing to shutdown")


def get_scheduler():
    """
    Get the current scheduler instance.
    Returns None if scheduler is not initialized.
    """
    return scheduler
