# 接入生产请求和离线数据集

`spec-eval proxy` 在代理入口观测单路真实流量，`spec-eval bench` 主动向两组独立服务发送同一套测试请求。两者都向采集器上报逐请求事件。线上指标用于监测实际负载与异常，正式配对报告只对受控数据集评分。

## 1. 两组服务如何配置

下面用本机 8000 端口的普通解码服务和 8001 端口的投机解码服务演示。先启动采集器，默认地址为 `http://127.0.0.1:9108`。可通过 `--collector` 或 `--url` 指定其他地址。引擎需提供 OpenAI 风格的 `POST /v1/chat/completions` 或 `POST /v1/completions`。如果引擎只暴露内部 RPC，可在引擎网关实现同一事件协议，直接上报到 `POST /api/v1/events`。

- 保持目标权重、量化、chat template、tokenizer、采样与停止策略一致。给两组使用同一服务模型别名。
- 先做相同实现的 A/A，确认两个部署在请求成本、路由、时钟和网络侧无明显偏差。再做单变量 A/B 并记录资源清单。对多卡方案同时测同预算下的副本配置。
- 为生产监控与配对压测使用不同的实验名和资源池，避免相互争用。聚合使用低基数标签，`experiment`、`workload`、`engine` 与运行名由英文字母、数字、点、短横线或下划线组成，长度不超过 64。
- 若采集器启用了认证，在代理和压测客户端配置 `SDE_TOKEN`。它只用于事件上报。将所有密钥放入进程环境或受控的密钥注入系统，勿写入 URL、版本库或 dataset。

## 2. 受控数据集回放

### 快速联通测试

在仓库根目录执行。模型参数换成两组服务已部署的统一模型别名。

```bash
spec-eval bench \
  --base http://127.0.0.1:8000 --base-engine vllm-ascend \
  --spec http://127.0.0.1:8001 --spec-engine vllm-ascend \
  --experiment chat-smoke-01 --workload chat \
  --dataset examples/dataset.jsonl --model my-target \
  --qps 4 --repeats 2 --check-greedy

spec-eval report --experiment chat-smoke-01 --format md
```

样例仅含四个合成问题，适合检查接入。以默认配置执行会因样本不足而无法作为上线依据。请求失败也会记账。命令完成表示发压和上传结束。CI 要检查评测结果，请用 `spec-eval report --experiment chat-smoke-01 --require-pass`。

### 数据格式和正式压测

JSONL 每个非空行是一条完整请求体。使用 `messages` 或单条字符串 `prompt`，每个请求只允许一条生成序列。未指定 `--model` 时每行必须自带 `model`。一个文件建议只放一个任务桶、采样策略和长度档。示例行如下。

```json
{"model":"my-target","messages":[{"role":"user","content":"计算 37 × 89。"}],"temperature":0,"max_tokens":64,"stream":true}
{"model":"my-target","prompt":"The first three primes are","temperature":0,"max_tokens":16,"stream":true}
```

正式运行请使用自己的留出集，准备与评测请求分开的预热文件。示例使用两个不同 QPS。

```bash
for QPS in 4 8; do
  spec-eval bench \
    --base http://127.0.0.1:8000/v1 --spec http://127.0.0.1:8001/v1 \
    --base-engine vllm-ascend --spec-engine deepinfer \
    --model my-target --dataset held-out.jsonl --warmup-dataset warmup.jsonl \
    --experiment compare-01 --workload math --qps "$QPS" \
    --repeats 8 --concurrency 128 --timeout 120 --check-greedy
done

spec-eval report --experiment compare-01 --format md --out comparison.md
```

- `SDE_BASE_KEY` 与 `SDE_SPEC_KEY` 独立设置压测上游的 Bearer 密钥。引擎名称只负责标识实验，实际协议取决于上游提供的接口。
- 对两组使用同一份规范化后的请求。按文件顺序，计划到达偏移量为第 i 行的零基序号除以 QPS。每组结束会排空请求，同一轮先测基线后测候选，下一轮交换顺序。每对重复都按这一计划交替。固定周期的开环回放不能复现生产突发分布。
- 可选预热文件在全部计分前分别回放一次。完全相同的规范化请求会被拒绝。不同文本仍可能共享前缀，预热和重复回放时要记录前缀缓存大小、命中率和冷热策略。测冷缓存时应由外部控制重启、清理并分次运行，用不同 `--run-prefix` 区分运行编号。
- 发压器用单调时钟计时。发不出请求时记录发压器落后量 `lag_ms`。已达到 `--concurrency` 上限时，在原计划位置记 `concurrency_limit` 失败。出现这些情况应扩充发压资源再重测。上游超时或异常不自动重试，避免额外负载。
- 正式统计以请求实际发送到最后一条请求结束的时间为窗口，含排空。低 QPS 下两组均达标时，吞吐主要由输入速率决定。需要继续升压并核对引擎队列、抢占与实际发送速率，还需在拐点附近做稳态复验。
- 回放器在内存中保留提示和当前配对组的请求指标，每对结束后按两组交错分批上传。中途退出时核对所有负载点和重复数。重新测量使用新实验名或新运行前缀，防止与旧记录冲突。Prometheus 的原始事件计数会在上传时集中增长，配对试验的 TPS 应使用报告中的实际时间窗。
- 默认流式请求带 `stream_options.include_usage=true`。上游不接受该参数时可传 `--no-usage`，同时在上游开启用量回报。若无法取得可靠 token 数，缺失计数会显式保留。
- `--check-greedy` 用于单条文本贪心生成。缺省温度补 0，显式非零温度或启用工具调用时拒绝运行。输出摘要分别覆盖推理文本、回答正文及停止原因，独立于分块方式。摘要匹配只证明这些可见字段相同，不能证明内部 token ID 一致。摘要也存在对低熵内容做字典猜测的风险，评测数据库仍应限制访问。随机采样和工具调用请由独立任务评审器生成 `quality_ok`，按外部质量策略提交事件，不能直接用文本相等来评分。

