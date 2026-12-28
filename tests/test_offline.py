import json
import asyncio

from aiohttp.test_utils import TestServer
from prometheus_client import CollectorRegistry, generate_latest
import pytest

from spec_eval.cli import parser
from spec_eval.metrics import Measurements
from spec_eval.report import markdown
from spec_eval.schema import config
from spec_eval.server import create_app
from spec_eval.store import Conflict, Store


def sample():
    row = dict(experiment="di", run="r1", workload="math", engine="deepinfer")
    for a, t in [("base", 10), ("spec", 8)]:
        row[a] = dict(
            arm=a,
            seconds=t,
            mode="offline",
            fingerprint="a" * 64,
            output_hash="b" * 64,
            output_tokens=1000,
            requests=100,
        )
    return row


def test_native_offline_units():
    store = Store(":memory:", config())
    pair = sample()
    for i in range(5):
        assert store.add_offline(dict(pair, run=str(i)))
    assert not store.add_offline(dict(pair, run="1"))
    report = store.report()
    case = report["offline"][0]
    assert len(report["cases"]) == 0
    assert case["gain"]["point"] == 0.25
    assert case["arms"]["base"]["tokens_per_card"] == 50
    assert "25.00%" in markdown(report)
    registry = CollectorRegistry()
    Measurements(registry, store)
    metrics = generate_latest(registry).decode()
    assert "sde_offline_value{" in metrics and "sde_report_value{" not in metrics
    for other in [{"mode": "diagnostic"}, {"fingerprint": "f" * 64}, {"seconds": 0}, {"requests": 99}]:
        with pytest.raises(ValueError):
            store.add_offline(dict(pair, spec={**pair["spec"], **other}))
    mismatch = dict(pair, spec=dict(pair["spec"], output_hash="c" * 64))
    store.add_offline(mismatch)
    assert store.report()["offline"][0]["gain"] is None
    with pytest.raises(Conflict):
        store.add_offline(pair)
    store.close()


@pytest.mark.asyncio
async def test_offline_command(tmp_path, monkeypatch):
    monkeypatch.setenv("SDE_TOKEN", "testing")
    pair = sample()
    async with TestServer(create_app(":memory:", config())) as app:
        url = str(app.make_url("")).rstrip("/")
        flags = ["offline", "--url", url]
        for k in ("experiment", "engine", "workload", "run"):
            flags.extend(["--" + k, pair[k]])
        for a in ("base", "spec"):
            path = tmp_path / (a + ".json")
            path.write_text(json.dumps(pair[a]))
            flags.extend(["--" + a, str(path)])
        args = parser().parse_args(flags)
        await asyncio.to_thread(args.func, args)
        path = tmp_path / "report.json"
        args = parser().parse_args(["report", "--url", url, "--format", "json", "--out", str(path)])
        await asyncio.to_thread(args.func, args)
        assert json.loads(path.read_text())["offline"][0]["pairs"] == 1


def test_mixed_k_cannot_claim_speedup():
    store = Store(":memory:", config())
    for i in range(5):
        pair = sample()
        pair["spec"]["k"] = i
        store.add_offline(dict(pair, run=str(i)))
    case = store.report()["offline"][0]
    assert not case["consistent_settings"] and case["gain"] is None
    store.close()
