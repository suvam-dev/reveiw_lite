from typing import Annotated, Literal

from pydantic import BaseModel, Field

PathName = Annotated[str, Field(min_length=1, max_length=512)]
Severity = Literal["critical", "high", "medium", "low"]
Category = Literal[
    "security",
    "correctness",
    "concurrency",
    "data integrity",
    "performance",
    "reliability",
]


class Evidence(BaseModel):
    path: PathName
    start_line: int = Field(gt=0)
    end_line: int = Field(gt=0)
    quote: str = Field(min_length=1, max_length=3000)


class Finding(BaseModel):
    path: PathName
    line: int = Field(gt=0)
    side: Literal["RIGHT"]
    severity: Severity
    category: Category
    title: str = Field(min_length=1, max_length=120)
    explanation: str = Field(min_length=1, max_length=1200)
    evidence: list[Evidence] = Field(min_length=1, max_length=5)
    confidence: float = Field(ge=0, le=1)
    complexity: Literal["simple", "moderate", "complex"]
    requires_complex_fix: bool
    suggested_replacement: str | None = Field(max_length=500)


class ContextRequest(BaseModel):
    path: PathName
    start_line: int = Field(gt=0)
    end_line: int = Field(gt=0)


class LookupRequest(BaseModel):
    tool: Literal[
        "get_pr_diff",
        "get_file_tree",
        "search_code",
        "get_dependencies",
        "get_tests",
        "static_analysis",
        "get_previous_reviews",
    ]
    path: str = Field(max_length=512)
    symbol: str = Field(max_length=80)


class ReviewResponse(BaseModel):
    findings: list[Finding] = Field(max_length=8)
    context_requests: list[ContextRequest | LookupRequest] = Field(max_length=4)


class Verification(BaseModel):
    verdict: Literal["confirmed", "rejected", "insufficient_evidence"]
    explanation: str = Field(max_length=800)
    replacement: str | None = Field(max_length=500)
