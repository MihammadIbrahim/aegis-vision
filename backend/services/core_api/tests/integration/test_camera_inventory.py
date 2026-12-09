"""Camera inventory, location-based Camera IDs, Assign / Unassign / Reassign and the assignment history (migration
0034, decision D-029), through the real API and database:

* registration: MAC normalized and unique per campus (422 / 409), UNASSIGNED, no Camera ID, no AI module;
* Generate ID: indoor, outdoor perimeter and no-floor / no-area fallbacks; monotonic numbers, never handed out twice
  (also when requested at the same moment), never reused after Unassign or Reassign;
* Assign: atomic, history, audit, every AI module off; refusals for a wrong, ungenerated, used or malformed ID;
* search by MAC address (any separator / case) and by Camera ID, the status filter;
* Unassign: Camera ID and location archived, every AI module switched off (also the worker's), the UUID, alerts and
  their location kept; no AI opt-in while UNASSIGNED;
* Reassign: new Camera ID, the old one archived, a new AI opt-in needed;
* history and permissions: Admins and Supervisors of the campus only, 403 for Guards and the Super Admin, kept after
  the camera is removed; Row-Level Security of the new tables; erasure with the campus."""

# ruff: noqa: F811  (imported fixtures are used as test parameters)

import asyncio
import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import DBAPIError

from tests.conftest import platform_auth_header, run_as
from tests.fakes import FakeEmailSender
from tests.integration.test_alert_operations import SERVICE, ops_client  # noqa: F401
from tests.integration.test_alerts import new_alert, site  # noqa: F401  (site is a fixture)
from tests.integration.test_locations import area, building, floor
from tests.integration.test_ownership_and_deletion import (
    OTHER_PASSWORD,
    delete_account,
    headers,
    one,
    ucp,  # noqa: F401
)

API = "/api/v1"
NONE = dict.fromkeys(("human_detection", "person_reid", "weapon_detection", "fight_detection", "face_recognition"),
                     False)  # fmt: skip
MAC = "A4:14:37:2B:9C:01"


async def call(client: AsyncClient, user: dict[str, Any], method: str, path: str = "", body: Any = None):  # type: ignore[no-untyped-def]
    return await client.request(method, f"{API}/cameras{path}", json=body, headers=headers(user))


async def ok(client: AsyncClient, user: dict[str, Any], method: str, path: str = "", body: Any = None) -> Any:
    response = await call(client, user, method, path, body)
    assert response.status_code in (200, 201, 204), (method, path, response.text)
    return response.json() if response.content else None


def refused(response: Any, status: int, code: str | None) -> None:
    """The status and error code (None: an answer without a code, like "Camera not found.")."""
    assert response.status_code == status and response.json().get("code") == code, response.text


async def register(client: AsyncClient, user: dict[str, Any], mac: str, name: str | None = None, **extra: Any) -> Any:
    body: dict[str, Any] = {"mac_address": mac, "connection_type": "RTSP", "stream_url": f"rtsp://10.7.0.{mac[-2:]}/s"}
    if name is not None:
        body["display_name"] = name
    return await ok(client, user, "POST", "", {**body, **extra})


async def generate(client: AsyncClient, user: dict[str, Any], place: dict[str, str]) -> str:
    return str((await ok(client, user, "POST", "/generate-id", place))["camera_code"])


async def assign(client: AsyncClient, user: dict[str, Any], camera: str, place: dict[str, str], action: str = "assign"):  # type: ignore[no-untyped-def]
    code = await generate(client, user, place)
    return await call(client, user, "POST", f"/{camera}/{action}", {"location": place, "camera_code": code})


def stored_ai(owner_query, camera: Any) -> dict[str, bool]:
    row = owner_query(
        "SELECT human_detection, person_reid, weapon_detection, fight_detection, face_recognition "
        "FROM camera_ai_settings WHERE camera_id = %(c)s",
        {"c": camera},
    )
    return dict(zip(NONE, row[0], strict=True)) if row else {}


async def worker_modules(client: AsyncClient, camera: Any) -> list[str]:
    response = await client.get(f"{API}/internal/cameras/{camera}/ai-config", headers=SERVICE)
    assert response.status_code == 200, response.text
    found: list[str] = response.json()["modules"]
    return found


