# 公开数据基线交接（data/ingest + archive，DeepSeek 实现）

面向独立测试者与协调者。范围：`data/archive.py`、`data/ingest.py`、`data/universe.py`、
`factors/__init__.py`、`preprocess/__init__.py`、`risk/__init__.py`、`main.py`、
`configs/real_binance.yaml`。不改 `tests/`，不改 `data/pit.py`、`data/schema.py`、
`evaluation/`、`combine/`、`backtest/`、`reports/`。

## 0. 一句话口径

用 **Binance USDT 线性永续自身日线 OHLCV + 该合约真实 funding** 做可核验基线；
标的池是 **2023-01-01 时点成立的流动性 30 合约固定 cohort**（含其后退市者，不补新人），
**不是**全市场动态 top100，**不是**现货收益配永续费率。市值/OI/解锁全部停用。

## 1. 数据来源（只用公开归档，校验必过）

- 合约日线：`https://data.binance.vision/data/futures/um/monthly/klines/{SYM}/1d/{SYM}-1d-YYYY-MM.zip`
- 资金费率：`https://data.binance.vision/data/futures/um/monthly/fundingRate/{SYM}/{SYM}-fundingRate-YYYY-MM.zip`
- 符号枚举：`https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?delimiter=/&prefix=data/futures/um/monthly/klines/&marker=...`
- 每个 zip 必须配对 `.CHECKSUM` 并校验 sha256；缺校验 = `ChecksumError`，不静默跳过。
- 限速 `min_interval≈0.12s`、指数退避重试（最多 4 次）、只请求固定 40 个月窗口。

## 2. 时间与执行口径（重要，测试请按此断言）

- 归档 `open_time D 00:00` 的 bar，其 `close_time = D 23:59:59.999`，标签 `date = D+1d 00:00`（bar_end）。
- `available_at = date`（= close_time + 1ms）。**为什么不是 date+1s**：`data/pit.py` 的
  `label_cutoff` 是午夜闭区间，`available_at = date + 1s` 会让该行在自己的决策标签上不可见，
  等于把信号整体后移一根 bar。因此发布延迟留在 bar_end 边界内，**用整根日线延迟保证
  “执行严格晚于可得时刻”**：`entry = open[T+2] = T+1d`，`execution_time = T+1d 00:00`。
  `open[T+1]` 与 `close[T]` 是同一瞬间，禁止当作可成交价。
- 资金费率 `date = calc_time`（真实 00/08/16 UTC），`available_at = calc_time`（结算即公开）；
  只保留 `funding_interval_hours == 8` 的事件，非 8h 区间直接剔除并计数（不做乘数折算，
  避免把“事件平均”口径改掉）。
- 退市：`delisting_date = 最后一根真实 bar 的 date`，只在之后剔除，**从不因“知道是最后一根”提前卖出**；
  末端结算按最后 close，另做零回收敏感性并记录无法精确复刻退市结算。
  实测 2 个末端提前结束（MATICUSDT、EOSUSDT，疑为改名/迁移），后继合约未纳入，按保守结算并记录。

## 3. 冻结 cohort 规则

1. 枚举完整 UM 月档目录（含已退市符号）。
2. 只保留标准 USDT 永续：`^[A-Z0-9]{2,20}USDT$`，排除 `1000*`/`1000000*`/`1M*` 乘数合约与稳定币标的。
3. 身份复用静态排除（不按未来价格算法优选）：`LUNAUSDT`（旧 LUNA/LUNC 与 Terra 2.0 共用 symbol）、
   `LUNA2USDT`（过渡 symbol），理由写入 cohort 文件。
4. 要求 2022-09/10/11/12 四个月 key 全在（≥90d 暖启动覆盖）；不假装满 90 天，缺则剔除。
5. 按 2022-12 真实 `quote_volume` 合计降序取 **top 30**；BTCUSDT 作基准额外纳入（若已在池内则不重复）。
6. 结果写 `data_store/real/frozen/cohort_2023.json` + sha256；运行期只读该文件，不重新选样。

实测：883 个标准 USDT 永续 → 147 个满足 4 个月覆盖 → 取 top30（n_eligible=139 通过 12 月成交额/交易日门槛）。
入选：BTC ETH DOGE BNB XRP LTC SOL AXS MASK MATIC APE LINK CHZ BNX FTM DYDX ETC ADA WAVES OCEAN
EOS DOT OP FIL REN BAND NEAR AVAX RLC GMT。

## 4. 冻结划分

