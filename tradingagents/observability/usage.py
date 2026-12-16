"""Always-on LLM usage collection for local audit and OTLP metrics.

The collector runs even when Langfuse tracing is disabled: reports persist only
token counts and the model name, never prices.  Model pricing stays in Langfuse.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, Mapping, Optional

from langchain_core.callbacks import BaseCallbackHandler

from .context import current_tracker

logger = logging.getLogger(__name__)


def extract_usage(response: Any) -> Dict[str, int]:
    """Extract input/output/total token counts from a LangChain LLMResult."""
    prompt: Optional[int] = None
    completion: Optional[int] = None
    total: Optional[int] = None

    llm_output = getattr(response, "llm_output", None) or {}
    if isinstance(llm_output, Mapping):
        for key in ("token_usage", "usage"):
            usage = llm_output.get(key)
            if isinstance(usage, Mapping):
                prompt = usage.get("prompt_tokens", usage.get("input_tokens", prompt))
                completion = usage.get("completion_tokens", usage.get("output_tokens", completion))
                total = usage.get("total_tokens", total)

    for generation_list in getattr(response, "generations", None) or []:
        for generation in generation_list:
            message = getattr(generation, "message", None)
            usage = getattr(message, "usage_metadata", None) or {}
            if isinstance(usage, Mapping):
                prompt = usage.get("input_tokens", prompt)
                completion = usage.get("output_tokens", completion)
                total = usage.get("total_tokens", total)

    result: Dict[str, int] = {}
    if prompt is not None:
        result["input"] = int(prompt)
    if completion is not None:
        result["output"] = int(completion)
    if total is None and prompt is not None and completion is not None:
        total = int(prompt) + int(completion)
    if total is not None:
        result["total"] = int(total)
    return result


def _model_name(serialized: Any, metadata: Optional[Mapping[str, Any]], kwargs: Mapping[str, Any]) -> Optional[str]:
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
    serialized_kwargs = (serialized or {}).get("kwargs") if isinstance(serialized, Mapping) else {}
    if isinstance(serialized_kwargs, Mapping):
        for key in ("model", "model_name"):
            if serialized_kwargs.get(key):
                return str(serialized_kwargs[key])
    return None


class LlmUsageCallbackHandler(BaseCallbackHandler):
    """Record token usage on the active tracker and the metrics pipeline."""

    raise_error = False
    _tradingagents_usage = True

    def __init__(self, recorder: Any = None) -> None:
        self._recorder = recorder
        self._models: Dict[str, Optional[str]] = {}
        self._lock = threading.Lock()

    def _remaining(self, run_id: Any) -> Optional[str]:
        with self._lock:
            return self._models.pop(str(run_id), None)

    def on_chat_model_start(
        self,
        serialized: Dict[str, Any],
        messages: Any,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Optional[list] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        try:
            with self._lock:
                self._models[str(run_id)] = _model_name(serialized, metadata, kwargs)
        except Exception:  # pragma: no cover - defensive
            pass

    def on_llm_start(
        self,
        serialized: Dict[str, Any],
        prompts: Any,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Optional[list] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        self.on_chat_model_start(
            serialized, prompts, run_id=run_id, parent_run_id=parent_run_id, metadata=metadata, **kwargs
        )

    def on_llm_end(self, response: Any, *, run_id: Any, parent_run_id: Any = None, **kwargs: Any) -> None:
        try:
            usage = extract_usage(response)
            if not usage:
                return
            model = self._remaining(run_id)
            recorder = self._recorder or current_tracker()
            if recorder is not None and hasattr(recorder, "record_llm_usage"):
                recorder.record_llm_usage(model, usage)
            # Metrics must never break an analysis run.
            try:
                from .metrics import record_llm_usage

                record_llm_usage(model, usage, symbol=getattr(recorder, "symbol", None))
            except Exception:  # pragma: no cover - metrics is best effort
                pass
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("LLM usage collection skipped: %s", type(exc).__name__)

    def on_llm_error(self, error: BaseException, *, run_id: Any, parent_run_id: Any = None, **kwargs: Any) -> None:
        self._remaining(run_id)


def build_usage_handler(recorder: Any = None) -> LlmUsageCallbackHandler:
    return LlmUsageCallbackHandler(recorder=recorder)


def with_usage_callbacks(callbacks: Optional[list], recorder: Any = None) -> list:
    effective = list(callbacks or [])
    if not any(getattr(handler, "_tradingagents_usage", False) for handler in effective):
        effective.append(build_usage_handler(recorder=recorder))
    return effective