def audits(owner_query, action: str) -> list[dict[str, Any]]:
    rows = owner_query(
        "SELECT metadata FROM organization_audit_logs WHERE action = %(a)s ORDER BY occurred_at", {"a": action}
    )
    return [m if isinstance(m, dict) else json.loads(m) for (m,) in rows]


@pytest.fixture
async def places(ops_client: AsyncClient, site: dict[str, Any]) -> dict[str, Any]:
    """Main Campus, besides the ``site`` places: "Senate" (indoor) with "Second Floor" (level 2) and its "Basement
    Parking" area, and the outdoor "Perimeter" with its "Main Gate" area. Campus B: "B Block"."""
    a, b = site["a"], site["b"]
    senate = await building(ops_client, a, "Senate")
    second = await floor(ops_client, a, senate, "Second Floor", 2)
    parking = await area(ops_client, a, senate, "Basement Parking", floor_id=second)
    perimeter = await building(ops_client, a, "Perimeter", "OUTDOOR_PERIMETER")
    gate = await area(ops_client, a, perimeter, "Main Gate")
    b_block = await building(ops_client, b, "Campus B Block")
    return {
        **site,
        "parking": {"building_id": senate, "floor_id": second, "area_id": parking},
        "second": {"building_id": senate, "floor_id": second},
        "senate": {"building_id": senate},
        "gate_mg": {"building_id": perimeter, "area_id": gate},
        "perimeter": {"building_id": perimeter},
        "b_block": {"building_id": b_block},
        "ids": {"senate": senate, "second": second, "parking": parking, "perimeter": perimeter, "gate": gate},
    }


# --- Step 1: inventory registration -------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["a", "sa"])
async def test_registration_normalizes_the_mac_and_starts_unassigned_with_no_ai(
    who: str, ops_client: AsyncClient, places: dict[str, Any], owner_query
) -> None:
    client, user = ops_client, places[who]
    created = await register(client, user, "a4-14-37-2b-9c-01")  # dashes, lower case, no display name
    assert created["mac_address"] == MAC and created["display_name"] == f"Camera {MAC}"
    assert (created["assignment_status"], created["camera_code"], created["location"]) == ("UNASSIGNED", None, None)
    assert created["ai_modules"] == [] and created["ai_effective_modules"] == []
    assert stored_ai(owner_query, created["id"]) == NONE and await worker_modules(client, created["id"]) == []

    # Unique per campus, whatever the separator or case; another campus may use the same address.
    for typed in ("A4:14:37:2B:9C:01", "a4:14:37:2b:9c:01", "A4-14-37-2B-9C-01"):
        refused(await call(client, user, "POST", "", {
            "mac_address": typed, "connection_type": "RTSP", "stream_url": "rtsp://10.7.1.1/s"}),
            409, "CAMERA_MAC_TAKEN")  # fmt: skip
    other_campus = await register(client, places["b"], "A4-14-37-2B-9C-01", "B Camera")
    assert other_campus["mac_address"] == MAC

    for typed in ("A4:14:37:2B:9C", "A4:14-37:2B:9C:01", "A4143 72B9C01", "ZZ:14:37:2B:9C:01", ""):
        refused(await call(client, user, "POST", "", {
            "mac_address": typed, "connection_type": "RTSP", "stream_url": "rtsp://10.7.1.2/s"}),
            422, "INVALID_MAC_ADDRESS")  # fmt: skip
    missing = await call(client, user, "POST", "", {"connection_type": "ONVIF", "stream_url": "http://10.7.1.3/o"})
    assert missing.status_code == 422

    # The details edit can correct the MAC address (normalized, still unique); leaving it out keeps it.
    named = await register(client, user, "02:00:00:00:00:10", "Spare", connection_type="ONVIF",
                           stream_url="http://10.7.1.4/onvif")  # fmt: skip
    assert named["display_name"] == "Spare" and named["connection_type"] == "ONVIF"
    edit = {"display_name": "Spare", "connection_type": "ONVIF", "stream_url": "http://10.7.1.4/onvif"}
    refused(await call(client, user, "PUT", f"/{named['id']}", {**edit, "mac_address": "a4-14-37-2b-9c-01"}),
            409, "CAMERA_MAC_TAKEN")  # fmt: skip
    fixed = await ok(client, user, "PUT", f"/{named['id']}", {**edit, "mac_address": "02-00-00-00-00-1f"})
    assert fixed["mac_address"] == "02:00:00:00:00:1F"
    assert (await ok(client, user, "PUT", f"/{named['id']}", edit))["mac_address"] == "02:00:00:00:00:1F"

    [record, *_] = [r for r in audits(owner_query, "CAMERA_CREATED") if r["mac_address"] == MAC]
    assert record["assignment_status"] == "UNASSIGNED" and record["camera_code"] is None
    assert "10.7.0" not in json.dumps(audits(owner_query, "CAMERA_CREATED"))  # never the stream address


