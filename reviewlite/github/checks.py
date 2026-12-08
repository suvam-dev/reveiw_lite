import logging

import httpx

from reviewlite.config import Settings
from reviewlite.github.client import GitHub

LOGGER = logging.getLogger(__name__)
CHECK_NAME = "ReviewLite"
RUN_ACTION = [
    {
        "label": "Run Review",
        "description": "Run ReviewLite AI code review on this PR",
        "identifier": "run_review",
    }
]


def post_review_check(
    settings: Settings,
    installation_id: int,
    repository_id: int,
    owner: str,
    repo: str,
    head_sha: str,
    status: str = "completed",
    conclusion: str | None = "neutral",
    title: str = "Ready to review",
    summary: str = "Click **Run Review** above (or **Re-run** in Checks) to review this PR with ReviewLite.",
    include_action: bool = True,
) -> None:
    if not (settings.github_app_id and settings.github_app_private_key_path):
        return
    payload: dict = {
        "name": CHECK_NAME,
        "head_sha": head_sha,
        "status": status,
        "output": {"title": title, "summary": summary},
    }
    if status == "completed" and conclusion:
        payload["conclusion"] = conclusion
    if include_action:
        payload["actions"] = RUN_ACTION
    try:
        with httpx.Client() as client:
            github = GitHub(settings, client)
            token = github.checks_token(installation_id, repository_id)
            github.request(
                "POST", f"/repos/{owner}/{repo}/check-runs", token, json=payload
            )
    except (httpx.HTTPError, ValueError, OSError) as exc:
        LOGGER.warning(
            "Unable to update check run for %s/%s@%s: %s",
            owner,
            repo,
            head_sha[:7],
            exc,
        )


_TRIGGER_MARKER = "<!-- reviewlite:trigger-comment -->"


def post_trigger_comment(
    settings: Settings,
    installation_id: int,
    repository_id: int,
    owner: str,
    repo: str,
    number: int,
) -> None:
    if not (settings.github_app_id and settings.github_app_private_key_path):
        return
    base_url = settings.public_base_url.rstrip("/")
    trigger_url = (
        f"{base_url}/run/{owner}/{repo}/{number}"
        f"?installation_id={installation_id}&repository_id={repository_id}"
    )
    body = (
        "### ReviewLite\n\n"
        f"[![Run Review](https://img.shields.io/badge/%E2%96%B6%20Run%20Review-238636?style=for-the-badge)]({trigger_url})\n\n"
        "Click **Run Review** above, open **Details** on the **ReviewLite** check, "
        "or comment `@reviewlite review`.\n\n"
        f"{_TRIGGER_MARKER}"
    )
    try:
        with httpx.Client() as client:
            github = GitHub(settings, client)
            token = github.token(installation_id, repository_id)
            comments_path = f"/repos/{owner}/{repo}/issues/{number}/comments"
            for item in github.pages(comments_path, token):
                if _TRIGGER_MARKER in (item.get("body") or ""):
                    return
            github.request("POST", comments_path, token, json={"body": body})
    except (httpx.HTTPError, ValueError, OSError) as exc:
        LOGGER.warning(
            "Unable to post trigger comment on %s/%s#%s: %s",
            owner,
            repo,
            number,
            exc,
        )
