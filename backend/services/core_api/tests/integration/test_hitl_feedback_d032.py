"""Decision D-032: human-in-the-loop feedback, the 24-hour evidence staging queue and chatbot thumbs (migration 0038).

* Detection metadata (model version, box, raw label) is kept once, for the detection that created the alert.
* A verdict is recorded when staff close an alert: CONFIRMED_THREAT on a resolve; FALSE_ALARM, DUPLICATE or TEST on a
  dismiss. CONFIRMED_THREAT and FALSE_ALARM keep a snapshot that is still on disk for 30 days of offline review.
* "Save to Permanent Vault" is idempotent per alert and kind (also under concurrent clicks) and is audited.
* The hourly cleanup erases temporary snapshots past 24 h unless held for review. It never deletes a database row
  and never touches the vault.
* Chatbot thumbs are owner-scoped and audited; the app role may update only the two feedback columns.
* Migration 0038 goes up, down and up again with Row-Level Security and privileges intact.
"""

# ruff: noqa: F811  (imported fixtures are used as test parameters)

import asyncio
import hashlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from httpx import AsyncClient
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from tests.conftest import CORE_API_DIR, DETECTION_TOKEN, DatabaseUrls, run_as
from tests.integration.test_alerts import call, ok, site  # noqa: F401
from tests.integration.test_assistant import answer, ask
from tests.integration.test_ownership_and_deletion import count, headers, one, ucp  # noqa: F401
from tests.integration.test_video_recordings_evidence import (  # noqa: F401
    SERVICE,
    audit,
    camera_of,
    video_client,
)

API = "/api/v1"
DETECT = {"X-Detection-Token": DETECTION_TOKEN}
JPEG = b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF\x00" + bytes(range(256)) * 4 + b"\xff\xd9"


def snapshot_file(root: Path, org: UUID, campus: UUID, camera: UUID, name: str) -> tuple[str, Path]:
    """A detector snapshot where the cv_inference worker writes it (live tier)."""
    ref = f"{camera}/snapshots/{name}.jpg"
    path = root / "live" / str(org) / str(campus) / ref
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(JPEG + name.encode())
    return ref, path


async def detect(
    client: AsyncClient, camera: UUID, when: datetime, detection_id: str, *, kind: str = "WEAPON", **extra: Any
) -> dict[str, Any]:
    body = {
        "camera_id": str(camera),
        "detection_type": kind,
        "detected_at": when.isoformat(),
        "detection_id": detection_id,
        "confidence": 0.91,
        **extra,
    }
    response = await client.post(f"{API}/internal/detections", json=body, headers=DETECT)
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    return result


BOX = {"x1": 10.0, "y1": 20.0, "x2": 110.0, "y2": 220.0, "frame_width": 640, "frame_height": 480}


# --- Detection metadata and verdicts ------------------------------------------------------------------------------


