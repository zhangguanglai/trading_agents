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
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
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


# ── Issue #33 QA 复验：D1 硬杀续跑 ──────────────────────────────────────────

#: Child process: node ``market`` completes, node ``news`` blocks, then the
#: parent SIGKILLs it.  ``durability="sync"`` must have persisted the ``market``
#: checkpoint before ``news`` starts, otherwise the resume repeats ``market``.
_HARD_KILL_CHILD = """
import asyncio
import os
import sys
import time

from typing import Any, Dict, List, TypedDict

from langgraph.graph import END, START, StateGraph

from tradingagents.graph import checkpointing

counter_path, thread_id, sleep_seconds = sys.argv[1], sys.argv[2], float(sys.argv[3])


class State(TypedDict, total=False):
    log: List[str]


def _record(name: str) -> None:
    with open(counter_path, "a", encoding="utf-8") as handle:
        handle.write(name + "\\n")
        handle.flush()
        os.fsync(handle.fileno())


def market(state: State) -> Dict[str, Any]:
    _record("market")
    return {"log": list(state.get("log") or []) + ["market"]}


def news(state: State) -> Dict[str, Any]:
    _record("news-start")
    time.sleep(sleep_seconds)
    _record("news")
    return {"log": list(state.get("log") or []) + ["news"]}


graph = StateGraph(State)
graph.add_node("market", market)
graph.add_node("news", news)
graph.add_edge(START, "market")
graph.add_edge("market", "news")
graph.add_edge("news", END)


async def main() -> None:
    compiled = graph.compile(checkpointer=checkpointing.get_checkpointer())
    config = {"configurable": {"thread_id": thread_id}}
    async for _ in compiled.astream({"log": []}, config, stream_mode="values", durability="sync"):
        pass


asyncio.run(main())
"""


