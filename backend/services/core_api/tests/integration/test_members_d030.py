"""Decision D-030 (migration 0036): campus-scoped sequential Member IDs with synchronized Picture IDs, the
member counter, the Personnel page unlock (Admin's password), search by Member ID, removal with cascade
re-numbering, the 2-file import (sheet + pictures), and Known / Unknown recognition on the Live overlay with the
vision worker's member gallery."""

# ruff: noqa: F811  (imported fixtures are used as test parameters)

import io
import json
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from httpx import AsyncClient

from tests.conftest import JWT_ALGORITHM, JWT_SECRET, platform_auth_header
from tests.integration.test_alert_operations import SERVICE, ops_client  # noqa: F401  (a fixture)
from tests.integration.test_alerts import site  # noqa: F401  (a fixture)
from tests.integration.test_ownership_and_deletion import headers, ucp  # noqa: F401  (a fixture)
from tests.integration.test_personnel import JPEG, call, ok, register, unlocked
from tests.integration.test_personnel_import import UNI_HEADERS, csv_bytes, workbook

API = "/api/v1"
P = f"{API}/personnel"
IMPORTS = f"{API}/personnel-imports"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


def members(owner_query, campus) -> list[tuple[str, int | None, int | None, str]]:  # type: ignore[no-untyped-def]
    rows = owner_query(
        "SELECT full_name, member_number, picture_id, status FROM personnel WHERE campus_id = %(c)s "
        "ORDER BY member_number NULLS LAST, full_name",
        {"c": campus},
    )
    return [tuple(r) for r in rows]


def audit(owner_query, action: str) -> list[dict[str, Any]]:  # type: ignore[no-untyped-def]
    rows = owner_query(
        "SELECT metadata FROM organization_audit_logs WHERE action = %(a)s ORDER BY occurred_at", {"a": action}
    )
    return [m if isinstance(m, dict) else json.loads(m) for (m,) in rows]


# --- Unlock ---------------------------------------------------------------------------------------------------


async def test_the_personnel_page_needs_the_admins_password(
    registration_client: AsyncClient, ucp: dict[str, Any], super_admin
) -> None:
    from src.infrastructure.security.jwt import create_personnel_unlock_token

    a, b, sa = ucp["a"], ucp["b"], ucp["sa"]
    locked = await registration_client.get(P, headers=headers(a))
    assert locked.status_code == 403 and locked.json()["code"] == "PERSONNEL_LOCKED"
    for path in ("/categories", "/fields"):
        assert (await registration_client.get(f"{P}{path}", headers=headers(a))).json()["code"] == "PERSONNEL_LOCKED"
    assert (await registration_client.get(IMPORTS, headers=headers(a))).json()["code"] == "PERSONNEL_LOCKED"
    wrong = await registration_client.post(f"{P}/unlock", json={"current_password": "nope"}, headers=headers(a))
    assert wrong.status_code == 403 and wrong.json()["code"] == "CURRENT_PASSWORD_INCORRECT"
    right = await registration_client.post(f"{P}/unlock", json={"current_password": a["password"]}, headers=headers(a))
    assert right.status_code == 200
    grant = right.json()
    assert datetime.fromisoformat(grant["expires_at"]) > datetime.now(UTC) + timedelta(minutes=10)
    opened = await registration_client.get(P, headers={**headers(a), "X-Personnel-Unlock": grant["unlock_token"]})
    assert opened.status_code == 200
    # The grant is this Admin's only, it expires, and it is not an access token.
    others = await registration_client.get(P, headers={**headers(b), "X-Personnel-Unlock": grant["unlock_token"]})
    assert others.status_code == 403 and others.json()["code"] == "PERSONNEL_LOCKED"
    expired = create_personnel_unlock_token(
        a["id"],
        secret=JWT_SECRET,
        algorithm=JWT_ALGORITHM,
        expires_minutes=5,
        now=datetime.now(UTC) - timedelta(hours=1),
    )
    old = await registration_client.get(P, headers={**headers(a), "X-Personnel-Unlock": expired})
    assert old.json()["code"] == "PERSONNEL_LOCKED"
    as_bearer = await registration_client.get(P, headers={"Authorization": f"Bearer {grant['unlock_token']}"})
    assert as_bearer.status_code == 401
    # Supervisors, Guards and the Super Admin: never, password or not.
    for user in (sa, ucp["ga"]):
        refused = await registration_client.post(
            f"{P}/unlock", json={"current_password": user["password"]}, headers=headers(user)
        )
        assert refused.status_code == 403
        assert (await call(registration_client, user, "GET", "")).status_code == 403
    platform = await registration_client.post(
        f"{P}/unlock", json={"current_password": "x"}, headers=platform_auth_header(super_admin)
    )
    assert platform.status_code == 403


