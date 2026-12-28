# Spec Decode Eval

用同一份输入、到达轨迹和计费口径，对比关闭与开启投机解码后的每卡达标吞吐、用户延迟、输出一致性和资源成本。适用于研发人员与自动试验 Agent。Python 采集器、SQLite、Prometheus 和 Grafana 可以独立于推理进程部署。

**[评估方法](docs/methodology.md) · [线上和数据集](docs/traffic.md) · [引擎与 profiling](docs/engines.md) · [Grafana 部署](docs/observability.md) · [事件协议](docs/api.md) · [示例报告](docs/sample-report.md)**

| 场景 | 接入 | 结论 |
|---|---|---|
| 线上服务 | 单后端流式代理或网关回传 | 请求速率、长停顿、达标率、队列与异常。线上样本不参与配对排名 |
| 离线数据集打在线接口 | 开环 JSONL 回放、独立预热、AB/BA 交错、逐请求核对 | 同负载的收益、代价、配对 95% 区间和验收原因 |
| 原生离线批处理 | DeepInfer 原生脚本或统一的双臂 summary.json | 对等输入和输出下每卡吞吐、成本。没有流式时间戳时不推断用户时延 |
| 内部归因 | vLLM、vLLM Ascend、SGLang、DeepInfer 钩子、Prometheus 映射、逐轮 JSONL、昇腾 profiler | 提案利用、实际提交、验证开销、缓存、通信和设备工作量 |

下图为实际 Grafana 页面。数据由合成请求生成，图中增益只用于演示验收逻辑。

![Grafana 展示同一负载下两组的每卡达标吞吐、95% 区间、成本和延迟](docs/grafana-demo.png)

## 快速体验

运行需要 Docker Compose v2，验证脚本使用 Python 3 标准库。无需推理硬件或 API key。以下操作仅导入可重复的合成数据。

```bash
git clone https://github.com/suchi007/spec_dec_eval.git
cd spec_dec_eval
docker compose up -d --build --wait
docker compose exec -T collector spec-eval demo
python3 deploy/verify_stack.py
docker compose exec -T collector spec-eval report --experiment demo
```

打开 [Grafana 配对报告](http://127.0.0.1:3000/d/sde-report?var-experiment=demo&var-workload=chat&var-qps=10)，首次本机试用为 admin / admin，登录后修改密码。选择 4、10 和 16 QPS，分别查看增益未达门槛、通过和无法可靠比较的情况。示例值仅用于检查软件。真实请求到来后在[线上与引擎](http://127.0.0.1:3000/d/sde-live)看变化。实时速率需要至少两次抓取和增量流量。

- 采集器默认端口 9108，Prometheus 9090，Grafana 3000。Compose 默认仅发布到回环地址。停止用 `docker compose down`，命名卷保留。
- 在真实环境中设置 `SDE_TOKEN`、Grafana 凭据、受控网络及 TLS。对外暴露前必须保护指标和管理端口。推理服务及验证程序分配独立权限。代理、引擎细节和告警配置见[部署指南](docs/observability.md)。
- 也可执行 `make demo`、`make verify`、`make report` 和 `make stop`。

## 在现有平台使用

Python 3.9 及以上。安装不引入 PyTorch 或特定 NPU 运行库。下例采集器与上面的 Compose 二选一。只需要客户端时，安装后跳过 serve。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
spec-eval serve --config examples/evaluation.yaml --db events.sqlite3
```

在 Prometheus 中抓取采集器的 `/metrics`，导入 [配对报告](deploy/grafana/dashboards/report.json) 与 [实时面板](deploy/grafana/dashboards/live.json)，数据源 UID 为 `sde-prom`。如需引擎内部观测，编辑 [engines.yaml](examples/engines.yaml) 并给 serve 加上 `--engines examples/engines.yaml`。

### 做一次公平对照

在两个独立服务部署同一个目标模型。先固定目标权重、tokenizer、模板、采样、缓存、卡数和成本。修改 [evaluation.yaml](examples/evaluation.yaml) 时应在首次采集前完成。默认两组各两卡、整组每小时 20 个计价单位，均属占位假设。配置在首次写入时锁定，改动后请换新实验名。

```bash
spec-eval bench --experiment decode-smoke --workload chat \
  --base http://127.0.0.1:8000 --base-engine vllm-ascend \
  --spec http://127.0.0.1:8001 --spec-engine vllm-ascend \
  --dataset examples/dataset.jsonl --model my-target \
  --qps 4 --repeats 2 --check-greedy
spec-eval report --experiment decode-smoke --format md --out report.md
```

四行小样例只做连通性检查。用独立的正式集、预热集与多档 QPS 重试。默认需要每个负载至少 5 对独立运行、每臂每次至少 100 个请求。随机采样或工具调用使用外部质量判定和统一事件上报。贪心摘要一致性不能代替 token 级正确性验证。

### 监控线上流量

```bash
spec-eval proxy --upstream http://127.0.0.1:8001 \
  --experiment prod-a --engine vllm-ascend --arm spec --workload chat --port 8090
```

业务客户端指向 `http://127.0.0.1:8090/v1`，流式请求启用 `stream_options.include_usage`。代理每次只向一个上游发送一次业务请求，支持 chat/completions 和 completions。默认不会复制用户输入到对照服务。已具备网关埋点可直接 POST 事件。线上请求缺少 token 用量时记为缺失，禁止用 SSE 包数冒充 token 数。

### 接入原生引擎和 Agent

- [DeepInfer 原生跑法](docs/engines.md)提供独立离线入口、StepStats 钩子与配对摘要导入，依赖上游对应版本和模型环境。开放兼容 HTTP 接口的引擎可以直接使用 bench 和 proxy。
- [逐轮统计](docs/methodology.md)可执行 `python -m spec_eval.rounds examples/rounds.jsonl`。另用 `python -m spec_eval.profile --help` 分析昇腾导出文件，诊断数据与计分数据分开保存。
- 正式验收时在评测配置里[登记完整实验计划](docs/methodology.md#agent-自动验收)，填写 manifest。独立控制器执行 `spec-eval report --experiment trial --format json --out result.json --require-plan`。退出 0 表示所有计划档位通过，2 表示存在未通过、缺测或证据不足。仅原生批处理无法通过此门禁。开发阶段可用 `--require-pass` 检查已上报的档位。
- 评分默认最大化每卡达标请求速率，也可选择合并请求的末字 p95 降幅。服务质量、P99 停顿、错误率与成本同时受约束。保留独立的测试集和评测程序，避免 Agent 改写目标。

## 开发和验证

```bash
python -m pip install '.[test]'
python -m pytest -q
python deploy/build_dashboards.py
```

测试包括模拟 SSE、代理与回放、上游故障、采集去重、策略锁定、质量和成本约束、动态 K、原生接口替身、profiling 样例及看板契约。安装 promtool 或指定 `PROMTOOL` 可验证规则和全部 PromQL。CI 另执行 Compose 启动与数据源查询。

当前采用单采集器单写入 SQLite。数据集结果长期保留，线上事件默认保留 24 小时，配置限制标签组合与实验档数量。部署前请根据实际吞吐检查磁盘、抓取耗时和代理丢失指标。高可用、多租户鉴权、业务分流和真实 NPU 推理环境由部署方提供。
