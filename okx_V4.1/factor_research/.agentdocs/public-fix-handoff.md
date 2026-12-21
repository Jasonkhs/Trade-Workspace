# 修复接口交接（v2 纠错复核）

状态：旧运行 `reports/real_public` 保持 `invalidated_pending_funding_fix`，已复制到
`reports/real_public_v1_invalidated`；新运行写 `reports/real_public_v2`。v2 是**修 bug 复核**，
OOS 已见，禁止参数优化、禁止翻转因子方向。

## 1. 资金费：保留全部真实结算事件

- `derivs` 每行 = 一个真实结算事件；`funding_rate_8h` 保留**该事件原始费率**（现金流口径）。
- 新增可选列：`funding_interval_hours`（1/2/4/8）、`rate_per_8h = 原始费率 × 8 / interval`
  （4h 事件 ×2；**仅供因子归一**，不用于现金流）。
- `backtest/helpers._funding_matrix` 仍按日 `sum(funding_rate_8h)` → 任意 interval 的总现金流正确。
- `factors/context._derivs_daily` 优先用 `rate_per_8h` 求均值（因子），现金流仍用原值。
- 质量报告新增：`funding_audit`（raw 事件数 vs ingested 数、逐日费率总额差异）、
  `funding_missing_days`（首末事件之间无事件的日期，告警，不当 0 费率解释）。

## 2. 退市/断档结算

- `meta.delisting_date = 最后一根真实 bar 的 date`；引擎只在**次日价格缺失**时结算，
  不存在“知道末 bar 提前卖出”。
- 新增 `backtest.delist_recovery: last_close | zero`；`zero` 场景与 base 使用**相同信号与成本**，
  结算价 0、记录 `delist_settlements`（含 units、last_close、recovery_mode、realized_pnl）。
- 断档/单位跳变：相邻 bar 间隔 > `max_gap_days`(默认 1) 视为断档，切分 segment；
  旧 segment 以最后 close 结算（保守，不把跳变当收益），新 segment 作为新上市（重新满足 90 天）。
  质量报告记录 `segment_breaks` 与 `unit_jump_suspected`（跨 gap 价格比 > 2 或 < 0.5）。

## 3. 业绩区间与年化

- 统一“bar 所属收益日”：`r(T) = nav(T)/nav(T-1) - 1` 的持有区间是 `(T-1, T]`。
- 分段用 **returns** 切片，并保留段前一个 NAV 作锚点：
  train = `T_end <= 2024-01-01`；validation = `2024-01-02..2025-01-01`；
  OOS = `2025-01-02..2026-01-01` → **恰好 365 个日收益**（2025 全年）。
- 指标：`ann_vol = std(daily)*sqrt(365)`；`sharpe = mean(daily)/std(daily)*sqrt(365)`；
  `annualized_return = (1+total)^(365/n_days)-1` 另列；不再用 `ann_return/vol` 冒充 Sharpe。

## 4. 执行时点

- `available_at = bar_end`；执行 `open[T+delay]`。`execution_audit` 逐 bar 实查
  （bar_open_time 与 available_at 的差），`strictly_later` 必须由 audit 决定。
- 若配置 `execution_delay_days < 2`（同刻成交），`build_bundle` 直接拒绝。

## 5. 配置与产物

- `configs/real_binance_v2.yaml`（v2）：`run_status=fix_revalidation`、
  `run_mode=revalidation_after_funding_fix`、`reports_dir=reports/real_public_v2`、
  模型仅 `equal`；场景仅 base + `cost_x2` + `delay_plus_1` + `zero_recovery` + BTC 基准。
- `freeze_config(allow_new_version=True)` 保留 v1 hash，写入 `config_history.json` 与
  `config_versions/`；不得覆盖历史。
- 报告新增：funding audit、zero-recovery settlement 与 OOS 差额、分段收益表（365 日）、
  数据/代码 hash、以及“OOS 已见，本次为纠错复核”声明。

## 6. 测试者接口（可直接写用例）

### 6.1 资金费（保留全部事件）

```python
from data.ingest import build_bundle

bundle, quality = build_bundle(
    archive,
    cohort,
    start="2022-09",
    end="2025-12",
    execution_delay_days=2,
    max_gap_days=1,
)
# bundle.derivs 列：date, symbol, funding_rate_8h, open_interest_usd,
#                   available_at, funding_interval_hours, rate_per_8h
# funding_rate_8h = 该事件原始费率（现金流口径，不缩放）
# rate_per_8h     = 原始费率 * interval / 8（仅因子归一）
quality.checks["funding_audit"][symbol] == {
    "raw_events",
    "ingested_events",
    "dropped_duplicates",
    "max_day_total_diff",
    "n_days",
    "missing_days",
    "n_missing_days",
    "interval_counts",  # {"8.0": n, "4.0": n, ...}
}
```

- 断言 1：4h 事件不得被删除；`ingested_events == raw_events - dropped_duplicates`。
- 断言 2：逐日现金流总额 `sum(funding_rate_8h)` 与 raw 一致（`max_day_total_diff == 0`）。
- 断言 3：`missing_days` 非空时 `n_missing_days > 0`，且报告/质量里不得当 0 费率。
- 事件唯一键是 `(date, symbol)`，`date` 为**精确 calc_time**；若 fixture 把同日 4h 事件写成同一
  timestamp，会被当作重复修订而合并（这是 fixture 问题，不是过滤器）。

### 6.2 退市/断档与 zero 场景

```python
from backtest import run_backtest

cfg_zero = copy.deepcopy(cfg)
cfg_zero["backtest"]["delist_recovery"] = "zero"  # 默认 "last_close"
bt = run_backtest(loader, scores, cfg_zero, "optimized")
bt["diagnostics"]["delist_settlements"]  # 每笔：
# date, symbol, units, last_close, price, recovery_mode, cost_usd, settlement_pnl_usd
```

