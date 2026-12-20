"""Declare the production vector index and drop the unused ones

Revision ID: 015
Revises: 014
Create Date: 2026-12-20 00:00:00.000000

Production searches chunks through an HNSW index that was built by hand on
2026-10-09 (and its ivfflat predecessor dropped by hand the next day). No
migration declared either step, so a restored or new database came up with the
slow ivfflat index from migration 001 instead of the one production runs on.

This migration makes the schema reproducible:

- chunks_embedding_hnsw_idx is created when missing. It already exists in
  production, where this is a no-op; on an empty database it is instant.
- chunks_embedding_idx (ivfflat) is dropped when still there.
- documents_embedding_idx (ivfflat) is dropped: documents.embedding has never
  been written or read by the application, only chunks are searched.

The documents.embedding column itself is left in place.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "015"
down_revision: str | Sequence[str] | None = "014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX IF NOT EXISTS chunks_embedding_hnsw_idx
            ON chunks USING hnsw (embedding vector_cosine_ops)
            WITH (m = 16, ef_construction = 64)
    """)
    op.execute("DROP INDEX IF EXISTS chunks_embedding_idx")
    op.execute("DROP INDEX IF EXISTS documents_embedding_idx")


def downgrade() -> None:
    # The HNSW index stays: it is what the retrieval settings are tuned for.
    op.execute("""
        CREATE INDEX IF NOT EXISTS documents_embedding_idx
            ON documents USING ivfflat (embedding vector_cosine_ops)
            WITH (lists = 100)
    """)
