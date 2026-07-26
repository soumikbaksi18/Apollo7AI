"""Clerk user id migration for projects.owner_id

Revision ID: 003
Revises: 002
Create Date: 2026-07-25

No-op on fresh installs: 001 already uses String(255) for owner_id.
Kept for databases that still have UUID owner_id from the old schema.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
from sqlalchemy.dialects import postgresql

revision: str = "003"
down_revision: Union[str, None] = "002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if "projects" not in inspector.get_table_names():
        return
    columns = {c["name"]: c for c in inspector.get_columns("projects")}
    col = columns.get("owner_id")
    if col is None:
        return
    # Already a string type → nothing to do
    col_type = col["type"]
    if isinstance(col_type, (sa.String, sa.VARCHAR, sa.Text)):
        return
    if hasattr(col_type, "python_type") and col_type.python_type is str:
        return

    op.drop_index("ix_projects_owner_id", table_name="projects")
    op.alter_column(
        "projects",
        "owner_id",
        existing_type=postgresql.UUID(as_uuid=True),
        type_=sa.String(length=255),
        existing_nullable=False,
        postgresql_using="owner_id::text",
    )
    op.create_index("ix_projects_owner_id", "projects", ["owner_id"])


def downgrade() -> None:
    # Unsafe if Clerk user ids are stored; leave as no-op.
    pass
