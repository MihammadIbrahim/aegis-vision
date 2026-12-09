"""MAC-based camera inventory, location-based Camera IDs, assignment history (decision D-029).

* ``cameras`` gains:
  - ``mac_address``: canonical ``AA:BB:CC:DD:EE:FF`` (the API normalizes colons, dashes and case), unique per campus
    (``uq_cameras_mac``). Required by the API for every camera registered from now on; NULL only on cameras that
    existed before this migration.
  - ``assignment_status``: ``UNASSIGNED`` (default: new cameras enter the campus inventory without a location) or
    ``ASSIGNED``.
  - ``camera_code``: the location-based Camera ID (``SEN-F02-BP-001``), unique per campus while active
    (``uq_cameras_code``). ``ck_cameras_assignment`` keeps the three in step: ASSIGNED ⇔ exactly one location and
    a Camera ID; UNASSIGNED ⇔ no location and no Camera ID.
* **Backfill:** a camera that already has a location becomes ``ASSIGNED`` and gets a Camera ID derived from it
  (the same rules as ``src/domain/value_objects/camera_code.py``, frozen here), in creation order, with an
  ``ASSIGNED`` history entry by "System". A camera without a location becomes ``UNASSIGNED`` and, because an
  unassigned camera runs no AI module (D-029 with D-028), its per-camera AI switches are turned off. Every camera
  keeps its UUID, stream URL, alerts, recordings, evidence and incidents, so all of them stay usable.
* ``camera_code_sequences``: one counter per campus and Camera ID prefix (``SEN-F02-BP``). A trigger lets the value
  only grow, so a sequence number is never handed out twice and an unassigned or replaced Camera ID is never
  reused.
* ``camera_assignment_history``: the immutable Camera Assignment / ID History. Every assignment, unassignment and
  reassignment is one row with the camera's UUID, its MAC address, the Camera ID and location concerned (building,
  floor and area IDs of the full path, and the readable path at that time), the replaced ones on a reassignment,
  who acted and when. No foreign key to ``cameras``: the entries outlive the camera record. A trigger refuses every
  UPDATE and DELETE; the only way rows go is with their campus (organization or campus erasure cascades from
  ``campuses``).
* **Row-Level Security:** both tables are enabled and forced. Admins and Supervisors of the campus read them and
  add to them (a history row only in their own name); nobody changes or deletes a history row. The tenant role
  gets SELECT, INSERT on the history and SELECT, INSERT, UPDATE on the counters; the platform role (Super Admin)
  gets nothing on either table or on the trigger functions.

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-02
"""

import os
import re
import unicodedata
from collections.abc import Sequence
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision: str = "0034"
down_revision: str | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _role(variable: str, default: str) -> str:
    role = os.environ.get(variable, default)
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", role):
        raise ValueError(f"Invalid {variable} role name: {role!r}")
    return role


_CAMPUS = "organization_id = app_actor_org_id() AND campus_id = app_actor_campus_id()"
_STAFF = f"{_CAMPUS} AND app_actor_role() IN ('ADMIN', 'SUPERVISOR')"
_MAC = "^([0-9A-F]{2}:){5}[0-9A-F]{2}$"
_CODE = "^[A-Z0-9]{1,8}-[A-Z0-9]{1,8}-[A-Z0-9]{1,8}-[0-9]{3,9}$"
_LABEL = "CHECK (length({c}) BETWEEN 1 AND 400)"
_MODULES = ("human_detection", "person_reid", "weapon_detection", "fight_detection", "face_recognition")

_CAMERA_COLUMNS = [
    f"""ALTER TABLE cameras
           ADD COLUMN mac_address text CONSTRAINT ck_cameras_mac_address CHECK (mac_address ~ '{_MAC}'),
           ADD COLUMN assignment_status text NOT NULL DEFAULT 'UNASSIGNED'
               CONSTRAINT ck_cameras_assignment_status CHECK (assignment_status IN ('UNASSIGNED', 'ASSIGNED')),
           ADD COLUMN camera_code text CONSTRAINT ck_cameras_camera_code CHECK (camera_code ~ '{_CODE}')""",
    """CREATE UNIQUE INDEX uq_cameras_mac ON cameras (organization_id, campus_id, mac_address)
       WHERE mac_address IS NOT NULL""",
    """CREATE UNIQUE INDEX uq_cameras_code ON cameras (organization_id, campus_id, camera_code)
       WHERE camera_code IS NOT NULL""",
]

