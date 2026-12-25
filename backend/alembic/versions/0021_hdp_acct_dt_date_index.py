"""Composite index for per-day health_data_points rewrites.

Consolidation replaces one (account, datatype, local day) at a time. The table
already indexes `datatype` and `local_date` separately, so a range DELETE can
scan rows that belong to other accounts and take next-key locks under
REPEATABLE READ. This index keeps that rewrite on the owning account's rows.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-25
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0021"
down_revision: Union[str, None] = "0020"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_hdp_acct_dt_date",
        "health_data_points",
        ["provider_account_id", "datatype", "local_date"],
    )


def downgrade() -> None:
    op.drop_index("ix_hdp_acct_dt_date", table_name="health_data_points")