- warmup：2022-09-01 ~ 2022-12-31（只用于因子/ADV/上市年龄，不进入任何指标）
- train 2023、validation 2024、OOS 2025；边界 purge/embargo 7 天；配置 hash 在首次看 2025 结果前落盘。

## 5. 模块接口

```python
# data/archive.py
class BinanceVisionArchive:
    def __init__(self, root: Path, min_interval=0.12, timeout=30, retries=4)
    def list_symbols(self, market="um", kind="klines", interval="1d") -> list[str]
    def list_months(self, symbol, market="um", kind="klines", interval="1d") -> list[str]
    def fetch(self, symbol, month, market="um", kind="klines") -> ArchiveFile  # 校验 sha256
def read_klines_zip(path) -> DataFrame   # 自动识别表头/毫秒/微秒
def read_funding_zip(path) -> DataFrame

# data/ingest.py
def select_liquidity_cohort(archive, start="2022-09", end="2022-12", top_n=30, ...) -> dict
def build_bundle(archive, cohort: dict, start="2022-09", end="2025-12") -> tuple[DataBundle, QualityReport]
def freeze_config(config: dict, out_dir: Path, refreeze=False) -> dict   # 写 config + sha256
def quality_frame(report) -> pd.DataFrame
```

`main.py` 新增：`data.source: binance`、`models.enabled`（默认全部，真实配置只跑 equal）、
`segments.mode: fixed`、`paths.reports_dir: reports/real_public`、`benchmark`（BTC 同期 + 等权 cohort）。

## 6. 停用项与替代

- 停用 `size_log_mcap`、`oi_mcap_change_7d`、`unlock_30d_ratio`（`factors.disabled` 显式列出，运行写入报告）。
- `market`/`unlocks` 为空表（schema 齐全、零行），不造值。
- 无市值 → size 中性化禁用；无 sector 历史映射 → sector 去均值禁用；仅 zscore + 截距。
- 风险模型移除 `size` 暴露，`diagnostics.dropped_factors=["size"]`。
- 币池按 30 日 ADV 排序，池名 `liq_adv_top30_frozen_usdt`，报告禁止称“市值 top100”。

## 7. 产物

`reports/real_public/`（不覆盖 `reports/output/`）：`report.html/md`、账本、
`data_quality.csv/json`、`missing_months.json`、`cohort.json`、`config_frozen.json`+sha256、
`benchmark.csv`、`segment_performance.csv/json`、`zero_recovery.json`、`NOTES.md`、`run.log`。

## 8. 实施结果（2026-11-27 实跑）

- 冻结 cohort：883 个标准 USDT 永续 → 147 个满足 2022-09~12 四个月覆盖 → 2022-12 成交额 top30；
  `LUNAUSDT`/`LUNA2USDT` 静态排除。cohort sha256 落盘，运行期只读。
- 下载：首轮 4,607 次请求、216 次缓存命中；重建时 2,343 次缓存命中/58 次请求。
  全部 ZIP 通过 `.CHECKSUM` sha256 校验；来源/时间/hash 见 `data_store/real/provenance.jsonl`。
- Bundle：30 符号、35,819 根日线、105,192 条 funding（仅 8h 区间）、2 个末端提前结束、
  1 个存在 >1 天缺口、0 条坏 OHLC、market/unlocks 为空表。
- 回测（2023-01-02~2025-12-31，1095 标签）：equal optimized 全样本 -40.1%（Sharpe -1.08，MDD -48.1%）；
  分段 train -10.3% / validation -14.1% / **OOS 2025 -20.0%（Sharpe -1.57）**；同期 BTC +432.5%。
- 敏感性：成本 ×2 → -46.1%；延迟 +1 根 → -37.1%；容量 10M → -24.9%。
- 零回收敏感性：最坏 -0.034 USD（约期末 NAV 6e-8），可忽略。
- 回归：`pytest -q tests` 53 passed；`main.py --config configs/smoke.yaml` 四模型合成链路正常（150 天×40 币）。

## 9. 报告修复与事实交接（2026-11-27 第二轮，未重跑回测）

### 10.1 本轮改了什么（仅报告/版本/审计，未改交易逻辑）

- `reports/__init__.py`：免责声明、模块说明按 `meta.data_source` 生成；真实运行不再出现
  “全部基于合成数据 / 未接入真实数据”；新增“数据与口径”章节（cohort 规则、停用因子、
  空表、执行假设、funding 缺口、已知风险）与“结果状态”横幅。
