"""Optional DeepInfer offline driver. No DeepInfer/torch import on control hosts."""

import argparse
import hashlib
import json
import os
import time
from pathlib import Path
from contextlib import nullcontext

from .engines import RoundExporter


def _digest(obj):
    data = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def load_prompts(path):
    rows = []
    allowed = {"prompt", "messages", "temperature", "max_tokens", "stream", "seed"}
    with path.open(encoding="utf-8-sig") as src:
        for line in src:
            if not line.strip():
                continue
            row = json.loads(line)
            if (
                not isinstance(row, dict)
                or set(row) - allowed
                or ("prompt" in row) == ("messages" in row)
                or ("prompt" in row and not isinstance(row["prompt"], str))
                or ("messages" in row and not isinstance(row["messages"], list))
                or type(row.get("max_tokens", 256)) is not int
                or row.get("max_tokens", 256) <= 0
                or type(row.get("seed", 0)) is not int
                or row.get("temperature", 0) != 0
            ):
                raise ValueError(f"expected greedy prompt or messages at record {len(rows) + 1}")
            rows.append(row)
    if not rows:
        raise ValueError("empty dataset")
    return rows


def summarize_output(output):
    """Read one decode_sequence=False result. Stop checks may trim the last step."""
    if (
        not output
        or not output[-1].finished
        or any(t.token_id < 0 or not 0 <= t.accept_tok <= t.draft_tok for t in output)
    ):
        raise ValueError("incomplete or invalid DeepInfer output")
    # Each final record in a step includes the target token in both counts.
    steps = [t for t in output if t.draft_tok > 0]
    if not steps or any(t.accept_tok < 1 for t in steps):
        raise ValueError("missing draft accounting")
    return {
        "output_hash": _digest([t.token_id for t in output]),
        "output_tokens": len(output),
        "input_tokens": output[0].prompt_len,
        "verified_tokens": sum(t.draft_tok - 1 for t in steps),
        "accepted_tokens": sum(t.accept_tok - 1 for t in steps),
        "drafts": sum(t.draft_tok > 1 for t in steps),
    }


def _measure(llm, rows, params_cls, warmup):
    tokenizer = llm.llm_engine.tokenizer
    inputs, params = [], []
    for r in rows:
        if "prompt" in r:
            ids = tokenizer.encode(r["prompt"])
        else:
            ids = tokenizer.apply_chat_template(r["messages"], tokenize=True, add_generation_prompt=True)
        inputs.append(list(ids))
        params.append(
            params_cls(temperature=0.0, max_tokens=r.get("max_tokens", 256), seq_seed=r.get("seed", 0))
        )
    for _ in range(warmup):
        llm.generate(prompt_token_ids=inputs, sampling_params=params, use_tqdm=False)
    start = time.monotonic_ns()
    outputs = llm.generate(prompt_token_ids=inputs, sampling_params=params, use_tqdm=False)
    end = time.monotonic_ns()
    if len(outputs) != len(rows):
        raise ValueError("DeepInfer omitted requests")
    records = []
    for i, out in enumerate(outputs):
        record = summarize_output(out)
        record["fingerprint"] = _digest([inputs[i], rows[i]])
        records.append(record)
    return {"begin_ns": start, "end_ns": end, "records": records}


def _parse():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset", required=True, type=Path)
    p.add_argument("--model", required=True, type=Path, help="local checkpoint directory")
    p.add_argument("--output", required=True, type=Path, help="new directory on this host")
    p.add_argument(
        "--revision-id", help="trusted immutable checkpoint manifest digest, instead of path identity"
    )
    p.add_argument("--arm", choices=["base", "spec"], required=True)
    p.add_argument("--dp", type=int, default=8)
    p.add_argument("--ep", type=int, default=8)
    p.add_argument("--cp", type=int, default=1)
    p.add_argument("--warmup", type=int, default=1)
    p.add_argument("--prom-port", type=int, help="enable diagnostic hook on loopback port + DP rank")
    p.add_argument("--trust-remote-code", action="store_true")
    return p.parse_args()


