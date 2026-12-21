# Strategies

保留 V2 Alpha 因子与因子挖掘；`signal_engine.py` 只生成候选方向，不能绕过风控直接下单。

因子窗口按目标小时数换算为当前 bar 数，非整倍数周期取最近的 bar 数，因此 1H 是基准定义，其他周期是近似窗口。因子信号只在特征和滞后 IC 标签都预热完成后启用；单条 `generate_signal` 调用也必须显式传入 `alpha_ready=True` 才会产生方向。信号在收盘后形成，回测从下一根 bar 开盘应用。
