import base64

import httpx
import pytest

from reviewlite.agent.schemas import ContextRequest, LookupRequest
from reviewlite.config import Settings
from reviewlite.github.client import GitHub
from reviewlite.github.source import load_source
from reviewlite.github.webhooks import PullRequest


@pytest.mark.parametrize("fork", [False, True])
def test_context_reads_are_pinned_and_stay_in_repository(fork):
    head = "a" * 40
    paths = []

    def handler(request):
        path = request.url.path
        paths.append(path)
        if path.endswith("/files"):
            return httpx.Response(200, json=[])
        assert request.url.params["ref"] == head
        assert path == "/repos/owner/repo/contents/app.py"
        code = b"import json\n\ndef parse(data):\n    return json.loads(data)\n"
        return httpx.Response(
            200,
            json={
                "type": "file",
                "encoding": "base64",
                "size": len(code),
                "content": base64.b64encode(code).decode(),
            },
        )

    pull = PullRequest.model_validate(
        {
            "number": 1,
            "state": "open",
            "draft": False,
            "head": {"sha": head, "repo": {"id": 9 if fork else 2}},
            "base": {"sha": "b" * 40},
        }
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        source = load_source(
            GitHub(Settings(), client), "/repos/owner/repo/pulls/1", "token", pull, 2
        )
        for unsafe_path in ("../other-repo", "https://example.com/code", ".env"):
            assert (
                source.read_context(
                    ContextRequest(path=unsafe_path, start_line=1, end_line=1)
                )
                == {}
            )
        imports = source.lookup(
            LookupRequest(tool="get_dependencies", path="app.py", symbol="")
        )
        span = source.read_context(
            ContextRequest(path="app.py", start_line=3, end_line=3)
        )
    if fork:
        assert imports is None and not span
        assert len(paths) == 1
    else:
        assert imports == ["json"]
        assert span == {3: "def parse(data):"}
        assert len(paths) == 2