# --- Step 2: Generate ID ------------------------------------------------------------------------------------------


async def test_generate_id_covers_every_level_and_never_hands_out_a_number_twice(
    ops_client: AsyncClient, places: dict[str, Any], owner_query
) -> None:
    client, a, sa = ops_client, places["a"], places["sa"]
    assert await generate(client, a, places["parking"]) == "SEN-F02-BP-001"  # indoor
    assert await generate(client, sa, places["parking"]) == "SEN-F02-BP-002"  # every click takes a new number
    assert await generate(client, a, places["gate_mg"]) == "PER-OUT-MG-001"  # outdoor perimeter, no floor
    assert await generate(client, a, places["second"]) == "SEN-F02-GEN-001"  # a floor, no area
    assert await generate(client, a, places["senate"]) == "SEN-ALL-GEN-001"  # the building only
    assert await generate(client, a, places["perimeter"]) == "PER-OUT-GEN-001"  # the perimeter only
    # Five people clicking at once get five different numbers.
    burst = await asyncio.gather(*(generate(client, sa, places["parking"]) for _ in range(5)))
    assert sorted(burst) == [f"SEN-F02-BP-00{n}" for n in range(3, 8)]
    assert one(owner_query, "SELECT last_value FROM camera_code_sequences WHERE prefix = 'SEN-F02-BP'") == 7
    # Locations from another campus, or a floor that is not on the building, give nothing.
    refused(await call(client, a, "POST", "/generate-id", places["b_block"]), 404, "LOCATION_NOT_FOUND")
    bad = {"building_id": places["ids"]["perimeter"], "floor_id": places["ids"]["second"]}
    refused(await call(client, a, "POST", "/generate-id", bad), 422, "INVALID_LOCATION")


# --- Step 3: Assign ---------------------------------------------------------------------------------------------


