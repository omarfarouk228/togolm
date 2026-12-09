"""
Unit tests for rag.generation.llm — the Gemini chat model factory.

No real API calls: ChatGoogleGenerativeAI accepts any string as an API key at
construction time (it's only validated on the first real request), so these
tests just inspect the constructed Runnable's configuration.
"""

from langchain_core.runnables.fallbacks import RunnableWithFallbacks
from langchain_google_genai import ChatGoogleGenerativeAI

from rag.generation.llm import (
    DEFAULT_FALLBACK_MODEL,
    DEFAULT_MODEL,
    get_chat_model,
    get_chat_model_with_fallback,
    has_distinct_fallback_model,
)


class TestGetChatModel:
    def test_defaults_to_default_model(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "AQ.fake-key")
        monkeypatch.delenv("GEMINI_MODEL", raising=False)
        model = get_chat_model(max_output_tokens=100)
        assert model.model == DEFAULT_MODEL

    def test_reads_model_from_env(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "AQ.fake-key")
        monkeypatch.setenv("GEMINI_MODEL", "gemini-2.0-flash")
        model = get_chat_model(max_output_tokens=100)
        assert model.model == "gemini-2.0-flash"

    def test_use_fallback_model_defaults_to_default_fallback(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "AQ.fake-key")
        monkeypatch.delenv("GEMINI_FALLBACK_MODEL", raising=False)
        model = get_chat_model(max_output_tokens=100, use_fallback_model=True)
        assert model.model == DEFAULT_FALLBACK_MODEL

    def test_use_fallback_model_reads_env(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "AQ.fake-key")
        monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "gemini-3-pro-preview")
        model = get_chat_model(max_output_tokens=100, use_fallback_model=True)
        assert model.model == "gemini-3-pro-preview"

    def test_thinking_disabled_by_default(self, monkeypatch):
        monkeypatch.setenv("GEMINI_MODEL", "gemini-2.0-flash")
        # Regression: Gemini 2.5 defaults to *dynamic* (unbounded) thinking when
        # thinking_budget is left unset, not thinking=off. Left unset, thinking
        # tokens draw from the same max_output_tokens ceiling as the visible
        # answer and can silently truncate it for context-heavy requests. Every
        # answer-generation call site in this codebase relies on the default
        # (none pass thinking_budget), so the factory must send 0 explicitly.
        monkeypatch.setenv("GEMINI_API_KEY", "AQ.fake-key")
        model = get_chat_model(max_output_tokens=100)
        assert model.thinking_budget == 0

    def test_thinking_enabled_when_budget_requested(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "AQ.fake-key")
        monkeypatch.setenv("GEMINI_MODEL", "gemini-2.0-flash")
        model = get_chat_model(max_output_tokens=100, thinking_budget=500)
        assert model.thinking_budget == 500
        assert model.include_thoughts is True


class TestHasDistinctFallbackModel:
    def test_true_by_default(self, monkeypatch):
        monkeypatch.delenv("GEMINI_MODEL", raising=False)
        monkeypatch.delenv("GEMINI_FALLBACK_MODEL", raising=False)
        assert has_distinct_fallback_model() is True

    def test_false_when_explicitly_equal(self, monkeypatch):
        monkeypatch.setenv("GEMINI_MODEL", "gemini-2.0-flash")
        monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "gemini-2.0-flash")
        assert has_distinct_fallback_model() is False


class TestGetChatModelWithFallback:
    def test_wraps_primary_and_fallback_models(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "AQ.fake-key")
        monkeypatch.delenv("GEMINI_MODEL", raising=False)
        monkeypatch.delenv("GEMINI_FALLBACK_MODEL", raising=False)
        runnable = get_chat_model_with_fallback(max_output_tokens=100)
        assert isinstance(runnable, RunnableWithFallbacks)
        assert runnable.runnable.model == DEFAULT_MODEL
        assert [f.model for f in runnable.fallbacks] == [DEFAULT_FALLBACK_MODEL]

    def test_skips_fallback_wrapping_when_models_identical(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "AQ.fake-key")
        monkeypatch.setenv("GEMINI_MODEL", "gemini-2.0-flash")
        monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "gemini-2.0-flash")
        model = get_chat_model_with_fallback(max_output_tokens=100)
        assert isinstance(model.bound, ChatGoogleGenerativeAI)  # wrapped by watch_primary
        assert not isinstance(model, RunnableWithFallbacks)


