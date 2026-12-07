# ReviewLite

ReviewLite is a Python GitHub App service that reviews pull requests with a bounded Flash and Pro workflow. It verifies signed webhooks, queues work in SQLite, and uses the GitHub App installation token for a single repository. It starts in dry-run mode. When publishing is authorized, it posts one grouped review with comments on verified added lines.

## Run locally

Use Python 3.11 or later and [uv](https://docs.astral.sh/uv/).

```sh
uv sync --locked
cp .env.example .env
uv run uvicorn reviewlite.app:create_app --factory --workers 1
```

Set the GitHub App ID, slug, private key path and webhook secret in `.env`. Keep the key outside the repository or mount it as a secret file. Set the Google API key, Flash and Pro model IDs, and the path to a model pricing JSON file. Check the model IDs available to your account and the rates for its tier. The pricing file uses this format, with rates in USD per million tokens. Replace the placeholders with your actual model IDs and rates. If a model changes rates at an input threshold, add a `tiers` object keyed by model ID. Each entry is a list of rate objects with an additional `above_input_tokens` field.

```json
{
  "version": "account-price-sheet-date",
  "rates": {
    "FLASH_MODEL_ID": {"input": 0, "cached_input": 0, "output": 0},
    "PRO_MODEL_ID": {"input": 0, "cached_input": 0, "output": 0}
  }
}
```

The service responds to `GET /healthz` on startup. `GET /readyz` returns success once the configured worker starts. Keep a single service worker and mount persistent storage at the directory containing `DATABASE_PATH`. The supplied Dockerfile uses port 8000 and a `/data` volume. Use an HTTPS entry point or a trusted temporary HTTPS tunnel for GitHub delivery.

## Install and test the GitHub App

1. [Register a GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app). Set its webhook URL to your HTTPS endpoint followed by `/webhooks/github`, and set the same secret in GitHub and `.env`.
2. Grant Contents read and Pull requests write. Subscribe to pull request and installation events. Install the app only on test repositories you control. The [public fixture PR](https://github.com/suvam-dev/reviewlite-integration-public/pull/1) and [private fixture PR](https://github.com/suvam-dev/reviewlite-integration-private/pull/1) contain the same two-line synthetic example.
3. Run the smoke command with the numeric installation and repository IDs. The public fixture repository ID is `1487417449` and the private fixture repository ID is `1487417666`. The default prints the selected line and commit without posting. On the synthetic fixture, add `--publish` to submit the review from the app. Add `--private-consent` only when the repository owner has authorized the private smoke test, and enable `ALLOW_PRIVATE_PROCESSING=true` for that private test.

```sh
uv run reviewlite smoke OWNER REPO PR_NUMBER \
  --installation INSTALLATION_ID --repository-id REPO_ID \
  --path example.py --line 2 --suggestion '    return sum(items)'
```

Open or reopen a PR after installation to test webhook delivery and the worker. ReviewLite ignores draft PRs. To read a report locally, look up the job ID in the `review_jobs` SQLite table and pass it to `uv run reviewlite report JOB_ID`.

For an interactive dry run that prints the findings and usage locally, use the model review command. It sends eligible source to the configured provider, so run it only where you have permission to do so.

```sh
uv run reviewlite review OWNER REPO PR_NUMBER \
  --installation INSTALLATION_ID --repository-id REPO_ID
```

An authorized operator records private-processing consent and automated publishing separately for each repository. The operator is responsible for checking ownership and keeping a reference to the authorization. GitHub App installation alone grants repository access and does not authorize sending private code to a model provider. Private inference requires approved provider terms, `ALLOW_PRIVATE_PROCESSING=true`, and an explicit repository policy. Automatic publication requires both `AUTO_PUBLISH=true` and the repository's publication policy.

```sh
uv run reviewlite policy INSTALLATION_ID REPO_ID \
  --allow-private --auto-publish --consent OWNER_APPROVAL_REFERENCE
```

Only supply the flags that were authorized. Running the policy command with neither flag disables both options.

## Checks and benchmark

```sh
uv run --locked ruff check reviewlite benchmarks tests
uv run --locked pytest -q
uv run --locked python -m benchmarks.evaluate --run
```

The benchmark sends ten labeled synthetic cases to the configured provider. It compares a plain diff review, Flash with fixed context, and the adaptive workflow. It writes results only after successfully running all cases. It does not post reviews to GitHub. The default maximum estimated cost is $0.10 per case per strategy. No provider measurements are available until a configured run completes.

## Data and limits

ReviewLite stores job and delivery IDs, repository policy, review IDs, coverage counts and token accounting in SQLite. Completed job and delivery data is removed after 30 days. Uninstalling deletes the installation's job and policy data. It does not persist raw PR diffs, model prompts, source snippets, or private keys. It rejects known secret patterns before inference. Pattern detection is incomplete, so enable private inference only under the repository owner's data policy. Context reads use the reviewed commit on the base repository and are unavailable for fork heads. Files with missing or truncated patches, generated content, and patches that exceed the configured request budget are included in the omitted count. Estimated cost is based on configured rates and provider usage where available.
