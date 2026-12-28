"""Paired workload evaluation. Treat an entire replay as one sampling unit."""

import json
from collections import defaultdict, Counter
from bisect import bisect_right
from random import Random

from .schema import good, measurable, tpot

ARMS = ("base", "spec")


def ratio(x, y):
    return x / y if x is not None and y else None


def quantile(xs, p):
    values = sorted(x for x in xs if x is not None)
    if not values:
        return None
    i = (len(values) - 1) * p
    lo = int(i)
    return values[lo] + (values[min(lo + 1, len(values) - 1)] - values[lo]) * (i - lo)


def stats(groups, resource, slo):
    rows = [e for batch in groups for e in batch]
    n = len(rows)
    if not n:
        return {"requests": 0}
    elapsed = sum(max(e["end_s"] for e in batch) - min(e["start_s"] for e in batch) for batch in groups)
    successes = [e for e in rows if e["ok"]]
    passed = [e for e in successes if good(e, slo)]
    tokens = sum(e.get("output_tokens") or 0 for e in successes)
    kept = sum(e["output_tokens"] for e in passed)
    missing = sum(not measurable(e) for e in successes)
    cost = resource["hourly_cost"] * elapsed / 3600
    cards = resource["cards"]
    data = {
        "requests": n,
        "seconds": elapsed,
        "cards": cards,
        "success_ratio": len(successes) / n,
        "slo_ratio": len(passed) / n,
        "goodput_rps": ratio(len(passed), elapsed),
        "goodput_per_card": ratio(len(passed), elapsed * cards),
        "output_tps": ratio(tokens, elapsed) if all(e.get("output_tokens") for e in successes) else None,
        "good_tps": ratio(kept, elapsed),
        "cost_per_million": ratio(cost * 1e6, kept),
        "cost_per_1k_requests": ratio(cost * 1000, len(passed)),
        "unmeasurable": missing,
        "tokens": tokens,
        "lag_p99_ms": quantile((r.get("lag_ms") for r in rows), 0.99),
    }
    for name in ("ttft", "tpot", "e2e", "max_gap"):
        vals = [tpot(e) if name == "tpot" else e.get(name + "_ms") for e in successes]
        for p in (50, 95, 99):
            data[f"{name}_p{p}_ms"] = quantile(vals, p / 100)
    return data


def interval(pairs, primary, minimum):
    """Bootstrap the pooled rate ratio by resampling whole pairs."""
    if len(pairs) < minimum:
        return None
    cells = []
    for left, right in pairs:
        if not left.get(primary) or right.get(primary) is None or not left["seconds"] or not right["seconds"]:
            return None
        a, b = left["seconds"], right["seconds"]
        cells.append((left[primary] * a, a, right[primary] * b, b))

    def delta(sample):
        a, b, c, d = map(sum, zip(*sample))
        return c * b / (d * a) - 1

    rng = Random(8271)
    values = [delta(rng.choices(cells, k=len(cells))) for _ in range(2000)]
    return {"point": delta(cells), "lower": quantile(values, 0.025), "upper": quantile(values, 0.975)}


def pooled_p95(batches):
    """Return a quantile lookup on a multiset of whole runs without copying the samples."""
    vals = sorted({v for batch in batches for v in batch})

    def lookup(weights):
        def select(rank):
            lo, hi = 0, len(vals) - 1
            while lo < hi:
                mid = (lo + hi) // 2
                count = sum(w * bisect_right(batches[j], vals[mid]) for j, w in weights.items())
                if count <= rank:
                    lo = mid + 1
                else:
                    hi = mid
            return vals[lo]

        pos = (sum(w * len(batches[j]) for j, w in weights.items()) - 1) * 0.95
        i = int(pos)
        x = select(i)
        return x if pos == i else x + (select(i + 1) - x) * (pos - i)

    return lookup


def latency_interval(groups):
    # Recompute the same pooled p95 shown on Grafana, never the mean of p95s.
    lookups = []
    for arm in ARMS:
        batches = [sorted(e["e2e_ms"] for e in group[arm].values() if e["ok"]) for group in groups.values()]
        if any(not b or not b[-1] for b in batches):
            return None
        lookups.append(pooled_p95(batches))

    def reduction(weights):
        base, spec = (fn(weights) for fn in lookups)
        return 1 - spec / base if base else None

    rng = Random(8271)
    runs = range(len(groups))
    observed = reduction(Counter(runs))
    values = [reduction(Counter(rng.choices(runs, k=len(runs)))) for _ in range(2000)]
    if observed is None or None in values:
        return None
    return {"point": observed, "lower": quantile(values, 0.025), "upper": quantile(values, 0.975)}


