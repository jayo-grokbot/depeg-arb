# depeg-arb

跨 CEX / 永续 DEX / 链上 AMM 的本地价格对齐与 15 分钟 10% 偏离预警。  
独立项目，不依赖 `crypto-data-analysis-monitor` 或 `k_similar`，也不读取任何交易所 API Key。

时区：打印一律使用 **Asia/Hong_Kong**；写入 JSON 的时间戳为 UTC（`Z`）。  
技术栈：Python 3.11+、`requests`、可选 `ccxt` / `PySocks`。

---

## 目录结构

```
depeg-arb/
  config.example.yaml      # 复制为 config.yaml
  .env.example             # 复制为 .env（代理 / 中继，不要提交）
  requirements.txt
  fixtures/                # 种子映射表、meme 黑名单、ticker 白名单
    tokens.seed.csv
    mappings.seed.csv
    contracts.seed.csv
    meme_denylist.json
    ticker_allowlist.json
  data/                    # 运行时表与扫描结果（gitignore）
  tools/official_relay.py  # 在可访问地区的 VPS 上跑的官方主机中继
  depeg_arb/               # 源码
    adapters/              # 只负责：给定标的 → 返回 PriceQuote
    strategy/              # 拉取策略：批量、并发、宇宙交集、重试、中继/ccxt 回退
    mapping/               # 本地一一对应表的读写、自动更新、成交额准入
    scan/                  # 偏离预警（与适配器分离）
    relay.py               # 官方主机白名单中继
  tests/                   # 离线单元测试（不访问网络）
```

本地映射表是唯一事实源，由三张 CSV 组成（同时会写出 `data/table.json` 方便查看）：

- `tokens.csv`：每个 canonical 资产一行（状态、是否 meme、全平台 24h 成交额）
- `contracts.csv`：链 + 合约地址（链上对齐用）
- `mappings.csv`：每个「场所 + 市场类型 + 交易对」到 canonical 的一一对应

---

## 安装（Windows / Linux）

```bash
# Windows PowerShell / cmd 或 Linux / macOS
cd depeg-arb
python -m venv .venv

# Windows
.venv\Scripts\activate
# Linux / macOS
source .venv/bin/activate

pip install -r requirements.txt
copy config.example.yaml config.yaml    # Windows
# cp config.example.yaml config.yaml    # Linux
```

第一次运行 `scan` / `update-mappings` / `fetch` 时，若 `data/*.csv` 不存在，会自动从 `fixtures/*.seed.csv` 复制，不会覆盖已有表。

可选：`copy .env.example .env` 后填写代理或中继，不要把真实值提交到 git。

---

## 常用命令

```bash
# 探测每个场所的官方公共接口（记录真实 HTTP 状态，不会伪造成功）
python -m depeg_arb probe

# 对照各所上架清单，预览对本地表的更新（不写盘）
python -m depeg_arb update-mappings --config config.yaml --dry-run

# 真正写入映射表，并按单个交易对 30 日日均成交额刷新准入状态
python -m depeg_arb update-mappings --config config.yaml

# 按当前表批量拉一次价并扫描偏离
python -m depeg_arb scan --config config.yaml

# 每 15 分钟循环（可用 --interval 覆盖秒数）。本地循环，不是云端 routine。
python -m depeg_arb scan --config config.yaml --loop

# 只拉价，不比较
python -m depeg_arb fetch --config config.yaml

# 在线建表（默认）：照常拉网，同时把建表所需的全部远程数据写入 cache/update-mappings/<时间戳>/
python -m depeg_arb update-mappings --config config.yaml

# 之后用已保存的快照离线重建（不访问网络）。表写到该快照的 tables/，不覆盖 data/ 活表
python -m depeg_arb update-mappings --config config.yaml --from-cache
python -m depeg_arb update-mappings --config config.yaml --from-cache --cache-snapshot 20261130-1515-Asia-Hong_Kong
python -m depeg_arb update-mappings --config config.yaml --from-cache --staging-dir /tmp/depeg-staging --dry-run
```

循环停法：终端里 Ctrl-C。

### 建表拉取缓存（`--from-cache`）

链上四个平台（Uniswap / Raydium / Curve / PancakeSwap）以及 CEX/永续的清单、报价、30 日成交额历史，在线拉一次会很慢。`update-mappings` 默认仍走官方接口，但会把这次建表用到的远程数据完整写入本地快照，供之后快速、可重复的离线测试。

- 根目录：`mapping.cache_dir`（默认 `cache/update-mappings/`，已加入 `.gitignore`）。每次在线拉取会新建一个带 Asia/Hong_Kong 时间戳的子目录，并把 `latest` 指到它。
- 快照内容：`listings/`（各所官方现货+永续上架，若拉过交割期货也会保存）、`identity/`（CoinGecko markets / 合约索引、以及 CoinGecko / CoinPaprika / CMC 的身份 ticker）、`quotes/`（官方 last/mark，供名字+价格兜底）、`history/series.json`（30 日 CEX/永续成交额）、`onchain/pools/` 与 `onchain/ohlcv/`（池子列表和 10 日成交额，同时供一般链上子集和链上股票模块使用；股票模块写入的池子 JSON 含 DexScreener `priceUsd`，供 5% 价格匹配，覆盖 Uniswap 含 Robinhood Chain、Raydium、PancakeSwap；10 日 OHLCV 只保存已唯一匹配到的候选池）、`onchain/stocks_index.json`（链上股票模块完成本次快照拉取的标记，列出已写入的池子键和 OHLCV 键）、`manifest.json`（格式版本、UTC 日期、是否完整）。
- `--from-cache` 只读上述快照，不再访问网络。离线重建会用快照里记录的 UTC 日期来切 30 日 / 10 日窗口，这样「保存的那一版数据」可以重复用于测试。某个必需对象缺失时会明确失败并退出，**不会**半路再去拉网（没有混合模式）。旧快照若从未记录链上股票模块的拉取（没有 `onchain/stocks_index.json`），会以 `MappingCacheMiss`（类别 `onchain_stocks`）立即失败，而不会静默跳过该模块或改去访问 DexScreener / GeckoTerminal。
- `--from-cache` 且非 `--dry-run` 时，`tokens.csv` / `mappings.csv` / `contracts.csv` / `review_queue.json` / `last_update_mappings.json` 写到 `--staging-dir`（默认 `<snapshot>/tables/`），**不会**覆盖 `data/` 里的活表，也不会刷新 `fixtures/*.seed.csv`。要用这批结果替换活表，需要你以后明确要求。
- 在线拉取不想写缓存时加 `--no-cache-write`。`--help` 里也有同样说明。
- 缓存里不会写入 API key、代理 userinfo、中继 token 或 `config.yaml` 里的其它密钥。场所 `host:port` 可以保留。

