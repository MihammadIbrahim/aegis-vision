"""Audit fixes after decision D-029 (migration 0035), through the real API and database:

* Camera ID counters per exact place: two places whose names abbreviate the same way keep separate, unique series;
* every record shows the Camera ID of its time (alerts — staff and Guards —, cases with their linked alerts and
  evidence, recordings, evidence, notifications, person search), live views and AI configuration the current one;
* PROFILE_UPDATED audit records for Admin, Supervisor and Guard profile changes (field names only, no secrets);
* Admins edit a Supervisor's details and set a Supervisor's password (403 for others, audited, sessions end);
* the deletion export carries the D-029 data;
* manual report and notification filters;
* the Super Admin's health page shows video ingestion and vision workers from their recent reports."""

# ruff: noqa: F811  (imported fixtures are used as test parameters)

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient

from src.infrastructure.security.jwt import create_access_token
from tests.conftest import DETECTION_TOKEN, JWT_ALGORITHM, JWT_SECRET, platform_auth_header
from tests.fakes import FakeEmailSender
from tests.integration.camera_flow import place_camera, unplace_camera
from tests.integration.test_alert_operations import SERVICE, ops_client  # noqa: F401
from tests.integration.test_alerts import site  # noqa: F401  (a fixture)
from tests.integration.test_locations import area, building
from tests.integration.test_ownership_and_deletion import OTHER_PASSWORD, headers, one, start_deletion, ucp  # noqa: F401
from tests.integration.test_video_recordings_evidence import register_segment

API = "/api/v1"
DETECT = {"X-Detection-Token": DETECTION_TOKEN}
LOBBY_CODE = "AB-F00-LOB-001"  # the site's camera: Admin Block › Ground (level 0) › Lobby


async def get(client: AsyncClient, user: dict[str, Any], path: str, **params: Any) -> Any:
    response = await client.get(f"{API}{path}", params=params or None, headers=headers(user))
    assert response.status_code == 200, (path, response.text)
    return response.json()


async def generate(client: AsyncClient, user: dict[str, Any], place: dict[str, Any]) -> str:
    response = await client.post(f"{API}/cameras/generate-id", json=place, headers=headers(user))
    assert response.status_code == 200, response.text
    return str(response.json()["camera_code"])


async def detect(client: AsyncClient, camera: Any, at: datetime, kind: str = "FIGHT_VIOLENCE") -> str:
    response = await client.post(
        f"{API}/internal/detections",
        headers=DETECT,
        json={"camera_id": str(camera), "detection_type": kind, "detected_at": at.isoformat()},
    )
    assert response.status_code == 200 and response.json()["outcome"] == "CREATED", response.text
    return str(response.json()["alert_id"])


def audits(owner_query, action: str) -> list[dict[str, Any]]:
    rows = owner_query(
        "SELECT metadata FROM organization_audit_logs WHERE action = %(a)s ORDER BY occurred_at", {"a": action}
    )
    return [m if isinstance(m, dict) else json.loads(m) for (m,) in rows]


# --- Camera ID counters per place ---------------------------------------------------------------------------------


async def test_places_with_the_same_abbreviation_keep_separate_unique_series(
    ops_client: AsyncClient, site: dict[str, Any], owner_query
) -> None:
    client, a = ops_client, site["a"]
    perimeter = await building(client, a, "Perimeter", "OUTDOOR_PERIMETER")
    gate = {"building_id": perimeter, "area_id": await area(client, a, perimeter, "Main Gate")}
    garage = {"building_id": perimeter, "area_id": await area(client, a, perimeter, "Maintenance Garage")}
    assert await generate(client, a, gate) == "PER-OUT-MG-001"
    assert await generate(client, a, garage) == "PER-OUT-MG2-001"  # MG belongs to Main Gate: the next variant
    assert await generate(client, a, gate) == "PER-OUT-MG-002"
    assert await generate(client, site["sa"], garage) == "PER-OUT-MG2-002"
    counters = owner_query(
        "SELECT prefix, last_value, area_id FROM camera_code_sequences WHERE prefix LIKE 'PER-OUT-MG%%' ORDER BY prefix"
    )
    assert counters == [("PER-OUT-MG", 2, UUID(gate["area_id"])), ("PER-OUT-MG2", 2, UUID(garage["area_id"]))]

    camera = (
        await client.post(
            f"{API}/cameras",
            headers=headers(a),
            json={"mac_address": "02:00:00:00:35:01", "connection_type": "RTSP", "stream_url": "rtsp://10.35.0.1/s"},
        )
    ).json()
    wrong = await client.post(
        f"{API}/cameras/{camera['id']}/assign",
        headers=headers(a),
        json={"location": garage, "camera_code": "PER-OUT-MG-002"},
    )
    assert wrong.status_code == 409 and wrong.json()["code"] == "CAMERA_CODE_LOCATION_MISMATCH"
    right = await client.post(
        f"{API}/cameras/{camera['id']}/assign",
        headers=headers(a),
        json={"location": garage, "camera_code": "PER-OUT-MG2-002"},
    )
    assert right.status_code == 200 and right.json()["camera_code"] == "PER-OUT-MG2-002"


