from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4
import traceback

from bson import ObjectId

from app.database import (
    employees_collection,
    goal_checkins_collection,
    goals_collection,
    users_collection,
)
from app.models.goal import (
    GoalCreate,
    GoalMilestoneCreate,
    GoalProgressUpdate,
    GoalReviewUpdate,
    GoalUpdate,
)
from app.utils import get_employee_basic_details, normalize, utc_now


ALLOWED_GOAL_STATUSES = {"not_started", "in_progress", "completed", "cancelled", "archived"}
ALLOWED_MILESTONE_STATUSES = {"not_started", "in_progress", "completed"}
ALLOWED_REVIEW_STATUSES = {"pending", "approved", "needs_improvement"}


def _parse_ymd(date_str: str) -> Optional[date]:
    try:
        return datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
    except Exception:
        return None


def _is_goal_manager(current_user: Dict[str, Any]) -> bool:
    role_val = current_user.get("role")
    role_name = (
        role_val.get("name", "") if isinstance(role_val, dict) else str(role_val or "")
    ).strip().lower()
    if role_name == "admin":
        return True
    return "goal:access" in (current_user.get("permissions") or [])


def _user_identity_ids(current_user: Dict[str, Any]) -> set:
    ids = set()
    for key in ("employee_id", "id"):
        val = current_user.get(key)
        if val:
            ids.add(str(val))
    return ids


def _normalize_milestones(raw_milestones: List[GoalMilestoneCreate], existing_map: Optional[Dict[str, dict]] = None) -> List[dict]:
    if not raw_milestones:
        return []

    count = len(raw_milestones)
    provided_weights = [m.weight for m in raw_milestones if m.weight is not None and m.weight > 0]
    use_equal_weights = len(provided_weights) != count
    equal_weight = round(100.0 / count, 2)

    normalized: List[dict] = []
    running_weight = 0.0

    for idx, m in enumerate(raw_milestones):
        m_id = m.id or f"m-{uuid4().hex[:8]}"
        prev = existing_map.get(m_id) if existing_map else None

        if use_equal_weights:
            weight = round(100.0 - running_weight, 2) if idx == count - 1 else equal_weight
            running_weight += weight
        else:
            weight = round(float(m.weight or 0.0), 2)

        progress = float(m.progress if m.progress is not None else (prev.get("progress", 0.0) if prev else 0.0))
        progress = max(0.0, min(100.0, round(progress, 2)))

        status = (m.status or (prev.get("status") if prev else "not_started")).lower()
        if status not in ALLOWED_MILESTONE_STATUSES:
            status = "not_started"

        if status == "completed" and progress < 100.0:
            progress = 100.0
        elif progress >= 100.0:
            progress = 100.0
            status = "completed"
        elif progress > 0.0 and status == "not_started":
            status = "in_progress"

        completed_at = prev.get("completed_at") if prev else None
        if status == "completed" and not completed_at:
            completed_at = utc_now()
        elif status != "completed":
            completed_at = None

        normalized.append({
            "id": m_id,
            "order": m.order or (idx + 1),
            "title": m.title.strip(),
            "description": m.description.strip() if m.description else None,
            "weight": weight,
            "status": status,
            "progress": progress,
            "due_date": m.due_date,
            "completed_at": completed_at,
        })

    return normalized


def _compute_goal_progress_and_status(
    milestones: List[dict],
    current_status: str = "not_started",
    fallback_progress: float = 0.0,
) -> Tuple[float, str]:
    if current_status in ("cancelled", "archived"):
        return round(fallback_progress, 2), current_status

    if milestones:
        total_weight = sum(float(m.get("weight", 0.0) or 0.0) for m in milestones)
        if total_weight > 0:
            weighted_sum = sum(
                float(m.get("progress", 0.0) or 0.0) * float(m.get("weight", 0.0) or 0.0)
                for m in milestones
            )
            progress = round(weighted_sum / total_weight, 2)
        else:
            progress = round(
                sum(float(m.get("progress", 0.0) or 0.0) for m in milestones) / len(milestones),
                2,
            )
    else:
        progress = max(0.0, min(100.0, round(float(fallback_progress or 0.0), 2)))

    if progress >= 100.0:
        return 100.0, "completed"
    if progress > 0.0:
        return progress, "in_progress"
    return 0.0, "not_started"


