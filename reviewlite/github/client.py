import time
from collections.abc import Iterator
from datetime import datetime

import httpx
import jwt
from pydantic import TypeAdapter

from reviewlite.config import Settings
from reviewlite.github.webhooks import Name, PullRequest


class GitHub:
    def __init__(self, settings: Settings, client: httpx.Client):
        self.settings = settings
        self.client = client
        self.deadline: float | None = None
        self.tokens: dict[tuple[int, int], tuple[str, float]] = {}

    def request(self, method: str, path: str, token: str, **kwargs) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": self.settings.github_api_version,
        }
        for attempt in range(2 if method == "GET" else 1):
            try:
                if self.deadline is None:
                    response = self.client.request(
                        method,
                        "https://api.github.com" + path,
                        headers=headers,
                        **kwargs,
                    )
                else:
                    remaining = self.deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Review deadline exceeded")
                    response = self.client.request(
                        method,
                        "https://api.github.com" + path,
                        headers=headers,
                        timeout=min(8, remaining),
                        **kwargs,
                    )
            except (httpx.NetworkError, httpx.TimeoutException):
                if method != "GET" or attempt:
                    raise
                continue
            if method != "GET" or attempt:
                return response.raise_for_status()
            delay = self._retry_delay(response)
            if (
                delay is None
                or delay > 2
                or (
                    self.deadline is not None
                    and time.monotonic() + delay >= self.deadline
                )
            ):
                return response.raise_for_status()
            time.sleep(delay)
        raise RuntimeError("GitHub request did not return a response")

    @staticmethod
    def _retry_delay(response: httpx.Response) -> float | None:
        if response.status_code in {403, 429}:
            try:
                if limit := response.headers.get("retry-after"):
                    return max(0, int(limit))
                if response.headers.get("x-ratelimit-remaining") == "0":
                    return max(
                        0, int(response.headers["x-ratelimit-reset"]) - time.time()
                    )
            except (KeyError, ValueError):
                return None
        if response.status_code in {502, 503, 504}:
            return 0.25
        return None

    def token(self, installation: int, repository: int) -> str:
        return self._mint_token(
            installation,
            repository,
            {"contents": "read", "pull_requests": "write"},
            cache_key=(installation, repository),
        )

    def checks_token(self, installation: int, repository: int) -> str:
        return self._mint_token(
            installation,
            repository,
            {"checks": "write"},
            cache_key=(installation, repository, "checks"),
        )

    def _mint_token(
        self,
        installation: int,
        repository: int,
        permissions: dict[str, str],
        cache_key: tuple,
    ) -> str:
        now = int(time.time())
        if (cached := self.tokens.get(cache_key)) and cached[1] > now + 60:
            return cached[0]
        path = self.settings.github_app_private_key_path
        app_id = self.settings.github_app_id
        if not path or not app_id:
            raise ValueError("GitHub App credentials are required")
        app_token = jwt.encode(
            {"iat": now - 60, "exp": now + 480, "iss": str(app_id)},
            path.read_bytes(),
            algorithm="RS256",
        )
        data = self.request(
            "POST",
            f"/app/installations/{installation}/access_tokens",
            app_token,
            json={
                "repository_ids": [repository],
                "permissions": permissions,
            },
        ).json()
        expires = datetime.fromisoformat(data["expires_at"]).timestamp()
        self.tokens[cache_key] = (data["token"], expires)
        return data["token"]

    def pages(self, path: str, token: str, limit: int = 30) -> Iterator[dict]:
        for page in range(1, limit + 1):
            response = self.request(
                "GET", path, token, params={"per_page": 100, "page": page}
            )
            yield from response.json()
            if "next" not in response.links:
                return
        raise ValueError("GitHub pagination limit exceeded")

    @staticmethod
    def pull_path(owner: str, repo: str, number: int) -> str:
        validator = TypeAdapter(Name)
        if number < 1 or owner in {".", ".."} or repo in {".", ".."}:
            raise ValueError("Invalid repository or pull request")
        return f"/repos/{validator.validate_python(owner)}/{validator.validate_python(repo)}/pulls/{number}"

    def pull(self, path: str, token: str) -> PullRequest:
        return PullRequest.model_validate(self.request("GET", path, token).json())
