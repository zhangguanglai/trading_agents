"""Offline tests for v0.6.0 observability (OBS-1/2/3/5/6).

No test reaches a Langfuse instance: spans use InMemorySpanExporter and metrics
use InMemoryMetricReader.
"""

from __future__ import annotations

import json
import uuid

import pytest

pytest.importorskip("langchain_core")
pytest.importorskip("langgraph")

from langchain_core.language_models.fake_chat_models import FakeListChatModel  # noqa: E402
from opentelemetry.sdk.metrics.export import InMemoryMetricReader  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from api.database import Base, ReportDB  # noqa: E402
from api.job_runtime import AgentProgressTracker  # noqa: E402
from api.services import report_service  # noqa: E402
from api.services import vlm_service  # noqa: E402
from api.services.observability_alert_service import (  # noqa: E402
    SloMonitor,
    SloThresholds,
    build_alert_message,
    evaluate_slo,
    notify_alerts,
)
from api.services.vlm_position_parser import parse_position_image  # noqa: E402
from tradingagents.graph.intent_parser import parse_intent  # noqa: E402
from tradingagents.observability import calls as observability_calls  # noqa: E402
from tradingagents.observability import langfuse_tracing as tracing  # noqa: E402
from tradingagents.observability import metrics as observability_metrics  # noqa: E402
from tradingagents.observability.usage import LlmUsageCallbackHandler  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_runtime():
    tracing.reset_tracing_runtime()
    observability_metrics.reset_metrics_runtime()
    yield
    tracing.reset_tracing_runtime()
    observability_metrics.reset_metrics_runtime()


def _runtime_with_exporter():
    exporter = InMemorySpanExporter()
    config = tracing.TracingConfig(
        enabled=True,
        endpoint="http://offline-collector/v1/traces",
        protocol="http/protobuf",
        service_name="offline-test",
        capture_content=True,
        headers={},
        export_timeout_ms=2000,
    )
    return tracing.build_tracer(config, span_exporter=exporter), exporter


def _install_runtime(monkeypatch, runtime):
    monkeypatch.setattr(tracing, "get_runtime", lambda *args, **kwargs: runtime)
    monkeypatch.setattr(observability_calls, "get_runtime", lambda *args, **kwargs: runtime)


def test_intent_parser_span_hierarchy_and_trace_metadata(monkeypatch):
    runtime, exporter = _runtime_with_exporter()
    _install_runtime(monkeypatch, runtime)
    llm = FakeListChatModel(responses=['{"ticker": "600519.SH", "focus_areas": [], "specific_questions": []}'])

    parsed = parse_intent(
        "分析茅台短线",
        llm,
        trace_name="job-intent-1",
        metadata={"symbol": "600519.SH", "horizon": "short", "user_hash": "abc123"},
        model="fake-model",
    )
    assert parsed["ticker"] == "600519.SH"

    spans = {span.name: span for span in exporter.get_finished_spans()}
    assert "Intent Parser" in spans
    root = spans["Intent Parser"]
    assert root.attributes["langfuse.trace.name"] == "job-intent-1"
    assert root.attributes["langfuse.session.id"] == "job-intent-1"
    assert root.attributes["langfuse.trace.metadata.symbol"] == "600519.SH"
    assert root.attributes["langfuse.trace.metadata.horizon"] == "short"
    assert root.attributes["langfuse.trace.metadata.user_hash"] == "abc123"

    children = [span for span in exporter.get_finished_spans() if span.parent and span.parent.span_id == root.context.span_id]
    assert children, "LLM generation must nest under the Intent Parser span"
    assert children[0].attributes["langfuse.observation.type"] == "generation"


def test_structured_extraction_span(monkeypatch):
    runtime, exporter = _runtime_with_exporter()
    _install_runtime(monkeypatch, runtime)

    class _Client:
        def get_llm(self):
            return FakeListChatModel(
                responses=[
                    json.dumps(
                        {
                            "decision": "BUY",
                            "confidence": 70,
                            "target_price": 1800,
                            "stop_loss_price": 1600,
                            "risks": [],
                            "key_metrics": [],
                        }
                    )
                ]
            )

    monkeypatch.setattr("tradingagents.llm_clients.create_llm_client", lambda **kwargs: _Client())
    result = report_service.extract_structured_data(
        "决策：买入",
        config={"llm_provider": "openai", "quick_think_llm": "fake-model"},
        trace_name="job-extract-1",
        metadata={"symbol": "600519.SH"},
    )
    assert result is not None and result.decision == "BUY"
    names = [span.name for span in exporter.get_finished_spans()]
    assert "Structured Extraction" in names