async def test_assign_binds_location_and_camera_id_atomically_with_every_ai_module_off(
    ops_client: AsyncClient, places: dict[str, Any], owner_query
) -> None:
    client, sa = ops_client, places["sa"]
    camera = await register(client, sa, MAC, "Parking Cam")
    code = await generate(client, sa, places["parking"])
    assigned = await ok(client, sa, "POST", f"/{camera['id']}/assign",
                        {"location": places["parking"], "camera_code": code.lower()})  # pasted in lower case
    assert (assigned["id"], assigned["assignment_status"], assigned["camera_code"]) == (
        camera["id"], "ASSIGNED", "SEN-F02-BP-001")  # fmt: skip
    assert (assigned["location"]["building_name"], assigned["location"]["floor_name"],
            assigned["location"]["area_name"]) == ("Senate", "Second Floor", "Basement Parking")  # fmt: skip
    assert assigned["environment"] == "INDOOR" and assigned["ai_modules"] == []
    assert stored_ai(owner_query, camera["id"]) == NONE and await worker_modules(client, camera["id"]) == []

    [entry] = await ok(client, sa, "GET", f"/{camera['id']}/history")
    assert (entry["action"], entry["camera_code"], entry["mac_address"]) == ("ASSIGNED", "SEN-F02-BP-001", MAC)
    ids = places["ids"]
    assert (entry["building_id"], entry["floor_id"], entry["area_id"]) == (ids["senate"], ids["second"], ids["parking"])
    assert entry["location"] == "Senate › Second Floor › Basement Parking"
    assert (entry["acted_by_name"], entry["acted_by_role"], entry["previous_camera_code"]) == (
        "Sana A", "SUPERVISOR", None)  # fmt: skip
    [record] = [r for r in audits(owner_query, "CAMERA_ASSIGNED") if r["mac_address"] == MAC]
    assert record == {"name": "Parking Cam", "mac_address": MAC, "camera_code": "SEN-F02-BP-001",
                      "location": "Senate › Second Floor › Basement Parking", "ai_modules": []}  # fmt: skip

    refused(await assign(client, sa, camera["id"], places["gate_mg"]), 409, "CAMERA_ALREADY_ASSIGNED")

    # A second camera: the ID must be generated, for this place, and never used before. Nothing changes otherwise.
    other = await register(client, sa, "02:00:00:00:00:20", "Other")
    path = f"/{other['id']}/assign"
    gate_code = await generate(client, sa, places["gate_mg"])
    for body, status, code_ in [
        ({"location": places["parking"], "camera_code": gate_code}, 409, "CAMERA_CODE_LOCATION_MISMATCH"),
        ({"location": places["parking"], "camera_code": "SEN-F02-BP-999"}, 409, "CAMERA_CODE_NOT_GENERATED"),
        ({"location": places["parking"], "camera_code": "SEN-F02-BP-0001"}, 409, "CAMERA_CODE_NOT_GENERATED"),
        ({"location": places["parking"], "camera_code": "SEN-F02-BP-001"}, 409, "CAMERA_CODE_ALREADY_USED"),
        ({"location": places["parking"], "camera_code": "not an id"}, 422, "INVALID_CAMERA_CODE"),
        ({"location": places["b_block"], "camera_code": gate_code}, 404, "LOCATION_NOT_FOUND"),
    ]:
        refused(await call(client, sa, "POST", path, body), status, code_)
    unknown = await call(
        client, sa, "POST", f"/{uuid4()}/assign", {"location": places["gate_mg"], "camera_code": gate_code}
    )
    refused(unknown, 404, None)
    assert one(owner_query, "SELECT assignment_status FROM cameras WHERE id = %(c)s", c=other["id"]) == "UNASSIGNED"
    assert await ok(client, sa, "GET", f"/{other['id']}/history") == []
    moved = await ok(client, sa, "POST", path, {"location": places["gate_mg"], "camera_code": gate_code})
    # PER-OUT-MG-001 went to the refused Assign above: every Generate ID takes a number, never handed out again.
    assert moved["camera_code"] == gate_code == "PER-OUT-MG-002" and moved["environment"] == "OUTDOOR"


# --- Step 4: search and filters ---------------------------------------------------------------------------------


async def test_search_by_mac_address_or_camera_id_and_filter_by_status_and_place(
    ops_client: AsyncClient, places: dict[str, Any]
) -> None:
    client, a = ops_client, places["a"]
    parking = await register(client, a, MAC, "Parking Cam")
    await ok(client, a, "POST", f"/{parking['id']}/assign",
             {"location": places["parking"], "camera_code": await generate(client, a, places["parking"])})  # fmt: skip
    await register(client, a, "A4:14:37:2B:9C:02", "Spare Cam")

    async def names(query: str) -> list[str]:
        return sorted(c["display_name"] for c in await ok(client, a, "GET", query))

    assert await names("?q=a4-14-37-2b-9c-01") == ["Parking Cam"]  # dashes and lower case
    assert await names("?q=A4:14:37:2B:9C:02") == ["Spare Cam"]
    assert await names("?q=a4-14-37") == ["Parking Cam", "Spare Cam"]  # part of an address
    assert await names("?q=sen-f02-bp-001") == ["Parking Cam"]  # the Camera ID, any case
    assert await names("?q=SEN-F02") == ["Parking Cam"]
    assert await names("?q=10.7.0.02") == ["Spare Cam"]  # stream address
    assert await names("?q=spare") == ["Spare Cam"]
    assert await names("?assignment_status=UNASSIGNED") == ["Spare Cam"]
    assert await names("?assignment_status=ASSIGNED") == ["Gate", "Parking Cam"]  # "Gate": the site's Lobby camera
    assert await names("?assignment_status=ALL&q=a4-14-37") == ["Parking Cam", "Spare Cam"]
    assert await names(f"?assignment_status=ASSIGNED&floor_id={places['ids']['second']}") == ["Parking Cam"]
    assert await names(f"?area_id={places['ids']['parking']}&q=a4-14") == ["Parking Cam"]
    assert (await call(client, a, "GET", "?assignment_status=LOST")).status_code == 422


