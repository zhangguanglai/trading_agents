"""LangChain callback bridge that emits Langfuse-compatible OTel spans.

The handler is intentionally defensive: every callback is wrapped so a tracing
bug or an exporter problem can never abort a research run.  Span names follow
the LangGraph node names (``Market Analyst``, ``Bull Researcher``,
``Research Manager``, ``Trader``, ``Risk Judge`` …) which makes the debate and
risk-judge rework loops expandable in Langfuse.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, List, Mapping, Optional

from langchain_core.callbacks import BaseCallbackHandler
from opentelemetry import context as otel_context
from opentelemetry.trace import Status, StatusCode, set_span_in_context

from .context import current_tracker
from .langfuse_tracing import (
    TracerHandle,
    apply_trace_attributes,
    redact,
    serialize_for_span,
    truncate,
)
from .usage import extract_usage

logger = logging.getLogger(__name__)

# Nodes that are wired to the deep-thinking model in ``GraphSetup``.  The tier
# lets Langfuse aggregate token usage/cost per model without guessing prices.
_DEEP_MODEL_NODES = frozenset({"Research Manager", "Risk Judge"})
_TIER_QUICK = "quick"
_TIER_DEEP = "deep"


def _tracker() -> Any:
    """Read the API progress tracker from its context variable, if present."""
    return current_tracker()


def _node_name(serialized: Optional[Mapping[str, Any]], metadata: Optional[Mapping[str, Any]]) -> Optional[str]:
    meta = metadata or {}
    node = meta.get("langgraph_node") or meta.get("langgraph_node_name")
    if node:
        return str(node)
    name = (serialized or {}).get("name")
    return str(name) if name else None


def _model_name(
    serialized: Optional[Mapping[str, Any]],
    metadata: Optional[Mapping[str, Any]],
    kwargs: Mapping[str, Any],
) -> Optional[str]:
    meta = metadata or {}
    for key in ("ls_model_name", "model_name", "model"):
        value = meta.get(key)
        if value:
            return str(value)
    invocation = kwargs.get("invocation_params") or {}
    if isinstance(invocation, Mapping):
        for key in ("model", "model_name"):
            if invocation.get(key):
                return str(invocation[key])
    serialized_kwargs = (serialized or {}).get("kwargs") or {}
    if isinstance(serialized_kwargs, Mapping):
        for key in ("model", "model_name"):
            if serialized_kwargs.get(key):
                return str(serialized_kwargs[key])
    return None


def _messages_to_span(messages: Any) -> str:
    """Convert a chat prompt (list of message batches) into bounded span text."""
    batch = messages
    if isinstance(batch, (list, tuple)) and batch and isinstance(batch[0], (list, tuple)):
        batch = batch[0]
    rendered: List[Dict[str, Any]] = []
    for message in batch or []:
        content = getattr(message, "content", message)
        if isinstance(content, list):
            content = [part if isinstance(part, str) else str(part) for part in content]
        rendered.append(
            {
                "role": getattr(message, "type", type(message).__name__),
                "content": content,
            }
        )
    return serialize_for_span(rendered)


def _prompts_to_span(prompts: Any) -> str:
    return serialize_for_span(prompts)


def _response_text(response: Any) -> str:
    parts: List[str] = []
    for generation_list in getattr(response, "generations", None) or []:
        for generation in generation_list:
            text = getattr(generation, "text", None)
            if text:
                parts.append(str(text))
                continue
            message = getattr(generation, "message", None)
            content = getattr(message, "content", None)
            if content:
                parts.append(str(content))
    return truncate(redact("\n".join(parts)))


def _extract_usage(response: Any) -> Dict[str, int]:
    return extract_usage(response)


class LangfuseCallbackHandler(BaseCallbackHandler):
    """Emit one OTel span per chain/node, LLM call and tool call.

    ``raise_error = False`` plus per-callback guards make tracing best-effort.
    """

    raise_error = False

    _tradingagents_tracing = True

    def __init__(
        self,
        runtime: TracerHandle,
        trace_name: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        capture_content: Optional[bool] = None,
        root_name: Optional[str] = None,
    ) -> None:
        self._runtime = runtime
        self._trace_name = str(trace_name) if trace_name else None
        self._trace_metadata: Dict[str, Any] = dict(metadata or {})
        self._root_name = str(root_name) if root_name else None
        self._capture_content = runtime.config.capture_content if capture_content is None else bool(capture_content)
        self._spans: Dict[str, Any] = {}
        self._root_run_id: Optional[str] = None
        self._implicit_roots: Dict[str, Any] = {}
        self._tiers: set = set()
        self._lock = threading.RLock()

    # ── public helper ──────────────────────────────────────────────────────

    @property
    def trace_name(self) -> str:
        if self._trace_name:
            return self._trace_name
        return str(self._trace_metadata.get("job_id") or "tradingagents")

    def finish(self) -> None:
        self._runtime.force_flush()

    # ── span plumbing ──────────────────────────────────────────────────────

    def _parent_span(self, parent_run_id: Any) -> Any:
        if parent_run_id is None:
            return None
        return self._spans.get(str(parent_run_id))

    def _start_span(
        self,
        name: str,
        parent_run_id: Any,
        attributes: Optional[Mapping[str, Any]] = None,
        parent_span: Any = None,
    ) -> Any:
        parent = parent_span or self._parent_span(parent_run_id)
        if parent is not None:
            context = set_span_in_context(parent)
        else:
            context = otel_context.Context()
        span = self._runtime.tracer.start_span(name=name, context=context, attributes=dict(attributes or {}))
        apply_trace_attributes(span, self.trace_name, self._trace_metadata)
        return span

    def _store_span(self, run_id: Any, span: Any) -> None:
        with self._lock:
            self._spans[str(run_id)] = span

    def _pop_span(self, run_id: Any) -> Any:
        with self._lock:
            return self._spans.pop(str(run_id), None)

    def _record_model(self, tier: str, model: Optional[str]) -> None:
        if not model:
            return
        key = f"{tier}_model"
        with self._lock:
            self._tiers.add(tier)
            tiers = ",".join(sorted(self._tiers))
            self._trace_metadata["model_tier"] = tiers
            if self._trace_metadata.get(key) == model:
                return
            self._trace_metadata[key] = model
            root_span = self._spans.get(str(self._root_run_id)) if self._root_run_id else None
        if root_span is not None:
            try:
                root_span.set_attribute(f"langfuse.trace.metadata.{key}", model)
                root_span.set_attribute("langfuse.trace.metadata.model_tier", tiers)
                root_span.set_attribute("tradingagents.trace.model_tiers", tiers)
            except Exception:  # pragma: no cover - span already ended
                pass

    def _ensure_trace_context(self, inputs: Any, metadata: Optional[Mapping[str, Any]]) -> None:
        """Resolve job_id/symbol/horizon/user_hash before the root span is created."""
        meta = metadata or {}
        tracker = _tracker()
        if tracker is not None:
            job_id = getattr(tracker, "job_id", None)
            if job_id and not self._trace_name:
                self._trace_name = str(job_id)
            horizon = getattr(tracker, "horizon", None)
            if horizon:
                self._trace_metadata.setdefault("horizon", str(horizon))
                self._trace_metadata.setdefault("window", str(horizon))
            symbol = getattr(tracker, "symbol", None)
            if symbol:
                self._trace_metadata.setdefault("symbol", str(symbol))
            user_hash = getattr(tracker, "user_hash", None)
            if user_hash:
                self._trace_metadata.setdefault("user_hash", str(user_hash))
        if not self._trace_name:
            job_id = meta.get("job_id")
            if job_id:
                self._trace_name = str(job_id)
        if isinstance(inputs, Mapping):
            symbol = inputs.get("company_of_interest")
            if symbol:
                self._trace_metadata.setdefault("symbol", str(symbol))
            trade_date = inputs.get("trade_date")
            if trade_date:
                self._trace_metadata.setdefault("trade_date", str(trade_date))
            horizon = inputs.get("horizon")
            if horizon:
                self._trace_metadata.setdefault("horizon", str(horizon))
                self._trace_metadata.setdefault("window", str(horizon))
        self._trace_metadata.setdefault("service.name", self._runtime.config.service_name)
        if not self._trace_name:
            symbol = self._trace_metadata.get("symbol") or "unknown"
            trade_date = self._trace_metadata.get("trade_date") or "unknown"
            self._trace_name = f"{symbol}_{trade_date}"
        self._trace_metadata.setdefault("job_id", self._trace_name)

    # ── chain / node callbacks ─────────────────────────────────────────────

    def on_chain_start(
        self,
        serialized: Dict[str, Any],
        inputs: Dict[str, Any],
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        try:
            is_root = parent_run_id is None and self._root_run_id is None
            if is_root:
                self._ensure_trace_context(inputs, metadata)
                self._root_run_id = str(run_id)
                name = self._root_name or self.trace_name
            else:
                name = _node_name(serialized, metadata) or "chain"
            attributes = {"langfuse.observation.type": "span", "tradingagents.observation.kind": "chain"}
            if metadata and metadata.get("langgraph_node"):
                attributes["langfuse.observation.metadata.langgraph_node"] = str(metadata["langgraph_node"])
            span = self._start_span(name, parent_run_id, attributes)
            if self._capture_content and inputs is not None:
                span.set_attribute("langfuse.observation.input", serialize_for_span(inputs))
                if is_root:
                    span.set_attribute("langfuse.trace.input", serialize_for_span(inputs))
            self._store_span(run_id, span)
        except Exception as exc:  # pragma: no cover - tracing must never raise
            logger.debug("on_chain_start tracing skipped: %s", type(exc).__name__)

    def on_chain_end(
        self,
        outputs: Dict[str, Any],
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> None:
        try:
            span = self._pop_span(run_id)
            if span is None:
                return
            is_root = self._root_run_id == str(run_id)
            if self._capture_content and outputs is not None:
                span.set_attribute("langfuse.observation.output", serialize_for_span(outputs))
                if is_root:
                    decision = outputs.get("final_trade_decision") if isinstance(outputs, Mapping) else None
                    span.set_attribute(
                        "langfuse.trace.output",
                        truncate(redact(str(decision))) if decision else serialize_for_span(outputs),
                    )
            span.end()
            if is_root:
                self._runtime.force_flush()
        except Exception as exc:  # pragma: no cover
            logger.debug("on_chain_end tracing skipped: %s", type(exc).__name__)

    def on_chain_error(
        self,
        error: BaseException,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> None:
        try:
            span = self._pop_span(run_id)
            if span is None:
                return
            self._mark_error(span, error)
            span.end()
            if self._root_run_id == str(run_id):
                self._runtime.force_flush()
        except Exception as exc:  # pragma: no cover
            logger.debug("on_chain_error tracing skipped: %s", type(exc).__name__)

    # ── LLM callbacks ──────────────────────────────────────────────────────

    def on_chat_model_start(
        self,
        serialized: Dict[str, Any],
        messages: List[List[Any]],
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        try:
            self._start_llm_span(serialized, metadata, parent_run_id, run_id, kwargs)
            span = self._spans.get(str(run_id))
            if span is not None and self._capture_content:
                span.set_attribute("langfuse.observation.input", _messages_to_span(messages))
        except Exception as exc:  # pragma: no cover
            logger.debug("on_chat_model_start tracing skipped: %s", type(exc).__name__)

    def on_llm_start(
        self,
        serialized: Dict[str, Any],
        prompts: List[str],
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        try:
            self._start_llm_span(serialized, metadata, parent_run_id, run_id, kwargs)
            span = self._spans.get(str(run_id))
            if span is not None and self._capture_content:
                span.set_attribute("langfuse.observation.input", _prompts_to_span(prompts))
        except Exception as exc:  # pragma: no cover
            logger.debug("on_llm_start tracing skipped: %s", type(exc).__name__)

    def _start_llm_span(
        self,
        serialized: Dict[str, Any],
        metadata: Optional[Dict[str, Any]],
        parent_run_id: Any,
        run_id: Any,
        kwargs: Mapping[str, Any],
    ) -> None:
        node = _node_name(serialized, metadata)
        model = _model_name(serialized, metadata, kwargs)
        tier = _TIER_DEEP if node in _DEEP_MODEL_NODES else _TIER_QUICK
        self._record_model(tier, model)
        name = f"{node} · {model}" if node and model else (node or model or "LLM")
        attributes = {
            "langfuse.observation.type": "generation",
            "langfuse.observation.model.name": model or "",
            "langfuse.observation.metadata.model_tier": tier,
            "tradingagents.model_tier": tier,
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": model or "",
        }
        parent_span = None
        if parent_run_id is None and self._root_run_id is None and self._root_name:
            # Graph-external LLM calls only emit LLM callbacks, so create the
            # named root span here to keep the ``Intent Parser``/``Structured
            # Extraction`` hierarchy visible in Langfuse.
            self._ensure_trace_context({}, metadata)
            parent_span = self._start_span(
                self._root_name,
                None,
                {"langfuse.observation.type": "span", "tradingagents.observation.kind": "chain"},
            )
            self._root_run_id = f"implicit:{run_id}"
            with self._lock:
                self._implicit_roots[str(run_id)] = parent_span
        span = self._start_span(name, parent_run_id, attributes, parent_span=parent_span)
        invocation = kwargs.get("invocation_params") or {}
        if isinstance(invocation, Mapping):
            temperature = invocation.get("temperature")
            if isinstance(temperature, (int, float)):
                span.set_attribute("langfuse.observation.model.parameters.temperature", float(temperature))
        self._store_span(run_id, span)

    def on_llm_end(
        self,
        response: Any,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> None:
        try:
            span = self._pop_span(run_id)
            if span is None:
                return
            usage = _extract_usage(response)
            for key, value in usage.items():
                span.set_attribute(f"langfuse.observation.usage_details.{key}", value)
            if "input" in usage:
                span.set_attribute("gen_ai.usage.input_tokens", usage["input"])
            if "output" in usage:
                span.set_attribute("gen_ai.usage.output_tokens", usage["output"])
            if self._capture_content:
                span.set_attribute("langfuse.observation.output", _response_text(response))
            span.set_status(Status(StatusCode.OK))
            span.end()
            self._finish_implicit_root(run_id)
        except Exception as exc:  # pragma: no cover
            logger.debug("on_llm_end tracing skipped: %s", type(exc).__name__)

    def _finish_implicit_root(self, run_id: Any) -> None:
        with self._lock:
            root = self._implicit_roots.pop(str(run_id), None)
        if root is not None:
            try:
                root.end()
            except Exception:  # pragma: no cover - defensive
                pass
            self._root_run_id = None
            self._runtime.force_flush()

    def on_llm_error(
        self,
        error: BaseException,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> None:
        try:
            span = self._pop_span(run_id)
            if span is None:
                return
            self._mark_error(span, error)
            span.end()
            self._finish_implicit_root(run_id)
        except Exception as exc:  # pragma: no cover
            logger.debug("on_llm_error tracing skipped: %s", type(exc).__name__)

    # ── tool callbacks ─────────────────────────────────────────────────────

    def on_tool_start(
        self,
        serialized: Dict[str, Any],
        input_str: str,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        inputs: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        try:
            name = (serialized or {}).get("name") or "tool"
            span = self._start_span(
                str(name),
                parent_run_id,
                {"langfuse.observation.type": "span", "tradingagents.observation.kind": "tool"},
            )
            if self._capture_content:
                span.set_attribute("langfuse.observation.input", truncate(redact(str(input_str))))
            self._store_span(run_id, span)
        except Exception as exc:  # pragma: no cover
            logger.debug("on_tool_start tracing skipped: %s", type(exc).__name__)

    def on_tool_end(
        self,
        output: Any,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> None:
        try:
            span = self._pop_span(run_id)
            if span is None:
                return
            if self._capture_content:
                span.set_attribute("langfuse.observation.output", serialize_for_span(output))
            span.set_status(Status(StatusCode.OK))
            span.end()
        except Exception as exc:  # pragma: no cover
            logger.debug("on_tool_end tracing skipped: %s", type(exc).__name__)

    def on_tool_error(
        self,
        error: BaseException,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> None:
        try:
            span = self._pop_span(run_id)
            if span is None:
                return
            self._mark_error(span, error)
            span.end()
        except Exception as exc:  # pragma: no cover
            logger.debug("on_tool_error tracing skipped: %s", type(exc).__name__)

    # ── shared error decoration ────────────────────────────────────────────

    @staticmethod
    def _mark_error(span: Any, error: BaseException) -> None:
        message = truncate(redact(f"{type(error).__name__}: {error}"))
        span.set_attribute("langfuse.observation.level", "ERROR")
        span.set_attribute("langfuse.observation.status_message", message)
        try:
            span.record_exception(error)
        except Exception:  # pragma: no cover - older SDKs
            pass
        span.set_status(Status(StatusCode.ERROR, message))
