"""merge the fork's head with upstream v1.24

Revision ID: e8c1f4a7b2d9
Revises: b3f6e1d2c4a8, 5d3304e7ce8d
Create Date: 2026-12-21 12:00:00.000000

The fork's b3f6e1d2c4a8 (its merge with upstream v1.23) and upstream v1.24's
5d3304e7ce8d (share link defaults, at the end of its chain of current
versions, custom thumbnails and non-media uploads) both sit off earlier
revisions; this joins them so there is one head. Upstream's new columns and
its ix_assets_current_version_id index do not touch the fork's lookup
indexes, so there is nothing to do.
"""
from typing import Sequence, Union


# revision identifiers, used by Alembic.
revision: str = 'e8c1f4a7b2d9'
down_revision: Union[str, Sequence[str], None] = ('b3f6e1d2c4a8', '5d3304e7ce8d')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
