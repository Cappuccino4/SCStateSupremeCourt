"""Tests for the OpenAI-compatible summarizer. HTTP is mocked; no API key is used."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
import requests
import responses

from src.config import DEFAULT_LLM_BASE_URL, Settings
from src.llm_summarizer import OpenAICompatibleSummarizer, chat_completions_url
from src.main import EXIT_OK, Services, main
from src.net import PoliteSession
from src.send import ButtondownClient
from src.summarize import SYSTEM_PROMPT, FatalAPIError, SummaryCache
from tests.conftest import fixture_bytes
from tests.test_summarize import fleming, header_28355, nettles, payload, prep

URL = chat_completions_url(DEFAULT_LLM_BASE_URL)
KEY = "gemini-test-not-a-real-key"


def settings(**overrides) -> Settings:
    values = {"llm_api_key": KEY, "llm_min_interval_seconds": 0.0, "llm_model": "gemini-3.8-flash"}
    values.update(overrides)
    return Settings(**values)


def completion(data: dict | None = None, *, text: str | None = None, model: str = "gemini-3.8-flash") -> dict:
    content = text if text is not None else json.dumps(data or payload())
    return {
        "model": model,
        "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 1200, "completion_tokens": 300, "prompt_tokens_details": {"cached_tokens": 0}},
    }


class Clock:
    """A clock that advances only when the summarizer sleeps, so pacing is exact."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def summarizer(settings: Settings, *, cache=None, clock: Clock | None = None) -> OpenAICompatibleSummarizer:
    clock = clock or Clock()
    return OpenAICompatibleSummarizer(settings, cache=cache, sleep=clock.sleep, clock=clock)


def run_one(client: OpenAICompatibleSummarizer, item=None):
    return client.summarize(item or fleming(), prep("The court reversed."), header_28355())


# --------------------------------------------------------------------------- requests