# --- Member IDs, counter, search, removal ------------------------------------------------------------------------


async def test_member_ids_are_sequential_per_campus_and_removal_renumbers_with_picture_ids(
    registration_client: AsyncClient, ucp: dict[str, Any], owner_query, storage_root: Path
) -> None:
    a, b = ucp["a"], ucp["b"]
    summary = await registration_client.get(f"{P}/summary", headers=headers(a))  # no unlock needed for the counter
    assert summary.json() == {"total_members": 0, "last_used_id": None, "next_id": 1}
    people = [await register(registration_client, a, name) for name in ("Ali", "Bina", "Yaseen", "Zara")]
    assert [(p["member_number"], p["member_id"], p["picture_id"]) for p in people] == [
        (1, "01", 1), (2, "02", 2), (3, "03", 3), (4, "04", 4)
    ]  # fmt: skip
    # Campus B counts on its own.
    other = await register(registration_client, b, "Campus B First")
    assert other["member_number"] == 1
    counter = await ok(registration_client, a, "GET", "/summary")
    assert counter == {"total_members": 4, "last_used_id": 4, "next_id": 5}

    # Search by Member ID ("3", "03", "003"), Personnel ID, name or email.
    for query in ("3", "03", "003"):
        found = await ok(registration_client, a, "GET", f"?q={query}")
        assert found["items"][0]["full_name"] == "Yaseen", query
    by_code = await ok(registration_client, a, "GET", f"?q={people[3]['personnel_id']}")
    assert by_code["items"][0]["full_name"] == "Zara"
    assert (await ok(registration_client, a, "GET", f"?q={people[1]['email']}"))["items"][0]["full_name"] == "Bina"
    assert (await ok(registration_client, a, "GET", "?q=1"))["items"][0]["full_name"] == "Ali"

    photo = await registration_client.put(
        f"{P}/{people[1]['id']}/photo", files={"file": ("b.jpg", JPEG, "image/jpeg")}, headers=unlocked(a)
    )
    assert photo.status_code == 200
    removed = await ok(registration_client, a, "DELETE", f"/{people[1]['id']}")
    assert removed == {"total_members": 3, "last_used_id": 3, "next_id": 4}
    assert members(owner_query, ucp["campus_a"]) == [
        ("Ali", 1, 1, "ACTIVE"), ("Yaseen", 2, 2, "ACTIVE"), ("Zara", 3, 3, "ACTIVE"), ("Bina", None, None, "INACTIVE")
    ]  # fmt: skip
    yaseen = await ok(registration_client, a, "GET", f"/{people[2]['id']}")
    assert (yaseen["member_number"], yaseen["picture_id"], yaseen["id"]) == (2, 2, people[2]["id"])  # same UUID
    assert (await ok(registration_client, a, "GET", "?q=2"))["items"][0]["full_name"] == "Yaseen"
    assert not list((storage_root / str(ucp["org"]) / str(ucp["campus_a"]) / "personnel").rglob("*.jpg"))
    again = await call(registration_client, a, "DELETE", f"/{people[1]['id']}")
    assert again.status_code == 409
    assert audit(owner_query, "PERSONNEL_REMOVED")[-1] == {
        "member_number": 2, "photo_removed": True, "access_revoked": 0
    }  # fmt: skip
    assert audit(owner_query, "PERSONNEL_MEMBERS_RENUMBERED")[-1] == {"released_member_number": 2, "members_shifted": 2}
    assert "Bina" not in json.dumps(audit(owner_query, "PERSONNEL_REMOVED"))
    # The next manual add continues after the last ID; deactivation releases a number the same way.
    assert (await register(registration_client, a, "New One"))["member_number"] == 4
    await ok(registration_client, a, "POST", f"/{people[0]['id']}/deactivate", {"reason": "Left"})
    assert [m[:2] for m in members(owner_query, ucp["campus_a"]) if m[3] == "ACTIVE"] == [
        ("Yaseen", 1), ("Zara", 2), ("New One", 3)
    ]  # fmt: skip
    back = await ok(registration_client, a, "POST", f"/{people[0]['id']}/reactivate")
    assert back["member_number"] == 4 and back["picture_id"] == 4
    assert audit(owner_query, "PERSONNEL_CREATED")[-1]["member_number"] == 4