async def test_detection_metadata_verdicts_and_ml_retention(
    video_client: AsyncClient, ucp: dict[str, Any], owner_query, storage_root: Path
) -> None:
    org, campus = ucp["org"], ucp["campus_a"]
    camera = camera_of(owner_query, campus)
    now = datetime.now(UTC)
    ref, _ = snapshot_file(storage_root, org, campus, camera, "d1")
    created = await detect(
        video_client, camera, now - timedelta(minutes=30), "d1", snapshot_ref=ref,
        model_version="weapon_yolo11-1.2.0", bbox=BOX, raw_label="knife",
    )  # fmt: skip
    assert created["outcome"] == "CREATED"
    alert_id = created["alert_id"]
    # A repeat merged into the open alert never overwrites what the creating detection saw.
    repeat = await detect(
        video_client, camera, now - timedelta(minutes=30) + timedelta(seconds=5), "d2",
        model_version="other-9", bbox={**BOX, "x1": 0.0}, raw_label="pistol",
    )  # fmt: skip
    assert repeat == {"alert_id": alert_id, "outcome": "REPEATED"}
    alert = await ok(video_client, ucp["sa"], "GET", f"/alerts/{alert_id}")
    assert alert["model_version"] == "weapon_yolo11-1.2.0" and alert["detection_raw_label"] == "knife"
    assert alert["detection_bbox"] == BOX and alert["verdict"] is None and alert["has_snapshot"]
    detected = datetime.fromisoformat(alert["detected_at"])
    assert datetime.fromisoformat(alert["snapshot_expires_at"]) == detected + timedelta(hours=24)
    assert alert["snapshot_expired"] is False and alert["ml_feedback_retained_until"] is None
    assert alert["vault_snapshot_id"] is None and alert["vault_clip_id"] is None

    # Older workers send no metadata; a bad box is refused.
    plain = await detect(video_client, camera, now - timedelta(minutes=20), "p1", kind="FIGHT_VIOLENCE")
    plain_alert = await ok(video_client, ucp["a"], "GET", f"/alerts/{plain['alert_id']}")
    assert plain_alert["model_version"] is None and plain_alert["snapshot_expires_at"] is None
    bad = await video_client.post(
        f"{API}/internal/detections",
        json={"camera_id": str(camera), "detection_type": "WEAPON", "detected_at": now.isoformat(),
              "bbox": {**BOX, "x2": 1.0}},
        headers=DETECT,
    )  # fmt: skip
    assert bad.status_code == 422

    # Verdicts must match the action.
    wrong = await call(video_client, ucp["sa"], "POST", f"/alerts/{alert_id}/resolve", {"verdict": "FALSE_ALARM"})
    assert wrong.status_code == 422
    wrong = await call(
        video_client, ucp["sa"], "POST", f"/alerts/{alert_id}/dismiss", {"reason": "x", "verdict": "CONFIRMED_THREAT"}
    )
    assert wrong.status_code == 422
    resolved = await ok(video_client, ucp["sa"], "POST", f"/alerts/{alert_id}/resolve", {"verdict": "CONFIRMED_THREAT"})
    assert resolved["verdict"] == "CONFIRMED_THREAT" and resolved["status"] == "RESOLVED"
    kept = datetime.fromisoformat(resolved["ml_feedback_retained_until"])
    assert timedelta(days=29, hours=23) < kept - datetime.now(UTC) <= timedelta(days=30)
    details = one(
        owner_query,
        "SELECT metadata FROM organization_audit_logs WHERE action = 'ALERT_RESOLVED' AND target_id = %(t)s",
        t=alert_id,
    )
    assert details["verdict"] == "CONFIRMED_THREAT"
    event = one(
        owner_query, "SELECT details FROM alert_events WHERE alert_id = %(a)s AND event_type = 'RESOLVED'", a=alert_id
    )
    assert event == {"note_given": False, "verdict": "CONFIRMED_THREAT"}

    # DUPLICATE and TEST teach nothing; no snapshot means nothing to keep; no verdict stays possible.
    duplicate = await ok(
        video_client, ucp["a"], "POST", f"/alerts/{plain['alert_id']}/dismiss",
        {"reason": "Seen", "verdict": "DUPLICATE"},
    )  # fmt: skip
    assert duplicate["verdict"] == "DUPLICATE" and duplicate["ml_feedback_retained_until"] is None
    ref2, _ = snapshot_file(storage_root, org, campus, camera, "f1")
    false_alarm = await detect(video_client, camera, now - timedelta(minutes=10), "f1", kind="RESTRICTED_AREA",
                               snapshot_ref=ref2)  # fmt: skip
    dismissed = await ok(
        video_client, ucp["sa"], "POST", f"/alerts/{false_alarm['alert_id']}/dismiss",
        {"reason": "Shadow", "verdict": "FALSE_ALARM"},
    )  # fmt: skip
    assert dismissed["verdict"] == "FALSE_ALARM" and dismissed["ml_feedback_retained_until"] is not None
    no_verdict = await detect(video_client, camera, now - timedelta(minutes=5), "n1", kind="FIGHT_VIOLENCE")
    closed = await ok(video_client, ucp["sa"], "POST", f"/alerts/{no_verdict['alert_id']}/dismiss", {"reason": "x"})
    assert closed["verdict"] is None

    # The database repeats the rule.
    with pytest.raises(psycopg.errors.CheckViolation, match="ck_alerts_verdict"):
        owner_query("UPDATE alerts SET verdict = 'CONFIRMED_THREAT' WHERE id = %(a)s", {"a": plain["alert_id"]})
    with pytest.raises(psycopg.errors.CheckViolation, match="ck_alerts_ml_feedback"):
        owner_query(
            "UPDATE alerts SET ml_feedback_retained_until = now() WHERE id = %(a)s", {"a": plain["alert_id"]}
        )


