import argparse
import json
from dataclasses import asdict

import httpx

from reviewlite.agent.budget import Budget, Pricing
from reviewlite.agent.graph import review
from reviewlite.agent.models import Gemini
from reviewlite.config import Settings
from reviewlite.github.client import GitHub
from reviewlite.github.diff import added_lines
from reviewlite.github.publisher import Comment, StalePullRequest, publish
from reviewlite.github.source import load_source
from reviewlite.github.webhooks import Repository
from reviewlite.storage import Store


def smoke(github: GitHub, args) -> dict:
    path = github.pull_path(args.owner, args.repo, args.pr)
    token = github.token(args.installation, args.repository_id)
    repository = Repository.model_validate(
        github.request("GET", path.rsplit("/pulls/", 1)[0], token).json()
    )
    if repository.id != args.repository_id:
        raise ValueError("Repository ID does not match")
    if repository.private and not (
        github.settings.allow_private_processing and args.private_consent
    ):
        raise ValueError("Private repository requires explicit consent")
    pr = github.pull(path, token)
    if pr.state != "open" or pr.draft:
        raise ValueError("Select an open pull request that is ready for review")
    for item in github.pages(path + "/files", token):
        if args.path and item["filename"] != args.path:
            continue
        anchors = added_lines(item.get("patch") or "")
        if not anchors or len(anchors) != item["additions"]:
            continue
        line = args.line if args.line is not None else next(iter(anchors))
        if line in anchors:
            break
    else:
        raise ValueError("No complete patch with the requested added line was found")
    if github.pull(path, token) != pr:
        raise StalePullRequest
    body = "ReviewLite integration test on an added line."
    if args.suggestion is not None:
        if not anchors[line].strip() or "`" in anchors[line] or "\r" in anchors[line]:
            raise ValueError("Select a simple nonempty line for the smoke suggestion")
        body += f"\n\n```suggestion\n{args.suggestion}\n```"
    comment = Comment(item["filename"], line, body)
    result = {"head": pr.head.sha, "comment": asdict(comment)}
    if args.publish:
        result["review_id"] = publish(
            github,
            path,
            token,
            pr.head.sha,
            "<!-- reviewlite:smoke -->",
            "ReviewLite integration test",
            [comment],
        )
    return result


def dry_review(github: GitHub, args):
    settings = github.settings
    if (
        (not settings.google_api_key and not settings.groq_api_key)
        or not settings.flash_model
        or not settings.model_pricing_json_path
    ):
        raise ValueError(
            "Set the Gemini credentials, Flash model and model pricing file"
        )
    pricing = Pricing.model_validate_json(settings.model_pricing_json_path.read_bytes())
    if settings.flash_model not in pricing.rates or (
        settings.pro_model and settings.pro_model not in pricing.rates
    ):
        raise ValueError("Set prices for the configured models")
    budget = Budget(settings, pricing)
    github.deadline = budget.deadline
    path = github.pull_path(args.owner, args.repo, args.pr)
    token = github.token(args.installation, args.repository_id)
    store = Store(settings.database_path)

    def authorized():
        repo_path = path.rsplit("/pulls/", 1)[0]
        repository = Repository.model_validate(
            github.request("GET", repo_path, token).json()
        )
        if repository.id != args.repository_id:
            return False
        if not repository.private:
            return True
        if not settings.allow_private_processing or not store.path.is_file():
            return False
        policy = store.repository_policy(args.installation, args.repository_id)
        return bool(
            policy
            and policy["active"]
            and policy["private_opt_in"]
            and policy["consent"]
        )

    if not authorized():
        raise ValueError(
            "Repository identity or processing consent could not be verified"
        )
    pr = github.pull(path, token)
    if pr.draft or pr.state != "open":
        raise ValueError("Select an open pull request that is ready for review")
    source = load_source(github, path, token, pr, args.repository_id)
    if github.pull(path, token) != pr:
        raise StalePullRequest
    result = review(source, Gemini(budget, authorized), budget)
    return {
        "head": pr.head.sha,
        "status": "partial" if result.partial else "completed",
        "reviewed": result.reviewed,
        "omitted": result.omitted,
        "findings": [finding.model_dump() for finding in result.findings],
        "estimated_cost_usd": budget.cost,
        "usage": budget.report(),
    }


def add_target(parser):
    parser.add_argument("owner")
    parser.add_argument("repo")
    parser.add_argument("pr", type=int)
    parser.add_argument("--installation", type=int, required=True)
    parser.add_argument("--repository-id", type=int, required=True)


def main():
    parser = argparse.ArgumentParser(prog="reviewlite")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "smoke", help="Validate and optionally publish a test review"
    )
    add_target(check)
    dry = commands.add_parser(
        "review", help="Run a model review and print findings locally"
    )
    add_target(dry)
    check.add_argument("--path")
    check.add_argument("--line", type=int)
    check.add_argument(
        "--suggestion", help="Replacement text for the selected added line"
    )
    check.add_argument("--private-consent", action="store_true")
    check.add_argument("--publish", action="store_true")
    policy = commands.add_parser(
        "policy", help="Record repository owner consent and publication policy"
    )
    policy.add_argument("installation", type=int)
    policy.add_argument("repository_id", type=int)
    policy.add_argument("--allow-private", action="store_true")
    policy.add_argument("--auto-publish", action="store_true")
    policy.add_argument(
        "--consent", help="Reference to the repository owner's authorization"
    )
    report = commands.add_parser("report", help="Read a local worker report")
    report.add_argument("job_id")
    args = parser.parse_args()
    if args.command in {"policy", "report"}:
        store = Store(Settings().database_path)
        store.initialize()
        if args.command == "report":
            result = store.report(args.job_id)
            if result is None:
                parser.exit(1, "Job not found.\n")
            print(json.dumps(result, indent=2))
        else:
            if (args.allow_private or args.auto_publish) and not (
                args.consent or ""
            ).strip():
                parser.error(
                    "Enabling private processing or publishing requires --consent"
                )
            if args.installation < 1 or args.repository_id < 1:
                parser.error("Installation and repository IDs must be positive")
            store.set_policy(
                args.installation,
                args.repository_id,
                args.allow_private,
                args.auto_publish,
                args.consent or "",
            )
            print("Policy saved.")
        return
    if min(args.installation, args.repository_id, args.pr) < 1:
        parser.error("Installation, repository and PR IDs must be positive")
    if args.command == "smoke" and args.line is not None and not args.path:
        parser.error("--line requires --path")
    if (
        args.command == "smoke"
        and args.suggestion is not None
        and (
            not args.path
            or args.line is None
            or any(char in args.suggestion for char in "`\r\n")
        )
    ):
        parser.error(
            "--suggestion requires --path, --line and a single line without backticks"
        )
    try:
        with httpx.Client(timeout=10) as client:
            github = GitHub(Settings(), client)
            result = (
                smoke(github, args)
                if args.command == "smoke"
                else dry_review(github, args)
            )
            print(json.dumps(result, indent=2))
    except StalePullRequest:
        parser.exit(1, "Pull request changed during the review.\n")
    except (httpx.HTTPError, OSError, ValueError) as error:
        print_message = (
            str(error) if type(error) is ValueError else type(error).__name__
        )
        parser.exit(1, f"Review failed: {print_message}\n")
