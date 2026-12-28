import json
from pathlib import Path

import pytest
from spec_eval.rounds import summarize


def test_batch_clock_and_dynamic_position_denominators():
    lines = Path("examples/rounds.jsonl").read_text().splitlines()
    x = summarize(lines)
    assert x["tau_all"] == 1.75
    assert x["throughput_tok_s"] == pytest.approx(7000 / 15)
    assert x["chain_positions"]["2"]["passed_given_reached"] == 1
    assert x["chain_positions"]["2"]["passed_per_chain_round"] == 2 / 3
    assert x["padding_fraction"] == 1 / 6
    assert x["selected_on_time_per_async_attempt"] == 2 / 3
    assert x["counts"]["truncated"] == 1
    for change in ({"begin_us": 1}, {"mode": "timing"}, {"batch_id": 40}):
        with pytest.raises(ValueError):
            summarize([lines[0], json.dumps(dict(json.loads(lines[1]), **change))])