# --- Step 5: Unassign ---------------------------------------------------------------------------------------------


async def test_unassign_archives_the_id_and_switches_every_ai_module_off_keeping_the_alerts(
    ops_client: AsyncClient, places: dict[str, Any], owner_query
) -> None:
    client, a, sa = ops_client, places["a"], places["sa"]
    camera = await register(client, a, MAC, "Parking Cam")
    cam = camera["id"]
    await ok(client, a, "POST", f"/{cam}/assign",
             {"location": places["parking"], "camera_code": await generate(client, a, places["parking"])})  # fmt: skip
    edit = {"display_name": "Parking Cam", "connection_type": "RTSP", "stream_url": camera["stream_url"]}
    opted = await ok(client, a, "PUT", f"/{cam}", {**edit, "ai_modules": {"weapon_detection": True}})
    assert opted["ai_modules"] == ["weapon_detection"] and await worker_modules(client, cam) == ["weapon_detection"]
    alert_id = await new_alert(client, UUID(cam))
    alert_before = (await client.get(f"{API}/alerts/{alert_id}", headers=headers(a))).json()

    unassigned = await ok(client, sa, "POST", f"/{cam}/unassign")
    assert (unassigned["id"], unassigned["assignment_status"], unassigned["camera_code"]) == (cam, "UNASSIGNED", None)
    assert unassigned["location"] is None and unassigned["environment"] is None
    assert unassigned["mac_address"] == MAC and unassigned["ai_modules"] == []
    assert stored_ai(owner_query, cam) == NONE and await worker_modules(client, cam) == []

    newest, first = await ok(client, a, "GET", f"/{cam}/history")
    assert (newest["action"], newest["camera_code"], newest["location"], newest["acted_by_role"]) == (
        "UNASSIGNED", "SEN-F02-BP-001", "Senate › Second Floor › Basement Parking", "SUPERVISOR")  # fmt: skip
    assert newest["area_id"] == places["ids"]["parking"] and first["action"] == "ASSIGNED"
    [record] = [r for r in audits(owner_query, "CAMERA_UNASSIGNED") if r["mac_address"] == MAC]
    assert record == {"name": "Parking Cam", "mac_address": MAC, "previous_camera_code": "SEN-F02-BP-001",
                      "previous_location": "Senate › Second Floor › Basement Parking",
                      "ai_modules_switched_off": ["weapon_detection"]}  # fmt: skip
    assert any(r["changed"] == {"weapon_detection": False} for r in audits(owner_query, "CAMERA_AI_SETTINGS_UPDATED"))

    # The UUID, the alert and the alert's location stay exactly as they were.
    alert_after = (await client.get(f"{API}/alerts/{alert_id}", headers=headers(a))).json()
    assert alert_after["camera_id"] == cam and alert_after["location"] == alert_before["location"]
    assert one(owner_query, "SELECT camera_id FROM alerts WHERE id = %(a)s", a=alert_id) == UUID(cam)

    # Unassigned: nothing can be switched on (with the details, one camera, bulk); switching off is fine.
    refused(await call(client, a, "PUT", f"/{cam}", {**edit, "ai_modules": {"weapon_detection": True}}),
            409, "CAMERA_NOT_ASSIGNED")  # fmt: skip
    switched_off = await ok(client, a, "PUT", f"/{cam}", {**edit, "ai_modules": {"weapon_detection": False}})
    assert switched_off["ai_modules"] == []
    single = await client.put(f"{API}/ai-configuration/cameras/{cam}", headers=headers(a),
                              json={**NONE, "weapon_detection": True, "current_password": a["password"]})  # fmt: skip
    refused(single, 409, "CAMERA_NOT_ASSIGNED")
    bulk = await client.put(f"{API}/ai-configuration/cameras/bulk", headers=headers(sa),
                            json={"camera_ids": [cam], "mode": "ADD", "modules": {"person_reid": True},
                                  "current_password": OTHER_PASSWORD})  # fmt: skip
    refused(bulk, 409, "CAMERA_NOT_ASSIGNED")
    assert stored_ai(owner_query, cam) == NONE

    refused(await call(client, a, "POST", f"/{cam}/unassign"), 409, "CAMERA_NOT_ASSIGNED")
    refused(await call(client, a, "POST", f"/{cam}/reassign",
                       {"location": places["gate_mg"], "camera_code": await generate(client, a, places["gate_mg"])}),
            409, "CAMERA_NOT_ASSIGNED")  # fmt: skip
    # The archived ID is never reused: assigning it again is refused, and the next one is a new number.
    refused(await call(client, a, "POST", f"/{cam}/assign",
                       {"location": places["parking"], "camera_code": "SEN-F02-BP-001"}),
            409, "CAMERA_CODE_ALREADY_USED")  # fmt: skip
    again = await assign(client, a, cam, places["parking"])
    assert again.status_code == 200 and again.json()["camera_code"] == "SEN-F02-BP-002"
    assert again.json()["ai_modules"] == []  # a new assignment needs a new opt-in


