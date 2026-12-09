"""Migration 0034 (decision D-029) on its own scratch database: upgrade → downgrade → upgrade.

Checks the backfill (cameras with a location become ASSIGNED with a Camera ID derived from it, in creation order, with
a System history entry and the counters set; cameras without one become UNASSIGNED with every AI switch off), the
consistency check, the append-only history and the forward-only counters (even for the owner), the privileges
(tenant role: read / add; platform role: nothing) and a clean downgrade and re-upgrade. Erasure with the campus is
tested through the real deletion flow in ``test_camera_inventory.py``."""

from collections.abc import Iterator
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

from tests.conftest import CORE_API_DIR, DatabaseUrls

SCRATCH = "cctv_migration_0034_roundtrip"
TABLES = ("camera_assignment_history", "camera_code_sequences")
FUNCTIONS = ("camera_assignment_history_guard()", "camera_code_sequences_guard()")
COLUMNS = {"mac_address", "assignment_status", "camera_code"}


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


def _seed_0033(dsn: str) -> dict[str, UUID]:
    """A campus with an indoor building (floor level 2, an area on it), an outdoor perimeter (an area) and cameras
    at different levels, created in a known order, all with every AI switch on."""
    ids = {k: uuid4() for k in ("org", "campus", "senate", "floor2", "parking", "perimeter", "gate")}
    cams = ("bp1", "bp2", "gate1", "building", "spare")
    ids |= {k: uuid4() for k in cams}
    org, campus = ids["org"], ids["campus"]
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO organizations (id, name) VALUES (%s, 'Round Trip')", (org,))
        conn.execute("INSERT INTO campuses (id, organization_id, name, status) VALUES (%s, %s, 'Main', 'ACTIVE')",
                     (campus, org))  # fmt: skip
        conn.execute("INSERT INTO buildings (id, organization_id, campus_id, kind, name) VALUES "
                     "(%s, %s, %s, 'INDOOR', 'Senate'), (%s, %s, %s, 'OUTDOOR_PERIMETER', 'Perimeter')",
                     (ids["senate"], org, campus, ids["perimeter"], org, campus))  # fmt: skip
        conn.execute("INSERT INTO floors (id, organization_id, campus_id, building_id, name, level) "
                     "VALUES (%s, %s, %s, %s, 'Second Floor', 2)",
                     (ids["floor2"], org, campus, ids["senate"]))  # fmt: skip
        conn.execute("INSERT INTO areas (id, organization_id, campus_id, building_id, floor_id, name) VALUES "
                     "(%s, %s, %s, %s, %s, 'Basement Parking'), (%s, %s, %s, %s, NULL, 'Main Gate')",
                     (ids["parking"], org, campus, ids["senate"], ids["floor2"],
                      ids["gate"], org, campus, ids["perimeter"]))  # fmt: skip
        links = {
            "bp1": ("area_id", ids["parking"]),
            "bp2": ("area_id", ids["parking"]),
            "gate1": ("area_id", ids["gate"]),
            "building": ("building_id", ids["senate"]),
            "spare": (None, None),
        }
        for order, name in enumerate(cams):
            column, value = links[name]
            created = f"2026-11-0{order + 1}T10:00:00Z"
            link = "" if column is None else f", {column}"
            conn.execute(
                f"INSERT INTO cameras (id, organization_id, campus_id, display_name, created_at{link}) "
                f"VALUES (%s, %s, %s, %s, %s{'' if column is None else ', %s'})",
                (ids[name], org, campus, name, created, *(() if column is None else (value,))),
            )
            conn.execute(
                "INSERT INTO camera_ai_settings (camera_id, organization_id, campus_id, human_detection, "
                "person_reid, weapon_detection, fight_detection, face_recognition, updated_by_name) "
                "VALUES (%s, %s, %s, true, true, true, true, true, 'Test')",
                (ids[name], org, campus),
            )
    return ids


def _present(dsn: str) -> tuple[set[str], set[str], set[str]]:
    with psycopg.connect(dsn) as conn:
        tables = {t for t in TABLES if conn.execute("SELECT to_regclass(%s) IS NOT NULL", (t,)).fetchone()[0]}
        functions = {
            r[0]
            for r in conn.execute(
                "SELECT proname FROM pg_proc WHERE proname IN ('camera_assignment_history_guard', "
                "'camera_code_sequences_guard')"
            )
        }
        columns = {
            r[0]
            for r in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'cameras'")
        }
    return tables, functions, columns & COLUMNS


def _cameras(dsn: str, ids: dict[str, UUID]) -> dict[str, tuple[str, str | None, bool]]:
    by_id = {v: k for k, v in ids.items()}
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "SELECT c.id, c.assignment_status, c.camera_code, s.human_detection OR s.person_reid OR "
            "s.weapon_detection OR s.fight_detection OR s.face_recognition "
            "FROM cameras c JOIN camera_ai_settings s ON s.camera_id = c.id"
        ).fetchall()
    return {by_id[r[0]]: (r[1], r[2], r[3]) for r in rows}


def _raises(dsn: str, sql: str, params: tuple[object, ...] = ()) -> str:
    with psycopg.connect(dsn) as conn, pytest.raises(psycopg.Error) as caught:
        conn.execute(sql, params)
    return str(caught.value)


