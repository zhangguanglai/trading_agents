"""Offline tests for Langfuse/OTLP observability.

No test reaches the network: spans are exported to an in-memory exporter and
the degradation tests use an exporter that always raises.
"""

from __future__ import annotations

import uuid

import pytest

from tradingagents.observability import langfuse_tracing as tracing

pytest.importorskip("langchain_core")
pytest.importorskip("langgraph")

from langchain_core.callbacks import BaseCallbackHandler  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402
from opentelemetry.sdk.trace.export import SpanExporter  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

from tradingagents.observability.langfuse_callback import LangfuseCallbackHandler  # noqa: E402

_FAKE_TOKEN = "c2VjcmV0LXRva2Vu"  # base64 of a fake literal, not a real key
_ENV = {
    "AGENTTEAMS_OTEL_ENABLED": "true",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://agentteams-otel-collector:4318",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://agentteams-otel-collector:4318/v1/traces",
    "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
    "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Basic " + _FAKE_TOKEN,
    "OTEL_SERVICE_NAME": "agentteams-worker-tradingagents-research-dev",
    "AGENTTEAMS_OTEL_CAPTURE_CONTENT": "true",
}


@pytest.fixture(autouse=True)
def _reset_runtime():
    tracing.reset_tracing_runtime()
    yield
    tracing.reset_tracing_runtime()


class _FailingExporter(SpanExporter):
    def export(self, spans):
        raise RuntimeError("collector unreachable")

    def shutdown(self):
        return None


class _BrokenResponse:
    llm_output = {
        "token_usage": {
            "prompt_tokens": 120,
            "completion_tokens": 30,
            "total_tokens": 150,
        }
    }
    generations = []


def _enabled_config(monkeypatch):
    for key, value in _ENV.items():
        monkeypatch.setenv(key, value)
    config = tracing.resolve_config()
    assert config.enabled is True
    return config


def test_disabled_without_platform_opt_in(monkeypatch):
    monkeypatch.delenv("AGENTTEAMS_OTEL_ENABLED", raising=False)
    config = tracing.resolve_config()
    assert config.enabled is False
    assert tracing.get_runtime() is None
    assert tracing.build_callback_handler() == []


def test_grpc_protocol_degrades_instead_of_crashing(monkeypatch):
    for key, value in _ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")
    config = tracing.resolve_config()
    assert config.enabled is False


def test_config_does_not_repr_headers():
    config = tracing.resolve_config(_ENV)
    assert "Authorization" not in repr(config)
    assert "c2VjcmV0LXRva2Vu" not in repr(config)
    assert config.headers["Authorization"] == "Basic " + _FAKE_TOKEN


def test_redacts_credentials_from_content():
    secret_key = "sk" + "-lf-" + "abcdef123456"
    public_key = "pk" + "-lf-" + "zzzz"
    message = f"boom {secret_key} {public_key} Authorization=Basic abc"
    redacted = tracing.redact(message)
    assert secret_key not in redacted
    assert public_key not in redacted
    assert "Basic abc" not in redacted


