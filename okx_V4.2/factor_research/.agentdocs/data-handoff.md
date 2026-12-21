# 数据层与因子层交接说明（阶段 1，DeepSeek 负责范围）

本文件只描述 `data/`、`factors/`、`configs/default.yaml`、依赖清单的实现与使用方式。
架构契约以 `.agentdocs/architecture.md` 为准，本文件不改动其他文档。

## 1. 时间口径（与本轮仲裁一致）

- `date` 是**已完成日线的 bar_end 决策标签**（UTC 00:00），不是 bar_start。
- 默认 `available_at = date`：标签 T 就能看到 `close[T]`；**禁止**把 signal_asof 平移成 T+1。
- 例外（晚发布/修订）：市值 `date + 6h` 才可见，修订版本再晚 48~168 小时；meta 退市公告在公告时间才可见；
  解锁日程在公布时间（早于事件日）才可见。
- 信号在 T 使用完整收盘信息，执行必须引用下一标签 `open[T+1]`。`close[T]` 与 `open[T+1]`
  不是同一次可无延迟成交的事件；框架只保证研究口径一致，不声称解决真实交易边界延迟。
- `PITDataLoader.snapshot(T)` / `get_table(T)` 的知识截止是 T（闭区间）；传入带时刻的时间戳时按瞬时截止。
- 资金费率事件保留真实 00/08/16 UTC 时刻；bar_end 标签按 `ceil('1D')` 归属，
  即 `(T-1, T]` 内三个事件属于标签 T，7 日窗口正好 21 个事件。

## 2. 数据表 schema（`data/schema.py`）

| 表 | 必需列 | 说明 |
| --- | --- | --- |
| prices | date, symbol, open, high, low, close, volume_usd, available_at | 日线；退市日保留一根回收价日线，之后无行 |
| market | date, symbol, circ_mcap, sector, available_at | 市值 + 板块；同 (date,symbol) 可有多版本 |
| derivs | date, symbol, funding_rate_8h, open_interest_usd, available_at | 每 UTC 日 00/08/16 三条事件 |
| meta | symbol, listing_date, perp_listing_date, delisting_date, is_stablecoin, is_wrapped, available_at | 每标的可有多版本：上市版本不含退市日期 |
| unlocks | date, symbol, unlock_amount_next_30d, circ_supply, available_at | `date` 为解锁事件日，可晚于数据截止；`available_at` 为公布时间 |

允许附加列（如 CSV 真实数据的 `bar_end`、`execution_time`、`delist_reason`、`delist_recovery_price`）。
`DataBundle` 构造时自动归一化（UTC、数值、布尔、稳定排序）并校验，缺列/时区错会直接报错。

## 3. 公共接口

```python
from data import DataBundle, PITDataLoader, generate_synthetic, get_universe
from data import load_bundle_from_csv, save_bundle_to_csv

generate_synthetic(config) -> DataBundle                  # 固定 seed 可复现
PITDataLoader(bundle)                                     # 只读、时间安全
loader.snapshot(as_of_date) -> DataBundle                 # 五表 PIT 快照
loader.get_table(name, as_of_date) -> DataFrame           # name ∈ 五表
loader.meta_asof(as_of_date) -> DataFrame                 # 每标的最新可见 meta 版本
get_universe(loader, date, config) -> (list[str], DataFrame)  # audit: symbol/reason/eligible + rank/adv 等
load_bundle_from_csv(dir, config) -> DataBundle           # 真实 schema 导入（缺 available_at 按延迟推断）
build_universe_panel(loader, dates, config) -> (宽表 bool, 审计长表)
```

`factors`：

```python
from factors import register_factor, compute_factors, get_factor_metadata, list_factors, factor_metadata_frame
compute_factors(loader, dates, config) -> dict[str, DataFrame]   # index=dates, columns=symbols, float, NaN 保留
```

## 4. PIT 规则细节

- 同 `(date, symbol)` 多版本：**先**按 `available_at <= 截止` 筛选，**再**取最后一版；不会“先取最终版再过滤”。
- 市值晚发布：标签 T 只能看到更早一期市值（默认 T-1 期，`available_at = T-1 + 6h`），
  因此 size 因子、币池排名使用的是最近已知市值，而非当天市值。
- meta 多版本：上市版本 `delisting_date = NaT`，公告后才新增退市日期；历史币池不会提前剔除后来退市的币。
- unlocks 的 `date` 允许晚于截止（未来解锁计划），但只有 `available_at <= 截止` 的公告可见。
- 首日边界：由于市值晚发布，合成数据第一个标签日没有可见市值，币池可能为空（`missing_market_cap`）；
  下游从第二个标签起才有横截面，属预期行为。

## 5. 币池（`data/universe.py`）

规则与顺序：`no_meta` → `delisted` → `not_listed` → `stablecoin` → `wrapped` → `listing_age_lt_min`
→ `no_price_history` → `missing_market_cap` → `adv_below_min` → `perp_not_listed`（仅当 `require_perp_listing`）
→ `rank_beyond_top_n`；通过者为 `rank` 升序。审计表列：
`date, symbol, eligible, reason, rank, circ_mcap, adv_usd, listing_age_days, shortable, sector`。
`shortable` 仅表示合约是否已上线（`perp_listing_date <= date`），默认不作为剔除条件。

