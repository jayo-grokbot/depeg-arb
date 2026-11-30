"""General scan drops the dedicated stablecoin-monitor list at table load time."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from depeg_arb.mapping.table import TokenTable, load_table
from depeg_arb.models import (
    AlertClass,
    CanonicalInstrument,
    ContractId,
    MappingConfidence,
    MappingRecord,
    MappingStatus,
    MarketType,
    TokenStatus,
)
from depeg_arb.pipeline import run_scan
from depeg_arb.scan.alerts import tradable_depegs
from depeg_arb.scan.stablecoin import (
    exclude_monitored_stables_for_general_scan,
    is_monitored_stable_token,
    run_stablecoin_monitor,
)
from depeg_arb.strategy.fetch_plan import FetchResult
from tests.conftest import make_cfg, q
from tests.test_stablecoin_monitor import (
    NOW,
    TODAY,
    _mon_cfg,
    _no_daily,
    _no_onchain,
    _stable_q,
    _volume_pass,
)


def _tok(
    canonical_id: str,
    *,
    display_name: str | None = None,
    kind: str = "crypto_asset",
    coingecko_id: str | None = None,
    aliases: list[str] | None = None,
    contracts: list[ContractId] | None = None,
) -> CanonicalInstrument:
    return CanonicalInstrument(
        canonical_id=canonical_id,
        display_name=display_name or canonical_id,
        kind=kind,
        coingecko_id=coingecko_id,
        aliases=list(aliases or []),
        contracts=list(contracts or []),
        status=TokenStatus.ACTIVE,
    )


def _map(canonical_id: str, venue: str, symbol: str, base: str) -> MappingRecord:
    return MappingRecord(
        venue=venue,
        venue_symbol=symbol,
        market_type=MarketType.SPOT,
        canonical_id=canonical_id,
        confidence=MappingConfidence.CANONICAL,
        status=MappingStatus.ACTIVE,
        base_native=base,
        quote="USDT",
        source="test",
    )


def _sample_table() -> TokenTable:
    table = TokenTable()
    table.canonical["asset:dai"] = _tok(
        "asset:dai", display_name="Dai", kind="stablecoin", coingecko_id="dai", aliases=["DAI"]
    )
    table.canonical["listed:usde"] = _tok(
        "listed:usde", display_name="USDe", aliases=["USDE"]
    )
    table.canonical["asset:btc"] = _tok(
        "asset:btc", display_name="Bitcoin", coingecko_id="bitcoin", aliases=["BTC"]
    )
    table.canonical["asset:u-network"] = _tok(
        "asset:u-network", display_name="U Network", coingecko_id="u-network", aliases=["U"]
    )
    table.canonical["asset:tether"] = _tok(
        "asset:tether", display_name="Tether", kind="stablecoin", coingecko_id="tether", aliases=["USDT"]
    )
    table.mappings["binance|DAI/USDT|spot"] = _map("asset:dai", "binance", "DAI/USDT", "DAI")
    table.mappings["binance|BTC/USDT|spot"] = _map("asset:btc", "binance", "BTC/USDT", "BTC")
    table.mappings["binance|USDT/USD|spot"] = _map("asset:tether", "binance", "USDT/USD", "USDT")
    return table


def test_general_scan_load_skips_listed_stables_and_keeps_non_stables():
    cfg = _mon_cfg()
    table = _sample_table()
    scan_table, dropped = exclude_monitored_stables_for_general_scan(table, cfg)
    assert "asset:dai" in dropped
    assert "listed:usde" in dropped
    assert "asset:dai" not in scan_table.canonical
    assert "listed:usde" not in scan_table.canonical
    assert "binance|DAI/USDT|spot" not in scan_table.mappings
    # Non-stables and stables not on the monitor list remain.
    assert "asset:btc" in scan_table.canonical
    assert "asset:u-network" in scan_table.canonical
    assert "asset:tether" in scan_table.canonical
    assert "binance|BTC/USDT|spot" in scan_table.mappings
    assert "binance|USDT/USD|spot" in scan_table.mappings
    # Source table is not mutated.
    assert "asset:dai" in table.canonical
    assert "listed:usde" in table.canonical
    assert "binance|DAI/USDT|spot" in table.mappings


def test_filter_uses_same_monitor_ticker_list():
    cfg = _mon_cfg(tickers=["DAI"])
    table = _sample_table()
    scan_table, dropped = exclude_monitored_stables_for_general_scan(table, cfg)
    assert dropped == {"asset:dai"}
    assert "listed:usde" in scan_table.canonical
    assert "asset:btc" in scan_table.canonical


def test_official_contract_and_coingecko_id_match():
    cfg = _mon_cfg()
    table = TokenTable()
    table.canonical["asset:ethena-usde"] = _tok(
        "asset:ethena-usde",
        display_name="Ethena USDe",
        coingecko_id="ethena-usde",
        aliases=["USDE"],
        contracts=[ContractId(chain="ethereum", address="0x4c9EDD5852cd905f086C759E8383e09bff1E68B3")],
    )
    table.canonical["asset:foo"] = _tok("asset:foo", display_name="Foo", aliases=["FOO"])
    assert is_monitored_stable_token(table.canonical["asset:ethena-usde"], cfg)
    _, dropped = exclude_monitored_stables_for_general_scan(table, cfg)
    assert dropped == {"asset:ethena-usde"}


def test_token_table_rows_on_disk_and_in_memory_are_unchanged(tmp_path: Path):
    cfg = _mon_cfg()
    table = _sample_table()
    tokens_path = tmp_path / "tokens.csv"
    mappings_path = tmp_path / "mappings.csv"
    contracts_path = tmp_path / "contracts.csv"
    table.save(tokens_path, mappings_path, contracts_path)
    before = {
        "tokens": tokens_path.read_bytes(),
        "mappings": mappings_path.read_bytes(),
        "contracts": contracts_path.read_bytes(),
    }
    loaded = load_table(tokens_path, mappings_path, contracts_path)
    assert "asset:dai" in loaded.canonical
    scan_table, dropped = exclude_monitored_stables_for_general_scan(loaded, cfg)
    assert "asset:dai" in dropped
    assert "asset:dai" not in scan_table.canonical
    # load_table itself is unfiltered; source object and files stay intact.
    assert "asset:dai" in loaded.canonical
    assert "listed:usde" in loaded.canonical
    assert tokens_path.read_bytes() == before["tokens"]
    assert mappings_path.read_bytes() == before["mappings"]
    assert contracts_path.read_bytes() == before["contracts"]
    again = load_table(tokens_path, mappings_path, contracts_path)
    assert set(again.canonical) == set(loaded.canonical)
    assert "asset:dai" in again.canonical
    assert "asset:btc" in again.canonical


def test_run_scan_skips_general_depeg_for_stables_but_monitor_still_includes_them(monkeypatch):
    cfg = _mon_cfg()
    table = _sample_table()
    fresh = datetime.now(timezone.utc)
    general_quotes = [
        q("binance", "BTC/USDT", 100, now=fresh, base="BTC", canonical_id="asset:btc"),
        q("okx", "BTC-USDT", 120, now=fresh, base="BTC", canonical_id="asset:btc"),
        q("binance", "DAI/USDT", "1.00", now=fresh, base="DAI", canonical_id="asset:dai"),
        q("okx", "DAI-USDT", "1.20", now=fresh, base="DAI", canonical_id="asset:dai"),
    ]
    spot_tickers = [
        _stable_q("binance", "DAI/USDT", "1.06", base="DAI", now=fresh),
        _stable_q("okx", "DAI-USDT", "1.06", base="DAI", now=fresh),
    ]

    def fake_fetch_once(cfg, scan_table, strategy=None):
        # The filtered scan view must not still be asked to map the listed stables.
        assert "asset:dai" not in getattr(scan_table, "canonical", {})
        assert "listed:usde" not in getattr(scan_table, "canonical", {})
        assert "asset:btc" in getattr(scan_table, "canonical", {})
        return FetchResult(quotes=general_quotes, per_venue=[], fetched_at=NOW, all_spot_quotes=spot_tickers)

    def fake_run(cfg, *, cex_spot_quotes=None, fetch_cex_tickers=None, **kwargs):
        assert fetch_cex_tickers is False
        assert cex_spot_quotes == spot_tickers
        return run_stablecoin_monitor(
            cfg,
            cex_spot_quotes=cex_spot_quotes,
            fetch_cex_tickers=False,
            volume_fn=_volume_pass,
            find_pools=_no_onchain,
            daily_volumes=_no_daily,
            now=NOW,
            today=TODAY,
        )

    from depeg_arb import pipeline

    monkeypatch.setattr(pipeline, "fetch_once", fake_fetch_once)
    monkeypatch.setattr(pipeline, "run_stablecoin_monitor", fake_run)

    result, report = run_scan(cfg, table)
    general_ids = {f.canonical_id for f in tradable_depegs(report)}
    all_ids = {f.canonical_id for f in report.findings}
    assert "asset:btc" in general_ids
    assert "asset:dai" not in general_ids
    assert not any(f.canonical_id == "asset:dai" for f in report.findings)
    assert any(f.canonical_id == "stable:DAI" and f.alert_class == AlertClass.PEG for f in report.findings)
    assert "stable:DAI" in all_ids
    # all-market tickers used by the monitor were not stripped
    assert result.all_spot_quotes == spot_tickers
    # source table still has the stables
    assert "asset:dai" in table.canonical
    assert "listed:usde" in table.canonical
    assert "binance|DAI/USDT|spot" in table.mappings
