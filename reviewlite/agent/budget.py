from dataclasses import asdict, dataclass, field
from time import monotonic

from pydantic import BaseModel, Field

from reviewlite.config import Settings


class BudgetExhausted(Exception):
    pass


class ProviderFailure(Exception):
    pass


class Rate(BaseModel):
    input: float = Field(ge=0, allow_inf_nan=False)
    cached_input: float = Field(ge=0, allow_inf_nan=False)
    output: float = Field(ge=0, allow_inf_nan=False)


class RateTier(Rate):
    above_input_tokens: int = Field(gt=0)


class Pricing(BaseModel):
    version: str = Field(min_length=1)
    rates: dict[str, Rate]
    tiers: dict[str, list[RateTier]] = Field(default_factory=dict)

    def for_request(self, model: str, input_tokens: int) -> Rate | None:
        qualifying = [
            tier
            for tier in self.tiers.get(model, [])
            if input_tokens > tier.above_input_tokens
        ]
        return (
            max(qualifying, key=lambda tier: tier.above_input_tokens)
            if qualifying
            else self.rates.get(model)
        )


@dataclass
class Usage:
    model: str
    pricing_version: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    reasoning_tokens: int | None
    estimated_cost_usd: float
    estimated: bool
    latency_seconds: float


@dataclass
class Budget:
    settings: Settings
    pricing: Pricing
    deadline: float = field(default_factory=lambda: monotonic() + 120)
    events: list[Usage] = field(default_factory=list)
    output_limit: int = 2000

    def check(self, model: str, estimated_input: int) -> Rate:
        limit = 20000 if self.events else 12000
        rate = self.pricing.for_request(model, estimated_input)
        if (
            rate is None
            or monotonic() >= self.deadline
            or len(self.events) >= self.settings.max_model_calls
            or estimated_input > limit
            or sum(event.input_tokens for event in self.events) + estimated_input
            > self.settings.max_input_tokens_per_pr
            or sum(event.output_tokens for event in self.events) + self.output_limit
            > self.settings.max_output_tokens_per_pr
        ):
            raise BudgetExhausted
        reservation = (
            estimated_input * max(rate.input, rate.cached_input)
            + self.output_limit * rate.output
        ) / 1_000_000
        if self.cost + reservation > self.settings.max_estimated_cost_usd:
            raise BudgetExhausted
        return rate

    @property
    def cost(self) -> float:
        return sum(event.estimated_cost_usd for event in self.events)

    def record(self, model, rate, estimate, metadata, latency):
        metadata = metadata or {}
        input_tokens = metadata.get("input_tokens", estimate)
        output_tokens = metadata.get("output_tokens", self.output_limit)
        rate = self.pricing.for_request(model, input_tokens) or rate
        cached = min(
            input_tokens,
            (metadata.get("input_token_details") or {}).get("cache_read", 0),
        )
        reasoning = (metadata.get("output_token_details") or {}).get("reasoning")
        cost = (
            (input_tokens - cached) * rate.input
            + cached * rate.cached_input
            + output_tokens * rate.output
        ) / 1_000_000
        self.events.append(
            Usage(
                model,
                self.pricing.version,
                input_tokens,
                output_tokens,
                cached,
                reasoning,
                cost,
                "input_tokens" not in metadata or "output_tokens" not in metadata,
                latency,
            )
        )

    def report(self):
        return [asdict(event) for event in self.events]