# --- Staging queue and "Save to Permanent Vault" ------------------------------------------------------------------


async def test_staging_queue_and_idempotent_audited_promotion(
    video_client: AsyncClient, ucp: dict[str, Any], owner_query, storage_root: Path
) -> None:
    org, campus = ucp["org"], ucp["campus_a"]
    camera = camera_of(owner_query, campus)
    now = datetime.now(UTC)
    old_ref, _ = snapshot_file(storage_root, org, campus, camera, "old")
    old = await detect(video_client, camera, now - timedelta(hours=30), "old", snapshot_ref=old_ref)
    ref, staged_file = snapshot_file(storage_root, org, campus, camera, "s1")
    first = await detect(video_client, camera, now - timedelta(hours=2), "s1", snapshot_ref=ref)
    ref2, _ = snapshot_file(storage_root, org, campus, camera, "s2")
    second = await detect(video_client, camera, now - timedelta(hours=1), "s2", snapshot_ref=ref2)
    ref3, _ = snapshot_file(storage_root, org, campus, camera, "s3")
    third = await detect(video_client, camera, now - timedelta(minutes=30), "s3", snapshot_ref=ref3)

    staging = await ok(video_client, ucp["sa"], "GET", "/evidence/staging")
    assert [a["id"] for a in staging] == [third["alert_id"], second["alert_id"], first["alert_id"]]  # newest first
    assert old["alert_id"] not in {a["id"] for a in staging}  # outside the 24 hours
    assert all(a["vault_snapshot_id"] is None and a["snapshot_expires_at"] for a in staging)
    assert (await call(video_client, ucp["ga"], "GET", "/evidence/staging")).status_code == 403
    assert await ok(video_client, ucp["b"], "GET", "/evidence/staging") == []

    promoted = await video_client.post(
        f"{API}/evidence/promote-alert", json={"alert_id": first["alert_id"]}, headers=headers(ucp["sa"])
    )
    assert promoted.status_code == 201, promoted.text
    body = promoted.json()
    item = body["evidence"]
    assert body["created"] is True and item["kind"] == "SNAPSHOT" and item["alert_id"] == first["alert_id"]
    assert item["sha256"] == hashlib.sha256(staged_file.read_bytes()).hexdigest()
    vault_file = storage_root / "evidence" / str(org) / str(campus) / item["id"] / "snapshot.jpg"
    assert vault_file.read_bytes() == staged_file.read_bytes()
    assert item["title"].startswith("Weapon at Gate — ")

    again = await video_client.post(
        f"{API}/evidence/promote-alert", json={"alert_id": first["alert_id"], "kind": "SNAPSHOT"},
        headers=headers(ucp["a"]),
    )  # fmt: skip
    assert again.status_code == 200 and again.json() == {"created": False, "evidence": item}
    assert count(owner_query, "SELECT 1 FROM evidence_items WHERE alert_id = %(a)s", a=first["alert_id"]) == 1
    assert audit(owner_query, "EVIDENCE_PROMOTED", ucp["sa"]["id"]) == 1
    assert audit(owner_query, "EVIDENCE_PROMOTED", ucp["a"]["id"]) == 0
    logged = one(
        owner_query,
        "SELECT metadata FROM organization_audit_logs WHERE action = 'EVIDENCE_PROMOTED' AND target_id = %(t)s",
        t=item["id"],
    )
    assert logged["alert_id"] == first["alert_id"] and logged["evidence_id"] == item["id"]
    assert logged["kind"] == "SNAPSHOT"

    # Concurrent clicks still give one item.
    results = await asyncio.gather(
        *(
            video_client.post(
                f"{API}/evidence/promote-alert", json={"alert_id": second["alert_id"]}, headers=headers(who)
            )
            for who in (ucp["a"], ucp["sa"], ucp["a"])
        )
    )
    assert sorted(r.status_code for r in results) == [200, 200, 201]
    assert len({r.json()["evidence"]["id"] for r in results}) == 1
    assert count(owner_query, "SELECT 1 FROM evidence_items WHERE alert_id = %(a)s", a=second["alert_id"]) == 1
    assert count(owner_query, "SELECT 1 FROM organization_audit_logs WHERE action = 'EVIDENCE_PROMOTED'") == 2

    # A snapshot already saved by hand is returned, not copied again.
    manual = await ok(
        video_client, ucp["a"], "POST", "/evidence/from-alert",
        {"alert_id": third["alert_id"], "kind": "SNAPSHOT", "title": "By hand"},
    )  # fmt: skip
    reused = await ok(video_client, ucp["sa"], "POST", "/evidence/promote-alert", {"alert_id": third["alert_id"]})
    assert reused == {"created": False, "evidence": manual}

    staging = {a["id"]: a for a in await ok(video_client, ucp["a"], "GET", "/evidence/staging")}
    assert staging[first["alert_id"]]["vault_snapshot_id"] == item["id"]
    assert staging[third["alert_id"]]["vault_snapshot_id"] == manual["id"]
    detail = await ok(video_client, ucp["a"], "GET", f"/alerts/{first['alert_id']}")
    assert detail["vault_snapshot_id"] == item["id"]

    # Another campus, a Guard and an unknown alert cannot promote.
    other = await call(video_client, ucp["b"], "POST", "/evidence/promote-alert", {"alert_id": first["alert_id"]})
    assert other.status_code == 404
    guard = await call(video_client, ucp["ga"], "POST", "/evidence/promote-alert", {"alert_id": first["alert_id"]})
    assert guard.status_code == 403
    unknown = await call(video_client, ucp["a"], "POST", "/evidence/promote-alert", {"alert_id": str(uuid4())})
    assert unknown.status_code == 404
    # The database allows only one promoted item per alert and kind.
    with pytest.raises(psycopg.errors.UniqueViolation, match="uq_evidence_promoted"):
        owner_query(
            "INSERT INTO evidence_items (id, organization_id, campus_id, kind, title, source, alert_id, camera_name, "
            "covers_from, covers_to, relative_path, media_type, size_bytes, sha256, saved_by_name, "
            "promoted_from_alert) SELECT gen_random_uuid(), organization_id, campus_id, kind, title, source, "
            "alert_id, camera_name, covers_from, covers_to, relative_path || 'x', media_type, size_bytes, sha256, "
            "saved_by_name, true FROM evidence_items WHERE id = %(i)s",
            {"i": item["id"]},
        )


