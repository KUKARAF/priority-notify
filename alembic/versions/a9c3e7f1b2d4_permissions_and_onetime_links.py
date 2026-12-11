"""granular token permissions and one-time links

Schema only: adds the nullable client_tokens.permissions JSON column (NULL means a legacy
row whose effective permissions come from SCOPE_PERMISSIONS[scope]; the startup backfill in
app.database fills existing rows) and creates the one_time_links table.

Revision ID: a9c3e7f1b2d4
Revises: 3f9a1c2b7d84
Create Date: 2026-12-11 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a9c3e7f1b2d4"
down_revision: Union[str, Sequence[str], None] = "3f9a1c2b7d84"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("client_tokens", schema=None) as batch_op:
        batch_op.add_column(sa.Column("permissions", sa.JSON(), nullable=True))

    op.create_table(
        "one_time_links",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("secret_lookup", sa.String(length=64), nullable=False),
        sa.Column("notify_on_open", sa.Boolean(), nullable=False),
        sa.Column("notify_title", sa.String(length=500), nullable=True),
        sa.Column("notify_message", sa.Text(), nullable=True),
        sa.Column(
            "notify_priority",
            sa.Enum("low", "medium", "high", "critical", name="priority"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("redeemed_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("one_time_links", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_one_time_links_secret_lookup"), ["secret_lookup"], unique=True
        )
        batch_op.create_index(batch_op.f("ix_one_time_links_user_id"), ["user_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("one_time_links", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_one_time_links_user_id"))
        batch_op.drop_index(batch_op.f("ix_one_time_links_secret_lookup"))

    op.drop_table("one_time_links")

    with op.batch_alter_table("client_tokens", schema=None) as batch_op:
        batch_op.drop_column("permissions")
