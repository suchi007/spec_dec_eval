"""Aggregate one contiguous, decode-only window from one logical replica.

See docs/methodology.md for event semantics. This is an offline diagnostic, not an SLO scorer.
"""

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import sys

TIMES = (
    "verify_us",
    "draft_us",
    "target_wait_us",
    "comm_uncovered_us",
    "kv_update_us",
    "sampler_us",
    "host_sync_us",
    "device_free_us",
)
ASYNC = {"hit", "late", "key_miss", "invalid", "unavailable"}


def div(x, y):
    return x / y if y else None


def quant(xs, q):
    if not xs:
        return None
    u = (len(xs) - 1) * q
    i = int(u)
    return xs[i] + (xs[math.ceil(u)] - xs[i]) * (u - i)


def distribution(values):
    xs = sorted(values)
    return {
        "count": len(xs),
        "mean": div(sum(xs), len(xs)),
        **{f"p{p}": quant(xs, p / 100) for p in (50, 95, 99)},
    }


def need(condition, msg):
    if not condition:
        raise ValueError(msg)


def integer(obj, key, lo=0):
    v = obj.get(key)
    need(type(v) is int and v >= lo, f"{key} 应为不小于 {lo} 的整数")
    return v


def label(obj, key):
    s = obj.get(key)
    need(isinstance(s, str) and s.strip(), f"{key} 应为非空字符串")
    return s


def summarize(lines):
    totals = Counter()
    times = defaultdict(list)
    paths = defaultdict(Counter)
    graph = Counter()
    lengths = Counter()
    commits = Counter()
    positions = defaultdict(Counter)
    last_round = {}
    run = end = prev_batch = mode = None
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            need(isinstance(row, dict), "每行应为一个批次对象")
            name, kind = label(row, "run"), label(row, "mode")
            need(kind in ("timing", "diagnostic"), "mode 仅允许 timing 或 diagnostic")
            if run is None:
                run, mode = name, kind
            need((name, kind) == (run, mode), "单文件不得混合运行或采集模式")
            bid = integer(row, "batch_id")
            need(prev_batch is None or bid == prev_batch + 1, "批次重复、乱序或不连续")
            prev_batch = bid
            start = integer(row, "begin_us")
            need(end is None or start == end, "提交区间重叠或有缺口")
            end = integer(row, "end_us")
            need(end > start, "区间长度必须为正")
            elapsed = end - start
            expanded = integer(row, "target_rows", 1)
            padding = integer(row, "padding_rows")
            need(padding < expanded, "填充行数越界")
            seqs = row.get("seqs")
            need(isinstance(seqs, list) and seqs, "缺少解码序列")
            graph[label(row, "graph")] += 1
            times["batch_wall_us"].append(elapsed)
            times["batch_size"].append(len(seqs))
            for key in TIMES:
                x = row.get(key)
                if x is not None:
                    need(type(x) in (int, float) and math.isfinite(x) and x >= 0, key + " 无效")
                    times[key].append(x)
            totals.update(batches=1, wall_us=elapsed, target_rows=expanded, padding_rows=padding)
            seen = set()
            for s in seqs:
                need(isinstance(s, dict), "seqs 需要对象")
                req, rid = label(s, "req"), integer(s, "round")
                need(req not in seen, "同批请求重复")
                seen.add(req)
                need(req not in last_round or rid == last_round[req] + 1, "请求轮号不连续或重复")
                last_round[req] = rid
                tag, shape = label(s, "outcome"), label(s, "shape")
                need(tag in ASYNC | {"sync", "off"}, "未知的 outcome")
                need(shape in ("chain", "tree", "ar"), "未知的 shape")
                integer(s, "context")
                k, p, v, a, c = (
                    integer(s, key) for key in ("k", "proposed", "verified", "accepted", "committed")
                )
                need(a <= k <= v <= p and c <= a + 1, "提案、验证、接受或提交计数不一致")
                need((shape == "ar") == (v == 0), "普通解码须为零验证候选")
                need(shape != "chain" or v == k, "单链需用实际送验长度 K")
                need(shape != "tree" or k > 0, "树深度必须为正")
                need(tag != "hit" or v > 0, "命中必须采用候选")
                need(tag != "off" or shape == "ar", "关闭投机时必须为普通解码")
                vals = dict(
                    sequence_rounds=1,
                    proposed=p,
                    verified=v,
                    accepted=a,
                    committed=c,
                    spec_rounds=int(v > 0),
                    async_attempts=int(tag in ASYNC),
                    async_hits=int(tag == "hit"),
                    truncated=int(c < a + 1),
                )
                totals.update(vals)
                paths[tag].update(vals)
                lengths[k] += 1
                commits[c] += 1
                if shape == "chain":
                    totals["chains"] += 1
                    for i in range(1, k + 1):
                        positions[i].update(offered=1, reached=int(a >= i - 1), passed=int(a >= i))
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError(f"第 {lineno} 行 {exc}") from exc
    need(run is not None, "空文件")
    n, c = totals["sequence_rounds"], totals["committed"]

    def path_summary(cnt):
        return {
            "rounds": cnt["sequence_rounds"],
            "share": cnt["sequence_rounds"] / n,
            "tau": cnt["committed"] / cnt["sequence_rounds"],
            "accepted_over_verified": div(cnt["accepted"], cnt["verified"]),
        }

    return {
        "run": run,
        "mode": mode,
        "scope": "one_replica_decode_only",
        "counts": dict(totals),
        "tau_all": c / n,
        "spec_coverage": totals["spec_rounds"] / n,
        "selected_on_time_per_async_attempt": div(totals["async_hits"], totals["async_attempts"]),
        "accepted_over_verified": div(totals["accepted"], totals["verified"]),
        "accepted_over_proposed": div(totals["accepted"], totals["proposed"]),
        "throughput_tok_s": 1e6 * c / totals["wall_us"],
        "target_rows_per_committed": div(totals["target_rows"], c),
        "padding_fraction": totals["padding_rows"] / totals["target_rows"],
        "graph_batches": dict(graph),
        "k_histogram": dict(lengths),
        "committed_histogram": dict(commits),
        "by_outcome": {tag: path_summary(cnt) for tag, cnt in paths.items()},
        "chain_positions": {
            str(i): {
                **cnt,
                "passed_per_chain_round": cnt["passed"] / totals["chains"],
                "passed_per_offered": div(cnt["passed"], cnt["offered"]),
                "passed_given_reached": div(cnt["passed"], cnt["reached"]),
            }
            for i, cnt in positions.items()
        },
        "batch_distributions": {k: distribution(v) for k, v in times.items()},
        "missing_or_partial_timing_fields": [k for k in TIMES if len(times[k]) < totals["batches"]],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rounds", type=Path)
    args = parser.parse_args()
    try:
        with args.rounds.open(encoding="utf-8-sig") as fp:
            data = summarize(fp)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    json.dump(data, sys.stdout, ensure_ascii=False, indent=2, allow_nan=False)
    print()


if __name__ == "__main__":
    main()
