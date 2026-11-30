from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from depeg_arb.cli import build_parser
from depeg_arb.config import AppConfig, VenueConfig, load_config
from depeg_arb.mapping.build_cache import (
    MappingCacheMiss,
    bind_table_output,
    import_listings_artifact,
    instrument_from_dict,
    open_mapping_cache,
    open_record_cache,
    open_replay_cache,
    quote_from_dict,
    quote_to_dict,
    sanitize_cache_value,
    strip_url_userinfo,
)
from depeg_arb.mapping.history import VenueDaySeries, complete_window
from depeg_arb.mapping.table import TokenTable
from depeg_arb.models import (
    CanonicalInstrument,
    ContractId,
    MappingConfidence,
    MappingRecord,
    MappingStatus,
    MarketType,
    PriceKind,
    PriceQuote,
    TokenStatus,
    VenueInstrument,
)
from depeg_arb.pipeline import run_update_mappings

ROOT = Path(__file__).resolve().parents[1]
ETH_LINK = "0x514910771af9ca656af840dff83e8264ecf986ca"
ETH_USDT = "0xdac17f958d2ee523a2206206994597c13d831ec7"
ASOF = date(2026, 11, 30)


def test_strip_url_userinfo_keeps_host_port():
    assert strip_url_userinfo("https://api.okx.com/api/v5/market/tickers") == "https://api.okx.com/api/v5/market/tickers"
    assert strip_url_userinfo("http://user:s3cret@127.0.0.1:7890") == "http://127.0.0.1:7890"
    cleaned = sanitize_cache_value(
        {"endpoint": "https://alice:hunter2@proxy.example:8443/path", "api_key": "should-drop", "relay_token": "nope"}
    )
    assert "hunter2" not in str(cleaned)
    assert "alice" not in str(cleaned)
    assert "should-drop" not in str(cleaned)
    assert "nope" not in str(cleaned)
    assert cleaned["endpoint"] == "https://proxy.example:8443/path"


def test_sanitize_keeps_dexscreener_token_metadata():
    cleaned = sanitize_cache_value(
        {
            "pairAddress": "0xpool",
            "dexId": "uniswap",
            "priceUsd": "180",
            "baseToken": {"address": "0x1", "symbol": "AAPL"},
            "quoteToken": {"address": "0x2", "symbol": "USDC"},
            "api_key": "should-drop",
            "relay_token": "nope",
            "token": "credential",
        }
    )
    assert cleaned["baseToken"]["symbol"] == "AAPL"
    assert cleaned["quoteToken"]["symbol"] == "USDC"
    assert cleaned["priceUsd"] == "180"
    assert "api_key" not in cleaned
    assert "relay_token" not in cleaned
    assert "token" not in cleaned


