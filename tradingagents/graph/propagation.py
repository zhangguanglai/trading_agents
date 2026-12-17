# TradingAgents/graph/propagation.py

from typing import Dict, Any, List, Optional, Mapping
from tradingagents.agents.utils.agent_states import (
    InvestDebateState,
    RiskDebateState,
)
from tradingagents.agents.utils.context_utils import (
    build_market_context,
    infer_instrument_context,
    normalize_user_context,
    summarize_instrument_context,
    summarize_market_context,
    summarize_user_context,
)
from tradingagents.agents.utils.debate_utils import (
    build_empty_risk_debate_state,
    default_round_goal,
)


class Propagator:
    """Handles state initialization and propagation through the graph."""

    def __init__(self, max_recur_limit=100):
        """Initialize with configuration parameters."""
        self.max_recur_limit = max_recur_limit

    def create_initial_state(
        self,
        company_name: str,
        trade_date: str,
        user_context: Optional[Mapping[str, Any]] = None,
        selected_analysts: Optional[List[str]] = None,
        request_source: str = "api",
        user_intent: Optional[Dict[str, Any]] = None,
        horizon: str = "short",
    ) -> Dict[str, Any]:
        """Create the initial state for the agent graph."""
        instrument_context = infer_instrument_context(company_name)
        market_context = build_market_context(company_name, str(trade_date))
        normalized_user_context = normalize_user_context(user_context)
        user_context_summary = summarize_user_context(normalized_user_context)
        user_prompt_context = (
            f"{summarize_instrument_context(instrument_context)}\n"
            f"{summarize_market_context(market_context)}\n"
            f"{user_context_summary}"
        )
        state: Dict[str, Any] = {
            "messages": [("human", user_prompt_context)],
            "company_of_interest": company_name,
            "trade_date": str(trade_date),
            "instrument_context": instrument_context,
            "market_context": market_context,
            "user_context": normalized_user_context,
            "workflow_context": {
                "context_version": "v1",
                "request_source": request_source,
                "selected_analysts": selected_analysts or [],
            },
            "investment_debate_state": InvestDebateState(
                {
                    "history": "",
                    "bull_history": "",
                    "bear_history": "",
                    "current_speaker": "",
                    "current_response": "",
                    "judge_decision": "",
                    "count": 0,
                    "claims": [],
                    "focus_claim_ids": [],
                    "open_claim_ids": [],
                    "resolved_claim_ids": [],
                    "unresolved_claim_ids": [],
                    "round_summary": "",
                    "round_goal": default_round_goal("investment", 1),
                    "claim_counter": 0,
                }
            ),
            "risk_debate_state": RiskDebateState(build_empty_risk_debate_state()),
            "risk_feedback_state": {
                "retry_count": 0,
                "max_retries": 1,
                "revision_required": False,
                "latest_risk_verdict": "",
                "hard_constraints": [],
                "soft_constraints": [],
                "execution_preconditions": [],
                "de_risk_triggers": [],
                "revision_reason": "",
            },
            "market_report": "",
            "fundamentals_report": "",
            "sentiment_report": "",
            "news_report": "",
            "macro_report": "",
            "smart_money_report": "",
            "investment_plan": "",
            "trader_investment_plan": "",
            "final_trade_decision": "",
            "sender": "",
            "metadata": {},
            "analyst_traces": [],
            "horizon": horizon,
            "short_term_result": None,
            "medium_term_result": None,
        }
        if user_intent is not None:
            state["user_intent"] = user_intent
        return state

    def get_graph_args(self, callbacks: Optional[List] = None) -> Dict[str, Any]:
        """Get arguments for the graph invocation.

        Args:
            callbacks: Optional list of callback handlers for tool execution tracking.
                       Note: LLM callbacks are handled separately via LLM constructor.

        Observability callbacks are appended automatically so every invocation
        path (``TradingAgentsGraph.propagate``, the API's direct ``astream`` and
        scheduled jobs) produces the same node-level traces.  When tracing is
        disabled or unavailable the builder returns ``[]`` and behaviour is
        unchanged.
        """
        from tradingagents.observability.langfuse_tracing import with_tracing_callbacks

        effective_callbacks = with_tracing_callbacks(callbacks)

        config = {"recursion_limit": self.max_recur_limit}
        if effective_callbacks:
            config["callbacks"] = effective_callbacks
        return {
            "stream_mode": "values",
            "config": config,
            # LangGraph defaults to durability="async": the newest checkpoint is
            # written in the background, so a SIGKILL loses the last completed
            # node and the resume repeats it.  "sync" persists before the next
            # node starts; it applies to invoke/stream and ainvoke/astream alike.
            "durability": "sync",
        }
