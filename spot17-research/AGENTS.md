# spot17-research 工作边界（路线 C · 17 币无杠杆现货离线研究）

## 当前阶段：`C-P3`（用户已签发 `F01-C-v3`，增量预注册单候选周频 `C05`，累计 `M_C: 4 -> 5`，零扫参）
- **声明**：历史仿真，非当年实录，不构成实盘可交易证明（`SIMULATION_ONLY`）。
- **阶段历史**：
  - `C-P0`：17 币内层小时面板与契约（`M_C = 0`），已通过 Codex `rev4` 独立核验并固化快照 `eaf5c05`。
  - `C-P1`：按用户签发 `F01-C` 执行首轮两条基线 `C01`/`C02`（`M_C = 2/2`），已按 `ARCHIVE_C_P1_NO_PASSING_CANDIDATE` 归档，原始证据保留零改动。
  - `C-P2`：按用户签发 `F01-C-v2` 在 `strict_ex_ante` 下执行 `C03`/`C04`（累计 `M_C = 4/4`），已通过 Codex 7/7 独立审计按 `ARCHIVE_C_P2_NO_PASSING_CANDIDATE` 归档并固化快照 `c0c7c7b`。
  - `C-P3`：用户明确批准选项 1+2（`F01-C-v3`），保留 `C-P0/C-P1/C-P2` 原件零改动，仅预注册 1 个周频低换手版 `C05`（累计 `M_C = 5/5`），并在累计 `N = 5` DSR 门禁下接受独立审计。
- **物理隔离**：本目录与 `mf02-research/`（维持 `ARCHIVE_I05`、`M = 71`）、`okx_V5.0/`、`okx-v5-multifactor/` 物理隔离，严禁修改上述上游目录中的任何文件。
- **只读数据范围**：仅允许按白名单读取 `mf02-research/data/inner/minute/csv/<17项>/*.csv.gz` 与 `mf02-research/data/quality/` 下的内层已验清单（`morning_inner_files.tsv`、`morning_inner_issues/issues.csv.gz`、`morning_trace_inner.json`）及 `protocol/MF-02/morning71.json`。
- **绝对禁区**：严禁访问、枚举、读取或写入 `outer`、`buffer`、`forward`、`sealed`、`custody` 及任何非内层文件。
- **零实盘/零联网**：严禁发起网络请求，严禁触碰任何 OKX 账户、API 密钥或下单接口。
- **数据契约底线**：
  1. 严格保留原始零量行与异常行，绝不删行、绝不前/后向填充、绝不改价；
  2. `BNB-USDT`（2022-12-21T03:00Z 起）与 `SUI-USDT`（2023-05-03T12:10Z 起，`12:00Z` 仅 50 根标记 `incomplete` 且 OHLCV 为空）上市前标记 `unlisted`，90 天完整预热前严禁纳入可投资池；
  3. 仅 17 项内层有确认记录的加密现货进入面板，其余 54 项内层为空标的整项剔除；
  4. 所有文档与证据必须显著披露 2026 幸存者偏差与 `strict_access = 0`；
  5. 工作区内自签协议 JSON 绝不自动放行下一阶段，任何新增试验预算须经用户明确签发。