def test_chain_generation_and_error_spans_use_langfuse_attributes(monkeypatch):
    config = _enabled_config(monkeypatch)
    exporter = InMemorySpanExporter()
    runtime = tracing.build_tracer(config, span_exporter=exporter)

    # The callback reads the API job id from the existing tracker ContextVar.
    class _Tracker:
        job_id = "job-abc123"
        horizon = "short"

    monkeypatch.setattr("tradingagents.observability.langfuse_callback._tracker", lambda: _Tracker())
    handler = LangfuseCallbackHandler(runtime)

    root_run = uuid.uuid4()
    node_run = uuid.uuid4()
    llm_run = uuid.uuid4()
    handler.on_chain_start(
        {"name": "LangGraph"},
        {"company_of_interest": "AAPL", "trade_date": "2026-12-08", "horizon": "short"},
        run_id=root_run,
        parent_run_id=None,
        metadata={},
    )
    handler.on_chain_start(
        {"name": "Bull Researcher"},
        {},
        run_id=node_run,
        parent_run_id=root_run,
        metadata={"langgraph_node": "Bull Researcher"},
    )
    handler.on_chat_model_start(
        {"kwargs": {"model": "gpt-4o-mini"}},
        [[object()]],
        run_id=llm_run,
        parent_run_id=node_run,
        metadata={"langgraph_node": "Bull Researcher", "ls_model_name": "gpt-4o-mini"},
    )
    handler.on_llm_end(_BrokenResponse(), run_id=llm_run)
    handler.on_chain_end({"final_trade_decision": "BUY"}, run_id=node_run)
    handler.on_chain_end({"final_trade_decision": "BUY"}, run_id=root_run)

    spans = {span.name: span for span in exporter.get_finished_spans()}
    assert "job-abc123" in spans
    assert "Bull Researcher" in spans
    assert "Bull Researcher · gpt-4o-mini" in spans

    root = spans["job-abc123"]
    assert root.attributes["langfuse.trace.name"] == "job-abc123"
    assert root.attributes["langfuse.session.id"] == "job-abc123"
    assert root.attributes["langfuse.trace.metadata.job_id"] == "job-abc123"
    assert root.attributes["langfuse.trace.metadata.symbol"] == "AAPL"
    assert root.attributes["langfuse.trace.metadata.window"] == "short"

    generation = spans["Bull Researcher · gpt-4o-mini"]
    assert generation.attributes["langfuse.observation.type"] == "generation"
    assert generation.attributes["langfuse.observation.model.name"] == "gpt-4o-mini"
    assert generation.attributes["tradingagents.model_tier"] == "quick"
    assert generation.attributes["langfuse.observation.usage_details.input"] == 120
    assert generation.attributes["langfuse.observation.usage_details.output"] == 30
    assert generation.attributes["langfuse.observation.usage_details.total"] == 150


def test_deep_model_tier_for_research_manager(monkeypatch):
    config = _enabled_config(monkeypatch)
    exporter = InMemorySpanExporter()
    runtime = tracing.build_tracer(config, span_exporter=exporter)
    monkeypatch.setattr("tradingagents.observability.langfuse_callback._tracker", lambda: None)
    handler = LangfuseCallbackHandler(runtime, trace_name="job-deep")

    root_run = uuid.uuid4()
    llm_run = uuid.uuid4()
    handler.on_chain_start({"name": "LangGraph"}, {}, run_id=root_run, parent_run_id=None, metadata={})
    handler.on_chat_model_start(
        {"kwargs": {"model": "gpt-4o"}},
        [[object()]],
        run_id=llm_run,
        parent_run_id=root_run,
        metadata={"langgraph_node": "Research Manager", "ls_model_name": "gpt-4o"},
    )
    handler.on_llm_end(_BrokenResponse(), run_id=llm_run)
    handler.on_chain_end({}, run_id=root_run)

    generation = [span for span in exporter.get_finished_spans() if span.name.startswith("Research Manager")][0]
    assert generation.attributes["tradingagents.model_tier"] == "deep"


def test_llm_error_is_recorded_without_leaking_secret(monkeypatch):
    config = _enabled_config(monkeypatch)
    exporter = InMemorySpanExporter()
    runtime = tracing.build_tracer(config, span_exporter=exporter)
    monkeypatch.setattr("tradingagents.observability.langfuse_callback._tracker", lambda: None)
    handler = LangfuseCallbackHandler(runtime, trace_name="job-error")

    root_run = uuid.uuid4()
    llm_run = uuid.uuid4()
    handler.on_chain_start({"name": "LangGraph"}, {}, run_id=root_run, parent_run_id=None, metadata={})
    handler.on_chat_model_start(
        {"kwargs": {"model": "gpt-4o-mini"}},
        [[object()]],
        run_id=llm_run,
        parent_run_id=root_run,
        metadata={"langgraph_node": "Trader"},
    )
    leaked_key = "sk" + "-lf-" + "supersecret"
    handler.on_llm_error(RuntimeError(f"401 {leaked_key}"), run_id=llm_run)
    handler.on_chain_error(RuntimeError("graph failed"), run_id=root_run)

    all_attributes = " ".join(str(dict(span.attributes)) for span in exporter.get_finished_spans())
    assert leaked_key not in all_attributes
    assert "langfuse.observation.level" in all_attributes


