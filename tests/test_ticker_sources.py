"""Identity tickers: CoinGecko derivatives route, CMC, CoinPaprika, merge, allowlist."""

from types import SimpleNamespace

import pytest

from depeg_arb.adapters.coinmarketcap import (
    CoinMarketCapAdapter,
    CoinMarketCapKeyMissing,
    cmc_api_key,
    normalize_cmc_pair,
)
from depeg_arb.adapters.coinpaprika import normalize_paprika_market, paprika_id_to_gecko_id
from depeg_arb.adapters.coingecko import CoinGeckoAdapter, is_derivative_exchange_id
from depeg_arb.http_util import HttpError, HttpResult
from depeg_arb.mapping.enrich import enrich_listings, build_ticker_index
from depeg_arb.mapping.ticker_sources import collect_identity_tickers, merge_identity_tickers
from depeg_arb.mapping.updater import propose_updates, resolve_allowlist_canonical
from depeg_arb.mapping.table import TokenTable
from depeg_arb.models import CanonicalInstrument, MarketType, VenueInstrument


class _FakeRes:
    def __init__(self, data, endpoint_used="https://api.coingecko.com/api/v3", status=200):
        self.data = data
        self.endpoint_used = endpoint_used
        self.status = status
        self.url = endpoint_used


def test_derivative_exchange_ids_are_recognized():
    assert is_derivative_exchange_id("binance_futures")
    assert is_derivative_exchange_id("okex_swap")
    assert is_derivative_exchange_id("bybit")
    assert is_derivative_exchange_id("hyperliquid")
    assert not is_derivative_exchange_id("binance")
    assert not is_derivative_exchange_id("bybit_spot")


def test_coingecko_uses_derivatives_route_not_empty_spot_tickers():
    """HTTP 200 + empty /exchanges/{id}/tickers must not be treated as the book."""
    gecko = CoinGeckoAdapter(min_interval=0, attempts=1)
    calls = []

    def _get(path, params=None):
        calls.append((path, params))
        if path.startswith("/derivatives/exchanges/"):
            return _FakeRes(
                {
                    "name": "Binance (Futures)",
                    "tickers": [
                        {
                            "symbol": "BTCUSDT",
                            "base": "BTC",
                            "target": "USDT",
                            "coin_id": "bitcoin",
                            "contract_type": "perpetual",
                        }
                    ],
                }
            )
        if "/tickers" in path:
            return _FakeRes({"name": "Binance (Futures)", "tickers": []})
        raise AssertionError(path)

    gecko._get = _get
    rows = gecko.fetch_identity_tickers("binance_futures")
    assert len(rows) == 1
    assert rows[0]["coin_id"] == "bitcoin"
    assert rows[0]["_cg_route"] == "derivatives_exchanges"
    assert any(p.startswith("/derivatives/exchanges/binance_futures") for p, _ in calls)
    assert not any("/exchanges/binance_futures/tickers" in p for p, _ in calls)


def test_coingecko_derivatives_empty_does_not_trust_empty_spot_route():
    gecko = CoinGeckoAdapter(min_interval=0, attempts=1)

    def _get(path, params=None):
        if path.startswith("/derivatives/exchanges/"):
            return _FakeRes({"name": "Bybit (Futures)", "tickers": []})
        return _FakeRes({"name": "Bybit (Futures)", "tickers": []})

    gecko._get = _get
    rows = gecko.fetch_identity_tickers("bybit")
    assert rows == []
    kinds = {e.get("error") for e in gecko.last_errors}
    assert "empty_tickers" in kinds or "empty_on_derivatives_route_and_spot_tickers_route" in kinds


def test_cmc_key_missing_is_explicit(monkeypatch):
    monkeypatch.delenv("CMC_PRO_API_KEY", raising=False)
    monkeypatch.delenv("COINMARKETCAP_API_KEY", raising=False)
    monkeypatch.delenv("CMC_API_KEY", raising=False)
    assert cmc_api_key() is None
    adapter = CoinMarketCapAdapter(attempts=1)
    assert adapter.has_key() is False
    with pytest.raises(CoinMarketCapKeyMissing):
        adapter.require_key()
    with pytest.raises(CoinMarketCapKeyMissing):
        adapter.fetch_market_pairs("binance")


