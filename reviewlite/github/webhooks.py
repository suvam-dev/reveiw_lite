import hashlib
import hmac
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


def valid_signature(body: bytes, secret: str, signature: str) -> bool:
    expected = (
        b"sha256="
        + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest().encode()
    )
    return bool(secret) and hmac.compare_digest(expected, signature.encode())
