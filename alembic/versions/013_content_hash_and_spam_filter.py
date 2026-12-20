"""documents.content_hash, and filter the comment-spam pages already ingested

Revision ID: 013
Revises: 012
Create Date: 2026-12-20 00:00:00.000000

1. documents.content_hash (md5 hex of clean_content). The ingestor compares
   hashes to tell whether a re-crawled page changed, instead of pulling the
   stored text. The column is NOT backfilled here: that would rewrite 110k
   rows at API start-up. Rows without a hash are compared against
   md5(clean_content) computed on the spot, and get their hash at the next
   ingest (rag.indexation.ingestor.fetch_existing_state).

2. Data fix. tde.tg (Societe Togolaise des Eaux) still serves the demo
   content of its WordPress theme under /courses/ (LearnPress) and /produit/
   (WooCommerce): lorem-ipsum pages carrying thousands of spam comments, most
   of them in Russian. In production on 2026-12-20 that was 22 documents and
   64,021 chunks (one page alone: 820,847 words, 15,488 chunks), 30,103 of
   them already embedded and therefore searchable, 33,918 waiting for an
   embedding. They are set to status 'filtered', which every reader already
   excludes (retrieval, public endpoints and admin counts all require
   status = 'active'), and their chunks are deleted. The 121 real pages of
   the site (billing, connection, news) are untouched.

   The pages are matched by source and URL prefix, both cheap. A generic
   test on the text itself (share of Cyrillic characters in pages above
   15,000 words) was measured at 43 s on the production host, too long for a
   migration that runs at API start-up. The spider no longer crawls these
   sections and the ingestion guards (rag.indexation.guards) reject such
   pages from now on.

The data fix is not reversible: the deleted chunks are not restored by the
downgrade, which only drops the column. To bring such a page back, set its
status to 'active' and re-ingest it.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "013"
down_revision: str | Sequence[str] | None = "012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DEMO_PAGES = """
    source = 'tde.tg'
    AND status = 'active'
    AND (url LIKE 'https://www.tde.tg/courses/%'
         OR url LIKE 'https://www.tde.tg/produit/%')
"""


def upgrade() -> None:
    # Data fix first, ALTER TABLE last: migrations run in one transaction, and
    # the ALTER takes an exclusive lock on documents that is held until the
    # commit. Taken last, it is held for an instant instead of the whole delete.
    # The data fix is a no-op on databases without these pages (dev, CI).
    op.execute(f"""
        DELETE FROM chunks
        WHERE document_id IN (SELECT id FROM documents WHERE {_DEMO_PAGES})
    """)
    op.execute(f"""
        UPDATE documents
        SET status = 'filtered',
            metadata = coalesce(metadata, '{{}}'::jsonb)
                       || '{{"filtered_reason": "theme_demo_comment_spam"}}'::jsonb
        WHERE {_DEMO_PAGES}
    """)
    op.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS content_hash VARCHAR(32)")


def downgrade() -> None:
    # The filtered pages stay filtered and their chunks are not restored.
    op.execute("ALTER TABLE documents DROP COLUMN IF EXISTS content_hash")
