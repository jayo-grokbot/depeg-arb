from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from depeg_arb.config import AppConfig, VenueConfig
from depeg_arb.models import MarketType, PriceKind, PriceQuote, utcnow



@pytest.fixture(autouse=True)
def _isolate_official_log(tmp_path_factory):
    """Point rotating logs at a temp file so pytest never writes logs/depeg_arb.log."""
    from depeg_arb import logutil

    dest = tmp_path_factory.mktemp("pytest-logs") / "depeg_arb.log"
    logutil.setup_logging(dest, force=True)
    yield


def make_cfg(**kwargs) -> AppConfig:
    data = dict(
        timezone="Asia/Hong_Kong",
        scan_interval_seconds=900,
        stale_after_seconds=180,
        default_threshold_bps=1000,
        compare_spot_vs_perp=True,
        compare_family=False,
        include_aggregate_as_reference=False,
        volume_floor_usd=1_000_000,
        stable_quotes=["USDT", "USDC", "USD", "DAI"],
        alert_skip_list_path=Path(""),
        alert_skip_canonical_ids=frozenset(),
    )
    data.update(kwargs)
    return AppConfig(**data)


def q(
    venue: str,
    symbol: str,
    price: str | float,
    *,
    canonical_id: str = "asset:btc",
    market_type: MarketType = MarketType.SPOT,
    quote: str = "USDT",
    base: str = "BTC",
    tradable: bool = True,
    kind: PriceKind = PriceKind.LAST,
    age_seconds: int = 0,
    volume: str | None = "1000000",
    liquidity: str | None = None,
    now: datetime | None = None,
    chain: str | None = None,
    pair_address: str | None = None,
) -> PriceQuote:
    now = now or utcnow()
    quoted = now - timedelta(seconds=age_seconds)
    px = Decimal(str(price))
    return PriceQuote(
        venue=venue,
        venue_symbol=symbol,
        market_type=market_type,
        base_native=base,
        quote_native=quote,
        price=px,
        price_kind=kind,
        fetched_at=now,
        quoted_at=quoted,
        last=px,
        volume_24h_quote=Decimal(volume) if volume is not None else None,
        liquidity_usd=Decimal(liquidity) if liquidity is not None else None,
        canonical_id=canonical_id,
        tradable=tradable,
        chain=chain,
        pair_address=pair_address,
    )


@pytest.fixture
def tmp_table_paths(tmp_path: Path):
    fixtures = Path(__file__).resolve().parent / "fixtures"
    import shutil
    dest = tmp_path / "data"
    dest.mkdir()
    shutil.copy(fixtures / "tokens.seed.csv", dest / "tokens.csv")
    shutil.copy(fixtures / "mappings.seed.csv", dest / "mappings.csv")
    shutil.copy(fixtures / "contracts.seed.csv", dest / "contracts.csv")
    return dest
