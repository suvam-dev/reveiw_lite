import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from reviewlite.app import create_app
from reviewlite.config import Settings
from reviewlite.storage import Store


def test_signed_deliveries_are_durable_deduplicated_and_cancelled(tmp_path):
    path = tmp_path / "jobs.db"
    settings = Settings(
        database_path=path, github_webhook_secret="test", auto_review_on_pr=True
    )
    event = {
        "installation": {"id": 1},
        "repository": {
            "id": 2,
            "name": "sandbox",
            "owner": {"login": "owner"},
            "private": False,
        },
        "pull_request": {
            "number": 3,
            "state": "open",
            "draft": False,
            "head": {"sha": "a" * 40},
            "base": {"sha": "b" * 40},
        },
        "action": "opened",
    }

    with TestClient(create_app(settings)) as client:

        def deliver(delivery, signature=None):
            body = json.dumps(event).encode()
            return client.post(
                "/webhooks/github",
                content=body,
                headers={
                    "x-github-event": "pull_request",
                    "x-github-delivery": delivery,
                    "x-hub-signature-256": signature
                    or "sha256=" + hmac.new(b"test", body, hashlib.sha256).hexdigest(),
                },
            )

        assert deliver("first", "sha256=wrong").status_code == 403
        assert deliver("first").json() == {"status": "queued"}
        assert deliver("first").json() == {"status": "duplicate"}
        assert deliver("different-id").json() == {"status": "duplicate"}
        store = Store(path)
        job = store.claim()
        assert job["head_sha"] == "a" * 40
        assert store.claim() is None
        event["action"] = "closed"
        assert deliver("close").json() == {"status": "cancelled"}
        store.finish(job, "completed")
        assert store.policy(job)["status"] == "cancelled"


def test_uninstall_removes_jobs_and_usage(tmp_path):
    from reviewlite.github.webhooks import InstallationEvent, PullEvent

    store = Store(tmp_path / "jobs.db")
    store.initialize()
    event = PullEvent.model_validate(
        {
            "installation": {"id": 1},
            "repository": {
                "id": 2,
                "name": "sandbox",
                "owner": {"login": "owner"},
                "private": False,
            },
            "pull_request": {
                "number": 3,
                "state": "open",
                "draft": False,
                "head": {"sha": "a" * 40},
                "base": {"sha": "b" * 40},
            },
            "action": "opened",
        }
    )
    assert store.record("open", "pull_request", event) == "queued"
    job = store.claim()
    store.finish(job, "completed", usage=[{"model": "fixture"}])
    assert store.report(job["id"])["usage"] == [{"model": "fixture"}]
    store.record(
        "uninstall",
        "installation",
        InstallationEvent(action="deleted", installation=event.installation),
    )
    store.finish(job, "completed", usage=[{"model": "late worker"}])
    assert store.report(job["id"]) is None
    assert store.record("redelivery", "pull_request", event) == "ignored"
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 0


def test_restarted_worker_recovers_an_expired_lease(tmp_path, monkeypatch):
    from reviewlite.github.webhooks import PullEvent

    path = tmp_path / "jobs.db"
    store = Store(path)
    store.initialize()
    event = PullEvent.model_validate(
        {
            "installation": {"id": 1},
            "repository": {
                "id": 2,
                "name": "sandbox",
                "owner": {"login": "owner"},
                "private": False,
            },
            "pull_request": {
                "number": 3,
                "state": "open",
                "draft": False,
                "head": {"sha": "a" * 40},
                "base": {"sha": "b" * 40},
            },
            "action": "opened",
        }
    )
    store.record("first", "pull_request", event)
    interrupted = store.claim()
    assert interrupted["attempts"] == 1
    monkeypatch.setattr("reviewlite.storage.time", lambda: interrupted["lease"] + 1)
    restarted = Store(path)
    restarted.initialize()
    recovered = restarted.claim()
    assert recovered["id"] == interrupted["id"]
    assert recovered["attempts"] == 2
    restarted.finish(interrupted, "failed")
    assert restarted.report(recovered["id"])["status"] == "running"
    restarted.finish(recovered, "completed")
    assert restarted.report(recovered["id"])["status"] == "completed"


