# 事件与报告协议

采集器默认 127.0.0.1:9108。设置 SDE_TOKEN 后，写入接口和报告接口要求 Authorization 的 Bearer 令牌。健康检查和 Prometheus 抓取不使用该令牌。所有时间与计数采用 JSON 数字。时长非负，未知值用 null。标签长度 1 到 64，限英文字母、数字、点、短横线和下划线。

| 路径 | 行为 |
|---|---|
| GET /healthz | 服务与可选采集任务状态。单个引擎失联另看 sde_engine_up |
| GET /metrics | 进程级事件计数与直方图、可选引擎快照、从 SQLite 复原的配对报告 |
| POST /api/v1/events | 一个 JSON 对象或 1 至 1000 个对象的数组，HTTP 请求体限制 2 MiB。单批原子写入 |
| POST /api/v1/offline | 单组原生批处理配对。拒绝 diagnostic |
| GET /api/v1/report?experiment=trial | 可省略实验名。返回 cases、offline 和有效配置 config。不会返回用户提示或回复内容 |

## 请求事件

```json
{"source":"online","experiment":"prod-a","workload":"chat","engine":"vllm-ascend","arm":"spec","run":"gateway1","request_id":"r1","qps":0,"start_s":1760000000.0,"end_s":1760000000.4,"stream":true,"ok":true,"input_tokens":512,"output_tokens":21,"ttft_ms":100,"e2e_ms":400,"max_gap_ms":55}
```

- source 取 online 或 dataset，arm 取 base 或 spec。run 是独立回放的成对编号。request_id 为匿名请求编号，最多 128 字符，可额外用冒号。主键由 experiment、source、workload、qps、run、arm、request_id 组成。qps 在生产观测中为零，数据集则填正的目标到达率。
- start_s 和 end_s 用 Unix 秒，实际发送到响应彻底结束。e2e_ms 计到最后内容。ttft_ms 计到首个内容。max_gap_ms 是首个内容后相邻内容包之间的最长间隔。成功必须有 e2e_ms。非流式不能据此补造前后包时间。失败需 ok=false，可传受限字符串 error_kind。output_tokens 为真实输出计数，未知留空，input_tokens 可选。
- dataset 每一对必须同一输入 fingerprint，取规范化请求的 SHA-256 十六进制摘要。planned_requests 为每臂此次计划请求数，planned_repeats 可填计划重复组数。planned_offset_ms 为相对本组计划起点的发出偏移，lag_ms 为实际晚发毫秒数。原生客户端可使用实测到达轨迹，但同一配对两臂必须一致。
- exact 策略需要成功配对双方的 output_hash，使用同种方法计算的 SHA-256 十六进制摘要。内置贪心回放分别摘要推理和文本，拼接两个二进制摘要及 UTF-8 终止原因再求 SHA-256。external 策略由可信评审器为每个成功事件填写布尔数值 quality_ok，禁止用缺失代替通过。上线前另行验证采样分布和任务质量。
- 命令 `spec-eval import events.jsonl` 每行一个对象，分批发送。重复提交完全相同的记录不增加计数。成功响应包含 inserted 和 duplicates。未知字段、计量矛盾或不合规格式返回 400，主键内容冲突、修改计分口径或超过标签预算返回 409，鉴权失败返回 401。数据集和离线记录跨重启保留。线上清理在写入时触发，过期后重复事件不再保证去重。
- 禁止使用真实用户标识、原文、访问密钥或大段动态数据作为任何标签。服务只接受定义的字段。生产路径不生成内容摘要。输入摘要仍可能泄露可猜测数据，控制台与数据库需权限隔离。

## 原生批处理

```bash
spec-eval offline --experiment deep-01 --workload math --engine deepinfer \
  --run r01 --base run-base-01/summary.json --spec run-spec-01/summary.json
```

上传体顶层为 experiment、workload、engine、run、base、spec。后两项各是一份摘要。要求 mode 为 offline、arm 对应组别、seconds 为正的整批墙钟秒数、requests 与 output_tokens 为正整数、fingerprint 和 output_hash 为 SHA-256 摘要。可选 k、dp、ep、cp、tokens_s、verified_tokens、accepted_tokens、drafts。实际吞吐用总量与时长重新计算。

输入摘要或请求数不符时拒绝。两组的输出数、输出摘要不一致，或者同一实验臂在不同重复中混用了 k、dp、ep、cp 时，不给出置信区间。保留各组原始描述统计。上游必须已校验完整请求数、失败状态、计时边界以及资源等价性。只汇总成功作业会引入幸存者偏差，失败运行应阻止晋级。