def test_cache_write_and_from_cache_read_roundtrip(tmp_path: Path):
    cache = open_record_cache(tmp_path / "cache", snapshot_id="snap-test")
    listing = VenueInstrument(
        venue="okx",
        venue_symbol="LINK-USDT",
        market_type=MarketType.SPOT,
        base_native="LINK",
        quote_native="USDT",
        venue_instrument_id="LINK-USDT",
    )
    cache.save_listings("okx", [listing])
    quotes = [
        PriceQuote(
            venue="okx",
            venue_symbol="LINK-USDT",
            market_type=MarketType.SPOT,
            base_native="LINK",
            quote_native="USDT",
            price=Decimal("18.5"),
            price_kind=PriceKind.LAST,
            fetched_at=datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc),
            last=Decimal("18.5"),
            endpoint_used="https://user:pass@www.okx.com/api/v5/market/tickers",
            raw={"secret": "not-to-be-cached"},
        )
    ]
    cache.save_quotes("okx", quotes)
    cache.save_identity(
        markets_meta={"chainlink": {"id": "chainlink", "symbol": "link", "total_volume": 10_000_000}},
        contract_index={f"ethereum:{ETH_LINK}": "chainlink"},
        tickers_by_ex={"okex": [{"base": "LINK", "target": "USDT", "coin_id": "chainlink", "_source": "coingecko"}]},
        ticker_source_stats={"sources_used": ["coingecko"]},
    )
    days = {d: Decimal("1000000") for d in complete_window(30, today=ASOF)}
    series = VenueDaySeries(venue="okx", market_type="spot", symbol="LINK-USDT", days=days, endpoint="https://www.okx.com/api/v5")
    cache.save_history({"asset:link": [series]})
    pool = {
        "pairAddress": "0xlinkpool",
        "dexId": "uniswap",
        "baseToken": {"address": ETH_LINK, "symbol": "LINK"},
        "quoteToken": {"address": ETH_USDT, "symbol": "USDT"},
        "_quote": "USDT",
    }
    cache.save_onchain_pools("ethereum", ETH_LINK, "uniswap", [pool])
    ohlcv = {d: Decimal("900000") for d in complete_window(10, today=ASOF)}
    cache.save_onchain_ohlcv("ethereum", "0xlinkpool", ohlcv, window_days=10)
    cache.save_onchain_stocks_index(
        pools=[{"chain": "ethereum", "address": ETH_LINK, "venue": "uniswap"}],
        ohlcv=[{"chain": "ethereum", "pool_address": "0xlinkpool"}],
        catalog_rows=0,
    )
    cache.finish_record(source="unit-test")

    stored = (cache.quotes_path("okx")).read_text()
    assert "user:pass" not in stored
    assert "not-to-be-cached" not in stored
    assert "www.okx.com" in stored

    replay = open_replay_cache(tmp_path / "cache", snapshot_id="snap-test")
    loaded = replay.require_listings("okx")
    assert len(loaded) == 1
    assert loaded[0].venue_symbol == "LINK-USDT"
    q = replay.require_quotes("okx")
    assert q[0].last == Decimal("18.5")
    assert q[0].raw == {}
    assert "user:pass" not in (q[0].endpoint_used or "")
    markets, contracts, tickers, stats, _err = replay.require_identity()
    assert "chainlink" in markets
    assert contracts[f"ethereum:{ETH_LINK}"] == "chainlink"
    assert tickers["okex"][0]["coin_id"] == "chainlink"
    hist = replay.require_history_series("okx", "spot", "LINK-USDT")
    assert len(hist.days) == 30
    assert replay.require_onchain_pools("ethereum", ETH_LINK, "uniswap")[0]["pairAddress"] == "0xlinkpool"
    assert Decimal("900000") in replay.require_onchain_ohlcv("ethereum", "0xlinkpool").values()
    idx = replay.require_onchain_stocks_index()
    assert idx["pools"][0]["venue"] == "uniswap"
    assert replay.missing_categories(require_volume=True) == []


def test_from_cache_missing_object_fails_clearly(tmp_path: Path):
    cache = open_record_cache(tmp_path / "cache", snapshot_id="partial")
    cache.save_listings("okx", [])
    cache.finish_record(source="partial")
    replay = open_replay_cache(tmp_path / "cache", snapshot_id="partial")
    with pytest.raises(MappingCacheMiss, match="quotes") as exc:
        replay.require_quotes("okx")
    assert "will not half-fetch" in str(exc.value)



def test_require_history_index_reads_series_json_once(tmp_path: Path, monkeypatch):
    from depeg_arb.mapping import build_cache as build_cache_mod

    cache = open_record_cache(tmp_path / "cache", snapshot_id="hist-once")
    days = {d: Decimal("1000000") for d in complete_window(30, today=ASOF)}
    series = VenueDaySeries(venue="okx", market_type="spot", symbol="LINK-USDT", days=days)
    cache.save_history({"asset:link": [series]})
    cache.finish_record(source="unit-test")

    replay = open_replay_cache(tmp_path / "cache", snapshot_id="hist-once")
    calls = {"n": 0}
    real = build_cache_mod._read_json

    def counted(path):
        calls["n"] += 1
        return real(path)

    monkeypatch.setattr(build_cache_mod, "_read_json", counted)
    first = replay.require_history_series("okx", "spot", "LINK-USDT")
    second = replay.require_history_series("okx", "spot", "LINK-USDT")
    assert len(first.days) == 30
    assert len(second.days) == 30
    assert calls["n"] == 1



