"""Real loopback HTTP from an SSE engine through the proxy and the scorer."""

import asyncio
import json

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest
from prometheus_client.parser import text_string_to_metric_families

from spec_eval.cli import api, demo_rows, parser
from spec_eval.schema import config
from spec_eval.server import create_app
from spec_eval.traffic.bench import replay
from spec_eval.traffic.proxy import make_proxy


@pytest.mark.asyncio
async def test_pipeline_and_restart(tmp_path, monkeypatch):
    for k in ["SDE_BASE_KEY", "SDE_SPEC_KEY", "SDE_PROXY_TOKEN", "SDE_UPSTREAM_KEY"]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SDE_TOKEN", "local")
    db = tmp_path / "ledger.sqlite"
    dataset = tmp_path / "test.jsonl"
    dataset.write_text('{"prompt":"do not store me","temperature":0}\n' * 3)
    cfg = config(overrides={"policy": {"min_requests_per_run": 3, "min_pairs": 2}})

    async def engine(request):
        assert (await request.json())["stream"]
        r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await r.prepare(request)
        for obj in [
            {"choices": [{"text": "hidden"}]},
            {"choices": [{"text": " text", "finish_reason": "stop"}]},
            {"usage": {"prompt_tokens": 4, "completion_tokens": 2}, "choices": []},
        ]:
            await r.write(("data: " + json.dumps(obj) + "\n\n").encode())
            await asyncio.sleep(0.001)
        await r.write(b"data: [DONE]\n\n")
        return r

    fake = web.Application()
    fake.router.add_post("/v1/completions", engine)
    async with TestServer(fake) as model, TestClient(TestServer(create_app(db, cfg))) as client:
        url = str(client.make_url("")).rstrip("/")
        upstream = str(model.make_url("")).rstrip("/")
        headers = {"Authorization": "Bearer local"}
        assert (await client.post("/api/v1/events", json={})).status == 401
        bad = await client.post("/api/v1/events", json={"prompt": "no"}, headers=headers)
        assert bad.status == 400
        args = parser().parse_args(
            [
                "bench",
                "--experiment",
                "paired",
                "--base",
                upstream,
                "--spec",
                upstream,
                "--model",
                "mock",
                "--dataset",
                str(dataset),
                "--repeats",
                "2",
                "--check-greedy",
                "--collector",
                url,
                "--qps",
                "80",
            ]
        )
        await replay(args)
        proxy = parser().parse_args(
            [
                "proxy",
                "--engine",
                "custom",
                "--arm",
                "base",
                "--experiment",
                "prod",
                "--upstream",
                upstream,
                "--collector",
                url,
            ]
        )
        async with TestClient(TestServer(make_proxy(proxy))) as observer:
            resp = await observer.post("/v1/completions", json={"prompt": "private", "stream": True})
            assert b"[DONE]" in await resp.read()
        report = await asyncio.to_thread(api, url, "/api/v1/report")
        assert len(report["cases"]) == 1
        case = report["cases"][0]
        assert case["pairs"] == 2 and case["valid"] and case["arms"]["spec"]["tokens"] == 12
        content = await (await client.get("/metrics")).text()
        assert "hidden" not in content and "private" not in content and 'source="online"' in content
        assert "sde_report_gain_ratio{" in content
        assert list(text_string_to_metric_families(content))
        e = next(demo_rows())
        for expected in (1, 0):
            r = await client.post("/api/v1/events", json=e, headers=headers)
            assert (await r.json())["inserted"] == expected
        r = await client.post("/api/v1/events", json=dict(e, ok=False), headers=headers)
        assert r.status == 409
    assert b"do not store me" not in db.read_bytes()
    async with TestClient(TestServer(create_app(db, cfg))) as client:
        r = await client.get("/api/v1/report?experiment=paired", headers=headers)
        assert (await r.json()) == report
        assert "sde_report_pairs{" in await (await client.get("/metrics")).text()