# --- Step 6: Reassign ---------------------------------------------------------------------------------------------


async def test_reassign_gives_a_new_id_archives_the_old_one_and_needs_a_new_ai_opt_in(
    ops_client: AsyncClient, places: dict[str, Any], owner_query
) -> None:
    client, a, sa = ops_client, places["a"], places["sa"]
    camera = await register(client, sa, MAC, "Moving Cam")
    cam = camera["id"]
    await ok(client, sa, "POST", f"/{cam}/assign",
             {"location": places["parking"], "camera_code": await generate(client, sa, places["parking"])})  # fmt: skip
    edit = {"display_name": "Moving Cam", "connection_type": "RTSP", "stream_url": camera["stream_url"]}
    await ok(client, sa, "PUT", f"/{cam}", {**edit, "ai_modules": {"weapon_detection": True, "person_reid": True}})

    parking_code = await generate(client, sa, places["parking"])
    refused(await call(client, sa, "POST", f"/{cam}/reassign", {"location": places["gate_mg"],
                                                                "camera_code": parking_code}),
            409, "CAMERA_CODE_LOCATION_MISMATCH")  # fmt: skip
    moved = (await assign(client, sa, cam, places["gate_mg"], "reassign")).json()
    assert (moved["id"], moved["assignment_status"], moved["camera_code"]) == (cam, "ASSIGNED", "PER-OUT-MG-001")
    assert moved["environment"] == "OUTDOOR" and moved["location"]["area_name"] == "Main Gate"
    assert moved["ai_modules"] == [] and stored_ai(owner_query, cam) == NONE
    assert await worker_modules(client, cam) == []

    newest, first = await ok(client, a, "GET", f"/{cam}/history")
    ids = places["ids"]
    assert (newest["action"], newest["camera_code"], newest["location"]) == (
        "REASSIGNED", "PER-OUT-MG-001", "Perimeter › Main Gate")  # fmt: skip
    assert (newest["building_id"], newest["floor_id"], newest["area_id"]) == (ids["perimeter"], None, ids["gate"])
    assert (newest["previous_camera_code"], newest["previous_location"]) == (
        "SEN-F02-BP-001", "Senate › Second Floor › Basement Parking")  # fmt: skip
    assert (newest["previous_building_id"], newest["previous_floor_id"], newest["previous_area_id"]) == (
        ids["senate"], ids["second"], ids["parking"])  # fmt: skip
    assert first["action"] == "ASSIGNED" and first["camera_code"] == "SEN-F02-BP-001"
    [record] = [r for r in audits(owner_query, "CAMERA_REASSIGNED") if r["mac_address"] == MAC]
    assert record == {"name": "Moving Cam", "mac_address": MAC, "previous_camera_code": "SEN-F02-BP-001",
                      "previous_location": "Senate › Second Floor › Basement Parking",
                      "camera_code": "PER-OUT-MG-001", "location": "Perimeter › Main Gate",
                      "ai_modules_switched_off": ["person_reid", "weapon_detection"]}  # fmt: skip

    # The new location needs an explicit opt-in, which now works again.
    opted = await ok(client, a, "PUT", f"/{cam}", {**edit, "ai_modules": {"human_detection": True}})
    assert opted["ai_modules"] == ["human_detection"]
    # Reassigning again archives PER-OUT-MG-001; the old IDs stay traceable to the same MAC address.
    await ok(client, a, "POST", f"/{cam}/reassign",
             {"location": places["parking"], "camera_code": await generate(client, a, places["parking"])})  # fmt: skip
    history = await ok(client, a, "GET", f"/{cam}/history")
    assert [h["camera_code"] for h in history] == ["SEN-F02-BP-003", "PER-OUT-MG-001", "SEN-F02-BP-001"]
    assert {h["mac_address"] for h in history} == {MAC}