def _compute_health_status(start_str: str, end_str: str, progress: float, status: str) -> str:
    if status == "completed" or progress >= 100.0:
        return "completed"
    if status in ("cancelled", "archived"):
        return status

    today = datetime.utcnow().date()
    start_dt = _parse_ymd(start_str)
    end_dt = _parse_ymd(end_str)

    if not start_dt or not end_dt:
        return "on_track"
    if today > end_dt:
        return "overdue"
    if today <= start_dt:
        return "on_track"

    total_days = max(1, (end_dt - start_dt).days)
    elapsed_days = max(0, (today - start_dt).days)
    expected_progress = (elapsed_days / total_days) * 100.0

    if progress >= expected_progress - 10.0:
        return "on_track"
    if progress >= expected_progress - 25.0:
        return "behind_schedule"
    return "at_risk"


def _build_milestones_summary(milestones: List[dict]) -> dict:
    total = len(milestones)
    completed = sum(1 for m in milestones if m.get("status") == "completed")
    in_progress = sum(1 for m in milestones if m.get("status") == "in_progress")
    not_started = total - completed - in_progress
    return {
        "total": total,
        "completed": completed,
        "in_progress": in_progress,
        "not_started": not_started,
    }


def _compute_metrics(goals: List[dict]) -> dict:
    total = len(goals)
    avg_progress = round(sum(float(g.get("progress", 0.0)) for g in goals) / total, 2) if total else 0.0
    by_status = {"not_started": 0, "in_progress": 0, "completed": 0, "overdue": 0}
    by_health = {"on_track": 0, "behind_schedule": 0, "at_risk": 0, "completed": 0}

    for g in goals:
        st = g.get("status", "not_started")
        hl = g.get("health_status", "on_track")
        if st in by_status:
            by_status[st] += 1
        if hl == "overdue":
            by_status["overdue"] += 1
        elif hl in by_health:
            by_health[hl] += 1

    return {
        "total": total,
        "average_progress": avg_progress,
        "by_status": by_status,
        "by_health": by_health,
    }


