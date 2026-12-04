"""news items

新聞收集器（services/news.py）：交易所公告與加密貨幣媒體 RSS，記下來源發布時間與我們收到的時間。

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-04 13:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0016'
down_revision: Union[str, Sequence[str], None] = '0015'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'news_items',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('source', sa.String(20), nullable=False),
        sa.Column('source_id', sa.String(300), nullable=False),
        sa.Column('category', sa.String(40), nullable=True),
        sa.Column('title', sa.Text(), nullable=False),
        sa.Column('url', sa.Text(), nullable=True),
        sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('received_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('backfill', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('coins', sa.JSON(), nullable=False),
        sa.UniqueConstraint('source', 'source_id', name='uq_news_source_item'),
    )
    op.create_index('ix_news_items_source', 'news_items', ['source'])
    op.create_index('ix_news_items_received_at', 'news_items', ['received_at'])


def downgrade() -> None:
    op.drop_index('ix_news_items_received_at', table_name='news_items')
    op.drop_index('ix_news_items_source', table_name='news_items')
    op.drop_table('news_items')
