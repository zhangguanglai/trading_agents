"""Unified tracing entry points for LLM/VLM calls outside the LangGraph run.

These helpers keep graph-external calls (intent parsing, structured extraction,
VLM screenshot parsing) in the same Langfuse trace/session as the analysis job
while staying no-ops when observability is disabled.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from opentelemetry import context as otel_context
from opentelemetry.trace import Status, StatusCode, set_span_in_context

from .context import tracker_trace_context
from .langfuse_tracing import apply_trace_attributes, build_callback_handler, get_runtime, redact, truncate
from .usage import build_usage_handler

logger = logging.getLogger(__name__)


def _invoke(llm: Any, messages: Any, callbacks: List[Any], kwargs: Dict[str, Any]) -> Any:
    if not callbacks:
        return llm.invoke(messages, **kwargs)
    config = dict(kwargs.pop("config", {}) or {})
    config["callbacks"] = callbacks
    return llm.invoke(messages, config=config, **kwargs)


def traced_llm_invoke(
    llm: Any,
    messages: Any,
    *,
    span_name: str,
    trace_name: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
    model: Optional[str] = None,
    recorder: Any = None,
    **kwargs: Any,
) -> Any:
    """Invoke ``llm`` with a named Langfuse root span and usage collection.

    ``span_name`` names the graph-external observation (``Intent Parser``,
    ``Structured Extraction`` …).  The trace/session stays the API ``job_id``.
    Usage is collected even when Langfuse is disabled.
    """
    resolved_name, resolved_metadata = tracker_trace_context(trace_name, dict(metadata or {}))
    if model:
        resolved_metadata.setdefault("model", str(model))

    usage_handler = build_usage_handler(recorder=recorder)
    callbacks: List[Any] = [usage_handler]
    tracing_handlers = build_callback_handler(
        trace_name=resolved_name,
        metadata=resolved_metadata,
        span_name=span_name,
    )
    callbacks.extend(tracing_handlers)
    try:
        return _invoke(llm, messages, callbacks, kwargs)
    finally:
        for handler in tracing_handlers:
            finish = getattr(handler, "finish", None)
            if callable(finish):
                finish()


def _span_attributes(name: str, model: Optional[str], kind: str) -> Dict[str, Any]:
    attributes: Dict[str, Any] = {
        "langfuse.observation.type": "generation" if kind == "vlm" else "span",
        "tradingagents.observation.kind": kind,
        "gen_ai.operation.name": "vision" if kind == "vlm" else "chat",
    }
    if model:
        attributes["langfuse.observation.model.name"] = model
        attributes["gen_ai.request.model"] = model
    return attributes


@contextlib.contextmanager
def vlm_span(
    name: str,
    *,
    model: Optional[str] = None,
    trace_name: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
    kind: str = "vlm",
    capture_content: bool = False,
) -> Iterator[Any]:
    """Open a manual span for a raw SDK call (VLM) and make it the parent."""
    runtime = get_runtime()
    if runtime is None:
        yield None
        return

    resolved_name, resolved_metadata = tracker_trace_context(trace_name, dict(metadata or {}))
    span = None
    token = None
    try:
        span = runtime.tracer.start_span(
            name=name,
            context=otel_context.get_current(),
            attributes=_span_attributes(name, model, kind),
        )
        apply_trace_attributes(span, resolved_name or name, resolved_metadata)
        if capture_content:
            span.set_attribute("langfuse.observation.metadata.content_capture", True)
        token = otel_context.attach(set_span_in_context(span))
        yield span
        span.set_status(Status(StatusCode.OK))
    except Exception as exc:
        if span is not None:
            _mark_span_error(span, exc)
        raise
    finally:
        if token is not None:
            otel_context.detach(token)
        if span is not None:
            try:
                span.end()
            except Exception:  # pragma: no cover - defensive
                pass
            runtime.force_flush()


def _mark_span_error(span: Any, error: BaseException) -> None:
    try:
        message = truncate(redact(f"{type(error).__name__}: {error}"))
        span.set_attribute("langfuse.observation.level", "ERROR")
        span.set_attribute("langfuse.observation.status_message", message)
        span.record_exception(error)
        span.set_status(Status(StatusCode.ERROR, message))
    except Exception:  # pragma: no cover - older SDKs
        pass


def record_span_output(span: Any, text: Optional[str]) -> None:
    if span is None or not text:
        return
    try:
        span.set_attribute("langfuse.observation.output", truncate(redact(str(text))))
    except Exception:  # pragma: no cover - defensive
        pass


def record_span_input(span: Any, text: Optional[str]) -> None:
    if span is None or not text:
        return
    try:
        span.set_attribute("langfuse.observation.input", truncate(redact(str(text))))
    except Exception:  # pragma: no cover - defensive
        pass


def record_span_usage(span: Any, usage: Mapping[str, int], model: Optional[str] = None) -> None:
    try:
        from .metrics import record_llm_usage

        record_llm_usage(model, usage)
    except Exception:  # pragma: no cover - metrics is best effort
        pass
    if span is None:
        return
    for key, value in usage.items():
        try:
            span.set_attribute(f"langfuse.observation.usage_details.{key}", int(value))
        except Exception:  # pragma: no cover - defensive
            pass
    if "input" in usage:
        span.set_attribute("gen_ai.usage.input_tokens", int(usage["input"]))
    if "output" in usage:
        span.set_attribute("gen_ai.usage.output_tokens", int(usage["output"]))


def split_openai_usage(response: Any) -> Tuple[Dict[str, int], Optional[str]]:
    """Normalize an OpenAI-compatible usage object to span/metric fields."""
    usage_obj = getattr(response, "usage", None)
    if usage_obj is None:
        return {}, None
    prompt = getattr(usage_obj, "prompt_tokens", None)
    completion = getattr(usage_obj, "completion_tokens", None)
    total = getattr(usage_obj, "total_tokens", None)
    result: Dict[str, int] = {}
    if prompt is not None:
        result["input"] = int(prompt)
    if completion is not None:
        result["output"] = int(completion)
    if total is None and prompt is not None and completion is not None:
        total = int(prompt) + int(completion)
    if total is not None:
        result["total"] = int(total)
    return result, getattr(response, "model", None)


def split_anthropic_usage(response: Any) -> Dict[str, int]:
    usage_obj = getattr(response, "usage", None)
    if usage_obj is None:
        return {}
    prompt = getattr(usage_obj, "input_tokens", None)
    completion = getattr(usage_obj, "output_tokens", None)
    result: Dict[str, int] = {}
    if prompt is not None:
        result["input"] = int(prompt)
    if completion is not None:
        result["output"] = int(completion)
    if prompt is not None and completion is not None:
        result["total"] = int(prompt) + int(completion)
    return result
