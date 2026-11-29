from pathlib import Path

from depeg_arb.mapping.table import TokenTable, load_table
from depeg_arb.models import MappingConfidence, MappingStatus, MarketType, TokenStatus


def test_load_seed_table(tmp_table_paths: Path):
    table = load_table(tmp_table_paths / "tokens.csv", tmp_table_paths / "mappings.csv", tmp_table_paths / "contracts.csv")
    assert "asset:btc" in table.canonical
    assert table.canonical["asset:btc"].status == TokenStatus.ACTIVE
    assert table.canonical["asset:weth"].contracts
    rec = table.mappings.get("binance|BTC/USDT|spot")
    assert rec is not None
    assert rec.canonical_id == "asset:btc"
    assert rec.confidence == MappingConfidence.CANONICAL
    hit = table.by_contract("ethereum", "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2")
    assert hit is not None and hit.canonical_id == "asset:weth"
    assert table.by_coingecko_id("bitcoin").canonical_id == "asset:btc"


def test_roundtrip_save(tmp_table_paths: Path, tmp_path: Path):
    table = load_table(tmp_table_paths / "tokens.csv", tmp_table_paths / "mappings.csv", tmp_table_paths / "contracts.csv")
    out = tmp_path / "out"
    table.save(out / "tokens.csv", out / "mappings.csv", out / "contracts.csv")
    again = load_table(out / "tokens.csv", out / "mappings.csv", out / "contracts.csv")
    assert set(again.canonical) == set(table.canonical)
    assert set(again.mappings) == set(table.mappings)
    assert (out / "table.json").exists()
    active = table.active_mappings_for_venue("binance")
    assert any(m.venue_symbol == "BTC/USDT" and m.market_type == MarketType.SPOT for m in active)


def test_delisted_mapping_not_assigned(tmp_table_paths: Path):
    table = load_table(tmp_table_paths / "tokens.csv", tmp_table_paths / "mappings.csv", tmp_table_paths / "contracts.csv")
    rec = table.mappings["binance|BTC/USDT|spot"]
    rec.status = MappingStatus.DELISTED
    rec.confidence = MappingConfidence.DELISTED
    from depeg_arb.models import VenueInstrument
    inst = VenueInstrument(venue="binance", venue_symbol="BTC/USDT", market_type=MarketType.SPOT, base_native="BTC", quote_native="USDT")
    assert table.mapping_for(inst) is None
