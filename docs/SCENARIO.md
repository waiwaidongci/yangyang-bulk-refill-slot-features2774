# 散装补给站分装机容量观测操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

搜词词头补全另有一份场景：`python3 -m service --db state/demo.sqlite3 demo --scenario fixtures/search.json`。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `stage-catalog` | revision, created |
| 2 | `stage-policy` | revision |
| 3 | `publish-catalog` | generation |
| 4 | `publish-policy` | generation |
| 5 | `stage-catalog` | revision, created |
| 6 | `publish-policy` | HTTP 409 |
| 7 | `rank-refill-slots` | count, contract |
| 8 | `record-signal` | HTTP 422 |
| 9 | `record-signal` | inserted |
| 10 | `explain-slot-capacity` | capacity_ml, source |
| 11 | `rank-refill-slots` | count, contract |
| 12 | `record-signal` | inserted |
| 13 | `rank-refill-slots` | count, suppressed |
| 14 | `audit-refill-coverage` | coverage |

## 每周搜词词头补全

`fixtures/search.json` 演示封存、公开与重试：

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `record-search` | sealed, records, households |
| 2 | `suggest-search-terms` | suggestions, published |
| 3 | `suggest-search-terms` | 重新选词后的 suggestions, published |
| 4 | `suggest-search-terms` | 同一词头重试，回读原答复 |
| 5 | `search-publications` | terms, answers |
