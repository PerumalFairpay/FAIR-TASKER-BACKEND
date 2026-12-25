from fastapi import APIRouter, Body, Depends, File, Path, Query, UploadFile
from fastapi.responses import StreamingResponse
from typing import Optional
import pandas as pd
import io
from datetime import datetime
from app.models import (
    AttendanceCreate,
    AttendanceUpdate,
    AttendanceAdminEdit,
    BiometricSyncRequest,
    BreakRequest,
    OvertimeRequestCreate,
    OvertimeReviewUpdate,
    OvertimeSessionPayload,
)
from app.auth import verify_token, get_current_user
from app.helper.department_scope import filter_records_by_managed_departments
from app.services.api.attendance import AttendanceService
from app.services.api.employee import EmployeeService
from app.services.notification_helper import NotificationHelper
from app.helper.response_helper import success_response, error_response

router = APIRouter(prefix="/attendance", tags=["attendance"])


@router.post("/clock-in", dependencies=[Depends(verify_token)])
async def clock_in(
    attendance: AttendanceCreate, current_user: dict = Depends(get_current_user)
):
    employee_id = current_user.get("employee_id") or current_user.get("id")

    data, metrics, error = await AttendanceService.clock_in(attendance, employee_id)
    if error:
        status_code = 400 if "already" in error.lower() else 500
        return error_response(message=error, status_code=status_code)

    return success_response(
        message="Clocked in successfully",
        data=data,
        status_code=201
    )


@router.put("/clock-out", dependencies=[Depends(verify_token)])
async def clock_out(
    attendance: AttendanceUpdate, current_user: dict = Depends(get_current_user)
):
    employee_id = current_user.get("employee_id") or current_user.get("id")
    if not attendance.clock_out:
        return error_response(message="Clock out time required", status_code=400)

    clock_out_date = attendance.clock_out.split("T")[0]
    data, metrics, error = await AttendanceService.clock_out(attendance, employee_id, clock_out_date)
    if error:
        status_code = 404 if "no clock-in" in error.lower() else 500
        return error_response(message=error, status_code=status_code)

    return success_response(
        message="Clocked out successfully",
        data=data
    )


@router.post("/break", dependencies=[Depends(verify_token)])
async def toggle_break(
    payload: Optional[BreakRequest] = None,
    current_user: dict = Depends(get_current_user),
):
    employee_id = current_user.get("employee_id") or current_user.get("id")
    data, action_taken, error = await AttendanceService.toggle_break(payload or BreakRequest(), employee_id)
    if error:
        lower_err = error.lower()
        status_code = 404 if "no active" in lower_err else (
            400 if "already" in lower_err or "cannot" in lower_err or "earlier" in lower_err else 500
        )
        return error_response(message=error, status_code=status_code)

    return success_response(
        message=f"Break {action_taken} successfully",
        data=data,
        status_code=200
    )


@router.get("/my-history", dependencies=[Depends(verify_token)])
async def get_my_history(
    month: Optional[str] = None,
    start_date: Optional[str] = Query(
        None,
        description="Start date in `YYYY-MM-DD` format.",
    ),
    end_date: Optional[str] = Query(
        None,
        description="End date in `YYYY-MM-DD` format.",
    ),
    current_user: dict = Depends(get_current_user),
):
    employee_id = current_user.get("employee_id") or current_user.get("id")
    result, error = await AttendanceService.get_employee_attendance(
        employee_id,
        month=month,
        start_date=start_date,
        end_date=end_date,
    )
    if error:
        status_code = 400 if any(k in error.lower() for k in ("invalid", "cannot be after")) else 500
        return error_response(message=error if status_code == 400 else f"Server Error: {error}", status_code=status_code)

    return success_response(
        message="History fetched successfully",
        data=(result or {}).get("data", [])
    )