# --- Camera IDs on records ----------------------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is needed to make recordings")
async def test_records_show_the_camera_id_of_their_time(
    ops_client: AsyncClient, site: dict[str, Any], owner_query, storage_root: Path
) -> None:
    client, a, ga = ops_client, site["a"], site["ga"]
    camera = site["camera_a"]
    assert (await get(client, a, f"/cameras/{camera}"))["camera_code"] == LOBBY_CODE
    start = datetime.now(UTC)  # after the site fixture assigned the camera: these records belong to the Lobby ID
    for i in range(2):
        await register_segment(
            client, storage_root, site["org"], site["campus_a"], camera, start + timedelta(seconds=2 * i)
        )
    old_alert = await detect(client, camera, start + timedelta(seconds=1))

    # Staff and the Guard of the place both see the Camera ID with the alert.
    assert (await get(client, a, f"/alerts/{old_alert}"))["camera_code"] == LOBBY_CODE
    assert (await get(client, ga, f"/alerts/{old_alert}"))["camera_code"] == LOBBY_CODE
    assert [x["camera_code"] for x in await get(client, a, "/alerts") if x["id"] == old_alert] == [LOBBY_CODE]
    # Evidence, recordings, a case with the alert and the evidence.
    clip = await client.post(
        f"{API}/evidence/from-alert",
        headers=headers(site["sa"]),
        json={"alert_id": old_alert, "kind": "CLIP", "title": "Lobby fight"},
    )
    assert clip.status_code == 201 and clip.json()["camera_code"] == LOBBY_CODE, clip.text
    segments = (
        await get(
            client,
            a,
            "/recordings",
            camera_id=str(camera),
            since=start.isoformat(),
            until=(start + timedelta(hours=1)).isoformat(),
        )
    )["segments"]
    assert segments and {s["camera_code"] for s in segments} == {LOBBY_CODE}
    case = await client.post(
        f"{API}/incidents",
        headers=headers(a),
        json={
            "title": "Lobby fight",
            "camera_id": str(camera),
            "occurred_at": start.isoformat(),
            "alert_ids": [old_alert],
            "evidence_ids": [clip.json()["id"]],
        },
    )
    assert case.status_code == 201 and case.json()["camera_code"] == LOBBY_CODE, case.text
    detail = await get(client, a, f"/incidents/{case.json()['id']}")
    assert [x["camera_code"] for x in detail["alerts"]] == [LOBBY_CODE]
    assert [x["camera_code"] for x in detail["evidence"]] == [LOBBY_CODE]
    # AI configuration and live monitoring: the current Camera ID.
    ai = await get(client, a, "/ai-configuration")
    assert {c["camera_code"] for c in ai["cameras"] if c["camera_id"] == str(camera)} == {LOBBY_CODE}
    live = await get(client, a, "/live/cameras")
    assert {x["camera"]["camera_code"] for x in live if x["camera"]["id"] == str(camera)} == {LOBBY_CODE}
    # A notification about the camera.
    offline = await client.post(f"{API}/internal/cameras/{camera}/status", json={"state": "OFFLINE"}, headers=SERVICE)
    assert offline.status_code == 200, offline.text
    notes = await get(client, site["sa"], "/notifications", kind="CAMERA_OFFLINE")
    assert notes and {n["camera_code"] for n in notes} == {LOBBY_CODE}
    # Person search: an observation of the camera (Re-ID switched on for it first).
    edit = {"display_name": "Gate", "connection_type": "RTSP", "stream_url": None, "ai_modules": {"person_reid": True}}
    assert (await client.put(f"{API}/cameras/{camera}", json=edit, headers=headers(a))).status_code == 200
    observed = await client.post(
        f"{API}/internal/reid/observations",
        headers=SERVICE,
        json={
            "camera_id": str(camera),
            "track_id": 7,
            "observed_at": datetime.now(UTC).isoformat(),
            "embedding": [0.01] * 512,
            "model_version": "test",
        },
    )
    assert observed.status_code == 201, observed.text
    observations = await get(client, a, "/person-search/observations", camera_id=str(camera))
    assert {o["camera_code"] for o in observations} == {LOBBY_CODE}

    # Reassigned: the old records keep the old Camera ID; new ones get the new one; live shows the new one.
    moved = await place_camera(client, a, camera, {"building_id": site["block"], "area_id": site["roof"]})
    new_code = moved["camera_code"]
    assert new_code == "AB-ALL-ROO-001"
    assert (await get(client, a, f"/alerts/{old_alert}"))["camera_code"] == LOBBY_CODE
    assert (await get(client, a, f"/evidence/{clip.json()['id']}"))["camera_code"] == LOBBY_CODE
    new_alert = await detect(client, camera, datetime.now(UTC), "WEAPON")
    assert (await get(client, a, f"/alerts/{new_alert}"))["camera_code"] == new_code
    live = await get(client, a, "/live/cameras")
    assert {x["camera"]["camera_code"] for x in live if x["camera"]["id"] == str(camera)} == {new_code}
    # Unassigned: no Camera ID for what happens now (the clients fall back to the internal ID).
    await unplace_camera(client, a, camera)
    later = await detect(client, camera, datetime.now(UTC) + timedelta(seconds=1), "RESTRICTED_AREA")
    assert (await get(client, a, f"/alerts/{later}"))["camera_code"] is None
    assert (await get(client, a, f"/alerts/{old_alert}"))["camera_code"] == LOBBY_CODE


