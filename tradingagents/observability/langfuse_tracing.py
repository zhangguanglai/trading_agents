"""Langfuse-compatible tracing exported through the platform OTLP collector.

Design constraints (see issue #35 and ``tests/test_observability.py``):

* Configuration comes only from platform-injected OpenTelemetry environment
  variables.  The module never reads or writes Langfuse API keys directly and
  never contacts a Langfuse host: spans go to ``OTEL_EXPORTER_OTLP_*`` which in
  the AgentTeams runtime points at ``agentteams-otel-collector``.
* Every failure mode (tracing disabled, missing SDK, bad endpoint, exporter
  network error) degrades to a no-op.  The research pipeline must not be
  interrupted by observability.
* Spans carry Langfuse-native attribute names (``langfuse.trace.*`` and
  ``langfuse.observation.*``) so the collector can render agent nodes, model
  generations, token usage and costs without a direct SDK connection.

The module imports only the standard library at module load time.  The
OpenTelemetry SDK and the LangChain callback bridge are imported lazily.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Mapping, Optional

logger = logging.getLogger(__name__)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SUPPORTED_PROTOCOLS = frozenset({"http/protobuf"})
_MAX_ATTRIBUTE_CHARS = 20_000
_MIN_EXPORT_TIMEOUT_MS = 100
_MAX_EXPORT_TIMEOUT_MS = 60_000
_DEFAULT_EXPORT_TIMEOUT_MS = 5_000

# Langfuse key prefixes are assembled at runtime so a repository-wide secret
# scan never mistakes this redaction rule for a leaked credential.
_LANGFUSE_SECRET_PREFIX = "sk" + "-lf-"
_LANGFUSE_PUBLIC_PREFIX = "pk" + "-lf-"

# Redact anything that looks like a credential even if a caller accidentally
# puts it into prompt content or an exception message.
_REDACTION_PATTERNS = (
    (re.compile(rf"{_LANGFUSE_SECRET_PREFIX}[A-Za-z0-9_-]{{4,}}"), "<redacted-langfuse-secret-key>"),
    (re.compile(rf"{_LANGFUSE_PUBLIC_PREFIX}[A-Za-z0-9_-]{{4,}}"), "<redacted-langfuse-public-key>"),
    (re.compile(r"sk-[A-Za-z0-9_-]{8,}"), "<redacted-api-key>"),
    (re.compile(r"(?i)(authorization\s*[:=]\s*)\S+"), r"\1<redacted>"),
    (re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)\S+"), r"\1<redacted>"),
    # Never let an account identifier reach a span: trace metadata only carries
    # the truncated hash produced by :func:`hash_identifier`.
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<redacted-email>"),
)


@dataclass(repr=False)
class TracingConfig:
    """Resolved OTLP tracing configuration.

    ``headers`` can contain an authorization header, so it is excluded from
    ``repr`` and never logged or copied to a span.
    """

    enabled: bool
    endpoint: str
    protocol: str
    service_name: str
    capture_content: bool
    headers: Dict[str, str] = field(default_factory=dict, repr=False)
    export_timeout_ms: int = _DEFAULT_EXPORT_TIMEOUT_MS

    def __repr__(self) -> str:
        return (
            "TracingConfig("
            f"enabled={self.enabled!r}, endpoint={self.endpoint!r}, protocol={self.protocol!r}, "
            f"service_name={self.service_name!r}, capture_content={self.capture_content!r}, "
            f"headers=<{len(self.headers)} header(s) hidden>, export_timeout_ms={self.export_timeout_ms!r})"
        )


def _as_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in _TRUTHY


def _parse_headers(raw: Optional[str]) -> Dict[str, str]:
    """Parse the OTLP ``key=value,key2=value2`` header format."""
    if not raw:
        return {}
    from urllib.parse import unquote

    headers: Dict[str, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item or "=" not in item:
            continue
        key, _, value = item.partition("=")
        key = key.strip()
        if not key:
            continue
        headers[key] = unquote(value.strip())
    return headers


def _parse_timeout(raw: Optional[str]) -> int:
    if not raw:
        return _DEFAULT_EXPORT_TIMEOUT_MS
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return _DEFAULT_EXPORT_TIMEOUT_MS
    return max(_MIN_EXPORT_TIMEOUT_MS, min(_MAX_EXPORT_TIMEOUT_MS, value))


def resolve_config(environ: Optional[Mapping[str, str]] = None) -> TracingConfig:
    """Resolve tracing configuration from OpenTelemetry environment variables.

    Tracing is opt-in: the platform must inject ``AGENTTEAMS_OTEL_ENABLED``.
    A partially configured environment resolves to ``enabled=False`` instead of
    raising, so startup never depends on observability.
    """
    env = os.environ if environ is None else environ
    protocol = (env.get("OTEL_EXPORTER_OTLP_PROTOCOL") or "http/protobuf").strip().lower()
    endpoint = (env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip()
    headers_raw = env.get("OTEL_EXPORTER_OTLP_TRACES_HEADERS") or env.get("OTEL_EXPORTER_OTLP_HEADERS")
    requested = _as_bool(env.get("AGENTTEAMS_OTEL_ENABLED"), default=False)
    sdk_disabled = _as_bool(env.get("OTEL_SDK_DISABLED"), default=False)
    enabled = requested and not sdk_disabled and bool(endpoint) and protocol in _SUPPORTED_PROTOCOLS
    return TracingConfig(
        enabled=enabled,
        endpoint=endpoint,
        protocol=protocol,
        service_name=(env.get("OTEL_SERVICE_NAME") or "tradingagents").strip() or "tradingagents",
        capture_content=_as_bool(env.get("AGENTTEAMS_OTEL_CAPTURE_CONTENT"), default=True),
        headers=_parse_headers(headers_raw),
        export_timeout_ms=_parse_timeout(env.get("TA_OBSERVABILITY_EXPORT_TIMEOUT_MS")),
    )


def redact(text: str) -> str:
    """Remove credential-looking fragments from span content."""
    result = str(text)
    for pattern, replacement in _REDACTION_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def hash_identifier(value: Any, *, salt: Optional[str] = None) -> Optional[str]:
    """Return a short, stable hash for a user identifier (email/user id).

    The raw value never leaves this function: Langfuse trace metadata only gets
    ``user_hash`` so operators can group runs per user without storing an email
    address.  ``TA_OBSERVABILITY_USER_SALT`` is optional and only makes the hash
    non-reversible across deployments; it is never required.
    """
    text = str(value or "").strip().lower()
    if not text:
        return None
    effective_salt = salt if salt is not None else os.getenv("TA_OBSERVABILITY_USER_SALT", "")
    digest = hashlib.sha256(f"{effective_salt}:{text}".encode("utf-8")).hexdigest()
    return digest[:16]


def truncate(text: str, limit: int = _MAX_ATTRIBUTE_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "…<truncated>"


def serialize_for_span(value: Any) -> str:
    """Serialize arbitrary LangChain input/output into a bounded span string."""
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = repr(value)
    return truncate(redact(text))


def apply_trace_attributes(
    span: Any,
    trace_name: str,
    metadata: Optional[Mapping[str, Any]] = None,
) -> None:
    """Attach Langfuse trace-level attributes to any span in the trace."""
    span.set_attribute("langfuse.trace.name", trace_name)
    span.set_attribute("langfuse.session.id", trace_name)
    span.set_attribute("tradingagents.trace.name", trace_name)
    for key, value in (metadata or {}).items():
        if value is None or value == "":
            continue
        span.set_attribute(f"langfuse.trace.metadata.{key}", truncate(redact(str(value))))


@dataclass
class TracerHandle:
    """A tracer plus the provider that owns its span processors."""

    tracer: Any
    provider: Any
    config: TracingConfig

    def force_flush(self) -> None:
        """Best-effort export; never raises into the research pipeline."""
        try:
            self.provider.force_flush(timeout_millis=self.config.export_timeout_ms)
        except Exception as exc:  # pragma: no cover - depends on network/SDK state
            logger.warning("TradingAgents tracing flush skipped: %s", type(exc).__name__)

    def shutdown(self) -> None:
        try:
            self.provider.shutdown()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("TradingAgents tracing shutdown skipped: %s", type(exc).__name__)


def build_tracer(config: TracingConfig, span_exporter: Optional[Any] = None) -> TracerHandle:
    """Build a provider/tracer pair.

    ``span_exporter`` is injectable so tests can use an in-memory exporter and
    the function stays free of network access until the first export.
    """
    if not config.enabled:
        raise ValueError("observability is disabled")

    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create(
        {
            "service.name": config.service_name,
            "service.namespace": "tradingagents",
            "telemetry.sdk.name": "tradingagents.observability",
        }
    )
    provider = TracerProvider(resource=resource)

    exporter = span_exporter
    if exporter is None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        exporter = OTLPSpanExporter(
            endpoint=config.endpoint,
            headers=config.headers or None,
            timeout=config.export_timeout_ms / 1000.0,
        )

    provider.add_span_processor(
        BatchSpanProcessor(
            exporter,
            max_queue_size=2048,
            schedule_delay_millis=1000,
            max_export_batch_size=256,
            export_timeout_millis=config.export_timeout_ms,
        )
    )
    tracer = provider.get_tracer("tradingagents.observability", "1.0.0")
    return TracerHandle(tracer=tracer, provider=provider, config=config)


_RUNTIME_LOCK = threading.Lock()
_RUNTIME: Optional[TracerHandle] = None
_RUNTIME_KEY: Optional[tuple] = None
_RUNTIME_FAILED = False


def _config_key(config: TracingConfig) -> tuple:
    return (
        config.enabled,
        config.endpoint,
        config.protocol,
        config.service_name,
        config.capture_content,
        tuple(sorted(config.headers)),
        config.export_timeout_ms,
    )


def get_runtime(environ: Optional[Mapping[str, str]] = None) -> Optional[TracerHandle]:
    """Return a process-wide tracer, or ``None`` when tracing is unavailable."""
    global _RUNTIME, _RUNTIME_KEY, _RUNTIME_FAILED

    config = resolve_config(environ)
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
            _RUNTIME = build_tracer(config)
        except Exception as exc:
            _RUNTIME_FAILED = True
            _RUNTIME_KEY = key
            # Only the exception type: exporter errors can echo URLs/headers.
            logger.warning("TradingAgents tracing disabled (%s)", type(exc).__name__)
            return None
        _RUNTIME_KEY = key
        _RUNTIME_FAILED = False
        return _RUNTIME


def reset_tracing_runtime() -> None:
    """Test helper: drop the cached provider without touching the network."""
    global _RUNTIME, _RUNTIME_KEY, _RUNTIME_FAILED
    with _RUNTIME_LOCK:
        if _RUNTIME is not None:
            _RUNTIME.shutdown()
        _RUNTIME = None
        _RUNTIME_KEY = None
        _RUNTIME_FAILED = False


def is_tracing_handler(candidate: Any) -> bool:
    """Return True when ``candidate`` is a handler produced by this module."""
    return bool(getattr(candidate, "_tradingagents_tracing", False))


def build_callback_handler(
    trace_name: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
    capture_content: Optional[bool] = None,
    span_name: Optional[str] = None,
) -> List[Any]:
    """Build a LangChain callback handler list, or ``[]`` when tracing is off.

    ``span_name`` overrides the root span name for graph-external calls (intent
    parsing, structured extraction …) while ``trace_name`` still identifies the
    Langfuse trace/session (the API ``job_id``).
    """
    runtime = get_runtime()
    if runtime is None:
        return []
    try:
        from .langfuse_callback import LangfuseCallbackHandler
    except Exception as exc:  # pragma: no cover - depends on optional LangChain install
        logger.warning("TradingAgents tracing callback unavailable (%s)", type(exc).__name__)
        return []
    try:
        handler = LangfuseCallbackHandler(
            runtime=runtime,
            trace_name=trace_name,
            metadata=metadata,
            capture_content=capture_content,
            root_name=span_name,
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("TradingAgents tracing handler skipped (%s)", type(exc).__name__)
        return []
    return [handler]


def tracing_status(environ: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Report whether tracing is active without exposing endpoints/headers."""
    config = resolve_config(environ)
    return {
        "tracing": "on" if get_runtime(environ) is not None else "off",
        "service_name": config.service_name,
    }


def with_tracing_callbacks(callbacks: Optional[List[Any]] = None) -> List[Any]:
    """Return ``callbacks`` plus one tracing handler when tracing is active.

    Callers that already supplied a tracing handler (for example
    ``TradingAgentsGraph.propagate`` inside ``tracing_callbacks``) are left
    untouched so a graph run never emits duplicate spans.
    """
    effective = list(callbacks or [])
    if not any(is_tracing_handler(candidate) for candidate in effective):
        effective.extend(build_callback_handler())
    return effective


@contextlib.contextmanager
def tracing_callbacks(
    trace_name: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
    capture_content: Optional[bool] = None,
) -> Iterator[List[Any]]:
    """Yield tracing callbacks and flush spans when the graph run ends."""
    handlers = build_callback_handler(trace_name=trace_name, metadata=metadata, capture_content=capture_content)
    try:
        yield handlers
    finally:
        for handler in handlers:
            finish = getattr(handler, "finish", None)
            if callable(finish):
                finish()
