from datetime import datetime, timezone
from decimal import Decimal

from depeg_arb.models import PriceKind
from depeg_arb.normalize import build_fx_table, normalize_quotes, price_in_usd
from tests.conftest import make_cfg, q


def test_stablecoin_assumed_one_usd():
    quotes = [q("binance", "BTC/USDT", "100.5", quote="USDT")]
    fx = build_fx_table(quotes, ["USDT", "USDC", "USD"])
    usd, note = price_in_usd(quotes[0], fx)
    assert usd == Decimal("100.5")
    assert note == "assumed_USDT_equals_usd"


def test_stale_quotes_skipped():
    cfg = make_cfg(stale_after_seconds=60)
    now = datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)
    fresh = q("binance", "BTC/USDT", 100, age_seconds=10, now=now)
    stale = q("okx", "BTC-USDT", 101, age_seconds=300, now=now)
    used, skipped = normalize_quotes([fresh, stale], cfg, now)
    assert len(used) == 1
    assert used[0].quote.venue == "binance"
    assert any(s["reason"] == "stale" and s["venue"] == "okx" for s in skipped)


def test_unsupported_quote_currency_skipped():
    cfg = make_cfg()
    now = datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)
    # JPY quote with no FX available
    bad = q("kraken", "BTC/JPY", 15000000, quote="JPY", now=now)
    used, skipped = normalize_quotes([bad], cfg, now)
    assert used == []
    assert skipped[0]["reason"].startswith("unsupported_quote") or skipped[0]["reason"].startswith("no_usd")
