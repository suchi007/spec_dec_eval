"""Read one Ascend profiler rank. Kernel sums measure work, not critical path."""

import argparse
import csv
from collections import defaultdict
import json
import math
from pathlib import Path
import re
import statistics

from prometheus_client import CollectorRegistry, Gauge, write_to_textfile


def _column(columns, names, required=False):
    for col in columns:
        if _normalize(col) in names:
            return col
    if required:
        raise ValueError(f"missing column {names}")


def _normalize(s):
    return re.sub(r"\s+", "", s.lower()).replace("μ", "u").replace("µ", "u")


def _timing_column(columns, names):
    for col in columns:
        for unit, factor in (("ns", 0.001), ("us", 1), ("ms", 1000), ("s", 1e6)):
            if _normalize(col) in {f"{name}({unit})" for name in names}:
                return col, factor
    return None


def _microseconds(val, factor):
    number = float(val) * factor
    if not math.isfinite(number) or number < 0:
        raise ValueError("invalid duration")
    return number


def _stage(name):
    text = name.lower()
    for stage, expr in [
        ("communication", r"hccl|allreduce|alltoall|allgather|reducescatter"),
        ("attention", r"attention|flashmla"),
        ("matmul", r"matmul|gemm"),
        ("copy", r"memcpy|memset|transdata"),
        ("selection", r"topk|sampling|argmax|sort"),
        ("kv", r"reshapeandcache|pagedcache|kvcache"),
    ]:
        if re.search(expr, text):
            return stage
    return "other"


def summarize(directory, *, tokens=None, top=10, step_unit=None):
    if tokens is not None and tokens <= 0:
        raise ValueError("committed tokens must be positive")
    kernels = defaultdict(float)
    counts = defaultdict(int)
    stages = defaultdict(float)
    with (directory / "kernel_details.csv").open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        columns = reader.fieldnames or []
        name = _column(columns, {"name", "opname", "kernelname"}, True)
        op = _column(columns, {"type", "optype", "kerneltype"})
        column = _timing_column(columns, {"duration", "taskduration"})
        if not column:
            raise ValueError("kernel duration needs explicit ns/us/ms/s units")
        duration, scale = column
        for row in reader:
            key = row[name].strip()
            elapsed = _microseconds(row[duration], scale)
            kernels[key] += elapsed
            counts[key] += 1
            stages[_stage(key + " " + (row[op] if op else ""))] += elapsed
    if not counts:
        raise ValueError("empty kernel_details.csv")
    steps = {}
    step_file = directory / "step_trace_time.csv"
    if step_file.exists():
        with step_file.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            fields = {}
            for stage, title in (
                ("compute", "computing"),
                ("free", "free"),
                ("communication", "communication"),
                ("overlap", "overlapped"),
                ("uncovered", "communication(notoverlapped)"),
            ):
                pair = _timing_column(reader.fieldnames or [], {title})
                if pair:
                    fields[stage] = pair
                elif step_unit:
                    col = _column(reader.fieldnames or [], {title})
                    if col:
                        fields[stage] = (col, {"ns": 0.001, "us": 1, "ms": 1000, "s": 1e6}[step_unit])
            data = defaultdict(list)
            for row in reader:
                for stage, (col, scale) in fields.items():
                    if row[col].strip() not in {"", "N/A", "-"}:
                        data[stage].append(_microseconds(row[col], scale))
            steps = {
                k: {
                    "count": len(vals),
                    "mean_us": statistics.mean(vals),
                    "p95_us": sorted(vals)[math.ceil(0.95 * len(vals)) - 1],
                }
                for k, vals in data.items()
            }
    return {
        "mode": "diagnostic",
        "kernel_work_us": sum(kernels.values()),
        "calls": sum(counts.values()),
        "kernel_work_us_per_token": sum(kernels.values()) / tokens if tokens else None,
        "by_operator_class_us": dict(stages),
        "steps": steps,
        "top": [
            {"kernel": k, "work_us": val, "calls": counts[k]}
            for k, val in sorted(kernels.items(), key=lambda x: -x[1])[:top]
        ],
    }


def publish(summary, arm, path):
    registry = CollectorRegistry()
    kernel = Gauge(
        "sde_profile_kernel_work_seconds",
        "Accumulated kernel work in one diagnostic window.",
        ["arm", "op_class"],
        registry=registry,
    )
    for name, value in summary["by_operator_class_us"].items():
        kernel.labels(arm, name).set(value / 1e6)
    step = Gauge(
        "sde_profile_step_p95_seconds",
        "Profiler step duration p95 by component.",
        ["arm", "component"],
        registry=registry,
    )
    for name, data in summary["steps"].items():
        step.labels(arm, name).set(data["p95_us"] / 1e6)
    if summary["kernel_work_us_per_token"] is not None:
        g = Gauge(
            "sde_profile_kernel_work_seconds_per_token",
            "Kernel work per committed token.",
            ["arm"],
            registry=registry,
        )
        g.labels(arm).set(summary["kernel_work_us_per_token"] / 1e6)
    write_to_textfile(str(path), registry)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("--tokens", type=int, help="committed tokens in this same trace window")
    p.add_argument("--arm", required=True, choices=["base", "spec"])
    p.add_argument(
        "--step-unit",
        choices=["ns", "us", "ms", "s"],
        help="unit of step columns without an explicit suffix",
    )
    p.add_argument("--prom-out", type=Path, help="node_exporter textfile path")
    a = p.parse_args()
    result = summarize(a.directory, tokens=a.tokens, step_unit=a.step_unit)
    if a.prom_out:
        publish(result, a.arm, a.prom_out)
    print(json.dumps({"arm": a.arm, **result}, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
