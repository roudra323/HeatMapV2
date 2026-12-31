"""The agent's tools on the demo dataset, read from the database and from a snapshot."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from heatmap_api import snapshot
from heatmap_api.main import create_app
from heatmap_core.agent.summary import summarize_trades
from heatmap_core.agent.tools import WalletTools
from heatmap_core.agent.wallet_data import DbWalletData, JsonWalletData, WalletData
from heatmap_core.config import Settings
from heatmap_core.db.models import DexTrader
from heatmap_core.demo import demo_address, run_demo
from tests.support import ethereum

NOW = datetime(2026, 6, 1, tzinfo=UTC)
CHAIN_ID = ethereum().chain_id
# Verdicts and tags the demo produces; none may reach a result.
HIDDEN_VALUES = (
    "private_contract",
    "settlement_signer",
    "batch_executor",
    "high_frequency",
    "sybil_suspect",
    "stablecoin_heavy",
    "nft_trader",
)


def run_all(data: WalletData, wallet: str) -> dict[str, Any]:
    tools = WalletTools(data, wallet)
    results = (
        tools.get_trade_summary(),
        tools.get_recent_trades(),
        tools.get_wallet_profile(),
        tools.get_counterparties(),
    )
    return {type(r).__name__: r.model_dump(mode="json") for r in results}


@pytest.fixture
def traders(engine: Engine, session: Session) -> list[DexTrader]:
    run_demo(engine, ethereum(), Settings(), now=NOW)
    return list(session.scalars(select(DexTrader)))


def test_totals_match_the_detector(session: Session, traders: list[DexTrader]) -> None:
    data = DbWalletData(session, CHAIN_ID)
    since = NOW - timedelta(days=Settings().discovery.window_days)
    assert traders
    for trader in traders:
        recent = [t for t in data.trades(trader.address) if t.block_time >= since]
        s = summarize_trades(recent)
        assert (s.tx_count, s.active_days) == (trader.tx_count, trader.active_days)
        assert s.swaps_per_tx == pytest.approx(trader.swaps_per_tx, abs=0.01)
        assert s.circular_tx_share == pytest.approx(trader.arbitrage_share, abs=0.0001)
        assert s.volume_usd == pytest.approx(float(trader.volume_usd or 0), abs=0.01)


def test_database_and_snapshot_give_the_same_results(
    engine: Engine,
    session: Session,
    traders: list[DexTrader],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(Settings(), engine)
    monkeypatch.setattr(snapshot, "app", app)
    snapshot.export(tmp_path)
    database = DbWalletData(session, CHAIN_ID)
    wallets = [t.address for t in traders] + [demo_address(1, 0)]

    results = {w: run_all(database, w) for w in wallets}

    # The exporter skips hubs, so add the called contracts' labels, as evals will need to.
    client = TestClient(app)
    for result in results.values():
        for contract in result["TradeSummaryResult"]["top_contracts"]:
            path = tmp_path / "wallets" / f"{contract['address']}.json"
            if contract["address"] and not path.exists():
                res = client.get(f"/v1/wallets/{contract['address']}")
                response = {"status": res.status_code, "body": res.json()}
                path.write_text(json.dumps({"profile": {"all": response}}))

    files = JsonWalletData(tmp_path)
    for wallet, expected in results.items():
        assert run_all(files, wallet) == expected, wallet
        text = json.dumps(expected)
        assert not [v for v in HIDDEN_VALUES if v in text], wallet
