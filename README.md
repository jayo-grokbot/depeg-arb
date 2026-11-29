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
```

循环停法：终端里 Ctrl-C。

---

## 场所覆盖

| 类别 | 场所 | 默认市场 |
| --- | --- | --- |
| CEX | binance, gate, bitget, bybit, kraken, okx | 现货 + U 本位永续（Kraken 期货为官方 derivatives API） |
| 永续 DEX | hyperliquid, aster, lighter | 永续（Hyperliquid 也可开现货，默认关） |
| 链上 AMM | uniswap, raydium | 现货池 |

**Solana 选型：Raydium（不是 Jupiter）。**  
Jupiter 是聚合路由，不是 AMM，不当作「链上平台」。按流动性（TVL）选择当前最大的 AMM：

- 数据来源：[DefiLlama Solana](https://defillama.com/chain/solana)、[Raydium](https://defillama.com/protocol/raydium)、[Meteora](https://defillama.com/protocol/meteora)，以及 `https://api.llama.fi/protocols`，查询日期 **2026-11-29**（Asia/Hong_Kong）。
- Raydium AMM TVL 约 **$772–773M**，明显领先。
- 亚军：若只看 AMM TVL，PumpSwap 约 $241M（以 meme / Pump.fun 毕业币为主），Orca DEX 约 $229M（更偏蓝筹对）。本项目取 **Raydium**，并在文档中记下 PumpSwap / Orca。
- Meteora 合计约 $201M。

