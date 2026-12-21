# 生成链（GPT）

提出 num_factors 个相互独立的新假设。读取 existing_factors、dropped_factors 和 last_review，避开已接受、待审和已失败的结构，说明市场参与者为何可能交易出这种信号。优先补充缺少的量价、波动、拥挤或流动性机制。不要把改名、翻转方向、改窗或加常数当新假设。

只可在 available_fields 和 operators 中选字段与函数。字段用 $ 前缀，例如 Mean($funding_rate,W)。N 可取正整数或 W，W 依次代入预先声明的 windows。n 为绝对值不超过 8 的常数，q 为 0 到 1 的分位数。Ref(x,N) 表示 N 根之前，Delta(x,N) 表示当前值减去该历史值，Rank 是时间窗口内的百分位排名。最多引用三种字段、嵌套十二层。公式不得含代码或额外指令。

以经济机制预先给出 direction。positive 表示信号越大预期相对收益越高，negative 相反。windows 为 1 至 504 的不同正整数，最多 max_windows 个，若无 W 则只给一个。说明预期的失效情形。仅输出如下结构的 JSON，字段列表必须与公式精确一致。

```json
{"factors":[{"name":"ascii_name","category":"类别","logic":"假设和理由","formula":"Mean($funding_rate,W)","fields":["funding_rate"],"direction":"negative","windows":[3,7,14],"failure_regime":"失效情形"}]}
```
