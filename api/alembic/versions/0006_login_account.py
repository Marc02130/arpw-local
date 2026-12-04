"""Per-account budget for failed sign-in.

Revision ID: 0006_login_account
Revises: 0005_auth_attempts
"""

from alembic import op

revision = "0006_login_account"
down_revision = "0005_auth_attempts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE auth_attempts DROP CONSTRAINT auth_attempts_kind_check")
    op.execute(
        "ALTER TABLE auth_attempts ADD CONSTRAINT auth_attempts_kind_check "
        "CHECK (kind IN ('email', 'login', 'login_account'))"
    )


def downgrade() -> None:
    op.execute("DELETE FROM auth_attempts WHERE kind = 'login_account'")
    op.execute("ALTER TABLE auth_attempts DROP CONSTRAINT auth_attempts_kind_check")
    op.execute(
        "ALTER TABLE auth_attempts ADD CONSTRAINT auth_attempts_kind_check "
        "CHECK (kind IN ('email', 'login'))"
    )
