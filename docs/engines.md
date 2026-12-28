# 推理引擎接入与昇腾诊断

**先从客户端做可比评测，再用引擎数据解释原因。** 每次回答是否提速时，以相同提示、到达计划、资源预算、停止规则和质量约束下的外部测量为准。若引擎同时处理多类请求，实例级指标不能分摊给某个实验。可用单独副本重放代表性流量。

| 部署 | 请求评测 | 内部观测 | 接入边界 |
|---|---|---|---|
| vLLM、vLLM Ascend | [在线代理或配对压测](traffic.md) | 内置 Prometheus 适配器 | 一些版本没有逐位置提案数或验证数 |
| SGLang | 同上 | 自报近期接受率、接受长度、队列、缓存、抢占 | 原生窗口均值不做累计计数 |
| DeepInfer | 已有 OpenAI 兼容服务可使用代理和压测。原生离线作业用本页脚本 | 可选 StepStats 钩子 | 开源版提供离线引擎，不假定内置 API 服务器或 /metrics |
| 其他引擎 | 兼容 HTTP 协议走代理，其他协议提交统一事件 | 配置字段映射或接入 Python SDK | 自定义计数需先对齐语义和单位 |

## 一、抓取引擎 /metrics

编辑 [engines.yaml](../examples/engines.yaml)，为每个独立实验臂设置一个抓取目标，确认容器网络中的可达地址。引擎服务和本项目的 collector 是两个独立进程。示例默认选 vLLM Ascend 的两个实例。只使用实际部署的目标，未配置时无需启动内部采集。

```bash
spec-eval serve --config examples/evaluation.yaml --engines examples/engines.yaml
# 另一个终端
curl -fsS http://127.0.0.1:9108/metrics | grep '^sde_engine_'
```

用 Compose 时将示例中的 127.0.0.1 换成推理服务可达的内网地址。宿主机服务可考虑 host.docker.internal，前提是目标能从容器访问。不要将管理接口直接暴露到公网。

```bash
docker compose -f docker-compose.yml -f deploy/compose.engines.yml up -d --build
```

- `engine` 是显示名，`arm` 选 `base` 或 `spec`。同一 collector 中二者组合必须唯一。给不同副本设置不同显示名，指定同一 `adapter`。每个逻辑副本抓一次，避免把 TP 各 rank 重复汇总。
- `adapter` 默认取 `engine`，也可指定 `vllm`、`vllm-ascend`、`sglang`、`deepinfer`、`bridge`、`custom`。用 `match` 对上游标签做精确匹配，值用字符串。可在 `metrics` 下重新定义源指标名，值为 null 时停用对应映射。自定义字典示例见 YAML 末尾。
- `token_env` 指向保存 Bearer Token 的环境变量名。Compose 覆盖文件传入 SDE_BASE_KEY 和 SDE_SPEC_KEY。凭据不放在 URL 或仓库。采集目标由受信任的运维配置，服务不跟随重定向。
- 上游须提供 Prometheus 文本格式。单次响应限 8 MiB，匹配序列限 8192 个，位置只展示 0 至 255，超出的位置仍计入整体计数。脚本不转发请求 ID、模型名和任意标签。缺失项不填零，抓取失败或没有匹配项时只发布 `sde_engine_up=0`。健康值 1 仅表示成功抓到数据。
- Worker 累计计数先按原始标签处理复位，再对目标实例求和。首次观察不同 worker 时使用当次快照。单个 worker 消失再出现，先以新值重新建立基线，可能少计该间隔。不要跨采集异常窗口做严谨统计。运行与排队数相加，KV 占用取最繁忙实例。自报接受率和长度在同一目标匹配多个窗口值时省略，请进一步用 match 筛选。

### 字段含义

标准输出带 `sde_engine_` 前缀，Counter 带 `_total` 后缀。写自定义映射时，左侧使用下表的规范短名，右侧写完整的源指标名。

| 短名 | 引擎含义 |
|---|---|
| drafts、sequence_rounds | 实际进入投机的序列轮数、所有解码序列轮数。一个批次内可含多条序列 |
| proposed_tokens、verified_tokens | 引擎可见的提案数、验证数。vLLM 的提案统计可能只含调度候选，不能推算被裁剪的全部草稿工作量 |
| accepted_tokens、committed_tokens | 拒绝采样判定接受的草稿数、停止规则生效后实际提交的解码 token 数。后者仅在有可靠埋点时发布 |
| accepted_position、proposed_position、verified_position | 位置从 0 开始的对应计数，动态 K 下不要用总轮数代替送到该位置的次数 |
| preemptions、invalid_steps | 调度抢占或撤回次数、DeepInfer 钩子无法解析的统计条数 |
| running、waiting、kv_usage_ratio | Gauge，分别为运行中、等待中请求数和缓存使用比例 |
| acceptance_ratio、acceptance_length | Gauge，SGLang 最近窗口的接受比例和含目标 token 的接受长度，不对其使用 rate() |

