from pydantic import BaseModel, Field
from typing import Optional, List
from datetime import datetime


class GoalAttachment(BaseModel):
    file_name: str
    file_url: str
    file_type: Optional[str] = None


class GoalMilestoneCreate(BaseModel):
    id: Optional[str] = None
    order: int = 1
    title: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = None
    weight: Optional[float] = Field(default=None, ge=0, le=100)
    due_date: Optional[str] = None
    status: str = "not_started"
    progress: float = Field(default=0.0, ge=0, le=100)


class GoalMilestone(BaseModel):
    id: str
    order: int = 1
    title: str
    description: Optional[str] = None
    weight: float = 0.0
    status: str = "not_started"  # not_started | in_progress | completed
    progress: float = 0.0
    due_date: Optional[str] = None
    completed_at: Optional[datetime] = None


class GoalAdminReview(BaseModel):
    review_status: str = "pending"  # pending | approved | needs_improvement
    rating: Optional[int] = Field(default=None, ge=1, le=5)
    feedback: Optional[str] = None
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[datetime] = None


class GoalCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = None
    category: str = "Skill Development"
    priority: str = "Medium"  # Low | Medium | High
    employee_ids: List[str] = Field(..., min_length=1)
    cycle_label: Optional[str] = None
    start_date: str
    end_date: str
    milestones: List[GoalMilestoneCreate] = []


class GoalUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = None
    category: Optional[str] = None
    priority: Optional[str] = None
    cycle_label: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    status: Optional[str] = None
    milestones: Optional[List[GoalMilestoneCreate]] = None


class GoalProgressUpdate(BaseModel):
    milestone_id: Optional[str] = None
    progress: float = Field(..., ge=0, le=100)
    status: Optional[str] = None
    note: str = Field(..., min_length=1, max_length=2000)
    resource_url: Optional[str] = None
    attachments: List[GoalAttachment] = []


class GoalReviewUpdate(BaseModel):
    review_status: str = "approved"  # pending | approved | needs_improvement
    rating: Optional[int] = Field(default=None, ge=1, le=5)
    feedback: Optional[str] = None


class GoalCheckinResponse(BaseModel):
    id: str
    goal_id: str
    employee_id: str
    milestone_id: Optional[str] = None
    milestone_title: Optional[str] = None
    previous_milestone_progress: Optional[float] = None
    new_milestone_progress: Optional[float] = None
    previous_goal_progress: float
    new_goal_progress: float
    status: str
    note: str
    resource_url: Optional[str] = None
    attachments: List[GoalAttachment] = []
    updated_by: str
    created_at: Optional[datetime] = None


class GoalResponse(BaseModel):
    id: str
    title: str
    description: Optional[str] = None
    category: str
    priority: str
    employee_id: str
    assigned_by: str
    cycle_label: Optional[str] = None
    start_date: str
    end_date: str
    status: str
    progress: float
    health_status: str
    milestones: List[GoalMilestone] = []
    admin_review: GoalAdminReview
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True
