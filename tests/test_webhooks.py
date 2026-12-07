import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from reviewlite.app import create_app
from reviewlite.config import Settings
from reviewlite.storage import Store


def test_signed_deliveries_are_durable_deduplicated_and_cancelled(tmp_path):
    path = tmp_path / "jobs.db"
    settings = Settings(database_path=path, github_webhook_secret="test")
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