---

## 场所覆盖

| 类别 | 场所 | 默认市场 |
| --- | --- | --- |
| CEX | binance, gate, bitget, bybit, kraken, okx | 现货 + U 本位永续（币安 USD-M 含 `TRADIFI_PERPETUAL` 股票/商品永续，与普通永续一样按 swap 建表；交割期货不建表。Kraken 期货为官方 derivatives API） |
| 永续 DEX | hyperliquid, aster, lighter | 永续（Hyperliquid 也可开现货，默认关） |
| 链上 AMM | uniswap, raydium, curve, pancakeswap | 现货池 |

**Solana 选型：Raydium（不是 Jupiter）。**  
Jupiter 是聚合路由，不是 AMM，不当作「链上平台」。按流动性（TVL）选择当前最大的 AMM：

- 数据来源：[DefiLlama Solana](https://defillama.com/chain/solana)、[Raydium](https://defillama.com/protocol/raydium)、[Meteora](https://defillama.com/protocol/meteora)，以及 `https://api.llama.fi/protocols`，查询日期 **2026-11-29**（Asia/Hong_Kong）。
- Raydium AMM TVL 约 **$772–773M**，明显领先。
- 亚军：若只看 AMM TVL，PumpSwap 约 $241M（以 meme / Pump.fun 毕业币为主），Orca DEX 约 $229M（更偏蓝筹对）。本项目取 **Raydium**，并在文档中记下 PumpSwap / Orca。
- Meteora 合计约 $201M。

Uniswap 与 PancakeSwap 价格来自官方 [DexScreener API](https://docs.dexscreener.com/api/reference)，按 `dexId` 过滤后优先使用映射表里配置的池（`pair_address`）。Raydium 价格优先走官方 [`/mint/price`](https://docs.raydium.io/api-reference/api-v3-endpoints/mint/get-mint-prices)，成交额/流动性用 DexScreener 中对应池补充。Curve 价格优先走官方 [`prices.curve.finance`](https://docs.curve.finance/protocol/api/curve-prices) `usd_price`。同一代币在同一平台、不同允许链或不同 USDT/USDC 池上的多条活跃映射会各自拉价，全部进入扫描比价。

---

## 链上主流币规则（不收录 meme）

进入本地表需要同时满足：

1. **不是 meme**：`fixtures/meme_denylist.json` 中的 CoinGecko id 或 ticker（如 DOGE / SHIB / PEPE / BONK / WIF 等）不会自动激活；已在表中的会被标 `is_meme` 并停用。
2. **链上资产还要在至少一家 CEX 或永续 DEX 的映射表里出现**（种子表按此原则收录；WETH / WBTC 作为包装资产单独一行，默认不与 ETH / BTC 合并比较）。链上四个平台（Uniswap、Raydium、Curve、PancakeSwap）**不会**单独准入新的 canonical。
3. **CEX / 永续 DEX 单个交易对**过去 30 个完整 UTC 日的日均美元成交额 **大于 50 万美元**（可配置 `volume_filter.average_daily_volume_usd`，默认 `500_000`）。这条规则只适用于 CEX/永续，不变。
4. **链上映射**另有独立规则（可配置 `onchain.*`）：只在 Ethereum / Solana / BSC 上、对手盘为 USDT 或 USDC 的池，过去 10 个完整 UTC 日日均美元成交额必须**严格大于 5 万美元**。同一平台在多条允许链（以及同一链上的 USDT 与 USDC）都达标时，全部写入并在扫描中比价。

### 成交额如何计算（准入：按单个交易对，过去 30 日日均 > 50 万美元）

准入门槛写在自动更新（`update-mappings`）里，默认：

- **按单个交易对**判断（场所 + 市场类型 + `venue_symbol` / instrument），**不是**按场所合计，也**不是**把同一代币在同一所的多个交易对加总。例如 Kraken 上的 APE/USDT、APE/USD、APE/USDC、APE/EUR，只有自身 30 日日均大于 50 万美元的那几对才会写入 `mappings.csv`；未过线的交易对即使同所其它 APE 对很大，也不会准入。
- 对每个交易对，把每个完整 UTC 日历日的日成交额按稳定币 ≈ 1 USD 换成美元，再对过去 **30** 个完整日做算术平均。平均值 **大于 500,000 USD** 才写入该映射行。代币只有在至少有一对过线时才保留在 `tokens.csv` 并保持 `active`。
- 缺日：**不会**把被封锁、超时或没有 K 线的日子当成 0。只对「实际拿到数据的日子」取平均，并在 `volume_note` 写明日数、最佳过线交易对，以及未过线/无历史的交易对。
- 同一所的现货和永续是**两对独立的交易对**，各自过线才各自写入，不会把两者加总后再判断。
- 稳定币计价默认按 **1 USD**（已文档化）。
- 优先用各所官方 1 日 K 线（币安现货走 `data-api.binance.vision`；币安 U 本位普通永续与 `TRADIFI_PERPETUAL` 走 `fapi.binance.com` 的 1 日 K 线；Gate / Bitget / Kraken / OKX / Hyperliquid / Aster 等能通的官方历史接口）。本机被拦的币安 U 本位与 Bybit 不编造盘口；拿不到该对的 30 日日线则该对不准入。
- **不会**用 CoinGecko 币种级 `/coins/{id}/market_chart` 或 `total_volume` 代替某个交易对自己的 30 日成交额来准入。同样**不会**用 CoinMarketCap 或 CoinPaprika 的币种级或 24h 成交额来准入某个交易对。CoinGecko 交易所 ticker 只有在能明确对应「该所、该交易对」的成交额并标明来源时才可作补充；24h ticker 不会当成 30 日均值。
- 最新 24h 成交额仍写入 `volume_24h_usd`，只作诊断，**不再**作为准入门槛。`volume_30d_avg_usd` 记录该代币**已过线交易对**中最高的那一对的 30 日日均（不是多对之和）。
- 表中还会写 `volume_30d_days`、`volume_asof`（Asia/Hong_Kong，UTC+8）。
- 以后没有任何交易对过线的**已在表中**资产会被写成 `below_volume_floor`（代币行保留，未过线的映射行不会保留）。新发现但没有任何一对过门槛的资产不会写入正式表。

---

## 链上映射是 CEX / 永续 DEX 准入集合的子集

Uniswap、Raydium、Curve、PancakeSwap **不会**单独发现或准入新的 canonical 代币（包括有链上成交额的 meme，或未在 CEX/永续 DEX 上架的币）。自动更新顺序：

1. 先只用中心化交易所与永续 DEX（binance、gate、bitget、bybit、kraken、okx、hyperliquid、aster、lighter）的**单个交易对**，计算各自过去 30 个完整 UTC 日的日均美元成交额；只有日均大于 50 万美元的交易对才准入。代币至少要有一对过线。CEX/永续的 30 日 / $500,000 规则保持不变。
2. 仅对这些已准入代币，在 **Ethereum、Solana、BSC** 三条链上（其它链一律忽略）为全部四个链上平台查找池。某平台官方未部署在这三条中的某一条时直接跳过，不虚构存在：Uniswap = Ethereum + BSC；Raydium = 仅 Solana；Curve = Ethereum + BSC（官方文档/API 未列 Solana）；PancakeSwap = BSC + Ethereum + Solana（官方 docs.pancake.xyz / developer.pancake.xyz/sdks/chains）。只选用对手盘为 **USDT 或 USDC** 的池（大小写不敏感，含官方变体如 USD₮）；WETH、SOL、BNB、DAI、USD1 等忽略。同一 `(平台, 链, 报价)` 取流动性更深、其次 24h 成交额更高的池。若同一平台在多条允许链、或同一链上 USDT 与 USDC 都达标，**每一条**都写成独立活跃映射（`venue_symbol` 形如 `LINK/USDC@ethereum`），扫描时全部作为可比较报价，不按场所折叠成一行。
3. 链上成交额使用**独立**可配置门槛（`onchain.average_daily_volume_usd`，默认 50,000；`onchain.window_days`，默认 10）：对该池过去 10 个完整 UTC 日的日 USD 成交额取算术平均，且必须**严格大于** 5 万美元（缺日不记 0，只对实际拿到的日子平均）。数据来自官方 GeckoTerminal 池日线 OHLCV（[文档](https://www.geckoterminal.com/docs/api)）；池子先由 DexScreener 按 dexId 过滤识别。单日 24h 快照**不会**当成 10 日均值。拿不到 10 日历史则该池不写入活跃链上映射。
4. 只有以上都通过，才写入对应链上平台的活跃映射。CEX/DEX 已过线但链上日均不够或不在允许链/报价的代币仍留在 CEX/DEX 表中，链上映射不写或标为 `inactive`，扫描时不会把它们当可交易盘口。

另有独立的链上股票产品线模块（`depeg_arb/mapping/onchain_stocks.py`），在 CEX/DEX 上架与官方 USD 报价以及成交额准入完成之后、通用链上子集 `apply_onchain_subset` **之前**插入映射。它只覆盖四条官方产品线的冻结目录（运行时不重新拉取发行人目录）：Ondo Global Markets（`*ON`，Uniswap）、xStocks / Backed（`*X` / `*x`，Raydium）、bStocks（`*B`，PancakeSwap）、Robinhood Stock Tokens（无后缀代码，Robinhood Chain 上的 Uniswap，报价仅 USDG）。Ondo / xStocks / bStocks 选用 USDT 与 USDC 池（有一个算一个，两个都有则各写一行最优池）。没有合格稳定币池则跳过。目录里的底层股票代码与官方名称先和表里已有的 asset / list 做名字模糊匹配，再用刚刚取得的 DexScreener 池价相对该候选已准入的官方场所 USD 价做 5% 带宽判定（复用 `mapping.name_price_threshold_bps`，默认 500，严格小于 5%；不用 USD1 作参考）。对不上或不止一个能对上则丢弃，不为链上名字新开 list，也不进复核队列。只有唯一匹配成功的候选才会再查该池 10 个完整 UTC 日的日均成交额（缺日不记 0），且必须**严格大于 1 万美元**（只改本模块；通用链上门槛仍是 5 万美元）。去重按链 + 合约 + 报价，已有相同记录则跳过、不覆盖 `pair_address`。通用链上子集随后运行时也不会覆盖或删掉本模块写入的行。扫描仍走现有 Uniswap / Raydium / PancakeSwap 适配器，按 mapping 里的链、合约和 `pair_address` 取价，无需新的 Robinhood 取价适配器。冻结目录见 `depeg_arb/mapping/catalogs/onchain_stock_catalog.json`。可选配置 `onchain_stocks.average_daily_volume_usd`（默认 10000）与 `window_days`（默认 10）；不改 `config.yaml` 也能跑。


## 映射表自动更新规则

只在高置信时自动写成 `canonical` 并写回同一套 CSV：

- 链 + 合约已在 `contracts.csv` 中，或可通过官方 CoinGecko `/coins/list?include_platform=true` 唯一对应到一个已有 / 新建的 `coingecko_id`
- 官方 CoinGecko id：已在表中则并入该行；**还不在表中时会新建**一行（`canonical_id=asset:{coingecko_id}`），避免只靠 31 个种子永远进不了新币
- `fixtures/ticker_allowlist.json` 中的显式白名单（且该 canonical 已存在）

场所清单本身通常没有 CoinGecko id。自动更新会用官方行情接口，把「该所上某个唯一的 base/quote」对到 `coin_id`（一对多或零匹配不自动合并，不会因为同名 ticker 把不同资产静默合成一行）：

- **CoinGecko**：现货用官方 [`/exchanges/{id}/tickers`](https://docs.coingecko.com/reference/exchanges-id-tickers)；永续/衍生品交易所 id（如 `binance_futures`、`okex_swap`、`bybit`）用官方 [`/derivatives/exchanges/{id}?include_tickers=unexpired`](https://docs.coingecko.com/reference/derivatives-exchanges-id)。文档写明衍生品不要走普通 Exchange Data；错误地调用 `/exchanges/{id}/tickers` 时，官方可能返回 HTTP 200 且 `tickers: []`，这**不**当作拉到了期货数据。
- **CoinMarketCap**（默认启用，仅用于身份映射）：官方 [`/v1/exchange/market-pairs/latest`](https://coinmarketcap.com/api/documentation/pro-api-reference/exchange)，主机 `https://pro-api.coinmarketcap.com`。需要环境变量 `CMC_PRO_API_KEY`（或 `COINMARKETCAP_API_KEY` / `CMC_API_KEY`）。无 key 时日志会写明跳过（官方无 key 会返回 error 1005），**不会**假装拉到了数据。CMC 币种级成交额**不会**用来准入交易对。
- **CoinPaprika**（默认启用，官方公共接口，无需 key）：[`https://api.coinpaprika.com/v1/exchanges/{id}/markets`](https://api.coinpaprika.com/)。只在能把 Paprika 币种 id（如 `btc-bitcoin`）唯一对到已知 CoinGecko id 时才自动映射。部分永续所在 Paprika 上市场很少或为 0，日志会记下官方返回条数。

后两个源是一等集成，在 `update-mappings` 里总会尝试（有 key / 已启用时），用来补 CoinGecko 没对上的交易对，而不是只在中途失败时才临时想起来。用到非 CoinGecko 来源时，映射 evidence 会带 `identity_source:coinmarketcap` 或 `identity_source:coinpaprika`。它们**不**参与 30 日成交额准入。

种子白名单 `fixtures/ticker_allowlist.json` 里若仍是旧的 `asset:btc` 这类 id，而重建后的表用 `asset:bitcoin`（`asset:{coingecko_id}`），更新器会在符号能唯一对到 CoinGecko 市场时把白名单解析到已有/新建的规范 id，避免再因 `ticker_allowlist_unknown_canonical` 把已能确定的永续打进审核队列。

稳定 ID（合约、官方 CoinGecko / CMC / Paprika coin id、ticker 白名单、代币化股票的 ISIN+发行方）都对不上时，还有一条**产品线还原 + 官方美元价**兜底：

- 先按产品线去掉前缀或后缀，再比较还原后的底层 ticker（大小写不敏感、空白折叠；不做会把 `AAPL` 和 `AAPU`、`SPY` 和 `SPYG` 并在一起的子串匹配）。`BRK-B` / `BRK.B` / `BRKB` 这类股份类别会把连字符和点去掉后再比。产品线包括：Bitget rStocks（`rAAPL`→`AAPL`）、OKX xStocks（`XAAPL`→`AAPL`；像 `XV`→`V` 这种极短结果只有 5% 价格能唯一确认时才自动合并）、bStocks 末尾 B（`AAPLB`→`AAPL`）、Reality 开头 R（`RAAPL`→`AAPL`，`RTQQQ`→`TQQQ`）、xStock 末尾 X（`TQQQX`→`TQQQ`）、Gate 代币化末尾 G（`AAPLG`→`AAPL`，但 `SPYG` / `VOOG` / `GSG` / `HDG` 不剥）、以及场所 `*STOCK` 后缀（`NOKSTOCK`→`NOK`）。这些产品线前缀/后缀只剥**非永续（非 swap）**的上架。永续/swap 在去掉计价货币（USDT、USDC、USD 等）之后，官方 base 就是原 token 名，不再剥 r、开头 X、末尾 X/B/G 或 Reality 包装（例如 `SPCX`、`XOM`、`RIVN`、`OPENAI`、`RAM` 永续保持原样，也不会把 `SPCX` 收成 `spc` 候选）。两处例外仍然适用：Bitget/Bybit 上为了和加密货币区分的 `*STOCK` 后缀（`AMDSTOCK`→`AMD`，`CSTOCK`→`C`，`DASHSTOCK`→`DASH`；Aster/Gate 上的 `4STOCK` 本身是代币名，不剥）；以及 Kraken 股票永续 base 末尾的小写 `x`（`AAPLx`→`AAPL`，`SPCXx`→`SPCX`），但全大写末尾 X 的币（`AVAX`、`SNX`、`TRX`、`STX`、`CVX`、`DYDX`、`IOTX`、`IMX`、`CFX`、`SPX`）不剥。裸的股票 / 指数 / 金属永续和普通现货（`AAPL`、`SPY`、`XAU`、`TLT`）保持原样。不要剥杠杆或反向合约：`3L`/`3S`/`5L`/`5S`、CSOP `2L`、`1000PEPE`、`DOGE3S`，也不要把 `TQQQ` / `SOXL` / `AAPU` / `SQQQ` 还原成未杠杆的底层。有发行方或 `equity_ticker` 等元数据时优先用来判断产品线；线不明确但某一种已知剥法还原出的 U 能和其它上架或已有 canonical 在 5% 内对上时，也允许用。
- 价格必须来自该所官方 last/mark（USDT / USDC / USD 视为美元），不用 CoinGecko 或 CoinPaprika 的价；没有官方美元价的上架不能进入自动分组或自动挂到已有行。有跨所名字簇但缺价格则进审核，否则在没有任何线索时仍记为「已上市但无法识别」。
- 相对**该组中位数**的偏离必须严格小于 5%（`mapping.name_price_threshold_bps`，默认 500 bps，即 `|p - median| / median < 0.05`）。
- 还原后的底层 U 还要和表里已有 canonical 比（别名、`equity_ticker`、已映射交易对还原后的 base，以及这些已映射行的官方美元价中位数）。若恰好一个已有行对上 U、且其中位数与剩余簇也在 5% 内，则把剩余上架**并入该行**（包括已有的 `asset:` 行），不再新建 `listed:{u}`。若多个包装行都对上同一个 U、彼此价格也在 5% 内，则合并到一个 winner：优先已经成交额准入的代币，其次映射场所最多的；其它包装行的已有映射会改挂到 winner，并在摘要里记录这次合并。
- 没有任何已有行对上、且至少两家 CEX/永续的剩余上架形成一个紧密簇时，才新建 `listed:{normalized_u}`（不填写 `coingecko_id`；别名可带共用底层 ticker 和原始代码）。
- 只有单所的剩余上架不会单独新建 `listed:` 代币，但可以并入已有标的，或加入同一还原 U 的多所簇。
- 同一还原 U 若裂成两个或更多个「至少两所」的价格簇，不会自动新建或合并，全部进入审核。
- 链上四个平台在这条路径上**不会**新建或单独准入 canonical；只有当名称元数据能还原到同一个 U、且官方/池子美元价也在 5% 内时，才能挂到已经由 CEX/永续确立的标的。链上只有地址、没有可用名称时不编造前缀规则，保持未挂上。
- 新建或并入的行仍要再过后面的 30 日日均成交额门槛，本条只解决身份。

其它低置信情况只有在**该条上市记录自身**也过了同一条 30 日日均成交额门槛（官方 1 日 K 线，缺日不算 0，算术平均**严格大于 50 万美元**，与映射准入同一套 `pair_average_usd` / `complete_window`）时，才会进入 `data/review_queue.json`，**不会悄悄合并**。未过门槛、没有 30 日官方成交额历史、或该所历史接口被拦的不确定身份记录，不会进入复核表（计为 `review_dropped_volume`）。没有身份线索的长尾上架仍是 `ignored_unmapped`，不会灌进审核队列，也不会把上万个原始符号各自建成代币。包装 / 跨链资产不自动并入底层；代币化股票需要发行方 + ISIN，本版本未编造此类市场。

新建行只有在过去 30 日日均成交额过门槛、且不是 meme 时才会保留。成功的一次在线 `update-mappings`（非 dry-run、未指定 `--staging-dir`）会写 `data/tokens.csv`、`data/mappings.csv`、`data/contracts.csv`，并刷新 `fixtures/*.seed.csv`，以免下次空目录又回到 31 行种子。`--from-cache` 的重建改写到暂存目录，见上文。

---

## 预警逻辑（默认 10%，每 15 分钟）

对同一个 `canonical_id`，**现货、永续合约（swap）和代币化股票（tokenized_equity）放在同一组对比**。股票按现货规则处理，不单独分组。现货与永续不再拆开，价差走同一条 10% `DEPEG` 规则（不再单独报 `BASIS`）。**交割期货（`future`，例如币安 `CURRENT_QUARTER` / `NEXT_QUARTER`）既不建表也不参与对比**：`update-mappings` / 成交额准入会丢弃交割期货清单和映射（即使场所配置里写了 `future`）；它们不计入 30 日准入、不计入 10% 中位数，也不触发预警。币安 USD-M 的 `TRADIFI_PERPETUAL`（美股/港股/商品等传统金融永续，如 `CXMTUSDT`、`XAUUSDT`）按永续（`swap`）纳入，不是交割期货。

- 至少 2 个纳入对比的**可成交官方报价**才比较；只有 1 个（或 0 个）不报警。
- 每个纳入对比的报价的美元价，对照**同组其它对照报价的中位数**（leave-one-out）。
- `|价格 - 中位数| / 中位数 ≥ 10%`（1000 bps，可按资产覆盖）则 `print` 预警，类别为 `DEPEG`。
- `compare_spot_vs_perp` 已弃用并忽略（配置里保留该键以免旧文件报错）。`compare_family`（WETH vs ETH 等）默认仍关闭。
- 本轮拉到的报价不再按时间剔除；过薄的报价仍会先剔除。
- 扫描和拉价**不再**用 CoinGecko 价格填补缺失场所，也不会把币种级 CoinGecko 聚合价加入同一组 10% `DEPEG` 对照。某所官方价格拿不到时，打印明确错误，并只用已拿到的可成交报价继续比较。
- 聚合/指数价标记 `tradable=false`。手动打开 `include_aggregate_as_reference` 后，非 CoinGecko 的聚合价只出 `REFERENCE`；CoinGecko 报价即使出现在输入里也会被忽略。
- 稳定币计价默认按 **1 USD**（文档化假设），除非同一次快照里有对 USD 的报价。

每次扫描结束后，所有预警合并成**一条**报告（stdout 与日志各记一整块），按 `canonical_id` 分组。同一报价上的 DEPEG 与 REFERENCE 列在该代币下，而不是两条独立警报。有 DEPEG 时，该代币下会先列出**本组每一个对照成员**的场所、交易对、市场类型和美元价，而不是只写离群点和中位数、或只写对照平台名称。没有预警且没有拉价失败时，扫描循环保持安静，不再打印心跳或报价计数。若有场所拉价失败，会打印明确错误并说明不会用 CoinGecko 填补。临时跳过名单在 `fixtures/alert_skip_list.yaml`（`depeg.alert_skip_list`），按 `canonical_id` / `coingecko_id` 标识代币，只从最终预警文案里省略，扫描 JSON 仍保留。同一 `canonical_id`（`asset:…` 或 `list:…`）在 12 小时内只发出一次：已发出的身份写入 `data/alerted.yaml`（`alerted_ledger`），下次扫描先删除超过 12 小时的记录，再跳过台账里仍有效的身份；跳过时不会刷新写入时间。留下的新预警合并成一条后先写入台账，再打印；若配置了 `email.host`，再以标题「脱锚预警」把同一段预警正文发到 `email.recipient`（密码只放在 `email.password_file`，不要提交）；若配置了 `webhook.url`，再 POST 到该地址（密钥放在 `webhook.secret_file`，不要提交）。邮件或 webhook 失败不会回滚台账，也不会跳过另一方。明细 JSON（`scan_*.json`、`last_scan.json`）仍按条保存全部发现，包括跳过名单和 12 小时抑制的条目，结构不变。

示例（测试夹具，不是实盘伪造脱锚）：

```
======== 扫描预警 2026-11-29 17:30:00 Asia/Hong_Kong ========
报价 3/3 条可用  预警代币 1 个（明细 1 条）

【asset:btc】
  本组对比价格:
    binance BTC/USDT spot  $100  (last)
    gate BTC/USDT spot  $110  (last)
    okx BTC-USDT spot  $100  (last)
  gate BTC/USDT spot  $110  (last)
    DEPEG  偏离 10.00%（阈值 10.00%）  对照 其他 2 个对照报价的中位数 $100

======== 本轮预警结束 ========
```


## 稳定币脱锚监控（独立于本地 token 表）

另有专门模块 `depeg_arb/scan/stablecoin.py`，监控 USDE、DAI、USDS、RLUSD、USDG、USD1、PYUSD、U（United Stables）、USDF、USDD、USDGO、USD0、FDUSD。它**不读**本地 token / 映射表来决定监控对象；名单以 `stablecoin_monitor.tickers`（默认即上面这份列表）为准。总扫描从本地 token 表读入时，会按**同一份**名单把这些资产从内存视图里过滤掉，因此它们不会产生一般扫描的 10% `DEPEG`；token 表和映射行本身不删除、也不改成停用，仍由本模块监控。

- 只看六家 CEX 的**现货**（Binance、Gate、Bitget、Bybit、Kraken、OKX）和四个链上平台（Uniswap、Raydium、Curve、PancakeSwap）在 Ethereum / Solana / BSC 上的池子。不用 CEX 永续，也不用永续 DEX。
- CEX 只收 USDT / USDC / USD 计价（USDT/USDC 按 1 美元）。链上只收 USDT 或 USDC 池；某平台没有这三条链中的某条就跳过。同一平台、同一条链上符合条件的每一条 USDT 或 USDC 池都保留并查成交额，达标的全部记录并参与对比，不按计价币只留一个最深池。
- 成交额：近 10 个完整 UTC 日日均美元成交额必须**严格大于** 5 万美元；缺日省略、不当 0。CEX 用各所官方 1 日 K 线，链上用 GeckoTerminal 日线，不用 24h 快照代替。
- 扫描调用该模块时，**复用**已经拉到的 CEX 全市场现货 ticker，不再请求一次；模块单独运行时才自己拉 ticker。
- 先检查任一场所/链的价格是否偏离 1 美元 5%（小于 0.95 或大于 1.05 美元），再在同一组 CEX+链上报价上做原来的 10% leave-one-out 对比。两类发现都并进扫描的**同一条** depeg 警报；即使只有 5% 偏离、没有 10% 偏离，也会出现在这一条里，而不会单独发送。

配置见 `stablecoin_monitor`（`config.example.yaml`）。

---

## 价格获取的架构

- **适配器**（`depeg_arb/adapters`）只做「给定标的列表 → 批量返回报价」。优先用各所「全市场 ticker」接口，在本地与映射表求交集，跳过未上架的符号，避免一只一只请求 404。
- **策略**（`depeg_arb/strategy`）负责并发、重试、宇宙缓存、官方主机失败后的 ccxt / 中继回退。预警和成交额过滤不写在适配器里。

---

## 本机实盘探测（2026-11-29 17:40:26 Asia/Hong_Kong）

下面是无代理、无中继时对各所官方接口的直连结果。探测不会再用 CoinGecko 价格充当失败场所的替代样本；失败行保持失败，并报告真实状态码。

本机未配置代理或中继。结果是当场测到的，没有把失败写成成功。

| 场所 | 市场 | 官方文档 | 实际端点 | HTTP | 样本 | 已用的正当绕过 |
| --- | --- | --- | --- | --- | --- | --- |
| binance | 现货 | [market-data-only](https://developers.binance.com/docs/binance-spot-api-docs/faqs/market_data_only) | `api.binance.com` → **451 Eligibility**；`data-api.binance.vision` → **200** | 200 | BTCUSDT 58653.91 | 官方市场数据专用主机（已内置） |
| binance | U 本位永续 | [USD-M futures](https://developers.binance.com/docs/derivatives/usds-margined-futures) | `fapi.binance.com/fapi/v1/ticker/price` | **451** | — | 无已核实的官方「仅行情」备用主机。见下方方案 |
| gate | 现货 / 永续 | [APIv4](https://www.gate.com/docs/developers/apiv4/en/) | `api.gateio.ws` 现货与 `futures/usdt` | 200 / 200 | BTC_USDT 58653 / 58621.7 | 不需要 |
| bitget | 现货 / 永续 | [Get Tickers](https://www.bitget.com/api-doc/spot/market/Get-Tickers) | `api.bitget.com` v2 spot / mix | 200 / 200 | BTCUSDT 58656.01 / 58621.9 | 不需要 |
| bybit | 现货 / 永续 | [V5 tickers](https://bybit-exchange.github.io/docs/v5/market/tickers) | `api.bybit.com` 与官方第二主机 `api.bytick.com` 均为 **403** CloudFront country block | **403** | — | 官方第二主机已试，仍被拦。ccxt 直连同样 403。见下方方案 |
| kraken | 现货 / 期货 | [Ticker](https://docs.kraken.com/api/docs/rest-api/get-ticker-information) / [futures tickers](https://docs.kraken.com/api/docs/futures-api/trading/get-tickers) | `api.kraken.com` / `futures.kraken.com` | 200 / 200 | XBTUSDT 58640.90 | 不需要 |
| okx | 现货 / 永续 | [Get tickers](https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-tickers) | `www.okx.com` BTC-USDT / BTC-USDT-SWAP | 200 / 200 | 58654.9 / 58619.7 | 不需要 |
| hyperliquid | 永续 | [info endpoint](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint) | `POST api.hyperliquid.xyz/info` | 200 | BTC mid 58624.5 | 不需要 |
| aster | 永续 | [Aster API](https://docs.asterdex.com/for-developers/aster-api/api-documentation) | `fapi.asterdex.com/fapi/v3/ticker/price` | 200 | BTCUSDT 58626.7 | 不需要 |
| lighter | 永续 | [Market data](https://docs.lighter.xyz/developers/integration-guides/market-data) | `mainnet.zklighter.elliot.ai/api/v1/orderBookDetails` | 200 | 接口可用（探测取到的首条为 AUDUSD） | 不需要 |
| uniswap | 现货 | [DexScreener](https://docs.dexscreener.com/api/reference) | `api.dexscreener.com/tokens/v1/ethereum/{WETH}` | 200 | WETH/USDC 1619.10 | 不需要 |
| raydium | 现货 | [mint price](https://docs.raydium.io/api-reference/api-v3-endpoints/mint/get-mint-prices) | `api-v3.raydium.io/mint/price` | 200 | SOL 69.7824 | 不需要 |

随后一次实盘扫描（17:41:39 Asia/Hong_Kong）：**301 条报价，287 条可用，0 条 10% 预警**。Binance 现货 26 条成功，U 本位永续失败；Bybit 现货+永续均失败。其余场所均有报价。

本机还用 ccxt 复测了被拦场所（同一时刻）：

- `ccxt.bybit`：`GET api.bybit.com/v5/market/instruments-info` **403**，文案为 CloudFront block access from your country。
- `ccxt.binanceusdm`：`GET fapi.binance.com/fapi/v1/exchangeInfo` **451** Eligibility。

因此：**仅在这台机器上换用 ccxt、不换出口 IP，拿不到 Bybit 和币安合约价。** 下面的方案才是能真正拿到价格的路径。

---

## 被限制场所：可行方案（按推荐顺序）

只使用正当途径：官方备用主机、ccxt 走官方主机、你自己的 HTTPS/SOCKS 代理或 VPN、你自己 VPS 上的官方主机中继、以及标明不可交易的聚合对照价。不用非官方镜像，不破解，不编造接口。

### 1) Binance U 本位永续（本机 `fapi.binance.com` HTTP 451，17:40:26 Asia/Hong_Kong）

1. **官方仅行情备用主机**：现货已内置 `data-api.binance.vision` 并在本机验证成功。合约侧文档中**没有**已核实的同等「仅行情」主机，代码不会编造。
2. **本机 HTTPS / SOCKS 代理或 VPN**（已接线）：在允许地区出口即可访问 `fapi.binance.com`。  
   `.env` 示例：
   ```
   HTTPS_PROXY=http://127.0.0.1:7890
   # 或
   SOCKS_PROXY=socks5h://127.0.0.1:1080
   BINANCE_HTTPS_PROXY=http://127.0.0.1:7890
   ```
   或在 `config.yaml` 的 `venues.binance.https_proxy` 填写。需要你提供代理/VPN。
3. **ccxt**（已接线）：官方 REST 被 451 时策略会自动改走 ccxt。**在本机无代理时 ccxt 同样 451**，加上代理后即可。
4. **可访问地区的 VPS 中继**（已接线，见下一节）：把中继跑在能打开 `fapi.binance.com` 的机器上，本机设 `DEPEG_RELAY_URL`。这是没有本地代理时最稳的做法。
5. **不再用 CoinGecko 价格填补**：直连、官方第二主机、ccxt、代理或中继都失败时，打印拉价错误，并用已拿到的可成交报价继续比较。CoinGecko 官方 API 仍用于 `update-mappings` 的身份匹配（ticker / coin id），不进入扫描对照。需要更高额度时在 `.env` 填 `COINGECKO_DEMO_API_KEY` 或 `COINGECKO_PRO_API_KEY`（切勿提交，程序不会打印密钥）。

### 2) Bybit 现货与永续（`api.bybit.com` 与 `api.bytick.com` 均为 HTTP 403 CloudFront，17:40:26 Asia/Hong_Kong）

1. **官方第二主机 `api.bytick.com`**：已内置并已在本机试过，**同样 403**，不能单独解决问题。
2. **本机 HTTPS / SOCKS 代理或 VPN**（已接线）：把出口换到 CloudFront 未拦截的地区。  
   ```
   BYBIT_HTTPS_PROXY=http://127.0.0.1:7890
   # 或
   BYBIT_SOCKS_PROXY=socks5h://127.0.0.1:1080
   ```
3. **ccxt**（已接线）：无代理时本机同样 403；配合代理后可走官方主机。
4. **VPS 官方中继**（已接线）：与币安合约相同，中继允许转发 `api.bybit.com` 与 `api.bytick.com`。
5. **不再用 CoinGecko 价格填补**（同上）：Bybit 被拦时打印错误，不把 CoinGecko ticker 写入扫描对照。币种级 24h `total_volume` / `market_chart` **不会**用来让某个交易对过 30 日成交额门槛。

其它已测通的场所无需额外配置。若你所在网络以后也被拦，同一套代理 / 中继对所有场所生效。


## CoinGecko 的用途（不再用于扫描填补）

CoinGecko 官方 API 仍用于 `update-mappings` 的身份匹配（把各所符号对到 `coin_id` / 合约），**不会**在 `scan` / `fetch` 里用价格填补缺失场所，也不会把币种级或交易所 ticker 价加入 10% `DEPEG` 对照。

- 接口：`https://api.coingecko.com/api/v3`（或有 Pro key 时的 `https://pro-api.coingecko.com/api/v3`）
- 文档：<https://docs.coingecko.com/reference/coins-markets> 与 <https://docs.coingecko.com/reference/exchanges-id-tickers>
- 扫描拉价失败时只打印错误，并用已拿到的可成交报价继续比较；对照不足 2 个则不预警。
- 成交额准入**不**使用币种级全球 `total_volume` 或 `market_chart` 来让某个交易对过线。30 日准入只看该交易对自己的官方日线（链上则看该池自己的 30 日成交额）。
- `coingecko.fallback` / `coingecko.enabled` 默认均为 `false`。即使旧配置把它们写成 `true`，扫描也不会再写入 CoinGecko 填补价。
- 身份拉取仍会访问官方接口；默认礼貌间隔约 1.2 秒，遇到 HTTP 429 会再等一次。可选环境变量见 `.env.example`，不要把真实 key 写进仓库或日志。

---

## 代理与 VPS 中继怎么用

### 本机代理

支持 `http://`、`https://`、`socks5://`、`socks5h://`（推荐 `socks5h`，DNS 在代理侧解析）。  
全局：`HTTPS_PROXY` / `SOCKS_PROXY` / `ALL_PROXY`。  
按所：`BINANCE_HTTPS_PROXY`、`BYBIT_SOCKS_PROXY` 等。  
也可写在 `config.yaml` 的 `venues.<name>.https_proxy`。真实值只放 `.env`，不要提交。

### 官方主机中继（给你已有的 VPS）

中继**只转发**项目允许名单里的官方行情主机，不是通用代理，拒绝其它域名。

在 VPS（需能访问币安合约 / Bybit）上：

```bash
cd depeg-arb
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt   # 中继本身只需标准库；装依赖是为了与项目同环境
export RELAY_TOKEN=换成一段足够长的密钥
python -m depeg_arb.relay --bind 0.0.0.0 --port 8787
# 或：python tools/official_relay.py --bind 0.0.0.0 --port 8787
```

在本机 `.env`：

```
DEPEG_RELAY_URL=http://YOUR_VPS_IP:8787
DEPEG_RELAY_TOKEN=换成与 VPS 相同的密钥
DEPEG_RELAY_MODE=fallback
```

`fallback`：本机先直连官方接口，失败再走中继（默认，适合只挡了一两个所）。  
`always`：全部场所都经中继。  
`config.yaml` 里也可写：

```yaml
relay:
  url: "http://YOUR_VPS_IP:8787"
  token: ""    # 更推荐放在 .env
  mode: fallback
```

请在 VPS 防火墙只放行你自己的 IP，并务必设置 `RELAY_TOKEN`。

---

## 运行日志

重要事件会同时打印到终端，并写入轮转日志（默认 `logs/depeg_arb.log`，目录已被 gitignore）。时间戳为 **Asia/Hong_Kong（UTC+8）**。

- 包括：`probe` / `fetch` / `update-mappings` 的进程启动结束与进度（状态码、官方端点、错误，不含密钥），扫描循环则只记录必须处理的拉价/场所失败、未捕获异常，以及最终 10% 偏离预警原文（跳过名单代币只从预警文案里省略，扫描 JSON 仍保留）。官方拉价失败不会用 CoinGecko 填补。`update-mappings` 仍记录新增/下架/审核与 30 日成交额准入摘要，以及关键异常与重试。
- 默认每份约 5 MB，保留 5 个备份（`depeg_arb.log.1` …）。可在 `config.yaml` 的 `logging` 段修改路径与大小。
- **不会**把 API key、`.env` 值、中继 token，或带用户名密码的代理 URL 写入日志。

## 测试

```bash
pytest                 # 离线单元测试，不访问网络
python -m depeg_arb probe   # 实盘探测每个场所
```

离线测试覆盖：映射表读写、成交额准入与跌破门槛、审核队列 vs 自动合并、复核队列的同一 30 日成交额过滤（过门槛保留、等于或低于门槛以及无历史不进入复核）、币安 `TRADIFI_PERPETUAL` 按永续上市而交割期货仍排除、批量跳过未上架符号、10% 偏离与「仅一所 / 现货与永续及股票统一对比 / 交割期货不计入」边界、USD 折算、中继白名单拒绝非官方主机、稳定币脱锚监控（计价过滤、United Stables 识别、10 日成交额门槛、5% 对 1 美元与 10% 相对偏离、与总扫描警报合并且不单独发送）、总扫描读表时按同一名单跳过指定稳定币（非稳定币保留、token 表行不变、专项监控仍覆盖）。

---

## 配置要点

见 `config.example.yaml`。常用项：

- `scan_interval_seconds: 900`
- `depeg.default_threshold_bps: 1000`（10%，扫描偏离预警；与身份兜底无关）
- `mapping.name_price_threshold_bps: 500`（5%，无稳定 ID 时按产品线还原底层 ticker + 官方价兜底，相对组中位数严格小于此值；可并入已有 `asset:` 行）
- `mapping.cache_dir: cache/update-mappings`（`update-mappings` 拉取缓存根目录；配合 `--from-cache` / `--cache-snapshot` / `--staging-dir`）
- `volume_filter.total_daily_volume_usd: 1000000`
- `quotes.stale_after_seconds`：已忽略，扫描不再按报价时间过滤
- `quotes.stable_quotes`：按 1 USD 处理的计价币
- `stablecoin_monitor`：独立稳定币脱锚监控（ticker 列表、CEX 现货 USDT/USDC/USD、10 日 / 5 万美元门槛、5% 对 1 美元阈值）；总扫描读本地 token 表时按同一 `tickers` 列表排除这些资产
