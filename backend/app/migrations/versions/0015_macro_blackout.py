"""strategy macro blackout

策略可以設定在 CPI／非農公布前後不持倉（見 engine/macro.py）；既有策略預設關閉。

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-04 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0015'
down_revision: Union[str, Sequence[str], None] = '0014'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('strategy_configs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('macro_blackout', sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table('strategy_configs', schema=None) as batch_op:
        batch_op.drop_column('macro_blackout')
