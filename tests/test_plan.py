import pytest
from prometheus_client import CollectorRegistry, generate_latest

from spec_eval.cli import demo_rows, parser
from spec_eval.metrics import Measurements
from spec_eval.report import markdown, reports
from spec_eval.schema import config
from spec_eval.store import Store, Conflict


def entry(qps=10, **overrides):
    row = dict(
        workload="chat",
        qps=qps,
        pairs=8,
        requests_per_run=120,
        base_engine="synthetic",
        spec_engine="synthetic",
    )
    return {**row, **overrides}


def test_plan_missing_case_then_recovery(tmp_path):
    cfg = config(overrides={"plan": [entry(), entry(4)]})
    db = tmp_path / "ledger.db"
    store = Store(db, cfg)
    events = [e for e in demo_rows() if e["qps"] == 10]
    store.insert(events)
    report = store.report()
    missing, good = report["cases"]
    assert good["pass"] and missing["status"] == "insufficient"
    assert "missing_planned_case" in markdown(report)
    registry = CollectorRegistry()
    Measurements(registry, store)
    assert b"missing_planned_case" in generate_latest(registry)
    store.close()
    store = Store(db, config())
    with pytest.raises(Conflict):
        store.insert(events[:1])
    store.close()
    store = Store(db, cfg)
    store.insert([e for e in demo_rows() if e["qps"] == 4])
    assert [case["status"] for case in store.report()["cases"]] == ["reject", "pass"]
    store.close()


def test_plan_strict_gate(tmp_path, monkeypatch):
    cfg = config(overrides={"plan": [entry()]})
    cfg["manifest"] = {k: "test" for k in cfg["manifest"]}
    store = Store(":memory:", cfg)
    store.insert([e for e in demo_rows() if e["qps"] == 10])
    response = store.report()
    monkeypatch.setattr("spec_eval.cli.api", lambda *args: response)
    args = parser().parse_args(
        [
            "report",
            "--experiment",
            "demo",
            "--require-plan",
            "--format",
            "json",
            "--out",
            str(tmp_path / "result.json"),
        ]
    )
    args.func(args)
    for key, value in [("manifest", config()["manifest"]), ("plan", [])]:
        with monkeypatch.context() as ctx:
            ctx.setitem(response["config"]["demo"], key, value)
            with pytest.raises(SystemExit) as exc:
                args.func(args)
            assert exc.value.code == 2
    store.insert([e for e in demo_rows() if e["qps"] == 4])
    response = store.report()
    assert "unplanned_case" in response["cases"][0]["invalid"]
    with pytest.raises(SystemExit) as exc:
        args.func(args)
    assert exc.value.code == 2
    store.close()


def test_plan_schema_and_boundaries():
    for plan in ([entry(), entry(10.0)], [entry(pairs=1)], [entry(0)], [entry(extra=True)], "bad"):
        with pytest.raises(ValueError):
            config(overrides={"plan": plan})
    cfg = config(overrides={"plan": [entry(requests_per_run=121, pairs=9, base_engine="other")]})
    rows = [e for e in demo_rows() if e["qps"] == 10]
    rows[0]["planned_offset_ms"] += 20
    invalid = reports(rows, cfg)[0]["invalid"]
    assert {
        "planned_engine_mismatch",
        "planned_qps_mismatch",
        "planned_requests_mismatch",
        "planned_pairs_mismatch",
    } <= set(invalid)
