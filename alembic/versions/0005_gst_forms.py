"""gst forms table with lean metadata and full-text search

Revision ID: 0005
Revises: 0004
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "gst_forms",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("form_code", sa.String(80), nullable=False),
        sa.Column("category", sa.String(80), nullable=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("rule_reference", sa.String(150), nullable=False, server_default=""),
        sa.Column("description", sa.Text, nullable=False, server_default=""),
        sa.Column("pdf_storage_key", sa.String(500), nullable=True),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("search_vector", postgresql.TSVECTOR),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.UniqueConstraint("content_hash", name="uq_gst_form_content"),
    )
    op.create_index("ix_gst_forms_form_code", "gst_forms", ["form_code"])
    op.create_index("ix_gst_forms_category", "gst_forms", ["category"])
    op.create_index("ix_gst_forms_search", "gst_forms", ["search_vector"], postgresql_using="gin")
    op.execute("""
        CREATE OR REPLACE FUNCTION gst_forms_tsv_update() RETURNS trigger AS $$
        BEGIN
            NEW.search_vector := setweight(to_tsvector('english', coalesce(NEW.form_code,'') || ' ' || coalesce(NEW.title,'') || ' ' || coalesce(NEW.rule_reference,'')),'A')
                              || setweight(to_tsvector('english', coalesce(NEW.category,'')),'B')
                              || setweight(to_tsvector('english', coalesce(left(NEW.description, 500),'')),'C');
            RETURN NEW;
        END $$ LANGUAGE plpgsql;
    """)
    op.execute("CREATE TRIGGER gst_forms_tsv_trg BEFORE INSERT OR UPDATE ON gst_forms "
               "FOR EACH ROW EXECUTE FUNCTION gst_forms_tsv_update()")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS gst_forms_tsv_trg ON gst_forms")
    op.execute("DROP FUNCTION IF EXISTS gst_forms_tsv_update()")
    op.drop_table("gst_forms")
