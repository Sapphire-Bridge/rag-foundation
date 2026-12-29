"""add content_sha256 to documents

Revision ID: 0017_document_content_sha256
Revises: 0016_chat_sessions
Create Date: 2026-12-29 00:00:00
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "0017_document_content_sha256"
down_revision = "0016_chat_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Stays NULL for existing documents: their content is no longer available to hash.
    op.add_column("documents", sa.Column("content_sha256", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("documents", "content_sha256")
