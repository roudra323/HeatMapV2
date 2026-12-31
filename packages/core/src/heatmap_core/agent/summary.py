"""Trade totals, computed in code so the model never adds anything up.

Counted as the bot detector counts them (``dex/traders.py``): per transaction,
with a multi-hop transaction's USD value taken once (its largest swap), days as
UTC dates, and "circular" meaning several swaps whose sold and bought token sets
are equal. Unlike the detector, this covers all stored trades, not 30 days.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from heatmap_core.agent.wallet_data import Trade

TOP_CONTRACTS = 5


@dataclass(frozen=True)
class TradeSummary:
    first_trade_at: datetime | None
    last_trade_at: datetime | None
    tx_count: int
    active_days: int
    tx_per_active_day: float | None
    swaps_per_tx: float | None
    circular_tx_share: float | None
    volume_usd: float | None
    unpriced_tx_count: int
    trades_by_utc_hour: list[int]
    top_contracts: list[tuple[str | None, float]]
    """(contract called, share of transactions), largest first."""


@dataclass
class _Tx:
    at: datetime
    to: str | None
    usd: Decimal | None = None
    swaps: int = 0
    sold: set[str] = field(default_factory=set)
    bought: set[str] = field(default_factory=set)


def summarize_trades(trades: Sequence[Trade]) -> TradeSummary:
    txs: dict[str, _Tx] = {}
    for trade in trades:
        at = trade.block_time.astimezone(UTC)
        tx = txs.setdefault(trade.tx_hash, _Tx(at=at, to=trade.tx_to))
        tx.at = min(tx.at, at)
        if trade.amount_usd is not None:
            tx.usd = trade.amount_usd if tx.usd is None else max(tx.usd, trade.amount_usd)
        tx.swaps += 1
        tx.sold.add(trade.token_in)
        tx.bought.add(trade.token_out)

    count = len(txs)
    times = sorted(tx.at for tx in txs.values())
    days = {at.date() for at in times}
    hours = Counter(at.hour for at in times)
    priced = [tx.usd for tx in txs.values() if tx.usd is not None]
    circular = sum(tx.swaps > 1 and tx.sold == tx.bought for tx in txs.values())
    contracts = Counter(tx.to for tx in txs.values())
    ranked = sorted(contracts.items(), key=lambda c: (-c[1], str(c[0])))[:TOP_CONTRACTS]

    return TradeSummary(
        first_trade_at=times[0] if times else None,
        last_trade_at=times[-1] if times else None,
        tx_count=count,
        active_days=len(days),
        tx_per_active_day=_ratio(count, len(days), 2),
        swaps_per_tx=_ratio(len(trades), count, 2),
        circular_tx_share=_ratio(circular, count, 4),
        volume_usd=round(float(sum(priced)), 2) if priced else None,
        unpriced_tx_count=count - len(priced),
        trades_by_utc_hour=[hours[h] for h in range(24)],
        top_contracts=[(address, round(n / count, 4)) for address, n in ranked],
    )


def _ratio(numerator: int, denominator: int, digits: int) -> float | None:
    return round(numerator / denominator, digits) if denominator else None
