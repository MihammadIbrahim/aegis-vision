"""Sequential Member IDs and Picture IDs, and the data the face-recognition worker and the Live overlay need
(decision D-030).

* ``personnel.member_number``: the campus's sequential Member ID (1, 2, 3 … shown as 01, 02 … 10, 11). Only ACTIVE
  members have one (``ck_personnel_member_active``); it is unique per campus (``uq_personnel_member_number``,
  deferrable so one statement can shift a run of numbers down). The internal ``personnel.id`` (UUID) never changes,
  so audit history stays valid when numbers move.
* ``personnel.picture_id``: generated from ``member_number`` by the database, so a member's Picture ID can never
  differ from the Member ID (Member 12 ↔ Picture 12; after a renumbering both move together). The photo file itself
  is keyed by the immutable UUID.
* ``personnel_import_batches.picture_count``: the pictures uploaded with the sheet in a 2-file import.
* Backfill: the ACTIVE personnel of each campus are numbered 1..N in creation order; inactive records get none.
* ``app_personnel_directory``: also returns ``member_number`` / ``picture_id`` and finds a member by number
  (``11`` or ``011``). Supervisors keep the basic-column access the restricted-access check uses; the Personnel
  routes themselves are Admin-only since D-030.
* ``app_member_numbers(uuid[])`` (tenant role; Admins and Supervisors of the campus): the current Member ID of the
  people a Live overlay names, nothing else.
* ``app_service_member_gallery(camera_id)`` (tenant role, called by the service routes): the active members with a
  photo in the camera's campus, only while face recognition is effective for that camera, and whether the camera's
  area is a restricted area.

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-02
"""

import importlib.util
import os
import re
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

from alembic import op

revision: str = "0036"
down_revision: str | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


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


_COLUMNS = [
    "ALTER TABLE personnel ADD COLUMN member_number integer",
    "ALTER TABLE personnel ADD COLUMN picture_id integer GENERATED ALWAYS AS (member_number) STORED",
    # A 2-file import: how many pictures came with the sheet (NULL: none).
    """ALTER TABLE personnel_import_batches ADD COLUMN picture_count integer
           CONSTRAINT ck_personnel_imports_pictures CHECK (picture_count >= 0)""",
]

_BACKFILL = """UPDATE personnel p SET member_number = r.n
                 FROM (SELECT id, row_number() OVER (PARTITION BY organization_id, campus_id
                                                     ORDER BY created_at, id) AS n
                         FROM personnel WHERE status = 'ACTIVE') r
                WHERE p.id = r.id"""

_CONSTRAINTS = [
    """ALTER TABLE personnel ADD CONSTRAINT ck_personnel_member_number
           CHECK (member_number IS NULL OR member_number BETWEEN 1 AND 999999999)""",
    """ALTER TABLE personnel ADD CONSTRAINT ck_personnel_member_active
           CHECK ((status = 'ACTIVE') = (member_number IS NOT NULL))""",
    """ALTER TABLE personnel ADD CONSTRAINT uq_personnel_member_number
           UNIQUE (organization_id, campus_id, member_number) DEFERRABLE INITIALLY DEFERRED""",
]

# The 0017 directory plus the Member / Picture ID and search by number.
_DIRECTORY = r"""CREATE FUNCTION app_personnel_directory(
           p_personnel_id uuid, p_query text, p_category_id uuid, p_status text, p_department text,
           p_designation text, p_area_id uuid, p_limit integer, p_offset integer)
       RETURNS TABLE (id uuid, personnel_code text, external_id text, full_name text, category_id uuid,
                      category_code text, category_label text, department text, designation text, status text,
                      email text, phone text, start_date date, end_date date, building_name text,
                      floor_name text, area_name text, member_number integer, picture_id integer,
                      total_count bigint)
       LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
       DECLARE
           v_role text := app_actor_role();
           v_admin boolean := v_role = 'ADMIN';
           v_pattern text;
           v_number integer;
       BEGIN
           IF v_role IS NULL OR v_role NOT IN ('ADMIN', 'SUPERVISOR') THEN
               RETURN;
           END IF;
           IF p_query IS NOT NULL AND btrim(p_query) <> '' THEN
               v_pattern := '%' || replace(replace(replace(lower(btrim(p_query)), '\', '\\'), '%', '\%'), '_', '\_')
                            || '%';
               IF btrim(p_query) ~ '^[0-9]{1,9}$' THEN
                   v_number := btrim(p_query)::integer;  -- "11" and "011" both find Member 11
               END IF;
           END IF;
           RETURN QUERY
           SELECT p.id, p.personnel_code, p.external_id, p.full_name, c.id, c.code, c.label, p.department,
                  p.designation, p.status,
                  CASE WHEN v_admin THEN p.email END, CASE WHEN v_admin THEN p.phone END,
                  p.start_date, p.end_date, b.name, f.name, a.name, p.member_number, p.picture_id,
                  count(*) OVER ()
             FROM personnel p
             JOIN personnel_categories c ON c.id = p.category_id
             LEFT JOIN areas a ON a.id = p.area_id
             LEFT JOIN floors f ON f.id = COALESCE(p.floor_id, a.floor_id)
             LEFT JOIN buildings b ON b.id = COALESCE(p.building_id, f.building_id, a.building_id)
            WHERE p.organization_id = app_actor_org_id() AND p.campus_id = app_actor_campus_id()
              AND (p_personnel_id IS NULL OR p.id = p_personnel_id)
              AND (v_pattern IS NULL
                   OR (v_number IS NOT NULL AND p.member_number = v_number)
                   OR lower(p.full_name) LIKE v_pattern
                   OR lower(p.personnel_code) LIKE v_pattern
                   OR lower(COALESCE(p.external_id, '')) LIKE v_pattern
                   OR (v_admin AND COALESCE(p.email, '') LIKE v_pattern))
              AND (p_category_id IS NULL OR p.category_id = p_category_id)
              AND (p_status IS NULL OR p.status = p_status)
              AND (p_department IS NULL OR lower(p.department) = lower(btrim(p_department)))
              AND (p_designation IS NULL OR lower(p.designation) = lower(btrim(p_designation)))
              AND (p_area_id IS NULL OR EXISTS (
                     SELECT 1 FROM personnel_area_access g
                      WHERE g.personnel_id = p.id AND g.area_id = p_area_id AND g.status = 'ACTIVE'))
            ORDER BY COALESCE(p.member_number = v_number, false) DESC,
                     p.member_number NULLS LAST, lower(p.full_name), p.personnel_code
            LIMIT GREATEST(1, LEAST(p_limit, 500)) OFFSET GREATEST(0, p_offset);
       END
       $$"""

