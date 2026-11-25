"""acts and rules: legal_provisions

Revision ID: 0004
Revises: 0003
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "legal_provisions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("act_key", sa.String(10), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("chapter", sa.String(300), nullable=False, server_default=""),
        sa.Column("position", sa.Integer, nullable=False, server_default="0"),
        sa.Column("num", sa.String(20), nullable=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("body", sa.JSON, nullable=False),
        sa.Column("footnotes", sa.JSON, nullable=False),
        sa.Column("has_text", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("search_vector", postgresql.TSVECTOR),
        sa.UniqueConstraint("act_key", "num", name="uq_provision_act_num"),
    )
    op.create_index("ix_legal_provisions_act_key", "legal_provisions", ["act_key"])
    op.create_index("ix_provisions_search", "legal_provisions", ["search_vector"], postgresql_using="gin")
    op.execute("""
        CREATE OR REPLACE FUNCTION legal_provisions_tsv_update() RETURNS trigger AS $$
        BEGIN
            NEW.search_vector := setweight(to_tsvector('english', coalesce(NEW.num,'') || ' ' || coalesce(NEW.title,'')),'A')
                              || setweight(to_tsvector('english', coalesce(NEW.body::text,'')),'C');
            RETURN NEW;
        END $$ LANGUAGE plpgsql;
    """)
    op.execute("CREATE TRIGGER legal_provisions_tsv_trg BEFORE INSERT OR UPDATE ON legal_provisions "
               "FOR EACH ROW EXECUTE FUNCTION legal_provisions_tsv_update()")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS legal_provisions_tsv_trg ON legal_provisions")
    op.execute("DROP FUNCTION IF EXISTS legal_provisions_tsv_update()")
    op.drop_table("legal_provisions")
