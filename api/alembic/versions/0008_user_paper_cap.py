"""Per-user paper total: 100 rows in user_papers, any status.

The trigger locks the owner's users row before counting, so two transactions
that insert for the same account are serialised and the second one counts the
first one's committed row.

Revision ID: 0008_user_paper_cap
Revises: 0007_login_account
"""

from alembic import op

revision = "0008_user_paper_cap"
down_revision = "0007_login_account"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_user_paper_cap()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
          IF TG_OP = 'UPDATE' AND NEW.user_id IS NOT DISTINCT FROM OLD.user_id THEN
            RETURN NEW;
          END IF;
          PERFORM 1 FROM users WHERE id = NEW.user_id FOR NO KEY UPDATE;
          IF (
            SELECT count(*) FROM user_papers
            WHERE user_id = NEW.user_id
              AND paper_id IS DISTINCT FROM NEW.paper_id
          ) >= 100 THEN
            RAISE EXCEPTION 'Paper cap of 100 papers reached'
              USING ERRCODE = 'P0001';
          END IF;
          RETURN NEW;
        END;
        $$
        """
    )
    op.execute("DROP TRIGGER IF EXISTS user_papers_cap ON user_papers")
    op.execute(
        """
        CREATE TRIGGER user_papers_cap
          BEFORE INSERT OR UPDATE OF user_id ON user_papers
          FOR EACH ROW
          EXECUTE FUNCTION enforce_user_paper_cap()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS user_papers_cap ON user_papers")
    op.execute("DROP FUNCTION IF EXISTS enforce_user_paper_cap()")