def test_0034_round_trip_backfill_history_and_privileges(
    scratch: tuple[Config, str], database_urls: DatabaseUrls
) -> None:
    config, dsn = scratch
    command.upgrade(config, "0033")
    ids = _seed_0033(dsn)

    command.upgrade(config, "0034")
    assert _present(dsn) == (set(TABLES), {"camera_assignment_history_guard", "camera_code_sequences_guard"}, COLUMNS)
    expected = {
        "bp1": ("ASSIGNED", "SEN-F02-BP-001", True),
        "bp2": ("ASSIGNED", "SEN-F02-BP-002", True),  # same place: the next number, in creation order
        "gate1": ("ASSIGNED", "PER-OUT-MG-001", True),  # outdoor perimeter: no floor, "OUT"
        "building": ("ASSIGNED", "SEN-ALL-GEN-001", True),  # building only: no floor, no area
        "spare": ("UNASSIGNED", None, False),  # no location: UNASSIGNED and every AI switch off
    }
    assert _cameras(dsn, ids) == expected
    with psycopg.connect(dsn) as conn:
        counters = dict(conn.execute("SELECT prefix, last_value FROM camera_code_sequences").fetchall())
        history = conn.execute(
            "SELECT camera_code, action, acted_by, acted_by_name, building_id, floor_id, area_id, location_label "
            "FROM camera_assignment_history ORDER BY camera_code"
        ).fetchall()
    assert counters == {"SEN-F02-BP": 2, "PER-OUT-MG": 1, "SEN-ALL-GEN": 1}
    assert [h[:2] for h in history] == [
        ("PER-OUT-MG-001", "ASSIGNED"),
        ("SEN-ALL-GEN-001", "ASSIGNED"),
        ("SEN-F02-BP-001", "ASSIGNED"),
        ("SEN-F02-BP-002", "ASSIGNED"),
    ]
    assert all(h[2] is None and h[3].startswith("System") for h in history)
    first = next(h for h in history if h[0] == "SEN-F02-BP-001")
    assert first[4:] == (ids["senate"], ids["floor2"], ids["parking"], "Senate › Second Floor › Basement Parking")

    # Consistency: ASSIGNED ⇔ one location and a Camera ID; MAC and Camera ID formats; unique per campus.
    assert "ck_cameras_assignment" in _raises(dsn, "UPDATE cameras SET camera_code = NULL WHERE id = %s", (ids["bp1"],))
    assert "ck_cameras_assignment" in _raises(
        dsn, "UPDATE cameras SET building_id = %s WHERE id = %s", (ids["senate"], ids["spare"])
    )
    assert "ck_cameras_mac_address" in _raises(
        dsn, "UPDATE cameras SET mac_address = 'a4-14-37-2b-9c-01' WHERE id = %s", (ids["spare"],)
    )
    assert "uq_cameras_code" in _raises(
        dsn, "UPDATE cameras SET camera_code = 'SEN-F02-BP-001' WHERE id = %s", (ids["bp2"],)
    )
    with psycopg.connect(dsn) as conn:
        conn.execute("UPDATE cameras SET mac_address = 'A4:14:37:2B:9C:01' WHERE id = %s", (ids["spare"],))
    assert "uq_cameras_mac" in _raises(
        dsn, "UPDATE cameras SET mac_address = 'A4:14:37:2B:9C:01' WHERE id = %s", (ids["bp1"],)
    )

    # Append-only history and forward-only counters, even for the owner.
    assert "cannot be changed or deleted" in _raises(dsn, "UPDATE camera_assignment_history SET camera_code = "
                                                          "'XXX-F01-GEN-001'")  # fmt: skip
    assert "cannot be changed or deleted" in _raises(dsn, "DELETE FROM camera_assignment_history")
    assert "only moves forward" in _raises(dsn, "UPDATE camera_code_sequences SET last_value = 1")
    assert "cannot be deleted" in _raises(dsn, "DELETE FROM camera_code_sequences")
    with psycopg.connect(dsn) as conn:
        conn.execute("UPDATE camera_code_sequences SET last_value = 3 WHERE prefix = 'SEN-F02-BP'")

    # Privileges: the tenant role reads and adds; the platform role has nothing at all.
    app, platform = database_urls.app_user, database_urls.platform_user
    with psycopg.connect(dsn) as conn:

        def table(role: str, name: str, right: str) -> bool:
            return bool(conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, name, right)).fetchone()[0])

        def function(role: str, signature: str) -> bool:
            return bool(
                conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, signature)).fetchone()[0]
            )

        rights = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
        assert {r: table(app, "camera_assignment_history", r) for r in rights} == {
            "SELECT": True, "INSERT": True, "UPDATE": False, "DELETE": False,
            "TRUNCATE": False, "REFERENCES": False, "TRIGGER": False,
        }  # fmt: skip
        assert {r: table(app, "camera_code_sequences", r) for r in rights} == {
            "SELECT": True, "INSERT": True, "UPDATE": True, "DELETE": False,
            "TRUNCATE": False, "REFERENCES": False, "TRIGGER": False,
        }  # fmt: skip
        assert not any(table(platform, t, r) for t in TABLES for r in rights)
        assert not any(function(role, f) for role in (app, platform) for f in FUNCTIONS)
        forced = conn.execute(
            "SELECT bool_and(relrowsecurity AND relforcerowsecurity) FROM pg_class WHERE relname = ANY (%s)",
            (list(TABLES),),
        ).fetchone()[0]
    assert forced is True

    command.downgrade(config, "0033")
    assert _present(dsn) == (set(), set(), set())
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM cameras").fetchone()[0] == 5  # every camera kept

    command.upgrade(config, "head")
    assert _present(dsn) == (set(TABLES), {"camera_assignment_history_guard", "camera_code_sequences_guard"}, COLUMNS)
    again = _cameras(dsn, ids)
    assert {k: v[:2] for k, v in again.items()} == {k: v[:2] for k, v in expected.items()}  # deterministic