# --- History and permissions --------------------------------------------------------------------------------------


async def test_history_is_for_admins_and_supervisors_of_the_campus_and_outlives_the_camera(
    ops_client: AsyncClient, places: dict[str, Any], owner_query, super_admin: UUID
) -> None:
    client, a, sa = ops_client, places["a"], places["sa"]
    camera = await register(client, a, MAC, "Short-lived")
    cam = camera["id"]
    await ok(client, a, "POST", f"/{cam}/assign",
             {"location": places["senate"], "camera_code": await generate(client, a, places["senate"])})  # fmt: skip
    await ok(client, a, "POST", f"/{cam}/unassign")
    assert len(await ok(client, sa, "GET", f"/{cam}/history")) == 2

    for intruder in (places["b"], places["sb"]):
        refused(await call(client, intruder, "GET", f"/{cam}/history"), 404, None)
    assert (await call(client, places["ga"], "GET", f"/{cam}/history")).status_code == 403
    sa_token = platform_auth_header(super_admin)
    for method, path, body in [
        ("GET", f"/{cam}/history", None),
        ("POST", "/generate-id", places["senate"]),
        ("POST", f"/{cam}/assign", {"location": places["senate"], "camera_code": "SEN-ALL-GEN-002"}),
        ("POST", f"/{cam}/unassign", None),
        ("POST", f"/{cam}/reassign", {"location": places["senate"], "camera_code": "SEN-ALL-GEN-002"}),
        ("POST", "", {"mac_address": "02:00:00:00:00:99", "connection_type": "RTSP", "stream_url": "rtsp://1.2.3.4/"}),
    ]:
        response = await client.request(method, f"{API}/cameras{path}", json=body, headers=sa_token)
        assert response.status_code == 403 and response.json()["code"] == "SUPER_ADMIN_NOT_ALLOWED", path
    # Supervisors still cannot create buildings or perimeters (D-010).
    for kind in ("INDOOR", "OUTDOOR_PERIMETER"):
        response = await client.post(f"{API}/locations/buildings", json={"name": f"Sup {kind}", "kind": kind},
                                     headers=headers(sa))  # fmt: skip
        assert response.status_code == 403 and response.json()["code"] == "ADMIN_ONLY"

    # Removing the camera record keeps its history (the IDs stay traceable to the MAC address).
    await ok(client, a, "DELETE", f"/{cam}")
    history = await ok(client, sa, "GET", f"/{cam}/history")
    assert [(h["action"], h["camera_code"], h["mac_address"]) for h in history] == [
        ("UNASSIGNED", "SEN-ALL-GEN-001", MAC), ("ASSIGNED", "SEN-ALL-GEN-001", MAC)]  # fmt: skip
    refused(await call(client, a, "GET", f"/{uuid4()}/history"), 404, None)


