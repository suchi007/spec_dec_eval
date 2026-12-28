"""Rebuild checked-in Grafana Classic dashboards. Uses only the Python stdlib."""
import json
from pathlib import Path

OUTPUT = Path(__file__).resolve().parent / "grafana" / "dashboards"
DS = {"type": "prometheus", "uid": "sde-prom"}
COLORS = {"base": "blue", "spec": "green"}
EXPERIMENT = 'experiment="${experiment:raw}"'
BUCKET = EXPERIMENT + ',workload="${workload:raw}"'
CASE = BUCKET + ',qps="${qps:raw}"'
STREAM = BUCKET + ',source="${source:raw}"'
BACKEND = 'engine=~"${engine:regex}"'


def picker(name, label, metric, all_values=False):
    definition = f"label_values({metric}, {name})"
    return {
        "type": "query", "name": name, "label": label, "datasource": DS,
        "query": definition, "definition": definition, "refresh": 2,
        "sort": 3 if name == "qps" else 1,
        "multi": all_values, "includeAll": all_values,
        "current": {"text": "All", "value": "$__all"} if all_values else {},
        **({"allValue": ".+"} if all_values else {}),
    }


def dashboard(uid, title, variables, other_uid, other_label):
    return {
        "uid": uid, "title": title, "schemaVersion": 40, "version": 1,
        "editable": False, "refresh": "15s", "tags": ["spec-eval"],
        "timezone": "browser", "time": {"from": "now-30m", "to": "now"},
        "links": [{"type": "link", "title": other_label, "url": "/d/" + other_uid}],
        "templating": {"list": variables}, "panels": [],
    }


def add(board, kind, coords, title, *, desc="", queries=(), unit="short",
        options=None, overrides=None, decimals=2, **defaults):
    x, y, w, h = coords
    panel = {
        "id": len(board["panels"]) + 1, "type": kind, "title": title,
        "gridPos": {"x": x, "y": y, "w": w, "h": h}, "options": options or {},
    }
    if desc:
        panel["description"] = desc
    if queries:
        static = kind != "timeseries"
        panel["datasource"] = DS
        panel["targets"] = [
            {"refId": chr(65+i), "datasource": DS, "expr": expr,
             "legendFormat": legend, "instant": static, "range": not static,
             "format": "time_series", "editorMode": "code"}
            for i, (expr, legend) in enumerate(queries)
        ]
        panel["fieldConfig"] = {
            "defaults": {"unit": unit, "decimals": decimals, "noValue": "—", **defaults},
            "overrides": overrides or [],
        }
    else:
        panel["transparent"] = True
    board["panels"].append(panel)


def note(board, y, content):
    add(board, "text", (0, y, 24, 3), "",
        options={"mode": "markdown", "content": content})


def override(name, color):
    return {"matcher": {"id": "byName", "options": name},
            "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}}]}


def stat(board, coords, title, expr, unit="short", labels=None, signed=False):
    kwargs = {"color": {"mode": "fixed", "fixedColor": "text"}}
    if labels:
        kwargs["mappings"] = [{"type": "value", "options": {
            str(val): {"text": text, "color": color} for val, text, color in labels
        }}]
    if signed:
        kwargs["color"] = {"mode": "thresholds"}
        kwargs["thresholds"] = {"mode": "absolute", "steps": [
            {"value": None, "color": "orange"}, {"value": 0, "color": "green"}]}
    add(board, "stat", coords, title, queries=[(expr, "")], unit=unit,
        decimals=1 if signed else 0,
        options={"graphMode": "none", "colorMode": "value" if signed or labels else "none", "textMode": "value",
                 "reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": ""}},
        **kwargs)


def compare(board, coords, title, metric, unit, desc):
    expr = 'sde_report_value{' + CASE + ',metric="' + metric + '",arm="'
    queries = [(expr + arm + '"}', label) for arm, label in [("base", "基线"), ("spec", "投机")]]
    add(board, "bargauge", coords, title, queries=queries, unit=unit, desc=desc,
        options={"displayMode": "basic", "orientation": "horizontal",
                 "valueMode": "text", "showUnfilled": True,
                 "reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": ""}},
        overrides=[override("基线", COLORS["base"]), override("投机", COLORS["spec"])],
        min=0, decimals=0 if metric == "requests" else 2,
        **({"max": 1} if unit == "percentunit" else {}))


