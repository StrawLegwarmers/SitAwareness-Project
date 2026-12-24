import pytest
import requests

import llm


def test_json_fences_are_stripped():
    assert llm._parse_json('```json\n{"narratives": []}\n```') == {"narratives": []}


@pytest.mark.parametrize("text", ['{"narratives": [', '[1, 2]', ''])
def test_bad_json_asks_for_a_smaller_call(text):
    with pytest.raises(llm.LLMError) as ex:
        llm._parse_json(text)
    assert ex.value.smaller


def test_cut_off_gemini_answer_is_reported(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    monkeypatch.setattr(llm, "_post_with_retries", lambda *a: {
        "candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": '{"narr'}]}}]})
    with pytest.raises(llm.LLMError) as ex:
        llm._gemini("s", "p", {}, "model")
    assert ex.value.smaller and "cut off" in str(ex.value)


def test_network_errors_are_retried_then_reported(monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise requests.ConnectionError("down")
    monkeypatch.setattr(llm.requests, "post", boom)
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    with pytest.raises(llm.LLMError, match="network error"):
        llm._post_with_retries("https://example.invalid", {"x-goog-api-key": "secret"}, {})
    assert len(calls) == len(llm.RETRY_WAITS) + 1


def test_error_messages_never_contain_the_key(monkeypatch):
    class R:
        status_code, headers, text = 400, {}, "bad request"

        def json(self):
            return {"error": {"message": "API key not valid"}}
    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: R())
    with pytest.raises(llm.LLMError) as ex:
        llm._post_with_retries("https://example.invalid", {"x-goog-api-key": "secret-123"}, {})
    assert "secret-123" not in str(ex.value)


def test_mock_can_pretend_to_be_cut_off(monkeypatch):
    monkeypatch.setenv("MOCK_MAX_GROUPS", "1")
    prompt = "### Group 1\n[1] A (x, en) | One\n### Group 2\n[2] B (x, en) | Two\n"
    with pytest.raises(llm.LLMError) as ex:
        llm._mock("", prompt, {}, "")
    assert ex.value.smaller


def test_error_messages_lose_project_identifiers():
    msg = ("Quota exceeded for quota metric 'Generate Content API requests per minute' of service "
           "'generativelanguage.googleapis.com' for consumer 'project_number:123456789012'. owner@example.com")
    out = llm.scrub(msg)
    assert "123456789012" not in out and "owner@example.com" not in out and "Quota exceeded" in out
    assert "AIza" not in llm.scrub("key AIza" + "x" * 35)


def test_an_overloaded_model_is_replaced_by_the_fallback(monkeypatch):
    """HTTP 503 ("high demand") was behind every failed AI call in December 2026: six of eight in one run."""
    monkeypatch.setattr(llm, "load_ai", lambda: {"provider": "gemini", "model": "main", "fallback_model": "spare"})
    monkeypatch.delenv("AI_PROVIDER", raising=False)
    asked = []

    def model(system, prompt, schema, name, waits=None):
        asked.append((name, waits))
        if name == "main":
            raise llm.LLMError("HTTP 503: high demand", busy=True)
        return {"narratives": []}
    monkeypatch.setitem(llm.PROVIDERS, "gemini", model)
    assert llm.ask_json("s", "p", {}) == {"narratives": []}
    assert asked == [("main", llm.FIRST_WAITS), ("spare", None)]


def test_an_answer_that_is_too_long_is_not_sent_to_the_fallback(monkeypatch):
    monkeypatch.setattr(llm, "load_ai", lambda: {"provider": "gemini", "model": "main", "fallback_model": "spare"})
    monkeypatch.delenv("AI_PROVIDER", raising=False)
    asked = []

    def model(system, prompt, schema, name, waits=None):
        asked.append(name)
        raise llm.LLMError("cut off", smaller=True)
    monkeypatch.setitem(llm.PROVIDERS, "gemini", model)
    with pytest.raises(llm.LLMError) as ex:
        llm.ask_json("s", "p", {})
    assert ex.value.smaller and asked == ["main"]              # splitting the call helps; another model doesn't


@pytest.mark.parametrize("status, busy", [(503, True), (429, True), (400, False)])
def test_only_a_busy_service_counts_as_busy(monkeypatch, status, busy):
    class R:
        status_code, headers, text = status, {}, ""

        def json(self):
            return {"error": {"message": "no"}}
    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: R())
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    with pytest.raises(llm.LLMError) as ex:
        llm._post_with_retries("https://example.invalid", {}, {})
    assert ex.value.busy is busy


def test_calls_side_by_side_are_counted_one_by_one(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.setattr(llm, "USAGE", tmp_path / "usage.json")
    monkeypatch.setattr(llm, "load_ai", lambda: {"limits": {"requests_per_day": 50, "share": 0.8}})
    llm._recent.clear()

    def one(_):
        try:
            llm._wait_for_room(1)
            return True
        except llm.LLMError:
            return False
    with ThreadPoolExecutor(max_workers=8) as pool:
        got = list(pool.map(one, range(60)))
    assert sum(got) == 40 and llm.usage_today() == 40          # 80% of 50, never one more
    llm._recent.clear()
