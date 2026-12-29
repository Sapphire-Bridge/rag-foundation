"""add indexing_unsettled to documents

Revision ID: 0018_document_indexing_unsettled
Revises: 0017_document_content_sha256
Create Date: 2026-12-29 00:00:00
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "0018_document_indexing_unsettled"
down_revision = "0017_document_content_sha256"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documents", sa.Column("indexing_unsettled", sa.Boolean(), nullable=False, server_default=sa.text("false"))
    )
    # Nobody recorded why older uploads failed, so the provider may have indexed them.
    op.execute("UPDATE documents SET indexing_unsettled = true WHERE status <> 'DONE'")


def downgrade() -> None:
    op.drop_column("documents", "indexing_unsettled")
