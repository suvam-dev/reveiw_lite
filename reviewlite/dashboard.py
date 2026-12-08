import html
import logging
import time
from uuid import uuid4

import httpx
import jwt

from reviewlite.config import Settings
from reviewlite.github.client import GitHub
from reviewlite.github.webhooks import Identity, PullEvent, Repository
from reviewlite.storage import Store

LOGGER = logging.getLogger(__name__)


def _app_jwt(settings: Settings) -> str:
    now = int(time.time())
    return jwt.encode(
        {"iat": now - 60, "exp": now + 480, "iss": str(settings.github_app_id)},
        settings.github_app_private_key_path.read_bytes(),
        algorithm="RS256",
    )


def list_policy_pulls(settings: Settings, store: Store) -> list[dict]:
    if not (settings.github_app_id and settings.github_app_private_key_path):
        return []
    policies = store.policies()
    if not policies:
        return []
    pulls = []
    try:
        with httpx.Client() as client:
            github = GitHub(settings, client)
            for policy in policies:
                inst_id = policy["installation_id"]
                repo_id = policy["repository_id"]
                try:
                    token = github.token(inst_id, repo_id)
                    repo_data = github.request("GET", f"/repositories/{repo_id}", token).json()
                    owner = repo_data["owner"]["login"]
                    repo_name = repo_data["name"]
                    items = github.request(
                        "GET",
                        f"/repos/{owner}/{repo_name}/pulls",
                        token,
                        params={"state": "open", "per_page": 20},
                    ).json()
                    for pr in items:
                        pulls.append(
                            {
                                "installation_id": inst_id,
                                "repository_id": repo_id,
                                "owner": owner,
                                "repo": repo_name,
                                "number": pr["number"],
                                "title": pr["title"],
                                "draft": pr.get("draft", False),
                                "url": pr["html_url"],
                                "auto_publish": bool(policy["auto_publish"]),
                            }
                        )
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    LOGGER.warning("Skipping repo %s: %s", repo_id, exc)
    except (httpx.HTTPError, ValueError) as exc:
        LOGGER.warning("Failed to list policy pulls: %s", exc)
        return []
    return pulls


def trigger_review(
    settings: Settings,
    store: Store,
    owner: str,
    repo: str,
    number: int,
    installation_id: int | None = None,
    repository_id: int | None = None,
) -> str:
    if not (settings.github_app_id and settings.github_app_private_key_path):
        raise ValueError("GitHub App credentials are not configured")
    with httpx.Client() as client:
        github = GitHub(settings, client)
        if installation_id is None or repository_id is None:
            app_token = _app_jwt(settings)
            inst_data = github.request(
                "GET", f"/repos/{owner}/{repo}/installation", app_token
            ).json()
            installation_id = inst_data["id"]
            if repository_id is None:
                tok = github.request(
                    "POST", f"/app/installations/{installation_id}/access_tokens", app_token
                ).json()["token"]
                repository_id = github.request(
                    "GET", f"/repos/{owner}/{repo}", tok
                ).json()["id"]
        token = github.token(installation_id, repository_id)
        repo_obj = Repository.model_validate(
            github.request("GET", f"/repos/{owner}/{repo}", token).json()
        )
        pr_path = github.pull_path(owner, repo, number)
        pr_obj = github.pull(pr_path, token)
    event = PullEvent(
        action="manual_trigger",
        installation=Identity(id=installation_id),
        repository=repo_obj,
        pull_request=pr_obj,
    )
    return store.record(
        f"ui-trigger:{uuid4().hex}",
        "pull_request",
        event,
        allow_pr_events=True,
        max_prs_per_account=settings.max_prs_per_account,
    )


