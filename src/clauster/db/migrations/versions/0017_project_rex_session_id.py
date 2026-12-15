"""Store the Rex session of each project and the Rex tab of each bridge (TASK-636).

Adds one nullable column to ``projects``: ``rex_session_id``, the id of the Rex session that
holds the project's bridges when ``claude.pty_launcher`` is ``rex``. Every existing row keeps
``NULL``, which means "no Rex session known yet": the next Rex launch looks the session up by
its label, or creates it, and records the id. Adds two nullable columns to ``instances``:
``rex_session_id`` and ``rex_block_id``, the session and tab of a Rex-launched bridge, NULL
for every other bridge. Plain ``ALTER TABLE ... ADD COLUMN``s, so they keep the rows in place
and also work in Alembic's offline ``--sql`` mode. The downgrade drops the columns with a
batch rebuild on SQLite, as 0016's downgrade does.

Revision ID: e4a91c7d2b58
Revises: 7b3d5e9a2c41
Create Date: 2026-12-15

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e4a91c7d2b58"
down_revision: str | None = "7b3d5e9a2c41"  # 0016_hosted_session_transport (TASK-611.3)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add ``projects.rex_session_id`` and the Rex ids of ``instances``, all nullable."""
    op.add_column("projects", sa.Column("rex_session_id", sa.String(length=128), nullable=True))
    op.add_column("instances", sa.Column("rex_session_id", sa.String(length=128), nullable=True))
    op.add_column("instances", sa.Column("rex_block_id", sa.String(length=128), nullable=True))


def downgrade() -> None:
    """Drop the Rex columns from ``instances`` and ``projects``."""
    with op.batch_alter_table("instances") as batch_op:
        batch_op.drop_column("rex_block_id")
        batch_op.drop_column("rex_session_id")
    with op.batch_alter_table("projects") as batch_op:
        batch_op.drop_column("rex_session_id")