@router.get(
    "/my-metrics",
    dependencies=[Depends(verify_token)],
    summary="Get current user's attendance metrics",
    description=(
        "Returns today, selected month, and optional year-to-date attendance metrics "
        "(status counts, rates, work/break hours, overtime breakdown, and device breakdown) "
        "scoped to the authenticated user."
    ),
)
async def get_my_attendance_metrics(
    month: Optional[str] = Query(
        None,
        description="Target month in `YYYY-MM` format (defaults to current month in company timezone).",
        example="2026-11",
    ),
    start_date: Optional[str] = Query(
        None,
        description="Start date in `YYYY-MM-DD` format (overrides `month` when provided).",
    ),
    end_date: Optional[str] = Query(
        None,
        description="End date in `YYYY-MM-DD` format (overrides `month` when provided).",
    ),
    include_year: bool = Query(
        True,
        description="Whether to include year-to-date summary metrics.",
    ),
    current_user: dict = Depends(get_current_user),
):
    employee_id = current_user.get("employee_id") or current_user.get("id")
    data, error = await AttendanceService.get_metrics(
        month=month,
        start_date=start_date,
        end_date=end_date,
        employee_id=employee_id,
        include_year=include_year,
        scope="self",
    )
    if error:
        status_code = 400 if any(k in error.lower() for k in ("invalid", "cannot be after")) else 500
        return error_response(message=error if status_code == 400 else f"Server Error: {error}", status_code=status_code)

    return success_response(
        message="Attendance metrics fetched successfully",
        data=data,
    )


@router.get(
    "/metrics",
    dependencies=[Depends(verify_token)],
    summary="Get organization-wide or filtered attendance metrics (Admin/HR)",
    description=(
        "Returns today, selected month, and optional year-to-date attendance metrics "
        "with support for `month`, `department`, `employee_id`, and `status` filters."
    ),
)
async def get_attendance_metrics(
    month: Optional[str] = Query(
        None,
        description="Target month in `YYYY-MM` format (defaults to current month in company timezone).",
        example="2026-11",
    ),
    start_date: Optional[str] = Query(
        None,
        description="Start date in `YYYY-MM-DD` format (overrides `month` when provided).",
    ),
    end_date: Optional[str] = Query(
        None,
        description="End date in `YYYY-MM-DD` format (overrides `month` when provided).",
    ),
    employee_id: Optional[str] = Query(
        None,
        description="Filter by specific employee ID or employee_no_id.",
    ),
    status: Optional[str] = Query(
        None,
        description="Filter by attendance status (Present, Ontime, Late, Permission, Half Day, Absent, Leave, Holiday).",
    ),
    department: Optional[str] = Query(
        None,
        description="Filter by department name.",
    ),
    work_mode: Optional[str] = Query(
        None,
        description="Filter by employee work mode (e.g., `Office`, `Remote`, `Hybrid`).",
    ),
    include_year: bool = Query(
        True,
        description="Whether to include year-to-date summary metrics.",
    ),
    current_user: dict = Depends(get_current_user),
):
    role_val = current_user.get("role")
    user_role = (role_val.get("name", "") if isinstance(role_val, dict) else str(role_val or "")).lower()
    user_perms = current_user.get("permissions", [])

    is_authorized = (
        user_role in ["admin", "super_admin", "hr"]
        or "attendance:view" in user_perms
        or "attendance:access" in user_perms
    )
    if not is_authorized:
        return error_response(
            message="You do not have permission to view organization attendance metrics.",
            status_code=403,
        )

    managed_department_ids = (
        current_user.get("managed_department_ids") or []
        if user_role == "manager" and not department
        else None
    )

    data, error = await AttendanceService.get_metrics(
        month=month,
        start_date=start_date,
        end_date=end_date,
        employee_id=employee_id,
        status=status,
        department=department,
        work_mode=work_mode,
        include_year=include_year,
        scope="admin",
        managed_department_ids=managed_department_ids,
    )
    if error:
        status_code = 400 if any(k in error.lower() for k in ("invalid", "cannot be after")) else 500
        return error_response(message=error if status_code == 400 else f"Server Error: {error}", status_code=status_code)

    return success_response(
        message="Attendance metrics fetched successfully",
        data=data,
    )


