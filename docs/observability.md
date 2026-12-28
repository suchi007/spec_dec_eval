# 用 Prometheus 和 Grafana 看投机解码收益

从仓库根目录操作。需要带 Compose v2 的 Docker 环境。基本栈包括采集器、Prometheus、Grafana。复放器、在线代理、推理引擎和性能采样按需独立启动。基本栈无需 GPU、NPU 或模型权重。

## 启动与验收

```bash
docker compose config -q
docker compose up -d --build --wait
docker compose exec -T collector spec-eval demo --url http://127.0.0.1:9108
python3 deploy/verify_stack.py
```

最后一步只用 Python 标准库。它会等待最多 90 秒，验证采集目标、告警规则、Grafana API、数据源代理、两套仪表盘和所有面板查询。测试条件是已导入合成 demo，已修改 Grafana 密码时请先让 `GF_SECURITY_ADMIN_PASSWORD` 环境变量与实际密码一致。通过 Compose 的 `.env` 配置值不会自动进入本地 Python 进程。脚本仅接受回环服务地址，可用 `PROMETHEUS_URL` 和 `GRAFANA_URL` 覆盖端口。

| 地址 | 用途 |
|---|---|
| [配对评估](http://127.0.0.1:3000/d/sde-report) | 选择实验、任务、设定 QPS，查看相同请求计划下基线与投机的结果 |
| [流量与引擎](http://127.0.0.1:3000/d/sde-live) | 先选 online 或 dataset，再选实验和任务。下方可独立切换引擎 |
| [Prometheus 目标](http://127.0.0.1:9090/targets) · [告警](http://127.0.0.1:9090/alerts) | 查看抓取状态与规则 |
| [采集器状态](http://127.0.0.1:9108/healthz) · [指标](http://127.0.0.1:9108/metrics) | 核对可用性、标签和完整指标名 |

默认仅绑定 127.0.0.1，本机试用 Grafana 初始账号和密码均为 `admin`，首次登录修改。正式使用前通过环境变量 `GF_SECURITY_ADMIN_USER`、`GF_SECURITY_ADMIN_PASSWORD` 指定初始值，配置 `SDE_TOKEN` 保护写入与报告 API。数据库初始化后，Grafana 的初始密码变量不会重置已有账户。建议用密钥管理服务提供凭证，勿提交真实令牌。Prometheus 和 `/metrics` 本身没有身份校验，远程访问应使用受控隧道或加鉴权的 TLS 反向代理。不要将这些端口直接公开。

默认采集器使用 [examples/evaluation.yaml](../examples/evaluation.yaml)。启动前可将 `SDE_CONFIG_PATH` 指向自定义 YAML，修改后重建采集器，评测口径变更需要新实验名。运行 `docker compose down` 会保留命名卷。Prometheus 保留 15 天，报告快照来自 SQLite，原始数据的生命周期按采集器配置管理。

## 看懂面板

**配对评估**展示数据库里的数据集结果快照。按实验、任务和 QPS 单选。先看证据是否完整，再看验收结果和原因。计量不全、缺配对、请求计划不一致等情况不能得出性能优劣结论。蓝色代表基线，绿色代表投机，柱长是原始值，延迟和成本越短越好。重复回放未完成时面板可能展示中间结果。默认 demo 是合成数据，不能用于部署决策。

- `sde_report_value` 分组保存卡数、请求数、达标率、每卡达标请求吞吐、输出速率、时延和成本。直接读取瞬时值，不要对其求 rate。静态历史批量导入后，无需持续发送请求。
- `sde_report_gain_ratio` 的 point、lower、upper 表示每卡达标吞吐相对基线的变化和配对 95% 区间。界面按百分比展示，原始值 0.05 表示提高 5%。配对单位为独立回放组。
- `sde_report_score_ratio` 是实际选定的主指标改善，时延模式按下降比例计算。验收状态还受质量、服务约束、错误率、尾延迟和成本限制。`sde_report_issue` 会列出未通过或证据不足的原因。
- 负载概览汇集同一实验与任务下证据完整的档位。还需排查持续排队、客户端滞后、推理资源差异，不能由单点直接推算最大稳定容量。
- 原生批处理板块独立显示所有离线实验，按整批时间计算。缺少流式证据时不推断 TTFT、停顿或在线达标率。

**流量与引擎**上半部分使用 10 秒抓取的计数器与直方图。图中的请求速率是采集器收到请求事件的速率，通常接近请求完成速率。压测目标 QPS 取自回放计划，两者口径不同。率需要至少两次有效抓取和新增事件。窗口内没有新请求时，延迟和比例可能为空。直方图的分位数是估计值，若大量请求超过最后一个有限桶，应扩展桶边界并重新测量。对于短测试、历史导入和正式验收，请使用配对快照。

实时视图固定展示一个来源、实验与任务，按 arm、engine 分线。同一实验里多个 QPS 档在同一时间窗的事件会进入同一条曲线。引擎计数来自实例级抓取，不按请求拆归属。若多个任务共享实例，接受率和 KV 只能用于辅助定位。线上两组的流量结构、缓存命中和硬件资源都可能不同。先分层随机分流或配对回放，再做因果解释。

## 可选的引擎指标与诊断快照

按[引擎适配文档](engines.md)准备一份只读配置，再启动叠加配置。推荐在仓库外管理专用配置。

```bash
export SDE_ENGINES_PATH="$HOME/sde-engines.yaml"
docker compose -f docker-compose.yml -f deploy/compose.engines.yml up -d --build --wait
```

可参考 [examples/engines.yaml](../examples/engines.yaml)。目标 URL 在采集器容器内解析，127.0.0.1 指向容器自身。宿主机可从容器访问的服务可用 `host.docker.internal`，同网络的服务优先用服务名。仅监听宿主机回环的模型端点可能无法被容器访问，可在主机运行采集器或使用受控的专用网络。若在 YAML 中指定 token_env，叠加配置已支持 SDE_BASE_KEY、SDE_SPEC_KEY。引擎拉取可用性由 `sde_engine_up` 反映。原生缺失计数器会留空，不能当成零。

以下方式可导入独立运行的昇腾诊断数据。先本地安装本项目。两个输入目录分别指向一份单 rank 的 ASCEND_PROFILER_OUTPUT。NBASE 与 NSPEC 是各自窗口内实际提交的 token 总数，必须从匹配的观测数据取得。

```bash
python3 -m spec_eval.profile "$BASE_TRACE" --arm base --tokens "$NBASE" --prom-out deploy/profile/base.prom
python3 -m spec_eval.profile "$SPEC_TRACE" --arm spec --tokens "$NSPEC" --prom-out deploy/profile/spec.prom
docker compose -f docker-compose.yml -f deploy/compose.profile.yml up -d --wait
```

叠加配置启动只读的 node_exporter textfile 采集，默认关闭其他主机采集器，不挂主机 PID 或根目录。可通过 `SDE_PROFILE_DIR` 改成放置 .prom 文件的专用目录。若同时使用引擎采集，在同一条命令中附加两个 `-f deploy/compose.*.yml` 文件。后续重建和停止也使用相同的文件组合。

诊断目录仅放一组对照，确保容器用户可读。按 arm 覆盖同名文件，保留旧版时请移到其他目录，避免重复标签。面板最下方显示文件更新时间。诊断快照不随请求任务筛选，切换实验要同步切换文件。多流 kernel 累计耗时衡量设备工作量，不能替代关键路径墙钟时间。正式得分来自关闭重型采集的独立运行。

## 复用已有平台

1. 在现有 Prometheus 里增加采集器目标，端口 9108，路径 /metrics。示例用 job 名 `spec-eval`，抓取间隔 10 秒。可选节点采集使用 `sde-profile`。合并 [rules.yml](../deploy/prometheus/rules.yml) 并确认不会重复抓取同一来源。
2. 在 Grafana 配置 UID 为 `sde-prom` 的 Prometheus 数据源，或者替换 JSON 和生成器里的 UID。复制 [report.json](../deploy/grafana/dashboards/report.json) 和 [live.json](../deploy/grafana/dashboards/live.json) 即可导入。跨实例的同名实验、任务、引擎和 arm 标签可能冲突，请隔离命名空间或增加集群选择条件。
3. 当前启用采集器缺失、引擎抓取失败、持续低达标率和 token 计量不完整告警。线上比例类告警要求近五分钟平均至少每秒 0.5 个请求，默认达标率 95%、缺计数上限 1%。这些是运维示例阈值，需按业务修改，不影响离线评分。默认未配置 Alertmanager，仅可从 Prometheus 查看告警。
4. 不要把原始请求、提示、请求 ID、用户、时间戳或每次轮号写进指标标签。高基数请求明细留在受控事件库。Grafana 页面用于比较和排障，带配置与明细的结构化报告用于归档。

Grafana 目录由文件供应，修改 [生成器](../deploy/build_dashboards.py) 后执行以下命令，提交生成的 JSON 和原始改动。单纯在 UI 里修改不会持久化到仓库。

```bash
python3 deploy/build_dashboards.py
python3 -m pytest -q tests/test_observability.py
docker compose exec -T -w /etc/prometheus prometheus /bin/promtool check config prometheus.yml
docker compose exec -T -w /etc/prometheus prometheus /bin/promtool test rules rules.test.yml
```

设置 `PROMTOOL` 为本机 promtool 绝对路径，或将它加入 PATH，pytest 还会解析面板查询并执行告警用例。部署问题先检查 `docker compose ps`、`docker compose logs --tail=100 collector prometheus grafana`、抓取目标最后错误、Grafana 数据源连接和时间范围。

参考 [Grafana 文件供应](https://grafana.com/docs/grafana/latest/administration/provisioning/)、[Prometheus 规则](https://prometheus.io/docs/prometheus/latest/configuration/recording_rules/) 与 [node_exporter textfile 采集](https://github.com/prometheus/node_exporter#textfile-collector)。
