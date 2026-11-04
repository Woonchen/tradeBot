"""multi-symbol strategies, remove shadow mode

- 移除影子模式：刪掉所有影子策略和 shadow_trades 表、mode 欄位。
- 一個策略可以套用到好幾個幣：symbol → symbols（清單），每個幣的執行狀態（last_target、last_bar_time）
  搬到 states。設定完全相同、只有幣不同的策略合併成一個（保留 id 最小的那個），
  舊訊號上的 strategy_id 改成合併後的 id，實際績效不會分家。

Revision ID: 0013
Revises: 0012
Create Date: 2026-11-04 12:00:00.000000

"""
import json
import re
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0013'
down_revision: Union[str, Sequence[str], None] = '0012'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 這些都一樣才算「同一個策略」
SAME = ("strategy", "market", "interval", "params", "enabled", "enter_on_enable", "size_mode", "size_value",
        "leverage", "stop_loss_pct", "take_profit_pct", "pyramid_atr", "pyramid_max", "pyramid_frac")


def _ticker(raw: str) -> str:  # 跟 exchange.base.normalize_ticker 一樣（migration 不 import app 程式碼）
    t = raw.strip().upper()
    if ":" in t:
        t = t.split(":", 1)[1]
    if t.endswith(".P"):
        t = t[:-2]
    return t.replace("-", "").replace("_", "")


def _without_coin(name: str, ticker: str) -> str:
    """名稱拿掉幣名，例如「BTC 4h 均線｜+VP」→「4h 均線｜+VP」。"""
    coin = ticker.removesuffix("USDT")
    out = re.sub(rf"(?<![A-Za-z]){re.escape(ticker)}(?![A-Za-z])", "", name, flags=re.I)
    if coin:
        out = re.sub(rf"(?<![A-Za-z]){re.escape(coin)}(?![A-Za-z])", "", out, flags=re.I)
    return re.sub(r"\s+", " ", out).strip(" ·-｜|")


def _merged_name(rows: list[dict]) -> str:
    names = [_without_coin(r["name"], _ticker(r["symbol"])) for r in rows]
    return (names[0] or rows[0]["strategy"])[:64]


def _json(v):
    return json.loads(v) if isinstance(v, str) else v