_TABLES = [
    """CREATE TABLE camera_code_sequences (
           organization_id  uuid NOT NULL,
           campus_id        uuid NOT NULL,
           prefix           text NOT NULL CONSTRAINT ck_camera_code_sequences_prefix
                                CHECK (prefix ~ '^[A-Z0-9]{1,8}-[A-Z0-9]{1,8}-[A-Z0-9]{1,8}$'),
           last_value       integer NOT NULL CONSTRAINT ck_camera_code_sequences_value
                                CHECK (last_value BETWEEN 1 AND 999999999),
           updated_at       timestamptz NOT NULL DEFAULT now(),
           PRIMARY KEY (organization_id, campus_id, prefix),
           CONSTRAINT fk_camera_code_sequences_campus FOREIGN KEY (organization_id, campus_id)
               REFERENCES campuses (organization_id, id) ON DELETE CASCADE
       )""",
    f"""CREATE TABLE camera_assignment_history (
           id                       uuid PRIMARY KEY,
           organization_id          uuid NOT NULL,
           campus_id                uuid NOT NULL,
           camera_id                uuid NOT NULL,  -- no foreign key: the history outlives the camera record
           mac_address              text CONSTRAINT ck_camera_history_mac CHECK (mac_address ~ '{_MAC}'),
           action                   text NOT NULL
                                        CONSTRAINT ck_camera_history_action
                                        CHECK (action IN ('ASSIGNED', 'UNASSIGNED', 'REASSIGNED')),
           camera_code              text NOT NULL CONSTRAINT ck_camera_history_code CHECK (camera_code ~ '{_CODE}'),
           building_id              uuid NOT NULL,  -- the full path of the place (no foreign keys: places
           floor_id                 uuid,           -- may be removed later; the label keeps what people read)
           area_id                  uuid,
           location_label           text NOT NULL
                                        CONSTRAINT ck_camera_history_label {_LABEL.format(c="location_label")},
           previous_camera_code     text CONSTRAINT ck_camera_history_previous_code
                                        CHECK (previous_camera_code ~ '{_CODE}'),
           previous_building_id     uuid,
           previous_floor_id        uuid,
           previous_area_id         uuid,
           previous_location_label  text CONSTRAINT ck_camera_history_previous_label
                                        {_LABEL.format(c="previous_location_label")},
           acted_by                 uuid,  -- the Admin or Supervisor; NULL for the migration backfill
           acted_by_name            text NOT NULL,
           acted_by_role            text NOT NULL,
           acted_at                 timestamptz NOT NULL DEFAULT now(),
           CONSTRAINT fk_camera_history_campus FOREIGN KEY (organization_id, campus_id)
               REFERENCES campuses (organization_id, id) ON DELETE CASCADE,
           -- The replaced Camera ID and location are recorded exactly on a reassignment.
           CONSTRAINT ck_camera_history_previous CHECK (
               (action = 'REASSIGNED') = (previous_camera_code IS NOT NULL)
               AND (action = 'REASSIGNED') = (previous_location_label IS NOT NULL)
               AND (action = 'REASSIGNED') = (previous_building_id IS NOT NULL)
               AND (action = 'REASSIGNED' OR num_nonnulls(previous_floor_id, previous_area_id) = 0))
       )""",
    "CREATE INDEX ix_camera_history_camera ON camera_assignment_history (camera_id, acted_at)",
    """CREATE INDEX ix_camera_history_code ON camera_assignment_history (organization_id, campus_id, camera_code)""",
]

_GUARDS = [
    # Append-only: no row is ever changed; rows go only with their campus (erasure cascades from campuses, and the
    # campus row is already gone when the cascade reaches this table).
    """CREATE FUNCTION camera_assignment_history_guard() RETURNS trigger
       LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
       BEGIN
           IF TG_OP = 'DELETE' AND NOT EXISTS (
                   SELECT 1 FROM campuses c WHERE c.organization_id = OLD.organization_id AND c.id = OLD.campus_id) THEN
               RETURN OLD;
           END IF;
           RAISE EXCEPTION 'The camera assignment history cannot be changed or deleted.'
               USING ERRCODE = 'integrity_constraint_violation';
       END $$""",
    """CREATE TRIGGER trg_camera_assignment_history_immutable
       BEFORE UPDATE OR DELETE ON camera_assignment_history
       FOR EACH ROW EXECUTE FUNCTION camera_assignment_history_guard()""",
    # Counters only grow (never reset, never handed out twice) and stay with their campus and prefix.
    """CREATE FUNCTION camera_code_sequences_guard() RETURNS trigger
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
           RETURN NEW;
       END $$""",
    """CREATE TRIGGER trg_camera_code_sequences_monotonic
       BEFORE UPDATE OR DELETE ON camera_code_sequences
       FOR EACH ROW EXECUTE FUNCTION camera_code_sequences_guard()""",
]

