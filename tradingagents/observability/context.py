"""Shared helpers for resolving the active analysis trace context.

``current_tracker_var`` is populated by the API job runner before a graph run.
Graph-external LLM/VLM calls reuse it so their spans join the same Langfuse
trace/session (``job_id``) instead of creating orphan traces.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple


def current_tracker() -> Any:
    """Return the active ``AgentProgressTracker`` from its ContextVar."""
    try:
        from tradingagents.agents.utils.agent_states import current_tracker_var

        return current_tracker_var.get()
    except Exception:
        return None


def tracker_trace_context(
    trace_name: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    *,
    symbol: Optional[str] = None,
) -> Tuple[Optional[str], Dict[str, Any]]:
    """Merge explicit trace context with the active tracker.

    Returns ``(trace_name, metadata)`` where trace_name is the API ``job_id``.
    Only hashed user identifiers are copied, never an email address.
    """
    tracker = current_tracker()
    resolved_name = trace_name
    resolved: Dict[str, Any] = dict(metadata or {})

    if tracker is not None:
        job_id = getattr(tracker, "job_id", None)
        if job_id and not resolved_name:
            resolved_name = str(job_id)
        horizon = getattr(tracker, "horizon", None)
        if horizon:
            resolved.setdefault("horizon", str(horizon))
            resolved.setdefault("window", str(horizon))
        tracker_symbol = getattr(tracker, "symbol", None)
        if tracker_symbol:
            resolved.setdefault("symbol", str(tracker_symbol))
        user_hash = getattr(tracker, "user_hash", None)
        if user_hash:
            resolved.setdefault("user_hash", str(user_hash))

    if symbol and not resolved.get("symbol"):
        resolved["symbol"] = str(symbol)
    if resolved_name:
        resolved.setdefault("job_id", str(resolved_name))
    return resolved_name, {key: value for key, value in resolved.items() if value not in (None, "")}
