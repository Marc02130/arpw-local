"""Per-account budget for failed sign-in.

Revision ID: 0007_login_account
Revises: 0006_users_session_version
"""

from alembic import op

revision = "0007_login_account"
down_revision = "0006_users_session_version"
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
