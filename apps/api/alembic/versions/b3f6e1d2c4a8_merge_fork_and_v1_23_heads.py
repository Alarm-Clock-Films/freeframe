"""merge the fork's lookup indexes with upstream v1.23

Revision ID: b3f6e1d2c4a8
Revises: d7e2a4c6f8b1, f236700f0707
Create Date: 2026-12-05 12:00:00.000000

The fork's d7e2a4c6f8b1 (indexes for lookups that had none) and upstream
v1.23's f236700f0707 (its own merge of review verdicts and short share codes)
both sit off earlier revisions; this joins them so there is one head. Neither
side touches the other's tables or index names, so there is nothing to do.
"""
from typing import Sequence, Union


# revision identifiers, used by Alembic.
revision: str = 'b3f6e1d2c4a8'
down_revision: Union[str, Sequence[str], None] = ('d7e2a4c6f8b1', 'f236700f0707')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