def report():
    board = dashboard("sde-report", "投机解码 · 配对评估", [
        picker("experiment", "实验", "sde_report_pairs"),
        picker("workload", "任务", "sde_report_pairs{" + EXPERIMENT + "}"),
        picker("qps", "设定 QPS", "sde_report_pairs{" + BUCKET + "}"),
    ], "sde-live", "切换到线上与引擎观测")
    note(board, 0, "**${experiment} / ${workload} / ${qps} QPS**　同输入、同发送计划的配对回放。"
         "蓝色为基线，绿色为投机。实验 demo 为合成数据。缺少完整配对时不作收益判断。")
    valid = "sde_report_valid{" + CASE + "}"
    passed = "sde_report_pass{" + CASE + "} and (" + valid + " == 1)"
    stat(board, (0, 3, 4, 4), "证据完整性", valid,
         labels=[(1, "完整", "green"), (0, "不足", "orange")])
    stat(board, (4, 3, 4, 4), "验收结果", passed,
         labels=[(1, "通过", "green"), (0, "未通过", "red")])
    stat(board, (8, 3, 4, 4), "配对回放组数", "sde_report_pairs{" + CASE + "}")
    for i, (bound, name) in enumerate([("point", "每卡达标吞吐变化"),
                                       ("lower", "95% 区间下界"), ("upper", "95% 区间上界")]):
        stat(board, (12+4*i, 3, 4, 4), name,
             'sde_report_gain_ratio{' + CASE + ',bound="' + bound + '"} '
             'and on(experiment,workload,qps) (' + valid + ' == 1)', "percentunit", signed=True)
    panels = [
        ("每卡达标吞吐", "goodput_per_card", "suffix:req/s/卡", "含排空的达标请求速率除以该组分配卡数。"),
        ("全部请求达标率", "slo_ratio", "percentunit", "失败、不可测量和超出任一服务预算均不达标。"),
        ("每百万达标输出成本", "cost_per_million", "short", "两组使用同一币种，成本越低越好。无达标输出时缺省。"),
        ("首字时延 p95", "ttft_p95_ms", "ms", "实际发送至首个内容回包。"),
        ("每个输出 token 时延 p95", "tpot_p95_ms", "ms", "先计算每请求 TPOT。单 token 请求不参与分位数。"),
        ("末字时延 p95", "e2e_p95_ms", "ms", "请求级端到端完成时间，按成功请求计算。"),
        ("最长可见停顿 p99", "max_gap_p99_ms", "ms", "每请求最长可见回包间隔的 p99。"),
        ("总输出速率", "output_tps", "suffix:tok/s", "成功请求的输出量，缺少 usage 时不进行猜测。"),
        ("达标输出速率", "good_tps", "suffix:tok/s", "仅计入满足联合时延条件的请求输出。"),
        ("发送请求数", "requests", "short", "核对相同请求计划。仅数量一致不足以证明逐请求配对。"),
        ("请求成功率", "success_ratio", "percentunit", "正常完成数除以全部发送请求数。"),
        ("达标请求速率", "goodput_rps", "reqps", "达标请求数除以完整测量时间。"),
        ("分配卡数", "cards", "suffix:卡", "组资源占用，包含草稿、目标和预填充分摊。"),
        ("计量不完整的成功请求", "unmeasurable", "short", "有成功响应，缺流式内容时延或 token 数等必要证据。"),
        ("压测端发送延迟 p99", "lag_p99_ms", "ms", "过大的调度滞后会污染开环条件。"),
    ]
    for i, (title, metric, unit, desc) in enumerate(panels):
        compare(board, ((i % 3) * 8, 7 + (i // 3) * 5, 8, 5), title, metric, unit, desc)
    add(board, "stat", (0, 32, 10, 5), "按配置验收的主指标改善",
        desc="goodput_per_card 表示达标吞吐增长，e2e_p95_ms 表示末字 p95 下降。正数均为改善。",
        queries=[('sde_report_score_ratio{' + CASE + ',bound="point"} and on(experiment,workload,qps) ('
                  + valid + ' == 1)', "{{primary}}")], unit="percentunit",
        options={"graphMode": "none", "textMode": "value_and_name", "colorMode": "none",
                 "reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": ""}})
    issue = "sde_report_issue{" + CASE + "}"
    add(board, "stat", (10, 32, 14, 5), "未通过或证据不足的原因",
        queries=[(issue + ' or label_replace((' + valid + ' unless on(experiment,workload,qps) ' +
                  issue + '), "reason", "无异常项", "experiment", ".+")', "{{reason}}")],
        options={"graphMode": "none", "textMode": "name", "colorMode": "none",
                 "reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": ""}})
    note(board, 37, "**解释结果**　每卡吞吐区间按整组配对重采样。验收还取决于选定主指标、质量、错误率、尾延迟与成本。"
         "中间结果可能变化，请等待回放完成。")
    for i, (metric, title, unit) in enumerate([
        ("goodput_per_card", "各负载的每卡达标请求速率", "suffix:req/s/卡"),
        ("slo_ratio", "各负载的达标率", "percentunit"),
    ]):
        add(board, "bargauge", (12*i, 40, 12, 8), title,
            desc="跨设定 QPS 概览。仅显示证据完整的档位。需要额外检查排队斜率才能判断稳定容量。",
            queries=[('sde_report_value{' + BUCKET + ',metric="' + metric + '",arm="' + arm +
                      '"} and on(experiment,workload,qps) (sde_report_valid{' + BUCKET + '} == 1)',
                      '{{qps}} QPS · ' + name)
                     for arm, name in [("base", "基线"), ("spec", "投机")]],
            overrides=[{"matcher": {"id": "byFrameRefID", "options": ref},
                        "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}}]}
                       for ref, color in [("A", "blue"), ("B", "green")]],
            unit=unit, min=0, **({"max": 1} if unit == "percentunit" else {}),
            options={"orientation": "horizontal", "displayMode": "basic", "valueMode": "text",
                     "reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": ""}})
    note(board, 48, "**原生离线批处理（所有实验，独立于上方筛选）**　按整批墙钟时间对比。"
         "离线批处理不包含流式首字、最长停顿和线上达标率。")
    for i, (title, expr, unit) in enumerate([
        ("每卡输出速率", 'sde_offline_value{metric="tokens_per_card"}', "suffix:tok/s/卡"),
        ("每百万输出成本", 'sde_offline_value{metric="cost_per_million"}', "short"),
        ("每卡吞吐变化", 'sde_offline_gain_ratio{bound="point"}', "percentunit"),
        ("独立配对组数", 'sde_offline_pairs', "short"),
    ]):
        legend = "{{experiment}} · {{workload}} · {{engine}}" + (" · {{arm}}" if i < 2 else "")
        add(board, "stat", ((i % 2) * 12, 51 + 6 * (i // 2), 12, 6), title,
            queries=[(expr, legend)], unit=unit, decimals=0 if i == 3 else 2,
            options={"graphMode": "none", "textMode": "value_and_name", "colorMode": "none",
                     "reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": ""}})
    add(board, "stat", (0, 63, 8, 6), "原生批处理输出核对",
        queries=[("sde_offline_matching_output", "{{experiment}} · {{workload}} · {{engine}}")],
        desc="每一对回放都必须有相同的输出摘要与 token 数。",
        mappings=[{"type": "value", "options": {
            "0": {"text": "不匹配", "color": "red"}, "1": {"text": "一致", "color": "green"}}}],
        options={"graphMode": "none", "textMode": "value_and_name", "colorMode": "value"})
    for i, (bound, title) in enumerate([("lower", "下界"), ("upper", "上界")]):
        add(board, "stat", (8 + 8*i, 63, 8, 6), "每卡吞吐变化 95% 区间" + title,
            queries=[('sde_offline_gain_ratio{bound="' + bound + '"}',
                      "{{experiment}} · {{workload}} · {{engine}}")],
            unit="percentunit", options={"graphMode": "none", "textMode": "value_and_name", "colorMode": "none"})
    return board


def line(board, coords, title, query, unit, desc="", *, ratio=False, legend="{{arm}} · {{engine}}"):
    add(board, "timeseries", coords, title, desc=desc, queries=[(query, legend)], unit=unit,
        options={"legend": {"displayMode": "list", "showLegend": True, "placement": "bottom"},
                 "tooltip": {"mode": "multi", "sort": "desc"}},
        custom={"lineWidth": 2, "fillOpacity": 7, "spanNulls": False, "showPoints": "auto"},
        min=0, **({"max": 1} if ratio else {}))


def live():
    board = dashboard("sde-live", "投机解码 · 流量与引擎", [
        picker("source", "流量来源", "sde_requests_total"),
        picker("experiment", "实验", 'sde_requests_total{source="${source:raw}"}'),
        picker("workload", "任务", 'sde_requests_total{' + EXPERIMENT + ',source="${source:raw}"}'),
        picker("engine", "引擎采集目标", "sde_engine_up", True),
    ], "sde-report", "切换到配对评估")
    note(board, 0, "**${source} / ${experiment} / ${workload}**　显示抓取窗口内请求计数的增量，默认分组观察 base 与 spec。"
         "离线批量导入请查看配对评估。曲线不代表因果收益。")

    def rate(metric):
        return "sum by (arm,engine) (rate(sde_" + metric + "_total{" + STREAM + "}[$__rate_interval]))"

    requests = rate("requests")
    for i, (title, metric, unit, ratio) in enumerate([
        ("请求速率", "requests", "reqps", False), ("达标请求速率", "good_requests", "reqps", False),
        ("联合达标率", "good_requests", "percentunit", True), ("输出速率", "output_tokens", "suffix:tok/s", False),
        ("达标输出速率", "good_tokens", "suffix:tok/s", False), ("请求成功率", "success", "percentunit", True),
    ]):
        expr = rate(metric) + (" / (" + requests + " > 0)" if ratio else "")
        line(board, (8*(i % 3), 3+8*(i // 3), 8, 8), title, expr, unit, ratio=ratio)

    for i, (title, metric, qt) in enumerate([
        ("首字时延 p95", "ttft", .95), ("每个输出 token 时延 p95", "tpot", .95),
        ("末字时延 p95", "e2e", .95), ("最长可见停顿 p99", "max_gap", .99),
        ("压测端发送延迟 p99", "lag", .99)
    ]):
        expr = (f"1000 * histogram_quantile({qt}, sum by (arm,engine,le) (rate(sde_{metric}_seconds_bucket"
                + "{" + STREAM + "}[$__rate_interval])))")
        line(board, (8*(i % 3), 19+8*(i // 3), 8, 8), title, expr, "ms",
             "窗口内直方图分位数为近似值。精确的离线比较使用逐请求配对评估。")
    line(board, (16, 27, 8, 8), "输出计数缺失率", rate("missing_tokens") + " / (" + requests + " > 0)",
         "percentunit", "缺失 token 数时，输出速率不能作为完整吞吐使用。", ratio=True)
    note(board, 35, "**引擎实例观测**　仅下方曲线使用引擎采集目标筛选。引擎可能同时承载多个任务，"
         "请勿把实例级数据归属于上方的单个实验。未启用或缺少计数器时留空。")

    def backend(metric):
        return "sde_engine_" + metric + "{" + BACKEND + "}"

    def erate(metric):
        return "rate(" + backend(metric + "_total") + "[$__rate_interval])"

    def fraction(numerator, denominator):
        return erate(numerator) + " / (" + erate(denominator) + " > 0)"

    for i, (title, metric, unit) in enumerate([
        ("引擎采集可用性", "up", "percentunit"), ("运行请求", "running", "short"),
        ("排队请求", "waiting", "short"), ("KV 缓存使用率", "kv_usage_ratio", "percentunit"),
    ]):
        line(board, (6*i, 38, 6, 7), title, backend(metric), unit, ratio=(unit == "percentunit"))

    more = [
        ("接受数 / 验证数", fraction("accepted_tokens", "verified_tokens"), "percentunit",
         "要求实际验证数，包含分支与裁剪时必须单独解释。"),
        ("接受数 / 提案数", fraction("accepted_tokens", "proposed_tokens"), "percentunit",
         "不同后端可能仅暴露调度提案计数，比较前请核对口径。"),
        ("实际每序列轮提交量", fraction("committed_tokens", "sequence_rounds"), "suffix:tok",
         "依赖提交埋点。包含未启用投机与回退轮。"),
        ("投机序列轮速率", erate("drafts"), "suffix:轮/s", "单个批次可能包含多条投机序列。"),
        ("引擎自报接受率", backend("acceptance_ratio"), "percentunit", "仅在引擎直接提供此值时可见。"),
        ("引擎自报接受长度", backend("acceptance_length"), "suffix:tok", "后端可能将额外的目标 token 计入长度。"),
    ]
    for i, (title, query, unit, desc) in enumerate(more):
        line(board, (8*(i % 3), 45+8*(i // 3), 8, 8), title, query, unit, desc, ratio=(unit == "percentunit"))
    line(board, (0, 61, 24, 9), "逐位置接受速率 · 位置从 0 开始", erate("accepted_position"),
         "suffix:tok/s", "这里是位置接受计数的速率。动态长度下各位置覆盖不同，不能直接当作条件概率。",
         legend="{{arm}} · {{engine}} · 位置 {{position}}")
    note(board, 70, "**昇腾独立诊断快照**　下方展示最近一次导入的单 rank 采样，不跟随上方流量筛选。"
         "请核对采样时间和对照配置。多流累计工作量不能相加还原总时延。")
    for i, (title, metric, legend, unit) in enumerate([
        ("每个提交 token 的累计算子时间", "sde_profile_kernel_work_seconds_per_token", "{{arm}}", "s"),
        ("各阶段 Step p95", "sde_profile_step_p95_seconds", "{{arm}} · {{component}}", "s"),
        ("窗口算子累计时间", "sde_profile_kernel_work_seconds", "{{arm}} · {{op_class}}", "s"),
        ("诊断文件更新时间", 'node_textfile_mtime_seconds{job="sde-profile"} * 1000', "{{file}}", "dateTimeAsIso"),
    ]):
        add(board, "stat", ((i % 2) * 12, 73 + 7 * (i // 2), 12, 7), title,
            queries=[(metric, legend)], unit=unit, decimals=3,
            options={"graphMode": "none", "textMode": "value_and_name", "colorMode": "none",
                     "reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": ""}})
    return board


if __name__ == "__main__":
    for factory in (report, live):
        doc = json.dumps(factory(), indent=2, ensure_ascii=False) + "\n"
        (OUTPUT / (factory.__name__ + ".json")).write_text(doc, encoding="utf8")
