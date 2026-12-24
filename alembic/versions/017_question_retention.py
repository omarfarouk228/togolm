"""Question retention: user totals kept, question text erasable

user_queries keeps the question text and a keyed hash of its author with no
time limit. This prepares their erasure (api/app/features/admin/retention.py):

- usage_users: distinct and returning users per day and per month, stored
  before the hashes they are counted from are erased
- user_queries.question becomes nullable, anonymized_at says when the text,
  the user hash and the error detail of a row were erased

Nothing is erased here, and the daily task erases nothing until
QUESTION_RETENTION_DAYS is set.

Revision ID: 017
Revises: 016
Create Date: 2026-12-24
"""

from collections.abc import Sequence

from alembic import op

revision: str = "017"
down_revision: str | None = "016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE user_queries
            ALTER COLUMN question DROP NOT NULL,
            ADD COLUMN IF NOT EXISTS anonymized_at TIMESTAMP
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS user_queries_to_anonymize_idx "
        "ON user_queries (created_at) WHERE anonymized_at IS NULL"
    )
    op.execute("""
        CREATE TABLE IF NOT EXISTS usage_users (
            period          VARCHAR(8) NOT NULL CHECK (period IN ('day', 'month')),
            start           DATE NOT NULL,
            channel         VARCHAR(16) NOT NULL,
            users           INTEGER NOT NULL,
            returning_users INTEGER NOT NULL,
            PRIMARY KEY (period, start, channel)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS usage_users")
    op.execute("DROP INDEX IF EXISTS user_queries_to_anonymize_idx")
    # Erased questions cannot come back: an empty text satisfies NOT NULL.
    op.execute("UPDATE user_queries SET question = '' WHERE question IS NULL")
    op.execute("""
        ALTER TABLE user_queries
            DROP COLUMN IF EXISTS anonymized_at,
            ALTER COLUMN question SET NOT NULL
    """)