def render_dashboard(settings: Settings, store: Store, banner: str = "") -> str:
    pulls = list_policy_pulls(settings, store)
    jobs = store.recent_jobs(15)
    mode = "Auto-review on PR" if settings.auto_review_on_pr else "Manual trigger only"
    pub = "Enabled" if settings.auto_publish else "Dry-run"
    model = html.escape(settings.flash_model or "not set")

    banner_html = (
        f'<div class="banner">{html.escape(banner)}</div>' if banner else ""
    )

    pr_rows = []
    for pr in pulls:
        owner = html.escape(pr["owner"])
        repo = html.escape(pr["repo"])
        title = html.escape(pr["title"])
        draft = ' <span class="badge muted">draft</span>' if pr["draft"] else ""
        pr_rows.append(
            f"""<tr>
              <td><a href="{html.escape(pr["url"])}" target="_blank" rel="noopener">{owner}/{repo}#{pr["number"]}</a></td>
              <td>{title}{draft}</td>
              <td>
                <form method="post" action="/trigger">
                  <input type="hidden" name="owner" value="{owner}" />
                  <input type="hidden" name="repo" value="{repo}" />
                  <input type="hidden" name="number" value="{pr["number"]}" />
                  <input type="hidden" name="installation_id" value="{pr["installation_id"]}" />
                  <input type="hidden" name="repository_id" value="{pr["repository_id"]}" />
                  <button type="submit" class="btn">Run Review</button>
                </form>
              </td>
            </tr>"""
        )
    pr_table = (
        "\n".join(pr_rows)
        if pr_rows
        else '<tr><td colspan="3" class="muted">No open PRs on policy-enabled repositories. Use the quick trigger below.</td></tr>'
    )

    job_rows = []
    for job in jobs:
        owner = html.escape(job["owner"])
        repo = html.escape(job["repo"])
        status = html.escape(job["status"])
        report = job.get("report") or {}
        findings = report.get("findings", "-")
        cost = (
            f"${report['estimated_cost_usd']:.5f}"
            if "estimated_cost_usd" in report
            else "-"
        )
        pr_url = f"https://github.com/{owner}/{repo}/pull/{job['number']}"
        job_rows.append(
            f"""<tr>
              <td><a href="{pr_url}" target="_blank" rel="noopener">{owner}/{repo}#{job["number"]}</a></td>
              <td><span class="badge {status}">{status}</span></td>
              <td>{findings}</td>
              <td>{cost}</td>
            </tr>"""
        )
    job_table = (
        "\n".join(job_rows)
        if job_rows
        else '<tr><td colspan="4" class="muted">No review jobs yet.</td></tr>'
    )

    has_active = any(job["status"] in ("queued", "running") for job in jobs)
    refresh_meta = '<meta http-equiv="refresh" content="3" />' if has_active else ""

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  {refresh_meta}
  <title>ReviewLite Trigger</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #0d1117; color: #e6edf3; margin: 0; padding: 24px; }}
    .wrap {{ max-width: 900px; margin: 0 auto; }}
    h1 {{ margin: 0 0 8px; font-size: 22px; }}
    .meta {{ color: #8b949e; font-size: 13px; margin-bottom: 20px; }}
    .card {{ background: #161b22; border: 1px solid #30363d; border-radius: 10px; padding: 16px; margin-bottom: 18px; }}
    .card h2 {{ margin: 0 0 12px; font-size: 15px; color: #f0f6fc; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
    th, td {{ text-align: left; padding: 10px 8px; border-bottom: 1px solid #21262d; }}
    th {{ color: #8b949e; font-weight: 600; font-size: 12px; text-transform: uppercase; }}
    a {{ color: #58a6ff; text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    .btn {{ background: #238636; color: #fff; border: 0; border-radius: 6px; padding: 7px 14px; font-size: 13px; font-weight: 600; cursor: pointer; }}
    .btn:hover {{ background: #2ea043; }}
    .btn.secondary {{ background: #21262d; border: 1px solid #30363d; }}
    .row {{ display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }}
    input[type="text"], input[type="number"] {{ background: #0d1117; border: 1px solid #30363d; color: #e6edf3; border-radius: 6px; padding: 8px 10px; font-size: 13px; }}
    .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; background: #21262d; }}
    .badge.completed {{ background: #1f6feb33; color: #58a6ff; }}
    .badge.queued, .badge.running {{ background: #d2992233; color: #d29922; }}
    .badge.partial, .badge.failed {{ background: #f8514933; color: #f85149; }}
    .muted {{ color: #8b949e; }}
    .banner {{ background: #1f6feb22; border: 1px solid #388bfd; color: #79c0ff; padding: 10px 14px; border-radius: 8px; margin-bottom: 16px; font-size: 14px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="row" style="justify-content: space-between; margin-bottom: 6px;">
      <h1>ReviewLite</h1>
      <a href="/" class="btn secondary">Refresh</a>
    </div>
    <div class="meta">Mode: <strong>{mode}</strong> · Publishing: <strong>{pub}</strong> · Model: <code>{model}</code> · Limit: <strong>{settings.max_prs_per_account} PRs/account</strong></div>
    {banner_html}
    <div class="card">
      <h2>Open Pull Requests</h2>
      <table>
        <thead><tr><th>PR</th><th>Title</th><th>Action</th></tr></thead>
        <tbody>{pr_table}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Quick Trigger Any Installed PR</h2>
      <form method="post" action="/trigger" class="row">
        <input type="text" name="owner" placeholder="owner (e.g. suvam-dev)" required />
        <input type="text" name="repo" placeholder="repo" required />
        <input type="number" name="number" placeholder="PR #" min="1" required style="width: 90px;" />
        <button type="submit" class="btn">Run Review</button>
      </form>
    </div>
    <div class="card">
      <h2>Recent Jobs</h2>
      <table>
        <thead><tr><th>PR</th><th>Status</th><th>Findings</th><th>Cost</th></tr></thead>
        <tbody>{job_table}</tbody>
      </table>
    </div>
  </div>
</body>
</html>"""
