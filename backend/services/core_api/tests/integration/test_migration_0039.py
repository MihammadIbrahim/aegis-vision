"""Migration 0039 on its own scratch database: upgrade → downgrade → upgrade.

``app_push_claim`` gains the alert's type and priority, which the data-only alarm push carries to the Guard app. The
claiming rules and privileges are unchanged (EXECUTE for the app role only), and the function goes back to its
0030 shape on downgrade."""

from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

from tests.conftest import CORE_API_DIR, DatabaseUrls

SCRATCH = "cctv_migration_0039_roundtrip"
SIGNATURE = "app_push_claim(integer, integer)"
ORIGINAL_COLUMNS = ["notification_id", "user_id", "kind", "alert_id", "incident_id", "created_at", "tokens"]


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


def _seed_notifications(dsn: str, count: int = 2) -> tuple[str, int]:
    """A user with an FCM token and at least ``count`` unread ALERT_NEW notifications about one weapon alert (the
    intake may notify the user too). Returns the alert and the user's notification count."""
    org, campus, camera, user = uuid4(), uuid4(), uuid4(), uuid4()
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO organizations (id, name) VALUES (%s, 'Push Round Trip')", (org,))
        conn.execute("INSERT INTO campuses (id, organization_id, name, status) VALUES (%s, %s, 'Main', 'ACTIVE')",
                     (campus, org))  # fmt: skip
        conn.execute("INSERT INTO cameras (id, organization_id, campus_id, display_name) VALUES (%s, %s, %s, 'Gate')",
                     (camera, org, campus))  # fmt: skip
        conn.execute(
            """INSERT INTO users (id, organization_id, campus_id, role, status, full_name, email, display_id)
               VALUES (%s, %s, %s, 'ADMIN', 'ACTIVE', 'Push Test', 'push@x.test', 'ADM-12345678901')""",
            (user, org, campus),
        )
        alert = conn.execute(
            "SELECT alert_id FROM app_alert_ingest(%s, 'WEAPON', 0.9, %s, %s, NULL, 60)",
            (camera, datetime.now(UTC), "d-" + uuid4().hex),
        ).fetchone()[0]
        conn.execute(
            """INSERT INTO device_push_tokens (organization_id, campus_id, user_id, token, platform, provider)
               VALUES (%s, %s, %s, %s, 'ANDROID', 'FCM')""",
            (org, campus, user, "fcm-token-" + uuid4().hex),
        )
        for _ in range(count):
            conn.execute(
                """INSERT INTO user_notifications (id, organization_id, campus_id, user_id, kind, alert_id, title)
                   VALUES (gen_random_uuid(), %s, %s, %s, 'ALERT_NEW', %s, 'x')""",
                (org, campus, user, alert),
            )
        total = conn.execute("SELECT count(*) FROM user_notifications WHERE user_id = %s", (user,)).fetchone()[0]
    return str(alert), total


def _claim(dsn: str) -> tuple[list[str], list[tuple[object, ...]]]:
    with psycopg.connect(dsn) as conn:
        cursor = conn.execute("SELECT * FROM app_push_claim(1, 600)")
        return [c.name for c in cursor.description or []], cursor.fetchall()


def _privileges(dsn: str, app: str, platform: str) -> tuple[bool, bool, bool]:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            f"""SELECT has_function_privilege(%s, '{SIGNATURE}', 'EXECUTE'),
                       has_function_privilege(%s, '{SIGNATURE}', 'EXECUTE'),
                       (SELECT prosecdef FROM pg_proc WHERE oid = '{SIGNATURE}'::regprocedure)""",
            (app, platform),
        ).fetchone()
    assert row is not None
    return row[0], row[1], row[2]


def test_migration_0039_adds_alert_type_and_priority_to_push_claims(
    scratch: tuple[Config, str], database_urls: DatabaseUrls
) -> None:
    config, dsn = scratch
    app, platform = database_urls.app_user, database_urls.platform_user
    command.upgrade(config, "0038")
    alert, total = _seed_notifications(dsn, count=3)
    assert total >= 3
    columns, rows = _claim(dsn)
    assert columns == ORIGINAL_COLUMNS and len(rows) == 1

    command.upgrade(config, "0039")
    assert _privileges(dsn, app, platform) == (True, False, True)
    columns, rows = _claim(dsn)
    assert columns == [*ORIGINAL_COLUMNS, "alert_type", "alert_priority"]
    assert len(rows) == 1  # still one claim per call (limit 1), never a notification twice
    claimed = dict(zip(columns, rows[0], strict=True))
    assert str(claimed["alert_id"]) == alert and claimed["alert_type"] == "WEAPON"
    assert claimed["alert_priority"] == "HIGH" and len(claimed["tokens"]) == 1  # type: ignore[arg-type]

    command.downgrade(config, "0038")
    assert _privileges(dsn, app, platform) == (True, False, True)
    columns, rows = _claim(dsn)
    assert columns == ORIGINAL_COLUMNS and len(rows) == 1
    claims = 3
    while _claim(dsn)[1]:
        claims += 1
    assert claims == total  # every notification claimed exactly once across the round trip

    command.upgrade(config, "0039")
    assert _claim(dsn)[0][-2:] == ["alert_type", "alert_priority"]
