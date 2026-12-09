"""Human-in-the-loop feedback, the 24-hour evidence staging queue and chatbot thumbs (decision D-032).

Nothing here trains a model. The data recorded is only exported by hand with
``backend/ml_training/export_hitl_feedback.py`` for offline retraining. No retraining runs automatically
(decision D-032).

* ``alerts``. These columns record what the detector saw and what staff concluded:

  - ``model_version``, ``detection_bbox`` (``{x1, y1, x2, y2, frame_width, frame_height}`` in pixels of the
    snapshot frame) and ``detection_raw_label``: written once for the detection that created the alert, by
    ``app_alert_detection_details``.
  - ``verdict``: set when staff close the alert. A resolve records ``CONFIRMED_THREAT``; a dismiss records
    ``FALSE_ALARM``, ``DUPLICATE`` or ``TEST``. Nothing is recorded when no verdict is chosen.
  - ``snapshot_expires_at``: ``detected_at`` plus the staging period, 24 hours by default.
  - ``snapshot_expired``: set when the hourly cleanup erases the temporary detector snapshot.
  - ``ml_feedback_retained_until``: keeps the snapshot 30 days for offline review. It is set only on a
    ``CONFIRMED_THREAT`` or ``FALSE_ALARM`` verdict while the snapshot is still on disk.

  Existing alerts that have a snapshot get ``snapshot_expires_at = detected_at + 24 h``.

* ``evidence_items.promoted_from_alert``: true for items saved with "Save to Permanent Vault".
  ``uq_evidence_promoted`` allows only one promoted item per alert and kind, so a double click cannot create two.

* ``ai_chat_messages.user_feedback`` (``UP`` / ``DOWN``) and ``feedback_at``: thumbs on an assistant answer.
  The app role may update only these two columns. The existing owner policy still limits the update to the
  user's own session.

* ``app_alert_detection_details``: called by the detection intake right after it creates an alert.
* ``app_alert_snapshots_due`` and ``app_alert_snapshots_expire``: used by the hourly cleanup in one
  transaction. The first locks the due rows, the files are erased, and the second marks the rows expired.
  No alert, alert event, recipient or audit row is ever deleted. Vault files are never touched, because
  they live in the ``evidence`` tier.

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-08
"""

import os
import re
from collections.abc import Sequence

from alembic import op

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _role(variable: str, default: str) -> str:
    role = os.environ.get(variable, default)
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", role):
        raise ValueError(f"Invalid {variable} role name: {role!r}")
    return role


_COLUMNS = [
    """ALTER TABLE alerts
           ADD COLUMN model_version text
               CONSTRAINT ck_alerts_model_version CHECK (length(model_version) BETWEEN 1 AND 100),
           ADD COLUMN detection_bbox jsonb
               CONSTRAINT ck_alerts_detection_bbox CHECK (jsonb_typeof(detection_bbox) = 'object'),
           ADD COLUMN detection_raw_label text
               CONSTRAINT ck_alerts_detection_raw_label CHECK (length(detection_raw_label) BETWEEN 1 AND 100),
           ADD COLUMN verdict text,
           ADD COLUMN snapshot_expired boolean NOT NULL DEFAULT false,
           ADD COLUMN snapshot_expires_at timestamptz,
           ADD COLUMN ml_feedback_retained_until timestamptz""",
    """ALTER TABLE alerts
           ADD CONSTRAINT ck_alerts_verdict CHECK (
               verdict IS NULL
               OR (status = 'RESOLVED' AND verdict = 'CONFIRMED_THREAT')
               OR (status = 'DISMISSED' AND verdict IN ('FALSE_ALARM', 'DUPLICATE', 'TEST'))),
           ADD CONSTRAINT ck_alerts_ml_feedback CHECK (
               ml_feedback_retained_until IS NULL OR verdict IN ('CONFIRMED_THREAT', 'FALSE_ALARM'))""",
    "UPDATE alerts SET snapshot_expires_at = detected_at + interval '24 hours' WHERE snapshot_ref IS NOT NULL",
    """CREATE INDEX ix_alerts_snapshot_staging ON alerts (snapshot_expires_at)
           WHERE snapshot_ref IS NOT NULL AND NOT snapshot_expired""",
    "CREATE INDEX ix_alerts_campus_detected ON alerts (organization_id, campus_id, detected_at DESC)",
    "ALTER TABLE evidence_items ADD COLUMN promoted_from_alert boolean NOT NULL DEFAULT false",
    """CREATE UNIQUE INDEX uq_evidence_promoted ON evidence_items (alert_id, kind)
           WHERE promoted_from_alert AND alert_id IS NOT NULL""",
    """ALTER TABLE ai_chat_messages
           ADD COLUMN user_feedback text
               CONSTRAINT ck_ai_chat_messages_user_feedback CHECK (user_feedback IN ('UP', 'DOWN')),
           ADD COLUMN feedback_at timestamptz,
           ADD CONSTRAINT ck_ai_chat_messages_feedback CHECK (
               (user_feedback IS NULL) = (feedback_at IS NULL) AND (user_feedback IS NULL OR role = 'ASSISTANT'))""",
]

