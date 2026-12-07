import argparse
import json
from dataclasses import asdict

import httpx

from reviewlite.config import Settings
from reviewlite.github.client import GitHub
from reviewlite.github.diff import added_lines
from reviewlite.github.publisher import Comment, StalePullRequest, publish
from reviewlite.github.webhooks import Repository
from reviewlite.storage import Store


def smoke(github: GitHub, args) -> dict:
    path = github.pull_path(args.owner, args.repo, args.pr)
    token = github.token(args.installation, args.repository_id)
    repository = Repository.model_validate(
        github.request("GET", path.split("/pulls/")[0], token).json()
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


def main():
    parser = argparse.ArgumentParser(prog="reviewlite")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "smoke", help="Validate and optionally publish a test review"
    )
    check.add_argument("owner")
    check.add_argument("repo")
    check.add_argument("pr", type=int)
    check.add_argument("--installation", type=int, required=True)
    check.add_argument("--repository-id", type=int, required=True)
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
    if args.line is not None and not args.path:
        parser.error("--line requires --path")
    if args.suggestion is not None and (
        not args.path
        or args.line is None
        or any(char in args.suggestion for char in "`\r\n")
    ):
        parser.error(
            "--suggestion requires --path, --line and a single line without backticks"
        )
    try:
        with httpx.Client(timeout=10) as client:
            print(json.dumps(smoke(GitHub(Settings(), client), args), indent=2))
    except StalePullRequest:
        parser.exit(1, "Pull request changed during the smoke review.\n")
    except (httpx.HTTPError, OSError, ValueError) as error:
        print_message = (
            str(error) if type(error) is ValueError else type(error).__name__
        )
        parser.exit(1, f"Smoke review failed: {print_message}\n")
