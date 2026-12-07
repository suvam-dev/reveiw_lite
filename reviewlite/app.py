from contextlib import asynccontextmanager
from functools import partial
from threading import Event, Thread

from fastapi import FastAPI, HTTPException, Request
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from reviewlite.config import Settings
from reviewlite.github.webhooks import InstallationEvent, PullEvent, valid_signature
from reviewlite.storage import Store
from reviewlite.worker import run_worker


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    store = Store(settings.database_path)
    active = Event()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await run_in_threadpool(store.initialize)
        stop = Event()
        worker = Thread(
            target=run_worker, args=(settings, store, stop, active), daemon=True
        )
        worker.start()
        try:
            yield
        finally:
            stop.set()
            await run_in_threadpool(worker.join, 10)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.get("/readyz")
    def ready():
        if (
            not active.is_set()
            or not settings.github_webhook_secret
            or not settings.github_webhook_secret.get_secret_value()
        ):
            raise HTTPException(503, "Not ready")
        return {"status": "ok"}

    @app.post("/webhooks/github", status_code=202)
    async def webhook(request: Request):
        secret = settings.github_webhook_secret
        if not secret:
            raise HTTPException(503, "Webhook unavailable")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > settings.max_webhook_bytes:
                raise HTTPException(413, "Payload too large")
            body.extend(chunk)
        if not valid_signature(
            body,
            secret.get_secret_value(),
            request.headers.get("x-hub-signature-256", ""),
        ):
            raise HTTPException(403, "Invalid signature")
        event = request.headers.get("x-github-event", "")
        delivery = request.headers.get("x-github-delivery", "")
        if not (0 < len(delivery) <= 128 and 0 < len(event) <= 64):
            raise HTTPException(400, "Invalid delivery headers")
        schema = {"pull_request": PullEvent, "installation": InstallationEvent}.get(
            event
        )
        try:
            payload = schema.model_validate_json(body) if schema else None
        except ValidationError:
            raise HTTPException(400, "Invalid event payload") from None
        result = await run_in_threadpool(
            partial(store.record, delivery, event, payload)
        )
        return {"status": result}

    return app
