"""track snapshot configuration and retain deletion task history

Revision ID: 9c4e28f61a72
Revises: 472dd5ad3938
Create Date: 2026-12-06
"""

import sqlalchemy as sa
from alembic import op

revision = "9c4e28f61a72"
down_revision = "472dd5ad3938"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "index_versions",
        sa.Column(
            "embedding_provider", sa.String(length=50), nullable=False, server_default="dashscope"
        ),
    )
    op.add_column(
        "index_versions",
        sa.Column("configuration", sa.JSON(), nullable=False, server_default="{}"),
    )
    with op.batch_alter_table("ingestion_tasks") as batch:
        batch.alter_column("document_id", existing_type=sa.String(length=36), nullable=True)


def downgrade() -> None:
    with op.batch_alter_table("ingestion_tasks") as batch:
        batch.execute("DELETE FROM ingestion_tasks WHERE document_id IS NULL")
        batch.alter_column("document_id", existing_type=sa.String(length=36), nullable=False)
    op.drop_column("index_versions", "configuration")
    op.drop_column("index_versions", "embedding_provider")
