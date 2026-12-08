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
        if not model:
            raise BudgetExhausted
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        serialized = json.dumps(
            [instruction, payload, schema.model_json_schema()], ensure_ascii=False
        )
        # UTF-8 bytes plus schema and request headroom are a conservative reservation.
        estimate = len(serialized.encode()) + 512
        if settings.groq_api_key and not model.lower().startswith("gemini"):
            return self._invoke_groq(model, schema, instruction, payload, estimate)
        if not settings.google_api_key:
            raise BudgetExhausted
        self.budget.check(model, estimate)
        timeout = min(30, (self.budget.deadline - monotonic()) / 2)
        if timeout <= 0:
            raise BudgetExhausted
        extra = {"thinking_level": "low"} if "flash" in model.lower() else {}
        llm = ChatGoogleGenerativeAI(
            model=model,
            api_key=settings.google_api_key,
            timeout=timeout,
            max_retries=1,
            max_output_tokens=self.budget.output_limit,
            temperature=0,
            vertexai=False,
            **extra,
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

    def _invoke_groq(self, model, schema, instruction, payload, estimate):
        settings = self.budget.settings
        rate = self.budget.check(model, estimate)
        timeout = min(30, (self.budget.deadline - monotonic()) / 2)
        if timeout <= 0:
            raise BudgetExhausted
        if self.authorized and not self.authorized():
            raise BudgetExhausted
        started = monotonic()
        if started + timeout > self.budget.deadline:
            raise BudgetExhausted
        metadata = None
        try:
            response = httpx.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {settings.groq_api_key.get_secret_value()}"
                },
                json={
                    "model": model,
                    "temperature": 0,
                    "max_tokens": self.budget.output_limit,
                    "messages": [
                        {"role": "system", "content": instruction},
                        {"role": "user", "content": payload},
                    ],
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {
                            "name": schema.__name__,
                            "schema": schema.model_json_schema(),
                        },
                    },
                },
                timeout=timeout,
            )
            response.raise_for_status()
            body = response.json()
            usage = body.get("usage") or {}
            if "prompt_tokens" in usage and "completion_tokens" in usage:
                reasoning = (usage.get("completion_tokens_details") or {}).get(
                    "reasoning_tokens"
                )
                metadata = {
                    "input_tokens": usage["prompt_tokens"],
                    "output_tokens": usage["completion_tokens"],
                    "output_token_details": {"reasoning": reasoning}
                    if reasoning is not None
                    else {},
                }
            content = body["choices"][0]["message"]["content"]
            return schema.model_validate_json(content)
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as error:
            raise ProviderFailure(type(error).__name__) from None
        finally:
            self.budget.record(model, rate, estimate, metadata, monotonic() - started)
