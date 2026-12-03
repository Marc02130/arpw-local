"""Cap references.citation_text at 4000 characters.

Revision ID: 0004_citation_text_length
Revises: 0003_split_library_caps
"""

from alembic import op

revision = "0004_citation_text_length"
down_revision = "0003_split_library_caps"
branch_labels = None
depends_on = None

CITATION_TEXT_MAX = 4000


def upgrade() -> None:
    op.execute(
        f"""
        UPDATE "references"
        SET citation_text = left(citation_text, {CITATION_TEXT_MAX})
        WHERE char_length(citation_text) > {CITATION_TEXT_MAX}
        """
    )
    op.create_check_constraint(
        "references_citation_text_length",
        "references",
        f"char_length(citation_text) <= {CITATION_TEXT_MAX}",
    )


def downgrade() -> None:
    op.drop_constraint("references_citation_text_length", "references", type_="check")
