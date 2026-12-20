"""Add bounded camera history. The row owner moves v1/v2 under FOR UPDATE."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0015_camera_history"
down_revision = "0014_task_tenant_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "tb_camera_history",
        sa.Column(
            "sn",
            sa.String(),
            sa.ForeignKey("tb_camera_authorities.sn"),
            primary_key=True,
        ),
        sa.Column("kind", sa.String(8), primary_key=True),
        sa.Column("key", sa.String(36), primary_key=True),
        sa.Column("payload", JSONB(), nullable=False),
    )


def downgrade() -> None:
    raise RuntimeError("Forward only: live camera receipts cannot be discarded")
