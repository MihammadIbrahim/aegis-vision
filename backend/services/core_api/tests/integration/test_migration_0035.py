"""Migration 0035 on its own scratch database: upgrade → downgrade → upgrade.

At 0034, *Main Gate* and *Maintenance Garage* (both ``MG``) shared one counter (``PER-OUT-MG-001`` / ``-002``) and one
prefix was generated but never used. 0035 gives the shared counter to the place that used it first (lowest number),
keeps the unused counter unowned (claimable, numbers kept), adds the functions with the right privileges (tenant:
Camera ID at a moment, Admin-set Supervisor password; platform: worker activity counts only), extends the deletion
export, lets a counter keep its place for good, and goes back to 0034 cleanly."""

from collections.abc import Iterator
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

from tests.conftest import CORE_API_DIR, DatabaseUrls

SCRATCH = "cctv_migration_0035_roundtrip"
COLUMNS = {"building_id", "floor_id", "area_id"}
APP_FUNCTIONS = ("app_camera_code_at(uuid, timestamp with time zone)", "app_staff_set_supervisor_password(uuid, text)")
PLATFORM_FUNCTIONS = ("platform_worker_activity(integer)",)
KEPT_EXPORT_SECTIONS = ("alerts", "manual_reports", "personnel", "restricted_areas", "locations")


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


def _seed_0034(dsn: str) -> dict[str, UUID]:
    ids = {k: uuid4() for k in ("org", "campus", "perimeter", "gate", "garage", "cam_gate", "cam_garage")}
    org, campus = ids["org"], ids["campus"]
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO organizations (id, name) VALUES (%s, 'Round Trip')", (org,))
        conn.execute(
            "INSERT INTO campuses (id, organization_id, name, status) VALUES (%s, %s, 'Main', 'ACTIVE')", (campus, org)
        )
        conn.execute(
            "INSERT INTO buildings (id, organization_id, campus_id, kind, name) "
            "VALUES (%s, %s, %s, 'OUTDOOR_PERIMETER', 'Perimeter')",
            (ids["perimeter"], org, campus),
        )
        for key, name in (("gate", "Main Gate"), ("garage", "Maintenance Garage")):
            conn.execute(
                "INSERT INTO areas (id, organization_id, campus_id, building_id, name) VALUES (%s, %s, %s, %s, %s)",
                (ids[key], org, campus, ids["perimeter"], name),
            )
        for order, (cam, place) in enumerate((("cam_gate", "gate"), ("cam_garage", "garage"))):
            conn.execute(
                "INSERT INTO cameras (id, organization_id, campus_id, display_name, created_at, area_id) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (ids[cam], org, campus, cam, f"2026-11-0{order + 1}T10:00:00Z", ids[place]),
            )
    return ids


def _state(dsn: str) -> tuple[set[str], set[str]]:
    with psycopg.connect(dsn) as conn:
        columns = {
            r[0]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'camera_code_sequences'"
            )
        }
        functions = {
            r[0]
            for r in conn.execute(
                "SELECT proname FROM pg_proc WHERE proname IN ('app_camera_code_at', "
                "'app_staff_set_supervisor_password', 'platform_worker_activity')"
            )
        }
    return columns & COLUMNS, functions