# --- Profile changes are audited ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "path", "changes", "fields"),
    [
        (
            "a",
            "/organization-admin/profile",
            {"full_name": "Maryam S", "phone_number": "+923001112233"},
            ["full_name", "phone"],
        ),
        ("sa", "/supervisor/profile", {"username": "sana.audited"}, ["username"]),
        (
            "ga",
            "/guard/profile",
            {
                "phone_number": "+923004445566",
                "new_password": "Guard-new-pass-2026",
                "confirm_new_password": "Guard-new-pass-2026",
            },
            ["phone", "password"],
        ),
    ],
)
async def test_profile_changes_are_audited_with_field_names_only(
    who: str,
    path: str,
    changes: dict[str, str],
    fields: list[str],
    ops_client: AsyncClient,
    outbox: FakeEmailSender,
    site: dict[str, Any],
    owner_query,
) -> None:
    user = site[who]
    password = user.get("password") or OTHER_PASSWORD
    started = await ops_client.post(
        f"{API}{path}/changes", headers=headers(user), json={"current_password": password, **changes}
    )
    assert started.status_code == 200, started.text
    email = one(owner_query, "SELECT email FROM users WHERE id = %(u)s", u=user["id"])
    assert audits(owner_query, "PROFILE_UPDATED") == []  # nothing before the code
    done = await ops_client.post(
        f"{API}{path}/changes/{started.json()['change_id']}/verify",
        headers=headers(user),
        json={"otp": outbox.last_code(email)},
    )
    assert done.status_code == 200, done.text
    [record] = audits(owner_query, "PROFILE_UPDATED")
    assert record == {"changed": fields}
    row = owner_query(
        "SELECT actor_user_id, actor_role, category, target_id FROM organization_audit_logs "
        "WHERE action = 'PROFILE_UPDATED'"
    )
    assert row == [(user["id"], {"a": "ADMIN", "sa": "SUPERVISOR", "ga": "GUARD"}[who], "USER_MANAGEMENT", user["id"])]
    stored = json.dumps(audits(owner_query, "PROFILE_UPDATED"))
    for secret in (password, "Guard-new-pass-2026", outbox.last_code(email)):
        assert secret not in stored


# --- Admins edit Supervisors ----------------------------------------------------------------------------------------