def test_normalize_cmc_perpetual_pair_maps_slug_to_known_gecko_id():
    row = {
        "market_pair": "BTC/USDT",
        "category": "perpetual",
        "market_pair_base": {"currency_id": 1, "currency_symbol": "BTC", "exchange_symbol": "BTC"},
        "market_pair_quote": {"currency_id": 825, "currency_symbol": "USDT", "exchange_symbol": "USDT"},
    }
    t = normalize_cmc_pair(
        row,
        cg_exchange_id="binance_futures",
        market_type="swap",
        slug_by_currency_id={1: "bitcoin"},
        known_gecko_ids={"bitcoin", "ethereum"},
    )
    assert t is not None
    assert t["coin_id"] == "bitcoin"
    assert t["base"] == "BTC" and t["target"] == "USDT"
    assert t["_source"] == "coinmarketcap"


def test_normalize_cmc_drops_dated_futures_and_unknown_slugs():
    dated = {
        "market_pair": "BTC/USDT",
        "category": "futures",
        "market_pair_base": {"currency_id": 1, "currency_symbol": "BTC"},
        "market_pair_quote": {"currency_id": 825, "currency_symbol": "USDT"},
    }
    assert (
        normalize_cmc_pair(
            dated,
            cg_exchange_id="binance_futures",
            market_type="swap",
            slug_by_currency_id={1: "bitcoin"},
            known_gecko_ids={"bitcoin"},
        )
        is None
    )
    unknown = {
        "market_pair": "FOO/USDT",
        "category": "perpetual",
        "market_pair_base": {"currency_id": 99, "currency_symbol": "FOO"},
        "market_pair_quote": {"currency_id": 825, "currency_symbol": "USDT"},
    }
    assert (
        normalize_cmc_pair(
            unknown,
            cg_exchange_id="binance_futures",
            market_type="swap",
            slug_by_currency_id={99: "foo-token-not-in-gecko"},
            known_gecko_ids={"bitcoin"},
        )
        is None
    )


def test_paprika_id_and_market_normalization():
    assert paprika_id_to_gecko_id("btc-bitcoin", {"bitcoin"}) == "bitcoin"
    assert paprika_id_to_gecko_id("ethereum", {"ethereum"}) == "ethereum"
    assert paprika_id_to_gecko_id("xyz-not-a-coin", {"bitcoin"}) is None
    row = {
        "pair": "ETH/USDT",
        "base_currency_id": "eth-ethereum",
        "category": "Derivatives",
        "quotes": {"USD": {"price": 3000, "volume_24h": 1}},
    }
    t = normalize_paprika_market(
        row, cg_exchange_id="binance_futures", market_type="swap", known_gecko_ids={"ethereum"}
    )
    assert t["coin_id"] == "ethereum"
    assert t["_source"] == "coinpaprika"
    # volume on the paprika row must not be treated as admission input here
    assert "volume_24h" in (t.get("quotes") or {}).get("USD", {})


def test_merge_fills_gaps_without_overwriting_coingecko():
    existing = [{"base": "BTC", "target": "USDT", "coin_id": "bitcoin", "_source": "coingecko"}]
    incoming = [
        {"base": "BTC", "target": "USDT", "coin_id": "wrapped-bitcoin", "_source": "coinmarketcap"},
        {"base": "ETH", "target": "USDT", "coin_id": "ethereum", "_source": "coinmarketcap"},
    ]
    merged, added = merge_identity_tickers(existing, incoming, exchange_id="binance_futures")
    assert added == 1
    btc = [t for t in merged if t["base"] == "BTC"]
    assert len(btc) == 1 and btc[0]["coin_id"] == "bitcoin" and btc[0]["_source"] == "coingecko"
    assert any(t["coin_id"] == "ethereum" and t["_source"] == "coinmarketcap" for t in merged)


