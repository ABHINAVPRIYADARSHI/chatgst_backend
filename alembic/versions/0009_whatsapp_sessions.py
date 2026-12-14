"""whatsapp sessions and message deduplication tables

Revision ID: 0009
Revises: 0008
"""
from alembic import op
import sqlalchemy as sa

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "whatsapp_sessions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("phone_number", sa.String(length=20), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("mode", sa.String(length=30), server_default="menu", nullable=False),
        sa.Column("chat_session_id", sa.Integer(), nullable=True),
        sa.Column("context", sa.JSON(), server_default="{}", nullable=False),
        sa.Column("free_queries_used", sa.Integer(), server_default="0", nullable=False),
        sa.Column("quota_reset_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_inbound_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["chat_session_id"], ["chat_sessions.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_whatsapp_sessions_phone_number"), "whatsapp_sessions", ["phone_number"], unique=True)
    op.create_index(op.f("ix_whatsapp_sessions_user_id"), "whatsapp_sessions", ["user_id"], unique=False)

    op.create_table(
        "whatsapp_processed_messages",
        sa.Column("wa_message_id", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("wa_message_id"),
    )


def downgrade() -> None:
    op.drop_table("whatsapp_processed_messages")
    op.drop_index(op.f("ix_whatsapp_sessions_user_id"), table_name="whatsapp_sessions")
    op.drop_index(op.f("ix_whatsapp_sessions_phone_number"), table_name="whatsapp_sessions")
    op.drop_table("whatsapp_sessions")
