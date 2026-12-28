"""Paired, fixed-arrival, open-loop replay of OpenAI-compatible JSONL workloads."""

import asyncio
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import time

import aiohttp

from .common import auth, common, endpoint, label, positive, seconds, session, submit, url
from .observe import Observation


@dataclass(frozen=True)
class Prompt:
    path: str
    body: bytes
    stream: bool
    fingerprint: str


def _invalid_number(_value):
    raise ValueError("nonfinite number")


def _parse(row, args):
    payload = json.loads(row, parse_constant=_invalid_number)
    if not isinstance(payload, dict) or ("prompt" in payload) == ("messages" in payload):
        raise ValueError
    if "prompt" in payload:
        if not isinstance(payload["prompt"], str):
            raise ValueError
        path = "/v1/completions"
    else:
        messages = payload["messages"]
        if not isinstance(messages, list) or not messages:
            raise ValueError
        path = "/v1/chat/completions"
    if args.model:
        payload["model"] = args.model
    if not isinstance(payload.get("model"), str) or not payload["model"].strip():
        raise ValueError
    if payload.get("n", 1) != 1 or payload.get("best_of", 1) not in (1, None):
        raise ValueError
    if args.check_greedy:
        if payload.get("temperature", 0) != 0 or payload.get("tools") or payload.get("functions"):
            raise ValueError
        payload["temperature"] = 0
    stream = payload.setdefault("stream", True)
    if not isinstance(stream, bool):
        raise ValueError
    if not stream or args.no_usage:
        payload.pop("stream_options", None)
    else:
        options = payload.setdefault("stream_options", {})
        if not isinstance(options, dict):
            raise ValueError
        options["include_usage"] = True
    data = json.dumps(payload, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()
    return Prompt(path, data, stream, hashlib.sha256(data).hexdigest())


def load_dataset(args, path=None):
    prompts = []
    with (path or args.dataset).open(encoding="utf-8-sig") as f:
        for line_number, row in enumerate(f, 1):
            if row.strip():
                try:
                    prompts.append(_parse(row, args))
                except (ValueError, TypeError, RecursionError):
                    raise ValueError(
                        f"invalid dataset line {line_number}; expected a single OpenAI payload "
                        "including messages or prompt, a model or --model, n=1 and valid options"
                    ) from None
    if not prompts:
        raise ValueError("dataset is empty")
    return prompts


async def _request(client, base, headers, prompt, obs, timeout):
    try:
        async with client.post(
            endpoint(base, prompt.path),
            data=prompt.body,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout),
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                return obs.finish(f"http_{response.status}")
            actual_stream = response.content_type == "text/event-stream"
            if actual_stream != prompt.stream:
                return obs.finish("response_mode_mismatch")
            async for chunk in response.content.iter_any():
                obs.feed(chunk, time.monotonic())
    except asyncio.TimeoutError:
        return obs.finish("timeout")
    except aiohttp.ClientError:
        return obs.finish("transport")
    return obs.finish()


async def _arm(args, client, prompts, arm, run):
    """An overloaded injector reports a missed request, never delays future offers."""
    base = getattr(args, arm)
    headers = {"Content-Type": "application/json", **auth("SDE_" + arm.upper() + "_KEY")}
    common_fields = {
        "arm": arm,
        "source": "dataset",
        "run": run,
        "experiment": args.experiment,
        "engine": getattr(args, arm + "_engine"),
        "workload": args.workload,
        "qps": args.qps,
        "planned_requests": len(prompts),
        "planned_repeats": args.repeats,
    }
    pending = set()
    events = [None] * len(prompts)
    first = time.monotonic()
    epoch = time.time()

    async def send(i, missed):
        prompt = prompts[i]
        obs = Observation(stream=prompt.stream, check_greedy=args.check_greedy)
        # Keep all per-arm timing on the same monotonic clock even under time correction.
        obs.start_s = epoch + (obs.start - first)
        event = (
            obs.finish("concurrency_limit")
            if missed
            else await _request(client, base, headers, prompt, obs, args.timeout)
        )
        events[i] = {
            **common_fields,
            **event,
            "request_id": f"row{i:08}",
            "fingerprint": prompt.fingerprint,
            "lag_ms": max(0.0, 1000 * (obs.start - first - i / args.qps)),
            "planned_offset_ms": 1000 * i / args.qps,
        }

    try:
        for i in range(len(prompts)):
            await asyncio.sleep(max(0.0, first + i / args.qps - time.monotonic()))
            if len(pending) >= args.concurrency:
                finished = {t for t in pending if t.done()}
                for task in finished:
                    task.result()
                pending.difference_update(finished)
            if len(pending) >= args.concurrency:
                await send(i, True)
            else:
                pending.add(asyncio.create_task(send(i, False)))
        if pending:
            await asyncio.gather(*pending)
    finally:
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    return events


async def replay(args):
    if len(args.run_prefix) + max(4, len(str(args.repeats))) > 64:
        raise ValueError("run prefix too long")
    prompts = load_dataset(args)
    warmup = load_dataset(args, args.warmup_dataset) if args.warmup_dataset else []
    if args.qps > 1e7 or (len(prompts) - 1) * 1000 / args.qps > 1e12:
        raise ValueError("QPS or duration out of range")
    if {p.fingerprint for p in prompts}.intersection(p.fingerprint for p in warmup):
        raise ValueError("warm-up payloads must be disjoint from measured payloads")
    async with session(args.concurrency) as client, session() as sink:
        if warmup:
            for arm in ("base", "spec"):
                initial = await _arm(args, client, warmup, arm, "warmup")
                if any(not event["ok"] for event in initial):
                    raise RuntimeError(f"{arm} warm-up failed, no measurements submitted")
        for j in range(args.repeats):
            run = f"{args.run_prefix}{j + 1:04}"
            order = ("base", "spec") if j % 2 == 0 else ("spec", "base")
            results = {}
            for arm in order:
                results[arm] = await _arm(args, client, prompts, arm, run)
            # Client measurement ends before any collector writes. Interleave
            # pairs so an interrupted upload is detectable via planned_requests.
            for start in range(0, len(prompts), 25):
                batch = [
                    results[arm][i]
                    for i in range(start, min(start + 25, len(prompts)))
                    for arm in ("base", "spec")
                ]
                result = await submit(sink, args.collector, batch)
                if result["inserted"] != len(batch):
                    raise RuntimeError(
                        "collector did not insert every event; use a fresh experiment"
                    )
            print(
                json.dumps(
                    {
                        "run": run,
                        "order": order,
                        "requests_per_arm": len(prompts),
                        "failures": {
                            a: sum(not event["ok"] for event in events)
                            for a, events in results.items()
                        },
                        "unknown_usage": {
                            a: sum(
                                event["ok"] and event["output_tokens"] is None for event in events
                            )
                            for a, events in results.items()
                        },
                    }
                ),
                flush=True,
            )


def run_bench(args):
    try:
        asyncio.run(replay(args))
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, UnicodeError) as exc:
        raise SystemExit(f"benchmark failed: {type(exc).__name__}") from None
    except (RuntimeError, ValueError) as exc:
        raise SystemExit(f"benchmark failed: {exc}") from None


def register_bench(subparsers):
    p = subparsers.add_parser("bench", help="replay an open-loop, paired JSONL benchmark")
    common(p, "mixed")
    p.add_argument("--dataset", type=Path, required=True)
    p.add_argument(
        "--warmup-dataset", type=Path, help="one unscored pass on separate prompts per arm"
    )
    p.add_argument("--model", help="override all dataset model names for both arms")
    for arm in ("base", "spec"):
        p.add_argument("--" + arm, type=url, required=True)
        p.add_argument("--" + arm + "-engine", default="openai", type=label)
    p.add_argument("--qps", required=True, type=seconds)
    p.add_argument("--repeats", type=positive, default=5)
    p.add_argument("--run-prefix", type=label, default="r")
    p.add_argument("--concurrency", type=positive, default=64)
    p.add_argument("--no-usage", action="store_true", help="omit stream_options")
    p.add_argument(
        "--check-greedy",
        action="store_true",
        help="require greedy text and submit digests for comparison",
    )
    p.set_defaults(func=run_bench)
