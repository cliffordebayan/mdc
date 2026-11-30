import datetime
import sys
from contextlib import contextmanager

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from base.backends import logger


def _activity_clock_in_datetime(activity):
    """Return the activity's clock-in as an aware datetime, or None."""
    value = getattr(activity, "in_datetime", None)
    clock_in_date = getattr(activity, "clock_in_date", None)
    clock_in = getattr(activity, "clock_in", None)
    if value is None and clock_in_date and clock_in:
        value = datetime.datetime.combine(clock_in_date, clock_in)
    if value is None:
        return None
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone=timezone.get_current_timezone())
    return value


# Arbitrary constant key for the Postgres advisory lock that keeps the
# auto-checkout job to one gunicorn worker at a time.
AUTO_CHECKOUT_LOCK_KEY = 72_410_001


@contextmanager
def _auto_checkout_lock():
    """
    Yield True when this process holds the auto-checkout lock.

    Every gunicorn worker starts its own scheduler, so without this the job
    runs once per worker every minute. Non-Postgres databases (tests on
    SQLite) always get the lock.
    """
    if connection.vendor != "postgresql":
        yield True
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [AUTO_CHECKOUT_LOCK_KEY])
        acquired = bool(cursor.fetchone()[0])
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_unlock(%s)", [AUTO_CHECKOUT_LOCK_KEY]
                )


def auto_checkout_attendance():
    """
    Close open attendance activities after their configured automatic checkout
    time. This runs in the scheduler so normal page requests never perform the
    attendance-wide scan.

    Starts from the (few) open activities and looks up their schedule, rather
    than scanning every open activity once per auto-punch schedule.
    """
    with _auto_checkout_lock() as acquired:
        if not acquired:
            return
        _auto_checkout_open_activities()


def _auto_checkout_open_activities():
    from attendance.methods.utils import Request
    from attendance.models import Attendance, AttendanceActivity
    from attendance.views.clock_in_out import clock_out
    from base.models import EmployeeShiftSchedule

    current_time = timezone.localtime(timezone.now())
    schedules = {
        (schedule.shift_id_id, schedule.day_id): schedule
        for schedule in EmployeeShiftSchedule.objects.filter(
            is_auto_punch_out_enabled=True,
            auto_punch_out_time__isnull=False,
        ).select_related("day", "shift_id")
    }
    if not schedules:
        return

    activity_ids = list(
        AttendanceActivity.objects.filter(
            clock_out_date__isnull=True,
            clock_out__isnull=True,
            shift_day__isnull=False,
        )
        .order_by("-created_at")
        .values_list("pk", flat=True)
    )

    for activity_id in activity_ids:
        try:
            with transaction.atomic():
                # Re-read and lock the activity before acting on it. This
                # makes overlapping scheduler processes safe: a process
                # that waits for the lock will see the activity as closed
                # and skip it.
                activity = (
                    AttendanceActivity.objects.select_for_update(of=("self",))
                    .select_related("employee_id", "employee_id__employee_user_id")
                    .filter(
                        pk=activity_id,
                        clock_out_date__isnull=True,
                        clock_out__isnull=True,
                    )
                    .order_by("pk")
                    .first()
                )
                if not activity:
                    continue

                # Same match as before: an open attendance on the activity's
                # date and day whose shift has an auto-punch schedule for it.
                shift_schedule = None
                attendance = None
                for candidate in (
                    Attendance.objects.select_for_update(of=("self",))
                    .filter(
                        employee_id=activity.employee_id,
                        attendance_clock_out__isnull=True,
                        attendance_clock_out_date__isnull=True,
                        attendance_day_id=activity.shift_day_id,
                        attendance_date=activity.attendance_date,
                    )
                    .order_by("pk")
                ):
                    shift_schedule = schedules.get(
                        (candidate.shift_id_id, activity.shift_day_id)
                    )
                    if shift_schedule:
                        attendance = candidate
                        break

                if not attendance:
                    continue

                checkout_date = activity.attendance_date
                if shift_schedule.is_night_shift:
                    checkout_date += datetime.timedelta(days=1)

                checkout_at = timezone.make_aware(
                    datetime.datetime.combine(
                        checkout_date,
                        shift_schedule.auto_punch_out_time,
                    ),
                    timezone=timezone.get_current_timezone(),
                )

                if checkout_at >= current_time:
                    continue

                clock_in_at = _activity_clock_in_datetime(activity)
                if clock_in_at and checkout_at <= clock_in_at:
                    # Never stamp a clock-out earlier than the clock-in
                    # (happens when the activity's attendance date is
                    # behind its real clock-in date).
                    logger.warning(
                        "Skipped automatic checkout for activity %s: "
                        "checkout %s is not after clock-in %s",
                        activity.pk,
                        checkout_at,
                        clock_in_at,
                    )
                    continue

                clock_out(
                    Request(
                        user=attendance.employee_id.employee_user_id,
                        date=checkout_date,
                        time=shift_schedule.auto_punch_out_time,
                        datetime=checkout_at,
                        is_auto_punch_out=True,
                    )
                )
        except Exception as error:
            logger.exception(
                "Automatic attendance checkout failed for activity %s: %s",
                activity_id,
                error,
            )


def create_work_record():
    from attendance.models import WorkRecords
    from employee.models import Employee

    current_date = datetime.datetime.today().date()
    work_records = WorkRecords.objects.filter(date=current_date).values_list(
        "employee_id", flat=True
    )
    employees = Employee.objects.exclude(id__in=work_records)
    records_to_create = []

    for employee in employees:
        try:
            joining_date = employee.employee_work_info.date_joining
            if not joining_date or current_date < joining_date:
                continue

            shift_schedule = employee.get_shift_schedule()
            if shift_schedule is None:
                continue

            shift = employee.get_shift()
            record = WorkRecords(
                employee_id=employee,
                date=current_date,
                work_record_type="DFT",
                shift_id=shift,
                message="",
            )
            records_to_create.append(record)
        except Exception as e:
            logger.error(f"Error preparing work record for {employee}: {e}")

    if records_to_create:
        try:
            WorkRecords.objects.bulk_create(records_to_create)
            print(f"Created {len(records_to_create)} work records for {current_date}.")
        except Exception as e:
            logger.error(f"Failed to bulk create work records: {e}")
    else:
        print(f"No new work records to create for {current_date}.")


if not any(
    cmd in sys.argv
    for cmd in ["makemigrations", "migrate", "compilemessages", "flush", "shell", "test"]
):
    """
    Initializes and starts background tasks using APScheduler when the server is running.
    """
    scheduler = BackgroundScheduler(timezone=pytz.timezone(settings.TIME_ZONE))

    scheduler.add_job(
        create_work_record, "interval", minutes=30, misfire_grace_time=3600 * 3
    )
    scheduler.add_job(
        auto_checkout_attendance,
        "interval",
        minutes=1,
        id="auto_checkout_attendance",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        create_work_record,
        "cron",
        hour=0,
        minute=30,
        misfire_grace_time=3600 * 9,
        id="create_daily_work_record",
        replace_existing=True,
    )

    scheduler.start()
