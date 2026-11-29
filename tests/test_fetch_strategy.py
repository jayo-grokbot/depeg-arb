from depeg_arb.models import MarketType, PriceQuote, VenueInstrument, utcnow
from depeg_arb.strategy.fetch_plan import FetchStrategy, UniverseCache, intersect_with_universe, mappings_to_instruments
from depeg_arb.mapping.table import TokenTable
from depeg_arb.models import CanonicalInstrument, MappingConfidence, MappingRecord, TokenStatus
from decimal import Decimal


def test_intersect_skips_symbols_not_listed():
    requested = [
        VenueInstrument(venue="okx", venue_symbol="BTC-USDT", market_type=MarketType.SPOT, base_native="BTC", quote_native="USDT", venue_instrument_id="BTC-USDT"),
        VenueInstrument(venue="okx", venue_symbol="MISSING-USDT", market_type=MarketType.SPOT, base_native="MISSING", quote_native="USDT", venue_instrument_id="MISSING-USDT"),
    ]
    universe = [
        VenueInstrument(venue="okx", venue_symbol="BTC-USDT", market_type=MarketType.SPOT, base_native="BTC", quote_native="USDT", venue_instrument_id="BTC-USDT"),
        VenueInstrument(venue="okx", venue_symbol="ETH-USDT", market_type=MarketType.SPOT, base_native="ETH", quote_native="USDT", venue_instrument_id="ETH-USDT"),
    ]
    kept, skipped = intersect_with_universe(requested, universe)
    assert len(kept) == 1
    assert kept[0].venue_symbol == "BTC-USDT"
    assert skipped == 1


def test_compact_symbol_match():
    requested = [
        VenueInstrument(venue="binance", venue_symbol="BTC/USDT", market_type=MarketType.SPOT, base_native="BTC", quote_native="USDT", venue_instrument_id="BTCUSDT"),
    ]
    universe = [
        VenueInstrument(venue="binance", venue_symbol="BTCUSDT", market_type=MarketType.SPOT, base_native="BTC", quote_native="USDT", venue_instrument_id="BTCUSDT"),
    ]
    kept, skipped = intersect_with_universe(requested, universe)
    assert len(kept) == 1 and skipped == 0


class FakeAdapter:
    def __init__(self, name, universe, quotes_for):
        self.name = name
        self._universe = universe
        self._quotes_for = quotes_for
        self.listed = False
        self.fetched_symbols = None
        self.last_errors = []
        self.cfg = None

    def list_instruments(self):
        self.listed = True
        return list(self._universe)

    def fetch_quotes(self, instruments=None):
        inst = instruments or []
        self.fetched_symbols = [i.venue_symbol for i in inst]
        out = []
        for i in inst:
            if i.venue_symbol in self._quotes_for:
                out.append(
                    PriceQuote(
                        venue=self.name,
                        venue_symbol=i.venue_symbol,
                        market_type=i.market_type,
                        base_native=i.base_native,
                        quote_native=i.quote_native,
                        price=Decimal(str(self._quotes_for[i.venue_symbol])),
                        price_kind=__import__("depeg_arb.models", fromlist=["PriceKind"]).PriceKind.LAST,
                        fetched_at=utcnow(),
                        last=Decimal(str(self._quotes_for[i.venue_symbol])),
                    )
                )
        return out


def test_strategy_batches_and_skips_missing():
    table = TokenTable()
    table.canonical["asset:btc"] = CanonicalInstrument(canonical_id="asset:btc", display_name="Bitcoin", kind="crypto_asset", status=TokenStatus.ACTIVE)
    table.canonical["asset:foo"] = CanonicalInstrument(canonical_id="asset:foo", display_name="Foo", kind="crypto_asset", status=TokenStatus.ACTIVE)
    table.mappings["okx|BTC-USDT|spot"] = MappingRecord(venue="okx", venue_symbol="BTC-USDT", market_type=MarketType.SPOT, canonical_id="asset:btc", confidence=MappingConfidence.CANONICAL, quote="USDT", base_native="BTC")
    table.mappings["okx|FOO-USDT|spot"] = MappingRecord(venue="okx", venue_symbol="FOO-USDT", market_type=MarketType.SPOT, canonical_id="asset:foo", confidence=MappingConfidence.CANONICAL, quote="USDT", base_native="FOO")
    adapter = FakeAdapter(
        "okx",
        universe=[
            VenueInstrument(venue="okx", venue_symbol="BTC-USDT", market_type=MarketType.SPOT, base_native="BTC", quote_native="USDT", venue_instrument_id="BTC-USDT"),
        ],
        quotes_for={"BTC-USDT": 100},
    )
    strat = FetchStrategy(concurrency=1, retry_count=0)
    result = strat.fetch([adapter], table)
    assert adapter.listed is True
    assert adapter.fetched_symbols == ["BTC-USDT"]
    assert result.per_venue[0].skipped_not_listed == 1
    assert len(result.quotes) == 1
    assert result.quotes[0].canonical_id == "asset:btc"
