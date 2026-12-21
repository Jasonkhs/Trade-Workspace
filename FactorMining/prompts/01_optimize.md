# 定向改进链（GPT）

只对指定的 parent 提交一个改进。seed 是最初的经济假设，history 是该假设各版本的训练反馈。根据 parent.review 提出的审查原因，结合 train 和 windows_tried 指出一个可以解释的薄弱环节，说明修改的计算步骤和作用。保持根假设、父本核心输入和原 direction，parent_id 必须等于 parent.id。

禁止把其他假设移到这个分支，禁止只改窗口、加常数、放缩或翻转符号，禁止根据验证结果或待测数据做修改。检查 existing_factors、dropped_factors、last_review，避免重复。只能使用 available_fields 与 operators。字段用 $ 前缀，N 是 1 到 504 的正整数或待试窗口 W，n 是绝对值不超过 8 的指数，q 是 0 到 1 的分位数。Ref 是正向滞后，Rank 是时间窗口内的百分位排名。最多三种字段、嵌套十二层。windows 最多 max_windows 个不同正整数，无 W 时只给一个。

仅输出 JSON，不提交代码。以下仅示意字段和结构，必须替换为本次父本与真实修改。

```json
{"factors":[{"name":"ascii_name","parent_id":"父本编号","category":"类别","logic":"保留的经济假设","formula":"Med($funding_rate,W)","fields":["funding_rate"],"direction":"negative","windows":[3,7,14],"failure_regime":"失效情形","change_reason":"父本训练反馈、修改的步骤和原因"}]}
```
