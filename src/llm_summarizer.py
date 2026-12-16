"""Summaries from any OpenAI-compatible chat API (Gemini's free tier by default).

The request is the same one Claude gets: ``SYSTEM_PROMPT``, the per-document user message,
and ``OUTPUT_SCHEMA``. Where the server accepts it, the schema is sent as structured
output (``response_format: json_schema``). A server that rejects that falls back to JSON
mode for the rest of the run, and the reply is read with the same lenient parser.

Free-tier limits are respected in two ways. Requests are paced (``LLM_MIN_INTERVAL_SECONDS``,
about 10 a minute by default). An HTTP 429 is retried with exponential backoff that honors
a short ``Retry-After``; a limit that asks for a long wait, or that is still in force after
the retries, stops the run. A missing or rejected key stops the run before any opinion is
emailed, and the key itself is never written to a log.

One item is still retried at most once for a bad or incomplete reply. A 429 retry does not
use up that chance.
"""

from __future__ import annotations

import copy
import logging
import time
from typing import Any

import requests

from .config import Settings
from .models import Item, OpinionHeader, PreparedText, ResultStatus, SummaryResult, Usage
from .summarize import (
    ERR_INCOMPLETE,
    ERR_INVALID,
    ERR_REFUSED,
    ERR_REJECTED,
    ERR_TOO_LONG,
    ERR_UNAVAILABLE,
    ERR_UNEXPECTED,
    MAX_REQUESTS_PER_ITEM,
    MAX_TOKENS_RETRY_CAP,
    OUTPUT_SCHEMA,
    SYSTEM_PROMPT,
    FatalAPIError,
    SummaryCache,
    SummaryValidationError,
    _Attempt,
    _STOP_SUFFIX,
    _decode_json,
    apply_metadata,
    validate_summary,
    build_user_message,
    estimate_cost,
    format_cost,
)

log = logging.getLogger(__name__)

# One request is tried again this many times after a 429, 5xx, timeout, or connection error.
# The waits are about 5s, 15s, 30s, and 60s when the server does not say how long to wait.
# These retries happen inside one item attempt, so they do not use up the per-opinion retry.
MAX_TRANSIENT_RETRIES = 4
TRANSIENT_BACKOFF_SECONDS = (5.0, 15.0, 30.0, 60.0)
TRANSIENT_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER_SECONDS = 60.0  # a longer Retry-After is a daily quota, not a brief pause
REQUEST_TIMEOUT = (10.0, 90.0)  # (connect, read). A healthy summary finishes well inside 90s.

_JSON_OBJECT_FORMAT: dict[str, Any] = {"type": "json_object"}

# Phrases that mean "this server will not take json_schema", rather than "this prompt is bad".
_SCHEMA_REJECTION = ("response_format", "json_schema", "json schema", "structured output", "response schema")
_REASONING_REJECTION = ("reasoning_effort", "reasoning effort")


class _CallFailed(Exception):
    """One HTTP call failed in a way that belongs to this item, not the whole run."""

    def __init__(self, attempt: _Attempt) -> None:
        super().__init__(attempt.reason or attempt.error or "")
        self.attempt = attempt


class _TransientExhausted(_CallFailed):
    """The transport retries for one model are used up. Another model may still be tried."""


def chat_completions_url(base_url: str) -> str:
    """``{base}/chat/completions``, without doubling the path if the base already has it."""
    base = base_url.rstrip("/")
    suffix = "/chat/completions"
    return base if base.endswith(suffix) else base + suffix


def _redact(text: str, secret: str | None) -> str:
    if secret and text:
        text = text.replace(secret, "[redacted]")
    text = " ".join(text.split())
    return text if len(text) <= 300 else text[:297] + "..."


def _error_message(response: requests.Response, secret: str | None) -> str:
    detail = ""
    try:
        data = response.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            detail = str(error.get("message") or error.get("status") or "")
        elif isinstance(error, str):
            detail = error
        elif data.get("message"):
            detail = str(data.get("message"))
    if not detail:
        detail = response.text or response.reason or ""
    return _redact(detail, secret)


def _retry_after_seconds(response: requests.Response) -> float | None:
    """A ``Retry-After`` given as a number of seconds, or None when it is missing or a date."""
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return float(raw.strip())
    except ValueError:
        return None


def _response_texts(message: Any) -> list[str]:
    """Text of an OpenAI-style ``message.content`` (a string, or a list of parts)."""
    if isinstance(message, str):
        return [message]
    if not isinstance(message, list):
        return []
    texts: list[str] = []
    for part in message:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict):
            text = part.get("text") or part.get("content")
            if isinstance(text, str):
                texts.append(text)
    return texts


