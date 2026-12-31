"""The agent's four read-only tools.

A :class:`WalletTools` is bound to one wallet and its tools take no arguments,
so the model cannot look up another address. Every result field is named here:
never pass a reader record or a database row straight through.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from functools import cached_property
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from heatmap_core.agent.sanitize import LABEL_LENGTH, SYMBOL_LENGTH, clean_text
from heatmap_core.agent.summary import summarize_trades
from heatmap_core.agent.wallet_data import Profile, Trade, WalletData
from heatmap_core.primitives import normalize_address

RECENT_TRADE_LIMIT = 20
UNLABELLED = "unlabelled"

# ``most_similar_wallet`` is left out on purpose: it names another wallet.
BEHAVIOUR_FIELDS = (
    "transfer_count",
    "tx_count",
    "active_days",
    "lifespan_days",
    "days_since_last",
    "volume_usd",
    "netflow_usd",
    "degree",
    "distinct_tokens",
    "share_stablecoin",
    "share_nft",
    "share_cex",
    "share_dex_router",
    "funder_cluster_size",
    "max_counterparty_jaccard",
)


class Result(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Contract(Result):
    address: str | None
    """``None`` for a transaction that called no contract."""
    label: str
    category: str | None


class ContractShare(Contract):
    share: float


class TimeRange(Result):
    first: datetime
    last: datetime


class TradeSummaryResult(Result):
    """Totals over all stored trades."""

    time_range: TimeRange | None
    tx_count: int
    active_days: int
    tx_per_active_day: float | None
    swaps_per_tx: float | None
    circular_tx_share: float | None
    volume_usd: float | None
    unpriced_tx_count: int
    """Transactions with no USD price, left out of ``volume_usd``."""
    trades_by_utc_hour: list[int]
    """Transactions per hour of the day; index 0 is 00:00 to 00:59 UTC."""
    top_contracts: list[ContractShare]


class Swap(Result):
    time: datetime
    tx_hash: str
    protocol: str
    contract: Contract
    token_in: str
    token_out: str
    amount_usd: float | None


class RecentTradesResult(Result):
    total_swaps: int
    swaps: list[Swap]
    """Newest first. Swaps of one transaction share a ``tx_hash``."""


class EntityResult(Result):
    name: str
    category: str


class WalletProfileResult(Result):
    status: Literal["tracked", "not_tracked"]
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    funded_by: str | None = None
    entity: EntityResult | None = None
    transfer_behaviour: dict[str, int | float | None] | None = None
    """Computed from token transfers, not DEX trades."""


class Counterparty(Result):
    address: str
    label: str
    category: str | None
    transfer_count: int


class CounterpartiesResult(Result):
    status: Literal["tracked", "not_tracked"]
    """``not_tracked``: history is not synced, so a short or empty list proves nothing."""
    counterparties: list[Counterparty]


class WalletTools:
    """Tools for one investigation. Reads are cached for the length of the run."""

    def __init__(self, data: WalletData, wallet: str) -> None:
        self._data = data
        self._address = normalize_address(wallet)
        self._contracts: dict[str, Contract] = {}

    @cached_property
    def _trades(self) -> list[Trade]:
        return self._data.trades(self._address)

    @cached_property
    def _profile(self) -> Profile | None:
        return self._data.profile(self._address)

    def _contract(self, to: str | None) -> Contract:
        if to is None:
            return Contract(address=None, label=UNLABELLED, category=None)
        if to not in self._contracts:
            entity = self._data.entity(to)
            self._contracts[to] = Contract(
                address=to,
                label=(entity and clean_text(entity.name, LABEL_LENGTH)) or UNLABELLED,
                category=clean_text(entity.category, LABEL_LENGTH) if entity else None,
            )
        return self._contracts[to]

    def get_trade_summary(self) -> TradeSummaryResult:
        s = summarize_trades(self._trades)
        first, last = s.first_trade_at, s.last_trade_at
        return TradeSummaryResult(
            time_range=TimeRange(first=first, last=last) if first and last else None,
            tx_count=s.tx_count,
            active_days=s.active_days,
            tx_per_active_day=s.tx_per_active_day,
            swaps_per_tx=s.swaps_per_tx,
            circular_tx_share=s.circular_tx_share,
            volume_usd=s.volume_usd,
            unpriced_tx_count=s.unpriced_tx_count,
            trades_by_utc_hour=s.trades_by_utc_hour,
            top_contracts=[
                ContractShare(**self._contract(to).model_dump(), share=share)
                for to, share in s.top_contracts
            ],
        )

    def get_recent_trades(self) -> RecentTradesResult:
        return RecentTradesResult(
            total_swaps=len(self._trades),
            swaps=[
                Swap(
                    time=t.block_time.astimezone(UTC),
                    tx_hash=t.tx_hash,
                    protocol=clean_text(t.protocol, LABEL_LENGTH) or "unknown",
                    contract=self._contract(t.tx_to),
                    token_in=clean_text(t.token_in_symbol, SYMBOL_LENGTH) or "unknown",
                    token_out=clean_text(t.token_out_symbol, SYMBOL_LENGTH) or "unknown",
                    amount_usd=None if t.amount_usd is None else float(t.amount_usd),
                )
                for t in self._trades[:RECENT_TRADE_LIMIT]
            ],
        )

    def get_wallet_profile(self) -> WalletProfileResult:
        p = self._profile
        if p is None:
            return WalletProfileResult(status="not_tracked")
        return WalletProfileResult(
            status="tracked",
            first_seen_at=p.first_seen_at.astimezone(UTC) if p.first_seen_at else None,
            last_seen_at=p.last_seen_at.astimezone(UTC) if p.last_seen_at else None,
            funded_by=p.funded_by,
            entity=EntityResult(
                name=clean_text(p.entity.name, LABEL_LENGTH) or UNLABELLED,
                category=clean_text(p.entity.category, LABEL_LENGTH) or UNLABELLED,
            )
            if p.entity
            else None,
            transfer_behaviour=_behaviour(p.summary),
        )

    def get_counterparties(self) -> CounterpartiesResult:
        return CounterpartiesResult(
            status="tracked" if self._profile else "not_tracked",
            counterparties=[
                Counterparty(
                    address=n.address,
                    label=clean_text(n.label, LABEL_LENGTH) or UNLABELLED,
                    category=clean_text(n.category, LABEL_LENGTH),
                    transfer_count=n.transfer_count,
                )
                for n in self._data.neighbors(self._address)
            ],
        )


def _behaviour(summary: Mapping[str, Any]) -> dict[str, int | float | None]:
    out: dict[str, int | float | None] = {}
    for key in BEHAVIOUR_FIELDS:
        if key in summary:
            value = summary[key]
            if value is None or (isinstance(value, int | float) and not isinstance(value, bool)):
                out[key] = value
    return out
