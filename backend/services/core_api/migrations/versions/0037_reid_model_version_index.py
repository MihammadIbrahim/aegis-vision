"""Person Search compares only vectors of the same Re-ID model (decision D-031).

Vectors of two different appearance models (an OSNet and a ResNet50-IBN, or two training runs) are not comparable:
a cosine similarity between them means nothing. Person Search therefore filters ``reid_observations`` by
``model_version`` (the ``<name>-<version>`` of the manifest that made the vector, sent by the vision workers and
computed the same way by the Core API's photo embedder). This revision adds the index that filter uses:

* ``ix_reid_observations_model`` on ``(organization_id, campus_id, model_version, observed_at DESC)``.

No data changes; existing observations keep their recorded ``model_version``.

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-08
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0037"
down_revision: str | None = "0036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX ix_reid_observations_model "
        "ON reid_observations (organization_id, campus_id, model_version, observed_at DESC)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_reid_observations_model")
