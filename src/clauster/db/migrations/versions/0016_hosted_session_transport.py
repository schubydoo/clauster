"""Key hosted sessions by a transport-neutral process id, and record their transport.

Two changes to ``hosted_sessions`` (TASK-611.3), now that a hosted agent can run under the
clauster stream keeper as well as under the claustrum daemon:

* The primary key ``claustrum_process_id`` is renamed ``process_id``. The values stay as
  they are: each is the id the transport was given at spawn.
* A nullable ``transport`` column names the kind of transport the agent runs on
  (``claustrum`` or ``stream-keeper``). A restart reattaches a row only over a transport of
  that kind. Every row an older build wrote keeps ``NULL``, which reads as claustrum, the
  only transport those builds had.

Both are plain ``ALTER TABLE`` statements (``RENAME COLUMN`` needs SQLite 3.25), so they
keep the rows in place and also work in Alembic's offline ``--sql`` mode, which cannot
reflect a table for a batch rebuild. The downgrade drops the column (a batch rebuild on
SQLite, as 0015's downgrade does) and renames the key back.

Revision ID: 7b3d5e9a2c41
Revises: 2c6e8a4f1d93
Create Date: 2026-12-04

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7b3d5e9a2c41"
down_revision: str | None = "2c6e8a4f1d93"  # 0015_hosted_session_parked_requests (TASK-537)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Rename the key to ``process_id`` and add the nullable ``transport`` column."""
    op.alter_column("hosted_sessions", "claustrum_process_id", new_column_name="process_id")
    op.add_column("hosted_sessions", sa.Column("transport", sa.String(length=32), nullable=True))


def downgrade() -> None:
    """Drop ``transport`` and rename the key back to ``claustrum_process_id``."""
    with op.batch_alter_table("hosted_sessions") as batch_op:
        batch_op.drop_column("transport")
    op.alter_column("hosted_sessions", "process_id", new_column_name="claustrum_process_id")
