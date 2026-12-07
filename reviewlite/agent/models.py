import json
from collections.abc import Callable
from time import monotonic

import httpx
from google.genai.errors import APIError
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_google_genai.chat_models import ChatGoogleGenerativeAIError

from reviewlite.agent.budget import Budget, BudgetExhausted, ProviderFailure


class Gemini:
    def __init__(self, budget: Budget, authorized: Callable[[], bool] | None = None):
        self.budget = budget
        self.authorized = authorized

    def invoke(self, model, schema, instruction, data):
        settings = self.budget.settings
        if not settings.google_api_key or not model:
            raise BudgetExhausted
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        serialized = json.dumps(
            [instruction, payload, schema.model_json_schema()], ensure_ascii=False
        )
        # UTF-8 bytes plus schema and request headroom are a conservative reservation.
        estimate = len(serialized.encode()) + 512
        self.budget.check(model, estimate)
        timeout = min(15, (self.budget.deadline - monotonic()) / 2)
        if timeout <= 0:
            raise BudgetExhausted
        llm = ChatGoogleGenerativeAI(
            model=model,
            api_key=settings.google_api_key,
            timeout=timeout,
            max_retries=1,
            max_output_tokens=self.budget.output_limit,
            temperature=0,
            vertexai=False,
        )
        if self.authorized and not self.authorized():
            raise BudgetExhausted
        try:
            counted = llm.client.models.count_tokens(
                model=model,
                contents=serialized,
                config={
                    "http_options": {
                        "timeout": max(1, int(timeout * 1000)),
                        "retry_options": {"attempts": 1},
                    }
                },
            )
            measured = counted.total_tokens or 0
        except (APIError, httpx.HTTPError, ValueError):
            measured = 0
        rate = self.budget.check(model, measured + 512 if measured else estimate)
        if measured:
            estimate = measured + 512
        adapter = llm.with_structured_output(
            schema, method="json_schema", include_raw=True
        )
        if self.authorized and not self.authorized():
            raise BudgetExhausted
        started = monotonic()
        if started + timeout > self.budget.deadline:
            raise BudgetExhausted
        metadata = None
        try:
            result = adapter.invoke([("system", instruction), ("human", payload)])
            metadata = result["raw"].usage_metadata
            if result["parsed"] is None:
                raise ProviderFailure(
                    "Provider response did not match the review schema"
                )
            return result["parsed"]
        except (
            APIError,
            ChatGoogleGenerativeAIError,
            httpx.HTTPError,
            ValueError,
        ) as error:
            raise ProviderFailure(type(error).__name__) from None
        finally:
            self.budget.record(model, rate, estimate, metadata, monotonic() - started)
