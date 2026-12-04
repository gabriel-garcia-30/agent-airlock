"""Gemini client wrapper with the boring-but-critical parts:

* JSON output validated by Pydantic, with one automatic repair round-trip
* exponential backoff with jitter on 429 / 5xx
* an in-process cache keyed by the prompt hash (repeat incidents cost nothing)
* per-call trace: latency, tokens, attempts, cache hit
* LLMUnavailable raised when the budget is exhausted, so callers can switch
  to the deterministic fallback instead of failing the incident
"""
import hashlib
import json
import logging
import random
import threading
import time
from dataclasses import dataclass, field

from pydantic import BaseModel, ValidationError

from .config import settings

log = logging.getLogger("airlock.llm")


class LLMUnavailable(Exception):
    pass


@dataclass
class CallTrace:
    purpose: str
    model: str
    latency_ms: int = 0
    attempts: int = 0
    prompt_tokens: int = 0
    output_tokens: int = 0
    cache_hit: bool = False
    repaired: bool = False
    errors: list[str] = field(default_factory=list)


_cache: dict[str, str] = {}
_cache_lock = threading.Lock()


class GeminiClient:
    def __init__(self, api_key: str | None = None, model: str | None = None, max_attempts: int = 4):
        self.api_key = api_key or settings.gemini_api_key
        self.model = model or settings.gemini_model
        self.max_attempts = max_attempts
        self._client = None
        if self.api_key:
            from google import genai  # imported lazily so tests run without it
            self._client = genai.Client(api_key=self.api_key)

    @property
    def available(self) -> bool:
        return self._client is not None

    def _raw(self, system: str, prompt: str, trace: CallTrace) -> str:
        from google.genai import errors, types
        cfg = types.GenerateContentConfig(
            system_instruction=system, temperature=0.2, response_mime_type="application/json",
            thinking_config=types.ThinkingConfig(thinking_level=settings.gemini_thinking) if settings.gemini_thinking else None)
        delay = 2.0
        model = self.model
        for attempt in range(1, self.max_attempts + 1):
            trace.attempts = attempt
            # Last attempt goes to a lighter fallback model (capacity errors are usually per model).
            if attempt >= self.max_attempts - 1 and settings.gemini_fallback_model:
                model = settings.gemini_fallback_model
                trace.model = model
            try:
                resp = self._client.models.generate_content(model=model, contents=prompt, config=cfg)
                um = getattr(resp, "usage_metadata", None)
                if um:
                    trace.prompt_tokens += um.prompt_token_count or 0
                    trace.output_tokens += um.candidates_token_count or 0
                return resp.text or ""
            except errors.APIError as e:
                code = getattr(e, "code", None)
                trace.errors.append(f"{code}: {str(e)[:120]}")
                if code in (429, 500, 502, 503, 504) and attempt < self.max_attempts:
                    time.sleep(delay + random.uniform(0, delay / 2))  # backoff with jitter
                    delay *= 2
                    continue
                raise LLMUnavailable(str(e)) from e
            except Exception as e:  # network errors etc.
                trace.errors.append(str(e)[:120])
                if attempt < self.max_attempts:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise LLMUnavailable(str(e)) from e
        raise LLMUnavailable("exhausted retries")

    def call_json(self, purpose: str, system: str, prompt: str, schema: type[BaseModel]) -> tuple[BaseModel, CallTrace]:
        trace = CallTrace(purpose=purpose, model=self.model)
        if not self.available:
            raise LLMUnavailable("no GEMINI_API_KEY configured")
        key = hashlib.sha256(f"{self.model}|{system}|{prompt}".encode()).hexdigest()
        t0 = time.perf_counter()
        with _cache_lock:
            cached = _cache.get(key)
        if cached is not None:
            trace.cache_hit = True
            obj = schema.model_validate_json(cached)
            trace.latency_ms = int((time.perf_counter() - t0) * 1000)
            return obj, trace
        text = self._raw(system, prompt, trace)
        try:
            obj = schema.model_validate_json(_strip_fences(text))
        except ValidationError as e:
            # One repair round-trip: show the model its own output and the validation errors.
            trace.repaired = True
            repair = (f"{prompt}\n\nYour previous answer was invalid.\nAnswer:\n{text[:4000]}\n"
                      f"Validation errors:\n{e.errors(include_url=False)}\nReturn corrected JSON only.")
            text = self._raw(system, repair, trace)
            try:
                obj = schema.model_validate_json(_strip_fences(text))
            except ValidationError as e2:
                raise LLMUnavailable(f"invalid JSON after repair: {e2.error_count()} errors") from e2
        with _cache_lock:
            _cache[key] = obj.model_dump_json()
        trace.latency_ms = int((time.perf_counter() - t0) * 1000)
        return obj, trace


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t
        t = t.rsplit("```", 1)[0]
    return t.strip()


def schema_hint(model: type[BaseModel]) -> str:
    return json.dumps(model.model_json_schema(), separators=(",", ":"))
