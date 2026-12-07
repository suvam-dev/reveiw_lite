import json

import httpx
import pytest

from reviewlite.config import Settings
from reviewlite.github.client import GitHub
from reviewlite.github.diff import added_lines
from reviewlite.github.publisher import Comment, StalePullRequest, publish


def test_diff_requires_complete_hunks():
    patch = "@@ -4,2 +4,3 @@\n same\n-old\n+first\n+second\n@@ -10,0 +13 @@\n+third"
    assert added_lines(patch) == {5: "first", 6: "second", 13: "third"}
    assert added_lines(patch.rsplit("\n", 1)[0]) == {}


@pytest.mark.parametrize("changed", [False, True])
def test_publisher_anchors_comment_and_rechecks_head(changed):
    head = "a" * 40
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "POST":
            assert json.loads(request.content) == {
                "commit_id": head,
                "event": "COMMENT",
                "body": "Test\n\n<!-- marker -->",
                "comments": [
                    {
                        "path": "example.py",
                        "line": 4,
                        "body": "Test comment",
                        "side": "RIGHT",
                    }
                ],
            }
            return httpx.Response(200, json={"id": 99})
        if request.url.path.endswith("/reviews"):
            return httpx.Response(200, json=[])
        return httpx.Response(
            200,
            json={
                "number": 1,
                "state": "open",
                "draft": False,
                "head": {"sha": "b" * 40 if changed else head},
                "base": {"sha": "c" * 40},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        github = GitHub(Settings(github_app_slug="reviewlite"), client)
        args = (
            github,
            "/repos/example/sandbox/pulls/1",
            "token",
            head,
            "<!-- marker -->",
            "Test",
            [Comment("example.py", 4, "Test comment")],
        )
        if changed:
            with pytest.raises(StalePullRequest):
                publish(*args)
            assert all(request.method == "GET" for request in requests)
        else:
            assert publish(*args) == 99


def test_rate_limit_retries_reads_only():
    requests = []

    def handler(request):
        requests.append(request)
        limited = request.method == "POST" or len(requests) == 1
        if limited:
            return httpx.Response(429, headers={"retry-after": "0"})
        return httpx.Response(200, json={"id": 1})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        github = GitHub(Settings(), client)
        assert github.request("GET", "/test", "token").json() == {"id": 1}
        with pytest.raises(httpx.HTTPStatusError):
            github.request("POST", "/test", "token")
    assert [request.method for request in requests] == ["GET", "GET", "POST"]


def test_publisher_reconciles_after_ambiguous_post_timeout():
    head = "a" * 40
    marker = "<!-- reviewlite:job:test -->"
    posts = 0

    def handler(request):
        nonlocal posts
        if request.method == "POST":
            posts += 1
            raise httpx.ReadTimeout("fixture", request=request)
        if request.url.path.endswith("/reviews"):
            foreign = {
                "id": 1,
                "user": {"login": "somebody"},
                "commit_id": head,
                "body": marker,
            }
            created = {
                "id": 2,
                "user": {"login": "reviewlite[bot]"},
                "commit_id": head,
                "body": marker,
            }
            return httpx.Response(200, json=[foreign, created] if posts else [foreign])
        return httpx.Response(
            200,
            json={
                "number": 1,
                "state": "open",
                "draft": False,
                "head": {"sha": head},
                "base": {"sha": "c" * 40},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        github = GitHub(Settings(github_app_slug="reviewlite"), client)
        assert (
            publish(
                github,
                "/repos/example/sandbox/pulls/1",
                "token",
                head,
                marker,
                "Test",
                [],
            )
            == 2
        )
    assert posts == 1


def test_installation_jwt_exchanges_for_repository_scoped_token(tmp_path):
    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_file = tmp_path / "fixture.pem"
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    exchanges = []

    def handler(request):
        claim = jwt.decode(
            request.headers["authorization"].removeprefix("Bearer "),
            key.public_key(),
            algorithms=["RS256"],
            issuer="987",
        )
        assert claim["exp"] - claim["iat"] <= 600
        assert request.url.path == "/app/installations/123/access_tokens"
        data = json.loads(request.content)
        assert data["permissions"] == {"contents": "read", "pull_requests": "write"}
        repo = data["repository_ids"][0]
        exchanges.append(repo)
        return httpx.Response(
            201, json={"token": f"repo-{repo}", "expires_at": "2099-01-01T00:00:00Z"}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        github = GitHub(
            Settings(github_app_id=987, github_app_private_key_path=key_file), client
        )
        assert github.token(123, 555) == "repo-555"
        assert github.token(123, 555) == "repo-555"
        assert github.token(123, 777) == "repo-777"
    assert exchanges == [555, 777]