def test_0035_round_trip_place_counters_functions_and_export(
    scratch: tuple[Config, str], database_urls: DatabaseUrls
) -> None:
    config, dsn = scratch
    command.upgrade(config, "0033")
    ids = _seed_0034(dsn)
    command.upgrade(config, "0034")  # backfill: one shared counter PER-OUT-MG for both places
    with psycopg.connect(dsn) as conn:
        codes = dict(conn.execute("SELECT display_name, camera_code FROM cameras").fetchall())
        conn.execute(
            "INSERT INTO camera_code_sequences (organization_id, campus_id, prefix, last_value) "
            "VALUES (%s, %s, 'PER-OUT-NG', 4)",
            (ids["org"], ids["campus"]),
        )
    assert codes == {"cam_gate": "PER-OUT-MG-001", "cam_garage": "PER-OUT-MG-002"}

    command.upgrade(config, "0035")
    assert _state(dsn) == (
        COLUMNS,
        {"app_camera_code_at", "app_staff_set_supervisor_password", "platform_worker_activity"},
    )
    with psycopg.connect(dsn) as conn:
        counters = {
            r[0]: r[1:]
            for r in conn.execute(
                "SELECT prefix, last_value, building_id, area_id FROM camera_code_sequences ORDER BY prefix"
            )
        }
        # The counter goes to the place whose Camera ID used it first; the unused one stays unowned.
        assert counters == {"PER-OUT-MG": (2, ids["perimeter"], ids["gate"]), "PER-OUT-NG": (4, None, None)}
        # A counter keeps its place once it has one; numbers still only move forward.
        with pytest.raises(psycopg.Error, match="keeps its place"):
            conn.execute(
                "UPDATE camera_code_sequences SET area_id = %s, last_value = 3 WHERE prefix = 'PER-OUT-MG'",
                (ids["garage"],),
            )
    with psycopg.connect(dsn) as conn:
        with pytest.raises(psycopg.Error, match="only moves forward"):
            conn.execute("UPDATE camera_code_sequences SET last_value = 1 WHERE prefix = 'PER-OUT-MG'")
    with psycopg.connect(dsn) as conn:
        # An unowned counter can be claimed once (with its next number).
        conn.execute(
            "UPDATE camera_code_sequences SET building_id = %s, area_id = %s, last_value = 5 "
            "WHERE prefix = 'PER-OUT-NG'",
            (ids["perimeter"], ids["garage"]),
        )
        with pytest.raises(psycopg.errors.UniqueViolation, match="uq_camera_code_sequences_location"):
            conn.execute(
                "INSERT INTO camera_code_sequences (organization_id, campus_id, prefix, last_value, "
                "building_id, area_id) VALUES (%s, %s, 'PER-OUT-XX', 1, %s, %s)",
                (ids["org"], ids["campus"], ids["perimeter"], ids["garage"]),
            )

    app, platform = database_urls.app_user, database_urls.platform_user
    with psycopg.connect(dsn) as conn:

        def can(role: str, signature: str) -> bool:
            return bool(
                conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, signature)).fetchone()[0]
            )

        assert all(can(app, f) and not can(platform, f) for f in APP_FUNCTIONS)
        assert all(can(platform, f) and not can(app, f) for f in PLATFORM_FUNCTIONS)
        export = conn.execute("SELECT prosrc FROM pg_proc WHERE proname = 'app_admin_deletion_export'").fetchone()[0]
        activity = conn.execute("SELECT * FROM platform_worker_activity(300)").fetchone()
    assert "'mac_address', c.mac_address" in export and "'camera_assignment_history'" in export
    assert all(f"'{key}'" in export for key in KEPT_EXPORT_SECTIONS)  # 0015's and 0017's sections stay
    assert activity == (0, None, 0, None)

    command.downgrade(config, "0034")
    assert _state(dsn) == (set(), set())
    with psycopg.connect(dsn) as conn:
        export = conn.execute("SELECT prosrc FROM pg_proc WHERE proname = 'app_admin_deletion_export'").fetchone()[0]
        prefixes = {r[0] for r in conn.execute("SELECT prefix FROM camera_code_sequences")}
        # 0034's guard again: numbers only move forward, no place columns.
        with pytest.raises(psycopg.Error, match="only moves forward"):
            conn.execute("UPDATE camera_code_sequences SET last_value = 1 WHERE prefix = 'PER-OUT-MG'")
    assert "camera_assignment_history" not in export and prefixes == {"PER-OUT-MG", "PER-OUT-NG"}
    assert all(f"'{key}'" in export for key in KEPT_EXPORT_SECTIONS)  # back to 0017's export, not an older one

    command.upgrade(config, "head")
    assert _state(dsn) == (
        COLUMNS,
        {"app_camera_code_at", "app_staff_set_supervisor_password", "platform_worker_activity"},
    )
    with psycopg.connect(dsn) as conn:
        owners = dict(conn.execute("SELECT prefix, area_id FROM camera_code_sequences").fetchall())
    assert owners == {"PER-OUT-MG": ids["gate"], "PER-OUT-NG": None}  # the backfill runs again, the same way