def _cex_link_table() -> TokenTable:
    table = TokenTable()
    table.canonical["asset:link"] = CanonicalInstrument(
        canonical_id="asset:link",
        display_name="Chainlink",
        kind="crypto_asset",
        coingecko_id="chainlink",
        aliases=["LINK"],
        status=TokenStatus.ACTIVE,
        contracts=[ContractId(chain="ethereum", address=ETH_LINK)],
    )
    table.mappings["okx|LINK-USDT|spot"] = MappingRecord(
        venue="okx",
        venue_symbol="LINK-USDT",
        market_type=MarketType.SPOT,
        canonical_id="asset:link",
        confidence=MappingConfidence.CANONICAL,
        status=MappingStatus.ACTIVE,
        quote="USDT",
        base_native="LINK",
        venue_instrument_id="LINK-USDT",
    )
    return table


def _cfg(tmp_path: Path) -> AppConfig:
    return AppConfig(
        tokens_csv=tmp_path / "live" / "tokens.csv",
        mappings_csv=tmp_path / "live" / "mappings.csv",
        contracts_csv=tmp_path / "live" / "contracts.csv",
        review_path=tmp_path / "live" / "review_queue.json",
        output_dir=tmp_path / "live",
        meme_denylist_path=ROOT / "fixtures" / "meme_denylist.json",
        ticker_allowlist_path=ROOT / "fixtures" / "ticker_allowlist.json",
        cache_dir=tmp_path / "cache",
        volume_history_prefilter_24h_usd=0,
        retry_count=1,
        fetch_concurrency=1,
        cmc_enabled=False,
        paprika_enabled=False,
        venues={
            "okx": VenueConfig(
                name="okx",
                enabled=True,
                market_types=["spot"],
                base_urls=["https://www.okx.com"],
            )
        },
    )


class _FakeOkx:
    name = "okx"
    last_errors: list = []

    def list_instruments(self):
        return [
            VenueInstrument(
                venue="okx",
                venue_symbol="LINK-USDT",
                market_type=MarketType.SPOT,
                base_native="LINK",
                quote_native="USDT",
                venue_instrument_id="LINK-USDT",
            )
        ]

    def fetch_quotes(self, items):
        now = datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc)
        return [
            PriceQuote(
                venue="okx",
                venue_symbol="LINK-USDT",
                market_type=MarketType.SPOT,
                base_native="LINK",
                quote_native="USDT",
                price=Decimal("18.5"),
                price_kind=PriceKind.LAST,
                fetched_at=now,
                last=Decimal("18.5"),
            )
        ]


class _FakeGecko:
    last_errors: list = []

    def fetch_markets_pages(self, pages=8, per_page=250):
        return {"chainlink": {"id": "chainlink", "symbol": "link", "name": "Chainlink", "total_volume": 10_000_000}}

    def fetch_contract_index(self):
        return {f"ethereum:{ETH_LINK}": "chainlink"}

    def fetch_identity_tickers(self, exchange_id):
        return [{"base": "LINK", "target": "USDT", "coin_id": "chainlink", "_source": "coingecko", "_exchange_id": exchange_id}]


class _BoomAdapter:
    name = "okx"
    last_errors: list = []

    def list_instruments(self):
        raise AssertionError("network list_instruments should not run in --from-cache")

    def fetch_quotes(self, items):
        raise AssertionError("network fetch_quotes should not run in --from-cache")


class _FakeOnchainClient:
    last_errors: list = []

    def __init__(self, *args, **kwargs):
        pass

    def tokens(self, chain, addrs):
        pool = {
            "pairAddress": "0xlinkpool",
            "dexId": "uniswap",
            "liquidity": {"usd": 2_000_000},
            "volume": {"h24": 800_000},
            "baseToken": {"address": ETH_LINK, "symbol": "LINK"},
            "quoteToken": {"address": ETH_USDT, "symbol": "USDT"},
        }
        return [pool], "https://api.dexscreener.com/latest/dex/tokens"

    @property
    def ds(self):
        return self

    def pool_daily_volumes(self, *, chain, pool_address, window_days=10):
        return {d: Decimal("900000") for d in complete_window(int(window_days), today=ASOF)}