class GoalService:

    @staticmethod
    async def _enrich_goals(goals_raw: List[dict]) -> List[dict]:
        if not goals_raw:
            return []

        emp_ids = {str(g["employee_id"]) for g in goals_raw if g.get("employee_id")}
        user_ids = {str(g["assigned_by"]) for g in goals_raw if g.get("assigned_by")}
        for g in goals_raw:
            rev = (g.get("admin_review") or {}).get("reviewed_by")
            if rev:
                user_ids.add(str(rev))

        emp_oids = [ObjectId(eid) for eid in emp_ids if ObjectId.is_valid(eid)]
        user_oids = [ObjectId(uid) for uid in user_ids if ObjectId.is_valid(uid)]

        emp_map: Dict[str, dict] = {}
        if emp_oids:
            emp_docs = await employees_collection.find({"_id": {"$in": emp_oids}}).to_list(length=None)
            for doc in emp_docs:
                emp_map[str(doc["_id"])] = get_employee_basic_details(doc)

        # Fallback: if an employee_id matched a user_id instead of employees._id
        missing_emp_ids = [eid for eid in emp_ids if eid not in emp_map and ObjectId.is_valid(eid)]
        if missing_emp_ids:
            user_oids.extend([ObjectId(eid) for eid in missing_emp_ids])

        user_map: Dict[str, dict] = {}
        if user_oids:
            user_docs = await users_collection.find(
                {"_id": {"$in": list(set(user_oids))}},
                {"_id": 1, "name": 1, "username": 1, "first_name": 1, "last_name": 1, "email": 1, "profile_picture": 1},
            ).to_list(length=None)
            for u in user_docs:
                uid = str(u["_id"])
                display_name = (
                    u.get("name")
                    or f"{u.get('first_name', '')} {u.get('last_name', '')}".strip()
                    or u.get("username")
                    or u.get("email")
                    or "User"
                )
                user_map[uid] = {
                    "id": uid,
                    "name": display_name,
                    "email": u.get("email"),
                    "profile_picture": u.get("profile_picture"),
                }

        enriched: List[dict] = []
        for g in goals_raw:
            item = normalize(g)
            milestones = item.get("milestones") or []
            item["health_status"] = _compute_health_status(
                item.get("start_date", ""),
                item.get("end_date", ""),
                float(item.get("progress", 0.0)),
                item.get("status", "not_started"),
            )
            item["milestones_summary"] = _build_milestones_summary(milestones)

            eid = str(item.get("employee_id", ""))
            item["employee"] = emp_map.get(eid) or user_map.get(eid)

            aid = str(item.get("assigned_by", ""))
            item["assigned_by_user"] = user_map.get(aid)

            admin_review = item.get("admin_review") or {}
            rev_id = admin_review.get("reviewed_by")
            if rev_id and str(rev_id) in user_map:
                admin_review["reviewed_by_user"] = user_map[str(rev_id)]
            item["admin_review"] = admin_review

            enriched.append(item)

        return enriched

    @staticmethod
    async def create(
        goal_in: GoalCreate,
        assigner_id: str,
    ) -> Tuple[Optional[List[dict]], Optional[str]]:
        try:
            start_dt = _parse_ymd(goal_in.start_date)
            end_dt = _parse_ymd(goal_in.end_date)
            if not start_dt or not end_dt:
                return None, "Invalid date format. Expected YYYY-MM-DD."
            if end_dt < start_dt:
                return None, "End date cannot be earlier than start date."

            clean_emp_ids = []
            seen = set()
            for eid in goal_in.employee_ids:
                val = str(eid).strip()
                if val and val not in seen:
                    seen.add(val)
                    clean_emp_ids.append(val)

            if not clean_emp_ids:
                return None, "At least one employee must be selected."

            now = utc_now()
            created_docs = []

            for emp_id in clean_emp_ids:
                milestones = _normalize_milestones(goal_in.milestones)
                progress, status = _compute_goal_progress_and_status(milestones, "not_started", 0.0)
                doc = {
                    "title": goal_in.title.strip(),
                    "description": goal_in.description.strip() if goal_in.description else None,
                    "category": goal_in.category.strip() or "Skill Development",
                    "priority": goal_in.priority.strip() or "Medium",
                    "employee_id": emp_id,
                    "assigned_by": str(assigner_id),
                    "cycle_label": goal_in.cycle_label.strip() if goal_in.cycle_label else None,
                    "start_date": goal_in.start_date.strip(),
                    "end_date": goal_in.end_date.strip(),
                    "status": status,
                    "progress": progress,
                    "milestones": milestones,
                    "admin_review": {
                        "review_status": "pending",
                        "rating": None,
                        "feedback": None,
                        "reviewed_by": None,
                        "reviewed_at": None,
                    },
                    "is_deleted": False,
                    "deleted_at": None,
                    "created_at": now,
                    "updated_at": now,
                }
                res = await goals_collection.insert_one(doc)
                doc["_id"] = res.inserted_id
                created_docs.append(doc)

            enriched = await GoalService._enrich_goals(created_docs)
            return enriched, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def list(
        current_user: Dict[str, Any],
        scope: Optional[str] = None,
        employee_id: Optional[str] = None,
        status: Optional[str] = None,
        category: Optional[str] = None,
        cycle_label: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        limit: int = 12,
    ) -> Tuple[Optional[List[dict]], Optional[dict], Optional[dict], Optional[str]]:
        try:
            is_manager = _is_goal_manager(current_user)
            my_ids = list(_user_identity_ids(current_user))

            query: Dict[str, Any] = {"is_deleted": {"$ne": True}}

            if not is_manager or scope == "mine":
                if not my_ids:
                    empty_meta = {"page": page, "limit": limit, "total_items": 0, "total_pages": 1}
                    return [], empty_meta, _compute_metrics([]), None
                query["employee_id"] = {"$in": my_ids}
            elif employee_id and employee_id.lower() != "all":
                query["employee_id"] = employee_id

            if status and status.lower() not in ("all", "overdue"):
                query["status"] = status.lower()

            if category and category.lower() != "all":
                query["category"] = category

            if cycle_label and cycle_label.lower() != "all":
                query["cycle_label"] = cycle_label

            if search and search.strip():
                pattern = {"$regex": search.strip(), "$options": "i"}
                query["$or"] = [
                    {"title": pattern},
                    {"description": pattern},
                    {"cycle_label": pattern},
                    {"milestones.title": pattern},
                ]

            docs = await goals_collection.find(query).sort("created_at", -1).to_list(length=None)
            enriched = await GoalService._enrich_goals(docs)

            if status and status.lower() == "overdue":
                enriched = [g for g in enriched if g.get("health_status") == "overdue"]

            metrics = _compute_metrics(enriched)
            total_items = len(enriched)
            total_pages = max(1, (total_items + limit - 1) // limit)
            start = (page - 1) * limit
            paginated = enriched[start : start + limit]
            meta = {
                "page": page,
                "limit": limit,
                "total_items": total_items,
                "total_pages": total_pages,
            }
            return paginated, meta, metrics, None
        except Exception as e:
            traceback.print_exc()
            return None, None, None, str(e)

    @staticmethod
    async def get_by_id(
        goal_id: str,
        current_user: Dict[str, Any],
    ) -> Tuple[Optional[dict], Optional[str], int]:
        try:
            if not ObjectId.is_valid(goal_id):
                return None, "Invalid goal ID", 400

            doc = await goals_collection.find_one(
                {"_id": ObjectId(goal_id), "is_deleted": {"$ne": True}}
            )
            if not doc:
                return None, "Goal not found", 404

            is_manager = _is_goal_manager(current_user)
            my_ids = _user_identity_ids(current_user)
            if not is_manager and str(doc.get("employee_id", "")) not in my_ids:
                return None, "You do not have permission to view this goal", 403

            enriched_list = await GoalService._enrich_goals([doc])
            goal = enriched_list[0]

            checkins_raw = await goal_checkins_collection.find(
                {"goal_id": goal_id, "is_deleted": {"$ne": True}}
            ).sort("created_at", -1).to_list(length=None)
            goal["checkins"] = normalize(checkins_raw)
            return goal, None, 200
        except Exception as e:
            traceback.print_exc()
            return None, str(e), 500

    @staticmethod
    async def update(
        goal_id: str,
        goal_in: GoalUpdate,
    ) -> Tuple[Optional[dict], Optional[str], int]:
        try:
            if not ObjectId.is_valid(goal_id):
                return None, "Invalid goal ID", 400

            existing = await goals_collection.find_one(
                {"_id": ObjectId(goal_id), "is_deleted": {"$ne": True}}
            )
            if not existing:
                return None, "Goal not found", 404

            update_fields: Dict[str, Any] = {}
            if goal_in.title is not None:
                update_fields["title"] = goal_in.title.strip()
            if goal_in.description is not None:
                update_fields["description"] = goal_in.description.strip() or None
            if goal_in.category is not None:
                update_fields["category"] = goal_in.category.strip()
            if goal_in.priority is not None:
                update_fields["priority"] = goal_in.priority.strip()
            if goal_in.cycle_label is not None:
                update_fields["cycle_label"] = goal_in.cycle_label.strip() or None

            new_start = goal_in.start_date.strip() if goal_in.start_date is not None else existing.get("start_date")
            new_end = goal_in.end_date.strip() if goal_in.end_date is not None else existing.get("end_date")
            if new_start and new_end:
                s_dt = _parse_ymd(new_start)
                e_dt = _parse_ymd(new_end)
                if not s_dt or not e_dt:
                    return None, "Invalid date format. Expected YYYY-MM-DD.", 400
                if e_dt < s_dt:
                    return None, "End date cannot be earlier than start date.", 400
                update_fields["start_date"] = new_start
                update_fields["end_date"] = new_end

            milestones = existing.get("milestones") or []
            if goal_in.milestones is not None:
                existing_map = {m["id"]: m for m in milestones if m.get("id")}
                milestones = _normalize_milestones(goal_in.milestones, existing_map=existing_map)
                update_fields["milestones"] = milestones

            target_status = existing.get("status", "not_started")
            if goal_in.status is not None and goal_in.status.lower() in ALLOWED_GOAL_STATUSES:
                target_status = goal_in.status.lower()

            progress, computed_status = _compute_goal_progress_and_status(
                milestones,
                target_status,
                float(existing.get("progress", 0.0)),
            )
            update_fields["progress"] = progress
            update_fields["status"] = computed_status
            update_fields["updated_at"] = utc_now()

            await goals_collection.update_one(
                {"_id": ObjectId(goal_id)},
                {"$set": update_fields},
            )

            updated = await goals_collection.find_one({"_id": ObjectId(goal_id)})
            enriched = await GoalService._enrich_goals([updated])
            return enriched[0], None, 200
        except Exception as e:
            traceback.print_exc()
            return None, str(e), 500

    @staticmethod
    async def update_progress(
        goal_id: str,
        progress_in: GoalProgressUpdate,
        current_user: Dict[str, Any],
    ) -> Tuple[Optional[dict], Optional[dict], Optional[str], int]:
        try:
            if not ObjectId.is_valid(goal_id):
                return None, None, "Invalid goal ID", 400

            existing = await goals_collection.find_one(
                {"_id": ObjectId(goal_id), "is_deleted": {"$ne": True}}
            )
            if not existing:
                return None, None, "Goal not found", 404

            is_manager = _is_goal_manager(current_user)
            my_ids = _user_identity_ids(current_user)
            if not is_manager and str(existing.get("employee_id", "")) not in my_ids:
                return None, None, "You can only update progress on your own assigned goals", 403

            now = utc_now()
            milestones = list(existing.get("milestones") or [])
            prev_goal_progress = float(existing.get("progress", 0.0))

            target_progress = max(0.0, min(100.0, round(float(progress_in.progress), 2)))
            requested_status = (progress_in.status or "").strip().lower()

            prev_milestone_progress: Optional[float] = None
            new_milestone_progress: Optional[float] = None
            milestone_title: Optional[str] = None
            milestone_id = progress_in.milestone_id

            if milestones:
                if not milestone_id:
                    return None, None, "milestone_id is required when updating a goal with milestones", 400

                matched = False
                for m in milestones:
                    if m.get("id") == milestone_id:
                        matched = True
                        milestone_title = m.get("title")
                        prev_milestone_progress = float(m.get("progress", 0.0))

                        if requested_status == "completed" and progress_in.progress == prev_milestone_progress:
                            new_val = 100.0
                        else:
                            new_val = target_progress

                        if new_val >= 100.0:
                            m["progress"] = 100.0
                            m["status"] = "completed"
                            m["completed_at"] = m.get("completed_at") or now
                        elif new_val > 0.0:
                            m["progress"] = new_val
                            m["status"] = "in_progress"
                            m["completed_at"] = None
                        else:
                            m["progress"] = 0.0
                            m["status"] = "not_started"
                            m["completed_at"] = None

                        new_milestone_progress = float(m["progress"])
                        break

                if not matched:
                    return None, None, "Milestone not found on this goal", 404

                new_goal_progress, new_goal_status = _compute_goal_progress_and_status(
                    milestones,
                    "in_progress" if existing.get("status") not in ("cancelled", "archived") else existing.get("status"),
                )
            else:
                if requested_status == "completed" and target_progress < 100.0:
                    target_progress = 100.0
                new_goal_progress, new_goal_status = _compute_goal_progress_and_status(
                    [],
                    "in_progress" if existing.get("status") not in ("cancelled", "archived") else existing.get("status"),
                    fallback_progress=target_progress,
                )

            await goals_collection.update_one(
                {"_id": ObjectId(goal_id)},
                {
                    "$set": {
                        "milestones": milestones,
                        "progress": new_goal_progress,
                        "status": new_goal_status,
                        "updated_at": now,
                    }
                },
            )

            checkin_doc = {
                "goal_id": goal_id,
                "employee_id": str(existing.get("employee_id", "")),
                "milestone_id": milestone_id,
                "milestone_title": milestone_title,
                "previous_milestone_progress": prev_milestone_progress,
                "new_milestone_progress": new_milestone_progress,
                "previous_goal_progress": prev_goal_progress,
                "new_goal_progress": new_goal_progress,
                "status": new_goal_status,
                "note": progress_in.note.strip(),
                "resource_url": progress_in.resource_url.strip() if progress_in.resource_url else None,
                "attachments": [a.dict() for a in (progress_in.attachments or [])],
                "updated_by": str(current_user.get("id", "")),
                "is_deleted": False,
                "created_at": now,
            }
            checkin_res = await goal_checkins_collection.insert_one(checkin_doc)
            checkin_doc["_id"] = checkin_res.inserted_id

            updated_goal = await goals_collection.find_one({"_id": ObjectId(goal_id)})
            enriched = await GoalService._enrich_goals([updated_goal])
            goal_data = enriched[0]

            checkins_raw = await goal_checkins_collection.find(
                {"goal_id": goal_id, "is_deleted": {"$ne": True}}
            ).sort("created_at", -1).to_list(length=None)
            goal_data["checkins"] = normalize(checkins_raw)

            return goal_data, normalize(checkin_doc), None, 200
        except Exception as e:
            traceback.print_exc()
            return None, None, str(e), 500

    @staticmethod
    async def add_review(
        goal_id: str,
        review_in: GoalReviewUpdate,
        reviewer_id: str,
    ) -> Tuple[Optional[dict], Optional[str], int]:
        try:
            if not ObjectId.is_valid(goal_id):
                return None, "Invalid goal ID", 400

            existing = await goals_collection.find_one(
                {"_id": ObjectId(goal_id), "is_deleted": {"$ne": True}}
            )
            if not existing:
                return None, "Goal not found", 404

            review_status = review_in.review_status.strip().lower()
            if review_status not in ALLOWED_REVIEW_STATUSES:
                return None, "Invalid review_status. Allowed: pending, approved, needs_improvement.", 400

            now = utc_now()
            admin_review = {
                "review_status": review_status,
                "rating": review_in.rating,
                "feedback": review_in.feedback.strip() if review_in.feedback else None,
                "reviewed_by": str(reviewer_id),
                "reviewed_at": now,
            }

            await goals_collection.update_one(
                {"_id": ObjectId(goal_id)},
                {"$set": {"admin_review": admin_review, "updated_at": now}},
            )

            updated = await goals_collection.find_one({"_id": ObjectId(goal_id)})
            enriched = await GoalService._enrich_goals([updated])
            goal_data = enriched[0]

            checkins_raw = await goal_checkins_collection.find(
                {"goal_id": goal_id, "is_deleted": {"$ne": True}}
            ).sort("created_at", -1).to_list(length=None)
            goal_data["checkins"] = normalize(checkins_raw)

            return goal_data, None, 200
        except Exception as e:
            traceback.print_exc()
            return None, str(e), 500

    @staticmethod
    async def delete(goal_id: str) -> Tuple[bool, Optional[str], int]:
        try:
            if not ObjectId.is_valid(goal_id):
                return False, "Invalid goal ID", 400

            now = utc_now()
            res = await goals_collection.update_one(
                {"_id": ObjectId(goal_id), "is_deleted": {"$ne": True}},
                {"$set": {"is_deleted": True, "deleted_at": now, "updated_at": now}},
            )
            if res.matched_count == 0:
                return False, "Goal not found", 404

            await goal_checkins_collection.update_many(
                {"goal_id": goal_id, "is_deleted": {"$ne": True}},
                {"$set": {"is_deleted": True, "deleted_at": now}},
            )
            return True, None, 200
        except Exception as e:
            traceback.print_exc()
            return False, str(e), 500