- `settlement_pnl_usd = units * (price - last_close)`；`zero` 时 `price=0`，
  空头为**正**收益（不要再称 worst / signed notional）。
- 结算发生在**末根 bar 的下一日价格缺失时**（`delist_date <= day`），不存在提前退出。
- 断档：相邻 bar 间隔 > `max_gap_days` 时切 segment；旧 segment 以 `delisting_date=seg_end`
  结算，新 segment 视为新上市（重新满足 90 天）。质量 `checks["segment_breaks"]` 记录
  `symbol/segment_end/next_start/price_ratio/unit_jump_suspected`。

### 6.3 分段收益接口（唯一口径）

```python
from backtest.metrics import segment_performance

table = segment_performance(
    nav,
    {
        "train": ("2023-01-02", "2023-12-31"),  # bar 区间（含首尾）
        "validation": ("2024-01-01", "2024-12-31"),
        "oos": ("2025-01-01", "2025-12-31"),
    },
)
# 列：total_return, annualized_return, vol, sharpe, max_drawdown, n_returns, start_anchor
```

- 切片：`r = nav.pct_change()`，取 `r.index > bar_start` 且 `r.index <= bar_end + 1 day`；
  段前锚点 = `nav[<= bar_start]` 的最后一个点，因此不会漏掉段内首日收益。
- 2025 OOS 的 bar 区间是 `2025-01-01..2025-12-31`，对应收益日 `2025-01-02..2026-01-01`，
  `n_returns == 365`；2024 为 **366**。不再用“边界 + 偏移”混算，避免把 2025-01-01 的收益
  （属于 2024-12-31 bar）计入 2025。
- `vol = std(daily, ddof=0) * sqrt(365)`；
  `sharpe = mean(daily)/std(daily) * sqrt(365)`（不再用 ann_return/vol）；
  `annualized_return = (1+total)^(365/n_returns) - 1`，与 Sharpe 分开列。

### 6.4 执行时点

```python
quality.checks["execution_audit"]["strictly_later"] is True  # 由逐 bar 实查决定
# delay=1 → build_bundle 直接 ValueError；只有 delay>=2 才允许构建
```

### 6.5 归档异常（2026-11-27 抽样核实）

抽样核对 `MATICUSDT/EOSUSDT/FTMUSDT/BNXUSDT/BTCUSDT` 的真实 ZIP 与目录后确认两类异常：

1. **零成交额尾部**：退市/改名后归档仍输出 `quote_volume=0`、`close` 恒定的 bar。
   实测 `BNX` 289 天、`FTM` 359 天、`WAVES` 568 天、`OCEAN` 554 天、`REN` 393 天、`MATIC` 7 天
   （价格已截断到最后一根 `volume>0` 的 bar，`price_last` 记录在审计里）。
2. **端点后资金费占位**：价格结束后归档仍输出常数资金费（`0.0001`）：
   `MATIC` 1445 条（价格止 2024-09-05，资金费到 2025-12-31）、`EOS` 669、`FTM` 488、`BNX` 554。
   事件**保留**在 bundle 中（不删真实结算），但 `funding_audit[symbol]` 标记
   `n_after_price_end`/`tail_constant_placeholder`；价格结束后组合无持仓，不影响现金流。

每个 symbol 的 `funding_audit` 还含 `series_sha256`（由该 symbol 自身费率序列计算）与 `first_path`，
可与 `BTCUSDT` 对比证明**未跨 symbol 复用**。

### 6.6 v2 产物补充

- `data/scenarios_oos.csv`：base / cost_x2 / delay_plus_1 / zero_recovery 的 2025 OOS（各 365）。
- `segment_performance.csv`：strategy 与 BTC 的 2023/2024/2025（364/366/365 个日收益）。
- `run_fingerprint.json`：config/cohort/frozen-config/provenance/code/data 的 sha256 与合并指纹。
- `funding_audit.json`：逐 symbol 事件数、区间分布、缺失日、价格/资金费端点与占位标记。

### 6.7 P1 核查：零成交 bar 与断档（2026-11-27，v2 trades 实证）

用 v2 已保存 trades/positions 关联 bundle 的 `volume_usd` 后确认**确有影响**：

- 7 笔“零成交成交记录”全部是 `reason=delist_settlement` 的结算行（日期=末根 bar 次日，
  无价格行），**不是市场成交**；但它们发生在 zero-volume 尾段，说明结算价依赖最后 close。
- **21 个持仓行落在零成交/无价格 bar**：全部是 `BNXUSDT` 2023-02-02~02-22 的断档跨段——
  旧实现用“最终 meta 版本”的 delisting_date，导致断档前一段从未结算，仓位以陈旧价穿越 21 天，
  且这期间仍按陈旧价格计资金费（P1：假成交/假资金费）。
- 因此 v2 结果作废，需要 **v3**：改为 PIT 逐日退市面板、零成交 bar 禁止开/平仓
  （`zero_volume_blocked` 记录）、无价格日不计资金费。

v3 复核口径（已实现）：
- `backtest/helpers._panels` 用 `meta_panel` 逐日取可见 `delisting_date`（断档段可结算）；
- `engine` 在 `volume<=0 且 open 有限` 时把目标权重拉回当前权重，阻断开/平仓；
- 结算仍发生在“末根 bar 次日缺价”时；无 close 的 symbol 当日资金费按 0 计（记录而非假装支付）。
- 验证断言：v3 trades 中 `reason!=delist_settlement` 且 `volume<=0` 的成交数 = **0**；
  positions 中零成交/无价格的持仓行 = **0**；BNX 断档在 2023-02-02 产生结算记录。