## 6. 八个因子（`factors/library.py`）

| 名称 | 类别 | 方向 | 回看 | 公式/数据依赖 |
| --- | --- | --- | --- | --- |
| momentum_30d | momentum | +1 | 30 | `close[T-3]/close[T-30]-1`（27 日区间，剔除最近 3 日） |
| reversal_3d | reversal | -1 | 3 | `close[T]/close[T-3]-1` |
| size_log_mcap | size | -1 | 1 | `log(circ_mcap)`，用最近可见市值 |
| max_30d | lottery | -1 | 30 | 近 30 日最大单日涨幅 |
| amihud_illiq_30d | liquidity | +1 | 30 | `mean(|r|/volume_usd)*1e9` |
| funding_rate_7d | crowding | -1 | 7 | 近 7 日 8h 费率均值（21 个事件，事件不足 NaN） |
| oi_mcap_change_7d | crowding | +1 | 7 | `(OI/mcap)` 的 7 日变化 |
| unlock_30d_ratio | tokenomics | -1 | 30 | `(T,T+30]` 已公布解锁量 / 最新已知流通量 |

- 元数据至少含 `dependencies/lookback/economic_rationale/leakage_risk/version`，另有 `neutralization` 提示。
- **size_log_mcap 方向为 -1，且必须豁免自市值中性化**（`preprocess` 默认 `exempt_factors` 已含该名）。
- 方向只允许在 preprocess 统一乘一次，不能按评估表现翻转。
- 因子结果已按当天币池掩码，币池外为 NaN；缺失不回填。

## 7. 合成数据（`data/synthetic.py`）

默认 420 天 × 110 币（`configs/default.yaml`），固定 seed 逐字节可复现。**自本版起必含一个
明确的 BTC 共同市场基准**（默认 `BTC`，可用 `synthetic.btc_symbol` 覆盖；`synthetic.benchmark_listing_days`
默认 1000）：

- BTC 的价格收益**就是生成器的共同市场因子**（`market_ret`），不是把随机币改名；
  其余随机币按 `beta∈[0.6,1.6]` 围绕该基准生成，另加板块与特质收益。
- BTC 固定满足：`is_stablecoin=False`、`is_wrapped=False`、`sector="Benchmark"`、
  样本开始前上市（默认 1000 天）、全样本不退市、永续在样本开始前上线（全程 `shortable`）。
- 总标的数保持 `n_symbols`：1 个 BTC + `n_stablecoins` + `n_wrapped` + 其余随机币；
  随机币仍保留随机上市、退市（公告早于退市、含近归零回收价）与样本内新上线永续。
- 其余包含：共同市场因子（波动聚集 + 下跌窗口）、6 个板块因子、随机上市（65% 样本前上市）、
  市值晚发布 6 小时 + 约 2% 单元有后续修订版本、每 UTC 日 00/08/16 三次资金费率事件、
  解锁日程提前 5~60 天公布（事件日可延伸到数据末尾之后）。
- 风险模型的 `risk.market_symbols`（`BTCUSDT/BTC/ETHUSDT/ETH`）会命中 BTC，
  因此 `diagnostics.market_proxy="BTC"`；`long_hedged` 基线也自动用 BTC 真实权重对冲。

**注意：BTC 加入改变了随机数消费顺序，旧合成数据不可复用**。GLM/main 重跑默认与 smoke
前必须重新 `generate_synthetic`（或删除 `data_store/` 旧缓存），否则会与新代码的币池/风险口径不一致。

已知取舍：首日无可见市值 → 首日币池为空；解锁因子允许使用“已公布且落在未来 30 日”的事件（符合契约）；
若把 `funding_publication_lag_minutes` 调大，00:00 事件会推迟到下一个标签可见，默认 0 以保证 3 次/日。

## 8. 配置（`configs/default.yaml`）

关键键：`data.source`、`data.synthetic.*`、`data.csv.*`、`universe.*`、`factors.*`、`labels.*`、
`preprocess.*`、`evaluation.*`、`combine.*`、`risk.*`、`optimize.*`、`backtest.*`。
参数全部放 YAML，代码不散落默认值；下游模块可扩展自己段落，勿改 `data`/`factors` 段语义。

## 9. 自检与现状

- ` .venv\Scripts\python.exe -m pytest -q tests ` → 21 passed。
- BTC 基准自检（默认 110 币）：BTC 420 行、无退市、`is_stablecoin/is_wrapped=False`、
  `sector="Benchmark"`、永续早于样本开始（`shortable=True`）、在币池内；
  `estimate_risk` 的 `market_proxy="BTC"`，BTC 自身 beta≈0.98、其余币 beta 覆盖 0~1.87。
  固定 seed 两次生成逐字节一致；smoke 配置（40 币/150 天）同样含 BTC。
- 自检（默认配置全量）：生成 0.4s，全量 8 因子 2.8s；`[adv] unpublished-mutation identical True`；
  市值修订前后可见值正确切换；资金费率 7 日窗口 = 21 事件且因子等于手工均值；动量等于手工口径；
  解锁因子等于手工前向窗口比例；退市日后无价格/费率事件；`shortable` 在合约上线日翻转。
- 未写 `tests/`（由独立测试者负责），未改 `preprocess/evaluation/combine` 等其他模块文件。
