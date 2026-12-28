"""Validation at the measurement boundary. No content or free-form tags."""

import math
import re
from copy import deepcopy
from pathlib import Path

import yaml

DEFAULTS = {
    "manifest": {
        "target": "unspecified",
        "tokenizer": "unspecified",
        "hardware": "unspecified",
        "runtime": "unspecified",
        "precision": "unspecified",
        "cache_policy": "unspecified",
        "base_revision": "unspecified",
        "spec_revision": "unspecified",
        "dataset": "unspecified",
    },
    "slo": {"ttft_ms": 500, "tpot_ms": 30, "e2e_ms": 6000, "max_gap_ms": 150},
    "resources": {arm: {"cards": 2, "hourly_cost": 20} for arm in ("base", "spec")},
    "policy": {
        "quality": "exact",
        "min_pairs": 5,
        "min_requests_per_run": 100,
        "target_slo_ratio": 0.95,
        "max_error_ratio": 0.01,
        "max_lag_p99_ms": 100,
        "max_gap_p99_regression": 0.10,
        "max_cost_regression": 0.05,
        "min_gain": 0.05,
        "primary": "goodput_per_card",
    },
    "plan": [],
    "limits": {"max_series": 256, "max_cases": 128, "online_retention_hours": 24},
}
LABELS = ("experiment", "source", "engine", "arm", "workload")
KEY = ("experiment", "source", "workload", "qps", "run", "arm", "request_id")
FIELDS = set(
    KEY
    + (
        "engine",
        "start_s",
        "end_s",
        "ok",
        "output_tokens",
        "input_tokens",
        "error_kind",
        "stream",
        "ttft_ms",
        "max_gap_ms",
        "e2e_ms",
        "quality_ok",
        "fingerprint",
        "output_hash",
        "lag_ms",
        "planned_requests",
        "planned_repeats",
        "planned_offset_ms",
    )
)
LABEL_RE = re.compile(r"[a-zA-Z0-9_.-]{1,64}")


def check(test, message):
    if not test:
        raise ValueError(message)


def number(value, field, limit=1e12):
    check(
        type(value) in (float, int) and 0 <= value <= limit and math.isfinite(value),
        f"invalid nonnegative number for {field}",
    )
    return value


def config(path=None, *, overrides=None):
    data = deepcopy(DEFAULTS)

    def merge(dst, src):
        check(isinstance(src, dict), "expected a YAML object")
        for key, val in src.items():
            check(key in dst, f"unknown setting {key}")
            if isinstance(dst[key], dict):
                merge(dst[key], val)
            elif isinstance(dst[key], list):
                check(isinstance(val, list), "plan must be a list")
                dst[key] = deepcopy(val)
            elif isinstance(dst[key], str):
                check(
                    isinstance(val, str) and 0 < len(val) <= 256 and val.isprintable(),
                    f"invalid value for {key}",
                )
                dst[key] = val
            else:
                dst[key] = number(val, key)

    if path:
        merge(data, yaml.safe_load(Path(path).read_text(encoding="utf8")))
    if overrides is not None:
        merge(data, overrides)
    p = data["policy"]
    check(p["primary"] in ("goodput_per_card", "e2e_p95_ms"), "invalid policy.primary")
    check(p["quality"] in ("exact", "external"), "invalid policy.quality")
    check(0 < p["target_slo_ratio"] <= 1 and p["max_error_ratio"] <= 1, "invalid ratio")
    for x in [*data["limits"].values(), p["min_requests_per_run"], p["min_pairs"]]:
        check(type(x) is int and x > 0, "expected a positive integer")
    check(p["min_pairs"] >= 2, "at least 2 independent pairs required")
    seen = set()
    check(len(data["plan"]) <= data["limits"]["max_cases"], "plan exceeds case limit")
    for row in data["plan"]:
        check(
            isinstance(row, dict)
            and set(row) == {"workload", "qps", "pairs", "requests_per_run", "base_engine", "spec_engine"},
            "invalid plan entry",
        )
        for field in ("workload", "base_engine", "spec_engine"):
            check(isinstance(row[field], str) and LABEL_RE.fullmatch(row[field]), f"invalid plan {field}")
        check(number(row["qps"], "qps", 1e7) > 0, "plan qps must be positive")
        for field in ("pairs", "requests_per_run"):
            check(type(row[field]) is int and row[field] >= p["min_" + field], f"invalid plan {field}")
        key = row["workload"], row["qps"]
        check(key not in seen, "duplicate workload and qps in plan")
        seen.add(key)
    for item in data["resources"].values():
        check(min(item.values()) > 0, "positive card count and total hourly cost required")
    return data


def validate(obj):
    check(isinstance(obj, dict) and not set(obj).difference(FIELDS), "invalid or unknown event field")
    e = dict(obj)
    for name in LABELS + ("run",):
        val = e.get(name)
        check(isinstance(val, str) and LABEL_RE.fullmatch(val), f"invalid {name}")
    check(
        isinstance(e.get("request_id"), str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", e["request_id"]),
        "invalid request_id",
    )
    check(e["source"] in ("dataset", "online") and e["arm"] in ("base", "spec"), "invalid source or arm")
    e["qps"] = float(number(e.get("qps", 0), "qps", 1e7))
    check((e["source"] == "dataset") == (e["qps"] > 0), "dataset qps must be positive, online qps must be 0")
    check(number(e.get("start_s"), "start_s") <= number(e.get("end_s"), "end_s"), "end precedes start")
    check(type(e.get("ok")) is bool, "ok must be a boolean")
    for key in ("stream", "quality_ok"):
        check(e.get(key) is None or type(e[key]) is bool, f"invalid {key}")
    if e.get("error_kind") is not None:
        check(isinstance(e["error_kind"], str) and LABEL_RE.fullmatch(e["error_kind"]), "invalid error_kind")
    for key in ("input_tokens", "output_tokens", "planned_requests", "planned_repeats"):
        if e.get(key) is not None:
            check(type(e[key]) is int and 0 <= e[key] <= 100_000_000, f"invalid {key}")
    for key in ("fingerprint", "output_hash"):
        val = e.get(key)
        check(
            val is None or (isinstance(val, str) and re.fullmatch("[a-fA-F0-9]{64}", val)),
            f"{key} must be a SHA-256 hex digest",
        )
    for key in ("ttft_ms", "max_gap_ms", "e2e_ms", "lag_ms", "planned_offset_ms"):
        if e.get(key) is not None:
            number(e[key], key)
    if e["ok"]:
        check(e.get("e2e_ms") is not None, "successful request requires e2e_ms")
        check(e["e2e_ms"] <= (e["end_s"] - e["start_s"]) * 1000 + 1, "duration shorter than e2e_ms")
        check(
            (e.get("ttft_ms") or 0) + (e.get("max_gap_ms") or 0) <= e["e2e_ms"] + 0.01,
            "first token plus max gap exceeds end-to-end time",
        )
    return e


def tpot(e):
    n, ttft = e.get("output_tokens"), e.get("ttft_ms")
    if e["ok"] and n and n > 1 and ttft is not None:
        return max(0.0, (e["e2e_ms"] - ttft) / (n - 1))
    return None


def measurable(e):
    return bool(
        e.get("output_tokens")
        and e.get("stream") is True
        and e.get("ttft_ms") is not None
        and e.get("max_gap_ms") is not None
    )


def good(e, slo):
    return (
        e["ok"]
        and measurable(e)
        and e.get("quality_ok") is not False
        and all(e[k] <= slo[k] for k in ("ttft_ms", "e2e_ms", "max_gap_ms"))
        and (tpot(e) or 0) <= slo["tpot_ms"]
    )