@router.get("", dependencies=[Depends(verify_token)])
async def get_all_attendance(
    month: Optional[str] = None,
    start_date: Optional[str] = Query(
        None,
        description="Start date in `YYYY-MM-DD` format (overrides `month` when provided).",
    ),
    end_date: Optional[str] = Query(
        None,
        description="End date in `YYYY-MM-DD` format (overrides `month` when provided).",
    ),
    employee_id: Optional[str] = None,
    status: Optional[str] = None,
    department: Optional[str] = None,
    work_mode: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    result, error = await AttendanceService.list(
        month=month,
        start_date=start_date,
        end_date=end_date,
        employee_id=employee_id,
        status=status,
        department=department,
        work_mode=work_mode,
    )
    if error:
        status_code = 400 if any(k in error.lower() for k in ("invalid", "cannot be after")) else 500
        return error_response(message=error if status_code == 400 else f"Server Error: {error}", status_code=status_code)

    records = await filter_records_by_managed_departments(
        current_user, (result or {}).get("data", [])
    )

    return success_response(
        message="Attendance records fetched",
        data=records
    )


@router.get(
    "/export/excel",
    dependencies=[Depends(verify_token)],
    summary="Export attendance records as styled Excel spreadsheet",
    description=(
        "Generates and downloads a styled `.xlsx` attendance report for the selected month "
        "and optional filters (employee, status, department, or search term)."
    ),
    responses={
        200: {
            "description": "Styled Excel workbook (.xlsx) containing attendance records",
            "content": {
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {
                    "schema": {"type": "string", "format": "binary"}
                }
            },
        },
        500: {"description": "Failed to generate Excel export"},
    },
)
@router.get(
    "/export",
    dependencies=[Depends(verify_token)],
    include_in_schema=False,
)
async def export_attendance_excel(
    month: Optional[str] = Query(
        None,
        description="Target month in `YYYY-MM` format (defaults to current month).",
        example="2026-12",
    ),
    start_date: Optional[str] = Query(
        None,
        description="Start date in `YYYY-MM-DD` format (overrides `month` when provided).",
    ),
    end_date: Optional[str] = Query(
        None,
        description="End date in `YYYY-MM-DD` format (overrides `month` when provided).",
    ),
    employee_id: Optional[str] = Query(
        None,
        description="Filter by specific employee ID.",
    ),
    status: Optional[str] = Query(
        None,
        description="Filter by attendance status (e.g., `Present`, `Late`, `Absent`, `Half-Day`, `On Leave`).",
    ),
    department: Optional[str] = Query(
        None,
        description="Filter by department ID or name.",
    ),
    work_mode: Optional[str] = Query(
        None,
        description="Filter by employee work mode (e.g., `Office`, `Remote`, `Hybrid`).",
    ),
    search: Optional[str] = Query(
        None,
        description="Case-insensitive search by employee name or employee number (`employee_no_id`).",
    ),
    current_user: dict = Depends(get_current_user),
):
    output_stream, error = await AttendanceService.export_attendance_excel(
        month=month,
        start_date=start_date,
        end_date=end_date,
        employee_id=employee_id,
        status=status,
        department=department,
        work_mode=work_mode,
        search=search,
        current_user=current_user,
    )
    if error or not output_stream:
        status_code = 400 if error and any(k in error.lower() for k in ("invalid", "cannot be after")) else 500
        return error_response(
            message=error if status_code == 400 else f"Export Error: {error or 'Failed to generate Excel'}",
            status_code=status_code,
        )

    if start_date and end_date:
        period_label = f"{start_date}_to_{end_date}"
    elif start_date:
        period_label = f"from_{start_date}"
    elif end_date:
        period_label = f"until_{end_date}"
    else:
        period_label = month or datetime.utcnow().strftime("%Y-%m")
    filename = f"Attendance_Records_{period_label}.xlsx"

    return StreamingResponse(
        output_stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Access-Control-Expose-Headers": "Content-Disposition",
        },
    )