_MEMBER_NUMBERS = """CREATE FUNCTION app_member_numbers(p_ids uuid[])
       RETURNS TABLE (id uuid, member_number integer)
       LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
           SELECT p.id, p.member_number FROM personnel p
            WHERE p.id = ANY(p_ids) AND p.status = 'ACTIVE'
              AND p.organization_id = app_actor_org_id() AND p.campus_id = app_actor_campus_id()
              AND app_actor_role() IN ('ADMIN', 'SUPERVISOR')
       $$"""

_SERVICE_GALLERY = """CREATE FUNCTION app_service_member_gallery(p_camera_id uuid)
       RETURNS TABLE (organization_id uuid, campus_id uuid, restricted_area boolean, personnel_id uuid,
                      photo_path text, photo_content_type text, photo_updated_at timestamptz)
       LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
           WITH cam AS (
               SELECT c.organization_id, c.campus_id,
                      EXISTS (SELECT 1 FROM restricted_areas r
                               WHERE r.area_id = c.area_id AND r.campus_id = c.campus_id) AS restricted_area
                 FROM cameras c
                 JOIN app_camera_ai_config(p_camera_id) cfg ON cfg.camera_id = c.id AND cfg.face_recognition
                WHERE c.id = p_camera_id AND c.assignment_status = 'ASSIGNED'
           )
           SELECT cam.organization_id, cam.campus_id, cam.restricted_area, p.id, p.photo_path, p.photo_content_type,
                  p.updated_at
             FROM cam
             LEFT JOIN personnel p ON p.organization_id = cam.organization_id AND p.campus_id = cam.campus_id
                                  AND p.status = 'ACTIVE' AND p.photo_path IS NOT NULL
            ORDER BY p.member_number
       $$"""

_FUNCTIONS = ["app_member_numbers(uuid[])", "app_service_member_gallery(uuid)"]


def _directory_0017() -> str:
    found = [s for s in _load("0017_personnel_and_restricted_access.py")._FUNCTIONS if "app_personnel_directory(" in s]
    assert len(found) == 1
    return str(found[0])


def upgrade() -> None:
    app = _role("APP_DB_USER", "cctv_app")
    platform = _role("PLATFORM_DB_USER", "cctv_platform")
    for statement in _COLUMNS:
        op.execute(statement)
    op.execute(_BACKFILL)
    for statement in _CONSTRAINTS:
        op.execute(statement)
    op.execute("DROP FUNCTION app_personnel_directory(uuid, text, uuid, text, text, text, uuid, integer, integer)")
    op.execute(_DIRECTORY)
    op.execute(_MEMBER_NUMBERS)
    op.execute(_SERVICE_GALLERY)
    for signature in [
        "app_personnel_directory(uuid, text, uuid, text, text, text, uuid, integer, integer)",
        *_FUNCTIONS,
    ]:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC, {platform}")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {app}")


def downgrade() -> None:
    """Back to 0035: the directory without Member IDs; numbers and Picture IDs are dropped (the UUIDs, Personnel IDs
    and photos stay)."""
    app = _role("APP_DB_USER", "cctv_app")
    platform = _role("PLATFORM_DB_USER", "cctv_platform")
    for signature in _FUNCTIONS:
        op.execute(f"DROP FUNCTION IF EXISTS {signature}")
    op.execute("DROP FUNCTION app_personnel_directory(uuid, text, uuid, text, text, text, uuid, integer, integer)")
    op.execute(_directory_0017())
    signature = "app_personnel_directory(uuid, text, uuid, text, text, text, uuid, integer, integer)"
    op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC, {platform}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {app}")
    op.execute(
        "ALTER TABLE personnel DROP CONSTRAINT IF EXISTS uq_personnel_member_number, "
        "DROP CONSTRAINT IF EXISTS ck_personnel_member_active, DROP CONSTRAINT IF EXISTS ck_personnel_member_number"
    )
    op.execute("ALTER TABLE personnel DROP COLUMN IF EXISTS picture_id, DROP COLUMN IF EXISTS member_number")
    op.execute("ALTER TABLE personnel_import_batches DROP COLUMN IF EXISTS picture_count")
