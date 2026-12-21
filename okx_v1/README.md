# OKX v1

本目录是单层的交易研究与 Demo 执行项目。策略、指标、监控、回测、风控和执行模块都直接位于项目根目录；不再需要 `okx_quant_v2_refactor/` 中间目录。当前策略研究结果未达到实盘准入标准，Demo 私有接口和真实模拟单仍需验收。

## 目录

| 目录 | 用途 |
| --- | --- |
| `strategies/` | EMA、因子及 Ahr999 策略信号 |
| `indicators/` | 独立指标计算 |
| `monitoring/` | 行情、仓位、风控监控及通知 |
| `backtest/` | 数据下载、回测、绩效计算与结果 |
| `data/` | 历史行情与研究输出 |
| `risk/` | 仓位与风险限制 |
| `execution/` | OKX 只读观察、Demo 订单与预检 |
| `storage/` | SQLite 交易状态与账本 |
| `bot/` | 无网络的纸面交易入口 |
| `config/` | 研究和执行配置；`config/paper/` 保留原纸面交易配置 |
| `tests/` | 所有模块测试及固定回测基线 |
| `docs/` | 原研究文档与方法说明 |

## 安装与运行

```powershell
cd D:\Work\Trade\okx_v1
py -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
Copy-Item .env.example .env
py run.py backtest --strategy ema
py run.py paper --strategy ema --json
```

`run.py` 还支持 `download`、`observe`、`demo`。`download` 访问公开行情接口；`observe` 只读轮询；`demo` 可能提交模拟盘订单，需要独立 Demo API Key。以上命令从本目录运行，交易参数读取 `config/` 下的 YAML，根 `config.yaml` 仅记录入口路径。

真实密钥放本地 `.env` 或 `.env.demo`，不纳入项目副本。实盘写入开关保持关闭。`run.py` 没有实盘入口。

## 验证

```powershell
py -B -m pytest -q tests
py -B verify_equivalence.py
```

单层合并后，172 项测试通过。`verify_equivalence.py` 用 `tests/fixtures/` 中固定的 600 根 BTC 1H 基线，对比 EMA 与因子策略的信号和逐根回测结果，容差为 `1e-8`；结果写入 `backtest/results/equivalence.json`。如保有原项目副本，可用 `--original <目录>` 做动态对比。

## 版本变更

- **v1 · 2026-11-18**：将原研究层合并到项目根目录；保留根执行层实现，将原研究层缺少的 `execution/reconciliation.py` 与公开行情客户端并入；配置集中在 `config/`，测试集中在 `tests/`。移除中间目录后，离线测试和固定样本回测对比通过。

详细风险见 [ISSUES.md](ISSUES.md)，迁移记录见 [CHANGELOG-refactor.md](CHANGELOG-refactor.md)。原研究方法说明保存在 [docs/RESEARCH_METHOD.md](docs/RESEARCH_METHOD.md)。
