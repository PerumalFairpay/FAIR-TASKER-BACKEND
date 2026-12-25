from fastapi import APIRouter, Depends, UploadFile, File, Form, BackgroundTasks
from pydantic import BaseModel
from typing import Optional, List
from datetime import datetime
from app.models import LeaveRequestCreate, LeaveRequestUpdate, LeaveRequestStatusUpdate, LeaveCompensationSubmit, LeaveCompensationStatusUpdate
from app.services.api.leave_request import LeaveRequestService
from app.database import employees_collection
from app.helper.response_helper import success_response, error_response
from app.helper.file_handler import save_upload_file, file_handler
from app.services.leave_email_service import send_leave_application_email, send_leave_status_email
from app.services.notification_helper import NotificationHelper
from app.auth import verify_token, get_current_user
from app.helper.department_scope import can_access_department, get_accessible_department_ids, filter_records_by_managed_departments
from app.utils import get_company_now

router = APIRouter(prefix="/leave-requests", tags=["leave-requests"], dependencies=[Depends(verify_token)])


@router.post("/create")
async def create_leave_request(
    background_tasks: BackgroundTasks,
    employee_id: str = Form(...),
    leave_type_id: str = Form(...),
    leave_duration_type: str = Form(...),
    start_date: str = Form(...),
    end_date: str = Form(...),
    total_days: float = Form(...),
    reason: str = Form(...),
    half_day_session: Optional[str] = Form(None),
    start_session: Optional[str] = Form("Full Day"),
    end_session: Optional[str] = Form("Full Day"),
    start_time: Optional[str] = Form(None),
    end_time: Optional[str] = Form(None),
    attachment: Optional[UploadFile] = File(None)
):
    try:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
    except ValueError:
        try:
            start_dt = datetime.fromisoformat(start_date).date()
        except ValueError:
            return error_response(message="Invalid start date format. Use YYYY-MM-DD.", status_code=400)

    attachment_path = None
    file_type = None
    if attachment:
        attachment_path = await save_upload_file(attachment, "leave")
        file_type = attachment.content_type

    leave_request = LeaveRequestCreate(
        employee_id=employee_id,
        leave_type_id=leave_type_id,
        leave_duration_type=leave_duration_type,
        start_date=start_date,
        end_date=end_date,
        total_days=total_days,
        reason=reason,
        half_day_session=half_day_session,
        start_session=start_session,
        end_session=end_session,
        start_time=start_time,
        end_time=end_time,
        status="Pending",
        attachment=attachment_path,
        file_type=file_type
    )

    data, error = await LeaveRequestService.create(leave_request, attachment_path)
    if error:
        status_code = 400 if ("already exists" in error.lower() or "cannot" in error.lower() or "limit" in error.lower() or "insufficient" in error.lower() or "prior approval" in error.lower()) else 500
        return error_response(message=error, status_code=status_code)

    if data:
        emp_details = data.get("employee_details")
        lt_details = data.get("leave_type_details")

        if emp_details and lt_details:
            background_tasks.add_task(
                send_leave_application_email,
                employee_name=emp_details.get("name"),
                employee_email=emp_details.get("email"),
                leave_type=lt_details.get("name"),
                start_date=start_date,
                end_date=end_date,
                total_days=data.get("total_days"),
                reason=reason
            )

            NotificationHelper.trigger_role_notification(
                roles=["admin", "super_admin"],
                title="New Leave Request",
                body=f"{emp_details.get('name')} requested {lt_details.get('name')} ({start_date} to {end_date}, {data.get('total_days')} day(s)).",
                notification_type="leave_request",
                data={
                    "leave_request_id": str(data.get("id") or data.get("_id", "")),
                    "status": "Pending",
                },
                url="/leave-management/request",
            )

    return success_response(message="Leave request submitted successfully", data=data, status_code=201)


