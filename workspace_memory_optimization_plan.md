# D:\Work\Trade 全项目内存节约审查与治理方案

> [!IMPORTANT]
> 本方案融合 **Antigravity 静态审查 + `trade-core` 只读实测剖析** 与 **Codex 独立只读审查**（覆盖 7 个现役工程 214 个非测试 Python 文件、4 个封存工程及外围工具）。全程严格只读，未修改工作区文件、未读取凭据、未联网访问交易所。

## 1. 核心结论与优先级总览

全工作区真正的内存失控风险集中在五类主矛盾，按投入产出比与风险紧迫度排序如下：

| 优先级 | 治理主题 | 涉及工程 | 核心收益 |
|---|---|---|---|
| **1 (P0)** | HTTP / ZIP / Gzip / 沙箱 / CSV 展宽资源硬上限 | `okx-api`、`crypto-factor-lab`、`FactorMining`、`Chain-of-Alpha` | 防止单次异常输入或失控公式直接打爆进程 OOM |
| **2 (P0/P1)** | 全档案拼接哈希、全历史快照扫描、全量备份读入 | `crypto-factor-lab`、`quant-data-engine`、`trade-core` | 消除与历史数据总量呈线性（甚至 2×）增长的纯冗余内存 |
| **3 (P1)** | 因子宽表、3D 组合栈、模块级无界缓存、多情景深复制 | `crypto-factor-lab`、`FactorMining`、`Chain-of-Alpha` | 解决研究管线规模化扩容下最主要的常态内存压力 |
| **4 (P1)** | 流式核算、回放检查点与有界状态 | `trade-core`（独立新版本）、`btc-pme` | 压缩 Python 重对象与历史状态驻留，同时 100% 保留精度与审计契约 |
| **5 (P0/P1)** | Windows 进程树预算与双指标回归门禁 | 全项目通用基线 | 防止多个单测合格的任务并发耗尽 16 GiB 宿主机内存 |

> [!WARNING]
> **封存与交付红线**
> - `okx_V5.0`、`mf02-research`、`spot17-research`、`okx-v5-multifactor` 处于归档/冻结态，**严禁修改原目录**，本方案中仅作反模式避坑记录。
> - `trade-core` 当前 186 文件交付清单经逐文件核验（抽检 152 个 Python/SQL 文件 SHA-256 152/152 一致），任何源码优化必须以**独立新版本/候选分支**推进，保留原件、清单与验收证据。

---

## 2. 实测基线与交叉审查纠偏

### 2.1 `trade-core` 实测基线（Antigravity 只读实测，Codex 复核口径）

对 `D:\Work\Trade\data\market_data.sqlite3`（B7 发布后 `7,933,952` 字节，总计 `32,990` 根 1H K 线）执行 B3 水位 17 的只读剖析（现货 `28,799` 根 + 永续 `168` 根 = `28,967` 根，有效决策点 `28,919`）：

| 阶段 | Python 堆当前 | Python 堆峰值 | Windows WorkingSet | Windows PrivateBytes |
|---|---:|---:|---:|---:|
| `baseline`（已预热导入） | 0.00 MiB | 0.00 MiB | 27.66 MiB | 17.88 MiB |
| 纯流式遍历 `reader.bars`（28,799 根） | — | < 1 MiB 净增 | — | — |
| `tuple(reader.bars(...))` | 35.77 MiB | 36.01 MiB | 109.66 MiB | 102.15 MiB |
| `history(raw_rows, ...)` | 36.12 MiB | 39.24 MiB | 113.98 MiB | 107.03 MiB |
| `evaluate(rows)` | 56.32 MiB | 56.56 MiB | 160.57 MiB | 155.37 MiB |
| `audit` 列表 + `fingerprint(audit)` | 63.98 MiB | **69.15 MiB** | **181.35 MiB** | **175.87 MiB** |

> [!NOTE]
> **口径修正**：以上数字可作为 `historical_precision()` 的初始实测基线，但不应简单外推为“数据库每增 1 MiB 内存增 24 MiB”，因为 WorkingSet 同时包含解释器常驻开销、pymalloc 碎片与 SQLite 原生缓存。

### 2.2 交叉审查关键纠偏（避免破坏契约或做低收益改动）

