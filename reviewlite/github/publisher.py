from collections.abc import Callable
from dataclasses import asdict, dataclass

import httpx

from reviewlite.github.client import GitHub


@dataclass(frozen=True)
class Comment:
    path: str
    line: int
    body: str
    side: str = "RIGHT"


class StalePullRequest(Exception):
    pass


def publish(
    github: GitHub,
    path: str,
    token: str,
    head: str,
    marker: str,
    summary: str,
    comments: list[Comment],
    authorized: Callable[[], bool] | None = None,
) -> int:
    endpoint = path + "/reviews"
    # Only accept reconciliation markers belonging to the authenticated app.
    if not github.settings.github_app_slug:
        raise ValueError("GITHUB_APP_SLUG is required for publication")
    login = github.settings.github_app_slug + "[bot]"

    def reconcile():
        return next(
            (
                review["id"]
                for review in github.pages(endpoint, token)
                if review.get("user", {}).get("login") == login
                and review.get("commit_id") == head
                and (review.get("body") or "").endswith(marker)
            ),
            None,
        )

    if existing := reconcile():
        return existing
    pr = github.pull(path, token)
    if (
        pr.head.sha != head
        or pr.draft
        or pr.state != "open"
        or (authorized is not None and not authorized())
    ):
        raise StalePullRequest
    try:
        response = github.request(
            "POST",
            endpoint,
            token,
            json={
                "commit_id": head,
                "event": "COMMENT",
                "body": summary + "\n\n" + marker,
                "comments": [asdict(comment) for comment in comments],
            },
        )
    except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
        if existing := reconcile():
            return existing
        raise
    return response.json()["id"]