def evaluate(rows, cfg, case=None):
    policy, res, slo = cfg["policy"], cfg["resources"], cfg["slo"]
    primary = policy["primary"]
    fields = ("experiment", "workload", "qps")
    key = {k: rows[0][k] for k in fields} if rows else dict(zip(fields, case))
    groups = defaultdict(lambda: {a: {} for a in ARMS})
    invalid, reject = set(), set()
    engines = {a: set() for a in ARMS}
    for e in rows:
        ids = groups[e["run"]][e["arm"]]
        if e["request_id"] in ids:
            invalid.add("duplicate_request")
        ids[e["request_id"]] = e
        engines[e["arm"]].add(e["engine"])
    if cfg.get("plan"):
        entry = next(
            (r for r in cfg["plan"] if r["workload"] == key["workload"] and r["qps"] == key["qps"]), None
        )
        if entry is None:
            invalid.add("unplanned_case")
        elif not rows:
            invalid.add("missing_planned_case")
        else:
            if len(groups) != entry["pairs"]:
                invalid.add("planned_pairs_mismatch")
            for arm in ARMS:
                if engines[arm] != {entry[arm + "_engine"]}:
                    invalid.add("planned_engine_mismatch")
                for group in groups.values():
                    offsets = sorted(
                        e["planned_offset_ms"]
                        for e in group[arm].values()
                        if e.get("planned_offset_ms") is not None
                    )
                    if any(abs(t - 1000 * i / entry["qps"]) > 0.01 for i, t in enumerate(offsets)):
                        invalid.add("planned_qps_mismatch")
                if any(len(group[arm]) != entry["requests_per_run"] for group in groups.values()):
                    invalid.add("planned_requests_mismatch")
    details = {a: stats([list(g[a].values()) for g in groups.values() if g[a]], res[a], slo) for a in ARMS}
    if any(len(names) != 1 for names in engines.values()):
        invalid.add("missing_or_mixed_engine")
    matched, exact_diff, primary_pairs = 0, 0, []
    windows = defaultdict(list)
    if any((r.get("planned_repeats") or 0) > len(groups) for r in rows):
        invalid.add("incomplete_repeats")
    for run in sorted(groups):
        b, s = (groups[run][arm] for arm in ARMS)
        if not b or b.keys() != s.keys():
            invalid.add("unpaired_request_ids")
            continue
        matched += 1
        if len(b) < policy["min_requests_per_run"]:
            invalid.add("short_run")
        for rid, left in b.items():
            right = s[rid]
            if not left.get("fingerprint") or left["fingerprint"] != right.get("fingerprint"):
                invalid.add("unverified_inputs")
            if left.get("planned_offset_ms") is None or left.get("planned_offset_ms") != right.get(
                "planned_offset_ms"
            ):
                invalid.add("different_schedule")
            if any(x.get("planned_requests") != len(b) for x in (left, right)):
                invalid.add("incomplete_plan")
            if any(x.get("lag_ms") is None for x in (left, right)):
                invalid.add("missing_lag")
            if (
                left.get("input_tokens") is not None
                and right.get("input_tokens") is not None
                and left["input_tokens"] != right["input_tokens"]
            ):
                invalid.add("different_input_tokenization")
            if left["ok"] and right["ok"] and policy["quality"] == "exact":
                if not left.get("output_hash") or not right.get("output_hash"):
                    invalid.add("missing_output_evidence")
                elif left["output_hash"] != right["output_hash"]:
                    exact_diff += 1
                if left.get("output_tokens") != right.get("output_tokens"):
                    invalid.add("different_output_tokenization")
            for e in (left, right):
                if e.get("error_kind") in ("concurrency_limit", "uncheckable"):
                    invalid.add(e["error_kind"])
                if not e["ok"]:
                    continue
                if not measurable(e):
                    invalid.add("missing_stream_or_usage")
                if policy["quality"] == "external" and e.get("quality_ok") is None:
                    invalid.add("missing_external_quality")
                if e.get("quality_ok") is False:
                    reject.add("quality_failure")
        pair = []
        for arm, events in zip(ARMS, (b, s)):
            batch = list(events.values())
            windows[arm].append((min(e["start_s"] for e in batch), max(e["end_s"] for e in batch)))
            origins = [
                1000 * e["start_s"] - e["planned_offset_ms"] - e["lag_ms"]
                for e in batch
                if e.get("planned_offset_ms") is not None and e.get("lag_ms") is not None
            ]
            if origins and max(origins) - min(origins) > 5:
                invalid.add("actual_schedule_mismatch")
            d = stats([batch], res[arm], slo)
            pair.append(d)
            if not d["seconds"]:
                invalid.add("invalid_window")
            if (d["lag_p99_ms"] or 0) > policy["max_lag_p99_ms"]:
                invalid.add("load_generator_lag")
            if arm == "base" and d["success_ratio"] < 1 - policy["max_error_ratio"]:
                invalid.add("unhealthy_baseline")
            if arm == "spec":
                if d["slo_ratio"] < policy["target_slo_ratio"]:
                    reject.add("slo_failed")
                if d["success_ratio"] < 1 - policy["max_error_ratio"]:
                    reject.add("errors")
        primary_pairs.append(pair)
    for spans in windows.values():
        spans.sort()
        if any(a[1] > b[0] for a, b in zip(spans, spans[1:])):
            invalid.add("overlapping_repeats")
    if exact_diff:
        reject.add("output_mismatch")
    if matched < policy["min_pairs"]:
        invalid.add("too_few_pairs")
    gain = score = None
    if not invalid:
        gain = interval(primary_pairs, "goodput_per_card", policy["min_pairs"])
        score = gain if primary == "goodput_per_card" else latency_interval(groups)
        if score and score["lower"] == score["upper"]:
            invalid.add("no_independent_variation")
        if score is None:
            invalid.add("undefined_score")
        else:
            if score["point"] < policy["min_gain"] or score["lower"] <= 0:
                reject.add("gain_not_demonstrated")
            for metric, limit, why in (
                ("max_gap_p99_ms", "max_gap_p99_regression", "tail_regression"),
                ("cost_per_million", "max_cost_regression", "cost_regression"),
            ):
                a, z = (details[arm][metric] for arm in ARMS)
                if a is None or z is None:
                    invalid.add("missing_" + metric)
                elif z > a * (1 + policy[limit]):
                    reject.add(why)
    return {
        **key,
        "engines": {a: sorted(val) for a, val in engines.items()},
        "pairs": matched,
        "valid": not invalid,
        "pass": not invalid and not reject,
        "status": "insufficient" if invalid else ("reject" if reject else "pass"),
        "invalid": sorted(invalid),
        "failed_checks": sorted(reject),
        "output_mismatches": exact_diff,
        "arms": details,
        "primary": primary,
        "score": score,
        "goodput_gain": gain,
    }


