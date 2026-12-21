# 独立回放核对

故障用例核对通过表示系统识别了异常并按约定限制动作。所有余额均为本地模拟。

|场景|与预期一致|模拟投递|补查|成交|永续抵押品 USDT|对账|冻结记录|证据|
|---|---|---:|---:|---:|---:|---|---:|---|
|第 08 章主流程|是|1|0|2|999.67|matched|0|[汇总](main/summary.json) · [看板](main/dashboard.html) · [表单](main/monitor/forms.json)|
|同输入独立重放|是|1|0|2|999.67|matched|0|[汇总](again/summary.json) · [看板](again/dashboard.html) · [表单](again/monitor/forms.json)|
|F1 后恢复|是|1|0|2|999.67|matched|0|[汇总](resumed/summary.json) · [看板](resumed/dashboard.html) · [表单](resumed/monitor/forms.json)|
|本地纸面|是|1|0|2|999.67|matched|0|[汇总](paper/summary.json) · [看板](paper/dashboard.html) · [表单](paper/monitor/forms.json)|
|影子观察|是|0|0|0|1000|matched|0|[汇总](shadow/summary.json) · [看板](shadow/dashboard.html) · [表单](shadow/monitor/forms.json)|
|保证金复核拒绝|是|0|0|0|1000|matched|0|[汇总](reject/summary.json) · [看板](reject/dashboard.html) · [表单](reject/monitor/forms.json)|
|受理响应丢失|是|1|2|2|999.67|matched|2|[汇总](timeout/summary.json) · [看板](timeout/dashboard.html) · [表单](timeout/monitor/forms.json)|
|重复乱序回报|是|1|0|2|999.67|matched|0|[汇总](duplicate/summary.json) · [看板](duplicate/dashboard.html) · [表单](duplicate/monitor/forms.json)|
|收盘后出现修订|是|1|0|2|999.67|matched|0|[汇总](revision/summary.json) · [看板](revision/dashboard.html) · [表单](revision/monitor/forms.json)|
|登记后账户变化|是|0|0|0|1000|matched|0|[汇总](changed-account/summary.json) · [看板](changed-account/dashboard.html) · [表单](changed-account/monitor/forms.json)|
|外部少一笔成交|是|1|0|2|999.67|mismatch|2|[汇总](missing-fill/summary.json) · [看板](missing-fill/dashboard.html) · [表单](missing-fill/monitor/forms.json)|
|缺必需报价|是|0|0|0|1000|matched|0|[汇总](no-quote/summary.json) · [看板](no-quote/dashboard.html) · [表单](no-quote/monitor/forms.json)|
|保护覆盖不足|是|1|0|2|999.67|mismatch|5|[汇总](protection-gap/summary.json) · [看板](protection-gap/dashboard.html) · [表单](protection-gap/monitor/forms.json)|
|资金费方向反记|是|1|0|2|999.73|mismatch|3|[汇总](funding-sign/summary.json) · [看板](funding-sign/dashboard.html) · [表单](funding-sign/monitor/forms.json)|
|告警心跳中断|是|0|0|0|1000|matched|0|[汇总](heartbeat-loss/summary.json) · [看板](heartbeat-loss/dashboard.html) · [表单](heartbeat-loss/monitor/forms.json)|
|时钟漂移|是|0|0|0|1000|matched|0|[汇总](clock-drift/summary.json) · [看板](clock-drift/dashboard.html) · [表单](clock-drift/monitor/forms.json)|
|模拟端明确拒单|是|2|0|0|1000|matched|0|[汇总](venue-reject/summary.json) · [看板](venue-reject/dashboard.html) · [表单](venue-reject/monitor/forms.json)|
|多小时现货与永续|是|3|0|5|996.66577|matched|0|[汇总](multi/summary.json) · [看板](multi/dashboard.html) · [表单](multi/monitor/forms.json)|
|跨品种首档成交后恢复|是|3|0|5|996.66577|matched|0|[汇总](multi-resumed/summary.json) · [看板](multi-resumed/dashboard.html) · [表单](multi-resumed/monitor/forms.json)|
