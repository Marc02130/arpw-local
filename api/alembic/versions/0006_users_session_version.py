"""Session version on users so password reset and sign-out revoke cookies.

Revision ID: 0006_users_session_version
Revises: 0005_auth_attempts
"""

from alembic import op

revision = "0006_users_session_version"
down_revision = "0005_auth_attempts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0")


def downgrade() -> None:
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS session_version")
