#!/usr/bin/env python3
"""Live probe: official price for a specified chain+token on each on-chain venue.

Run from the repo root with the project venv. Does not write mapping tables.
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from depeg_arb.adapters.onchain import (  # noqa: E402
    CurveAdapter,
    PancakeSwapAdapter,
    RaydiumAdapter,
    UniswapAdapter,
)
from depeg_arb.config import (  # noqa: E402
    CURVE_OFFICIAL_BASES,
    DEXSCREENER_OFFICIAL_BASES,
    RAYDIUM_OFFICIAL_BASES,
    VenueConfig,
)
from depeg_arb.models import MarketType, VenueInstrument  # noqa: E402


# Official well-known contracts (checksummed forms as commonly published).
CASES = [
    {
        "venue": "uniswap",
        "chain": "ethereum",
        "symbol": "WETH",
        "contract": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
    },
    {
        "venue": "raydium",
        "chain": "solana",
        "symbol": "USDC",
        "contract": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
    },
    {
        "venue": "curve",
        "chain": "ethereum",
        "symbol": "CRV",
        "contract": "0xD533a949740bb3306d119CC777fa900bA034cd52",
    },
    {
        "venue": "pancakeswap",
        "chain": "bsc",
        "symbol": "WBNB",
        "contract": "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c",
    },
]


def _adapter(venue: str):
    if venue == "uniswap":
        cfg = VenueConfig(name="uniswap", enabled=True, market_types=["spot"], base_urls=list(DEXSCREENER_OFFICIAL_BASES))
        return UniswapAdapter(cfg)
    if venue == "raydium":
        cfg = VenueConfig(name="raydium", enabled=True, market_types=["spot"], base_urls=list(RAYDIUM_OFFICIAL_BASES))
        return RaydiumAdapter(cfg)
    if venue == "curve":
        cfg = VenueConfig(name="curve", enabled=True, market_types=["spot"], base_urls=list(CURVE_OFFICIAL_BASES))
        return CurveAdapter(cfg)
    if venue == "pancakeswap":
        cfg = VenueConfig(name="pancakeswap", enabled=True, market_types=["spot"], base_urls=list(DEXSCREENER_OFFICIAL_BASES))
        return PancakeSwapAdapter(cfg)
    raise ValueError(venue)


def _instrument(case: dict) -> VenueInstrument:
    return VenueInstrument(
        venue=case["venue"],
        venue_symbol=f"{case['symbol']}/USD",
        market_type=MarketType.SPOT,
        base_native=case["symbol"],
        quote_native="USD",
        chain=case["chain"],
        contract=case["contract"],
    )


@dataclass
class Attempt:
    ok: bool
    price: Decimal | None
    endpoint: str | None
    notes: list[str]
    errors: list[dict]
    elapsed_s: float


def once(case: dict) -> Attempt:
    adapter = _adapter(case["venue"])
    inst = _instrument(case)
    t0 = time.time()
    quotes = adapter.fetch_quotes([inst])
    elapsed = time.time() - t0
    errors = list(getattr(adapter, "last_errors", []) or [])
    if not quotes:
        return Attempt(False, None, None, [], errors, elapsed)
    q = quotes[0]
    return Attempt(True, q.price, q.endpoint_used, list(q.notes or []), errors, elapsed)


def stable(prices: list[Decimal | None]) -> bool:
    nums = [p for p in prices if p is not None and p > 0]
    if len(nums) < 3:
        return False
    lo, hi = min(nums), max(nums)
    # Same order of magnitude, and not wildly jumping (within 20x).
    return hi / lo < Decimal(20) and lo > 0


def main() -> int:
    rounds = 3
    gap_s = 3.0
    rows: dict[str, list[Attempt]] = {c["venue"]: [] for c in CASES}
    print(f"on-chain price probe  rounds={rounds} gap={gap_s}s")
    for r in range(1, rounds + 1):
        print(f"\n=== round {r}/{rounds} ===")
        for case in CASES:
            att = once(case)
            rows[case["venue"]].append(att)
            price = f"{att.price}" if att.price is not None else "NONE"
            status = "OK" if att.ok else "FAIL"
            print(
                f"  {status} venue={case['venue']} chain={case['chain']} "
                f"token={case['symbol']} contract={case['contract']} "
                f"usd={price} endpoint={att.endpoint or '-'} "
                f"http_success={att.ok} elapsed={att.elapsed_s:.2f}s "
                f"notes={att.notes} errors={att.errors}"
            )
        if r < rounds:
            time.sleep(gap_s)

    print("\n=== stability ===")
    all_ok = True
    report = []
    for case in CASES:
        atts = rows[case["venue"]]
        prices = [a.price for a in atts]
        ok = all(a.ok for a in atts) and stable(prices)
        all_ok = all_ok and ok
        print(
            f"  {case['venue']}/{case['chain']}/{case['symbol']}: "
            f"prices={[str(p) if p is not None else None for p in prices]} "
            f"endpoints={[a.endpoint for a in atts]} "
            f"all_http_ok={all(a.ok for a in atts)} stable={stable(prices)} => {'PASS' if ok else 'FAIL'}"
        )
        report.append(
            {
                "venue": case["venue"],
                "chain": case["chain"],
                "symbol": case["symbol"],
                "contract": case["contract"],
                "prices": [str(p) if p is not None else None for p in prices],
                "endpoints": [a.endpoint for a in atts],
                "http_success": [a.ok for a in atts],
                "errors": [a.errors for a in atts],
                "notes": [a.notes for a in atts],
                "stable": stable(prices),
                "pass": ok,
            }
        )
    out = ROOT / "logs" / "onchain_price_probe.json"
    out.write_text(json.dumps({"rounds": rounds, "results": report}, indent=2) + "\n")
    print(f"\nwrote {out}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