def test_vlm_position_parser_span_hierarchy(monkeypatch):
    runtime, exporter = _runtime_with_exporter()
    _install_runtime(monkeypatch, runtime)
    monkeypatch.setenv("TA_VLM_API_KEY", "test-key")
    monkeypatch.setenv("TA_VLM_MODEL", "test-vlm")
    monkeypatch.setattr(
        vlm_service,
        "_call_openai_compatible",
        lambda *args, **kwargs: ("[]", {"input": 10, "output": 2, "total": 12}),
    )

    positions = parse_position_image(b"fake-image", "image/png", trace_name="job-vlm-1")
    assert positions == []

    spans = {span.name: span for span in exporter.get_finished_spans()}
    assert "VLM Position Parser" in spans
    assert "VLM · test-vlm" in spans
    parent = spans["VLM Position Parser"]
    child = spans["VLM · test-vlm"]
    assert child.parent.span_id == parent.context.span_id
    assert child.attributes["langfuse.observation.type"] == "generation"
    assert child.attributes["langfuse.observation.usage_details.total"] == 12
    assert child.attributes["langfuse.trace.metadata.job_id"] == "job-vlm-1"


def test_user_hash_and_email_redaction():
    from tradingagents.observability.langfuse_tracing import hash_identifier, redact

    digest = hash_identifier("User@Example.com")
    assert digest and "user@example.com" not in digest.lower()
    assert hash_identifier("User@Example.com") == hash_identifier("user@example.com")
    message = "user@example.com sk-abcdef123456 Authorization=Bearer token"
    redacted = redact(message)
    assert "user@example.com" not in redacted
    assert "sk-abcdef123456" not in redacted
    assert "Bearer token" not in redacted