@router.get("/my")
async def get_my_leave_requests(
    status: Optional[str] = None,
    page: Optional[int] = None,
    limit: Optional[int] = None,
    current_user: dict = Depends(get_current_user)
):
    target_emp_id = current_user.get("employee_id")
    if not target_emp_id:
        emp_no_id = current_user.get("employee_no_id")
        if emp_no_id:
            employee = await employees_collection.find_one({"employee_no_id": emp_no_id, "is_deleted": {"$ne": True}})
            if employee:
                target_emp_id = str(employee["_id"])

    if not target_emp_id:
        return success_response(
            message="Leave requests fetched successfully",
            data=[],
            meta={
                "current_page": page or 1,
                "total_pages": 0,
                "total_items": 0,
                "limit": limit or 10,
                "page": page or 1,
                "balances": []
            }
        )

    data, total_items, error = await LeaveRequestService.list(
        employee_id=str(target_emp_id),
        status=status,
        page=page,
        limit=limit
    )
    if error:
        return error_response(message=f"Failed to fetch leave requests: {error}", status_code=500)

    for item in data or []:
        if not item.get("is_show"):
            item.pop("approved_reason", None)

    if limit and limit > 0:
        current_p = page if (page and page > 0) else 1
        total_pages = (total_items + limit - 1) // limit
        meta = {
            "current_page": current_p,
            "page": current_p,
            "total_pages": total_pages,
            "total_items": total_items,
            "limit": limit
        }
    else:
        meta = {
            "current_page": 1,
            "page": 1,
            "total_pages": 1 if total_items > 0 else 0,
            "total_items": total_items,
            "limit": total_items
        }

    balances = await LeaveRequestService.get_employee_leave_balances(str(target_emp_id))
    meta["balances"] = balances

    return success_response(message="Leave requests fetched successfully", data=data, meta=meta)


@router.get("/all")
async def get_leave_requests(
    id: Optional[str] = None,
    status: Optional[str] = None,
    page: Optional[int] = None,
    limit: Optional[int] = None,
    current_user: dict = Depends(get_current_user)
):
    role_val = current_user.get("role")
    user_role = (role_val.get("name", "") if isinstance(role_val, dict) else str(role_val or "")).lower()

    target_emp_id = id
    if user_role == "employee":
        emp_no_id = current_user.get("employee_no_id")
        if emp_no_id:
            employee = await employees_collection.find_one({"employee_no_id": emp_no_id, "is_deleted": {"$ne": True}})
            if employee:
                target_emp_id = str(employee["_id"])
            else:
                return success_response(
                    message="Leave requests fetched successfully",
                    data=[],
                    meta={
                        "current_page": page or 1,
                        "total_pages": 0,
                        "total_items": 0,
                        "limit": limit or 10,
                        "page": page or 1,
                        "balances": []
                    }
                )

    data, total_items, error = await LeaveRequestService.list(
        employee_id=target_emp_id,
        status=status,
        page=page,
        limit=limit
    )
    if error:
        return error_response(message=f"Failed to fetch leave requests: {error}", status_code=500)

    if user_role != "employee":
        data = await filter_records_by_managed_departments(current_user, data or [])
        if user_role not in {"admin", "super_admin"}:
            own_emp_id = str(current_user.get("employee_id") or "")
            if own_emp_id:
                data = [r for r in data if str(r.get("employee_id", "")) != own_emp_id]

    # Compute pagination meta
    meta: dict = {}
    if limit and limit > 0:
        current_p = page if (page and page > 0) else 1
        total_pages = (total_items + limit - 1) // limit
        meta = {
            "current_page": current_p,
            "page": current_p,
            "total_pages": total_pages,
            "total_items": total_items,
            "limit": limit
        }
    else:
        meta = {
            "current_page": 1,
            "page": 1,
            "total_pages": 1 if total_items > 0 else 0,
            "total_items": total_items,
            "limit": total_items
        }

    if user_role == "employee":
        for item in data or []:
            if not item.get("is_show"):
                item.pop("approved_reason", None)

    # Attach leave balances for non-admin users (employees and managers)
    balance_emp_id = target_emp_id or current_user.get("employee_id")
    if user_role not in {"admin", "super_admin"} and balance_emp_id:
        balances = await LeaveRequestService.get_employee_leave_balances(balance_emp_id)
        meta["balances"] = balances

    return success_response(message="Leave requests fetched successfully", data=data, meta=meta)