vLLM 的核心映射包括 `vllm:spec_decode_num_drafts_total`、`vllm:spec_decode_num_draft_tokens_total`、`vllm:spec_decode_num_accepted_tokens_total` 和 `vllm:spec_decode_num_accepted_tokens_per_pos_total`。SGLang 使用 `sglang:spec_accept_length`、`sglang:spec_accept_rate`。实际可见性取决于版本和启动选项。参阅 [vLLM 指标定义](https://docs.vllm.ai/en/latest/api/vllm/v1/metrics/spec_decode/) 和 [SGLang 指标实现](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/observability/metrics_collector.py)。

## 二、DeepInfer 原生接入

适配依据为 [DeepInfer cdd32f0](https://github.com/deepseek-ai/DeepInfer/tree/cdd32f0ce5827ccdb817745d961d27c5353ec61e)。先按上游说明安装推理环境并跑通官方离线示例。项目不自动安装 DeepInfer、CANN 或下载模型。这里的 Python 单元测试使用接口替身，未在真实 NPU 上执行权重推理。

### 原生离线配对实验

以下命令在**同一台机器**上运行两个独立进程，每个进程载入同一份本地权重。按实际环境修改路径、DP、EP 和 CP。使用上游示例目录的 `_launch` 与 `_config`，需确保 PYTHONPATH 指向上面核验过的可信仓库。模型代码默认不启用 trust_remote_code。数据集为 UTF-8 JSONL，行数须为 DP 的正整数倍。原生数据格式推荐直接传入事先统一编码模板的 prompt。

```json
{"prompt":"Explain prefix caching.","temperature":0,"max_tokens":64,"seed":42}
```

```bash
export DEEPINFER_ROOT=/opt/DeepInfer
export PYTHONPATH="$DEEPINFER_ROOT/examples:$DEEPINFER_ROOT${PYTHONPATH:+:$PYTHONPATH}"
export MODEL=/models/DeepSeek-V4.1-Flash
export DATASET=/data/greedy.jsonl
DEEPINFER_USE_NEXTN_DECODE=0 python -m spec_eval.deepinfer --dataset "$DATASET" \
  --model "$MODEL" --dp 8 --ep 8 --cp 1 --arm base --output run-base-01
DEEPINFER_USE_NEXTN_DECODE=5 python -m spec_eval.deepinfer --dataset "$DATASET" \
  --model "$MODEL" --dp 8 --ep 8 --cp 1 --arm spec --output run-spec-01
```

- 每个进程使用上游单机 launcher。DP rank 轮流分配请求，默认使用 32K 模型长度和每 rank 最多 4 条在途序列。支持单个 prompt 或带 tokenizer 聊天模板的 messages，均为贪心单返回。不支持的采样选项显式报错。stream 字段只为兼容数据格式，离线执行没有流式时间戳。
- 每个 rank 默认先重放 1 次相同输入预热，`--warmup 0` 可关闭。各组缓存策略应一致。输出目录必须不存在。每个 rank 的 JSON 保留 token 数量、输入和输出摘要以及时钟边界，无原始文本。summary.json 按同机单调时钟从最早开始到最后结束计算批次速率，包含 rank 间等待和尾部排空，不推导 TTFT、TPOT 或线上容量。
- 输入指纹包括 token ID、请求参数、DP/CP/EP、预热次数、模型配置文件的摘要以及模型绝对路径。若权重可能原地变化，请显式传入 `--revision-id` 指定由独立程序计算的不可变权重清单摘要。路径或配置相同无法证明权重逐字节一致。
- `RequestOutput.draft_tok` 和 `accept_tok` 都在每步最后一个返回记录上包含目标 token。离线统计按步扣除这个额外的 1，真正的输出量按返回的 token 记录数计，停止截断后两者可能不同。参阅 [C++ 输出构造](https://github.com/deepseek-ai/DeepInfer/blob/cdd32f0ce5827ccdb817745d961d27c5353ec61e/csrc/engine/outputs.hpp)。
- 在独立诊断进程添加 `--prom-port 9909` 可开启按 rank 的内部统计，监听回环地址上的 9909 + DP rank。此时会包含预热数据并引入采集开销，短作业可能在首次抓取前结束。不要把诊断结果用于排名。

先在 collector 的评估配置里设置两组的真实总卡数和每小时总费用。为每对独立重复分配新的 run 编号，保持实验名和任务桶一致。交错使用 base → spec 和 spec → base 顺序，每次运行用不同输出目录。将 summary.json 文件提交到原生离线报告后，在 Grafana 查看批量吞吐与输出一致性。此类作业没有服务时延证据，不进入在线 SLO 判定。

```bash
spec-eval offline --engine deepinfer --experiment di-v41 --workload greedy --run r1 \
  --base run-base-01/summary.json --spec run-spec-01/summary.json
spec-eval report --experiment di-v41
```

### 在长期运行的 DeepInfer 服务中观测

若已有提供 OpenAI 兼容协议的服务层，将对外请求接到[在线代理](traffic.md)。同时在调用原生 DeepInfer 的 driver 进程接入下方钩子。服务端需要用 `disable_log_stats=False` 创建 LLM，钩子只包裹当前对象的 `StatsLogger.log_step`，退出上下文后恢复。每个 rank 使用独立监听端口与抓取目标。

```python
from spec_eval.engines import RoundExporter

def serve_with_metrics(llm, serve_requests):
    exporter = RoundExporter("deepinfer", "spec")
    server, thread = exporter.start(port=9909)
    try:
        with exporter.hook_deepinfer(llm):
            serve_requests(llm)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
```

上述钩子在驱动进程已有的 CPU 统计上工作，不为量测主动同步设备。DeepInfer 的 StepStats 向量第 0 项是序列数，之后才是逐位置验证与接受数。钩子跳过 prefill，不将预测置信度视作真实通过率，也不把验证前被裁掉的工作或停止截断后的提交量凭空补齐。若接口变化，初始化异常会明确报错，执行中的错误统计会计入 invalid_steps，不中断推理。参阅 [DeepInfer 统计实现](https://github.com/deepseek-ai/DeepInfer/blob/cdd32f0ce5827ccdb817745d961d27c5353ec61e/deepinfer/engine/stats_logger.py)。

## 三、其他引擎的轻量 SDK

如能在应用层获得实际提交数，可直接发送序列轮数据。一个逻辑序列的同一轮只记录一次，避免与上述自动钩子重复计数。

```python
from spec_eval.engines import RoundExporter

telemetry = RoundExporter("my-runtime", "spec")
server, thread = telemetry.start(port=9909)
# 普通 AR 轮
telemetry.observe(proposed=0, verified=0, accepted=0, committed=1)
# 一条链生成 6 个候选，截到 4 个送验，接受 2 个并提交 3 个
telemetry.observe(proposed=6, verified=4, accepted=2, committed=3)
# 树形或多分支路径，关闭逐位置单链统计
telemetry.observe(proposed=16, verified=8, accepted=3, committed=4, chain=False)
```

抓取这个进程的 `http://127.0.0.1:9909/metrics`，配置 `adapter: bridge`。仅支持每轮最多补出一个目标 token 的语义。SDK 适合低频诊断，生产启用前做开关 A/A 对照，检查吞吐和尾延迟扰动。

## 四、昇腾 profiling 单独复放

使用 [vLLM Ascend 采集说明](https://docs.vllm.ai/projects/ascend/en/main/developer_guide/performance_and_debug/service_profiling_guide.html) 开启诊断实例的 torch profiler。稳定负载后短时采集代表性窗口，P、D 和各 rank 文件分开保存。图档、K、B、上下文和请求轨迹应与待解释的实验一致。

```bash
docker compose -f docker-compose.yml -f deploy/compose.profile.yml up -d
python -m spec_eval.profile /data/run/ASCEND_PROFILER_OUTPUT \
  --arm spec --tokens 15231 --prom-out deploy/profile/spec.prom > spec-profile.json
```

- `--tokens` 是同一窗口内该逻辑副本实际提交量，示例数字须替换。缺少可靠分母时省略，归一化字段留空。不要用全场输出量除局部采样开销，避免把多个 TP rank 的本地时长相加当墙钟。
- `kernel_details.csv` 必须有明确单位的 Duration 或 Task Duration，例如 Duration(us)。可选的 `step_trace_time.csv` 提取 Computing、Communication、Communication(Not Overlapped)、Overlapped、Free 的均值和最近秩 p95。无单位的 Step 列默认跳过，确认该版本的单位后可加 `--step-unit us` 等。Profiler Step 和解码轮次需要按 trace 验证对应关系。
- JSON 提供算子排名，Prometheus 仅暴露固定分类和阶段的快照 Gauge。分类采用名称启发式，按原始 trace 验证。累计 Kernel 时间包含流水重叠，可能大于墙钟时长。用 trace_view.json 分析真正的暴露等待与多流依赖。
- 另用 `--arm base --prom-out deploy/profile/base.prom` 发布对照。每个 arm 只保留一个当前的 .prom，避免同标签重复或历史快照混入。若 Prometheus 容器先前已启动，加载覆盖文件时确认已重新创建并识别 profile-exporter 目标。诊断结束后归档并移走快照。