## 3. 在线请求监控

为每个观测组启动独立代理。以下命令只转发到一个上游。

```bash
spec-eval proxy \
  --upstream http://127.0.0.1:8001 \
  --experiment production-v1 --workload chat \
  --engine vllm-ascend --arm spec --host 127.0.0.1 --port 8090
```

把业务 OpenAI 客户端的 base URL 指向 `http://127.0.0.1:8090/v1`，并在流式请求里开启用量上报。

```bash
curl --no-buffer http://127.0.0.1:8090/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"my-target","messages":[{"role":"user","content":"hello"}],"stream":true,"stream_options":{"include_usage":true}}'
```

- 默认只监听回环地址。代理不会镜像生产请求，也不执行分流。多组在线实验请在现有网关按用户或会话一致分桶，对每组独立观测，并核查任务分布、时段和缓存偏差。
- 仅转发两个生成端点，忽略查询参数，单个请求体上限 16 MiB。响应随上游到达即向下游写入，不等待整个流结束。代理不支持模型列表、文件、音视频或多路返回的逐序列测量。入口有自己的转发开销和下游背压影响，建议用同一代理配置做 A/A 校准。
- 默认透传调用方的 Authorization。配置 `SDE_UPSTREAM_KEY` 会改用统一上游密钥。配置 `SDE_PROXY_TOKEN` 后，调用方必须带对应 Bearer 凭据，代理不会将该凭据透传给引擎。共享上游密钥并监听非本地地址时必须设置入口密钥。代理不终止 TLS，生产环境请部署在鉴权、限流和 TLS 网关后，限制指标访问。代理不跟随上游重定向。
- 在线事件使用随机请求编号，不保存用户文本、原始输出、用户标识、请求头或内容哈希。队列和响应解析过程只在内存中工作。转发请求本身仍会将原始输入传给指定上游。
- 代理观测时间从开始处理请求到接收上游最后内容，包含读取请求体与等待上游，未覆盖客户端到代理之间的全部网络时延。真实用户体验仍需与客户端埋点对照。
- 指标上报使用有界异步队列，默认 8192 条。采集器不可达时最多尝试三次。队列溢出、持续故障或进程强制退出可能丢事件。代理自身的 `/metrics` 提供 `sde_proxy_queue`、`sde_proxy_delivered_total` 和 `sde_proxy_dropped_total{reason="queue_full|collector"}`（实际标签为其中之一）。要跟踪丢失率，给 Prometheus 添加独立 scrape target，指向其网络内可达的代理地址。原始业务计数还需与网关请求量对账。

## 4. 事件口径与排查

| 数据 | 生成规则 |
|---|---|
| TTFT | 首条非空内容 SSE 消息距开始时间。角色、心跳与 usage 不计。推理内容和工具调用片段计入输出事件 |
| E2E | 最后非空内容到达时间减开始时间。协议尾部、usage 及完整请求结束时间单独反映在 end_s |
| 最大停顿 | 相邻内容事件间隔最大值。仅一包时为 0，同一次读取的多条 SSE 消息可能具有相同时间戳 |
| Token | 从 usage.prompt_tokens 与 usage.completion_tokens 获取。后者可能包含推理 token，需确保两组口径一致。不能用包数代替 token 数 |
| 非流式 | 只计整包完成时间和用量，TTFT 和最大停顿未知，不能作为完整流式体验评分依据 |
| 失败 | 包括网络、HTTP 非 200、上游错误、超时、空输出、无完整 [DONE] 的流、无法解析的内容。无法按约定执行的测试需检查日志并复测 |

代理支持 UTF-8 的 OpenAI 风格 SSE，按空行分隔事件，接受 LF 和 CRLF。单事件或非流式响应的解析上限为 16 MiB。超限会将测量标为失败，不会仅因超限截断用户响应。若线上出现大量缺失 token，请先用少量自有测试请求检查最终 usage 和 [DONE]，再核对代理是否接收了 `text/event-stream`、是否有中间层缓存、丢包或事件被收集器拒绝。