# --- Hourly cleanup ---------------------------------------------------------------------------------------------------


def _row_counts(owner_query) -> dict[str, int]:
    tables = ("alerts", "alert_events", "alert_recipients", "organization_audit_logs", "evidence_items")
    return {t: one(owner_query, f"SELECT count(*) FROM {t}") for t in tables}


async def test_hourly_cleanup_preserves_rows_vault_and_ml_review_snapshots(
    video_client: AsyncClient, ucp: dict[str, Any], owner_query, owner_execute, storage_root: Path
) -> None:
    org, campus = ucp["org"], ucp["campus_a"]
    camera = camera_of(owner_query, campus)
    now = datetime.now(UTC)
    plan = [  # (name, age): created oldest first so none merges into another
        ("expired", timedelta(hours=40)),
        ("promoted", timedelta(hours=35)),
        ("held", timedelta(hours=30)),
        ("hold_over", timedelta(hours=28)),
        ("dismissed", timedelta(hours=26)),
        ("recent", timedelta(hours=1)),
    ]
    alerts: dict[str, str] = {}
    files: dict[str, Path] = {}
    for name, age in plan:
        ref, files[name] = snapshot_file(storage_root, org, campus, camera, name)
        alerts[name] = (await detect(video_client, camera, now - age, name, snapshot_ref=ref))["alert_id"]
    promoted = await ok(video_client, ucp["a"], "POST", "/evidence/promote-alert", {"alert_id": alerts["promoted"]})
    vault_file = storage_root / "evidence" / str(org) / str(campus) / promoted["evidence"]["id"] / "snapshot.jpg"
    await ok(video_client, ucp["a"], "POST", f"/alerts/{alerts['held']}/resolve", {"verdict": "CONFIRMED_THREAT"})
    await ok(
        video_client, ucp["a"], "POST", f"/alerts/{alerts['hold_over']}/dismiss",
        {"reason": "Shadow", "verdict": "FALSE_ALARM"},
    )  # fmt: skip
    owner_execute(
        "UPDATE alerts SET ml_feedback_retained_until = now() - interval '1 minute' WHERE id = %(a)s",
        {"a": alerts["hold_over"]},
    )
    await ok(
        video_client, ucp["a"], "POST", f"/alerts/{alerts['dismissed']}/dismiss", {"reason": "Drill", "verdict": "TEST"}
    )
    before = _row_counts(owner_query)

    assert (await video_client.post(f"{API}/internal/alerts/purge-snapshots")).status_code == 401
    purged = await video_client.post(f"{API}/internal/alerts/purge-snapshots", headers=SERVICE)
    assert purged.status_code == 200, purged.text
    assert purged.json() == {"expired": 4, "files_removed": 4, "failed": 0}

    gone = {"expired", "promoted", "hold_over", "dismissed"}
    for name, path in files.items():
        assert path.exists() is (name not in gone), name
    assert vault_file.is_file()  # the vault copy is independent of the staging file
    assert _row_counts(owner_query) == before  # no alert, event, recipient, audit or evidence row was deleted
    rows = owner_query("SELECT id FROM alerts WHERE snapshot_expired AND campus_id = %(c)s", {"c": campus})
    expired = {str(r[0]) for r in rows}
    assert expired == {alerts[n] for n in gone}
    again = await video_client.post(f"{API}/internal/alerts/purge-snapshots", headers=SERVICE)
    assert again.json() == {"expired": 0, "files_removed": 0, "failed": 0}

    # An expired snapshot can no longer be held for review.
    late = await ok(
        video_client, ucp["a"], "POST", f"/alerts/{alerts['expired']}/resolve", {"verdict": "CONFIRMED_THREAT"}
    )
    assert late["verdict"] == "CONFIRMED_THREAT" and late["ml_feedback_retained_until"] is None
    assert late["snapshot_expired"] is True and late["has_snapshot"] is True