@router.post("/generate-records", dependencies=[Depends(verify_token)])
async def generate_attendance_records(
    date: Optional[str] = None, preplanned_only: bool = False
):
    try:
        from app.jobs.attendance_jobs import generate_attendance_for_date
        result = await generate_attendance_for_date(date, preplanned_only=preplanned_only)
        if result.get("success"):
            return success_response(message="Attendance records generated", data=result)
        else:
            return error_response(message="Failed to generate attendance records", status_code=400)
    except Exception as e:
        return error_response(message=f"Server Error: {str(e)}", status_code=500)


@router.post("/biometric/sync")
async def sync_biometric_data(payload: BiometricSyncRequest):
    if not payload.data:
        return error_response(message="No data provided", status_code=400)

    result, error = await AttendanceService.bulk_sync_biometric_logs(payload.data)
    if error:
        return error_response(message=f"Server Error: {error}", status_code=500)

    return success_response(
        message=f"Processed {(result or {}).get('processed', 0)} records",
        data=result
    )


@router.post("/import", dependencies=[Depends(verify_token)])
async def import_attendance(file: UploadFile = File(...)):
    try:
        contents = await file.read()
        df = pd.read_excel(io.BytesIO(contents), skiprows=6)
        df.columns = [str(c).strip() for c in df.columns]

        required_cols = ["Employee ID", "Date", "Status"]
        for col in required_cols:
            if col not in df.columns:
                return error_response(message=f"Missing required column: {col}", status_code=400)

        df = df.dropna(subset=["Employee ID"])
        df = df[df["Employee ID"].astype(str).str.lower() != "total"]

        all_employees, _ = await EmployeeService.get_summary()
        all_employees = all_employees or []
        valid_biometric_map = {
            str(emp.get("biometric_id")).strip(): str(emp.get("id"))
            for emp in all_employees
            if emp.get("biometric_id")
        }

        records = []
        skipped_count = 0
        for _, row in df.iterrows():
            try:
                bio_id_input = str(row["Employee ID"]).split(".")[0].strip()
                if bio_id_input not in valid_biometric_map:
                    skipped_count += 1
                    continue

                emp_no_id = valid_biometric_map[bio_id_input]

                date_val = row["Date"]
                if isinstance(date_val, datetime):
                    formatted_date = date_val.strftime("%Y-%m-%d")
                else:
                    dt_obj = pd.to_datetime(str(date_val), dayfirst=True)
                    formatted_date = dt_obj.strftime("%Y-%m-%d")

                def parse_time(val):
                    if pd.isna(val) or str(val).lower() == "nan" or not str(val).strip():
                        return None
                    time_str = str(val).strip()
                    if ":" in time_str:
                        parts = time_str.split(":")
                        if len(parts) >= 2:
                            return f"{formatted_date}T{parts[0].zfill(2)}:{parts[1].zfill(2)}:00"
                    return None

                clock_in = parse_time(row.get("Clock In"))
                clock_out = parse_time(row.get("Clock Out"))

                raw_status = str(row.get("Status", "Present"))
                status = "Present"
                if "Absence" in raw_status or "(A)" in raw_status:
                    status = "Absent"
                elif "Late" in raw_status or "(LT)" in raw_status:
                    status = "Late"
                elif "Holiday" in raw_status:
                    status = "Holiday"
                elif "Leave" in raw_status:
                    status = "Leave"

                def parse_duration(val):
                    if pd.isna(val) or str(val).lower() == "nan" or not str(val).strip():
                        return 0.0
                    if ":" in str(val):
                        parts = str(val).split(":")
                        try:
                            h = int(parts[0])
                            m = int(parts[1])
                            return round(h + m / 60.0, 2)
                        except Exception:
                            return 0.0
                    return 0.0

                total_work_hours = parse_duration(row.get("Total WT"))
                overtime_hours = parse_duration(row.get("Total OT"))

                records.append({
                    "employee_id": emp_no_id,
                    "date": formatted_date,
                    "clock_in": clock_in,
                    "clock_out": clock_out,
                    "status": status,
                    "total_work_hours": total_work_hours,
                    "overtime_hours": overtime_hours,
                    "ot_status": "Pending" if overtime_hours > 0 else None,
                    "approved_overtime_hours": 0.0,
                    "notes": str(row.get("Remarks", "")) if not pd.isna(row.get("Remarks")) else None,
                    "device_type": "Biometric",
                    "location": "At Office",
                })
            except Exception:
                continue

        if not records:
            return error_response(
                message=f"No valid records found in file. Skipped {skipped_count} invalid employees.",
                status_code=400
            )

        result, err = await AttendanceService.bulk_import_attendance(records)
        if err:
            return error_response(message=err, status_code=500)

        imported_cnt = (result or {}).get("upserted", 0) + (result or {}).get("matched", 0)
        return success_response(
            message=f"Successfully imported {imported_cnt} records. Skipped {skipped_count} records for non-existent employees.",
            data=result
        )
    except Exception as e:
        return error_response(message=f"Server Error: {str(e)}", status_code=500)


