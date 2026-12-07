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