_FUNCTIONS = [
    """CREATE FUNCTION app_alert_detection_details(p_alert_id uuid, p_model_version text, p_bbox jsonb,
                                                   p_raw_label text, p_staging_seconds integer)
       RETURNS void
       LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
       BEGIN
           IF p_staging_seconds IS NULL OR p_staging_seconds < 3600 THEN
               RAISE EXCEPTION 'the snapshot staging period must be at least one hour' USING ERRCODE = '22023';
           END IF;
           -- Only the detection that created the alert, and only once.
           UPDATE alerts a
              SET model_version = COALESCE(a.model_version, NULLIF(btrim(p_model_version), '')),
                  detection_bbox = COALESCE(a.detection_bbox, p_bbox),
                  detection_raw_label = COALESCE(a.detection_raw_label, NULLIF(btrim(p_raw_label), '')),
                  snapshot_expires_at = CASE WHEN a.snapshot_ref IS NULL THEN NULL
                                             ELSE a.detected_at + make_interval(secs => p_staging_seconds) END
            WHERE a.id = p_alert_id AND NOT a.snapshot_expired;
       END
       $$""",
    """CREATE FUNCTION app_alert_snapshots_due(p_default_seconds integer, p_limit integer)
       RETURNS TABLE (alert_id uuid, organization_id uuid, campus_id uuid, snapshot_ref text)
       LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
           SELECT a.id, a.organization_id, a.campus_id, a.snapshot_ref
             FROM alerts a
            WHERE a.snapshot_ref IS NOT NULL AND NOT a.snapshot_expired
              AND COALESCE(a.snapshot_expires_at,
                           a.detected_at + make_interval(secs => GREATEST(COALESCE(p_default_seconds, 86400), 3600)))
                  <= now()
              AND (a.ml_feedback_retained_until IS NULL OR a.ml_feedback_retained_until <= now())
            ORDER BY a.snapshot_expires_at NULLS FIRST, a.id
            LIMIT LEAST(GREATEST(COALESCE(p_limit, 500), 1), 5000)
              FOR UPDATE SKIP LOCKED
       $$""",
    """CREATE FUNCTION app_alert_snapshots_expire(p_ids uuid[]) RETURNS integer
       LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
       DECLARE
           v_count integer;
       BEGIN
           -- Never deletes a row: the alert, its events, recipients and audit entries stay.
           UPDATE alerts a SET snapshot_expired = true
            WHERE a.id = ANY(p_ids) AND NOT a.snapshot_expired;
           GET DIAGNOSTICS v_count = ROW_COUNT;
           RETURN v_count;
       END
       $$""",
]

_SIGNATURES = [
    "app_alert_detection_details(uuid, text, jsonb, text, integer)",
    "app_alert_snapshots_due(integer, integer)",
    "app_alert_snapshots_expire(uuid[])",
]


def upgrade() -> None:
    app = _role("APP_DB_USER", "cctv_app")
    platform = _role("PLATFORM_DB_USER", "cctv_platform")
    for statement in [*_COLUMNS, *_FUNCTIONS]:
        op.execute(statement)
    for signature in _SIGNATURES:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC, {platform}")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {app}")
    op.execute(f"GRANT UPDATE (user_feedback, feedback_at) ON ai_chat_messages TO {app}")


def downgrade() -> None:
    """Back to 0037. The verdicts, detection metadata, staging dates and thumbs are dropped. Snapshot files
    and vault items stay where they are."""
    app = _role("APP_DB_USER", "cctv_app")
    op.execute(f"REVOKE UPDATE (user_feedback, feedback_at) ON ai_chat_messages FROM {app}")
    for signature in _SIGNATURES:
        op.execute(f"DROP FUNCTION IF EXISTS {signature}")
    op.execute(
        "ALTER TABLE ai_chat_messages DROP CONSTRAINT IF EXISTS ck_ai_chat_messages_feedback, "
        "DROP COLUMN IF EXISTS feedback_at, DROP COLUMN IF EXISTS user_feedback"
    )
    op.execute("DROP INDEX IF EXISTS uq_evidence_promoted")
    op.execute("ALTER TABLE evidence_items DROP COLUMN IF EXISTS promoted_from_alert")
    op.execute("DROP INDEX IF EXISTS ix_alerts_campus_detected")
    op.execute("DROP INDEX IF EXISTS ix_alerts_snapshot_staging")
    op.execute(
        "ALTER TABLE alerts DROP CONSTRAINT IF EXISTS ck_alerts_ml_feedback, "
        "DROP CONSTRAINT IF EXISTS ck_alerts_verdict, "
        "DROP COLUMN IF EXISTS ml_feedback_retained_until, DROP COLUMN IF EXISTS snapshot_expires_at, "
        "DROP COLUMN IF EXISTS snapshot_expired, DROP COLUMN IF EXISTS verdict, "
        "DROP COLUMN IF EXISTS detection_raw_label, DROP COLUMN IF EXISTS detection_bbox, "
        "DROP COLUMN IF EXISTS model_version"
    )