class OpenAICompatibleSummarizer:
    """One structured summary per document, via ``POST {base}/chat/completions``."""

    def __init__(
        self,
        settings: Settings,
        *,
        cache: SummaryCache | None = None,
        session: requests.Session | None = None,
        sleep: Any = time.sleep,
        clock: Any = time.monotonic,
    ) -> None:
        self.settings = settings
        self.cache = cache
        self._session = session or requests.Session()
        self._sleep = sleep
        self._clock = clock
        self._last_request_at: float | None = None
        self._json_schema = True
        self._send_reasoning = bool(settings.llm_reasoning_effort)
        self._max_tokens_field = "max_tokens"

    @property
    def model(self) -> str:
        return self.settings.llm_model

    def summarize(self, item: Item, prepared: PreparedText, header: OpinionHeader | None) -> SummaryResult:
        """Summarize one item. Raises only FatalAPIError; per-item problems return FAILED."""
        started = self._clock()
        if self.cache is not None:
            hit = self.cache.get_with_model(item, prepared.text)
            if hit is not None:
                cached, cached_model = hit
                log.info("%s: summarized from the cache (no API call)", item.label)
                return SummaryResult(
                    item=item,
                    status=ResultStatus.SUMMARIZED,
                    summary=apply_metadata(cached, item, header),
                    usage=Usage(),
                    model=cached_model or self.model,
                    truncated=prepared.truncated,
                    kept_fraction=prepared.kept_fraction,
                    from_cache=True,
                )

        self._require_key()
        message = build_user_message(item, prepared, header)
        max_tokens = self.settings.max_output_tokens
        usage = Usage()
        served_model: str | None = None
        request_id: str | None = None
        summary = None
        failure: _Attempt | None = None
        requests_made = 0
        while requests_made < MAX_REQUESTS_PER_ITEM:
            requests_made += 1
            try:
                attempt = self._attempt(message, max_tokens)
            except FatalAPIError as exc:
                exc.usage = usage + (exc.usage or Usage())
                log.info("%s: stopped by a fatal API error on request %d", item.label, requests_made)
                raise
            usage = usage + attempt.usage
            served_model = attempt.model or served_model
            request_id = attempt.request_id or request_id
            if attempt.summary is not None:
                summary = attempt.summary
                break
            failure = attempt
            will_retry = attempt.retry and requests_made < MAX_REQUESTS_PER_ITEM
            log.warning(
                "%s: request %d of %d failed (%s in / %s out tokens): %s%s",
                item.label,
                requests_made,
                MAX_REQUESTS_PER_ITEM,
                f"{attempt.usage.input_tokens:,}",
                f"{attempt.usage.output_tokens:,}",
                attempt.reason,
                "; retrying once" if will_retry else "",
            )
            if not will_retry:
                break
            if attempt.next_max_tokens:
                max_tokens = attempt.next_max_tokens

        if summary is not None:
            summary = apply_metadata(summary, item, header)
            if self.cache is not None:
                self.cache.put(item, prepared.text, summary, served_model or self.model)
            result = SummaryResult(
                item=item,
                status=ResultStatus.SUMMARIZED,
                summary=summary,
                usage=usage,
                model=served_model,
                truncated=prepared.truncated,
                kept_fraction=prepared.kept_fraction,
            )
        else:
            result = SummaryResult(
                item=item,
                status=ResultStatus.FAILED,
                error=failure.error if failure and failure.error else ERR_UNEXPECTED,
                usage=usage,
                model=served_model,
                truncated=prepared.truncated,
                kept_fraction=prepared.kept_fraction,
            )
        self._log_outcome(result, requests_made, self._clock() - started, request_id)
        return result

    # ----------------------------------------------------------------- internals

    def _require_key(self) -> None:
        if self.settings.llm_api_key:
            return
        raise FatalAPIError(
            "LLM_API_KEY is not set. Real summaries run in GitHub Actions, where the key is a repository "
            "secret (a Gemini API key from https://aistudio.google.com/apikey). To test locally without "
            "the API, add --mock-llm. " + _STOP_SUFFIX
        )

    def _body(self, message: str, max_tokens: int) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": message},
            ],
            self._max_tokens_field: max_tokens,
            "response_format": _schema_format() if self._json_schema else _JSON_OBJECT_FORMAT,
        }
        if self._send_reasoning and self.settings.llm_reasoning_effort:
            body["reasoning_effort"] = self.settings.llm_reasoning_effort
        return body

    def _attempt(self, message: str, max_tokens: int) -> _Attempt:
        try:
            response = self._post(self._body(message, max_tokens))
        except FatalAPIError:
            raise
        except _CallFailed as exc:
            return exc.attempt
        detail = _error_message(response, self.settings.llm_api_key)
        if response.status_code == 400 and self._json_schema and _mentions(detail, _SCHEMA_REJECTION):
            self._json_schema = False
            log.warning(
                "The API rejected JSON-schema output (%s). This run will ask for JSON mode instead, "
                "and replies will be parsed leniently.",
                detail,
            )
            return self._attempt(message, max_tokens)
        if (
            response.status_code == 400
            and self._max_tokens_field == "max_tokens"
            and _mentions(detail, ("max_tokens", "max tokens"))
            and not _mentions(detail, ("max_completion_tokens",))
        ):
            self._max_tokens_field = "max_completion_tokens"
            log.warning(
                "The API rejected max_tokens (%s). Later requests in this run will send max_completion_tokens.",
                detail,
            )
            return self._attempt(message, max_tokens)
        if response.status_code == 400 and self._send_reasoning and _mentions(detail, _REASONING_REJECTION):
            self._send_reasoning = False
            log.warning(
                "The API rejected reasoning_effort (%s). Later requests in this run will omit it.", detail
            )
            return self._attempt(message, max_tokens)
        if response.status_code >= 400:
            return self._from_status(response, detail)
        return self._from_ok(response, max_tokens)

    def _post(self, body: dict[str, Any]) -> requests.Response:
        """POST one chat completion.

        HTTP 429, 500, 502, 503, 504, timeouts, and connection errors are retried here,
        with backoff, and those retries do not count as another attempt on the opinion.
        When they are exhausted and ``LLM_FALLBACK_MODEL`` is set, the same retries run
        once against that model. A 429 that will not clear during this run stops the run.
        """
        models = [str(body.get("model") or self.model)]
        fallback = (self.settings.llm_fallback_model or "").strip()
        if fallback and fallback != models[0]:
            models.append(fallback)
        exhausted: _TransientExhausted | None = None
        for index, model in enumerate(models):
            attempt_body = dict(body)
            attempt_body["model"] = model
            if index:
                log.warning(
                    "The model %s did not answer after %d retries. Trying fallback model %s.",
                    models[0],
                    MAX_TRANSIENT_RETRIES,
                    model,
                )
            try:
                return self._post_with_retries(attempt_body)
            except _TransientExhausted as exc:
                exhausted = exc
        assert exhausted is not None
        raise _CallFailed(exhausted.attempt) from exhausted

    def _post_with_retries(self, body: dict[str, Any]) -> requests.Response:
        url = chat_completions_url(self.settings.llm_base_url)
        key = self.settings.llm_api_key or ""
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"}
        last_attempt: _Attempt | None = None
        for attempt in range(MAX_TRANSIENT_RETRIES + 1):
            self._pace()
            try:
                response = self._session.post(url, json=body, headers=headers, timeout=REQUEST_TIMEOUT)
            except (requests.Timeout, requests.ConnectionError) as exc:
                self._mark_request()
                last_attempt = _Attempt(
                    usage=Usage(requests=attempt + 1),
                    error=ERR_UNAVAILABLE,
                    reason=f"the request failed ({type(exc).__name__}: {_redact(str(exc), key)})",
                    retry=False,
                )
                if attempt == MAX_TRANSIENT_RETRIES:
                    raise _TransientExhausted(last_attempt) from exc
                self._wait_for_transient(attempt, None, type(exc).__name__)
                continue
            except requests.RequestException as exc:
                self._mark_request()
                raise _CallFailed(
                    _Attempt(
                        usage=Usage(requests=attempt + 1),
                        error=ERR_UNAVAILABLE,
                        reason=f"could not reach the API ({_redact(str(exc), key)})",
                        retry=False,
                    )
                ) from exc
            self._mark_request()
            if response.status_code not in TRANSIENT_STATUSES:
                return response
            wait = _retry_after_seconds(response)
            if response.status_code == 429 and wait is not None and wait > MAX_RETRY_AFTER_SECONDS:
                self._rate_limit_fatal(response, wait=wait)
            if attempt == MAX_TRANSIENT_RETRIES:
                if response.status_code == 429:
                    self._rate_limit_fatal(response, wait=wait)
                detail = _error_message(response, key)
                raise _TransientExhausted(
                    _Attempt(
                        usage=Usage(requests=attempt + 1),
                        request_id=_request_id(response),
                        error=ERR_UNAVAILABLE,
                        reason=f"the API returned HTTP {response.status_code} ({detail or 'no detail'}) "
                        f"after {MAX_TRANSIENT_RETRIES} retries",
                        retry=False,
                    )
                )
            self._wait_for_transient(attempt, wait, f"HTTP {response.status_code}")
        raise AssertionError("transient retry loop exited without a response")

    def _wait_for_transient(self, attempt: int, retry_after: float | None, reason: str) -> None:
        pause = TRANSIENT_BACKOFF_SECONDS[min(attempt, len(TRANSIENT_BACKOFF_SECONDS) - 1)]
        if retry_after is not None and 0 <= retry_after <= MAX_RETRY_AFTER_SECONDS:
            pause = retry_after
        log.warning(
            "The API did not answer (%s). Waiting %.0f s before retry %d of %d.",
            reason,
            pause,
            attempt + 1,
            MAX_TRANSIENT_RETRIES,
        )
        self._sleep(pause)
        self._last_request_at = self._clock()

    def _rate_limit_fatal(self, response: requests.Response, *, wait: float | None) -> None:
        detail = _error_message(response, self.settings.llm_api_key)
        if wait is not None and wait > MAX_RETRY_AFTER_SECONDS:
            why = f"it asked to wait {wait:.0f} s, longer than this run will pause"
        else:
            why = f"it was still limiting requests after {MAX_TRANSIENT_RETRIES} retries"
        raise FatalAPIError(
            "The LLM API rate limit stopped this run (HTTP 429"
            + (f": {detail}" if detail else "")
            + f"); {why}. Gemini's free tier limits requests per minute and per day (the daily quota resets "
            "at midnight Pacific; the live numbers are in Google AI Studio). Wait, then run again. "
            + _STOP_SUFFIX,
            status=429,
            request_id=_request_id(response),
            usage=Usage(requests=1),
        )

    def _pace(self) -> None:
        interval = self.settings.llm_min_interval_seconds
        if self._last_request_at is None or interval <= 0:
            return
        remaining = interval - (self._clock() - self._last_request_at)
        if remaining > 0:
            self._sleep(remaining)

    def _mark_request(self) -> None:
        self._last_request_at = self._clock()

    def _from_status(self, response: requests.Response, detail: str) -> _Attempt:
        status = response.status_code
        request_id = _request_id(response)
        spent = Usage(requests=1)

        def fatal(message: str) -> FatalAPIError:
            return FatalAPIError(message, status=status, request_id=request_id, usage=spent)

        if status in (401, 403):
            raise fatal(
                f"The LLM API rejected the API key (HTTP {status}"
                + (f": {detail}" if detail else "")
                + "). Check the LLM_API_KEY repository secret: it must be a current key from "
                "https://aistudio.google.com/apikey. " + _STOP_SUFFIX
            )
        if status == 404:
            raise fatal(
                f"The LLM API does not recognize the model {self.model!r} (HTTP 404"
                + (f": {detail}" if detail else "")
                + "). Check LLM_MODEL. The default, gemini-3.8-flash, is a current free-tier Gemini model. "
                + _STOP_SUFFIX
            )
        if status == 400 and _mentions(detail, ("api key", "api_key", "unauthenticated")):
            raise fatal(
                f"The LLM API rejected the API key (HTTP 400: {detail}). Check the LLM_API_KEY repository secret. "
                + _STOP_SUFFIX
            )
        if status == 413 or _mentions(detail, ("too long", "context length", "maximum context")):
            return _Attempt(
                usage=spent,
                request_id=request_id,
                error=ERR_TOO_LONG,
                reason=f"the document was too long for the model (HTTP {status}: {detail})",
            )
        if status >= 500:
            # Transport retries already ran inside _post. Do not spend the opinion's other attempt.
            return _Attempt(
                usage=spent,
                request_id=request_id,
                error=ERR_UNAVAILABLE,
                reason=f"the API returned HTTP {status} ({detail or 'no detail'})",
                retry=False,
            )
        return _Attempt(
            usage=spent,
            request_id=request_id,
            error=ERR_REJECTED,
            reason=f"the API rejected the request (HTTP {status}: {detail or 'no detail'}); not retrying",
        )

    def _from_ok(self, response: requests.Response, max_tokens: int) -> _Attempt:
        request_id = _request_id(response)
        try:
            data = response.json()
        except ValueError as exc:
            return _Attempt(
                usage=Usage(requests=1),
                request_id=request_id,
                error=ERR_INVALID,
                reason=f"the reply was not JSON ({exc})",
                retry=True,
            )
        if not isinstance(data, dict):
            return _Attempt(
                usage=Usage(requests=1),
                request_id=request_id,
                error=ERR_INVALID,
                reason="the reply was not a JSON object",
                retry=True,
            )
        served = data.get("model") if isinstance(data.get("model"), str) else self.model
        usage = _usage(data.get("usage"), served if isinstance(served, str) else self.model)
        base: dict[str, Any] = {"usage": usage, "model": served, "request_id": request_id}
        choices = data.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else None
        if not isinstance(choice, dict):
            return _Attempt(**base, error=ERR_INVALID, reason="the reply had no choices", retry=True)
        finish = choice.get("finish_reason")
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        refusal = message.get("refusal")
        if isinstance(refusal, str) and refusal.strip():
            return _Attempt(**base, error=ERR_REFUSED, reason="the model declined (message.refusal)", retry=True)
        if finish in ("length", "max_tokens"):
            bigger = max(max_tokens, min(int(max_tokens * 1.5), MAX_TOKENS_RETRY_CAP))
            return _Attempt(
                **base,
                error=ERR_INCOMPLETE,
                reason=f"the reply hit max_tokens ({max_tokens}) before the summary was complete; the retry allows {bigger}",
                retry=True,
                next_max_tokens=bigger,
            )
        if finish == "content_filter":
            return _Attempt(**base, error=ERR_REFUSED, reason="the model declined (finish_reason content_filter)", retry=True)
        texts = _response_texts(message.get("content"))
        if not texts:
            return _Attempt(**base, error=ERR_INVALID, reason=f"the reply had no text (finish_reason {finish})", retry=True)
        try:
            parsed = _decode_json(texts)
        except ValueError as exc:
            return _Attempt(**base, error=ERR_INVALID, reason=f"the reply was not valid JSON ({exc})", retry=True)
        try:
            summary = validate_summary(parsed)
        except SummaryValidationError as exc:
            return _Attempt(**base, error=ERR_INVALID, reason=f"the summary failed validation ({exc})", retry=True)
        return _Attempt(**base, summary=summary)

    def _log_outcome(self, result: SummaryResult, requests_made: int, seconds: float, request_id: str | None) -> None:
        usage = result.usage
        outcome = "summarized" if result.ok else f"FAILED ({result.error})"
        log.info(
            "%s: %s after %d request%s (%s in / %s out tokens, %s, model %s, %.1fs%s)",
            result.item.label,
            outcome,
            requests_made,
            "" if requests_made == 1 else "s",
            f"{usage.input_tokens:,}",
            f"{usage.output_tokens:,}",
            format_cost(usage.cost_usd),
            result.model or "n/a",
            seconds,
            f", request_id {request_id}" if request_id else "",
        )


