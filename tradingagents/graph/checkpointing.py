"""Persistent LangGraph checkpointer for the analysis graph (issue #33).

The graph used to be compiled against a class-level ``MemorySaver``, so
checkpoints only lived in process memory: a restart or a second container could
neither list nor resume a job, and an interrupted run had to start over.

This module resolves the saver from the environment and hands the graph a
storage-backed checkpointer.

Backends (``TA_CHECKPOINT_BACKEND``):

* ``auto`` (default): Postgres when ``TA_CHECKPOINT_POSTGRES_URL`` (or a
  ``postgresql://`` ``DATABASE_URL``) is configured *and* the optional
  ``langgraph-checkpoint-postgres`` package is installed; SQLite when no
  Postgres URL is configured.  A configured URL without the package fails
  loudly instead of silently storing checkpoints on a single host.
* ``postgres``: require Postgres.  Raises :class:`CheckpointConfigurationError`
  when the URL or the package is missing.
* ``sqlite``: ``langgraph-checkpoint-sqlite`` in WAL mode (single host only).
* ``memory``: explicit opt-out; ephemeral runs and unit tests only.

``thread_id`` stays ``job_id`` so checkpoints, the ``jobs`` table and the
Langfuse trace share one correlation key.  See
``docs/CHECKPOINT_PERSISTENCE.md`` for the fallback conditions and the switch
procedure.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import random
import sqlite3
import threading
from contextlib import AsyncExitStack, ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Iterator, List, Mapping, Optional, Sequence
from urllib.parse import urlsplit, urlunsplit

from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple
from langchain_core.runnables import RunnableConfig

logger = logging.getLogger(__name__)

BACKEND_ENV = "TA_CHECKPOINT_BACKEND"
SQLITE_PATH_ENV = "TA_CHECKPOINT_SQLITE_PATH"
POSTGRES_URL_ENV = "TA_CHECKPOINT_POSTGRES_URL"
WAL_ENV = "TA_CHECKPOINT_WAL"

#: Bump when the checkpoint payload contract changes (see the migration notes).
CHECKPOINT_SCHEMA_VERSION = "1"

DEFAULT_SQLITE_PATH = os.path.join("data", "checkpoints.sqlite")

#: SQLite permits exactly one writer; wait instead of failing when a second
#: process/connection holds the write lock.
SQLITE_BUSY_TIMEOUT_MS = 5000

VALID_BACKENDS = frozenset({"auto", "postgres", "sqlite", "memory"})

_META_TABLE = "checkpoint_meta"


class CheckpointConfigurationError(RuntimeError):
    """Raised when an explicitly requested checkpoint backend is unavailable."""


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _is_postgres_url(url: str) -> bool:
    return url.split(":", 1)[0].lower() in {"postgres", "postgresql"}


def redact_url(url: str) -> str:
    """Hide the password of a database URL before logging/exposing it."""
    if not url or "://" not in url:
        return url or ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    if parts.password is None:
        return url
    netloc = parts.netloc.replace(f":{parts.password}@", ":***@", 1)
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def postgres_saver_available() -> bool:
    """True when the optional Postgres saver (and its driver) can be imported."""
    return bool(importlib.util.find_spec("langgraph.checkpoint.postgres") and importlib.util.find_spec("psycopg"))


def _package_version(name: str) -> str:
    try:
        from importlib.metadata import version

        return version(name)
    except Exception:  # pragma: no cover - metadata is best effort
        return "unknown"


@dataclass(frozen=True)
class CheckpointSettings:
    """Resolved checkpoint storage configuration."""

    backend: str
    requested: str
    sqlite_path: str = ""
    postgres_url: str = ""
    wal_enabled: bool = True
    schema_version: str = CHECKPOINT_SCHEMA_VERSION
    #: Set when the resolved backend had to deviate from the configured one
    #: (currently: Postgres URL configured but the optional saver is missing).
    #: Consumers fail loudly instead of running on a backend the operator did
    #: not ask for, which would silently break cross-host resume.
    degraded_reason: str = ""

    @property
    def cache_key(self) -> str:
        return f"{self.backend}:{self.target}"

    @property
    def target(self) -> str:
        """Human readable storage target (never contains credentials)."""
        if self.backend == "postgres":
            return redact_url(self.postgres_url)
        if self.backend == "sqlite":
            return self.sqlite_path
        return "memory"


def resolve_settings(config: Optional[Mapping[str, Any]] = None) -> CheckpointSettings:
    """Resolve backend/path/url from the environment (config overrides win)."""
    config = config or {}
    requested = (_env(BACKEND_ENV) or str(config.get("checkpoint_backend") or "") or "auto").strip().lower()
    if requested not in VALID_BACKENDS:
        logger.warning("[Checkpoint] Unknown backend %r; using auto", requested)
        requested = "auto"

    postgres_url = _env(POSTGRES_URL_ENV) or str(config.get("checkpoint_postgres_url") or "")
    if not postgres_url:
        database_url = (os.getenv("DATABASE_URL") or "").strip()
        if _is_postgres_url(database_url):
            postgres_url = database_url

    sqlite_path = _env(SQLITE_PATH_ENV) or str(config.get("checkpoint_sqlite_path") or "")
    sqlite_path = sqlite_path or DEFAULT_SQLITE_PATH

    wal_raw = _env(WAL_ENV)
    wal_enabled = True if not wal_raw else wal_raw.lower() not in {"0", "false", "no", "off"}

    degraded_reason = ""
    if requested == "auto":
        if postgres_url and not postgres_saver_available():
            # Never silently fall back: on a multi-host deployment SQLite would
            # look healthy while "shared checkpoints" no longer hold.
            backend = "sqlite"
            degraded_reason = (
                f"{POSTGRES_URL_ENV}/DATABASE_URL points to Postgres but "
                "'langgraph-checkpoint-postgres' (and psycopg) is not installed; "
                "install it, or set TA_CHECKPOINT_BACKEND=sqlite to opt into single-host storage"
            )
        else:
            backend = "postgres" if postgres_url else "sqlite"
    else:
        backend = requested

    return CheckpointSettings(
        backend=backend,
        requested=requested,
        sqlite_path=sqlite_path,
        postgres_url=postgres_url,
        wal_enabled=wal_enabled,
        degraded_reason=degraded_reason,
    )


def _ensure_parent_dir(path: str) -> None:
    parent = Path(path).expanduser().resolve().parent
    parent.mkdir(parents=True, exist_ok=True)


class PersistentCheckpointer(BaseCheckpointSaver[str]):
    """Storage-backed saver that serves both the sync and the async graph API.

    The API runner reaches the graph through ``graph.astream`` (event loop) while
    the CLI/backtest path uses ``graph.invoke`` from a worker thread.  LangGraph's
    SQLite/Postgres savers are single-mode (``SqliteSaver`` has no async methods,
    ``AsyncSqliteSaver`` must be created inside a running loop), so this wrapper
    opens the matching saver lazily per call style and keeps both pointed at the
    same storage.
    """

    def __init__(self, settings: CheckpointSettings) -> None:
        super().__init__()
        self.settings = settings
        self._sync_saver: Optional[BaseCheckpointSaver] = None
        self._async_saver: Optional[BaseCheckpointSaver] = None
        self._sync_stack: Optional[ExitStack] = None
        self._async_stack: Optional[AsyncExitStack] = None
        self._sync_sqlite_conn: Optional[sqlite3.Connection] = None
        self._sync_lock = threading.Lock()
        self._async_lock: Optional[asyncio.Lock] = None
        self._async_loop: Optional[asyncio.AbstractEventLoop] = None

    # ── Connection lifecycle ────────────────────────────────────────────────

    def _open_sync(self) -> BaseCheckpointSaver:
        with self._sync_lock:
            if self._sync_saver is not None:
                return self._sync_saver
            if self.settings.backend == "postgres":
                from langgraph.checkpoint.postgres import PostgresSaver

                self._sync_stack = ExitStack()
                saver = self._sync_stack.enter_context(PostgresSaver.from_conn_string(self.settings.postgres_url))
                saver.setup()
            else:
                from langgraph.checkpoint.sqlite import SqliteSaver

                _ensure_parent_dir(self.settings.sqlite_path)
                conn = sqlite3.connect(
                    self.settings.sqlite_path,
                    check_same_thread=False,
                    timeout=SQLITE_BUSY_TIMEOUT_MS / 1000,
                )
                self._apply_sqlite_pragmas(conn)
                self._sync_sqlite_conn = conn
                saver = SqliteSaver(conn)
                saver.setup()
            self._sync_saver = saver
            logger.info(
                "[Checkpoint] Opened sync saver (backend=%s, target=%s)",
                self.settings.backend,
                self.settings.target,
            )
            return saver

    async def _open_async(self) -> BaseCheckpointSaver:
        loop = asyncio.get_running_loop()
        if self._async_saver is not None and self._async_loop is loop:
            return self._async_saver
        if self._async_loop is not loop:
            # A second event loop (tests, reloaded worker) cannot reuse an
            # aiosqlite/psycopg connection bound to the previous loop.
            self._async_saver = None
            self._async_stack = None
            self._async_lock = asyncio.Lock()
            self._async_loop = loop
        if self._async_lock is None:  # pragma: no cover - defensive
            self._async_lock = asyncio.Lock()
        async with self._async_lock:
            if self._async_saver is not None and self._async_loop is loop:
                return self._async_saver
            if self.settings.backend == "postgres":
                from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

                self._async_stack = AsyncExitStack()
                saver = await self._async_stack.enter_async_context(
                    AsyncPostgresSaver.from_conn_string(self.settings.postgres_url)
                )
                await saver.setup()
            else:
                import aiosqlite
                from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

                _ensure_parent_dir(self.settings.sqlite_path)
                conn = await aiosqlite.connect(self.settings.sqlite_path)
                await conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
                if self.settings.wal_enabled:
                    await conn.execute("PRAGMA journal_mode=WAL")
                await conn.execute("PRAGMA synchronous=NORMAL")
                await conn.commit()
                saver = AsyncSqliteSaver(conn)
                await saver.setup()
            self._async_saver = saver
            logger.info(
                "[Checkpoint] Opened async saver (backend=%s, target=%s)",
                self.settings.backend,
                self.settings.target,
            )
            return saver

    def _apply_sqlite_pragmas(self, conn: sqlite3.Connection) -> None:
        conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        if self.settings.wal_enabled:
            # WAL lets a second instance read while a writer is active, which is
            # what "multiple workers share one checkpoint store" needs on SQLite.
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.commit()

    def close(self) -> None:
        """Release the savers without awaiting (sync callers, process exit).

        The aiosqlite connection owns a non-daemon thread; leaving it open makes
        interpreter shutdown hang forever after a job used ``astream``.  Its
        ``stop()`` is synchronous (it queues a close command), so it can be
        released here.  Postgres async connections are closed by :meth:`aclose`
        from the API shutdown hook.
        """
        self._stop_async_sqlite()
        with self._sync_lock:
            if self._sync_sqlite_conn is not None:
                try:
                    self._sync_sqlite_conn.close()
                except Exception:  # pragma: no cover - closing is best effort
                    logger.debug("[Checkpoint] Could not close sqlite connection", exc_info=True)
                self._sync_sqlite_conn = None
            if self._sync_stack is not None:
                try:
                    self._sync_stack.close()
                except Exception:  # pragma: no cover
                    logger.debug("[Checkpoint] Could not close postgres connection", exc_info=True)
                self._sync_stack = None
            self._sync_saver = None

    def _stop_async_sqlite(self) -> None:
        saver, self._async_saver = self._async_saver, None
        if saver is None or self.settings.backend != "sqlite":
            return
        conn = getattr(saver, "conn", None)
        stop = getattr(conn, "stop", None)
        if callable(stop):
            try:
                stop()
            except Exception:  # pragma: no cover - best effort
                logger.debug("[Checkpoint] Could not stop aiosqlite thread", exc_info=True)

    async def aclose(self) -> None:
        """Close both savers, awaiting the async one (API shutdown hook)."""
        saver, self._async_saver = self._async_saver, None
        stack, self._async_stack = self._async_stack, None
        self._async_loop = None
        try:
            if stack is not None:
                await stack.aclose()
            elif saver is not None:
                conn = getattr(saver, "conn", None)
                close = getattr(conn, "close", None)
                if callable(close):
                    await close()
        except Exception:  # pragma: no cover - shutdown is best effort
            logger.debug("[Checkpoint] Could not close async saver", exc_info=True)
        self.close()

    def describe(self) -> Dict[str, Any]:
        return {
            "backend": self.settings.backend,
            "requested": self.settings.requested,
            "target": self.settings.target,
            "wal": self.settings.wal_enabled if self.settings.backend == "sqlite" else None,
            "schema_version": self.settings.schema_version,
            "degraded_reason": self.settings.degraded_reason,
        }

    # ── Sync API ────────────────────────────────────────────────────────────

    def get_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        return self._open_sync().get_tuple(config)

    def list(
        self,
        config: Optional[RunnableConfig],
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ) -> Iterator[CheckpointTuple]:
        return self._open_sync().list(config, filter=filter, before=before, limit=limit)

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Dict[str, Any],
        metadata: Dict[str, Any],
        new_versions: Any,
    ) -> RunnableConfig:
        return self._open_sync().put(config, checkpoint, metadata, new_versions)

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        self._open_sync().put_writes(config, writes, task_id, task_path)

    def delete_thread(self, thread_id: str) -> None:
        self._open_sync().delete_thread(thread_id)

    def get_next_version(self, current: Optional[str], channel: None = None) -> str:
        """Same monotonic version scheme as the bundled SQLite/Postgres savers."""
        if current is None:
            current_v = 0
        elif isinstance(current, int):
            current_v = current
        else:
            current_v = int(str(current).split(".")[0])
        return f"{current_v + 1:032}.{random.random():016}"

    # ── Async API ───────────────────────────────────────────────────────────

    async def aget_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        saver = await self._open_async()
        return await saver.aget_tuple(config)

    async def alist(
        self,
        config: Optional[RunnableConfig],
        *,
        filter: Optional[Dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ) -> AsyncIterator[CheckpointTuple]:
        saver = await self._open_async()
        async for item in saver.alist(config, filter=filter, before=before, limit=limit):
            yield item

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Dict[str, Any],
        metadata: Dict[str, Any],
        new_versions: Any,
    ) -> RunnableConfig:
        saver = await self._open_async()
        return await saver.aput(config, checkpoint, metadata, new_versions)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        saver = await self._open_async()
        await saver.aput_writes(config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id: str) -> None:
        saver = await self._open_async()
        await saver.adelete_thread(thread_id)


# ── Process-wide registry ───────────────────────────────────────────────────

_CHECKPOINTERS: Dict[str, BaseCheckpointSaver] = {}


def get_checkpointer(config: Optional[Mapping[str, Any]] = None) -> BaseCheckpointSaver:
    """Return the process checkpointer for the resolved settings.

    Caching per storage target keeps one open connection per process while still
    letting tests (or a backtest config) point at a different database.
    """
    settings = resolve_settings(config)
    key = settings.cache_key
    cached = _CHECKPOINTERS.get(key)
    if cached is not None:
        return cached

    if settings.degraded_reason:
        # Explicit failure (issue #33 D4): a silent SQLite fallback would make
        # "shared checkpoints across instances" look fine while being local-only.
        raise CheckpointConfigurationError(settings.degraded_reason)

    if settings.backend == "memory":
        from langgraph.checkpoint.memory import MemorySaver

        logger.warning("[Checkpoint] Using in-memory saver; checkpoints are lost on restart")
        checkpointer: BaseCheckpointSaver = MemorySaver()
    elif settings.backend == "postgres":
        if not settings.postgres_url:
            raise CheckpointConfigurationError(
                f"{POSTGRES_URL_ENV} (or a postgresql:// DATABASE_URL) is required for the postgres backend"
            )
        if not postgres_saver_available():
            raise CheckpointConfigurationError(
                "The postgres backend needs 'pip install langgraph-checkpoint-postgres psycopg'"
            )
        checkpointer = PersistentCheckpointer(settings)
    else:
        try:
            if settings.sqlite_path != ":memory:":
                _ensure_parent_dir(settings.sqlite_path)
            checkpointer = PersistentCheckpointer(settings)
        except OSError as exc:
            if settings.requested != "sqlite":
                logger.error(
                    "[Checkpoint] Cannot use %s (%s); falling back to in-memory saver. "
                    "Interrupted jobs will NOT be resumable.",
                    settings.sqlite_path,
                    exc,
                )
                from langgraph.checkpoint.memory import MemorySaver

                checkpointer = MemorySaver()
            else:
                raise CheckpointConfigurationError(
                    f"checkpoint sqlite path {settings.sqlite_path!r} is not writable"
                ) from exc

    _CHECKPOINTERS[key] = checkpointer
    logger.info(
        "[Checkpoint] backend=%s target=%s (langgraph-checkpoint-sqlite %s)",
        settings.backend,
        settings.target,
        _package_version("langgraph-checkpoint-sqlite"),
    )
    return checkpointer


def reset_checkpointer() -> None:
    """Close and forget cached checkpointers (tests, shutdown, config change).

    Closing matters for process exit: an ``aiosqlite`` connection runs a
    non-daemon thread, so a process that used ``astream`` would otherwise hang
    forever on interpreter shutdown.
    """
    for checkpointer in list(_CHECKPOINTERS.values()):
        close = getattr(checkpointer, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # pragma: no cover - shutdown is best effort
                logger.debug("[Checkpoint] Could not close checkpointer", exc_info=True)
    _CHECKPOINTERS.clear()


async def areset_checkpointer() -> None:
    """Async variant of :func:`reset_checkpointer` (awaits the async saver close)."""
    for checkpointer in list(_CHECKPOINTERS.values()):
        aclose = getattr(checkpointer, "aclose", None)
        try:
            if callable(aclose):
                await aclose()
            else:  # pragma: no cover - MemorySaver has nothing to close
                close = getattr(checkpointer, "close", None)
                if callable(close):
                    close()
        except Exception:  # pragma: no cover - shutdown is best effort
            logger.debug("[Checkpoint] Could not close checkpointer", exc_info=True)
    _CHECKPOINTERS.clear()


def describe_checkpointer(checkpointer: BaseCheckpointSaver) -> Dict[str, Any]:
    describe = getattr(checkpointer, "describe", None)
    if callable(describe):
        return describe()
    return {"backend": "memory", "requested": "memory", "target": "memory", "wal": None}


# ── Thread (job_id) inspection ──────────────────────────────────────────────


def thread_config(thread_id: str) -> RunnableConfig:
    return {"configurable": {"thread_id": thread_id}}


def _checkpoint_entry(checkpoint_tuple: CheckpointTuple) -> Dict[str, Any]:
    config = checkpoint_tuple.config or {}
    parent = checkpoint_tuple.parent_config or {}
    metadata = checkpoint_tuple.metadata or {}
    checkpoint = checkpoint_tuple.checkpoint or {}
    return {
        "checkpoint_id": (config.get("configurable") or {}).get("checkpoint_id"),
        "parent_checkpoint_id": (parent.get("configurable") or {}).get("checkpoint_id"),
        "step": metadata.get("step"),
        "source": metadata.get("source"),
        "created_at": checkpoint.get("ts"),
        "pending_writes": len(checkpoint_tuple.pending_writes or []),
    }


def list_thread_checkpoints(
    checkpointer: BaseCheckpointSaver, thread_id: str, *, limit: int = 50
) -> List[Dict[str, Any]]:
    """Checkpoint history for one job (newest first); survives a restart."""
    return [_checkpoint_entry(item) for item in checkpointer.list(thread_config(thread_id), limit=limit)]


async def alist_thread_checkpoints(
    checkpointer: BaseCheckpointSaver, thread_id: str, *, limit: int = 50
) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    async for item in checkpointer.alist(thread_config(thread_id), limit=limit):
        entries.append(_checkpoint_entry(item))
    return entries


def get_checkpoint_snapshot(compiled_graph: Any, thread_id: str) -> Any:
    """Latest graph snapshot for ``thread_id`` (``None`` when nothing is stored)."""
    return compiled_graph.get_state(thread_config(thread_id))


async def aget_checkpoint_snapshot(compiled_graph: Any, thread_id: str) -> Any:
    return await compiled_graph.aget_state(thread_config(thread_id))


def has_pending_checkpoint(compiled_graph: Any, thread_id: str) -> bool:
    """True when the stored checkpoint still has nodes left to run.

    A closed thread (all nodes finished) is *not* resumable: LangGraph would
    treat the next invocation as a new turn, so the caller should send the
    initial state again instead of ``None``.
    """
    try:
        snapshot = get_checkpoint_snapshot(compiled_graph, thread_id)
    except Exception:  # pragma: no cover - inspection must never fail a job
        logger.debug("[Checkpoint] Could not read state for %s", thread_id, exc_info=True)
        return False
    return snapshot is not None and bool(getattr(snapshot, "next", ()))


async def ahas_pending_checkpoint(compiled_graph: Any, thread_id: str) -> bool:
    try:
        snapshot = await aget_checkpoint_snapshot(compiled_graph, thread_id)
    except Exception:  # pragma: no cover
        logger.debug("[Checkpoint] Could not read state for %s", thread_id, exc_info=True)
        return False
    return snapshot is not None and bool(getattr(snapshot, "next", ()))


async def adiscard_thread(checkpointer: BaseCheckpointSaver, thread_id: str) -> bool:
    """Drop the checkpoints of a finished run before a retry starts over.

    A retry reuses ``job_id`` (hence the thread).  Running a fresh turn on top of
    a closed thread would merge the new values into the old state, and reducer
    channels (``analyst_traces``/``messages`` with ``operator.add``) would
    double-append the previous attempt.  Returns True when something was removed.
    """
    config = thread_config(thread_id)
    if await checkpointer.aget_tuple(config) is None:
        return False
    await checkpointer.adelete_thread(thread_id)
    logger.info("[Checkpoint] Cleared previous attempt for thread %s", thread_id)
    return True


# ── Schema management (init / upgrade / rollback) ───────────────────────────


@dataclass
class SchemaReport:
    """Outcome of a checkpoint schema operation."""

    backend: str
    target: str
    tables: Dict[str, bool] = field(default_factory=dict)
    meta: Dict[str, str] = field(default_factory=dict)
    checkpoint_rows: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "backend": self.backend,
            "target": self.target,
            "tables": dict(self.tables),
            "meta": dict(self.meta),
            "checkpoint_rows": self.checkpoint_rows,
        }


#: Tables owned by the bundled savers; dropping them is the rollback path.
CHECKPOINT_TABLES = ("checkpoints", "writes", "checkpoint_blobs", "checkpoint_writes", _META_TABLE)


def _sqlalchemy_url(settings: CheckpointSettings) -> str:
    if settings.backend == "postgres":
        return settings.postgres_url
    return f"sqlite:///{settings.sqlite_path}"


def _engine(settings: CheckpointSettings):
    from sqlalchemy import create_engine

    return create_engine(_sqlalchemy_url(settings))


def init_checkpoint_schema(settings: Optional[CheckpointSettings] = None) -> Dict[str, Any]:
    """Create the checkpoint tables and record the schema version (idempotent)."""
    settings = settings or resolve_settings()
    if settings.backend == "memory":
        raise CheckpointConfigurationError("the memory backend has no schema to initialise")

    saver = PersistentCheckpointer(settings)
    saver._open_sync().setup()
    saver.close()

    from sqlalchemy import text

    engine = _engine(settings)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    f"CREATE TABLE IF NOT EXISTS {_META_TABLE} "
                    "(key VARCHAR(64) PRIMARY KEY, value TEXT, updated_at VARCHAR(40))"
                )
            )
            values = {
                "schema_version": settings.schema_version,
                "backend": settings.backend,
                "langgraph_checkpoint_version": _package_version("langgraph-checkpoint"),
                "updated_at": _utc_now_iso(),
            }
            for key, value in values.items():
                conn.execute(
                    text(
                        f"INSERT INTO {_META_TABLE} (key, value, updated_at) VALUES (:key, :value, :updated_at) "
                        "ON CONFLICT (key) DO UPDATE SET value = :value, updated_at = :updated_at"
                    ),
                    {"key": key, "value": value, "updated_at": values["updated_at"]},
                )
    finally:
        engine.dispose()
    return checkpoint_schema_status(settings).as_dict()


def drop_checkpoint_schema(settings: Optional[CheckpointSettings] = None) -> Dict[str, Any]:
    """Rollback: drop every checkpoint table (checkpoint history is lost)."""
    settings = settings or resolve_settings()
    if settings.backend == "memory":
        raise CheckpointConfigurationError("the memory backend has no schema to drop")
    from sqlalchemy import inspect, text

    engine = _engine(settings)
    try:
        existing = set(inspect(engine).get_table_names())
        with engine.begin() as conn:
            for table in CHECKPOINT_TABLES:
                if table in existing:
                    conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
    finally:
        engine.dispose()
    return checkpoint_schema_status(settings).as_dict()


def checkpoint_schema_status(settings: Optional[CheckpointSettings] = None) -> SchemaReport:
    """Report table presence, recorded schema version and stored checkpoint count."""
    settings = settings or resolve_settings()
    report = SchemaReport(backend=settings.backend, target=settings.target)
    if settings.backend == "memory":
        return report

    from sqlalchemy import inspect, text

    engine = _engine(settings)
    try:
        existing = set(inspect(engine).get_table_names())
        report.tables = {table: table in existing for table in CHECKPOINT_TABLES}
        with engine.connect() as conn:
            if report.tables.get(_META_TABLE):
                for key, value in conn.execute(text(f"SELECT key, value FROM {_META_TABLE}")).fetchall():
                    report.meta[str(key)] = str(value)
            if report.tables.get("checkpoints"):
                report.checkpoint_rows = int(conn.execute(text("SELECT COUNT(*) FROM checkpoints")).scalar() or 0)
    finally:
        engine.dispose()
    return report


def _utc_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")
