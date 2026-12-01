"""auth phone and otp verification tables

Revision ID: 0008
Revises: 0007
"""
from alembic import op
import sqlalchemy as sa

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Modify users table
    op.alter_column("users", "email", existing_type=sa.String(length=320), nullable=True)
    op.add_column("users", sa.Column("phone_number", sa.String(length=20), nullable=True))
    op.create_index(op.f("ix_users_phone_number"), "users", ["phone_number"], unique=True)
    op.add_column("users", sa.Column("is_email_verified", sa.Boolean(), server_default=sa.text("false"), nullable=False))
    op.add_column("users", sa.Column("is_phone_verified", sa.Boolean(), server_default=sa.text("false"), nullable=False))

    # Existing users with email can be marked email-verified if desired, or left as-is.
    op.execute("UPDATE users SET is_email_verified = true WHERE email IS NOT NULL")

    # Create otp_verifications table
    op.create_table(
        "otp_verifications",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("identifier", sa.String(length=320), nullable=False),
        sa.Column("purpose", sa.String(length=30), nullable=False),
        sa.Column("otp_hash", sa.String(length=128), nullable=False),
        sa.Column("salt", sa.String(length=32), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("max_attempts", sa.Integer(), server_default="5", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_otp_verifications_identifier"), "otp_verifications", ["identifier"], unique=False)
    op.create_index(op.f("ix_otp_verifications_purpose"), "otp_verifications", ["purpose"], unique=False)
    op.create_index("ix_otp_identifier_purpose", "otp_verifications", ["identifier", "purpose"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_otp_identifier_purpose", table_name="otp_verifications")
    op.drop_index(op.f("ix_otp_verifications_purpose"), table_name="otp_verifications")
    op.drop_index(op.f("ix_otp_verifications_identifier"), table_name="otp_verifications")
    op.drop_table("otp_verifications")

    op.drop_column("users", "is_phone_verified")
    op.drop_column("users", "is_email_verified")
    op.drop_index(op.f("ix_users_phone_number"), table_name="users")
    op.drop_column("users", "phone_number")
    op.alter_column("users", "email", existing_type=sa.String(length=320), nullable=False)
