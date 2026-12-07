import base64
import binascii
from functools import lru_cache
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx

from reviewlite.agent.graph import ReviewInput, safe_text
from reviewlite.agent.schemas import ContextRequest
from reviewlite.github.client import GitHub
from reviewlite.github.context import ContextLookups
from reviewlite.github.diff import added_lines
from reviewlite.github.webhooks import PullRequest

_EXCLUDED = {
    "package-lock.json",
    "uv.lock",
    "poetry.lock",
    "yarn.lock",
    "pnpm-lock.yaml",
}
_PATH_LIMIT = 512


def valid_path(path: str) -> bool:
    return (
        0 < len(path) <= _PATH_LIMIT
        and not path.startswith("/")
        and all(part not in {"", ".", ".."} for part in path.split("/"))
        and not any(ord(char) < 32 for char in path)
    )


def load_source(
    github: GitHub, path: str, token: str, pr: PullRequest, repository_id: int
) -> ReviewInput:
    patches = {}
    anchors = {}
    omitted = 0
    repo_path = path.rsplit("/pulls/", 1)[0]
    may_read_head = pr.head.repo is not None and pr.head.repo.id == repository_id

    for item in github.pages(path + "/files", token):
        filename = item["filename"]
        parts = PurePosixPath(filename).parts
        patch = item.get("patch") or ""
        if (
            len(patch) > 6500
            or not valid_path(filename)
            or not safe_text(filename + "\n" + patch)
            or any(
                part.lower() in {"vendor", "node_modules", "generated", "dist"}
                for part in parts
            )
            or parts[-1] in _EXCLUDED
            or filename.endswith((".min.js", ".min.css", ".pem", ".key"))
            or parts[-1].startswith(".env")
        ):
            omitted += 1
            continue
        found = added_lines(patch)
        if not found or len(found) != item["additions"]:
            omitted += 1
            continue
        patches[filename] = patch
        anchors[filename] = found

    @lru_cache(maxsize=12)
    def read_file(filename: str) -> str | None:
        if (
            not may_read_head
            or not valid_path(filename)
            or PurePosixPath(filename).name.startswith(".env")
            or filename.endswith((".pem", ".key"))
        ):
            return None
        try:
            data = github.request(
                "GET",
                f"{repo_path}/contents/{quote(filename, safe='/')}",
                token,
                params={"ref": pr.head.sha},
            ).json()
            if (
                not isinstance(data, dict)
                or data.get("type") != "file"
                or data.get("encoding") != "base64"
                or not 0 <= data.get("size", -1) <= 96_000
            ):
                return None
            encoded = "".join(data["content"].split())
            if len(encoded) > 128_000:
                return None
            text = base64.b64decode(encoded, validate=True).decode()
        except httpx.HTTPStatusError as error:
            if error.response.status_code in {403, 404}:
                return None
            raise
        except (binascii.Error, UnicodeError):
            return None
        if "\x00" in text or not safe_text(text):
            return None
        return text

    def read(request: ContextRequest) -> dict[int, str]:
        if not 0 <= request.end_line - request.start_line < 120:
            return {}
        text = read_file(request.path)
        if text is None:
            return {}
        start = request.start_line
        return dict(enumerate(text.splitlines()[start - 1 : request.end_line], start))

    @lru_cache(maxsize=1)
    def list_tree() -> dict:
        if not may_read_head:
            return {}
        try:
            data = github.request(
                "GET",
                f"{repo_path}/git/trees/{pr.head.sha}",
                token,
                params={"recursive": "1"},
            ).json()
        except httpx.HTTPStatusError as error:
            if error.response.status_code in {403, 404}:
                return {}
            raise
        paths = [
            item["path"]
            for item in data.get("tree", [])[:3000]
            if item.get("type") == "blob"
            and valid_path(item["path"])
            and safe_text(item["path"])
        ]
        return {
            "paths": paths,
            "truncated": bool(data.get("truncated"))
            or len(data.get("tree", [])) > 3000,
        }

    @lru_cache(maxsize=1)
    def previous_reviews() -> list[dict]:
        items = []
        app_slug = github.settings.github_app_slug
        if not app_slug:
            return items
        for item in github.pages(path + "/comments", token):
            body = item.get("body") or ""
            filename = item.get("path") or ""
            if (
                (item.get("user") or {}).get("login") == app_slug + "[bot]"
                and valid_path(filename)
                and safe_text(filename + "\n" + body)
            ):
                headline = body.split("\n", 1)[0][:160]
                items.append(
                    {"path": filename, "line": item.get("line"), "headline": headline}
                )
            if len(items) >= 30:
                break
        return items

    metadata = {
        "title": pr.title[:300] if safe_text(pr.title) else "",
        "body": (pr.body or "")[:800] if safe_text(pr.body or "") else "",
        "same_repository_context_available": may_read_head,
    }
    lookups = ContextLookups(read_file, list_tree, previous_reviews, patches)
    return ReviewInput(patches, anchors, metadata, read, omitted, lookups)
