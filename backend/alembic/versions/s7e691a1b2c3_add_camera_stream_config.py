"""Add cameras.stream_config for per-camera Protect stream overrides (#691)

Phase 3 PR1. One nullable TEXT column holding a JSON ``CameraStreamConfig``
override (stream channel, sample fps, mode, ring, VLM frames/window, trigger
source). NULL means the camera inherits every global default, so existing rows
need no backfill and nothing changes at runtime.

Plain ``ADD COLUMN`` / ``DROP COLUMN`` (no ``batch_alter_table``) on purpose:
on SQLite a batch rebuild of ``cameras`` would be unnecessary churn, and both
statements are native on SQLite >= 3.35 and PostgreSQL.

Revision ID: s7e691a1b2c3
Revises: r6e757a1b2c3
Create Date: 2026-12-02
"""
from alembic import op
import sqlalchemy as sa


revision = "s7e691a1b2c3"
down_revision = "r6e757a1b2c3"
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    return any(c["name"] == column for c in sa.inspect(bind).get_columns(table))


def upgrade() -> None:
    if not _has_column("cameras", "stream_config"):
        op.add_column("cameras", sa.Column("stream_config", sa.Text(), nullable=True))


def downgrade() -> None:
    if _has_column("cameras", "stream_config"):
        op.drop_column("cameras", "stream_config")
