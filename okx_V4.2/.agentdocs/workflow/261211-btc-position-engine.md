# BTC 仓位管理引擎接入

## 结论与边界

旧版 `risk/risk_sizing.py` 对单笔永续开仓用严格半凯利、固定止损预算、单品种上限和 1 倍 Demo 杠杆限制名义仓位；`execution/demo_runner.py` 还有账户预检、单仓限制、保护性止损和订单状态持久化。新版 BTC PME 对 BTC 现货与 USDT 线性永续的组合，增加十进制契约、可用时点、挂单与部分成交最坏路径的独立复核、模拟成交及可回放账本。新版当前使用合成交易规则与离线账户快照，没有接入 OKX 账户、精度、保证金档位及待成交订单的可靠适配层。

因此将新版作为 `position_engine/` 内的独立离线子系统接入 `run.py position`。旧策略、回测和 Demo 下单行为保持原样。后续要在 Demo 开仓前启用审批，先完成真实规则和账户快照映射、同周期对照及失败关闭验收。

## 实施与验收

1. 从 `btc-pme` 固定复制 `pme/` 源码、机器契约、合成夹具和单元测试，不复制缓存与结果文件。
2. `run.py position` 在独立工作目录启动回放，保证根包名不冲突。
3. 运行 PME 单元测试、两组验收夹具、OKX 根测试、等价验证和因子研究测试。

新版的 `ForecastBundle` 和凯利研究比较是研究输出，不接入自动下单。是否改善收益仍需相同历史区间、相同信号与费用假设的样本外比较。

## 验收结果（2026-12-11）

- 复制的 PME 源码与 `schema.json` 同原项目逐文件 SHA-256 一致；`position_engine/` 测试 136 项、28 个 subtest 通过，Ruff 检查通过，17 个文件格式符合要求。
- `run.py position` 的两组合成场景都通过 `--check-expected`；审计结果在 `position_engine/results/scenario.json` 与 `position_engine/results/rejected-pending.json`。
- OKX 根测试 238 项、因子研究 82 项通过。Windows 共用 pytest 临时目录时清理发生权限冲突，改用独立 `--basetemp` 后均以退出码 0 完成。
- `verify_equivalence.py` 中 EMA、factor 固定 600 根 1H 基线全部在 `1e-8` 容差内等价。

`run.py position` 的输入与输出相对路径都以 `position_engine/` 为工作目录。此接入证明工程可运行及原路径等价，不构成真实 OKX 规则适配或策略收益改善的证据。
