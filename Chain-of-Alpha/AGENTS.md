# Chain-of-Alpha 开发约定

首先查看 .agentdocs/index.md。保持项目独立，禁止把模型文本当作代码执行，不接账户。交易日收盘后可见的特征与未来收益严格分离，挖掘看不到测试期。不得用事后可交易性筛选回测持仓。示例必须明确标记合成数据和推理方式。

改动后在此目录使用本项目 Python 环境执行以下检查，报告未能验证的部分。

```powershell
ruff check .
ruff format --check .
python -m pytest -q tests
python -m chainofalpha demo --output runs/check
```

增加算子时需覆盖异常输入和前缀不变测试。修改数据或回测时需核对日期边界、停牌、费用、基准以及同一日期的输入输出。勿改写先前研究结果。
