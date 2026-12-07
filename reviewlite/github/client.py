import time
from collections.abc import Iterator

import httpx
import jwt
from pydantic import TypeAdapter

from reviewlite.config import Settings
from reviewlite.github.webhooks import Name, PullRequest


class GitHub:
    def __init__(self, settings: Settings, client: httpx.Client):
        self.settings = settings
        self.client = client
        self.tokens: dict[tuple[int, int], tuple[str, float]] = {}

    def request(self, method: str, path: str, token: str, **kwargs) -> httpx.Response:
        response = self.client.request(
            method,
            "https://api.github.com" + path,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": self.settings.github_api_version,
            },
            **kwargs,
        )
        return response.raise_for_status()

    def token(self, installation: int, repository: int) -> str:
        key = (installation, repository)
        now = int(time.time())
        if (cached := self.tokens.get(key)) and cached[1] > now + 60:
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
                "permissions": {
                    "contents": "read",
                    "pull_requests": "write",
                },
            },
        ).json()
        from datetime import datetime

        expires = datetime.fromisoformat(data["expires_at"]).timestamp()
        self.tokens[key] = (data["token"], expires)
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