def test_graph_run_does_not_break_with_unreachable_exporter(monkeypatch):
    config = _enabled_config(monkeypatch)
    runtime = tracing.build_tracer(config, span_exporter=_FailingExporter())
    handler = LangfuseCallbackHandler(runtime, trace_name="job-offline")

    graph = StateGraph(dict)
    graph.add_node("Bull Researcher", lambda state: {"count": state.get("count", 0) + 1})
    graph.add_node("Risk Judge", lambda state: {"count": state["count"] + 1})
    graph.add_edge(START, "Bull Researcher")
    graph.add_edge("Bull Researcher", "Risk Judge")
    graph.add_edge("Risk Judge", END)
    compiled = graph.compile()

    result = compiled.invoke({"count": 0}, config={"callbacks": [handler]})
    handler.finish()
    assert result["count"] == 2


def test_tracing_handler_marker():
    class _Handler(BaseCallbackHandler):
        _tradingagents_tracing = True

    assert tracing.is_tracing_handler(_Handler()) is True
    assert tracing.is_tracing_handler(BaseCallbackHandler()) is False


def test_missing_endpoint_disables_tracing(monkeypatch):
    monkeypatch.setenv("AGENTTEAMS_OTEL_ENABLED", "true")
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    assert tracing.resolve_config().enabled is False
    assert tracing.build_callback_handler() == []


def test_sdk_initialization_failure_degrades_to_noop(monkeypatch):
    _enabled_config(monkeypatch)

    def _boom(config, span_exporter=None):
        raise ImportError("opentelemetry sdk missing")

    monkeypatch.setattr(tracing, "build_tracer", _boom)
    assert tracing.get_runtime() is None
    assert tracing.build_callback_handler() == []


def test_real_otlp_http_exporter_posts_to_configured_endpoint(monkeypatch):
    """End-to-end HTTP exporter check against a local fake collector."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    received = []

    class _Collector(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
            length = int(self.headers.get("Content-Length", "0"))
            received.append((self.path, self.headers.get("Content-Type"), self.rfile.read(length)))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            return None

    server = HTTPServer(("127.0.0.1", 0), _Collector)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        config = tracing.TracingConfig(
            enabled=True,
            endpoint=f"http://127.0.0.1:{server.server_address[1]}/v1/traces",
            protocol="http/protobuf",
            service_name="offline-test",
            capture_content=False,
            headers={},
            export_timeout_ms=2000,
        )
        runtime = tracing.build_tracer(config)
        handler = LangfuseCallbackHandler(runtime, trace_name="job-otlp")
        run_id = uuid.uuid4()
        handler.on_chain_start({"name": "LangGraph"}, {}, run_id=run_id, parent_run_id=None, metadata={})
        handler.on_chain_end({}, run_id=run_id)
        handler.finish()
        assert received, "the OTLP HTTP exporter never posted to the configured endpoint"
        path, content_type, body = received[0]
        assert path == "/v1/traces"
        assert content_type == "application/x-protobuf"
        assert body
    finally:
        server.shutdown()
        server.server_close()


def test_with_tracing_callbacks_is_noop_when_disabled(monkeypatch):
    monkeypatch.delenv("AGENTTEAMS_OTEL_ENABLED", raising=False)
    user_handler = object()
    assert tracing.with_tracing_callbacks([user_handler]) == [user_handler]


def test_with_tracing_callbacks_appends_without_duplicate(monkeypatch):
    _enabled_config(monkeypatch)

    class _MarkerHandler:
        _tradingagents_tracing = True

    marker = _MarkerHandler()
    assert tracing.with_tracing_callbacks([marker]) == [marker]

    merged = tracing.with_tracing_callbacks([object()])
    assert len(merged) == 2
    assert tracing.is_tracing_handler(merged[-1]) is True