def _schema_format() -> dict[str, Any]:
    """A fresh JSON-schema response_format, so one request cannot change the shared schema."""
    return {
        "type": "json_schema",
        "json_schema": {"name": "opinion_summary", "strict": True, "schema": copy.deepcopy(OUTPUT_SCHEMA)},
    }


def _mentions(detail: str, phrases: tuple[str, ...]) -> bool:
    text = detail.lower()
    return any(phrase in text for phrase in phrases)


def _request_id(response: requests.Response) -> str | None:
    for name in ("x-request-id", "x-goog-request-id", "x-gemini-request-id"):
        value = response.headers.get(name)
        if value:
            return value
    return None


def _usage(raw: Any, model: str) -> Usage:
    if not isinstance(raw, dict):
        return Usage(requests=1, cost_usd=estimate_cost(model, 0, 0))
    try:
        prompt = max(0, int(raw.get("prompt_tokens") or 0))
    except (TypeError, ValueError):
        prompt = 0
    try:
        output = max(0, int(raw.get("completion_tokens") or 0))
    except (TypeError, ValueError):
        output = 0
    details = raw.get("prompt_tokens_details")
    cached = 0
    if isinstance(details, dict):
        try:
            cached = max(0, int(details.get("cached_tokens") or 0))
        except (TypeError, ValueError):
            cached = 0
    cached = min(cached, prompt)
    cost = estimate_cost(model, prompt - cached, output, cache_read=cached)
    return Usage(
        input_tokens=prompt - cached,
        output_tokens=output,
        cache_read_input_tokens=cached,
        requests=1,
        cost_usd=cost,
    )
