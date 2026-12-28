"""Native batch APIs have an elapsed window, never invent per-request latency."""

import re
from collections import defaultdict

from .report import interval
from .schema import LABEL_RE, check, number

FIELDS = {
    "mode",
    "arm",
    "seconds",
    "requests",
    "output_tokens",
    "fingerprint",
    "output_hash",
    "tokens_s",
    "verified_tokens",
    "accepted_tokens",
    "drafts",
    "k",
    "ep",
    "dp",
    "cp",
}
KEYS = ("experiment", "workload", "engine", "run")


def validate_pair(pair):
    check(isinstance(pair, dict) and set(pair) == set(KEYS) | {"base", "spec"}, "invalid offline pair")
    for key in KEYS:
        check(isinstance(pair[key], str) and LABEL_RE.fullmatch(pair[key]), f"invalid {key}")
    for arm in ("base", "spec"):
        x = pair[arm]
        check(isinstance(x, dict) and not set(x) - FIELDS, "unexpected summary key")
        check(x.get("mode") == "offline" and x.get("arm") == arm, "expected unprofiled offline arm")
        for key in ("fingerprint", "output_hash"):
            check(isinstance(x.get(key), str) and re.fullmatch("[0-9a-f]{64}", x[key]), f"bad {key}")
        for key in ("requests", "output_tokens"):
            check(type(x.get(key)) is int and 0 < x[key] < 10**12, f"bad {key}")
        check(number(x.get("seconds"), "seconds") > 0, "empty window")
        for key in ("k", "ep", "dp", "cp", "accepted_tokens", "verified_tokens", "drafts"):
            if key in x:
                check(type(x[key]) is int and 0 <= x[key] <= 10**12, f"bad {key}")
        if "tokens_s" in x:
            number(x["tokens_s"], "tokens_s")
    for key in ("fingerprint", "requests"):
        check(pair["base"][key] == pair["spec"][key], "mismatched offline workload")


def summarize_offline(rows, cfg):
    groups = defaultdict(list)
    for row in rows:
        groups[row["experiment"], row["workload"], row["engine"]].append(row)
    for (experiment, workload, engine), samples in sorted(groups.items()):
        arms = {}
        comparable = all(
            row["base"][key] == row["spec"][key]
            for row in samples
            for key in ("output_hash", "output_tokens")
        )
        settings = {
            arm: {tuple(row[arm].get(k) for k in ("k", "dp", "ep", "cp")) for row in samples}
            for arm in ("base", "spec")
        }
        consistent = all(len(values) == 1 for values in settings.values())
        policy = cfg[experiment]["policy"]
        resources = cfg[experiment]["resources"]
        enough = all(s["base"]["requests"] >= policy["min_requests_per_run"] for s in samples)
        pairs = []
        for s in samples:
            pairs.append(
                [
                    {
                        "seconds": s[a]["seconds"],
                        "tokens_per_card": s[a]["output_tokens"] / s[a]["seconds"] / resources[a]["cards"],
                    }
                    for a in ("base", "spec")
                ]
            )
        for arm, resource in resources.items():
            elapsed = sum(x[arm]["seconds"] for x in samples)
            tokens = sum(x[arm]["output_tokens"] for x in samples)
            arms[arm] = {
                "requests": sum(x[arm]["requests"] for x in samples),
                "tokens": tokens,
                "seconds": elapsed,
                "output_tps": tokens / elapsed,
                "tokens_per_card": tokens / elapsed / resource["cards"],
                "cost_per_million": resource["hourly_cost"] * elapsed / 3600 * 1e6 / tokens,
            }
        gain = (
            interval(pairs, "tokens_per_card", policy["min_pairs"])
            if comparable and enough and consistent
            else None
        )
        yield {
            "experiment": experiment,
            "workload": workload,
            "engine": engine,
            "pairs": len(samples),
            "matching_output": comparable,
            "consistent_settings": consistent,
            "variants": {
                arm: [dict(zip(("k", "dp", "ep", "cp"), x)) for x in sorted(values, key=str)]
                for arm, values in settings.items()
            },
            "arms": arms,
            "gain": gain,
        }
