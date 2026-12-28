import asyncio
from types import SimpleNamespace
import json

from aiohttp import web
from aiohttp.test_utils import TestServer
from prometheus_client import CollectorRegistry, generate_latest
import pytest

from spec_eval.deepinfer import _fingerprint, _measure, load_prompts, summarize_output
from spec_eval.engines import RoundExporter, _Target, collect, load_config
from spec_eval.profile import publish, summarize


def target(engine="vllm-ascend", **extras):
    return _Target(dict(engine=engine, arm="spec", url="http://localhost/metrics", **extras))


def test_vllm_positions_filters_resets_and_sparse_workers():
    example = """
# TYPE vllm:spec_decode_num_drafts_total counter
vllm:spec_decode_num_drafts_total{engine="0",model="a"} 10
vllm:spec_decode_num_drafts_total{engine="1",model="a"} 20
vllm:spec_decode_num_drafts_total{engine="1",model="b"} 99
vllm:spec_decode_num_accepted_tokens_per_pos_total{position="0",model="a"} 21
vllm:spec_decode_num_accepted_tokens_per_pos_total{position="3000",model="a"} 30
vllm:kv_cache_usage_perc{engine="0",model="a"} 0.6
vllm:kv_cache_usage_perc{engine="1",model="a"} 0.8
vllm:num_requests_running{engine="0",model="a"} 2
vllm:num_requests_running{engine="1",model="a"} 3
"""
    adapter = target(match={"model": "a"})
    stats = adapter.parse(example)
    assert stats == {
        ("up", None): 1,
        ("kv_usage_ratio", None): 0.8,
        ("running", None): 5,
        ("drafts", None): 30,
        ("accepted_position", 0): 21,
    }
    # Worker 0 restarts, worker 1 advances. Aggregating before reset adjustment loses data.
    changed = example.replace(" 10\n", " 3\n").replace(" 20\n", " 22\n")
    assert adapter.parse(changed)["drafts", None] == 35
    assert ("drafts", None) not in adapter.parse('vllm:num_requests_running{model="a"} 1')
    assert adapter.parse(changed)["drafts", None] == 35


def test_sglang_windowed_gauges_never_become_counter_totals():
    stats = target("sglang").parse("""
sglang:spec_accept_length 3.2
sglang:spec_accept_rate 0.5
sglang:spec_num_draft_tokens 5
sglang:token_usage 0.91
sglang:num_queue_reqs 2
""")
    assert stats == {
        ("up", None): 1,
        ("acceptance_length", None): 3.2,
        ("acceptance_ratio", None): 0.5,
        ("kv_usage_ratio", None): 0.91,
        ("waiting", None): 2,
    }


def test_configs_and_invalid_input(tmp_path):
    assert len(load_config("examples/engines.yaml")[0]) == 2
    parser = target("private", adapter="custom", metrics={"accepted_tokens": "foo_total"})
    assert parser.parse("foo_total 33")["accepted_tokens", None] == 33
    for data in (
        "foo_total -1",
        "unmapped 3",
        "foo_total NaN",
        "foo_total 1\nfoo_total 2",
        "# TYPE foo_total gauge\nfoo_total 2",
    ):
        with pytest.raises(ValueError):
            parser.parse(data)
    with pytest.raises(ValueError):
        target(metrics={"unrecognized": "x"})
    path = tmp_path / "dup.yaml"
    path.write_text("engines:\n" + " - {engine: vllm, arm: spec, url: 'http://local'}\n" * 2)
    with pytest.raises(ValueError):
        load_config(path)


def test_round_exporter_accounting_and_bridge():
    ex = RoundExporter("custom", "spec")
    ex.observe(proposed=3, verified=2, accepted=2, committed=1)
    ex.observe(proposed=0, verified=0, accepted=0, committed=1)
    ex.observe(proposed=10, verified=6, accepted=1, committed=2, chain=False)
    snap = target("bridge").parse(generate_latest(ex.registry).decode())
    assert snap["sequence_rounds", None] == 3
    assert snap["drafts", None] == 2
    assert snap["accepted_tokens", None] == 3
    assert snap["committed_tokens", None] == 4
    assert snap["proposed_tokens", None] == 13
    assert snap["verified_tokens", None] == 8
    assert snap["accepted_position", 2] == 0
    assert snap["accepted_position", 0] == 1
    with pytest.raises(ValueError):
        ex.observe(proposed=0, verified=1, accepted=1, committed=2)


def test_deepinfer_native_hook_and_bad_schema_do_not_break_model():
    exporter = RoundExporter("deepinfer", "spec")
    record = []
    logger = SimpleNamespace(log_step=record.append)
    original = logger.log_step
    eng = SimpleNamespace(stats_logger=logger, log_stats=True)
    with exporter.hook_deepinfer(SimpleNamespace(llm_engine=eng)):
        with pytest.raises(ValueError):
            with exporter.hook_deepinfer(eng):
                pass
        logger.log_step(SimpleNamespace(prompt_run=True))
        logger.log_step(
            SimpleNamespace(
                prompt_run=False,
                num_seqs=3,
                num_generated_tokens=[3, 2, 1],
                num_verified_tokens=[3, 3, 2],
            )
        )
        logger.log_step(SimpleNamespace(prompt_run=False))
    assert logger.log_step is original and len(record) == 3
    snap = target("deepinfer").parse(generate_latest(exporter.registry).decode())
    assert snap["drafts", None] == 3
    assert snap["accepted_tokens", None] == 3
    assert snap["verified_tokens", None] == 5
    assert snap["verified_position", 0] == 3
    assert snap["accepted_position", 1] == 1
    assert snap["invalid_steps", None] == 1
    assert ("committed_tokens", None) not in snap