@router.get("/metrics")
async def get_leave_metrics(
    id: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    role_val = current_user.get("role")
    user_role = (role_val.get("name", "") if isinstance(role_val, dict) else str(role_val or "")).lower()
    user_perms = current_user.get("permissions", [])
    can_view_team = (
        user_role in {"admin", "super_admin"}
        or "all_leave:access" in user_perms
        or "all_leave:view" in user_perms
    )
    if not can_view_team:
        return error_response(
            message="Only administrators or authorized managers can view leave metrics.",
            status_code=403
        )

    allowed_employee_ids = None
    exclude_employee_id = None
    accessible_dept_ids = get_accessible_department_ids(current_user)
    if accessible_dept_ids is not None:
        dept_emps = await employees_collection.find(
            {
                "$or": [
                    {"department_id": {"$in": accessible_dept_ids}},
                    {"designation_id": {"$in": accessible_dept_ids}},
                ],
                "is_deleted": {"$ne": True},
            },
            {"_id": 1},
        ).to_list(length=None)
        allowed_employee_ids = [str(e["_id"]) for e in dept_emps]
        own_emp_id = str(current_user.get("employee_id") or "")
        if own_emp_id:
            exclude_employee_id = own_emp_id

    today = (await get_company_now()).strftime("%Y-%m-%d")
    metrics, error = await LeaveRequestService.get_team_metrics(
        employee_id=id,
        allowed_employee_ids=allowed_employee_ids,
        exclude_employee_id=exclude_employee_id,
        today=today,
    )
    if error:
        return error_response(message=f"Failed to fetch leave metrics: {error}", status_code=500)

    return success_response(message="Leave metrics fetched successfully", data=metrics)


@router.get("/{leave_request_id}")
async def get_leave_request(
    leave_request_id: str,
    current_user: dict = Depends(get_current_user)
):
    data, error = await LeaveRequestService.get(leave_request_id)
    if error:
        status_code = 404 if "not found" in error.lower() or "invalid" in error.lower() else 500
        return error_response(message=error, status_code=status_code)

    user_role = (current_user.get("role") or "").lower()
    if user_role == "employee" and data and not data.get("is_show"):
        data.pop("approved_reason", None)

    return success_response(message="Leave request fetched successfully", data=data)


@router.put("/update/{leave_request_id}")
async def update_leave_request(
    leave_request_id: str,
    employee_id: Optional[str] = Form(None),
    leave_type_id: Optional[str] = Form(None),
    leave_duration_type: Optional[str] = Form(None),
    start_date: Optional[str] = Form(None),
    end_date: Optional[str] = Form(None),
    total_days: Optional[float] = Form(None),
    reason: Optional[str] = Form(None),
    status: Optional[str] = Form(None),
    half_day_session: Optional[str] = Form(None),
    start_session: Optional[str] = Form(None),
    end_session: Optional[str] = Form(None),
    start_time: Optional[str] = Form(None),
    end_time: Optional[str] = Form(None),
    is_compensated: Optional[bool] = Form(None),
    attachment: Optional[UploadFile] = File(None)
):
    attachment_path = None
    file_type = None
    if attachment:
        attachment_path = await save_upload_file(attachment, "leave")
        file_type = attachment.content_type

    update_data = LeaveRequestUpdate(
        employee_id=employee_id,
        leave_type_id=leave_type_id,
        leave_duration_type=leave_duration_type,
        start_date=start_date,
        end_date=end_date,
        total_days=total_days,
        reason=reason,
        status=status,
        half_day_session=half_day_session,
        start_session=start_session,
        end_session=end_session,
        start_time=start_time,
        end_time=end_time,
        is_compensated=is_compensated,
        attachment=attachment_path,
        file_type=file_type
    )

    data, error = await LeaveRequestService.update(leave_request_id, update_data, attachment_path)
    if error:
        if "not found" in error.lower() or "invalid" in error.lower():
            status_code = 404
        elif "already exists" in error.lower() or "cannot" in error.lower():
            status_code = 400
        else:
            status_code = 500
        return error_response(message=error, status_code=status_code)

    return success_response(message="Leave request updated successfully", data=data)


@router.patch("/status/{leave_request_id}")
async def update_leave_status(
    leave_request_id: str,
    status_update: LeaveRequestStatusUpdate,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user)
):
    allowed_statuses = {"Pending", "Approved", "Rejected", "Cancelled"}
    if status_update.status not in allowed_statuses:
        return error_response(
            message=f"Invalid status. Allowed values: {', '.join(sorted(allowed_statuses))}.",
            status_code=400
        )

    role_val = current_user.get("role")
    user_role = (role_val.get("name", "") if isinstance(role_val, dict) else str(role_val or "")).lower()
    user_perms = current_user.get("permissions", [])
    has_leave_access = "all_leave:access" in user_perms
    is_manager_or_admin = user_role in {"admin", "super_admin"} or has_leave_access

    existing_leave = None
    if status_update.status == "Cancelled" and not is_manager_or_admin:
        existing_leave, fetch_err = await LeaveRequestService.get(leave_request_id)
        if fetch_err or not existing_leave:
            return error_response(message=fetch_err or "Leave request not found", status_code=404)
        current_emp_id = str(current_user.get("employee_id", ""))
        if not current_emp_id or str(existing_leave.get("employee_id", "")) != current_emp_id:
            return error_response(message="You can only cancel your own leave requests.", status_code=403)
        if existing_leave.get("status") != "Pending":
            return error_response(message="Only pending leave requests can be cancelled by employees.", status_code=400)
    elif not is_manager_or_admin:
        return error_response(message="Only administrators or authorized managers can approve or reject leave requests.", status_code=403)
    elif get_accessible_department_ids(current_user) is not None:
        existing_leave, fetch_err = await LeaveRequestService.get(leave_request_id)
        if fetch_err or not existing_leave:
            return error_response(message=fetch_err or "Leave request not found", status_code=404)
        if status_update.status != "Cancelled" and str(existing_leave.get("employee_id", "")) == str(current_user.get("employee_id", "")):
            return error_response(message="You cannot approve or reject your own leave request.", status_code=403)
        emp_dept_id = (existing_leave.get("employee_details") or {}).get("department_id")
        if not can_access_department(current_user, emp_dept_id):
            return error_response(message="You can only manage leave requests for your assigned departments.", status_code=403)

    update_data = LeaveRequestUpdate(
        status=status_update.status,
        approved_reason=status_update.approved_reason if status_update.status == "Approved" else None,
        is_show=bool(status_update.is_show) if status_update.status == "Approved" else False,
        rejection_reason=status_update.rejection_reason if status_update.status == "Rejected" else None,
    )
    data, error = await LeaveRequestService.update(leave_request_id, update_data)
    if error:
        status_code = 404 if "not found" in error.lower() or "invalid" in error.lower() else 500
        return error_response(message=error, status_code=status_code)

    emp_details = data.get("employee_details")
    lt_details = data.get("leave_type_details")

    if emp_details and lt_details:
        background_tasks.add_task(
            send_leave_status_email,
            employee_name=emp_details.get("name"),
            employee_email=emp_details.get("email"),
            leave_type=lt_details.get("name"),
            start_date=data.get("start_date"),
            end_date=data.get("end_date"),
            status=status_update.status,
            rejection_reason=status_update.rejection_reason
        )

        normalized_status = (status_update.status or "").strip().lower()
        if normalized_status in ("approved", "rejected", "cancelled"):
            status_label = normalized_status.capitalize()
            notif_body = (
                f"Your {lt_details.get('name')} request ({data.get('start_date')} to {data.get('end_date')}) "
                f"has been {status_label.lower()}."
            )
            if normalized_status == "rejected" and status_update.rejection_reason:
                notif_body += f" Reason: {status_update.rejection_reason}"
            elif normalized_status == "approved" and status_update.approved_reason and status_update.is_show:
                notif_body += f" Notes: {status_update.approved_reason}"

            NotificationHelper.trigger_employee_notification(
                employee_id=str(data.get("employee_id", "")) or None,
                email=emp_details.get("email"),
                title=f"Leave Request {status_label}",
                body=notif_body,
                notification_type=f"leave_request_{normalized_status}",
                data={
                    "leave_request_id": str(data.get("id") or data.get("_id", leave_request_id)),
                    "status": status_label,
                },
                url="/leave-management/request",
            )

    return success_response(
        message=f"Leave request {status_update.status} successfully",
        data=data
    )