def test_usage_handler_records_tokens_on_tracker():
    tracker = AgentProgressTracker([], "job-usage", symbol="600519.SH", user_hash="hash")
    handler = LlmUsageCallbackHandler(recorder=tracker)

    class _Response:
        llm_output = {"token_usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}}
        generations = []

    handler.on_chat_model_start(
        {"kwargs": {"model": "gpt-test"}}, [[object()]], run_id=uuid.uuid4(), metadata={}
    )
    run_id = uuid.uuid4()
    handler.on_chat_model_start({"kwargs": {"model": "gpt-test"}}, [[object()]], run_id=run_id, metadata={})
    handler.on_llm_end(_Response(), run_id=run_id)

    usage = tracker.llm_usage_snapshot()
    assert usage == {
        "input_tokens": 100,
        "output_tokens": 20,
        "total_tokens": 120,
        "models": ["gpt-test"],
    }


def test_create_report_persists_tokens_without_price_fields(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'reports.db'}")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()

    report = report_service.create_report(
        db=session,
        symbol="600519.SH",
        trade_date="2026-12-16",
        decision="BUY",
        result_data={"final_trade_decision": "BUY"},
        llm_usage={
            "input_tokens": 1000,
            "output_tokens": 200,
            "total_tokens": 1200,
            "models": ["gpt-test", "gpt-deep"],
        },
    )
    stored = session.query(ReportDB).filter(ReportDB.id == report.id).one()
    assert stored.input_tokens == 1000
    assert stored.output_tokens == 200
    assert stored.total_tokens == 1200
    assert stored.model_name == "gpt-test,gpt-deep"
    columns = {column.name for column in ReportDB.__table__.columns}
    assert {"input_tokens", "output_tokens", "total_tokens", "model_name"} <= columns
    # Analysis target/stop prices are legitimate; no model cost/price columns.
    assert not any("cost" in name or "token_price" in name or "unit_price" in name for name in columns)
    session.close()


def test_metrics_records_all_v05_instruments(monkeypatch):
    reader = InMemoryMetricReader()
    config = observability_metrics.MetricsConfig(
        enabled=True,
        endpoint="http://offline-collector/v1/metrics",
        protocol="http/protobuf",
        service_name="offline-test",
        headers={},
    )
    handle = observability_metrics.build_metrics(config, metric_reader=reader)
    monkeypatch.setattr(observability_metrics, "get_metrics", lambda *args, **kwargs: handle)
    observability_metrics.set_executor_queue_depth_source(lambda: 7)

    observability_metrics.record_analysis("completed", 12.5, symbol="600519.SH")
    observability_metrics.record_llm_usage(
        "gpt-test", {"input": 10, "output": 2, "total": 12}, symbol="600519.SH"
    )
    observability_metrics.record_provider_call("akshare", "hit", symbol="600519.SH")

    data = reader.get_metrics_data()
    collected = {}
    for resource_metrics in data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                collected[metric.name] = metric

    assert {"analysis_total", "analysis_duration_seconds", "llm_tokens_total", "provider_call_total"} <= set(
        collected
    )
    assert "executor_queue_depth" in collected
    gauge_points = collected["executor_queue_depth"].data.data_points
    assert gauge_points and gauge_points[0].value == 7

    token_points = collected["llm_tokens_total"].data.data_points
    assert any(point.attributes.get("model") == "gpt-test" for point in token_points)
    observability_metrics.set_executor_queue_depth_source(None)


def test_slo_success_rate_alert():
    monitor = SloMonitor(SloThresholds(min_samples=10, cooldown_seconds=0))
    for _ in range(18):
        monitor.record_job("completed")
    for _ in range(2):
        monitor.record_job("failed")
    alerts = evaluate_slo(monitor, job_id="job-slo-1")
    assert [alert["kind"] for alert in alerts] == ["success_rate"]
    assert alerts[0]["job_id"] == "job-slo-1"


def test_slo_overtime_spike_alert():
    monitor = SloMonitor(
        SloThresholds(
            min_samples=10_000,
            overtime_window_seconds=300,
            overtime_min_count=3,
            overtime_spike_multiplier=2.0,
            cooldown_seconds=0,
        )
    )
    import time

    now = time.time()
    monitor.record_overtime(now=now - 400)
    for offset in (200, 150, 100):
        monitor.record_overtime(now=now - offset)
    alerts = evaluate_slo(monitor, now=now, job_id="job-slo-2")
    assert [alert["kind"] for alert in alerts] == ["job_overtime"]


def test_slo_healthz_alert_and_message_contains_trace_link(monkeypatch):
    monkeypatch.setenv(
        "TA_LANGFUSE_TRACE_URL_TEMPLATE", "http://<langfuse-host>/trace/{job_id}"
    )
    monitor = SloMonitor(SloThresholds(min_samples=10_000, cooldown_seconds=0))
    alerts = evaluate_slo(
        monitor,
        healthz_status=503,
        healthz_payload={"executor_queued": 99},
        job_id="job-slo-3",
    )
    assert [alert["kind"] for alert in alerts] == ["healthz_503"]
    message = build_alert_message(alerts[0])
    assert "job-slo-3" in message
    assert "http://<langfuse-host>/trace/job-slo-3" in message


def test_notify_alerts_dry_run_does_not_touch_network():
    alerts = [{"kind": "healthz_503", "severity": "critical", "job_id": "job-dry", "detail": "503"}]
    delivered = notify_alerts(alerts, dry_run=True)
    assert delivered[0]["delivery"] == {"wecom": "dry-run", "email": "dry-run"}
    assert "job-dry" in delivered[0]["message"]


def test_trace_metadata_includes_model_tier(monkeypatch):
    from tradingagents.observability.langfuse_callback import LangfuseCallbackHandler

    runtime, exporter = _runtime_with_exporter()
    _install_runtime(monkeypatch, runtime)
    monkeypatch.setattr("tradingagents.observability.langfuse_callback._tracker", lambda: None)
    handler = LangfuseCallbackHandler(runtime, trace_name="job-tier")

    root_run = uuid.uuid4()
    llm_run = uuid.uuid4()
    handler.on_chain_start({"name": "LangGraph"}, {}, run_id=root_run, parent_run_id=None, metadata={})
    handler.on_chat_model_start(
        {"kwargs": {"model": "deep-model"}},
        [[object()]],
        run_id=llm_run,
        parent_run_id=root_run,
        metadata={"langgraph_node": "Risk Judge"},
    )
    handler.on_llm_end(type("_R", (), {"llm_output": {}, "generations": []})(), run_id=llm_run)
    handler.on_chain_end({}, run_id=root_run)

    root = next(span for span in exporter.get_finished_spans() if span.name == "job-tier")
    assert root.attributes["langfuse.trace.metadata.model_tier"] == "deep"
    assert root.attributes["tradingagents.trace.model_tiers"] == "deep"


def test_readyz_reports_tracing_off_without_otlp(monkeypatch):
    from unittest.mock import MagicMock

    import api.main  # noqa: F401 - importing first avoids the app router cycle
    from api.routers.misc import readyz

    for name in (
        "AGENTTEAMS_OTEL_ENABLED",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "REDIS_URL",
        "TA_REQUIRE_SCHEDULER",
    ):
        monkeypatch.delenv(name, raising=False)

    payload = json.loads(readyz(MagicMock()).body)
    assert payload["checks"]["observability"]["tracing"] == "off"
    assert payload["checks"]["observability"]["metrics"] == "off"
    assert payload["checks"]["observability"]["status"] == "ok"
