import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import time

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from spec_eval.schema import validate
from spec_eval.traffic import add_commands
from spec_eval.traffic.bench import load_dataset, replay
from spec_eval.traffic.observe import Observation
from spec_eval.traffic.proxy import make_proxy


@pytest.fixture(autouse=True)
def clean_credentials(monkeypatch):
    for key in ("UPSTREAM_KEY", "BASE_KEY", "SPEC_KEY", "TOKEN", "PROXY_TOKEN"):
        monkeypatch.delenv("SDE_" + key, raising=False)


def parse(*argv):
    parser = argparse.ArgumentParser()
    add_commands(parser.add_subparsers(required=True))
    return parser.parse_args(argv)


@asynccontextmanager
async def server(app):
    async with TestServer(app) as s:
        yield str(s.make_url("")).rstrip("/")


def payload(obj):
    data = json.dumps(obj, ensure_ascii=False).encode("utf8")
    return b"data: " + data + b"\r\n\r\n"


def chunks(parts, usage=True):
    yield b": ping\n\n"
    yield payload({"choices": [{"delta": {"role": "assistant"}}]})
    for part in parts:
        yield payload({"choices": [{"delta": {"content": part}}]})
    yield payload({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    if usage:
        yield payload({"choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 17}})
    yield b"data: [DONE]\n\n"


@pytest.mark.parametrize("parts", [["中文"], ["中", "文"]])
def test_stream_utf8_timing_and_canonical_hash(parts):
    obs = Observation(stream=True, check_greedy=True)
    source = list(chunks(parts))
    obs.start -= 1
    for i, part in enumerate(source):
        for b in part:
            obs.feed(bytes([b]), obs.start + i / 100)
    event = obs.finish()
    assert event["ok"] and event["output_tokens"] == 17 and event["input_tokens"] == 2
    assert event["ttft_ms"] == pytest.approx(20)
    assert event["e2e_ms"] == pytest.approx(10 * (len(parts) + 1))
    assert event["max_gap_ms"] == pytest.approx(10 * (len(parts) - 1))
    other = Observation(stream=True, check_greedy=True)
    other.feed(b"".join(chunks(["中文"])), time.monotonic())
    assert other.finish()["output_hash"] == event["output_hash"]


def test_missing_usage_and_corrupt_stream():
    obs = Observation(stream=True)
    obs.feed(b"".join(chunks(["first", "more"], usage=False)), time.monotonic())
    event = obs.finish()
    assert event["ok"] and event["output_tokens"] is None and "output_hash" not in event
    for content, expected in [
        (b"data: [DONE]\n\n", "empty_output"),
        (b"data: abc\n\n", "bad_response"),
        (payload({"error": {"message": "secret"}}), "upstream_error"),
        (payload({"choices": [{"text": "hello"}]}), "incomplete_stream"),
    ]:
        obs = Observation(stream=True)
        obs.feed(content, time.monotonic())
        e = obs.finish()
        assert e["error_kind"] == expected and "secret" not in str(e)


def test_dataset_validation(tmp_path):
    data = tmp_path / "x"
    a = parse(
        "bench",
        "--base",
        "http://localhost",
        "--spec",
        "http://localhost",
        "--dataset",
        str(data),
        "--experiment",
        "e",
        "--qps",
        "4",
        "--model",
        "chat",
        "--check-greedy",
        "--no-usage",
    )
    data.write_text('{"prompt":"secret","temperature":0.9}')
    with pytest.raises(ValueError, match="line 1") as err:
        load_dataset(a)
    assert "secret" not in str(err.value)
    data.write_text('{"prompt":"ok"}')
    row = load_dataset(a)[0]
    assert json.loads(row.body) == {
        "prompt": "ok",
        "temperature": 0,
        "model": "chat",
        "stream": True,
    }


def sink_app(records):
    async def accept(request):
        assert request.headers.get("Authorization") == "Bearer collect"
        rows = await request.json()
        records.extend(validate(e) for e in rows)
        return web.json_response({"inserted": len(rows), "duplicates": 0})

    app = web.Application()
    app.router.add_post("/api/v1/events", accept)
    return app


@pytest.mark.asyncio
async def test_bench_schedule_pairing(tmp_path, monkeypatch):
    monkeypatch.setenv("SDE_TOKEN", "collect")
    monkeypatch.setenv("SDE_SPEC_KEY", "B")
    monkeypatch.setenv("SDE_BASE_KEY", "A")
    data = tmp_path / "x"
    data.write_text(
        '{"messages":[{"role":"user","content":"private"}]}\n{"prompt":"private"}\n{"prompt":"bad"}'
    )
    records, order = [], []

    async def serve(request):
        body = await request.json()
        arm = request.headers["Authorization"][-1]
        if "messages" in body:
            order.append(arm)
        assert body["stream_options"]["include_usage"]
        if body.get("prompt") == "bad":
            return web.Response(status=429, text="private")
        return web.Response(
            body=b"".join(chunks(["h", "i"] if arm == "A" else ["hi"])),
            content_type="text/event-stream",
        )

    app = web.Application()
    app.router.add_post("/v1/chat/completions", serve)
    app.router.add_post("/v1/completions", serve)
    async with server(app) as up, server(sink_app(records)) as sink:
        args = parse(
            "bench",
            "--base",
            up,
            "--spec",
            up + "/v1",
            "--collector",
            sink,
            "--dataset",
            str(data),
            "--experiment",
            "e",
            "--qps",
            "100",
            "--repeats",
            "2",
            "--model",
            "m",
            "--check-greedy",
        )
        await replay(args)
    assert order == ["A", "B", "B", "A"]
    assert "private" not in str(records)
    assert len(records) == 12
    for i in range(0, len(records), 2):
        a, b = records[i : i + 2]
        assert a["arm"] == "base" and b["arm"] == "spec"
        for key in ("fingerprint", "planned_offset_ms", "request_id", "run"):
            assert a[key] == b[key]
        assert a["planned_requests"] == 3
        if a["planned_offset_ms"] == 20:
            assert not a["ok"] and not b["ok"] and b["error_kind"] == "http_429"
        else:
            assert a["ok"] and b["ok"] and a["output_hash"] == b["output_hash"]


@pytest.mark.asyncio
async def test_overloaded_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("SDE_TOKEN", "collect")
    data = tmp_path / "x"
    data.write_text('{"prompt":"ok"}\n' * 2)
    records = []

    async def serve(request):
        await asyncio.sleep(0.06)
        return web.Response(body=b"".join(chunks(["hi"])), content_type="text/event-stream")

    app = web.Application()
    app.router.add_post("/v1/completions", serve)
    async with server(app) as up, server(sink_app(records)) as sink:
        args = parse(
            "bench",
            "--base",
            up,
            "--spec",
            up,
            "--collector",
            sink,
            "--dataset",
            str(data),
            "--experiment",
            "e",
            "--qps",
            "10000",
            "--repeats",
            "1",
            "--model",
            "m",
            "--concurrency",
            "1",
        )
        await replay(args)
    assert len(records) == 4
    assert all(e["error_kind"] == "concurrency_limit" for e in records[2:])


@pytest.mark.asyncio
async def test_proxy_streams_before_done_and_has_no_raw_logs(monkeypatch):
    monkeypatch.setenv("SDE_TOKEN", "collect")
    monkeypatch.setenv("SDE_UPSTREAM_KEY", "upstream")
    monkeypatch.setenv("SDE_PROXY_TOKEN", "gateway")
    records = []
    release = asyncio.Event()
    parts = list(chunks(["中文"]))

    async def serve(request):
        assert request.headers["Authorization"] == "Bearer upstream"
        assert await request.json() == {"stream": True, "prompt": "private"}
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(parts[0])
        await asyncio.wait_for(release.wait(), timeout=3)
        await resp.write(b"".join(parts[1:]))
        return resp

    upstream = web.Application()
    upstream.router.add_post("/v1/completions", serve)
    async with server(upstream) as up, server(sink_app(records)) as sink:
        args = parse(
            "proxy",
            "--upstream",
            up,
            "--collector",
            sink,
            "--experiment",
            "e",
            "--engine",
            "vllm",
            "--arm",
            "base",
        )
        async with server(make_proxy(args)) as proxy, aiohttp.ClientSession() as c:
            async with c.post(proxy + "/v1/models") as response:
                assert response.status == 404
            async with c.post(proxy + "/v1/completions") as response:
                assert response.status == 401
            async with c.post(
                proxy + "/v1/completions",
                json={"stream": True, "prompt": "private"},
                headers={"Authorization": "Bearer gateway"},
            ) as response:
                assert (
                    await asyncio.wait_for(response.content.readexactly(len(parts[0])), 2)
                    == parts[0]
                )
                release.set()
                assert await response.read() == b"".join(parts[1:])
            async with c.get(proxy + "/metrics") as response:
                assert "sde_proxy_delivered_total" in await response.text()
    assert len(records) == 1 and records[0]["source"] == "online"
    assert records[0]["output_tokens"] == 17 and records[0]["ok"]
    assert (
        "output_hash" not in records[0]
        and "fingerprint" not in records[0]
        and "private" not in str(records)
        and "中文" not in str(records)
    )


@pytest.mark.asyncio
async def test_proxy_non_streaming_and_http_failure(monkeypatch):
    monkeypatch.setenv("SDE_TOKEN", "collect")
    records = []

    async def serve(request):
        if await request.json():
            return web.Response(status=503, text="unavailable")
        return web.json_response(
            {"choices": [{"message": {"content": "text"}}], "usage": {"completion_tokens": 3}}
        )

    upstream = web.Application()
    upstream.router.add_post("/v1/chat/completions", serve)
    async with server(upstream) as up, server(sink_app(records)) as sink:
        args = parse(
            "proxy",
            "--upstream",
            up,
            "--collector",
            sink,
            "--experiment",
            "e",
            "--engine",
            "deepinfer",
            "--arm",
            "spec",
        )
        async with server(make_proxy(args)) as proxy, aiohttp.ClientSession() as c:
            for error in [False, True]:
                async with c.post(
                    proxy + "/v1/chat/completions", json={"a": 1} if error else {}
                ) as resp:
                    assert resp.status == (503 if error else 200)
                    await resp.read()
    assert records[0]["ok"] and records[0]["ttft_ms"] is None
    assert not records[1]["ok"] and records[1]["error_kind"] == "http_503"


@pytest.mark.asyncio
async def test_pairing_end_to_end_with_disjoint_warmup(tmp_path, monkeypatch):
    from spec_eval.schema import config
    from spec_eval.server import create_app

    monkeypatch.setenv("SDE_SPEC_KEY", "candidate")
    data = tmp_path / "test"
    data.write_text('{"prompt":"request"}')
    warmup = tmp_path / "warmup"
    warmup.write_text('{"prompt":"warmup"}')
    observed = []

    async def serve(request):
        body = await request.json()
        observed.append(body["prompt"])
        text = "AB" if request.headers.get("Authorization") else "A"
        return web.Response(body=b"".join(chunks([text])), content_type="text/event-stream")

    upstream = web.Application()
    upstream.router.add_post("/v1/completions", serve)
    cfg = config(overrides={"policy": {"min_pairs": 2, "min_requests_per_run": 1}})
    app = create_app(str(tmp_path / "ledger.db"), cfg)
    async with server(upstream) as up, server(app) as sink:
        args = parse(
            "bench",
            "--base",
            up,
            "--spec",
            up,
            "--collector",
            sink,
            "--dataset",
            str(data),
            "--experiment",
            "e",
            "--qps",
            "4",
            "--repeats",
            "2",
            "--model",
            "m",
            "--check-greedy",
            "--warmup-dataset",
            str(warmup),
        )
        await replay(args)
        assert observed == ["warmup"] * 2 + ["request"] * 4
        async with aiohttp.ClientSession() as c:
            async with c.get(sink + "/api/v1/report") as resp:
                case = (await resp.json())["cases"][0]
                assert case["output_mismatches"] == 2 and not case["pass"]
                assert case["arms"]["spec"]["requests"] == 2
            async with c.get(sink + "/metrics") as resp:
                assert "sde_report_pass" in (await resp.text())
        args.warmup_dataset = data
        with pytest.raises(ValueError, match="disjoint"):
            await replay(args)


@pytest.mark.asyncio
async def test_timeout_is_recorded_once_without_request_data(monkeypatch):
    monkeypatch.setenv("SDE_TOKEN", "collect")
    records = []

    async def stall(request):
        await asyncio.sleep(0.2)
        return web.Response(text="too late")

    upstream = web.Application()
    upstream.router.add_post("/v1/completions", stall)
    async with server(upstream) as up, server(sink_app(records)) as sink:
        args = parse(
            "proxy",
            "--upstream",
            up,
            "--collector",
            sink,
            "--experiment",
            "e",
            "--engine",
            "vllm",
            "--arm",
            "spec",
            "--timeout",
            "0.02",
        )
        async with server(make_proxy(args)) as proxy, aiohttp.ClientSession() as c:
            async with c.post(proxy + "/v1/completions", json={"prompt": "private"}) as resp:
                assert resp.status == 504
    assert len(records) == 1 and records[0]["error_kind"] == "timeout"
    assert "private" not in str(records)