class TestModelGenerations:
    def test_retired_model_in_the_environment_is_replaced(self, monkeypatch):
        # Regression 2026-10-10: GEMINI_MODEL=gemini-2.5-flash started failing
        # with 404 "no longer available to new users".
        monkeypatch.setenv("GEMINI_API_KEY", "AQ.fake-key")
        monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
        assert get_chat_model(max_output_tokens=100).model == "gemini-3.8-flash"

    def test_defaults_are_current_models(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "AQ.fake-key")
        monkeypatch.delenv("GEMINI_MODEL", raising=False)
        monkeypatch.delenv("GEMINI_FALLBACK_MODEL", raising=False)
        assert get_chat_model(max_output_tokens=100).model == "gemini-3.8-flash"
        assert (
            get_chat_model(max_output_tokens=100, use_fallback_model=True).model
            == "gemini-3.5-flash"
        )

    def test_thinking_off_is_a_zero_budget_on_every_generation(self):
        from rag.generation.llm import thinking_settings

        # gemini-3.8-flash rejects thinking_level "minimal" with a 400.
        assert thinking_settings("gemini-3.8-flash") == {"thinking_budget": 0}
        assert (
            thinking_settings("gemini-3.8-flash", 500)["thinking_config"]["thinking_level"] == "LOW"
        )
        assert (
            thinking_settings("gemini-3.8-flash", 500)["thinking_config"]["include_thoughts"]
            is True
        )
        assert thinking_settings("gemini-2.0-flash") == {"thinking_budget": 0}


class TestPrimaryFastFailover:
    """Prod 2026-12-09: gemini-3.8-flash hung ~58 s (504) while the fallback answered in <1 s."""

    def _env(self, monkeypatch):
        from rag.generation import llm

        monkeypatch.setenv("GEMINI_API_KEY", "AQ.fake-key")
        monkeypatch.setenv("GEMINI_MODEL", "gemini-3.8-flash")
        monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "gemini-3-flash-preview")
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        llm.reset_primary_cooldown()
        return llm

    def test_primary_fails_fast_and_fallback_keeps_retry(self, monkeypatch):
        llm = self._env(monkeypatch)
        primary = get_chat_model(max_output_tokens=100)
        streaming_primary = get_chat_model(max_output_tokens=100, streaming=True)
        fallback = get_chat_model(max_output_tokens=100, use_fallback_model=True)
        assert primary.max_retries == 0
        assert primary.timeout == llm.PRIMARY_TIMEOUT_S
        assert streaming_primary.timeout == llm.PRIMARY_STREAM_TIMEOUT_S
        assert fallback.max_retries == 1
        assert fallback.timeout == llm.FALLBACK_TIMEOUT_S
        assert llm.PRIMARY_TIMEOUT_S < 25  # the showcase's stall timeout

    def _run(self, error: str):
        from types import SimpleNamespace

        from rag.generation import llm

        llm._on_primary_error(SimpleNamespace(error=error))

    def test_outage_benches_the_primary(self, monkeypatch):
        llm = self._env(monkeypatch)
        self._run("504 DEADLINE_EXCEEDED. Deadline expired before operation could complete.")
        assert llm.primary_in_cooldown()
        chain = get_chat_model_with_fallback(max_output_tokens=100)
        assert isinstance(chain, ChatGoogleGenerativeAI)
        assert chain.model == "gemini-3-flash-preview"
        llm.reset_primary_cooldown()

    def test_bad_request_does_not_bench_the_primary(self, monkeypatch):
        llm = self._env(monkeypatch)
        self._run("OutputParserException: Invalid json output")
        assert not llm.primary_in_cooldown()

    def test_cooldown_expires(self, monkeypatch):
        llm = self._env(monkeypatch)
        monkeypatch.setattr(llm, "PRIMARY_COOLDOWN_S", -1)
        self._run("503 UNAVAILABLE high demand")
        assert not llm.primary_in_cooldown()

    def test_no_bench_without_a_distinct_fallback(self, monkeypatch):
        llm = self._env(monkeypatch)
        monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash")
        self._run("429 RESOURCE_EXHAUSTED")
        assert llm.use_primary_model()
        llm.reset_primary_cooldown()

    def test_primary_failure_through_the_chain_benches_it(self, monkeypatch):
        """End to end: a primary timeout inside with_fallbacks triggers the listener."""
        from langchain_core.runnables import RunnableLambda

        llm = self._env(monkeypatch)

        def boom(_):
            raise TimeoutError("504 DEADLINE_EXCEEDED")

        chain = llm.watch_primary(RunnableLambda(boom)).with_fallbacks(
            [RunnableLambda(lambda _: "ok")]
        )
        assert chain.invoke("q") == "ok"
        assert llm.primary_in_cooldown()
        llm.reset_primary_cooldown()

    def test_router_skips_benched_primary(self, monkeypatch):
        from langchain_core.runnables import RunnableLambda

        from rag.generation import chains

        llm = self._env(monkeypatch)
        self._run("504 DEADLINE_EXCEEDED")
        built: list[bool] = []

        class FakeModel:
            def __init__(self, fallback: bool):
                self.fallback = fallback

            def with_structured_output(self, _schema):
                intent = "off_topic" if self.fallback else "on_topic"
                return RunnableLambda(lambda _: chains.QueryRoute(intent=intent))

        def fake_get_chat_model(**kwargs):
            fallback = kwargs.get("use_fallback_model", False)
            built.append(fallback)
            return FakeModel(fallback)

        monkeypatch.setattr(chains, "get_chat_model", fake_get_chat_model)
        # Only the fallback model is built and asked while the primary is benched.
        assert chains.route_query("passeport au Togo") == "off_topic"
        assert built == [True]
        llm.reset_primary_cooldown()
