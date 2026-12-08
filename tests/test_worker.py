import httpx
import pytest

from reviewlite.agent.budget import Budget, Pricing, Rate
from reviewlite.agent.schemas import Evidence, Finding, ReviewResponse, Verification
from reviewlite.config import Settings
from reviewlite.github.client import GitHub
from reviewlite.github.webhooks import PullEvent
from reviewlite.storage import Store
from reviewlite.worker import process


@pytest.mark.parametrize(
    ("private", "consent", "moved"),
    [
        (False, False, False),
        (True, False, False),
        (True, True, False),
        (False, False, True),
    ],
)
def test_worker_requires_private_consent_and_validates_dry_run(
    tmp_path, monkeypatch, private, consent, moved
):
    settings = Settings(
        database_path=tmp_path / "database",
        flash_model="flash",
        allow_private_processing=True,
    )
    store = Store(settings.database_path)
    store.initialize()
    if consent:
        store.set_policy(1, 2, True, False, "Fixture owner consent")
    repository = {
        "id": 2,
        "name": "sandbox",
        "owner": {"login": "owner"},
        "private": private,
    }
    pull = {
        "number": 3,
        "state": "open",
        "draft": False,
        "head": {"sha": "a" * 40, "repo": {"id": 2}},
        "base": {"sha": "b" * 40},
    }
    store.record(
        "delivery",
        "pull_request",
        PullEvent.model_validate(
            {
                "installation": {"id": 1},
                "repository": repository,
                "pull_request": pull,
                "action": "opened",
            }
        ),
    )
    paths = []

    def handler(request):
        assert request.method == "GET"
        assert request.headers["authorization"] == "Bearer fixture-token"
        path = request.url.path
        paths.append(path)
        if path == "/repos/owner/sandbox":
            return httpx.Response(200, json=repository)
        if path.endswith("/files"):
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "example.py",
                        "additions": 1,
                        "patch": "@@ -0,0 +1 @@\n+total = sum(items[1:])",
                    }
                ],
            )
        if moved:
            return httpx.Response(
                200, json={**pull, "head": {"sha": "c" * 40, "repo": {"id": 2}}}
            )
        return httpx.Response(200, json=pull)

    class Model:
        def __init__(self, budget, authorized=None):
            pass

        def invoke(self, route, schema, instruction, data):
            if schema is Verification:
                return Verification(
                    verdict="confirmed",
                    explanation="",
                    replacement="total = sum(items)",
                )
            return ReviewResponse(
                findings=[
                    Finding(
                        path="example.py",
                        line=1,
                        side="RIGHT",
                        severity="medium",
                        category="correctness",
                        title="Drops the first item",
                        explanation="The slice starts at index 1.",
                        evidence=[
                            Evidence(
                                path="example.py",
                                start_line=1,
                                end_line=1,
                                quote="total = sum(items[1:])",
                            )
                        ],
                        confidence=0.9,
                        complexity="simple",
                        requires_complex_fix=False,
                        suggested_replacement=None,
                    )
                ],
                context_requests=[],
            )

    monkeypatch.setattr("reviewlite.worker.Gemini", Model)
    rate = Rate(input=1, output=2, cached_input=0.5)
    budget = Budget(settings, Pricing(version="fixture", rates={"flash": rate}))
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        github = GitHub(settings, client)
        github.tokens[(1, 2)] = ("fixture-token", float("inf"))
        job = store.claim()
        status, report, review_id = process(store, github, job, budget)
        store.finish(job, status, report, review_id)
        persisted = store.report(job["id"])
    if moved:
        assert persisted["status"] == "superseded"
        with store.connect() as db:
            queued = db.execute(
                "SELECT head_sha FROM review_jobs WHERE status='queued'"
            ).fetchall()
            assert [row["head_sha"] for row in queued] == ["c" * 40]
    elif private and not consent:
        assert paths == ["/repos/owner/sandbox"]
        assert persisted["status"] == "skipped"
    else:
        assert persisted["status"] == "completed"
        assert persisted["report"]["findings"] == 1
        assert persisted["review_id"] is None


def test_run_worker_processes_installations_in_parallel(tmp_path, monkeypatch):
    from threading import Barrier, Event, Thread

    from reviewlite.github.webhooks import PullEvent
    from reviewlite.worker import run_worker

    pricing_path = tmp_path / "pricing.json"
    pricing_path.write_text(
        '{"version":"test","rates":{"flash":{"input":1,"cached_input":1,"output":1}}}'
    )
    key_path = tmp_path / "key.pem"
    key_path.write_text("unused")
    store = Store(tmp_path / "jobs.db")
    store.initialize()
    for inst_id in (1, 2):
        store.record(
            f"d-{inst_id}",
            "pull_request",
            PullEvent.model_validate(
                {
                    "installation": {"id": inst_id},
                    "repository": {
                        "id": 10 + inst_id,
                        "name": "repo",
                        "owner": {"login": "owner"},
                        "private": False,
                    },
                    "pull_request": {
                        "number": 1,
                        "state": "open",
                        "draft": False,
                        "head": {"sha": "a" * 40},
                        "base": {"sha": "b" * 40},
                    },
                    "action": "opened",
                }
            ),
        )

    barrier = Barrier(2, timeout=3)

    def parallel_process(st, gh, job, budget):
        barrier.wait()
        return "completed", '{"reviewed": 1}', None

    monkeypatch.setattr("reviewlite.worker.process", parallel_process)
    settings = Settings(
        database_path=tmp_path / "jobs.db",
        github_app_id=1,
        github_app_private_key_path=key_path,
        groq_api_key="test-key",
        flash_model="flash",
        model_pricing_json_path=pricing_path,
        worker_concurrency=4,
    )
    stop = Event()
    active = Event()
    t = Thread(target=run_worker, args=(settings, store, stop, active), daemon=True)
    t.start()
    assert active.wait(timeout=2)
    for _ in range(40):
        jobs = store.recent_jobs(2)
        if len(jobs) == 2 and all(j["status"] == "completed" for j in jobs):
            break
        stop.wait(0.05)
    stop.set()
    t.join(timeout=3)
    jobs = store.recent_jobs(2)
    assert len(jobs) == 2
    assert all(j["status"] == "completed" for j in jobs)
