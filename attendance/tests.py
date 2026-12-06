import json
import io
import importlib
import shutil
import tempfile
import uuid
from contextlib import nullcontext
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

from django.core.signing import SignatureExpired
from django.core.management import call_command
from django.core.files.uploadedfile import SimpleUploadedFile
from django.contrib.auth.models import AnonymousUser, Permission, User
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.db import connection
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from django.urls import resolve, reverse
from django.urls.exceptions import Resolver404
from openpyxl import load_workbook
import pandas as pd
from PIL import Image

from attendance.filters import AttendanceActivityFilter
from attendance.forms import (
    AttendanceActivityExportForm,
    AttendanceActivityUpdateForm,
    AttendanceExportForm,
)
from attendance.export_jobs import create_export_job, file_path, update_job
from attendance.methods import utils as attendance_utils
from attendance.methods.shift_sync import synchronize_portal_shift_change
from employee.methods.shift_ownership import (
    ensure_employee_owned_shift,
    update_employee_shift_schedule,
)
from attendance.scheduler import auto_checkout_attendance
from attendance.models import (
    Attendance,
    AttendanceActivity,
    AttendanceLateComeEarlyOut,
    AttendanceOverTime,
    AttendancePortalShiftReason,
    AttendancePortalShiftContext,
    AttendancePortalShiftOverride,
    AttendanceScheduleOverride,
)
from attendance.views import clock_in_out as clock_in_out_views
from attendance.views.clock_in_out import (
    clock_in_attendance_and_activity,
    clock_out_attendance_and_activity,
)
from attendance.views.portal import (
    _activity_duration_seconds,
    _geofence_check,
    _get_portal_pin_reset_employee,
    _maybe_auto_checkout_employee,
    _make_portal_pin_reset_token,
    _portal_activity_total_seconds,
    _portal_break_policy,
    _portal_face_detection_required,
    _parse_portal_location,
    _portal_multi_punch_action_error,
    _portal_multi_punch_state_from_activities,
    _portal_effective_schedule,
    _portal_manager_email,
    _portal_shift_payload,
    _portal_schedule_context,
    _portal_worked_duration_metadata,
    _get_real_now_uncached,
    _send_portal_pin_reset_email,
    _send_portal_attendance_request_email,
    _send_portal_shift_change_email,
    _send_portal_shift_change_decision_email,
    attendance_request_create,
    attendance_history,
    employee_lookup,
    forgot_pin,
    public_activity_transition,
    public_clock_in,
    public_clock_out,
    portal_shift_schedule,
    portal_shift_change_approve,
    portal_shift_change_reject,
    reset_pin,
    synchronize_portal_attendance_shift,
    verify_pin,
)
from attendance.views.requests import approve_validate_attendance_request
from attendance.views import views as attendance_views
from attendance.views.views import (
    _attendance_activity_daily_export_value,
    _attendance_activity_export_columns,
    _attendance_activity_export_data,
    _attendance_activity_export_data_from_rows,
    _attendance_activity_export_row_value,
    _attendance_activity_payroll_group_daily_rows,
    _build_export_total_ranges,
    _delete_blocked_message,
    _insert_export_employee_separator_rows,
    _write_plain_export_frame,
    _payroll_group_export_selected_columns,
    _write_export_row_formulas,
    _write_export_totals_sheet,
    build_attendance_tab_context,
    build_daily_activity_rows,
    build_daily_attendance_rows,
    build_my_attendance_activity_meta,
)
from base.models import (
    Branch,
    Company,
    EmployeeShift,
    EmployeeShiftDay,
    EmployeeShiftSchedule,
    ShiftRequest,
    WorkType,
)
from employee.models import Employee, EmployeeWorkInformation
from horilla.horilla_middlewares import _thread_locals


def attach_session(request):
    middleware = SessionMiddleware(lambda req: HttpResponse())
    middleware.process_request(request)
    request._messages = FallbackStorage(request)
    request.user = getattr(request, "user", AnonymousUser())
    return request


class AttendanceClockTimezoneTests(SimpleTestCase):
    @override_settings(TIME_ZONE="Asia/Manila")
    @patch("attendance.views.clock_in_out.timezone.now")
    def test_current_timestamp_uses_configured_local_date(self, now_mock):
        utc_timestamp = timezone.make_aware(
            datetime(2026, 10, 7, 16, 30),
            timezone.get_fixed_timezone(0),
        )
        now_mock.return_value = utc_timestamp

        request = SimpleNamespace()

        self.assertEqual(
            clock_in_out_views._attendance_datetime_now(request),
            datetime(2026, 10, 8, 0, 30),
        )

    @override_settings(TIME_ZONE="Asia/Manila")
    def test_explicit_aware_timestamp_is_converted_to_configured_timezone(self):
        request = SimpleNamespace(
            datetime=timezone.make_aware(
                datetime(2026, 10, 7, 16, 30),
                timezone.get_fixed_timezone(0),
            )
        )

        self.assertEqual(
            clock_in_out_views._attendance_datetime_now(request),
            datetime(2026, 10, 8, 0, 30),
        )

    def test_explicit_naive_timestamp_remains_authoritative(self):
        request = SimpleNamespace(datetime=datetime(2026, 10, 7, 16, 30))

        self.assertEqual(
            clock_in_out_views._attendance_datetime_now(request),
            datetime(2026, 10, 7, 16, 30),
        )

    @override_settings(TIME_ZONE="Asia/Manila")
    @patch("attendance.views.portal._NTP_SERVERS", [])
    @patch("attendance.views.portal.timezone.now")
    def test_portal_ntp_fallback_uses_configured_local_date(self, now_mock):
        now_mock.return_value = timezone.make_aware(
            datetime(2026, 10, 12, 16, 30),
            timezone.get_fixed_timezone(0),
        )

        self.assertEqual(
            _get_real_now_uncached(),
            datetime(2026, 10, 13, 0, 30),
        )


class AttendanceActivitySearchFilterTests(TestCase):
    def setUp(self):
        _thread_locals.request = None
        unique_id = uuid.uuid4().hex[:8]
        self.target_employee = self._employee(
            unique_id,
            "target",
            employee_no="MDC-001",
            employee_first_name="Michelle",
            employee_middle_name="Anne",
            employee_last_name="Reyes",
        )
        self.email_only_employee = self._employee(
            unique_id,
            "email",
            employee_no="OPS-222",
            employee_first_name="Rina",
            employee_middle_name="Mae",
            employee_last_name="Cruz",
            email_prefix="michelle.lookup",
        )
        self.branch_only_employee = self._employee(
            unique_id,
            "branch",
            employee_no="OPS-333",
            employee_first_name="Paolo",
            employee_middle_name="Luis",
            employee_last_name="Garcia",
        )
        branch = Branch.objects.create(
            branch="North Hub",
            branch_code=f"NH{unique_id[:6]}",
            address="Sample Address",
            country="PH",
            state="NCR",
            city="Manila",
            zip="1000",
        )
        EmployeeWorkInformation.objects.filter(
            employee_id=self.branch_only_employee
        ).update(branch_id=branch)

        self.target_activity = self._activity(self.target_employee)
        self.email_only_activity = self._activity(self.email_only_employee)
        self.branch_only_activity = self._activity(
            self.branch_only_employee,
            gps_address="Activity Yard",
        )

    def _employee(self, unique_id, label, email_prefix=None, **kwargs):
        email_prefix = email_prefix or label
        return Employee.objects.create(
            email=f"{email_prefix}-{unique_id}@example.com",
            phone=f"0918{unique_id[:4]}{len(label):03}",
            gender="male",
            is_active=True,
            **kwargs,
        )

    def _activity(self, employee, **kwargs):
        defaults = {
            "employee_id": employee,
            "attendance_date": date(2026, 8, 28),
            "clock_in_date": date(2026, 8, 28),
            "clock_in": time(8, 0),
            "activity_type": "work",
        }
        defaults.update(kwargs)
        return AttendanceActivity.objects.create(**defaults)

    def _search_ids(self, value):
        return set(
            AttendanceActivityFilter(
                {"search": value},
                queryset=AttendanceActivity.objects.all(),
            ).qs.values_list("id", flat=True)
        )

    def test_search_finds_activity_by_employee_number_and_name_parts(self):
        for value in ["MDC-00", "Michelle", "Anne", "Reyes"]:
            with self.subTest(value=value):
                self.assertIn(self.target_activity.id, self._search_ids(value))

    def test_search_matches_all_tokens_against_employee_number_or_name(self):
        self.assertIn(self.target_activity.id, self._search_ids("MDC Michelle"))
        self.assertIn(self.target_activity.id, self._search_ids("mic rey"))
        self.assertNotIn(self.target_activity.id, self._search_ids("Michelle Cruz"))

    def test_search_ignores_email_activity_fields_and_branch(self):
        self.assertNotIn(self.email_only_activity.id, self._search_ids("lookup"))
        self.assertNotIn(self.branch_only_activity.id, self._search_ids("Activity"))
        self.assertNotIn(self.branch_only_activity.id, self._search_ids("North"))


class ClockOutAttendanceAndActivityTests(SimpleTestCase):
    def _setup_clock_out_mocks(self):
        employee = MagicMock()
        today = date(2026, 4, 10)
        out_dt = datetime(2026, 4, 10, 17, 0, 0)

        attendance_activity = MagicMock()
        attendance_activity.attendance_date = today

        first_activity = MagicMock()
        second_activity = MagicMock()

        activities_qs = MagicMock()
        open_qs = MagicMock()
        open_qs.exists.return_value = True
        open_qs.last.return_value = attendance_activity

        activities_qs.filter.side_effect = lambda **kwargs: (
            open_qs if kwargs == {"clock_out__isnull": True} else [first_activity, second_activity]
        )

        attendance = MagicMock()
        attendance_qs = MagicMock()
        attendance_qs.order_by.return_value = [attendance]

        return {
            "employee": employee,
            "today": today,
            "out_dt": out_dt,
            "attendance": attendance,
            "open_activity": attendance_activity,
            "activities_qs": activities_qs,
            "attendance_qs": attendance_qs,
            "first_activity": first_activity,
            "second_activity": second_activity,
        }

    @patch("attendance.views.clock_in_out.attendance_validate", return_value=True)
    @patch("attendance.views.clock_in_out.overtime_calculation", return_value="00:00")
    @patch("attendance.views.clock_in_out.calculate_worked_hours", return_value="08:00")
    @patch("attendance.views.clock_in_out.Attendance")
    @patch("attendance.views.clock_in_out.AttendanceActivity")
    def test_clock_out_auto_validate_true_keeps_existing_behavior(
        self,
        attendance_activity_model,
        attendance_model,
        _calculate_worked_hours_mock,
        _overtime_mock,
        attendance_validate_mock,
    ):
        ctx = self._setup_clock_out_mocks()
        attendance_activity_model.objects.filter.return_value.order_by.return_value = ctx["activities_qs"]
        attendance_model.objects.filter.return_value = ctx["attendance_qs"]

        result = clock_out_attendance_and_activity(
            employee=ctx["employee"],
            date_today=ctx["today"],
            now="17:00",
            out_datetime=ctx["out_dt"],
            auto_validate=True,
        )

        self.assertEqual(result, ctx["attendance"])
        attendance_validate_mock.assert_called_once_with(ctx["attendance"])
        self.assertTrue(ctx["attendance"].attendance_validated)
        self.assertFalse(ctx["attendance"]._skip_auto_approve_overtime)
        self.assertFalse(ctx["open_activity"].is_auto_punch_out)

    @patch("attendance.views.clock_in_out.attendance_validate", return_value=True)
    @patch("attendance.views.clock_in_out.overtime_calculation", return_value="00:00")
    @patch("attendance.views.clock_in_out.calculate_worked_hours", return_value="08:00")
    @patch("attendance.views.clock_in_out.Attendance")
    @patch("attendance.views.clock_in_out.AttendanceActivity")
    def test_clock_out_marks_automatic_punch_out_on_activity(
        self,
        attendance_activity_model,
        attendance_model,
        _calculate_worked_hours_mock,
        _overtime_mock,
        _attendance_validate_mock,
    ):
        ctx = self._setup_clock_out_mocks()
        attendance_activity_model.objects.filter.return_value.order_by.return_value = ctx[
            "activities_qs"
        ]
        attendance_model.objects.filter.return_value = ctx["attendance_qs"]

        result = clock_out_attendance_and_activity(
            employee=ctx["employee"],
            date_today=ctx["today"],
            now="17:00",
            out_datetime=ctx["out_dt"],
            is_auto_punch_out=True,
        )

        self.assertEqual(result, ctx["attendance"])
        self.assertTrue(ctx["open_activity"].is_auto_punch_out)

    @patch("attendance.views.clock_in_out.attendance_validate")
    @patch("attendance.views.clock_in_out.overtime_calculation", return_value="00:00")
    @patch("attendance.views.clock_in_out.calculate_worked_hours", return_value="08:00")
    @patch("attendance.views.clock_in_out.Attendance")
    @patch("attendance.views.clock_in_out.AttendanceActivity")
    def test_clock_out_auto_validate_false_forces_not_validated(
        self,
        attendance_activity_model,
        attendance_model,
        _calculate_worked_hours_mock,
        _overtime_mock,
        attendance_validate_mock,
    ):
        ctx = self._setup_clock_out_mocks()
        attendance_activity_model.objects.filter.return_value.order_by.return_value = ctx["activities_qs"]
        attendance_model.objects.filter.return_value = ctx["attendance_qs"]

        result = clock_out_attendance_and_activity(
            employee=ctx["employee"],
            date_today=ctx["today"],
            now="17:00",
            out_datetime=ctx["out_dt"],
            auto_validate=False,
        )

        self.assertEqual(result, ctx["attendance"])
        attendance_validate_mock.assert_not_called()
        self.assertFalse(ctx["attendance"].attendance_validated)
        self.assertFalse(ctx["attendance"]._skip_auto_approve_overtime)

    @patch("attendance.views.clock_in_out.attendance_validate", return_value=True)
    @patch("attendance.views.clock_in_out.overtime_calculation", return_value="01:00")
    @patch("attendance.views.clock_in_out.calculate_worked_hours", return_value="09:00")
    @patch("attendance.views.clock_in_out.Attendance")
    @patch("attendance.views.clock_in_out.AttendanceActivity")
    def test_clock_out_can_skip_overtime_auto_approval(
        self,
        attendance_activity_model,
        attendance_model,
        _calculate_worked_hours_mock,
        _overtime_mock,
        _attendance_validate_mock,
    ):
        ctx = self._setup_clock_out_mocks()
        attendance_activity_model.objects.filter.return_value.order_by.return_value = ctx["activities_qs"]
        attendance_model.objects.filter.return_value = ctx["attendance_qs"]

        result = clock_out_attendance_and_activity(
            employee=ctx["employee"],
            date_today=ctx["today"],
            now="17:00",
            out_datetime=ctx["out_dt"],
            auto_validate=True,
            auto_approve_overtime=False,
        )

        self.assertEqual(result, ctx["attendance"])
        self.assertTrue(ctx["attendance"].attendance_validated)
        self.assertTrue(ctx["attendance"]._skip_auto_approve_overtime)


class AttendanceOvertimeAutoApprovalTests(SimpleTestCase):
    def _attendance_with_overtime(self):
        attendance = Attendance()
        attendance.is_validate_request = False
        attendance.overtime_second = attendance_utils.strtime_seconds("01:00")
        attendance.attendance_overtime_approve = False
        return attendance

    def _auto_approval_condition(self):
        return SimpleNamespace(
            auto_approve_ot=True,
            minimum_overtime_to_approve="00:30",
            overtime_cutoff=None,
        )

    @patch("attendance.models.AttendanceValidationCondition.objects.first")
    def test_overtime_auto_approval_runs_by_default(self, condition_mock):
        attendance = self._attendance_with_overtime()
        condition_mock.return_value = self._auto_approval_condition()

        attendance.handle_overtime_conditions()

        self.assertTrue(attendance.attendance_overtime_approve)

    @patch("attendance.models.AttendanceValidationCondition.objects.first")
    def test_overtime_auto_approval_can_be_skipped_per_save(self, condition_mock):
        attendance = self._attendance_with_overtime()
        attendance._skip_auto_approve_overtime = True
        condition_mock.return_value = self._auto_approval_condition()

        attendance.handle_overtime_conditions()

        self.assertFalse(attendance.attendance_overtime_approve)


class SharedAttendanceRecalculationTests(SimpleTestCase):
    class FakeAttendanceQuerySet(list):
        def select_related(self, *args):
            return self

        def iterator(self):
            return iter(self)

    class FakeActivityQuerySet(list):
        def order_by(self, *args):
            return self

        def first(self):
            return self[0] if self else None

        def last(self):
            return self[-1] if self else None

        def exists(self):
            return bool(self)

        def filter(self, **kwargs):
            if kwargs == {"clock_out__isnull": False}:
                return SharedAttendanceRecalculationTests.FakeActivityQuerySet(
                    [activity for activity in self if activity.clock_out is not None]
                )
            return self

    @patch("attendance.models.AttendanceActivity")
    def test_calculate_worked_hours_uses_closed_work_activities_only(
        self, activity_model
    ):
        employee = SimpleNamespace(id=1)
        attendance_date = date(2026, 4, 10)
        activity_model.objects.filter.return_value = [
            SimpleNamespace(
                clock_in_date=attendance_date,
                clock_in=time(8, 0),
                clock_out_date=attendance_date,
                clock_out=time(12, 0),
            ),
            SimpleNamespace(
                clock_in_date=attendance_date,
                clock_in=time(13, 0),
                clock_out_date=attendance_date,
                clock_out=time(17, 0),
            ),
        ]

        worked_hours = attendance_utils.calculate_worked_hours(
            employee, attendance_date
        )

        self.assertEqual(worked_hours, "08:00")
        activity_model.objects.filter.assert_called_once_with(
            employee_id=employee,
            attendance_date=attendance_date,
            activity_type="work",
            clock_out__isnull=False,
        )

    @patch("attendance.methods.utils.attendance_day_checking", return_value="08:00")
    @patch("attendance.methods.utils.shift_schedule_with_weekday_fallback")
    @patch("base.context_processors.enable_late_come_early_out_tracking")
    @patch("attendance.models.AttendanceLateComeEarlyOut")
    @patch("attendance.models.AttendanceActivity")
    @patch("attendance.models.Attendance")
    def test_recalculate_attendance_for_shift_refreshes_hours_and_late_early(
        self,
        attendance_model,
        activity_model,
        late_early_model,
        tracking_setting,
        schedule_fallback,
        _attendance_day_checking,
    ):
        shift = SimpleNamespace(id=1)
        employee = SimpleNamespace(id=10)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            employee_id=employee,
            attendance_date=attendance_date,
            attendance_day=SimpleNamespace(day="friday"),
            shift_id=shift,
            attendance_clock_in=None,
            attendance_clock_in_date=None,
            attendance_clock_out=None,
            attendance_clock_out_date=None,
            minimum_hour="00:00",
            attendance_worked_hour="00:00",
            attendance_validated=True,
            attendance_overtime_approve=False,
            attendance_overtime="00:00",
            at_work_second=None,
            overtime_second=None,
            approved_overtime_second=0,
            save=MagicMock(),
        )
        work_activities = self.FakeActivityQuerySet(
            [
                SimpleNamespace(
                    clock_in_date=attendance_date,
                    clock_in=time(9, 30),
                    clock_out_date=attendance_date,
                    clock_out=time(12, 0),
                ),
                SimpleNamespace(
                    clock_in_date=attendance_date,
                    clock_in=time(13, 0),
                    clock_out_date=attendance_date,
                    clock_out=time(16, 0),
                ),
                SimpleNamespace(
                    clock_in_date=attendance_date,
                    clock_in=time(23, 53),
                    clock_out_date=None,
                    clock_out=None,
                ),
            ]
        )
        duration_activities = [
            SimpleNamespace(
                clock_in_date=attendance_date,
                clock_in=time(9, 30),
                clock_out_date=attendance_date,
                clock_out=time(12, 0),
            ),
            SimpleNamespace(
                clock_in_date=attendance_date,
                clock_in=time(13, 0),
                clock_out_date=attendance_date,
                clock_out=time(16, 0),
            ),
        ]
        schedule = SimpleNamespace(
            minimum_working_hour="08:00",
            start_time=time(8, 0),
            end_time=time(17, 0),
        )
        attendance_model.objects.filter.return_value = self.FakeAttendanceQuerySet(
            [attendance]
        )
        schedule_fallback.return_value = schedule
        tracking_setting.return_value = {"tracking": True}
        delete_qs = MagicMock()
        late_early_model.objects.filter.return_value = delete_qs

        def activity_filter(**kwargs):
            if kwargs.get("clock_out__isnull") is False:
                return duration_activities
            return work_activities

        activity_model.objects.filter.side_effect = activity_filter

        count = attendance_utils.recalculate_attendance_for_shift(shift)

        self.assertEqual(count, 1)
        self.assertEqual(attendance.minimum_hour, "08:00")
        self.assertEqual(attendance.attendance_worked_hour, "05:30")
        self.assertEqual(attendance.attendance_clock_in, time(9, 30))
        self.assertEqual(attendance.attendance_clock_out, time(23, 53))
        self.assertEqual(attendance.attendance_clock_out_date, attendance_date)
        self.assertTrue(attendance.attendance_validated)
        self.assertEqual(attendance.attendance_overtime, "00:00")
        self.assertEqual(attendance.at_work_second, 19800)
        self.assertEqual(attendance.overtime_second, 0)
        delete_qs.delete.assert_called_once()
        created_types = {
            call.kwargs["type"]
            for call in late_early_model.objects.get_or_create.call_args_list
        }
        self.assertEqual(created_types, {"late_come", "early_out"})
        attendance.save.assert_called_once()

    @patch("attendance.methods.utils.attendance_day_checking", return_value="06:00")
    @patch("attendance.methods.utils.shift_schedule_with_weekday_fallback")
    @patch("base.context_processors.enable_late_come_early_out_tracking")
    @patch("attendance.models.AttendanceLateComeEarlyOut")
    @patch("attendance.models.AttendanceActivity")
    @patch("attendance.models.Attendance")
    def test_recalculate_attendance_without_work_activities_preserves_worked_hours(
        self,
        attendance_model,
        activity_model,
        _late_early_model,
        tracking_setting,
        schedule_fallback,
        _attendance_day_checking,
    ):
        shift = SimpleNamespace(id=1)
        attendance = SimpleNamespace(
            employee_id=SimpleNamespace(id=10),
            attendance_date=date(2026, 4, 10),
            attendance_day=SimpleNamespace(day="friday"),
            shift_id=shift,
            attendance_clock_in=time(8, 0),
            attendance_clock_in_date=date(2026, 4, 10),
            attendance_clock_out=time(17, 0),
            attendance_clock_out_date=date(2026, 4, 10),
            minimum_hour="08:00",
            attendance_worked_hour="09:00",
            attendance_validated=True,
            attendance_overtime_approve=True,
            attendance_overtime="01:00",
            at_work_second=32400,
            overtime_second=3600,
            approved_overtime_second=3600,
            save=MagicMock(),
        )
        attendance_model.objects.filter.return_value = self.FakeAttendanceQuerySet(
            [attendance]
        )
        activity_model.objects.filter.return_value = self.FakeActivityQuerySet([])
        schedule_fallback.return_value = SimpleNamespace(
            minimum_working_hour="06:00",
            start_time=time(8, 0),
            end_time=time(14, 0),
        )
        tracking_setting.return_value = {"tracking": False}

        count = attendance_utils.recalculate_attendance_for_shift(shift)

        self.assertEqual(count, 1)
        self.assertEqual(attendance.attendance_worked_hour, "09:00")
        self.assertEqual(attendance.minimum_hour, "06:00")
        self.assertEqual(attendance.attendance_overtime, "00:00")
        self.assertTrue(attendance.attendance_validated)
        self.assertTrue(attendance.attendance_overtime_approve)
        self.assertEqual(attendance.approved_overtime_second, 0)
        attendance.save.assert_called_once()


class ShiftScheduleAttendanceRecalculationModelTests(TestCase):
    def setUp(self):
        self.shift_day, _created = EmployeeShiftDay.objects.get_or_create(day="monday")
        self.shift = EmployeeShift.objects.create(
            employee_shift="Recalc Regular",
            weekly_full_time="40:00",
            full_time="200:00",
        )
        self.schedule = EmployeeShiftSchedule.objects.create(
            day=self.shift_day,
            shift_id=self.shift,
            minimum_working_hour="06:00",
            start_time=time(8, 0),
            end_time=time(14, 0),
        )
        self.employee = Employee.objects.create(
            employee_first_name="Recalc",
            employee_last_name="User",
            email="recalc-user@example.com",
            phone="09170000001",
            gender="male",
            is_active=True,
        )

    @patch("base.context_processors.enable_late_come_early_out_tracking")
    def test_recalculate_persists_latest_open_clock_in_as_effective_clock_out(
        self, tracking_setting
    ):
        tracking_setting.return_value = {"tracking": False}
        attendance_date = date(2026, 6, 1)
        attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=attendance_date,
            shift_id=self.shift,
            attendance_day=self.shift_day,
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(8, 0),
            minimum_hour="06:00",
        )
        AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=attendance_date,
            shift_day=self.shift_day,
            clock_in_date=attendance_date,
            clock_in=time(8, 0),
            clock_out_date=attendance_date,
            clock_out=time(17, 33),
            activity_type="work",
        )
        open_activity = AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=attendance_date,
            shift_day=self.shift_day,
            clock_in_date=attendance_date,
            clock_in=time(23, 53),
            activity_type="work",
        )

        count = attendance_utils.recalculate_attendance_for_shift(self.shift)

        self.assertEqual(count, 1)
        attendance.refresh_from_db()
        open_activity.refresh_from_db()
        self.assertEqual(attendance.attendance_clock_in, time(8, 0))
        self.assertEqual(attendance.attendance_clock_out, time(23, 53))
        self.assertEqual(attendance.attendance_clock_out_date, attendance_date)
        self.assertIsNone(open_activity.clock_out)

    @patch("attendance.views.clock_in_out.attendance_validate", return_value=True)
    @patch("attendance.views.clock_in_out.overtime_calculation", return_value="00:00")
    @patch("attendance.views.clock_in_out.calculate_worked_hours", return_value="09:00")
    def test_real_clock_out_closes_latest_open_activity(
        self, _worked_hours, _overtime, _validate
    ):
        attendance_date = date(2026, 6, 1)
        attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=attendance_date,
            shift_id=self.shift,
            attendance_day=self.shift_day,
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(23, 53),
            minimum_hour="06:00",
        )
        AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=attendance_date,
            shift_day=self.shift_day,
            clock_in_date=attendance_date,
            clock_in=time(8, 0),
            clock_out_date=attendance_date,
            clock_out=time(17, 33),
            activity_type="work",
        )
        open_activity = AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=attendance_date,
            shift_day=self.shift_day,
            clock_in_date=attendance_date,
            clock_in=time(23, 53),
            activity_type="work",
        )

        result = clock_out_attendance_and_activity(
            employee=self.employee,
            date_today=attendance_date,
            now="23:59",
            out_datetime=datetime(2026, 6, 1, 23, 59),
        )

        self.assertEqual(result.pk, attendance.pk)
        open_activity.refresh_from_db()
        attendance.refresh_from_db()
        self.assertEqual(open_activity.clock_out, time(23, 59))
        self.assertEqual(open_activity.clock_out_date, attendance_date)
        self.assertEqual(attendance.attendance_clock_out, time(23, 59))

    @patch("base.context_processors.enable_late_come_early_out_tracking")
    def test_recalculate_rebuilds_approved_overtime_account_with_null_old_seconds(
        self, tracking_setting
    ):
        tracking_setting.return_value = {"tracking": False}
        attendance_date = date(2026, 6, 1)
        attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=attendance_date,
            shift_id=self.shift,
            attendance_day=self.shift_day,
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(17, 0),
            attendance_worked_hour="09:00",
            minimum_hour="08:00",
            attendance_validated=True,
            attendance_overtime_approve=True,
        )
        Attendance.objects.filter(pk=attendance.pk).update(
            at_work_second=None,
            overtime_second=None,
            approved_overtime_second=3600,
            attendance_overtime="01:00",
        )
        AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=attendance_date,
            shift_day=self.shift_day,
            clock_in_date=attendance_date,
            clock_in=time(9, 0),
            clock_out_date=attendance_date,
            clock_out=time(18, 0),
            activity_type="work",
        )

        count = attendance_utils.recalculate_attendance_for_shift(self.shift)

        self.assertEqual(count, 1)
        attendance.refresh_from_db()
        self.assertTrue(attendance.attendance_validated)
        self.assertTrue(attendance.attendance_overtime_approve)
        self.assertEqual(attendance.minimum_hour, "06:00")
        self.assertEqual(attendance.attendance_worked_hour, "09:00")
        self.assertEqual(attendance.attendance_overtime, "04:00")
        self.assertEqual(attendance.at_work_second, 32400)
        self.assertEqual(attendance.overtime_second, 14400)
        self.assertEqual(attendance.approved_overtime_second, 14400)
        overtime_account = AttendanceOverTime.objects.get(
            employee_id=self.employee,
            month="june",
            year=2026,
        )
        self.assertEqual(overtime_account.worked_hours, "06:00")
        self.assertEqual(overtime_account.pending_hours, "00:00")
        self.assertEqual(overtime_account.overtime, "04:00")
        self.assertEqual(overtime_account.overtime_second, 14400)


class LateComeEarlyOutScheduleTests(SimpleTestCase):
    @patch("attendance.methods.utils.EmployeeShiftSchedule")
    def test_shift_schedule_today_uses_weekday_fallback(self, schedule_model):
        saturday = EmployeeShiftDay(id=6, day="saturday")
        shift = EmployeeShift(id=1, employee_shift="Morning")
        exact_qs = MagicMock()
        exact_qs.first.return_value = None
        fallback_qs = MagicMock()
        fallback_qs.first.return_value = SimpleNamespace(
            minimum_working_hour="08:00",
            start_time=time(8, 0),
            end_time=time(17, 0),
        )
        schedule_model.objects.filter.side_effect = [exact_qs, fallback_qs]

        self.assertEqual(
            attendance_utils.shift_schedule_today(saturday, shift),
            ("08:00", 28800, 61200),
        )

    @patch("attendance.views.clock_in_out.GraceTime")
    @patch("attendance.views.clock_in_out.enable_late_come_early_out_tracking")
    @patch("attendance.views.clock_in_out.late_come_create")
    def test_late_come_uses_attendance_clock_time(
        self, late_come_create, tracking, grace_time
    ):
        tracking.return_value = {"tracking": True}
        grace_time.objects.filter.return_value.exists.return_value = False
        attendance = SimpleNamespace(attendance_clock_in=time(10, 0))

        clock_in_out_views.late_come(
            attendance=attendance,
            start_time=attendance_utils.strtime_seconds("09:00"),
            end_time=attendance_utils.strtime_seconds("17:00"),
            shift=None,
        )

        late_come_create.assert_called_once_with(attendance)

    @patch("attendance.views.clock_in_out.GraceTime")
    @patch("attendance.views.clock_in_out.enable_late_come_early_out_tracking")
    @patch("attendance.views.clock_in_out.early_out_create")
    def test_early_out_uses_attendance_clock_time(
        self, early_out_create, tracking, grace_time
    ):
        tracking.return_value = {"tracking": True}
        grace_time.objects.filter.return_value.exists.return_value = False
        attendance = SimpleNamespace(attendance_clock_out=time(16, 0))

        clock_in_out_views.early_out(
            attendance=attendance,
            start_time=attendance_utils.strtime_seconds("09:00"),
            end_time=attendance_utils.strtime_seconds("17:00"),
            shift=None,
        )

        early_out_create.assert_called_once_with(attendance)


class PortalClockOutTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @patch("attendance.views.portal._reverse_geocode", return_value="Test Address")
    @patch("attendance.views.portal.clock_out_attendance_and_activity")
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 4, 10, 17, 0, 0))
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_portal_clock_out_auto_validates_without_auto_approving_overtime(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        _now_mock,
        clock_out_helper_mock,
        _reverse_geocode_mock,
    ):
        request = self.factory.post(
            "/attendance/portal/clock-out/",
            {"employee_id": "1", "latitude": "14.6", "longitude": "121.0", "face_detected": "true"},
        )
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": "1",
            "verified_at": datetime.now().timestamp(),
        }

        employee = MagicMock()
        employee.id = 1
        employee.get_full_name.return_value = "Test Employee"
        employee_model.objects.get.return_value = employee

        open_activity_qs = MagicMock()
        open_activity = MagicMock()
        open_activity.location_verified = True
        open_activity.clock_out = datetime(2026, 4, 10, 17, 0, 0)
        open_activity_qs.order_by.return_value.last.return_value = open_activity
        attendance_activity_model.objects.filter.return_value = open_activity_qs

        attendance = MagicMock()
        attendance.attendance_date = date(2026, 4, 10)
        attendance.attendance_worked_hour = "08:00"
        attendance.attendance_validated = False
        clock_out_helper_mock.return_value = attendance

        response = public_clock_out(request)

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertTrue(payload["success"])
        clock_out_helper_mock.assert_called_once()
        self.assertTrue(clock_out_helper_mock.call_args.kwargs["auto_validate"])
        self.assertFalse(clock_out_helper_mock.call_args.kwargs["auto_approve_overtime"])

    @patch("attendance.views.portal._reverse_geocode", return_value="Clock Out Address")
    @patch("attendance.views.portal.clock_out_attendance_and_activity")
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 4, 10, 17, 0, 0))
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_portal_clock_out_updates_open_activity_record_locations(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        _now_mock,
        clock_out_helper_mock,
        _reverse_geocode_mock,
    ):
        request = self.factory.post(
            "/attendance/portal/clock-out/",
            {"employee_id": "1", "latitude": "14.6", "longitude": "121.0", "face_detected": "true"},
        )
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": "1",
            "verified_at": datetime.now().timestamp(),
        }

        employee = MagicMock()
        employee.id = 1
        employee.get_full_name.return_value = "Test Employee"
        employee_model.objects.get.return_value = employee

        open_activity_qs = MagicMock()
        open_activity = MagicMock()
        open_activity.location_verified = True
        open_activity.clock_out = datetime(2026, 4, 10, 17, 0, 0)
        open_activity.clock_in_gps_address = "Clock In Address"
        open_activity.clock_in_latitude = 14.5001
        open_activity.clock_in_longitude = 120.9001
        open_activity.clock_out_gps_address = None
        open_activity.clock_out_latitude = None
        open_activity.clock_out_longitude = None
        open_activity_qs.order_by.return_value.last.return_value = open_activity
        attendance_activity_model.objects.filter.return_value = open_activity_qs

        attendance = MagicMock()
        attendance.attendance_date = date(2026, 4, 10)
        attendance.attendance_worked_hour = "08:00"
        clock_out_helper_mock.return_value = attendance

        response = public_clock_out(request)

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertTrue(payload["success"])
        open_activity.refresh_from_db.assert_called_once()
        self.assertEqual(open_activity.clock_in_gps_address, "Clock In Address")
        self.assertEqual(open_activity.clock_out_gps_address, "Clock Out Address")
        self.assertEqual(open_activity.clock_out_latitude, 14.6)
        self.assertEqual(open_activity.clock_out_longitude, 121.0)

    @patch("attendance.views.portal.clock_out_attendance_and_activity")
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 4, 10, 17, 0, 0))
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_portal_clock_out_invalid_coordinates_return_location_pending(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        _now_mock,
        clock_out_helper_mock,
    ):
        request = self.factory.post(
            "/attendance/portal/clock-out/",
            {"employee_id": "1", "latitude": "invalid", "longitude": "invalid", "face_detected": "true"},
        )
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": "1",
            "verified_at": datetime.now().timestamp(),
        }

        employee = MagicMock()
        employee.id = 1
        employee.get_full_name.return_value = "Test Employee"
        employee_model.objects.get.return_value = employee

        open_activity_qs = MagicMock()
        open_activity = MagicMock()
        open_activity.location_verified = True
        open_activity.clock_out = datetime(2026, 4, 10, 17, 0, 0)
        open_activity.clock_in_gps_address = "Clock In Address"
        open_activity.clock_in_latitude = 14.5001
        open_activity.clock_in_longitude = 120.9001
        open_activity.clock_out_gps_address = None
        open_activity.clock_out_latitude = None
        open_activity.clock_out_longitude = None
        open_activity_qs.order_by.return_value.last.return_value = open_activity
        attendance_activity_model.objects.filter.return_value = open_activity_qs

        attendance = MagicMock()
        attendance.attendance_date = date(2026, 4, 10)
        attendance.attendance_worked_hour = "08:00"
        clock_out_helper_mock.return_value = attendance

        response = public_clock_out(request)

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertFalse(payload["success"])
        self.assertTrue(payload["location_pending"])
        self.assertEqual(payload["message"], "Waiting for location...")
        clock_out_helper_mock.assert_not_called()


class PortalMultiPunchStateTests(SimpleTestCase):
    def _work_activity(self, clock_out=None):
        return SimpleNamespace(activity_type="work", clock_out=clock_out)

    def test_no_segment_only_morning_in_enabled(self):
        state = _portal_multi_punch_state_from_activities(
            [],
            current_time=datetime(2026, 9, 14, 8, 0),
        )

        self.assertTrue(state["multi_punch_can_morning_in"])
        self.assertFalse(state["multi_punch_can_morning_out"])
        self.assertFalse(state["multi_punch_can_afternoon_in"])
        self.assertFalse(state["multi_punch_can_afternoon_out"])

    def test_first_open_segment_before_1100_keeps_morning_out_disabled(self):
        state = _portal_multi_punch_state_from_activities(
            [self._work_activity()],
            current_time=datetime(2026, 9, 14, 10, 59),
        )

        self.assertEqual(state["multi_punch_step"], "morning_out")
        self.assertFalse(state["multi_punch_can_morning_out"])

    def test_first_open_segment_at_1100_enables_morning_out(self):
        state = _portal_multi_punch_state_from_activities(
            [self._work_activity()],
            current_time=datetime(2026, 9, 14, 11, 0),
        )

        self.assertEqual(state["multi_punch_step"], "morning_out")
        self.assertTrue(state["multi_punch_can_morning_out"])

    def test_first_closed_segment_before_1200_keeps_afternoon_in_disabled(self):
        state = _portal_multi_punch_state_from_activities(
            [self._work_activity(clock_out=time(12, 0))],
            current_time=datetime(2026, 9, 14, 11, 59),
        )

        self.assertEqual(state["multi_punch_step"], "afternoon_in")
        self.assertFalse(state["multi_punch_can_afternoon_in"])

    def test_first_closed_segment_at_1200_enables_afternoon_in(self):
        state = _portal_multi_punch_state_from_activities(
            [self._work_activity(clock_out=time(12, 0))],
            current_time=datetime(2026, 9, 14, 12, 0),
        )

        self.assertEqual(state["multi_punch_step"], "afternoon_in")
        self.assertTrue(state["multi_punch_can_afternoon_in"])

    def test_morning_out_is_available_through_1259_only(self):
        at_end = _portal_multi_punch_state_from_activities(
            [self._work_activity()],
            current_time=datetime(2026, 9, 14, 12, 59, 59),
        )
        after_end = _portal_multi_punch_state_from_activities(
            [self._work_activity()],
            current_time=datetime(2026, 9, 14, 13, 0),
        )

        self.assertTrue(at_end["multi_punch_can_morning_out"])
        self.assertFalse(after_end["multi_punch_can_morning_out"])
        self.assertTrue(after_end["multi_punch_can_afternoon_in"])

    def test_afternoon_in_is_available_through_159_only(self):
        at_end = _portal_multi_punch_state_from_activities(
            [self._work_activity(clock_out=time(12, 0))],
            current_time=datetime(2026, 9, 14, 13, 59, 59),
        )
        after_end = _portal_multi_punch_state_from_activities(
            [self._work_activity(clock_out=time(12, 0))],
            current_time=datetime(2026, 9, 14, 14, 0),
        )

        self.assertTrue(at_end["multi_punch_can_afternoon_in"])
        self.assertFalse(after_end["multi_punch_can_afternoon_in"])
        self.assertTrue(after_end["multi_punch_can_afternoon_out"])

    def test_afternoon_in_can_recover_an_open_morning_segment(self):
        state = _portal_multi_punch_state_from_activities(
            [self._work_activity()],
            current_time=datetime(2026, 9, 14, 12, 30),
        )

        self.assertTrue(state["multi_punch_can_morning_out"])
        self.assertTrue(state["multi_punch_can_afternoon_in"])
        self.assertFalse(state["multi_punch_can_afternoon_out"])

    def test_action_validation_allows_any_enabled_action_not_only_primary_step(self):
        state = {
            "multi_punch_step": "morning_out",
            "multi_punch_can_afternoon_in": True,
        }

        self.assertEqual(
            _portal_multi_punch_action_error(
                state,
                "afternoon_in",
                {"morning_out", "afternoon_in"},
            ),
            "",
        )

    def test_fallback_afternoon_out_works_after_missed_morning_out(self):
        state = _portal_multi_punch_state_from_activities(
            [self._work_activity()],
            current_time=datetime(2026, 9, 14, 14, 0),
        )

        self.assertEqual(state["multi_punch_step"], "afternoon_out")
        self.assertTrue(state["multi_punch_can_afternoon_out"])

    def test_fallback_afternoon_out_works_after_missed_afternoon_in(self):
        state = _portal_multi_punch_state_from_activities(
            [self._work_activity(clock_out=time(12, 0))],
            current_time=datetime(2026, 9, 14, 14, 0),
        )

        self.assertEqual(state["multi_punch_step"], "afternoon_out")
        self.assertTrue(state["multi_punch_can_afternoon_out"])

    def test_fallback_afternoon_out_is_not_available_without_morning_in(self):
        state = _portal_multi_punch_state_from_activities(
            [
                self._work_activity(clock_out=time(12, 0)),
                self._work_activity(clock_out=time(17, 0)),
            ],
            current_time=datetime(2026, 9, 14, 14, 0),
        )

        self.assertFalse(state["multi_punch_can_afternoon_out"])
        self.assertTrue(state["multi_punch_can_morning_in"])

    def test_second_open_segment_enables_afternoon_out(self):
        state = _portal_multi_punch_state_from_activities(
            [
                self._work_activity(clock_out=time(12, 0)),
                self._work_activity(),
            ],
            current_time=datetime(2026, 9, 14, 13, 30),
        )

        self.assertEqual(state["multi_punch_step"], "afternoon_out")
        self.assertTrue(state["multi_punch_can_afternoon_out"])

    def test_two_closed_segments_reset_to_morning_in(self):
        state = _portal_multi_punch_state_from_activities(
            [
                self._work_activity(clock_out=time(12, 0)),
                self._work_activity(clock_out=time(17, 0)),
            ],
            current_time=datetime(2026, 9, 14, 17, 30),
        )

        self.assertEqual(state["multi_punch_step"], "morning_in")
        self.assertTrue(state["multi_punch_can_morning_in"])
        self.assertFalse(state["multi_punch_can_morning_out"])
        self.assertFalse(state["multi_punch_can_afternoon_in"])
        self.assertFalse(state["multi_punch_can_afternoon_out"])

    def test_four_closed_segments_reset_to_morning_in_for_next_cycle(self):
        state = _portal_multi_punch_state_from_activities(
            [
                self._work_activity(clock_out=time(12, 0)),
                self._work_activity(clock_out=time(17, 0)),
                self._work_activity(clock_out=time(12, 0)),
                self._work_activity(clock_out=time(17, 0)),
            ],
            current_time=datetime(2026, 9, 14, 17, 30),
        )

        self.assertEqual(state["multi_punch_step"], "morning_in")
        self.assertTrue(state["multi_punch_can_morning_in"])
        self.assertFalse(state["multi_punch_can_morning_out"])
        self.assertFalse(state["multi_punch_can_afternoon_in"])
        self.assertFalse(state["multi_punch_can_afternoon_out"])

    def test_new_cycle_open_first_segment_enables_morning_out(self):
        state = _portal_multi_punch_state_from_activities(
            [
                self._work_activity(clock_out=time(12, 0)),
                self._work_activity(clock_out=time(17, 0)),
                self._work_activity(),
            ],
            current_time=datetime(2026, 9, 14, 11, 30),
        )

        self.assertEqual(state["multi_punch_step"], "morning_out")
        self.assertTrue(state["multi_punch_can_morning_out"])

    def test_new_cycle_closed_first_segment_keeps_afternoon_in_time_gate(self):
        before_gate = _portal_multi_punch_state_from_activities(
            [
                self._work_activity(clock_out=time(12, 0)),
                self._work_activity(clock_out=time(17, 0)),
                self._work_activity(clock_out=time(12, 0)),
            ],
            current_time=datetime(2026, 9, 14, 11, 59),
        )
        at_gate = _portal_multi_punch_state_from_activities(
            [
                self._work_activity(clock_out=time(12, 0)),
                self._work_activity(clock_out=time(17, 0)),
                self._work_activity(clock_out=time(12, 0)),
            ],
            current_time=datetime(2026, 9, 14, 12, 0),
        )

        self.assertEqual(before_gate["multi_punch_step"], "afternoon_in")
        self.assertFalse(before_gate["multi_punch_can_afternoon_in"])
        self.assertTrue(at_gate["multi_punch_can_afternoon_in"])

    def test_new_cycle_open_second_segment_enables_afternoon_out(self):
        state = _portal_multi_punch_state_from_activities(
            [
                self._work_activity(clock_out=time(12, 0)),
                self._work_activity(clock_out=time(17, 0)),
                self._work_activity(clock_out=time(12, 0)),
                self._work_activity(),
            ],
            current_time=datetime(2026, 9, 14, 13, 30),
        )

        self.assertEqual(state["multi_punch_step"], "afternoon_out")
        self.assertTrue(state["multi_punch_can_afternoon_out"])


class PortalMultiPunchEndpointTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _request(self, url, data):
        data = dict(data)
        data.setdefault("face_detected", "true")
        request = self.factory.post(url, data)
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": str(data.get("employee_id", "1")),
            "verified_at": datetime.now().timestamp(),
        }
        return request

    def _employee(self):
        employee = MagicMock()
        employee.id = 1
        employee.get_full_name.return_value = "Test Employee"
        employee.employee_work_info = SimpleNamespace(shift_id=SimpleNamespace())
        return employee

    @patch("attendance.views.portal.clock_in_attendance_and_activity")
    @patch("attendance.views.portal.shift_schedule_today", return_value=(0, 32400, 61200))
    @patch("attendance.views.portal.EmployeeShiftDay")
    @patch("attendance.views.portal._portal_multi_punch_state")
    @patch("attendance.views.portal._portal_multi_punch_enabled", return_value=True)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 9, 14, 13, 0))
    @patch("attendance.views.portal._geofence_check", return_value=None)
    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_clock_in_rejects_out_of_sequence_request(
        self,
        _ip_allowed_mock,
        employee_model,
        _auto_checkout_mock,
        _geofence_mock,
        _now_mock,
        _multi_enabled_mock,
        multi_state_mock,
        shift_day_model,
        _shift_schedule_mock,
        clock_in_helper_mock,
    ):
        request = self._request(
            "/attendance/portal/clock-in/",
            {
                "employee_id": "1",
                "latitude": "14.6",
                "longitude": "121.0",
                "punch_type": "afternoon_in",
            },
        )
        employee_model.objects.get.return_value = self._employee()
        shift_day_model.objects.filter.return_value.first.return_value = SimpleNamespace()
        multi_state_mock.return_value = {
            "multi_punch_enabled": True,
            "multi_punch_step": "morning_in",
            "multi_punch_message": "Morning Clock In is available.",
            "multi_punch_can_morning_in": True,
            "multi_punch_can_morning_out": False,
            "multi_punch_can_afternoon_in": False,
            "multi_punch_can_afternoon_out": False,
        }

        response = public_clock_in(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertEqual(payload["message"], "Morning Clock In is available.")
        clock_in_helper_mock.assert_not_called()

    @patch("attendance.views.portal.clock_out_attendance_and_activity")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal._portal_multi_punch_state")
    @patch("attendance.views.portal._portal_multi_punch_enabled", return_value=True)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 9, 14, 10, 0))
    @patch("attendance.views.portal._geofence_check", return_value=None)
    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_clock_out_rejects_morning_out_before_1100(
        self,
        _ip_allowed_mock,
        employee_model,
        _auto_checkout_mock,
        _geofence_mock,
        _now_mock,
        _multi_enabled_mock,
        multi_state_mock,
        attendance_activity_model,
        clock_out_helper_mock,
    ):
        request = self._request(
            "/attendance/portal/clock-out/",
            {
                "employee_id": "1",
                "latitude": "14.6",
                "longitude": "121.0",
                "punch_type": "morning_out",
            },
        )
        employee_model.objects.get.return_value = self._employee()
        open_activity = SimpleNamespace(
            activity_type="work",
            attendance_date=date(2026, 9, 14),
            clock_out=None,
        )
        attendance_activity_model.objects.filter.return_value.order_by.return_value.last.return_value = open_activity
        multi_state_mock.return_value = {
            "multi_punch_enabled": True,
            "multi_punch_step": "morning_out",
            "multi_punch_message": "Morning Clock Out opens at 11:00 AM.",
            "multi_punch_can_morning_in": False,
            "multi_punch_can_morning_out": False,
            "multi_punch_can_afternoon_in": False,
            "multi_punch_can_afternoon_out": False,
        }

        response = public_clock_out(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertEqual(payload["message"], "Morning Clock Out opens at 11:00 AM.")
        clock_out_helper_mock.assert_not_called()

    @patch("attendance.views.portal.clock_out_attendance_and_activity")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal._portal_multi_punch_state")
    @patch("attendance.views.portal._portal_multi_punch_enabled", return_value=True)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 9, 14, 17, 0))
    @patch("attendance.views.portal._geofence_check", return_value=None)
    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_afternoon_clock_out_succeeds_for_completed_cycle(
        self,
        _ip_allowed_mock,
        employee_model,
        _auto_checkout_mock,
        _geofence_mock,
        _now_mock,
        _multi_enabled_mock,
        multi_state_mock,
        attendance_activity_model,
        clock_out_helper_mock,
    ):
        request = self._request(
            "/attendance/portal/clock-out/",
            {
                "employee_id": "1",
                "latitude": "14.6",
                "longitude": "121.0",
                "punch_type": "afternoon_out",
            },
        )
        employee = self._employee()
        employee_model.objects.get.return_value = employee
        open_activity = SimpleNamespace(
            activity_type="work",
            attendance_date=date(2026, 9, 14),
            clock_out=time(17, 0),
            location_verified=None,
            refresh_from_db=MagicMock(),
            save=MagicMock(),
        )
        attendance_activity_model.objects.filter.return_value.order_by.return_value.last.return_value = open_activity
        multi_state_mock.return_value = {
            "multi_punch_enabled": True,
            "multi_punch_step": "afternoon_out",
            "multi_punch_message": "Afternoon Clock Out is available.",
            "multi_punch_can_morning_in": False,
            "multi_punch_can_morning_out": False,
            "multi_punch_can_afternoon_in": False,
            "multi_punch_can_afternoon_out": True,
        }
        attendance = SimpleNamespace(attendance_worked_hour="08:00")
        clock_out_helper_mock.return_value = attendance

        response = public_clock_out(request)
        payload = json.loads(response.content)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["success"])
        clock_out_helper_mock.assert_called_once()

    def test_fallback_afternoon_clock_out_closes_open_morning_segment(self):
        request = self._request(
            "/attendance/portal/clock-out/",
            {
                "employee_id": "1",
                "latitude": "14.6",
                "longitude": "121.0",
                "punch_type": "afternoon_out",
            },
        )
        employee = self._employee()
        open_activity = SimpleNamespace(
            activity_type="work",
            attendance_date=date(2026, 9, 14),
            clock_out=None,
            location_verified=None,
            refresh_from_db=MagicMock(),
            save=MagicMock(),
        )
        attendance = SimpleNamespace(attendance_worked_hour="08:00")

        with patch("attendance.views.portal._ip_is_allowed", return_value=True), patch(
            "attendance.views.portal.Employee"
        ) as employee_model, patch(
            "attendance.views.portal._maybe_auto_checkout_employee"
        ), patch(
            "attendance.views.portal._geofence_check", return_value=None
        ), patch(
            "attendance.views.portal.get_real_now",
            return_value=datetime(2026, 9, 14, 14, 0),
        ), patch(
            "attendance.views.portal._portal_multi_punch_enabled", return_value=True
        ), patch(
            "attendance.views.portal._portal_multi_punch_state",
            return_value={
                "multi_punch_step": "afternoon_out",
                "multi_punch_can_afternoon_out": True,
            },
        ), patch(
            "attendance.views.portal.AttendanceActivity"
        ) as attendance_activity_model, patch(
            "attendance.views.portal.clock_out_attendance_and_activity",
            return_value=attendance,
        ) as clock_out_helper_mock:
            employee_model.objects.get.return_value = employee
            activity_qs = MagicMock()
            activity_qs.order_by.return_value.last.return_value = open_activity
            attendance_activity_model.objects.filter.return_value = activity_qs

            response = public_clock_out(request)

        payload = json.loads(response.content)
        self.assertTrue(payload["success"])
        clock_out_helper_mock.assert_called_once()

    def test_fallback_afternoon_clock_out_creates_missing_afternoon_segment(self):
        request = self._request(
            "/attendance/portal/clock-out/",
            {
                "employee_id": "1",
                "latitude": "14.6",
                "longitude": "121.0",
                "punch_type": "afternoon_out",
            },
        )
        employee = self._employee()
        open_activity = SimpleNamespace(
            activity_type="work",
            attendance_date=date(2026, 9, 14),
            clock_out=None,
            location_verified=None,
            refresh_from_db=MagicMock(),
            save=MagicMock(),
        )
        attendance = SimpleNamespace(attendance_worked_hour="08:00")
        attendance_context = {
            "error": "",
            "date_today": date(2026, 9, 14),
            "attendance_date": date(2026, 9, 14),
            "day": SimpleNamespace(),
            "now_str": "14:00",
            "minimum_hour": 0,
            "start_time_sec": 0,
            "end_time_sec": 61200,
            "shift": SimpleNamespace(),
        }

        with patch("attendance.views.portal._ip_is_allowed", return_value=True), patch(
            "attendance.views.portal.Employee"
        ) as employee_model, patch(
            "attendance.views.portal._maybe_auto_checkout_employee"
        ), patch(
            "attendance.views.portal._geofence_check", return_value=None
        ), patch(
            "attendance.views.portal.get_real_now",
            return_value=datetime(2026, 9, 14, 14, 0),
        ), patch(
            "attendance.views.portal._portal_multi_punch_enabled", return_value=True
        ), patch(
            "attendance.views.portal._portal_current_attendance_context",
            return_value=attendance_context,
        ), patch(
            "attendance.views.portal._portal_multi_punch_state",
            return_value={
                "multi_punch_step": "afternoon_out",
                "multi_punch_can_afternoon_out": True,
            },
        ), patch(
            "attendance.views.portal.AttendanceActivity"
        ) as attendance_activity_model, patch(
            "attendance.views.portal.clock_in_attendance_and_activity"
        ) as clock_in_helper_mock, patch(
            "attendance.views.portal.clock_out_attendance_and_activity",
            return_value=attendance,
        ) as clock_out_helper_mock:
            employee_model.objects.get.return_value = employee
            activity_qs = MagicMock()
            activity_qs.order_by.return_value.last.side_effect = [None, open_activity]
            attendance_activity_model.objects.filter.return_value = activity_qs

            response = public_clock_out(request)

        payload = json.loads(response.content)
        self.assertTrue(payload["success"])
        clock_in_helper_mock.assert_called_once_with(
            employee=employee,
            date_today=date(2026, 9, 14),
            attendance_date=date(2026, 9, 14),
            day=attendance_context["day"],
            now="14:00",
            shift=attendance_context["shift"],
            minimum_hour=0,
            start_time=0,
            end_time=61200,
            in_datetime=datetime(2026, 9, 14, 14, 0),
        )
        clock_out_helper_mock.assert_called_once()


class PortalGeofenceCheckTests(SimpleTestCase):
    def test_portal_location_validation_rejects_missing_invalid_out_of_range_and_zero(self):
        for latitude, longitude in (
            (None, None),
            ("", ""),
            ("invalid", "121.0"),
            ("NaN", "121.0"),
            ("14.6", "Infinity"),
            ("91.0", "121.0"),
            ("14.6", "181.0"),
            ("0", "0"),
        ):
            with self.subTest(latitude=latitude, longitude=longitude):
                self.assertIsNone(_parse_portal_location(latitude, longitude))

    def test_portal_location_validation_accepts_real_coordinates_including_prime_meridian(self):
        self.assertEqual(_parse_portal_location("14.6", "121.0"), (14.6, 121.0))
        self.assertEqual(_parse_portal_location("0", "121.0"), (0.0, 121.0))
        self.assertEqual(_parse_portal_location("14.6", "0"), (14.6, 0.0))

    def _employee(self, geofences):
        return SimpleNamespace(id=1, pk=1, active_global_geofences=geofences)

    def _geofence(
        self,
        *,
        name="HQ",
        latitude=14.6000,
        longitude=121.0000,
        start=True,
        excluded_employees=None,
        radius=100,
    ):
        return SimpleNamespace(
            name=name,
            latitude=latitude,
            longitude=longitude,
            radius_in_meters=radius,
            start=start,
            excluded_employees=excluded_employees or [],
        )

    def test_geofence_check_allows_employee_with_no_active_global_geofences(self):
        employee = self._employee([])

        self.assertIsNone(_geofence_check(employee, None, "15.0", "122.0"))

    def test_geofence_check_allows_missing_location_without_global_geofence(self):
        employee = self._employee([])

        self.assertIsNone(_geofence_check(employee, None, "", ""))

    def test_geofence_check_allows_employee_with_only_inactive_geofences(self):
        employee = self._employee([self._geofence(start=False)])

        self.assertIsNone(_geofence_check(employee, None, "15.0", "122.0"))

    def test_geofence_check_allows_employee_excluded_from_active_geofence(self):
        employee = self._employee([])
        employee.active_global_geofences = [
            self._geofence(excluded_employees=[SimpleNamespace(id=1, pk=1)])
        ]

        self.assertIsNone(_geofence_check(employee, None, "15.0", "122.0"))

    def test_geofence_check_blocks_employee_outside_active_geofence(self):
        employee = self._employee([self._geofence()])

        result = _geofence_check(employee, None, "15.0", "122.0")

        self.assertIsNotNone(result)
        self.assertEqual(result["user_lat"], 15.0)
        self.assertEqual(result["geo_radius_meters"], 100)

    def test_geofence_check_returns_location_pending_for_missing_location(self):
        employee = self._employee([self._geofence()])

        result = _geofence_check(employee, None, "", "")

        self.assertIsNotNone(result)
        self.assertTrue(result["location_pending"])
        self.assertEqual(result["message"], "Waiting for location...")

    def test_geofence_check_returns_location_pending_for_invalid_location(self):
        employee = self._employee([self._geofence()])

        result = _geofence_check(employee, None, "invalid", "invalid")

        self.assertIsNotNone(result)
        self.assertTrue(result["location_pending"])
        self.assertNotIn("geo_fence_violation", result)

    def test_geofence_check_allows_employee_inside_active_geofence(self):
        employee = self._employee([self._geofence()])

        self.assertIsNone(_geofence_check(employee, None, "14.6001", "121.0001"))

    def test_geofence_check_allows_when_radius_is_increased(self):
        geofence = self._geofence(radius=100)
        employee = self._employee([geofence])

        result = _geofence_check(employee, None, "14.6020", "121.0000")
        self.assertIsNotNone(result)
        self.assertEqual(result["geo_radius_meters"], 100)

        geofence.radius_in_meters = 300

        self.assertIsNone(_geofence_check(employee, None, "14.6020", "121.0000"))

    def test_geofence_check_allows_inside_any_active_geofence(self):
        employee = self._employee([
            self._geofence(name="HQ", latitude=14.6000, longitude=121.0000),
            self._geofence(name="Satellite", latitude=15.0000, longitude=122.0000),
        ])

        self.assertIsNone(_geofence_check(employee, None, "15.0001", "122.0001"))


class PortalGeofenceEndpointTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _verified_request(self, path, data):
        data = dict(data)
        data.setdefault("face_detected", "true")
        request = self.factory.post(path, data)
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": data["employee_id"],
            "verified_at": datetime.now().timestamp(),
        }
        return request

    def _employee(self):
        employee = MagicMock()
        employee.id = 1
        employee.pk = 1
        employee.employee_work_info = MagicMock()
        employee.active_global_geofences = [
            SimpleNamespace(
                name="HQ",
                latitude=14.6000,
                longitude=121.0000,
                radius_in_meters=100,
                start=True,
                excluded_employees=[],
            )
        ]
        employee.get_full_name.return_value = "Test Employee"
        return employee

    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_clock_in_with_missing_geofenced_location_returns_pending(
        self,
        _ip_allowed_mock,
        employee_model,
        _auto_checkout_mock,
    ):
        request = self._verified_request(
            "/attendance/portal/clock-in/",
            {"employee_id": "1", "latitude": "", "longitude": ""},
        )
        employee_model.objects.get.return_value = self._employee()

        response = public_clock_in(request)
        payload = json.loads(response.content)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(payload["success"])
        self.assertTrue(payload["location_pending"])
        self.assertNotIn("geo_fence_violation", payload)

    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_clock_out_with_invalid_geofenced_location_returns_pending(
        self,
        _ip_allowed_mock,
        employee_model,
        _auto_checkout_mock,
    ):
        request = self._verified_request(
            "/attendance/portal/clock-out/",
            {"employee_id": "1", "latitude": "bad", "longitude": "bad"},
        )
        employee_model.objects.get.return_value = self._employee()

        response = public_clock_out(request)
        payload = json.loads(response.content)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(payload["success"])
        self.assertTrue(payload["location_pending"])
        self.assertNotIn("geo_fence_violation", payload)

    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_activity_transition_with_missing_geofenced_location_returns_pending(
        self,
        _ip_allowed_mock,
        employee_model,
        _auto_checkout_mock,
    ):
        request = self._verified_request(
            "/attendance/portal/activity-transition/",
            {
                "employee_id": "1",
                "activity_type": "break",
                "transition": "start",
                "latitude": "",
                "longitude": "",
            },
        )
        employee_model.objects.get.return_value = self._employee()

        response = public_activity_transition(request)
        payload = json.loads(response.content)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(payload["success"])
        self.assertTrue(payload["location_pending"])
        self.assertNotIn("geo_fence_violation", payload)

    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_all_portal_attendance_endpoints_reject_zero_coordinates_before_mutation(
        self,
        _ip_allowed_mock,
        employee_model,
    ):
        employee_model.objects.get.return_value = self._employee()
        endpoint_cases = (
            (public_clock_in, "/attendance/portal/clock-in/", {"employee_id": "1"}),
            (public_clock_out, "/attendance/portal/clock-out/", {"employee_id": "1"}),
            (
                public_activity_transition,
                "/attendance/portal/activity-transition/",
                {
                    "employee_id": "1",
                    "activity_type": "break",
                    "transition": "start",
                },
            ),
        )

        for endpoint, path, data in endpoint_cases:
            request = self._verified_request(
                path,
                {**data, "latitude": "0", "longitude": "0"},
            )
            response = endpoint(request)
            payload = json.loads(response.content)

            self.assertEqual(response.status_code, 200)
            self.assertFalse(payload["success"])
            self.assertTrue(payload["location_pending"])
            self.assertEqual(payload["message"], "Waiting for location...")
            self.assertNotIn("geo_fence_violation", payload)

    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_geofenced_clock_in_outside_radius_returns_violation(
        self,
        _ip_allowed_mock,
        employee_model,
        _auto_checkout_mock,
    ):
        request = self._verified_request(
            "/attendance/portal/clock-in/",
            {"employee_id": "1", "latitude": "15.0", "longitude": "122.0"},
        )
        employee_model.objects.get.return_value = self._employee()

        response = public_clock_in(request)
        payload = json.loads(response.content)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(payload["success"])
        self.assertTrue(payload["geo_fence_violation"])
        self.assertNotIn("location_pending", payload)


class PortalUnrestrictedGeofenceEndpointTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _verified_request(self, path, data):
        data = dict(data)
        data.setdefault("face_detected", "true")
        request = self.factory.post(path, data)
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": data["employee_id"],
            "verified_at": datetime.now().timestamp(),
        }
        return request

    def _employee(self):
        employee = MagicMock()
        employee.id = 1
        employee.pk = 1
        employee.active_global_geofences = []
        employee.employee_work_info = MagicMock()
        employee.employee_work_info.shift_id = object()
        employee.get_full_name.return_value = "Test Employee"
        return employee

    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal._reverse_geocode", return_value="Test Address")
    @patch("attendance.views.portal.clock_in_attendance_and_activity")
    @patch("attendance.views.portal.shift_schedule_today", return_value=("08:00", 32400, 61200))
    @patch("attendance.views.portal.EmployeeShiftDay")
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 9, 0, 0))
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_unrestricted_employee_can_clock_in_outside_geofence(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        _now_mock,
        shift_day_model,
        _shift_schedule_mock,
        _clock_in_helper_mock,
        _reverse_mock,
        _auto_checkout_mock,
    ):
        request = self._verified_request(
            "/attendance/portal/clock-in/",
            {"employee_id": "1", "latitude": "15.0", "longitude": "122.0"},
        )
        employee_model.objects.get.return_value = self._employee()
        shift_day_model.objects.filter.return_value.first.return_value = object()
        activity = MagicMock()
        activity.location_verified = False
        open_activity_qs = MagicMock()
        open_activity_qs.order_by.return_value.last.return_value = None
        created_activity_qs = MagicMock()
        created_activity_qs.order_by.return_value.last.return_value = activity
        attendance_activity_model.objects.filter.side_effect = [
            open_activity_qs,
            created_activity_qs,
        ]

        response = public_clock_in(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertEqual(activity.clock_in_latitude, 15.0)
        self.assertEqual(activity.clock_in_longitude, 122.0)

    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.clock_in_attendance_and_activity")
    @patch("attendance.views.portal.shift_schedule_today", return_value=("08:00", 32400, 61200))
    @patch("attendance.views.portal.EmployeeShiftDay")
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 9, 0, 0))
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_unrestricted_employee_cannot_clock_in_without_location(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        _now_mock,
        shift_day_model,
        _shift_schedule_mock,
        _clock_in_helper_mock,
        _auto_checkout_mock,
    ):
        request = self._verified_request(
            "/attendance/portal/clock-in/",
            {"employee_id": "1", "latitude": "", "longitude": ""},
        )
        employee_model.objects.get.return_value = self._employee()
        shift_day_model.objects.filter.return_value.first.return_value = object()
        activity = MagicMock()
        activity.location_verified = None
        open_activity_qs = MagicMock()
        open_activity_qs.order_by.return_value.last.return_value = None
        created_activity_qs = MagicMock()
        created_activity_qs.order_by.return_value.last.return_value = activity
        attendance_activity_model.objects.filter.side_effect = [
            open_activity_qs,
            created_activity_qs,
        ]

        response = public_clock_in(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertTrue(payload["location_pending"])
        self.assertEqual(payload["message"], "Waiting for location...")
        _clock_in_helper_mock.assert_not_called()


    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal._update_attendance_worked_hours")
    @patch("attendance.views.portal._reverse_geocode", return_value="Test Address")
    @patch("attendance.views.portal.clock_in_attendance_and_activity")
    @patch("attendance.views.portal.shift_schedule_today", return_value=("08:00", 32400, 61200))
    @patch("attendance.views.portal.EmployeeShiftDay")
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 10, 0, 0))
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_clock_in_with_previous_day_open_work_closes_it_and_starts_new_activity(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        _now_mock,
        shift_day_model,
        _shift_schedule_mock,
        clock_in_helper_mock,
        _reverse_mock,
        update_worked_hours_mock,
        _auto_checkout_mock,
    ):
        request = self._verified_request(
            "/attendance/portal/clock-in/",
            {"employee_id": "1", "latitude": "14.6", "longitude": "121.0", "face_detected": "true"},
        )
        employee = self._employee()
        employee_model.objects.get.return_value = employee
        shift_day_model.objects.filter.return_value.first.return_value = object()
        open_activity = MagicMock()
        open_activity.activity_type = "work"
        # Forgotten clock-out from yesterday: a same-day repeat Clock In is a
        # Clock Out instead (see PortalRepeatClockInTests).
        open_activity.attendance_date = date(2026, 6, 4)
        open_activity.clock_in = time(8, 24)
        open_activity.clock_in_date = date(2026, 6, 4)
        open_activity.in_datetime = datetime(2026, 6, 4, 8, 24)
        new_activity = MagicMock()
        new_activity.location_verified = False
        open_activity_qs = MagicMock()
        open_activity_qs.order_by.return_value.last.return_value = open_activity
        created_activity_qs = MagicMock()
        created_activity_qs.order_by.return_value.last.return_value = new_activity
        attendance_activity_model.objects.filter.side_effect = [
            open_activity_qs,
            created_activity_qs,
        ]

        response = public_clock_in(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        # Forgotten clock-out: closed at its own clock-in (blank, zero hours),
        # never at today's clock-in time.
        self.assertEqual(open_activity.clock_out, time(8, 24))
        self.assertEqual(open_activity.clock_out_date, date(2026, 6, 4))
        self.assertEqual(open_activity.out_datetime, datetime(2026, 6, 4, 8, 24))
        self.assertTrue(open_activity.is_auto_punch_out)
        open_activity.save.assert_called_once()
        update_worked_hours_mock.assert_called_once_with(employee, date(2026, 6, 4))
        clock_in_helper_mock.assert_called_once()
        self.assertEqual(new_activity.clock_in_latitude, 14.6)
        self.assertEqual(new_activity.clock_in_longitude, 121.0)

    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal._update_attendance_worked_hours")
    @patch("attendance.views.portal.clock_in_attendance_and_activity")
    @patch("attendance.views.portal.shift_schedule_today", return_value=("08:00", 32400, 61200))
    @patch("attendance.views.portal.EmployeeShiftDay")
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 10, 0, 0))
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_clock_in_rejects_active_break(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        _now_mock,
        shift_day_model,
        _shift_schedule_mock,
        clock_in_helper_mock,
        update_worked_hours_mock,
        _auto_checkout_mock,
    ):
        request = self._verified_request(
            "/attendance/portal/clock-in/",
            {"employee_id": "1", "latitude": "14.6", "longitude": "121.0", "face_detected": "true"},
        )
        employee = self._employee()
        employee_model.objects.get.return_value = employee
        shift_day_model.objects.filter.return_value.first.return_value = object()
        open_activity = MagicMock()
        open_activity.activity_type = "break"
        open_activity_qs = MagicMock()
        open_activity_qs.order_by.return_value.last.return_value = open_activity
        attendance_activity_model.objects.filter.return_value = open_activity_qs

        response = public_clock_in(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("end your break", payload["message"])
        clock_in_helper_mock.assert_not_called()
        update_worked_hours_mock.assert_not_called()

    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal._reverse_geocode", return_value="Test Address")
    @patch("attendance.views.portal.clock_out_attendance_and_activity")
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 17, 0, 0))
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_unrestricted_employee_can_clock_out_outside_geofence(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        _now_mock,
        clock_out_helper_mock,
        _reverse_mock,
        _auto_checkout_mock,
    ):
        request = self._verified_request(
            "/attendance/portal/clock-out/",
            {"employee_id": "1", "latitude": "15.0", "longitude": "122.0"},
        )
        employee_model.objects.get.return_value = self._employee()
        open_activity = MagicMock()
        open_activity.activity_type = "work"
        open_activity.location_verified = True
        open_activity.clock_out = datetime(2026, 6, 5, 17, 0, 0)
        activity_qs = MagicMock()
        activity_qs.order_by.return_value.last.return_value = open_activity
        attendance_activity_model.objects.filter.return_value = activity_qs
        attendance = MagicMock()
        attendance.attendance_worked_hour = "08:00"
        clock_out_helper_mock.return_value = attendance

        response = public_clock_out(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertEqual(open_activity.clock_out_latitude, 15.0)
        self.assertEqual(open_activity.clock_out_longitude, 122.0)

    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.transaction.atomic", return_value=nullcontext())
    @patch("attendance.views.portal.calculate_worked_hours", return_value="03:00")
    @patch("attendance.views.portal._reverse_geocode", return_value="Test Address")
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 12, 0, 0))
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_unrestricted_employee_can_start_break_outside_geofence(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
        _now_mock,
        _reverse_mock,
        _worked_hours_mock,
        _atomic_mock,
        _auto_checkout_mock,
    ):
        request = self._verified_request(
            "/attendance/portal/activity-transition/",
            {
                "employee_id": "1",
                "activity_type": "break",
                "transition": "start",
                "latitude": "15.0",
                "longitude": "122.0",
            },
        )
        employee_model.objects.get.return_value = self._employee()
        attendance_model.objects.filter.return_value.first.return_value = MagicMock()
        open_activity = MagicMock()
        open_activity.attendance_date = date(2026, 6, 5)
        open_activity.shift_day = MagicMock()
        open_activity.activity_type = "work"
        attendance_activity_model.objects.select_for_update.return_value.filter.return_value.order_by.return_value.last.return_value = open_activity
        attendance_activity_model.objects.filter.return_value.exists.return_value = False
        attendance_activity_model.objects.filter.return_value.count.return_value = 0
        attendance_activity_model.objects.create.return_value = MagicMock()

        response = public_activity_transition(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertEqual(payload["activity_type"], "break")
        self.assertEqual(payload["transition"], "start")

    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.transaction.atomic", return_value=nullcontext())
    @patch("attendance.views.portal.calculate_worked_hours", return_value="03:00")
    @patch("attendance.views.portal._reverse_geocode", return_value="Test Address")
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 13, 0, 0))
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_unrestricted_employee_can_end_lunch_outside_geofence(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
        _now_mock,
        _reverse_mock,
        _worked_hours_mock,
        _atomic_mock,
        _auto_checkout_mock,
    ):
        request = self._verified_request(
            "/attendance/portal/activity-transition/",
            {
                "employee_id": "1",
                "activity_type": "lunch",
                "transition": "end",
                "latitude": "15.0",
                "longitude": "122.0",
            },
        )
        employee_model.objects.get.return_value = self._employee()
        attendance_model.objects.filter.return_value.first.return_value = MagicMock()
        open_activity = MagicMock()
        open_activity.attendance_date = date(2026, 6, 5)
        open_activity.shift_day = MagicMock()
        open_activity.activity_type = "lunch"
        open_activity.in_datetime = datetime(2026, 6, 5, 12, 0, 0)
        attendance_activity_model.objects.select_for_update.return_value.filter.return_value.order_by.return_value.last.return_value = open_activity
        attendance_activity_model.objects.filter.return_value.exists.return_value = True
        attendance_activity_model.objects.filter.return_value.count.return_value = 0
        attendance_activity_model.objects.create.return_value = MagicMock()

        response = public_activity_transition(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertEqual(payload["activity_type"], "lunch")
        self.assertEqual(payload["transition"], "end")


class PortalTemplateRegressionTests(SimpleTestCase):
    """Guard the inline portal JavaScript behavior that has no JS test runner."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        template_path = (
            Path(__file__).resolve().parent
            / "templates"
            / "attendance"
            / "portal"
            / "portal.html"
        )
        cls.portal_template = template_path.read_text(encoding="utf-8")

    def test_location_is_required_for_all_portal_attendance_actions(self):
        self.assertIn("function portalCoordinates(lat, lng)", self.portal_template)
        self.assertIn("(latNum === 0 && lngNum === 0)", self.portal_template)
        self.assertIn("function scheduleLocationRetry()", self.portal_template)
        self.assertIn("initializeLocationCapture({ automaticRetry: true });", self.portal_template)
        self.assertIn("function cancelLocationCapture()", self.portal_template)
        self.assertIn("let locationCaptureGeneration = 0;", self.portal_template)
        self.assertIn("navigator.geolocation.watchPosition", self.portal_template)
        self.assertIn("navigator.geolocation.clearWatch", self.portal_template)
        self.assertIn("captureGeneration === locationCaptureGeneration", self.portal_template)
        self.assertIn("initializeLocationCapture({ userGesture: true });", self.portal_template)
        self.assertIn("Location access requires HTTPS.", self.portal_template)
        self.assertNotIn(
            "startCamera().catch(function () {}).then(function () {\n                initializeLocationCapture();\n            });",
            self.portal_template,
        )
        self.assertIn("initializeLocationCapture();\n            });\n\n            $('#geofence-reset-btn'", self.portal_template)
        self.assertNotIn(
            "#refresh-location-fab.fab-loading {\n                opacity: 0.6;\n                pointer-events: none;",
            self.portal_template,
        )
        self.assertIn("if (!hasCapturedPortalLocation()) return;", self.portal_template)
        self.assertIn(
            "locationCaptureInFlight = true;\n            disableClockButtons();",
            self.portal_template,
        )
        self.assertIn("message || '{% trans \"Waiting for location...\" %}'", self.portal_template)

    def test_today_shift_control_is_above_attendance_actions(self):
        self.assertIn('id="attendance-shift-card"', self.portal_template)
        self.assertIn('id="attendance-shift-value"', self.portal_template)
        self.assertIn('function editTodayShift()', self.portal_template)
        self.assertIn('function refreshTodayShift()', self.portal_template)
        self.assertIn('{% trans "Change Shift" %}', self.portal_template)
        self.assertIn('id="portal-shift-start"', self.portal_template)
        self.assertIn('id="portal-shift-end"', self.portal_template)
        self.assertIn('id="portal-shift-reason"', self.portal_template)
        self.assertIn('{% trans "Save Shift" %}', self.portal_template)
        self.assertIn('Start and end times are required.', self.portal_template)
        self.assertIn('Start and end times must be different.', self.portal_template)
        self.assertIn('Reason is required.', self.portal_template)
        self.assertIn("{% url \"portal-shift-schedule\" %}", self.portal_template)
        self.assertIn("formData.append('employee_id', selectedEmployee.id);", self.portal_template)
        self.assertIn("formData.append('start_time', result.value.start);", self.portal_template)
        self.assertIn("formData.append('end_time', result.value.end);", self.portal_template)
        self.assertIn("formData.append('reason', result.value.reason);", self.portal_template)
        self.assertIn("employee_no: empBadge || cached.employee_no || ''", self.portal_template)
        self.assertNotIn("https://mail.google.com/mail/?view=cm=fs=1", self.portal_template)
        self.assertNotIn("https://mail.google.com/mail/?view=cm&fs=1", self.portal_template)
        self.assertNotIn("window.location.href = gmailComposeUrl;", self.portal_template)
        self.assertNotIn("window.open(gmailComposeUrl", self.portal_template)
        self.assertIn('portal-shift-swal', self.portal_template)
        self.assertIn('{% trans "Click to Change Shift" %}', self.portal_template)
        self.assertIn('async function parsePortalShiftResponse(response, fallbackMessage)', self.portal_template)
        self.assertIn("const responseText = await response.text();", self.portal_template)
        self.assertIn("JSON.parse(responseText)", self.portal_template)
        self.assertIn("'X-CSRFToken': CSRF_TOKEN", self.portal_template)
        self.assertIn("credentials: 'same-origin'", self.portal_template)
        self.assertNotIn("const data = await response.json();", self.portal_template[
            self.portal_template.index('async function editTodayShift()'):self.portal_template.index('function updateAttendanceActionSelection()')
        ])
        request_start = self.portal_template.index('async function editTodayShift()')
        request_end = self.portal_template.index('async function refreshTodayShift()', request_start)
        request_function = self.portal_template[request_start:request_end]
        self.assertIn("method: 'POST'", request_function)
        self.assertIn("Toast.fire", request_function)
        self.assertNotIn('{% url "portal-shift-request" %}', self.portal_template)

    def test_today_shift_refresh_has_a_default_fallback_and_timeout(self):
        self.assertIn("default_today_shift", self.portal_template)
        self.assertIn("hasUsableTodayShift", self.portal_template)
        self.assertIn("AbortController", self.portal_template)
        self.assertIn("PORTAL_SHIFT_REQUEST_TIMEOUT_MS", self.portal_template)
        self.assertNotIn("Loading today's shift...", self.portal_template)

    def test_attendance_history_modal_has_safari_safe_scrolling(self):
        self.assertIn(".attendance-history-swal {", self.portal_template)
        self.assertIn("height: 94vh;", self.portal_template)
        self.assertIn("height: min(94vh, 760px);", self.portal_template)
        self.assertIn("display: flex !important;\n            flex-direction: column;\n            overflow: hidden !important;", self.portal_template)
        self.assertIn(".attendance-history-swal-html {", self.portal_template)
        self.assertIn("flex: 1 1 auto;\n            width: 100% !important;\n            min-height: 0;", self.portal_template)
        self.assertIn(".attendance-history-modal {", self.portal_template)
        self.assertIn("height: 60vh;", self.portal_template)
        self.assertIn("max-height: 60vh;", self.portal_template)
        self.assertIn("overflow-y: auto;", self.portal_template)
        self.assertIn("overflow-y: scroll;", self.portal_template)
        self.assertIn("-webkit-overflow-scrolling: touch;", self.portal_template)
        self.assertIn("touch-action: pan-y;", self.portal_template)
        self.assertIn("height: calc(100vh - 32px);", self.portal_template)
        self.assertIn("height: calc(100dvh - 32px);", self.portal_template)

    def test_attendance_request_shows_email_delivery_warning(self):
        self.assertIn("method: 'POST'", self.portal_template)
        self.assertIn("data.message || '{% trans \"Attendance request submitted for approval.\" %}'", self.portal_template)
        self.assertNotIn("Attendance request submitted.", self.portal_template)
        self.assertNotIn('portal-ar-proof', self.portal_template)
        self.assertNotIn('name="proof_image"', self.portal_template)

    def test_attendance_action_card_stays_vertically_centered_on_short_viewports(self):
        self.assertIn(
            "@media (max-height: 720px) {\n"
            "                #step-attendance-actions .selection-fullscreen {\n"
            "                    align-items: center;\n"
            "                }",
            self.portal_template,
        )
        self.assertNotIn(
            "@media (max-height: 720px) {\n"
            "                #step-attendance-actions .selection-fullscreen {\n"
            "                    align-items: flex-start;",
            self.portal_template,
        )

    def test_service_selection_uses_only_large_icons_and_labels(self):
        self.assertIn("#step-service-menu .selection-option ion-icon", self.portal_template)
        self.assertIn("font-size: 34px;", self.portal_template)
        service_menu = self.portal_template.split('id="step-service-menu"', 1)[1].split(
            'id="step-attendance-actions"', 1
        )[0]
        self.assertNotIn("<span>", service_menu)
        for service_id in (
            "service-attendance-btn",
            "service-profile-btn",
            "service-leave-btn",
            "service-document-request-btn",
            "service-helpdesk-btn",
            "service-faq-btn",
        ):
            self.assertIn(f'id="{service_id}"', service_menu)

    def test_face_detection_gate_requires_runtime_and_visible_face(self):
        self.assertIn("face_detection_required", self.portal_template)
        self.assertIn("window.HRISFaceDetection.detect(video)", self.portal_template)
        self.assertIn("if (faceDetectionRequired && (!faceDetectionReady || !faceDetected))", self.portal_template)
        self.assertIn("formData.append('face_detected', String(!faceDetectionRequired || faceDetected));", self.portal_template)
        self.assertIn("face_detection/face_detection.bundle.js", self.portal_template)
        self.assertIn(".clock-camera-panel.face-detected::after", self.portal_template)
        self.assertIn("cameraPanel.classList.toggle('face-detected', faceDetectionRequired && faceDetected)", self.portal_template)
        self.assertIn('id="face-status-pill"', self.portal_template)
        self.assertIn("showSuccess = faceDetectionRequired && faceDetected && status === 'success';", self.portal_template)
        self.assertIn("statusPill.classList.toggle('is-visible', showSuccess);", self.portal_template)
        self.assertIn("const FACE_DETECTION_MIN_FACE_AREA = 0.03;", self.portal_template)
        self.assertIn("const FACE_DETECTION_CENTER_WIDTH = 0.76;", self.portal_template)
        self.assertIn("const FACE_DETECTION_CENTER_HEIGHT = 0.82;", self.portal_template)
        self.assertIn("function facePredictionIsCenteredAndVisible(prediction, video)", self.portal_template)
        self.assertIn("facePredictionIsCenteredAndVisible(visibleFaces[0], video)", self.portal_template)
        self.assertIn("else if (!facePredictionIsCenteredAndVisible(visibleFaces[0], video))", self.portal_template)
        self.assertIn("if (faceDetectionRequired && (!faceDetectionReady || !faceDetected))", self.portal_template)
        self.assertNotIn("verifyFaceBeforeAction", self.portal_template)

    def test_face_detection_visuals_are_hidden_when_detection_is_disabled(self):
        self.assertIn(".clock-camera-panel.face-detection-disabled .face-guide", self.portal_template)
        self.assertIn(
            "cameraPanel.classList.toggle('face-detection-disabled', !faceDetectionRequired)",
            self.portal_template,
        )

    def test_face_detection_feedback_includes_larger_guide_and_success_pill(self):
        self.assertIn('id="face-status-pill"', self.portal_template)
        self.assertIn(".face-status-pill.is-visible", self.portal_template)
        self.assertIn("top: calc(100% + 10px);", self.portal_template)
        self.assertIn("border: 3px solid #22c55e;", self.portal_template)
        self.assertNotIn("border-left: 10px solid #22c55e;", self.portal_template)
        self.assertNotIn("border-right: 10px solid #22c55e;", self.portal_template)
        self.assertIn(".face-guide", self.portal_template)
        self.assertIn("width: min(76%, 440px);", self.portal_template)
        self.assertIn("aspect-ratio: 1 / 1;", self.portal_template)
        self.assertIn("border: 2px solid rgba(255, 255, 255, 0.42);", self.portal_template)

    def test_mobile_face_guide_is_positioned_above_camera_info_overlay(self):
        self.assertIn("#step-clock .clock-camera-panel .face-guide", self.portal_template)
        self.assertIn("top: 43%;", self.portal_template)

    def test_mobile_attendance_selection_is_compact_and_scrollable(self):
        self.assertIn("#step-attendance-actions .selection-fullscreen", self.portal_template)
        self.assertIn("align-items: center;", self.portal_template)
        self.assertIn("justify-content: center;", self.portal_template)
        self.assertIn("height: 100dvh;", self.portal_template)
        self.assertIn("overflow-y: auto;", self.portal_template)
        self.assertIn(
            "padding: max(12px, env(safe-area-inset-top)) 10px max(28px, calc(env(safe-area-inset-bottom) + 28px));",
            self.portal_template,
        )
        self.assertIn("#step-attendance-actions .selection-grid .selection-option", self.portal_template)
        self.assertIn("min-height: 76px;", self.portal_template)
        self.assertIn("flex-direction: row;", self.portal_template)
        self.assertIn("font-size: 28px;", self.portal_template)
        self.assertIn("#step-attendance-actions .selection-grid .selection-option > span", self.portal_template)
        self.assertIn("display: none;", self.portal_template)
        self.assertIn("@media (max-height: 720px)", self.portal_template)

    def test_mobile_clock_camera_uses_dynamic_full_viewport_height(self):
        self.assertIn("--portal-viewport-height: 100dvh;", self.portal_template)
        self.assertIn("height: var(--portal-viewport-height, 100dvh);", self.portal_template)
        self.assertIn("min-height: var(--portal-viewport-height, 100dvh);", self.portal_template)
        self.assertIn("function syncPortalViewportHeight()", self.portal_template)
        self.assertIn("window.visualViewport.height", self.portal_template)
        self.assertIn("window.addEventListener('orientationchange', syncPortalViewportHeight", self.portal_template)
        self.assertIn("window.visualViewport.addEventListener('resize', syncPortalViewportHeight", self.portal_template)
        self.assertIn("position: absolute;", self.portal_template)
        self.assertIn("min-width: 100%;", self.portal_template)
        self.assertIn("min-height: 100%;", self.portal_template)

    def test_attendance_history_metrics_have_scoped_colors(self):
        metric_classes = (
            "attendance-history-metric--clock-in",
            "attendance-history-metric--clock-out",
            "attendance-history-metric--working-hours",
            "attendance-history-metric--breaks",
            "attendance-history-metric--lunch",
        )
        for metric_class in metric_classes:
            self.assertIn(metric_class, self.portal_template)

        self.assertIn(
            ".attendance-history-row .attendance-history-metric--clock-in",
            self.portal_template,
        )
        self.assertIn(
            ".attendance-history-row .attendance-history-metric--clock-out",
            self.portal_template,
        )
        self.assertIn(
            ".attendance-history-row .attendance-history-metric--working-hours",
            self.portal_template,
        )
        self.assertIn(
            ".attendance-history-row .attendance-history-metric--breaks",
            self.portal_template,
        )
        self.assertIn(
            ".attendance-history-row .attendance-history-metric--lunch",
            self.portal_template,
        )
        self.assertIn("background: #f0fdf4;", self.portal_template)
        self.assertIn("background: #fef2f2;", self.portal_template)
        self.assertIn("background: #eff6ff;", self.portal_template)
        self.assertIn("background: #fffbeb;", self.portal_template)
        self.assertIn("background: #faf5ff;", self.portal_template)

    def test_working_hours_status_displays_completed_attendance(self):
        self.assertIn("function attendanceWorkedStatusText(state)", self.portal_template)
        self.assertIn("const totalSeconds = workedTotalSecondsFromState(state);", self.portal_template)
        self.assertIn("return totalSeconds > 0 ? formatDurationHMS(totalSeconds) : '--:--';", self.portal_template)
        self.assertNotIn("if (!state.is_clocked_in) {\n                return '--:--';", self.portal_template)

    def test_working_hours_status_is_clock_in_gated(self):
        self.assertIn("const clockInMs = parsePortalDateMs(state.clock_in_datetime);", self.portal_template)
        self.assertIn("if (clockInMs === null) {\n                return 0;", self.portal_template)
        self.assertIn("if (parsePortalDateMs(state.clock_in_datetime) === null) {", self.portal_template)
        self.assertIn("return Math.max(0, totalSeconds);", self.portal_template)
        worked_duration_function = self.portal_template.split(
            "function workedTotalSecondsFromState", 1
        )[1].split("function attendanceWorkedStatusText", 1)[0]
        self.assertNotIn("const elapsedSincePayload", worked_duration_function)

    def test_saved_map_fits_user_and_full_geofence_bounds(self):
        self.assertIn("L.latLng(pointLatitude, pointLongitude).toBounds(radius)", self.portal_template)
        self.assertIn("savedSelfieMapView(boundsPoints, w, h)", self.portal_template)
        self.assertIn("const fitScale = Math.min(availableWidth / xSpan, availableHeight / ySpan);", self.portal_template)
        self.assertIn("radius: 0", self.portal_template)
        self.assertIn("radius: radius", self.portal_template)

    def test_saved_map_keeps_tile_failure_fallback(self):
        self.assertIn("const renderedTiles = await drawSavedSelfieMapTiles(ctx, mapX, mapY, mapW, mapH);", self.portal_template)
        self.assertIn("if (!renderedTiles) {", self.portal_template)
        self.assertIn("drawSavedSelfieMap(ctx, mapX, mapY, mapW, mapH);", self.portal_template)


class PortalFaceDetectionEndpointTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @staticmethod
    def _employee(face_detection_enabled):
        company = SimpleNamespace(
            _meta=object(),
            face_detection=SimpleNamespace(start=face_detection_enabled),
        )
        return SimpleNamespace(
            employee_work_info=SimpleNamespace(company_id=company),
        )

    def test_face_detection_is_disabled_for_the_client_gate(self):
        self.assertFalse(_portal_face_detection_required(self._employee(True)))
        self.assertFalse(_portal_face_detection_required(self._employee(False)))

    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._require_verified_pin", return_value=(True, ""))
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_all_portal_attendance_endpoints_do_not_reject_missing_or_false_face(
        self,
        _ip_allowed_mock,
        _pin_mock,
        employee_model,
        _auto_checkout_mock,
    ):
        with patch("attendance.views.portal._geofence_check", return_value=None):
            employee_model.objects.get.return_value = MagicMock(
                employee_work_info=MagicMock()
            )
            endpoint_cases = (
                (public_clock_in, "/attendance/portal/clock-in/", {"employee_id": "1"}),
                (public_clock_out, "/attendance/portal/clock-out/", {"employee_id": "1"}),
                (
                    public_activity_transition,
                    "/attendance/portal/activity-transition/",
                    {
                        "employee_id": "1",
                        "activity_type": "break",
                        "transition": "start",
                    },
                ),
            )

            for endpoint, path, data in endpoint_cases:
                for face_value in (None, "false"):
                    request_data = dict(data)
                    if face_value is not None:
                        request_data["face_detected"] = face_value
                    response = endpoint(self.factory.post(path, request_data))
                    payload = json.loads(response.content)

                    self.assertNotEqual(
                        payload.get("message"),
                        "Show one face in the camera before continuing.",
                    )
                    self.assertFalse(payload.get("face_detection_required", False))


class PortalAutoCheckoutTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _auto_checkout_context(self, schedule=None, activity_type="work"):
        employee = MagicMock()
        shift = object()
        shift_day = object()

        activity = SimpleNamespace(
            attendance_date=date(2026, 6, 5),
            clock_in_date=date(2026, 6, 5),
            clock_in=time(9, 0),
            in_datetime=datetime(2026, 6, 5, 9, 0, 0),
            shift_day=shift_day,
            activity_type=activity_type,
        )
        attendance = SimpleNamespace(
            shift_id=shift,
            attendance_day=shift_day,
        )
        schedule = schedule or SimpleNamespace(
            is_auto_punch_out_enabled=True,
            auto_punch_out_time=time(17, 30),
            start_time=time(9, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )
        return employee, activity, attendance, schedule

    @patch("attendance.views.portal.clock_out_attendance_and_activity")
    @patch("attendance.views.portal.EmployeeShiftSchedule")
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal._open_portal_activity")
    def test_auto_checkout_closes_open_work_activity_after_configured_time(
        self,
        open_activity_mock,
        attendance_model,
        schedule_model,
        clock_out_helper,
    ):
        employee, activity, attendance, schedule = self._auto_checkout_context()
        open_activity_mock.return_value = activity
        attendance_model.objects.filter.return_value.first.return_value = attendance
        schedule_model.objects.filter.return_value.first.return_value = schedule
        clock_out_helper.return_value = attendance

        result = _maybe_auto_checkout_employee(
            employee,
            current_time=datetime(2026, 6, 5, 18, 0, 0),
        )

        self.assertEqual(result, attendance)
        clock_out_helper.assert_called_once_with(
            employee=employee,
            date_today=date(2026, 6, 5),
            now="17:30",
            out_datetime=datetime(2026, 6, 5, 17, 30, 0),
            auto_validate=True,
            auto_approve_overtime=False,
            is_auto_punch_out=True,
        )

    @patch("attendance.views.portal.clock_out_attendance_and_activity")
    @patch("attendance.views.portal.EmployeeShiftSchedule")
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal._open_portal_activity")
    def test_auto_checkout_does_nothing_before_configured_time(
        self,
        open_activity_mock,
        attendance_model,
        schedule_model,
        clock_out_helper,
    ):
        employee, activity, attendance, schedule = self._auto_checkout_context()
        open_activity_mock.return_value = activity
        attendance_model.objects.filter.return_value.first.return_value = attendance
        schedule_model.objects.filter.return_value.first.return_value = schedule

        result = _maybe_auto_checkout_employee(
            employee,
            current_time=datetime(2026, 6, 5, 17, 0, 0),
        )

        self.assertIsNone(result)
        clock_out_helper.assert_not_called()

    @patch("attendance.views.portal.clock_out_attendance_and_activity")
    @patch("attendance.views.portal.EmployeeShiftSchedule")
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal._open_portal_activity")
    def test_auto_checkout_requires_enabled_schedule_and_time(
        self,
        open_activity_mock,
        attendance_model,
        schedule_model,
        clock_out_helper,
    ):
        schedules = [
            SimpleNamespace(
                is_auto_punch_out_enabled=False,
                auto_punch_out_time=time(17, 30),
                start_time=time(9, 0),
                end_time=time(17, 0),
                is_night_shift=False,
            ),
            SimpleNamespace(
                is_auto_punch_out_enabled=True,
                auto_punch_out_time=None,
                start_time=time(9, 0),
                end_time=time(17, 0),
                is_night_shift=False,
            ),
        ]

        for schedule in schedules:
            with self.subTest(schedule=schedule):
                employee, activity, attendance, _schedule = self._auto_checkout_context(
                    schedule=schedule
                )
                open_activity_mock.return_value = activity
                attendance_model.objects.filter.return_value.first.return_value = attendance
                schedule_model.objects.filter.return_value.first.return_value = schedule

                result = _maybe_auto_checkout_employee(
                    employee,
                    current_time=datetime(2026, 6, 5, 18, 0, 0),
                )

                self.assertIsNone(result)

        clock_out_helper.assert_not_called()

    @patch("attendance.views.portal.clock_out_attendance_and_activity")
    @patch("attendance.views.portal.EmployeeShiftSchedule")
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal._open_portal_activity")
    def test_auto_checkout_uses_next_day_for_night_shift_checkout_time(
        self,
        open_activity_mock,
        attendance_model,
        schedule_model,
        clock_out_helper,
    ):
        schedule = SimpleNamespace(
            is_auto_punch_out_enabled=True,
            auto_punch_out_time=time(6, 30),
            start_time=time(22, 0),
            end_time=time(6, 0),
            is_night_shift=True,
        )
        employee, activity, attendance, _schedule = self._auto_checkout_context(
            schedule=schedule
        )
        activity.clock_in = time(22, 0)
        activity.in_datetime = datetime(2026, 6, 5, 22, 0, 0)
        open_activity_mock.return_value = activity
        attendance_model.objects.filter.return_value.first.return_value = attendance
        schedule_model.objects.filter.return_value.first.return_value = schedule
        clock_out_helper.return_value = attendance

        result = _maybe_auto_checkout_employee(
            employee,
            current_time=datetime(2026, 6, 6, 7, 0, 0),
        )

        self.assertEqual(result, attendance)
        clock_out_helper.assert_called_once_with(
            employee=employee,
            date_today=date(2026, 6, 6),
            now="06:30",
            out_datetime=datetime(2026, 6, 6, 6, 30, 0),
            auto_validate=True,
            auto_approve_overtime=False,
            is_auto_punch_out=True,
        )

    @patch("attendance.views.portal.clock_out_attendance_and_activity")
    @patch("attendance.views.portal.EmployeeShiftSchedule")
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal._open_portal_activity")
    def test_auto_checkout_skips_non_work_activity(
        self,
        open_activity_mock,
        attendance_model,
        schedule_model,
        clock_out_helper,
    ):
        employee, activity, attendance, schedule = self._auto_checkout_context(
            activity_type="break"
        )
        open_activity_mock.return_value = activity
        attendance_model.objects.filter.return_value.first.return_value = attendance
        schedule_model.objects.filter.return_value.first.return_value = schedule

        result = _maybe_auto_checkout_employee(
            employee,
            current_time=datetime(2026, 6, 5, 18, 0, 0),
        )

        self.assertIsNone(result)
        clock_out_helper.assert_not_called()

    @patch("attendance.views.portal._portal_worked_duration_metadata", return_value={"worked_total_seconds": 30600, "worked_total_time": "08:30"})
    @patch("attendance.views.portal._portal_activity_duration_metadata", return_value={"break_total_seconds": 0, "break_total_time": "00:00", "lunch_total_seconds": 0, "lunch_total_time": "00:00"})
    @patch("attendance.views.portal._portal_break_metadata", return_value={"breaks_taken": 0, "breaks_allowed": 2, "break_minutes_allowed": 15, "lunch_minutes_allowed": 60, "break_limit_reached": False})
    @patch("attendance.views.portal._lunch_taken", return_value=False)
    @patch("attendance.views.portal._latest_portal_activity_for_date")
    @patch("attendance.views.portal._latest_portal_activity")
    @patch("attendance.views.portal._open_portal_activity", return_value=None)
    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._active_global_geofences", return_value=[])
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_employee_lookup_reflects_auto_closed_attendance(
        self,
        _ip_allowed_mock,
        _active_global_geofences_mock,
        employee_model,
        attendance_model,
        auto_checkout_mock,
        _open_activity_mock,
        latest_activity_for_date_mock,
        latest_activity_mock,
        _lunch_taken_mock,
        _break_metadata_mock,
        _activity_duration_mock,
        _worked_duration_mock,
    ):
        request = self.factory.post(
            "/attendance/portal/employee-lookup/",
            {"query": "1234567"},
        )
        attach_session(request)

        employee = MagicMock()
        employee.id = 1
        employee.employee_no = "1234567"
        employee.employee_work_info = SimpleNamespace(branch_id=None)
        employee.get_full_name.return_value = "Test Employee"
        employee.get_avatar.return_value = "/avatar.png"
        employee_model.objects.filter.return_value = [employee]

        latest_activity_mock.return_value = SimpleNamespace(
            attendance_date=date(2026, 6, 5),
            clock_in_date=date(2026, 6, 5),
            clock_in=time(9, 0),
            in_datetime=datetime(2026, 6, 5, 9, 0, 0),
            clock_out_date=date(2026, 6, 5),
            clock_out=time(17, 30),
            out_datetime=datetime(2026, 6, 5, 17, 30, 0),
        )
        latest_activity_for_date_mock.return_value = latest_activity_mock.return_value
        attendance_model.objects.filter.return_value.first.return_value = SimpleNamespace(
            attendance_clock_in_date=date(2026, 6, 5),
            attendance_clock_in=time(9, 0),
            attendance_clock_out_date=date(2026, 6, 5),
            attendance_clock_out=time(17, 30),
        )

        response = employee_lookup(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertFalse(payload["results"][0]["is_clocked_in"])
        self.assertEqual(payload["results"][0]["clock_out_datetime"], "2026-06-05T17:30:00")
        auto_checkout_mock.assert_called_once_with(employee, ANY)


class AttendanceSchedulerAutoCheckoutTests(SimpleTestCase):
    SHIFT_ID = 10
    DAY_ID = 1

    def _activity(self, **extra):
        values = {
            "pk": 1,
            "employee_id": SimpleNamespace(employee_user_id=SimpleNamespace()),
            "attendance_date": date(2026, 6, 5),
            "shift_day_id": self.DAY_ID,
        }
        values.update(extra)
        return SimpleNamespace(**values)

    def _attendance(self, activity, shift_id=None):
        return SimpleNamespace(
            employee_id=activity.employee_id,
            shift_id_id=self.SHIFT_ID if shift_id is None else shift_id,
        )

    def _run_scheduler(
        self,
        current_time,
        *,
        is_night_shift=False,
        auto_punch_out_time=time(17, 30),
        activity_ids=(1,),
        locked_activity=None,
        attendances=(),
        lock_acquired=True,
    ):
        with (
            patch("attendance.scheduler.transaction.atomic") as atomic_mock,
            patch("attendance.scheduler._auto_checkout_lock") as lock_mock,
            patch("attendance.views.clock_in_out.clock_out") as clock_out_mock,
            patch("attendance.models.Attendance") as attendance_model,
            patch("attendance.models.AttendanceActivity") as activity_model,
            patch("base.models.EmployeeShiftSchedule") as schedule_model,
            patch("attendance.scheduler.timezone.now") as now_mock,
        ):
            now_mock.return_value = timezone.make_aware(current_time)
            atomic_mock.return_value = nullcontext()
            lock_mock.return_value = nullcontext(lock_acquired)

            schedule = SimpleNamespace(
                shift_id_id=self.SHIFT_ID,
                day_id=self.DAY_ID,
                is_night_shift=is_night_shift,
                auto_punch_out_time=auto_punch_out_time,
            )
            schedule_model.objects.filter.return_value.select_related.return_value = [
                schedule
            ]
            activity_model.objects.filter.return_value.order_by.return_value.values_list.return_value = list(
                activity_ids
            )
            activity_model.objects.select_for_update.return_value.select_related.return_value.filter.return_value.order_by.return_value.first.return_value = locked_activity
            attendance_model.objects.select_for_update.return_value.filter.return_value.order_by.return_value = list(
                attendances
            )

            auto_checkout_attendance()
            return clock_out_mock

    def test_expired_schedule_clocks_out_open_activity(self):
        activity = self._activity()

        clock_out_mock = self._run_scheduler(
            datetime(2026, 6, 5, 18, 0),
            locked_activity=activity,
            attendances=[self._attendance(activity)],
        )

        clock_out_mock.assert_called_once()
        request = clock_out_mock.call_args.args[0]
        self.assertEqual(request.date, date(2026, 6, 5))
        self.assertEqual(request.time, time(17, 30))
        self.assertEqual(
            request.datetime,
            timezone.make_aware(datetime(2026, 6, 5, 17, 30)),
        )
        self.assertTrue(request.is_auto_punch_out)

    def test_night_shift_uses_next_day_checkout_date(self):
        activity = self._activity()

        clock_out_mock = self._run_scheduler(
            datetime(2026, 6, 6, 8, 0),
            is_night_shift=True,
            auto_punch_out_time=time(7, 30),
            locked_activity=activity,
            attendances=[self._attendance(activity)],
        )

        request = clock_out_mock.call_args.args[0]
        self.assertEqual(request.date, date(2026, 6, 6))
        self.assertEqual(request.time, time(7, 30))

    def test_future_checkout_is_left_open(self):
        activity = self._activity()

        clock_out_mock = self._run_scheduler(
            datetime(2026, 6, 5, 17, 0),
            locked_activity=activity,
            attendances=[self._attendance(activity)],
        )

        clock_out_mock.assert_not_called()

    def test_activity_closed_by_another_run_is_skipped(self):
        activity = self._activity()

        clock_out_mock = self._run_scheduler(
            datetime(2026, 6, 5, 18, 0),
            locked_activity=None,
            attendances=[self._attendance(activity)],
        )

        clock_out_mock.assert_not_called()

    def test_checkout_before_clock_in_is_skipped(self):
        # Activity misdated to the previous day: the computed checkout
        # (Jun 5 23:59) is before the real clock-in (Jun 6 07:37).
        activity = self._activity(
            in_datetime=timezone.make_aware(datetime(2026, 6, 6, 7, 37)),
        )

        clock_out_mock = self._run_scheduler(
            datetime(2026, 6, 6, 9, 0),
            auto_punch_out_time=time(23, 59),
            locked_activity=activity,
            attendances=[self._attendance(activity)],
        )

        clock_out_mock.assert_not_called()

    def test_attendance_on_shift_without_auto_punch_schedule_is_left_open(self):
        activity = self._activity()

        clock_out_mock = self._run_scheduler(
            datetime(2026, 6, 5, 18, 0),
            locked_activity=activity,
            attendances=[self._attendance(activity, shift_id=999)],
        )

        clock_out_mock.assert_not_called()

    def test_activity_without_open_attendance_is_left_open(self):
        clock_out_mock = self._run_scheduler(
            datetime(2026, 6, 5, 18, 0),
            locked_activity=self._activity(),
            attendances=[],
        )

        clock_out_mock.assert_not_called()

    def test_picks_the_attendance_whose_shift_has_a_schedule(self):
        activity = self._activity()

        clock_out_mock = self._run_scheduler(
            datetime(2026, 6, 5, 18, 0),
            locked_activity=activity,
            attendances=[
                self._attendance(activity, shift_id=999),
                self._attendance(activity),
            ],
        )

        clock_out_mock.assert_called_once()

    def test_skips_when_another_worker_holds_the_lock(self):
        activity = self._activity()

        clock_out_mock = self._run_scheduler(
            datetime(2026, 6, 5, 18, 0),
            locked_activity=activity,
            attendances=[self._attendance(activity)],
            lock_acquired=False,
        )

        clock_out_mock.assert_not_called()


class PortalActivityDurationTests(SimpleTestCase):
    def _activity(self, start, end=None, clock_out=None):
        return SimpleNamespace(
            in_datetime=start,
            out_datetime=end,
            clock_in_date=None,
            clock_in=None,
            clock_out_date=None,
            clock_out=clock_out,
        )

    @patch("attendance.views.portal.AttendanceActivity")
    def test_activity_total_sums_multiple_break_rows(self, attendance_activity_model):
        employee = object()
        attendance_date = date(2026, 6, 5)
        attendance_activity_model.objects.filter.return_value = [
            self._activity(
                datetime(2026, 6, 5, 10, 0, 0),
                datetime(2026, 6, 5, 10, 15, 0),
            ),
            self._activity(
                datetime(2026, 6, 5, 15, 0, 0),
                datetime(2026, 6, 5, 15, 10, 0),
            ),
        ]

        total_seconds = _portal_activity_total_seconds(
            employee,
            attendance_date,
            "break",
            datetime(2026, 6, 5, 16, 0, 0),
        )

        self.assertEqual(total_seconds, 1500)
        attendance_activity_model.objects.filter.assert_called_once_with(
            employee_id=employee,
            attendance_date=attendance_date,
            activity_type="break",
        )

    @patch("attendance.views.portal.AttendanceActivity")
    def test_activity_total_sums_lunch_rows(self, attendance_activity_model):
        employee = object()
        attendance_date = date(2026, 6, 5)
        attendance_activity_model.objects.filter.return_value = [
            self._activity(
                datetime(2026, 6, 5, 12, 0, 0),
                datetime(2026, 6, 5, 12, 45, 0),
            ),
        ]

        total_seconds = _portal_activity_total_seconds(
            employee,
            attendance_date,
            "lunch",
            datetime(2026, 6, 5, 16, 0, 0),
        )

        self.assertEqual(total_seconds, 2700)
        attendance_activity_model.objects.filter.assert_called_once_with(
            employee_id=employee,
            attendance_date=attendance_date,
            activity_type="lunch",
        )

    @patch("attendance.views.portal.AttendanceActivity")
    def test_activity_total_ignores_missing_or_invalid_times(
        self,
        attendance_activity_model,
    ):
        attendance_activity_model.objects.filter.return_value = [
            self._activity(None, datetime(2026, 6, 5, 10, 15, 0)),
            self._activity("bad-start", "bad-end", clock_out="bad-end"),
        ]

        total_seconds = _portal_activity_total_seconds(
            object(),
            date(2026, 6, 5),
            "break",
            datetime(2026, 6, 5, 16, 0, 0),
        )

        self.assertEqual(total_seconds, 0)

    @patch("attendance.views.portal.AttendanceActivity")
    def test_activity_total_includes_open_current_activity(
        self,
        attendance_activity_model,
    ):
        attendance_activity_model.objects.filter.return_value = [
            self._activity(datetime(2026, 6, 5, 14, 0, 0)),
        ]

        total_seconds = _portal_activity_total_seconds(
            object(),
            date(2026, 6, 5),
            "break",
            datetime(2026, 6, 5, 14, 20, 0),
        )

        self.assertEqual(total_seconds, 1200)

    @patch("attendance.views.portal.Attendance")
    def test_worked_duration_uses_attendance_clock_times(self, attendance_model):
        employee = object()
        attendance_date = date(2026, 6, 5)
        attendance_model.objects.filter.return_value.first.return_value = SimpleNamespace(
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=datetime(2026, 6, 5, 9, 0, 0).time(),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=datetime(2026, 6, 5, 17, 0, 0).time(),
        )

        metadata = _portal_worked_duration_metadata(
            employee,
            attendance_date,
            datetime(2026, 6, 5, 18, 0, 0),
        )

        self.assertEqual(metadata["worked_total_seconds"], 28800)
        self.assertEqual(metadata["worked_total_time"], "08:00")
        attendance_model.objects.filter.assert_called_once_with(
            employee_id=employee,
            attendance_date=attendance_date,
        )

    @patch("attendance.views.portal.Attendance")
    def test_worked_duration_does_not_subtract_lunch_or_break(self, attendance_model):
        attendance_date = date(2026, 6, 5)
        attendance_model.objects.filter.return_value.first.return_value = SimpleNamespace(
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=datetime(2026, 6, 5, 9, 0, 0).time(),
            attendance_clock_out_date=None,
            attendance_clock_out=None,
        )

        metadata = _portal_worked_duration_metadata(
            object(),
            attendance_date,
            datetime(2026, 6, 5, 14, 30, 0),
        )

        self.assertEqual(metadata["worked_total_seconds"], 19800)
        self.assertEqual(metadata["worked_total_time"], "05:30")


class PortalEmployeeShiftScheduleTests(TestCase):
    def setUp(self):
        _thread_locals.request = None
        self.manager_user = User.objects.create_user(
            username="portal-shift-manager",
            email="portal-shift-manager@example.com",
            password="test",
        )
        self.manager = Employee.objects.create(
            employee_no="MGR-SHIFT",
            employee_user_id=self.manager_user,
            employee_first_name="Shift",
            employee_last_name="Manager",
            email="portal-shift-manager@example.com",
            phone="0000000001",
        )
        self.employee = Employee.objects.create(
            employee_no="2022785",
            employee_first_name="Portal",
            employee_last_name="Employee",
            email="portal-shift@example.com",
            phone="0000000000",
        )
        self.base_shift = EmployeeShift.objects.create(employee_shift="Base Shift")
        EmployeeWorkInformation.objects.update_or_create(
            employee_id=self.employee,
            defaults={
                "shift_id": self.base_shift,
                "pin": "123456",
                "reporting_manager_id": self.manager,
            },
        )
        self.employee.refresh_from_db()
        self.monday = EmployeeShiftDay.objects.get_or_create(day="monday")[0]
        self.tuesday = EmployeeShiftDay.objects.get_or_create(day="tuesday")[0]
        self.wednesday = EmployeeShiftDay.objects.get_or_create(day="wednesday")[0]
        self.thursday = EmployeeShiftDay.objects.get_or_create(day="thursday")[0]
        self.friday = EmployeeShiftDay.objects.get_or_create(day="friday")[0]
        self.sunday = EmployeeShiftDay.objects.get_or_create(day="sunday")[0]
        EmployeeShiftSchedule.objects.create(
            shift_id=self.base_shift,
            day=self.monday,
            minimum_working_hour="09:00",
            start_time=time(8, 0),
            end_time=time(17, 0),
        )
        EmployeeShiftSchedule.objects.create(
            shift_id=self.base_shift,
            day=self.tuesday,
            minimum_working_hour="09:00",
            start_time=time(9, 0),
            end_time=time(18, 0),
        )

    def _portal_shift_request(self, status="pending", **overrides):
        owned_shift = ensure_employee_owned_shift(self.employee)
        values = {
            "employee_id": self.employee,
            "shift_id": owned_shift,
            "previous_shift_id": owned_shift,
            "requested_date": date(2026, 9, 28),
            "is_permanent_shift": True,
            "description": "Portal shift request",
            "request_source": "portal",
            "requested_day": self.monday,
            "requested_start_time": time(7, 30),
            "requested_end_time": time(16, 30),
            "requested_minimum_working_hour": "09:00",
            "reporting_manager_id": self.manager,
            "approved": status == "approved",
            "canceled": status == "rejected",
        }
        values.update(overrides)
        return ShiftRequest.objects.create(**values)

    def test_employee_schedule_change_updates_only_the_selected_weekday(self):
        owned_shift = ensure_employee_owned_shift(self.employee)
        update_employee_shift_schedule(
            self.employee,
            self.monday,
            time(7, 0),
            time(16, 0),
        )

        monday_context = _portal_effective_schedule(
            self.employee,
            date(2026, 9, 28),
        )
        tuesday_context = _portal_effective_schedule(
            self.employee,
            date(2026, 9, 29),
        )
        self.assertEqual(monday_context[2]["start_time"], time(7, 0))
        self.assertEqual(monday_context[2]["end_time"], time(16, 0))
        self.assertEqual(tuesday_context[2]["start_time"], time(9, 0))
        self.assertEqual(tuesday_context[2]["end_time"], time(18, 0))
        self.assertEqual(self.employee.employee_work_info.shift_id_id, owned_shift.pk)

    def test_each_employee_gets_an_independent_schedule_copy(self):
        other_employee = Employee.objects.create(
            employee_no="2022786",
            employee_first_name="Other",
            employee_last_name="Employee",
            email="other-independent@example.com",
            phone="0000000001",
        )
        EmployeeWorkInformation.objects.update_or_create(
            employee_id=other_employee,
            defaults={"shift_id": self.base_shift},
        )

        first_shift = ensure_employee_owned_shift(self.employee)
        second_shift = ensure_employee_owned_shift(other_employee)
        self.assertNotEqual(first_shift.pk, second_shift.pk)

        update_employee_shift_schedule(
            self.employee,
            self.monday,
            time(20, 0),
            time(5, 0),
        )

        first_schedule = EmployeeShiftSchedule.objects.get(
            shift_id=first_shift,
            day=self.monday,
        )
        second_schedule = EmployeeShiftSchedule.objects.get(
            shift_id=second_shift,
            day=self.monday,
        )
        self.assertTrue(first_schedule.is_night_shift)
        self.assertEqual(first_schedule.start_time, time(20, 0))
        self.assertEqual(first_schedule.end_time, time(5, 0))
        self.assertFalse(second_schedule.is_night_shift)
        self.assertEqual(second_schedule.start_time, time(8, 0))
        self.assertEqual(second_schedule.end_time, time(17, 0))

    def test_empty_work_information_gets_default_employee_schedule(self):
        EmployeeWorkInformation.objects.filter(employee_id=self.employee).update(
            shift_id=None
        )

        owned_shift = ensure_employee_owned_shift(self.employee)
        monday_schedule = EmployeeShiftSchedule.objects.get(
            shift_id=owned_shift,
            day=self.monday,
        )
        saturday_schedule = EmployeeShiftSchedule.objects.get(
            shift_id=owned_shift,
            day__day="saturday",
        )
        self.assertEqual(monday_schedule.start_time, time(8, 0))
        self.assertEqual(monday_schedule.end_time, time(17, 0))
        self.assertTrue(saturday_schedule.is_rest_day)

    def test_portal_shift_payload_uses_assigned_shift_default_when_weekday_is_missing(self):
        owned_shift = ensure_employee_owned_shift(self.employee)
        EmployeeShiftSchedule._base_manager.filter(shift_id=owned_shift).delete()
        saturday = EmployeeShiftDay.objects.get_or_create(day="saturday")[0]
        EmployeeShiftSchedule._base_manager.create(
            shift_id=owned_shift,
            day=saturday,
            minimum_working_hour="08:00",
            start_time=time(10, 0),
            end_time=time(19, 0),
        )

        payload = _portal_shift_payload(self.employee, date(2026, 10, 4))

        self.assertTrue(payload["configured"])
        self.assertEqual(payload["start_time"], "10:00")
        self.assertEqual(payload["end_time"], "19:00")

    def test_employee_view_creates_employee_owned_shift_schedule(self):
        context = _portal_schedule_context(
            self.employee,
            date(2026, 9, 28),
            persist=True,
        )

        self.assertEqual(context["shift"].employee_shift, "2022785_shift")
        self.employee.refresh_from_db()
        self.assertEqual(
            self.employee.employee_work_info.shift_id.owner_employee_id,
            self.employee.pk,
        )
        employee_schedule = EmployeeShiftSchedule.objects.get(
            shift_id=context["shift"],
            day=self.monday,
        )
        self.assertEqual(employee_schedule.start_time, time(8, 0))
        self.assertEqual(employee_schedule.end_time, time(17, 0))

    def test_work_information_shift_is_cloned_into_employee_schedule(self):
        selected_shift = EmployeeShift.objects.create(employee_shift="Shift B")
        EmployeeShiftSchedule.objects.create(
            shift_id=selected_shift,
            day=self.monday,
            minimum_working_hour="10:00",
            start_time=time(10, 0),
            end_time=time(19, 0),
        )

        work_info = EmployeeWorkInformation.objects.get(employee_id=self.employee)
        work_info.shift_id = selected_shift
        work_info.save(update_fields=["shift_id"])

        synchronized = synchronize_portal_attendance_shift(
            self.employee,
            datetime(2026, 9, 28, 9, 0),
        )

        self.assertIsNone(synchronized)
        work_info.refresh_from_db()
        self.assertNotEqual(work_info.shift_id, selected_shift)
        self.assertEqual(work_info.shift_id.owner_employee_id, self.employee.pk)
        employee_schedule = EmployeeShiftSchedule.objects.get(
            shift_id=work_info.shift_id,
            day=self.monday,
        )
        self.assertEqual(employee_schedule.start_time, time(10, 0))
        self.assertEqual(employee_schedule.end_time, time(19, 0))

    @patch(
        "attendance.views.portal.get_real_now",
        return_value=datetime(2026, 9, 28, 10, 0),
    )
    def test_admin_schedule_change_updates_current_portal_attendance_and_employee_shift(
        self,
        _now_mock,
    ):
        employee_shift = ensure_employee_owned_shift(self.employee)
        current_attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=date(2026, 9, 28),
            attendance_day=self.monday,
            shift_id=employee_shift,
            attendance_clock_in_date=date(2026, 9, 28),
            attendance_clock_in=time(7, 30),
            minimum_hour="09:00",
        )
        historical_attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=date(2026, 9, 27),
            attendance_day=self.sunday,
            shift_id=employee_shift,
            attendance_clock_in_date=date(2026, 9, 27),
            attendance_clock_in=time(8, 0),
            minimum_hour="09:00",
        )

        source_schedule = EmployeeShiftSchedule.objects.get(
            shift_id=employee_shift,
            day=self.monday,
        )
        source_schedule.minimum_working_hour = "07:30"
        source_schedule.start_time = time(7, 30)
        source_schedule.end_time = time(16, 30)
        source_schedule.save()

        synchronize_portal_attendance_shift(
            self.employee,
            datetime(2026, 9, 28, 10, 0),
        )

        employee_schedule = EmployeeShiftSchedule.objects.get(
            shift_id=employee_shift,
            day=self.monday,
        )
        self.assertEqual(employee_schedule.start_time, time(7, 30))
        self.assertEqual(employee_schedule.end_time, time(16, 30))
        current_attendance.refresh_from_db()
        historical_attendance.refresh_from_db()
        # Every shift schedule is fixed at a 9-hour minimum.
        self.assertEqual(current_attendance.minimum_hour, "09:00")
        self.assertEqual(current_attendance.shift_id, employee_shift)
        self.assertEqual(historical_attendance.minimum_hour, "09:00")

        payload = _portal_shift_payload(self.employee, date(2026, 9, 28))
        self.assertEqual(payload["start_time"], "07:30")
        self.assertEqual(payload["end_time"], "16:30")

    def test_template_changes_do_not_change_another_employee_schedule(self):
        first_shift = ensure_employee_owned_shift(self.employee)
        other_employee = Employee.objects.create(
            employee_no="2022786",
            employee_first_name="Other",
            employee_last_name="Employee",
            email="other-portal-shift@example.com",
            phone="0000000001",
        )
        EmployeeWorkInformation.objects.update_or_create(
            employee_id=other_employee,
            defaults={"shift_id": self.base_shift},
        )
        second_shift = ensure_employee_owned_shift(other_employee)
        source_schedule = EmployeeShiftSchedule.objects.get(
            shift_id=self.base_shift,
            day=self.monday,
        )
        source_schedule.start_time = time(10, 0)
        source_schedule.end_time = time(19, 0)
        source_schedule.save()

        first_schedule = EmployeeShiftSchedule.objects.get(
            shift_id=first_shift,
            day=self.monday,
        )
        second_schedule = EmployeeShiftSchedule.objects.get(
            shift_id=second_shift,
            day=self.monday,
        )
        self.assertEqual(first_schedule.start_time, time(8, 0))
        self.assertEqual(second_schedule.start_time, time(8, 0))

    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 9, 28, 9, 0))
    def test_current_attendance_sync_uses_portal_shift_and_preserves_history(
        self,
        _now_mock,
    ):
        current_attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=date(2026, 9, 28),
            shift_id=self.base_shift,
            attendance_day=self.monday,
            attendance_clock_in_date=date(2026, 9, 28),
            attendance_clock_in=time(8, 0),
            minimum_hour="09:00",
        )
        historical_attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=date(2026, 9, 27),
            shift_id=self.base_shift,
            attendance_day=self.sunday,
            attendance_clock_in_date=date(2026, 9, 27),
            attendance_clock_in=time(8, 0),
            minimum_hour="09:00",
        )

        synchronized = synchronize_portal_attendance_shift(self.employee)

        self.assertIsNotNone(synchronized)
        current_attendance.refresh_from_db()
        historical_attendance.refresh_from_db()
        self.assertEqual(current_attendance.shift_id.employee_shift, "2022785_shift")
        self.assertEqual(historical_attendance.shift_id, self.base_shift)

    def _get_shift_schedule(self):
        request = RequestFactory().get(
            "/attendance/portal/shift-schedule/",
            {"employee_id": str(self.employee.id)},
        )
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": str(self.employee.id),
            "verified_at": datetime.now().timestamp(),
        }
        previous_request = getattr(_thread_locals, "request", None)
        _thread_locals.request = request
        try:
            with patch(
                "attendance.views.portal._send_portal_shift_change_email",
                return_value=True,
            ):
                return portal_shift_schedule(request)
        finally:
            _thread_locals.request = previous_request

    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 9, 28, 9, 0))
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_portal_shift_refresh_reconciles_current_attendance(
        self,
        _ip_allowed_mock,
        _now_mock,
    ):
        attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=date(2026, 9, 28),
            shift_id=self.base_shift,
            attendance_day=self.monday,
            attendance_clock_in_date=date(2026, 9, 28),
            attendance_clock_in=time(8, 0),
            minimum_hour="09:00",
        )

        response = self._get_shift_schedule()

        self.assertTrue(json.loads(response.content)["success"])
        attendance.refresh_from_db()
        self.assertEqual(attendance.shift_id.employee_shift, "2022785_shift")

    def test_portal_shift_storage_tables_are_available(self):
        table_names = connection.introspection.table_names()

        self.assertIn(
            AttendancePortalShiftContext._meta.db_table,
            table_names,
        )
        self.assertIn(
            AttendancePortalShiftOverride._meta.db_table,
            table_names,
        )
        self.assertIn(
            AttendancePortalShiftReason._meta.db_table,
            table_names,
        )

    def _post_shift_schedule(
        self,
        start_time="07:30",
        end_time="16:30",
        reason="Schedule adjustment",
        employee_id=None,
        verified=True,
        email_sent=True,
    ):
        employee_id = employee_id or str(self.employee.id)
        request = RequestFactory().post(
            "/attendance/portal/shift-schedule/",
            {
                "employee_id": employee_id,
                "start_time": start_time,
                "end_time": end_time,
                "reason": reason,
            },
        )
        attach_session(request)
        if verified:
            request.session["portal_pin_verification"] = {
                "employee_id": employee_id,
                "verified_at": datetime.now().timestamp(),
            }
        previous_request = getattr(_thread_locals, "request", None)
        _thread_locals.request = request
        try:
            with patch(
                "attendance.views.portal._send_portal_shift_change_email",
                return_value=email_sent,
            ):
                return portal_shift_schedule(request)
        finally:
            _thread_locals.request = previous_request

    def _effective_schedule_on(self, schedule_date):
        return _portal_effective_schedule(self.employee, schedule_date)[2]

    def test_reporting_manager_email_falls_back_to_work_and_personal_email(self):
        self.manager_user.email = ""
        self.manager_user.save(update_fields=["email"])
        self.manager.email = ""
        self.manager.save(update_fields=["email"])
        manager_work_info = EmployeeWorkInformation.objects.update_or_create(
            employee_id=self.manager,
            defaults={"email": "manager.work@example.com"},
        )[0]

        self.assertEqual(
            _portal_manager_email(self.manager),
            "manager.work@example.com",
        )

        manager_work_info.email = ""
        manager_work_info.save(update_fields=["email"])
        self.manager.email = "manager.personal@example.com"
        self.manager.save(update_fields=["email"])
        self.assertEqual(
            _portal_manager_email(self.manager),
            "manager.personal@example.com",
        )

    @patch("attendance.views.portal.EmailMessage")
    def test_portal_shift_email_rejects_invalid_manager_email(self, email_message_class):
        self.manager_user.email = ""
        self.manager_user.save(update_fields=["email"])
        self.manager.email = "invalid-manager-email"
        self.manager.save(update_fields=["email"])
        EmployeeWorkInformation.objects.filter(employee_id=self.manager).update(
            email=""
        )
        shift_request = self._portal_shift_request(
            description="Invalid manager email",
        )
        request = RequestFactory().post("/attendance/portal/shift-schedule/")

        self.assertFalse(_send_portal_shift_change_email(request, shift_request))
        self.assertEqual(
            request._portal_shift_email_error_code,
            "SHIFT_EMAIL_MANAGER_EMAIL_INVALID",
        )
        email_message_class.assert_not_called()

    @patch("attendance.views.portal.EmailMessage")
    def test_portal_shift_email_reports_missing_manager_email(self, email_message_class):
        self.manager_user.email = ""
        self.manager_user.save(update_fields=["email"])
        self.manager.email = ""
        self.manager.save(update_fields=["email"])
        EmployeeWorkInformation.objects.filter(employee_id=self.manager).update(
            email=""
        )
        shift_request = self._portal_shift_request(
            description="Missing manager email",
        )
        request = RequestFactory().post("/attendance/portal/shift-schedule/")

        self.assertFalse(_send_portal_shift_change_email(request, shift_request))
        self.assertEqual(
            request._portal_shift_email_error_code,
            "SHIFT_EMAIL_MANAGER_EMAIL_MISSING",
        )
        email_message_class.assert_not_called()

    @patch("attendance.views.portal.EmailMessage")
    @patch("attendance.views.portal.ConfiguredEmailBackend")
    def test_portal_shift_email_reports_smtp_exception(
        self,
        backend_class,
        email_message_class,
    ):
        backend = MagicMock()
        backend.dynamic_from_email_with_display_name = "MDC <no-reply@example.com>"
        backend.dynamic_host = "smtp.example.com"
        backend.dynamic_port = 465
        backend_class.return_value = backend
        email_message = MagicMock()
        email_message.send.side_effect = OSError("connection refused")
        email_message_class.return_value = email_message
        shift_request = self._portal_shift_request(
            description="SMTP failure",
        )
        request = RequestFactory().post("/attendance/portal/shift-schedule/")

        self.assertFalse(_send_portal_shift_change_email(request, shift_request))
        self.assertEqual(
            request._portal_shift_email_error_code,
            "SHIFT_EMAIL_SMTP_ERROR",
        )

    @patch("attendance.views.portal.EmailMessage")
    @patch("attendance.views.portal.ConfiguredEmailBackend")
    def test_portal_shift_email_reports_smtp_rejection(
        self,
        backend_class,
        email_message_class,
    ):
        backend = MagicMock()
        backend.dynamic_from_email_with_display_name = "MDC <no-reply@example.com>"
        backend.dynamic_host = "smtp.example.com"
        backend.dynamic_port = 465
        backend_class.return_value = backend
        email_message = MagicMock()
        email_message.send.return_value = 0
        email_message_class.return_value = email_message
        shift_request = self._portal_shift_request(
            description="SMTP rejection",
        )
        request = RequestFactory().post("/attendance/portal/shift-schedule/")

        self.assertFalse(_send_portal_shift_change_email(request, shift_request))
        self.assertEqual(
            request._portal_shift_email_error_code,
            "SHIFT_EMAIL_SMTP_REJECTED",
        )

    @patch("attendance.views.portal.EmailMessage")
    @patch("attendance.views.portal.ConfiguredEmailBackend")
    def test_portal_shift_email_uses_employee_shift_request_view(
        self,
        backend_class,
        email_message_class,
    ):
        company = Company.objects.create(
            company="Portal Shift Company",
            address="HQ",
            country="PH",
            state="NCR",
            city="Manila",
            zip="1000",
        )
        work_info = self.employee.employee_work_info
        work_info.company_id = company
        work_info.save(update_fields=["company_id"])
        backend = MagicMock()
        backend.dynamic_from_email_with_display_name = "MDC <no-reply@example.com>"
        backend_class.return_value = backend
        email_message = MagicMock()
        email_message.send.return_value = 1
        email_message_class.return_value = email_message
        shift_request = self._portal_shift_request(
            description="Use shared shift request page"
        )

        request = RequestFactory().post("/attendance/portal/shift-schedule/")
        self.assertTrue(_send_portal_shift_change_email(request, shift_request))

        backend_class.assert_called_once_with(company=company)
        body = email_message_class.call_args.kwargs["body"]
        self.assertEqual(
            email_message_class.call_args.kwargs["cc"],
            ["portal-shift@example.com"],
        )
        expected_url = (
            f"/employee/shift-request-view/?shift_request_id={shift_request.pk}"
        )
        self.assertIn(expected_url, body)
        self.assertNotIn("/attendance/portal/shift-change/", body)

    @patch("attendance.views.portal.EmailMessage")
    @patch("attendance.views.portal.ConfiguredEmailBackend")
    def test_portal_shift_email_prefers_employee_work_email_for_cc(
        self,
        backend_class,
        email_message_class,
    ):
        backend = MagicMock()
        backend.dynamic_from_email_with_display_name = "MDC <no-reply@example.com>"
        backend_class.return_value = backend
        email_message = MagicMock()
        email_message.send.return_value = 1
        email_message_class.return_value = email_message
        EmployeeWorkInformation.objects.update_or_create(
            employee_id=self.employee,
            defaults={"email": "approval-work@example.com"},
        )
        shift_request = self._portal_shift_request(description="Use work email")

        request = RequestFactory().post("/attendance/portal/shift-schedule/")
        self.assertTrue(_send_portal_shift_change_email(request, shift_request))

        self.assertEqual(
            email_message_class.call_args.kwargs["cc"],
            ["approval-work@example.com"],
        )

    @patch("attendance.views.portal.EmailMessage")
    @patch("attendance.views.portal.ConfiguredEmailBackend")
    def test_portal_shift_decision_email_is_sent_to_employee(
        self,
        backend_class,
        email_message_class,
    ):
        backend = MagicMock()
        backend.dynamic_from_email_with_display_name = "MDC <no-reply@example.com>"
        backend_class.return_value = backend
        email_message = MagicMock()
        email_message.send.return_value = 1
        email_message_class.return_value = email_message
        shift_request = self._portal_shift_request(
            status="approved",
            decision_note="Approved by reporting manager.",
            description="Decision email",
        )

        request = RequestFactory().post("/attendance/portal/shift-change/")
        self.assertTrue(
            _send_portal_shift_change_decision_email(request, shift_request)
        )

        kwargs = email_message_class.call_args.kwargs
        self.assertEqual(kwargs["to"], ["portal-shift@example.com"])
        self.assertIn("Approved", kwargs["subject"])
        self.assertIn("approved", kwargs["body"])
        self.assertIn("Approved by reporting manager.", kwargs["body"])

    @patch("attendance.views.portal.EmailMessage")
    @patch("attendance.views.portal.ConfiguredEmailBackend")
    def test_portal_shift_decision_email_uses_rejected_status(
        self,
        backend_class,
        email_message_class,
    ):
        backend = MagicMock()
        backend.dynamic_from_email_with_display_name = "MDC <no-reply@example.com>"
        backend_class.return_value = backend
        email_message = MagicMock()
        email_message.send.return_value = 1
        email_message_class.return_value = email_message
        shift_request = self._portal_shift_request(
            status="rejected",
            decision_note="Rejected by reporting manager.",
            description="Rejected decision email",
        )

        request = RequestFactory().post("/attendance/portal/shift-change/")
        self.assertTrue(
            _send_portal_shift_change_decision_email(request, shift_request)
        )

        kwargs = email_message_class.call_args.kwargs
        self.assertEqual(kwargs["to"], ["portal-shift@example.com"])
        self.assertIn("Rejected", kwargs["subject"])
        self.assertIn("rejected", kwargs["body"])

    @patch("attendance.views.portal.EmailMessage")
    @patch("attendance.views.portal.ConfiguredEmailBackend")
    def test_portal_shift_decision_email_skips_employee_without_email(
        self,
        backend_class,
        email_message_class,
    ):
        self.employee.email = ""
        self.employee.save(update_fields=["email"])
        EmployeeWorkInformation.objects.filter(employee_id=self.employee).update(email="")
        shift_request = self._portal_shift_request(
            status="approved",
            description="No employee email",
        )

        request = RequestFactory().post("/attendance/portal/shift-change/")
        self.assertFalse(
            _send_portal_shift_change_decision_email(request, shift_request)
        )
        email_message_class.assert_not_called()
        backend_class.assert_not_called()

    def test_employee_shift_request_view_shows_portal_request_to_manager_only(self):
        shift_request = self._portal_shift_request(
            description="Visible in shared shift request page"
        )
        page_url = reverse("shift-request-view")
        query = {"shift_request_id": shift_request.pk}

        self.client.force_login(self.manager_user)
        manager_response = self.client.get(page_url, query)
        self.assertEqual(manager_response.status_code, 200)
        manager_content = manager_response.content.decode()
        self.assertIn("Visible in shared shift request page", manager_content)
        self.assertIn(
            reverse("portal-shift-change-approve", args=[shift_request.pk]),
            manager_content,
        )

        self.client.logout()
        other_user = User.objects.create_user(
            username="unrelated-shift-user",
            email="unrelated-shift-user@example.com",
            password="test",
        )
        Employee.objects.create(
            employee_no="UNRELATED-SHIFT",
            employee_user_id=other_user,
            employee_first_name="Unrelated",
            employee_last_name="Employee",
            email="unrelated-shift-employee@example.com",
            phone="0000000009",
        )
        self.client.force_login(other_user)
        other_response = self.client.get(page_url, query)
        self.assertEqual(other_response.status_code, 200)
        other_content = other_response.content.decode()
        self.assertNotIn("Visible in shared shift request page", other_content)

    def test_legacy_portal_shift_review_url_redirects_to_shared_view(self):
        shift_request = self._portal_shift_request(description="Legacy link compatibility")

        self.client.force_login(self.manager_user)
        response = self.client.get(
            reverse("portal-shift-change-review", args=[shift_request.pk])
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            f"{reverse('shift-request-view')}?shift_request_id={shift_request.pk}",
        )

    @patch("attendance.views.portal._send_portal_shift_change_email", return_value=True)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 9, 28, 9, 0))
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_portal_shift_post_requires_csrf_and_accepts_token(
        self,
        _ip_allowed_mock,
        _now_mock,
        _send_email_mock,
    ):
        client = Client(enforce_csrf_checks=True)
        portal_response = client.get(reverse("public-portal"))
        self.assertEqual(portal_response.status_code, 200)
        csrf_token = client.cookies["csrftoken"].value

        session = client.session
        session["portal_pin_verification"] = {
            "employee_id": str(self.employee.pk),
            "verified_at": datetime.now().timestamp(),
        }
        session.save()

        post_data = {
            "employee_id": str(self.employee.pk),
            "start_time": "07:30",
            "end_time": "16:30",
            "reason": "CSRF regression test",
        }
        missing_token_response = client.post(
            reverse("portal-shift-schedule"),
            post_data,
        )
        self.assertEqual(missing_token_response.status_code, 403)

        response = client.post(
            reverse("portal-shift-schedule"),
            post_data,
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertNotEqual(response.status_code, 403)
        payload = response.json()
        self.assertTrue(payload["success"])
        self.assertFalse(payload["pending_approval"])
        record = ShiftRequest._base_manager.get(
            employee_id=self.employee,
            request_source="portal",
            requested_day=self.monday,
            approved=True,
            canceled=False,
        )
        self.assertEqual(record.requested_start_time, time(7, 30))
        self.assertEqual(record.requested_end_time, time(16, 30))
        self.assertEqual(payload["today_shift"]["start_time"], "07:30")
        self.assertEqual(payload["today_shift"]["end_time"], "16:30")

    def test_friday_override_does_not_carry_into_following_monday(self):
        update_employee_shift_schedule(
            self.employee,
            self.friday,
            time(10, 0),
            time(19, 0),
        )

        monday_schedule = self._effective_schedule_on(date(2026, 9, 28))

        self.assertEqual(monday_schedule["start_time"], time(8, 0))
        self.assertEqual(monday_schedule["end_time"], time(17, 0))
        self.assertIsNone(monday_schedule["override_day"])

    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 9, 28, 9, 0))
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_portal_endpoint_reads_today_shift_after_pin_verification(
        self,
        _ip_allowed_mock,
        _now_mock,
    ):
        request = RequestFactory().get(
            "/attendance/portal/shift-schedule/",
            {"employee_id": str(self.employee.id)},
        )
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": str(self.employee.id),
            "verified_at": datetime.now().timestamp(),
        }

        response = portal_shift_schedule(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertEqual(payload["today_shift"]["start_time"], "08:00")
        self.assertEqual(payload["today_shift"]["end_time"], "17:00")

    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 9, 28, 9, 0))
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_portal_shift_schedule_applies_shift_immediately(
        self,
        _ip_allowed_mock,
        _now_mock,
    ):
        response = self._post_shift_schedule()
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertFalse(payload["pending_approval"])
        self.assertEqual(payload["message"], "Shift updated.")
        work_info = EmployeeWorkInformation.objects.get(employee_id=self.employee)
        self.assertEqual(work_info.shift_id.owner_employee_id, self.employee.pk)
        schedule = EmployeeShiftSchedule._base_manager.get(
            shift_id=work_info.shift_id,
            day=self.monday,
        )
        self.assertEqual(schedule.start_time, time(7, 30))
        self.assertEqual(schedule.end_time, time(16, 30))
        record = ShiftRequest._base_manager.get(
            employee_id=self.employee,
            request_source="portal",
            requested_day=self.monday,
        )
        self.assertTrue(record.approved)
        self.assertFalse(record.canceled)
        self.assertEqual(record.approved_by, self.employee)
        self.assertIsNotNone(record.approved_at)
        self.assertEqual(record.description, "Schedule adjustment")
        self.assertEqual(record.requested_start_time, time(7, 30))
        self.assertEqual(record.requested_end_time, time(16, 30))
        self.assertEqual(payload["request_id"], record.pk)
        self.assertEqual(payload["today_shift"]["start_time"], "07:30")
        self.assertEqual(payload["today_shift"]["end_time"], "16:30")
        self.assertEqual(payload["today_shift"]["approval_status"], "approved")
        self.assertIsNone(payload["today_shift"]["pending_request_id"])

    @patch("notifications.signals.notify")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 9, 28, 9, 0))
    def test_portal_shift_change_notifies_manager_in_app_without_email(
        self,
        _now_mock,
        _ip_allowed_mock,
        notify_mock,
    ):
        with patch(
            "attendance.views.portal._send_portal_shift_change_email"
        ) as email_mock:
            request = RequestFactory().post(
                "/attendance/portal/shift-schedule/",
                {
                    "employee_id": str(self.employee.id),
                    "start_time": "07:30",
                    "end_time": "16:30",
                    "reason": "Schedule adjustment",
                },
            )
            attach_session(request)
            request.session["portal_pin_verification"] = {
                "employee_id": str(self.employee.id),
                "verified_at": datetime.now().timestamp(),
            }
            _thread_locals.request = request
            try:
                response = portal_shift_schedule(request)
            finally:
                _thread_locals.request = None
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        email_mock.assert_not_called()
        notify_mock.send.assert_called_once()
        kwargs = notify_mock.send.call_args.kwargs
        self.assertEqual(kwargs["recipient"], self.manager_user)
        self.assertIn("changed their", kwargs["verb"])
        record = ShiftRequest._base_manager.get(
            employee_id=self.employee, request_source="portal"
        )
        self.assertEqual(
            kwargs["redirect"],
            f"{reverse('shift-request-view')}?shift_request_id={record.pk}",
        )

    @patch("notifications.signals.notify")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 9, 28, 9, 0))
    def test_portal_shift_schedule_works_without_reporting_manager(
        self,
        _now_mock,
        _ip_allowed_mock,
        notify_mock,
    ):
        EmployeeWorkInformation.objects.filter(employee_id=self.employee).update(
            reporting_manager_id=None
        )

        response = self._post_shift_schedule()
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertEqual(response.status_code, 200)
        record = ShiftRequest._base_manager.get(employee_id=self.employee)
        self.assertTrue(record.approved)
        self.assertIsNone(record.reporting_manager_id)
        work_info = EmployeeWorkInformation.objects.get(employee_id=self.employee)
        schedule = EmployeeShiftSchedule._base_manager.get(
            shift_id=work_info.shift_id,
            day=self.monday,
        )
        self.assertEqual(schedule.start_time, time(7, 30))
        notify_mock.send.assert_not_called()

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 9, 28, 9, 0))
    def test_portal_shift_change_supersedes_old_pending_request(
        self,
        _now_mock,
        _ip_allowed_mock,
    ):
        old_pending = self._portal_shift_request(status="pending")

        response = self._post_shift_schedule(start_time="06:00", end_time="15:00")
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        old_pending.refresh_from_db()
        self.assertTrue(old_pending.canceled)
        self.assertFalse(old_pending.approved)
        new_record = ShiftRequest._base_manager.get(pk=payload["request_id"])
        self.assertTrue(new_record.approved)
        self.assertEqual(new_record.requested_start_time, time(6, 0))
        self.assertFalse(
            ShiftRequest._base_manager.filter(
                employee_id=self.employee,
                request_source="portal",
                approved=False,
                canceled=False,
            ).exists()
        )

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    @patch(
        "attendance.views.portal.get_real_now",
        return_value=datetime(2026, 9, 28, 21, 0),
    )
    def test_portal_shift_schedule_preserves_12_hour_display_and_night_shift(
        self,
        _now_mock,
        _ip_allowed_mock,
    ):
        response = self._post_shift_schedule(start_time="20:00", end_time="05:00")
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertEqual(payload["today_shift"]["start_display"], "8:00 PM")
        self.assertEqual(payload["today_shift"]["end_display"], "5:00 AM")
        self.assertTrue(payload["today_shift"]["is_night_shift"])
        work_info = EmployeeWorkInformation.objects.get(employee_id=self.employee)
        schedule = EmployeeShiftSchedule.objects.get(
            shift_id=work_info.shift_id,
            day=self.monday,
        )
        self.assertTrue(schedule.is_night_shift)
        self.assertEqual(schedule.start_time, time(20, 0))
        self.assertEqual(schedule.end_time, time(5, 0))
        self.assertEqual(schedule.minimum_working_hour, "09:00")
        record = ShiftRequest._base_manager.get(
            employee_id=self.employee,
            request_source="portal",
            requested_day=self.monday,
        )
        self.assertTrue(record.approved)
        self.assertEqual(record.requested_start_time, time(20, 0))
        self.assertEqual(record.requested_end_time, time(5, 0))

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 9, 28, 9, 0))
    def test_portal_shift_schedule_rejects_invalid_times(self, _now_mock, _ip_allowed_mock):
        for start_time, end_time in (("", "16:30"), ("07:30", "bad"), ("07:30", "07:30")):
            with self.subTest(start_time=start_time, end_time=end_time):
                response = self._post_shift_schedule(
                    start_time=start_time,
                    end_time=end_time,
                )
                payload = json.loads(response.content)
                self.assertFalse(payload["success"])

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_portal_shift_schedule_rejects_missing_reason(self, _ip_allowed_mock):
        response = self._post_shift_schedule(reason="")
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertEqual(payload["message"], "Reason is required.")

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_portal_shift_schedule_rejects_missing_pin_verification(self, _ip_allowed_mock):
        response = self._post_shift_schedule(verified=False)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("PIN verification required", payload["message"])

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_portal_shift_schedule_rejects_unknown_employee(self, _ip_allowed_mock):
        response = self._post_shift_schedule(employee_id="999999")
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertEqual(payload["message"], "Employee not found")

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_portal_shift_schedule_creates_missing_shift_configuration(
        self,
        _ip_allowed_mock,
    ):
        EmployeeWorkInformation.objects.filter(employee_id=self.employee).update(
            shift_id=None
        )

        response = self._post_shift_schedule()
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.employee.refresh_from_db()
        self.assertEqual(
            self.employee.employee_work_info.shift_id.owner_employee_id,
            self.employee.pk,
        )

    @patch(
        "attendance.views.portal._ip_is_allowed",
        side_effect=RuntimeError("temporary IP restriction failure"),
    )
    def test_portal_shift_schedule_returns_json_for_unexpected_preflight_failure(
        self,
        _ip_allowed_mock,
    ):
        response = self._post_shift_schedule()

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response["Content-Type"].split(";", 1)[0], "application/json")
        payload = json.loads(response.content)
        self.assertFalse(payload["success"])
        self.assertEqual(
            payload["message"],
            "Unable to process the shift schedule request. Please try again.",
        )

    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 9, 28, 9, 0))
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_portal_shift_schedule_replaces_existing_attendance_notes(
        self,
        _ip_allowed_mock,
        _now_mock,
    ):
        attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=date(2026, 9, 28),
            shift_id=self.base_shift,
            attendance_day=self.monday,
            attendance_clock_in_date=date(2026, 9, 28),
            attendance_clock_in=time(8, 0),
            minimum_hour="09:00",
            notes="Previous note",
        )

        response = self._post_shift_schedule(reason="New shift reason")
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        attendance.refresh_from_db()
        self.assertEqual(attendance.notes, "Previous note")
        self.assertFalse(
            AttendancePortalShiftReason._base_manager.filter(
                employee_id=self.employee,
                attendance_date=date(2026, 9, 28),
            ).exists()
        )
        self.assertTrue(
            ShiftRequest._base_manager.filter(
                employee_id=self.employee,
                request_source="portal",
                requested_day=self.monday,
                approved=True,
                canceled=False,
                description="New shift reason",
            ).exists()
        )

    def test_pending_shift_reason_is_copied_when_first_activity_creates_attendance(self):
        AttendancePortalShiftReason._base_manager.create(
            employee_id=self.employee,
            attendance_date=date(2026, 9, 28),
            reason="Working an adjusted schedule",
        )

        attendance = clock_in_attendance_and_activity(
            employee=self.employee,
            date_today=date(2026, 9, 28),
            attendance_date=date(2026, 9, 28),
            day=self.monday,
            now="07:30",
            shift=self.base_shift,
            minimum_hour="09:00",
            start_time=8 * 60 * 60,
            end_time=17 * 60 * 60,
            in_datetime=datetime(2026, 9, 28, 7, 30),
        )

        attendance.refresh_from_db()
        self.assertEqual(attendance.notes, "Working an adjusted schedule")
        self.assertFalse(
            AttendancePortalShiftReason._base_manager.filter(
                employee_id=self.employee,
                attendance_date=date(2026, 9, 28),
            ).exists()
        )



class PortalApprovalFlowTests(TestCase):
    def setUp(self):
        _thread_locals.request = None
        self.manager_user = User.objects.create_user(
            username="portal-manager",
            email="manager@example.com",
            password="test",
        )
        self.manager = Employee.objects.create(
            employee_no="MGR001",
            employee_user_id=self.manager_user,
            employee_first_name="Reporting",
            employee_last_name="Manager",
            email="manager@example.com",
            phone="0000000001",
        )
        self.employee = Employee.objects.create(
            employee_no="2022800",
            employee_first_name="Approval",
            employee_last_name="Requester",
            email="approval-request@example.com",
            phone="0000000002",
        )
        self.shift = EmployeeShift.objects.create(employee_shift="Approval Shift")
        self.monday = EmployeeShiftDay.objects.get_or_create(day="monday")[0]
        EmployeeShiftSchedule.objects.create(
            shift_id=self.shift,
            day=self.monday,
            minimum_working_hour="09:00",
            start_time=time(8, 0),
            end_time=time(17, 0),
        )
        EmployeeWorkInformation.objects.update_or_create(
            employee_id=self.employee,
            defaults={
                "shift_id": self.shift,
                "reporting_manager_id": self.manager,
                "pin": "123456",
            },
        )
        self.employee.refresh_from_db()

    def _portal_shift_request(self, status="pending", **overrides):
        values = {
            "employee_id": self.employee,
            "shift_id": self.shift,
            "previous_shift_id": self.shift,
            "requested_date": date(2026, 9, 28),
            "is_permanent_shift": True,
            "description": "Portal shift request",
            "request_source": "portal",
            "requested_day": self.monday,
            "requested_start_time": time(7, 30),
            "requested_end_time": time(16, 30),
            "requested_minimum_working_hour": "09:00",
            "reporting_manager_id": self.manager,
            "approved": status == "approved",
            "canceled": status == "rejected",
        }
        values.update(overrides)
        return ShiftRequest.objects.create(**values)

    @patch(
        "attendance.views.portal._send_portal_shift_change_decision_email",
        return_value=True,
    )
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 9, 28, 9, 0))
    def test_reporting_manager_approval_applies_shift_and_current_attendance(
        self, _now_mock, decision_email_mock
    ):
        owned_shift = ensure_employee_owned_shift(self.employee)
        attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=date(2026, 9, 28),
            shift_id=owned_shift,
            attendance_day=self.monday,
            attendance_clock_in_date=date(2026, 9, 28),
            attendance_clock_in=time(8, 0),
            minimum_hour="09:00",
        )
        shift_request = self._portal_shift_request(
            description="Approved schedule adjustment"
        )
        request = RequestFactory().post(
            reverse("portal-shift-change-approve", args=[shift_request.pk])
        )
        attach_session(request)
        request.user = self.manager_user
        previous_request = getattr(_thread_locals, "request", None)
        _thread_locals.request = request
        try:
            response = portal_shift_change_approve(request, shift_request.pk)
        finally:
            _thread_locals.request = previous_request

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            f"{reverse('shift-request-view')}?shift_request_id={shift_request.pk}",
        )
        shift_request.refresh_from_db()
        attendance.refresh_from_db()
        schedule = EmployeeShiftSchedule.objects.get(
            shift_id=owned_shift,
            day=self.monday,
        )
        self.assertTrue(shift_request.approved)
        self.assertFalse(shift_request.canceled)
        decision_email_mock.assert_called_once_with(request, shift_request)
        self.assertEqual(schedule.start_time, time(7, 30))
        self.assertEqual(schedule.end_time, time(16, 30))
        self.assertEqual(attendance.minimum_hour, "09:00")

    @patch(
        "attendance.views.portal._send_portal_shift_change_decision_email",
        side_effect=RuntimeError("mail unavailable"),
    )
    def test_shift_approval_succeeds_when_decision_email_fails(
        self, decision_email_mock
    ):
        shift_request = self._portal_shift_request(
            description="Email failure safety check"
        )
        request = RequestFactory().post(
            reverse("portal-shift-change-approve", args=[shift_request.pk])
        )
        attach_session(request)
        request.user = self.manager_user

        response = portal_shift_change_approve(request, shift_request.pk)

        shift_request.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertTrue(shift_request.approved)
        self.assertFalse(shift_request.canceled)
        decision_email_mock.assert_called_once_with(request, shift_request)

    def test_shift_approval_get_does_not_mutate_request(self):
        shift_request = self._portal_shift_request(
            description="Approval safety check"
        )
        request = RequestFactory().get(
            reverse("portal-shift-change-approve", args=[shift_request.pk])
        )
        attach_session(request)
        request.user = self.manager_user

        response = portal_shift_change_approve(request, shift_request.pk)

        shift_request.refresh_from_db()
        self.assertEqual(response.status_code, 405)
        self.assertFalse(shift_request.approved)
        self.assertFalse(shift_request.canceled)

    @patch(
        "attendance.views.portal._send_portal_shift_change_decision_email",
        return_value=True,
    )
    def test_reporting_manager_rejection_from_shared_view_redirects_back(
        self, decision_email_mock
    ):
        owned_shift = ensure_employee_owned_shift(self.employee)
        original_schedule = EmployeeShiftSchedule.objects.get(
            shift_id=owned_shift,
            day=self.monday,
        )
        original_start = original_schedule.start_time
        original_end = original_schedule.end_time
        shift_request = self._portal_shift_request(
            description="Reject from shared shift request page"
        )
        request = RequestFactory().post(
            reverse("portal-shift-change-reject", args=[shift_request.pk])
        )
        attach_session(request)
        request.user = self.manager_user
        previous_request = getattr(_thread_locals, "request", None)
        _thread_locals.request = request
        try:
            response = portal_shift_change_reject(request, shift_request.pk)
        finally:
            _thread_locals.request = previous_request

        shift_request.refresh_from_db()
        original_schedule.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            f"{reverse('shift-request-view')}?shift_request_id={shift_request.pk}",
        )
        self.assertFalse(shift_request.approved)
        self.assertTrue(shift_request.canceled)
        decision_email_mock.assert_called_once_with(request, shift_request)
        self.assertEqual(original_schedule.start_time, original_start)
        self.assertEqual(original_schedule.end_time, original_end)

    @patch("attendance.views.requests.messages.success")
    def test_approved_attendance_request_creates_closed_activity(
        self, _messages_success_mock
    ):
        owned_shift = ensure_employee_owned_shift(self.employee)
        attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=date(2026, 9, 28),
            shift_id=owned_shift,
            attendance_day=self.monday,
            attendance_clock_in_date=date(2026, 9, 28),
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=date(2026, 9, 28),
            attendance_clock_out=time(17, 0),
            minimum_hour="09:00",
            request_type="create_request",
            is_validate_request=True,
            request_description="Forgot to clock in",
        )
        request = RequestFactory().post(
            reverse("approve-validate-attendance-request", args=[attendance.pk])
        )
        attach_session(request)
        request.user = self.manager_user
        previous_request = getattr(_thread_locals, "request", None)
        _thread_locals.request = request
        try:
            approve_validate_attendance_request(request, attendance.pk)
        finally:
            _thread_locals.request = previous_request

        activity = AttendanceActivity.objects.get(
            employee_id=self.employee,
            attendance_date=date(2026, 9, 28),
        )
        attendance.refresh_from_db()
        self.assertEqual(activity.clock_in, time(8, 0))
        self.assertEqual(activity.clock_out, time(17, 0))
        self.assertTrue(attendance.attendance_validated)
        self.assertFalse(attendance.is_validate_request)


class PortalAttendanceRequestTests(TestCase):
    def setUp(self):
        _thread_locals.request = None
        self.manager_user = User.objects.create_user(
            username="attendance-request-manager",
            email="attendance-request-manager@example.com",
            password="test",
        )
        self.manager = Employee.objects.create(
            employee_no="MGR-ATTENDANCE",
            employee_user_id=self.manager_user,
            employee_first_name="Attendance",
            employee_last_name="Manager",
            email="attendance-request-manager@example.com",
            phone="0000000001",
        )
        self.employee = Employee.objects.create(
            employee_no="2022799",
            employee_first_name="Attendance",
            employee_last_name="Requester",
            email="attendance-request@example.com",
            phone="0000000000",
        )
        self.shift = EmployeeShift.objects.create(employee_shift="Attendance Shift")
        EmployeeWorkInformation.objects.update_or_create(
            employee_id=self.employee,
            defaults={
                "shift_id": self.shift,
                "pin": "123456",
                "reporting_manager_id": self.manager,
            },
        )
        self.employee.refresh_from_db()

    def _post_request(self, reason="Forgot to clock in"):
        data = {
            "employee_id": str(self.employee.id),
            "attendance_date": "2026-09-28",
            "attendance_clock_in_date": "2026-09-28",
            "attendance_clock_in": "08:00",
            "attendance_clock_out_date": "2026-09-28",
            "attendance_clock_out": "17:00",
            "request_description": reason,
        }
        request = RequestFactory().post(
            "/attendance/portal/attendance-request-create/",
            data,
        )
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": str(self.employee.id),
            "verified_at": datetime.now().timestamp(),
        }
        previous_request = getattr(_thread_locals, "request", None)
        _thread_locals.request = request
        try:
            return attendance_request_create(request)
        finally:
            _thread_locals.request = previous_request

    @patch("attendance.views.portal.ConfiguredEmailBackend")
    @patch("attendance.views.portal.EmailMessage")
    def test_attendance_request_email_uses_smtp_without_proof_attachment(
        self,
        email_message_class,
        backend_class,
    ):
        company = Company.objects.create(
            company="Portal Attendance Company",
            address="HQ",
            country="PH",
            state="NCR",
            city="Manila",
            zip="1000",
        )
        work_info = self.employee.employee_work_info
        work_info.company_id = company
        work_info.save(update_fields=["company_id"])
        backend = MagicMock()
        backend.dynamic_from_email_with_display_name = "MDC <no-reply@example.com>"
        backend_class.return_value = backend
        email_message = MagicMock()
        email_message.send.return_value = 1
        email_message_class.return_value = email_message
        request_data = {
            "attendance_date": date(2026, 9, 28),
            "attendance_clock_in_date": date(2026, 9, 28),
            "attendance_clock_in": time(8, 0),
            "attendance_clock_out_date": date(2026, 9, 28),
            "attendance_clock_out": time(17, 0),
            "request_description": "Forgot to clock in",
        }

        sent = _send_portal_attendance_request_email(
            self.employee,
            request_data,
        )

        self.assertTrue(sent)
        backend_class.assert_called_once_with(company=company)
        kwargs = email_message_class.call_args.kwargs
        self.assertEqual(kwargs["to"], ["attendance-request-manager@example.com"])
        self.assertNotIn("cc", kwargs)
        self.assertIs(kwargs["connection"], backend)
        self.assertIn("Attendance Date: 2026-09-28", kwargs["body"])
        self.assertIn("Clock In: 2026-09-28 08:00", kwargs["body"])
        self.assertIn("Clock Out: 2026-09-28 17:00", kwargs["body"])
        self.assertIn("Reason: Forgot to clock in", kwargs["body"])
        email_message.attach.assert_not_called()
        email_message.send.assert_called_once_with()

    @patch("attendance.views.portal._send_portal_attendance_request_email", return_value=True)
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_attendance_request_creates_pending_attendance_record_and_sends_email(
        self,
        _ip_allowed_mock,
        send_mock,
    ):
        response = self._post_request()
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertTrue(payload["email_sent"])
        attendance = Attendance.objects.get(employee_id=self.employee)
        self.assertTrue(attendance.is_validate_request)
        self.assertEqual(attendance.request_type, "create_request")
        self.assertEqual(attendance.attendance_clock_out, time(17, 0))
        self.assertEqual(
            send_mock.call_args.kwargs["attendance_request"].pk,
            attendance.pk,
        )
        send_mock.assert_called_once()
        self.assertEqual(send_mock.call_args.args[0].pk, self.employee.pk)
        request_data = send_mock.call_args.args[1]
        self.assertEqual(request_data["attendance_date"], date(2026, 9, 28))
        self.assertEqual(request_data["attendance_clock_in"], time(8, 0))
        self.assertEqual(request_data["attendance_clock_out"], time(17, 0))
        self.assertEqual(request_data["request_description"], "Forgot to clock in")

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_attendance_request_requires_reporting_manager(self, _ip_allowed_mock):
        EmployeeWorkInformation.objects.filter(employee_id=self.employee).update(
            reporting_manager_id=None
        )

        response = self._post_request()
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertEqual(response.status_code, 422)
        self.assertFalse(
            Attendance.objects.filter(employee_id=self.employee).exists()
        )

    @patch("attendance.views.portal._send_portal_attendance_request_email", return_value=True)
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_attendance_request_marks_existing_attendance_pending_without_applying_it(
        self,
        _ip_allowed_mock,
        send_mock,
    ):
        attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=date(2026, 9, 28),
            attendance_clock_in_date=date(2026, 9, 28),
            attendance_clock_in=time(8, 0),
            request_description="Original record",
            is_validate_request=False,
            request_type="create_request",
            shift_id=self.shift,
        )

        response = self._post_request(reason="Correcting my recorded times")
        payload = json.loads(response.content)
        attendance.refresh_from_db()

        self.assertTrue(payload["success"])
        self.assertEqual(Attendance.objects.filter(employee_id=self.employee).count(), 1)
        self.assertTrue(attendance.is_validate_request)
        self.assertEqual(attendance.request_type, "update_request")
        self.assertEqual(attendance.request_description, "Correcting my recorded times")
        self.assertIsNotNone(attendance.requested_data)
        self.assertEqual(send_mock.call_count, 1)

    @patch("notifications.signals.notify")
    @patch("attendance.views.portal._send_portal_attendance_request_email", return_value=False)
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_attendance_request_reports_email_failure_and_keeps_pending_record(
        self,
        _ip_allowed_mock,
        _send_mock,
        notify_mock,
    ):
        response = self._post_request()
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertFalse(payload["email_sent"])
        self.assertEqual(Attendance.objects.filter(employee_id=self.employee).count(), 1)
        self.assertTrue(
            Attendance.objects.get(employee_id=self.employee).is_validate_request
        )
        self.assertIn("warning", payload)
        notify_mock.send.assert_called_once()

    @patch("notifications.signals.notify")
    @patch("attendance.views.portal._send_portal_attendance_request_email", return_value=False)
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_attendance_request_without_manager_email_stays_pending(
        self,
        _ip_allowed_mock,
        _send_mock,
        notify_mock,
    ):
        self.manager_user.email = ""
        self.manager_user.save(update_fields=["email"])
        self.manager.email = ""
        self.manager.save(update_fields=["email"])

        response = self._post_request()
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertFalse(payload["email_sent"])
        self.assertTrue(
            Attendance.objects.get(employee_id=self.employee).is_validate_request
        )
        notify_mock.send.assert_called_once()

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_attendance_request_still_requires_reason(self, _ip_allowed_mock):
        response = self._post_request(reason="")
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertEqual(Attendance.objects.filter(employee_id=self.employee).count(), 0)
        self.assertIn("reason", payload["message"].lower())


class PortalEmployeeLookupTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _employee(self):
        employee = MagicMock()
        employee.id = 1
        employee.employee_no = "0000001"
        employee.is_active = True
        employee.employee_work_info = None
        employee.active_global_geofences = []
        employee.get_full_name.return_value = "Test Employee"
        employee.get_avatar.return_value = "/avatar.png"
        return employee

    def _activity_qs(self, activity=None, activities=None):
        if activities is None:
            activities = [activity] if activity else []
        first_activity = activity if activity is not None else (activities[0] if activities else None)
        last_activity = activity if activity is not None else (activities[-1] if activities else None)
        ordered_qs = MagicMock()
        ordered_qs.first.return_value = first_activity
        ordered_qs.last.return_value = last_activity
        ordered_qs.__iter__.return_value = iter(activities)
        qs = MagicMock()
        qs.order_by.return_value = ordered_qs
        qs.first.return_value = first_activity
        qs.last.return_value = last_activity
        qs.exists.return_value = bool(activities)
        qs.count.return_value = len(activities)
        qs.__iter__.return_value = iter(activities)
        return qs

    def _attendance(self, clock_in, clock_out=None):
        return SimpleNamespace(
            attendance_date=date(2026, 6, 5),
            attendance_clock_in_date=date(2026, 6, 5),
            attendance_clock_in=clock_in.time(),
            attendance_clock_out_date=date(2026, 6, 5) if clock_out else None,
            attendance_clock_out=clock_out.time() if clock_out else None,
        )

    def _activity_filter(self, open_activity=None, latest_activity=None, work_activities=None, break_activities=None, lunch_activities=None):
        work_activities = work_activities or []
        break_activities = break_activities or []
        lunch_activities = lunch_activities or []

        def filter_side_effect(*args, **kwargs):
            if kwargs.get("clock_out__isnull") is True:
                return self._activity_qs(open_activity)
            activity_type = kwargs.get("activity_type")
            if activity_type == "work":
                return self._activity_qs(activities=work_activities)
            if activity_type == "break":
                return self._activity_qs(activities=break_activities)
            if activity_type == "lunch":
                return self._activity_qs(activities=lunch_activities)
            return self._activity_qs(latest_activity)

        return filter_side_effect

    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_employee_lookup_returns_open_clock_in_time(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
    ):
        request = self.factory.post(
            "/attendance/portal/employee-lookup/",
            {"query": "0000001"},
        )
        attach_session(request)
        employee = self._employee()
        employee_model.objects.filter.return_value = [employee]

        open_activity = SimpleNamespace(
            in_datetime=datetime(2026, 6, 5, 9, 45, 0),
            out_datetime=None,
            clock_in_date=None,
            clock_in=None,
            clock_out_date=None,
            clock_out=None,
            attendance_date=date(2026, 6, 5),
            activity_type="work",
        )
        attendance_model.objects.filter.return_value.first.return_value = self._attendance(
            datetime(2026, 6, 5, 9, 45, 0)
        )
        attendance_activity_model.objects.filter.side_effect = self._activity_filter(
            open_activity=open_activity,
            work_activities=[open_activity],
        )

        response = employee_lookup(request)
        payload = json.loads(response.content)
        result = payload["results"][0]

        self.assertTrue(result["is_clocked_in"])
        self.assertEqual(result["clock_in_datetime"], "2026-06-05T09:45:00")
        self.assertIsNone(result["clock_out_datetime"])
        self.assertEqual(result["breaks_taken"], 0)
        self.assertEqual(result["breaks_allowed"], 2)
        self.assertEqual(result["break_minutes_allowed"], 15)
        self.assertEqual(result["lunch_minutes_allowed"], 60)
        self.assertFalse(result["break_limit_reached"])
        self.assertEqual(result["break_total_seconds"], 0)
        self.assertEqual(result["break_total_time"], "00:00")
        self.assertEqual(result["lunch_total_seconds"], 0)
        self.assertEqual(result["lunch_total_time"], "00:00")
        self.assertFalse(result["face_detection_required"])

    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_employee_lookup_returns_latest_closed_clock_times(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
    ):
        request = self.factory.post(
            "/attendance/portal/employee-lookup/",
            {"query": "0000001"},
        )
        attach_session(request)
        employee = self._employee()
        employee_model.objects.filter.return_value = [employee]

        closed_activity = SimpleNamespace(
            in_datetime=datetime(2026, 6, 5, 9, 45, 0),
            out_datetime=datetime(2026, 6, 5, 17, 30, 0),
            clock_in_date=None,
            clock_in=None,
            clock_out_date=None,
            clock_out=None,
            attendance_date=date(2026, 6, 5),
            activity_type="work",
        )
        attendance_model.objects.filter.return_value.first.return_value = self._attendance(
            datetime(2026, 6, 5, 9, 45, 0),
            datetime(2026, 6, 5, 17, 30, 0),
        )
        attendance_activity_model.objects.filter.side_effect = self._activity_filter(
            latest_activity=closed_activity,
            work_activities=[closed_activity],
        )

        response = employee_lookup(request)
        payload = json.loads(response.content)
        result = payload["results"][0]

        self.assertFalse(result["is_clocked_in"])
        self.assertEqual(result["clock_in_datetime"], "2026-06-05T09:45:00")
        self.assertEqual(result["clock_out_datetime"], "2026-06-05T17:30:00")
        self.assertEqual(result["break_total_time"], "00:00")
        self.assertEqual(result["lunch_total_time"], "00:00")

    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 12, 30, 0))
    def test_employee_lookup_uses_attendance_clock_in_while_on_lunch(
        self,
        _now_mock,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
    ):
        request = self.factory.post(
            "/attendance/portal/employee-lookup/",
            {"query": "0000001"},
        )
        attach_session(request)
        employee = self._employee()
        employee_model.objects.filter.return_value = [employee]
        attendance_model.objects.filter.return_value.first.return_value = self._attendance(
            datetime(2026, 6, 5, 9, 0, 0)
        )

        work_activity = SimpleNamespace(
            in_datetime=datetime(2026, 6, 5, 9, 0, 0),
            out_datetime=datetime(2026, 6, 5, 12, 0, 0),
            clock_in_date=None,
            clock_in=None,
            clock_out_date=None,
            clock_out=None,
            attendance_date=date(2026, 6, 5),
            activity_type="work",
        )
        lunch_activity = SimpleNamespace(
            in_datetime=datetime(2026, 6, 5, 12, 0, 0),
            out_datetime=None,
            clock_in_date=None,
            clock_in=None,
            clock_out_date=None,
            clock_out=None,
            attendance_date=date(2026, 6, 5),
            activity_type="lunch",
        )
        attendance_activity_model.objects.filter.side_effect = self._activity_filter(
            open_activity=lunch_activity,
            work_activities=[work_activity],
            lunch_activities=[lunch_activity],
        )

        response = employee_lookup(request)
        payload = json.loads(response.content)
        result = payload["results"][0]

        self.assertTrue(result["is_clocked_in"])
        self.assertEqual(result["active_activity_type"], "lunch")
        self.assertEqual(result["clock_in_datetime"], "2026-06-05T09:00:00")
        self.assertEqual(result["worked_total_seconds"], 12600)

    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_employee_lookup_with_suffix(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
    ):
        from django.db.models import Q
        request = self.factory.post(
            "/attendance/portal/employee-lookup/",
            {"query": "0000001-2"},
        )
        attach_session(request)
        employee = self._employee()
        employee.employee_no = "0000001-2"
        employee_model.objects.filter.return_value = [employee]
        attendance_model.objects.filter.return_value.first.return_value = None
        attendance_activity_model.objects.filter.side_effect = self._activity_filter()

        response = employee_lookup(request)
        payload = json.loads(response.content)
        
        self.assertTrue(payload["success"])
        self.assertEqual(len(payload["results"]), 1)
        self.assertEqual(payload["results"][0]["employee_no"], "0000001-2")
        
        # Verify the Django Q filter constructed for exact match
        args, kwargs = employee_model.objects.filter.call_args
        self.assertTrue(any(isinstance(arg, Q) for arg in args))
        q_obj = next(arg for arg in args if isinstance(arg, Q))
        self.assertEqual(len(q_obj.children), 1)
        self.assertEqual(q_obj.children[0], ("employee_no__exact", "0000001-2"))

    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_employee_lookup_without_suffix_matches_with_or_without_suffix(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
    ):
        from django.db.models import Q
        request = self.factory.post(
            "/attendance/portal/employee-lookup/",
            {"query": "0000001"},
        )
        attach_session(request)
        employee = self._employee()
        employee.employee_no = "0000001-2"
        employee_model.objects.filter.return_value = [employee]
        attendance_model.objects.filter.return_value.first.return_value = None
        attendance_activity_model.objects.filter.side_effect = self._activity_filter()

        response = employee_lookup(request)
        payload = json.loads(response.content)
        
        self.assertTrue(payload["success"])
        self.assertEqual(len(payload["results"]), 1)
        self.assertEqual(payload["results"][0]["employee_no"], "0000001-2")
        
        # Verify the Django Q filter constructed for exact OR prefix with hyphen
        args, kwargs = employee_model.objects.filter.call_args
        self.assertTrue(any(isinstance(arg, Q) for arg in args))
        q_obj = next(arg for arg in args if isinstance(arg, Q))
        self.assertEqual(q_obj.connector, Q.OR)
        self.assertEqual(len(q_obj.children), 2)
        filters = dict(q_obj.children)
        self.assertEqual(filters["employee_no__exact"], "0000001")
        self.assertEqual(filters["employee_no__startswith"], "0000001-")

    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_employee_lookup_geofence_preview_uses_only_enforced_geofences(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
    ):
        request = self.factory.post(
            "/attendance/portal/employee-lookup/",
            {"query": "0000001"},
        )
        attach_session(request)
        employee = self._employee()
        employee.pk = 1
        employee.active_global_geofences = [
            SimpleNamespace(
                name="HQ",
                latitude=14.6,
                longitude=121.0,
                radius_in_meters=100,
                start=True,
                excluded_employees=[SimpleNamespace(id=1, pk=1)],
            )
        ]
        employee_model.objects.filter.return_value = [employee]
        attendance_model.objects.filter.return_value.first.return_value = None
        attendance_activity_model.objects.filter.side_effect = self._activity_filter()

        response = employee_lookup(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertEqual(payload["results"][0]["geo_fence"], [])

    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 6, 8, 0, 0))
    @patch("attendance.views.portal._portal_multi_punch_enabled", return_value=True)
    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_employee_lookup_resets_multi_punch_after_completed_previous_day(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
        _auto_checkout_mock,
        _multi_punch_enabled_mock,
        _now_mock,
    ):
        request = self.factory.post(
            "/attendance/portal/employee-lookup/",
            {"query": "0000001"},
        )
        attach_session(request)
        employee = self._employee()
        employee_model.objects.filter.return_value = [employee]
        attendance_model.objects.filter.return_value.first.return_value = None

        current_date = date(2026, 6, 6)

        def filter_side_effect(*args, **kwargs):
            if kwargs.get("clock_out__isnull") is True:
                return self._activity_qs()
            if kwargs.get("attendance_date") == current_date:
                return self._activity_qs()
            return self._activity_qs()

        attendance_activity_model.objects.filter.side_effect = filter_side_effect

        response = employee_lookup(request)
        payload = json.loads(response.content)
        result = payload["results"][0]

        self.assertTrue(payload["success"])
        self.assertEqual(result["multi_punch_step"], "morning_in")
        self.assertTrue(result["multi_punch_can_morning_in"])
        self.assertFalse(result["multi_punch_can_morning_out"])
        self.assertFalse(result["multi_punch_can_afternoon_in"])
        self.assertFalse(result["multi_punch_can_afternoon_out"])

    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 18, 0, 0))
    @patch("attendance.views.portal._portal_multi_punch_enabled", return_value=True)
    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_employee_lookup_resets_multi_punch_after_manual_afternoon_out(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
        _auto_checkout_mock,
        _multi_punch_enabled_mock,
        _now_mock,
    ):
        request = self.factory.post(
            "/attendance/portal/employee-lookup/",
            {"query": "0000001"},
        )
        attach_session(request)
        employee = self._employee()
        employee_model.objects.filter.return_value = [employee]
        attendance_model.objects.filter.return_value.first.return_value = self._attendance(
            datetime(2026, 6, 5, 8, 0, 0),
            datetime(2026, 6, 5, 17, 0, 0),
        )

        current_date = date(2026, 6, 5)
        first_segment = SimpleNamespace(
            in_datetime=datetime(2026, 6, 5, 8, 0, 0),
            out_datetime=datetime(2026, 6, 5, 12, 0, 0),
            clock_in_date=current_date,
            clock_in=time(8, 0),
            clock_out_date=current_date,
            clock_out=time(12, 0),
            attendance_date=current_date,
            activity_type="work",
        )
        second_segment = SimpleNamespace(
            in_datetime=datetime(2026, 6, 5, 13, 0, 0),
            out_datetime=datetime(2026, 6, 5, 17, 0, 0),
            clock_in_date=current_date,
            clock_in=time(13, 0),
            clock_out_date=current_date,
            clock_out=time(17, 0),
            attendance_date=current_date,
            activity_type="work",
        )

        def filter_side_effect(*args, **kwargs):
            if kwargs.get("clock_out__isnull") is True:
                return self._activity_qs()
            if kwargs.get("activity_type") == "work":
                return self._activity_qs(activities=[first_segment, second_segment])
            if kwargs.get("activity_type") in {"break", "lunch"}:
                return self._activity_qs()
            return self._activity_qs(second_segment)

        attendance_activity_model.objects.filter.side_effect = filter_side_effect

        response = employee_lookup(request)
        payload = json.loads(response.content)
        result = payload["results"][0]

        self.assertTrue(payload["success"])
        self.assertEqual(result["multi_punch_step"], "morning_in")
        self.assertTrue(result["multi_punch_can_morning_in"])
        self.assertFalse(result["multi_punch_can_morning_out"])
        self.assertFalse(result["multi_punch_can_afternoon_in"])
        self.assertFalse(result["multi_punch_can_afternoon_out"])

    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 6, 8, 0, 0))
    @patch("attendance.views.portal._portal_multi_punch_enabled", return_value=True)
    @patch("attendance.views.portal._maybe_auto_checkout_employee")
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_employee_lookup_resets_multi_punch_after_auto_checkout_previous_day(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
        auto_checkout_mock,
        _multi_punch_enabled_mock,
        _now_mock,
    ):
        request = self.factory.post(
            "/attendance/portal/employee-lookup/",
            {"query": "0000001"},
        )
        attach_session(request)
        employee = self._employee()
        employee_model.objects.filter.return_value = [employee]
        attendance_model.objects.filter.return_value.first.return_value = None
        attendance_activity_model.objects.filter.return_value = self._activity_qs()

        response = employee_lookup(request)
        payload = json.loads(response.content)
        result = payload["results"][0]

        self.assertTrue(payload["success"])
        self.assertEqual(result["multi_punch_step"], "morning_in")
        self.assertTrue(result["multi_punch_can_morning_in"])
        auto_checkout_mock.assert_called_once_with(
            employee,
            datetime(2026, 6, 6, 8, 0, 0),
        )


class PortalAttendanceHistoryTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _verified_request(self, employee_id="1"):
        request = self.factory.post(
            "/attendance/portal/attendance-history/",
            {"employee_id": employee_id},
        )
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": employee_id,
            "verified_at": datetime.now().timestamp(),
        }
        return request

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_attendance_history_requires_verified_pin(self, _ip_allowed_mock):
        request = self.factory.post(
            "/attendance/portal/attendance-history/",
            {"employee_id": "1"},
        )
        attach_session(request)

        response = attendance_history(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("PIN verification required", payload["message"])

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_attendance_history_rejects_mismatched_pin(self, _ip_allowed_mock):
        request = self._verified_request(employee_id="1")
        request.session["portal_pin_verification"]["employee_id"] = "2"

        response = attendance_history(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("does not match", payload["message"])

    @patch("attendance.views.portal.timezone.localdate", return_value=date(2026, 6, 5))
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_attendance_history_allows_old_verified_pin(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_model,
        _localdate_mock,
    ):
        request = self._verified_request(employee_id="1")
        request.session["portal_pin_verification"]["verified_at"] = (
            datetime.now() - timedelta(minutes=5)
        ).timestamp()
        employee_model.objects.get.return_value = MagicMock()
        attendance_model.objects.filter.return_value.order_by.return_value = []

        response = attendance_history(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertEqual(payload["rows"], [])

    @patch("attendance.views.views.build_daily_attendance_rows")
    @patch("attendance.views.portal.timezone.localdate", return_value=date(2026, 6, 5))
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_attendance_history_returns_default_last_15_day_rows(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_model,
        _localdate_mock,
        build_rows_mock,
    ):
        request = self._verified_request(employee_id="1")
        employee = MagicMock()
        employee_model.objects.get.return_value = employee
        attendance_rows = [
            SimpleNamespace(
                attendance_date=date(2026, 6, 5),
                is_validate_request=False,
                approval_status=None,
            ),
            SimpleNamespace(
                attendance_date=date(2026, 6, 4),
                is_validate_request=False,
                approval_status=None,
            ),
        ]
        attendance_model.objects.filter.return_value.order_by.return_value = attendance_rows
        # Values come from the activity-based daily rows, not the Attendance.
        build_rows_mock.return_value = [
            SimpleNamespace(
                table_clock_in=SimpleNamespace(clock_in=time(9, 45)),
                table_clock_out=SimpleNamespace(clock_out=time(17, 30)),
                work_hours="07:45",
                break_hours="00:15",
                lunch_hours="",
            ),
            SimpleNamespace(
                table_clock_in=SimpleNamespace(clock_in=time(9, 0)),
                table_clock_out=None,
                work_hours=None,
                break_hours="",
                lunch_hours="",
            ),
        ]

        response = attendance_history(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        attendance_model.objects.filter.assert_called_once_with(
            employee_id=employee,
            attendance_date__gte=date(2026, 5, 22),
            attendance_date__lte=date(2026, 6, 5),
        )
        self.assertEqual(payload["start_date"], "2026-05-22")
        self.assertEqual(payload["end_date"], "2026-06-05")
        self.assertEqual(
            payload["rows"][0],
            {
                "attendance_date": "Jun 05, 2026",
                "clock_in_time": "09:45 AM",
                "clock_out_time": "05:30 PM",
                "worked_hours": "07:45",
                "break_time": "00:15",
                "lunch_time": "00:00",
                "approval_status": "none",
            },
        )
        self.assertEqual(payload["rows"][1]["clock_out_time"], "--:--")
        self.assertEqual(payload["rows"][1]["worked_hours"], "00:00")
        self.assertEqual(payload["rows"][1]["break_time"], "00:00")
        self.assertEqual(payload["rows"][1]["lunch_time"], "00:00")

    @patch("attendance.views.portal.timezone.localdate", return_value=date(2026, 6, 5))
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_attendance_history_uses_custom_date_range(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_model,
        _localdate_mock,
    ):
        request = self.factory.post(
            "/attendance/portal/attendance-history/",
            {
                "employee_id": "1",
                "start_date": "2026-06-01",
                "end_date": "2026-06-03",
            },
        )
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": "1",
            "verified_at": datetime.now().timestamp(),
        }
        employee = MagicMock()
        employee_model.objects.get.return_value = employee
        attendance_model.objects.filter.return_value.order_by.return_value = []

        response = attendance_history(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        attendance_model.objects.filter.assert_called_once_with(
            employee_id=employee,
            attendance_date__gte=date(2026, 6, 1),
            attendance_date__lte=date(2026, 6, 3),
        )
        self.assertEqual(payload["start_date"], "2026-06-01")
        self.assertEqual(payload["end_date"], "2026-06-03")

    @patch("attendance.views.portal.timezone.localdate", return_value=date(2026, 6, 5))
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_attendance_history_invalid_dates_fall_back_to_default(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_model,
        _localdate_mock,
    ):
        request = self.factory.post(
            "/attendance/portal/attendance-history/",
            {
                "employee_id": "1",
                "start_date": "not-a-date",
                "end_date": "also-bad",
            },
        )
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": "1",
            "verified_at": datetime.now().timestamp(),
        }
        employee = MagicMock()
        employee_model.objects.get.return_value = employee
        attendance_model.objects.filter.return_value.order_by.return_value = []

        response = attendance_history(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        attendance_model.objects.filter.assert_called_once_with(
            employee_id=employee,
            attendance_date__gte=date(2026, 5, 22),
            attendance_date__lte=date(2026, 6, 5),
        )
        self.assertEqual(payload["start_date"], "2026-05-22")
        self.assertEqual(payload["end_date"], "2026-06-05")

    @patch("attendance.views.portal.timezone.localdate", return_value=date(2026, 6, 5))
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_attendance_history_reversed_dates_are_swapped(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_model,
        _localdate_mock,
    ):
        request = self.factory.post(
            "/attendance/portal/attendance-history/",
            {
                "employee_id": "1",
                "start_date": "2026-06-05",
                "end_date": "2026-06-01",
            },
        )
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": "1",
            "verified_at": datetime.now().timestamp(),
        }
        employee = MagicMock()
        employee_model.objects.get.return_value = employee
        attendance_model.objects.filter.return_value.order_by.return_value = []

        response = attendance_history(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        attendance_model.objects.filter.assert_called_once_with(
            employee_id=employee,
            attendance_date__gte=date(2026, 6, 1),
            attendance_date__lte=date(2026, 6, 5),
        )
        self.assertEqual(payload["start_date"], "2026-06-01")
        self.assertEqual(payload["end_date"], "2026-06-05")


class PortalForgotPinResetTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _render_response(self, request, template, context):
        response = HttpResponse("rendered")
        response.template_name = template
        response.context_data = context
        return response

    def _employee(self, pin="123456"):
        work_info = MagicMock()
        work_info.pin = pin
        work_info.email = "work@example.com"

        employee = MagicMock()
        employee.pk = 1
        employee.id = 1
        employee.email = "personal@example.com"
        employee.employee_work_info = work_info
        employee.get_full_name.return_value = "Test Employee"
        return employee

    @patch("attendance.views.portal._send_portal_pin_reset_email", return_value=True)
    @patch("attendance.views.portal._get_portal_pin_reset_employees")
    def test_forgot_pin_accepts_personal_email(
        self,
        employees_mock,
        send_mock,
    ):
        employee = self._employee()
        employees_mock.return_value = [employee]
        request = self.factory.post(
            "/attendance/portal/forgot-pin/",
            {"email": "personal@example.com"},
        )
        attach_session(request)

        with patch("attendance.views.portal.render", side_effect=self._render_response):
            response = forgot_pin(request)

        self.assertEqual(response.status_code, 200)
        employees_mock.assert_called_once_with("personal@example.com")
        send_mock.assert_called_once_with(request, employee)
        self.assertTrue(response.context_data["sent"])
        self.assertIn("active employee", response.context_data["generic_message"])

    @patch("attendance.views.portal._send_portal_pin_reset_email", return_value=True)
    @patch("attendance.views.portal._get_portal_pin_reset_employees")
    def test_forgot_pin_accepts_work_email(
        self,
        employees_mock,
        send_mock,
    ):
        employee = self._employee()
        employees_mock.return_value = [employee]
        request = self.factory.post(
            "/attendance/portal/forgot-pin/",
            {"email": "work@example.com"},
        )
        attach_session(request)

        with patch("attendance.views.portal.render", side_effect=self._render_response):
            response = forgot_pin(request)

        self.assertEqual(response.status_code, 200)
        employees_mock.assert_called_once_with("work@example.com")
        send_mock.assert_called_once_with(request, employee)
        self.assertTrue(response.context_data["sent"])

    @patch("attendance.views.portal._send_portal_pin_reset_email", return_value=True)
    @patch("attendance.views.portal._get_portal_pin_reset_employees", return_value=[])
    def test_forgot_pin_returns_generic_success_when_no_employee_matches(
        self,
        employees_mock,
        send_mock,
    ):
        request = self.factory.post(
            "/attendance/portal/forgot-pin/",
            {"email": "missing@example.com"},
        )
        attach_session(request)

        with patch("attendance.views.portal.render", side_effect=self._render_response):
            response = forgot_pin(request)

        self.assertEqual(response.status_code, 200)
        employees_mock.assert_called_once_with("missing@example.com")
        send_mock.assert_not_called()
        self.assertTrue(response.context_data["sent"])
        self.assertIn("active employee", response.context_data["generic_message"])

    @patch("attendance.views.portal.render_to_string", return_value="<p>Reset</p>")
    @patch("attendance.views.portal.EmailMessage")
    @patch("attendance.views.portal.ConfiguredEmailBackend")
    def test_pin_reset_email_uses_configured_from_email(
        self,
        backend_class,
        email_message_class,
        _render_mock,
    ):
        employee = self._employee()
        request = self.factory.get(
            "/attendance/portal/forgot-pin/",
            HTTP_HOST="testserver",
        )
        backend = MagicMock()
        backend.dynamic_from_email_with_display_name = "MDC <no-reply@example.com>"
        backend_class.return_value = backend
        email_message = MagicMock()
        email_message_class.return_value = email_message

        sent = _send_portal_pin_reset_email(request, employee)

        self.assertTrue(sent)
        email_message_class.assert_called_once()
        self.assertEqual(
            email_message_class.call_args.kwargs["from_email"],
            "MDC <no-reply@example.com>",
        )
        self.assertEqual(email_message_class.call_args.kwargs["to"], ["work@example.com"])
        email_message.send.assert_called_once()

    def test_reset_token_loads_successfully(self):
        employee = self._employee()
        token = _make_portal_pin_reset_token(employee)

        with patch("attendance.views.portal.Employee.objects.get", return_value=employee):
            token_employee, token_error = _get_portal_pin_reset_employee(token)

        self.assertEqual(token_employee, employee)
        self.assertEqual(token_error, "")

    def test_reset_rejects_malformed_token(self):
        token_employee, token_error = _get_portal_pin_reset_employee("not-a-token")

        self.assertIsNone(token_employee)
        self.assertIn("invalid", token_error)

    @patch("attendance.views.portal.signing.loads", side_effect=SignatureExpired("old"))
    def test_reset_rejects_expired_token(self, _loads_mock):
        token_employee, token_error = _get_portal_pin_reset_employee("expired-token")

        self.assertIsNone(token_employee)
        self.assertIn("expired", token_error)

    def test_reset_rejects_invalidated_token_after_pin_changes(self):
        employee = self._employee(pin="123456")
        token = _make_portal_pin_reset_token(employee)
        employee.employee_work_info.pin = "654321"

        with patch("attendance.views.portal.Employee.objects.get", return_value=employee):
            token_employee, token_error = _get_portal_pin_reset_employee(token)

        self.assertIsNone(token_employee)
        self.assertIn("no longer valid", token_error)

    @patch("attendance.views.portal.Employee.objects.get")
    def test_reset_pin_requires_matching_six_digit_values(self, employee_get_mock):
        employee = self._employee()
        employee_get_mock.return_value = employee
        token = _make_portal_pin_reset_token(employee)
        request = self.factory.post(
            f"/attendance/portal/reset-pin/{token}/",
            {"new_pin": "123456", "confirm_pin": "654321"},
        )
        attach_session(request)

        with patch("attendance.views.portal.render", side_effect=self._render_response):
            response = reset_pin(request, token)

        self.assertEqual(response.status_code, 200)
        self.assertIn("PIN values do not match", response.context_data["form"].errors.as_text())
        employee.employee_work_info.save.assert_not_called()

    @patch("attendance.views.portal.Employee.objects.get")
    def test_reset_pin_rejects_non_numeric_pin(self, employee_get_mock):
        employee = self._employee()
        employee_get_mock.return_value = employee
        token = _make_portal_pin_reset_token(employee)
        request = self.factory.post(
            f"/attendance/portal/reset-pin/{token}/",
            {"new_pin": "12AB56", "confirm_pin": "12AB56"},
        )
        attach_session(request)

        with patch("attendance.views.portal.render", side_effect=self._render_response):
            response = reset_pin(request, token)

        self.assertEqual(response.status_code, 200)
        self.assertIn("PIN must be exactly 6 digits", response.context_data["form"].errors.as_text())
        employee.employee_work_info.save.assert_not_called()

    @patch("attendance.views.portal.Employee.objects.get")
    def test_reset_pin_updates_employee_work_info_pin(self, employee_get_mock):
        employee = self._employee()
        employee_get_mock.return_value = employee
        token = _make_portal_pin_reset_token(employee)
        request = self.factory.post(
            f"/attendance/portal/reset-pin/{token}/",
            {"new_pin": "654321", "confirm_pin": "654321"},
        )
        attach_session(request)

        with patch("attendance.views.portal.render", side_effect=self._render_response):
            response = reset_pin(request, token)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(employee.employee_work_info.pin, "654321")
        employee.employee_work_info.save.assert_called_once_with(update_fields=["pin"])
        self.assertTrue(response.context_data["reset_success"])


class PortalPinVerificationTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_verify_pin_success_sets_session(
        self,
        _ip_allowed_mock,
        employee_model,
    ):
        request = self.factory.post(
            "/attendance/portal/verify-pin/",
            {"employee_id": "1", "pin": "123456"},
        )
        attach_session(request)

        employee = MagicMock()
        employee.id = 1
        employee.employee_work_info = MagicMock(pin="123456")
        employee_model.objects.get.return_value = employee

        response = verify_pin(request)
        payload = json.loads(response.content)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["attempts_remaining"], 3)
        self.assertEqual(
            request.session["portal_pin_verification"]["employee_id"],
            "1",
        )

    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_verify_pin_wrong_pin_tracks_attempts_and_resets_on_third(
        self,
        _ip_allowed_mock,
        employee_model,
    ):
        request = self.factory.post(
            "/attendance/portal/verify-pin/",
            {"employee_id": "1", "pin": "000000"},
        )
        attach_session(request)

        employee = MagicMock()
        employee.id = 1
        employee.employee_work_info = MagicMock(pin="123456")
        employee_model.objects.get.return_value = employee

        first = json.loads(verify_pin(request).content)
        second = json.loads(verify_pin(request).content)
        third = json.loads(verify_pin(request).content)

        self.assertFalse(first["success"])
        self.assertEqual(first["attempts_remaining"], 2)
        self.assertFalse(second["success"])
        self.assertEqual(second["attempts_remaining"], 1)
        self.assertFalse(third["success"])
        self.assertEqual(third["attempts_remaining"], 0)
        self.assertTrue(third["reset_required"])
        self.assertNotIn("1", request.session.get("portal_pin_attempts", {}))

    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_verify_pin_rejects_non_six_digit_pin(
        self,
        _ip_allowed_mock,
        employee_model,
    ):
        request = self.factory.post(
            "/attendance/portal/verify-pin/",
            {"employee_id": "1", "pin": "12345"},
        )
        attach_session(request)

        response = verify_pin(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertEqual(payload["attempts_remaining"], 3)
        self.assertIn("exactly 6 digits", payload["message"])
        employee_model.objects.get.assert_not_called()

    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_verify_pin_rejects_missing_stored_pin(
        self,
        _ip_allowed_mock,
        employee_model,
    ):
        request = self.factory.post(
            "/attendance/portal/verify-pin/",
            {"employee_id": "1", "pin": "123456"},
        )
        attach_session(request)

        employee = MagicMock()
        employee.id = 1
        employee.employee_work_info = MagicMock(pin=None)
        employee_model.objects.get.return_value = employee

        response = verify_pin(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("not configured", payload["message"])

    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_verify_pin_rejects_invalid_stored_pin_format(
        self,
        _ip_allowed_mock,
        employee_model,
    ):
        request = self.factory.post(
            "/attendance/portal/verify-pin/",
            {"employee_id": "1", "pin": "123456"},
        )
        attach_session(request)

        employee = MagicMock()
        employee.id = 1
        employee.employee_work_info = MagicMock(pin="12AB56")
        employee_model.objects.get.return_value = employee

        response = verify_pin(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("invalid", payload["message"])


class PortalActivityTransitionTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _verified_request(self, data=None):
        payload = {
            "employee_id": "1",
            "activity_type": "break",
            "transition": "start",
            "latitude": "14.6001",
            "longitude": "121.0001",
        }
        if data:
            payload.update(data)
        payload.setdefault("face_detected", "true")
        request = self.factory.post("/attendance/portal/activity-transition/", payload)
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": payload["employee_id"],
            "verified_at": datetime.now().timestamp(),
        }
        return request

    def _employee(self):
        employee = MagicMock()
        employee.id = 1
        employee.get_full_name.return_value = "Test Employee"
        employee.employee_work_info = MagicMock()
        return employee

    def test_break_policy_falls_back_to_defaults_without_settings(self):
        employee = self._employee()

        with patch(
            "attendance.views.portal.AttendanceGeneralSetting.objects.filter",
            side_effect=Exception("database unavailable"),
        ):
            policy = _portal_break_policy(employee)

        self.assertEqual(policy["breaks_allowed"], 2)
        self.assertEqual(policy["break_minutes_allowed"], 15)
        self.assertEqual(policy["lunch_minutes_allowed"], 60)

    def test_break_policy_prefers_company_setting(self):
        employee = self._employee()
        company = object()
        employee.employee_work_info.company_id = company
        setting = SimpleNamespace(
            portal_break_limit=3,
            portal_break_minutes=20,
            portal_lunch_minutes=45,
        )
        qs = MagicMock()
        qs.first.return_value = setting

        with patch(
            "attendance.views.portal.AttendanceGeneralSetting.objects.filter",
            return_value=qs,
        ) as filter_mock:
            policy = _portal_break_policy(employee)

        filter_mock.assert_called_once_with(company_id=company)
        self.assertEqual(policy["breaks_allowed"], 3)
        self.assertEqual(policy["break_minutes_allowed"], 20)
        self.assertEqual(policy["lunch_minutes_allowed"], 45)

    def test_activity_duration_handles_mixed_timezone_awareness(self):
        activity = SimpleNamespace(in_datetime=datetime(2026, 6, 5, 12, 0, 0))
        ended_at = timezone.make_aware(datetime(2026, 6, 5, 12, 20, 0))

        self.assertEqual(_activity_duration_seconds(activity, ended_at), 1200)

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_activity_transition_requires_verified_pin(self, _ip_allowed_mock):
        request = self.factory.post(
            "/attendance/portal/activity-transition/",
            {"employee_id": "1", "activity_type": "break", "transition": "start"},
        )
        attach_session(request)

        response = public_activity_transition(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("PIN verification required", payload["message"])

    @patch("attendance.views.portal.transaction.atomic", return_value=nullcontext())
    @patch("attendance.views.portal.calculate_worked_hours", return_value="03:00")
    @patch("attendance.views.portal._reverse_geocode", return_value="Test Address")
    @patch("attendance.views.portal._geofence_check", return_value=None)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 12, 0, 0))
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_start_break_closes_work_and_opens_break(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
        _now_mock,
        _geo_mock,
        _reverse_mock,
        worked_hours_mock,
        _atomic_mock,
    ):
        request = self._verified_request()
        employee = self._employee()
        employee_model.objects.get.return_value = employee
        attendance = MagicMock()
        attendance_model.objects.filter.return_value.first.return_value = attendance
        open_activity = MagicMock()
        open_activity.attendance_date = date(2026, 6, 5)
        open_activity.shift_day = MagicMock()
        open_activity.activity_type = "work"
        attendance_activity_model.objects.select_for_update.return_value.filter.return_value.order_by.return_value.last.return_value = open_activity
        new_activity = MagicMock()
        attendance_activity_model.objects.create.return_value = new_activity
        attendance_activity_model.objects.filter.return_value.exists.return_value = False

        response = public_activity_transition(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertEqual(payload["activity_type"], "break")
        self.assertEqual(payload["transition"], "start")
        self.assertEqual(open_activity.clock_out, datetime(2026, 6, 5, 12, 0, 0))
        attendance_activity_model.objects.create.assert_called_once()
        self.assertEqual(
            attendance_activity_model.objects.create.call_args.kwargs["activity_type"],
            "break",
        )
        worked_hours_mock.assert_called_once_with(employee, date(2026, 6, 5))

    @patch("attendance.views.portal.transaction.atomic", return_value=nullcontext())
    @patch("attendance.views.portal._geofence_check", return_value=None)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 12, 0, 0))
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_start_break_rejects_third_break(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
        _now_mock,
        _geo_mock,
        _atomic_mock,
    ):
        request = self._verified_request()
        employee = self._employee()
        employee_model.objects.get.return_value = employee
        attendance_model.objects.filter.return_value.first.return_value = MagicMock()
        open_activity = MagicMock()
        open_activity.attendance_date = date(2026, 6, 5)
        open_activity.activity_type = "work"
        attendance_activity_model.objects.select_for_update.return_value.filter.return_value.order_by.return_value.last.return_value = open_activity
        attendance_activity_model.objects.filter.return_value.count.return_value = 2

        response = public_activity_transition(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("Break limit reached", payload["message"])
        self.assertEqual(payload["breaks_taken"], 2)
        self.assertTrue(payload["break_limit_reached"])
        attendance_activity_model.objects.create.assert_not_called()

    @patch("attendance.views.portal.transaction.atomic", return_value=nullcontext())
    @patch("attendance.views.portal.calculate_worked_hours", return_value="03:00")
    @patch("attendance.views.portal._reverse_geocode", return_value="Test Address")
    @patch("attendance.views.portal._geofence_check", return_value=None)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 12, 15, 0))
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_end_break_closes_break_and_opens_work(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
        _now_mock,
        _geo_mock,
        _reverse_mock,
        _worked_hours_mock,
        _atomic_mock,
    ):
        request = self._verified_request({"transition": "end"})
        employee = self._employee()
        employee_model.objects.get.return_value = employee
        attendance_model.objects.filter.return_value.first.return_value = MagicMock()
        open_activity = MagicMock()
        open_activity.attendance_date = date(2026, 6, 5)
        open_activity.shift_day = MagicMock()
        open_activity.activity_type = "break"
        attendance_activity_model.objects.select_for_update.return_value.filter.return_value.order_by.return_value.last.return_value = open_activity
        new_work_activity = MagicMock()
        attendance_activity_model.objects.create.return_value = new_work_activity
        attendance_activity_model.objects.filter.return_value.exists.return_value = False

        response = public_activity_transition(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertEqual(payload["active_activity_type"], "work")
        self.assertEqual(open_activity.clock_out, datetime(2026, 6, 5, 12, 15, 0))
        self.assertEqual(
            attendance_activity_model.objects.create.call_args.kwargs["activity_type"],
            "work",
        )

    @patch("attendance.views.portal.transaction.atomic", return_value=nullcontext())
    @patch("attendance.views.portal.calculate_worked_hours", return_value="03:00")
    @patch("attendance.views.portal._reverse_geocode", return_value="Test Address")
    @patch("attendance.views.portal._geofence_check", return_value=None)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 12, 20, 0))
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_end_break_allows_overage_and_returns_minutes(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
        _now_mock,
        _geo_mock,
        _reverse_mock,
        _worked_hours_mock,
        _atomic_mock,
    ):
        request = self._verified_request({"transition": "end"})
        employee = self._employee()
        employee_model.objects.get.return_value = employee
        attendance_model.objects.filter.return_value.first.return_value = MagicMock()
        open_activity = MagicMock()
        open_activity.attendance_date = date(2026, 6, 5)
        open_activity.shift_day = MagicMock()
        open_activity.activity_type = "break"
        open_activity.in_datetime = datetime(2026, 6, 5, 12, 0, 0)
        attendance_activity_model.objects.select_for_update.return_value.filter.return_value.order_by.return_value.last.return_value = open_activity
        attendance_activity_model.objects.filter.return_value.count.return_value = 1
        attendance_activity_model.objects.create.return_value = MagicMock()

        response = public_activity_transition(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertEqual(payload["break_overage_minutes"], 5)
        self.assertIn("exceeded", payload["message"])
        self.assertEqual(payload["active_activity_type"], "work")

    @patch("attendance.views.portal.transaction.atomic", return_value=nullcontext())
    @patch("attendance.views.portal._geofence_check", return_value=None)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 12, 0, 0))
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_lunch_start_rejects_second_lunch(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
        _now_mock,
        _geo_mock,
        _atomic_mock,
    ):
        request = self._verified_request(
            {"activity_type": "lunch", "transition": "start"}
        )
        employee = self._employee()
        employee_model.objects.get.return_value = employee
        attendance_model.objects.filter.return_value.first.return_value = MagicMock()
        open_activity = MagicMock()
        open_activity.attendance_date = date(2026, 6, 5)
        open_activity.activity_type = "work"
        attendance_activity_model.objects.select_for_update.return_value.filter.return_value.order_by.return_value.last.return_value = open_activity
        attendance_activity_model.objects.filter.return_value.exists.return_value = True

        response = public_activity_transition(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("already", payload["message"])
        attendance_activity_model.objects.create.assert_not_called()

    @patch("attendance.views.portal.transaction.atomic", return_value=nullcontext())
    @patch("attendance.views.portal.calculate_worked_hours", return_value="03:00")
    @patch("attendance.views.portal._reverse_geocode", return_value="Test Address")
    @patch("attendance.views.portal._geofence_check", return_value=None)
    @patch("attendance.views.portal.get_real_now", return_value=datetime(2026, 6, 5, 13, 5, 0))
    @patch("attendance.views.portal.Attendance")
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_end_lunch_allows_overage_and_returns_minutes(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        attendance_model,
        _now_mock,
        _geo_mock,
        _reverse_mock,
        _worked_hours_mock,
        _atomic_mock,
    ):
        request = self._verified_request(
            {"activity_type": "lunch", "transition": "end"}
        )
        employee = self._employee()
        employee_model.objects.get.return_value = employee
        attendance_model.objects.filter.return_value.first.return_value = MagicMock()
        open_activity = MagicMock()
        open_activity.attendance_date = date(2026, 6, 5)
        open_activity.shift_day = MagicMock()
        open_activity.activity_type = "lunch"
        open_activity.in_datetime = datetime(2026, 6, 5, 12, 0, 0)
        attendance_activity_model.objects.select_for_update.return_value.filter.return_value.order_by.return_value.last.return_value = open_activity
        attendance_activity_model.objects.filter.return_value.count.return_value = 0
        attendance_activity_model.objects.filter.return_value.exists.return_value = True
        attendance_activity_model.objects.create.return_value = MagicMock()

        response = public_activity_transition(request)
        payload = json.loads(response.content)

        self.assertTrue(payload["success"])
        self.assertEqual(payload["lunch_overage_minutes"], 5)
        self.assertIn("exceeded", payload["message"])
        self.assertEqual(payload["active_activity_type"], "work")

    @patch("attendance.views.portal._geofence_check", return_value=None)
    @patch("attendance.views.portal.AttendanceActivity")
    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_clock_out_rejects_active_break(
        self,
        _ip_allowed_mock,
        employee_model,
        attendance_activity_model,
        _geo_mock,
    ):
        request = self.factory.post(
            "/attendance/portal/clock-out/",
            {"employee_id": "1", "latitude": "14.6001", "longitude": "121.0001", "face_detected": "true"},
        )
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": "1",
            "verified_at": datetime.now().timestamp(),
        }
        employee = self._employee()
        employee_model.objects.get.return_value = employee
        open_activity = MagicMock()
        open_activity.activity_type = "break"
        attendance_activity_model.objects.filter.return_value.order_by.return_value.last.return_value = open_activity

        response = public_clock_out(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("end your break", payload["message"])


class PortalPinGateTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_clock_out_requires_verified_pin(
        self,
        _ip_allowed_mock,
    ):
        request = self.factory.post("/attendance/portal/clock-out/", {"employee_id": "1"})
        attach_session(request)

        response = public_clock_out(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("PIN verification required", payload["message"])

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_clock_out_rejects_mismatched_pin_session(
        self,
        _ip_allowed_mock,
    ):
        request = self.factory.post("/attendance/portal/clock-out/", {"employee_id": "1"})
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": "2",
            "verified_at": datetime.now().timestamp(),
        }

        response = public_clock_out(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("does not match", payload["message"])

    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_clock_out_allows_old_verified_pin_session(
        self,
        _ip_allowed_mock,
        employee_model,
    ):
        request = self.factory.post("/attendance/portal/clock-out/", {"employee_id": "1"})
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": "1",
            "verified_at": (datetime.now() - timedelta(minutes=5)).timestamp(),
        }
        employee_model.DoesNotExist = Exception
        employee_model.objects.get.side_effect = Exception

        response = public_clock_out(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("Employee not found", payload["message"])

    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_clock_out_allows_flow_after_valid_pin_session(
        self,
        _ip_allowed_mock,
        employee_model,
    ):
        request = self.factory.post("/attendance/portal/clock-out/", {"employee_id": "1"})
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": "1",
            "verified_at": datetime.now().timestamp(),
        }
        employee_model.DoesNotExist = Exception
        employee_model.objects.get.side_effect = Exception

        response = public_clock_out(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("Employee not found", payload["message"])

    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_clock_in_requires_verified_pin(
        self,
        _ip_allowed_mock,
    ):
        request = self.factory.post("/attendance/portal/clock-in/", {"employee_id": "1"})
        attach_session(request)

        response = public_clock_in(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("PIN verification required", payload["message"])

    @patch("attendance.views.portal.Employee")
    @patch("attendance.views.portal._ip_is_allowed", return_value=True)
    def test_clock_in_allows_flow_after_valid_pin_session(
        self,
        _ip_allowed_mock,
        employee_model,
    ):
        request = self.factory.post("/attendance/portal/clock-in/", {"employee_id": "1"})
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": "1",
            "verified_at": datetime.now().timestamp(),
        }
        employee_model.DoesNotExist = Exception
        employee_model.objects.get.side_effect = Exception

        response = public_clock_in(request)
        payload = json.loads(response.content)

        self.assertFalse(payload["success"])
        self.assertIn("Employee not found", payload["message"])


class PortalUrlRoutingTests(SimpleTestCase):
    def test_portal_urls_resolve(self):
        self.assertEqual(resolve("/attendance/portal/").url_name, "public-portal")
        self.assertEqual(
            resolve("/attendance/portal/employee-lookup/").url_name,
            "portal-employee-lookup",
        )
        self.assertEqual(
            resolve("/attendance/portal/forgot-pin/").url_name,
            "portal-forgot-pin",
        )
        self.assertEqual(
            resolve("/attendance/portal/reset-pin/sample-token/").url_name,
            "portal-reset-pin",
        )
        self.assertEqual(
            resolve("/attendance/portal/verify-pin/").url_name,
            "portal-verify-pin",
        )
        self.assertEqual(
            resolve("/attendance/portal/clock-in/").url_name,
            "portal-clock-in",
        )
        self.assertEqual(
            resolve("/attendance/portal/clock-out/").url_name,
            "portal-clock-out",
        )
        self.assertEqual(
            resolve("/attendance/portal/activity-transition/").url_name,
            "portal-activity-transition",
        )
        self.assertEqual(
            resolve("/attendance/portal/attendance-history/").url_name,
            "portal-attendance-history",
        )
        self.assertEqual(
            resolve("/attendance/portal/server-time/").url_name,
            "portal-server-time",
        )

    def test_self_service_urls_do_not_resolve_after_hard_cutover(self):
        with self.assertRaises(Resolver404):
            resolve("/attendance/self-service/")
        with self.assertRaises(Resolver404):
            resolve("/attendance/self-service/employee-lookup/")
        with self.assertRaises(Resolver404):
            resolve("/attendance/self-service/clock-in/")
        with self.assertRaises(Resolver404):
            resolve("/attendance/self-service/clock-out/")
        with self.assertRaises(Resolver404):
            resolve("/attendance/self-service/server-time/")


class AttendanceDeleteTests(SimpleTestCase):
    @patch("attendance.models.HorillaModel.delete")
    @patch("attendance.models.AttendanceActivity")
    @patch("attendance.models.AttendanceLateComeEarlyOut")
    def test_delete_removes_related_late_early_and_activities(
        self,
        late_early_model,
        activity_model,
        horilla_delete_mock,
    ):
        attendance = Attendance(attendance_date=date(2026, 4, 10))
        employee = MagicMock()
        overtime_qs = MagicMock()
        overtime_qs.exists.return_value = False
        employee.employee_overtime.filter.return_value = overtime_qs
        attendance.employee_id_id = 1
        attendance._state.fields_cache["employee_id"] = employee

        attendance.delete()

        late_early_model.objects.filter.assert_called_once_with(attendance_id=attendance)
        activity_model.objects.filter.assert_called_once_with(
            attendance_date=attendance.attendance_date,
            employee_id=employee,
        )
        horilla_delete_mock.assert_called_once()

    @patch("attendance.models.HorillaModel.delete")
    @patch("attendance.models.AttendanceActivity")
    @patch("attendance.models.AttendanceLateComeEarlyOut")
    def test_delete_updates_overtime_when_available(
        self,
        _late_early_model,
        _activity_model,
        _horilla_delete_mock,
    ):
        attendance = Attendance(attendance_date=date(2026, 4, 10))
        employee = MagicMock()
        overtime_qs = MagicMock()
        overtime_qs.exists.return_value = True
        overtime_instance = MagicMock()
        overtime_qs.first.return_value = overtime_instance
        employee.employee_overtime.filter.return_value = overtime_qs
        attendance.employee_id_id = 1
        attendance._state.fields_cache["employee_id"] = employee
        attendance.update_ot = MagicMock()

        attendance.delete()

        attendance.update_ot.assert_called_once_with(overtime_instance)


class DeleteBlockedMessageTests(SimpleTestCase):
    def test_delete_blocked_message_includes_related_model_names(self):
        protected_one = MagicMock()
        protected_one._meta.verbose_name = "work record"
        protected_two = MagicMock()
        protected_two._meta.verbose_name = "late come early out"

        message = _delete_blocked_message([protected_one, protected_two])

        self.assertIn("Deletion blocked by related records:", message)
        self.assertIn("Work record", message)
        self.assertIn("Late come early out", message)


class AttendanceDeleteAuthorizationTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _build_request(self, path):
        request = self.factory.post(path)
        employee = MagicMock()
        employee.is_active = True

        user = MagicMock()
        user.is_authenticated = True
        user.is_active = True
        user.employee_get = employee
        user.has_perm.return_value = False

        request.user = user
        request.session = {}
        return request

    @patch("employee.models.EmployeeWorkInformation.objects.filter")
    @patch("attendance.views.views.messages.success")
    @patch("attendance.views.views.HorillaRedirect", return_value=HttpResponse(status=302))
    @patch("attendance.views.views.Attendance.objects.get")
    def test_reporting_manager_can_access_attendance_delete(
        self,
        attendance_get_mock,
        _horilla_redirect_mock,
        _messages_success_mock,
        reporting_manager_filter_mock,
    ):
        request = self._build_request("/attendance/attendance-delete/1/")
        reporting_manager_filter_mock.return_value.exists.return_value = True
        attendance = MagicMock()
        attendance.attendance_date = date(2026, 4, 10)
        attendance.employee_id.employee_overtime.filter.return_value.last.return_value = None
        attendance_get_mock.return_value = attendance

        response = attendance_views.attendance_delete(request, 1)

        self.assertEqual(response.status_code, 302)
        attendance_get_mock.assert_called_once_with(id=1)

    @patch("horilla.decorators.handle_no_permission", return_value=HttpResponse(status=403))
    @patch("employee.models.EmployeeWorkInformation.objects.filter")
    @patch("attendance.views.views.Attendance.objects.get")
    def test_non_manager_without_permission_cannot_access_attendance_delete(
        self,
        attendance_get_mock,
        reporting_manager_filter_mock,
        _no_permission_mock,
    ):
        request = self._build_request("/attendance/attendance-delete/1/")
        reporting_manager_filter_mock.return_value.exists.return_value = False

        response = attendance_views.attendance_delete(request, 1)

        self.assertEqual(response.status_code, 403)
        attendance_get_mock.assert_not_called()

    @patch("employee.models.EmployeeWorkInformation.objects.filter")
    @patch("attendance.views.views.AttendanceOverTime.objects.filter")
    @patch("attendance.views.views.Attendance.objects.filter")
    def test_reporting_manager_can_access_bulk_delete(
        self,
        attendance_filter_mock,
        overtime_filter_mock,
        reporting_manager_filter_mock,
    ):
        request = self._build_request("/attendance/attendance-bulk-delete")
        request.POST = request.POST.copy()
        request.POST.setlist("ids", ["1", "2"])
        reporting_manager_filter_mock.return_value.exists.return_value = True

        attendances_qs = MagicMock()
        attendances_qs.values_list.return_value = []
        attendances_qs.__iter__.return_value = iter([])
        attendance_filter_mock.return_value = attendances_qs

        overtime_qs = MagicMock()
        overtime_qs.in_bulk.return_value = {}
        overtime_filter_mock.return_value = overtime_qs

        response = attendance_views.attendance_bulk_delete(request)

        self.assertEqual(response.status_code, 302)
        attendance_filter_mock.assert_called_once()

    @patch("employee.models.EmployeeWorkInformation.objects.filter")
    @patch("attendance.views.views.messages.success")
    @patch("attendance.views.views.HorillaRedirect", return_value=HttpResponse(status=302))
    @patch("attendance.views.views.Attendance.objects.get")
    def test_delete_still_executes_when_overtime_row_missing(
        self,
        attendance_get_mock,
        _redirect_mock,
        _messages_success_mock,
        reporting_manager_filter_mock,
    ):
        request = self._build_request("/attendance/attendance-delete/1/")
        reporting_manager_filter_mock.return_value.exists.return_value = True

        attendance = MagicMock()
        attendance.attendance_date = date(2026, 4, 10)
        attendance.attendance_overtime_approve = False
        attendance.employee_id.employee_overtime.filter.return_value.last.return_value = None
        attendance_get_mock.return_value = attendance

        response = attendance_views.attendance_delete(request, 1)

        self.assertEqual(response.status_code, 302)
        attendance.delete.assert_called_once()


class AttendanceLocationMigrationTests(SimpleTestCase):
    @staticmethod
    def _run_migration(apps):
        migration_module = importlib.import_module(
            "attendance.migrations.0005_attendanceactivity_separate_clock_locations"
        )
        migration_module.backfill_separate_clock_locations(apps, None)

    def test_backfill_closed_activity_sets_clock_out_location_only(self):
        activity = SimpleNamespace(
            clock_out=datetime(2026, 4, 10, 17, 0).time(),
            latitude=14.601,
            longitude=121.001,
            gps_address="Closed Activity Address",
            clock_in_latitude=None,
            clock_in_longitude=None,
            clock_in_gps_address=None,
            clock_out_latitude=None,
            clock_out_longitude=None,
            clock_out_gps_address=None,
            save=MagicMock(),
        )

        activities_qs = MagicMock()
        activities_qs.iterator.return_value = iter([activity])
        model = SimpleNamespace(objects=MagicMock())
        model.objects.filter.return_value = activities_qs
        apps = MagicMock()
        apps.get_model.return_value = model

        self._run_migration(apps)

        self.assertIsNone(activity.clock_in_latitude)
        self.assertIsNone(activity.clock_in_longitude)
        self.assertIsNone(activity.clock_in_gps_address)
        self.assertEqual(activity.clock_out_latitude, 14.601)
        self.assertEqual(activity.clock_out_longitude, 121.001)
        self.assertEqual(activity.clock_out_gps_address, "Closed Activity Address")
        activity.save.assert_called_once()

    def test_backfill_open_activity_sets_clock_in_location_only(self):
        activity = SimpleNamespace(
            clock_out=None,
            latitude=14.602,
            longitude=121.002,
            gps_address="Open Activity Address",
            clock_in_latitude=None,
            clock_in_longitude=None,
            clock_in_gps_address=None,
            clock_out_latitude=None,
            clock_out_longitude=None,
            clock_out_gps_address=None,
            save=MagicMock(),
        )

        activities_qs = MagicMock()
        activities_qs.iterator.return_value = iter([activity])
        model = SimpleNamespace(objects=MagicMock())
        model.objects.filter.return_value = activities_qs
        apps = MagicMock()
        apps.get_model.return_value = model

        self._run_migration(apps)

        self.assertEqual(activity.clock_in_latitude, 14.602)
        self.assertEqual(activity.clock_in_longitude, 121.002)
        self.assertEqual(activity.clock_in_gps_address, "Open Activity Address")
        self.assertIsNone(activity.clock_out_latitude)
        self.assertIsNone(activity.clock_out_longitude)
        self.assertIsNone(activity.clock_out_gps_address)
        activity.save.assert_called_once()


class AttendanceLateComeEarlyOutSaveTests(SimpleTestCase):
    @patch("attendance.models.HorillaModel.save")
    def test_save_sets_employee_before_persisting_once(self, parent_save):
        employee = Employee()
        attendance = Attendance(
            employee_id=employee,
            attendance_date=date(2026, 6, 1),
        )
        late_early = AttendanceLateComeEarlyOut(
            attendance_id=attendance,
            type="late_come",
        )

        late_early.save(force_insert=True)

        self.assertIs(late_early.employee_id, employee)
        parent_save.assert_called_once_with(force_insert=True)


class AttendanceActivityUpdateViewTests(TestCase):
    def setUp(self):
        _thread_locals.request = None
        unique_id = uuid.uuid4().hex[:8]
        self.attendance_date = date(2026, 6, 1)
        self.shift_day, _created = EmployeeShiftDay.objects.get_or_create(day="monday")
        self.shift = EmployeeShift.objects.create(
            employee_shift="Activity Edit Shift",
            weekly_full_time="40:00",
            full_time="200:00",
        )
        EmployeeShiftSchedule.objects.create(
            day=self.shift_day,
            shift_id=self.shift,
            minimum_working_hour="08:00",
            start_time=time(8, 0),
            end_time=time(17, 0),
        )
        self.work_type = WorkType(work_type="Office")
        self.work_type.save_base(force_insert=True)
        self.employee = Employee.objects.create(
            employee_first_name="Activity",
            employee_last_name="Editor",
            email=f"activity-editor-{unique_id}@example.com",
            phone=f"0917{unique_id[:7]}",
            gender="male",
            is_active=True,
        )
        self.attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=self.attendance_date,
            shift_id=self.shift,
            work_type_id=self.work_type,
            attendance_day=self.shift_day,
            attendance_clock_in_date=self.attendance_date,
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=self.attendance_date,
            attendance_clock_out=time(17, 0),
            attendance_worked_hour="09:00",
            minimum_hour="08:00",
            attendance_validated=True,
        )
        self.work_activity = AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=self.attendance_date,
            shift_day=self.shift_day,
            clock_in_date=self.attendance_date,
            clock_in=time(8, 0),
            clock_out_date=self.attendance_date,
            clock_out=time(12, 0),
            activity_type="work",
        )
        self.break_activity = AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=self.attendance_date,
            shift_day=self.shift_day,
            clock_in_date=self.attendance_date,
            clock_in=time(12, 0),
            clock_out_date=self.attendance_date,
            clock_out=time(12, 30),
            activity_type="break",
        )
        self.user = User.objects.create_user(
            username=f"activity-editor-{unique_id}",
            password="password",
        )
        Employee.objects.filter(id=self.employee.id).update(
            employee_user_id_id=self.user.id
        )
        permission = Permission.objects.get(
            codename="change_attendanceactivity",
            content_type__app_label="attendance",
        )
        self.user.user_permissions.add(permission)
        self.url = reverse(
            "attendance-activity-update",
            args=[self.employee.id, self.attendance_date.isoformat()],
        )

    def tearDown(self):
        _thread_locals.request = None

    def _post_data(self, work_out="13:00", work_out_date=None):
        if work_out_date is None:
            work_out_date = self.attendance_date.isoformat()
        return {
            "employee_id": str(self.employee.id),
            "attendance_date": self.attendance_date.isoformat(),
            "shift_id": str(self.shift.id),
            "work_type_id": str(self.work_type.id),
            "attendance_clock_in_date": self.attendance_date.isoformat(),
            "attendance_clock_in": "08:15",
            "attendance_clock_out_date": work_out_date,
            "attendance_clock_out": work_out,
            "attendance_worked_hour": "04:45",
            "minimum_hour": "08:00",
        }

    @staticmethod
    def _uploaded_image(name):
        image_bytes = io.BytesIO()
        Image.new("RGB", (2, 2), color="red").save(image_bytes, format="PNG")
        return SimpleUploadedFile(
            name,
            image_bytes.getvalue(),
            content_type="image/png",
        )

    def test_get_requires_permission_and_renders_attendance_style_modal_form(self):
        self.client.force_login(self.user)

        response = self.client.get(self.url, HTTP_HX_REQUEST="true")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "attendanceActivityUpdateForm")
        self.assertContains(response, "attendance_clock_in")
        self.assertContains(response, "attendance_worked_hour")
        self.assertContains(response, "Office")
        self.assertContains(response, 'value="2026-06-01"')
        self.assertContains(response, "attendance-activity-edit__images")
        self.assertContains(response, "oh-card--border")
        self.assertContains(response, "oh-dropdown__import-label")
        self.assertContains(response, "No image uploaded")
        self.assertNotContains(response, "<style>")
        self.assertContains(response, 'hx-encoding="multipart/form-data"')
        self.assertContains(
            response,
            f'name="activity_{self.work_activity.id}_clock_in_image"',
        )
        self.assertContains(
            response,
            f'name="activity_{self.break_activity.id}_clock_out_image"',
        )
        self.assertNotContains(response, 'name="attendance_date" disabled')
        self.assertNotContains(response, "batch_attendance_id")
        self.assertNotContains(response, "attendance_overtime_approve")
        self.assertNotContains(response, "attendance_validated")

    def test_get_renders_existing_activity_image_preview(self):
        self.work_activity.clock_in_selfie = self._uploaded_image("existing-clock-in.png")
        self.work_activity.save(update_fields=["clock_in_selfie"])
        self.client.force_login(self.user)

        response = self.client.get(self.url, HTTP_HX_REQUEST="true")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Current image")
        self.assertContains(response, "attendance-activity-edit__preview")
        self.assertContains(response, "<img")

    @patch("attendance.views.views.recalculate_attendance_for_day")
    def test_post_uploads_images_for_each_activity_segment_and_preserves_others(
        self, recalculate_mock
    ):
        lunch_activity = AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=self.attendance_date,
            shift_day=self.shift_day,
            clock_in_date=self.attendance_date,
            clock_in=time(13, 0),
            clock_out_date=self.attendance_date,
            clock_out=time(14, 0),
            activity_type="lunch",
            clock_out_selfie=self._uploaded_image("existing-lunch-out.png"),
        )
        self.break_activity.clock_in_selfie = self._uploaded_image("existing-break-in.png")
        self.break_activity.save()
        existing_break_in_name = self.break_activity.clock_in_selfie.name
        existing_lunch_out_name = lunch_activity.clock_out_selfie.name
        self.client.force_login(self.user)

        data = self._post_data()
        data.update(
            {
                f"activity_{self.work_activity.id}_clock_in_image": self._uploaded_image(
                    "clock-in.png"
                ),
                f"activity_{self.work_activity.id}_clock_out_image": self._uploaded_image(
                    "clock-out.png"
                ),
                f"activity_{self.break_activity.id}_clock_out_image": self._uploaded_image(
                    "break-out.png"
                ),
                f"activity_{lunch_activity.id}_clock_in_image": self._uploaded_image(
                    "lunch-in.png"
                ),
            }
        )

        response = self.client.post(
            self.url,
            data=data,
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Attendance activity updated.")
        self.work_activity.refresh_from_db()
        self.break_activity.refresh_from_db()
        lunch_activity.refresh_from_db()
        self.assertTrue(self.work_activity.clock_in_selfie.name.endswith(".png"))
        self.assertTrue(self.work_activity.clock_out_selfie.name.endswith(".png"))
        self.assertNotEqual(self.work_activity.clock_in_selfie.name, "")
        self.assertNotEqual(self.work_activity.clock_out_selfie.name, "")
        self.assertEqual(self.break_activity.clock_in_selfie.name, existing_break_in_name)
        self.assertTrue(self.break_activity.clock_out_selfie.name.endswith(".png"))
        self.assertTrue(lunch_activity.clock_in_selfie.name.endswith(".png"))
        self.assertEqual(lunch_activity.clock_out_selfie.name, existing_lunch_out_name)
        recalculate_mock.assert_called_once()

    @patch("attendance.views.views._recalculate_overtime_account")
    @patch("attendance.views.views.recalculate_attendance_for_day")
    def test_post_moves_the_whole_day_and_preserves_event_dates(
        self, recalculate_day_mock, recalculate_overtime_mock
    ):
        target_date = self.attendance_date + timedelta(days=1)
        tuesday, _created = EmployeeShiftDay.objects.get_or_create(day="tuesday")
        self.client.force_login(self.user)
        data = self._post_data()
        data["attendance_date"] = target_date.isoformat()

        response = self.client.post(
            self.url,
            data=data,
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Attendance activity updated.")
        self.attendance.refresh_from_db()
        self.work_activity.refresh_from_db()
        self.break_activity.refresh_from_db()
        self.assertEqual(self.attendance.attendance_date, target_date)
        self.assertEqual(self.work_activity.attendance_date, target_date)
        self.assertEqual(self.break_activity.attendance_date, target_date)
        self.assertEqual(self.work_activity.shift_day_id, tuesday.id)
        self.assertEqual(self.break_activity.shift_day_id, tuesday.id)
        self.assertEqual(self.work_activity.clock_in_date, self.attendance_date)
        self.assertEqual(self.work_activity.clock_out_date, self.attendance_date)
        recalculate_day_mock.assert_called_once()
        recalculate_overtime_mock.assert_called_once_with(
            self.employee, self.attendance_date
        )

    def test_post_rejects_an_occupied_target_date_without_mutating_source(self):
        target_date = self.attendance_date + timedelta(days=1)
        tuesday, _created = EmployeeShiftDay.objects.get_or_create(day="tuesday")
        Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=target_date,
            shift_id=self.shift,
            work_type_id=self.work_type,
            attendance_day=tuesday,
            attendance_clock_in_date=target_date,
            attendance_clock_in=time(8, 0),
            attendance_worked_hour="00:00",
            minimum_hour="08:00",
        )
        self.client.force_login(self.user)
        data = self._post_data()
        data["attendance_date"] = target_date.isoformat()

        response = self.client.post(
            self.url,
            data=data,
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            "Attendance already exists for this employee on the selected date.",
        )
        self.attendance.refresh_from_db()
        self.work_activity.refresh_from_db()
        self.assertEqual(self.attendance.attendance_date, self.attendance_date)
        self.assertEqual(self.work_activity.attendance_date, self.attendance_date)

    @patch("attendance.views.views.recalculate_attendance_for_shift")
    def test_post_updates_existing_activity_segments(self, recalculate_mock):
        self.client.force_login(self.user)

        response = self.client.post(
            f"{self.url}?page=2",
            data=self._post_data(),
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Attendance activity updated.")
        self.assertContains(
            response,
            'hx-get="/attendance/attendance-activity-search?page=2"',
        )
        self.work_activity.refresh_from_db()
        self.break_activity.refresh_from_db()
        self.assertEqual(self.work_activity.clock_in, time(8, 15))
        self.assertEqual(self.work_activity.clock_out, time(13, 0))
        self.assertEqual(self.break_activity.activity_type, "break")
        recalculate_mock.assert_called_once_with(self.shift)

    @patch("attendance.views.views.recalculate_attendance_for_shift")
    def test_post_saves_daily_notes_and_editor(self, recalculate_mock):
        self.client.force_login(self.user)
        data = self._post_data()
        data["notes"] = "Adjusted after manager confirmation"

        response = self.client.post(
            self.url,
            data=data,
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.attendance.refresh_from_db()
        self.assertEqual(self.attendance.notes, "Adjusted after manager confirmation")
        self.assertEqual(self.attendance.modified_by_id, self.user.id)

        activity_row = build_daily_activity_rows(
            AttendanceActivity.objects.filter(
                employee_id=self.employee,
                attendance_date=self.attendance_date,
            )
        )[0]
        request = RequestFactory().get("/")
        request.user = self.user
        activity_html = render_to_string(
            "attendance/attendance_activity/daily_activity_row.html",
            {"row": activity_row, "pd": "", "request": request},
        )
        attendance_html = render_to_string(
            "attendance/attendance/daily_attendance_row.html",
            {
                "row": activity_row,
                "pd": "",
                "request": request,
                "detail_query": "",
                "instances_ids": "",
                "show_checkbox": False,
                "show_status": False,
                "show_actions": False,
                "show_confirmation": False,
            },
        )
        self.assertIn("Activity Editor", activity_html)
        self.assertNotIn('data-cell-index="24"', activity_html)
        self.assertIn("Activity Editor", attendance_html)
        self.assertNotIn(self.user.username, activity_html)
        self.assertNotIn(self.user.username, attendance_html)
        recalculate_mock.assert_called_once_with(self.shift)

    def test_edited_by_falls_back_when_user_has_no_employee(self):
        self.attendance.modified_by = self.user
        self.attendance.save(update_fields=["modified_by"])
        Employee.objects.filter(pk=self.employee.pk).update(employee_user_id=None)

        activity_row = build_daily_activity_rows(
            AttendanceActivity.objects.filter(
                employee_id=self.employee,
                attendance_date=self.attendance_date,
            )
        )[0]
        request = RequestFactory().get("/")
        request.user = self.user
        html = render_to_string(
            "attendance/attendance_activity/daily_activity_row.html",
            {"row": activity_row, "pd": "", "request": request},
        )

        self.assertNotIn(self.user.username, html)
        self.assertNotIn("Edited By", html)

    def test_post_saves_a_schedule_override_for_the_selected_date(self):
        self.client.force_login(self.user)
        data = self._post_data()
        data.update({"daily_shift_start": "09:00", "daily_shift_end": "18:00"})

        response = self.client.post(self.url, data=data, HTTP_HX_REQUEST="true")

        self.assertEqual(response.status_code, 200)
        override = AttendanceScheduleOverride.objects.get(attendance_id=self.attendance)
        self.assertEqual(override.start_time, time(9, 0))
        self.assertEqual(override.end_time, time(18, 0))
        self.assertEqual(override.minimum_working_hour, "09:00")
        self.assertFalse(override.is_night_shift)
        recurring_schedule = EmployeeShiftSchedule.objects.get(shift_id=self.shift)
        self.assertEqual(recurring_schedule.start_time, time(8, 0))
        self.assertEqual(recurring_schedule.end_time, time(17, 0))

    def test_repeated_post_recalculates_late_and_early_records_without_duplicates(self):
        self.client.force_login(self.user)

        for _ in range(2):
            response = self.client.post(
                self.url,
                data=self._post_data(),
                HTTP_HX_REQUEST="true",
                secure=True,
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Attendance activity updated.")

        reports = AttendanceLateComeEarlyOut.objects.filter(
            attendance_id=self.attendance,
        )
        self.assertEqual(reports.filter(type="late_come").count(), 1)
        self.assertEqual(reports.filter(type="early_out").count(), 1)

    @patch("attendance.views.views.recalculate_attendance_for_shift")
    def test_post_dedupes_duplicate_page_querystring(self, recalculate_mock):
        self.client.force_login(self.user)

        response = self.client.post(
            f"{self.url}?search=michelle&page=2&page=1",
            data=self._post_data(),
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Attendance activity updated.")
        self.assertContains(response, "search=michelle&amp;page=1")
        self.assertNotContains(response, "page=2&amp;page=1")
        recalculate_mock.assert_called_once_with(self.shift)

    @patch("attendance.views.views.recalculate_attendance_for_shift")
    def test_post_allows_blank_checkout_fields_for_open_segment(self, recalculate_mock):
        self.client.force_login(self.user)

        response = self.client.post(
            self.url,
            data=self._post_data(work_out="", work_out_date=""),
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Attendance activity updated.")
        self.work_activity.refresh_from_db()
        self.assertIsNone(self.work_activity.clock_out_date)
        self.assertIsNone(self.work_activity.clock_out)
        recalculate_mock.assert_called_once_with(self.shift)

    @patch("attendance.views.views.recalculate_attendance_for_shift")
    def test_post_allows_activity_checkout_later_today(self, recalculate_mock):
        today = date.today()
        attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=today,
            shift_id=self.shift,
            work_type_id=self.work_type,
            attendance_day=self.shift_day,
            attendance_clock_in_date=today,
            attendance_clock_in=time(0, 1),
            attendance_worked_hour="00:00",
            minimum_hour="08:00",
            attendance_validated=True,
        )
        AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=today,
            shift_day=self.shift_day,
            clock_in_date=today,
            clock_in=time(0, 1),
            activity_type="work",
        )
        url = reverse(
            "attendance-activity-update",
            args=[self.employee.id, today.isoformat()],
        )
        post_data = self._post_data(work_out="23:59", work_out_date=today.isoformat())
        post_data.update(
            {
                "attendance_date": today.isoformat(),
                "attendance_clock_in_date": today.isoformat(),
                "attendance_clock_in": "00:01",
                "attendance_worked_hour": "23:58",
            }
        )
        self.client.force_login(self.user)

        response = self.client.post(url, data=post_data, HTTP_HX_REQUEST="true")

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Check-out time cannot be in the future")
        self.assertContains(response, "Attendance activity updated.")
        attendance.refresh_from_db()
        self.assertEqual(attendance.attendance_clock_out, time(23, 59))
        recalculate_mock.assert_called_once_with(self.shift)

    @patch("attendance.views.views.recalculate_attendance_for_shift")
    def test_invalid_checkout_before_checkin_does_not_save(self, recalculate_mock):
        self.client.force_login(self.user)

        response = self.client.post(
            self.url,
            data=self._post_data(work_out="07:30"),
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Check out cannot be earlier than check in.")
        self.work_activity.refresh_from_db()
        self.assertEqual(self.work_activity.clock_in, time(8, 0))
        self.assertEqual(self.work_activity.clock_out, time(12, 0))
        recalculate_mock.assert_not_called()

    def test_user_without_permission_is_blocked(self):
        unique_id = uuid.uuid4().hex[:8]
        user = User.objects.create_user(
            username=f"activity-viewer-{unique_id}",
            password="password",
        )
        viewer = Employee.objects.create(
            employee_first_name="Activity",
            employee_last_name="Viewer",
            email=f"activity-viewer-{unique_id}@example.com",
            phone=f"0918{unique_id[:7]}",
            gender="male",
            is_active=True,
        )
        Employee.objects.filter(id=viewer.id).update(employee_user_id_id=user.id)
        self.client.force_login(user)

        response = self.client.get(self.url, HTTP_HX_REQUEST="true")

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "attendanceActivityUpdateForm")

    def test_repair_command_moves_regular_activity_to_matching_attendance_date(self):
        actual_date = self.attendance_date + timedelta(days=1)
        Employee.objects.filter(pk=self.employee.pk).update(employee_no="2027209")
        target_attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=actual_date,
            shift_id=self.shift,
            work_type_id=self.work_type,
            attendance_day=self.shift_day,
            attendance_clock_in_date=actual_date,
            attendance_clock_in=time(8, 0),
            attendance_worked_hour="00:00",
            minimum_hour="08:00",
        )
        mismatched_activity = AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=self.attendance_date,
            shift_day=self.shift_day,
            clock_in_date=actual_date,
            clock_in=time(8, 0),
            activity_type="work",
        )

        dry_run_output = io.StringIO()
        call_command("repair_attendance_activity_dates", stdout=dry_run_output)
        mismatched_activity.refresh_from_db()
        self.assertEqual(mismatched_activity.attendance_date, self.attendance_date)
        self.assertIn("Dry run: 1 eligible", dry_run_output.getvalue())
        self.assertIn("Employee 2027209", dry_run_output.getvalue())

        call_command("repair_attendance_activity_dates", "--apply", stdout=io.StringIO())
        mismatched_activity.refresh_from_db()
        self.assertEqual(mismatched_activity.attendance_date, actual_date)

        rows = build_daily_activity_rows(
            AttendanceActivity.objects.filter(
                employee_id=self.employee,
                attendance_date=actual_date,
            )
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].attendance_date, target_attendance.attendance_date)

        second_apply_output = io.StringIO()
        call_command(
            "repair_attendance_activity_dates",
            "--apply",
            stdout=second_apply_output,
        )
        self.assertIn("0 eligible", second_apply_output.getvalue())

    @override_settings(TIME_ZONE="Asia/Manila")
    def test_reconcile_from_activities_creates_missing_day_and_merges_duplicate(self):
        target_date = date(2026, 10, 12)
        old_date = date(2026, 10, 11)
        monday, _created = EmployeeShiftDay.objects.get_or_create(day="monday")
        Employee.objects.filter(pk=self.employee.pk).update(employee_no="2027209")

        target_attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=target_date,
            shift_id=self.shift,
            work_type_id=self.work_type,
            attendance_day=monday,
            attendance_clock_in_date=target_date,
            attendance_clock_in=time(8, 0),
            attendance_worked_hour="00:00",
            minimum_hour="08:00",
        )
        duplicate_attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=old_date,
            shift_id=self.shift,
            work_type_id=self.work_type,
            attendance_day=self.shift_day,
            attendance_clock_in_date=target_date,
            attendance_clock_in=time(8, 20),
            attendance_worked_hour="00:00",
            minimum_hour="08:00",
        )
        penalty = AttendanceLateComeEarlyOut.objects.create(
            attendance_id=duplicate_attendance,
            employee_id=self.employee,
            type="late_come",
        )
        AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=target_date,
            shift_day=monday,
            clock_in_date=target_date,
            clock_in=time(8, 0),
            clock_out_date=target_date,
            clock_out=time(17, 0),
            activity_type="work",
            in_datetime=timezone.make_aware(
                datetime.combine(target_date, time(8, 0)),
                timezone.get_default_timezone(),
            ),
        )
        duplicate_activity = AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=target_date,
            shift_day=monday,
            clock_in_date=target_date,
            clock_in=time(8, 20),
            clock_out_date=target_date,
            clock_out=time(17, 10),
            activity_type="work",
            in_datetime=timezone.make_aware(
                datetime.combine(target_date, time(8, 20)),
                timezone.get_default_timezone(),
            ),
        )

        call_command(
            "repair_attendance_activity_dates",
            "--employee-no",
            "2027209",
            "--from-date",
            target_date.isoformat(),
            "--to-date",
            target_date.isoformat(),
            "--reconcile-from-activities",
            "--apply",
            stdout=io.StringIO(),
        )

        target_attendance.refresh_from_db()
        duplicate_activity.refresh_from_db()
        self.assertFalse(Attendance.objects.filter(pk=duplicate_attendance.pk).exists())
        self.assertEqual(target_attendance.attendance_clock_in, time(8, 0))
        self.assertEqual(target_attendance.attendance_clock_out, time(17, 10))
        self.assertEqual(target_attendance.attendance_worked_hour, "17:50")
        self.assertEqual(
            AttendanceLateComeEarlyOut.objects.get(pk=penalty.pk).attendance_id_id,
            target_attendance.pk,
        )

    @override_settings(TIME_ZONE="Asia/Manila")
    def test_reconcile_from_activities_creates_missing_attendance_day(self):
        target_date = date(2026, 10, 13)
        tuesday, _created = EmployeeShiftDay.objects.get_or_create(day="tuesday")
        Employee.objects.filter(pk=self.employee.pk).update(employee_no="2027209")
        activity = AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=target_date,
            shift_day=tuesday,
            clock_in_date=target_date,
            clock_in=time(8, 0),
            clock_out_date=target_date,
            clock_out=time(17, 0),
            activity_type="work",
            in_datetime=timezone.make_aware(
                datetime.combine(target_date, time(8, 0)),
                timezone.get_default_timezone(),
            ),
        )

        call_command(
            "repair_attendance_activity_dates",
            "--employee-no",
            "2027209",
            "--from-date",
            target_date.isoformat(),
            "--to-date",
            target_date.isoformat(),
            "--reconcile-from-activities",
            "--apply",
            stdout=io.StringIO(),
        )

        attendance = Attendance.objects.get(
            employee_id=self.employee,
            attendance_date=target_date,
        )
        self.assertEqual(attendance.attendance_clock_in, time(8, 0))
        self.assertEqual(attendance.attendance_clock_out, time(17, 0))
        self.assertEqual(attendance.attendance_worked_hour, "09:00")
        activity.refresh_from_db()
        self.assertEqual(activity.attendance_date, target_date)

    def test_move_activity_images_is_dry_run_safe_and_apply_is_idempotent(self):
        source = AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=self.attendance_date,
            shift_day=self.shift_day,
            clock_in_date=self.attendance_date,
            clock_in=time(8, 0),
            activity_type="work",
            clock_in_selfie=SimpleUploadedFile(
                "source-in.jpg", b"source-in", content_type="image/jpeg"
            ),
            clock_out_selfie=SimpleUploadedFile(
                "source-out.jpg", b"source-out", content_type="image/jpeg"
            ),
        )
        target = AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=self.attendance_date,
            shift_day=self.shift_day,
            clock_in_date=self.attendance_date,
            clock_in=time(9, 0),
            activity_type="work",
        )
        source_in_name = source.clock_in_selfie.name
        source_out_name = source.clock_out_selfie.name

        dry_run_output = io.StringIO()
        call_command(
            "repair_attendance_activity_dates",
            "--move-activity-images",
            f"{source.pk}:{target.pk}",
            stdout=dry_run_output,
        )
        source.refresh_from_db()
        target.refresh_from_db()
        self.assertIn(f"Images {source.pk} -> {target.pk}", dry_run_output.getvalue())
        self.assertEqual(source.clock_in_selfie.name, source_in_name)
        self.assertEqual(target.clock_in_selfie.name, "")

        call_command(
            "repair_attendance_activity_dates",
            "--move-activity-images",
            f"{source.pk}:{target.pk}",
            "--apply",
            stdout=io.StringIO(),
        )
        source.refresh_from_db()
        target.refresh_from_db()
        self.assertFalse(source.clock_in_selfie)
        self.assertFalse(source.clock_out_selfie)
        self.assertEqual(target.clock_in_selfie.name, source_in_name)
        self.assertEqual(target.clock_out_selfie.name, source_out_name)

        call_command(
            "repair_attendance_activity_dates",
            "--move-activity-images",
            f"{source.pk}:{target.pk}",
            "--apply",
            stdout=io.StringIO(),
        )
        source.refresh_from_db()
        target.refresh_from_db()
        self.assertFalse(source.clock_in_selfie)
        self.assertEqual(target.clock_in_selfie.name, source_in_name)

    @override_settings(TIME_ZONE="Asia/Manila")
    def test_repair_command_moves_consistently_shifted_attendance_to_local_date(self):
        old_date = date(2026, 10, 12)
        actual_date = date(2026, 10, 13)
        tuesday, _created = EmployeeShiftDay.objects.get_or_create(day="tuesday")
        Employee.objects.filter(pk=self.employee.pk).update(employee_no="2027209")
        attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=old_date,
            shift_id=self.shift,
            work_type_id=self.work_type,
            attendance_day=self.shift_day,
            attendance_clock_in_date=old_date,
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=old_date,
            attendance_clock_out=time(17, 0),
            attendance_worked_hour="09:00",
            minimum_hour="08:00",
        )
        Attendance.objects.filter(pk=attendance.pk).update(
            created_at=timezone.make_aware(
                datetime(2026, 10, 12, 16, 30),
                timezone.get_fixed_timezone(0),
            )
        )
        activity = AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=old_date,
            shift_day=self.shift_day,
            clock_in_date=old_date,
            clock_in=time(8, 0),
            clock_out_date=old_date,
            clock_out=time(17, 0),
            activity_type="work",
        )

        dry_run_output = io.StringIO()
        call_command(
            "repair_attendance_activity_dates",
            "--employee-no",
            "2027209",
            "--from-date",
            "2026-10-13",
            "--to-date",
            "2026-10-13",
            stdout=dry_run_output,
        )
        self.assertIn("Dry run: 1 eligible", dry_run_output.getvalue())
        attendance.refresh_from_db()
        self.assertEqual(attendance.attendance_date, old_date)

        call_command(
            "repair_attendance_activity_dates",
            "--employee-no",
            "2027209",
            "--from-date",
            "2026-10-13",
            "--to-date",
            "2026-10-13",
            "--apply",
            stdout=io.StringIO(),
        )

        attendance.refresh_from_db()
        activity.refresh_from_db()
        self.assertEqual(attendance.attendance_date, actual_date)
        self.assertEqual(attendance.attendance_clock_in_date, actual_date)
        self.assertEqual(attendance.attendance_clock_out_date, actual_date)
        self.assertEqual(attendance.attendance_day, tuesday)
        self.assertEqual(attendance.attendance_worked_hour, "09:00")
        self.assertEqual(activity.attendance_date, actual_date)
        self.assertEqual(activity.clock_in_date, actual_date)
        self.assertEqual(activity.clock_out_date, actual_date)
        self.assertEqual(activity.shift_day, tuesday)

    @override_settings(TIME_ZONE="Asia/Manila")
    def test_repair_command_skips_shifted_attendance_when_target_date_exists(self):
        old_date = date(2026, 10, 12)
        actual_date = date(2026, 10, 13)
        attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=old_date,
            shift_id=self.shift,
            work_type_id=self.work_type,
            attendance_day=self.shift_day,
            attendance_clock_in_date=old_date,
            attendance_clock_in=time(8, 0),
            attendance_worked_hour="00:00",
            minimum_hour="08:00",
        )
        Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=actual_date,
            shift_id=self.shift,
            work_type_id=self.work_type,
            attendance_day=self.shift_day,
            attendance_clock_in_date=actual_date,
            attendance_clock_in=time(8, 0),
            attendance_worked_hour="00:00",
            minimum_hour="08:00",
        )
        Attendance.objects.filter(pk=attendance.pk).update(
            created_at=timezone.make_aware(
                datetime(2026, 10, 12, 16, 30),
                timezone.get_fixed_timezone(0),
            )
        )
        activity = AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=old_date,
            shift_day=self.shift_day,
            clock_in_date=old_date,
            clock_in=time(8, 0),
            activity_type="work",
        )

        call_command("repair_attendance_activity_dates", "--apply", stdout=io.StringIO())

        attendance.refresh_from_db()
        activity.refresh_from_db()
        self.assertEqual(attendance.attendance_date, old_date)
        self.assertEqual(activity.attendance_date, old_date)

    @override_settings(TIME_ZONE="Asia/Manila")
    def test_repair_command_moves_activity_without_target_attendance(self):
        old_date = date(2026, 10, 12)
        actual_date = date(2026, 10, 13)
        activity = AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=old_date,
            shift_day=self.shift_day,
            clock_in_date=actual_date,
            clock_in=time(7, 0),
            activity_type="work",
        )
        AttendanceActivity.objects.filter(pk=activity.pk).update(
            created_at=timezone.make_aware(
                datetime(2026, 10, 12, 23, 0),
                timezone.get_fixed_timezone(0),
            )
        )

        dry_run_output = io.StringIO()
        call_command("repair_attendance_activity_dates", stdout=dry_run_output)
        self.assertIn("Dry run: 1 eligible", dry_run_output.getvalue())

        call_command("repair_attendance_activity_dates", "--apply", stdout=io.StringIO())

        activity.refresh_from_db()
        self.assertEqual(activity.attendance_date, actual_date)
        self.assertEqual(activity.clock_in_date, actual_date)

    def test_repair_command_skips_legitimate_overnight_activity(self):
        night_shift = EmployeeShift.objects.create(
            employee_shift="Activity Repair Night Shift",
        )
        EmployeeShiftSchedule.objects.create(
            day=self.shift_day,
            shift_id=night_shift,
            minimum_working_hour="08:00",
            start_time=time(20, 0),
            end_time=time(5, 0),
        )
        night_date = date(2026, 6, 8)
        next_date = night_date + timedelta(days=1)
        Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=night_date,
            shift_id=night_shift,
            work_type_id=self.work_type,
            attendance_day=self.shift_day,
            attendance_clock_in_date=next_date,
            attendance_clock_in=time(1, 0),
            attendance_worked_hour="00:00",
            minimum_hour="08:00",
        )
        Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=next_date,
            shift_id=night_shift,
            work_type_id=self.work_type,
            attendance_day=self.shift_day,
            attendance_clock_in_date=next_date,
            attendance_clock_in=time(8, 0),
            attendance_worked_hour="00:00",
            minimum_hour="08:00",
        )
        overnight_activity = AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=night_date,
            shift_day=self.shift_day,
            clock_in_date=next_date,
            clock_in=time(1, 0),
            activity_type="work",
        )

        call_command("repair_attendance_activity_dates", "--apply", stdout=io.StringIO())

        overnight_activity.refresh_from_db()
        self.assertEqual(overnight_activity.attendance_date, night_date)


class AttendanceScheduleOverrideTests(TestCase):
    def setUp(self):
        _thread_locals.request = None
        unique_id = uuid.uuid4().hex[:8]
        self.attendance_date = date(2026, 6, 1)
        self.shift_day, _created = EmployeeShiftDay.objects.get_or_create(day="monday")
        self.shift = EmployeeShift.objects.create(
            employee_shift=f"Daily Override Shift {unique_id}",
            weekly_full_time="40:00",
            full_time="200:00",
        )
        self.schedule = EmployeeShiftSchedule.objects.create(
            day=self.shift_day,
            shift_id=self.shift,
            minimum_working_hour="09:00",
            start_time=time(8, 0),
            end_time=time(17, 0),
        )
        self.employee = Employee.objects.create(
            employee_first_name="Daily",
            employee_last_name="Override",
            email=f"daily-override-{unique_id}@example.com",
            phone=f"0920{unique_id[:7]}",
            gender="male",
            is_active=True,
        )
        self.attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=self.attendance_date,
            shift_id=self.shift,
            attendance_day=self.shift_day,
            attendance_clock_in_date=self.attendance_date,
            attendance_clock_in=time(8, 0),
            attendance_worked_hour="09:00",
            minimum_hour="09:00",
        )

    def _form_data(self, **daily_times):
        data = {
            "employee_id": str(self.employee.id),
            "attendance_date": self.attendance_date.isoformat(),
            "shift_id": str(self.shift.id),
            "attendance_clock_in_date": self.attendance_date.isoformat(),
            "attendance_clock_in": "08:00",
            "attendance_worked_hour": "09:00",
            "minimum_hour": "09:00",
        }
        data.update(daily_times)
        return data

    def test_daily_fields_load_from_recurring_schedule(self):
        form = AttendanceActivityUpdateForm(instance=self.attendance)

        self.assertEqual(form.initial["daily_shift_start"], "08:00")
        self.assertEqual(form.initial["daily_shift_end"], "17:00")

    def test_existing_override_loads_and_night_duration_is_derived(self):
        AttendanceScheduleOverride.objects.create(
            attendance_id=self.attendance,
            start_time=time(22, 0),
            end_time=time(2, 0),
            minimum_working_hour="04:00",
        )
        attendance = Attendance.objects.select_related(
            "daily_schedule_override"
        ).get(pk=self.attendance.pk)
        form = AttendanceActivityUpdateForm(instance=attendance)

        self.assertEqual(form.initial["daily_shift_start"], "22:00")
        self.assertEqual(form.initial["daily_shift_end"], "02:00")
        self.assertTrue(attendance.is_night_shift())

    def test_daily_schedule_validation_rejects_missing_and_identical_times(self):
        missing = AttendanceActivityUpdateForm(
            data=self._form_data(daily_shift_start="", daily_shift_end="17:00"),
            instance=self.attendance,
        )
        identical = AttendanceActivityUpdateForm(
            data=self._form_data(daily_shift_start="08:00", daily_shift_end="08:00"),
            instance=self.attendance,
        )

        self.assertFalse(missing.is_valid())
        self.assertIn("daily_shift_start", missing.errors)
        self.assertFalse(identical.is_valid())
        self.assertIn("daily_shift_end", identical.errors)

    def test_effective_override_does_not_change_recurring_schedule(self):
        AttendanceScheduleOverride.objects.create(
            attendance_id=self.attendance,
            start_time=time(22, 0),
            end_time=time(2, 0),
            minimum_working_hour="04:00",
        )

        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.start_time, time(8, 0))
        self.assertEqual(self.schedule.end_time, time(17, 0))
        self.assertEqual(
            attendance_utils.get_effective_attendance_schedule(
                self.attendance
            ).start_time,
            time(22, 0),
        )

    def test_activity_rows_display_the_daily_override(self):
        AttendanceScheduleOverride.objects.create(
            attendance_id=self.attendance,
            start_time=time(10, 0),
            end_time=time(14, 0),
            minimum_working_hour="04:00",
        )
        AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=self.attendance_date,
            shift_day=self.shift_day,
            clock_in_date=self.attendance_date,
            clock_in=time(10, 0),
            clock_out_date=self.attendance_date,
            clock_out=time(14, 0),
            activity_type="work",
        )

        row = build_daily_activity_rows(
            AttendanceActivity.objects.filter(
                employee_id=self.employee,
                attendance_date=self.attendance_date,
            )
        )[0]

        self.assertEqual(row.schedule.start_time, time(10, 0))
        self.assertEqual(row.schedule.end_time, time(14, 0))

    def test_day_recalculation_does_not_update_another_attendance_date(self):
        other_date = self.attendance_date + timedelta(days=1)
        other_attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=other_date,
            shift_id=self.shift,
            attendance_day=self.shift_day,
            attendance_worked_hour="01:00",
            minimum_hour="06:00",
        )

        attendance_utils.recalculate_attendance_for_day(self.attendance)

        other_attendance.refresh_from_db()
        self.assertEqual(other_attendance.minimum_hour, "06:00")


class AttendanceActivityMetaBuilderTests(SimpleTestCase):
    @patch("attendance.views.views.AttendanceActivity")
    def test_build_meta_returns_separate_in_and_out_location_data(
        self,
        attendance_activity_model,
    ):
        attendance_row = SimpleNamespace(
            id=1,
            employee_id_id=101,
            attendance_date=date(2026, 4, 10),
        )
        paginated_attendances = SimpleNamespace(object_list=[attendance_row])

        activities = [
            SimpleNamespace(
                employee_id_id=101,
                attendance_date=date(2026, 4, 10),
                clock_in_selfie=None,
                clock_out_selfie=None,
                clock_in_gps_address="Clock In Address",
                clock_out_gps_address=None,
                clock_in_latitude=14.501,
                clock_in_longitude=120.901,
                clock_out_latitude=None,
                clock_out_longitude=None,
                gps_address="Legacy In Address",
                latitude=14.501,
                longitude=120.901,
                clock_out=None,
            ),
            SimpleNamespace(
                employee_id_id=101,
                attendance_date=date(2026, 4, 10),
                clock_in_selfie=None,
                clock_out_selfie=None,
                clock_in_gps_address=None,
                clock_out_gps_address="Clock Out Address",
                clock_in_latitude=None,
                clock_in_longitude=None,
                clock_out_latitude=14.601,
                clock_out_longitude=121.001,
                gps_address="Legacy Out Address",
                latitude=14.601,
                longitude=121.001,
                clock_out=datetime(2026, 4, 10, 17, 0).time(),
            ),
        ]

        attendance_activity_model.objects.filter.return_value.order_by.return_value = (
            activities
        )

        result = build_my_attendance_activity_meta(paginated_attendances)
        meta = result[1]

        self.assertEqual(meta["check_in_location"], "Clock In Address")
        self.assertEqual(meta["check_out_location"], "Clock Out Address")
        self.assertEqual(
            meta["check_in_maps_url"],
            "https://www.google.com/maps?q=14.501,120.901",
        )
        self.assertEqual(
            meta["check_out_maps_url"],
            "https://www.google.com/maps?q=14.601,121.001",
        )
        self.assertEqual(meta["location"], "Clock Out Address")
        self.assertEqual(
            meta["maps_url"],
            "https://www.google.com/maps?q=14.601,121.001",
        )


class FakeAttendanceQuerySet:
    def __init__(self):
        self.filters = []
        self.selected_related = []

    def filter(self, **kwargs):
        self.filters.append(kwargs)
        return self

    def select_related(self, *fields):
        self.selected_related.extend(fields)
        return self


class AttendanceLazyTabContextTests(SimpleTestCase):
    def _request(self, querystring):
        request = RequestFactory().get(f"/attendance/attendance-search?{querystring}")
        request.user = SimpleNamespace(has_perm=lambda perm: True)
        return request

    @patch("attendance.views.views.get_key_instances")
    @patch("attendance.views.views.build_daily_attendance_rows")
    @patch("attendance.views.views.paginator_qry")
    @patch("attendance.views.views.filtersubordinates")
    @patch("attendance.views.views.AttendanceFilters")
    @patch("attendance.views.views.AttendanceValidationCondition")
    @patch("attendance.views.views.Attendance")
    def test_overtime_tab_uses_overtime_queryset_and_page_param(
        self,
        attendance_model,
        validation_condition,
        attendance_filters,
        filter_subordinates,
        paginator,
        build_rows,
        _get_key_instances,
    ):
        queryset = FakeAttendanceQuerySet()
        attendance_model.objects.filter.return_value = queryset
        validation_condition.objects.first.return_value = None
        attendance_filters.side_effect = (
            lambda data, queryset=None, **kwargs: SimpleNamespace(qs=queryset)
        )
        filter_subordinates.side_effect = lambda request, qs, perm: qs
        page = SimpleNamespace(object_list=[SimpleNamespace(id=7)])
        paginator.return_value = page
        build_rows.return_value = [SimpleNamespace(row_key="attendance-7")]

        context = build_attendance_tab_context(
            self._request("tab=overtime&opage=2")
        )

        self.assertIn(
            {"overtime_second__gt": 0, "attendance_validated": True},
            queryset.filters,
        )
        paginator.assert_called_once_with(queryset, "2")
        self.assertEqual(context["active_tab_key"], "overtime")
        self.assertEqual(context["overtime_attendances"], page)
        self.assertEqual(context["ot_attendances_ids"], "[7]")

    @patch("attendance.views.views.get_key_instances")
    @patch("attendance.views.views.build_daily_attendance_rows")
    @patch("attendance.views.views.group_by_queryset")
    @patch("attendance.views.views.filtersubordinates")
    @patch("attendance.views.views.AttendanceFilters")
    @patch("attendance.views.views.AttendanceValidationCondition")
    @patch("attendance.views.views.Attendance")
    def test_validated_group_by_uses_validated_page_param_only(
        self,
        attendance_model,
        validation_condition,
        attendance_filters,
        filter_subordinates,
        group_by,
        build_rows,
        _get_key_instances,
    ):
        queryset = FakeAttendanceQuerySet()
        attendance_model.objects.filter.return_value = queryset
        validation_condition.objects.first.return_value = None
        attendance_filters.side_effect = (
            lambda data, queryset=None, **kwargs: SimpleNamespace(qs=queryset)
        )
        filter_subordinates.side_effect = lambda request, qs, perm: qs
        grouped_page = SimpleNamespace(
            object_list=[
                {
                    "list": SimpleNamespace(
                        object_list=[SimpleNamespace(id=3)],
                    )
                }
            ]
        )
        group_by.return_value = grouped_page
        build_rows.return_value = [SimpleNamespace(row_key="attendance-3")]

        context = build_attendance_tab_context(
            self._request("tab=validated&page=4&field=employee_id")
        )

        self.assertIn({"attendance_validated": True}, queryset.filters)
        group_by.assert_called_once_with(queryset, "employee_id", "4", "page")
        self.assertEqual(context["active_tab_key"], "validated")
        self.assertTrue(context["is_grouped"])
        self.assertEqual(context["attendances_ids"], "[3]")


class ValidateAllAttendanceTests(SimpleTestCase):
    def _request(self, filters=""):
        request = RequestFactory().post(
            "/attendance/validate-all-attendance",
            data={"filters": filters},
        )
        request.session = {}
        request.user = SimpleNamespace(
            is_authenticated=True,
            is_active=True,
            employee_get=SimpleNamespace(id=1, is_active=True),
            has_perm=lambda permission: True,
        )
        return request

    @patch("employee.models.EmployeeWorkInformation.objects.filter")
    @patch("attendance.views.views.messages.info")
    @patch("attendance.views.views.messages.success")
    @patch("attendance.views.views._send_attendance_validation_notification")
    @patch("attendance.views.views.filtersubordinates")
    @patch("attendance.views.views.AttendanceFilters")
    @patch("attendance.views.views.Attendance")
    def test_validate_all_processes_records_beyond_one_page_and_skips_pending_requests(
        self,
        attendance_model,
        attendance_filters,
        filter_subordinates,
        _notify_mock,
        _success_message,
        _info_message,
        reporting_manager_filter,
    ):
        reporting_manager_filter.return_value.exists.return_value = False
        employee = SimpleNamespace(employee_user_id=SimpleNamespace())
        attendances = [
            SimpleNamespace(
                id=index,
                employee_id=employee,
                attendance_date=date(2026, 6, 1),
                is_validate_request=False,
                attendance_validated=False,
                save=MagicMock(),
            )
            for index in range(1, 52)
        ]
        pending = SimpleNamespace(
            id=52,
            employee_id=employee,
            attendance_date=date(2026, 6, 1),
            is_validate_request=True,
            attendance_validated=False,
            save=MagicMock(),
        )
        attendances.append(pending)

        queryset = MagicMock()
        queryset.select_related.return_value = queryset
        queryset.iterator.return_value = iter(attendances)
        attendance_model.objects.filter.return_value = queryset
        filter_subordinates.return_value = queryset

        response = attendance_views.validate_all_attendance(
            self._request("attendance_date__gte=2026-06-01")
        )

        payload = json.loads(response.content)
        self.assertEqual(payload["validated"], 51)
        self.assertEqual(payload["skipped"], 1)
        self.assertEqual(sum(row.save.call_count for row in attendances[:51]), 51)
        pending.save.assert_not_called()
        attendance_model.objects.filter.assert_called_once_with(
            employee_id__is_active=True,
            attendance_validated=False,
        )
        attendance_filters.assert_not_called()

    @patch("employee.models.EmployeeWorkInformation.objects.filter")
    def test_validate_all_returns_json_permission_error(self, reporting_manager_filter):
        reporting_manager_filter.return_value.exists.return_value = False
        request = self._request()
        request.user.has_perm = lambda permission: False

        response = attendance_views.validate_all_attendance(request)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            json.loads(response.content)["message"],
            "You do not have permission to validate attendance.",
        )

    @patch("employee.models.EmployeeWorkInformation.objects.filter")
    @patch(
        "attendance.views.views._validate_all_attendance_records",
        side_effect=RuntimeError("database unavailable"),
    )
    def test_validate_all_returns_json_server_error(
        self,
        _validate_records_mock,
        reporting_manager_filter,
    ):
        reporting_manager_filter.return_value.exists.return_value = False

        response = attendance_views.validate_all_attendance(self._request())

        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            json.loads(response.content)["message"],
            "Unable to validate all attendance records.",
        )


class FakeActivityQuerySet(list):
    def select_related(self, *args):
        return self


class AttendanceExportJobEndpointTests(TestCase):
    def setUp(self):
        _thread_locals.request = None
        self.media_dir = tempfile.mkdtemp()
        self.settings_override = override_settings(MEDIA_ROOT=self.media_dir)
        self.settings_override.enable()
        self.user = self._make_user("exporter", "exporter@example.com")
        permission = Permission.objects.get(
            content_type__app_label="attendance",
            codename="change_attendanceactivity",
        )
        self.user.user_permissions.add(permission)
        self.other_user = self._make_user("other-exporter", "other@example.com")

    def tearDown(self):
        _thread_locals.request = None
        self.settings_override.disable()
        shutil.rmtree(self.media_dir, ignore_errors=True)

    def _make_user(self, username, email):
        user = User.objects.create_user(
            username=username,
            password="password",
            email=email,
        )
        Employee.objects.create(
            employee_user_id=user,
            employee_first_name=username,
            email=email,
            phone="1234567890",
        )
        return user

    def test_starting_activity_export_job_returns_job_id(self):
        self.client.force_login(self.user)
        with patch("attendance.views.views.start_export_job") as start_job:
            response = self.client.post(
                reverse("attendance-activity-export-start"),
                data={"selected_fields": ["employee_id", "attendance_date"]},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["job_id"])
        self.assertTrue(file_path(payload["job_id"]).parent.exists())
        start_job.assert_called_once()

    def test_progress_endpoint_only_returns_jobs_for_owner(self):
        job_id = create_export_job(self.user.id, "export.xlsx")
        update_job(job_id, status="running", percent=40, message="Working")

        self.client.force_login(self.other_user)
        response = self.client.get(reverse("attendance-export-progress", args=[job_id]))

        self.assertEqual(response.status_code, 404)

    def test_download_endpoint_serves_completed_owner_job(self):
        job_id = create_export_job(self.user.id, "export.xlsx")
        file_path(job_id).write_bytes(b"fake-xlsx")
        update_job(job_id, status="complete", percent=100, message="Ready")

        self.client.force_login(self.user)
        response = self.client.get(reverse("attendance-export-download", args=[job_id]))

        self.assertEqual(response.status_code, 200)
        self.assertIn("export.xlsx", response["Content-Disposition"])

    def test_download_endpoint_rejects_non_owner_and_incomplete_jobs(self):
        job_id = create_export_job(self.user.id, "export.xlsx")
        file_path(job_id).write_bytes(b"fake-xlsx")
        update_job(job_id, status="failed", percent=100, message="Failed")

        self.client.force_login(self.other_user)
        owner_response = self.client.get(
            reverse("attendance-export-download", args=[job_id])
        )
        self.assertEqual(owner_response.status_code, 404)

        self.client.force_login(self.user)
        incomplete_response = self.client.get(
            reverse("attendance-export-download", args=[job_id])
        )
        self.assertEqual(incomplete_response.status_code, 409)

    def test_failed_job_progress_exposes_error_status(self):
        job_id = create_export_job(self.user.id, "export.xlsx")
        update_job(
            job_id,
            status="failed",
            percent=100,
            message="Export failed",
            error="boom",
        )

        self.client.force_login(self.user)
        response = self.client.get(reverse("attendance-export-progress", args=[job_id]))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["error"], "boom")


class AttendanceActivityExportTests(SimpleTestCase):
    def _format_export_value(self, value, employee):
        if isinstance(value, time):
            return value.strftime("%H:%M")
        return value

    def _segment(
        self,
        clock_in=None,
        clock_out=None,
        clock_in_selfie=None,
        clock_out_selfie=None,
        clock_in_location="",
        clock_out_location="",
        clock_in_date=None,
        clock_out_date=None,
        in_datetime=None,
        out_datetime=None,
    ):
        return SimpleNamespace(
            clock_in=clock_in,
            clock_out=clock_out,
            clock_in_selfie=clock_in_selfie,
            clock_out_selfie=clock_out_selfie,
            clock_in_location=clock_in_location,
            clock_out_location=clock_out_location,
            clock_in_date=clock_in_date,
            clock_out_date=clock_out_date,
            in_datetime=in_datetime,
            out_datetime=out_datetime,
        )

    def _daily_row(self, late_come_duration="00:05", early_out_duration="00:10"):
        employee = SimpleNamespace(
            id=101,
            employee_work_info=SimpleNamespace(
                branch_id="Main Branch",
                department_id="HR",
            ),
        )
        work_segment = self._segment(
            clock_in=time(9, 0),
            clock_out=time(17, 0),
            clock_in_date=date(2026, 4, 10),
            clock_out_date=date(2026, 4, 10),
        )
        return SimpleNamespace(
            employee=employee,
            attendance_date=date(2026, 4, 10),
            work_segments=[work_segment],
            work_in=self._segment(
                clock_in=time(9, 0),
                clock_in_selfie=SimpleNamespace(url="/media/clock-in.jpg"),
                clock_in_location="Clock In Address",
            ),
            work_out=self._segment(
                clock_out=time(17, 0),
                clock_out_selfie=SimpleNamespace(url="/media/clock-out.jpg"),
                clock_out_location="Clock Out Address",
            ),
            table_clock_in=self._segment(clock_in=time(9, 0)),
            table_clock_out=self._segment(clock_out=time(17, 0)),
            break_segments=[
                self._segment(
                    time(10, 0),
                    time(10, 15),
                    clock_in_location="Break In Address 1",
                    clock_out_location="Break Out Address 1",
                ),
                self._segment(
                    time(15, 0),
                    time(15, 10),
                    clock_in_location="Break In Address 2",
                    clock_out_location="Break Out Address 2",
                ),
            ],
            lunch_segments=[
                self._segment(
                    time(12, 0),
                    time(13, 0),
                    SimpleNamespace(url="/media/lunch-in.jpg"),
                    SimpleNamespace(url="/media/lunch-out.jpg"),
                    "Lunch In Address",
                    "Lunch Out Address",
                )
            ],
            shift="Morning",
            shift_day="friday",
            shift_schedule="Mon, Tue, Wed, Thu, Fri",
            has_shift_schedule=True,
            schedule=SimpleNamespace(
                start_time=time(9, 0), end_time=time(18, 0), is_night_shift=False
            ),
            late_come_duration=late_come_duration,
            early_out_duration=early_out_duration,
            work_hours="07:30",
            break_hours="00:25",
            lunch_hours="01:00",
            overtime="00:30",
            holiday=None,
            holiday_type=None,
            is_rest_day=False,
            is_leave_only=False,
        )

    def test_activity_export_defaults_use_split_daily_columns(self):
        form = AttendanceActivityExportForm()

        expected_fields = AttendanceActivityExportForm.default_fields
        choice_labels = {
            field_name: str(label)
            for field_name, label in form.fields["selected_fields"].choices
        }
        expected_headers = [choice_labels[field_name] for field_name in expected_fields]

        self.assertEqual(form.fields["selected_fields"].initial, expected_fields)
        self.assertEqual(
            [str(label) for _, label in _attendance_activity_export_columns(form, expected_fields)],
            expected_headers,
        )
        self.assertEqual(
            expected_fields.index("daily_basic_hours"),
            expected_fields.index("daily_work_hours") + 1,
        )
        self.assertEqual(
            expected_fields.index("daily_holiday_type"),
            expected_fields.index("daily_holiday") + 1,
        )
        self.assertEqual(
            expected_fields.index("daily_rest_day"),
            expected_fields.index("daily_shift_end") + 1,
        )
        self.assertEqual(
            expected_fields.index("daily_worked_special_holiday"),
            expected_fields.index("daily_holiday_type") + 1,
        )
        self.assertEqual(choice_labels["daily_holiday_type"], "Holiday Type")
        self.assertEqual(choice_labels["daily_rest_day"], "Rest Day")
        self.assertNotIn("daily_shift_schedule", expected_fields)
        premium_labels = {
            "daily_worked_special_holiday": "Worked on Special Holiday",
            "daily_ot_worked_special_holiday": "OT on Worked on Special Holiday",
            "daily_worked_regular_holiday": "Worked on Regular Holiday",
            "daily_ot_worked_regular_holiday": "OT on Worked on Regular Holiday",
            "daily_worked_rest_day": "Worked on Restday",
            "daily_ot_worked_rest_day": "OT on Worked Restday",
            "daily_night_differential": "Night Differential Hours",
            "daily_night_differential_overtime": "Night Differential Hours- OVERTIME",
            "daily_night_differential_rest_day_overtime": "Night Differential - Rest Day Overtime",
            "daily_night_differential_rest_day": "Night Differential Hours-REST DAY",
            "daily_night_differential_regular_holiday": "Night Differential Regular Holiday - Hours",
            "daily_night_differential_special_holiday": "Night Differential Special Holiday - Hours",
            "daily_night_differential_special_holiday_overtime": "Night Differential Hours-SPECIAL HOL. OVERTIME",
            "daily_night_differential_regular_holiday_overtime": "Night Differential - Overtime - Legal Hours",
            "daily_rest_day_regular_holiday": "Rest Day Hours- Regular Holiday",
            "daily_ot_regular_holiday_rest_day": "Overtime hours - Regular Holiday - Rest Day",
            "daily_night_differential_rest_day_regular_holiday_overtime": "Night Differential Hours-REST DAY Regular HOL. OVERTIME",
            "daily_night_differential_rest_day_regular_holiday": "Night Differential Hours-REST DAY Regular Pay.",
            "daily_rest_day_special_holiday": "Rest Day Hours - Special Holiday",
            "daily_night_differential_rest_day_special_holiday": "Night Differential Hours-REST DAY SPECIAL HOL.",
            "daily_night_differential_rest_day_special_holiday_overtime": "Night Differential Hours-REST DAY Special HOL. OVERTIME",
            "daily_ot_special_holiday_rest_day": "Overtime hours - Special Holiday - Rest Day",
        }
        for field_name, label in premium_labels.items():
            self.assertIn(field_name, expected_fields)
            self.assertEqual(choice_labels[field_name], label)

    def test_payroll_group_export_includes_premium_columns(self):
        selected_field_names = [
            field_name for field_name, _ in _payroll_group_export_selected_columns()
        ]

        self.assertIn("daily_worked_special_holiday", selected_field_names)
        self.assertIn("daily_holiday_type", selected_field_names)
        self.assertIn("daily_rest_day", selected_field_names)
        self.assertEqual(
            selected_field_names.index("daily_rest_day"),
            selected_field_names.index("daily_shift_end") + 1,
        )
        self.assertNotIn("daily_shift_schedule", selected_field_names)
        self.assertIn("daily_ot_special_holiday_rest_day", selected_field_names)
        self.assertIn(
            "daily_night_differential_rest_day_regular_holiday_overtime",
            selected_field_names,
        )

    @patch("attendance.views.views.format_export_value")
    def test_daily_clock_exports_match_table_summary_and_keep_raw_images(
        self, format_export_value
    ):
        format_export_value.side_effect = self._format_export_value
        row = self._daily_row()
        row.table_clock_in.clock_in = time(8, 30)
        row.table_clock_out.clock_out = time(15, 0)

        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_clock_in", None),
            "08:30",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_clock_out", None),
            "15:00",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_clock_image", None),
            "In /media/clock-in.jpg / Out /media/clock-out.jpg",
        )

        row.table_clock_out = None
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_clock_out", None),
            "",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_clock_image", None),
            "In /media/clock-in.jpg / Out /media/clock-out.jpg",
        )

    @patch("attendance.views.views.format_export_value")
    def test_daily_export_values_split_times_and_images(self, format_export_value):
        format_export_value.side_effect = self._format_export_value
        row = self._daily_row()

        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_clock_in", None),
            "09:00",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_clock_out", None),
            "17:00",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_break_in", None),
            "10:00; 15:00",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_break_out", None),
            "10:15; 15:10",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_lunch_in", None),
            "12:00",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_lunch_out", None),
            "13:00",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(
                row, "daily_clock_in_location", None
            ),
            "Clock In Address",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(
                row, "daily_clock_out_location", None
            ),
            "Clock Out Address",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(
                row, "daily_break_in_location", None
            ),
            "Break In Address 1; Break In Address 2",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(
                row, "daily_break_out_location", None
            ),
            "Break Out Address 1; Break Out Address 2",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(
                row, "daily_lunch_in_location", None
            ),
            "Lunch In Address",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(
                row, "daily_lunch_out_location", None
            ),
            "Lunch Out Address",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_clock_image", None),
            "In /media/clock-in.jpg / Out /media/clock-out.jpg",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_lunch_image", None),
            "In /media/lunch-in.jpg / Out /media/lunch-out.jpg",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_late_come", None),
            "00:05",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_early_out", None),
            "00:10",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(
                self._daily_row(early_out_duration=""), "daily_early_out", None
            ),
            "00:00",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(
                self._daily_row(early_out_duration=None), "daily_early_out", None
            ),
            "00:00",
        )
        leave_row = self._daily_row(early_out_duration="")
        leave_row.is_leave_only = True
        self.assertEqual(
            _attendance_activity_daily_export_value(
                leave_row, "daily_early_out", None
            ),
            "",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_overtime", None),
            "00:30",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_basic_hours", None),
            "",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_rest_day", None),
            "",
        )
        row.holiday = "Founding Day"
        row.holiday_type = "special"
        row.is_rest_day = True
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_shift_start", None),
            "09:00",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_shift_end", None),
            "18:00",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_rest_day", None),
            "Yes",
        )
        leave_row.is_rest_day = True
        self.assertEqual(
            _attendance_activity_daily_export_value(
                leave_row, "daily_rest_day", None
            ),
            "",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_holiday_type", None),
            "Special Holiday",
        )
        row.holiday_type = "unclassified"
        row.is_rest_day = False
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_holiday_type", None),
            "Unclassified",
        )

    def _premium_row(
        self,
        start,
        end,
        schedule_start=time(9, 0),
        schedule_end=time(17, 0),
        holiday_type=None,
        is_rest_day=False,
        is_night_shift=False,
    ):
        row = self._daily_row()
        row.attendance_date = start.date()
        row.schedule = (
            SimpleNamespace(
                start_time=schedule_start,
                end_time=schedule_end,
                is_night_shift=is_night_shift,
            )
            if schedule_end
            else None
        )
        row.work_segments = [
            self._segment(
                clock_in=start.time(),
                clock_out=end.time(),
                clock_in_date=start.date(),
                clock_out_date=end.date(),
                in_datetime=start,
                out_datetime=end,
            )
        ]
        row.holiday_type = holiday_type
        row.is_rest_day = is_rest_day
        return row

    def _premium_value(self, row, field_name):
        return _attendance_activity_daily_export_value(row, field_name, None)

    def test_premium_export_buckets_split_holiday_rest_day_and_overtime(self):
        start = datetime(2026, 4, 10, 9, 0)
        end = datetime(2026, 4, 10, 19, 0)

        special = self._premium_row(start, end, holiday_type="special")
        self.assertEqual(self._premium_value(special, "daily_worked_special_holiday"), "08:00")
        self.assertEqual(self._premium_value(special, "daily_ot_worked_special_holiday"), "02:00")

        regular = self._premium_row(start, end, holiday_type="regular")
        self.assertEqual(self._premium_value(regular, "daily_worked_regular_holiday"), "08:00")
        self.assertEqual(self._premium_value(regular, "daily_ot_worked_regular_holiday"), "02:00")

        rest_day = self._premium_row(start, end, is_rest_day=True)
        self.assertEqual(self._premium_value(rest_day, "daily_worked_rest_day"), "08:00")
        self.assertEqual(self._premium_value(rest_day, "daily_ot_worked_rest_day"), "02:00")

        regular_rest = self._premium_row(
            start, end, holiday_type="regular", is_rest_day=True
        )
        self.assertEqual(
            self._premium_value(regular_rest, "daily_rest_day_regular_holiday"),
            "08:00",
        )
        self.assertEqual(
            self._premium_value(regular_rest, "daily_ot_regular_holiday_rest_day"),
            "02:00",
        )
        self.assertEqual(
            self._premium_value(regular_rest, "daily_worked_regular_holiday"),
            "00:00",
        )
        self.assertEqual(
            self._premium_value(regular_rest, "daily_worked_rest_day"),
            "00:00",
        )

        special_rest = self._premium_row(
            start, end, holiday_type="special", is_rest_day=True
        )
        self.assertEqual(
            self._premium_value(special_rest, "daily_rest_day_special_holiday"),
            "08:00",
        )
        self.assertEqual(
            self._premium_value(special_rest, "daily_ot_special_holiday_rest_day"),
            "02:00",
        )

    def test_premium_export_buckets_split_night_differential(self):
        row = self._premium_row(
            datetime(2026, 4, 10, 20, 0),
            datetime(2026, 4, 11, 6, 0),
            schedule_start=time(20, 0),
            schedule_end=time(4, 0),
            is_night_shift=True,
        )

        self.assertEqual(self._premium_value(row, "daily_night_differential"), "06:00")
        self.assertEqual(
            self._premium_value(row, "daily_night_differential_overtime"),
            "02:00",
        )

    def test_premium_export_buckets_split_holiday_rest_day_night_differential(self):
        row = self._premium_row(
            datetime(2026, 4, 10, 20, 0),
            datetime(2026, 4, 11, 6, 0),
            schedule_start=time(20, 0),
            schedule_end=time(4, 0),
            holiday_type="regular",
            is_rest_day=True,
            is_night_shift=True,
        )

        self.assertEqual(
            self._premium_value(
                row, "daily_night_differential_rest_day_regular_holiday"
            ),
            "06:00",
        )
        self.assertEqual(
            self._premium_value(
                row,
                "daily_night_differential_rest_day_regular_holiday_overtime",
            ),
            "02:00",
        )

        special_row = self._premium_row(
            datetime(2026, 4, 10, 21, 0),
            datetime(2026, 4, 11, 2, 0),
            schedule_start=time(21, 0),
            schedule_end=time(1, 0),
            holiday_type="special",
            is_rest_day=True,
            is_night_shift=True,
        )
        self.assertEqual(
            self._premium_value(
                special_row, "daily_night_differential_rest_day_special_holiday"
            ),
            "03:00",
        )
        self.assertEqual(
            self._premium_value(
                special_row,
                "daily_night_differential_rest_day_special_holiday_overtime",
            ),
            "01:00",
        )

    def test_premium_export_no_schedule_treats_all_work_as_non_overtime(self):
        row = self._premium_row(
            datetime(2026, 4, 10, 9, 0),
            datetime(2026, 4, 10, 19, 0),
            schedule_end=None,
            is_rest_day=True,
        )

        self.assertEqual(self._premium_value(row, "daily_worked_rest_day"), "10:00")
        self.assertEqual(self._premium_value(row, "daily_ot_worked_rest_day"), "00:00")

    def test_premium_export_blank_schedule_treats_all_work_as_non_overtime_rest_day(self):
        row = self._premium_row(
            datetime(2026, 4, 10, 9, 0),
            datetime(2026, 4, 10, 19, 0),
            is_rest_day=True,
        )
        row.schedule = SimpleNamespace(
            start_time=None,
            end_time=None,
            is_night_shift=False,
        )

        self.assertEqual(self._premium_value(row, "daily_worked_rest_day"), "10:00")
        self.assertEqual(self._premium_value(row, "daily_ot_worked_rest_day"), "00:00")

    @patch("attendance.views.views.format_export_value")
    @patch("attendance.views.views._attendance_activity_export_daily_rows")
    def test_export_data_collapses_activity_rows_to_daily_rows(
        self, daily_rows, format_export_value
    ):
        format_export_value.side_effect = self._format_export_value
        employee = SimpleNamespace(id=101)
        attendance_date = date(2026, 4, 10)
        daily_rows.return_value = [
            self._daily_row(late_come_duration="07:00", early_out_duration="02:00")
        ]
        activities = FakeActivityQuerySet(
            [
                SimpleNamespace(employee_id_id=101, attendance_date=attendance_date),
                SimpleNamespace(employee_id_id=101, attendance_date=attendance_date),
            ]
        )

        data = _attendance_activity_export_data(
            activities,
            [
                ("daily_clock_in", "Clock In"),
                ("daily_clock_out", "Clock Out"),
                ("daily_break_in", "Break In"),
                ("daily_break_out", "Break Out"),
                ("daily_break_in_location", "Break In Location"),
                ("daily_late_come", "Late Come"),
                ("daily_early_out", "Early Out"),
            ],
            employee,
        )

        self.assertEqual(data["Clock In"], ["09:00"])
        self.assertEqual(data["Clock Out"], ["17:00"])
        self.assertEqual(data["Break In"], ["10:00; 15:00"])
        self.assertEqual(data["Break Out"], ["10:15; 15:10"])
        self.assertEqual(
            data["Break In Location"],
            ["Break In Address 1; Break In Address 2"],
        )
        self.assertEqual(data["Late Come"], ["07:00"])
        self.assertEqual(data["Early Out"], ["02:00"])

    @patch("attendance.views.views.format_export_value")
    @patch("attendance.views.views._attendance_activity_export_daily_rows")
    def test_payroll_group_export_fills_every_employee_date_with_empty_rows(
        self, daily_rows, format_export_value
    ):
        format_export_value.side_effect = self._format_export_value

        def employee(pk, employee_no):
            return SimpleNamespace(
                id=pk,
                employee_no=employee_no,
                get_full_name=lambda: f"Employee {employee_no}",
                employee_work_info=SimpleNamespace(
                    branch_id="Main Branch",
                    department_id="HR",
                    payroll_group_id="Semi Monthly",
                    shift_id="Morning",
                    work_type_id="Office",
                ),
            )

        emp1 = employee(101, "E001")
        emp2 = employee(102, "E002")
        real_row = self._daily_row()
        real_row.employee = emp1
        real_row.attendance_date = date(2026, 7, 1)
        real_row.work_hours = "08:00"
        leave_row = self._daily_row(early_out_duration="")
        leave_row.employee = emp1
        leave_row.attendance_date = date(2026, 7, 2)
        leave_row.work_in = None
        leave_row.work_out = None
        leave_row.table_clock_in = None
        leave_row.table_clock_out = None
        leave_row.work_hours = None
        leave_row.break_hours = None
        leave_row.lunch_hours = None
        leave_row.overtime = None
        leave_row.leave = "Vacation Leave"
        leave_row.leave_type = "Vacation Leave"
        leave_row.leave_days = 1
        leave_row.is_leave_only = True
        daily_rows.return_value = [real_row, leave_row]

        rows = _attendance_activity_payroll_group_daily_rows(
            FakeActivityQuerySet([]),
            [emp1, emp2],
            date(2026, 7, 1),
            date(2026, 7, 3),
        )
        data = _attendance_activity_export_data_from_rows(
            rows,
            [
                ("employee_number", "Employee No."),
                ("attendance_date", "Attendance Date"),
                ("daily_clock_in", "Clock In"),
                ("daily_early_out", "Early Out"),
                ("daily_work_hours", "Work Hours"),
                ("daily_basic_hours", "Basic Hours"),
                ("daily_break_hours", "Break Hours"),
                ("daily_lunch_hours", "Lunch Hours"),
                ("daily_overtime", "Overtime"),
                ("daily_worked_special_holiday", "Worked on Special Holiday"),
            ],
            None,
        )

        self.assertEqual(len(rows), 6)
        self.assertEqual(
            data["Employee No."],
            ["E001", "E001", "E001", "E002", "E002", "E002"],
        )
        self.assertEqual(
            data["Attendance Date"],
            [
                date(2026, 7, 1),
                date(2026, 7, 2),
                date(2026, 7, 3),
                date(2026, 7, 1),
                date(2026, 7, 2),
                date(2026, 7, 3),
            ],
        )
        self.assertEqual(data["Clock In"], ["09:00", "", "", "", "", ""])
        self.assertEqual(
            data["Early Out"], ["00:10", "", "00:00", "00:00", "00:00", "00:00"]
        )
        self.assertEqual(
            data["Work Hours"], ["08:00", "", "00:00", "00:00", "00:00", "00:00"]
        )
        self.assertEqual(data["Basic Hours"], ["", "", "", "", "", ""])
        self.assertEqual(
            data["Break Hours"], ["00:25", "", "00:00", "00:00", "00:00", "00:00"]
        )
        self.assertEqual(
            data["Lunch Hours"], ["01:00", "", "00:00", "00:00", "00:00", "00:00"]
        )
        self.assertEqual(
            data["Overtime"], ["00:30", "", "00:00", "00:00", "00:00", "00:00"]
        )
        self.assertEqual(
            data["Worked on Special Holiday"],
            ["00:00", "", "00:00", "00:00", "00:00", "00:00"],
        )

    @patch("attendance.views.views.format_export_value")
    @patch("attendance.views.views._attendance_activity_export_daily_rows")
    def test_payroll_group_export_orders_cross_month_dates_chronologically(
        self, daily_rows, format_export_value
    ):
        format_export_value.side_effect = self._format_export_value
        employee = SimpleNamespace(
            id=101,
            employee_no="E001",
            get_full_name=lambda: "Employee E001",
            employee_work_info=SimpleNamespace(
                branch_id="Main Branch",
                department_id="HR",
                payroll_group_id="Semi Monthly",
                shift_id="Morning",
                work_type_id="Office",
            ),
        )
        daily_rows.return_value = []

        rows = _attendance_activity_payroll_group_daily_rows(
            FakeActivityQuerySet([]),
            [employee],
            date(2026, 4, 26),
            date(2026, 5, 8),
        )
        data = _attendance_activity_export_data_from_rows(
            rows,
            [
                ("employee_number", "Employee No."),
                ("attendance_date", "Attendance Date"),
            ],
            None,
        )

        self.assertEqual(
            data["Attendance Date"],
            [
                date(2026, 4, 26),
                date(2026, 4, 27),
                date(2026, 4, 28),
                date(2026, 4, 29),
                date(2026, 4, 30),
                date(2026, 5, 1),
                date(2026, 5, 2),
                date(2026, 5, 3),
                date(2026, 5, 4),
                date(2026, 5, 5),
                date(2026, 5, 6),
                date(2026, 5, 7),
                date(2026, 5, 8),
            ],
        )

    def test_attendance_date_export_value_stays_date_before_workbook_write(self):
        row = self._daily_row()
        row.attendance_date = date(2026, 5, 1)
        row.employee.get_full_name = lambda: "Employee E001"

        value = _attendance_activity_export_row_value(
            row,
            "attendance_date",
            None,
            lambda export_value: export_value.strftime("%m/%d/%Y"),
        )

        self.assertEqual(value, date(2026, 5, 1))

    def test_plain_export_frame_formats_attendance_date_as_mdy(self):
        output = io.BytesIO()
        writer = pd.ExcelWriter(output, engine="xlsxwriter")
        df = pd.DataFrame(
            {
                "Employee No.": ["E001", "E001"],
                "Attendance Date": [date(2026, 4, 26), date(2026, 5, 1)],
            }
        )

        _write_plain_export_frame(writer, df, "Sheet1")
        writer.close()
        output.seek(0)
        workbook = load_workbook(output, data_only=False)
        sheet = workbook["Sheet1"]

        self.assertEqual(sheet["B2"].value, datetime(2026, 4, 26))
        self.assertEqual(sheet["B3"].value, datetime(2026, 5, 1))
        self.assertEqual(sheet["B2"].number_format, "m/d/yyyy")
        self.assertEqual(sheet["B3"].number_format, "m/d/yyyy")

    @patch("attendance.views.views.format_export_value")
    @patch("attendance.views.views._attendance_activity_export_daily_rows")
    def test_payroll_group_export_keeps_rest_day_ot_from_fallback_schedule(
        self, daily_rows, format_export_value
    ):
        format_export_value.side_effect = self._format_export_value
        attendance_date = date(2026, 7, 4)
        employee = SimpleNamespace(
            id=101,
            employee_no="E001",
            get_full_name=lambda: "Employee E001",
            employee_work_info=SimpleNamespace(
                branch_id="Main Branch",
                department_id="HR",
                payroll_group_id="Semi Monthly",
                shift_id="Morning",
                work_type_id="Office",
            ),
        )
        row = self._premium_row(
            datetime(2026, 7, 4, 9, 0),
            datetime(2026, 7, 4, 18, 0),
            schedule_start=time(8, 0),
            schedule_end=time(17, 0),
            is_rest_day=True,
        )
        row.employee = employee
        row.attendance_date = attendance_date
        row.work_in = self._segment(
            clock_in=time(9, 0),
            clock_in_date=attendance_date,
        )
        row.work_out = self._segment(
            clock_out=time(18, 0),
            clock_out_date=attendance_date,
        )
        daily_rows.return_value = [row]

        rows = _attendance_activity_payroll_group_daily_rows(
            FakeActivityQuerySet(
                [
                    SimpleNamespace(
                        employee_id_id=employee.id,
                        attendance_date=attendance_date,
                    )
                ]
            ),
            [employee],
            attendance_date,
            attendance_date,
        )
        data = _attendance_activity_export_data_from_rows(
            rows,
            [
                ("employee_number", "Employee No."),
                ("attendance_date", "Attendance Date"),
                ("daily_shift_start", "Shift Start"),
                ("daily_shift_end", "Shift End"),
                ("daily_rest_day", "Rest Day"),
                ("daily_worked_rest_day", "Worked on Restday"),
                ("daily_ot_worked_rest_day", "OT on Worked Restday"),
            ],
            None,
        )

        self.assertEqual(data["Shift Start"], ["08:00"])
        self.assertEqual(data["Shift End"], ["17:00"])
        self.assertEqual(data["Rest Day"], ["Yes"])
        self.assertNotIn("__Rest Day", data)
        self.assertEqual(data["Worked on Restday"], ["08:00"])
        self.assertEqual(data["OT on Worked Restday"], ["01:00"])

    def _formula_workbook(
        self, df, selected_columns, total_ranges=None, totals_sheet_name=None
    ):
        output = io.BytesIO()
        writer = pd.ExcelWriter(output, engine="xlsxwriter")
        writer.book.set_calc_mode("auto")
        df.to_excel(writer, index=False, sheet_name="Sheet1")
        _write_export_row_formulas(
            writer.book,
            writer.sheets["Sheet1"],
            df,
            selected_columns,
            total_ranges or [],
        )
        if totals_sheet_name:
            _write_export_totals_sheet(
                writer,
                "Sheet1",
                df,
                selected_columns,
                total_ranges or [],
                totals_sheet_name,
            )
        writer.close()
        output.seek(0)
        return load_workbook(output, data_only=False)

    def _cell_formula_text(self, cell):
        return getattr(cell.value, "text", cell.value)

    def test_export_row_duration_columns_are_excel_formulas(self):
        selected_columns = [
            ("employee_number", "Employee No."),
            ("daily_clock_in", "Clock In"),
            ("daily_clock_out", "Clock Out"),
            ("daily_break_in", "Break In"),
            ("daily_break_out", "Break Out"),
            ("daily_lunch_in", "Lunch In"),
            ("daily_lunch_out", "Lunch Out"),
            ("daily_shift_start", "Shift Start"),
            ("daily_shift_end", "Shift End"),
            ("daily_late_come", "Late Come"),
            ("daily_early_out", "Early Out"),
            ("daily_work_hours", "Work Hours"),
            ("daily_basic_hours", "Basic Hours"),
            ("daily_break_hours", "Break Hours"),
            ("daily_lunch_hours", "Lunch Hours"),
            ("daily_overtime", "Overtime"),
            ("daily_leave_type", "Leave Type"),
        ]
        df = pd.DataFrame(
            {
                "Employee No.": ["E001", "E001"],
                "Clock In": ["09:15", ""],
                "Clock Out": ["18:30", ""],
                "Break In": ["10:00; 15:00", ""],
                "Break Out": ["10:15; 15:10", ""],
                "Lunch In": ["12:00", ""],
                "Lunch Out": ["13:00", ""],
                "Shift Start": ["09:00", ""],
                "Shift End": ["18:00", ""],
                "Late Come": ["", ""],
                "Early Out": ["", ""],
                "Work Hours": ["", ""],
                "Basic Hours": ["", ""],
                "Break Hours": ["", ""],
                "Lunch Hours": ["", ""],
                "Overtime": ["", ""],
                "Leave Type": ["", "Vacation Leave"],
            }
        )

        workbook = self._formula_workbook(df, selected_columns)
        sheet = workbook["Sheet1"]

        late_formula = self._cell_formula_text(sheet["J2"])
        early_formula = self._cell_formula_text(sheet["K2"])
        work_formula = self._cell_formula_text(sheet["L2"])
        basic_formula = self._cell_formula_text(sheet["M2"])
        break_formula = self._cell_formula_text(sheet["N2"])
        lunch_formula = self._cell_formula_text(sheet["O2"])
        overtime_formula = self._cell_formula_text(sheet["P2"])

        self.assertIn("B2", late_formula)
        self.assertIn("H2", late_formula)
        self.assertIn('"[hh]:mm"', late_formula)
        self.assertIn("C2", early_formula)
        self.assertIn("I2", early_formula)
        self.assertIn('"[hh]:mm"', early_formula)
        self.assertIn("B2", work_formula)
        self.assertIn("C2", work_formula)
        self.assertIn('"[hh]:mm"', work_formula)
        self.assertIn("TEXTSPLIT(E2", work_formula)
        self.assertIn("TEXTSPLIT(D2", work_formula)
        self.assertIn("B2", basic_formula)
        self.assertIn("C2", basic_formula)
        self.assertIn("H2", basic_formula)
        self.assertIn("I2", basic_formula)
        self.assertIn("TIME(1,0,0)", basic_formula)
        self.assertIn('"[hh]:mm"', basic_formula)
        self.assertIn("TEXTSPLIT(E2", break_formula)
        self.assertIn("TEXTSPLIT(D2", break_formula)
        self.assertIn('"[hh]:mm"', break_formula)
        self.assertIn("TEXTSPLIT(G2", lunch_formula)
        self.assertIn("TEXTSPLIT(F2", lunch_formula)
        self.assertIn('"[hh]:mm"', lunch_formula)
        self.assertIn("C2", overtime_formula)
        self.assertIn("I2", overtime_formula)
        self.assertIn('"[hh]:mm"', overtime_formula)
        for formula in (
            late_formula,
            early_formula,
            work_formula,
            basic_formula,
            break_formula,
            lunch_formula,
            overtime_formula,
        ):
            self.assertNotIn("@", formula)

        for cell_ref in ("J3", "K3", "L3", "M3", "N3", "O3", "P3"):
            self.assertIn(sheet[cell_ref].value, (None, ""))

    def test_work_basic_and_overtime_formulas_zero_rest_day_and_holiday_rows(self):
        selected_columns = [
            ("employee_number", "Employee No."),
            ("daily_clock_in", "Clock In"),
            ("daily_clock_out", "Clock Out"),
            ("daily_shift_start", "Shift Start"),
            ("daily_shift_end", "Shift End"),
            ("daily_work_hours", "Work Hours"),
            ("daily_basic_hours", "Basic Hours"),
            ("daily_overtime", "Overtime"),
        ]
        df = pd.DataFrame(
            {
                "Employee No.": ["E001", "E002", "E003"],
                "Clock In": ["09:00", "09:00", "09:00"],
                "Clock Out": ["18:00", "18:00", ""],
                "Shift Start": ["08:00", "08:00", "08:00"],
                "Shift End": ["17:00", "17:00", "17:00"],
                "Work Hours": ["", "", ""],
                "Basic Hours": ["", "", ""],
                "Overtime": ["", "", ""],
                "__Rest Day": ["Yes", "", ""],
                "__Holiday Type": ["", "Special Holiday", "Regular Holiday"],
            }
        )

        workbook = self._formula_workbook(df, selected_columns)
        sheet = workbook["Sheet1"]

        rest_day_formulas = [
            self._cell_formula_text(sheet[cell_ref])
            for cell_ref in ("F2", "G2", "H2")
        ]

        for formula in rest_day_formulas:
            self.assertIn('TRIM(I2&"")', formula)
            self.assertIn('B2<>""', formula)
            self.assertIn('C2<>""', formula)
            self.assertIn('"00:00"', formula)
            self.assertNotIn("@", formula)

        holiday_formulas = [
            self._cell_formula_text(sheet[cell_ref])
            for cell_ref in ("F3", "G3", "H3")
        ]
        for formula in holiday_formulas:
            self.assertIn('TRIM(J3&"")', formula)
            self.assertIn('SEARCH("SPECIAL"', formula)
            self.assertIn('SEARCH("REGULAR"', formula)
            self.assertIn('B3<>""', formula)
            self.assertIn('C3<>""', formula)
            self.assertIn('"00:00"', formula)
            self.assertNotIn("@", formula)

        blank_clock_formulas = [
            self._cell_formula_text(sheet[cell_ref])
            for cell_ref in ("F4", "G4", "H4")
        ]
        for formula in blank_clock_formulas:
            self.assertIn('TRIM(J4&"")', formula)
            self.assertIn('B4<>""', formula)
            self.assertIn('C4<>""', formula)
            self.assertIn('C4=""', formula)

    def test_premium_export_columns_are_excel_formulas(self):
        selected_columns = [
            ("employee_number", "Employee No."),
            ("daily_clock_in", "Clock In"),
            ("daily_clock_out", "Clock Out"),
            ("daily_break_in", "Break In"),
            ("daily_break_out", "Break Out"),
            ("daily_lunch_in", "Lunch In"),
            ("daily_lunch_out", "Lunch Out"),
            ("daily_shift_start", "Shift Start"),
            ("daily_shift_end", "Shift End"),
            ("daily_shift_day", "Shift Day"),
            ("daily_holiday_type", "Holiday Type"),
            ("daily_worked_special_holiday", "Worked on Special Holiday"),
            ("daily_ot_worked_special_holiday", "OT on Worked on Special Holiday"),
            ("daily_worked_regular_holiday", "Worked on Regular Holiday"),
            ("daily_ot_worked_regular_holiday", "OT on Worked on Regular Holiday"),
            ("daily_worked_rest_day", "Worked on Restday"),
            ("daily_ot_worked_rest_day", "OT on Worked Restday"),
            ("daily_night_differential", "Night Differential Hours"),
            (
                "daily_night_differential_overtime",
                "Night Differential Hours- OVERTIME",
            ),
            (
                "daily_night_differential_rest_day_overtime",
                "Night Differential - Rest Day Overtime",
            ),
            (
                "daily_night_differential_rest_day",
                "Night Differential Hours-REST DAY",
            ),
            (
                "daily_night_differential_regular_holiday",
                "Night Differential Regular Holiday - Hours",
            ),
            (
                "daily_night_differential_special_holiday",
                "Night Differential Special Holiday - Hours",
            ),
            (
                "daily_night_differential_special_holiday_overtime",
                "Night Differential Hours-SPECIAL HOL. OVERTIME",
            ),
            (
                "daily_night_differential_regular_holiday_overtime",
                "Night Differential - Overtime - Legal Hours",
            ),
            ("daily_rest_day_regular_holiday", "Rest Day Hours- Regular Holiday"),
            (
                "daily_ot_regular_holiday_rest_day",
                "Overtime hours - Regular Holiday - Rest Day",
            ),
            (
                "daily_night_differential_rest_day_regular_holiday_overtime",
                "Night Differential Hours-REST DAY Regular HOL. OVERTIME",
            ),
            (
                "daily_night_differential_rest_day_regular_holiday",
                "Night Differential Hours-REST DAY Regular Pay.",
            ),
            ("daily_rest_day_special_holiday", "Rest Day Hours - Special Holiday"),
            (
                "daily_night_differential_rest_day_special_holiday",
                "Night Differential Hours-REST DAY SPECIAL HOL.",
            ),
            (
                "daily_night_differential_rest_day_special_holiday_overtime",
                "Night Differential Hours-REST DAY Special HOL. OVERTIME",
            ),
            (
                "daily_ot_special_holiday_rest_day",
                "Overtime hours - Special Holiday - Rest Day",
            ),
            ("daily_leave_type", "Leave Type"),
        ]
        df = pd.DataFrame(
            {
                "Employee No.": ["E001"] * 7,
                "Clock In": ["20:00", "20:00", "20:00", "20:00", "20:00", "20:00", ""],
                "Clock Out": ["06:00", "06:00", "06:00", "06:00", "06:00", "06:00", ""],
                "Break In": [""] * 7,
                "Break Out": [""] * 7,
                "Lunch In": [""] * 7,
                "Lunch Out": [""] * 7,
                "Shift Start": ["20:00", "20:00", "20:00", "20:00", "20:00", "20:00", ""],
                "Shift End": ["04:00", "04:00", "04:00", "04:00", "04:00", "04:00", ""],
                "Shift Day": [
                    "Friday",
                    "Friday",
                    "Saturday",
                    "Saturday",
                    "Saturday",
                    "Friday",
                    "Friday",
                ],
                "Holiday Type": [
                    "Special Holiday",
                    "Regular Holiday",
                    "",
                    "Regular Holiday",
                    "Special Holiday",
                    "",
                    "",
                ],
                "Worked on Special Holiday": [""] * 7,
                "OT on Worked on Special Holiday": [""] * 7,
                "Worked on Regular Holiday": [""] * 7,
                "OT on Worked on Regular Holiday": [""] * 7,
                "Worked on Restday": [""] * 7,
                "OT on Worked Restday": [""] * 7,
                "Night Differential Hours": [""] * 7,
                "Night Differential Hours- OVERTIME": [""] * 7,
                "Night Differential - Rest Day Overtime": [""] * 7,
                "Night Differential Hours-REST DAY": [""] * 7,
                "Night Differential Regular Holiday - Hours": [""] * 7,
                "Night Differential Special Holiday - Hours": [""] * 7,
                "Night Differential Hours-SPECIAL HOL. OVERTIME": [""] * 7,
                "Night Differential - Overtime - Legal Hours": [""] * 7,
                "Rest Day Hours- Regular Holiday": [""] * 7,
                "Overtime hours - Regular Holiday - Rest Day": [""] * 7,
                "Night Differential Hours-REST DAY Regular HOL. OVERTIME": [""] * 7,
                "Night Differential Hours-REST DAY Regular Pay.": [""] * 7,
                "Rest Day Hours - Special Holiday": [""] * 7,
                "Night Differential Hours-REST DAY SPECIAL HOL.": [""] * 7,
                "Night Differential Hours-REST DAY Special HOL. OVERTIME": [""] * 7,
                "Overtime hours - Special Holiday - Rest Day": [""] * 7,
                "Leave Type": ["", "", "", "", "", "", "Vacation Leave"],
                "__Rest Day": ["", "", "Yes", "Yes", "Yes", "", ""],
            }
        )

        workbook = self._formula_workbook(df, selected_columns, [])
        sheet = workbook["Sheet1"]

        field_columns = {
            field_name: index
            for index, (field_name, _label) in enumerate(selected_columns, start=1)
        }

        def formula(field_name, row_number):
            return self._cell_formula_text(
                sheet.cell(row=row_number, column=field_columns[field_name])
            )

        special_formula = formula("daily_worked_special_holiday", 2)
        regular_formula = formula("daily_worked_regular_holiday", 3)
        rest_formula = formula("daily_worked_rest_day", 4)
        regular_rest_formula = formula("daily_rest_day_regular_holiday", 5)
        special_rest_formula = formula("daily_rest_day_special_holiday", 6)
        ordinary_nd_formula = formula("daily_night_differential", 7)
        leave_formula = formula("daily_worked_special_holiday", 8)

        self.assertNotIn("daily_rest_day", field_columns)
        self.assertNotIn("daily_shift_schedule", field_columns)
        hidden_rest_day_cell = sheet.cell(
            row=2, column=len(df.columns)
        ).coordinate
        hidden_rest_day_col = hidden_rest_day_cell.rstrip("2")

        self.assertIn('SEARCH("Special",K2)', special_formula)
        self.assertIn(f'TRIM({hidden_rest_day_col}2&"")', special_formula)
        self.assertIn('""', special_formula)
        self.assertIn('SEARCH("Regular",K3)', regular_formula)
        self.assertIn(f'TRIM({hidden_rest_day_col}4&"")', rest_formula)
        self.assertIn('SEARCH("Regular",K5)', regular_rest_formula)
        self.assertIn(f'TRIM({hidden_rest_day_col}5&"")', regular_rest_formula)
        self.assertIn('SEARCH("Special",K6)', special_rest_formula)
        self.assertIn(f'TRIM({hidden_rest_day_col}6&"")', special_rest_formula)
        self.assertIn('NOT(ISNUMBER(SEARCH("Regular",K7)))', ordinary_nd_formula)
        self.assertIn('NOT(ISNUMBER(SEARCH("Special",K7)))', ordinary_nd_formula)
        self.assertIn("TIME(22,0,0)", ordinary_nd_formula)
        for formula_text in (
            special_formula,
            regular_formula,
            rest_formula,
            regular_rest_formula,
            special_rest_formula,
            ordinary_nd_formula,
        ):
            self.assertTrue(formula_text.startswith("="))
            self.assertNotIn("@", formula_text)
        self.assertIn(leave_formula, (None, ""))

    def test_premium_export_formulas_prefer_visible_rest_day_column(self):
        selected_columns = [
            ("employee_number", "Employee No."),
            ("daily_clock_in", "Clock In"),
            ("daily_clock_out", "Clock Out"),
            ("daily_shift_start", "Shift Start"),
            ("daily_shift_end", "Shift End"),
            ("daily_rest_day", "Rest Day"),
            ("daily_holiday_type", "Holiday Type"),
            ("daily_worked_rest_day", "Worked on Restday"),
            ("daily_ot_worked_rest_day", "OT on Worked Restday"),
        ]
        df = pd.DataFrame(
            {
                "Employee No.": ["E001"],
                "Clock In": ["09:00"],
                "Clock Out": ["18:00"],
                "Shift Start": ["08:00"],
                "Shift End": ["17:00"],
                "Rest Day": ["Yes"],
                "Holiday Type": [""],
                "Worked on Restday": [""],
                "OT on Worked Restday": [""],
            }
        )

        workbook = self._formula_workbook(df, selected_columns, [])
        sheet = workbook["Sheet1"]

        rest_formula = self._cell_formula_text(sheet["H2"])
        overtime_formula = self._cell_formula_text(sheet["I2"])

        self.assertIn('TRIM(F2&"")', rest_formula)
        self.assertIn('TRIM(F2&"")', overtime_formula)
        self.assertNotIn("__Rest Day", [cell.value for cell in sheet[1]])

    def test_premium_export_formulas_allow_blank_shift_times_for_rest_day_work(self):
        selected_columns = [
            ("employee_number", "Employee No."),
            ("daily_clock_in", "Clock In"),
            ("daily_clock_out", "Clock Out"),
            ("daily_shift_start", "Shift Start"),
            ("daily_shift_end", "Shift End"),
            ("daily_holiday_type", "Holiday Type"),
            ("daily_worked_rest_day", "Worked on Restday"),
            ("daily_ot_worked_rest_day", "OT on Worked Restday"),
        ]
        df = pd.DataFrame(
            {
                "Employee No.": ["E001"],
                "Clock In": ["09:00"],
                "Clock Out": ["17:00"],
                "Shift Start": [""],
                "Shift End": [""],
                "Holiday Type": [""],
                "Worked on Restday": [""],
                "OT on Worked Restday": [""],
                "__Rest Day": ["Yes"],
            }
        )

        workbook = self._formula_workbook(df, selected_columns, [])
        sheet = workbook["Sheet1"]

        rest_formula = self._cell_formula_text(sheet["G2"])
        overtime_formula = self._cell_formula_text(sheet["H2"])

        self.assertIn('=IF(AND(AND(B2<>"",C2<>""),', rest_formula)
        self.assertIn("IF(AND(D2<>\"\",E2<>\"\"),MIN", rest_formula)
        self.assertIn('""', overtime_formula)

    def test_totals_sheet_groups_by_employee_and_points_to_employee_ranges(self):
        selected_columns = [
            ("employee_number", "Employee No."),
            ("employee_id", "Employee"),
            ("daily_basic_hours", "Basic Hours"),
            ("daily_overtime", "Overtime"),
            ("daily_worked_special_holiday", "Worked on Special Holiday"),
            ("daily_late_come", "Late Come"),
        ]
        df = pd.DataFrame(
            {
                "Employee No.": ["E001", "E001", "E002"],
                "Employee": ["Ada Lovelace", "Ada Lovelace", "Grace Hopper"],
                "Basic Hours": ["08:00", "08:00", "08:00"],
                "Overtime": ["00:30", "01:00", "00:15"],
                "Worked on Special Holiday": ["02:00", "00:30", "00:00"],
                "Late Come": ["00:05", "00:10", "00:03"],
            }
        )

        total_ranges = _build_export_total_ranges(df, selected_columns)
        workbook = self._formula_workbook(
            df, selected_columns, total_ranges, totals_sheet_name="Totals"
        )
        sheet = workbook["Sheet1"]
        totals_sheet = workbook["Totals"]
        headers = [cell.value for cell in totals_sheet[1]]

        self.assertEqual(
            sheet["A2"].value,
            "E001",
        )
        self.assertEqual(sheet["A4"].value, "E002")
        self.assertNotIn("Total", df["Employee No."].tolist())
        self.assertEqual(
            total_ranges,
            [
                {
                    "start_df_row": 0,
                    "end_df_row": 1,
                    "employee_number": "E001",
                    "employee_name": "Ada Lovelace",
                },
                {
                    "start_df_row": 2,
                    "end_df_row": 2,
                    "employee_number": "E002",
                    "employee_name": "Grace Hopper",
                },
            ],
        )

        basic_col = headers.index("Total Basic Hours") + 1
        overtime_col = headers.index("OT Hours") + 1
        special_col = headers.index("Worked on Special Holiday") + 1
        late_col = headers.index("Late") + 1

        self.assertEqual(totals_sheet["A2"].value, "E001")
        self.assertEqual(totals_sheet["B2"].value, "Ada Lovelace")
        formula_ranges = (
            (totals_sheet.cell(2, basic_col), "'Sheet1'!C2:C3"),
            (totals_sheet.cell(2, overtime_col), "'Sheet1'!D2:D3"),
            (totals_sheet.cell(2, special_col), "'Sheet1'!E2:E3"),
            (totals_sheet.cell(2, late_col), "'Sheet1'!F2:F3"),
            (totals_sheet.cell(3, basic_col), "'Sheet1'!C4:C4"),
        )
        for cell, expected_range in formula_ranges:
            formula = self._cell_formula_text(cell)
            self.assertTrue(formula.startswith("=SUMPRODUCT("))
            self.assertIn(f"IFERROR(N({expected_range}),0)", formula)
            self.assertIn(f"LEFT({expected_range},FIND", formula)
            self.assertIn(f"MID({expected_range},FIND", formula)
            self.assertNotIn("TIMEVALUE", formula)
            self.assertNotIn("@", formula)

    def test_employee_separator_rows_shift_totals_and_keep_formulas_off_blank_rows(self):
        selected_columns = [
            ("employee_number", "Employee No."),
            ("employee_id", "Employee"),
            ("daily_clock_in", "Clock In"),
            ("daily_clock_out", "Clock Out"),
            ("daily_shift_start", "Shift Start"),
            ("daily_shift_end", "Shift End"),
            ("daily_basic_hours", "Basic Hours"),
            ("daily_overtime", "Overtime"),
            ("daily_late_come", "Late Come"),
        ]
        df = pd.DataFrame(
            {
                "Employee No.": ["E001", "E001", "E002"],
                "Employee": ["Ada Lovelace", "Ada Lovelace", "Grace Hopper"],
                "Clock In": ["09:00", "09:00", "08:00"],
                "Clock Out": ["18:00", "18:30", "17:15"],
                "Shift Start": ["08:00", "08:00", "08:00"],
                "Shift End": ["17:00", "17:00", "17:00"],
                "Basic Hours": ["", "", ""],
                "Overtime": ["", "", ""],
                "Late Come": ["", "", ""],
            }
        )

        total_ranges = _build_export_total_ranges(df, selected_columns)
        spaced_df, total_ranges = _insert_export_employee_separator_rows(
            df, total_ranges
        )
        workbook = self._formula_workbook(
            spaced_df, selected_columns, total_ranges, totals_sheet_name="Totals"
        )
        sheet = workbook["Sheet1"]
        totals_sheet = workbook["Totals"]
        headers = [cell.value for cell in totals_sheet[1]]

        self.assertEqual(
            spaced_df["Employee No."].tolist(),
            ["E001", "E001", "", "E002"],
        )
        self.assertEqual(
            total_ranges,
            [
                {
                    "start_df_row": 0,
                    "end_df_row": 1,
                    "employee_number": "E001",
                    "employee_name": "Ada Lovelace",
                },
                {
                    "start_df_row": 3,
                    "end_df_row": 3,
                    "employee_number": "E002",
                    "employee_name": "Grace Hopper",
                },
            ],
        )
        self.assertEqual(sheet["A2"].value, "E001")
        self.assertEqual(sheet["A4"].value, None)
        self.assertEqual(sheet["A5"].value, "E002")
        for cell_ref in ("G4", "H4", "I4"):
            self.assertIn(sheet[cell_ref].value, (None, ""))

        basic_col = headers.index("Total Basic Hours") + 1
        overtime_col = headers.index("OT Hours") + 1
        late_col = headers.index("Late") + 1
        expected_ranges = (
            (totals_sheet.cell(2, basic_col), "'Sheet1'!G2:G3"),
            (totals_sheet.cell(3, basic_col), "'Sheet1'!G5:G5"),
            (totals_sheet.cell(3, overtime_col), "'Sheet1'!H5:H5"),
            (totals_sheet.cell(3, late_col), "'Sheet1'!I5:I5"),
        )
        for cell, expected_range in expected_ranges:
            formula = self._cell_formula_text(cell)
            self.assertIn(f"IFERROR(N({expected_range}),0)", formula)
            self.assertNotIn("'Sheet1'!G4:G4", formula)
            self.assertNotIn("@", formula)

    def test_employee_separator_rows_do_not_add_trailing_blank_for_one_employee(self):
        selected_columns = [
            ("employee_number", "Employee No."),
            ("employee_id", "Employee"),
            ("daily_basic_hours", "Basic Hours"),
        ]
        df = pd.DataFrame(
            {
                "Employee No.": ["E001", "E001"],
                "Employee": ["Ada Lovelace", "Ada Lovelace"],
                "Basic Hours": ["08:00", "08:00"],
            }
        )

        total_ranges = _build_export_total_ranges(df, selected_columns)
        spaced_df, spaced_ranges = _insert_export_employee_separator_rows(
            df, total_ranges
        )

        self.assertEqual(spaced_df["Employee No."].tolist(), ["E001", "E001"])
        self.assertEqual(spaced_ranges, total_ranges)

    def test_totals_sheet_leaves_missing_total_sources_blank(self):
        selected_columns = [
            ("employee_number", "Employee No."),
            ("attendance_date", "Attendance Date"),
        ]
        df = pd.DataFrame(
            {
                "Employee No.": ["E001", "E002"],
                "Attendance Date": [date(2026, 4, 10), date(2026, 4, 11)],
            }
        )

        total_ranges = _build_export_total_ranges(df, selected_columns)
        workbook = self._formula_workbook(
            df, selected_columns, total_ranges, totals_sheet_name="Totals"
        )
        sheet = workbook["Sheet1"]
        totals_sheet = workbook["Totals"]

        self.assertEqual(
            [sheet["A2"].value, sheet["A3"].value],
            ["E001", "E002"],
        )
        self.assertEqual(totals_sheet["A2"].value, "E001")
        self.assertIsNone(totals_sheet["C2"].value)
        self.assertIsNone(totals_sheet["C3"].value)

    def test_empty_totals_sheet_has_headers_only(self):
        selected_columns = [
            ("employee_number", "Employee No."),
            ("daily_late_come", "Late Come"),
            ("daily_basic_hours", "Basic Hours"),
            ("daily_worked_special_holiday", "Worked on Special Holiday"),
        ]
        df = pd.DataFrame(
            {
                "Employee No.": [],
                "Late Come": [],
                "Basic Hours": [],
                "Worked on Special Holiday": [],
            }
        )

        total_ranges = _build_export_total_ranges(df, selected_columns)
        workbook = self._formula_workbook(
            df, selected_columns, total_ranges, totals_sheet_name="Totals"
        )
        totals_sheet = workbook["Totals"]

        self.assertEqual(total_ranges, [])
        self.assertEqual(totals_sheet["A1"].value, "EMP No.")
        self.assertEqual(totals_sheet["C1"].value, "Total Basic Hours")
        self.assertEqual(totals_sheet.max_row, 1)


class DailyActivityRowsTests(SimpleTestCase):
    databases = {"default"}

    def _template_employee(self):
        return SimpleNamespace(
            id=101,
            get_avatar="/media/avatar.jpg",
            employee_work_info=SimpleNamespace(
                branch_id="Main Branch",
                department_id="HR",
                job_position_id="Analyst",
            ),
        )

    def _image(self, url):
        return SimpleNamespace(url=url)

    def _activity(
        self,
        pk,
        employee,
        activity_type,
        clock_in,
        clock_out=None,
        clock_in_selfie=None,
        clock_out_selfie=None,
        shift_day="friday",
        in_datetime=None,
        out_datetime=None,
        attendance_date=None,
        clock_in_date=None,
        clock_out_date=None,
        is_auto_punch_out=False,
    ):
        attendance_date = attendance_date or date(2026, 4, 10)
        clock_in_date = clock_in_date or attendance_date
        return SimpleNamespace(
            id=pk,
            employee_id=employee,
            employee_id_id=employee.id,
            attendance_date=attendance_date,
            shift_day=shift_day,
            activity_type=activity_type,
            clock_in_date=clock_in_date,
            clock_in=clock_in,
            in_datetime=in_datetime or datetime.combine(clock_in_date, clock_in),
            clock_out_date=clock_out_date or (attendance_date if clock_out else None),
            clock_out=clock_out,
            is_auto_punch_out=is_auto_punch_out,
            out_datetime=out_datetime
            or (datetime.combine(attendance_date, clock_out) if clock_out else None),
            clock_in_selfie=clock_in_selfie,
            clock_out_selfie=clock_out_selfie,
            clock_in_gps_address="Clock In Address",
            clock_out_gps_address="Clock Out Address" if clock_out else None,
            gps_address=None,
            latitude=None,
            longitude=None,
            clock_in_maps_url="https://maps.example/in",
            clock_out_maps_url="https://maps.example/out" if clock_out else None,
        )

    def _multi_work_image_row(self):
        employee = self._template_employee()
        with patch("attendance.views.views.Attendance") as attendance_model:
            attendance_model.objects.filter.return_value = []
            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            1,
                            employee,
                            "work",
                            time(9, 0),
                            time(12, 0),
                            self._image("/media/work-1-in.jpg"),
                            self._image("/media/work-1-out.jpg"),
                        ),
                        self._activity(
                            2,
                            employee,
                            "work",
                            time(13, 0),
                            time(17, 0),
                            self._image("/media/work-2-in.jpg"),
                            self._image("/media/work-2-out.jpg"),
                        ),
                    ]
                )
            )
        return rows[0]

    @patch("attendance.views.views.Attendance")
    def test_build_daily_rows_groups_work_breaks_lunch_and_images(self, attendance_model):
        employee = SimpleNamespace(id=101)
        attendance = SimpleNamespace(
            id=None,
            employee_id_id=101,
            attendance_date=date(2026, 4, 10),
            shift_id="Morning",
            work_type_id="Office",
            minimum_hour="08:00",
            attendance_worked_hour="07:30",
            attendance_overtime="00:00",
            hours_pending=lambda: "00:30",
        )
        attendance_model.objects.filter.return_value = [attendance]
        break_in_image = SimpleNamespace(url="/media/break-in.jpg")
        break_out_image = SimpleNamespace(url="/media/break-out.jpg")

        rows = build_daily_activity_rows(
            FakeActivityQuerySet(
                [
                    self._activity(1, employee, "work", datetime(2026, 4, 10, 9).time(), datetime(2026, 4, 10, 17).time()),
                    self._activity(2, employee, "break", datetime(2026, 4, 10, 10).time(), datetime(2026, 4, 10, 10, 15).time(), break_in_image, break_out_image),
                    self._activity(3, employee, "break", datetime(2026, 4, 10, 15).time(), datetime(2026, 4, 10, 15, 10).time()),
                    self._activity(4, employee, "lunch", datetime(2026, 4, 10, 12).time(), datetime(2026, 4, 10, 13).time()),
                ]
            )
        )

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.activity_ids, [1, 2, 3, 4])
        self.assertEqual(row.detail_activity_id, 1)
        self.assertEqual(row.work_in.activity.id, 1)
        self.assertEqual(row.work_out.activity.id, 1)
        self.assertEqual(len(row.break_segments), 2)
        self.assertEqual(len(row.lunch_segments), 1)
        self.assertEqual(row.break_segments[0].clock_in_selfie, break_in_image)
        self.assertEqual(row.break_segments[0].clock_out_selfie, break_out_image)
        self.assertEqual(row.shift, "Morning")
        self.assertEqual(row.work_hours, "07:30")
        self.assertEqual(row.pending_hour, "00:30")
        self.assertEqual(row.late_come_duration, "")
        self.assertEqual(row.early_out_duration, "")

    @patch("attendance.views.views.Attendance")
    def test_open_work_after_lunch_keeps_real_clock_out(self, attendance_model):
        employee = SimpleNamespace(id=101)
        attendance_model.objects.filter.return_value = []

        rows = build_daily_activity_rows(
            FakeActivityQuerySet(
                [
                    self._activity(
                        1,
                        employee,
                        "work",
                        time(9, 0),
                    ),
                    self._activity(
                        2,
                        employee,
                        "lunch",
                        time(12, 0),
                        time(13, 0),
                    ),
                    self._activity(
                        3,
                        employee,
                        "work",
                        time(13, 0),
                    ),
                ]
            )
        )

        row = rows[0]
        self.assertEqual(row.work_in.clock_in, time(9, 0))
        self.assertEqual(row.work_out.clock_out, time(13, 0))
        self.assertIsNone(row.table_clock_out)
        self.assertEqual(len(row.lunch_segments), 1)
        self.assertEqual(row.lunch_segments[0].clock_out, time(13, 0))

    @patch("attendance.views.views.Attendance")
    def test_open_work_after_break_becomes_effective_table_clock_out(self, attendance_model):
        employee = SimpleNamespace(id=101)
        attendance_model.objects.filter.return_value = []

        rows = build_daily_activity_rows(
            FakeActivityQuerySet(
                [
                    self._activity(
                        1,
                        employee,
                        "work",
                        time(9, 0),
                        time(10, 0),
                    ),
                    self._activity(
                        2,
                        employee,
                        "break",
                        time(10, 0),
                        time(10, 15),
                    ),
                    self._activity(
                        3,
                        employee,
                        "work",
                        time(10, 15),
                    ),
                ]
            )
        )

        row = rows[0]
        self.assertEqual(row.work_in.clock_in, time(9, 0))
        self.assertEqual(row.work_out.clock_out, time(10, 0))
        self.assertEqual(row.table_clock_out.clock_out, time(10, 15))
        self.assertEqual(len(row.break_segments), 1)
        self.assertEqual(row.break_segments[0].clock_out, time(10, 15))

    @patch("attendance.views.views.Attendance")
    def test_single_open_work_segment_keeps_clock_out_blank(self, attendance_model):
        employee = SimpleNamespace(id=101)
        attendance_model.objects.filter.return_value = []

        rows = build_daily_activity_rows(
            FakeActivityQuerySet(
                [self._activity(1, employee, "work", time(9, 0))]
            )
        )

        self.assertEqual(rows[0].work_in.clock_in, time(9, 0))
        self.assertIsNone(rows[0].work_out)
        self.assertIsNone(rows[0].table_clock_out)

    @patch("attendance.views.views.Attendance")
    def test_work_only_open_segments_use_latest_clock_in_as_display_clock_out(self, attendance_model):
        employee = SimpleNamespace(id=101)
        attendance_model.objects.filter.return_value = []

        rows = build_daily_activity_rows(
            FakeActivityQuerySet(
                [
                    self._activity(
                        1,
                        employee,
                        "work",
                        time(9, 0),
                    ),
                    self._activity(
                        2,
                        employee,
                        "work",
                        time(13, 0),
                    ),
                ]
            )
        )

        row = rows[0]
        self.assertEqual(row.work_in.clock_in, time(9, 0))
        self.assertEqual(row.work_out.clock_out, time(13, 0))
        self.assertIsNone(row.table_clock_out)

    @patch("attendance.views.views.format_export_value")
    @patch("attendance.views.views.Attendance")
    def test_later_open_clock_in_becomes_effective_table_clock_out(
        self, attendance_model, format_export_value
    ):
        employee = SimpleNamespace(id=101)
        attendance_model.objects.filter.return_value = []
        format_export_value.side_effect = lambda value, employee: (
            value.strftime("%H:%M") if isinstance(value, time) else value
        )

        rows = build_daily_activity_rows(
            FakeActivityQuerySet(
                [
                    self._activity(1, employee, "work", time(8, 0), time(17, 33)),
                    self._activity(2, employee, "work", time(23, 53)),
                ]
            )
        )

        row = rows[0]
        self.assertEqual(row.work_in.clock_in, time(8, 0))
        self.assertEqual(row.work_out.clock_out, time(17, 33))
        self.assertEqual(row.table_clock_in.clock_in, time(8, 0))
        self.assertEqual(row.table_clock_out.clock_out, time(23, 53))
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_clock_out", employee),
            "23:53",
        )

    @patch("attendance.views.views.format_export_value")
    @patch("attendance.views.views.Attendance")
    def test_open_clock_in_on_one_day_does_not_leak_into_other_days(
        self, attendance_model, format_export_value
    ):
        # The export feeds activities oldest-first, so the day with an open
        # clock-in is processed last; its clock-in must not replace the real
        # clock-out of every earlier day.
        employee = SimpleNamespace(id=101)
        attendance_model.objects.filter.return_value = []
        format_export_value.side_effect = lambda value, employee: (
            value.strftime("%H:%M") if isinstance(value, time) else value
        )
        day_one = date(2026, 4, 9)
        day_two = date(2026, 4, 10)

        rows = build_daily_activity_rows(
            FakeActivityQuerySet(
                [
                    self._activity(1, employee, "work", time(9, 0), time(17, 0), attendance_date=day_one),
                    self._activity(2, employee, "work", time(9, 0), time(17, 0), attendance_date=day_two),
                    self._activity(3, employee, "work", time(18, 0), attendance_date=day_two),
                ]
            )
        )

        rows_by_date = {row.attendance_date: row for row in rows}
        self.assertEqual(rows_by_date[day_one].table_clock_out.clock_out, time(17, 0))
        self.assertEqual(rows_by_date[day_two].table_clock_out.clock_out, time(18, 0))
        self.assertEqual(
            _attendance_activity_daily_export_value(
                rows_by_date[day_one], "daily_clock_out", employee
            ),
            "17:00",
        )

    @patch("attendance.views.views.Attendance")
    def test_effective_table_clock_out_orders_overnight_events_by_full_datetime(
        self, attendance_model
    ):
        employee = SimpleNamespace(id=101)
        attendance_model.objects.filter.return_value = []
        attendance_date = date(2026, 4, 10)
        next_date = attendance_date + timedelta(days=1)

        rows = build_daily_activity_rows(
            FakeActivityQuerySet(
                [
                    self._activity(
                        1,
                        employee,
                        "work",
                        time(22, 0),
                        time(1, 0),
                        attendance_date=attendance_date,
                        clock_out_date=next_date,
                        in_datetime=datetime(2026, 4, 10, 22, 0),
                        out_datetime=datetime(2026, 4, 11, 1, 0),
                    ),
                    self._activity(
                        2,
                        employee,
                        "work",
                        time(2, 30),
                        attendance_date=attendance_date,
                        clock_in_date=next_date,
                        in_datetime=datetime(2026, 4, 11, 2, 30),
                    ),
                ]
            )
        )

        row = rows[0]
        self.assertEqual(row.table_clock_out.clock_out, time(2, 30))
        self.assertEqual(row.table_clock_out.clock_out_date, next_date)

    @patch("attendance.views.views.Attendance")
    def test_latest_real_clock_out_wins_for_multiple_closed_work_segments(self, attendance_model):
        employee = SimpleNamespace(id=101)
        attendance_model.objects.filter.return_value = []

        rows = build_daily_activity_rows(
            FakeActivityQuerySet(
                [
                    self._activity(1, employee, "work", time(8, 0), time(12, 0)),
                    self._activity(2, employee, "work", time(13, 0), time(17, 0)),
                ]
            )
        )

        row = rows[0]
        self.assertEqual(row.work_in.clock_in, time(8, 0))
        self.assertEqual(row.work_out.clock_out, time(17, 0))
        self.assertEqual(row.table_clock_in.clock_in, time(8, 0))
        self.assertEqual(row.table_clock_out.clock_out, time(17, 0))

    @patch("attendance.views.views.Attendance")
    @patch("attendance.views.views.format_export_value")
    def test_later_auto_punch_out_does_not_replace_employee_clock_out(
        self, format_export_value, attendance_model
    ):
        format_export_value.side_effect = lambda value, employee: (
            value.strftime("%H:%M") if isinstance(value, time) else value
        )
        employee = SimpleNamespace(id=101)
        attendance_model.objects.filter.return_value = []

        rows = build_daily_activity_rows(
            FakeActivityQuerySet(
                [
                    self._activity(1, employee, "work", time(8, 0), time(12, 0)),
                    self._activity(
                        2,
                        employee,
                        "work",
                        time(13, 0),
                        time(17, 30),
                        is_auto_punch_out=True,
                    ),
                ]
            )
        )

        row = rows[0]
        self.assertEqual(row.table_clock_in.clock_in, time(8, 0))
        self.assertEqual(row.table_clock_out.clock_out, time(12, 0))
        # The raw row value remains available for image and calculation paths.
        self.assertEqual(row.work_out.clock_out, time(17, 30))
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_clock_out", employee),
            "12:00",
        )

    def test_legacy_auto_punch_times_are_hidden_for_day_and_overnight_shifts(self):
        attendance_date = date(2026, 4, 10)
        next_date = attendance_date + timedelta(days=1)
        shift_day = SimpleNamespace(id=5, day="friday")
        cases = (
            {
                "name": "day shift",
                "clock_in": time(8, 0),
                "clock_out": time(17, 30),
                "clock_out_date": attendance_date,
                "out_datetime": datetime(2026, 4, 10, 17, 30),
                "auto_time": time(17, 30),
                "start_time": time(9, 0),
                "end_time": time(17, 0),
                "is_night_shift": False,
            },
            {
                "name": "overnight shift",
                "clock_in": time(22, 0),
                "clock_out": time(6, 30),
                "clock_out_date": next_date,
                "out_datetime": datetime(2026, 4, 11, 6, 30),
                "auto_time": time(6, 30),
                "start_time": time(22, 0),
                "end_time": time(6, 0),
                "is_night_shift": True,
            },
        )

        for index, case in enumerate(cases, start=1):
            with self.subTest(shift=case["name"]):
                employee = SimpleNamespace(
                    id=100 + index,
                    employee_work_info=SimpleNamespace(
                        shift_id=SimpleNamespace(id=1)
                    ),
                )
                schedule = SimpleNamespace(
                    shift_id_id=1,
                    day_id=shift_day.id,
                    day=shift_day,
                    is_auto_punch_out_enabled=True,
                    auto_punch_out_time=case["auto_time"],
                    start_time=case["start_time"],
                    end_time=case["end_time"],
                    is_night_shift=case["is_night_shift"],
                )
                activity = self._activity(
                    index,
                    employee,
                    "work",
                    case["clock_in"],
                    case["clock_out"],
                    shift_day=shift_day,
                    attendance_date=attendance_date,
                    clock_out_date=case["clock_out_date"],
                    out_datetime=case["out_datetime"],
                )

                with patch("attendance.views.views.Attendance") as attendance_model, patch(
                    "attendance.views.views.EmployeeShiftSchedule"
                ) as schedule_model:
                    attendance_model.objects.filter.return_value = []
                    schedule_model.objects.filter.return_value = [schedule]
                    rows = build_daily_activity_rows(FakeActivityQuerySet([activity]))

                self.assertIsNone(rows[0].table_clock_out)
                self.assertEqual(rows[0].work_out.clock_out, case["clock_out"])
                self.assertEqual(
                    _attendance_activity_daily_export_value(
                        rows[0], "daily_clock_out", employee
                    ),
                    "",
                )

    @patch("attendance.views.views.Attendance")
    @patch("attendance.views.views.format_export_value")
    def test_export_leaves_clock_out_blank_for_unmatched_later_clock_in(
        self, format_export_value, attendance_model
    ):
        format_export_value.side_effect = lambda value, employee: value
        employee = SimpleNamespace(id=101)
        attendance_model.objects.filter.return_value = []

        rows = build_daily_activity_rows(
            FakeActivityQuerySet(
                [
                    self._activity(1, employee, "work", time(8, 30)),
                    self._activity(2, employee, "work", time(17, 0)),
                ]
            )
        )

        row = rows[0]
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_clock_in", employee),
            "08:30",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(row, "daily_clock_out", employee),
            "",
        )

    def test_build_daily_rows_treats_blank_shift_schedule_as_rest_day(self):
        saturday = date(2026, 4, 11)
        shift_day = SimpleNamespace(id=6, day="saturday")
        employee = SimpleNamespace(
            id=118,
            employee_work_info=SimpleNamespace(shift_id="Morning", shift_id_id=1),
        )
        weekday_schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=1,
            day=SimpleNamespace(day="monday"),
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )
        blank_rest_schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=6,
            day=SimpleNamespace(day="saturday"),
            start_time=None,
            end_time=None,
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = []
            schedule_model.objects.filter.return_value = [
                weekday_schedule,
                blank_rest_schedule,
            ]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            42,
                            employee,
                            "work",
                            time(9, 0),
                            time(18, 0),
                            shift_day=shift_day,
                            attendance_date=saturday,
                        )
                    ]
                )
            )

        self.assertTrue(rows[0].is_rest_day)
        self.assertEqual(rows[0].shift_schedule, "Mon")
        self.assertEqual(rows[0].overtime, "01:00")
        with patch(
            "attendance.views.views.format_export_value",
            side_effect=lambda value, employee: value,
        ):
            self.assertEqual(
                _attendance_activity_daily_export_value(
                    rows[0], "daily_shift_start", None
                ),
                "08:00",
            )
            self.assertEqual(
                _attendance_activity_daily_export_value(
                    rows[0], "daily_shift_end", None
                ),
                "17:00",
            )
        self.assertEqual(
            _attendance_activity_daily_export_value(
                rows[0], "daily_worked_rest_day", None
            ),
            "08:00",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(
                rows[0], "daily_ot_worked_rest_day", None
            ),
            "01:00",
        )
        if hasattr(rows[0], "_premium_export_buckets"):
            delattr(rows[0], "_premium_export_buckets")
        rows[0].holiday_type = "regular"
        self.assertEqual(
            _attendance_activity_daily_export_value(
                rows[0], "daily_rest_day_regular_holiday", None
            ),
            "08:00",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(
                rows[0], "daily_ot_regular_holiday_rest_day", None
            ),
            "01:00",
        )
        if hasattr(rows[0], "_premium_export_buckets"):
            delattr(rows[0], "_premium_export_buckets")
        rows[0].holiday_type = "special"
        self.assertEqual(
            _attendance_activity_daily_export_value(
                rows[0], "daily_rest_day_special_holiday", None
            ),
            "08:00",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(
                rows[0], "daily_ot_special_holiday_rest_day", None
            ),
            "01:00",
        )

    def test_build_daily_rows_treats_explicit_schedule_flag_as_rest_day(self):
        saturday = date(2026, 4, 11)
        shift_day = SimpleNamespace(id=6, day="saturday")
        employee = SimpleNamespace(
            id=119,
            employee_work_info=SimpleNamespace(shift_id="Morning", shift_id_id=1),
        )
        weekday_schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=1,
            day=SimpleNamespace(day="monday"),
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
            is_rest_day=False,
        )
        explicit_rest_schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=6,
            day=SimpleNamespace(day="saturday"),
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
            is_rest_day=True,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = []
            schedule_model.objects.filter.return_value = [
                weekday_schedule,
                explicit_rest_schedule,
            ]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            43,
                            employee,
                            "work",
                            time(9, 0),
                            time(18, 0),
                            shift_day=shift_day,
                            attendance_date=saturday,
                        )
                    ]
                )
            )

        self.assertTrue(rows[0].is_rest_day)
        self.assertTrue(rows[0].has_shift_schedule)
        self.assertEqual(rows[0].shift_schedule, "Mon")
        with patch(
            "attendance.views.views.format_export_value",
            side_effect=lambda value, employee: value,
        ):
            self.assertEqual(
                _attendance_activity_daily_export_value(
                    rows[0], "daily_shift_start", None
                ),
                "08:00",
            )
            self.assertEqual(
                _attendance_activity_daily_export_value(
                    rows[0], "daily_shift_end", None
                ),
                "17:00",
            )
            self.assertEqual(
                _attendance_activity_daily_export_value(
                    rows[0], "daily_rest_day", None
                ),
                "Yes",
            )
        self.assertEqual(
            _attendance_activity_daily_export_value(
                rows[0], "daily_worked_rest_day", None
            ),
            "08:00",
        )
        self.assertEqual(
            _attendance_activity_daily_export_value(
                rows[0], "daily_ot_worked_rest_day", None
            ),
            "01:00",
        )

    def test_build_daily_rows_keeps_all_work_segment_images(self):
        row = self._multi_work_image_row()

        self.assertEqual(len(row.work_segments), 2)
        self.assertTrue(row.has_work_images)
        self.assertEqual(row.work_segments[0].clock_in_selfie.url, "/media/work-1-in.jpg")
        self.assertEqual(row.work_segments[0].clock_out_selfie.url, "/media/work-1-out.jpg")
        self.assertEqual(row.work_segments[1].clock_in_selfie.url, "/media/work-2-in.jpg")
        self.assertEqual(row.work_segments[1].clock_out_selfie.url, "/media/work-2-out.jpg")

    def test_daily_activity_row_renders_all_work_segment_images(self):
        row = self._multi_work_image_row()
        row.attendance_date = date(2026, 9, 30)
        html = render_to_string(
            "attendance/attendance_activity/daily_activity_row.html",
            {"row": row, "pd": ""},
        )

        self.assertIn("Sept. 30, 2026", html)
        for image_url in (
            "/media/work-1-in.jpg",
            "/media/work-1-out.jpg",
            "/media/work-2-in.jpg",
            "/media/work-2-out.jpg",
        ):
            self.assertIn(image_url, html)

        clock_image_cell = html.split('data-cell-index="6"', 1)[1].split(
            'data-cell-index="7"', 1
        )[0]
        self.assertNotIn("&mdash;", clock_image_cell)

    def test_activity_table_declares_stable_shift_schedule_column(self):
        template_path = (
            Path(__file__).resolve().parent
            / "templates"
            / "attendance"
            / "attendance_activity"
            / "activity_list.html"
        )
        template = template_path.read_text(encoding="utf-8")
        self.assertIn('data-cell-index="shift-schedule"', template)
        self.assertIn('data-cell-title="{% trans \'Shift Schedule\' %}"', template)
        own_attendance_template = (
            Path(__file__).resolve().parent
            / "templates"
            / "attendance"
            / "own_attendance"
            / "attendances.html"
        ).read_text(encoding="utf-8")
        self.assertIn("show_shift_schedule=True", own_attendance_template)

    def test_daily_activity_row_renders_date_specific_shift_schedule(self):
        row = self._multi_work_image_row()
        row.schedule = SimpleNamespace(
            start_time=time(20, 30),
            end_time=time(21, 0),
        )
        row.is_rest_day = False
        row.is_leave_only = False
        html = render_to_string(
            "attendance/attendance_activity/daily_activity_row.html",
            {"row": row, "pd": ""},
        )

        schedule_cell = html.split('data-cell-index="shift-schedule"', 1)[1].split(
            'data-cell-index="13"', 1
        )[0]
        self.assertIn("8:30PM - 9:00PM", schedule_cell)
        self.assertNotIn("Mon, Tue, Wed, Thu, Fri", schedule_cell)

    def test_daily_activity_row_shows_empty_schedule_for_rest_day(self):
        row = self._multi_work_image_row()
        row.schedule = SimpleNamespace(
            start_time=time(20, 30),
            end_time=time(21, 0),
        )
        row.is_rest_day = True
        row.is_leave_only = False
        html = render_to_string(
            "attendance/attendance_activity/daily_activity_row.html",
            {"row": row, "pd": ""},
        )

        schedule_cell = html.split('data-cell-index="shift-schedule"', 1)[1].split(
            'data-cell-index="13"', 1
        )[0]
        self.assertIn("&mdash;", schedule_cell)

    def test_my_attendance_table_declares_shift_schedule_column(self):
        template_path = (
            Path(__file__).resolve().parent
            / "templates"
            / "attendance"
            / "attendance"
            / "daily_attendance_headers.html"
        )
        template = template_path.read_text(encoding="utf-8")
        self.assertIn('data-cell-index="shift-schedule"', template)
        self.assertIn('data-cell-title="{% trans \'Shift Schedule\' %}"', template)

    def test_my_attendance_row_renders_date_specific_shift_schedule(self):
        row = self._multi_work_image_row()
        row.attendance_date = date(2026, 9, 30)
        row.schedule = SimpleNamespace(
            start_time=time(20, 30),
            end_time=time(21, 0),
        )
        row.is_rest_day = False
        row.is_leave_only = False
        row.attendance = SimpleNamespace(id=1)
        row.employee_avatar_url = "/static/images/ui/default_avatar.jpg"
        html = render_to_string(
            "attendance/attendance/daily_attendance_row.html",
            {
                "row": row,
                "show_checkbox": False,
                "show_status": False,
                "show_actions": False,
                "show_confirmation": False,
                "show_shift_schedule": True,
                "detail_query": "my_attendance=true",
                "instances_ids": "[]",
            },
        )

        self.assertIn("Sept. 30, 2026", html)
        schedule_cell = html.split('data-cell-index="shift-schedule"', 1)[1].split(
            'data-cell-index="13"', 1
        )[0]
        self.assertIn("8:30PM - 9:00PM", schedule_cell)

    def test_daily_activity_modal_renders_all_work_segment_images(self):
        row = self._multi_work_image_row()
        html = render_to_string(
            "attendance/attendance_activity/daily_attendance_activity.html",
            {"row": row, "pd": ""},
        )

        for image_url in (
            "/media/work-1-in.jpg",
            "/media/work-1-out.jpg",
            "/media/work-2-in.jpg",
            "/media/work-2-out.jpg",
        ):
            self.assertIn(image_url, html)

    @patch("attendance.views.views.Attendance")
    def test_build_daily_rows_handles_missing_attendance_and_open_break(self, attendance_model):
        employee = SimpleNamespace(id=102)
        attendance_model.objects.filter.return_value = []

        rows = build_daily_activity_rows(
            FakeActivityQuerySet(
                [
                    self._activity(
                        10,
                        employee,
                        "break",
                        datetime(2026, 4, 10, 10).time(),
                    )
                ]
            )
        )

        row = rows[0]
        self.assertEqual(row.activity_ids, [10])
        self.assertEqual(row.detail_activity_id, 10)
        self.assertEqual(len(row.break_segments), 1)
        self.assertIsNone(row.break_segments[0].clock_out)
        self.assertEqual(row.work_hours, "")
        self.assertIsNone(row.shift)
        self.assertEqual(row.late_come_duration, "")
        self.assertEqual(row.early_out_duration, "")

    def test_build_daily_rows_calculates_late_and_early_durations_without_reports(self):
        employee = SimpleNamespace(id=103)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=201,
            employee_id_id=103,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="02:00",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(15, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(15, 0),
            hours_pending=lambda: "06:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            20,
                            employee,
                            "work",
                            time(15, 0),
                            time(15, 0),
                        )
                    ]
                )
            )

        self.assertEqual(rows[0].late_come_duration, "07:00")
        self.assertEqual(rows[0].early_out_duration, "02:00")
        with patch(
            "attendance.views.views.format_export_value",
            side_effect=lambda value, employee: value,
        ):
            self.assertEqual(
                _attendance_activity_daily_export_value(
                    rows[0], "daily_late_come", None
                ),
                "07:00",
            )
            self.assertEqual(
                _attendance_activity_daily_export_value(
                    rows[0], "daily_early_out", None
                ),
                "02:00",
            )
        self.assertEqual(rows[0].detail_activity_id, 20)

    def test_build_daily_rows_uses_weekday_schedule_fallback_when_exact_day_missing(self):
        employee = SimpleNamespace(id=118)
        attendance_date = date(2026, 4, 11)
        attendance = SimpleNamespace(
            id=214,
            employee_id_id=118,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=6,
            minimum_hour="08:00",
            attendance_worked_hour="02:00",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(10, 30),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(15, 0),
            hours_pending=lambda: "06:00",
        )
        weekday_schedules = [
            SimpleNamespace(
                shift_id_id=1,
                day_id=day_id,
                day=SimpleNamespace(day=day_name),
                start_time=time(8, 0),
                end_time=time(17, 0),
                is_night_shift=False,
            )
            for day_id, day_name in enumerate(
                ["monday", "tuesday", "wednesday", "thursday", "friday"],
                start=1,
            )
        ]

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = weekday_schedules

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            42,
                            employee,
                            "work",
                            time(10, 30),
                            time(15, 0),
                            shift_day="saturday",
                            attendance_date=attendance_date,
                        )
                    ]
                )
            )

        self.assertEqual(rows[0].late_come_duration, "02:30")
        self.assertEqual(rows[0].early_out_duration, "02:00")
        self.assertTrue(rows[0].is_rest_day)
        self.assertFalse(rows[0].has_shift_schedule)
        self.assertEqual(rows[0].shift_schedule, "Mon, Tue, Wed, Thu, Fri")
        with patch(
            "attendance.views.views.format_export_value",
            side_effect=lambda value, employee: value,
        ):
            self.assertEqual(
                _attendance_activity_daily_export_value(
                    rows[0], "daily_shift_start", None
                ),
                "",
            )
            self.assertEqual(
                _attendance_activity_daily_export_value(
                    rows[0], "daily_shift_end", None
                ),
                "",
            )

    def test_build_daily_rows_prefers_exact_day_schedule_over_weekday_fallback(self):
        employee = SimpleNamespace(id=119)
        attendance_date = date(2026, 4, 11)
        attendance = SimpleNamespace(
            id=215,
            employee_id_id=119,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=6,
            minimum_hour="08:00",
            attendance_worked_hour="02:00",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(11, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(16, 0),
            hours_pending=lambda: "06:00",
        )
        monday_schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=1,
            day=SimpleNamespace(day="monday"),
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )
        saturday_schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=6,
            day=SimpleNamespace(day="saturday"),
            start_time=time(10, 0),
            end_time=time(19, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [
                monday_schedule,
                saturday_schedule,
            ]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            43,
                            employee,
                            "work",
                            time(11, 0),
                            time(16, 0),
                            shift_day="saturday",
                            attendance_date=attendance_date,
                        )
                    ]
                )
            )

        self.assertEqual(rows[0].late_come_duration, "01:00")
        self.assertEqual(rows[0].early_out_duration, "03:00")
        self.assertFalse(rows[0].is_rest_day)
        self.assertTrue(rows[0].has_shift_schedule)
        self.assertEqual(rows[0].shift_schedule, "Mon, Sat")
        with patch(
            "attendance.views.views.format_export_value",
            side_effect=lambda value, employee: value,
        ):
            self.assertEqual(
                _attendance_activity_daily_export_value(
                    rows[0], "daily_shift_start", None
                ),
                "10:00",
            )
            self.assertEqual(
                _attendance_activity_daily_export_value(
                    rows[0], "daily_shift_end", None
                ),
                "19:00",
            )

    def test_build_daily_rows_uses_activity_clock_in_when_attendance_is_stale(self):
        employee = SimpleNamespace(id=106)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=204,
            employee_id_id=106,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="02:00",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(17, 0),
            hours_pending=lambda: "06:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            23,
                            employee,
                            "work",
                            time(15, 0),
                            time(15, 0),
                        )
                    ]
                )
            )

        self.assertEqual(rows[0].late_come_duration, "07:00")
        self.assertEqual(rows[0].early_out_duration, "02:00")

    def test_build_daily_rows_uses_first_work_clock_in_for_late_come(self):
        employee = SimpleNamespace(id=110)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=207,
            employee_id_id=110,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="02:00",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(17, 0),
            hours_pending=lambda: "06:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(27, employee, "break", time(15, 0), time(15, 0)),
                        self._activity(28, employee, "work", time(16, 0), time(17, 0)),
                    ]
                )
            )

        self.assertEqual(rows[0].late_come_duration, "08:00")

    def test_build_daily_rows_uses_last_work_clock_out_for_early_out(self):
        employee = SimpleNamespace(id=111)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=208,
            employee_id_id=111,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="07:00",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(17, 0),
            hours_pending=lambda: "01:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(29, employee, "work", time(8, 0), time(14, 0)),
                        self._activity(30, employee, "lunch", time(14, 30), time(15, 0)),
                    ]
                )
            )

        self.assertEqual(rows[0].early_out_duration, "03:00")

    def test_build_daily_rows_uses_split_work_segments_for_late_and_early(self):
        employee = SimpleNamespace(id=113)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=209,
            employee_id_id=113,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="06:30",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(9, 30),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(17, 0),
            hours_pending=lambda: "01:30",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(9, 0),
            end_time=time(18, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(32, employee, "work", time(9, 30), time(12, 0)),
                        self._activity(33, employee, "lunch", time(12, 0), time(13, 0)),
                        self._activity(34, employee, "work", time(13, 0), time(17, 0)),
                    ]
                )
            )

        self.assertEqual(rows[0].work_in.activity.id, 32)
        self.assertEqual(rows[0].work_out.activity.id, 34)
        self.assertEqual(rows[0].late_come_duration, "00:30")
        self.assertEqual(rows[0].early_out_duration, "01:00")

    def test_build_daily_rows_keeps_early_out_blank_when_resumed_work_is_open(self):
        employee = SimpleNamespace(id=114)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=210,
            employee_id_id=114,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="02:30",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(9, 30),
            attendance_clock_out_date=None,
            attendance_clock_out=None,
            hours_pending=lambda: "05:30",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(9, 0),
            end_time=time(18, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(35, employee, "work", time(9, 30), time(12, 0)),
                        self._activity(36, employee, "break", time(12, 0), time(12, 15)),
                        self._activity(37, employee, "work", time(12, 15)),
                    ]
                )
            )

        self.assertEqual(rows[0].work_in.activity.id, 35)
        self.assertIsNone(rows[0].work_out)
        self.assertEqual(rows[0].late_come_duration, "00:30")
        self.assertEqual(rows[0].early_out_duration, "")

    def test_build_daily_rows_ignores_later_break_or_lunch_out_for_early_out(self):
        employee = SimpleNamespace(id=115)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=211,
            employee_id_id=115,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="03:00",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(9, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(12, 0),
            hours_pending=lambda: "05:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(9, 0),
            end_time=time(18, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(38, employee, "work", time(9, 0), time(12, 0)),
                        self._activity(39, employee, "lunch", time(12, 0), time(13, 0)),
                    ]
                )
            )

        self.assertEqual(rows[0].work_out.activity.id, 38)
        self.assertEqual(rows[0].early_out_duration, "06:00")

    def test_build_daily_rows_handles_aware_clock_in_datetime(self):
        employee = SimpleNamespace(id=108)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=205,
            employee_id_id=108,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="02:00",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(15, 0),
            hours_pending=lambda: "06:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )
        aware_clock_in = timezone.make_aware(datetime(2026, 4, 10, 15, 0))

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            25,
                            employee,
                            "work",
                            time(15, 0),
                            time(15, 0),
                            in_datetime=aware_clock_in,
                        )
                    ]
                )
            )

        self.assertEqual(rows[0].late_come_duration, "07:00")

    def test_build_daily_rows_handles_aware_clock_out_datetime(self):
        employee = SimpleNamespace(id=109)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=206,
            employee_id_id=109,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="07:00",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(15, 0),
            hours_pending=lambda: "01:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )
        aware_clock_out = timezone.make_aware(datetime(2026, 4, 10, 15, 0))

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            26,
                            employee,
                            "work",
                            time(8, 0),
                            time(15, 0),
                            out_datetime=aware_clock_out,
                        )
                    ]
                )
            )

        self.assertEqual(rows[0].late_come_duration, "")
        self.assertEqual(rows[0].early_out_duration, "02:00")

    def test_build_daily_rows_late_come_uses_displayed_clock_in_time(self):
        employee = SimpleNamespace(id=116)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=212,
            employee_id_id=116,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="00:00",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(14, 56),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(17, 0),
            hours_pending=lambda: "08:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            40,
                            employee,
                            "work",
                            time(14, 56),
                            time(17, 0),
                            in_datetime=datetime(2026, 4, 10, 14, 13),
                        )
                    ]
                )
            )

        self.assertEqual(rows[0].work_in.clock_in, time(14, 56))
        self.assertEqual(rows[0].late_come_duration, "06:56")

    def test_build_daily_rows_early_out_uses_displayed_clock_out_time(self):
        employee = SimpleNamespace(id=117)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=213,
            employee_id_id=117,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="00:00",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(14, 56),
            hours_pending=lambda: "08:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            41,
                            employee,
                            "work",
                            time(8, 0),
                            time(14, 56),
                            out_datetime=datetime(2026, 4, 10, 14, 13),
                        )
                    ]
                )
            )

        self.assertEqual(rows[0].work_out.clock_out, time(14, 56))
        self.assertEqual(rows[0].early_out_duration, "02:04")

    def test_build_daily_rows_calculates_late_with_employee_shift_fallback(self):
        shift_day = SimpleNamespace(id=5)
        employee = SimpleNamespace(
            id=107,
            employee_work_info=SimpleNamespace(shift_id="Morning", shift_id_id=1),
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = []
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            24,
                            employee,
                            "work",
                            time(15, 0),
                            time(15, 0),
                            shift_day=shift_day,
                        )
                    ]
                )
            )

        self.assertEqual(rows[0].shift, "Morning")
        self.assertEqual(rows[0].shift_day, shift_day)
        self.assertEqual(rows[0].late_come_duration, "07:00")
        self.assertEqual(rows[0].early_out_duration, "02:00")

    def test_build_daily_rows_uses_attendance_date_weekday_when_shift_day_missing(self):
        employee = SimpleNamespace(
            id=112,
            employee_work_info=SimpleNamespace(shift_id="Morning", shift_id_id=1),
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            day=SimpleNamespace(day="friday"),
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = []
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            31,
                            employee,
                            "work",
                            time(15, 0),
                            time(15, 0),
                            shift_day=None,
                        )
                    ]
                )
            )

        self.assertEqual(rows[0].shift, "Morning")
        self.assertEqual(rows[0].shift_day, "friday")
        self.assertEqual(rows[0].late_come_duration, "07:00")
        self.assertEqual(rows[0].early_out_duration, "02:00")

    def test_build_daily_rows_keeps_empty_late_early_durations_when_on_time(self):
        employee = SimpleNamespace(id=104)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=202,
            employee_id_id=104,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="08:00",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(9, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(17, 0),
            hours_pending=lambda: "00:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(9, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [self._activity(21, employee, "work", time(9, 0), time(17, 0))]
                )
            )

        self.assertEqual(rows[0].late_come_duration, "")
        self.assertEqual(rows[0].early_out_duration, "")

    def test_build_daily_rows_uses_next_day_for_night_shift_early_out(self):
        employee = SimpleNamespace(id=105)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=203,
            employee_id_id=105,
            attendance_date=attendance_date,
            shift_id="Night",
            shift_id_id=2,
            work_type_id="Office",
            attendance_day_id=6,
            minimum_hour="08:00",
            attendance_worked_hour="07:30",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(22, 0),
            attendance_clock_out_date=attendance_date + timedelta(days=1),
            attendance_clock_out=time(5, 30),
            hours_pending=lambda: "00:30",
        )
        schedule = SimpleNamespace(
            shift_id_id=2,
            day_id=6,
            start_time=time(22, 0),
            end_time=time(6, 0),
            is_night_shift=True,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            22,
                            employee,
                            "work",
                            time(22, 0),
                            time(5, 30),
                        )
                    ]
                )
            )

        self.assertEqual(rows[0].late_come_duration, "")
        self.assertEqual(rows[0].early_out_duration, "00:30")

    def test_build_daily_rows_uses_live_schedule_end_overtime(self):
        employee = SimpleNamespace(id=120)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=216,
            employee_id_id=120,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="13:25",
            attendance_overtime="05:38",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(21, 25),
            hours_pending=lambda: "00:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            44,
                            employee,
                            "work",
                            time(8, 0),
                            time(21, 25),
                        )
                    ]
                )
            )

        self.assertEqual(rows[0].overtime, "04:25")
        with patch(
            "attendance.views.views.format_export_value",
            side_effect=lambda value, employee: value,
        ):
            self.assertEqual(
                _attendance_activity_daily_export_value(
                    rows[0], "daily_overtime", None
                ),
                "04:25",
            )

    def test_build_daily_rows_uses_last_work_clock_out_after_shift_breaks(self):
        employee = SimpleNamespace(id=121)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=217,
            employee_id_id=121,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="09:30",
            attendance_overtime="02:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(19, 0),
            hours_pending=lambda: "00:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(45, employee, "work", time(8, 0), time(17, 0)),
                        self._activity(46, employee, "break", time(17, 0), time(17, 30)),
                        self._activity(47, employee, "work", time(17, 30), time(19, 0)),
                    ]
                )
            )

        self.assertEqual(rows[0].overtime, "02:00")

    def test_build_daily_rows_ignores_open_work_for_overtime_until_clock_out(self):
        employee = SimpleNamespace(id=122)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=218,
            employee_id_id=122,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="08:00",
            attendance_overtime="00:00",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(16, 0),
            attendance_clock_out_date=None,
            attendance_clock_out=None,
            hours_pending=lambda: "00:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [self._activity(48, employee, "work", time(16, 0))]
                )
            )

        self.assertEqual(rows[0].overtime, "00:00")

    def test_build_daily_rows_uses_last_clock_out_when_later_work_is_open(self):
        employee = SimpleNamespace(id=124)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=220,
            employee_id_id=124,
            attendance_date=attendance_date,
            shift_id="Morning",
            shift_id_id=1,
            work_type_id="Office",
            attendance_day_id=5,
            minimum_hour="08:00",
            attendance_worked_hour="13:25",
            attendance_overtime="25:02",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=attendance_date,
            attendance_clock_out=time(21, 25),
            hours_pending=lambda: "00:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=1,
            day_id=5,
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model, patch(
            "attendance.methods.utils.django_timezone.now",
            return_value=datetime(2026, 4, 11, 18, 2),
        ):
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(50, employee, "work", time(8, 0), time(21, 25)),
                        self._activity(51, employee, "work", time(21, 30)),
                    ]
                )
            )

        self.assertEqual(rows[0].overtime, "04:25")

    def test_build_daily_rows_calculates_night_shift_overtime_after_next_day_end(self):
        employee = SimpleNamespace(id=123)
        attendance_date = date(2026, 4, 10)
        attendance = SimpleNamespace(
            id=219,
            employee_id_id=123,
            attendance_date=attendance_date,
            shift_id="Night",
            shift_id_id=2,
            work_type_id="Office",
            attendance_day_id=6,
            minimum_hour="08:00",
            attendance_worked_hour="10:30",
            attendance_overtime="02:30",
            attendance_clock_in_date=attendance_date,
            attendance_clock_in=time(22, 0),
            attendance_clock_out_date=attendance_date + timedelta(days=1),
            attendance_clock_out=time(8, 30),
            hours_pending=lambda: "00:00",
        )
        schedule = SimpleNamespace(
            shift_id_id=2,
            day_id=6,
            start_time=time(22, 0),
            end_time=time(6, 0),
            is_night_shift=True,
        )

        with patch("attendance.views.views.Attendance") as attendance_model, patch(
            "attendance.views.views.EmployeeShiftSchedule"
        ) as schedule_model:
            attendance_model.objects.filter.return_value = [attendance]
            schedule_model.objects.filter.return_value = [schedule]

            rows = build_daily_activity_rows(
                FakeActivityQuerySet(
                    [
                        self._activity(
                            49,
                            employee,
                            "work",
                            time(22, 0),
                            time(8, 30),
                            clock_out_date=attendance_date + timedelta(days=1),
                            out_datetime=datetime(2026, 4, 11, 8, 30),
                        )
                    ]
                )
            )

        self.assertEqual(rows[0].overtime, "02:30")


class AttendanceLateComeEarlyOutDurationTests(SimpleTestCase):
    def _attendance(self, attendance_day):
        return Attendance(
            attendance_date=date(2026, 4, 11),
            shift_id=EmployeeShift(id=1, employee_shift="Morning"),
            attendance_day=attendance_day,
            attendance_clock_in_date=date(2026, 4, 11),
            attendance_clock_in=time(10, 30),
            attendance_clock_out_date=date(2026, 4, 11),
            attendance_clock_out=time(15, 0),
        )

    @patch("attendance.methods.utils.EmployeeShiftSchedule")
    def test_get_late_early_duration_uses_weekday_fallback_when_exact_day_missing(
        self, schedule_model
    ):
        saturday = EmployeeShiftDay(id=6, day="saturday")
        attendance = self._attendance(saturday)
        exact_qs = MagicMock()
        exact_qs.first.return_value = None
        fallback_qs = MagicMock()
        fallback_qs.first.return_value = SimpleNamespace(
            start_time=time(8, 0),
            end_time=time(17, 0),
            is_night_shift=False,
        )
        schedule_model.objects.filter.side_effect = [
            exact_qs,
            fallback_qs,
            exact_qs,
            fallback_qs,
        ]

        late_report = AttendanceLateComeEarlyOut(
            attendance_id=attendance, type="late_come"
        )
        early_report = AttendanceLateComeEarlyOut(
            attendance_id=attendance, type="early_out"
        )

        self.assertEqual(late_report.get_late_early_duration(), "02:30")
        self.assertEqual(early_report.get_late_early_duration(), "02:00")

    @patch("attendance.methods.utils.EmployeeShiftSchedule")
    def test_get_late_early_duration_prefers_exact_day_schedule(self, schedule_model):
        saturday = EmployeeShiftDay(id=6, day="saturday")
        attendance = self._attendance(saturday)
        exact_qs = MagicMock()
        exact_qs.first.return_value = SimpleNamespace(
            start_time=time(10, 0),
            end_time=time(19, 0),
            is_night_shift=False,
        )
        schedule_model.objects.filter.return_value = exact_qs

        late_report = AttendanceLateComeEarlyOut(
            attendance_id=attendance, type="late_come"
        )
        early_report = AttendanceLateComeEarlyOut(
            attendance_id=attendance, type="early_out"
        )

        self.assertEqual(late_report.get_late_early_duration(), "00:30")
        self.assertEqual(early_report.get_late_early_duration(), "04:00")


class AttendanceExportFormFieldTests(SimpleTestCase):
    def test_attendance_export_form_includes_separate_location_fields(self):
        form = AttendanceExportForm()
        choices = {value for value, _ in form.fields["selected_fields"].choices}

        self.assertIn("check_in_location", choices)
        self.assertIn("check_in_maps", choices)
        self.assertIn("check_out_location", choices)
        self.assertIn("check_out_maps", choices)
        self.assertIn("location", choices)
        self.assertIn("maps", choices)

    def test_activity_export_form_includes_separate_location_fields(self):
        form = AttendanceActivityExportForm()
        choices = {value for value, _ in form.fields["selected_fields"].choices}

        self.assertIn("daily_clock_in_location", choices)
        self.assertIn("daily_clock_out_location", choices)
        self.assertIn("daily_break_in_location", choices)
        self.assertIn("daily_break_out_location", choices)
        self.assertIn("daily_lunch_in_location", choices)
        self.assertIn("daily_lunch_out_location", choices)
        self.assertNotIn("clock_in_gps_address", choices)
        self.assertNotIn("clock_in_maps_url", choices)
        self.assertNotIn("clock_out_gps_address", choices)
        self.assertNotIn("clock_out_maps_url", choices)
        self.assertNotIn("gps_address", choices)


class ActivityImportChainTests(TestCase):
    def setUp(self):
        _thread_locals.request = None
        self.user = User.objects.create_user(
            username="import-employee",
            email="import-employee@example.com",
            password="password123",
        )
        self.employee = Employee.objects.create(
            employee_user_id=self.user,
            employee_first_name="Import",
            employee_last_name="Employee",
            email="import-employee@example.com",
            phone="09170000002",
            gender="male",
            employee_no="IMP-001",
            is_active=True,
        )

    def _import_row(self, **overrides):
        row = {
            "Employee No": "IMP-001",
            "Date In": "2026-04-01",
            "Date Out": "2026-04-01",
            "Clock In": "08:00",
            "Clock Out": "17:00",
            "Break In": "10:00",
            "Break Out": "10:15",
            "Lunch In": "12:00",
            "Lunch Out": "13:00",
        }
        row.update(overrides)
        return row

    @patch(
        "base.context_processors.enable_late_come_early_out_tracking",
        return_value={"tracking": False},
    )
    def test_import_headers_match_simplified_template(self, _tracking_mock):
        self.assertEqual(
            attendance_views.ACTIVITY_IMPORT_HEADERS,
            [
                "Employee No",
                "Date In",
                "Date Out",
                "Clock In",
                "Clock Out",
                "Break In",
                "Break Out",
                "Lunch In",
                "Lunch Out",
            ],
        )

    @patch(
        "base.context_processors.enable_late_come_early_out_tracking",
        return_value={"tracking": False},
    )
    def test_full_day_creates_work_break_lunch_chain_tagged_as_import(
        self, _tracking_mock
    ):
        data_frame = pd.DataFrame(
            [self._import_row()], columns=attendance_views.ACTIVITY_IMPORT_HEADERS
        )
        error_dicts = attendance_views.process_activity_dicts(
            data_frame.to_dict("records")
        )

        self.assertEqual(error_dicts, [])

        activities = list(
            AttendanceActivity.objects.filter(employee_id=self.employee).order_by(
                "clock_in"
            )
        )
        segments = [
            (a.activity_type, a.clock_in.strftime("%H:%M"), a.clock_out.strftime("%H:%M") if a.clock_out else None)
            for a in activities
        ]
        self.assertEqual(
            segments,
            [
                ("work", "08:00", "10:00"),
                ("break", "10:00", "10:15"),
                ("work", "10:15", "12:00"),
                ("lunch", "12:00", "13:00"),
                ("work", "13:00", "17:00"),
            ],
        )
        self.assertTrue(all(a.source == "import" for a in activities))

        attendance = Attendance.objects.get(
            employee_id=self.employee, attendance_date=date(2026, 4, 1)
        )
        self.assertEqual(attendance.attendance_worked_hour, "07:45")

    @patch(
        "base.context_processors.enable_late_come_early_out_tracking",
        return_value={"tracking": False},
    )
    def test_missing_break_out_is_reported_as_error_and_skips_row(
        self, _tracking_mock
    ):
        data_frame = pd.DataFrame(
            [self._import_row(**{"Break Out": None})],
            columns=attendance_views.ACTIVITY_IMPORT_HEADERS,
        )
        error_dicts = attendance_views.process_activity_dicts(
            data_frame.to_dict("records")
        )

        self.assertEqual(len(error_dicts), 1)
        self.assertFalse(
            AttendanceActivity.objects.filter(employee_id=self.employee).exists()
        )

    @patch(
        "base.context_processors.enable_late_come_early_out_tracking",
        return_value={"tracking": False},
    )
    def test_row_source_reports_website_import_and_mixed(self, _tracking_mock):
        data_frame = pd.DataFrame(
            [self._import_row()], columns=attendance_views.ACTIVITY_IMPORT_HEADERS
        )
        attendance_views.process_activity_dicts(data_frame.to_dict("records"))

        rows = build_daily_activity_rows(
            AttendanceActivity.objects.filter(employee_id=self.employee)
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(str(rows[0].source), "Import")

        AttendanceActivity.objects.filter(employee_id=self.employee).update(
            source="website"
        )
        rows = build_daily_activity_rows(
            AttendanceActivity.objects.filter(employee_id=self.employee)
        )
        self.assertEqual(str(rows[0].source), "Website")

        first_activity = AttendanceActivity.objects.filter(
            employee_id=self.employee
        ).order_by("clock_in").first()
        first_activity.source = "import"
        first_activity.save()
        rows = build_daily_activity_rows(
            AttendanceActivity.objects.filter(employee_id=self.employee)
        )
        self.assertEqual(str(rows[0].source), "Mixed")


class PreviousDayOvernightClockInTests(TestCase):
    """A punch only belongs to yesterday when *yesterday's* shift is overnight."""

    def setUp(self):
        self.friday, _ = EmployeeShiftDay.objects.get_or_create(day="friday")
        self.saturday, _ = EmployeeShiftDay.objects.get_or_create(day="saturday")
        self.shift = EmployeeShift.objects.create(
            employee_shift="Prev Day Shift",
            weekly_full_time="40:00",
            full_time="200:00",
        )
        self.work_info = SimpleNamespace(shift_id=self.shift, employee_id=None)

    def _schedule(self, day, start, end):
        return EmployeeShiftSchedule.objects.create(
            day=day, shift_id=self.shift, start_time=start, end_time=end
        )

    def _context(self, when):
        from attendance.views.portal import _portal_current_attendance_context

        return _portal_current_attendance_context(self.work_info, when)

    def test_today_overnight_schedule_does_not_move_morning_punch_to_yesterday(self):
        # Mirrors employee 2026894: Saturday mistyped 23:00->20:00, Friday 11:00->20:00.
        self._schedule(self.friday, time(11, 0), time(20, 0))
        self._schedule(self.saturday, time(23, 0), time(20, 0))

        context = self._context(datetime(2026, 11, 14, 10, 34))

        self.assertEqual(context["attendance_date"], date(2026, 11, 14))

    def test_yesterday_overnight_shift_keeps_early_punch_on_yesterday(self):
        self._schedule(self.friday, time(22, 0), time(7, 0))
        self._schedule(self.saturday, time(11, 0), time(20, 0))

        context = self._context(datetime(2026, 11, 14, 5, 0))

        self.assertEqual(context["attendance_date"], date(2026, 11, 13))

    def test_yesterday_overnight_shift_after_end_uses_today(self):
        self._schedule(self.friday, time(22, 0), time(7, 0))
        self._schedule(self.saturday, time(11, 0), time(20, 0))

        context = self._context(datetime(2026, 11, 14, 10, 30))

        self.assertEqual(context["attendance_date"], date(2026, 11, 14))


class ShiftScheduleNineHourRuleTests(TestCase):
    def setUp(self):
        self.monday, _ = EmployeeShiftDay.objects.get_or_create(day="monday")
        self.shift = EmployeeShift.objects.create(
            employee_shift="Nine Hour Shift",
            weekly_full_time="40:00",
            full_time="200:00",
        )

    def test_save_forces_nine_hour_minimum(self):
        schedule = EmployeeShiftSchedule.objects.create(
            day=self.monday,
            shift_id=self.shift,
            minimum_working_hour="08:00",
            start_time=time(8, 0),
            end_time=time(17, 0),
        )
        schedule.refresh_from_db()
        self.assertEqual(schedule.minimum_working_hour, "09:00")

    def test_validate_shift_span(self):
        from django.core.exceptions import ValidationError

        from base.models import validate_shift_span

        validate_shift_span(time(8, 0), time(17, 0))
        validate_shift_span(time(22, 0), time(7, 0))
        with self.assertRaises(ValidationError):
            validate_shift_span(time(23, 0), time(20, 0))  # 21h AM/PM typo
        with self.assertRaises(ValidationError):
            validate_shift_span(time(9, 0), time(17, 0))  # 8h

    def test_update_form_rejects_am_pm_typo(self):
        from base.forms import EmployeeShiftScheduleUpdateForm

        form = EmployeeShiftScheduleUpdateForm(
            data={
                "day": self.monday.id,
                "shift_id": self.shift.id,
                "start_time": "23:00",
                "end_time": "20:00",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("end_time", form.errors)

    def test_normalize_command_fixes_typos_and_minimum(self):
        from attendance.management.commands.normalize_shift_schedules import (
            corrected_times,
        )

        self.assertEqual(corrected_times(time(23, 0), time(20, 0)), (time(11, 0), time(20, 0)))
        self.assertEqual(corrected_times(time(9, 0), time(6, 0)), (time(9, 0), time(18, 0)))
        self.assertEqual(corrected_times(time(20, 30), time(17, 30)), (time(8, 30), time(17, 30)))
        self.assertIsNone(corrected_times(time(22, 0), time(7, 0)))
        self.assertIsNone(corrected_times(time(8, 0), time(17, 0)))

        schedule = EmployeeShiftSchedule.objects.create(
            day=self.monday,
            shift_id=self.shift,
            start_time=time(23, 0),
            end_time=time(20, 0),
        )
        EmployeeShiftSchedule.objects.filter(pk=schedule.pk).update(
            minimum_working_hour="21:00"
        )
        call_command("normalize_shift_schedules", "--apply", stdout=io.StringIO())
        schedule.refresh_from_db()
        self.assertEqual((schedule.start_time, schedule.end_time), (time(11, 0), time(20, 0)))
        self.assertFalse(schedule.is_night_shift)
        self.assertEqual(schedule.minimum_working_hour, "09:00")


class RepairClockOutDataCommandTests(TestCase):
    def setUp(self):
        self.monday, _ = EmployeeShiftDay.objects.get_or_create(day="monday")
        self.shift = EmployeeShift.objects.create(
            employee_shift="Repair Clock Out Shift",
            weekly_full_time="40:00",
            full_time="200:00",
        )
        EmployeeShiftSchedule.objects.create(
            day=self.monday,
            shift_id=self.shift,
            start_time=time(7, 0),
            end_time=time(16, 0),
        )
        self.employee = Employee.objects.create(
            employee_first_name="Repair",
            employee_last_name="Clockout",
            email="repair-clockout@example.com",
            phone="09170000099",
            gender="male",
            is_active=True,
        )
        self.day = date(2026, 11, 9)  # Monday
        Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=self.day,
            shift_id=self.shift,
            attendance_day=self.monday,
            attendance_clock_in_date=self.day,
            attendance_clock_in=time(7, 37),
            minimum_hour="09:00",
        )

    def _activity(self, clock_in, clock_out_date=None, clock_out=None, **extra):
        return AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=self.day,
            shift_day=self.monday,
            clock_in_date=self.day,
            clock_in=clock_in,
            clock_out_date=clock_out_date,
            clock_out=clock_out,
            **extra,
        )

    def _run(self, *args):
        call_command("repair_clock_out_data", *args, stdout=io.StringIO())

    def test_merges_zero_length_clock_out_into_broken_activity(self):
        broken = self._activity(
            time(7, 37), self.day - timedelta(days=1), time(23, 59), is_auto_punch_out=True
        )
        clock_out_punch = self._activity(
            time(18, 20, 24),
            self.day,
            time(18, 20, 23),
            clock_out_latitude=14.5,
            clock_out_longitude=121.0,
            clock_out_gps_address="Office",
        )

        self._run("--apply")

        broken.refresh_from_db()
        self.assertEqual((broken.clock_out_date, broken.clock_out), (self.day, time(18, 20, 23)))
        self.assertFalse(broken.is_auto_punch_out)
        self.assertEqual(broken.clock_out_gps_address, "Office")
        self.assertFalse(AttendanceActivity.objects.filter(pk=clock_out_punch.pk).exists())

    def test_closes_broken_activity_at_next_real_clock_in(self):
        broken = self._activity(time(8, 2), self.day - timedelta(days=1), time(23, 59))
        self._activity(
            time(15, 58),
            self.day,
            time(17, 36),
            clock_in_selfie=SimpleUploadedFile("in.jpg", b"x", content_type="image/jpeg"),
        )

        self._run("--apply")

        broken.refresh_from_db()
        self.assertEqual((broken.clock_out_date, broken.clock_out), (self.day, time(15, 58)))

    def test_closes_lone_broken_activity_at_schedule_end(self):
        broken = self._activity(time(7, 1), self.day - timedelta(days=1), time(23, 59))

        self._run("--apply")

        broken.refresh_from_db()
        self.assertEqual((broken.clock_out_date, broken.clock_out), (self.day, time(16, 0)))
        self.assertTrue(broken.is_auto_punch_out)

    def test_dry_run_changes_nothing(self):
        broken = self._activity(time(7, 1), self.day - timedelta(days=1), time(23, 59))

        self._run()

        broken.refresh_from_db()
        self.assertEqual(broken.clock_out_date, self.day - timedelta(days=1))


class PortalRepeatClockInTests(SimpleTestCase):
    """A Clock In while already clocked in for the same day is a Clock Out."""

    def setUp(self):
        self.factory = RequestFactory()

    def _request(self):
        request = self.factory.post(
            "/attendance/portal/clock-in/",
            {"employee_id": "1", "latitude": "14.6", "longitude": "121.0"},
        )
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": "1",
            "verified_at": datetime.now().timestamp(),
        }
        return request

    def _run(self, open_activity_date, multi_punch=False):
        context = {
            "error": "",
            "date_today": date(2026, 11, 2),
            "attendance_date": date(2026, 11, 2),
            "day": SimpleNamespace(),
            "now_str": "16:04",
            "minimum_hour": "09:00",
            "start_time_sec": 7 * 3600,
            "end_time_sec": 16 * 3600,
            "shift": SimpleNamespace(),
        }
        open_activity = MagicMock()
        open_activity.attendance_date = open_activity_date
        open_activity.activity_type = "work"
        with (
            patch("attendance.views.portal._ip_is_allowed", return_value=True),
            patch("attendance.views.portal.Employee") as employee_model,
            patch("attendance.views.portal._maybe_auto_checkout_employee"),
            patch("attendance.views.portal._geofence_check", return_value=None),
            patch(
                "attendance.views.portal.get_real_now",
                return_value=datetime(2026, 11, 2, 16, 4),
            ),
            patch(
                "attendance.views.portal._portal_current_attendance_context",
                return_value=context,
            ),
            patch(
                "attendance.views.portal._portal_multi_punch_enabled",
                return_value=multi_punch,
            ),
            patch(
                "attendance.views.portal._portal_multi_punch_state",
                return_value={},
            ),
            patch(
                "attendance.views.portal._portal_multi_punch_action_error",
                return_value="",
            ),
            patch("attendance.views.portal.AttendanceActivity") as activity_model,
            patch("attendance.views.portal._update_attendance_worked_hours"),
            patch("attendance.views.portal._reverse_geocode", return_value="Addr"),
            patch(
                "attendance.views.portal.clock_in_attendance_and_activity"
            ) as clock_in_helper,
            patch(
                "attendance.views.portal.public_clock_out",
                return_value=HttpResponse("clock-out"),
            ) as clock_out_view,
        ):
            employee = MagicMock()
            employee.id = 1
            employee.employee_work_info.shift_id = SimpleNamespace()
            employee_model.objects.get.return_value = employee
            activity_model.objects.filter.return_value.order_by.return_value.last.return_value = open_activity
            response = public_clock_in(self._request())
        return response, clock_out_view, clock_in_helper

    def test_repeat_clock_in_same_day_is_recorded_as_clock_out(self):
        response, clock_out_view, clock_in_helper = self._run(date(2026, 11, 2))

        clock_out_view.assert_called_once()
        clock_in_helper.assert_not_called()
        self.assertEqual(response.content, b"clock-out")

    def test_open_activity_from_previous_day_still_clocks_in(self):
        _response, clock_out_view, clock_in_helper = self._run(date(2026, 11, 1))

        clock_out_view.assert_not_called()
        clock_in_helper.assert_called_once()

    def test_multi_punch_employee_is_not_converted(self):
        _response, clock_out_view, clock_in_helper = self._run(
            date(2026, 11, 2), multi_punch=True
        )

        clock_out_view.assert_not_called()
        clock_in_helper.assert_called_once()


class ConvertRepeatClockInsCommandTests(TestCase):
    def setUp(self):
        self.monday, _ = EmployeeShiftDay.objects.get_or_create(day="monday")
        self.employee = Employee.objects.create(
            employee_first_name="Repeat",
            employee_last_name="ClockIn",
            email="repeat-clockin@example.com",
            phone="09170000098",
            gender="male",
            is_active=True,
        )
        self.day = date(2026, 11, 2)

    def _activity(self, clock_in, clock_out, **extra):
        return AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=self.day,
            shift_day=self.monday,
            clock_in_date=self.day,
            clock_in=clock_in,
            clock_out_date=self.day,
            clock_out=clock_out,
            activity_type="work",
            **extra,
        )

    def _run(self, *args):
        call_command("convert_repeat_clock_ins", *args, stdout=io.StringIO())

    def test_repeat_clock_in_becomes_clock_out_of_earlier_punch(self):
        first = self._activity(time(6, 39), time(16, 4, 3))
        repeat = self._activity(
            time(16, 4, 3),
            time(23, 59),
            clock_in_selfie=SimpleUploadedFile("end.jpg", b"x", content_type="image/jpeg"),
            clock_in_gps_address="Baguio",
        )

        self._run("--apply")

        first.refresh_from_db()
        self.assertEqual(first.clock_out, time(16, 4, 3))
        self.assertTrue(first.clock_out_selfie.name)
        self.assertEqual(first.clock_out_gps_address, "Baguio")
        self.assertFalse(AttendanceActivity.objects.filter(pk=repeat.pk).exists())

    def test_repeat_with_real_clock_out_is_left_alone(self):
        self._activity(time(6, 39), time(12, 0))
        repeat = self._activity(
            time(12, 0),
            time(23, 59),
            clock_out_selfie=SimpleUploadedFile("out.jpg", b"x", content_type="image/jpeg"),
        )

        self._run("--apply")

        self.assertTrue(AttendanceActivity.objects.filter(pk=repeat.pk).exists())

    def test_dry_run_changes_nothing(self):
        self._activity(time(6, 39), time(16, 4, 3))
        repeat = self._activity(time(16, 4, 3), time(23, 59))

        self._run()

        self.assertTrue(AttendanceActivity.objects.filter(pk=repeat.pk).exists())


@override_settings(TIME_ZONE="Asia/Manila")
class ActivityBasedAttendanceDisplayTests(TestCase):
    """My Attendance, its detail popup and the portal history show activity data."""

    def setUp(self):
        self.monday, _ = EmployeeShiftDay.objects.get_or_create(day="monday")
        self.user = User.objects.create_user(username="display-user", password="x")
        self.employee = Employee.objects.create(
            employee_user_id=self.user,
            employee_first_name="Display",
            employee_last_name="User",
            email="display-user@example.com",
            phone="09170000097",
            gender="male",
            is_active=True,
        )
        self.day = date(2026, 11, 2)
        # Stored Attendance values are stale (auto punch-out at 23:59).
        self.attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=self.day,
            attendance_day=self.monday,
            attendance_clock_in_date=self.day,
            attendance_clock_in=time(6, 39),
            attendance_clock_out_date=self.day,
            attendance_clock_out=time(23, 59),
            minimum_hour="09:00",
        )
        AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=self.day,
            shift_day=self.monday,
            clock_in_date=self.day,
            clock_in=time(6, 39),
            clock_out_date=self.day,
            clock_out=time(16, 4),
            activity_type="work",
        )

    def test_portal_history_uses_activity_clock_out(self):
        request = RequestFactory().post(
            "/attendance/portal/attendance-history/",
            {"employee_id": str(self.employee.id), "start_date": "2026-11-01", "end_date": "2026-11-03"},
        )
        attach_session(request)
        request.session["portal_pin_verification"] = {
            "employee_id": str(self.employee.id),
            "verified_at": datetime.now().timestamp(),
        }
        with patch("attendance.views.portal._ip_is_allowed", return_value=True):
            payload = json.loads(attendance_history(request).content)

        self.assertEqual(payload["rows"][0]["clock_in_time"], "06:39 AM")
        self.assertEqual(payload["rows"][0]["clock_out_time"], "04:04 PM")

    def test_daily_attendance_row_matches_activity_view_row(self):
        my_row = build_daily_attendance_rows([self.attendance])[0]
        activity_row = build_daily_activity_rows(
            AttendanceActivity.objects.filter(employee_id=self.employee)
        )[0]

        self.assertEqual(my_row.table_clock_in.clock_in, activity_row.table_clock_in.clock_in)
        self.assertEqual(my_row.table_clock_out.clock_out, activity_row.table_clock_out.clock_out)
        self.assertEqual(my_row.table_clock_out.clock_out, time(16, 4))

    def test_manual_request_without_activities_still_shows_its_times(self):
        manual = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=date(2026, 11, 3),
            attendance_clock_in_date=date(2026, 11, 3),
            attendance_clock_in=time(8, 0),
            attendance_clock_out_date=date(2026, 11, 3),
            attendance_clock_out=time(17, 0),
            minimum_hour="09:00",
        )
        row = build_daily_attendance_rows([manual])[0]

        self.assertEqual(row.table_clock_in.clock_in, time(8, 0))
        self.assertEqual(row.table_clock_out.clock_out, time(17, 0))

    def test_detail_popup_uses_activity_clock_out(self):
        from attendance.views.views import user_request_one_view

        request = RequestFactory().get(
            f"/attendance/user-request-one-view/{self.attendance.id}",
            {"instances_ids": json.dumps([self.attendance.id])},
        )
        request.user = self.user
        attach_session(request)
        with patch("attendance.views.views.render") as render_mock:
            render_mock.return_value = HttpResponse()
            user_request_one_view(request, self.attendance.id)

        context = render_mock.call_args.args[2]
        self.assertEqual(context["check_out"], time(16, 4))
        self.assertEqual(context["check_in"], time(6, 39))


class ForgottenClockOutTests(TestCase):
    """A punch left open on an earlier day shows blank, never days later."""

    def setUp(self):
        self.thursday, _ = EmployeeShiftDay.objects.get_or_create(day="thursday")
        self.monday, _ = EmployeeShiftDay.objects.get_or_create(day="monday")
        self.employee = Employee.objects.create(
            employee_first_name="Forgot",
            employee_last_name="ClockOut",
            email="forgot-clockout@example.com",
            phone="09170000096",
            gender="male",
            is_active=True,
        )
        self.day = date(2026, 11, 19)
        self.attendance = Attendance.objects.create(
            employee_id=self.employee,
            attendance_date=self.day,
            attendance_day=self.thursday,
            attendance_clock_in_date=self.day,
            attendance_clock_in=time(8, 24),
            minimum_hour="09:00",
        )

    def _activity(self, attendance_date, clock_in, clock_out_date=None, clock_out=None, **extra):
        return AttendanceActivity.objects.create(
            employee_id=self.employee,
            attendance_date=attendance_date,
            shift_day=self.thursday,
            clock_in_date=attendance_date,
            clock_in=clock_in,
            clock_out_date=clock_out_date,
            clock_out=clock_out,
            activity_type="work",
            **extra,
        )

    def test_command_blanks_punch_closed_by_next_clock_in(self):
        later = date(2026, 11, 23)
        forgotten = self._activity(self.day, time(8, 24), later, time(8, 13))
        self._activity(later, time(8, 13), later, time(17, 2))

        call_command("close_forgotten_clock_outs", "--apply", stdout=io.StringIO())

        forgotten.refresh_from_db()
        self.assertEqual((forgotten.clock_out_date, forgotten.clock_out), (self.day, time(8, 24)))
        self.assertTrue(forgotten.is_auto_punch_out)
        row = build_daily_activity_rows(
            AttendanceActivity.objects.filter(pk=forgotten.pk)
        )[0]
        self.assertIsNone(row.table_clock_out)
        self.assertEqual(row.work_hours, "")
        self.assertTrue(row.clock_out_forgotten)

    def test_command_leaves_real_overnight_clock_out_alone(self):
        later = date(2026, 11, 20)
        night = self._activity(
            self.day,
            time(23, 54),
            later,
            time(9, 0),
            clock_out_selfie=SimpleUploadedFile("out.jpg", b"x", content_type="image/jpeg"),
        )

        call_command("close_forgotten_clock_outs", "--apply", stdout=io.StringIO())

        night.refresh_from_db()
        self.assertEqual((night.clock_out_date, night.clock_out), (later, time(9, 0)))

    def test_dry_run_changes_nothing(self):
        later = date(2026, 11, 23)
        forgotten = self._activity(self.day, time(8, 24), later, time(8, 13))
        self._activity(later, time(8, 13), later, time(17, 2))

        call_command("close_forgotten_clock_outs", stdout=io.StringIO())

        forgotten.refresh_from_db()
        self.assertEqual(forgotten.clock_out_date, later)

    def test_portal_clock_out_closes_stale_punch_as_forgotten(self):
        from attendance.views.portal import _close_forgotten_activity

        stale = self._activity(self.day, time(8, 24))

        _close_forgotten_activity(self.employee, stale)

        stale.refresh_from_db()
        self.assertEqual((stale.clock_out_date, stale.clock_out), (self.day, time(8, 24)))
        self.assertTrue(stale.is_auto_punch_out)
        self.assertFalse(
            AttendanceActivity.objects.filter(
                employee_id=self.employee, clock_out__isnull=True
            ).exists()
        )


class ShiftRequestListApprovalTests(TestCase):
    """Pagination and bulk / approve-all actions on the shift request list."""

    def setUp(self):
        _thread_locals.request = None
        self.admin_user = User.objects.create_user(
            username="shift-list-admin",
            email="shift-list-admin@example.com",
            password="test",
        )
        self.admin_user.is_superuser = True
        self.admin_user.is_staff = True
        self.admin_user.save()
        self.admin = Employee.objects.create(
            employee_no="SR-ADMIN",
            employee_user_id=self.admin_user,
            employee_first_name="List",
            employee_last_name="Admin",
            email="shift-list-admin@example.com",
            phone="0000000101",
        )
        self.employee = Employee.objects.create(
            employee_no="SR-EMP-1",
            employee_first_name="Alpha",
            employee_last_name="Worker",
            email="alpha-worker@example.com",
            phone="0000000102",
        )
        self.other_employee = Employee.objects.create(
            employee_no="SR-EMP-2",
            employee_first_name="Beta",
            employee_last_name="Worker",
            email="beta-worker@example.com",
            phone="0000000103",
        )
        self.shift = EmployeeShift.objects.create(employee_shift="List Shift")
        self.monday = EmployeeShiftDay.objects.get_or_create(day="monday")[0]
        self.client.force_login(self.admin_user)

    def tearDown(self):
        # The middleware leaves the last request in thread locals; clear it so
        # later tests don't stamp created_by with this (rolled back) user.
        _thread_locals.request = None

    def _request(self, employee=None, offset=0, **overrides):
        start = date(2030, 1, 1) + timedelta(days=offset * 3)
        values = {
            "employee_id": employee or self.employee,
            "shift_id": self.shift,
            "previous_shift_id": self.shift,
            "requested_date": start,
            "requested_till": start + timedelta(days=1),
            "is_permanent_shift": False,
            "description": f"Request {offset}",
        }
        values.update(overrides)
        return ShiftRequest.objects.create(**values)

    def _portal_request(self):
        EmployeeWorkInformation.objects.update_or_create(
            employee_id=self.employee,
            defaults={"shift_id": self.shift, "reporting_manager_id": self.admin},
        )
        return ShiftRequest.objects.create(
            employee_id=self.employee,
            shift_id=self.shift,
            previous_shift_id=self.shift,
            requested_date=date(2030, 6, 3),
            is_permanent_shift=True,
            description="Portal request",
            request_source="portal",
            requested_day=self.monday,
            requested_start_time=time(7, 30),
            requested_end_time=time(16, 30),
            requested_minimum_working_hour="09:00",
            reporting_manager_id=self.admin,
        )

    @patch("base.methods.get_pagination", return_value=2)
    def test_search_page_two_keeps_real_page_count(self, _pagination):
        for offset in range(5):
            self._request(offset=offset)

        response = self.client.get(reverse("shift-request-search"), {"page": 2})

        self.assertEqual(response.status_code, 200)
        data = response.context["data"]
        self.assertEqual(data.number, 2)
        self.assertEqual(data.paginator.num_pages, 3)
        self.assertTrue(data.has_next())
        self.assertEqual(len(json.loads(response.context["requests_ids"])), 2)
        self.assertNotIn("page=", response.context["pd"])

    @patch("base.views._send_shift_request_decision_email")
    def test_bulk_approve_without_email(self, send_email_mock):
        first = self._request(offset=0)
        second = self._request(offset=1)

        response = self.client.post(
            reverse("shift-request-bulk-approve"),
            {"ids": json.dumps([first.pk, second.pk]), "send_email": "false"},
        )

        self.assertEqual(response.json()["approved"], 2)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertTrue(first.approved and second.approved)
        send_email_mock.assert_not_called()

    @patch("attendance.views.portal.synchronize_portal_attendance_shift")
    @patch("attendance.views.portal._send_portal_shift_change_decision_email")
    @patch("base.views._send_shift_request_decision_email")
    def test_bulk_approve_with_email_covers_portal_and_regular(
        self, regular_email_mock, portal_email_mock, _sync_mock
    ):
        regular = self._request(offset=0)
        portal = self._portal_request()

        response = self.client.post(
            reverse("shift-request-bulk-approve"),
            {"ids": json.dumps([regular.pk, portal.pk]), "send_email": "true"},
        )

        self.assertEqual(response.json()["approved"], 2)
        regular_email_mock.assert_called_once()
        portal_email_mock.assert_called_once()
        portal.refresh_from_db()
        self.assertTrue(portal.approved)

    @patch("attendance.views.portal.synchronize_portal_attendance_shift")
    @patch("attendance.views.portal._send_portal_shift_change_decision_email")
    def test_bulk_approve_skips_portal_request_with_am_pm_typo(
        self, portal_email_mock, sync_mock
    ):
        # 21:00-18:00 is a 21h "overnight" span (9 PM typed for 9 AM); applying
        # it filed next-morning punches under the previous day.
        portal = self._portal_request()
        portal.requested_start_time = time(21, 0)
        portal.requested_end_time = time(18, 0)
        portal.save()

        response = self.client.post(
            reverse("shift-request-bulk-approve"),
            {"ids": json.dumps([portal.pk]), "send_email": "true"},
        )

        self.assertEqual(response.json()["approved"], 0)
        self.assertEqual(response.json()["skipped"], 1)
        portal.refresh_from_db()
        self.assertFalse(portal.approved)
        self.assertFalse(
            EmployeeShiftSchedule._base_manager.filter(
                shift_id__owner_employee=self.employee,
                day=self.monday,
                start_time=time(21, 0),
            ).exists()
        )
        portal_email_mock.assert_not_called()
        sync_mock.assert_not_called()

    def test_update_employee_shift_schedule_rejects_am_pm_typo_span(self):
        from django.core.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            update_employee_shift_schedule(
                self.employee, self.monday, time(21, 0), time(18, 0)
            )

    @patch("base.views._send_shift_request_decision_email")
    def test_approve_all_respects_filters_and_skips_decided(self, send_email_mock):
        pending_a = self._request(offset=0)
        pending_b = self._request(offset=1)
        already = self._request(offset=2, approved=True)
        other = self._request(employee=self.other_employee, offset=3)
        url = reverse("shift-request-approve-all") + f"?employee_id={self.employee.pk}"

        count_response = self.client.post(url, {"count": "1"})
        self.assertEqual(count_response.json()["count"], 2)
        pending_a.refresh_from_db()
        self.assertFalse(pending_a.approved)

        response = self.client.post(url, {"send_email": "true"})

        self.assertEqual(response.json()["approved"], 2)
        for shift_request in (pending_a, pending_b, already, other):
            shift_request.refresh_from_db()
        self.assertTrue(pending_a.approved and pending_b.approved)
        self.assertFalse(other.approved)
        self.assertEqual(send_email_mock.call_count, 2)

    @patch("base.views.EmailMessage")
    @patch("base.views.ConfiguredEmailBackend")
    def test_regular_decision_email_goes_to_employee(self, backend_cls, message_cls):
        from base.views import _send_shift_request_decision_email

        backend_cls.return_value.dynamic_from_email_with_display_name = "HR <hr@x.com>"
        message_cls.return_value.send.return_value = 1
        shift_request = self._request(offset=0, approved=True)

        sent = _send_shift_request_decision_email(
            RequestFactory().post("/"), shift_request
        )

        self.assertTrue(sent)
        kwargs = message_cls.call_args.kwargs
        self.assertIn("Approved", kwargs["subject"])
        self.assertIn("List Shift", kwargs["body"])


class EmployeeAttendanceActivityTabTests(TestCase):
    """The Attendance Activities tab on the employee view and own profile."""

    def setUp(self):
        _thread_locals.request = None
        self.manager_user = User.objects.create_user(
            username="activity-tab-manager", password="test"
        )
        self.manager = Employee.objects.create(
            employee_no="AT-MGR",
            employee_user_id=self.manager_user,
            employee_first_name="Tab",
            employee_last_name="Manager",
            email="activity-tab-manager@example.com",
            phone="0000000201",
        )
        self.employee_user = User.objects.create_user(
            username="activity-tab-employee", password="test"
        )
        self.employee = Employee.objects.create(
            employee_no="AT-EMP",
            employee_user_id=self.employee_user,
            employee_first_name="Tab",
            employee_last_name="Employee",
            email="activity-tab-employee@example.com",
            phone="0000000202",
        )
        EmployeeWorkInformation.objects.update_or_create(
            employee_id=self.employee,
            defaults={"reporting_manager_id": self.manager},
        )
        self.other_user = User.objects.create_user(
            username="activity-tab-other", password="test"
        )
        self.other = Employee.objects.create(
            employee_no="AT-OTHER",
            employee_user_id=self.other_user,
            employee_first_name="Other",
            employee_last_name="Person",
            email="activity-tab-other@example.com",
            phone="0000000203",
        )
        self.shift_day = EmployeeShiftDay.objects.get_or_create(day="monday")[0]
        self._activity(self.employee, date(2026, 11, 2))
        self._activity(self.employee, date(2026, 11, 9))
        self._activity(self.other, date(2026, 11, 2))
        self.url = reverse("employee-attendance-activity-tab", args=[self.employee.pk])
        self.hx = {"HTTP_HX_REQUEST": "true"}

    def tearDown(self):
        _thread_locals.request = None

    def _activity(self, employee, day):
        return AttendanceActivity.objects.create(
            employee_id=employee,
            attendance_date=day,
            shift_day=self.shift_day,
            clock_in_date=day,
            clock_in=time(8, 0),
            clock_out_date=day,
            clock_out=time(17, 0),
            activity_type="work",
        )

    def _row_dates(self, response):
        return [row.attendance_date for row in response.context["data"]]

    def test_employee_sees_own_activities_only(self):
        self.client.force_login(self.employee_user)
        response = self.client.get(self.url, **self.hx)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self._row_dates(response), [date(2026, 11, 9), date(2026, 11, 2)]
        )
        self.assertTrue(
            all(row.employee.pk == self.employee.pk for row in response.context["data"])
        )

    def test_reporting_manager_can_view(self):
        self.client.force_login(self.manager_user)
        response = self.client.get(self.url, **self.hx)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self._row_dates(response)), 2)

    def test_unrelated_user_is_refused(self):
        self.client.force_login(self.other_user)
        response = self.client.get(self.url, **self.hx)
        self.assertNotEqual(response.status_code, 200)

    def test_date_range_filter_narrows_rows(self):
        self.client.force_login(self.employee_user)
        response = self.client.get(
            self.url,
            {"attendance_date_from": "2026-11-05", "attendance_date_till": "2026-11-30"},
            **self.hx,
        )
        self.assertEqual(self._row_dates(response), [date(2026, 11, 9)])

    def test_tab_pages_by_fifteen_rows(self):
        for offset in range(20):
            self._activity(self.employee, date(2026, 10, 1) + timedelta(days=offset))
        self.client.force_login(self.employee_user)

        first = self.client.get(self.url, **self.hx)
        second = self.client.get(self.url, {"page": 2}, **self.hx)

        # 20 new days + the 2 from setUp = 22 rows -> 15 + 7.
        self.assertEqual(len(first.context["data"].object_list), 15)
        self.assertEqual(first.context["data"].paginator.num_pages, 2)
        self.assertEqual(len(second.context["data"].object_list), 7)

    def test_toolbar_is_one_row_with_export(self):
        self.client.force_login(self.employee_user)
        html = self.client.get(self.url, **self.hx).content.decode()

        toolbar_start = html.index('class="employee-activity-toolbar d-flex')
        toolbar_end = html.index("</form>", toolbar_start)
        toolbar = html[toolbar_start:toolbar_end]
        self.assertIn('name="attendance_date_from"', toolbar)
        self.assertIn('name="attendance_date_till"', toolbar)
        self.assertIn("Export", toolbar)
        self.assertIn(
            reverse("employee-attendance-activity-export-start", args=[self.employee.pk]),
            html,
        )

    @patch("attendance.views.views._start_attendance_export_job")
    def test_export_pins_employee_and_dates(self, start_job):
        from attendance.views.views import (
            _write_attendance_activity_export_workbook,
        )

        start_job.return_value = HttpResponse("{}")
        url = reverse("employee-attendance-activity-export-start", args=[self.employee.pk])
        self.client.force_login(self.manager_user)

        response = self.client.post(
            url,
            {
                "employee_id": self.other.pk,  # tampering must be ignored
                "attendance_date_from": "2026-11-01",
                "attendance_date_till": "2026-11-30",
            },
        )

        self.assertEqual(response.status_code, 200)
        args, kwargs = start_job.call_args
        self.assertIs(args[2], _write_attendance_activity_export_workbook)
        self.assertEqual(
            kwargs["data"],
            {
                "employee_id": str(self.employee.pk),
                "attendance_date_from": "2026-11-01",
                "attendance_date_till": "2026-11-30",
            },
        )

    @patch("attendance.views.views._start_attendance_export_job")
    def test_export_refused_for_unrelated_user(self, start_job):
        self.client.force_login(self.other_user)
        response = self.client.post(
            reverse("employee-attendance-activity-export-start", args=[self.employee.pk])
        )
        self.assertNotEqual(response.status_code, 200)
        start_job.assert_not_called()

    def test_export_writes_only_that_employees_rows(self):
        from io import BytesIO

        from attendance.views.views import (
            _export_request_from_data,
            _write_attendance_activity_export_workbook,
        )

        export_request = _export_request_from_data(
            self.employee_user, {"employee_id": str(self.employee.pk)}
        )
        output = BytesIO()
        _write_attendance_activity_export_workbook(export_request, output)
        output.seek(0)
        sheet_text = "\n".join(
            str(cell.value)
            for row in load_workbook(output).worksheets[0].iter_rows()
            for cell in row
            if cell.value is not None
        )
        self.assertIn("AT-EMP", sheet_text)
        self.assertNotIn("AT-OTHER", sheet_text)

    def test_attendance_activities_is_first_active_tab(self):
        employee_tab = render_to_string(
            "tabs/attendance-tab.html", {"employee_id": self.employee.pk}
        )
        profile_tab = render_to_string(
            "tabs/profile-attendance-tab.html", {"employee_id": self.employee.pk}
        )
        for html, target in (
            (employee_tab, "#attendance_tab_activity"),
            (profile_tab, "#profile_attendance_tab_activity"),
        ):
            first_li = html.index('<li class="oh-tabs__tab')
            self.assertEqual(
                first_li,
                html.index(
                    f'<li class="oh-tabs__tab oh-tabs__tab--active" data-target="{target}"'
                ),
            )
            self.assertEqual(html.count("oh-tabs__tab oh-tabs__tab--active"), 1)
            self.assertIn(f'id="{target[1:]}"', html)
            self.assertIn(self.url, html)
        self.assertLess(
            employee_tab.index("Attendance Activities"),
            employee_tab.index("Requested Attendances"),
        )
