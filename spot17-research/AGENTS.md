# spot17-research 工作边界（路线 C · C-P0 数据契约与小时面板）

## 当前阶段：`C-P0`（零 `M` 数据工程与契约建设，禁止计算收益）

- **声明**：历史仿真，非当年实录，不构成实盘可交易证明（`SIMULATION_ONLY`）。
- **物理隔离**：本目录与 `mf02-research/`（维持 `ARCHIVE_I05`、`M = 71`）、`okx_V5.0/`、`okx-v5-multifactor/` 完全物理隔离。
- **试验计数**：本阶段仅构建 17 币内层小时面板与 `F01-C` 草案，**不计算策略收益、不运行回测、不消耗任何试验计数（`M_C = 0`，MF 累计 `M` 保持 `71`）**。

## 绝对红线

1. **只读上游**：仅允许以只读方式读取 `D:\Work\Trade\mf02-research` 中已验收的内层白名单文件（`morning_inner_files.tsv`、`morning_inner_issues/issues.csv.gz`、`morning_trace_inner.json`、`protocol/MF-02/morning71.json` 及 67 个 `data/inner/minute/csv/<17币>/<2022-2025>.csv.gz`），严禁修改、覆盖或删除上游目录内任何文件。
2. **封存区禁碰**：严禁访问、读取或解密 `outer`、`buffer`、`forward`、`sealed` 分区；其余 54 个在内层无记录的标的彻底剔除，严禁补造。
3. **保留原值**：严禁删除零成交量分钟行，严禁前向或后向填充价格，严禁修改量价异常记录；未上市小时标 `unlisted` 且 OHLCV 为 `NULL`，不完整小时（如 `SUI-USDT` 首小时 50 分钟）标 `incomplete` 且不强行聚合 OHLCV。
4. **幸存者偏差与权限边界**：17 币源自 2026 现存名单回看，存在显著幸存者偏差；`strict_access = 0`，仅限 `SIMULATION_ONLY`；工作区内自签协议 JSON 不得作为自动化工具的放行依据，未来 `C-P1` 须经用户正式签发 `F01-C` 后方可启动。
5. **禁连账户**：严禁连接 OKX 实盘/Demo 账户、读取密钥、发单或发起任何网络请求。

## 验证命令（Windows PowerShell）

```powershell
Set-Location -LiteralPath 'D:\Work\Trade\spot17-research'
$env:PYTHONUTF8 = '1'
ruff check --no-cache .
ruff format --check --no-cache .
python -B -m pytest -q -p no:cacheprovider tests
python -B -m spot17.verify
```
