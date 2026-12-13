"""a brief is a report with a research window (task B-276, ADR 0028)

`reports` gains the brief's topic, its research deadline, who asked, and the draft with its
citations and token counts. Its status leaves the check it shared with the enrichment queue
(`job_status`) for its own (`report_status`), which adds `researching` and `stopped`.

Revision ID: b276a1c2d3e4
Revises: b274a1c2d3e4
Create Date: 2026-12-13 16:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b276a1c2d3e4"
down_revision: str | None = "b274a1c2d3e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = ("pending", "queued", "running", "done", "failed")
NEW = (*OLD, "researching", "stopped")
TOGETHER = "(topic IS NULL) = (research_until IS NULL)"


def _values(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def upgrade() -> None:
    op.drop_constraint("job_status", "reports", type_="check")
    op.alter_column("reports", "status", type_=sa.String(length=11), existing_nullable=False)
    op.create_check_constraint("report_status", "reports", f"status IN ({_values(NEW)})")
    op.add_column("reports", sa.Column("topic", sa.Text(), nullable=True))
    op.add_column("reports", sa.Column("research_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column("reports", sa.Column("requested_by", sa.Text(), nullable=True))
    op.add_column("reports", sa.Column("draft", sa.Text(), nullable=True))
    op.add_column(
        "reports", sa.Column("citations", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )
    op.add_column(
        "reports", sa.Column("nodes", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )
    op.add_column("reports", sa.Column("input_tokens", sa.Integer(), nullable=True))
    op.add_column("reports", sa.Column("output_tokens", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_reports_topic_topic_config",
        "reports",
        "topic_config",
        ["topic"],
        ["topic"],
        onupdate="CASCADE",
    )
    op.create_check_constraint("brief_topic_and_date", "reports", TOGETHER)
    op.create_index("ix_reports_status_research_until", "reports", ["status", "research_until"])


def downgrade() -> None:
    op.drop_index("ix_reports_status_research_until", table_name="reports")
    op.drop_constraint("brief_topic_and_date", "reports", type_="check")
    op.drop_constraint("fk_reports_topic_topic_config", "reports", type_="foreignkey")
    for column in (
        "output_tokens",
        "input_tokens",
        "nodes",
        "citations",
        "draft",
        "requested_by",
        "research_until",
        "topic",
    ):
        op.drop_column("reports", column)
    op.drop_constraint("report_status", "reports", type_="check")
    # A brief's own states have no place in the narrower check; such a report ended.
    op.execute(f"UPDATE reports SET status = 'failed' WHERE status NOT IN ({_values(OLD)})")
    op.alter_column("reports", "status", type_=sa.String(length=7), existing_nullable=False)
    op.create_check_constraint("job_status", "reports", f"status IN ({_values(OLD)})")
