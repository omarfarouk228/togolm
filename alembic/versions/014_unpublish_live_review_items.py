"""Unpublish chat answers that went to the public review page unmoderated

Revision ID: 014
Revises: 013
Create Date: 2026-12-20 00:00:00.000000

Every Éwé or Kabiyè question asked in the chat, with its answer, was saved to
language_review_items with origin 'live' and the column default active = TRUE,
and GET /v1/contribute/items shows active items to anyone: whatever a visitor
typed was published on the contribution page without anyone reading it first.

New live items are now saved inactive (rag.generation.language_examples) and
an admin publishes them (PATCH /v1/admin/language-items/{id}). This migration
withdraws the ones already there.

Kept active: live items with at least one APPROVED review. An admin read the
question and the answer when approving it, and the approved wording is used in
the answer prompt, which only reads active items.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "014"
down_revision: str | Sequence[str] | None = "013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        UPDATE language_review_items i
        SET active = FALSE
        WHERE i.origin = 'live'
          AND i.active
          AND NOT EXISTS (
              SELECT 1 FROM language_reviews r
              WHERE r.item_id = i.id AND r.status = 'approved'
          )
    """)


def downgrade() -> None:
    # Which items were active before is not recorded: back to the old default.
    op.execute("UPDATE language_review_items SET active = TRUE WHERE origin = 'live'")