1. **`SimulationJournal._blocked()` 严禁直接改为 `EXISTS(kind='incident')`**：
   - [simulation.py](file:///d:/Work/Trade/trade-core/src/trade_core/adapters/storage/simulation.py#L335-L347) 的 `events()` 在写锁内同时校验前后哈希链、内容摘要、反序列化合法性与 `event.key == ref`。跳过该函数会破坏防篡改契约。
   - **修正**：拆出逐行流式校验迭代器，完整验完哈希链并仅累计 `has_incident`（先将 Python 辅助堆降至 `O(1)`）；远期再设计可验证检查点协议以消除累计 `O(N^2)` 扫描。
2. **SQLite `PRAGMA` 调参不作为首轮主战线**：
   - `cache_size=-32768` 为建议上限且按需分配；[connections.py](file:///d:/Work/Trade/trade-core/src/trade_core/adapters/storage/connections.py#L65-L114) 正式连接自动关闭，逐次 `shrink_memory` 收益有限；`temp_store=FILE` 涉及磁盘临时文件与隔离边界，且 [evidence.py](file:///d:/Work/Trade/trade-core/verification/evidence.py#L124-L137) 与 [runner.py](file:///d:/Work/Trade/trade-core/benchmarks/runner.py#L46-L51) 显式校验/记录 32768 KiB。应归入 M5 做对照实验。
3. **不建议全面将研究特征转为 `float32`**：
   - 降精度可能改变排名并列、分位数、IC、协方差、优化器约束与入库门槛，且 [research_run.py](file:///d:/Work/Trade/FactorMining/src/research_run.py#L105-L115) 将 `<f8` 字节纳入输入指纹。默认保持 `float64`，仅优先压缩布尔/掩码/分类列；任何局部 `float32` 须通过零差异准入实验（M6）。
4. **`FactorMining` 日志严禁直接改为无保护 `append`**：
   - [state.py](file:///d:/Work/Trade/FactorMining/src/state.py#L24-L89) 绑定了 checkpoint 重放、末轮去重与临时文件原子替换。应先做尾部块读（`recent_rounds`）与分块原子重写，再评估带崩溃恢复协议的追加写。
5. **`okx-api` 保留显式 UTF-8 解码并守住 `delivery_unknown` 语义**：
   - [client.py](file:///d:/Work/Trade/okx-api/src/okx_api/client.py#L28-L35) 显式 `.decode("utf-8")` 具有拒绝 UTF-16/UTF-32 的契约意义，直接传 `bytes` 给 `json.loads` 并非可靠节流点。
   - 修复 [transport.py](file:///d:/Work/Trade/okx-api/src/okx_api/transport.py#L193-L209) Gzip 解压炸弹时，因异常发生在请求发出之后，**必须设置 `delivery_unknown=request_sent`**，避免破坏写请求禁止重试与查单对账语义。
6. **`trade-core` 公共契约必须向后兼容**：
   - [hourly.py](file:///d:/Work/Trade/trade-core/src/trade_core/strategy/hourly.py#L53-L80) 的 `history()` 负责选版去重、冲突检查与排序，[features.py](file:///d:/Work/Trade/trade-core/src/trade_core/strategy/features.py#L73-L107) 的 EMA 每次从窗口起点重算（不能改成无限历史递推）。流式核算应作为新版本的**独立有序入口**新增，而非破坏原函数签名。

---

## 3. 全工作区内存隐患详单（按工程与严重度）

### 3.1 P0 — 缺失资源硬上限（单次异常输入即可 OOM）

| 工程 | 代码位置 | 根因与触发条件 | 治理措施 |
|---|---|---|---|
| `okx-api` | [transport.py](file:///d:/Work/Trade/okx-api/src/okx_api/transport.py#L193-L209) | 仅限制压缩响应 `<= 8 MiB`，随后直接 `gzip.decompress(raw)`，存在 Gzip 解压炸弹风险。 | 用 `zlib.decompressobj(16 + zlib.MAX_WBITS)` 分块解压，分别设压缩上限与累计解压上限（覆盖多成员 gzip/截断/损坏包），超限抛出 `TransportError(..., delivery_unknown=request_sent)`。 |
| `crypto-factor-lab` | [archive.py](file:///d:/Work/Trade/crypto-factor-lab/data/archive.py#L258-L268)<br>[archive.py](file:///d:/Work/Trade/crypto-factor-lab/data/archive.py#L414-L470) | HTTP 下载 `resp.read()` 无长度上限，默认最多 6 线程并发且批量留存 Future/异常对象；ZIP 解析（[L116-L195](file:///d:/Work/Trade/crypto-factor-lab/data/archive.py#L116-L195)）无解压字节与行数上限且部分文件重复读取。 | 增加响应体流式写盘+长度硬上限、分块哈希；限制在途任务 `<= 2×workers`；失败结果仅留错误摘要不留 traceback 引用；ZIP 解压加成员/字节/行数硬限。 |
| `FactorMining` | [sandbox.py](file:///d:/Work/Trade/FactorMining/src/sandbox.py#L68-L84)<br>[factor_engine.py](file:///d:/Work/Trade/FactorMining/src/factor_engine.py#L28-L37)<br>[import_crypto.py](file:///d:/Work/Trade/FactorMining/src/import_crypto.py#L101-L114) | `classic` 模式在主进程执行且 Windows 无 `SIGALRM` 直接跳过超时保护，执行前还深复制全部输入字段；ZIP 解析无解压上限。 | `classic` 模式改独立低权限子进程 + Windows Job Object 提交内存上限 + 父进程超时强杀 + 有限返回值（保留默认安全公式模式）；ZIP 解析补字节/行数上限。 |
| `Chain-of-Alpha` | [data.py](file:///d:/Work/Trade/Chain-of-Alpha/chainofalpha/data.py#L32-L41)<br>[data.py](file:///d:/Work/Trade/Chain-of-Alpha/chainofalpha/data.py#L147-L181) | CSV 整体读入后按 `(date, symbol)` 直接稠密 `unstack`，稀疏输入可触发巨大笛卡尔矩阵爆炸。 | 展宽前先按日期数 × 证券数 × 列数预估字节数，超出预算 fail-closed 拒绝；并先于展宽执行训练/测试日期裁切（[research.py](file:///d:/Work/Trade/Chain-of-Alpha/chainofalpha/research.py#L63-L84)）。 |

### 3.2 P1 — 规模化运行期高内存放大与持续驻留

#### A. `crypto-factor-lab`（研究端最大优化空间）

- **全归档字节拼接哈希**：[fingerprint.py](file:///d:/Work/Trade/crypto-factor-lab/tools/fingerprint.py#L41-L63) 将全部 ZIP 文件通过 `b"".join(...)` 拼接后再做 SHA-256（总大小 `S` 时峰值接近 `2S`）。→ **改为按排序逐文件 1 MiB 分块增量 `hasher.update()`**，保持原摘要协议。
- **模块级无界缓存**：[evaluation/\_\_init\_\_.py](file:///d:/Work/Trade/crypto-factor-lab/evaluation/__init__.py#L136-L186) 的 `_LABELS_CACHE`、`_INDEX_CACHE` 为模块级强引用无逐出机制；默认衰减评价生成 4 个期限标签；因子两两日相关矩阵（[L389-L425](file:///d:/Work/Trade/crypto-factor-lab/evaluation/__init__.py#L389-L425)）占 `O(dates × factors^2)`。→ **改为运行级有界缓存（带字节上限与结束清理）+ 相关性分块归约**。
- **多情景与主流程叠加驻留**：[scenarios.py](file:///d:/Work/Trade/crypto-factor-lab/backtest/scenarios.py#L104-L137) 三个压力情景各自深复制完整 `bundle` 并驻留全部回测输出；[main.py](file:///d:/Work/Trade/crypto-factor-lab/main.py#L495-L693) 同时保留原始/标准化因子、多模型结果与多份完整回测对象。→ **场景只隔离变动价格表、其余只读共享；情景结束即落盘明细（保住 [reports/\_\_init\_\_.py](file:///d:/Work/Trade/crypto-factor-lab/reports/__init__.py#L654-L679) CSV 产物），主流程仅保留汇总与产物索引**。
- **冗余面板与无用中间表**：
  - [backtest/helpers.py](file:///d:/Work/Trade/crypto-factor-lab/backtest/helpers.py#L138-L184) 初始化分配 11 张密集数组（5 `current` + 5 `panels` + `ADV`）。→ 价格按当期推进，成交额仅留 ADV 所需窗口。
  - [risk/\_\_init\_\_.py](file:///d:/Work/Trade/crypto-factor-lab/risk/__init__.py#L57-L84) 先拉全历史构造完整 pivot 再截 lookback，且 `_volume` 构造后未被消费；[L341-L385](file:///d:/Work/Trade/crypto-factor-lab/risk/__init__.py#L341-L385) 与 [optimize/\_\_init\_\_.py](file:///d:/Work/Trade/crypto-factor-lab/optimize/__init__.py#L66-L104) 重复分配 `N×N` 矩阵。→ 先筛窗口与可见版本，删无用宽表。
  - [data/pit.py](file:///d:/Work/Trade/crypto-factor-lab/data/pit.py#L322-L380) 按最大修订次数 × 全体币种建密集数组（单币高修订放大全局）。→ 改为按币种分组的有序版本游标。
  - [preprocess/\_\_init\_\_.py](file:///d:/Work/Trade/crypto-factor-lab/preprocess/__init__.py#L325-L387) 缓存无复用的逐日截面与模块级 `last_diagnostics`；[backtest/engine.py](file:///d:/Work/Trade/crypto-factor-lab/backtest/engine.py#L420-L422) 缓存了归因未使用的 `beta`，且 [L520-L532](file:///d:/Work/Trade/crypto-factor-lab/backtest/engine.py#L520-L532) 每日持仓先建 Python 字典列表再转表。→ 移除无用缓存、预分配数值数组。
  - [data/universe.py](file:///d:/Work/Trade/crypto-factor-lab/data/universe.py#L308-L325) 与 [engine.py](file:///d:/Work/Trade/crypto-factor-lab/backtest/engine.py#L126-L127) 多份审计长表/分组字典共存（**同时注意 [universe.py:141,168-173](file:///d:/Work/Trade/crypto-factor-lab/data/universe.py#L141-L173) 将期末 `sector` 复制给全历史的 PIT 隐患，重构时不得固化该复用**）。

#### B. `FactorMining`

- **组合计算三维数组峰值**：[backtest.py](file:///d:/Work/Trade/FactorMining/src/backtest.py#L270-L277) 通过 `np.stack` 构造完整 3D `(dates, symbols, factors)` 数组后再执行 `isfinite/where/nansum`（32 因子大规模场景可达数百 MiB–数 GiB）。→ **按日期分块归约，保持因子轴求和次序不变**。
- **多期限冗余预计算**：[backtest.py](file:///d:/Work/Trade/FactorMining/src/backtest.py#L70-L91) 为每个期限预计算收益与资金费宽表，实际第 182 行仅用主周期资金费。→ 资金费仅算主周期，衰减收益按需计算。
- **编排器生命周期重叠**：[orchestrator.py](file:///d:/Work/Trade/FactorMining/src/orchestrator.py#L114-L135) `_writing()` 的局部 `current` 跨 `yield` 驻留全流程；[L178-L255](file:///d:/Work/Trade/FactorMining/src/orchestrator.py#L178-L255) 全库面板、多窗口候选与重复计算共存；[L540-L555](file:///d:/Work/Trade/FactorMining/src/orchestrator.py#L540-L555) 终审阶段训练版与全量版面板重叠。→ 校验完即解除 `current` 引用；复用通过前缀校验的纯公式结果；多窗口仅保留最佳候选与统计量；终审前释放训练期面板。
- **全量字节指纹与日志重写**：[research_run.py](file:///d:/Work/Trade/FactorMining/src/research_run.py#L105-L115) `<f8` 全量 `tobytes()` 改为按行块增量更新；[state.py](file:///d:/Work/Trade/FactorMining/src/state.py#L80-L142) 改为尾部读取 `recent_rounds` 与分块原子重写；[import_crypto.py](file:///d:/Work/Trade/FactorMining/src/import_crypto.py#L260-L389) 改为分块比对与有界合并。

#### C. `trade-core`（独立新版本实施，不动现有 186 文件封存清单）

- **流式精度核算与 `needs_quote` 泄漏修复**：
  - 修复 [hourly.py](file:///d:/Work/Trade/trade-core/src/trade_core/strategy/hourly.py#L190-L194)：`needs_quote=True` 路径一直 `continue` 跳过 `pop(0)` 导致 `last/approx/exact` 无界增长。
  - 新增专用于有序已选版流的核算入口，搭配**逐字节等价的数组分帧增量 SHA-256**（`[` + `canonical(row_1)` + `,` + ... + `]`，无空格换行），消除 [research.py](file:///d:/Work/Trade/trade-core/src/trade_core/application/research.py#L28-L68) 的 `rows`/`signals`/`audit` 三重常驻；同步为 [continuity.py](file:///d:/Work/Trade/trade-core/src/trade_core/market_data/continuity.py#L53-L97) 增加逐段流式接口。
  - 独立验证器 [verification/research.py](file:///d:/Work/Trade/trade-core/verification/research.py#L13-L62)、[verification/market.py](file:///d:/Work/Trade/trade-core/verification/market.py#L148-L212)、[verification/pages.py](file:///d:/Work/Trade/trade-core/verification/pages.py#L27-L65) 各自独立实现有界窗口、按批次归并核验及页位图（保持独立算法隔离）。
- **回执流式验链**：[simulation.py](file:///d:/Work/Trade/trade-core/src/trade_core/adapters/storage/simulation.py#L146-L169) 拆出逐行哈希链校验器，保持防篡改语义并将辅助内存压至 `O(1)`。
- **备份、历史源与回放驻留**：
  - [recovery.py](file:///d:/Work/Trade/trade-core/src/trade_core/adapters/storage/recovery.py#L87-L192) 精确备份与复核用 `MASTER.read_bytes()` + `path.read_bytes()`（峰值 **2× 库大小**）→ 改为 1 MiB 分块复制与逐块比对。
  - [records.py](file:///d:/Work/Trade/trade-core/src/trade_core/adapters/history/records.py#L86-L118)、[source.py](file:///d:/Work/Trade/trade-core/src/trade_core/adapters/history/source.py#L45-L88)、[build.py](file:///d:/Work/Trade/trade-core/src/trade_core/adapters/storage/build.py#L139-L164) 提前常驻全部 `SourceBar` 与分页 → 改分页重读/受控两遍扫描。
  - [replay/exchange.py](file:///d:/Work/Trade/trade-core/src/trade_core/replay/exchange.py#L22-L73) 盘口快照与消耗映射持续累积、[strategy/training.py](file:///d:/Work/Trade/trade-core/src/trade_core/strategy/training.py#L70-L132) 与 [strategy/features.py](file:///d:/Work/Trade/trade-core/src/trade_core/strategy/features.py#L118-L168) 完整中间矩阵共存 → 分别做水位回收、规模预检与分块证据哈希。
  - P2：[exchanges/transport.py](file:///d:/Work/Trade/trade-core/src/trade_core/adapters/exchanges/transport.py#L97-L150) 未来新采集会话改为会话级缓存 `SSLContext`；SQLite `cache_size` / `temp_store` 在 M5 做对照基准测试。

#### D. `quant-data-engine`

- **取最新快照扫描全历史**：[analytics.py](file:///d:/Work/Trade/quant-data-engine/data_engine/analytics.py#L85-L108) 对 `market_field` 和 `bar` 两次调用无起始边界的 `visible()` 后仅取最新值。→ **改为 SQL 选版后直接取每 `(instrument, field)` 最新记录**（注意保留历史过期导致的 `stale` 状态，不得靠截断最近 N 小时误变成 `missing`）。
- **查询与 CLI 全量列表化**：[store.py](file:///d:/Work/Trade/quant-data-engine/data_engine/store.py#L188-L252) 增设 `iter_visible()` 与受控列过滤；[analytics.py](file:///d:/Work/Trade/quant-data-engine/data_engine/analytics.py#L161-L315) 分阶段构造协方差；[\_\_main\_\_.py](file:///d:/Work/Trade/quant-data-engine/data_engine/__main__.py#L145-L163) 将 CLI 的 `list(iter_market_events(...))` + `json.dumps` 改为流式 JSON 数组输出。

#### E. `Chain-of-Alpha` & `btc-pme`

- **`Chain-of-Alpha`**：
  - [metrics.py](file:///d:/Work/Trade/Chain-of-Alpha/chainofalpha/metrics.py#L23-L140) IC 与多样性按日期分块计算；[backtest.py](file:///d:/Work/Trade/Chain-of-Alpha/chainofalpha/backtest.py#L152-L219) 权重按块输出；[mining.py](file:///d:/Work/Trade/Chain-of-Alpha/chainofalpha/mining.py#L18-L114) 512 MiB 缓存上限纳入整作业预算并计入 [model.py](file:///d:/Work/Trade/Chain-of-Alpha/chainofalpha/model.py#L18-L59) 过滤复制与 LightGBM 原生数据集峰值。
  - 可跨工程复用的良好范式：[convert_qlib.py](file:///d:/Work/Trade/Chain-of-Alpha/chainofalpha/convert_qlib.py#L32-L213) 的单文件/总归档限额与按证券流式处理。
- **`btc-pme`**：
  - [ledger.py](file:///d:/Work/Trade/btc-pme/pme/ledger.py#L247-L461) 每次新增事件全量重建账本（峰值 `O(N)`、累计 `O(N^2)`）→ 引入可复算检查点，仅在迟到事件命中历史区间时局部重放。
  - [execution.py](file:///d:/Work/Trade/btc-pme/pme/execution.py#L257-L729) 分离活动订单与已终结幂等索引；[backtest.py](file:///d:/Work/Trade/btc-pme/pme/backtest.py#L142-L289) 在线归约最大暴露并拆出流式审计明细；[\_\_main\_\_.py](file:///d:/Work/Trade/btc-pme/pme/__main__.py#L18-L26) 避免将共享配置/账户反复展开再整包序列化。

#### F. 已封存工程反模式（只读记录，不动原目录）

- `okx_V5.0/v5/trading/continuation.py:107-124`：恢复时整文件读取 JSONL（新工程改逐行验链）。
- `mf02-research/p1/minute_store.py:184-248`、`archives.py:185`、`delivery.py:20`：1600 MB 解压上限、无界 `lru_cache(None)`、分片无字节预算、大库 `read_bytes()` 哈希。
- `spot17-research/spot17/panel.py:741-776`、`backtest.py:107-158`：Windows 8 进程 `spawn` + `list(pool.map)` 父进程全量聚合；Decimal/float 双表示长期共存。
- `okx-v5-multifactor/src/panel.py:65,141-148`：整体解压与期限维 `np.stack` 放大。

---

## 4. 全项目四层统一内存治理架构

各子工程保持物理隔离与零跨仓耦合，统一遵循相同的预算模型、编码规范与验收基线。

### 第一层：运行时与并行预算（参考宿主机 15.73 GiB RAM）

| 维度 | 推荐基线 |
|---|---|
| 全部并发研究作业总提交内存 | ≤ 8 GiB |
| 常规单研究任务 | ≤ 2 GiB |
| 大矩阵 / 模型训练单任务 | ≤ 4 GiB（独占调度） |
| 经典因子隔离沙箱子进程 | 512 MiB – 1 GiB（Windows Job Object 硬限） |
| 下载并发线程 / 在途队列 | 初始 2（实测上限 4）；在途任务 ≤ `2 × workers` |
| 数值库内部线程（BLAS/OpenMP） | 每 worker 固定 1（避免线程数×进程数雪崩并保持确定性） |

并行 worker 上限统一按预算反推（不足则排队或 fail-closed 拒绝）：

$$
W_{\max} = \left\lfloor \frac{B_{\mathrm{job}} - M_{\mathrm{parent}} - M_{\mathrm{queue}} - M_{\mathrm{reserve}}}{M_{\mathrm{worker,peak}}} \right\rfloor
$$

### 第二层：数据与对象生命周期规范

1. **流式 I/O 与哈希**：大文件复制、比对、哈希一律按 `1 MiB` 分块（优先 `hashlib.file_digest`）；归档/HTTP/ZIP 必须同时具备压缩体积、解压体积与行数三道硬限。
2. **消费分层**：数据库与数据加载接口显式区分「流式迭代」「仅统计/最新值」「受控全量物化」三种模式；对外需兼容全量返回的，另增低内存入口而不破坏现有契约。
3. **生命周期闭环**：严禁模块级无界缓存与无 `maxsize` 的 `lru_cache`；缓存必须声明所有者、字节上限、失效条件与任务结束清理动作；多情景回测按情景流式落盘明细，主流程只保留汇总与产物索引。
4. **不依赖玄学回收**：常规主路径不得依赖高频 `gc.collect()` 或强清 WorkingSet 来“掩盖”对象滞留。

### 第三层：数值精度与类型分级

| 类别 | 强制策略 |
|---|---|
| 资金、价格、数量、费用、结算、审计摘要 | 保持 `Decimal` / 定点整数 / `Fraction` |
| IC、截面排名、协方差、回归、组合优化 | 默认 `float64` |
| 已有明确模型契约（如 `Chain-of-Alpha` 模型输入） | 保持现有 `float32` |
| 资格掩码、缺失标记、板块/枚举 | 优先 `bool` / 紧凑整数 / `category` |
| 其他特征降精度 | 仅限 M6 独立实验，须满足排名、入选集合、方向、闸门、成交零差异 |

### 第四层：双指标测量基线与量化验收门槛

内存与性能必须分组测量（避免 `tracemalloc` 污染计时），冷启动 ≥ 5 次、热路径预热后 25 次，同步记录：Python `tracemalloc` 峰值、Windows `PrivateUsage` / `PeakPagefileUsage` / `WorkingSetSize`、完整子进程树提交峰值、NumPy/DataFrame 共享关系、SQLite 查询计划及 P95 延迟。

以下为首阶段**建议验收目标（尚未实测达成）**：

| 验收维度 | 量化目标 |
|---|---|
| `trade-core` `historical_precision()` Python 堆峰值 | `69.15 MiB` → **≤ 25 MiB** |
| 同调用 Windows WorkingSet 峰值 | `181.35 MiB` → **≤ 145 MiB**（同机同环境对比） |
| 流式计算扩容斜率 | 合成输入扩大 10×，Python 辅助堆增量 **≤ 8 MiB** |
| 大文件指纹/备份复制 | 1 GiB / 5 GiB 合成文件，额外 Python 堆 **≤ 16 MiB** |
| `FactorMining` 组合计算 | 32 因子合成场景，额外峰值降幅 **≥ 70%** |
| `crypto-factor-lab` 多情景回测 | 1 情景扩至 10 情景，峰值 **≤ 单情景的 1.5×** |
| 缓存长期稳定性 | 预热后连跑 20 轮同规模任务，私有内存净增 **≤ max(5%, 16 MiB)** |
| 常规延迟与正确性 | P95 延迟回退 **≤ 10%**；金额、决策、摘要、事件序与原有边界测试 **零差异** |
| 异常输入容错 | 超限可控失败、主进程存活、零僵尸子进程、零半发布产物 |

---

## 5. 分阶段实施路线（M0 – M6）

```mermaid
flowchart LR
    M0["M0: 测量工具与预算预检 (P0)"] --> M1["M1: Gzip/ZIP/沙箱/流式哈希 (P0)"]
    M1 --> M2["M2: 快照查询/CLI流式/缓存清理 (P1)"]
    M2 --> M3["M3: FactorMining分块与多情景落盘 (P1)"]
    M3 --> M4["M4: trade-core新版本流式化与独立验证 (P1)"]
    M4 --> M5["M5: 回放检查点与SQLite参数实验 (P1/P2)"]
    M5 --> M6["M6: 经独立验证的局部降精度 (P2)"]
```

| 阶段 | 核心交付内容 | 是否触碰封存工程 | 优先级 |
|---|---|---|---|
| **M0** | 落地只读内存压测脚本（Python 堆 + Windows 进程树 Private/WorkingSet）、CSV/矩阵容量预检、并发预算公式 | 否 | **P0** |
| **M1** | `okx-api` 分块解压防 Gzip 炸弹（保 `delivery_unknown`）；`crypto-factor-lab` 下载/ZIP 限额与 `fingerprint.py` 分块哈希；`FactorMining` 沙箱进程隔离 + Job Object 限额 | 否 | **P0** |
| **M2** | `quant-data-engine` 最新快照 SQL 优化（保 `stale` 语义）与 CLI 流式输出；`crypto-factor-lab` 有界缓存与无用 `_volume`/`beta`/截面清理；`Chain-of-Alpha` 展宽前日期裁切 | 否 | **P1** |
| **M3** | `FactorMining` 3D 组合分块、`_writing()` 引用释放与 `state.py` 尾部读/分块重写；`crypto-factor-lab` 多情景只读共享 `bundle` 与分阶段明细落盘 | 否 | **P1** |
| **M4** | 在独立新版本推进 `trade-core`：`needs_quote` 泄漏修复、有序流式核算 + 增量数组 SHA-256、`simulation.py` 流式验链、`recovery.py` 分块复制与独立验证器升级 | 独立新版本（保旧 186 清单） | **P1** |
| **M5** | `btc-pme` / `trade-core` 回放检查点与活动订单分离；SQLite `cache_size` / `temp_store` 多组对照基准 | 独立新版本 | **P1/P2** |
| **M6** | 仅在完整门禁验证通过后推进局部 `float32` 或其余 P2 微优化 | 否 | **P2** |

**推荐先启动 M0 → M3**：先封死全项目最危险的 OOM 缺口并消除最显著的研究管线常态内存放大，不依赖金融数值降精度，也不触碰 `trade-core` 现有交付清单与四个归档工程。