def test_manual_comment_trigger_only_when_auto_review_disabled(tmp_path, monkeypatch):
    from reviewlite.github.webhooks import PullRequest, is_review_trigger

    assert is_review_trigger("@reviewlite review", "reviewlite-suvam")
    assert is_review_trigger("@reviewlite-suvam", "reviewlite-suvam")
    assert is_review_trigger("please /review this", "reviewlite-suvam")
    assert not is_review_trigger("looks good to me", "reviewlite-suvam")

    path = tmp_path / "jobs.db"
    settings = Settings(
        database_path=path,
        github_webhook_secret="test",
        github_app_id=123,
        github_app_slug="reviewlite-suvam",
        github_app_private_key_path=tmp_path / "fake.pem",
        auto_review_on_pr=False,
    )

    monkeypatch.setattr("reviewlite.app.post_review_check", lambda *a, **kw: None)
    monkeypatch.setattr("reviewlite.app.post_trigger_comment", lambda *a, **kw: None)
    monkeypatch.setattr(
        "reviewlite.app.run_worker", lambda settings, store, stop, active: active.set()
    )
    monkeypatch.setattr(
        "reviewlite.app.GitHub.token", lambda self, installation, repo: "tok"
    )
    monkeypatch.setattr(
        "reviewlite.app.GitHub.pull",
        lambda self, p, t: PullRequest.model_validate(
            {
                "number": 3,
                "state": "open",
                "draft": False,
                "head": {"sha": "a" * 40},
                "base": {"sha": "b" * 40},
            }
        ),
    )

    def sign(body: bytes) -> dict[str, str]:
        return {
            "x-hub-signature-256": "sha256="
            + hmac.new(b"test", body, hashlib.sha256).hexdigest()
        }

    with TestClient(create_app(settings)) as client:
        pr_body = json.dumps(
            {
                "installation": {"id": 1},
                "repository": {
                    "id": 2,
                    "name": "sandbox",
                    "owner": {"login": "owner"},
                    "private": False,
                },
                "pull_request": {
                    "number": 3,
                    "state": "open",
                    "draft": False,
                    "head": {"sha": "a" * 40},
                    "base": {"sha": "b" * 40},
                },
                "action": "opened",
            }
        ).encode()
        res = client.post(
            "/webhooks/github",
            content=pr_body,
            headers={"x-github-event": "pull_request", "x-github-delivery": "pr-open", **sign(pr_body)},
        )
        assert res.json() == {"status": "ignored"}

        comment_body = json.dumps(
            {
                "action": "created",
                "installation": {"id": 1},
                "repository": {
                    "id": 2,
                    "name": "sandbox",
                    "owner": {"login": "owner"},
                    "private": False,
                },
                "issue": {"number": 3, "state": "open", "pull_request": {"url": "x"}},
                "comment": {"id": 10, "body": "@reviewlite review", "user": {"login": "dev"}},
            }
        ).encode()
        res = client.post(
            "/webhooks/github",
            content=comment_body,
            headers={"x-github-event": "issue_comment", "x-github-delivery": "c-1", **sign(comment_body)},
        )
        assert res.json() == {"status": "queued"}

        store = Store(path)
        job = store.claim()
        assert job is not None
        store.finish(job, "completed")

        res = client.post(
            "/webhooks/github",
            content=comment_body,
            headers={"x-github-event": "issue_comment", "x-github-delivery": "c-2", **sign(comment_body)},
        )
        assert res.json() == {"status": "queued"}


