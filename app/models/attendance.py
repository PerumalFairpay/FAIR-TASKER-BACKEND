from pydantic import BaseModel, Field
from typing import Optional, List, Any, Dict, Union, Literal
from datetime import datetime
from .employee import EmployeeBasicDetails

class BreakEntry(BaseModel):
    id: str
    break_type: str = "Break"
    start_time: str  # ISO 8601 timestamp
    end_time: Optional[str] = None
    duration_minutes: float = 0.0
    notes: Optional[str] = None


class BreakRequest(BaseModel):
    """Payload for starting or ending a break (auto-toggles if action is omitted)"""

    date: Optional[str] = None  # Format: "YYYY-MM-DD"
    timestamp: Optional[str] = None  # ISO 8601 timestamp
    action: Optional[Literal["start", "end"]] = None
    break_type: str = "Break"
    notes: Optional[str] = None


class AttendanceBase(BaseModel):
    employee_id: str
    date: str  # Format: "YYYY-MM-DD"
    clock_in: str  # ISO 8601 timestamp
    shift_id: Optional[str] = None

    device_type: str = "Web"  # Options: "Web", "Mobile", "Biometric", "Manual"

    clock_out: Optional[str] = None
    total_work_hours: float = 0.0
    breaks: List[BreakEntry] = Field(default_factory=list)
    total_break_hours: float = 0.0
    is_on_break: bool = False

    # Primary status: Present | Absent | Leave | Holiday | Weekly Off
    status: str = "Present"

    # Detailed sub-status: Ontime | Late | Permission | Half Day
    attendance_status: Optional[str] = None

    overtime_hours: float = 0.0
    ot_start_time: Optional[str] = None
    ot_end_time: Optional[str] = None
    requested_overtime_hours: Optional[float] = None
    ot_status: Optional[str] = None  # Pending | Approved | Rejected
    approved_overtime_hours: float = 0.0
    ot_reason: Optional[str] = None
    ot_rejection_reason: Optional[str] = None
    ot_reviewed_by: Optional[str] = None
    ot_reviewed_at: Optional[str] = None
    is_late: bool = False
    is_half_day: bool = False      # True when employee has an approved Half Day leave
    is_permission: bool = False    # True when employee has an approved Permission leave request
    leave_type_code: Optional[str] = None  # e.g. "CL", "SL", "LOP", "Half Day"

    notes: Optional[str] = None
    ip_address: Optional[str] = None
    location: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None

class AttendanceCreate(BaseModel):
    """Payload for Clock In"""

    date: str
    clock_in: str
    device_type: str = "Web"  # Default to Web if not specified
    ip_address: Optional[str] = None
    location: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    notes: Optional[str] = None

class AttendanceUpdate(BaseModel):
    """Payload for Clock Out"""

    clock_out: Optional[str] = None
    device_type: Optional[str] = None
    notes: Optional[str] = None
    status: Optional[str] = None
    location: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None

class AttendanceAdminEdit(BaseModel):
    """Payload for Admin-Only Attendance Record Edit"""

    clock_in: Optional[str] = None           # ISO timestamp e.g. "2026-02-21T09:05:00"
    clock_out: Optional[str] = None          # ISO timestamp
    status: Optional[str] = None             # Present | Absent | Leave | Holiday | Weekly Off
    attendance_status: Optional[str] = None  # Ontime | Late | Permission | Half Day
    is_late: Optional[bool] = None
    is_half_day: Optional[bool] = None
    is_permission: Optional[bool] = None
    total_work_hours: Optional[float] = None
    overtime_hours: Optional[float] = None
    device_type: Optional[str] = None
    notes: Optional[str] = None

class AttendanceResponse(AttendanceBase):
    id: str
    employee_details: Optional[EmployeeBasicDetails] = None

    class Config:
        from_attributes = True

class BiometricLogItem(BaseModel):
    user_id: str
    timestamp: str
    status: Optional[Union[int, str]] = None
    punch: Optional[Union[int, str]] = None

class BiometricSyncRequest(BaseModel):
    data: List[BiometricLogItem]


class OvertimeSessionPayload(BaseModel):
    ot_reason: Optional[str] = Field(None, description="Optional reason or justification for overtime")


class OvertimeRequestCreate(BaseModel):
    """Payload for an employee submitting/updating an OT reason or claim"""

    ot_reason: str = Field(..., min_length=1, description="Reason or justification for overtime")
    overtime_hours: Optional[float] = Field(None, ge=0.0, description="Optional claimed OT hours; if omitted, uses calculated overtime_hours")


class OvertimeReviewUpdate(BaseModel):
    """Payload for Admin/HR approving or rejecting an OT record"""

    status: Literal["Approved", "Rejected"]
    approved_overtime_hours: Optional[float] = Field(None, ge=0.0, description="Approved OT hours (defaults to record overtime_hours when Approved)")
    rejection_reason: Optional[str] = Field(None, description="Reason if OT is rejected")
