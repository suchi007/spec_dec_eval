import json

import pytest

from spec_eval.cli import demo_rows
from spec_eval.report import interval, markdown, reports
from spec_eval.schema import config, good, tpot, validate
from spec_eval.store import Conflict, Store


def pair():
    return [dict(e, planned_requests=1) for _, e in zip(range(2), demo_rows())]


def small():
    return config(overrides={"policy": {"min_pairs": 2, "min_requests_per_run": 1}})


def test_default_demo():
    cfg = config("examples/evaluation.yaml")
    assert cfg == config()
    cases = reports(demo_rows(), cfg)
    assert [c["status"] for c in cases] == ["reject", "pass", "insufficient"]
    assert cases[1]["pairs"] == 8 and cases[1]["arms"]["spec"]["requests"] == 960
    assert cases[1]["score"]["lower"] > 0
    assert cases[2]["goodput_gain"] is None
    assert cases[2]["arms"]["base"]["cost_per_million"] is None
    json.dumps(cases, allow_nan=False)
    assert "10 QPS" in markdown({"cases": cases, "config": cfg})


def test_no_counterfeit_evidence():
    b, s = pair()
    base = [b, s, dict(b, run="r1")]
    for kw, reason in [
        ({"planned_requests": 3}, "incomplete_plan"),
        ({"planned_offset_ms": 123}, "different_schedule"),
        ({"output_hash": None}, "missing_output_evidence"),
        ({"max_gap_ms": None}, "missing_stream_or_usage"),
        ({"input_tokens": 10}, "different_input_tokenization"),
        ({"fingerprint": "1" * 64}, "unverified_inputs"),
        ({"lag_ms": 101}, "load_generator_lag"),
        ({"ok": False, "error_kind": "concurrency_limit"}, "concurrency_limit"),
        ({"request_id": "other"}, "unpaired_request_ids"),
    ]:
        case = reports(base + [dict(s, run="r1", **kw)], small())[0]
        assert reason in case["invalid"] and not case["pass"] and not case["valid"]
    case = reports(base + [dict(s, run="r1", output_hash="a" * 64)], small())[0]
    assert not case["pass"] and "output_mismatch" in case["failed_checks"]
    assert reports([dict(s, source="online", qps=0)], small()) == []


def test_external_quality_and_missing_tokens():
    values = pair()
    rows = [
        dict(e, run=str(j), start_s=e["start_s"] + j * 60, end_s=e["end_s"] + j * 60 + j)
        for j in range(2)
        for e in values
    ]
    cfg = small()
    cfg["policy"]["quality"] = "external"
    assert "missing_external_quality" in reports(rows, cfg)[0]["invalid"]
    case = reports([dict(e, quality_ok=True) for e in rows], cfg)[0]
    assert case["valid"]
    one = dict(rows[0], ttft_ms=10, e2e_ms=10, output_tokens=1, max_gap_ms=0)
    assert good(one, cfg["slo"]) and tpot(one) is None
    assert not good(dict(one, output_tokens=None), cfg["slo"])
    assert not good(dict(one, quality_ok=False), cfg["slo"])
    assert not good(dict(one, stream=False), cfg["slo"])
    assert not good(dict(one, ok=False), cfg["slo"])


def test_normalized_metrics_and_paired_uncertainty():
    b, s = pair()
    rows = []
    for i in range(3):
        for arm in (b, s):
            t = (20 if arm["arm"] == "base" else 10) + i
            rows.append(
                dict(
                    arm,
                    run=str(i),
                    start_s=i * 30,
                    end_s=i * 30 + t,
                    output_tokens=100,
                    e2e_ms=t * 100,
                    ttft_ms=100,
                    max_gap_ms=50,
                )
            )
    cfg = small()
    cfg["resources"]["spec"]["cards"] = 4
    cfg["policy"]["primary"] = "e2e_p95_ms"
    case = reports(rows, cfg)[0]
    assert case["score"]["point"] == pytest.approx(1 - 11.9 / 21.9)
    assert case["arms"]["base"]["goodput_per_card"] == pytest.approx(1 / 42)
    assert case["goodput_gain"]["point"] == pytest.approx(21 / 22 - 1)
    assert case["arms"]["spec"]["cost_per_million"] == pytest.approx(33 * 20 / 3600 * 1e6 / 300)
    assert case["score"]["lower"] <= case["score"]["point"] <= case["score"]["upper"]
    assert interval([], "e2e_p95_ms", 5) is None


def test_store_idempotency_and_policy_lock(tmp_path):
    db = tmp_path / "ledger.db"
    b, s = pair()
    store = Store(db, small())
    assert len(store.insert([b, b])) == 1
    assert not store.report()["cases"][0]["valid"]
    with pytest.raises(Conflict):
        store.insert([s, dict(b, lag_ms=20)])
    assert store.report()["cases"][0]["arms"]["spec"]["requests"] == 0
    assert len(store.insert([b, s])) == 1
    store.close()
    cfg = small()
    cfg["slo"]["ttft_ms"] = 1
    store = Store(db, cfg)
    with pytest.raises(Conflict):
        store.insert([b])
    store.insert([dict(b, experiment="new")])
    assert store.report("demo")["config"]["demo"]["slo"]["ttft_ms"] == 500
    store.close()


def test_strict_contract():
    sample = pair()[0]
    for fields in (
        {"output_tokens": True},
        {"prompt": "private"},
        {"end_s": float("nan")},
        {"e2e_ms": 0},
        {"source": "unknown"},
        {"engine": "bad name"},
        {"arm": "123"},
    ):
        with pytest.raises(ValueError):
            validate(dict(sample, **fields))
    for overrides in ({"unknown": {}}, {"policy": {"quality": "unchecked"}}, {"slo": {"tpot_ms": -1}}):
        with pytest.raises(ValueError):
            config(overrides=overrides)
    store = Store(":memory:", config(overrides={"limits": {"max_series": 1}}))
    with pytest.raises(Conflict):
        store.insert(pair())
    assert store.report()["cases"] == []
    store.close()


def test_fake_repeat_and_lag_detected():
    b, s = pair()
    rows = [dict(e, run=str(i)) for i in range(2) for e in (b, s)]
    assert "overlapping_repeats" in reports(rows, small())[0]["invalid"]
    assert (
        "incomplete_repeats" in reports([dict(e, planned_repeats=3) for e in rows], small())[0]["invalid"]
    )
    shifted = [
        dict(s, request_id="second", start_s=s["start_s"] + 0.1, planned_offset_ms=1000),
        dict(b, request_id="second", start_s=b["start_s"] + 1, planned_offset_ms=1000),
    ]
    assert "actual_schedule_mismatch" in reports([b, s] + shifted, small())[0]["invalid"]
    with pytest.raises(ValueError):
        validate(dict(b, end_s=b["start_s"]))


def test_pooled_quantile_matches_explicit_resampling():
    from spec_eval.report import pooled_p95, quantile
    from collections import Counter

    batches = [[3, 5, 8], [1, 2, 3, 3, 25], [7]]
    compute = pooled_p95(batches)
    for order in ([0, 1, 1], [0, 0, 2], [2, 2, 2], [0, 1, 2]):
        assert compute(Counter(order)) == pytest.approx(
            quantile([v for i in order for v in batches[i]], 0.95)
        )