def reports(events, cfg):
    cases = defaultdict(list)
    for e in events:
        if e["source"] == "dataset":
            cases[e["experiment"], e["workload"], e["qps"]].append(e)
    for experiment in {k[0] for k in cases}:
        for item in cfg.get("plan", []):
            cases.setdefault((experiment, item["workload"], item["qps"]), [])
    return [evaluate(cases[key], cfg, key) for key in sorted(cases)]


def markdown(report):
    def fmt(x, pct=False):
        if x is None:
            return "—"
        return f"{x:.2%}" if pct else f"{x:.3f}"

    lines = [
        "# 投机解码配对评估",
        "",
        "仅统计数据集回放。吞吐按含排空的实际压测窗口计算。区间按独立回放组配对重采样。",
        "结果仅对所测负载有效。上线前需独立核验输出正确性、资源预算、稳态队列与泛化能力。",
        "",
    ]
    for case in report["cases"]:
        lines += [
            f"## {case['experiment']} / {case['workload']} / {case['qps']:g} QPS",
            "",
            f"结论 **{case['status']}**　配对组数 {case['pairs']}　主指标 {case['primary']}",
            "",
        ]
        gain = case["score"]
        if gain:
            lines.append(
                "改善 "
                + fmt(gain["point"], True)
                + "，95% 区间 ["
                + fmt(gain["lower"], True)
                + ", "
                + fmt(gain["upper"], True)
                + "]。"
            )
        for reason in case["invalid"] + case["failed_checks"]:
            lines.append("- " + reason)
        lines += [
            "",
            "|组别|引擎|请求|达标率|达标 req/s/卡|输出 tok/s|TTFT p95|TPOT p95|E2E p95|停顿 p99|成本/百万达标 token|",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for arm, data in case["arms"].items():
            vals = [
                arm,
                ", ".join(case["engines"][arm]),
                str(data["requests"]),
                fmt(data.get("slo_ratio"), True),
            ]
            vals += [
                fmt(data.get(metric))
                for metric in (
                    "goodput_per_card",
                    "output_tps",
                    "ttft_p95_ms",
                    "tpot_p95_ms",
                    "e2e_p95_ms",
                    "max_gap_p99_ms",
                    "cost_per_million",
                )
            ]
            lines.append("|" + "|".join(vals) + "|")
        lines += ["", "时延单位为毫秒。配对输出不一致数 " + str(case["output_mismatches"]), ""]
    for case in report.get("offline", []):
        lines += [
            f"## 原生离线 · {case['experiment']} / {case['workload']} / {case['engine']}",
            "",
            f"独立批处理配对 {case['pairs']} 组，输出摘要一致 {case['matching_output']}。不估计流式 SLO。",
            "",
            "|组别|输出 tok/s|每卡 tok/s|成本/百万 token|",
            "|---|---:|---:|---:|",
        ]
        for arm, data in case["arms"].items():
            lines.append(
                "|"
                + arm
                + "|"
                + "|".join(fmt(data[k]) for k in ("output_tps", "tokens_per_card", "cost_per_million"))
                + "|"
            )
        gain = case["gain"]
        lines += [
            "",
            (
                "每卡吞吐变化 "
                + fmt(gain["point"], True)
                + "，95% 区间 ["
                + fmt(gain["lower"], True)
                + ", "
                + fmt(gain["upper"], True)
                + "]。"
            )
            if gain
            else "输出不一致、配置混用或样本不足，不给出收益区间。",
            "",
        ]
    lines += [
        "## 评测口径",
        "",
        "```json",
        json.dumps(report["config"], ensure_ascii=False, indent=2),
        "```",
        "",
    ]
    return "\n".join(lines)