Uniswap 价格来自官方 [DexScreener API](https://docs.dexscreener.com/api/reference)，并过滤 `dexId` 为 uniswap / v2 / v3 / v4，取该 token 在 Uniswap 上流动性最高的池。Raydium 价格优先走官方 [`/mint/price`](https://docs.raydium.io/api-reference/api-v3-endpoints/mint/get-mint-prices)，成交额/流动性用 DexScreener 中 `dexId=raydium` 的最深池补充。

---

## 链上主流币规则（不收录 meme）

进入本地表（尤其是 Uniswap / Raydium）需要同时满足：

1. **不是 meme**：`fixtures/meme_denylist.json` 中的 CoinGecko id 或 ticker（如 DOGE / SHIB / PEPE / BONK / WIF 等）不会自动激活；已在表中的会被标 `is_meme` 并停用。
2. **链上资产还要在至少一家 CEX 或永续 DEX 的映射表里出现**（种子表按此原则收录；WETH / WBTC 作为包装资产单独一行，默认不与 ETH / BTC 合并比较）。
3. **单个交易对**过去 30 个完整 UTC 日的日均美元成交额 **大于 50 万美元**（可配置 `volume_filter.average_daily_volume_usd`，默认 `500_000`）。

### 成交额如何计算（准入：按单个交易对，过去 30 日日均 > 50 万美元）

准入门槛写在自动更新（`update-mappings`）里，默认：

- **按单个交易对**判断（场所 + 市场类型 + `venue_symbol` / instrument），**不是**按场所合计，也**不是**把同一代币在同一所的多个交易对加总。例如 Kraken 上的 APE/USDT、APE/USD、APE/USDC、APE/EUR，只有自身 30 日日均大于 50 万美元的那几对才会写入 `mappings.csv`；未过线的交易对即使同所其它 APE 对很大，也不会准入。
- 对每个交易对，把每个完整 UTC 日历日的日成交额按稳定币 ≈ 1 USD 换成美元，再对过去 **30** 个完整日做算术平均。平均值 **大于 500,000 USD** 才写入该映射行。代币只有在至少有一对过线时才保留在 `tokens.csv` 并保持 `active`。
- 缺日：**不会**把被封锁、超时或没有 K 线的日子当成 0。只对「实际拿到数据的日子」取平均，并在 `volume_note` 写明日数、最佳过线交易对，以及未过线/无历史的交易对。
- 同一所的现货和永续是**两对独立的交易对**，各自过线才各自写入，不会把两者加总后再判断。
- 稳定币计价默认按 **1 USD**（已文档化）。
- 优先用各所官方 1 日 K 线（币安现货走 `data-api.binance.vision`；Gate / Bitget / Kraken / OKX / Hyperliquid / Aster 等能通的官方历史接口）。本机被拦的币安 U 本位与 Bybit 不编造盘口；拿不到该对的 30 日日线则该对不准入。
- **不会**用 CoinGecko 币种级 `/coins/{id}/market_chart` 或 `total_volume` 代替某个交易对自己的 30 日成交额来准入。同样**不会**用 CoinMarketCap 或 CoinPaprika 的币种级或 24h 成交额来准入某个交易对。CoinGecko 交易所 ticker 只有在能明确对应「该所、该交易对」的成交额并标明来源时才可作补充；24h ticker 不会当成 30 日均值。
- 最新 24h 成交额仍写入 `volume_24h_usd`，只作诊断，**不再**作为准入门槛。`volume_30d_avg_usd` 记录该代币**已过线交易对**中最高的那一对的 30 日日均（不是多对之和）。
- 表中还会写 `volume_30d_days`、`volume_asof`（Asia/Hong_Kong，UTC+8）。
- 以后没有任何交易对过线的**已在表中**资产会被写成 `below_volume_floor`（代币行保留，未过线的映射行不会保留）。新发现但没有任何一对过门槛的资产不会写入正式表。

---

## 链上映射是 CEX / 永续 DEX 准入集合的子集

Uniswap 与 Raydium **不会**单独发现或准入新的 canonical 代币（包括有链上成交额的 meme，或未在 CEX/永续 DEX 上架的币）。自动更新顺序：

1. 先只用中心化交易所与永续 DEX（binance、gate、bitget、bybit、kraken、okx、hyperliquid、aster、lighter）的**单个交易对**，计算各自过去 30 个完整 UTC 日的日均美元成交额；只有日均大于 50 万美元的交易对才准入。代币至少要有一对过线。
2. 仅对这些已准入代币，用表中已有的合约 / mint（或官方 CoinGecko 平台合约、高置信合约匹配）去 Uniswap（EVM）和/或 Raydium（Solana）查找主池（该所 dexId、最高流动性）。
3. 链上成交额用**同一套**可配置门槛，也按**单个池 / 交易对**判断：对该池过去 30 个完整 UTC 日的日 USD 成交额取算术平均（缺日不记 0）。数据来自官方 GeckoTerminal 池日线 OHLCV（[文档](https://www.geckoterminal.com/docs/api)）；池子先由 DexScreener 按 dexId 过滤识别。单日 24h 快照**不会**当成 30 日均值。拿不到 30 日历史则不写入活跃链上映射。
4. 只有两步都通过，才写入 `uniswap` / `raydium` 的活跃映射。CEX/DEX 已过线但链上日均不够的代币仍留在 CEX/DEX 表中，链上映射不写或标为 `inactive`，扫描时不会把它们当可交易盘口。

## 映射表自动更新规则

只在高置信时自动写成 `canonical` 并写回同一套 CSV：

- 链 + 合约已在 `contracts.csv` 中，或可通过官方 CoinGecko `/coins/list?include_platform=true` 唯一对应到一个已有 / 新建的 `coingecko_id`
- 官方 CoinGecko id：已在表中则并入该行；**还不在表中时会新建**一行（`canonical_id=asset:{coingecko_id}`），避免只靠 31 个种子永远进不了新币
- 同一所的原生 instrument id 已映射（视为改名）
- `fixtures/ticker_allowlist.json` 中的显式白名单（且该 canonical 已存在）

场所清单本身通常没有 CoinGecko id。自动更新会用官方行情接口，把「该所上某个唯一的 base/quote」对到 `coin_id`（一对多或零匹配不自动合并，不会因为同名 ticker 把不同资产静默合成一行）：

- **CoinGecko**：现货用官方 [`/exchanges/{id}/tickers`](https://docs.coingecko.com/reference/exchanges-id-tickers)；永续/衍生品交易所 id（如 `binance_futures`、`okex_swap`、`bybit`）用官方 [`/derivatives/exchanges/{id}?include_tickers=unexpired`](https://docs.coingecko.com/reference/derivatives-exchanges-id)。文档写明衍生品不要走普通 Exchange Data；错误地调用 `/exchanges/{id}/tickers` 时，官方可能返回 HTTP 200 且 `tickers: []`，这**不**当作拉到了期货数据。
- **CoinMarketCap**（默认启用，仅用于身份映射）：官方 [`/v1/exchange/market-pairs/latest`](https://coinmarketcap.com/api/documentation/pro-api-reference/exchange)，主机 `https://pro-api.coinmarketcap.com`。需要环境变量 `CMC_PRO_API_KEY`（或 `COINMARKETCAP_API_KEY` / `CMC_API_KEY`）。无 key 时日志会写明跳过（官方无 key 会返回 error 1005），**不会**假装拉到了数据。CMC 币种级成交额**不会**用来准入交易对。
- **CoinPaprika**（默认启用，官方公共接口，无需 key）：[`https://api.coinpaprika.com/v1/exchanges/{id}/markets`](https://api.coinpaprika.com/)。只在能把 Paprika 币种 id（如 `btc-bitcoin`）唯一对到已知 CoinGecko id 时才自动映射。部分永续所在 Paprika 上市场很少或为 0，日志会记下官方返回条数。

后两个源是一等集成，在 `update-mappings` 里总会尝试（有 key / 已启用时），用来补 CoinGecko 没对上的交易对，而不是只在中途失败时才临时想起来。用到非 CoinGecko 来源时，映射 evidence 会带 `identity_source:coinmarketcap` 或 `identity_source:coinpaprika`。它们**不**参与 30 日成交额准入。

种子白名单 `fixtures/ticker_allowlist.json` 里若仍是旧的 `asset:btc` 这类 id，而重建后的表用 `asset:bitcoin`（`asset:{coingecko_id}`），更新器会在符号能唯一对到 CoinGecko 市场时把白名单解析到已有/新建的规范 id，避免再因 `ticker_allowlist_unknown_canonical` 把已能确定的永续打进审核队列。

其它低置信情况进入 `data/review_queue.json`，**不会悄悄合并**。没有身份线索的长尾上架不会灌进审核队列，也不会把上万个原始符号各自建成代币。包装 / 跨链资产不自动并入底层；代币化股票需要发行方 + ISIN，本版本未编造此类市场。

新建行只有在过去 30 日日均成交额过门槛、且不是 meme 时才会保留。成功的一次 `update-mappings`（非 dry-run）会写 `data/tokens.csv`、`data/mappings.csv`、`data/contracts.csv`，并刷新 `fixtures/*.seed.csv`，以免下次空目录又回到 31 行种子。

---

## 预警逻辑（默认 10%，每 15 分钟）

对同一个 `canonical_id`，**现货、永续合约（swap）和代币化股票（tokenized_equity）放在同一组对比**。股票按现货规则处理，不单独分组。现货与永续不再拆开，价差走同一条 10% `DEPEG` 规则（不再单独报 `BASIS`）。**交割期货（`future`）既不建表也不参与对比**：`update-mappings` / 成交额准入会丢弃交割期货清单和映射（即使场所配置里写了 `future`）；它们不计入 30 日准入、不计入 10% 中位数，也不触发预警。

- 至少 2 个纳入对比的报价才比较（含场所官方行情，以及填补缺失场所的 CoinGecko 价）；只有 1 个不报警。
- 每个纳入对比的报价的美元价，对照**同组其它对照报价的中位数**（leave-one-out）。
- `|价格 - 中位数| / 中位数 ≥ 10%`（1000 bps，可按资产覆盖）则 `print` 预警，类别为 `DEPEG`。
- `compare_spot_vs_perp` 已弃用并忽略（配置里保留该键以免旧文件报错）。`compare_family`（WETH vs ETH 等）默认仍关闭。
- 过期（默认 180 秒）或过薄的报价先剔除。
- 聚合/指数价标记 `tradable=false`。手动打开 `include_aggregate_as_reference` 后，非 CoinGecko 的聚合价只出 `REFERENCE`。若某所（如 Binance / Bybit）拉价失败、用官方 CoinGecko 交易所 ticker 填补，该填补价会归到所缺场所，进入**同一组** leave-one-out 10% `DEPEG` 对照（报告里标明 `来源=CoinGecko 填补`、`tradable=false`），**不会**再拆成一条单独的 `REFERENCE`。只有找不到该所 ticker 时，才用币种级 CoinGecko 价作为这一组里的一个对照成员。
- 稳定币计价默认按 **1 USD**（文档化假设），除非同一次快照里有对 USD 的报价。

每次扫描结束后，所有预警合并成**一条**报告（stdout 与日志各记一整块），按 `canonical_id` 分组。同一报价上的 DEPEG 与 REFERENCE 列在该代币下，而不是两条独立警报。有 DEPEG 时，该代币下会先列出**本组每一个对照成员**的场所、交易对、市场类型和美元价（CoinGecko 填补会标明来源），而不是只写离群点和中位数、或只写对照平台名称。没有预警时仍打印一行「本轮无预警」，作为 15 分钟心跳。CoinGecko 用来填补币安或 Bybit 缺口的报价，在预警文案里仍写作 binance / bybit（可标非可交易填补），不会写成 CoinGecko。临时跳过名单在 `fixtures/alert_skip_list.yaml`（`depeg.alert_skip_list`），按 `canonical_id` / `coingecko_id` 标识代币，只从最终预警文案里省略，扫描 JSON 仍保留。明细 JSON（`scan_*.json`、`last_scan.json`）仍按条保存，结构不变。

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

---

## 价格获取的架构

- **适配器**（`depeg_arb/adapters`）只做「给定标的列表 → 批量返回报价」。优先用各所「全市场 ticker」接口，在本地与映射表求交集，跳过未上架的符号，避免一只一只请求 404。
- **策略**（`depeg_arb/strategy`）负责并发、重试、宇宙缓存、官方主机失败后的 ccxt / 中继回退。预警和成交额过滤不写在适配器里。

---

## 本机实盘探测（2026-11-29 17:40:26 Asia/Hong_Kong）

下面是无代理、无中继时对各所官方接口的直连结果。对失败场所，后续探测会额外附上 CoinGecko 临时替代样本（`source=coingecko`，`tradable=false`），**不会**把原行改成成功。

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
5. **CoinGecko 临时回退**（已接线，**默认开启** `coingecko.fallback: true`）：直连与官方第二主机 / ccxt 都失败时，用官方 CoinGecko API 补该所的价格和 24h 成交额。报价仍标 `source=coingecko`、`tradable=false`，但会归到所缺场所，进入同一组 10% `DEPEG` 对照（报告标明来源），不再单独报 `REFERENCE`。这是临时替代，有代理或 VPS 中继后仍应优先用场所得出的可成交行情。需要更高额度时在 `.env` 填 `COINGECKO_DEMO_API_KEY` 或 `COINGECKO_PRO_API_KEY`（切勿提交，程序不会打印密钥）。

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
5. **CoinGecko 临时回退**（已接线，默认开启，同上）：Bybit 被拦时用 CoinGecko 的 `bybit_spot` / `bybit` 交易所 ticker 补该所价格，进入同一组 `DEPEG` 对照。币种级 24h `total_volume` / `market_chart` **不会**用来让某个交易对过 30 日成交额门槛。

其它已测通的场所无需额外配置。若你所在网络以后也被拦，同一套代理 / 中继对所有场所生效。


## CoinGecko 临时回退（默认开启）

这是在直连场所失败（地区封锁、HTTP 451/403、超时、缺少合约）时的**临时**替代，不是新的可交易行情源。只使用官方接口：

- `https://api.coingecko.com/api/v3`（或有 Pro key 时的 `https://pro-api.coingecko.com/api/v3`）
- 文档：<https://docs.coingecko.com/reference/coins-markets> 与 <https://docs.coingecko.com/reference/exchanges-id-tickers>

规则：

- **优先**用官方 / ccxt / 代理 / 中继拿到的场所行情。只有该场所或该字段失败时才回退。
- 价格：补上的报价标记 `source=coingecko`、`tradable=false`。若有该所的交易所 ticker，则 `venue` 写成所缺场所（并注明 `filling_for` / `来源=CoinGecko 填补`），进入同一组 10% `DEPEG` 对照。只有没有场所 ticker 时，才用 `venue=coingecko` 的币种级价格作为一个对照成员。报告会列出本组每一个对照成员的美元价。
- 成交额准入**不**使用币种级全球 `total_volume` 或 `market_chart` 来让某个交易对过线。30 日准入只看该交易对自己的官方日线（链上则看该池自己的 30 日成交额）。
- 只给映射表里**已经有** `coingecko_id` 的资产补数，不会凭空发明对应关系。
- 默认礼貌间隔约 1.2 秒，遇到 HTTP 429 会再等一次。可选环境变量见 `.env.example`，不要把真实 key 写进仓库或日志。
- 关闭方式：`config.yaml` 里设 `coingecko.fallback: false`。`coingecko.enabled: true` 会在没有缺口时也附上聚合对照价。

本机实盘补数（2026-11-29 18:11:02 Asia/Hong_Kong，官方 `https://api.coingecko.com/api/v3`，无 API key）：

- `/coins/markets`：BTC 58546 USD，24h `total_volume` 13,211,337,484 USD；ETH 1615.57 USD，24h 5,836,019,399 USD。可作没有场所 ticker 时的对照价；**不会**当作交易对 30 日准入成交额。
- `/exchanges/bybit_spot/tickers`：BTC/USDT 58559 USD，24h volume 505,975,327 USD（成功，可补被拦的 Bybit 现货）。
- `/exchanges/binance/tickers`：BTC/USDT 58562 USD，24h volume 580,657,217 USD（成功；币安现货本机已能走 `data-api.binance.vision`，补数优先用场所行情）。
- `/exchanges/binance_futures/tickers` 与 `/exchanges/bybit`（Futures）：官方 HTTP 200，但 `tickers` 为空，且 `/exchanges/{id}` 的 `trade_volume_24h_btc` 为 0。公开接口此刻给不出这两所永续的交易所级成交额，**不会编造**。拿不到某交易对自己的 30 日日线时，该对不准入，也不会改用币种级全球 `total_volume` 凑过线。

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

- 包括：进程启动/结束，`probe` 各所结果（状态码、官方端点、错误，不含密钥），每次 `fetch`/`scan`（含 `--loop`）的报价数量、各所成败、跳过与耗时，10% 偏离预警原文，CoinGecko 临时回退，`update-mappings` 的新增/下架/审核与 30 日成交额准入摘要，以及关键异常与重试。
- 默认每份约 5 MB，保留 5 个备份（`depeg_arb.log.1` …）。可在 `config.yaml` 的 `logging` 段修改路径与大小。
- **不会**把 API key、`.env` 值、中继 token，或带用户名密码的代理 URL 写入日志。

## 测试

```bash
pytest                 # 离线单元测试，不访问网络
python -m depeg_arb probe   # 实盘探测每个场所
```

离线测试覆盖：映射表读写、成交额准入与跌破门槛、审核队列 vs 自动合并、批量跳过未上架符号、10% 偏离与「仅一所 / 过期报价 / 现货与永续及股票统一对比 / 交割期货不计入」边界、USD 折算、中继白名单拒绝非官方主机。

---

## 配置要点

见 `config.example.yaml`。常用项：

- `scan_interval_seconds: 900`
- `depeg.default_threshold_bps: 1000`（10%）
- `volume_filter.total_daily_volume_usd: 1000000`
- `quotes.stale_after_seconds: 180`
- `quotes.stable_quotes`：按 1 USD 处理的计价币