- `reports/__init__.py`：回测表明确标注“全样本”，OOS 单独用分段业绩表；
  场景章节区分全样本与 2025 OOS，并**显式标注 OOS 尚未计算**（不伪造）。
- `data/ingest.py`：`freeze_config` 支持版本化（`config_history.json` +
  `config_versions/`，旧 hash 永不覆盖；变更需显式 `allow_new_version`）。
- `data/ingest.py`：`build_bundle` 增加 `execution_audit` —— 实测 35,757 个 (bar, 执行日) 组合的
  执行 open 时间晚于 `available_at` 的最小间隔 = **24.0 小时**，`strictly_later=true`。
  报告只把它写成“研究观测假设”，不宣称实测发布延迟。
- `tools/rebuild_report.py`：不重跑回测的报告再生入口（`--no-recompute` 约 48s）。
  `tools/funding_gap.py`：非 8h funding 事件缺口审计。

### 10.2 事实（供裁决，勿直接引用为结论）

| 事项 | 事实 |
|---|---|
| 运行状态 | `invalidated_pending_funding_fix`；`reports/real_public/report.md` 顶部已置顶声明，旧 -20% OOS 不作为结论 |
| 非 8h funding 删除 | **2,877** 个事件、3 个合约：MASK 1,997/5,028（2025-06-07~2025-12-31，1h/4h）、BNX 779/2,998（2025-02-09~2025-06-19，4h）、SOL 101/3,729（2022-11-09~2022-11-18，2h/4h） |
| 现金流影响 | 这些时段账本**缺**资金费现金流（不是 0 费率）；缺口金额估计当前不可用（持仓索引时区不匹配，匹配数 0），不得说“影响为 0” |
| 零回收敏感性 | 只是“敞口×最后 close”估算，不是真实场景；`positions` CSV 实测为**权重**（`sum|pos|≈gross_leverage≈1.16`），金额计算错误；不得当最坏界限或“影响可忽略” |
| 2025 OOS 日数 | ledger 到 `2026-01-01`（对应 2025-12-31 bar），2025 切片 **366 行**；年化分母口径待复核 |
| 配置版本 | v1，`245c2748…c21b3d`，历史见 `data_store/real/frozen/config_history.json`；修复后重跑属**纠错验证**，不是全新未见 OOS |

### 10.3 下一步（等统一派发，本轮不动）

1. 保留**全部真实结算事件**（含 1h/2h/4h 区间）与原事件费率做现金流；funding 因子可另用
   归一化值，但**不得**缩放/删除现金流事件（`data/schema.py`、`backtest/helpers.py`、
   `backtest/engine.py` 必要调用点，默认 synthetic 兼容）。
2. 零回收改为真实场景重跑（权重→名义额换算、退市结算价假设），不再用敞口估算。
3. OOS 日数/年化口径统一（366 行问题）。
4. 合并 GLM/ZCode 审查清单后一次性修复，再重跑；旧结果保持 invalidated。

### 10.4 进程与外部产物

- 本轮无遗留后台进程：早期 rebuild 进程已自行以 `FileNotFoundError` 退出；
  观察到的 `pytest` 进程属于独立审查者，未干预。当前无本会话启动的 python 进程。
- ZCode 旧快照已由协调者收回（exit 0）；本会话未读取任何凭据，也未读取其审查文件内容。

## 10. 与裁决的差异与待确认项（首轮，保留）


1. **`available_at` 未加 1 秒**：`data/pit.py` 的截止是午夜闭区间，`date+1s` 会让该行在自己的决策标签
   不可见、等于把信号整体后移一根 bar（而 `pit.py` 不在本实现所有权内）。改为“bar_end 边界
   （close_time 23:59:59.999 → 00:00:00.000）+ 整根日线执行延迟（delay=2）”，
   满足“执行严格晚于可得时刻、无零秒成交”。若必须字面 +1s，需要改 `label_cutoff` 语义，请裁决。
2. `baseline_long_short` 是**无约束对照**（年化换手 61.6x、impact 302%），其成本不可成交，
   不能作为容量/收益结论；以 `optimized__equal` 为准。
3. `reports/__init__.py` 的“结论边界”原先硬编码为合成口径，对本目录输出错误声明；
   **已在第二轮修复**：按 `meta.data_source` 生成免责声明，本目录报告不再依赖 `NOTES.md` 覆写。
4. 未做（明确标注为未做）：OI（归档 `metrics` 未验证，维持停用）、市值/解锁、板块历史映射、
   盘中路径、真实盘口冲击校准、退市公告时点复刻、后继合约（POL/A）接续。
