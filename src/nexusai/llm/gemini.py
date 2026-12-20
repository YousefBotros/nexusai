"""Gemini provider over the public REST API (generateContent).

Endpoint and header verified against Google's documentation:
POST https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent
with the x-goog-api-key header. The API key is never logged or placed in exceptions.

Structured output: JSON response mode, validated locally with Pydantic. Gemini's own schema
dialect is not used, so a dialect mismatch cannot silently change the contract.
"""

from __future__ import annotations

from typing import Any

import httpx

from nexusai.llm.base import (
    LLMConfigurationError,
    LLMMalformedOutput,
    LLMRateLimited,
    LLMRejected,
    LLMResponse,
    LLMTimeout,
    LLMUnavailable,
)

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


class GeminiClient:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = DEFAULT_BASE_URL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not api_key:
            raise LLMConfigurationError("GEMINI_API_KEY is not configured")
        if not model:
            raise LLMConfigurationError("a Gemini model name is required")
        self._api_key = api_key
        self.model = model
        self._base_url = base_url.rstrip("/")
        self._transport = transport

    def complete(self, *, system: str, user: str, json_mode: bool, timeout_s: float) -> LLMResponse:
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
        }
        if json_mode:
            body["generationConfig"] = {"responseMimeType": "application/json"}
        url = f"{self._base_url}/models/{self.model}:generateContent"
        try:
            with httpx.Client(transport=self._transport, timeout=timeout_s) as client:
                response = client.post(url, json=body, headers={"x-goog-api-key": self._api_key})
        except httpx.TimeoutException as exc:
            raise LLMTimeout("Gemini request timed out") from exc
        except httpx.HTTPError as exc:
            raise LLMUnavailable("Gemini request failed at the transport level") from exc
        return self._parse(response)

    def _parse(self, response: httpx.Response) -> LLMResponse:
        if response.status_code == 429:
            raise LLMRateLimited("Gemini rate limit reached")
        if response.status_code >= 500:
            raise LLMUnavailable(f"Gemini server error {response.status_code}")
        if response.status_code in (400, 401, 403, 404):
            raise LLMRejected(f"Gemini rejected the request ({response.status_code})")
        if response.status_code != 200:
            raise LLMUnavailable(f"unexpected Gemini status {response.status_code}")
        try:
            data = response.json()
            candidates = data["candidates"]
            parts = candidates[0]["content"]["parts"]
            text = "".join(str(part.get("text", "")) for part in parts)
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMMalformedOutput("Gemini response had an unexpected shape") from exc
        if not text.strip():
            raise LLMMalformedOutput("Gemini returned no text")
        usage = data.get("usageMetadata", {}) or {}
        return LLMResponse(
            text=text,
            model=self.model,
            prompt_tokens=usage.get("promptTokenCount"),
            completion_tokens=usage.get("candidatesTokenCount"),
        )
