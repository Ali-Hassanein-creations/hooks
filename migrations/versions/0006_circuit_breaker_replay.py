"""circuit breaker state on endpoints; replay budget and listing index on deliveries

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade() -> None:
    # Server defaults make these instant on Postgres 11+: no table rewrite.
    op.add_column(
        "endpoints",
        sa.Column("consecutive_failures", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column("endpoints", sa.Column("circuit_open_until", sa.DateTime(timezone=True)))
    # attempt_count at the last replay: a replayed delivery gets a fresh retry budget while
    # attempt numbers keep increasing (they are unique per delivery).
    op.add_column(
        "deliveries",
        sa.Column("attempt_offset", sa.Integer, nullable=False, server_default="0"),
    )
    op.create_index("ix_deliveries_tenant_cursor", "deliveries", ["tenant_id", "created_at", "id"])


def downgrade() -> None:
    op.drop_index("ix_deliveries_tenant_cursor", "deliveries")
    op.drop_column("deliveries", "attempt_offset")
    op.drop_column("endpoints", "circuit_open_until")
    op.drop_column("endpoints", "consecutive_failures")
