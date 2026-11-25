"""content-hash unique keys so corrigenda sharing a number/title are kept

Revision ID: 0003
Revises: 0002
"""
from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for t in ("circulars", "instructions"):
        op.execute(f"TRUNCATE {t} RESTART IDENTITY")  # seed data only; reloaded by load_seed_data
        op.drop_constraint(f"uq_{t[:-1]}_title", t, type_="unique")
        op.add_column(t, sa.Column("content_hash", sa.String(64), nullable=False))
        op.create_unique_constraint(f"uq_{t[:-1]}_content", t, ["content_hash"])
    op.execute("TRUNCATE notifications RESTART IDENTITY")
    op.drop_constraint("uq_notif_cat_number", "notifications", type_="unique")
    op.create_unique_constraint("uq_notif_cat_head_date", "notifications", ["category", "head", "date_text"])


def downgrade() -> None:
    op.drop_constraint("uq_notif_cat_head_date", "notifications", type_="unique")
    for t in ("circulars", "instructions"):
        op.drop_constraint(f"uq_{t[:-1]}_content", t, type_="unique")
        op.drop_column(t, "content_hash")
