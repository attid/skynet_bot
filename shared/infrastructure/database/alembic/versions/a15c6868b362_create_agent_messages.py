"""create agent_messages

Revision ID: a15c6868b362
Revises: fdbd5d0bbfcb
Create Date: 2026-12-26 22:40:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "a15c6868b362"
down_revision: Union[str, Sequence[str], None] = "fdbd5d0bbfcb"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create the archive of the messages of the groups served by external agents.

    A new table next to ``t_saved_messages``: that one has no Telegram message id and
    is tied to the summaries, so it is left untouched.
    """
    op.create_table(
        "agent_messages",
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("date", sa.DateTime(timezone=True), nullable=False),
        sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("thread_id", sa.BigInteger(), nullable=True),
        sa.Column("author_type", sa.String(length=16), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=True),
        sa.Column("username", sa.String(length=64), nullable=True),
        sa.Column("full_name", sa.String(length=256), nullable=True),
        sa.Column("sender_chat_id", sa.BigInteger(), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("reply_to_message_id", sa.BigInteger(), nullable=True),
        sa.Column("media_group_id", sa.String(length=64), nullable=True),
        sa.Column(
            "attachments", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'"), nullable=False
        ),
        sa.Column("archived_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("chat_id", "message_id", name="pk_agent_messages"),
    )
    op.create_index("ix_agent_messages_chat_date", "agent_messages", ["chat_id", "date", "message_id"])
    op.create_index("ix_agent_messages_chat_media_group", "agent_messages", ["chat_id", "media_group_id"])
    op.create_index("ix_agent_messages_attachments", "agent_messages", ["attachments"], postgresql_using="gin")


def downgrade() -> None:
    """Drop the archive; the summaries and ``t_saved_messages`` are not affected."""
    op.drop_index("ix_agent_messages_attachments", table_name="agent_messages")
    op.drop_index("ix_agent_messages_chat_media_group", table_name="agent_messages")
    op.drop_index("ix_agent_messages_chat_date", table_name="agent_messages")
    op.drop_table("agent_messages")
