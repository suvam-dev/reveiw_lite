# Learning ReviewLite

ReviewLite turns a GitHub pull request into a bounded AI review. Follow one changed line through the service to understand its design. The line starts as part of a diff, becomes a possible location for feedback, and can reach GitHub as an inline comment only after the review workflow checks the supporting evidence.

## Follow a pull request

1. **Receive the event.** FastAPI receives a signed delivery at `POST /webhooks/github`. The handler validates the signature and event shape. PR activity can queue a review automatically. Comment commands, check actions and the dashboard also provide ways to request one. The handler hands work to SQLite so the model can run after the HTTP request ends. Start with [app.py](reviewlite/app.py) and the [event models](reviewlite/github/webhooks.py).
2. **Identify the work.** A delivery ID identifies a webhook transmission. A review job identifies work for an installation, repository, PR number, head commit and policy version. Two different deliveries can refer to the same work. The store records the base commit too. A worker claims a queued job under a lease so another worker can recover it after an interruption. See `record`, `_enqueue` and `claim` in [storage.py](reviewlite/storage.py).
3. **Build the review input.** The worker fetches the current PR and checks its state and commit IDs. The source loader collects eligible patches and maps added line numbers to their exact text. These “anchors” are the lines a finding can target. Context can explain a change elsewhere in the code, but a published finding still needs evidence at its anchor. Follow [worker.py](reviewlite/worker.py), [source.py](reviewlite/github/source.py) and [diff.py](reviewlite/github/diff.py).
4. **Analyze and verify.** The adaptive graph sends a batch to the configured Flash model. If the model asks for more context and retrieval supplies new material, the graph analyzes the batch again. Verification checks that quoted spans match the available lines and that one span covers the anchor. Eligible candidates go through a model verdict, with limited Pro escalation. An exact quote establishes where a claim comes from. The verdict still depends on model judgment. See [graph.py](reviewlite/agent/graph.py), [schemas.py](reviewlite/agent/schemas.py) and [budget.py](reviewlite/agent/budget.py).
5. **Record and optionally publish.** The worker records coverage, finding counts and usage. When both the service and repository enable publication, it builds one grouped review and checks for previously posted findings. The publisher uses a bot-owned marker to reconcile an uncertain network response. The GitHub check, grouped review and SQLite job are separate records with separate lifecycles. See [publisher.py](reviewlite/github/publisher.py), [checks.py](reviewlite/github/checks.py) and the [improvement backlog](ISSUES.md).

## Read a result correctly

| Observation | What to inspect |
| --- | --- |
| Zero findings | Check reviewed files, omitted files and partial status. Missing patches, scope limits or an exhausted verification budget can reduce coverage. |
| A job completed without inline comments | Inspect both publication settings. A dry run can consume model tokens and produce a local report. Check runs can still appear on GitHub. |
| A private job was skipped | The service must allow private processing, the repository must opt in with consent, and the queued policy version must still match. Installation alone grants no inference consent. |
| HTTP responds but jobs stay queued | Check `/readyz`. Readiness requires an active worker and a webhook secret. Inspect worker credentials, model configuration and the pricing file. See [config.py](reviewlite/config.py). |

## First hands-on exercise

From the repository root, use Python 3.11+ and uv. These tests exercise the pipeline locally.

```sh
uv sync --locked
uv run --locked pytest -q tests/test_webhooks.py
uv run --locked pytest -q tests/test_agent.py tests/test_worker.py
```

Read `test_context_and_verification_routes` alongside the graph. Trace one candidate through context retrieval, evidence checking and model selection. Then read `test_worker_requires_private_consent_and_validates_dry_run` and identify the point where the same pipeline stops before publishing. [Agent tests](tests/test_agent.py) · [Worker tests](tests/test_worker.py)

For a configured service, follow the [setup guide](README.md). Use `reviewlite report JOB_ID` to inspect persisted results. The interactive `reviewlite review` command sends eligible source to the configured provider. The [benchmark](benchmarks/evaluate.py) compares plain diff, fixed-context and adaptive strategies on the same synthetic cases. Read precision and recall alongside cost, coverage and duplicate counts when assessing a change to the graph.
