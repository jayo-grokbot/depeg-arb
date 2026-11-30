"""Official identities for the dedicated stablecoin depeg monitor.

Tickers and contracts are taken from issuer documentation (cited below).
The short ticker ``U`` is United Stables only — see match_stable_listing.
This catalog is independent of the local token/mapping table.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from ..models import normalize_address, normalize_chain

# User-confirmed monitor set (t455u / t457u).
DEFAULT_STABLECOIN_TICKERS = (
    "USDE",
    "DAI",
    "USDS",
    "RLUSD",
    "USDG",
    "USD1",
    "PYUSD",
    "U",
    "USDF",
    "USDD",
    "USDGO",
    "USD0",
    "FDUSD",
)


@dataclass(frozen=True)
class StableAsset:
    ticker: str
    display_name: str
    coingecko_id: str | None = None
    # Official contracts on Ethereum / Solana / BSC only (other chains ignored).
    contracts: dict[str, str] = field(default_factory=dict)
    name_must_include: tuple[str, ...] = ()
    name_reject: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()

    @property
    def canonical_id(self) -> str:
        return f"stable:{self.ticker.upper()}"

    def contract_on(self, chain: str) -> str | None:
        chain_n = normalize_chain(chain)
        addr = self.contracts.get(chain_n)
        if not addr:
            return None
        if chain_n == "solana":
            return addr
        return normalize_address(chain_n, addr)


# Official issuer contracts on the three allowed chains only.
# Ethereum USDe address as published on docs.ethena.fi and CoinGecko (2026-11-30).
DEFAULT_STABLE_ASSETS: tuple[StableAsset, ...] = (
    StableAsset(
        ticker="USDE",
        display_name="Ethena USDe",
        coingecko_id="ethena-usde",
        contracts={
            "ethereum": "0x4c9EDD5852cd905f086C759E8383e09bff1E68B3",
            "bsc": "0x5d3a1Ff2b6BAb83b63cd9AD0787074081a52ef34",
            "solana": "DEkqHyPN7GMRJ5cArtQFAWefqbZb33Hyf6s5iCwjEonT",
        },
        name_must_include=("ethena", "usde"),
        name_reject=("usdt", "usual"),
        sources=("https://docs.ethena.fi/technical-design/key-addresses",),
    ),
    StableAsset(
        ticker="DAI",
        display_name="Dai",
        coingecko_id="dai",
        contracts={
            "ethereum": "0x6B175474E89094C44Da98b954EedeAC495271d0F",
        },
        name_must_include=("dai",),
        sources=("https://etherscan.io/token/0x6b175474e89094c44da98b954eedeac495271d0f",),
    ),
    StableAsset(
        ticker="USDS",
        display_name="Sky USDS",
        coingecko_id="usds",
        contracts={
            "ethereum": "0xdC035D45d973E3EC169d2276DDab16f1e407384F",
        },
        name_must_include=("usds", "sky"),
        name_reject=("usdc", "usdt", "usde"),
        sources=("https://docs.sky.money/",),
    ),
    StableAsset(
        ticker="RLUSD",
        display_name="Ripple USD",
        coingecko_id="ripple-usd",
        contracts={
            "ethereum": "0x8292Bb45bf1Ee4d140127049757C2E0fF06317eD",
        },
        name_must_include=("ripple", "rlusd"),
        sources=("https://docs.ripple.com/products/stablecoin/overview/token-addresses",),
    ),
    StableAsset(
        ticker="USDG",
        display_name="Global Dollar",
        coingecko_id="global-dollar",
        contracts={
            "ethereum": "0xe343167631d89B6Ffc58B88d6b7fB0228795491D",
            "solana": "2u1tszSeqZ3qBWF3uNGPFc8TzMk2tdiwknnRMWGWjGWH",
        },
        name_must_include=("global dollar", "paxos", "usdg"),
        name_reject=("usdgo", "usdd"),
        sources=("https://docs.paxos.com/guides/stablecoin/usdg/mainnet",),
    ),
    StableAsset(
        ticker="USD1",
        display_name="USD1",
        coingecko_id="usd1",
        contracts={
            "ethereum": "0x8d0d000ee44948fc98c9b98a4fa4921476f08b0d",
            "bsc": "0x8d0d000ee44948fc98c9b98a4fa4921476f08b0d",
            "solana": "USD1ttGY1N17NEEHLmELoaybftRBUSErhqYiQzvEmuB",
        },
        name_must_include=("usd1", "world liberty"),
        sources=("https://docs.worldlibertyfinancial.com/usd1-token/contract-addresses",),
    ),
    StableAsset(
        ticker="PYUSD",
        display_name="PayPal USD",
        coingecko_id="paypal-usd",
        contracts={
            "ethereum": "0x6c3ea9036406852006290770BEdFcAbA0e23A0e8",
            "solana": "2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo",
        },
        name_must_include=("paypal", "pyusd"),
        sources=("https://docs.paxos.com/guides/stablecoin/pyusd/mainnet",),
    ),
    StableAsset(
        ticker="U",
        display_name="United Stables",
        coingecko_id="united-stables",
        contracts={
            "ethereum": "0xcE24439F2D9C6a2289F741120FE202248B666666",
            "bsc": "0xcE24439F2D9C6a2289F741120FE202248B666666",
        },
        name_must_include=("united stable",),
        name_reject=(
            "u network",
            "union ",
            "unizen",
            "utrust",
            "unicorn",
            "ultra ",
        ),
        sources=("https://u.tech/", "https://www.u.tech/ecosystem/multichain/"),
    ),
    StableAsset(
        ticker="USDF",
        display_name="Falcon Finance USDf",
        coingecko_id="falcon-finance",
        contracts={
            "ethereum": "0xFa2B947eEc368f42195f24F36d2aF29f7c24CeC2",
            "bsc": "0xb3b02e4a9fb2bd28cc2ff97b0ab3f6b3ec1ee9d2",
            "solana": "9ksrtYx1vnRxr4X5YqmGxqRMRBhgsc6FfQwWjB1KZq2x",
        },
        name_must_include=("falcon", "usdf"),
        name_reject=("fdusd", "first digital"),
        sources=("https://docs.falcon.finance/resources/smart-contracts/",),
    ),
    StableAsset(
        ticker="USDD",
        display_name="USDD",
        coingecko_id="usdd",
        contracts={
            "ethereum": "0x4f8e5DE400DE08B164E7421B3EE387f461beCD1A",
            "bsc": "0x45E51bc23D592EB2DBA86da3985299f7895d66Ba",
        },
        name_must_include=("usdd",),
        name_reject=("usde", "usdc", "usdt"),
        sources=("https://docs.usdd.io/",),
    ),
    StableAsset(
        ticker="USDGO",
        display_name="USDGO",
        coingecko_id="usdgo",
        contracts={
            "ethereum": "0x4CF5920Df52F5b1f246e2E38E1786Ae1Cf03ECF5",
            "solana": "72puLt71H93Z9CzHuBRTwFpL4TG3WZUhnoCC7p8gxigu",
        },
        name_must_include=("usdgo", "anchorage"),
        name_reject=("usdg", "global dollar"),
        sources=(
            "https://www.usdgo.com/",
            "https://docs.anchorage.com/knowledge-base/platform/users/stablecoins",
        ),
    ),
    StableAsset(
        ticker="USD0",
        display_name="Usual USD0",
        coingecko_id="usual-usd",
        contracts={
            "ethereum": "0x73A15FeD60Bf67631dC6cd7Bc5B6e8da8190aCF5",
            "bsc": "0x758a3e0b1F842C9306B783f8A4078C6C8C03a270",
        },
        name_must_include=("usual", "usd0"),
        name_reject=("usd1", "usde"),
        sources=("https://docs.usual.money/usual-products/usd0-stablecoin/usd0",),
    ),
    StableAsset(
        ticker="FDUSD",
        display_name="First Digital USD",
        coingecko_id="first-digital-usd",
        contracts={
            "ethereum": "0xc5f0f7b66764F6ec8C8Dff7BA683102295E16409",
            "bsc": "0xc5f0f7b66764F6ec8C8Dff7BA683102295E16409",
        },
        name_must_include=("first digital", "fdusd"),
        sources=("https://firstdigitallabs.com/",),
    ),
)


def _norm_name(value: str | None) -> str:
    return " ".join(str(value or "").strip().lower().replace("_", " ").replace("-", " ").split())


def stable_identity_ok(
    asset: StableAsset,
    *,
    name: str | None = None,
    coingecko_id: str | None = None,
) -> bool:
    """True if a name / CoinGecko id does not conflict with this official stable.

    Shared by CEX listing matching and by the general-scan token-table filter
    so the two cannot drift. For ``U`` (United Stables), a present name must
    look like United Stables; an unrelated name such as "U Network" is rejected.
    Bare "U" / "$U" / ticker-only names are still accepted.
    """
    cg = (coingecko_id or "").strip().lower()
    if cg:
        want = (asset.coingecko_id or "").strip().lower()
        aliases = {want, f"asset:{want}"} if want else set()
        if want and cg not in aliases and cg.replace("_", "-") not in aliases:
            return False
    name_n = _norm_name(name)
    if name_n:
        if any(token in name_n for token in asset.name_reject):
            return False
        # Short ticker U must not match an unrelated "U ..." token.
        if asset.name_must_include and not any(token in name_n for token in asset.name_must_include):
            if name_n not in {asset.ticker.lower(), f"${asset.ticker.lower()}", asset.coingecko_id or ""}:
                return False
    return True


def match_stable_listing(
    asset: StableAsset,
    *,
    base: str | None,
    quote: str | None,
    allowed_quotes: set[str],
    name: str | None = None,
    coingecko_id: str | None = None,
    contract: str | None = None,
    chain: str | None = None,
) -> bool:
    """Return True if this listing is the intended stable, not a ticker collision.

    CEX: exact base ticker + USDT/USDC/USD quote. A conflicting name or
    CoinGecko id is rejected. For ``U`` (United Stables), a present name must
    look like United Stables; an unrelated name such as "U Network" is rejected.
    On-chain listings must also match an official contract on the given chain.
    """
    base_n = (base or "").strip().upper()
    quote_n = (quote or "").strip().upper().replace("₮", "T")
    quote_n = "".join(ch for ch in quote_n if ch.isalnum())
    if base_n != asset.ticker.upper():
        return False
    if quote_n not in {q.upper() for q in allowed_quotes}:
        return False
    if not stable_identity_ok(asset, name=name, coingecko_id=coingecko_id):
        return False
    if contract:
        if not chain:
            return False
        official = asset.contract_on(chain)
        if not official:
            return False
        chain_n = normalize_chain(chain)
        got = contract if chain_n == "solana" else normalize_address(chain_n, contract)
        if got != official:
            return False
    return True


def assets_by_ticker(assets: list[StableAsset] | tuple[StableAsset, ...] | None = None) -> dict[str, StableAsset]:
    return {a.ticker.upper(): a for a in (assets or DEFAULT_STABLE_ASSETS)}


def merge_asset_overrides(
    base: tuple[StableAsset, ...] | list[StableAsset],
    overrides: dict | None,
) -> list[StableAsset]:
    """Apply optional config contract/id overrides without inventing tickers."""
    by = {a.ticker.upper(): a for a in base}
    if not overrides:
        return list(base)
    for ticker, item in overrides.items():
        key = str(ticker).strip().upper()
        if key not in by or not isinstance(item, dict):
            continue
        current = by[key]
        contracts = dict(current.contracts)
        raw_contracts = item.get("contracts") or {}
        if isinstance(raw_contracts, dict):
            for chain, addr in raw_contracts.items():
                if addr:
                    contracts[normalize_chain(str(chain))] = str(addr)
        by[key] = replace(
            current,
            display_name=str(item.get("display_name") or current.display_name),
            coingecko_id=(item.get("coingecko_id") if item.get("coingecko_id") is not None else current.coingecko_id),
            contracts=contracts,
        )
    return [by[a.ticker.upper()] for a in base]
