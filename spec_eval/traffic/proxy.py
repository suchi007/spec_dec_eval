"""Single-upstream streaming observer. The bounded telemetry queue is off-path."""

import asyncio
import contextlib
import hmac
import os
import time
import uuid

import aiohttp
from aiohttp import web
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    generate_latest,
)

from .common import auth, common, endpoint, label, positive, session, submit, url
from .observe import Observation


class LiveObserver:
    def __init__(self, args):
        self.args = args
        self.registry = CollectorRegistry()
        self.losses = Counter(
            "sde_proxy_dropped", "Events lost or unacknowledged", ["reason"], registry=self.registry
        )
        self.sent = Counter("sde_proxy_delivered", "Acknowledged events", registry=self.registry)
        Gauge("sde_proxy_queue", "Queued events", registry=self.registry).set_function(
            lambda: self.queue.qsize()
        )

    async def _publish(self, client):
        while True:
            batch = [await self.queue.get()]
            while len(batch) < 50 and not self.queue.empty():
                batch.append(self.queue.get_nowait())
            for attempt in range(3):
                try:
                    result = await submit(client, self.args.collector, batch)
                    if result["inserted"] + result.get("duplicates", 0) == len(batch):
                        self.sent.inc(len(batch))
                        break
                except (
                    aiohttp.ClientError,
                    asyncio.TimeoutError,
                    RuntimeError,
                    TypeError,
                    ValueError,
                ):
                    pass
                if attempt < 2:
                    await asyncio.sleep(0.2 * (attempt + 1))
            else:
                self.losses.labels("collector").inc(len(batch))
            for _ in batch:
                self.queue.task_done()

    async def lifecycle(self, app):
        # On Python 3.9 Queue binds to the active loop on construction.
        self.queue = asyncio.Queue(maxsize=self.args.queue_size)
        async with session(limit=0) as upstream, session() as sink:
            self.upstream = upstream
            worker = asyncio.create_task(self._publish(sink))
            try:
                yield
            finally:
                try:
                    await asyncio.wait_for(self.queue.join(), timeout=6)
                except asyncio.TimeoutError:
                    pass
                worker.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await worker

    def _enqueue(self, event):
        try:
            self.queue.put_nowait(
                {
                    **event,
                    "source": "online",
                    "arm": self.args.arm,
                    "qps": 0,
                    "engine": self.args.engine,
                    "workload": self.args.workload,
                    "experiment": self.args.experiment,
                    "run": self.args.run,
                    "request_id": uuid.uuid4().hex,
                }
            )
        except asyncio.QueueFull:
            self.losses.labels("queue_full").inc()

    async def metrics(self, request):
        return web.Response(
            body=generate_latest(self.registry), headers={"Content-Type": CONTENT_TYPE_LATEST}
        )

    async def forward(self, request):
        required_auth = auth("SDE_PROXY_TOKEN")
        if required_auth and not hmac.compare_digest(
            request.headers.get("Authorization", "").encode(),
            required_auth["Authorization"].encode(),
        ):
            raise web.HTTPUnauthorized()
        headers = {
            key: request.headers[key]
            for key in (
                "Content-Type",
                "Accept",
                "X-Request-ID",
                "OpenAI-Organization",
                "OpenAI-Project",
            )
            if key in request.headers
        }
        if not required_auth and "Authorization" in request.headers:
            headers["Authorization"] = request.headers["Authorization"]
        headers.update(auth("SDE_UPSTREAM_KEY"))
        obs = Observation(stream=False)
        outgoing = None
        error = None
        try:
            body = await request.read()
            async with self.upstream.post(
                endpoint(self.args.upstream, request.path),
                data=body,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=self.args.timeout),
                allow_redirects=False,
            ) as up:
                if up.status != 200:
                    error = f"http_{up.status}"
                obs.stream = up.content_type == "text/event-stream"
                reply = {
                    key: up.headers[key]
                    for key in (
                        "Content-Type",
                        "Cache-Control",
                        "X-Request-ID",
                        "Retry-After",
                    )
                    if key in up.headers
                }
                if obs.stream:
                    reply["X-Accel-Buffering"] = "no"
                outgoing = web.StreamResponse(status=up.status, headers=reply)
                await outgoing.prepare(request)
                async for chunk in up.content.iter_any():
                    now = time.monotonic()
                    await outgoing.write(chunk)
                    if not error:
                        obs.feed(chunk, now)
                await outgoing.write_eof()
                return outgoing
        except web.HTTPException as exc:
            error = f"http_{exc.status}"
            raise
        except asyncio.CancelledError:
            error = "cancelled"
            raise
        except asyncio.TimeoutError:
            error = "timeout"
        except aiohttp.ClientError:
            error = "transport"
        except ConnectionError:
            error = "disconnected"
        finally:
            self._enqueue(obs.finish(error))
        if outgoing is not None and outgoing.prepared:
            # Do not turn an upstream read failure into a complete HTTP stream.
            if request.transport is not None:
                request.transport.close()
            return outgoing
        return web.json_response({"error": error}, status=504 if error == "timeout" else 502)


def make_proxy(args):
    observer = LiveObserver(args)
    app = web.Application(client_max_size=16 * 1024 * 1024)
    app.cleanup_ctx.append(observer.lifecycle)
    app.router.add_get("/metrics", observer.metrics)
    for path in ("/v1/chat/completions", "/v1/completions"):
        app.router.add_post(path, observer.forward)
    return app


def run_proxy(args):
    if (
        args.host not in ("127.0.0.1", "::1", "localhost")
        and os.getenv("SDE_UPSTREAM_KEY")
        and not os.getenv("SDE_PROXY_TOKEN")
    ):
        raise SystemExit("Set SDE_PROXY_TOKEN before exposing a shared SDE_UPSTREAM_KEY.")
    web.run_app(
        make_proxy(args), host=args.host, port=args.port, access_log=None, handler_cancellation=True
    )


def register_proxy(subparsers):
    p = subparsers.add_parser("proxy", help="observe one OpenAI-compatible upstream")
    common(p, "chat")
    p.add_argument("--upstream", type=url, required=True)
    p.add_argument("--arm", required=True, choices=("base", "spec"))
    p.add_argument("--engine", type=label, required=True)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=positive, default=8090)
    p.add_argument("--run", type=label, default="live")
    p.add_argument("--queue-size", type=positive, default=8192)
    p.set_defaults(func=run_proxy)
