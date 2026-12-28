"""Bounded labels for online counters and durable, paired report snapshots."""

from prometheus_client import Counter, Histogram
from prometheus_client.core import GaugeMetricFamily

from .schema import LABELS, good, tpot

BUCKETS = (
    0.0005,
    0.001,
    0.0025,
    0.005,
    0.01,
    0.015,
    0.02,
    0.03,
    0.05,
    0.075,
    0.1,
    0.15,
    0.25,
    0.5,
    1,
    2,
    3,
    5,
    10,
    20,
    30,
    60,
    120,
    300,
)
COUNTERS = ("requests", "success", "good_requests", "output_tokens", "good_tokens", "missing_tokens")
HISTS = ("ttft", "tpot", "e2e", "max_gap", "lag")


class Measurements:
    def __init__(self, registry, store):
        self.slo = store.cfg["slo"]
        self.counters = {
            k: Counter("sde_" + k, k + " since collector startup", LABELS, registry=registry)
            for k in COUNTERS
        }
        self.hists = {
            k: Histogram(
                "sde_" + k + "_seconds", k + " in seconds", LABELS, registry=registry, buckets=BUCKETS
            )
            for k in HISTS
        }
        registry.register(Snapshot(store))

    def record(self, event):
        labels = [event[k] for k in LABELS]
        ok = event["ok"]
        passed = good(event, self.slo)
        tokens = (event.get("output_tokens") or 0) if ok else 0
        for field, value in zip(
            COUNTERS, (1, int(ok), int(passed), tokens, tokens if passed else 0, int(ok and not tokens))
        ):
            self.counters[field].labels(*labels).inc(value)
        for k, hist in self.hists.items():
            value = tpot(event) if k == "tpot" else event.get(k + "_ms")
            if value is not None and (ok or k == "lag"):
                hist.labels(*labels).observe(value / 1000)


class Snapshot:
    def __init__(self, store):
        self.store = store

    def collect(self):
        labels = ["experiment", "workload", "qps"]
        extra = {
            "pairs": [],
            "valid": [],
            "pass": [],
            "value": ["arm", "metric"],
            "gain_ratio": ["bound"],
            "score_ratio": ["primary", "bound"],
            "issue": ["reason"],
        }
        families = {
            name: GaugeMetricFamily(
                "sde_report_" + name, "Dataset paired report " + name, labels=labels + fields
            )
            for name, fields in extra.items()
        }
        report = self.store.report()
        for case in report["cases"]:
            base = [case["experiment"], case["workload"], str(case["qps"]).removesuffix(".0")]
            for k in ("pairs", "valid", "pass"):
                families[k].add_metric(base, int(case[k]))
            for arm, values in case["arms"].items():
                for k, v in values.items():
                    if v is not None:
                        families["value"].add_metric(base + [arm, k], v)
            for k, v in (case["goodput_gain"] or {}).items():
                families["gain_ratio"].add_metric(base + [k], v)
            for k, v in (case["score"] or {}).items():
                families["score_ratio"].add_metric(base + [case["primary"], k], v)
            for reason in case["invalid"] + case["failed_checks"]:
                families["issue"].add_metric(base + [reason], 1)
        yield from families.values()
        keys = ["experiment", "workload", "engine"]
        native = {
            k: GaugeMetricFamily("sde_offline_" + k, "Native batch evaluation " + k, labels=keys + extra)
            for k, extra in {
                "pairs": [],
                "value": ["arm", "metric"],
                "gain_ratio": ["bound"],
                "matching_output": [],
            }.items()
        }
        for case in report["offline"]:
            base = [case[k] for k in keys]
            for key in ("pairs", "matching_output"):
                native[key].add_metric(base, int(case[key]))
            for arm, data in case["arms"].items():
                for name, val in data.items():
                    native["value"].add_metric(base + [arm, name], val)
            for name, value in (case["gain"] or {}).items():
                native["gain_ratio"].add_metric(base + [name], value)
        yield from native.values()