# --- 2-file import ----------------------------------------------------------------------------------------------


def bundle(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


async def upload_two(client: AsyncClient, user: dict[str, Any], sheet: bytes, pictures: list[tuple[str, bytes]]):  # type: ignore[no-untyped-def]
    files = [("file", ("members.xlsx", sheet, "application/octet-stream"))]
    files += [("pictures", (name, data, "application/octet-stream")) for name, data in pictures]
    return await client.post(IMPORTS, files=files, headers=unlocked(user))


async def map_and_validate(client: AsyncClient, user: dict[str, Any], batch: dict, targets: list[str]) -> dict:  # type: ignore[type-arg]
    body = {"columns": [{"index": i, "target": t} for i, t in enumerate(targets)]}
    response = await client.put(f"{IMPORTS}/{batch['batch']['id']}/mapping", json=body, headers=unlocked(user))
    assert response.status_code == 200, response.text
    return response.json()


async def errors(client: AsyncClient, user: dict[str, Any], batch_id: str) -> list[tuple[Any, str, Any]]:
    response = await client.get(f"{IMPORTS}/{batch_id}/issues", params={"severity": "ERROR"}, headers=unlocked(user))
    return sorted((i["row_number"] or 0, i["code"], i["column_name"]) for i in response.json())


TARGETS = ["member_number", "full_name", "category", "external_id"]


async def test_two_file_import_links_pictures_to_member_ids_atomically(
    registration_client: AsyncClient, ucp: dict[str, Any], owner_query, storage_root: Path
) -> None:
    a = ucp["a"]
    for name in ("One", "Two"):
        await register(registration_client, a, name)
    sheet = workbook([["id", "Name", "Category", "Employee Code"],
                      [3, "Hina", "Employee", "E-3"], ["004", "Imran", "Employee", "E-4"]])  # fmt: skip
    pictures = bundle({"3.jpg": JPEG, "people/004.png": PNG, "__MACOSX/._3.jpg": b"junk", ".DS_Store": b"x"})
    batch = (await upload_two(registration_client, a, sheet, [("pictures.zip", pictures)])).json()
    assert batch["batch"]["picture_count"] == 2
    assert [c["target"] for c in batch["columns"]][0] == "member_number"  # "id" is the Member ID
    checked = await map_and_validate(registration_client, a, batch, TARGETS)
    assert checked["batch"]["status"] == "VALIDATED", checked
    preview = (
        await registration_client.get(f"{IMPORTS}/{batch['batch']['id']}/preview", headers=unlocked(a))
    ).json()
    assert [r["member_number"] for r in preview] == [3, 4]
    done = await registration_client.post(
        f"{IMPORTS}/{batch['batch']['id']}/confirm", json={"acknowledge_warnings": True}, headers=unlocked(a)
    )
    assert done.status_code == 200, done.text
    rows = owner_query(
        "SELECT full_name, member_number, picture_id, photo_content_type FROM personnel "
        "WHERE campus_id = %(c)s AND created_via = 'IMPORT' ORDER BY member_number",
        {"c": ucp["campus_a"]},
    )
    assert [tuple(r) for r in rows] == [("Hina", 3, 3, "image/jpeg"), ("Imran", 4, 4, "image/png")]
    assert len(list((storage_root / str(ucp["org"]) / str(ucp["campus_a"]) / "personnel").rglob("photo-*"))) == 2
    hina = (await ok(registration_client, a, "GET", "?q=3"))["items"][0]
    assert (await call(registration_client, a, "GET", f"/{hina['id']}/photo")).content == JPEG
    confirmed = audit(owner_query, "PERSONNEL_IMPORT_CONFIRMED")[-1]
    assert confirmed["pictures_linked"] == 2 and confirmed["first_member_number"] == 3
    assert confirmed["last_member_number"] == 4

    # Rolling the import back releases 3 and 4 (nobody after them to renumber here).
    rolled = await registration_client.post(
        f"{IMPORTS}/{batch['batch']['id']}/rollback", json={"reason": "test"}, headers=unlocked(a)
    )
    assert rolled.status_code == 200
    assert (await ok(registration_client, a, "GET", "/summary"))["next_id"] == 3


async def test_two_file_import_flags_every_id_and_picture_problem_and_imports_nothing(
    registration_client: AsyncClient, ucp: dict[str, Any], owner_query
) -> None:
    a = ucp["a"]
    await register(registration_client, a, "Already One")  # Member ID 1 is used: the sheet must start at 2
    rows = [["id", "Name", "Category", "Employee Code"],
            [1, "Taken", "Employee", "E-1"],       # already used
            [3, "Gap", "Employee", "E-2"],         # should be 3 (row 2): ok; picture missing
            [5, "Skips", "Employee", "E-3"],       # should be 4
            ["x", "Bad", "Employee", "E-4"],       # not a number
            ["", "Auto", "Employee", "E-5"]]       # empty: gets 6 automatically; two pictures for 6
    files = [("6.jpg", JPEG), ("6.png", PNG), ("9.jpg", JPEG), ("notes.txt", b"hi"), ("face.jpg", JPEG),
             ("7.jpg", b"not an image"), ("2.jpg", JPEG)]  # fmt: skip
    batch = (await upload_two(registration_client, a, workbook(rows), files)).json()
    checked = await map_and_validate(registration_client, a, batch, TARGETS)
    assert checked["batch"]["status"] == "INVALID"
    found = await errors(registration_client, a, batch["batch"]["id"])
    assert found == sorted(
        [
            (0, "INVALID_PICTURE", "7.jpg"),
            (0, "INVALID_PICTURE_TYPE", "notes.txt"),
            (0, "UNMATCHED_PICTURE", "2.jpg"),  # its row (ID 2 expected) carries a taken ID instead
            (0, "UNMATCHED_PICTURE", "9.jpg"),
            (0, "UNMATCHED_PICTURE_NAME", "face.jpg"),
            (2, "MEMBER_ID_TAKEN", "id"),
            (3, "MISSING_PICTURE", None),
            (4, "MEMBER_ID_NOT_SEQUENTIAL", "id"),
            (5, "INVALID_MEMBER_ID", "id"),
            (6, "DUPLICATE_PICTURE", None),
        ]
    ), found
    refused = await registration_client.post(
        f"{IMPORTS}/{batch['batch']['id']}/confirm", json={"acknowledge_warnings": True}, headers=unlocked(a)
    )
    assert refused.status_code == 409
    assert [m[0] for m in members(owner_query, ucp["campus_a"])] == ["Already One"]  # nothing was imported
    # A sheet without an id column numbers its rows automatically; a single CSV still works without pictures.
    plain = csv_bytes([UNI_HEADERS[:3], ["P One", "R-1", "Employee"], ["P Two", "R-2", "Employee"]])
    response = await registration_client.post(
        IMPORTS, files={"file": ("p.csv", plain, "text/csv")}, headers=unlocked(a)
    )
    single = response.json()
    assert single["batch"]["picture_count"] is None
    await map_and_validate(registration_client, a, single, ["full_name", "external_id", "category"])
    ok_ = await registration_client.post(
        f"{IMPORTS}/{single['batch']['id']}/confirm", json={"acknowledge_warnings": True}, headers=unlocked(a)
    )
    assert ok_.status_code == 200, ok_.text
    assert [m[:2] for m in members(owner_query, ucp["campus_a"])] == [("Already One", 1), ("P One", 2), ("P Two", 3)]


async def test_a_member_added_meanwhile_blocks_the_import_at_confirmation(
    registration_client: AsyncClient, ucp: dict[str, Any], owner_query
) -> None:
    a = ucp["a"]
    sheet = workbook([["id", "Name", "Category", "Employee Code"], [1, "Sheet Person", "Employee", "S-1"]])
    batch = (await upload_two(registration_client, a, sheet, [("1.jpg", JPEG)])).json()
    assert (await map_and_validate(registration_client, a, batch, TARGETS))["batch"]["status"] == "VALIDATED"
    await register(registration_client, a, "Hand Made")  # takes Member ID 1 first
    failed = await registration_client.post(
        f"{IMPORTS}/{batch['batch']['id']}/confirm", json={"acknowledge_warnings": True}, headers=unlocked(a)
    )
    assert failed.status_code == 409 and failed.json()["code"] == "IMPORT_REVALIDATION_FAILED"
    assert [m[0] for m in members(owner_query, ucp["campus_a"])] == ["Hand Made"]
    assert (0, "MEMBER_ID_TAKEN", "id") in [
        (0, code, name) for _, code, name in await errors(registration_client, a, batch["batch"]["id"])
    ]
    mixed = await upload_two(registration_client, a, sheet, [("p.zip", bundle({"1.jpg": JPEG})), ("1.jpg", JPEG)])
    assert mixed.status_code == 422 and mixed.json()["code"] == "INVALID_PICTURE_UPLOAD"


# --- Live overlay and the vision worker's gallery -----------------------------------------------------------------


async def enable_face_recognition(client: AsyncClient, site: dict[str, Any], owner_execute) -> None:  # type: ignore[no-untyped-def]
    owner_execute("UPDATE platform_ai_settings SET restricted_area_face_recognition_enabled = true")
    a = site["a"]
    view = (await client.get(f"{API}/ai-configuration", headers=headers(a))).json()
    campus = {**view["campus"], "face_recognition": True, "current_password": a["password"]}
    saved = await client.put(f"{API}/ai-configuration/campus", json=campus, headers=headers(a))
    assert saved.status_code == 200, saved.text
    body = {"camera_ids": [str(site["camera_a"])], "mode": "ADD", "modules": {"face_recognition": True},
            "current_password": a["password"]}  # fmt: skip
    bulk = await client.put(f"{API}/ai-configuration/cameras/bulk", json=body, headers=headers(a))
    assert bulk.status_code == 200, bulk.text


async def test_live_overlay_shows_member_ids_or_unknown_and_counts(
    ops_client: AsyncClient, site: dict[str, Any], storage_root: Path, owner_execute
) -> None:
    a, sa, camera = site["a"], site["sa"], site["camera_a"]
    first = await register(ops_client, a, "First Member")
    yaseen = await register(ops_client, a, "Yaseen")
    stranger_like = "00000000-0000-0000-0000-000000000001"
    path = storage_root / "live" / str(site["org"]) / str(site["campus_a"]) / str(camera) / "overlay.json"
    path.parent.mkdir(parents=True, exist_ok=True)

    def write(detections: list[dict[str, Any]]) -> None:
        body = {"captured_at": datetime.now(UTC).isoformat(), "frame_width": 640, "frame_height": 480,
                "modules": ["face_recognition"], "detections": detections}  # fmt: skip
        path.write_text(json.dumps(body))

    person = {"label": "person", "confidence": 0.9, "box": [0.1, 0.1, 0.3, 0.9], "module": "human_detection"}
    write([
        {**person, "track_id": 1, "identity": "KNOWN", "personnel_id": yaseen["id"]},
        {**person, "track_id": 2, "identity": "UNKNOWN"},
        {**person, "track_id": 3, "identity": "KNOWN", "personnel_id": stranger_like},  # not a member here
        {"label": "pistol", "confidence": 0.8, "box": [0.4, 0.4, 0.5, 0.5], "module": "weapon_detection"},
    ])  # fmt: skip
    for user in (a, sa):  # Admins and Supervisors see the Member ID only
        overlay = (await ops_client.get(f"{API}/live/cameras/{camera}/overlay", headers=headers(user))).json()
        assert overlay["recognition"] is True
        assert (overlay["known_count"], overlay["unknown_count"]) == (1, 2)
        assert [(d.get("identity"), d.get("member_number"), d.get("member_id")) for d in overlay["detections"]] == [
            ("KNOWN", 2, "02"), ("UNKNOWN", None, None), ("UNKNOWN", None, None), (None, None, None)
        ]  # fmt: skip
        text = json.dumps(overlay)
        assert yaseen["id"] not in text and "Yaseen" not in text and "personnel_id" not in text
    # Removing member 1 moves Yaseen to 1 at once; removing Yaseen makes the same face UNKNOWN.
    await ok(ops_client, a, "DELETE", f"/{first['id']}")
    overlay = (await ops_client.get(f"{API}/live/cameras/{camera}/overlay", headers=headers(sa))).json()
    assert overlay["detections"][0]["member_id"] == "01"
    await ok(ops_client, a, "DELETE", f"/{yaseen['id']}")
    overlay = (await ops_client.get(f"{API}/live/cameras/{camera}/overlay", headers=headers(sa))).json()
    assert overlay["detections"][0]["identity"] == "UNKNOWN" and overlay["known_count"] == 0


async def test_the_vision_worker_gets_the_member_gallery_only_while_recognition_runs(
    ops_client: AsyncClient, site: dict[str, Any], owner_execute
) -> None:
    a, camera = site["a"], site["camera_a"]
    gallery = f"{API}/internal/cameras/{camera}/member-gallery"
    with_photo = await register(ops_client, a, "With Photo")
    await register(ops_client, a, "Without Photo")
    up = await ops_client.put(
        f"{P}/{with_photo['id']}/photo", files={"file": ("p.jpg", JPEG, "image/jpeg")}, headers=unlocked(a)
    )
    assert up.status_code == 200
    off = await ops_client.get(gallery, headers=SERVICE)
    assert off.status_code == 409 and off.json()["code"] == "FACE_RECOGNITION_DISABLED"
    assert (await ops_client.get(gallery)).status_code == 401  # the service token only

    await enable_face_recognition(ops_client, site, owner_execute)
    found = (await ops_client.get(gallery, headers=SERVICE)).json()
    assert found["restricted_area"] is False and found["campus_id"] == str(site["campus_a"])
    assert [m["personnel_id"] for m in found["members"]] == [with_photo["id"]]  # only members with a photo
    picture = await ops_client.get(f"{gallery}/{with_photo['id']}/photo", headers=SERVICE)
    assert picture.status_code == 200 and picture.content == JPEG
    other = await ops_client.get(f"{API}/internal/cameras/{site['camera_b']}/member-gallery", headers=SERVICE)
    assert other.status_code == 409  # campus B has not switched recognition on

    marked = await ops_client.put(
        f"{API}/restricted-access/areas/{site['lobby']}", json={"access_note": "Staff only"}, headers=headers(a)
    )
    assert marked.status_code == 200, marked.text
    assert (await ops_client.get(gallery, headers=SERVICE)).json()["restricted_area"] is True
    await ok(ops_client, a, "DELETE", f"/{with_photo['id']}")  # removed: no longer recognised
    assert (await ops_client.get(gallery, headers=SERVICE)).json()["members"] == []
    gone = await ops_client.get(f"{gallery}/{with_photo['id']}/photo", headers=SERVICE)
    assert gone.status_code == 404
