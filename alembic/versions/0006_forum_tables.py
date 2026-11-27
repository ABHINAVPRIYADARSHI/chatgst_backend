"""forum tables and user full_name

Revision ID: 0006
Revises: 0005
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("full_name", sa.String(100), nullable=True))

    op.create_table(
        "forum_questions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("category", sa.String(40), nullable=False),
        sa.Column("tags", sa.JSON, nullable=False, server_default="[]"),
        sa.Column("vote_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("answer_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("is_deleted", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("search_vector", postgresql.TSVECTOR, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    )
    op.create_index("ix_forum_questions_user_id", "forum_questions", ["user_id"])
    op.create_index("ix_forum_questions_category", "forum_questions", ["category"])
    op.create_index("ix_forum_questions_vote_count", "forum_questions", ["vote_count"])
    op.create_index("ix_forum_questions_search", "forum_questions", ["search_vector"], postgresql_using="gin")

    op.create_table(
        "forum_answers",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("question_id", sa.Integer, sa.ForeignKey("forum_questions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("vote_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("is_ai", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("is_deleted", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    )
    op.create_index("ix_forum_answers_question_id", "forum_answers", ["question_id"])
    op.create_index("ix_forum_answers_user_id", "forum_answers", ["user_id"])
    op.create_index("ix_forum_answers_vote_count", "forum_answers", ["vote_count"])

    op.create_table(
        "forum_comments",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("answer_id", sa.Integer, sa.ForeignKey("forum_answers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("body", sa.String(1000), nullable=False),
        sa.Column("is_deleted", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    )
    op.create_index("ix_forum_comments_answer_id", "forum_comments", ["answer_id"])
    op.create_index("ix_forum_comments_user_id", "forum_comments", ["user_id"])

    op.create_table(
        "forum_votes",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("target_kind", sa.String(10), nullable=False),
        sa.Column("target_id", sa.Integer, nullable=False),
        sa.UniqueConstraint("user_id", "target_kind", "target_id", name="uq_forum_vote"),
    )
    op.create_index("ix_forum_votes_user_id", "forum_votes", ["user_id"])
    op.create_index("ix_forum_vote_target", "forum_votes", ["target_kind", "target_id"])


def downgrade() -> None:
    op.drop_table("forum_votes")
    op.drop_table("forum_comments")
    op.drop_table("forum_answers")
    op.drop_table("forum_questions")
    op.drop_column("users", "full_name")
