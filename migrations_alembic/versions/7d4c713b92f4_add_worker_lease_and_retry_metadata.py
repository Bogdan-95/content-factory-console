"""add worker lease and retry metadata

Revision ID: 7d4c713b92f4
Revises: 66a1a1ca5e9d
Create Date: 2026-11-29 17:16:34.604884

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "7d4c713b92f4"
down_revision: str | Sequence[str] | None = "66a1a1ca5e9d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add lease and retry metadata to jobs."""

    # 1. Add lease ownership fields.
    op.add_column(
        "jobs",
        sa.Column(
            "lease_token",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
    )

    op.add_column(
        "jobs",
        sa.Column(
            "lease_expires_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )

    op.add_column(
        "jobs",
        sa.Column(
            "heartbeat_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )

    # 2. Add retry metadata.
    op.add_column(
        "jobs",
        sa.Column(
            "attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )

    op.add_column(
        "jobs",
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )

    # 3. Protect data integrity.
    op.create_check_constraint(
        "ck_jobs_attempts_non_negative",
        "jobs",
        "attempts >= 0",
    )

    op.create_unique_constraint(
        "uq_jobs_lease_token",
        "jobs",
        ["lease_token"],
    )

    # 4. Index jobs that are ready to be processed.
    op.create_index(
        "ix_jobs_queued_next_attempt",
        "jobs",
        ["next_attempt_at", "created_at", "id"],
        unique=False,
        postgresql_where=sa.text("status = 'queued'"),
    )

    # 5. Index jobs with an active processing lease.
    op.create_index(
        "ix_jobs_processing_lease_expires_at",
        "jobs",
        ["lease_expires_at"],
        unique=False,
        postgresql_where=sa.text(
            "status = 'processing' AND lease_expires_at IS NOT NULL"
        ),
    )


def downgrade() -> None:
    """Remove lease and retry metadata."""

    # Drop indexes before removing their columns.
    op.drop_index(
        "ix_jobs_processing_lease_expires_at",
        table_name="jobs",
    )

    op.drop_index(
        "ix_jobs_queued_next_attempt",
        table_name="jobs",
    )

    # Remove constraints.
    op.drop_constraint(
        "uq_jobs_lease_token",
        "jobs",
        type_="unique",
    )

    op.drop_constraint(
        "ck_jobs_attempts_non_negative",
        "jobs",
        type_="check",
    )

    # Remove the added columns in reverse order.
    op.drop_column("jobs", "next_attempt_at")
    op.drop_column("jobs", "attempts")
    op.drop_column("jobs", "heartbeat_at")
    op.drop_column("jobs", "lease_expires_at")
    op.drop_column("jobs", "lease_token")