@router.post("/overtime/start", dependencies=[Depends(verify_token)])
async def start_overtime(
    payload: Optional[OvertimeSessionPayload] = Body(default=None),
    current_user: dict = Depends(get_current_user),
):
    employee_id = [
        current_user.get("id"),
        current_user.get("_id"),
        current_user.get("employee_id"),
        current_user.get("employee_no_id"),
    ]
    data, error = await AttendanceService.start_overtime(
        employee_id=employee_id,
        ot_reason=payload.ot_reason if payload else None,
    )
    if error:
        lower_err = error.lower()
        status_code = 404 if "not found" in lower_err else (
            403 if "only start" in lower_err else (
                400 if any(k in lower_err for k in (
                    "invalid",
                    "already",
                    "after clocking out",
                    "in progress",
                )) else 500
            )
        )
        return error_response(message=error, status_code=status_code)
    return success_response(message="Overtime started successfully", data=data)


@router.post("/overtime/stop", dependencies=[Depends(verify_token)])
async def stop_overtime(
    payload: Optional[OvertimeSessionPayload] = Body(default=None),
    current_user: dict = Depends(get_current_user),
):
    employee_id = [
        current_user.get("id"),
        current_user.get("_id"),
        current_user.get("employee_id"),
        current_user.get("employee_no_id"),
    ]
    data, error = await AttendanceService.stop_overtime(
        employee_id=employee_id,
        ot_reason=payload.ot_reason if payload else None,
    )
    if error:
        lower_err = error.lower()
        status_code = 404 if "not found" in lower_err else (
            403 if "only stop" in lower_err else (
                400 if any(k in lower_err for k in (
                    "invalid",
                    "no active",
                )) else 500
            )
        )
        return error_response(message=error, status_code=status_code)

    emp_name = current_user.get("name") or "Employee"
    ot_hours = (data or {}).get("requested_overtime_hours") or (data or {}).get("overtime_hours", 0.0)
    ot_date = (data or {}).get("date", "")
    NotificationHelper.trigger_role_notification(
        roles=["admin"],
        title="Overtime Approval Request",
        body=f"{emp_name} submitted an OT request for {ot_hours}h on {ot_date}.",
        notification_type="overtime_request",
        data={"attendance_id": (data or {}).get("id"), "status": "Pending"},
        url="/attendance",
    )

    return success_response(message="Overtime stopped and submitted for approval", data=data)


