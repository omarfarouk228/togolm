"""Question topics: tell the model's categories from the keyword ones

- user_queries.category_source: 'model' when the nightly task filled the
  category (api/app/features/admin/topics.py), NULL otherwise
- questions filed under agriculture only because "mais" (but) was read as
  "maïs" (maize) lose that category; the nightly task classifies them again

Revision ID: 018
Revises: 017
Create Date: 2026-12-25
"""

from collections.abc import Sequence

from alembic import op

revision: str = "018"
down_revision: str | None = "017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE user_queries ADD COLUMN IF NOT EXISTS category_source VARCHAR(8)")
    op.execute(r"""
        UPDATE user_queries SET category = NULL
        WHERE category = 'agriculture'
          AND question ~* '\mmais\M'
          AND question !~* '(maïs|agricult|cacao|caf[ée]|coton|[ée]levage)'
    """)


def downgrade() -> None:
    # The model's categories go with the column that tells them apart.
    op.execute("UPDATE user_queries SET category = NULL WHERE category_source = 'model'")
    op.execute("ALTER TABLE user_queries DROP COLUMN IF EXISTS category_source")
