from pydantic import BaseModel, Field
from typing import Optional, List, Any, Dict
from datetime import datetime

class ShiftBreak(BaseModel):
    name: str = Field(..., description="e.g., Morning Tea, Lunch Break")
    start_time: str = Field(..., description="Format HH:MM")
    end_time: str = Field(..., description="Format HH:MM")
    duration_minutes: Optional[int] = Field(default=None, description="Auto-calculated break duration in minutes")

class ShiftBase(BaseModel):
    name: str = Field(..., description="e.g., General, Night Support A")
    start_time: str = Field(..., description="Format HH:MM")
    end_time: str = Field(..., description="Format HH:MM")
    late_threshold_minutes: int = 15
    is_night_shift: bool = False
    department_ids: List[str] = []  # Departments that can use this shift
    shift_duration: Optional[float] = Field(default=None, description="Shift duration in hours")
    breaks: List[ShiftBreak] = Field(default_factory=list, description="Scheduled breaks for this shift")
    total_break_duration: Optional[int] = Field(default=0, description="Total break duration in minutes")

class ShiftCreate(ShiftBase):
    pass

class ShiftUpdate(BaseModel):
    name: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    late_threshold_minutes: Optional[int] = None
    is_night_shift: Optional[bool] = None
    department_ids: Optional[List[str]] = None
    shift_duration: Optional[float] = None
    breaks: Optional[List[ShiftBreak]] = None
    total_break_duration: Optional[int] = None

class ShiftResponse(ShiftBase):
    id: str

    class Config:
        from_attributes = True