@router.delete("/delete/{leave_request_id}")
async def delete_leave_request(leave_request_id: str):
    success, error = await LeaveRequestService.delete(leave_request_id)
    if error:
        status_code = 404 if "not found" in error.lower() or "invalid" in error.lower() else 500
        return error_response(message=error, status_code=status_code)
    return success_response(message="Leave request deleted successfully", data=[])


@router.get("/{leave_request_id}/comments")
async def get_leave_request_comments(leave_request_id: str):
    """Fetch comments for a leave request."""
    comments, error = await LeaveRequestService.get_comments(leave_request_id)
    if error:
        status_code = 404 if "not found" in error.lower() or "invalid" in error.lower() else 500
        return error_response(message=error, status_code=status_code)
    return success_response(message="Comments fetched successfully", data=comments)


@router.post("/{leave_request_id}/comments")
async def add_leave_request_comment(
    leave_request_id: str,
    message: str = Form(..., description="Comment text"),
    attachments: Optional[List[UploadFile]] = File(None, description="Optional comment attachments"),
    current_user: dict = Depends(get_current_user)
):
    """Post a comment on a leave request."""
    sender_id = str(current_user.get("id") or current_user.get("_id") or "")

    attachment_records = []
    if attachments:
        for file in attachments:
            if hasattr(file, "filename") and file.filename:
                uploaded = await file_handler.upload_file(file, subfolder="leave")
                attachment_records.append({
                    "document_name": file.filename,
                    "document_proof": uploaded["url"],
                    "file_type": getattr(file, "content_type", None),
                    "file_size": getattr(file, "size", None)
                })

    created_msg, error = await LeaveRequestService.add_comment(
        leave_request_id=leave_request_id,
        sender_id=sender_id,
        message=message,
        attachments=attachment_records
    )
    if error:
        status_code = 404 if "not found" in error.lower() or "invalid" in error.lower() else 500
        return error_response(message=error, status_code=status_code)

    # Trigger notification for leave request comment
    from app.database import leave_requests_collection
    from bson import ObjectId

    leave_doc = await leave_requests_collection.find_one({"_id": ObjectId(leave_request_id)})
    if leave_doc:
        sender_name = f"{current_user.get('first_name', '')} {current_user.get('last_name', '')}".strip() or current_user.get("email", "Someone")
        leave_owner_user_id = str(leave_doc.get("user_id") or "")
        leave_owner_emp_id = str(leave_doc.get("employee_id") or "")

        if sender_id and sender_id == leave_owner_user_id:
            NotificationHelper.trigger_role_notification(
                roles=["admin", "super_admin"],
                title="New Leave Request Comment",
                body=f"{sender_name} commented on their leave request.",
                notification_type="leave_request_comment",
                data={"leave_request_id": leave_request_id},
                url=f"/leave-management?id={leave_request_id}",
            )
        elif leave_owner_emp_id:
            NotificationHelper.trigger_employee_notification(
                employee_id=leave_owner_emp_id,
                title="New Comment on Leave Request",
                body=f"{sender_name} commented on your leave request.",
                notification_type="leave_request_comment",
                data={"leave_request_id": leave_request_id},
                url=f"/leave-management?id={leave_request_id}",
            )

    return success_response(
        message="Comment posted successfully",
        status_code=201,
        data=created_msg
    )





