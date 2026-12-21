# OKX v1 单层合并计划与结果

日期：2026-11-18。用户指定直接整理 `D:\Work\Trade\okx_v1`。

| 原嵌套目录 | 合并后位置 | 处理 |
| --- | --- | --- |
| `strategies/`、`indicators/`、`monitoring/`、`backtest/`、`risk/`、`reports/`、`data/` | 项目根目录同名目录 | 直接合并，保持模块名与数据路径 |
| `config/` | 根 `config/` | 研究配置成为主配置；原纸面配置存入 `config/paper/` |
| `tests/` | 根 `tests/` | 与执行层测试合并，同一命令运行 |
| `execution/reconciliation.py`、公开行情客户端 | 根 `execution/` | 与现有执行层共同使用 |
| `execution/`、`storage/` 中其余同名旧模块 | 根执行和存储实现 | 现有实现承担交易职责，旧研究骨架保存在迁移备份中 |
| `env_config.py` | 项目根目录 | 只读取统一的根 `.env` |
| 研究文档 | `docs/` | 保留原说明供追溯 |

调整了执行模块、纸面交易配置、环境文件和验证脚本中的路径。结果：根 `tests/` 共 172 项通过；固定 600 根 BTC 1H 数据上，EMA 与因子策略的逐根回测列在 `1e-8` 内一致。未运行真实 OKX Demo 订单。
