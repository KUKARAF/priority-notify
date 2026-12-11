"""onetime clicks, description, soft revocation

Adds one_time_links.description (nullable), clicks_remaining (NOT NULL, default 1) and
revoked_at (nullable, soft revoke). Backfills clicks_remaining from redeemed_at so
already-redeemed links stay exhausted instead of being resurrected. The startup fallback
in app.database.ensure_onetime_link_columns mirrors this for create_all-managed databases.

WARNING: downgrade discards revocation state (revoked_at) and click balances. Re-upgrading
backfills only from redeemed_at, so a soft-revoked link that was never redeemed would become
redeemable again. Do not downgrade a database with live revoked links.

Revision ID: c7e2a9d4f6b1
Revises: a9c3e7f1b2d4
Create Date: 2026-12-11 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c7e2a9d4f6b1"
down_revision: Union[str, Sequence[str], None] = "a9c3e7f1b2d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("one_time_links", schema=None) as batch_op:
        batch_op.add_column(sa.Column("description", sa.String(length=500), nullable=True))
        batch_op.add_column(
            sa.Column("clicks_remaining", sa.Integer(), server_default="1", nullable=False)
        )
        batch_op.add_column(sa.Column("revoked_at", sa.DateTime(), nullable=True))

    op.execute(
        "UPDATE one_time_links SET clicks_remaining = "
        "CASE WHEN redeemed_at IS NULL THEN 1 ELSE 0 END"
    )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("one_time_links", schema=None) as batch_op:
        batch_op.drop_column("revoked_at")
        batch_op.drop_column("clicks_remaining")
        batch_op.drop_column("description")
