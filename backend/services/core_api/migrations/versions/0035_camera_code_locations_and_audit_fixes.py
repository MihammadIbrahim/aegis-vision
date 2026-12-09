"""Location-scoped Camera ID counters, Camera IDs on every record, Admin-set Supervisor passwords, D-029 data in the
deletion export, platform worker activity (audit fixes after decision D-029).

* ``camera_code_sequences`` gains the exact place it counts for (``building_id``, ``floor_id``, ``area_id``; one
  counter per place, ``uq_camera_code_sequences_location``). The Camera ID prefix stays unique per campus, so two
  places whose names abbreviate the same way (*Main Gate* and *Maintenance Garage*, both ``MG``) each get their own
  prefix and their own ``001, 002, …``: the first keeps ``PER-OUT-MG``, the next one gets ``PER-OUT-MG2`` (then
  ``MG3`` …). A place keeps its prefix from its first Generate ID on. **Backfill:** each existing counter is given to
  the place whose Camera ID used it first (lowest number, from the assignment history); a counter no place can be
  traced to stays unowned and is claimed — with its number kept — by the next place that derives that prefix. The
  trigger still lets a counter only grow; its place can be set once (when unowned) and never changed.
* ``app_camera_code_at(camera_id, at)``: the Camera ID the camera had at that moment, from the assignment history
  (NULL while it was unassigned). Entries written by the 0034 backfill count from before they were written (the
  camera had that place before D-029). Callers of the campus only (Admins, Supervisors, Guards), so alerts, cases,
  recordings, evidence, person search and notifications show the Camera ID of their time, never a later one.
* ``app_staff_set_supervisor_password(supervisor_user_id, password_hash)``: an active Admin sets the password of an
  active Supervisor of the same campus (earlier sessions stop, the lock clears, pending profile changes are
  superseded) — like ``app_staff_set_guard_password`` (0018), Admins only.
* ``app_admin_deletion_export``: each camera also lists ``mac_address``, ``assignment_status`` and ``camera_code``,
  and the export gains ``camera_assignment_history`` (every entry of the campus).
* ``platform_worker_activity(recent_seconds)``: for the Super Admin's health page, counts only — how many cameras the
  video ingestion service and the vision workers reported on recently, and when they last reported. No organization,
  camera or place is returned. Platform role only.

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-02
"""

import importlib.util
import os
import re
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

import sqlalchemy as sa
from alembic import op

revision: str = "0035"
down_revision: str | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ZERO = "'00000000-0000-0000-0000-000000000000'::uuid"


def _role(variable: str, default: str) -> str:
    role = os.environ.get(variable, default)
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", role):
        raise ValueError(f"Invalid {variable} role name: {role!r}")
    return role