def test_dashboard_and_button_trigger(tmp_path, monkeypatch):
    from reviewlite.github.webhooks import PullRequest

    path = tmp_path / "jobs.db"
    settings = Settings(
        database_path=path,
        github_webhook_secret="test",
        github_app_id=123,
        github_app_slug="reviewlite-suvam",
        github_app_private_key_path=tmp_path / "fake.pem",
        auto_review_on_pr=False,
    )
    monkeypatch.setattr("reviewlite.dashboard.list_policy_pulls", lambda s, st: [])
    monkeypatch.setattr("reviewlite.dashboard.GitHub.token", lambda self, i, r: "tok")

    class FakeResp:
        def json(self):
            return {"id": 2, "name": "sandbox", "owner": {"login": "owner"}, "private": False}

    monkeypatch.setattr(
        "reviewlite.dashboard.GitHub.request",
        lambda self, method, p, t, **kw: FakeResp(),
    )
    monkeypatch.setattr(
        "reviewlite.dashboard.GitHub.pull",
        lambda self, p, t: PullRequest.model_validate(
            {
                "number": 5,
                "state": "open",
                "draft": False,
                "head": {"sha": "a" * 40},
                "base": {"sha": "b" * 40},
            }
        ),
    )

    with TestClient(create_app(settings)) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "Run Review" in page.text
        res = client.post(
            "/trigger",
            content="owner=owner&repo=sandbox&number=5&installation_id=1&repository_id=2",
            follow_redirects=False,
        )
        assert res.status_code == 303
        job = Store(path).claim()
        assert job["number"] == 5
        Store(path).finish(job, "completed")

        direct = client.get(
            "/run/owner/sandbox/5?installation_id=1&repository_id=2",
            headers={"user-agent": "Mozilla/5.0"},
            follow_redirects=False,
        )
        assert direct.status_code == 200
        assert "Reviewing owner/sandbox#5" in direct.text
        latest = Store(path).recent_jobs(1)[0]
        assert latest["number"] == 5
        assert latest["status"] == "queued"
        status_res = client.get("/api/pr-status/owner/sandbox/5")
        assert status_res.json()["status"] == "queued"


def test_check_run_button_and_rerequest_trigger(tmp_path, monkeypatch):
    from reviewlite.github.webhooks import PullRequest

    path = tmp_path / "jobs.db"
    settings = Settings(
        database_path=path,
        github_webhook_secret="test",
        github_app_id=123,
        github_app_slug="reviewlite-suvam",
        github_app_private_key_path=tmp_path / "fake.pem",
        auto_review_on_pr=False,
    )
    monkeypatch.setattr("reviewlite.app.GitHub.token", lambda self, i, r, **kw: "tok")
    monkeypatch.setattr(
        "reviewlite.app.GitHub.pull",
        lambda self, p, t: PullRequest.model_validate(
            {
                "number": 7,
                "state": "open",
                "draft": False,
                "head": {"sha": "a" * 40},
                "base": {"sha": "b" * 40},
            }
        ),
    )

    def sign(body: bytes) -> dict[str, str]:
        return {
            "x-hub-signature-256": "sha256="
            + hmac.new(b"test", body, hashlib.sha256).hexdigest()
        }

    with TestClient(create_app(settings)) as client:
        body = json.dumps(
            {
                "action": "requested_action",
                "installation": {"id": 1},
                "repository": {
                    "id": 2,
                    "name": "sandbox",
                    "owner": {"login": "owner"},
                    "private": False,
                },
                "check_run": {
                    "id": 99,
                    "head_sha": "a" * 40,
                    "pull_requests": [{"number": 7}],
                },
                "requested_action": {"identifier": "run_review"},
            }
        ).encode()
        res = client.post(
            "/webhooks/github",
            content=body,
            headers={"x-github-event": "check_run", "x-github-delivery": "chk-1", **sign(body)},
        )
        assert res.json() == {"status": "queued"}
        assert Store(path).claim()["number"] == 7


def test_per_account_pr_limit_enforced(tmp_path):
    from reviewlite.github.webhooks import PullEvent

    store = Store(tmp_path / "jobs.db")
    store.initialize()

    def make_event(installation_id: int, pr_number: int, sha_char: str = "a"):
        return PullEvent.model_validate(
            {
                "installation": {"id": installation_id},
                "repository": {
                    "id": 2,
                    "name": "sandbox",
                    "owner": {"login": "owner"},
                    "private": False,
                },
                "pull_request": {
                    "number": pr_number,
                    "state": "open",
                    "draft": False,
                    "head": {"sha": sha_char * 40},
                    "base": {"sha": "b" * 40},
                },
                "action": "manual_trigger",
            }
        )

    for num in range(1, 16):
        assert store.record(f"d-{num}", "pull_request", make_event(1, num)) == "queued"

    # Re-running an already-counted PR still succeeds
    assert store.record("d-rerun", "pull_request", make_event(1, 1, "c")) == "queued"
    # 16th distinct PR for the same account is blocked
    assert store.record("d-16", "pull_request", make_event(1, 16)) == "limit_reached"
    # Another account still has its own 15-PR quota
    assert store.record("d-other", "pull_request", make_event(2, 1)) == "queued"