def test_deepinfer_offline(tmp_path):
    dataset = tmp_path / "requests.jsonl"
    dataset.write_text('{"prompt":"private input"}\n')
    rows = load_prompts(dataset)
    output = [
        SimpleNamespace(token_id=i, draft_tok=d, accept_tok=a, prompt_len=3, finished=(i == 3))
        for i, d, a in [(1, 1, 1), (2, 0, 0), (3, 4, 2)]
    ]
    llm = SimpleNamespace(
        llm_engine=SimpleNamespace(tokenizer=SimpleNamespace(encode=lambda s: [4, 5, 6])),
        generate=lambda **kw: [output],
    )
    result = _measure(llm, rows, SimpleNamespace, 1)
    assert "private input" not in json.dumps(result)
    (item,) = result["records"]
    assert item["drafts"] == 1 and item["accepted_tokens"] == 1 and item["verified_tokens"] == 3
    with pytest.raises(ValueError):
        summarize_output(output[:-1])
    (tmp_path / "config.json").write_text("{}")
    args = SimpleNamespace(model=tmp_path, revision_id="digest", warmup=1, dp=8, ep=8, cp=1)
    digest = _fingerprint(args, [item])
    assert digest == _fingerprint(args, [dict(item, accepted_tokens=0, output_hash="different")])
    args.revision_id = "another-checkpoint"
    assert digest != _fingerprint(args, [item])


def test_profile_work_not_wall_time(tmp_path):
    f = tmp_path / "kernel_details.csv"
    f.write_text("Name,Type,Duration(us)\nprivate_op,MatMul,25\nprivate_op,MatMul,32\nX,HCCL,30\n")
    (tmp_path / "step_trace_time.csv").write_text(
        "Step,Computing(ms),Communication(Not Overlapped)(us),Free(us)\n0,0.04,15,2\n"
    )
    summary = summarize(tmp_path, tokens=3)
    assert summary["kernel_work_us_per_token"] == 29
    assert summary["steps"]["compute"]["p95_us"] == 40
    assert summary["steps"]["uncovered"]["p95_us"] == 15
    out = tmp_path / "report.prom"
    publish(summary, "spec", out)
    assert "private_op" not in out.read_text()
    (tmp_path / "step_trace_time.csv").write_text("Step,Computing,Free\n0,30,1\n")
    assert summarize(tmp_path)["steps"] == {}
    assert summarize(tmp_path, step_unit="ms")["steps"]["free"]["mean_us"] == 1000
    f.write_text("Name,Duration\nX,4\n")
    with pytest.raises(ValueError):
        summarize(tmp_path)


@pytest.mark.asyncio
async def test_collect_live_endpoint_with_auth_and_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_SDE_ENGINE_KEY", "secret")
    up = True

    async def handler(req):
        assert req.headers["Authorization"] == "Bearer secret"
        if not up:
            return web.Response(status=500)
        return web.Response(text='vllm:num_requests_running{request_id="sensitive"} 4\n')

    app = web.Application()
    app.router.add_get("/metrics", handler)
    registry = CollectorRegistry()
    async with TestServer(app) as server:
        file = tmp_path / "engines.yaml"
        file.write_text(f"""
interval_seconds: 0.1
engines:
 - engine: vllm
   arm: spec
   url: {server.make_url("/metrics")}
   token_env: TEST_SDE_ENGINE_KEY
""")
        task = asyncio.create_task(collect(file, registry))
        labels = {"engine": "vllm", "arm": "spec"}
        try:
            for state in [1, 0]:
                for _ in range(100):
                    if registry.get_sample_value("sde_engine_up", labels) == state:
                        break
                    await asyncio.sleep(0.02)
                assert registry.get_sample_value("sde_engine_up", labels) == state
                assert registry.get_sample_value("sde_engine_running", labels) == (4 if state else None)
                assert b"sensitive" not in generate_latest(registry)
                up = False
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


def test_deepinfer_round_trip_offline_contract(tmp_path, monkeypatch):
    import sys
    from spec_eval.deepinfer import main
    from spec_eval.offline import validate_pair

    dataset = tmp_path / "data.jsonl"
    dataset.write_text('{"prompt":"do not log this"}\n')
    (tmp_path / "config.json").write_text("{}")
    result = [[SimpleNamespace(token_id=31, draft_tok=1, accept_tok=1, prompt_len=2, finished=True)]]
    llm = SimpleNamespace(
        llm_engine=SimpleNamespace(tokenizer=SimpleNamespace(encode=lambda s: [7, 8])),
        generate=lambda **kw: result,
        close=lambda: None,
    )
    monkeypatch.setenv("WORLD_SIZE", "1")
    monkeypatch.setitem(
        sys.modules,
        "_config",
        SimpleNamespace(create_llm=lambda *a, **kw: llm, setup_common_env=lambda **kw: None),
    )
    monkeypatch.setitem(sys.modules, "_launch", SimpleNamespace(launch_dp=lambda fn, n: fn(n, 0)))
    monkeypatch.setitem(
        sys.modules, "deepinfer.sampling_params", SimpleNamespace(SamplingParams=SimpleNamespace)
    )
    pair = {"engine": "deepinfer", "experiment": "di", "run": "r1", "workload": "chat"}
    for arm, k in (("base", 0), ("spec", 3)):
        out = tmp_path / arm
        monkeypatch.setenv("DEEPINFER_USE_NEXTN_DECODE", str(k))
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "deepinfer",
                "--dataset",
                str(dataset),
                "--model",
                str(tmp_path),
                "--output",
                str(out),
                "--arm",
                arm,
                "--dp",
                "1",
                "--ep",
                "1",
            ],
        )
        main()
        pair[arm] = json.loads((out / "summary.json").read_text())
        assert "do not log this" not in (out / "rank-0.json").read_text()
    validate_pair(pair)