# --- Chatbot thumbs ---------------------------------------------------------------------------------------------------


async def test_chatbot_thumbs_are_owner_scoped_and_audited(
    registration_client: AsyncClient, site: dict[str, Any], owner_query, app_role_engine: Any
) -> None:
    exchange = await ask(registration_client, site["a"], "How many alerts this month?")
    message = answer(exchange)
    assert message["user_feedback"] is None
    path = f"/assistant/messages/{message['id']}/feedback"

    up = await ok(registration_client, site["a"], "PATCH", path, {"feedback": "UP"})
    assert up["user_feedback"] == "UP" and up["feedback_at"] and up["id"] == message["id"]
    down = await ok(registration_client, site["a"], "PATCH", path, {"feedback": "DOWN"})
    assert down["user_feedback"] == "DOWN"
    detail = await ok(registration_client, site["a"], "GET", f"/assistant/sessions/{exchange['session_id']}")
    assert [m["user_feedback"] for m in detail["messages"]] == [None, "DOWN"]
    cleared = await ok(registration_client, site["a"], "PATCH", path, {"feedback": None})
    assert cleared["user_feedback"] is None and cleared["feedback_at"] is None

    question = exchange["user_message"]["id"]
    not_an_answer = await call(
        registration_client, site["a"], "PATCH", f"/assistant/messages/{question}/feedback", {"feedback": "UP"}
    )
    assert not_an_answer.status_code == 404 and not_an_answer.json()["code"] == "ASSISTANT_MESSAGE_NOT_FOUND"
    for other, status in ((site["sa"], 404), (site["b"], 404), (site["ga"], 403)):
        response = await call(registration_client, other, "PATCH", path, {"feedback": "UP"})
        assert response.status_code == status, other
    invalid = await call(registration_client, site["a"], "PATCH", path, {"feedback": "MAYBE"})
    assert invalid.status_code == 422
    actions = owner_query(
        "SELECT metadata FROM organization_audit_logs WHERE action = 'ASSISTANT_FEEDBACK' AND actor_user_id = %(u)s "
        "ORDER BY occurred_at",
        {"u": site["a"]["id"]},
    )
    assert [r[0]["feedback"] for r in actions] == ["UP", "DOWN", None]
    assert owner_query("SELECT user_feedback FROM ai_chat_messages WHERE id = %(m)s", {"m": message["id"]}) == [(None,)]

    # The database: only the two feedback columns, only in the owner's own chat.
    with pytest.raises(DBAPIError, match="permission denied"):
        await run_as(
            app_role_engine, site["a"]["id"], f"UPDATE ai_chat_messages SET content = 'x' WHERE id = '{message['id']}'"
        )
    _, changed = await run_as(
        app_role_engine,
        site["sa"]["id"],
        f"UPDATE ai_chat_messages SET user_feedback = 'UP', feedback_at = now() WHERE id = '{message['id']}'",
    )
    assert changed == 0
    with pytest.raises(DBAPIError, match="ck_ai_chat_messages_feedback"):
        await run_as(
            app_role_engine,
            site["a"]["id"],
            f"UPDATE ai_chat_messages SET user_feedback = 'UP', feedback_at = now() WHERE id = '{question}'",
        )