def upgrade() -> None:
    """Upgrade schema."""
    conn = op.get_bind()
    cfgs = sa.table(
        'strategy_configs', sa.column('id', sa.Integer), sa.column('name', sa.String), sa.column('mode', sa.String),
        sa.column('symbol', sa.String), sa.column('symbols', sa.JSON), sa.column('states', sa.JSON),
        sa.column('last_target', sa.String), sa.column('last_bar_time', sa.Integer), sa.column('params', sa.JSON),
        sa.column('created_at', sa.DateTime(timezone=True)), sa.column('enabled_at', sa.DateTime(timezone=True)),
        *[sa.column(c) for c in SAME if c != "params"],
    )
    signals = sa.table('signals', sa.column('id', sa.Integer), sa.column('source', sa.String),
                       sa.column('raw_payload', sa.JSON))

    # 1. 影子策略和它們的虛擬交易
    conn.execute(sa.text("DELETE FROM shadow_trades"))
    conn.execute(cfgs.delete().where(cfgs.c.mode == 'shadow'))
    op.drop_table('shadow_trades')

    with op.batch_alter_table('strategy_configs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('symbols', sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column('states', sa.JSON(), nullable=True))

    # 2. 合併設定相同、只有幣不同的策略
    rows = [dict(r._mapping) for r in conn.execute(sa.select(cfgs).order_by(cfgs.c.id))]
    groups: dict[str, list[dict]] = {}
    for r in rows:
        key = json.dumps([_json(r[c]) if c == "params" else r[c] for c in SAME], sort_keys=True, default=str)
        groups.setdefault(key, []).append(r)
    moved: dict[int, int] = {}  # 被合併掉的 id → 保留的 id
    for members in groups.values():
        keep = members[0]
        symbols, states = [], {}
        for m in members:
            t = _ticker(m["symbol"])
            if t in symbols:  # 同一個幣兩個一樣的策略（停用中的才可能）：只留一個
                continue
            symbols.append(t)
            if m["last_target"] is not None:
                states[t] = {"target": m["last_target"], "bar_time": m["last_bar_time"]}
        values = {"symbols": symbols, "states": states}
        if len(members) > 1:
            values |= {"name": _merged_name(members), "created_at": min(m["created_at"] for m in members)}
            starts = [m["enabled_at"] for m in members if m["enabled_at"] is not None]
            values["enabled_at"] = min(starts) if starts else None
        conn.execute(cfgs.update().where(cfgs.c.id == keep["id"]).values(**values))
        for m in members[1:]:
            moved[m["id"]] = keep["id"]
    if moved:
        conn.execute(cfgs.delete().where(cfgs.c.id.in_(list(moved))))
        for sid, raw in conn.execute(sa.select(signals.c.id, signals.c.raw_payload).where(signals.c.source == 'strategy')):
            raw = _json(raw) or {}
            if raw.get("strategy_id") in moved:
                conn.execute(signals.update().where(signals.c.id == sid)
                             .values(raw_payload={**raw, "strategy_id": moved[raw["strategy_id"]]}))

    with op.batch_alter_table('strategy_configs', schema=None) as batch_op:
        batch_op.alter_column('symbols', existing_type=sa.JSON(), nullable=False)
        batch_op.alter_column('states', existing_type=sa.JSON(), nullable=False)
        batch_op.drop_column('symbol')
        batch_op.drop_column('mode')
        batch_op.drop_column('last_target')
        batch_op.drop_column('last_bar_time')


def downgrade() -> None:
    """Downgrade schema：每個策略只還原第一個幣（其他幣的設定會遺失），影子交易不會回來。"""
    with op.batch_alter_table('strategy_configs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('symbol', sa.String(length=40), nullable=True))
        batch_op.add_column(sa.Column('mode', sa.String(length=8), server_default='live', nullable=False))
        batch_op.add_column(sa.Column('last_target', sa.String(length=5), nullable=True))
        batch_op.add_column(sa.Column('last_bar_time', sa.Integer(), nullable=True))
    conn = op.get_bind()
    cfgs = sa.table('strategy_configs', sa.column('id', sa.Integer), sa.column('symbol', sa.String),
                    sa.column('symbols', sa.JSON), sa.column('states', sa.JSON),
                    sa.column('last_target', sa.String), sa.column('last_bar_time', sa.Integer))
    for cid, symbols, states in conn.execute(sa.select(cfgs.c.id, cfgs.c.symbols, cfgs.c.states)):
        symbols, states = _json(symbols) or ["BTCUSDT"], _json(states) or {}
        st = states.get(symbols[0], {})
        conn.execute(cfgs.update().where(cfgs.c.id == cid).values(
            symbol=symbols[0], last_target=st.get("target"), last_bar_time=st.get("bar_time")))
    with op.batch_alter_table('strategy_configs', schema=None) as batch_op:
        batch_op.alter_column('symbol', existing_type=sa.String(length=40), nullable=False)
        batch_op.drop_column('states')
        batch_op.drop_column('symbols')
    op.create_table(
        'shadow_trades',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('strategy_id', sa.Integer(), nullable=False),
        sa.Column('symbol', sa.String(length=40), nullable=False),
        sa.Column('market', sa.String(length=10), nullable=False),
        sa.Column('side', sa.String(length=5), nullable=False),
        sa.Column('qty', sa.Float(), nullable=False),
        sa.Column('entry_price', sa.Float(), nullable=False),
        sa.Column('entry_bar', sa.Integer(), nullable=False),
        sa.Column('entry_time', sa.DateTime(timezone=True), nullable=False),
        sa.Column('entry_fee', sa.Float(), nullable=False),
        sa.Column('stop_price', sa.Float(), nullable=True),
        sa.Column('take_profit_price', sa.Float(), nullable=True),
        sa.Column('exit_price', sa.Float(), nullable=True),
        sa.Column('exit_time', sa.DateTime(timezone=True), nullable=True),
        sa.Column('exit_fee', sa.Float(), nullable=False),
        sa.Column('pnl', sa.Float(), nullable=False),
        sa.Column('exit_reason', sa.String(length=12), nullable=True),
        sa.Column('funding', sa.Float(), server_default='0', nullable=False),
        sa.Column('funding_until', sa.Integer(), nullable=True),
        sa.Column('adds', sa.Integer(), server_default='0', nullable=False),
        sa.Column('last_fill_price', sa.Float(), nullable=True),
        sa.ForeignKeyConstraint(['strategy_id'], ['strategy_configs.id'], name='fk_shadow_trades_strategy_id'),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('shadow_trades', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_shadow_trades_exit_time'), ['exit_time'], unique=False)
        batch_op.create_index(batch_op.f('ix_shadow_trades_strategy_id'), ['strategy_id'], unique=False)
