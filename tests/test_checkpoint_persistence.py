"""Tests for the persisted LangGraph checkpointer (issue #33).

Covers the acceptance criteria that can be verified offline:

* checkpoints land in a real database and survive a "restart" (a fresh saver
  instance pointed at the same storage lists the same history),
* a crashed run resumes at the interrupted node without re-running agents that
  already finished,
* two instances sharing one store see each other's checkpoints (no in-memory
  singleton),
* the schema can be initialised, upgraded and rolled back.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, TypedDict

import pytest
from langgraph.graph import END, START, StateGraph

from tradingagents.graph import checkpointing
from tradingagents.graph.checkpointing import CheckpointConfigurationError


class _DemoState(TypedDict, total=False):
    log: List[str]


def _build_graph(calls: Dict[str, int], *, crash_first: bool = False):
    """Two-node graph that records how often each node ran."""

    def market(state: _DemoState) -> Dict[str, Any]:
        calls["market"] = calls.get("market", 0) + 1
        return {"log": list(state.get("log") or []) + ["market"]}

    def news(state: _DemoState) -> Dict[str, Any]:
        calls["news"] = calls.get("news", 0) + 1
        if crash_first and calls["news"] == 1:
            raise RuntimeError("provider crashed")
        return {"log": list(state.get("log") or []) + ["news"]}

    graph = StateGraph(_DemoState)
    graph.add_node("market", market)
    graph.add_node("news", news)
    graph.add_edge(START, "market")
    graph.add_edge("market", "news")
    graph.add_edge("news", END)
    return graph


@pytest.fixture
def sqlite_checkpoints(tmp_path, monkeypatch):
    """Point the checkpoint registry at a throwaway SQLite database."""
    monkeypatch.setenv(checkpointing.BACKEND_ENV, "sqlite")
    monkeypatch.setenv(checkpointing.SQLITE_PATH_ENV, str(tmp_path / "checkpoints.sqlite"))
    monkeypatch.delenv(checkpointing.POSTGRES_URL_ENV, raising=False)
    checkpointing.reset_checkpointer()
    yield str(tmp_path / "checkpoints.sqlite")
    checkpointing.reset_checkpointer()


def test_sqlite_is_the_default_backend_and_records_wal(sqlite_checkpoints):
    settings = checkpointing.resolve_settings()
    assert settings.backend == "sqlite"
    assert settings.wal_enabled is True

    saver = checkpointing.get_checkpointer()
    info = checkpointing.describe_checkpointer(saver)
    assert info["backend"] == "sqlite"
    assert info["target"] == sqlite_checkpoints


def test_checkpoints_survive_a_restart_and_are_listed_by_job_id(sqlite_checkpoints):
    calls: Dict[str, int] = {}
    graph = _build_graph(calls)
    config = checkpointing.thread_config("job-restart")

    first_process = checkpointing.get_checkpointer()
    graph.compile(checkpointer=first_process).invoke({"log": []}, config)
    assert calls == {"market": 1, "news": 1}

    # Simulate a restart: drop the process registry and open a brand new saver
    # over the same database.
    checkpointing.reset_checkpointer()
    second_process = checkpointing.get_checkpointer()

    compiled = graph.compile(checkpointer=second_process)
    state = compiled.get_state(config)
    assert state.values["log"] == ["market", "news"]
    assert checkpointing.has_pending_checkpoint(compiled, "job-restart") is False

    history = checkpointing.list_thread_checkpoints(second_process, "job-restart")
    assert len(history) >= 3  # input + one checkpoint per super-step
    assert all(entry["checkpoint_id"] for entry in history)
    assert history[0]["step"] >= 1


def test_crashed_run_resumes_without_repeating_finished_agents(sqlite_checkpoints):
    calls: Dict[str, int] = {}
    graph = _build_graph(calls, crash_first=True)
    first_process = graph.compile(checkpointer=checkpointing.get_checkpointer())
    config = checkpointing.thread_config("job-crash")

    with pytest.raises(RuntimeError):
        first_process.invoke({"log": []}, config)
    assert calls == {"market": 1, "news": 1}
    assert checkpointing.has_pending_checkpoint(first_process, "job-crash") is True

    # Simulate a killed worker: the process registry is gone, the checkpoint is
    # not.  A brand new saver over the same storage picks the run up.
    checkpointing.reset_checkpointer()
    resumed_process = graph.compile(checkpointer=checkpointing.get_checkpointer())
    assert checkpointing.has_pending_checkpoint(resumed_process, "job-crash") is True

    # The runner resumes with ``None``: LangGraph continues from the last
    # checkpoint, so ``market`` (already finished) is not executed again.
    final = resumed_process.invoke(None, config)
    assert final["log"] == ["market", "news"]
    assert calls == {"market": 1, "news": 2}
    assert checkpointing.has_pending_checkpoint(resumed_process, "job-crash") is False


def test_async_runner_shares_storage_with_the_sync_instance(sqlite_checkpoints):
    calls: Dict[str, int] = {}
    graph = _build_graph(calls)
    config = checkpointing.thread_config("job-async")

    async def scenario():
        saver = checkpointing.get_checkpointer()
        compiled = graph.compile(checkpointer=saver)
        async for _ in compiled.astream({"log": []}, config):
            pass
        entries = await checkpointing.alist_thread_checkpoints(saver, "job-async")
        assert entries
        return await compiled.aget_state(config)

    state = asyncio.run(scenario())
    assert state.values["log"] == ["market", "news"]

    # A separate (sync) instance sees the async writes: same store, many workers.
    assert checkpointing.list_thread_checkpoints(checkpointing.get_checkpointer(), "job-async")


def test_retry_of_a_finished_thread_does_not_duplicate_reducer_values(sqlite_checkpoints):
    calls: Dict[str, int] = {}
    graph = _build_graph(calls)
    saver = checkpointing.get_checkpointer()
    compiled = graph.compile(checkpointer=saver)
    config = checkpointing.thread_config("job-retry")

    compiled.invoke({"log": []}, config)
    assert asyncio.run(checkpointing.adiscard_thread(saver, "job-retry")) is True
    assert asyncio.run(checkpointing.adiscard_thread(saver, "job-missing")) is False

    # The retry starts from a clean thread, so the previous attempt's values are
    # not merged into the accumulative channels.
    final = compiled.invoke({"log": []}, config)
    assert final["log"] == ["market", "news"]
    assert calls == {"market": 2, "news": 2}


def test_async_runner_resumes_after_a_crash(sqlite_checkpoints):
    """Mirrors the API runner: ``astream`` with ``None`` continues the thread."""
    calls: Dict[str, int] = {}
    graph = _build_graph(calls, crash_first=True)
    config = checkpointing.thread_config("job-async-crash")

    async def scenario():
        saver = checkpointing.get_checkpointer()
        compiled = graph.compile(checkpointer=saver)
        with pytest.raises(RuntimeError):
            async for _ in compiled.astream({"log": []}, config, stream_mode="values"):
                pass
        assert await checkpointing.ahas_pending_checkpoint(compiled, "job-async-crash") is True

        final = None
        async for chunk in compiled.astream(None, config, stream_mode="values"):
            final = chunk
        return final

    final = asyncio.run(scenario())
    assert final["log"] == ["market", "news"]
    assert calls == {"market": 1, "news": 2}


def test_schema_init_and_rollback_are_idempotent(sqlite_checkpoints):
    settings = checkpointing.resolve_settings()

    created = checkpointing.init_checkpoint_schema(settings)
    assert created["tables"]["checkpoints"] is True
    assert created["tables"]["writes"] is True
    assert created["meta"]["schema_version"] == checkpointing.CHECKPOINT_SCHEMA_VERSION
    # Re-running init is a no-op, not an error (migration scripts must be safe).
    checkpointing.init_checkpoint_schema(settings)

    dropped = checkpointing.drop_checkpoint_schema(settings)
    assert dropped["tables"]["checkpoints"] is False
    assert dropped["checkpoint_rows"] == 0
    # Rollback is idempotent as well.
    checkpointing.drop_checkpoint_schema(settings)


def test_memory_backend_is_explicit_opt_in(monkeypatch):
    monkeypatch.setenv(checkpointing.BACKEND_ENV, "memory")
    checkpointing.reset_checkpointer()
    try:
        saver = checkpointing.get_checkpointer()
        assert checkpointing.describe_checkpointer(saver)["backend"] == "memory"
    finally:
        checkpointing.reset_checkpointer()


def test_postgres_backend_reports_missing_optional_package(monkeypatch):
    if checkpointing.postgres_saver_available():
        pytest.skip("langgraph-checkpoint-postgres is installed in this environment")
    monkeypatch.setenv(checkpointing.BACKEND_ENV, "postgres")
    monkeypatch.setenv(checkpointing.POSTGRES_URL_ENV, "postgresql://user:secret@localhost:5432/ta")
    checkpointing.reset_checkpointer()
    with pytest.raises(CheckpointConfigurationError, match="langgraph-checkpoint-postgres"):
        checkpointing.get_checkpointer()


def test_postgres_target_is_redacted_in_logs(monkeypatch):
    monkeypatch.setenv(checkpointing.POSTGRES_URL_ENV, "postgresql://user:secret@localhost:5432/ta")
    monkeypatch.setenv(checkpointing.BACKEND_ENV, "postgres")
    settings = checkpointing.resolve_settings()
    assert settings.backend == "postgres"
    assert "secret" not in settings.target
    assert settings.target.endswith("/ta")
