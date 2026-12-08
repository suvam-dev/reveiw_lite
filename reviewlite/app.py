from contextlib import asynccontextmanager
from functools import partial
from threading import Event, Thread
from urllib.parse import parse_qs

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from reviewlite.config import Settings
from reviewlite.dashboard import render_dashboard, trigger_review
from reviewlite.github.checks import post_review_check, post_trigger_comment
from reviewlite.github.client import GitHub
from reviewlite.github.webhooks import (
    REVIEW_ACTIONS,
    CheckRunEvent,
    InstallationEvent,
    IssueCommentEvent,
    PullEvent,
    is_review_trigger,
    valid_signature,
)
from reviewlite.storage import Store
from reviewlite.worker import run_worker


def _resolve_comment_trigger(
    settings: Settings, payload: IssueCommentEvent
) -> PullEvent | None:
    author = payload.comment.user.login if payload.comment.user else ""
    if (
        payload.action != "created"
        or payload.issue.state != "open"
        or payload.issue.pull_request is None
        or author.endswith("[bot]")
        or not is_review_trigger(payload.comment.body, settings.github_app_slug)
        or not settings.github_app_id
        or not settings.github_app_private_key_path
    ):
        return None
    with httpx.Client() as client:
        github = GitHub(settings, client)
        path = github.pull_path(
            payload.repository.owner.login,
            payload.repository.name,
            payload.issue.number,
        )
        token = github.token(payload.installation.id, payload.repository.id)
        pr = github.pull(path, token)
    return PullEvent(
        action="manual_trigger",
        installation=payload.installation,
        repository=payload.repository,
        pull_request=pr,
    )


