# crypto-factor-lab —— 加密货币截面多因子研究系统（合成数据研究框架）

## 小时级实验纸面交易（2026-12-03）

从 `okx_V4` 根目录执行 `python run.py paper-hourly`，或直接运行
`python factor_research/hourly_paper.py --run-dir <绝对目录>`。仅使用 OKX 公开
行情，无凭据、无交易订单。首次拉取约 40 日已确认小时 K 线；每 60 秒更新报价、
持仓、现金和权益；新小时 K 线完成后调仓。默认五个 USDT 永续、起始 10,000 USDT，
最高分 10% 多头、最低分 10% 空头。采用原研究中五个可用因子的小时窗口改造；
这是新实验，不沿用日频策略的绩效结论。

运行目录的 `paper.sqlite3` 是完整记录，`candles.csv`、`funding_history.csv`、
`quotes.csv`、`signals.csv`、`events.csv`、`snapshots.csv`、`errors.csv` 为导出，
`status.json` 汇总当前利润、费用、资金费与持仓，并在运行 12 小时后记录
`checkpoint_12h`。创建运行目录中的 `STOP` 文件即可在下一轮停止；进程不会在
12 小时检查点自动结束。当前会话已启动的运行目录为
`factor_research/reports/hourly_paper/live_261203/`，其日志为 `runner.stdout.log` 和
`runner.stderr.log`。

独立历史回放：

```powershell
python factor_research/hourly_replay.py factor_research/reports/hourly_paper/live_261203/paper.sqlite3 factor_research/reports/hourly_replay/live_120h --hours 120
```

V4.1 先在收盘后加估算可得时间与模拟到达延迟，再使用不早于该到达时刻的下一可用小时开盘模拟成交（见 [V4.1 离线集成说明](../docs/V4.1.md)），按固定 1bp 半边价差、
5bp 滑点、5bp 手续费和已知结算资金费记账。没有历史盘口和冲击数据，不代表真实
可成交收益。纸面运行按实时买一卖一价模拟成交，并按每边 5bp 滑点、5bp 手续费计费。
系统断线期间的资金费按恢复观察时的报价近似，详见 `events.csv` 的事件与观察时间。

> V4 说明：本目录由独立的 `crypto-factor-lab` 复制而来，通过父目录的
> `run.py research` 启动。下文保留初始合成数据阶段的工程说明；当前公开数据有效
> 基线为 `configs/real_binance_v3.yaml` 与 `reports/real_public_v3/`。2025 年结果
> 为收益 -14.38%、Sharpe -1.32、最大回撤 17.30%，盈利门槛未通过；该结果是
> 已见样本外后的纠错复核，不能当作全新样本外验证。研究程序不接交易订单。

基于《加密货币多因子量化体系 完整流程文件》的 0–7 模块实现：数据(PIT) →
因子库 → 预处理 → 单因子评估(FDR/增量IC) → 四模型合成 → 风险/优化 →
回测（成本/费率/强平/退市）→ 一键 HTML/Markdown 报告。

> **结论边界（必读）**：下述默认合成数据流程只验证工程正确性
> （PIT、记账、约束、统计口径），不能证明策略盈利或因子有效。
> 公开真实数据归档已接入，但 v3 纠错复核未通过盈利门槛，且并非新的未见样本；
> 实盘执行（滑点、费率、对手方、强平）未经验证。不构成投资建议。

## 环境（Python 3.12）

- 验收环境：Windows + Python 3.12.8；`pyproject.toml` 声明 `requires-python = ">=3.12"`。
- 源码需求为 Python 3.10+，但本次只在 3.12 实跑验收，**未在 3.10/3.11 验证，不宣称兼容**。
- `requirements.txt` 为最小运行依赖；`requirements-lock.txt` 是本次验收 `.venv` 的
  `pip freeze`（含传递依赖版本与生成元信息），用于精确复现。
- `.venv/` 已在 `.gitignore` 中，不进入版本管理。

## 运行（PowerShell，从项目根目录）

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
# 如需完全复现本次验收环境（含传递依赖精确版本）：
# .\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt

.\.venv\Scripts\python.exe -m pytest -q tests                    # 全部测试
.\.venv\Scripts\python.exe main.py --config configs/default.yaml # 默认验收运行
.\.venv\Scripts\python.exe main.py --config configs/smoke.yaml   # 冒烟（不替代验收）
```

产物写入 `reports\output\`（smoke 为 `reports\output_smoke\`）：
`report.html`（自包含）、`report.md`、`data\*.csv|json`
（IC/FDR/相关性/增量IC/模型比较/分段指标/场景对照/逐回测 ledger/positions/
trades/attribution/resolved_config/meta(seed+依赖版本)/model_diagnostics）、
`figures\*.png`。

## 研究设定（默认）

- 币池：市值前 100、ADV>500 万美元、剔除稳定币/包装币/上市<90 天，
  逐调仓日 PIT 重算，**保留已退市币**（避免幸存者偏差）。
- 频率：日频计算、周频（7 日）调仓；UTC 日线 `date` 为已完成 bar_end 决策标签，
  信号 T 用 `close[T]`，执行用下一标签 `open[T+1]`（执行延迟入标签成熟时间）。
- 标签：未来 7 日 `open[T+1] → open[T+8]` 截面超额收益；显式
  `entry_time/label_end/available_at`；**提前结算仅限真实退市且事件≤计划退出日**。
- 组合形态：多空市场中性（美元+Beta 中性）优先，`long_hedged`/`long_only`
  备选；单币 5%、板块 ±10%、杠杆 ≤1.5、参与率约束、换手上限。

## 因子（8 个起步因子，注册表可插拔）

| 因子 | 方向 | 口径 |
| --- | --- | --- |
| momentum_30d | +1 | `close[t-3]/close[t-30]-1`（剔除最近 3 日） |
| reversal_3d | -1 | `close[t]/close[t-3]-1` |
| size_log_mcap | -1 | `log(流通市值)`（最近已发布值；豁免自市值中性化） |
| max_30d | -1 | 近 30 日最大单日涨幅 |
| amihud_illiq_30d | +1 | `mean(|r|/volume_usd)×1e9` |
| funding_rate_7d | -1 | 近 7 日 8h 资金费率均值（21 个事件） |
| oi_mcap_change_7d | +1 | OI/市值 的 7 日变化 |
| unlock_30d_ratio | -1 | (T,T+30] 已公布解锁量/流通量 |

方向仅在 preprocess 统一乘一次（读注册表，yaml 可覆盖），不因评估表现翻转。

## 合成与回测口径

- 预处理：缩尾(1%/99%) → 缺失填 0（覆盖表记录原始可用性）→ log 市值+板块
  中性化（币数<80 降级仅市值）→ Z-score。
- 评估：RankIC + Newey-West HAC t（重叠标签）、3/5 分层**不重叠**净值、
  IC 衰减(1/3/7/14)、换手、牛熊震荡与市值三分位稳定性、增量正交 IC、
  BH-FDR 与 |t|>3 硬门槛。
- 合成四模型：equal / 90 期**已成熟** ICIR / WLS(√市值)+Ridge
  Fama-MacBeth+EWMA / LightGBM 滚动训练（默认3折日期分组 Purged K-Fold + Embargo 验证，原生
  `pred_contrib` TreeSHAP）；训练只用 `available_at <= date` 且
  `label_end + embargo <= date` 的成熟标签；**历史不足时明确降级 equal
  并打 degraded 标记，绝不伪造 ML 结果**。
  `combine.lightgbm.cv_folds` 可配置为≥2；每折保存样本数、时间范围和真实折外IC。
  CV仅评估当前可得历史，最终模型重新用全部合格成熟标签训练，不将折外结果当实盘样本外收益。
- 回测成本口径：单边手续费+滑点（默认各 5bp，可配）；冲击成本按
  **参与率的 sqrt 幂（impact_exponent=0.5）**，即总冲击成本随参与率约
  1.5 次幂——与原流程文件 Almgren-Chriss 思路一致；资金费率按 8 小时
  事件结算（3 次/日）计入收益；强平用 high/low 对持仓不利方向检验，
  净值≤0 终止不复活；退市以回收价结算进账本。
- 场景敏感性：成本×2、执行延迟+1、币池缩小、多资金容量曲线、
  **类比冲击压力情景**（参数化 shock，非 2020-03/2021-05/2022-05/2022-11
  历史真实回放）——全部为**真实重跑**，不做指标缩放。

## 目录

```
data/ factors/ preprocess/ evaluation/ combine/ risk/ optimize/ backtest/
reports/ configs/ tests/ main.py
```

模块设计与接口契约见 `.agentdocs/architecture.md`；分层交接说明见
`.agentdocs/data-handoff.md`（数据/因子）、`.agentdocs/research-handoff.md`
（预处理/评估/合成）、`.agentdocs/execution-handoff.md`（风险/优化/回测）、
`.agentdocs/reports-handoff.md`（报告/入口/配置）。

## 免责

本项目仅为方法论与工程验证，不构成投资建议；加密货币衍生品杠杆风险极高。