def _worker(dp, rank):
    # Use DeepInfer's own launcher and environment setup before importing the engine.
    from _config import create_llm, setup_common_env

    args = _parse()
    model = str(args.model.resolve())
    rows = load_prompts(args.dataset)[rank::dp]
    setup_common_env(
        model_name=model, sampler_force_topk=4096, set_override_experts=True, enable_eplb=True
    )
    os.environ.setdefault("DEEPINFER_BATCH_INVARIANT", "1")
    llm = create_llm(
        model,
        rank,
        ep_size=args.ep,
        cp_size=args.cp,
        data_parallel_size=dp,
        decode_sequence=False,
        disable_log_stats=args.prom_port is None,
        trust_remote_code=args.trust_remote_code,
        max_num_batched_tokens=32768,
        max_model_len=32768,
        max_num_seqs=4,
        gpu_memory_utilization=0.85,
        lookahead_tokens=min(1, int(os.environ["DEEPINFER_USE_NEXTN_DECODE"])),
    )
    try:
        from deepinfer.sampling_params import SamplingParams

        context = nullcontext()
        if args.prom_port is not None:
            exporter = RoundExporter("deepinfer", args.arm)
            exporter.start(args.prom_port + rank)
            context = exporter.hook_deepinfer(llm)
        with context:
            result = _measure(llm, rows, SamplingParams, args.warmup)
        (args.output / f"rank-{rank}.json").write_text(json.dumps(result), encoding="utf8")
    finally:
        llm.close()


def _fingerprint(args, records):
    checkpoint = hashlib.sha256((args.model / "config.json").read_bytes()).hexdigest()
    return _digest(
        {
            "model_config": checkpoint,
            "checkpoint": args.revision_id or str(args.model.resolve()),
            "ep": args.ep,
            "dp": args.dp,
            "cp": args.cp,
            "warmup": args.warmup,
            "requests": [r["fingerprint"] for r in records],
        }
    )


def main():
    args = _parse()
    if os.environ.get("WORLD_SIZE", "1") != "1":
        raise ValueError("this runner requires one host; use the SDK for multi-host deployments")
    if (
        args.warmup < 0
        or min(args.dp, args.cp, args.ep) < 1
        or args.dp * args.cp % args.ep
        or len(load_prompts(args.dataset)) % args.dp
    ):
        raise ValueError("check DP, EP, CP; request count must be divisible by DP")
    if not (args.model / "config.json").is_file():
        raise ValueError("expected local DeepInfer checkpoint with config.json")
    k = int(os.getenv("DEEPINFER_USE_NEXTN_DECODE", "-1"))
    if k < 0:
        raise ValueError("set DEEPINFER_USE_NEXTN_DECODE explicitly before launch")
    from _launch import launch_dp

    args.output.mkdir(parents=True, exist_ok=False)
    launch_dp(_worker, args.dp)
    parts = [
        json.loads((args.output / f"rank-{i}.json").read_text(encoding="utf8")) for i in range(args.dp)
    ]
    seconds = (max(p["end_ns"] for p in parts) - min(p["begin_ns"] for p in parts)) * 1e-9
    records = [r for group in zip(*(p["records"] for p in parts)) for r in group]
    if len(records) != len(load_prompts(args.dataset)):
        raise ValueError("unbalanced or incomplete DP outputs")
    totals = {
        name: sum(r[name] for r in records)
        for name in ["output_tokens", "verified_tokens", "accepted_tokens", "drafts"]
    }
    report = {
        "mode": "diagnostic" if args.prom_port is not None else "offline",
        "arm": args.arm,
        "k": k,
        "ep": args.ep,
        "dp": args.dp,
        "cp": args.cp,
        "seconds": seconds,
        "requests": len(records),
        "tokens_s": totals["output_tokens"] / seconds,
        "output_hash": _digest([r["output_hash"] for r in records]),
        "fingerprint": _fingerprint(args, records),
        **totals,
    }
    (args.output / "summary.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    print(json.dumps(report))


if __name__ == "__main__":
    main()
