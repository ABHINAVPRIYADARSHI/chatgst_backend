"""forum_questions full-text search trigger

Revision ID: 0007
Revises: 0006
"""
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE OR REPLACE FUNCTION forum_question_tsv_update() RETURNS trigger AS $$
        BEGIN
            NEW.search_vector := to_tsvector('english',
                coalesce(NEW.title, '') || ' ' || coalesce(NEW.body, ''));
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE TRIGGER trig_forum_question_tsv
            BEFORE INSERT OR UPDATE ON forum_questions
            FOR EACH ROW EXECUTE FUNCTION forum_question_tsv_update();
    """)
    op.execute("""
        UPDATE forum_questions
        SET search_vector = to_tsvector('english', coalesce(title, '') || ' ' || coalesce(body, ''))
        WHERE search_vector IS NULL;
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trig_forum_question_tsv ON forum_questions;")
    op.execute("DROP FUNCTION IF EXISTS forum_question_tsv_update();")