@router.post("/{attendance_id}/overtime/request", dependencies=[Depends(verify_token)])
async def submit_overtime_request(
    attendance_id: str = Path(..., description="Attendance record MongoDB ObjectId"),
    payload: OvertimeRequestCreate = ...,
    current_user: dict = Depends(get_current_user),
):
    employee_id = [
        current_user.get("id"),
        current_user.get("_id"),
        current_user.get("employee_id"),
        current_user.get("employee_no_id"),
    ]
    data, error = await AttendanceService.submit_overtime_request(
        attendance_id=attendance_id,
        employee_id=employee_id,
        payload=payload,
    )
    if error:
        lower_err = error.lower()
        status_code = 404 if "not found" in lower_err else (
            403 if "only submit" in lower_err else (
                400 if any(k in lower_err for k in (
                    "invalid",
                    "already",
                    "greater than",
                    "after clocking out",
                    "no overtime",
                    "cannot exceed",
                )) else 500
            )
        )
        return error_response(message=error, status_code=status_code)

    emp_name = current_user.get("name") or "Employee"
    ot_hours = (data or {}).get("requested_overtime_hours") or (data or {}).get("overtime_hours", 0.0)
    ot_date = (data or {}).get("date", "")
    NotificationHelper.trigger_role_notification(
        roles=["admin"],
        title="Overtime Approval Request",
        body=f"{emp_name} submitted an OT request for {ot_hours}h on {ot_date}.",
        notification_type="overtime_request",
        data={"attendance_id": (data or {}).get("id"), "status": "Pending"},
        url="/attendance",
    )

    return success_response(message="Overtime request submitted successfully", data=data)


@router.patch("/{attendance_id}/overtime/review", dependencies=[Depends(verify_token)])
async def review_overtime(
    attendance_id: str = Path(..., description="Attendance record MongoDB ObjectId"),
    review: OvertimeReviewUpdate = ...,
    current_user: dict = Depends(get_current_user),
):
    role_val = current_user.get("role")
    user_role = (role_val.get("name", "") if isinstance(role_val, dict) else str(role_val or "")).lower()
    user_perms = current_user.get("permissions", [])

    is_admin_or_hr = user_role in ["admin", "super_admin", "hr"]
    has_perm = "attendance:access" in user_perms
    if not is_admin_or_hr and not has_perm:
        return error_response(
            message="Only administrators or authorized managers can approve or reject overtime.",
            status_code=403,
        )

    reviewer_name = current_user.get("name") or current_user.get("email") or str(current_user.get("_id"))
    data, error = await AttendanceService.review_overtime(
        attendance_id=attendance_id,
        review=review,
        reviewed_by=reviewer_name,
    )
    if error:
        lower_err = error.lower()
        status_code = 404 if "not found" in lower_err else (
            400 if "invalid" in lower_err or "no overtime" in lower_err else 500
        )
        return error_response(message=error, status_code=status_code)

    emp_id = (data or {}).get("employee_id")
    ot_date = (data or {}).get("date", "")
    approved_hrs = (data or {}).get("approved_overtime_hours", 0.0)
    if emp_id:
        NotificationHelper.trigger_user_notification(
            user_ids=[emp_id],
            title=f"Overtime {review.status}",
            body=(
                f"Your overtime on {ot_date} was approved ({approved_hrs}h)."
                if review.status == "Approved"
                else f"Your overtime on {ot_date} was rejected."
            ),
            notification_type="overtime_review",
            data={"attendance_id": attendance_id, "status": review.status},
            url="/attendance",
        )

    return success_response(message=f"Overtime {review.status.lower()} successfully", data=data)


@router.put("/{attendance_id}", dependencies=[Depends(verify_token)])
async def edit_attendance_record(
    attendance_id: str = Path(..., description="Attendance record MongoDB ObjectId"),
    payload: AttendanceAdminEdit = ...,
    current_user: dict = Depends(get_current_user),
):
    user_perms = current_user.get("permissions", [])
    has_perm = "attendance:access" in user_perms
    if not has_perm:
        return error_response(
            message="You do not have permission to edit attendance records.",
            status_code=403,
        )

    editor_name = current_user.get("name") or current_user.get("email") or str(current_user.get("_id"))
    data, error = await AttendanceService.update_attendance(
        attendance_id=attendance_id,
        update_payload=payload.dict(exclude_unset=True),
        updated_by=editor_name,
    )
    if error:
        lower_err = error.lower()
        status_code = 404 if "not found" in lower_err else (
            400 if "invalid" in lower_err or "cannot" in lower_err else 500
        )
        return error_response(message=error, status_code=status_code)

    return success_response(message="Attendance record updated successfully", data=data)