async def test_row_level_security_keeps_history_and_counters_inside_the_campus(
    ops_client: AsyncClient, places: dict[str, Any], app_role_engine, platform_role_engine
) -> None:
    client, a = ops_client, places["a"]
    camera = await register(client, a, MAC, "Isolated")
    await ok(client, a, "POST", f"/{camera['id']}/assign",
             {"location": places["parking"], "camera_code": await generate(client, a, places["parking"])})  # fmt: skip
    history = "SELECT camera_code FROM camera_assignment_history"
    counters = "SELECT prefix FROM camera_code_sequences"

    async def seen(user: str, sql: str) -> set[str]:
        return {r[0] for r in (await run_as(app_role_engine, places[user]["id"], sql))[0]}

    # Main Campus: the site's Lobby camera (Admin Block › Ground › Lobby) and this one. Campus B: its B Block camera.
    assert await seen("a", history) == await seen("sa", history) == {"AB-F00-LOB-001", "SEN-F02-BP-001"}
    assert await seen("sa", counters) == {"AB-F00-LOB", "SEN-F02-BP"}
    assert await seen("b", history) == await seen("sb", history) == {"BB-ALL-GEN-001"}
    assert await seen("b", counters) == {"BB-ALL-GEN"}
    assert await seen("ga", history) == await seen("ga", counters) == set()  # a Guard of the same campus

    insert = (
        "INSERT INTO camera_assignment_history (id, organization_id, campus_id, camera_id, action, camera_code, "
        "building_id, location_label, acted_by, acted_by_name, acted_by_role) VALUES (gen_random_uuid(), "
        f"'{places['org']}', '{places['campus_a']}', '{camera['id']}', 'ASSIGNED', 'SEN-F02-BP-009', "
        f"'{places['ids']['senate']}', 'Senate', '{{actor}}', 'X', 'ADMIN')"
    )
    # Another campus's Admin cannot write into this campus; nobody writes in someone else's name.
    with pytest.raises(DBAPIError, match="row-level security"):
        await run_as(app_role_engine, places["b"]["id"], insert.format(actor=places["b"]["id"]))
    with pytest.raises(DBAPIError, match="row-level security"):
        await run_as(app_role_engine, a["id"], insert.format(actor=places["sa"]["id"]))
    with pytest.raises(DBAPIError, match="row-level security"):
        await run_as(
            app_role_engine,
            places["b"]["id"],
            "INSERT INTO camera_code_sequences (organization_id, campus_id, prefix, last_value) "
            f"VALUES ('{places['org']}', '{places['campus_a']}', 'X-Y-Z', 1)",
        )
    # Nobody changes or deletes history or counters (no privilege), not even the campus's own Admin.
    for statement in (
        "UPDATE camera_assignment_history SET camera_code = 'SEN-F02-BP-009'",
        "DELETE FROM camera_assignment_history",
        "DELETE FROM camera_code_sequences",
    ):
        with pytest.raises(DBAPIError, match="permission denied"):
            await run_as(app_role_engine, a["id"], statement)
    with pytest.raises(DBAPIError, match="only moves forward"):
        await run_as(app_role_engine, a["id"], "UPDATE camera_code_sequences SET last_value = 1")
    # The platform (Super Admin) role has no privilege on either table.
    for statement in (history, counters):
        with pytest.raises(DBAPIError, match="permission denied"):
            await run_as(platform_role_engine, None, statement)


async def test_erasing_a_campus_erases_its_history_and_counters_only(
    ops_client: AsyncClient, outbox: FakeEmailSender, places: dict[str, Any], owner_query
) -> None:
    client, a, b = ops_client, places["a"], places["b"]
    for user, mac, place in ((a, MAC, "parking"), (b, "02:00:00:00:00:B1", "b_block")):
        camera = await register(client, user, mac, f"Cam {mac[-2:]}")
        await ok(client, user, "POST", f"/{camera['id']}/assign",
                 {"location": places[place], "camera_code": await generate(client, user, places[place])})  # fmt: skip
    assert (await delete_account(client, outbox, b))["campus_deleted"] is True
    remaining = set(owner_query("SELECT campus_id, camera_code FROM camera_assignment_history"))
    assert remaining == {(places["campus_a"], "AB-F00-LOB-001"), (places["campus_a"], "SEN-F02-BP-001")}
    counters = set(owner_query("SELECT campus_id, prefix FROM camera_code_sequences"))
    assert counters == {(places["campus_a"], "AB-F00-LOB"), (places["campus_a"], "SEN-F02-BP")}
