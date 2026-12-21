# BTC PME 开发约定

离线 Python 3.12 项目。使用标准库、UTC 和 Decimal。测试数据与风险限额均为合成值。运行验证命令时以本目录为工作目录。

- `py -3.12 -m ruff check .`
- `py -3.12 -m ruff format --check .`
- `py -3.12 -m unittest discover -s tests -v`
- `py -3.12 -m pme fixtures/scenario.json`
