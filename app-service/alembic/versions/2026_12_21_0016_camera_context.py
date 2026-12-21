"""Move stable camera context on first write under the issuer lock."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0016_camera_context"
down_revision = "0015_camera_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "tb_camera_authorities",
        sa.Column("issuer_context", JSONB(none_as_null=True), nullable=True),
    )


def downgrade() -> None:
    raise RuntimeError("Forward only: issuer context contains durable camera fences")
