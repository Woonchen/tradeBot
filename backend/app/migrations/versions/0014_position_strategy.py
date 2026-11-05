"""position strategy owner

部位記下是哪個策略開的，讓好幾個策略可以同時跑同一個幣（各自的部位）。
既有部位從開倉那筆成交的訊號補上（策略送的才有，其他留空）。

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-05 12:00:00.000000

"""
import json
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0014'
down_revision: Union[str, Sequence[str], None] = '0013'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('positions', schema=None) as batch_op:
        batch_op.add_column(sa.Column('strategy_id', sa.Integer(), nullable=True))
        batch_op.create_index('ix_positions_strategy_id', ['strategy_id'])
    conn = op.get_bind()
    first: dict[int, int | None] = {}  # 部位 → 最早那筆成交的訊號
    for pid, sid in conn.execute(sa.text(
        "SELECT position_id, signal_id FROM trades WHERE position_id IS NOT NULL ORDER BY executed_at, id"
    )):
        first.setdefault(pid, sid)
    owners = {}
    for sid, source, raw in conn.execute(sa.text("SELECT id, source, raw_payload FROM signals WHERE source = 'strategy'")):
        raw = json.loads(raw) if isinstance(raw, str) else raw or {}
        if isinstance(raw.get("strategy_id"), int):
            owners[sid] = raw["strategy_id"]
    for pid, sid in first.items():
        if sid in owners:
            conn.execute(sa.text("UPDATE positions SET strategy_id = :o WHERE id = :p"), {"o": owners[sid], "p": pid})


def downgrade() -> None:
    with op.batch_alter_table('positions', schema=None) as batch_op:
        batch_op.drop_index('ix_positions_strategy_id')
        batch_op.drop_column('strategy_id')