# --- Migration 0038 round trip -------------------------------------------------------------------------------------

SCRATCH = "cctv_migration_0038_roundtrip"
FUNCTIONS = (
    "app_alert_detection_details(uuid, text, jsonb, text, integer)",
    "app_alert_snapshots_due(integer, integer)",
    "app_alert_snapshots_expire(uuid[])",
)
ALERT_COLUMNS = {
    "model_version", "detection_bbox", "detection_raw_label", "verdict", "snapshot_expired", "snapshot_expires_at",
    "ml_feedback_retained_until",
}  # fmt: skip


@pytest.fixture
def scratch(database_urls: DatabaseUrls) -> Iterator[tuple[Config, str]]:
    with psycopg.connect(database_urls.owner_server, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{SCRATCH}" WITH (FORCE)')
        conn.execute(f'CREATE DATABASE "{SCRATCH}"')
    owner = make_url(database_urls.owner_server).set(database=SCRATCH)
    config = Config(str(CORE_API_DIR / "alembic.ini"))
    url = owner.set(drivername="postgresql+psycopg").render_as_string(hide_password=False)
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    config.attributes["configure_logging"] = False
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("APP_DB_USER", database_urls.app_user)
        mp.setenv("PLATFORM_DB_USER", database_urls.platform_user)
        yield config, owner.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(database_urls.owner_server, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{SCRATCH}" WITH (FORCE)')


def _state(dsn: str, app: str, platform: str) -> dict[str, Any]:
    with psycopg.connect(dsn) as conn:
        columns = {
            r[0]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'alerts' AND column_name = ANY(%s)",
                (list(ALERT_COLUMNS),),
            )
        }
        extra = {
            r[0]
            for r in conn.execute(
                "SELECT table_name || '.' || column_name FROM information_schema.columns WHERE "
                "(table_name = 'evidence_items' AND column_name = 'promoted_from_alert') OR "
                "(table_name = 'ai_chat_messages' AND column_name IN ('user_feedback', 'feedback_at'))"
            )
        }
        functions = {
            f: (
                conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (app, f)).fetchone()[0],
                conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (platform, f)).fetchone()[0],
            )
            for f in FUNCTIONS
            if conn.execute("SELECT to_regprocedure(%s)", (f,)).fetchone()[0] is not None
        }
        rls = {
            r[0]: (r[1], r[2])
            for r in conn.execute(
                "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname IN ('alerts', 'evidence_items', 'ai_chat_messages', 'ai_chat_sessions')"
            )
        }
        policies = {
            r[0]
            for r in conn.execute(
                "SELECT policyname FROM pg_policies WHERE tablename IN ('alerts', 'evidence_items', 'ai_chat_messages')"
            )
        }
        feedback_update = bool(
            extra
            and conn.execute(
                "SELECT has_column_privilege(%s, 'ai_chat_messages', 'user_feedback', 'UPDATE')", (app,)
            ).fetchone()[0]
        )
        content_update = conn.execute(
            "SELECT has_column_privilege(%s, 'ai_chat_messages', 'content', 'UPDATE')", (app,)
        ).fetchone()[0]
    return {
        "columns": columns, "extra": extra, "functions": functions, "rls": rls, "policies": policies,
        "feedback_update": feedback_update, "content_update": content_update,
    }  # fmt: skip