async def test_admins_edit_a_supervisor_and_set_its_password(
    ops_client: AsyncClient, site: dict[str, Any], owner_query, owner_execute, super_admin: UUID
) -> None:
    client, a, sa = ops_client, site["a"], site["sa"]
    url = f"{API}/staff/supervisors/{sa['id']}"
    details = {
        "full_name": "Sana Akhtar",
        "username": "sana.akhtar",
        "phone_number": "+923007778899",
        "current_password": a["password"],
    }
    wrong = await client.put(url, json={**details, "current_password": "Not-the-password-1"}, headers=headers(a))
    assert wrong.status_code == 403
    updated = await client.put(url, json=details, headers=headers(a))
    assert updated.status_code == 200, updated.text
    assert (updated.json()["full_name"], updated.json()["username"]) == ("Sana Akhtar", "sana.akhtar")
    assert one(owner_query, "SELECT phone FROM users WHERE id = %(u)s", u=sa["id"]) == "+923007778899"
    assert audits(owner_query, "SUPERVISOR_DETAILS_UPDATED") == [
        {"role": "SUPERVISOR", "fields": ["full_name", "username", "phone"]}
    ]
    assert (await client.get(f"{API}/auth/me", headers=headers(sa))).status_code == 200  # details: sessions stay

    # Nobody else may: the Supervisor itself, a Guard, the Super Admin, another campus's Admin; a Guard is not a target.
    for user in (sa, site["ga"]):
        assert (await client.put(url, json=details, headers=headers(user))).status_code == 403
    refused = await client.put(url, json=details, headers=platform_auth_header(super_admin))
    assert refused.status_code == 403 and refused.json()["code"] == "SUPER_ADMIN_NOT_ALLOWED"
    other = await client.put(url, json={**details, "current_password": OTHER_PASSWORD}, headers=headers(site["b"]))
    assert other.status_code == 404
    guard = await client.put(f"{API}/staff/supervisors/{site['ga']['id']}", json=details, headers=headers(a))
    assert guard.status_code == 403 and guard.json()["code"] == "SUPERVISOR_ONLY"

    new_password = "Supervisor-new-pass-2026"
    # A session opened before the change (its last password change moved further back first).
    owner_execute(
        "UPDATE user_credentials SET password_changed_at = now() - interval '1 minute' WHERE user_id = %(u)s",
        {"u": sa["id"]},
    )
    earlier = {
        "Authorization": "Bearer "
        + create_access_token(
            sa["id"],
            secret=JWT_SECRET,
            algorithm=JWT_ALGORITHM,
            expires_minutes=30,
            now=datetime.now(UTC) - timedelta(seconds=5),
        )
    }
    assert (await client.get(f"{API}/auth/me", headers=earlier)).status_code == 200
    weak = await client.put(
        f"{url}/password", headers=headers(a), json={"new_password": "short", "current_password": a["password"]}
    )
    assert weak.status_code == 422
    assert (
        await client.put(
            f"{url}/password",
            headers=headers(sa),
            json={"new_password": new_password, "current_password": OTHER_PASSWORD},
        )
    ).status_code == 403
    done = await client.put(
        f"{url}/password", headers=headers(a), json={"new_password": new_password, "current_password": a["password"]}
    )
    assert done.status_code == 204, done.text
    assert (await client.get(f"{API}/auth/me", headers=earlier)).status_code == 401  # earlier sessions end
    assert audits(owner_query, "SUPERVISOR_PASSWORD_SET") == [{"role": "SUPERVISOR", "fields": ["password"]}]
    assert new_password not in json.dumps(audits(owner_query, "SUPERVISOR_PASSWORD_SET"))


# --- Export, filters, platform health -------------------------------------------------------------------------------


async def test_the_deletion_export_carries_mac_addresses_camera_ids_and_history(
    ops_client: AsyncClient, site: dict[str, Any]
) -> None:
    b = site["b"]
    camera = site["camera_b"]  # assigned at B Block by the site fixture
    await ops_client.put(
        f"{API}/cameras/{camera}",
        headers=headers(b),
        json={
            "display_name": "B - Library",
            "connection_type": "RTSP",
            "stream_url": None,
            "mac_address": "02-00-00-00-35-0b",
        },
    )
    started = (await start_deletion(ops_client, b)).json()
    export = (await ops_client.get(started["export"]["download_url"], headers=headers(b))).json()
    [entry] = [c for c in export["cameras"] if c["display_name"] == "B - Library"]
    assert (entry["mac_address"], entry["assignment_status"], entry["camera_code"]) == (
        "02:00:00:00:35:0B",
        "ASSIGNED",
        "BB-ALL-GEN-001",
    )
    [history] = export["camera_assignment_history"]
    assert (history["action"], history["camera_code"], history["location"]) == ("ASSIGNED", "BB-ALL-GEN-001", "B Block")
    assert "acted_by_name" in history and "Admin Block" not in json.dumps(export)


