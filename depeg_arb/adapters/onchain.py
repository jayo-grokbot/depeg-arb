"""On-chain AMM adapters: Uniswap (via official DexScreener index) and Raydium.

Uniswap
-------
There is no single public "all tickers" REST host on Uniswap itself that we
use here. Prices come from the official DexScreener API
(https://docs.dexscreener.com/api/reference), filtered to Uniswap dexIds
(uniswap, uniswapv2, uniswapv3, uniswapv4). The selected pool is the one
with the highest liquidity.usd on that venue. The quote is still a real
pool, but pool selection is ours — tagged
`pool_selection=highest_liquidity`.

Endpoints:
- GET https://api.dexscreener.com/tokens/v1/{chainId}/{tokenAddresses}
  (up to 30 addresses per call)
- GET https://api.dexscreener.com/latest/dex/pairs/{chainId}/{pairId}

Raydium
-------
Official price API (https://docs.raydium.io/api-reference/api-v3-endpoints/mint/get-mint-prices):
- GET https://api-v3.raydium.io/mint/price?mints=comma-separated
Volume / liquidity are not on that endpoint, so we also read DexScreener
pairs filtered to dexId=raydium (same official index) and attach 24h
volume + liquidity from the deepest Raydium pool. If DexScreener is down,
the Raydium mint price still stands (volume may be missing).

Mainstream-only: adapters do not decide meme policy. They just price the
instruments they are given (the mapping table already excludes memes).
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

from ..config import DEXSCREENER_OFFICIAL_BASES, VenueConfig
from ..http_util import HttpError
from ..models import MarketType, PriceKind, PriceQuote, VenueInstrument, normalize_address, normalize_chain, utcnow
from .common import RestClient, dec, quote_from_parts


UNISWAP_DEX_IDS = {"uniswap", "uniswapv2", "uniswapv3", "uniswapv4"}
RAYDIUM_DEX_IDS = {"raydium", "raydium-clmm", "raydium-cp", "raydium-amm", "raydium-cpmm"}


def _pairs_from_payload(data: Any) -> list[dict[str, Any]]:
    if data is None:
        return []
    if isinstance(data, list):
        if data and isinstance(data[0], dict) and ("pairAddress" in data[0] or "baseToken" in data[0]):
            return data
        # sometimes list of {pairs: [...]}
        out = []
        for item in data:
            if isinstance(item, dict) and "pairs" in item:
                out.extend([p for p in item["pairs"] or [] if isinstance(p, dict)])
            elif isinstance(item, dict) and "pairAddress" in item:
                out.append(item)
        return out
    if isinstance(data, dict):
        if "pairs" in data:
            return [p for p in (data.get("pairs") or []) if isinstance(p, dict)]
        if "pair" in data and isinstance(data["pair"], dict):
            return [data["pair"]]
        if "pairAddress" in data:
            return [data]
    return []


def _liq(p: dict[str, Any]):
    usd = (p.get("liquidity") or {}).get("usd") if isinstance(p.get("liquidity"), dict) else None
    return dec(usd) or dec(0)


def pick_deepest(pairs: list[dict[str, Any]], dex_ids: set[str] | None = None) -> Optional[dict[str, Any]]:
    filtered = []
    for p in pairs:
        dex = str(p.get("dexId") or "").lower()
        if dex_ids and dex not in dex_ids and not any(dex.startswith(d) for d in dex_ids):
            continue
        filtered.append(p)
    if not filtered:
        return None
    return max(filtered, key=_liq)


def _chunks(items: list[str], n: int) -> Iterable[list[str]]:
    for i in range(0, len(items), n):
        yield items[i : i + n]


def usd_price_for_requested(pair: dict[str, Any], requested: Optional[str], chain: str):
    """DexScreener `priceUsd` is the USD price of the *base* token.

    If the mapped token is the quote side (e.g. USDC in WETH/USDC), invert:
    USD(quote) = priceUsd / priceNative, where priceNative is base in quote units.
    """
    base = pair.get("baseToken") or {}
    quote = pair.get("quoteToken") or {}
    price_usd = dec(pair.get("priceUsd"))
    price_native = dec(pair.get("priceNative"))
    if not requested:
        return price_usd, base, quote, False
    req = normalize_address(chain, requested)
    base_addr = normalize_address(chain, str(base.get("address") or "")) if base.get("address") else ""
    quote_addr = normalize_address(chain, str(quote.get("address") or "")) if quote.get("address") else ""
    if req and req == quote_addr and req != base_addr:
        inverted = None
        if price_usd is not None and price_native is not None and price_native != 0:
            inverted = price_usd / price_native
        return inverted, quote, base, True
    return price_usd, base, quote, False


def quote_from_dex_pair(
    pair: dict[str, Any],
    *,
    venue: str,
    inst: VenueInstrument,
    notes: list[str],
    endpoint_used: Optional[str],
) -> PriceQuote:
    chain = normalize_chain(str(pair.get("chainId") or inst.chain or ""))
    price_usd, base, quote, inverted = usd_price_for_requested(pair, inst.contract, chain)
    if inverted:
        notes = list(notes) + ["price_inverted_from_quote_side"]
    volume = pair.get("volume") or {}
    vol_h24 = dec(volume.get("h24")) if isinstance(volume, dict) else None
    liq = pair.get("liquidity") or {}
    liq_usd = dec(liq.get("usd")) if isinstance(liq, dict) else None
    now = utcnow()
    return PriceQuote(
        venue=venue,
        venue_symbol=inst.venue_symbol or f"{base.get('symbol')}/{quote.get('symbol')}",
        market_type=MarketType.SPOT,
        base_native=inst.base_native or str(base.get("symbol") or ""),
        quote_native="USD",
        price=price_usd,
        price_kind=PriceKind.LAST,
        fetched_at=now,
        quoted_at=now,
        last=price_usd,
        volume_24h_quote=vol_h24,
        liquidity_usd=liq_usd,
        tradable=True,
        chain=chain,
        contract=normalize_address(chain, inst.contract) if inst.contract else (normalize_address(chain, str(base.get("address") or "")) if base.get("address") else None),
        pair_address=str(pair.get("pairAddress") or inst.pair_address or "") or None,
        dex_id=str(pair.get("dexId") or inst.dex_id or "") or None,
        endpoint_used=endpoint_used,
        notes=list(notes),
        raw={"pairAddress": pair.get("pairAddress"), "dexId": pair.get("dexId"), "priceUsd": pair.get("priceUsd"), "inverted": inverted},
    )


class DexScreenerIndex:
    def __init__(self, client: RestClient, bases: list[str] | None = None):
        self.client = client
        self.bases = list(bases or DEXSCREENER_OFFICIAL_BASES)

    def tokens(self, chain: str, addresses: list[str]) -> tuple[list[dict[str, Any]], str]:
        chain = normalize_chain(chain)
        all_pairs: list[dict[str, Any]] = []
        endpoint = self.bases[0]
        for group in _chunks(addresses, 30):
            path = f"/tokens/v1/{chain}/{','.join(group)}"
            res = self.client.get(self.bases, path)
            all_pairs.extend(_pairs_from_payload(res.data))
            endpoint = res.endpoint_used
        return all_pairs, endpoint


class UniswapAdapter:
    name = "uniswap"
    docs_url = "https://docs.dexscreener.com/api/reference"

    def __init__(self, cfg: VenueConfig, session=None):
        self.cfg = cfg
        self.client = RestClient(cfg, session=session)
        self.bases = list(cfg.base_urls) or list(DEXSCREENER_OFFICIAL_BASES)
        self.index = DexScreenerIndex(self.client, self.bases)
        self.last_errors: list[dict] = []

    def list_instruments(self) -> list[VenueInstrument]:
        # Universe is the mapping table; Uniswap has no compact "all listed majors" endpoint we use.
        return []

    def fetch_quotes(self, instruments: list[VenueInstrument] | None = None) -> list[PriceQuote]:
        wanted = [i for i in (instruments or []) if i.contract]
        self.last_errors = []
        if not wanted:
            return []
        by_chain: dict[str, list[VenueInstrument]] = {}
        for inst in wanted:
            by_chain.setdefault(normalize_chain(inst.chain or "ethereum"), []).append(inst)
        out: list[PriceQuote] = []
        for chain, group in by_chain.items():
            addrs = []
            seen = set()
            for inst in group:
                addr = normalize_address(chain, inst.contract or "")
                if addr and addr not in seen:
                    addrs.append(addr)
                    seen.add(addr)
            try:
                pairs, endpoint = self.index.tokens(chain, addrs)
            except HttpError as exc:
                self.last_errors.append({"market": "spot", "chain": chain, "error": str(exc), "status": getattr(exc, "status", None)})
                continue
            by_token: dict[str, list[dict[str, Any]]] = {}
            for p in pairs:
                for side in ("baseToken", "quoteToken"):
                    tok = (p.get(side) or {}).get("address")
                    if tok:
                        by_token.setdefault(normalize_address(chain, tok), []).append(p)
            used = set()
            for inst in group:
                addr = normalize_address(chain, inst.contract or "")
                if addr in used:
                    continue
                chosen = None
                notes = ["pool_selection=highest_liquidity", "source=dexscreener", "dex_filter=uniswap"]
                if inst.pair_address:
                    for p in by_token.get(addr, []):
                        if str(p.get("pairAddress") or "").lower() == inst.pair_address.lower():
                            chosen = p
                            notes = ["source=dexscreener", "pair_address=configured"]
                            break
                if chosen is None:
                    chosen = pick_deepest(by_token.get(addr, []), UNISWAP_DEX_IDS)
                if chosen is None:
                    continue
                used.add(addr)
                out.append(quote_from_dex_pair(chosen, venue=self.name, inst=inst, notes=notes, endpoint_used=endpoint))
        return out


class RaydiumAdapter:
    name = "raydium"
    docs_url = "https://docs.raydium.io/api-reference/api-v3-endpoints/mint/get-mint-prices"

    def __init__(self, cfg: VenueConfig, session=None, dexscreener_bases: list[str] | None = None):
        self.cfg = cfg
        self.client = RestClient(cfg, session=session)
        self.bases = list(cfg.base_urls)
        self.ds_bases = list(dexscreener_bases or DEXSCREENER_OFFICIAL_BASES)
        self.index = DexScreenerIndex(self.client, self.ds_bases)
        self.last_errors: list[dict] = []

    def list_instruments(self) -> list[VenueInstrument]:
        return []

    def fetch_quotes(self, instruments: list[VenueInstrument] | None = None) -> list[PriceQuote]:
        wanted = [i for i in (instruments or []) if i.contract]
        self.last_errors = []
        if not wanted:
            return []
        mints = []
        seen = set()
        for inst in wanted:
            mint = inst.contract
            if mint and mint not in seen:
                mints.append(mint)
                seen.add(mint)
        prices: dict[str, Any] = {}
        endpoint = self.bases[0] if self.bases else ""
        # Official mint price is batch via comma-separated mints. Chunk to be polite.
        for group in _chunks(mints, 50):
            try:
                res = self.client.get(self.bases, "/mint/price", params={"mints": ",".join(group)})
                data = res.data
                payload = data.get("data") if isinstance(data, dict) else data
                if isinstance(payload, dict):
                    prices.update(payload)
                endpoint = res.endpoint_used
            except HttpError as exc:
                self.last_errors.append({"market": "spot", "source": "raydium_mint_price", "error": str(exc), "status": getattr(exc, "status", None)})

        # Volume/liquidity from DexScreener raydium pools (optional enrichment).
        ds_pairs: list[dict[str, Any]] = []
        ds_endpoint = None
        try:
            ds_pairs, ds_endpoint = self.index.tokens("solana", mints)
        except HttpError as exc:
            self.last_errors.append({"market": "spot", "source": "dexscreener", "error": str(exc), "status": getattr(exc, "status", None)})

        by_token: dict[str, list[dict[str, Any]]] = {}
        for p in ds_pairs:
            for side in ("baseToken", "quoteToken"):
                tok = (p.get(side) or {}).get("address")
                if tok:
                    by_token.setdefault(tok, []).append(p)

        out: list[PriceQuote] = []
        used = set()
        for inst in wanted:
            mint = inst.contract or ""
            if mint in used:
                continue
            used.add(mint)
            chosen = pick_deepest(by_token.get(mint, []), RAYDIUM_DEX_IDS)
            official_px = dec(prices.get(mint))
            if official_px is not None:
                vol = liq = None
                pair_address = inst.pair_address
                dex_id = "raydium"
                if chosen:
                    vol = dec((chosen.get("volume") or {}).get("h24")) if isinstance(chosen.get("volume"), dict) else None
                    liq = dec((chosen.get("liquidity") or {}).get("usd")) if isinstance(chosen.get("liquidity"), dict) else None
                    pair_address = str(chosen.get("pairAddress") or pair_address or "") or None
                    dex_id = str(chosen.get("dexId") or "raydium")
                now = utcnow()
                out.append(
                    PriceQuote(
                        venue=self.name,
                        venue_symbol=inst.venue_symbol,
                        market_type=MarketType.SPOT,
                        base_native=inst.base_native,
                        quote_native="USD",
                        price=official_px,
                        price_kind=PriceKind.LAST,
                        fetched_at=now,
                        quoted_at=now,
                        last=official_px,
                        volume_24h_quote=vol,
                        liquidity_usd=liq,
                        tradable=True,
                        chain="solana",
                        contract=mint,
                        pair_address=pair_address,
                        dex_id=dex_id,
                        endpoint_used=endpoint,
                        notes=["source=raydium_mint_price"] + (["volume_from=dexscreener_raydium_pool"] if vol is not None else []),
                        raw={"mint": mint, "price": str(official_px)},
                    )
                )
            elif chosen:
                out.append(
                    quote_from_dex_pair(
                        chosen,
                        venue=self.name,
                        inst=inst,
                        notes=["source=dexscreener_fallback", "dex_filter=raydium", "pool_selection=highest_liquidity"],
                        endpoint_used=ds_endpoint,
                    )
                )
        return out
