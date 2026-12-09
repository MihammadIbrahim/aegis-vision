"""Alarm pushes carry the alert's type and priority (killed / locked-screen looping alarm in the Guard app).

``app_push_claim`` now also returns ``alert_type`` and ``alert_priority`` of the alert a notification is about.
The API sends alert pushes as high-priority **data-only** FCM messages. These wake the Guard app's background
handler even when the app is killed, and the handler rings a looping alarm until the Guard acknowledges. The type
and priority let the phone word that alarm without an API call. The push still carries no names, places or
message text.

The function keeps its claiming rules: one claim per notification, unread notifications of active users in active
organizations with an FCM token, and nothing older than the maximum age. Its privileges are unchanged: EXECUTE for
the app role only.

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-09
"""

import os
import re
from collections.abc import Sequence

from alembic import op

revision: str = "0039"
down_revision: str | None = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PUSH_KINDS = "'ALERT_NEW', 'ALERT_ESCALATED', 'ALERT_AUTO_ESCALATED', 'ALERT_ASSISTANCE_BROADCAST', 'INCIDENT_INVITED'"
_DEFINER = "LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public"
_SIGNATURE = "app_push_claim(integer, integer)"

_PICKED = f"""
           WITH picked AS (
               SELECT x.id FROM user_notifications x
                 JOIN users u ON u.id = x.user_id AND u.status = 'ACTIVE'
                 JOIN organizations o ON o.id = x.organization_id AND o.status = 'ACTIVE'
                WHERE x.push_claimed_at IS NULL AND x.read_at IS NULL
                  AND x.kind IN ({PUSH_KINDS})
                  AND x.created_at > now() - make_interval(secs => greatest(10, p_max_age_seconds))
                  AND EXISTS (SELECT 1 FROM device_push_tokens d WHERE d.user_id = x.user_id AND d.provider = 'FCM')
                ORDER BY x.created_at
                LIMIT greatest(1, least(p_limit, 500))
                FOR UPDATE OF x SKIP LOCKED
           ), claimed AS (
               UPDATE user_notifications n SET push_claimed_at = now()
                 FROM picked WHERE n.id = picked.id
               RETURNING n.id, n.user_id, n.kind, n.alert_id, n.incident_id, n.created_at
           )"""

_TOKENS = """ARRAY(SELECT d.token FROM device_push_tokens d
                         WHERE d.user_id = c.user_id AND d.provider = 'FCM' ORDER BY d.last_registered_at DESC)"""

_WITH_ALERT = f"""CREATE FUNCTION app_push_claim(p_limit integer, p_max_age_seconds integer)
       RETURNS TABLE (notification_id uuid, user_id uuid, kind text, alert_id uuid, incident_id uuid,
                      created_at timestamptz, tokens text[], alert_type text, alert_priority text)
       {_DEFINER} AS $$
       BEGIN
           RETURN QUERY
           {_PICKED}
           SELECT c.id, c.user_id, c.kind, c.alert_id, c.incident_id, c.created_at,
                  {_TOKENS},
                  a.alert_type, a.priority
             FROM claimed c
             LEFT JOIN alerts a ON a.id = c.alert_id;
       END $$"""

# The 0030 definition, restored on downgrade.
_ORIGINAL = f"""CREATE FUNCTION app_push_claim(p_limit integer, p_max_age_seconds integer)
       RETURNS TABLE (notification_id uuid, user_id uuid, kind text, alert_id uuid, incident_id uuid,
                      created_at timestamptz, tokens text[])
       {_DEFINER} AS $$
       BEGIN
           RETURN QUERY
           {_PICKED}
           SELECT c.id, c.user_id, c.kind, c.alert_id, c.incident_id, c.created_at,
                  {_TOKENS}
             FROM claimed c;
       END $$"""


def _role(variable: str, default: str) -> str:
    role = os.environ.get(variable, default)
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", role):
        raise ValueError(f"Invalid {variable} role name: {role!r}")
    return role


def _replace(definition: str) -> None:
    app = _role("APP_DB_USER", "cctv_app")
    platform = _role("PLATFORM_DB_USER", "cctv_platform")
    # The result columns change, so the function is dropped and created again (CREATE OR REPLACE cannot).
    op.execute(f"DROP FUNCTION {_SIGNATURE}")
    op.execute(definition)
    op.execute(f"REVOKE ALL ON FUNCTION {_SIGNATURE} FROM PUBLIC, {platform}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_SIGNATURE} TO {app}")


def upgrade() -> None:
    _replace(_WITH_ALERT)


def downgrade() -> None:
    _replace(_ORIGINAL)
