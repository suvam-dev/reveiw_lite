import argparse
import json
import re
from pathlib import Path
from statistics import mean, median
from time import monotonic

from reviewlite.agent.budget import Budget, Pricing
from reviewlite.agent.graph import ReviewInput, review
from reviewlite.agent.models import Gemini
from reviewlite.agent.schemas import ContextRequest
from reviewlite.config import Settings
from reviewlite.github.diff import added_lines

FIXTURES = Path(__file__).parent / "fixtures" / "cases.json"
STRATEGIES = ("baseline", "context", "adaptive")


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def run_case(case, strategy, settings, pricing):
    code = case["code"].splitlines()
    path = case["path"]
    patch = f"@@ -0,0 +1,{len(code)} @@\n" + "\n".join("+" + line for line in code)
    related = case.get("related", {})
    snapshot = {path: case["code"], **related}
    fixed_context = tuple(
        ContextRequest(
            path=filename, start_line=1, end_line=min(120, len(text.splitlines()))
        )
        for filename, text in related.items()
        if text.strip()
    )

    def read(request):
        start = request.start_line
        return dict(
            enumerate(
                snapshot.get(request.path, "").splitlines()[
                    start - 1 : request.end_line
                ],
                start,
            )
        )

    budget = Budget(settings, pricing)
    started = monotonic()
    result = review(
        ReviewInput(
            {path: patch},
            {path: added_lines(patch)},
            {"body": case.get("description", "")},
            read,
            fixed_context=fixed_context,
        ),
        Gemini(budget),
        budget,
        strategy,
    )
    elapsed = monotonic() - started
    if not budget.events or not result.reviewed:
        raise ValueError(f"No inference was run for {strategy}/{case['id']}")
    matches = [
        item
        for item in result.findings
        if "line" in case
        and item.path == path
        and abs(item.line - case["line"]) <= 1
        and re.search(case["match"], f"{item.title} {item.explanation}", re.IGNORECASE)
    ]
    tp = int(bool(matches))
    return {
        "case": case["id"],
        "strategy": strategy,
        "tp": tp,
        "fp": len(result.findings) - len(matches),
        "fn": int("line" in case) - tp,
        "duplicates": max(0, len(matches) - 1),
        "estimated_cost_usd": budget.cost,
        "latency_seconds": elapsed,
        "usage": budget.report(),
        "escalated": any(item.model == settings.pro_model for item in budget.events),
        "reviewed": result.reviewed,
        "partial": result.partial,
        "findings": [item.model_dump() for item in result.findings],
    }


def summarize(rows):
    tp, fp, fn = (sum(row[key] for row in rows) for key in ("tp", "fp", "fn"))
    costs = [row["estimated_cost_usd"] for row in rows]
    latencies = [row["latency_seconds"] for row in rows]
    return {
        "cases": len(rows),
        "precision": ratio(tp, tp + fp),
        "recall": ratio(tp, tp + fn),
        "f1": ratio(2 * tp, 2 * tp + fp + fn),
        "false_positives": fp,
        "duplicates": sum(row["duplicates"] for row in rows),
        "mean_cost_usd": mean(costs),
        "median_cost_usd": median(costs),
        "cost_per_true_positive": ratio(sum(costs), tp),
        "median_latency_seconds": median(latencies),
        "latency_range_seconds": [min(latencies), max(latencies)],
        "coverage": ratio(sum(row["reviewed"] for row in rows), len(rows)),
        "escalation_rate": ratio(sum(row["escalated"] for row in rows), len(rows)),
        "input_tokens": sum(
            item["input_tokens"] for row in rows for item in row["usage"]
        ),
        "cached_input_tokens": sum(
            item["cached_tokens"] for row in rows for item in row["usage"]
        ),
        "reported_reasoning_tokens": sum(
            item["reasoning_tokens"] or 0 for row in rows for item in row["usage"]
        ),
        "output_tokens": sum(
            item["output_tokens"] for row in rows for item in row["usage"]
        ),
    }


def main():
    parser = argparse.ArgumentParser(
        description="Evaluate ReviewLite on labeled synthetic PR patches"
    )
    parser.add_argument("--output", type=Path, default=Path("benchmarks/results"))
    parser.add_argument(
        "--run", action="store_true", help="Authorize provider calls for the benchmark"
    )
    args = parser.parse_args()
    settings = Settings()
    if not args.run:
        parser.error("Use --run to start billable model calls")
    if not (
        settings.google_api_key
        and settings.flash_model
        and settings.pro_model
        and settings.model_pricing_json_path
    ):
        parser.error(
            "Set the Google API key, both model IDs and model pricing file before running"
        )
    if settings.flash_model == settings.pro_model:
        parser.error("Use different Flash and Pro models")
    pricing = Pricing.model_validate_json(settings.model_pricing_json_path.read_bytes())
    if {settings.flash_model, settings.pro_model} - pricing.rates.keys():
        parser.error("Set prices for both models")
    cases = json.loads(FIXTURES.read_text())
    rows = [
        run_case(case, strategy, settings, pricing)
        for strategy in STRATEGIES
        for case in cases
    ]
    metrics = {
        name: summarize([row for row in rows if row["strategy"] == name])
        for name in STRATEGIES
    }
    args.output.mkdir(parents=True, exist_ok=True)
    result = {
        "flash": settings.flash_model,
        "pro": settings.pro_model,
        "pricing": pricing.version,
        "metrics": metrics,
        "runs": rows,
    }
    (args.output / "results.json").write_text(json.dumps(result, indent=2) + "\n")
    table = [
        "# ReviewLite benchmark",
        "",
        (
            "Each strategy reviews the same ten synthetic cases once. Matches require the correct file, "
            "a line within one of the labeled region, and a case-specific defect description."
        ),
        "The small sample and text matching rubric limit interpretation. Estimated costs use configured rates.",
        "",
        "| Strategy | Precision | Recall | F1 | Mean cost | Cost per true positive |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, values in metrics.items():
        keys = ("precision", "recall", "f1", "mean_cost_usd", "cost_per_true_positive")
        row = [f"{values[key]:.5f}" if values[key] is not None else "—" for key in keys]
        table.append("| " + " | ".join([name, *row]) + " |")
    (args.output / "summary.md").write_text("\n".join(table) + "\n")


if __name__ == "__main__":
    main()
