"""Per-source budget for sign-up, auth mail, and failed sign-in.

Revision ID: 0005_auth_attempts
Revises: 0004_citation_text_length
"""

from alembic import op

revision = "0005_auth_attempts"
down_revision = "0004_citation_text_length"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE auth_attempts (
          id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
          kind TEXT NOT NULL CHECK (kind IN ('email', 'login')),
          source TEXT NOT NULL,
          user_id UUID REFERENCES users(id) ON DELETE CASCADE,
          created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX idx_auth_attempts_kind_source_created "
        "ON auth_attempts(kind, source, created_at)"
    )
    op.execute("CREATE INDEX idx_auth_attempts_created ON auth_attempts(created_at)")
    op.execute("CREATE INDEX idx_auth_attempts_user_id ON auth_attempts(user_id)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS auth_attempts")