_GUARD_FUNCTIONS = ["camera_assignment_history_guard()", "camera_code_sequences_guard()"]

_POLICIES = [
    *(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY" for t in ("camera_code_sequences", "camera_assignment_history")),
    f"CREATE POLICY camera_code_sequences_select ON camera_code_sequences FOR SELECT USING ({_STAFF})",
    f"CREATE POLICY camera_code_sequences_insert ON camera_code_sequences FOR INSERT WITH CHECK ({_STAFF})",
    f"""CREATE POLICY camera_code_sequences_update ON camera_code_sequences FOR UPDATE
        USING ({_STAFF}) WITH CHECK ({_STAFF})""",
    f"CREATE POLICY camera_history_select ON camera_assignment_history FOR SELECT USING ({_STAFF})",
    f"""CREATE POLICY camera_history_insert ON camera_assignment_history FOR INSERT
        WITH CHECK ({_STAFF} AND acted_by = app_current_user_id())""",
]

# Keeps status, location and Camera ID in step (added after the backfill).
_CONSISTENCY = """ALTER TABLE cameras ADD CONSTRAINT ck_cameras_assignment CHECK (
           (assignment_status = 'ASSIGNED' AND camera_code IS NOT NULL
               AND num_nonnulls(building_id, floor_id, area_id) = 1)
           OR (assignment_status = 'UNASSIGNED' AND camera_code IS NULL
               AND num_nonnulls(building_id, floor_id, area_id) = 0))"""


# --- Camera ID rules, frozen as of this revision (src/domain/value_objects/camera_code.py) -------------------

_SKIPPED = frozenset({"OF", "THE", "AND"})
_FLOOR_WORDS = frozenset({"FLOOR", "LEVEL", "FL", "LVL"})


def _words(name: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").upper()
    return re.findall(r"[A-Z0-9]+", folded)


def _name_segment(name: str, fallback: str) -> str:
    words = _words(name)
    kept = [w for w in words if w not in _SKIPPED] or words
    if not kept:
        return fallback
    if len(kept) == 1:
        word = kept[0]
        return word[:4] if word.isdigit() else word[:3]
    return "".join(w[:3] if w.isdigit() else w[0] for w in kept)[:6]


def _floor_segment(name: str, level: int | None) -> str:
    if level is not None:
        return f"F{level:02d}" if level >= 0 else f"FB{-level:02d}"
    words = [w for w in _words(name) if w not in _FLOOR_WORDS]
    if len(words) == 1 and words[0].isdigit():
        return f"F{int(words[0][:3]):02d}"
    return "F" + _name_segment(" ".join(words), "X")[:5]


def _prefix(row: sa.Row) -> str:  # type: ignore[type-arg]
    outdoor = row.building_kind == "OUTDOOR_PERIMETER"
    building = _name_segment(row.building_name, "PER" if outdoor else "BLD")
    if outdoor:
        middle = "OUT"
    elif row.floor_name is not None:
        middle = _floor_segment(row.floor_name, row.floor_level)
    else:
        middle = "ALL"
    area = "GEN" if row.area_name is None else _name_segment(row.area_name, "AR")
    return f"{building}-{middle}-{area}"


_LOCATED = """SELECT c.id, c.organization_id, c.campus_id, c.mac_address,
                     b.id AS building_id, f.id AS floor_id, a.id AS area_id,
                     b.name AS building_name, b.kind AS building_kind,
                     f.name AS floor_name, f.level AS floor_level, a.name AS area_name
                FROM cameras c
                LEFT JOIN areas a ON a.id = c.area_id
                LEFT JOIN floors f ON f.id = COALESCE(c.floor_id, a.floor_id)
                JOIN buildings b ON b.id = COALESCE(c.building_id, f.building_id, a.building_id)
               WHERE num_nonnulls(c.building_id, c.floor_id, c.area_id) = 1
               ORDER BY c.created_at, c.id"""


def _backfill() -> None:
    bind = op.get_bind()
    counters: dict[tuple[object, object, str], int] = {}
    for row in bind.execute(sa.text(_LOCATED)).all():
        prefix = _prefix(row)
        key = (row.organization_id, row.campus_id, prefix)
        counters[key] = counters.get(key, 0) + 1
        code = f"{prefix}-{counters[key]:03d}"
        label = " › ".join(p for p in (row.building_name, row.floor_name, row.area_name) if p)
        bind.execute(
            sa.text("UPDATE cameras SET assignment_status = 'ASSIGNED', camera_code = :code WHERE id = :id"),
            {"code": code, "id": row.id},
        )
        bind.execute(
            sa.text(
                """INSERT INTO camera_assignment_history
                       (id, organization_id, campus_id, camera_id, mac_address, action, camera_code,
                        building_id, floor_id, area_id, location_label, acted_by, acted_by_name, acted_by_role)
                   VALUES (:id, :org, :campus, :camera, :mac, 'ASSIGNED', :code, :building, :floor, :area, :label,
                           NULL, 'System (location set before D-029)', 'SYSTEM')"""
            ),
            {
                "id": uuid4(),
                "org": row.organization_id,
                "campus": row.campus_id,
                "camera": row.id,
                "mac": row.mac_address,
                "code": code,
                "building": row.building_id,
                "floor": row.floor_id,
                "area": row.area_id,
                "label": label[:400],
            },
        )
    for (org, campus, prefix), value in counters.items():
        bind.execute(
            sa.text(
                "INSERT INTO camera_code_sequences (organization_id, campus_id, prefix, last_value) "
                "VALUES (:org, :campus, :prefix, :value)"
            ),
            {"org": org, "campus": campus, "prefix": prefix, "value": value},
        )
    # An UNASSIGNED camera runs no AI module (D-029 with D-028).
    switches = ", ".join(f"{m} = false" for m in _MODULES)
    any_on = " OR ".join(_MODULES)
    op.execute("ALTER TABLE camera_ai_settings NO FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""UPDATE camera_ai_settings s
               SET {switches}, updated_at = now(), updated_by = NULL,
                   updated_by_name = 'System (camera has no location: UNASSIGNED, D-029)'
              FROM cameras c
             WHERE c.id = s.camera_id AND c.assignment_status = 'UNASSIGNED' AND ({any_on})"""
    )
    op.execute("ALTER TABLE camera_ai_settings FORCE ROW LEVEL SECURITY")


def upgrade() -> None:
    app = _role("APP_DB_USER", "cctv_app")
    platform = _role("PLATFORM_DB_USER", "cctv_platform")
    for statement in _CAMERA_COLUMNS + _TABLES:
        op.execute(statement)
    _backfill()
    op.execute(_CONSISTENCY)
    for statement in _GUARDS + _POLICIES:
        op.execute(statement)
    for table in ("camera_code_sequences", "camera_assignment_history"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"REVOKE ALL ON {table} FROM PUBLIC, {platform}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON camera_code_sequences TO {app}")
    op.execute(f"GRANT SELECT, INSERT ON camera_assignment_history TO {app}")
    for signature in _GUARD_FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC, {platform}")


def downgrade() -> None:
    """Back to 0033. The inventory columns, Camera IDs, counters and history are dropped. AI switches that the
    backfill turned off on cameras without a location stay off (they are re-selected on the AI pages)."""
    op.execute("DROP TABLE IF EXISTS camera_assignment_history, camera_code_sequences")
    for signature in _GUARD_FUNCTIONS:
        op.execute(f"DROP FUNCTION IF EXISTS {signature}")
    op.execute("DROP INDEX IF EXISTS uq_cameras_code")
    op.execute("DROP INDEX IF EXISTS uq_cameras_mac")
    op.execute(
        "ALTER TABLE cameras DROP CONSTRAINT IF EXISTS ck_cameras_assignment, "
        "DROP COLUMN IF EXISTS camera_code, DROP COLUMN IF EXISTS assignment_status, "
        "DROP COLUMN IF EXISTS mac_address"
    )
