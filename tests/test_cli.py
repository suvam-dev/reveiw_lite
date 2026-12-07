import httpx

from reviewlite.agent.graph import ReviewResult
from reviewlite.cli import main
from reviewlite.config import Settings
from reviewlite.github.client import GitHub


def test_review_cli_prints_dry_run_without_posting(tmp_path, monkeypatch, capsys):
    path = tmp_path / "rates.json"
    path.write_text(
        '{"version":"test","rates":{"flash":{"input":1,"cached_input":1,"output":1}}}'
    )
    calls = []
    repository = {
        "id": 42,
        "owner": {"login": "owner"},
        "name": "repo",
        "private": False,
    }
    pr = {
        "number": 1,
        "state": "open",
        "draft": False,
        "head": {"sha": "a" * 40},
        "base": {"sha": "b" * 40},
    }

    def handler(request):
        calls.append(request.method)
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/pulls/1"):
            return httpx.Response(200, json=pr)
        return httpx.Response(200, json=repository)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    settings = Settings(
        google_api_key="synthetic-test-key",
        flash_model="flash",
        model_pricing_json_path=path,
        auto_publish=True,
        database_path=tmp_path / "unused.sqlite",
    )
    github = GitHub(settings, client)
    github.tokens[(12, 42)] = ("fixture", float("inf"))
    monkeypatch.setattr("reviewlite.cli.httpx.Client", lambda **kwargs: client)
    monkeypatch.setattr("reviewlite.cli.GitHub", lambda *args: github)
    monkeypatch.setattr("reviewlite.cli.review", lambda *args: ReviewResult(reviewed=1))
    monkeypatch.setattr(
        "sys.argv",
        [
            "reviewlite",
            "review",
            "owner",
            "repo",
            "1",
            "--installation",
            "12",
            "--repository-id",
            "42",
        ],
    )
    main()
    assert '"status": "completed"' in capsys.readouterr().out
    assert calls and set(calls) == {"GET"}
    assert not settings.database_path.exists()
