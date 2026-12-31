"""What the agent's tools can read about a wallet.

Two readers implement :class:`WalletData`: the database, and snapshot files for
evals, so both run the same tool code. The records below carry only what a tool
may use. The detector's verdict, tags, clusters, anomaly, drift, communities and
watchlist status are dropped here, so no tool can leak them.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy.orm import Session

from heatmap_core.db.models import EntityLabel
from heatmap_core.exports.dex import wallet_trades
from heatmap_core.exports.read_models import wallet_profile
from heatmap_core.graph.ego import ego_network
from heatmap_core.primitives import normalize_address

COUNTERPARTY_LIMIT = 15


@dataclass(frozen=True)
class Entity:
    name: str
    category: str


@dataclass(frozen=True)
class Profile:
    first_seen_at: datetime | None
    last_seen_at: datetime | None
    funded_by: str | None
    entity: Entity | None
    summary: Mapping[str, Any]
    """Raw behaviour features; the tools pick the fields the model may see."""


@dataclass(frozen=True)
class Trade:
    tx_hash: str
    block_time: datetime
    protocol: str
    tx_to: str | None
    token_in: str
    token_in_symbol: str | None
    token_out: str
    token_out_symbol: str | None
    amount_usd: Decimal | None


@dataclass(frozen=True)
class Neighbor:
    address: str
    label: str | None
    category: str | None
    transfer_count: int
    """Transfers in both directions."""


class WalletData(Protocol):
    def profile(self, address: str) -> Profile | None:
        """``None`` means not tracked. It is not evidence about the wallet."""
        ...

    def entity(self, address: str) -> Entity | None:
        """The public label of a contract."""
        ...

    def trades(self, address: str) -> list[Trade]:
        """Every stored swap the wallet signed, newest first."""
        ...

    def neighbors(self, address: str) -> list[Neighbor]:
        """The busiest direct counterparties, busiest first."""
        ...


def _neighbors(
    center: str,
    nodes: Iterable[tuple[str, str | None, str | None]],
    edges: Iterable[tuple[str, str, int]],
) -> list[Neighbor]:
    counts: dict[str, int] = {}
    for src, dst, tx_count in edges:
        if center in (src, dst):
            other = dst if src == center else src
            counts[other] = counts.get(other, 0) + tx_count
    found = [
        Neighbor(address, label, category, counts[address])
        for address, label, category in nodes
        if address != center and address in counts
    ]
    found.sort(key=lambda n: (-n.transfer_count, n.address))
    return found[:COUNTERPARTY_LIMIT]


class DbWalletData:
    def __init__(self, session: Session, chain_id: int) -> None:
        self._session = session
        self._chain_id = chain_id

    def profile(self, address: str) -> Profile | None:
        found = wallet_profile(self._session, self._chain_id, normalize_address(address))
        if found is None:
            return None
        wallet, entity = found.wallet, found.entity
        return Profile(
            first_seen_at=wallet.first_seen_at if wallet else None,
            last_seen_at=wallet.last_seen_at if wallet else None,
            funded_by=wallet.funded_by if wallet else None,
            entity=Entity(entity.name, entity.category) if entity else None,
            summary=found.summary,
        )

    def entity(self, address: str) -> Entity | None:
        key = (self._chain_id, normalize_address(address))
        label = self._session.get(EntityLabel, key)
        return Entity(label.name, label.category) if label else None

    def trades(self, address: str) -> list[Trade]:
        _, rows = wallet_trades(
            self._session, self._chain_id, normalize_address(address), limit=None, offset=0
        )
        return [
            Trade(
                tx_hash=r.tx_hash,
                block_time=r.block_time,
                protocol=r.protocol,
                tx_to=r.tx_to,
                token_in=r.token_in,
                token_in_symbol=r.token_in_symbol,
                token_out=r.token_out,
                token_out_symbol=r.token_out_symbol,
                amount_usd=r.amount_usd,
            )
            for r in rows
        ]

    def neighbors(self, address: str) -> list[Neighbor]:
        center = normalize_address(address)
        network = ego_network(
            self._session, self._chain_id, center, depth=1, limit=COUNTERPARTY_LIMIT
        )
        return _neighbors(
            center,
            ((n.address, n.label, n.category) for n in network.nodes),
            ((e.src, e.dst, e.tx_count) for e in network.edges),
        )


class JsonWalletData:
    """Reads the demo snapshot's layout, ``<root>/wallets/<address>.json``."""

    def __init__(self, root: Path) -> None:
        self._wallets = root / "wallets"

    def profile(self, address: str) -> Profile | None:
        data = self._file(address)
        if data is None:
            return None
        response = data["profile"]["all"]
        body = response["body"]
        if response["status"] == 404 and str(body.get("detail", "")).startswith(
            "wallet not seen yet"
        ):
            return None
        _require_ok(response)
        entity = body["entity"]
        return Profile(
            first_seen_at=_time(body["first_seen_at"]),
            last_seen_at=_time(body["last_seen_at"]),
            funded_by=body["funded_by"],
            entity=Entity(entity["name"], entity["category"]) if entity else None,
            summary=body["summary"],
        )

    def entity(self, address: str) -> Entity | None:
        found = self.profile(address)
        return found.entity if found else None

    def trades(self, address: str) -> list[Trade]:
        data = self._file(address)
        return [
            Trade(
                tx_hash=t["tx_hash"],
                block_time=datetime.fromisoformat(t["block_time"]),
                protocol=t["protocol"],
                tx_to=t["tx_to"],
                token_in=t["token_in"],
                token_in_symbol=t["token_in_symbol"],
                token_out=t["token_out"],
                token_out_symbol=t["token_out_symbol"],
                amount_usd=None if t["amount_usd"] is None else Decimal(t["amount_usd"]),
            )
            for t in (data["trades"] if data else [])
        ]

    def neighbors(self, address: str) -> list[Neighbor]:
        data = self._file(address)
        if data is None:
            return []
        response = data["neighbors"]["1"]
        _require_ok(response)
        network = response["body"]
        return _neighbors(
            normalize_address(address),
            ((n["address"], n["label"], n["category"]) for n in network["nodes"]),
            ((e["src"], e["dst"], e["tx_count"]) for e in network["edges"]),
        )

    def _file(self, address: str) -> dict[str, Any] | None:
        """``None`` if there is no file for the address. A missing snapshot is an error."""
        if not self._wallets.is_dir():
            raise FileNotFoundError(f"no snapshot at {self._wallets}")
        path = self._wallets / f"{normalize_address(address)}.json"
        if not path.exists():
            return None
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return data


def _require_ok(response: Mapping[str, Any]) -> None:
    if response["status"] != 200:
        raise ValueError(f"snapshot holds a {response['status']} response")


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None
