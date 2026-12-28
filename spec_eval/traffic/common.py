"""CLI validation and transport shared by dataset replay and online observation."""

import argparse
import math
import os
import re
from urllib.parse import urlsplit

import aiohttp


def label(value):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value):
        raise argparse.ArgumentTypeError("expected a 1–64 character label [A-Za-z0-9_.-]")
    return value


def positive(value):
    n = int(value)
    if n <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return n


def seconds(value):
    n = float(value)
    if not math.isfinite(n) or n <= 0:
        raise argparse.ArgumentTypeError("must be finite and positive")
    return n


def url(value):
    try:
        u = urlsplit(value)
        port = u.port
    except ValueError:
        raise argparse.ArgumentTypeError("invalid URL") from None
    if (
        u.scheme not in {"http", "https"}
        or not u.hostname
        or port == 0
        or u.username is not None
        or u.query
        or u.fragment
    ):
        raise argparse.ArgumentTypeError("expected http(s) base URL without credentials or query")
    return value.rstrip("/")


def endpoint(base, path):
    if base.endswith("/v1"):
        base = base[:-3]
    return base + path


def common(p, workload):
    p.add_argument("--collector", "--url", type=url, default="http://127.0.0.1:9108")
    p.add_argument("--experiment", type=label, required=True)
    p.add_argument("--workload", type=label, default=workload)
    p.add_argument("--timeout", type=seconds, default=120, help="upstream timeout in seconds")


def auth(env):
    key = os.environ.get(env)
    return {"Authorization": f"Bearer {key}"} if key else {}


def session(limit=100):
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=limit),
        cookie_jar=aiohttp.DummyCookieJar(),
        trust_env=False,
        headers={"Accept-Encoding": "identity"},
    )


async def submit(client, collector, data):
    """No request bodies, error details or API tokens in error messages."""
    async with client.post(
        collector + "/api/v1/events",
        json=data,
        headers=auth("SDE_TOKEN"),
        allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=5),
    ) as response:
        if response.status != 200:
            raise RuntimeError(f"event collector returned HTTP {response.status}")
        result = await response.json()
        if not isinstance(result, dict) or "inserted" not in result:
            raise RuntimeError("unexpected event collector response")
        return result
