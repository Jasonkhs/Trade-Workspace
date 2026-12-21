# v5.0 交接约定

依据 [冻结契约 v1.0](https://app.notion.com/p/42c28bf4c52f81e4a018d51185e38380) 以及 R3 第 07、08 章。外部交接为可 JSON 序列化的 Python dict，头字段与业务字段在同一层，列表用 list。内部可有类型模型。环境、账户、运行、原始引用和指纹等额外证据放旁路，禁止挤入冻结对象。字段名见第 07 章，枚举如下。

- schema_version 为 "1.0"，as_of、generated_at、available_at、valid_until 采用 UTC ISO 8601 字符串（Z，兼容 +00:00），失效边界不包含。source_versions 为非空映射，quality_status 为 valid/partial/stale/missing/invalid。原始证据与发布证据分开。
- 市场 spot/perpetual，标识 BTC-USDT 与 BTC-USDT-SWAP，持仓和敞口带方向，买正卖负。带 side 的委托和成交在线路中以 buy/sell 与严格正数量表示，适配时仅施加一次符号。单价、乘数、数量、金额、费率等按十进制字符串，统计量为有限数值。现货乘数 1，永续乘数 BTC/张。时间频率和期限 "1h"。报价 USDT/BTC。trade_plan 为以 instrument_id 为键的映射，值含 entry_price、stop_price、exit_signal。margin_tiers 为列表，逐档 notional_cap、max_leverage、maintenance_margin_rate。规格状态 trading/halted/delisted。
- 风控 NORMAL/CAUTION/DELEVERAGING/HALT/RECOVERY。动作 allow/reject/reduce_only/halt。订单 new/partially_filled/filled/canceled/rejected/expired/unknown，时效 gtc/ioc/fok。对账 matched/mismatch/pending。分录 fill/fee/funding/realized_pnl/transfer/adjustment。成交角色 maker/taker。头字段、列表次序、字段可用性和版本均由消费端复查。
- 通过 M01 原始批次 → M02 发布 → M03 给定或 EMA 信号与预测 → M04 决策 → M05 整批审查 → M06 登记后再核 → 模拟端 → M06/M07 两侧核账 → 下一轮。模拟端提供独立流水和账户，M09 只读当前运行。禁止通过 M07 生成对账预期。历史接口与单独统计对照都要能用离线开发输入复现。
- 第 08 章合成路径使用日期 2026-01-01，UTC 07:00 和 08:00 两根收盘。固定脚本与独立预测/风险样例必须注明。不给新额度或旧锁自动放行。M04 使用合成数量需求作为单独上下文，不由信号强度推导。对外接口的嵌套字段样例和细节见各模块 docs。
