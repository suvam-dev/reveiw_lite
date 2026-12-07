import pytest

from reviewlite.agent.budget import Budget, BudgetExhausted, Pricing, Rate
from reviewlite.agent.graph import ReviewInput, review
from reviewlite.agent.schemas import (
    ContextRequest,
    Evidence,
    Finding,
    ReviewResponse,
    Verification,
)
from reviewlite.config import Settings


def make_budget(**overrides):
    settings = Settings(flash_model="flash", pro_model="pro", **overrides)
    rate = Rate(input=1, output=2, cached_input=0.5)
    return Budget(
        settings, Pricing(version="fixture", rates={"flash": rate, "pro": rate})
    )


@pytest.mark.parametrize(
    ("complexity", "route"), [("simple", "flash"), ("complex", "pro")]
)
def test_context_and_verification_routes(complexity, route):
    finding = Finding(
        path="example.py",
        line=3,
        side="RIGHT",
        severity="medium",
        category="correctness",
        title="First element omitted",
        explanation="The slice drops the first input.",
        evidence=[
            Evidence(
                path="example.py",
                start_line=2,
                end_line=3,
                quote="def total(items):\n    return sum(items[1:])",
            )
        ],
        confidence=0.9,
        complexity=complexity,
        requires_complex_fix=False,
        suggested_replacement=None,
    )
    calls = []
    reads = []

    class Model:
        def invoke(self, model, schema, instruction, data):
            calls.append(model)
            if schema is Verification:
                return Verification(
                    verdict="confirmed",
                    explanation="",
                    replacement="    return sum(items)",
                )
            if not data["context"]:
                return ReviewResponse(
                    findings=[],
                    context_requests=[
                        ContextRequest(path="example.py", start_line=2, end_line=3)
                    ],
                )
            invalid = finding.model_copy(update={"line": 2})
            return ReviewResponse(findings=[finding, invalid], context_requests=[])

    def context(request):
        reads.append(request.path)
        return {2: "def total(items):", 3: "    return sum(items[1:])"}

    result = review(
        ReviewInput(
            {
                "example.py": "@@ -2 +2,2 @@\n def total(items):\n+    return sum(items[1:])"
            },
            {"example.py": {3: "    return sum(items[1:])"}},
            {},
            context,
        ),
        Model(),
        make_budget(),
    )
    assert reads == ["example.py"]
    assert calls == ["flash", "flash", route]
    assert [item.line for item in result.findings] == [3]
    assert result.findings[0].suggested_replacement == "    return sum(items)"


def test_budget_accounts_for_usage_and_blocks_calls():
    budget = make_budget(max_model_calls=1)
    rate = budget.check("flash", 500)
    budget.record(
        "flash",
        rate,
        500,
        {
            "input_tokens": 400,
            "output_tokens": 60,
            "input_token_details": {"cache_read": 100},
            "output_token_details": {"reasoning": 30},
        },
        0.2,
    )
    assert budget.cost == pytest.approx(0.00047)
    with pytest.raises(BudgetExhausted):
        budget.check("flash", 100)