def test_collect_identity_tickers_uses_cmc_and_paprika_as_real_sources():
    gecko = SimpleNamespace(
        fetch_identity_tickers=lambda ex: (
            [{"base": "BTC", "target": "USDT", "coin_id": "bitcoin", "_source": "coingecko"}]
            if ex == "binance_futures"
            else []
        )
    )
    cmc = SimpleNamespace(
        has_key=lambda: True,
        last_errors=[],
        fetch_tickers_for_cg_exchange=lambda ex, known_gecko_ids=None: [
            {"base": "ETH", "target": "USDT", "coin_id": "ethereum", "_source": "coinmarketcap", "_exchange_id": ex}
        ],
    )
    paprika = SimpleNamespace(
        last_errors=[],
        fetch_tickers_for_cg_exchange=lambda ex, known_gecko_ids=None: [
            {"base": "SOL", "target": "USDT", "coin_id": "solana", "_source": "coinpaprika", "_exchange_id": ex}
        ],
    )
    tickers, stats = collect_identity_tickers(
        ["binance_futures"],
        gecko=gecko,
        cmc=cmc,
        paprika=paprika,
        known_gecko_ids={"bitcoin", "ethereum", "solana"},
    )
    rows = tickers["binance_futures"]
    ids = {t["coin_id"] for t in rows}
    assert ids == {"bitcoin", "ethereum", "solana"}
    assert stats["cmc_key_missing"] is False
    assert "coingecko" in stats["sources_used"]
    assert "coinmarketcap" in stats["sources_used"]
    assert "coinpaprika" in stats["sources_used"]


def test_collect_records_missing_cmc_key_and_still_uses_paprika():
    gecko = SimpleNamespace(fetch_identity_tickers=lambda ex: [])
    cmc = SimpleNamespace(has_key=lambda: False, last_errors=[], fetch_tickers_for_cg_exchange=lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call market-pairs without a key")))
    paprika = SimpleNamespace(
        last_errors=[],
        fetch_tickers_for_cg_exchange=lambda ex, known_gecko_ids=None: [
            {"base": "BTC", "target": "USDT", "coin_id": "bitcoin", "_source": "coinpaprika", "_exchange_id": ex}
        ],
    )
    tickers, stats = collect_identity_tickers(
        ["binance_futures"], gecko=gecko, cmc=cmc, paprika=paprika, known_gecko_ids={"bitcoin"}
    )
    assert stats["cmc_key_missing"] is True
    assert "coinmarketcap" not in stats["sources_used"]
    assert tickers["binance_futures"][0]["_source"] == "coinpaprika"


def test_enrich_records_identity_source():
    listings = [
        VenueInstrument(venue="binance", venue_symbol="ETH/USDT:USDT", market_type=MarketType.SWAP, base_native="ETH", quote_native="USDT"),
    ]
    tickers = {
        "binance_futures": [
            {"base": "ETH", "target": "USDT", "coin_id": "ethereum", "_source": "coinmarketcap"},
        ]
    }
    stats = enrich_listings(listings, tickers_by_exchange=tickers)
    assert stats["from_ticker"] == 1
    assert stats["from_coinmarketcap"] == 1
    assert listings[0].coingecko_id == "ethereum"
    assert listings[0].identity_source == "coinmarketcap"


def test_allowlist_resolves_seed_asset_btc_to_asset_bitcoin():
    table = TokenTable()
    markets = {"bitcoin": {"symbol": "btc", "name": "Bitcoin"}}
    assert resolve_allowlist_canonical("asset:btc", table, markets_meta=markets) == "asset:bitcoin"
    listings = [
        VenueInstrument(venue="binance", venue_symbol="BTC/USDT:USDT", market_type=MarketType.SWAP, base_native="BTC", quote_native="USDT"),
    ]
    allow = {("binance", "BTC/USDT:USDT", "swap"): "asset:btc"}
    prop = propose_updates(table, listings, ticker_allowlist=allow, markets_meta=markets)
    assert prop.new_canonical_mappings[0].canonical_id == "asset:bitcoin"
    assert "ticker_allowlist_resolved:asset:btc->asset:bitcoin" in prop.new_canonical_mappings[0].evidence
    assert prop.new_canonicals[0].canonical_id == "asset:bitcoin"
    assert prop.new_canonicals[0].coingecko_id == "bitcoin"


def test_dated_future_tickers_are_dropped_from_swap_index():
    existing = []
    incoming = [
        {"base": "BTC", "target": "USDT", "coin_id": "bitcoin", "contract_type": "futures", "_source": "coingecko"},
        {"base": "ETH", "target": "USDT", "coin_id": "ethereum", "contract_type": "perpetual", "_source": "coingecko"},
    ]
    merged, added = merge_identity_tickers(existing, incoming, exchange_id="binance_futures")
    assert added == 1
    assert merged[0]["coin_id"] == "ethereum"
