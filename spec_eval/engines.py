"""Prometheus engine adapters and a driver-side hook for decode telemetry.

Raw engine data stays separate from request scoring. Never synthesize counters
from windowed gauges, or expose per-request / arbitrary source labels.
"""

import asyncio
import logging
import math
import os
import re
import threading
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import yaml
from prometheus_client import CollectorRegistry, start_http_server
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.parser import text_string_to_metric_families

LOG = logging.getLogger(__name__)
MAX_POSITION = 256
MAX_SERIES = 8192
MAX_BODY = 8 * 1024 * 1024
COUNTERS = {
    "drafts": "Sequence steps with a nonempty speculative proposal.",
    "sequence_rounds": "All scheduled decode sequence steps, including ordinary decoding.",
    "proposed_tokens": "Draft tokens reported by the engine; vLLM counts scheduled drafts.",
    "verified_tokens": "Draft tokens reported as verified by the engine.",
    "accepted_tokens": "Accepted draft tokens before request stopping rules.",
    "committed_tokens": "Output tokens committed after stop checks in decode.",
    "accepted_position": "Accepted draft tokens at this position, starting from zero.",
    "proposed_position": "Proposed draft tokens at this position, starting from zero.",
    "verified_position": "Verified draft tokens at this position, starting from zero.",
    "preemptions": "Preemptions or retractions reported by the scheduler.",
    "invalid_steps": "Discarded driver telemetry records.",
}
GAUGES = {
    "up": "Whether the most recent scrape succeeded with matching telemetry, or local hook healthy.",
    "running": "Running requests.",
    "waiting": "Waiting requests.",
    "kv_usage_ratio": "Maximum reported KV or token pool usage fraction.",
    "acceptance_ratio": "Engine-native recent acceptance fraction, not a cumulative counter.",
    "acceptance_length": "Engine-native recent mean acceptance length, including bonus.",
}
_VLLM = {
    "drafts": "vllm:spec_decode_num_drafts_total",
    "proposed_tokens": "vllm:spec_decode_num_draft_tokens_total",
    "verified_tokens": "vllm:spec_decode_num_verified_tokens_total",
    "accepted_tokens": "vllm:spec_decode_num_accepted_tokens_total",
    "accepted_position": "vllm:spec_decode_num_accepted_tokens_per_pos_total",
    "proposed_position": "vllm:spec_decode_num_draft_tokens_per_pos_total",
    "verified_position": "vllm:spec_decode_num_verified_tokens_per_pos_total",
    "preemptions": "vllm:num_preemptions_total",
    "running": "vllm:num_requests_running",
    "waiting": "vllm:num_requests_waiting",
    "kv_usage_ratio": "vllm:kv_cache_usage_perc",
}
_SGLANG = {
    "running": "sglang:num_running_reqs",
    "waiting": "sglang:num_queue_reqs",
    "kv_usage_ratio": "sglang:token_usage",
    "acceptance_ratio": "sglang:spec_accept_rate",
    "acceptance_length": "sglang:spec_accept_length",
    "preemptions": "sglang:num_retracted_requests_total",
}
_BRIDGE = {k: "sde_engine_" + k + ("_total" if k in COUNTERS else "") for k in [*COUNTERS, *GAUGES]}
ADAPTERS = {
    "vllm": _VLLM,
    "vllm-ascend": _VLLM,
    "sglang": _SGLANG,
    "deepinfer": _BRIDGE,
    "bridge": _BRIDGE,
    "custom": {},
}