def test_success_sends_the_prompt_schema_and_overrides_known_facts():
    with responses.RequestsMock() as rsps:
        rsps.post(URL, json=completion())
        result = run_one(summarizer(settings()))
        sent = rsps.calls[0].request
        raw = sent.body.decode() if isinstance(sent.body, bytes) else sent.body
        body = json.loads(raw)
        assert sent.headers["Authorization"] == f"Bearer {KEY}"
        assert KEY not in raw
    assert result.ok
    assert result.summary is not None
    assert result.summary.case_name == "Reid Fleming v. LG Chem Ltd."  # the model's copy is replaced
    assert result.summary.opinion_number == "28355"
    assert result.summary.author == "Justice Hill"
    assert result.summary.court == "Supreme Court"
    assert result.summary.date == "November 12, 2026"
    assert result.model == "gemini-3.8-flash"
    assert result.usage.input_tokens == 1200 and result.usage.output_tokens == 300
    assert result.usage.cost_usd == 0.0
    assert body["model"] == "gemini-3.8-flash"
    assert body["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert "Reid Fleming v. LG Chem Ltd." in body["messages"][1]["content"]
    assert "<opinion_text>" in body["messages"][1]["content"]
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"]["required"]
    assert body["reasoning_effort"] == "low"
    assert "temperature" not in body and "top_p" not in body


def test_json_schema_rejection_falls_back_to_json_mode_for_the_rest_of_the_run():
    fenced = "```json\n" + json.dumps(payload()) + "\n```"
    with responses.RequestsMock() as rsps:
        rsps.post(URL, json={"error": {"message": "response_format json_schema is not supported"}}, status=400)
        rsps.post(URL, json=completion(text=fenced))
        rsps.post(URL, json=completion())
        client = summarizer(settings())
        first = run_one(client)
        second = client.summarize(nettles(), prep("Per curiam."), None)
        formats = [json.loads(call.request.body)["response_format"] for call in rsps.calls]
    assert first.ok and second.ok
    assert formats[0]["type"] == "json_schema"
    assert formats[1:] == [{"type": "json_object"}, {"type": "json_object"}]


def test_max_tokens_rejection_switches_to_max_completion_tokens():
    with responses.RequestsMock() as rsps:
        rsps.post(URL, json={"error": {"message": "Unknown parameter: 'max_tokens'."}}, status=400)
        rsps.post(URL, json=completion())
        result = run_one(summarizer(settings()))
        fields = [set(json.loads(call.request.body)) for call in rsps.calls]
    assert result.ok
    assert "max_tokens" in fields[0] and "max_completion_tokens" not in fields[0]
    assert "max_completion_tokens" in fields[1] and "max_tokens" not in fields[1]


def test_invalid_json_is_retried_once_and_then_kept():
    with responses.RequestsMock() as rsps:
        rsps.post(URL, json=completion(text="not json"))
        rsps.post(URL, json=completion())
        result = run_one(summarizer(settings()))
    assert result.ok and result.usage.requests == 2


def test_invalid_json_twice_fails_the_item_and_does_not_stop_the_run():
    with responses.RequestsMock() as rsps:
        rsps.post(URL, json=completion(text="nope"))
        rsps.post(URL, json=completion(text="still nope"))
        result = run_one(summarizer(settings()))
        assert len(rsps.calls) == 2
    assert not result.ok
    assert result.error == "the AI response was not valid"


def test_a_rate_limit_is_retried_with_retry_after_then_succeeds():
    clock = Clock()
    with responses.RequestsMock() as rsps:
        rsps.post(URL, json={"error": {"message": "Resource exhausted"}}, status=429, headers={"Retry-After": "3"})
        rsps.post(URL, json=completion())
        result = run_one(summarizer(settings(), clock=clock))
    assert result.ok
    assert clock.slept == [3.0]


def test_a_persistent_rate_limit_stops_the_run_without_printing_the_key():
    clock = Clock()
    with responses.RequestsMock() as rsps:
        rsps.post(URL, json={"error": {"message": f"quota for {KEY}"}}, status=429)
        with pytest.raises(FatalAPIError, match="rate limit") as info:
            run_one(summarizer(settings(), clock=clock))
        assert len(rsps.calls) == 5  # the first try plus four retries
    assert info.value.status == 429
    assert "free tier" in str(info.value)
    assert KEY not in str(info.value)
    assert clock.slept == [5.0, 15.0, 30.0, 60.0]


def test_a_long_retry_after_stops_the_run_immediately():
    with responses.RequestsMock() as rsps:
        rsps.post(URL, status=429, headers={"Retry-After": "3600"}, json={"error": {"message": "daily quota"}})
        with pytest.raises(FatalAPIError, match="3600"):
            run_one(summarizer(settings()))
        assert len(rsps.calls) == 1


def test_missing_key_fails_before_any_request():
    with responses.RequestsMock() as rsps:
        with pytest.raises(FatalAPIError, match="LLM_API_KEY is not set") as info:
            run_one(summarizer(settings(llm_api_key=None)))
    assert not rsps.calls
    assert "aistudio.google.com/apikey" in str(info.value)


def test_rejected_key_names_the_secret_and_hides_the_value(caplog):
    caplog.set_level(logging.INFO, logger="src.llm_summarizer")
    with responses.RequestsMock() as rsps:
        rsps.post(URL, status=401, json={"error": {"message": f"API key {KEY} is not valid"}})
        with pytest.raises(FatalAPIError, match="LLM_API_KEY") as info:
            run_one(summarizer(settings()))
    assert info.value.status == 401
    assert KEY not in str(info.value)
    assert KEY not in caplog.text


def test_unknown_model_is_fatal():
    with responses.RequestsMock() as rsps:
        rsps.post(URL, status=404, json={"error": {"message": "model not found"}})
        with pytest.raises(FatalAPIError, match="gemini-3.8-flash") as info:
            run_one(summarizer(settings()))
    assert "LLM_MODEL" in str(info.value)


def test_requests_are_paced():
    clock = Clock()
    with responses.RequestsMock() as rsps:
        rsps.post(URL, json=completion())
        rsps.post(URL, json=completion())
        client = summarizer(settings(llm_min_interval_seconds=6.0), clock=clock)
        assert run_one(client).ok
        assert client.summarize(nettles(), prep("Order."), None).ok
    assert clock.slept == [6.0]


def test_a_cached_summary_makes_no_request(tmp_path):
    cache = SummaryCache(tmp_path, "gemini-3.8-flash", "low")
    with responses.RequestsMock() as rsps:
        rsps.post(URL, json=completion())
        first = run_one(summarizer(settings(), cache=cache))
        again = run_one(summarizer(settings(), cache=cache))
        assert len(rsps.calls) == 1
    assert first.ok and not first.from_cache
    assert again.ok and again.from_cache
    assert again.summary is not None and again.summary.case_name == "Reid Fleming v. LG Chem Ltd."


def test_server_error_is_retried_with_backoff_inside_one_item_attempt():
    clock = Clock()
    with responses.RequestsMock() as rsps:
        rsps.post(URL, status=503, json={"error": {"message": "This model is currently experiencing high demand"}})
        result = run_one(summarizer(settings(llm_fallback_model=""), clock=clock))
        assert len(rsps.calls) == 5  # the try plus four waits; not a second opinion attempt
    assert not result.ok and result.error == "the AI service was unavailable"
    assert clock.slept == [5.0, 15.0, 30.0, 60.0]


def test_a_timeout_is_retried_with_backoff_then_succeeds():
    clock = Clock()
    seen = {"n": 0}

    def answer(request):
        seen["n"] += 1
        if seen["n"] == 1:
            raise requests.ReadTimeout("read timed out")
        return (200, {}, json.dumps(completion()))

    with responses.RequestsMock() as rsps:
        rsps.add_callback(responses.POST, URL, callback=answer, content_type="application/json")
        result = run_one(summarizer(settings(llm_fallback_model=""), clock=clock))
    assert result.ok
    assert clock.slept == [5.0]


def test_fallback_model_is_tried_after_the_primary_retries_are_exhausted():
    seen = {"n": 0}

    def answer(request):
        seen["n"] += 1
        model = json.loads(request.body)["model"]
        if seen["n"] <= 5:
            assert model == "gemini-3.8-flash"
            return (503, {}, json.dumps({"error": {"message": "high demand"}}))
        assert model == "gemini-3.5-flash-lite"
        return (200, {}, json.dumps(completion(model="gemini-3.5-flash-lite")))

    with responses.RequestsMock() as rsps:
        rsps.add_callback(responses.POST, URL, callback=answer, content_type="application/json")
        result = run_one(summarizer(settings(llm_fallback_model="gemini-3.5-flash-lite")))
    assert result.ok and result.model == "gemini-3.5-flash-lite"
    assert seen["n"] == 6


# --------------------------------------------------------------------------- dry run through the pipeline


def test_mocked_dry_run_summarizes_three_opinions_end_to_end(tmp_path, monkeypatch):
    """The real pipeline, with CourtListener, the PDFs, and Gemini all mocked."""
    from src import main as main_mod
    from tests import test_main as tm

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_API_KEY", KEY)
    monkeypatch.setenv("LLM_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("REQUEST_DELAY_SECONDS", "0")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh_output.txt"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "gh_summary.md"))
    monkeypatch.setattr(main_mod, "setup_logging", lambda level="INFO": None)

    bodies: list[dict] = []

    def chat(request):
        body = json.loads(request.body)
        bodies.append(body)
        user = body["messages"][1]["content"]
        if "Gary Moore" in user:
            case = "Gary Moore v. State"
        elif "Nettles" in user:
            case = "In the Matter of Louis David Nettles"
        else:
            case = "Reid Fleming v. LG Chem Ltd."
        reply = completion(payload(case_name=case))
        return (200, {}, json.dumps(reply))

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        atom = "application/atom+xml; charset=utf-8"
        rsps.get(tm.SC_FEED, body=fixture_bytes("courtlistener/feed_sc.xml"), content_type=atom)
        rsps.get(tm.COA_FEED, body=fixture_bytes("courtlistener/feed_scctapp.xml"), content_type=atom)
        rsps.get(tm.NETTLES_PDF, body=tm.opinion_pdf("sc_28354"), content_type="application/pdf")
        rsps.get(tm.FLEMING_PDF, body=tm.opinion_pdf("sc_28355"), content_type="application/pdf")
        rsps.get(tm.MOORE_PDF, body=tm.opinion_pdf("coa_6170"), content_type="application/pdf")
        rsps.add_callback(responses.POST, URL, callback=chat, content_type="application/json")
        code = main(
            ["--dry-run", "--today", "2026-11-16"],
            services=Services(
                make_session=lambda s: PoliteSession("SC-Advance-Sheet-Digest/test", min_interval=0, max_retries=0),
                make_buttondown=lambda s: ButtondownClient(None, "test", sleep=lambda _: None),
            ),
        )

    assert code == EXIT_OK
    assert len(bodies) == 3
    assert all(body["model"] == "gemini-3.8-flash" for body in bodies)
    assert all(body["response_format"]["type"] == "json_schema" for body in bodies)
    assert all(body["messages"][0]["content"] == SYSTEM_PROMPT for body in bodies)
    digest = json.loads((tmp_path / "output" / "digest.json").read_text(encoding="utf-8"))
    assert digest["model"] == "gemini-3.8-flash"
    assert [item["key"] for item in digest["items"]] == ["SC:28354", "SC:28355", "COA:6170"]
    assert all(item["status"] == "summarized" for item in digest["items"])
    markdown = (tmp_path / "output" / "digest.md").read_text(encoding="utf-8")
    assert "an AI model (gemini-3.8-flash)" in markdown
    assert "claude" not in markdown.lower()
    assert not (tmp_path / "data" / "processed.json").exists()
    assert KEY not in markdown
    assert not Path("data/processed.json").exists()
