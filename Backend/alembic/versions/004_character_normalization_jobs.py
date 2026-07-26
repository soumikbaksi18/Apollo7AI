"""Character normalization job tracking for asset ingest + lock.

Revision ID: 004
Revises: 003
Create Date: 2026-07-25
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "004"
down_revision: Union[str, None] = "003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "character_normalization_jobs",
        sa.Column("job_id", sa.String(length=64), primary_key=True),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("owner_id", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=64), nullable=False, server_default="queued"),
        sa.Column("asset_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("character_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("characters.id"), nullable=True),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    )
    op.create_index(
        "ix_character_normalization_jobs_project_id",
        "character_normalization_jobs",
        ["project_id"],
    )
    op.create_index(
        "ix_character_normalization_jobs_owner_id",
        "character_normalization_jobs",
        ["owner_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_character_normalization_jobs_owner_id", table_name="character_normalization_jobs")
    op.drop_index("ix_character_normalization_jobs_project_id", table_name="character_normalization_jobs")
    op.drop_table("character_normalization_jobs")