def _resolve_check_trigger(
    settings: Settings, payload: CheckRunEvent
) -> PullEvent | None:
    is_run_action = (
        payload.action == "requested_action"
        and payload.requested_action is not None
        and payload.requested_action.identifier == "run_review"
    )
    if (
        (payload.action != "rerequested" and not is_run_action)
        or not settings.github_app_id
        or not settings.github_app_private_key_path
    ):
        return None
    owner = payload.repository.owner.login
    repo = payload.repository.name
    with httpx.Client() as client:
        github = GitHub(settings, client)
        token = github.token(payload.installation.id, payload.repository.id)
        if payload.check_run.pull_requests:
            number = payload.check_run.pull_requests[0].number
        else:
            pulls = github.request(
                "GET",
                f"/repos/{owner}/{repo}/commits/{payload.check_run.head_sha}/pulls",
                token,
            ).json()
            open_pulls = [p for p in pulls if p.get("state") == "open"]
            if not open_pulls:
                return None
            number = open_pulls[0]["number"]
        pr = github.pull(github.pull_path(owner, repo, number), token)
    return PullEvent(
        action="manual_trigger",
        installation=payload.installation,
        repository=payload.repository,
        pull_request=pr,
    )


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

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(msg: str = ""):
        return await run_in_threadpool(
            partial(render_dashboard, settings, store, banner=msg)
        )

    @app.get("/api/pr-status/{owner}/{repo}/{number}")
    async def pr_status(owner: str, repo: str, number: int):
        jobs = await run_in_threadpool(partial(store.recent_jobs, 20))
        for job in jobs:
            if job["owner"] == owner and job["repo"] == repo and job["number"] == number:
                return {"status": job["status"], "review_id": job["review_id"]}
        return {"status": "unknown", "review_id": None}

    @app.get("/run/{owner}/{repo}/{number}", response_class=HTMLResponse)
    async def run_from_link(
        owner: str,
        repo: str,
        number: int,
        request: Request,
        installation_id: int | None = None,
        repository_id: int | None = None,
    ):
        ua = request.headers.get("user-agent", "").lower()
        if any(bot in ua for bot in ("bot", "crawler", "spider", "preview", "camo")):
            return RedirectResponse("/", status_code=303)
        pr_url = f"https://github.com/{owner}/{repo}/pull/{number}"
        try:
            result = await run_in_threadpool(
                partial(
                    trigger_review,
                    settings,
                    store,
                    owner,
                    repo,
                    number,
                    installation_id,
                    repository_id,
                )
            )
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            return RedirectResponse(f"/?msg=Error:+{exc}", status_code=303)
        if result == "limit_reached":
            return RedirectResponse(
                f"/?msg=PR+limit+reached+({settings.max_prs_per_account}+PRs+max+per+account)",
                status_code=303,
            )
        if result not in ("queued", "duplicate"):
            return RedirectResponse(pr_url, status_code=303)
        return HTMLResponse(
            f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><title>ReviewLite Running</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #0d1117; color: #e6edf3; display: grid; place-items: center; min-height: 100vh; margin: 0; }}
  .box {{ background: #161b22; border: 1px solid #30363d; border-radius: 12px; padding: 28px 32px; max-width: 440px; text-align: center; }}
  .spin {{ width: 28px; height: 28px; border: 3px solid #30363d; border-top-color: #2ea043; border-radius: 50%; animation: s 0.8s linear infinite; margin: 0 auto 14px; }}
  @keyframes s {{ to {{ transform: rotate(360deg); }} }}
  a {{ color: #58a6ff; text-decoration: none; font-size: 14px; }}
</style></head>
<body><div class="box">
  <div class="spin"></div>
  <h2 style="margin:0 0 8px;font-size:18px;">Reviewing {owner}/{repo}#{number}...</h2>
  <p id="st" style="color:#8b949e;font-size:14px;margin:0 0 16px;">Posting CodeRabbit-style review to GitHub. You will be redirected automatically.</p>
  <a href="{pr_url}">Return to PR now</a>
</div>
<script>
  const target = {pr_url!r};
  const poll = async () => {{
    try {{
      const r = await fetch("/api/pr-status/{owner}/{repo}/{number}");
      const d = await r.json();
      if (d.status && d.status !== "queued" && d.status !== "running") {{
        window.location.replace(target);
        return;
      }}
    }} catch (e) {{}}
    setTimeout(poll, 1000);
  }};
  setTimeout(poll, 1000);
</script></body></html>"""
        )

    @app.post("/trigger")
    async def trigger(request: Request):
        raw = (await request.body()).decode("utf-8", errors="replace")
        form = {k: v[0] for k, v in parse_qs(raw).items() if v}
        owner = form.get("owner", "").strip()
        repo = form.get("repo", "").strip()
        number_raw = form.get("number", "").strip()
        if not (owner and repo and number_raw.isdigit()):
            raise HTTPException(400, "owner, repo, and numeric PR number are required")
        inst_raw = form.get("installation_id", "").strip()
        repo_raw = form.get("repository_id", "").strip()
        try:
            result = await run_in_threadpool(
                partial(
                    trigger_review,
                    settings,
                    store,
                    owner,
                    repo,
                    int(number_raw),
                    int(inst_raw) if inst_raw.isdigit() else None,
                    int(repo_raw) if repo_raw.isdigit() else None,
                )
            )
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            return RedirectResponse(f"/?msg=Error:+{exc}", status_code=303)
        return RedirectResponse(
            f"/?msg={owner}/{repo}%23{number_raw}:+{result}", status_code=303
        )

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
        schema = {
            "pull_request": PullEvent,
            "installation": InstallationEvent,
            "issue_comment": IssueCommentEvent,
            "check_run": CheckRunEvent,
        }.get(event)
        try:
            payload = schema.model_validate_json(body) if schema else None
        except ValidationError:
            raise HTTPException(400, "Invalid event payload") from None
        if isinstance(payload, IssueCommentEvent):
            payload = await run_in_threadpool(
                partial(_resolve_comment_trigger, settings, payload)
            )
        elif isinstance(payload, CheckRunEvent):
            payload = await run_in_threadpool(
                partial(_resolve_check_trigger, settings, payload)
            )
        elif (
            isinstance(payload, PullEvent)
            and not settings.auto_review_on_pr
            and payload.action in REVIEW_ACTIONS
            and not payload.pull_request.draft
            and payload.pull_request.state == "open"
        ):
            await run_in_threadpool(
                partial(
                    post_review_check,
                    settings,
                    payload.installation.id,
                    payload.repository.id,
                    payload.repository.owner.login,
                    payload.repository.name,
                    payload.pull_request.head.sha,
                )
            )
            await run_in_threadpool(
                partial(
                    post_trigger_comment,
                    settings,
                    payload.installation.id,
                    payload.repository.id,
                    payload.repository.owner.login,
                    payload.repository.name,
                    payload.pull_request.number,
                )
            )
        result = await run_in_threadpool(
            partial(
                store.record,
                delivery,
                event,
                payload,
                allow_pr_events=settings.auto_review_on_pr,
                max_prs_per_account=settings.max_prs_per_account,
            )
        )
        return {"status": result}

    return app
