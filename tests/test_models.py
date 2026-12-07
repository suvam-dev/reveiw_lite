import json

import httpx2
import pytest
from langchain_google_genai import ChatGoogleGenerativeAI

from reviewlite.agent.budget import Budget, Pricing, ProviderFailure, Rate
from reviewlite.agent.models import Gemini
from reviewlite.agent.schemas import ReviewResponse
from reviewlite.config import Settings


@pytest.mark.parametrize("available", [True, False])
def test_gemini_adapter_serializes_schema_and_accounts_for_attempts(
    monkeypatch, available
):
    calls = []

    def provider(request):
        operation = request.url.path.rsplit(":", 1)[-1]
        calls.append(operation)
        assert request.url.host == "generativelanguage.googleapis.com"
        data = json.loads(request.content)
        if operation == "countTokens":
            assert "contents" in data
            return httpx2.Response(200, json={"totalTokens": 95})
        assert operation == "generateContent"
        config = data["generationConfig"]
        assert config["maxOutputTokens"] == 2000
        assert config["responseMimeType"] == "application/json"
        assert "findings" in config["responseJsonSchema"]["properties"]
        if not available:
            return httpx2.Response(
                503,
                json={
                    "error": {
                        "code": 503,
                        "status": "UNAVAILABLE",
                        "message": "Fixture unavailable",
                    }
                },
            )
        return httpx2.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "role": "model",
                            "parts": [
                                {"text": '{"findings":[],"context_requests":[]}'}
                            ],
                        },
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 90,
                    "candidatesTokenCount": 16,
                    "totalTokenCount": 106,
                },
            },
        )

    def adapter(**kwargs):
        return ChatGoogleGenerativeAI(
            **kwargs,
            client_args={
                "transport": httpx2.MockTransport(provider),
                "trust_env": False,
            },
        )

    monkeypatch.setattr("reviewlite.agent.models.ChatGoogleGenerativeAI", adapter)
    settings = Settings(google_api_key="test-key", flash_model="gemini-test")
    rate = Rate(input=1, output=2, cached_input=0.5)
    budget = Budget(settings, Pricing(version="fixture", rates={"gemini-test": rate}))
    gemini = Gemini(budget, lambda: True)
    args = (
        "gemini-test",
        ReviewResponse,
        "Review authorized code.",
        {"patch": "+value = 1"},
    )
    if available:
        assert gemini.invoke(*args) == ReviewResponse(findings=[], context_requests=[])
        assert budget.events[0].input_tokens == 90
        assert budget.events[0].output_tokens == 16
        assert not budget.events[0].estimated
    else:
        with pytest.raises(ProviderFailure):
            gemini.invoke(*args)
        assert budget.events[0].estimated
    assert calls == ["countTokens", "generateContent"]
