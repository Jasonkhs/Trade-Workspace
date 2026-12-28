# spot17-research 工作边界（路线 C · 17 币无杠杆现货离线研究）

## 当前阶段：`C-P4A`（用户已正式签发 `F02-C`，一次性外层冻结批次验证单候选 `C05`，`M_C_outer: 0 -> 1/1`）
- **声明**：历史仿真，非当年实录，不构成实盘可交易证明（`SIMULATION_ONLY`）。
- **阶段历史**：
  - `C-P0`：17 币内层小时面板与契约（`M_C = 0`），已通过 Codex `rev4` 独立核验并固化快照 `eaf5c05`。
  - `C-P1`：按用户签发 `F01-C` 执行首轮两条基线 `C01`/`C02`（`M_C = 2/2`），已按 `ARCHIVE_C_P1_NO_PASSING_CANDIDATE` 归档，原始证据保留零改动。
  - `C-P2`：按用户签发 `F01-C-v2` 在 `strict_ex_ante` 下执行 `C03`/`C04`（累计 `M_C = 4/4`），已通过 Codex 7/7 独立审计按 `ARCHIVE_C_P2_NO_PASSING_CANDIDATE` 归档并固化快照 `c0c7c7b`。
  - `C-P3`：按用户签发 `F01-C-v3` 在 `strict_ex_ante` 下执行单候选周频 `C05`（累计 `M_C = 5/5`），已通过 Codex 8/8 无条件独立审计（`PASS_CANDIDATE_FOUND (winner = C05)`）并固化快照 `fa25ceb`。
  - `C-P4` 草案：经 Codex 三轮独立审计无条件通过 `v0.2.2` 并固化草案快照 `2246b5c`。
  - `C-P4A`：用户明确签发 `F02-C.json`（绑定 5 个冻结内层文件及 3 个冻结外层批次脚本 SHA-256），完成 RFC 3161 TSA 外部时间戳锚定后，执行唯一一次外层冻结批次（`M_C_outer = 1/1`），严禁修改 `strategies.py` / `backtest.py` 或依据外层结果二次调参重跑。
- **物理隔离**：本目录与 `mf02-research/`（维持 `ARCHIVE_I05`、`M = 71`）、`okx_V5.0/`、`okx-v5-multifactor/` 物理隔离，严禁修改上述上游目录中的任何文件。
- **只读数据范围**：
  - 内层已验区：`mf02-research/data/inner/minute/csv/<17项>/*.csv.gz` 与 `mf02-research/data/quality/` 清单（含 `morning_weekly.tsv`）及 `protocol/MF-02/morning71.json`。
  - `C-P4A` 授权一次性外层只读区（仅限 `F02-C.json` 签发且完成 `evidence/c_p4a/F02-C.tsr` 时间戳锚定后由 `spot17.run_cp4a` 读取）：仅限冻结 17 币在 `mf02-research/data/sealed/outer/minute/trade/` 下的 969 个周分片 `.m1` 文件。
- **绝对禁区**：严禁访问、枚举、读取或写入 `buffer`（`[2026-12-23, 2026-12-24)`）、`forward`、`custody` 及其余 54 个未入选封存标的。
- **零实盘 / 最小外联**：严禁触碰任何 OKX 账户、API 密钥或下单接口；除 RFC 3161 TSA 仅发送 `F02-C.json` 的 32 字节 SHA-256 哈希外，不发起其他网络请求。
- **数据契约底线**：
  1. 严格保留原始零量行与异常行，绝不删行、绝不前/后向填充、绝不改价；
  2. 仅 17 项内层有确认记录的加密现货进入面板，其余 54 项整项剔除；
  3. 外层冷启动严格从 `2025-11-21T00:00:00Z` 持 100% 现金起步，首个调仓周一为 `2025-11-24T00:00:00Z`，不继承内层账户状态；
  4. 所有文档与证据必须显著披露 2026 幸存者偏差与 `strict_access = 0`，Track A 通过仅构成申请 Track B 纸面实录资格，绝不构成实盘证明；
  5. 工作区内自签协议 JSON 绝不自动放行下一阶段，Track B 与任何新增预算均须用户另行明确签发。