def test_migration_0038_round_trips_with_rls_intact(scratch: tuple[Config, str], database_urls: DatabaseUrls) -> None:
    config, dsn = scratch
    app, platform = database_urls.app_user, database_urls.platform_user
    command.upgrade(config, "0037")
    org, campus, camera = uuid4(), uuid4(), uuid4()
    detected = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO organizations (id, name) VALUES (%s, 'Round Trip')", (org,))
        conn.execute("INSERT INTO campuses (id, organization_id, name, status) VALUES (%s, %s, 'Main', 'ACTIVE')",
                     (campus, org))  # fmt: skip
        conn.execute("INSERT INTO cameras (id, organization_id, campus_id, display_name) VALUES (%s, %s, %s, 'Gate')",
                     (camera, org, campus))  # fmt: skip
        with_snapshot = conn.execute(
            "SELECT alert_id FROM app_alert_ingest(%s, 'WEAPON', 0.9, %s, 'a', 'cam/snapshots/a.jpg', 60)",
            (camera, detected),
        ).fetchone()[0]
        without = conn.execute(
            "SELECT alert_id FROM app_alert_ingest(%s, 'FIGHT_VIOLENCE', 0.9, %s, 'b', NULL, 60)", (camera, detected)
        ).fetchone()[0]
    before = _state(dsn, app, platform)
    assert before["columns"] == set() and before["extra"] == set() and before["functions"] == {}

    command.upgrade(config, "0038")
    after = _state(dsn, app, platform)
    assert after["columns"] == ALERT_COLUMNS
    assert after["extra"] == {
        "evidence_items.promoted_from_alert", "ai_chat_messages.user_feedback", "ai_chat_messages.feedback_at"
    }  # fmt: skip
    assert after["functions"] == {f: (True, False) for f in FUNCTIONS}
    assert after["rls"] == before["rls"] and after["policies"] == before["policies"]
    assert after["feedback_update"] and not after["content_update"]
    with psycopg.connect(dsn) as conn:
        expiry = dict(conn.execute("SELECT id, snapshot_expires_at FROM alerts").fetchall())
        expired_flags = {r[0] for r in conn.execute("SELECT snapshot_expired FROM alerts")}
        due = conn.execute("SELECT alert_id FROM app_alert_snapshots_due(86400, 10)").fetchall()
    assert expiry == {with_snapshot: detected + timedelta(hours=24), without: None}  # backfilled
    assert expired_flags == {False} and [r[0] for r in due] == [with_snapshot]

    command.downgrade(config, "0037")
    reverted = _state(dsn, app, platform)
    assert reverted["columns"] == set() and reverted["extra"] == set() and reverted["functions"] == {}
    assert reverted["rls"] == before["rls"] and reverted["policies"] == before["policies"]
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM alerts").fetchone()[0] == 2  # alerts stay

    command.upgrade(config, "0038")
    again = _state(dsn, app, platform)
    assert again == after
