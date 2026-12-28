"""HTTP ingestion is isolated from inference. No prompt data is accepted."""

import asyncio
from contextlib import suppress
import json
import os
import secrets

from aiohttp import web
from prometheus_client import CollectorRegistry, CONTENT_TYPE_LATEST, generate_latest

from .metrics import Measurements
from .store import Conflict, Store


def create_app(db, cfg, engines=None):
    app = web.Application(client_max_size=2**21)
    registry = CollectorRegistry()
    store = Store(db, cfg)
    metrics = Measurements(registry, store)
    token = os.environ.get("SDE_TOKEN")
    task = None

    async def resources(app):
        nonlocal task
        try:
            if engines:
                from .engines import collect

                task = asyncio.create_task(collect(engines, registry))
                await asyncio.sleep(0)
                if task.done():
                    task.result()
                    raise RuntimeError("engine collector stopped during startup")
            yield
        finally:
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            store.close()

    def auth(request):
        if token and not secrets.compare_digest(
            request.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()
        ):
            raise web.HTTPUnauthorized()

    async def ingest(request):
        auth(request)
        try:
            payload = await request.json()
            if request.path == "/api/v1/offline":
                added = await asyncio.to_thread(store.add_offline, payload)
                return web.json_response({"inserted": int(added), "duplicates": int(not added)})
            batch = payload if isinstance(payload, list) else [payload]
            if not 0 < len(batch) <= 1000:
                raise ValueError("submit 1 to 1000 events")
            accepted = await asyncio.to_thread(store.insert, batch)
            for event in accepted:
                metrics.record(event)
            return web.json_response({"inserted": len(accepted), "duplicates": len(batch) - len(accepted)})
        except Conflict as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except (ValueError, RecursionError, OverflowError) as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def report(request):
        auth(request)
        data = await asyncio.to_thread(store.report, request.query.get("experiment"))
        return web.json_response(data, dumps=lambda obj: json.dumps(obj, allow_nan=False))

    async def health(request):
        ready = task is None or not task.done()
        return web.json_response({"ok": ready}, status=200 if ready else 503)

    async def scrape(request):
        data = await asyncio.to_thread(generate_latest, registry)
        return web.Response(body=data, headers={"Content-Type": CONTENT_TYPE_LATEST})

    app.cleanup_ctx.append(resources)
    app.router.add_get("/healthz", health)
    app.router.add_get("/metrics", scrape)
    app.router.add_get("/api/v1/report", report)
    app.router.add_post("/api/v1/events", ingest)
    app.router.add_post("/api/v1/offline", ingest)
    return app