def test_run_update_mappings_records_then_replays_without_network(tmp_path: Path, monkeypatch):
    from depeg_arb.mapping import history as history_mod
    from depeg_arb.mapping import onchain_subset as onchain_mod
    from depeg_arb import pipeline as pipeline_mod
    from depeg_arb.adapters.common import RestClient

    def _no_network(*args, **kwargs):
        raise AssertionError(f"unexpected HTTP call args={args!r}")

    monkeypatch.setattr(RestClient, "get", _no_network)
    monkeypatch.setattr(RestClient, "post", _no_network)

    def _fake_series(self, rec, limit=31):
        mt = rec.market_type.value if hasattr(rec.market_type, "value") else str(rec.market_type)
        symbol = rec.venue_instrument_id or rec.venue_symbol or ""
        days = {d: Decimal("1000000") for d in complete_window(30, today=ASOF)}
        return VenueDaySeries(venue=rec.venue, market_type=mt, symbol=symbol, days=days)

    monkeypatch.setattr(history_mod.HistoryFetcher, "fetch_series", _fake_series)
    monkeypatch.setattr(onchain_mod, "OnchainVolumeClient", _FakeOnchainClient)
    monkeypatch.setattr(pipeline_mod, "_coingecko_for_update", lambda cfg: _FakeGecko())
    monkeypatch.setattr(pipeline_mod, "build_adapters", lambda cfg: [_FakeOkx()])

    cfg = _cfg(tmp_path)
    table = _cex_link_table()
    record = open_record_cache(cfg.cache_dir, snapshot_id="unit-full")
    record.asof_utc = datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc)

    summary = run_update_mappings(
        cfg,
        table,
        dry_run=True,
        apply_volume=True,
        refresh_seeds=False,
        fetch_cache=record,
        adapters=[_FakeOkx()],
    )
    assert summary["dry_run"] is True
    assert (record.snapshot_dir / "listings" / "okx.json").is_file()
    assert (record.snapshot_dir / "quotes" / "okx.json").is_file()
    assert (record.snapshot_dir / "identity" / "tickers_by_ex.json").is_file()
    assert (record.snapshot_dir / "history" / "series.json").is_file()
    assert record.has_onchain_pools_dir()
    assert record.has_onchain_ohlcv_dir()
    manifest = record.manifest
    assert manifest["complete"] is True

    # Replay must not call adapters, gecko, history fetcher, or HTTP.
    def _boom_series(self, rec, limit=31):
        raise AssertionError("HistoryFetcher.fetch_series should not run in --from-cache")

    monkeypatch.setattr(history_mod.HistoryFetcher, "fetch_series", _boom_series)

    class _BoomOnchain(_FakeOnchainClient):
        def tokens(self, chain, addrs):
            raise AssertionError("DexScreener tokens should not run in --from-cache")

        def pool_daily_volumes(self, *, chain, pool_address, window_days=10):
            raise AssertionError("GeckoTerminal OHLCV should not run in --from-cache")

        def __init__(self, *args, **kwargs):
            raise AssertionError("OnchainVolumeClient should not be constructed in --from-cache")

    monkeypatch.setattr(onchain_mod, "OnchainVolumeClient", _BoomOnchain)
    monkeypatch.setattr(pipeline_mod, "_coingecko_for_update", lambda cfg: (_ for _ in ()).throw(AssertionError("gecko")))
    monkeypatch.setattr(pipeline_mod, "build_adapters", lambda cfg: [_BoomAdapter()])

    replay = open_replay_cache(cfg.cache_dir, snapshot_id="unit-full")
    live_dir = tmp_path / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    (live_dir / "tokens.csv").write_text("must-not-be-overwritten\n")
    staging = tmp_path / "staging"
    cfg_out = bind_table_output(cfg, staging)
    replay_summary = run_update_mappings(
        cfg_out,
        _cex_link_table(),
        dry_run=False,
        apply_volume=True,
        refresh_seeds=False,
        fetch_cache=replay,
    )
    assert replay_summary["dry_run"] is False
    assert (staging / "tokens.csv").is_file()
    assert (staging / "mappings.csv").is_file()
    assert (live_dir / "tokens.csv").read_text() == "must-not-be-overwritten\n"
    # LINK should stay admitted and pick up a uniswap mapping from cached pools/volume.
    tokens = (staging / "tokens.csv").read_text()
    assert "asset:link" in tokens
    mappings = (staging / "mappings.csv").read_text()
    assert "uniswap" in mappings