def _identity(engine, arm):
    if not isinstance(engine, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", engine):
        raise ValueError("invalid engine label")
    if arm not in ("base", "spec"):
        raise ValueError("arm must be base or spec")
    return engine, arm


class _Metrics:
    """Expose atomic snapshots. A missing time series must not be shown as zero."""

    def __init__(self, registry):
        self._lock = threading.Lock()
        self._snapshots = {}
        registry.register(self)

    def _replace(self, key, values):
        with self._lock:
            self._snapshots[key] = values

    def collect(self):
        families = {}
        with self._lock:
            items = list(self._snapshots.items())
        for (engine, arm), snapshot in items:
            for (name, pos), value in snapshot.items():
                labels, values = ["engine", "arm"], [engine, arm]
                if pos is not None:
                    labels.append("position")
                    values.append(str(pos))
                if name not in families:
                    kind = CounterMetricFamily if name in COUNTERS else GaugeMetricFamily
                    help_text = COUNTERS.get(name) or GAUGES[name]
                    families[name] = kind("sde_engine_" + name, help_text, labels=labels)
                families[name].add_metric(values, value)
        yield from families.values()


class RoundExporter:
    """Use one exporter per logical driver, never once per TP worker."""

    def __init__(self, engine: str, arm: str):
        self.identity = _identity(engine, arm)
        self.registry = CollectorRegistry()
        self._metrics = _Metrics(self.registry)
        self._values = {("up", None): 1}
        self._lock = threading.Lock()
        self._add({})

    def start(self, port=9909, addr="127.0.0.1"):
        return start_http_server(port, addr=addr, registry=self.registry)

    def _add(self, increments):
        with self._lock:
            for key, delta in increments.items():
                self._values[key] = self._values.get(key, 0) + delta
            self._metrics._replace(self.identity, dict(self._values))

    def observe(self, *, proposed, verified, accepted, committed, chain=True):
        """Record one sequence round. Set chain=False for trees or pruned branches."""
        if not all(type(n) is int and n >= 0 for n in (proposed, verified, accepted, committed)) or not (
            accepted <= verified <= proposed and committed <= accepted + 1
        ):
            raise ValueError("invalid candidate flow")
        inc = {
            ("sequence_rounds", None): 1,
            ("drafts", None): int(verified > 0),
            ("committed_tokens", None): committed,
        }
        for name, value in (("proposed", proposed), ("verified", verified), ("accepted", accepted)):
            inc[name + "_tokens", None] = value
            if chain:
                for i in range(min(MAX_POSITION, proposed)):
                    inc[name + "_position", i] = int(i < value)
        self._add(inc)

    def observe_deepinfer(self, step):
        """Consume DeepInfer StepStats. Index zero counts sequences, not drafts."""
        if step.prompt_run or step.num_seqs == 0:
            return
        gen, ver = step.num_generated_tokens, step.num_verified_tokens
        if (
            not gen
            or not ver
            or len(gen) != len(ver)
            or gen[0] != step.num_seqs
            or ver[0] != step.num_seqs
            or not all(
                type(a) is int and type(v) is int and 0 <= a <= v <= ver[0] for a, v in zip(gen, ver)
            )
        ):
            raise ValueError("unsupported DeepInfer StepStats layout")
        inc = {
            ("sequence_rounds", None): step.num_seqs,
            ("drafts", None): ver[1] if len(ver) > 1 else 0,
        }
        for name, values in (("verified", ver[1:]), ("accepted", gen[1:])):
            inc[name + "_tokens", None] = sum(values)
            for i, value in enumerate(values[:MAX_POSITION]):
                inc[name + "_position", i] = value
        self._add(inc)

    @contextmanager
    def hook_deepinfer(self, llm):
        """Attach to one live offline LLM / LLMEngine. Restore it on exit."""
        engine = getattr(llm, "llm_engine", llm)
        logger = getattr(engine, "stats_logger", None)
        original = getattr(logger, "log_step", None)
        if not getattr(engine, "log_stats", False) or not callable(original):
            raise ValueError("DeepInfer requires disable_log_stats=False and StatsLogger.log_step")
        if getattr(original, "_sde_hook", False):
            raise ValueError("DeepInfer hook already installed")

        def log_step(s):
            result = original(s)
            try:
                self.observe_deepinfer(s)
            except Exception:
                # Instrumentation errors must not change inference results.
                self._add({("invalid_steps", None): 1})
            return result

        log_step._sde_hook = True
        logger.log_step = log_step
        try:
            yield self
        finally:
            logger.log_step = original


class _Target:
    """Translate one Prometheus endpoint into a bounded fixed set of series."""

    def __init__(self, cfg):
        if not isinstance(cfg, dict) or set(cfg) - {
            "engine",
            "arm",
            "adapter",
            "url",
            "token_env",
            "match",
            "metrics",
        }:
            raise ValueError("invalid engine configuration")
        self.key = _identity(cfg.get("engine"), cfg.get("arm"))
        adapter = cfg.get("adapter", self.key[0])
        if adapter not in ADAPTERS:
            raise ValueError("unsupported engine adapter")
        self.url = cfg.get("url", "")
        location = urlsplit(self.url)
        if (
            location.scheme not in {"http", "https"}
            or not location.hostname
            or location.username is not None
            or location.query
            or location.fragment
        ):
            raise ValueError("invalid metrics URL")
        self.headers = {"Accept": "text/plain;version=0.0.4"}
        if "token_env" in cfg:
            token = os.environ.get(cfg["token_env"])
            if not token:
                raise ValueError("missing engine token environment variable")
            self.headers["Authorization"] = "Bearer " + token
        self.match = cfg.get("match", {})
        if not isinstance(self.match, dict) or not all(
            isinstance(x, str) for pair in self.match.items() for x in pair
        ):
            raise ValueError("match must contain string labels")
        if adapter in {"deepinfer", "bridge"}:
            self.match.setdefault("arm", self.key[1])
        overrides = cfg.get("metrics", {})
        if not isinstance(overrides, dict) or not set(overrides) <= set(_BRIDGE):
            raise ValueError("unknown normalized metric in metrics")
        self.names = {}
        for key, raw in {**ADAPTERS[adapter], **overrides}.items():
            if raw is None:
                continue
            if (
                not isinstance(raw, str)
                or not re.fullmatch(r"[A-Za-z_:][A-Za-z0-9_:]*", raw)
                or raw in self.names
            ):
                raise ValueError("invalid or duplicate source metric")
            self.names[raw] = key
        if not self.names:
            raise ValueError("no metrics configured")
        self.last = {}
        self.totals = defaultdict(float)

    def parse(self, text):
        seen, gauges = {}, defaultdict(list)
        for family in text_string_to_metric_families(text):
            for sample in family.samples:
                raw, labels, val = sample.name, sample.labels, sample.value
                key = self.names.get(raw)
                if key is None and family.type in ("unknown", "untyped"):
                    # Legacy exposition sometimes omits the counter suffix and TYPE.
                    candidate = self.names.get(raw + "_total")
                    if candidate in COUNTERS:
                        key = candidate
                if not key or any(labels.get(k) != v for k, v in self.match.items()):
                    continue
                if not math.isfinite(val):
                    continue
                pos = None
                if key.endswith("_position"):
                    p = labels.get("position", "")
                    if not re.fullmatch("[0-9]{1,3}", p) or int(p) >= MAX_POSITION:
                        continue
                    pos = int(p)
                if val < 0 or (key in {"acceptance_ratio", "kv_usage_ratio", "up"} and val > 1):
                    raise ValueError("invalid engine metric range")
                if key in COUNTERS and family.type == "gauge":
                    raise ValueError("gauge cannot be used as a counter")
                series = (key, pos, tuple(sorted(labels.items())))
                if len(seen) >= MAX_SERIES or series in seen:
                    raise ValueError("too many or duplicate engine series")
                seen[series] = val
                if key in GAUGES:
                    gauges[key].append(val)
        if not seen:
            raise ValueError("no matching metrics")

        snapshot = {("up", None): 1}
        for key, values in gauges.items():
            if key == "kv_usage_ratio":
                value = max(values)
            elif key == "up":
                value = min(values)
            elif key in ("acceptance_ratio", "acceptance_length"):
                # Avoid silently averaging incomparable per-worker windows.
                if len(values) != 1:
                    continue
                value = values[0]
            else:
                value = sum(values)
            snapshot[key, None] = value
        known = set(self.totals)
        for series, val in seen.items():
            key, pos, _ = series
            if key in COUNTERS:
                # Apply resets to each worker BEFORE aggregation. Re-baseline
                # returning workers, avoiding spikes on a sparse scrape.
                metric = (key, pos)
                prev = self.last.get(series)
                if prev is None:
                    delta = 0 if metric in known else val
                else:
                    delta = val - prev if val >= prev else val
                self.totals[metric] += delta
                snapshot[metric] = self.totals[metric]
        self.last = seen
        return snapshot

    async def poll(self, session, metrics, interval):
        while True:
            try:
                async with session.get(self.url, headers=self.headers, allow_redirects=False) as resp:
                    if resp.status != 200:
                        raise ValueError("scrape failed")
                    body = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        body.extend(chunk)
                        if len(body) > MAX_BODY:
                            raise ValueError("engine response too large")
                snapshot = await asyncio.to_thread(self.parse, body.decode("utf-8"))
            except Exception as exc:
                LOG.warning("engine scrape %s/%s failed (%s)", *self.key, type(exc).__name__)
                snapshot = {("up", None): 0}
            metrics._replace(self.key, snapshot)
            await asyncio.sleep(interval)


def load_config(config_path):
    cfg = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    if not isinstance(cfg, dict) or set(cfg) - {"interval_seconds", "timeout_seconds", "engines"}:
        raise ValueError("invalid engine configuration keys")
    interval, timeout = cfg.get("interval_seconds", 5), cfg.get("timeout_seconds", 3)
    if not all(type(x) in (float, int) and 0.1 <= x <= 3600 for x in (interval, timeout)):
        raise ValueError("invalid polling interval or timeout")
    sources = cfg.get("engines")
    if not isinstance(sources, list) or not 1 <= len(sources) <= 128:
        raise ValueError("expected 1..128 engine targets")
    targets = [_Target(item) for item in sources]
    if len({t.key for t in targets}) != len(targets):
        raise ValueError("duplicate engine and arm combination")
    return targets, interval, timeout


async def collect(config_path: str, registry: CollectorRegistry) -> None:
    targets, interval, timeout = load_config(config_path)
    metrics = _Metrics(registry)
    for target in targets:
        metrics._replace(target.key, {("up", None): 0})
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout), cookie_jar=aiohttp.DummyCookieJar()
        ) as session:
            await asyncio.gather(*(t.poll(session, metrics, interval) for t in targets))
    finally:
        registry.unregister(metrics)
