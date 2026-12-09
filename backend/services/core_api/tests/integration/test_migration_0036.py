"""Migration 0036 on its own scratch database: upgrade → downgrade → upgrade.

Two campuses of one organization with personnel created at different times, one of them inactive: 0036 numbers the
ACTIVE personnel of each campus 1..N in creation order (inactive records get no Member ID), the Picture ID always
equals the Member ID, an active member must have a number, numbers are unique per campus (checked at commit, so a
whole run can shift down in one statement), the new functions get the right privileges, and the migration goes back
to 0035 and forward again cleanly."""

from collections.abc import Iterator
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

from tests.conftest import CORE_API_DIR, DatabaseUrls

SCRATCH = "cctv_migration_0036_roundtrip"
FUNCTIONS = ("app_member_numbers(uuid[])", "app_service_member_gallery(uuid)")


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


def _seed(dsn: str) -> dict[str, UUID]:
    ids = {"org": uuid4(), "a": uuid4(), "b": uuid4()}
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO organizations (id, name) VALUES (%s, 'Round Trip')", (ids["org"],))
        for key in ("a", "b"):
            conn.execute(
                "INSERT INTO campuses (id, organization_id, name, status) VALUES (%s, %s, %s, 'ACTIVE')",
                (ids[key], ids["org"], f"Campus {key}"),
            )
        people = [("a", "Third", "2026-03-01", "ACTIVE"), ("a", "First", "2026-01-01", "ACTIVE"),
                  ("a", "Gone", "2026-02-01", "INACTIVE"), ("a", "Second", "2026-02-15", "ACTIVE"),
                  ("b", "Only B", "2026-05-01", "ACTIVE")]  # fmt: skip
        for n, (campus, name, created, status) in enumerate(people):
            category = conn.execute(
                "SELECT id FROM personnel_categories WHERE campus_id = %s AND code = 'OTHER'", (ids[campus],)
            ).fetchone()[0]
            ids[name] = uuid4()
            conn.execute(
                "INSERT INTO personnel (id, organization_id, campus_id, personnel_code, full_name, category_id, "
                "status, deactivated_at, created_via, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'MANUAL', %s)",
                (ids[name], ids["org"], ids[campus], f"PSN-AAAAAAAAA{n}", name, category, status,
                 created if status == "INACTIVE" else None, f"{created}T10:00:00Z"),
            )  # fmt: skip
    return ids


def _numbers(dsn: str) -> dict[str, tuple[int | None, int | None]]:
    with psycopg.connect(dsn) as conn:
        return {r[0]: (r[1], r[2]) for r in conn.execute("SELECT full_name, member_number, picture_id FROM personnel")}


def _columns(dsn: str) -> set[str]:
    with psycopg.connect(dsn) as conn:
        return {
            r[0]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name IN "
                "('personnel', 'personnel_import_batches') AND column_name IN "
                "('member_number', 'picture_id', 'picture_count')"
            )
        }


def test_0036_round_trip_numbers_constraints_and_functions(
    scratch: tuple[Config, str], database_urls: DatabaseUrls
) -> None:
    config, dsn = scratch
    command.upgrade(config, "0035")
    ids = _seed(dsn)
    command.upgrade(config, "0036")
    assert _columns(dsn) == {"member_number", "picture_id", "picture_count"}
    assert _numbers(dsn) == {
        "First": (1, 1), "Second": (2, 2), "Third": (3, 3), "Gone": (None, None), "Only B": (1, 1)
    }  # fmt: skip
    with psycopg.connect(dsn) as conn:
        with pytest.raises(psycopg.errors.CheckViolation, match="ck_personnel_member_active"):
            conn.execute("UPDATE personnel SET member_number = NULL WHERE id = %s", (ids["First"],))
    with psycopg.connect(dsn) as conn:
        with pytest.raises(psycopg.errors.GeneratedAlways):
            conn.execute("UPDATE personnel SET picture_id = 9 WHERE id = %s", (ids["First"],))
    with pytest.raises(psycopg.errors.UniqueViolation, match="uq_personnel_member_number"):
        with psycopg.connect(dsn) as conn:  # checked at commit
            conn.execute("UPDATE personnel SET member_number = 1 WHERE id = %s", (ids["Second"],))
    with psycopg.connect(dsn) as conn:
        # A run of numbers shifts down in one statement (deferred uniqueness); the Picture ID follows.
        conn.execute("UPDATE personnel SET status = 'INACTIVE', deactivated_at = now(), member_number = NULL "
                     "WHERE id = %s", (ids["First"],))  # fmt: skip
        conn.execute(
            "UPDATE personnel SET member_number = member_number - 1 WHERE campus_id = %s AND status = 'ACTIVE'",
            (ids["a"],),
        )
    assert _numbers(dsn)["Second"] == (1, 1) and _numbers(dsn)["Third"] == (2, 2)

    app, platform = database_urls.app_user, database_urls.platform_user
    with psycopg.connect(dsn) as conn:

        def can(role: str, signature: str) -> bool:
            return bool(
                conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, signature)).fetchone()[0]
            )

        assert all(can(app, f) and not can(platform, f) for f in FUNCTIONS)
        returns = conn.execute(
            "SELECT pg_get_function_result('app_personnel_directory(uuid, text, uuid, text, text, text, uuid, "
            "integer, integer)'::regprocedure)"
        ).fetchone()[0]
    assert "member_number integer" in returns and "picture_id integer" in returns

    command.downgrade(config, "0035")
    assert _columns(dsn) == set()
    with psycopg.connect(dsn) as conn:
        names = {r[0] for r in conn.execute("SELECT proname FROM pg_proc WHERE proname LIKE 'app_%member%'")}
        returns = conn.execute(
            "SELECT pg_get_function_result('app_personnel_directory(uuid, text, uuid, text, text, text, uuid, "
            "integer, integer)'::regprocedure)"
        ).fetchone()[0]
        kept = {r[0] for r in conn.execute("SELECT full_name FROM personnel")}  # records, IDs and photos stay
    assert names == set() and "member_number" not in returns
    assert kept == {"First", "Second", "Third", "Gone", "Only B"}

    command.upgrade(config, "head")
    assert _numbers(dsn) == {
        "Second": (1, 1), "Third": (2, 2), "First": (None, None), "Gone": (None, None), "Only B": (1, 1)
    }  # fmt: skip