async def test_manual_reports_and_notifications_can_be_filtered(ops_client: AsyncClient, site: dict[str, Any]) -> None:
    client, sa = ops_client, site["sa"]

    async def report(guard: str, kind: str, place: dict[str, Any], occurred: datetime) -> str:
        response = await client.post(
            f"{API}/guard/manual-reports",
            headers=headers(site[guard]),
            json={
                "client_report_id": str(uuid4()),
                "report_type": kind,
                "description": f"{kind} seen",
                "occurred_at": occurred.isoformat(),
                **place,
            },
        )
        assert response.status_code == 201, response.text
        return str(response.json()["report"]["id"])

    now = datetime.now(UTC)
    lobby = {"building_id": site["block"], "floor_id": site["ground"], "area_id": site["lobby"]}
    roof = {"building_id": site["block"], "area_id": site["roof"]}
    first = await report("ga", "Suspicious Person", lobby, now)
    second = await report("g_roof", "Property Damage", roof, now - timedelta(days=3))

    async def found(**params: Any) -> set[str]:
        return {r["id"] for r in await get(client, sa, "/manual-reports", **params)}

    assert await found() == {first, second}
    assert await found(report_type="suspicious person") == {first}
    assert await found(q=site["g_roof"]["display_id"]) == {second}
    assert await found(guard_id=site["ga"]["display_id"]) == {first}
    assert await found(q="damage") == {second}
    assert await found(area_id=site["lobby"]) == {first}
    assert await found(floor_id=site["ground"]) == {first}
    assert await found(building_id=site["block"]) == {first, second}
    today = now.date().isoformat()
    assert await found(date_from=today) == {first}
    assert await found(date_to=(now - timedelta(days=2)).date().isoformat()) == {second}
    bad = await client.get(
        f"{API}/manual-reports", params={"date_from": today, "date_to": "2000-01-01"}, headers=headers(sa)
    )
    assert bad.status_code == 422 and bad.json()["code"] == "INVALID_DATE_RANGE"

    kinds = {n["kind"] for n in await get(client, sa, "/notifications")}
    assert "MANUAL_REPORT_SUBMITTED" in kinds
    only = await get(client, sa, "/notifications", kind="MANUAL_REPORT_SUBMITTED")
    assert only and {n["kind"] for n in only} == {"MANUAL_REPORT_SUBMITTED"}
    assert await get(client, sa, "/notifications", kind="CAMERA_OFFLINE") == []
    assert len(await get(client, sa, "/notifications", date_from=today, date_to=today)) == len(
        await get(client, sa, "/notifications")
    )
    tomorrow = (now + timedelta(days=2)).date().isoformat()
    assert await get(client, sa, "/notifications", date_from=tomorrow) == []
    assert (
        await client.get(f"{API}/notifications", params={"kind": "bad kind"}, headers=headers(sa))
    ).status_code == 422


async def test_platform_health_shows_workers_that_report(
    ops_client: AsyncClient, site: dict[str, Any], super_admin: UUID
) -> None:
    sa_token = platform_auth_header(super_admin)

    async def services() -> dict[str, dict[str, Any]]:
        health = (await ops_client.get(f"{API}/platform/health", headers=sa_token)).json()
        return {s["key"]: s for s in health["services"]}

    before = await services()
    assert before["video_ingestion"]["status"] == "NOT_DEPLOYED" and before["cv_workers"]["status"] == "NOT_DEPLOYED"
    assert "never reported" in before["video_ingestion"]["detail"]
    camera = site["camera_a"]
    assert (
        await ops_client.post(f"{API}/internal/cameras/{camera}/status", json={"state": "ONLINE"}, headers=SERVICE)
    ).status_code == 200
    after = await services()
    assert (
        after["video_ingestion"]["status"] == "OPERATIONAL"
        and after["video_ingestion"]["metrics"]["cameras_reporting"] == 1
    )
    assert after["cv_workers"]["status"] == "NOT_DEPLOYED"
    report = await ops_client.post(
        f"{API}/internal/cameras/{camera}/ai-status",
        headers=SERVICE,
        json={"modules": [], "frames_per_second": 4.0, "worker": "cv-1"},
    )
    assert report.status_code == 204, report.text
    final = await services()
    assert final["cv_workers"]["status"] == "OPERATIONAL" and final["cv_workers"]["metrics"]["cameras_reporting"] == 1
    assert str(camera) not in json.dumps(final)  # counts only, no camera or organization
