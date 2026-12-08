import hashlib
import html
import json
import logging
import re
from dataclasses import asdict
from threading import Event
from time import monotonic

import httpx

from reviewlite.agent.budget import Budget, Pricing
from reviewlite.agent.graph import review, safe_text
from reviewlite.agent.models import Gemini
from reviewlite.config import Settings
from reviewlite.github.client import GitHub
from reviewlite.github.publisher import Comment, StalePullRequest, publish
from reviewlite.github.source import load_source
from reviewlite.github.webhooks import Identity, PullEvent, Repository
from reviewlite.storage import Store

LOGGER = logging.getLogger(__name__)
_MARKER = re.compile(r"<!-- reviewlite:finding:[a-f\d]{24} -->")


def can_process(settings, policy, private):
    return (
        policy
        and policy["active"]
        and policy["status"] == "running"
        and (
            not private
            or settings.allow_private_processing
            and policy["private_opt_in"]
            and policy["consent"]
        )
    )


def comment_for(finding):
    digest = hashlib.sha256(
        "\x00".join(
            [
                finding.path,
                finding.category,
                finding.title.casefold(),
                *(" ".join(item.quote.split()) for item in finding.evidence),
            ]
        ).encode()
    ).hexdigest()[:24]
    marker = f"<!-- reviewlite:finding:{digest} -->"
    headline = html.escape(finding.title).replace("@", "＠")
    explanation = html.escape(finding.explanation).replace("@", "＠")
    body = f"**{finding.severity.title()} · {headline}**\n\n{explanation}"
    fix = finding.suggested_replacement
    if (
        fix
        and not finding.requires_complex_fix
        and not any(char in fix for char in "`\r\n\x00")
        and safe_text(fix)
    ):
        body += f"\n\n```suggestion\n{fix}\n```"
    return Comment(finding.path, finding.line, body + "\n\n" + marker)


def process(store: Store, github: GitHub, job, budget: Budget):
    settings = github.settings
    current = store.policy(job)
    if (
        not can_process(settings, current, False)
        or current["version"] != job["policy_version"]
    ):
        return "skipped", None, None
    path = github.pull_path(job["owner"], job["repo"], job["number"])
    token = github.token(job["installation_id"], job["repository_id"])
    repo_path = path.rsplit("/pulls/", 1)[0]

    def current_repo():
        return Repository.model_validate(github.request("GET", repo_path, token).json())

    repository = current_repo()
    if repository.id != job["repository_id"] or not can_process(
        settings, current, repository.private
    ):
        return "skipped", None, None

    def enqueue_new_head(pr):
        if pr.head.sha == job["head_sha"] or pr.state != "open" or pr.draft:
            return
        source_id = f"head-refresh:{job['id']}:{pr.head.sha}"
        store.record(
            source_id,
            "pull_request",
            PullEvent(
                action="synchronize",
                installation=Identity(id=job["installation_id"]),
                repository=repository,
                pull_request=pr,
            ),
        )

    pr = github.pull(path, token)
    if pr.head.sha != job["head_sha"] or pr.base.sha != job["base_sha"]:
        enqueue_new_head(pr)
        return "superseded", None, None
    if pr.draft or pr.state != "open":
        return "skipped", None, None
    source = load_source(github, path, token, pr, repository.id)
    refreshed = github.pull(path, token)
    if (
        refreshed.head != pr.head
        or refreshed.base != pr.base
        or refreshed.state != "open"
        or refreshed.draft
    ):
        enqueue_new_head(refreshed)
        return "superseded", None, None
    current = store.policy(job)
    if (
        not can_process(settings, current, current_repo().private)
        or current["version"] != job["policy_version"]
    ):
        return "skipped", None, None

    def still_authorized():
        policy = store.policy(job)
        return (
            can_process(settings, policy, current_repo().private)
            and policy["version"] == job["policy_version"]
        )

    result = review(source, Gemini(budget, still_authorized), budget)
    status = "partial" if result.partial else "completed"
    # Persist counts and usage, keeping model output and private source in memory.
    report = json.dumps(
        {
            "reviewed": result.reviewed,
            "omitted": result.omitted,
            "findings": len(result.findings),
            "estimated_cost_usd": budget.cost,
        }
    )
    if not (settings.auto_publish and current["auto_publish"] and result.reviewed):
        return status, report, None

    def authorized():
        policy = store.policy(job)
        return (
            can_process(settings, policy, current_repo().private)
            and policy["version"] == job["policy_version"]
            and policy["auto_publish"]
        )

    login = settings.github_app_slug + "[bot]"
    existing = {
        marker
        for item in github.pages(path + "/comments", token)
        if (item.get("user") or {}).get("login") == login
        for marker in _MARKER.findall(item.get("body") or "")
    }
    comments = []
    for item in map(comment_for, result.findings):
        if item.body.splitlines()[-1] not in existing:
            comments.append(item)
    by_severity = ", ".join(
        f"{severity} {sum(item.severity == severity for item in result.findings)}"
        for severity in ("critical", "high", "medium", "low")
    )
    summary = (
        f"ReviewLite reviewed {result.reviewed} changed file(s) and omitted {result.omitted}. "
        f"Verified findings: {by_severity}. Estimated inference cost: ${budget.cost:.5f}."
    )
    if result.partial:
        summary += " Review coverage was partial."
    try:
        review_id = publish(
            github,
            path,
            token,
            pr.head.sha,
            f"<!-- reviewlite:job:{job['id']} -->",
            summary,
            comments,
            authorized,
        )
    except StalePullRequest:
        enqueue_new_head(github.pull(path, token))
        return "superseded", report, None
    return status, report, review_id


def run_worker(settings: Settings, store: Store, stop: Event, active: Event):
    if not (
        settings.github_app_id
        and settings.github_app_private_key_path
        and (settings.google_api_key or settings.groq_api_key)
        and settings.flash_model
        and settings.model_pricing_json_path
    ):
        return
    try:
        pricing = Pricing.model_validate_json(
            settings.model_pricing_json_path.read_bytes()
        )
        if settings.flash_model not in pricing.rates or (
            settings.pro_model and settings.pro_model not in pricing.rates
        ):
            raise ValueError("Model rates are missing")
    except (OSError, ValueError):
        LOGGER.error("Review worker configuration is invalid")
        return

    with httpx.Client(timeout=8) as client:
        github = GitHub(settings, client)
        active.set()
        next_prune = monotonic() + 3600
        try:
            while not stop.is_set():
                if monotonic() >= next_prune:
                    store.prune()
                    next_prune = monotonic() + 3600
                if not (job := store.claim()):
                    stop.wait(0.5)
                    continue
                budget = Budget(settings, pricing)
                github.deadline = budget.deadline
                try:
                    status, report, review_id = process(store, github, job, budget)
                except StalePullRequest:
                    status, report, review_id = "superseded", None, None
                except Exception as exc:  # noqa: BLE001 - isolate each job from worker failure
                    LOGGER.warning("Review failed (%s)", type(exc).__name__)
                    status, report, review_id = "failed", None, None
                store.finish(
                    job,
                    status,
                    report,
                    review_id,
                    [asdict(item) for item in budget.events],
                )
        finally:
            active.clear()
