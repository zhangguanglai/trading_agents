"""OTLP metrics exported through the same collector as traces.

Metrics are opt-in via ``AGENTTEAMS_OTEL_ENABLED`` and never introduce a
Prometheus dependency or ``/metrics`` endpoint.  A missing/unreachable
collector degrades to no-op and must not affect an analysis run.
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional

logger = logging.getLogger(__name__)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SUPPORTED_PROTOCOLS = frozenset({"http/protobuf"})
_DEFAULT_EXPORT_INTERVAL_MS = 15_000
_DEFAULT_EXPORT_TIMEOUT_MS = 5_000
_MIN_EXPORT_INTERVAL_MS = 1_000
_MAX_EXPORT_INTERVAL_MS = 300_000


def _as_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in _TRUTHY


def _parse_int(raw: Optional[str], default: int, minimum: int, maximum: int) -> int:
    if not raw:
        return default
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def _parse_headers(raw: Optional[str]) -> Dict[str, str]:
    if not raw:
        return {}
    from urllib.parse import unquote

    headers: Dict[str, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item or "=" not in item:
            continue
        key, _, value = item.partition("=")
        if key.strip():
            headers[key.strip()] = unquote(value.strip())
    return headers


@dataclass(repr=False)
class MetricsConfig:
    enabled: bool
    endpoint: str
    protocol: str
    service_name: str
    headers: Dict[str, str] = field(default_factory=dict, repr=False)
    export_interval_ms: int = _DEFAULT_EXPORT_INTERVAL_MS
    export_timeout_ms: int = _DEFAULT_EXPORT_TIMEOUT_MS

    def __repr__(self) -> str:
        return (
            "MetricsConfig("
            f"enabled={self.enabled!r}, endpoint={self.endpoint!r}, protocol={self.protocol!r}, "
            f"service_name={self.service_name!r}, headers=<{len(self.headers)} header(s) hidden>, "
            f"export_interval_ms={self.export_interval_ms!r}, export_timeout_ms={self.export_timeout_ms!r})"
        )


def resolve_metrics_config(environ: Optional[Mapping[str, str]] = None) -> MetricsConfig:
    """Resolve the OTLP metrics endpoint from standard OTEL variables."""
    env = os.environ if environ is None else environ
    requested = _as_bool(env.get("AGENTTEAMS_OTEL_ENABLED"), default=False)
    sdk_disabled = _as_bool(env.get("OTEL_SDK_DISABLED"), default=False)
    protocol = (env.get("OTEL_EXPORTER_OTLP_PROTOCOL") or "http/protobuf").strip().lower()

    endpoint = (env.get("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT") or "").strip()
    if not endpoint:
        generic = (env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip()
        if generic:
            endpoint = generic.rstrip("/") + "/v1/metrics"

    headers_raw = env.get("OTEL_EXPORTER_OTLP_METRICS_HEADERS") or env.get("OTEL_EXPORTER_OTLP_HEADERS")
    enabled = requested and not sdk_disabled and bool(endpoint) and protocol in _SUPPORTED_PROTOCOLS
    return MetricsConfig(
        enabled=enabled,
        endpoint=endpoint,
        protocol=protocol,
        service_name=(env.get("OTEL_SERVICE_NAME") or "tradingagents").strip() or "tradingagents",
        headers=_parse_headers(headers_raw),
        export_interval_ms=_parse_int(
            env.get("TA_OBSERVABILITY_METRICS_INTERVAL_MS"),
            _DEFAULT_EXPORT_INTERVAL_MS,
            _MIN_EXPORT_INTERVAL_MS,
            _MAX_EXPORT_INTERVAL_MS,
        ),
        export_timeout_ms=_parse_int(
            env.get("TA_OBSERVABILITY_EXPORT_TIMEOUT_MS"),
            _DEFAULT_EXPORT_TIMEOUT_MS,
            100,
            60_000,
        ),
    )


_QUEUE_DEPTH_SOURCE: Optional[Callable[[], int]] = None
_QUEUE_DEPTH_LOCK = threading.Lock()


def set_executor_queue_depth_source(source: Optional[Callable[[], int]]) -> None:
    """Register a callback returning the executor queue depth for the gauge."""
    global _QUEUE_DEPTH_SOURCE
    with _QUEUE_DEPTH_LOCK:
        _QUEUE_DEPTH_SOURCE = source


def _read_queue_depth(_options: Any) -> list:
    with _QUEUE_DEPTH_LOCK:
        source = _QUEUE_DEPTH_SOURCE
    if source is None:
        return []
    try:
        from opentelemetry.metrics import Observation

        return [Observation(int(source()))]
    except Exception:  # pragma: no cover - defensive
        return []


@dataclass
class MetricsHandle:
    provider: Any
    meter: Any
    config: MetricsConfig
    instruments: Dict[str, Any] = field(default_factory=dict)
    reader: Any = None

    def force_flush(self) -> None:
        try:
            self.provider.force_flush(timeout_millis=self.config.export_timeout_ms)
        except Exception as exc:  # pragma: no cover - depends on network/SDK state
            logger.warning("TradingAgents metrics flush skipped: %s", type(exc).__name__)

    def shutdown(self) -> None:
        try:
            self.provider.shutdown()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("TradingAgents metrics shutdown skipped: %s", type(exc).__name__)


def build_metrics(config: MetricsConfig, metric_reader: Optional[Any] = None) -> MetricsHandle:
    """Build a MeterProvider.

    ``metric_reader`` is injectable so tests can use ``InMemoryMetricReader``
    without any network access.
    """
    if not config.enabled:
        raise ValueError("observability metrics are disabled")

    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource

    resource = Resource.create(
        {
            "service.name": config.service_name,
            "service.namespace": "tradingagents",
            "telemetry.sdk.name": "tradingagents.observability",
        }
    )

    reader = metric_reader
    if reader is None:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

        exporter = OTLPMetricExporter(
            endpoint=config.endpoint,
            headers=config.headers or None,
            timeout=config.export_timeout_ms / 1000.0,
        )
        reader = PeriodicExportingMetricReader(
            exporter,
            export_interval_millis=config.export_interval_ms,
            export_timeout_millis=config.export_timeout_ms,
        )

    provider = MeterProvider(resource=resource, metric_readers=[reader])
    meter = provider.get_meter("tradingagents.observability", "1.0.0")

    instruments = {
        "analysis_total": meter.create_counter(
            "analysis_total", unit="{analysis}", description="Analysis jobs by final status."
        ),
        "analysis_duration_seconds": meter.create_histogram(
            "analysis_duration_seconds", unit="s", description="End-to-end analysis duration."
        ),
        "llm_tokens_total": meter.create_counter(
            "llm_tokens_total", unit="tokens", description="LLM tokens by model, symbol and token type."
        ),
        "provider_call_total": meter.create_counter(
            "provider_call_total", unit="{call}", description="Market-data provider calls by vendor and status."
        ),
    }
    meter.create_observable_gauge(
        "executor_queue_depth",
        callbacks=[_read_queue_depth],
        unit="{job}",
        description="Queued work in the shared executor.",
    )
    return MetricsHandle(provider=provider, meter=meter, config=config, instruments=instruments, reader=reader)


_RUNTIME_LOCK = threading.Lock()
_RUNTIME: Optional[MetricsHandle] = None
_RUNTIME_KEY: Optional[tuple] = None
_RUNTIME_FAILED = False


def _config_key(config: MetricsConfig) -> tuple:
    return (
        config.enabled,
        config.endpoint,
        config.protocol,
        config.service_name,
        tuple(sorted(config.headers)),
        config.export_interval_ms,
        config.export_timeout_ms,
    )


def get_metrics(environ: Optional[Mapping[str, str]] = None) -> Optional[MetricsHandle]:
    """Return the process-wide metrics handle, or ``None`` when unavailable."""
    global _RUNTIME, _RUNTIME_KEY, _RUNTIME_FAILED

    config = resolve_metrics_config(environ)
    if not config.enabled:
        return None

    key = _config_key(config)
    with _RUNTIME_LOCK:
        if _RUNTIME is not None and _RUNTIME_KEY == key:
            return _RUNTIME
        if _RUNTIME_FAILED and _RUNTIME_KEY == key:
            return None
        if _RUNTIME is not None:
            _RUNTIME.shutdown()
            _RUNTIME = None
        try:
            _RUNTIME = build_metrics(config)
        except Exception as exc:
            _RUNTIME_FAILED = True
            _RUNTIME_KEY = key
            logger.warning("TradingAgents metrics disabled (%s)", type(exc).__name__)
            return None
        _RUNTIME_KEY = key
        _RUNTIME_FAILED = False
        return _RUNTIME


def reset_metrics_runtime() -> None:
    """Test helper: drop the cached provider without touching the network."""
    global _RUNTIME, _RUNTIME_KEY, _RUNTIME_FAILED
    with _RUNTIME_LOCK:
        if _RUNTIME is not None:
            _RUNTIME.shutdown()
        _RUNTIME = None
        _RUNTIME_KEY = None
        _RUNTIME_FAILED = False


def record_analysis(status: str, duration_seconds: Optional[float] = None, *, symbol: Optional[str] = None) -> None:
    handle = get_metrics()
    if handle is None:
        return
    attributes: Dict[str, Any] = {"status": status}
    if symbol:
        attributes["symbol"] = str(symbol)
    try:
        handle.instruments["analysis_total"].add(1, attributes)
        if duration_seconds is not None:
            handle.instruments["analysis_duration_seconds"].record(float(duration_seconds), attributes)
    except Exception:  # pragma: no cover - metrics is best effort
        pass


def record_llm_usage(model: Optional[str], usage: Mapping[str, int], *, symbol: Optional[str] = None) -> None:
    handle = get_metrics()
    if handle is None or not usage:
        return
    base: Dict[str, Any] = {"model": str(model or "unknown")}
    if symbol:
        base["symbol"] = str(symbol)
    try:
        counter = handle.instruments["llm_tokens_total"]
        for kind in ("input", "output", "total"):
            value = usage.get(kind)
            if value is None:
                continue
            attributes = dict(base)
            attributes["type"] = kind
            counter.add(int(value), attributes)
    except Exception:  # pragma: no cover - metrics is best effort
        pass


def record_provider_call(vendor: str, status: str, *, symbol: Optional[str] = None) -> None:
    handle = get_metrics()
    if handle is None:
        return
    attributes: Dict[str, Any] = {"vendor": str(vendor or "unknown"), "status": str(status or "unknown")}
    if symbol:
        attributes["symbol"] = str(symbol)
    try:
        handle.instruments["provider_call_total"].add(1, attributes)
    except Exception:  # pragma: no cover - metrics is best effort
        pass


def metrics_status(environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    return {"metrics": "on" if get_metrics(environ) is not None else "off"}
