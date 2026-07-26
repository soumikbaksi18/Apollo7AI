"""Critic agent — personas, critic jobs, per-persona results

Revision ID: 003
Revises: 002
Create Date: 2026-07-26
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "003"
down_revision: Union[str, None] = "002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "personas",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("system_prompt", sa.Text(), nullable=False),
        sa.Column("avatar_url", sa.String(1024)),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )

    op.create_table(
        "critic_jobs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("video_source", sa.String(16), nullable=False),
        sa.Column("video_ref", sa.String(2048), nullable=False),
        sa.Column("persona_ids", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("tribe_job_id", sa.String(128)),
        sa.Column("tribe_status", sa.String(32)),
        sa.Column("segments", postgresql.JSONB(), nullable=False),
        sa.Column("warnings", postgresql.JSONB(), nullable=False),
        sa.Column("error_message", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_index("ix_critic_jobs_status", "critic_jobs", ["status"])

    op.create_table(
        "critic_job_results",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("persona_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_index("ix_critic_job_results_job_id", "critic_job_results", ["job_id"])
    op.create_index("ix_critic_job_results_persona_id", "critic_job_results", ["persona_id"])


def downgrade() -> None:
    op.drop_index("ix_critic_job_results_persona_id", table_name="critic_job_results")
    op.drop_index("ix_critic_job_results_job_id", table_name="critic_job_results")
    op.drop_table("critic_job_results")
    op.drop_index("ix_critic_jobs_status", table_name="critic_jobs")
    op.drop_table("critic_jobs")
    op.drop_table("personas")