def test_from_cache_run_fails_if_history_missing(tmp_path: Path, monkeypatch):
    from depeg_arb import pipeline as pipeline_mod

    cache = open_record_cache(tmp_path / "cache", snapshot_id="no-hist")
    cache.save_listings(
        "okx",
        [
            VenueInstrument(
                venue="okx",
                venue_symbol="LINK-USDT",
                market_type=MarketType.SPOT,
                base_native="LINK",
                quote_native="USDT",
                venue_instrument_id="LINK-USDT",
            )
        ],
    )
    cache.save_quotes(
        "okx",
        [
            PriceQuote(
                venue="okx",
                venue_symbol="LINK-USDT",
                market_type=MarketType.SPOT,
                base_native="LINK",
                quote_native="USDT",
                price=Decimal("18.5"),
                price_kind=PriceKind.LAST,
                fetched_at=datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc),
                last=Decimal("18.5"),
            )
        ],
    )
    cache.save_identity(
        markets_meta={"chainlink": {"id": "chainlink", "symbol": "link", "total_volume": 10_000_000}},
        contract_index={},
        tickers_by_ex={},
        ticker_source_stats={},
    )
    cache.finish_record(source="partial")
    monkeypatch.setattr(pipeline_mod, "build_adapters", lambda cfg: [_BoomAdapter()])
    replay = open_replay_cache(tmp_path / "cache", snapshot_id="no-hist")
    with pytest.raises(MappingCacheMiss, match="history"):
        run_update_mappings(
            _cfg(tmp_path),
            _cex_link_table(),
            dry_run=True,
            apply_volume=True,
            refresh_seeds=False,
            fetch_cache=replay,
        )


def test_update_mappings_cli_flags_and_help():
    parser = build_parser()
    args = parser.parse_args(
        [
            "update-mappings",
            "--config",
            "config.yaml",
            "--from-cache",
            "--cache-dir",
            "/tmp/cache",
            "--cache-snapshot",
            "snap",
            "--staging-dir",
            "/tmp/staging",
            "--no-cache-write",
            "--dry-run",
        ]
    )
    assert args.from_cache is True
    assert args.cache_dir == "/tmp/cache"
    assert args.cache_snapshot == "snap"
    assert args.staging_dir == "/tmp/staging"
    assert args.no_cache_write is True
    help_text = parser.parse_args.__self__._subparsers if False else ""
    u = parser._subparsers._group_actions[0].choices["update-mappings"]
    text = u.format_help()
    assert "--from-cache" in text
    assert "--cache-dir" in text
    assert "snapshot/tables" in text or "tables" in text


def test_example_config_has_cache_dir():
    cfg = load_config(ROOT / "config.example.yaml")
    assert cfg.cache_dir.name == "update-mappings"
    assert "cache" in str(cfg.cache_dir)


def test_import_listings_artifact_is_not_a_complete_snapshot(tmp_path: Path):
    src = tmp_path / "listings.json"
    src.write_text(
        '{"asof_note": "test", "listings": [{'
        '"venue": "okx", "venue_symbol": "BTC-USDT", "market_type": "spot", '
        '"base_native": "BTC", "quote_native": "USDT", "venue_instrument_id": "BTC-USDT"}]}'
    )
    cache = import_listings_artifact(src, tmp_path / "cache", snapshot_id="imported-test")
    assert cache.require_listings("okx")[0].base_native == "BTC"
    assert "identity" in cache.manifest["missing_for_offline_rebuild"]
    assert "quotes" in cache.manifest["missing_for_offline_rebuild"]
    assert "history" in cache.manifest["missing_for_offline_rebuild"]
    assert cache.manifest["complete"] is False