def _load(filename: str) -> ModuleType:
    path = Path(__file__).with_name(filename)
    spec = importlib.util.spec_from_file_location(f"_revision_{filename[:4]}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- Location-scoped counters ---------------------------------------------------------------------------------

_SEQUENCE_COLUMNS = [
    """ALTER TABLE camera_code_sequences
           ADD COLUMN building_id uuid,
           ADD COLUMN floor_id    uuid,
           ADD COLUMN area_id     uuid,
           ADD CONSTRAINT ck_camera_code_sequences_location
               CHECK (building_id IS NOT NULL OR (floor_id IS NULL AND area_id IS NULL))""",
    f"""CREATE UNIQUE INDEX uq_camera_code_sequences_location ON camera_code_sequences
           (organization_id, campus_id, building_id, COALESCE(floor_id, {_ZERO}), COALESCE(area_id, {_ZERO}))
        WHERE building_id IS NOT NULL""",
]

# Every place a Camera ID was used at, with its number: new IDs (ASSIGNED / REASSIGNED) and replaced ones.
_USED = """SELECT organization_id, campus_id, prefix, building_id, floor_id, area_id, min(seq) AS first_seq
             FROM (SELECT h.organization_id, h.campus_id, regexp_replace(h.camera_code, '-[0-9]+$', '') AS prefix,
                          h.building_id, h.floor_id, h.area_id,
                          substring(h.camera_code from '[0-9]+$')::bigint AS seq
                     FROM camera_assignment_history h
                    WHERE h.action IN ('ASSIGNED', 'REASSIGNED')
                   UNION ALL
                   SELECT h.organization_id, h.campus_id,
                          regexp_replace(h.previous_camera_code, '-[0-9]+$', ''),
                          h.previous_building_id, h.previous_floor_id, h.previous_area_id,
                          substring(h.previous_camera_code from '[0-9]+$')::bigint
                     FROM camera_assignment_history h
                    WHERE h.action = 'REASSIGNED') used
            GROUP BY organization_id, campus_id, prefix, building_id, floor_id, area_id
            ORDER BY organization_id, campus_id, prefix, first_seq"""


def _backfill_locations() -> None:
    bind = op.get_bind()
    op.execute("ALTER TABLE camera_code_sequences NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE camera_assignment_history NO FORCE ROW LEVEL SECURITY")
    owned: set[tuple[object, ...]] = set()  # places that already own a counter
    given: set[tuple[object, ...]] = set()  # counters already given to a place
    for row in bind.execute(sa.text(_USED)).all():
        counter = (row.organization_id, row.campus_id, row.prefix)
        place = (row.organization_id, row.campus_id, row.building_id, row.floor_id, row.area_id)
        if counter in given or place in owned:
            continue  # the lowest number wins; a place renamed in between keeps its first prefix
        bind.execute(
            sa.text(
                "UPDATE camera_code_sequences SET building_id = :building, floor_id = :floor, area_id = :area "
                "WHERE organization_id = :org AND campus_id = :campus AND prefix = :prefix AND building_id IS NULL"
            ),
            {
                "building": row.building_id,
                "floor": row.floor_id,
                "area": row.area_id,
                "org": row.organization_id,
                "campus": row.campus_id,
                "prefix": row.prefix,
            },
        )
        given.add(counter)
        owned.add(place)
    op.execute("ALTER TABLE camera_assignment_history FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE camera_code_sequences FORCE ROW LEVEL SECURITY")


# Forward-only counters; the place is set once (while unowned) and never changed. Replaces 0034's version.
_SEQUENCE_GUARD = """CREATE OR REPLACE FUNCTION camera_code_sequences_guard() RETURNS trigger
       LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
       BEGIN
           IF TG_OP = 'DELETE' THEN
               IF NOT EXISTS (SELECT 1 FROM campuses c
                               WHERE c.organization_id = OLD.organization_id AND c.id = OLD.campus_id) THEN
                   RETURN OLD;
               END IF;
               RAISE EXCEPTION 'A Camera ID sequence cannot be deleted.'
                   USING ERRCODE = 'integrity_constraint_violation';
           END IF;
           IF NEW.organization_id <> OLD.organization_id OR NEW.campus_id <> OLD.campus_id
              OR NEW.prefix <> OLD.prefix OR NEW.last_value <= OLD.last_value THEN
               RAISE EXCEPTION 'A Camera ID sequence only moves forward.'
                   USING ERRCODE = 'integrity_constraint_violation';
           END IF;
           IF OLD.building_id IS NOT NULL AND (NEW.building_id IS DISTINCT FROM OLD.building_id
                   OR NEW.floor_id IS DISTINCT FROM OLD.floor_id OR NEW.area_id IS DISTINCT FROM OLD.area_id) THEN
               RAISE EXCEPTION 'A Camera ID sequence keeps its place.'
                   USING ERRCODE = 'integrity_constraint_violation';
           END IF;
           RETURN NEW;
       END $$"""

# The backfill may leave rows unowned; nothing else updates rows without moving them forward.
_ALLOW_BACKFILL_UPDATE = "ALTER TABLE camera_code_sequences DISABLE TRIGGER trg_camera_code_sequences_monotonic"
_RESTORE_TRIGGER = "ALTER TABLE camera_code_sequences ENABLE TRIGGER trg_camera_code_sequences_monotonic"

# --- Camera ID at a moment ------------------------------------------------------------------------------------

_CODE_AT = """CREATE FUNCTION app_camera_code_at(p_camera_id uuid, p_at timestamptz) RETURNS text
       LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
           SELECT code FROM (
               (SELECT CASE WHEN h.action = 'UNASSIGNED' THEN NULL ELSE h.camera_code END AS code, 1 AS pick
                  FROM camera_assignment_history h
                 WHERE h.camera_id = p_camera_id AND h.acted_at <= p_at
                   AND h.organization_id = app_actor_org_id() AND h.campus_id = app_actor_campus_id()
                 ORDER BY h.acted_at DESC, h.id DESC LIMIT 1)
               UNION ALL
               -- Before its first entry: the 0034 backfill (no actor) stands for the place the camera already had.
               (SELECT h.camera_code, 2
                  FROM camera_assignment_history h
                 WHERE h.camera_id = p_camera_id AND h.acted_by IS NULL
                   AND h.organization_id = app_actor_org_id() AND h.campus_id = app_actor_campus_id()
                 ORDER BY h.acted_at, h.id LIMIT 1)
           ) found
           ORDER BY pick LIMIT 1
       $$"""

# --- Admins set a Supervisor's password ------------------------------------------------------------------------

_ACTOR_IS_ACTIVE_ADMIN = """EXISTS (
    SELECT 1 FROM users u
      JOIN organizations o ON o.id = u.organization_id
      JOIN campuses ca ON ca.organization_id = u.organization_id AND ca.id = u.campus_id
     WHERE u.id = app_current_user_id() AND u.role = 'ADMIN'
       AND u.status = 'ACTIVE' AND ca.status = 'ACTIVE' AND o.status = 'ACTIVE')"""

_SUPERVISOR_PASSWORD = f"""CREATE FUNCTION app_staff_set_supervisor_password(p_supervisor_user_id uuid,
                                                                    p_password_hash text)
       RETURNS text
       LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
       BEGIN
           IF NOT {_ACTOR_IS_ACTIVE_ADMIN} THEN
               RETURN 'NOT_AUTHORIZED';
           END IF;
           IF p_password_hash IS NULL OR p_password_hash NOT LIKE '$argon2id$%' THEN
               RAISE EXCEPTION 'not an argon2id hash' USING ERRCODE = 'invalid_parameter_value';
           END IF;
           IF NOT EXISTS (
               SELECT 1 FROM users s
                WHERE s.id = p_supervisor_user_id AND s.role = 'SUPERVISOR' AND s.status = 'ACTIVE'
                  AND s.organization_id = app_actor_org_id() AND s.campus_id = app_actor_campus_id()) THEN
               RETURN 'NOT_FOUND';
           END IF;
           UPDATE user_credentials c
              SET password_hash = p_password_hash, password_changed_at = now(),
                  failed_login_attempts = 0, last_failed_login_at = NULL, locked_until = NULL
            WHERE c.user_id = p_supervisor_user_id;
           IF NOT FOUND THEN
               RETURN 'NOT_FOUND';
           END IF;
           UPDATE supervisor_profile_changes spc
              SET status = 'SUPERSEDED', email = NULL, password_hash = NULL, new_email_digest = NULL
            WHERE spc.user_id = p_supervisor_user_id AND spc.status = 'PENDING';
           RETURN 'UPDATED';
       END $$"""

# --- Deletion export (replacing the 0017 version) ---------------------------------------------------------------

_EXPORT_CAMERA_BEFORE = (
    "'display_name', c.display_name, 'connection_type', c.connection_type, "
    "'stream_url', c.stream_url, 'created_at', c.created_at)"
)
_EXPORT_CAMERA = (
    "'display_name', c.display_name, 'connection_type', c.connection_type, "
    "'stream_url', c.stream_url, 'created_at', c.created_at, 'mac_address', c.mac_address, "
    "'assignment_status', c.assignment_status, 'camera_code', c.camera_code)"
)
_EXPORT_LOCATIONS = "               'locations', COALESCE((SELECT jsonb_agg(jsonb_build_object("
_EXPORT_HISTORY = """               'camera_assignment_history', COALESCE((SELECT jsonb_agg(jsonb_build_object(
                       'camera_id', h.camera_id, 'mac_address', h.mac_address, 'action', h.action,
                       'camera_code', h.camera_code, 'location', h.location_label,
                       'previous_camera_code', h.previous_camera_code, 'previous_location', h.previous_location_label,
                       'acted_by_name', h.acted_by_name, 'acted_by_role', h.acted_by_role, 'acted_at', h.acted_at)
                       ORDER BY h.acted_at, h.id)
                     FROM camera_assignment_history h
                    WHERE h.organization_id = me.organization_id AND h.campus_id = me.campus_id),
                   '[]'::jsonb),
"""


def _export_function_0017() -> str:
    """The export as 0017 left it (0014's cameras and locations, plus 0015's alerts and 0017's personnel)."""
    return str(_load("0017_personnel_and_restricted_access.py")._export_function())


def _export_function() -> str:
    old = _export_function_0017()
    assert old.count(_EXPORT_CAMERA_BEFORE) == 1 and old.count(_EXPORT_LOCATIONS) == 1
    return old.replace(_EXPORT_CAMERA_BEFORE, _EXPORT_CAMERA).replace(
        _EXPORT_LOCATIONS, _EXPORT_HISTORY + _EXPORT_LOCATIONS
    )


# --- Platform worker activity -----------------------------------------------------------------------------------

_WORKER_ACTIVITY = """CREATE FUNCTION platform_worker_activity(p_recent_seconds integer)
       RETURNS TABLE (ingestion_cameras_recent bigint, ingestion_last_report timestamptz,
                      vision_cameras_recent bigint, vision_last_report timestamptz)
       LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
           SELECT (SELECT count(*) FROM camera_status s
                    WHERE s.source = 'INGESTION' AND s.reported_at >= now() - make_interval(secs => p_recent_seconds)),
                  (SELECT max(s.reported_at) FROM camera_status s WHERE s.source = 'INGESTION'),
                  (SELECT count(*) FROM camera_ai_status a
                    WHERE a.reported_at >= now() - make_interval(secs => p_recent_seconds)),
                  (SELECT max(a.reported_at) FROM camera_ai_status a)
       $$"""

_APP_FUNCTIONS = ["app_camera_code_at(uuid, timestamptz)", "app_staff_set_supervisor_password(uuid, text)"]
_PLATFORM_FUNCTIONS = ["platform_worker_activity(integer)"]


def upgrade() -> None:
    app = _role("APP_DB_USER", "cctv_app")
    platform = _role("PLATFORM_DB_USER", "cctv_platform")
    for statement in _SEQUENCE_COLUMNS:
        op.execute(statement)
    op.execute(_ALLOW_BACKFILL_UPDATE)
    _backfill_locations()
    op.execute(_RESTORE_TRIGGER)
    op.execute(_SEQUENCE_GUARD)  # CREATE OR REPLACE keeps 0034's revocations
    for statement in (_CODE_AT, _SUPERVISOR_PASSWORD, _WORKER_ACTIVITY):
        op.execute(statement)
    for signature in _APP_FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC, {platform}")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {app}")
    for signature in _PLATFORM_FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC, {app}")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {platform}")
    op.execute(_export_function())


def downgrade() -> None:
    """Back to 0034: counters are per prefix again (prefixes stay unique, so every issued Camera ID stays unique and
    nothing is reused); the export and the guard function return to their earlier versions."""
    op.execute(_export_function_0017())
    for signature in _APP_FUNCTIONS + _PLATFORM_FUNCTIONS:
        op.execute(f"DROP FUNCTION IF EXISTS {signature}")
    guard_0034 = _load("0034_camera_inventory_and_codes.py")._GUARDS[2]
    op.execute(guard_0034.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
    op.execute("DROP INDEX IF EXISTS uq_camera_code_sequences_location")
    op.execute(
        "ALTER TABLE camera_code_sequences DROP CONSTRAINT IF EXISTS ck_camera_code_sequences_location, "
        "DROP COLUMN IF EXISTS building_id, DROP COLUMN IF EXISTS floor_id, DROP COLUMN IF EXISTS area_id"
    )