def _checkpoint_env(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(checkpointing.BACKEND_ENV, "sqlite")
    monkeypatch.setenv(checkpointing.SQLITE_PATH_ENV, str(tmp_path / "checkpoints.sqlite"))
    monkeypatch.delenv(checkpointing.POSTGRES_URL_ENV, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    checkpointing.reset_checkpointer()


def test_graph_args_request_synchronous_durability():
    """Both invoke and astream inherit durability from ``get_graph_args``."""
    from tradingagents.graph.propagation import Propagator

    args = Propagator().get_graph_args()
    assert args["durability"] == "sync"
    assert args["stream_mode"] == "values"


def test_sigkill_then_resume_does_not_rerun_finished_agents(tmp_path, monkeypatch):
    db_path = tmp_path / "checkpoints.sqlite"
    counter = tmp_path / "executions.log"
    child_env = {
        key: value for key, value in os.environ.items() if key not in {checkpointing.POSTGRES_URL_ENV, "DATABASE_URL"}
    }
    child_env.update(
        {
            checkpointing.BACKEND_ENV: "sqlite",
            checkpointing.SQLITE_PATH_ENV: str(db_path),
            "PYTHONUNBUFFERED": "1",
        }
    )
    child = subprocess.Popen(
        [sys.executable, "-c", _HARD_KILL_CHILD, str(counter), "job-sigkill", "60"],
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.time() + 40
        while time.time() < deadline:
            executed = counter.read_text(encoding="utf-8").split() if counter.exists() else []
            if "news-start" in executed:
                break
            if child.poll() is not None:
                output = (child.stdout.read() or b"").decode("utf-8", "replace")
                pytest.fail(f"child exited before reaching the blocked node: rc={child.returncode}\n{output}")
            time.sleep(0.05)
        else:
            pytest.fail("child never reached the blocked node")
    finally:
        child.kill()
        child.wait(timeout=10)

    assert child.returncode == -signal.SIGKILL, f"expected SIGKILL, got {child.returncode}"
    assert counter.read_text(encoding="utf-8").split() == ["market", "news-start"]

    # Resume in this process, from the same storage, like a restart would.
    _checkpoint_env(tmp_path, monkeypatch)
    calls: Dict[str, int] = {}
    compiled = _build_graph(calls).compile(checkpointer=checkpointing.get_checkpointer())
    config = checkpointing.thread_config("job-sigkill")
    assert checkpointing.has_pending_checkpoint(compiled, "job-sigkill") is True

    final = compiled.invoke(None, config, durability="sync")
    assert final["log"] == ["market", "news"]
    # ``market`` already completed in the killed process: it must not run again.
    assert calls.get("market", 0) == 0
    assert calls["news"] == 1
    assert counter.read_text(encoding="utf-8").split().count("market") == 1
    assert checkpointing.has_pending_checkpoint(compiled, "job-sigkill") is False


# ── D2：async saver 必须可关闭，进程退出不能挂起 ─────────────────────────────

_EXIT_CHILD = """
import asyncio

from langgraph.graph import END, START, StateGraph

from tradingagents.graph import checkpointing

graph = StateGraph(dict)
graph.add_node("only", lambda state: {"ok": True})
graph.add_edge(START, "only")
graph.add_edge("only", END)


async def main() -> None:
    compiled = graph.compile(checkpointer=checkpointing.get_checkpointer())
    config = {"configurable": {"thread_id": "exit"}}
    async for _ in compiled.astream({"x": 1}, config, stream_mode="values", durability="sync"):
        pass


asyncio.run(main())
checkpointing.reset_checkpointer()
print("closed", flush=True)
"""


def test_process_terminates_after_closing_the_async_saver(tmp_path, monkeypatch):
    """aiosqlite runs a non-daemon thread; closing it must let the process exit."""
    _checkpoint_env(tmp_path, monkeypatch)
    result = subprocess.run(
        [sys.executable, "-c", _EXIT_CHILD],
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "closed" in result.stdout


def test_reset_checkpointer_stops_the_aiosqlite_thread(sqlite_checkpoints):
    async def write_once():
        saver = checkpointing.get_checkpointer()
        compiled = _build_graph({}).compile(checkpointer=saver)
        config = checkpointing.thread_config("job-close")
        async for _ in compiled.astream({"log": []}, config, stream_mode="values", durability="sync"):
            pass
        return saver

    saver = asyncio.run(write_once())
    conn = getattr(getattr(saver, "_async_saver", None), "conn", None)
    thread = getattr(conn, "_thread", None)
    if thread is None:
        pytest.skip("aiosqlite connection layout changed")

    checkpointing.reset_checkpointer()
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_areset_checkpointer_closes_the_async_saver(sqlite_checkpoints):
    async def scenario():
        saver = checkpointing.get_checkpointer()
        compiled = _build_graph({}).compile(checkpointer=saver)
        config = checkpointing.thread_config("job-aclose")
        async for _ in compiled.astream({"log": []}, config, stream_mode="values", durability="sync"):
            pass
        await checkpointing.areset_checkpointer()
        return saver

    saver = asyncio.run(scenario())
    # The registry was cleared, so the next call builds a new checkpointer.
    assert checkpointing.get_checkpointer() is not saver


# ── D4：auto + PG URL 但缺包时必须显式失败 ──────────────────────────────────


def test_auto_backend_fails_loudly_when_the_postgres_saver_is_missing(tmp_path, monkeypatch):
    if checkpointing.postgres_saver_available():
        pytest.skip("langgraph-checkpoint-postgres is installed in this environment")
    monkeypatch.setenv(checkpointing.BACKEND_ENV, "auto")
    monkeypatch.setenv(checkpointing.POSTGRES_URL_ENV, "postgresql://user:secret@localhost:5432/ta")
    checkpointing.reset_checkpointer()

    settings = checkpointing.resolve_settings()
    assert settings.backend == "sqlite"
    assert "langgraph-checkpoint-postgres" in settings.degraded_reason

    with pytest.raises(CheckpointConfigurationError, match="langgraph-checkpoint-postgres"):
        checkpointing.get_checkpointer()

    # An explicit SQLite opt-in stays possible (single-host deployments).
    monkeypatch.setenv(checkpointing.BACKEND_ENV, "sqlite")
    monkeypatch.setenv(checkpointing.SQLITE_PATH_ENV, str(tmp_path / "cp.sqlite"))
    checkpointing.reset_checkpointer()
    try:
        assert checkpointing.describe_checkpointer(checkpointing.get_checkpointer())["backend"] == "sqlite"
    finally:
        checkpointing.reset_checkpointer()


# ── D5：runner 续跑分支与异常语义 ───────────────────────────────────────────


class _PendingGraph:
    """Compiled-graph stand-in whose checkpoint still has nodes to run."""

    async def aget_state(self, config):
        return SimpleNamespace(next=("news",))


class _BrokenGraph:
    """Compiled-graph stand-in whose checkpoint storage fails to read."""

    def get_state(self, config):
        raise RuntimeError("checkpoint store unavailable")

    async def aget_state(self, config):
        raise RuntimeError("checkpoint store unavailable")


def test_runner_resumes_pending_and_clears_finished_threads(sqlite_checkpoints, monkeypatch):
    from api.analysis_runner import _prepare_checkpoint_input

    events: list = []
    monkeypatch.setattr(
        "api.analysis_runner._emit_job_event",
        lambda job_id, event, data: events.append((event, data)),
    )
    saver = checkpointing.get_checkpointer()
    init_state: Dict[str, Any] = {"log": []}

    # 1) brand new job: initial state, no event
    compiled = _build_graph({}).compile(checkpointer=saver)
    assert (
        asyncio.run(_prepare_checkpoint_input(compiled, saver, "job-new", init_state, job_id="job-new")) is init_state
    )
    assert events == []

    # 2) retry of a finished job: old thread cleared, initial state reused
    compiled.invoke({"log": []}, checkpointing.thread_config("job-done"), durability="sync")
    assert (
        asyncio.run(_prepare_checkpoint_input(compiled, saver, "job-done", init_state, job_id="job-done")) is init_state
    )
    assert checkpointing.list_thread_checkpoints(saver, "job-done") == []
    assert events == []

    # 3) interrupted job: None input + job.resumed event
    assert (
        asyncio.run(_prepare_checkpoint_input(_PendingGraph(), saver, "job-pending", init_state, job_id="job-pending"))
        is None
    )
    assert events[-1][0] == "job.resumed"
    assert events[-1][1]["thread_id"] == "job-pending"
    assert events[-1][1]["phase"] == "analysis"

    # 4) horizon path carries the horizon label
    asyncio.run(
        _prepare_checkpoint_input(
            _PendingGraph(), saver, "job-horizon", init_state, job_id="job-horizon", horizon="short"
        )
    )
    assert events[-1][1]["horizon"] == "short"


def test_pending_checkpoint_read_failures_degrade_conservatively(sqlite_checkpoints, monkeypatch):
    from api.analysis_runner import _prepare_checkpoint_input
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    assert checkpointing.has_pending_checkpoint(_BrokenGraph(), "job-broken") is False
    assert asyncio.run(checkpointing.ahas_pending_checkpoint(_BrokenGraph(), "job-broken")) is False

    events: list = []
    monkeypatch.setattr(
        "api.analysis_runner._emit_job_event",
        lambda job_id, event, data: events.append((event, data)),
    )
    saver = checkpointing.get_checkpointer()
    init_state: Dict[str, Any] = {"log": []}
    # Storage failure must not block a new job: it simply runs from scratch.
    assert (
        asyncio.run(_prepare_checkpoint_input(_BrokenGraph(), saver, "job-broken", init_state, job_id="job-broken"))
        is init_state
    )
    assert events == []

    # The graph-level helper now shares the same conservative semantics.
    graph = TradingAgentsGraph.__new__(TradingAgentsGraph)
    graph.graph = _BrokenGraph()
    assert graph.has_pending_checkpoint("job-broken") is False
    assert asyncio.run(graph.ahas_pending_checkpoint("job-broken")) is False


# ── D3：schema 脚本统一 JSON 错误路径 ───────────────────────────────────────


def test_schema_script_reports_missing_postgres_package_as_json(tmp_path):
    if checkpointing.postgres_saver_available():
        pytest.skip("langgraph-checkpoint-postgres is installed in this environment")
    repo_root = Path(__file__).resolve().parents[1]
    env = {key: value for key, value in os.environ.items() if key != checkpointing.POSTGRES_URL_ENV}
    env.update({checkpointing.BACKEND_ENV: "sqlite", checkpointing.SQLITE_PATH_ENV: str(tmp_path / "cp.sqlite")})
    result = subprocess.run(
        [sys.executable, "scripts/checkpoint_schema.py", "status", "--backend", "postgres"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "langgraph-checkpoint-postgres" in payload["error"]
    assert "Traceback" not in result.stderr
