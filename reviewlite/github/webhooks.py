import hashlib
import hmac
import re
from typing import Annotated

from pydantic import BaseModel, Field, PositiveInt, StrictBool

Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]+$", max_length=100)]
Sha = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
REVIEW_ACTIONS = {"opened", "reopened", "ready_for_review", "synchronize"}


class Identity(BaseModel):
    id: PositiveInt


class Owner(BaseModel):
    login: Name


class Repository(Identity):
    owner: Owner
    name: Name
    private: StrictBool


class Revision(BaseModel):
    sha: Sha
    repo: Identity | None = None


class PullRequest(BaseModel):
    number: PositiveInt
    title: str = ""
    body: str | None = None
    draft: StrictBool
    state: str
    head: Revision
    base: Revision


class PullEvent(BaseModel):
    action: str
    installation: Identity
    repository: Repository
    pull_request: PullRequest


class InstallationEvent(BaseModel):
    action: str
    installation: Identity


class Issue(BaseModel):
    number: PositiveInt
    state: str
    pull_request: dict | None = None


class CommentAuthor(BaseModel):
    login: str = Field(max_length=100)


class IssueComment(BaseModel):
    id: PositiveInt
    body: str = ""
    user: CommentAuthor | None = None


class IssueCommentEvent(BaseModel):
    action: str
    installation: Identity
    repository: Repository
    issue: Issue
    comment: IssueComment


class CheckRunPullRequest(BaseModel):
    number: PositiveInt


class CheckRun(BaseModel):
    id: PositiveInt
    head_sha: Sha
    pull_requests: list[CheckRunPullRequest] = []


class RequestedAction(BaseModel):
    identifier: str = ""


class CheckRunEvent(BaseModel):
    action: str
    installation: Identity
    repository: Repository
    check_run: CheckRun
    requested_action: RequestedAction | None = None


def is_review_trigger(body: str, app_slug: str = "") -> bool:
    mentions = [r"@reviewlite(?:\s+review)?"]
    if app_slug:
        mentions.append(rf"@{re.escape(app_slug)}(?:\s+review)?")
    pattern = rf"(?i)(?:^|\s)(?:{'|'.join(mentions)}|/review)(?=$|\s|[.,!?:;])"
    return bool(re.search(pattern, body))


def valid_signature(body: bytes, secret: str, signature: str) -> bool:
    expected = (
        b"sha256="
        + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest().encode()
    )
    return bool(secret) and hmac.compare_digest(expected, signature.encode())
