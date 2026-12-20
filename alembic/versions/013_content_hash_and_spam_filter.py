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

2. Data fix. A few web pages were ingested with tens of thousands of spam
   comments in Russian (one page: 820,847 words, 15,488 chunks; 33,918 chunks
   waiting for an embedding in total). They are set to status 'filtered',
   which every reader already excludes (retrieval, public endpoints and admin
   counts all require status = 'active'), and their chunks are deleted. The
   ingestion guards (rag.indexation.guards) keep such pages out from now on.

   The criterion is generic, not a list of ids: an active web page (not a
   PDF) above 15,000 words in which more than 15% of all characters are
   Cyrillic. Only the handful of pages above the word limit have their text
   read, so this stays a matter of seconds on the production table.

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

_MAX_HTML_WORDS = 15000
_MIN_CYRILLIC_SHARE = 0.15


def upgrade() -> None:
    op.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS content_hash VARCHAR(32)")
    # No-op on databases without such pages (dev, CI).
    op.execute(f"""
        WITH cyrillic AS MATERIALIZED (
            -- Every character of the Cyrillic block, U+0400 to U+04FF.
            SELECT string_agg(chr(code), '') AS letters
            FROM generate_series(1024, 1279) AS code
        ),
        candidates AS MATERIALIZED (
            SELECT id
            FROM documents
            WHERE status = 'active'
              AND word_count > {_MAX_HTML_WORDS}
              AND url ILIKE 'http%'
              AND url NOT ILIKE '%.pdf'
              AND url NOT ILIKE '%.pdf?%'
        ),
        spam AS MATERIALIZED (
            SELECT d.id
            FROM documents d
            JOIN candidates c ON c.id = d.id
            CROSS JOIN cyrillic
            WHERE length(d.clean_content) > 0
              AND (length(d.clean_content)
                   - length(translate(d.clean_content, cyrillic.letters, '')))::float
                  / length(d.clean_content) > {_MIN_CYRILLIC_SHARE}
        ),
        removed AS (
            DELETE FROM chunks WHERE document_id IN (SELECT id FROM spam)
        )
        UPDATE documents
        SET status = 'filtered',
            metadata = coalesce(metadata, '{{}}'::jsonb)
                       || '{{"filtered_reason": "comment_spam_non_latin"}}'::jsonb
        WHERE id IN (SELECT id FROM spam)
    """)


def downgrade() -> None:
    # The filtered pages stay filtered and their chunks are not restored.
    op.execute("ALTER TABLE documents DROP COLUMN IF EXISTS content_hash")
