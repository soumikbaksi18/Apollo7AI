"""Video job tracking for Databricks App proxy ownership.

Revision ID: 005
Revises: 004
Create Date: 2026-07-26
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "005"
down_revision: Union[str, None] = "004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "video_jobs",
        sa.Column("job_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "project_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("projects.id"),
            nullable=False,
        ),
        sa.Column("owner_id", sa.String(length=255), nullable=False),
        sa.Column(
            "status", sa.String(length=64), nullable=False, server_default="accepted"
        ),
        sa.Column("stage", sa.String(length=128), nullable=True),
        sa.Column(
            "snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index("ix_video_jobs_project_id", "video_jobs", ["project_id"])
    op.create_index("ix_video_jobs_owner_id", "video_jobs", ["owner_id"])


def downgrade() -> None:
    op.drop_index("ix_video_jobs_owner_id", table_name="video_jobs")
    op.drop_index("ix_video_jobs_project_id", table_name="video_jobs")
    op.drop_table("video_jobs")
