"""full-text search triggers + trigram indexes

Revision ID: 0002
Revises: 0001
"""
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

# table -> expression producing the tsvector (must use NEW.col)
TABLES = {
    "circulars": "setweight(to_tsvector('english', coalesce(NEW.title,'')),'A') || setweight(to_tsvector('english', coalesce(NEW.subject,'')),'B')",
    "instructions": "setweight(to_tsvector('english', coalesce(NEW.title,'')),'A') || setweight(to_tsvector('english', coalesce(NEW.subject,'')),'B')",
    "notifications": "setweight(to_tsvector('english', coalesce(NEW.head,'') || ' ' || coalesce(NEW.number,'')),'A') || setweight(to_tsvector('english', coalesce(NEW.subject,'')),'B')",
    "case_law": "setweight(to_tsvector('english', coalesce(NEW.title,'')),'A') || setweight(to_tsvector('english', coalesce(NEW.citation,'') || ' ' || coalesce(NEW.case_no,'') || ' ' || coalesce(NEW.court_name,'')),'B') || setweight(to_tsvector('english', coalesce(NEW.summary,'') || ' ' || coalesce(NEW.issue,'')),'C') || setweight(to_tsvector('english', coalesce(left(NEW.full_text, 200000),'')),'D')",
    "officers": "to_tsvector('simple', coalesce(NEW.title,'') || ' ' || coalesce(NEW.group_name,'') || ' ' || coalesce(NEW.address,'') || ' ' || coalesce(NEW.email,''))",
    "rate_items": "to_tsvector('english', coalesce(NEW.hsn,'') || ' ' || coalesce(NEW.description,''))",
}


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    for t, expr in TABLES.items():
        op.execute(f"""
            CREATE OR REPLACE FUNCTION {t}_tsv_update() RETURNS trigger AS $$
            BEGIN
                NEW.search_vector := {expr};
                RETURN NEW;
            END $$ LANGUAGE plpgsql;
        """)
        op.execute(f"""
            CREATE TRIGGER {t}_tsv_trg BEFORE INSERT OR UPDATE ON {t}
            FOR EACH ROW EXECUTE FUNCTION {t}_tsv_update();
        """)
    op.execute("CREATE INDEX ix_case_title_trgm ON case_law USING gin (title gin_trgm_ops)")
    op.execute("CREATE INDEX ix_rate_desc_trgm ON rate_items USING gin (description gin_trgm_ops)")
    op.execute("CREATE INDEX ix_officer_title_trgm ON officers USING gin (title gin_trgm_ops)")


def downgrade() -> None:
    for name in ("ix_case_title_trgm", "ix_rate_desc_trgm", "ix_officer_title_trgm"):
        op.execute(f"DROP INDEX IF EXISTS {name}")
    for t in TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS {t}_tsv_trg ON {t}")
        op.execute(f"DROP FUNCTION IF EXISTS {t}_tsv_update()")
