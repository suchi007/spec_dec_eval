import argparse
import hashlib
import json
import os
from pathlib import Path
import random
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

import yaml
from aiohttp import web

from .report import markdown
from .schema import config
from .server import create_app
from .traffic import add_commands

DEFAULT_URL = "http://127.0.0.1:9108"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def api(url, path, body=None):
    headers = {"Content-Type": "application/json"}
    if os.environ.get("SDE_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["SDE_TOKEN"]
    req = Request(
        url.rstrip("/") + path,
        headers=headers,
        data=None if body is None else json.dumps(body, allow_nan=False).encode(),
    )
    if req.type not in ("http", "https"):
        raise ValueError("expected HTTP(S) URL")
    try:
        with build_opener(NoRedirect, ProxyHandler({})).open(req, timeout=120) as response:
            return json.load(response)
    except HTTPError as e:
        raise ValueError(f"collector HTTP {e.code}: " + e.read(256).decode(errors="replace")) from None


def demo_rows():
    """Deterministic, synthetic data. Never copied from an engine or customer."""
    rng = random.Random(65537)
    for qps in (4, 10, 16):
        for j in range(8):
            for i in range(120):
                n = rng.choice([64, 128, 192, 256])
                digest = hashlib.sha256(f"synthetic-{i}-{n}".encode()).hexdigest()
                for arm in ("base", "spec"):
                    spec = arm == "spec"
                    delay = max(0, qps - (12 if spec else 8))
                    offset = i / qps
                    lag = rng.random() * 2
                    start = (
                        1700000000
                        + qps * 5000
                        + j * 120
                        + (60 if spec != (j % 2 == 1) else 0)
                        + offset
                        + lag / 1000
                    )
                    first = 100 + rng.random() * 250 + 90 * delay
                    gap = (58 if spec else 55) + rng.random() * 35 + 8 * delay
                    e2e = first + (n - 1) * ((5 if spec else 8) + rng.random() * 4 + delay)
                    yield dict(
                        experiment="demo",
                        source="dataset",
                        workload="chat",
                        engine="synthetic",
                        arm=arm,
                        qps=qps,
                        run=f"r{j}",
                        request_id=f"q{i}",
                        ok=True,
                        stream=True,
                        input_tokens=512,
                        output_tokens=n,
                        ttft_ms=first,
                        max_gap_ms=gap,
                        e2e_ms=e2e,
                        start_s=start,
                        end_s=start + e2e / 1000,
                        planned_offset_ms=offset * 1000,
                        planned_requests=120,
                        lag_ms=lag,
                        fingerprint=digest,
                        output_hash=digest,
                    )


def upload(args):
    def read():
        if args.command == "demo":
            yield from demo_rows()
        else:
            with args.file.open(encoding="utf-8-sig") as stream:
                for line in stream:
                    if line.strip():
                        yield json.loads(line)

    from itertools import islice

    rows = read()
    total = {"inserted": 0, "duplicates": 0}
    while True:
        chunk = list(islice(rows, 250))
        if not chunk:
            break
        result = api(args.url, "/api/v1/events", chunk)
        for k in total:
            total[k] += result[k]
    if args.command == "demo":
        native = 0
        for i in range(8):
            row = dict(experiment="demo", workload="chat", engine="synthetic", run=f"r{i}")
            digest = hashlib.sha256(f"batch-{i}".encode()).hexdigest()
            for arm, duration in [("base", 12.0 + i * 0.1), ("spec", 10.0 + i * 0.05)]:
                row[arm] = dict(
                    arm=arm,
                    mode="offline",
                    fingerprint=digest,
                    output_hash=digest,
                    seconds=duration,
                    requests=120,
                    output_tokens=18000,
                )
            native += api(args.url, "/api/v1/offline", row)["inserted"]
        total["offline_pairs_inserted"] = native
    print(json.dumps(total))


def offline(args):
    row = {k: getattr(args, k) for k in ("experiment", "workload", "engine", "run")}
    for side in ("base", "spec"):
        row[side] = json.loads(getattr(args, side).read_text(encoding="utf-8"))
    print(json.dumps(api(args.url, "/api/v1/offline", row)))


def render(args):
    query = "?" + urlencode({"experiment": args.experiment}) if args.experiment else ""
    data = api(args.url, "/api/v1/report" + query)
    if not data["cases"] and not data["offline"]:
        raise ValueError("no matching dataset experiment")
    content = markdown(data) if args.format == "md" else json.dumps(data, ensure_ascii=False, indent=2)
    if args.out:
        args.out.write_text(content + "\n", encoding="utf-8")
    else:
        print(content)
    if args.require_plan:
        if not args.experiment:
            raise ValueError("--require-plan needs a single --experiment")
        cfg = data["config"][args.experiment]
        if not cfg.get("plan") or any(v.strip() in ("", "unspecified") for v in cfg["manifest"].values()):
            print("A registered workload plan and complete manifest are required.", file=sys.stderr)
            raise SystemExit(2)
    if (args.require_plan or args.require_pass) and (
        not data["cases"] or not all(c["pass"] for c in data["cases"])
    ):
        raise SystemExit(2)


def serve(args):
    if not os.getenv("SDE_TOKEN"):
        print("SDE_TOKEN unset. Use only on a trusted private network.", file=sys.stderr)
    app = create_app(args.db, config(args.config), args.engines)
    web.run_app(app, host=args.host, port=args.port, access_log=None)


def parser():
    p = argparse.ArgumentParser(prog="spec-eval")
    sub = p.add_subparsers(dest="command", required=True)
    srv = sub.add_parser("serve", help="collect events, export Prometheus metrics and reports")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=9108)
    srv.add_argument("--db", default="events.sqlite3")
    srv.add_argument("--config")
    srv.add_argument("--engines")
    srv.set_defaults(func=serve)
    add_commands(sub)
    native = sub.add_parser("offline", help="ingest paired native batch summary files")
    native.add_argument("--url", default=DEFAULT_URL)
    for side in ("base", "spec"):
        native.add_argument("--" + side, required=True, type=Path)
    for key in ("experiment", "workload", "engine", "run"):
        native.add_argument("--" + key, required=True)
    native.set_defaults(func=offline)
    for action, text in (
        ("demo", "load deterministic synthetic measurements"),
        ("import", "submit canonical JSONL events"),
        ("report", "retrieve paired dataset and offline reports"),
    ):
        cmd = sub.add_parser(action, help=text)
        cmd.add_argument("--url", default=DEFAULT_URL)
        cmd.set_defaults(func=render if action == "report" else upload)
        if action == "import":
            cmd.add_argument("file", type=Path, help="canonical request events as JSONL")
        elif action == "report":
            cmd.add_argument("--experiment")
            cmd.add_argument("--format", choices=["json", "md"], default="md")
            cmd.add_argument("--out", type=Path)
            cmd.add_argument(
                "--require-plan",
                action="store_true",
                help="require a complete manifest, a pre-registered plan and every replay case to pass",
            )
            cmd.add_argument(
                "--require-pass",
                action="store_true",
                help="exit 2 if any selected case fails or lacks evidence",
            )
    return p


def main():
    args = parser().parse_args()
    try:
        args.func(args)
    except (OSError, URLError, ValueError, yaml.YAMLError) as exc:
        raise SystemExit(str(exc)) from None
