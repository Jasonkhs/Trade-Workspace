# 重构记录

## 2026-11-18 — v3 离线等价整理

- 从 `okx_v1` 复制为独立 `okx_v3`；原目录保持不变。仅清理静态检查发现的无用导入、局部命名、lambda 赋值和同一行多语句；保留 `add_factor_columns` 的既有位置参数接口。
- 新增 `AGENTS.md` 与 `.agentdocs/index.md`，明确三模型的预期分工和七种开发职责。实际执行中 GLM 完成文档工作；GPT 子代理调用返回 403，DeepSeek 无可用入口及密钥，代码整理由主代理完成，未将两者标记为已执行。
- 验证：`python -m ruff check .` 通过；`python -m pytest -q tests` 为 **172 passed**；`python verify_equivalence.py` 中 EMA、factor 的 600 根固定样本逐列结果均在 `1e-8` 内一致。
- 未执行真实或 Demo 订单，原有 `ISSUES.md` 的实盘阻断项继续有效。

## 2026-11-18 — 单层目录合并

- 按用户指定直接整理 `okx_v1`：策略、指标、监控、回测、风控、报告、数据和测试移到根目录；移除 `okx_quant_v2_refactor/` 中间层。
- 研究 YAML 成为根 `config/` 主配置，旧纸面配置保存在 `config/paper/`；根执行和存储实现继续承担交易职责，补入研究层仍需的持仓对账函数与公开行情客户端。
- 修正执行模块、环境配置与验证脚本的导入和相对路径；统一入口从根目录运行。
- 合并后的测试为 **172 passed**；EMA 和因子策略在固定 600 根 BTC 1H 样本上的逐根输出与迁移前一致，容差 `1e-8`。
- 固定基线保存于 `tests/fixtures/`，验证报告保存于 `backtest/results/equivalence.json`。

## 2026-11-18 — v1 重构完成

- 基于只读文件夹基线梳理根执行层与嵌套研究层的目录、入口、依赖和风险；新增 `PLAN.md` 与 `ISSUES.md`。
- 重写根 `README.md`，说明真实双层结构、`run.py` 的五个子命令、工作目录、凭据边界及分层验证命令。
- 新增根 `config.yaml` 的 `paths.research_dir`、`paths.research_config`、`paths.data_dir`；新增根 `requirements.txt`，与研究层当前依赖列表一致。
- 抽出研究层的 EMA、日线 SMA、OHLCV 因子与 Ahr999 指标计算，保留原策略入口和输出；整理回测成本计算。
- 抽出根执行层重复的成交记账流程；将纸面交易的 YAML 备用解析器移入独立模块。
- 新增 `run.py` 入口和 `verify_equivalence.py`；原目录保持不动。
- 验证：根测试 **64 passed**，研究层测试 **108 passed**；EMA 与因子策略在固定 600 根 BTC 1H 样本上，所有逐根输出列在 `1e-8` 内一致。结果写入研究层 `backtest/results/equivalence.json`。
- 代码审查：本版改动保持已有公共入口；离线回归通过。根目录无 Git 历史，未做逐模块 commit。
- OKX Demo 私有接口与真实模拟单仍待外部环境验收。

## 2026-11-17 — 基线已有记录

- 基线验证记录描述了五分钟观察/Demo 循环、订单账本、模拟盘凭据隔离与三年现货策略续验。
- 当日三规则未通过留出期验证；执行层离线测试有历史通过记录，Demo 私有接口和真实模拟单未验收。详见 [VALIDATION_2026-11-17.md](VALIDATION_2026-11-17.md)。
