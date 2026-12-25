from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime, timedelta
from bson import ObjectId
from app.database import shifts_collection
from app.models import ShiftCreate, ShiftUpdate
from app.utils import normalize
import traceback


def _calculate_shift_duration(start_time: str, end_time: str) -> float:
    try:
        s_start = datetime.strptime(start_time, "%H:%M")
        s_end = datetime.strptime(end_time, "%H:%M")
        if s_end < s_start:
            s_end += timedelta(days=1)
        return round((s_end - s_start).total_seconds() / 3600, 2)
    except Exception:
        return 9.00


def _calculate_total_break_duration(breaks: Optional[List[dict]]) -> int:
    total_minutes = 0
    for b in breaks or []:
        start_time = b.get("start_time")
        end_time = b.get("end_time")
        if not start_time or not end_time:
            b["duration_minutes"] = 0
            continue
        try:
            b_start = datetime.strptime(start_time, "%H:%M")
            b_end = datetime.strptime(end_time, "%H:%M")
            if b_end < b_start:
                b_end += timedelta(days=1)
            mins = int((b_end - b_start).total_seconds() // 60)
            b["duration_minutes"] = mins
            total_minutes += mins
        except Exception:
            b["duration_minutes"] = 0
            continue
    return total_minutes


class ShiftService:

    @staticmethod
    async def create(shift_in: ShiftCreate) -> Tuple[Optional[dict], Optional[str]]:
        try:
            data = shift_in.dict()
            if data.get("shift_duration") is None:
                data["shift_duration"] = _calculate_shift_duration(data["start_time"], data["end_time"])
            data["total_break_duration"] = _calculate_total_break_duration(data.get("breaks"))
            data["is_deleted"] = False
            data["deleted_at"] = None
            data["created_at"] = datetime.utcnow()
            result = await shifts_collection.insert_one(data)
            data["id"] = str(result.inserted_id)
            return normalize(data), None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def list(page: int = 1, limit: int = 10) -> Tuple[Optional[List[dict]], Optional[dict], Optional[str]]:
        try:
            query = {"is_deleted": {"$ne": True}}
            total_items = await shifts_collection.count_documents(query)
            skip = (page - 1) * limit
            shifts = await shifts_collection.find(query).skip(skip).limit(limit).to_list(length=limit)

            total_pages = (total_items + limit - 1) // limit if limit > 0 else 0
            meta = {
                "current_page": page,
                "total_pages": total_pages,
                "total_items": total_items,
                "limit": limit
            }

            return [normalize(s) for s in shifts], meta, None
        except Exception as e:
            traceback.print_exc()
            return None, None, str(e)

    @staticmethod
    async def get(shift_id: str) -> Tuple[Optional[dict], Optional[str]]:
        try:
            if not ObjectId.is_valid(shift_id):
                return None, "Invalid shift ID"

            shift = await shifts_collection.find_one({
                "_id": ObjectId(shift_id),
                "is_deleted": {"$ne": True}
            })
            if not shift:
                return None, "Shift not found"

            return normalize(shift), None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def update(shift_id: str, shift_in: ShiftUpdate) -> Tuple[Optional[dict], Optional[str]]:
        try:
            if not ObjectId.is_valid(shift_id):
                return None, "Invalid shift ID"

            update_data = {k: v for k, v in shift_in.dict().items() if v is not None}
            if update_data:
                if ("start_time" in update_data or "end_time" in update_data) and "shift_duration" not in update_data:
                    existing, _ = await ShiftService.get(shift_id)
                    if existing:
                        s_time = update_data.get("start_time", existing.get("start_time", "09:00"))
                        e_time = update_data.get("end_time", existing.get("end_time", "18:00"))
                        update_data["shift_duration"] = _calculate_shift_duration(s_time, e_time)
                if "breaks" in update_data:
                    update_data["total_break_duration"] = _calculate_total_break_duration(update_data.get("breaks"))
                update_data["updated_at"] = datetime.utcnow()
                result = await shifts_collection.update_one(
                    {"_id": ObjectId(shift_id), "is_deleted": {"$ne": True}},
                    {"$set": update_data}
                )
                if result.matched_count == 0:
                    return None, "Shift not found"

            return await ShiftService.get(shift_id)
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def delete(shift_id: str) -> Tuple[bool, Optional[str]]:
        try:
            if not ObjectId.is_valid(shift_id):
                return False, "Invalid shift ID"

            result = await shifts_collection.update_one(
                {"_id": ObjectId(shift_id), "is_deleted": {"$ne": True}},
                {"$set": {"is_deleted": True, "deleted_at": datetime.utcnow()}}
            )
            if result.matched_count == 0:
                return False, "Shift not found"

            return True, None
        except Exception as e:
            traceback.print_exc()
            return False, str(e)
