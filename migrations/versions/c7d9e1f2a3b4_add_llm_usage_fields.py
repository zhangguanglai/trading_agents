"""add llm token usage audit fields

Revision ID: c7d9e1f2a3b4
Revises: b135b0e1c9f4
Create Date: 2026-12-16 00:00:00.000000

Only token counts and model names are stored for local audit.  Model prices
live in Langfuse, so this migration intentionally has no price/cost columns.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c7d9e1f2a3b4"
down_revision: Union[str, Sequence[str], None] = "b135b0e1c9f4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add token and model audit columns to reports."""
    with op.batch_alter_table("reports", schema=None) as batch_op:
        batch_op.add_column(sa.Column("input_tokens", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("output_tokens", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("total_tokens", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("model_name", sa.String(length=255), nullable=True))


def downgrade() -> None:
    """Drop token and model audit columns from reports."""
    with op.batch_alter_table("reports", schema=None) as batch_op:
        batch_op.drop_column("model_name")
        batch_op.drop_column("total_tokens")
        batch_op.drop_column("output_tokens")
        batch_op.drop_column("input_tokens")
