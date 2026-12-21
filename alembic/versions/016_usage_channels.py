"""Usage per channel: channel, input mode, user hash and outcome of each question

Revision ID: 016
Revises: 015
Create Date: 2026-12-21 00:00:00.000000

The admin "Utilisation" page breaks usage down by channel (site, API,
Telegram, WhatsApp, demo). user_queries only had api_key_prefix, which mixed
the site with anonymous API calls, so each question now records:

- channel: web, api, telegram, whatsapp, demo
- input_mode: text, voice or image
- user_hash: keyed hash of the user (chat id, phone number, IP); never the
  identifier itself, only used to count distinct users
- status / error: ok, or error with a short reason

Existing rows get a channel from api_key_prefix ("bot:<name>", an API key,
else the site, the only anonymous client before this migration in practice).

channel_events keeps what is not a question (refused sends, failed
deliveries, health checks, alerts) and channel_health the last known state of
each channel, so an alert goes out once when a channel goes down and once when
it comes back. admin_settings holds values the admin edits (the alert e-mail).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "016"
down_revision: str | Sequence[str] | None = "015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE user_queries
            ADD COLUMN IF NOT EXISTS channel    VARCHAR(16),
            ADD COLUMN IF NOT EXISTS input_mode VARCHAR(8) NOT NULL DEFAULT 'text',
            ADD COLUMN IF NOT EXISTS user_hash  VARCHAR(16),
            ADD COLUMN IF NOT EXISTS status     VARCHAR(8) NOT NULL DEFAULT 'ok',
            ADD COLUMN IF NOT EXISTS error      TEXT
    """)
    op.execute("""
        UPDATE user_queries SET channel = CASE
            WHEN api_key_prefix LIKE 'bot:%' THEN substr(api_key_prefix, 5, 16)
            WHEN api_key_id IS NOT NULL OR api_key_prefix IS NOT NULL THEN 'api'
            ELSE 'web'
        END
        WHERE channel IS NULL
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS user_queries_channel_idx ON user_queries (channel, created_at)"
    )
    op.execute("""
        CREATE TABLE IF NOT EXISTS channel_events (
            id         BIGSERIAL PRIMARY KEY,
            channel    VARCHAR(16) NOT NULL,
            kind       VARCHAR(24) NOT NULL,
            detail     TEXT,
            created_at TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS channel_events_created_idx "
        "ON channel_events (channel, created_at DESC)"
    )
    op.execute("""
        CREATE TABLE IF NOT EXISTS channel_health (
            channel    VARCHAR(16) PRIMARY KEY,
            status     VARCHAR(8) NOT NULL,
            reason     TEXT,
            since      TIMESTAMP NOT NULL DEFAULT NOW(),
            checked_at TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS admin_settings (
            key        VARCHAR(64) PRIMARY KEY,
            value      TEXT NOT NULL,
            updated_at TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS admin_settings")
    op.execute("DROP TABLE IF EXISTS channel_health")
    op.execute("DROP TABLE IF EXISTS channel_events")
    op.execute("DROP INDEX IF EXISTS user_queries_channel_idx")
    op.execute("""
        ALTER TABLE user_queries
            DROP COLUMN IF EXISTS error,
            DROP COLUMN IF EXISTS status,
            DROP COLUMN IF EXISTS user_hash,
            DROP COLUMN IF EXISTS input_mode,
            DROP COLUMN IF EXISTS channel
    """)