@router.post("/{leave_request_id}/compensate")
async def submit_leave_compensation(
    leave_request_id: str,
    payload: LeaveCompensationSubmit,
    current_user: dict = Depends(get_current_user)
):
    """Employee submits compensation details for an approved leave request requiring compensation."""
    employee_id = current_user.get("employee_id")
    if not employee_id:
        return error_response(message="Employee profile not found for current user.", status_code=400)

    data, error = await LeaveRequestService.submit_compensation(
        leave_request_id=leave_request_id,
        employee_id=str(employee_id),
        compensation_date=payload.compensation_date,
        compensation_notes=payload.compensation_notes,
    )
    if error:
        lower_err = error.lower()
        if "not found" in lower_err or "invalid" in lower_err:
            status_code = 404
        elif "only submit compensation for your own" in lower_err:
            status_code = 403
        else:
            status_code = 400
        return error_response(message=error, status_code=status_code)

    return success_response(message="Compensation submitted successfully", data=data)


@router.patch("/{leave_request_id}/compensate-status")
async def update_leave_compensation_status(
    leave_request_id: str,
    status_update: LeaveCompensationStatusUpdate,
    current_user: dict = Depends(get_current_user)
):
    """Admin or authorized manager approves or rejects a submitted compensation."""
    if status_update.status not in ("Approved", "Rejected"):
        return error_response(message="Invalid status. Allowed values: Approved, Rejected.", status_code=400)

    role_val = current_user.get("role")
    user_role = (role_val.get("name", "") if isinstance(role_val, dict) else str(role_val or "")).lower()
    user_perms = current_user.get("permissions", [])
    has_leave_access = "all_leave:access" in user_perms
    if user_role not in {"admin", "super_admin"} and not has_leave_access:
        return error_response(message="Only administrators or authorized managers can verify compensation.", status_code=403)

    existing_leave, fetch_err = await LeaveRequestService.get(leave_request_id)
    if fetch_err or not existing_leave:
        return error_response(message=fetch_err or "Leave request not found", status_code=404)

    if get_accessible_department_ids(current_user) is not None:
        if str(existing_leave.get("employee_id", "")) == str(current_user.get("employee_id", "")):
            return error_response(message="You cannot verify your own compensation.", status_code=403)
        emp_dept_id = (existing_leave.get("employee_details") or {}).get("department_id")
        if not can_access_department(current_user, emp_dept_id):
            return error_response(message="You can only manage leave requests for your assigned departments.", status_code=403)

    data, error = await LeaveRequestService.update_compensation_status(
        leave_request_id=leave_request_id,
        status=status_update.status,
        rejection_reason=status_update.rejection_reason,
    )
    if error:
        if "not found" in error.lower() or "invalid" in error.lower():
            status_code = 404
        else:
            status_code = 500
        return error_response(message=error, status_code=status_code)

    is_approved = status_update.status == "Approved"

    emp_details = data.get("employee_details") or {}
    lt_details = data.get("leave_type_details") or {}
    notif_body = f"Your compensation for {lt_details.get('name', 'Leave')} has been {status_update.status.lower()}."
    if not is_approved and status_update.rejection_reason:
        notif_body += f" Reason: {status_update.rejection_reason}"

    NotificationHelper.trigger_employee_notification(
        employee_id=str(data.get("employee_id", "")) or None,
        email=emp_details.get("email"),
        title=f"Compensation {status_update.status}",
        body=notif_body,
        notification_type=f"leave_compensation_{status_update.status.lower()}",
        data={
            "leave_request_id": str(data.get("id") or data.get("_id", leave_request_id)),
            "compensation_status": status_update.status,
        },
        url="/leave-management/request",
    )

    return success_response(message=f"Compensation {status_update.status.lower()} successfully", data=data)
