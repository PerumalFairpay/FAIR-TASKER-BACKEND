import asyncio
from datetime import datetime
from bson import ObjectId
from app.database import departments_collection

DEPARTMENTS_DATA = [
    {
        "id": "6a197ae421893ae3387845c4",
        "name": "FairPAY Tech Works",
        "parent_id": None,
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:39:16.125000Z",
    },
    {
        "id": "6a197b1521893ae3387845c5",
        "name": "Chief Executive Officer (CEO)",
        "parent_id": "6a197ae421893ae3387845c4",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:40:05.813000Z",
    },
    {
        "id": "6a197b7121893ae3387845c6",
        "name": "Vice President",
        "parent_id": "6a197b1521893ae3387845c5",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:41:37.789000Z",
    },
    {
        "id": "6a197cb421893ae3387845c7",
        "name": "IT Software",
        "parent_id": None,
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:47:00.996000Z",
    },
    {
        "id": "6a197cd021893ae3387845c8",
        "name": "Chief Technology Officer (CTO)",
        "parent_id": "6a197cb421893ae3387845c7",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:47:28.178000Z",
    },
    {
        "id": "6a197d4321893ae3387845c9",
        "name": "IT Director",
        "parent_id": "6a197cd021893ae3387845c8",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:49:23.306000Z",
    },
    {
        "id": "6a197d9421893ae3387845ca",
        "name": "Delivery Head",
        "parent_id": "6a197d4321893ae3387845c9",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:50:44.329000Z",
    },
    {
        "id": "6a197dbe21893ae3387845cb",
        "name": "Senior Architect",
        "parent_id": "6a197d9421893ae3387845ca",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:51:26.045000Z",
    },
    {
        "id": "6a197dce21893ae3387845cc",
        "name": "Senior Technical Lead",
        "parent_id": "6a197dbe21893ae3387845cb",
        "default_shift_id": None,
        "created_at": "2026-05-29T11:51:42.482000Z",
        "updated_at": "2026-05-30T08:51:32.965000Z",
    },
    {
        "id": "6a197e0821893ae3387845cd",
        "name": "Technical Lead",
        "parent_id": "6a197dce21893ae3387845cc",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:52:40.360000Z",
        "updated_at": "2026-05-30T08:51:40.518000Z",
    },
    {
        "id": "6a197e1f21893ae3387845ce",
        "name": "Associate Technical Lead",
        "parent_id": "6a197e0821893ae3387845cd",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:53:03.159000Z",
        "updated_at": "2026-05-30T08:51:49.517000Z",
    },
    {
        "id": "6a197e4a21893ae3387845cf",
        "name": "Senior Software Engineer",
        "parent_id": "6a197e1f21893ae3387845ce",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:53:46.898000Z",
    },
    {
        "id": "6a197e6321893ae3387845d0",
        "name": "Software Engineer",
        "parent_id": "6a197e4a21893ae3387845cf",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:54:11.498000Z",
    },
    {
        "id": "6a197e7021893ae3387845d1",
        "name": "Associate Software Engineer",
        "parent_id": "6a197e6321893ae3387845d0",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:54:24.934000Z",
    },
    {
        "id": "6a197e8b21893ae3387845d2",
        "name": "Junior Software Engineer",
        "parent_id": "6a197e7021893ae3387845d1",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:54:51.084000Z",
    },
    {
        "id": "6a197eab21893ae3387845d3",
        "name": "Software Developer Trainee",
        "parent_id": "6a197e8b21893ae3387845d2",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:55:23.106000Z",
    },
    {
        "id": "6a197ec121893ae3387845d4",
        "name": "Software Intern",
        "parent_id": "6a197eab21893ae3387845d3",
        "default_shift_id": None,
        "created_at": "2026-05-29T11:55:45.484000Z",
    },
    {
        "id": "6a197f2721893ae3387845d5",
        "name": "Chief Finance Officer (CFO)",
        "parent_id": "6a197b7121893ae3387845c6",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:57:27.820000Z",
    },
    {
        "id": "6a197f4021893ae3387845d6",
        "name": "Director of Finance",
        "parent_id": "6a197f2721893ae3387845d5",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:57:52.906000Z",
        "updated_at": "2026-05-29T11:58:39.296000Z",
    },
    {
        "id": "6a197f8921893ae3387845d9",
        "name": "Senior Finance Manager",
        "parent_id": "6a197f4021893ae3387845d6",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:59:05.668000Z",
        "updated_at": "2026-05-29T11:59:36.843000Z",
    },
    {
        "id": "6a197fbb21893ae3387845da",
        "name": "Sales Manager",
        "parent_id": "6a197f8921893ae3387845d9",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T11:59:55.126000Z",
    },
    {
        "id": "6a1981e721893ae3387845dc",
        "name": "Associate Finance Manager",
        "parent_id": "6a197fbb21893ae3387845da",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:09:11.613000Z",
        "updated_at": "2026-05-29T12:09:28.687000Z",
    },
    {
        "id": "6a19822c21893ae3387845dd",
        "name": "Senior Accountant",
        "parent_id": "6a1981e721893ae3387845dc",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:10:20.046000Z",
    },
    {
        "id": "6a19823621893ae3387845de",
        "name": "Accountant",
        "parent_id": "6a19822c21893ae3387845dd",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:10:30.997000Z",
    },
    {
        "id": "6a19824521893ae3387845df",
        "name": "Finance Executive",
        "parent_id": "6a19823621893ae3387845de",
        "default_shift_id": None,
        "created_at": "2026-05-29T12:10:45.872000Z",
    },
    {
        "id": "6a19825521893ae3387845e0",
        "name": "Junior Accountant",
        "parent_id": "6a19824521893ae3387845df",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:11:01.084000Z",
    },
    {
        "id": "6a19826221893ae3387845e1",
        "name": "Finance Intern",
        "parent_id": "6a19825521893ae3387845e0",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:11:14.708000Z",
    },
    {
        "id": "6a19830b21893ae3387845e2",
        "name": "Chief Sales Officer (CSO)",
        "parent_id": "6a50d56e99fc5dd9a4b6050a",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:14:03.634000Z",
        "updated_at": "2026-07-10T11:20:36.571000Z",
    },
    {
        "id": "6a19877a21893ae3387845e3",
        "name": "Sales Head",
        "parent_id": "6a19830b21893ae3387845e2",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:32:58.076000Z",
    },
    {
        "id": "6a19879421893ae3387845e4",
        "name": "Senior Sales Manager",
        "parent_id": "6a19877a21893ae3387845e3",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:33:24.664000Z",
    },
    {
        "id": "6a19879e21893ae3387845e5",
        "name": "Sales Manager",
        "parent_id": "6a19879421893ae3387845e4",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:33:34.880000Z",
        "updated_at": "2026-05-29T12:33:53.332000Z",
    },
    {
        "id": "6a1987bc21893ae3387845e6",
        "name": "Associate Sales Manager",
        "parent_id": "6a19879e21893ae3387845e5",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:34:04.739000Z",
    },
    {
        "id": "6a1987df21893ae3387845e7",
        "name": "Sales Team Lead",
        "parent_id": "6a1987bc21893ae3387845e6",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:34:39.868000Z",
    },
    {
        "id": "6a1987ed21893ae3387845e8",
        "name": "Senior Sales Executive",
        "parent_id": "6a1987df21893ae3387845e7",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:34:53.435000Z",
    },
    {
        "id": "6a1987ff21893ae3387845e9",
        "name": "Sales Executive",
        "parent_id": "6a1987ed21893ae3387845e8",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:35:11.864000Z",
    },
    {
        "id": "6a19880b21893ae3387845ea",
        "name": "Sales Associate",
        "parent_id": "6a1987ff21893ae3387845e9",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:35:23.809000Z",
    },
    {
        "id": "6a19881921893ae3387845eb",
        "name": "Sales Intern",
        "parent_id": "6a19880b21893ae3387845ea",
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-05-29T12:35:37.195000Z",
        "updated_at": "2026-05-29T12:35:44.363000Z",
    },
    {
        "id": "6a2beba3e64007420a204852",
        "name": "Operations",
        "parent_id": None,
        "default_shift_id": "6a1ae800cdb2f6c7ae7845bf",
        "created_at": "2026-06-12T11:21:07.793000Z",
    },
    {
        "id": "6a2bebb4e64007420a204853",
        "name": "Operations Head",
        "parent_id": "6a2beba3e64007420a204852",
        "default_shift_id": "6a1ae800cdb2f6c7ae7845bf",
        "created_at": "2026-06-12T11:21:24.829000Z",
    },
    {
        "id": "6a2bebd1e64007420a204854",
        "name": "Senior Operations Manager",
        "parent_id": "6a2bebb4e64007420a204853",
        "default_shift_id": "6a1ae800cdb2f6c7ae7845bf",
        "created_at": "2026-06-12T11:21:53.938000Z",
    },
    {
        "id": "6a2bebeee64007420a204855",
        "name": "Operations Manager",
        "parent_id": "6a2bebd1e64007420a204854",
        "default_shift_id": "6a1ae800cdb2f6c7ae7845bf",
        "created_at": "2026-06-12T11:22:22.381000Z",
    },
    {
        "id": "6a2bec01e64007420a204856",
        "name": "Associate Operation Manager ",
        "parent_id": "6a2bebeee64007420a204855",
        "default_shift_id": "6a1ae800cdb2f6c7ae7845bf",
        "created_at": "2026-06-12T11:22:41.635000Z",
    },
    {
        "id": "6a2bec2fe64007420a204857",
        "name": "Team Lead",
        "parent_id": "6a2bec01e64007420a204856",
        "default_shift_id": "6a1ae800cdb2f6c7ae7845bf",
        "created_at": "2026-06-12T11:23:27.284000Z",
    },
    {
        "id": "6a2bec3ce64007420a204858",
        "name": "Assocaite Team Lead",
        "parent_id": "6a2bec2fe64007420a204857",
        "default_shift_id": "6a1ae800cdb2f6c7ae7845bf",
        "created_at": "2026-06-12T11:23:40.580000Z",
    },
    {
        "id": "6a2bec67e64007420a204859",
        "name": "Senior Customer Support Executive",
        "parent_id": "6a2bec3ce64007420a204858",
        "default_shift_id": "6a1ae800cdb2f6c7ae7845bf",
        "created_at": "2026-06-12T11:24:23.244000Z",
    },
    {
        "id": "6a2bec76e64007420a20485a",
        "name": "Customer Support Executive",
        "parent_id": "6a2bec67e64007420a204859",
        "default_shift_id": "6a1ae800cdb2f6c7ae7845bf",
        "created_at": "2026-06-12T11:24:38.192000Z",
        "updated_at": "2026-06-12T11:25:40.840000Z",
    },
    {
        "id": "6a2bec7de64007420a20485b",
        "name": "Customer Support Trainee",
        "parent_id": "6a2bec76e64007420a20485a",
        "default_shift_id": "6a1ae800cdb2f6c7ae7845bf",
        "created_at": "2026-06-12T11:24:45.975000Z",
        "updated_at": "2026-06-12T11:25:33.110000Z",
    },
    {
        "id": "6a50d48099fc5dd9a4b604fc",
        "name": "Digital Marketing Executive",
        "parent_id": "6a1987df21893ae3387845e7",
        "default_shift_id": "6a1ae800cdb2f6c7ae7845bf",
        "created_at": "2026-07-10T11:16:16.082000Z",
    },
    {
        "id": "6a50d56e99fc5dd9a4b6050a",
        "name": "Sales",
        "parent_id": None,
        "default_shift_id": "6a0ef6f021893ae3387845bf",
        "created_at": "2026-07-10T11:20:14.456000Z",
        "updated_at": "2026-07-10T11:21:16.417000Z",
    },
]


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


async def seed_departments():
    inserted = 0
    updated = 0

    for item in DEPARTMENTS_DATA:
        oid = ObjectId(item["id"])
        doc = {
            "name": item["name"],
            "parent_id": item["parent_id"],
            "default_shift_id": item["default_shift_id"],
            "created_at": _parse_dt(item["created_at"]),
            "is_deleted": False,
        }
        if "updated_at" in item:
            doc["updated_at"] = _parse_dt(item["updated_at"])

        result = await departments_collection.update_one(
            {"_id": oid},
            {"$set": doc},
            upsert=True,
        )
        if result.upserted_id:
            inserted += 1
        else:
            updated += 1

    print(f"Departments seeded: {inserted} inserted, {updated} updated (total {len(DEPARTMENTS_DATA)}).")


if __name__ == "__main__":
    asyncio.run(seed_departments())
