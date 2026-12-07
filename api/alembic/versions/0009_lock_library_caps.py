"""Library cap triggers lock the owner's users row before counting.

Without the lock, two transactions that add a reference (or move one between
literature and primary) for the same account both count only committed rows
and can both pass the cap. Locking the users row serialises them, so the
second one counts the first one's committed row, matching user_papers_cap.

Revision ID: 0009_lock_library_caps
Revises: 0008_user_paper_cap
"""

from alembic import op

revision = "0009_lock_library_caps"
down_revision = "0008_user_paper_cap"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_reference_file_cap()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
          IF TG_OP = 'UPDATE'
             AND NEW.source_role IS NOT DISTINCT FROM OLD.source_role
             AND NEW.user_id IS NOT DISTINCT FROM OLD.user_id THEN
            RETURN NEW;
          END IF;
          PERFORM 1 FROM users WHERE id = NEW.user_id FOR NO KEY UPDATE;
          IF NEW.source_role = 'literature' THEN
            IF (
              SELECT count(*) FROM "references"
              WHERE user_id = NEW.user_id AND source_role = 'literature'
                AND file_id IS DISTINCT FROM NEW.file_id
            ) >= 500 THEN
              RAISE EXCEPTION 'Literature cap of 500 files reached'
                USING ERRCODE = 'P0001';
            END IF;
          ELSIF NEW.source_role = 'primary' THEN
            IF (
              SELECT count(*) FROM "references"
              WHERE user_id = NEW.user_id AND source_role = 'primary'
                AND file_id IS DISTINCT FROM NEW.file_id
            ) >= 100 THEN
              RAISE EXCEPTION 'Original research cap of 100 files reached'
                USING ERRCODE = 'P0001';
            END IF;
          END IF;
          RETURN NEW;
        END;
        $$
        """
    )
    op.execute("DROP TRIGGER IF EXISTS references_file_cap ON \"references\"")
    op.execute(
        """
        CREATE TRIGGER references_file_cap
          BEFORE INSERT OR UPDATE OF source_role, user_id ON "references"
          FOR EACH ROW
          EXECUTE FUNCTION enforce_reference_file_cap()
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_example_file_cap()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
          IF TG_OP = 'UPDATE' AND NEW.user_id IS NOT DISTINCT FROM OLD.user_id THEN
            RETURN NEW;
          END IF;
          PERFORM 1 FROM users WHERE id = NEW.user_id FOR NO KEY UPDATE;
          IF (
            SELECT count(*) FROM examples
            WHERE user_id = NEW.user_id
              AND file_id IS DISTINCT FROM NEW.file_id
          ) >= 10 THEN
            RAISE EXCEPTION 'Example cap of 10 files reached'
              USING ERRCODE = 'P0001';
          END IF;
          RETURN NEW;
        END;
        $$
        """
    )
    op.execute("DROP TRIGGER IF EXISTS examples_file_cap ON examples")
    op.execute(
        """
        CREATE TRIGGER examples_file_cap
          BEFORE INSERT OR UPDATE OF user_id ON examples
          FOR EACH ROW
          EXECUTE FUNCTION enforce_example_file_cap()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS examples_file_cap ON examples")
    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_example_file_cap()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
          IF (SELECT count(*) FROM examples WHERE user_id = NEW.user_id) >= 10 THEN
            RAISE EXCEPTION 'Example cap of 10 files reached'
              USING ERRCODE = 'P0001';
          END IF;
          RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER examples_file_cap
          BEFORE INSERT ON examples
          FOR EACH ROW
          EXECUTE FUNCTION enforce_example_file_cap()
        """
    )
    op.execute("DROP TRIGGER IF EXISTS references_file_cap ON \"references\"")
    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_reference_file_cap()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
          IF NEW.source_role = 'literature' THEN
            IF (
              SELECT count(*) FROM "references"
              WHERE user_id = NEW.user_id AND source_role = 'literature'
                AND file_id IS DISTINCT FROM NEW.file_id
            ) >= 500 THEN
              RAISE EXCEPTION 'Literature cap of 500 files reached'
                USING ERRCODE = 'P0001';
            END IF;
          ELSIF NEW.source_role = 'primary' THEN
            IF (
              SELECT count(*) FROM "references"
              WHERE user_id = NEW.user_id AND source_role = 'primary'
                AND file_id IS DISTINCT FROM NEW.file_id
            ) >= 100 THEN
              RAISE EXCEPTION 'Original research cap of 100 files reached'
                USING ERRCODE = 'P0001';
            END IF;
          END IF;
          RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER references_file_cap
          BEFORE INSERT OR UPDATE OF source_role ON "references"
          FOR EACH ROW
          EXECUTE FUNCTION enforce_reference_file_cap()
        """
    )
