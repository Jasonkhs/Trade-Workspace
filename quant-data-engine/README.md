# 个人量化交易系统 · 离线数据引擎

数据引擎为研究和历史回测提供统一的多资产小时行情，支持现货和 USDT 线性永续。实现依据为 Notion 的第 06–08 节和跨引擎数据契约。 [数据处理框架](https://app.notion.com/p/42728bf4c52f811faf21c8bf5dec45f1) · [跨引擎规格](https://app.notion.com/p/42c28bf4c52f81e4a018d51185e38380)

## 运行

在 PowerShell 中进入项目目录。项目运行需要 Python 3.12 或更新版本，运行时用标准库。

```powershell
cd D:\Work\Trade\quant-data-engine
```

`research.sqlite3` 已导入 2026-08-19 至 2026-08-26 UTC（右边界不含）的 BTC 和 ETH 现货、永续行情。以下命令读取四个产品，计算并保存风险快照。重复运行同一命令会返回相同快照 ID。输出中的 `effective_sample_size` 应为 48，`missing_ratio` 应为 0。

```powershell
py -3.12 -m data_engine --db research.sqlite3 risk --instruments OKX:spot:BTC-USDT OKX:perpetual:BTC-USDT-SWAP OKX:spot:ETH-USDT OKX:perpetual:ETH-USDT-SWAP --as-of 2026-08-26T00:01:00Z --published-at 2026-08-26T00:02:00Z --lookback 48 --min-coverage 1 --allow-estimated
```

若从空库重建，以下命令将四个本地归档切片写入 `research.sqlite3`。每个文件应写入 168 条。再次导入会计为重复。导入过程保留原文件。

```powershell
py -3.12 -m data_engine --db research.sqlite3 ingest-okx-archive ../okx_v1/data/2026-11-17/spot_1200d_1H/BTC-USDT_1H.csv --symbol BTC-USDT --market-type spot --start 2026-08-19T00:00:00Z --end 2026-08-26T00:00:00Z --delay-seconds 60
py -3.12 -m data_engine --db research.sqlite3 ingest-okx-archive ../okx_v1/data/2026-11-17/requested_1H/BTC-USDT-SWAP_1H.csv --symbol BTC-USDT-SWAP --market-type perpetual --start 2026-08-19T00:00:00Z --end 2026-08-26T00:00:00Z --delay-seconds 60
py -3.12 -m data_engine --db research.sqlite3 ingest-okx-archive ../okx_v1/data/2026-11-17/spot_1200d_1H/ETH-USDT_1H.csv --symbol ETH-USDT --market-type spot --start 2026-08-19T00:00:00Z --end 2026-08-26T00:00:00Z --delay-seconds 60
py -3.12 -m data_engine --db research.sqlite3 ingest-okx-archive ../okx_v1/data/2026-11-17/requested_1H/ETH-USDT-SWAP_1H.csv --symbol ETH-USDT-SWAP --market-type perpetual --start 2026-08-19T00:00:00Z --end 2026-08-26T00:00:00Z --delay-seconds 60
```

通用入口 `ingest` 接受每行一个对象的 JSONL。 `ingest-csv` 接受单序列 CSV 加一份 JSON 元数据。用 `py -3.12 -m data_engine --db research.sqlite3 <子命令> --help` 查看参数。 `quality` 查询导入问题。 `bars`、`replay`、`market`、`features` 和 `risk` 分别输出行情、发布事件、决策输入、特征和风险快照。

## 数据契约和时钟

- 每条输入包含 `kind`、`source_id`、`event_id`、`instrument_id`、`exchange`、`exchange_symbol`、`market_type`、`revision_seq`、`data_version`、`availability_basis`。 `instrument_id` 含产品类型及归档来源需要的生命周期标识。价格、数量、金额和费率用十进制字符串。字段校验详见 `data_engine/contracts.py`。
- `bar` 使用 `price_type`、`calendar_id`、`timeframe`、`open_time`、`close_time`、`is_final`、OHLC 四个价格和可空成交量。小时区间为左闭右开。来源给出最后一毫秒时，设置 `end_convention=inclusive_ms`。通用 CSV 的标识、证据等级和序列维度从元数据传入。行字段见 `data_engine/__main__.py` 的 `csv_bars`。
- `observed` 必须提供接收、入库、校验及可得时刻。 `estimated` 必须提供 `availability_model_version`。所有时刻都要带时区，入库时统一成 UTC。只用 `observed` 是默认决策读取策略。归档样本使用显式的「收盘后 60 秒」研究假设，并假设选中的归档 K 线已经收盘。原始接收日志和修订记录缺失，无法用它还原实际实时可见性。省略归档延迟时会保留原始数据并标记为 `unknown`，任何决策读取都排除它。调整归档时间模型时使用新的数据库。
- 行情先筛选已收盘、已通过校验、已到可得时间的版本，再选最新修订。 `get_instrument_specs` 和 `get_fee_schedules` 分别接收市场有效时间 `valid_at` 和决策已知时间 `known_at`，从有效且未撤销的规则中选择。资金费观测和结算分开导入；资金费归档若缺失结算时标记价格，需补齐来源证据后再作为完整结算事件导入。
- 快照会保存输入版本、内容哈希、发布证据和配置。行情快照按字段指定必需字段与最大年龄。缺失、陈旧或超过发布期限会输出 `NO_NEW_DECISION` 及原因。特征使用相邻收盘价计算一小时简单收益，缺口返回空值。风险使用所有产品共同有效的收益样本计算样本协方差，样本覆盖率不足时返回空矩阵。

## 验证范围

已验证固定切片与本地 672 条归档行情。风险样本覆盖 48/48 个小时。实录可得时点、真实产品规则与手续费覆盖、盘口逐事件回放、PME v1 适配和实盘一致性尚待验证或实现。当前多来源竞争由上游分配规范修订号。同一规范键上重复占用修订号会隔离并记录，来源优先级自动仲裁尚未实现。

```powershell
ruff check .
ruff format --check .
py -3.12 -m unittest discover -s tests -v
```
