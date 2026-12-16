"""SLO evaluation and alert fan-out for the observability loop.

Thresholds come from local job outcomes (the same data used by Langfuse
dashboards).  Alerts reuse the existing WeCom bot and SMTP channels and always
carry a ``job_id`` plus a Langfuse deep link so an operator can jump straight to
the trace.  Missing channels degrade to a logged dry-run instead of raising.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple
from urllib.parse import quote

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SloThresholds:
    success_rate_min: float = 0.95
    min_samples: int = 20
    rate_window_seconds: int = 3600
    overtime_window_seconds: int = 300
    overtime_spike_multiplier: float = 2.0
    overtime_min_count: int = 3
    cooldown_seconds: int = 900


@dataclass
class SloMonitor:
    """Thread-safe rolling counters for analysis success and overtime."""

    thresholds: SloThresholds = field(default_factory=SloThresholds)
    _outcomes: Deque[Tuple[float, bool]] = field(default_factory=deque, repr=False)
    _overtime: Deque[float] = field(default_factory=deque, repr=False)
    _last_alert_at: Dict[str, float] = field(default_factory=dict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record_job(self, status: str, *, overtime: bool = False, now: Optional[float] = None) -> None:
        ts = time.time() if now is None else now
        with self._lock:
            self._outcomes.append((ts, status == "completed"))
            if overtime:
                self._overtime.append(ts)
            self._prune(ts)

    def record_overtime(self, now: Optional[float] = None) -> None:
        ts = time.time() if now is None else now
        with self._lock:
            self._overtime.append(ts)
            self._prune(ts)

    def _prune(self, now: float) -> None:
        rate_cutoff = now - self.thresholds.rate_window_seconds
        while self._outcomes and self._outcomes[0][0] < rate_cutoff:
            self._outcomes.popleft()
        overtime_cutoff = now - 2 * self.thresholds.overtime_window_seconds
        while self._overtime and self._overtime[0] < overtime_cutoff:
            self._overtime.popleft()

    def snapshot(self, now: Optional[float] = None) -> Dict[str, Any]:
        ts = time.time() if now is None else now
        with self._lock:
            self._prune(ts)
            total = len(self._outcomes)
            completed = sum(1 for _, ok in self._outcomes if ok)
            current_cutoff = ts - self.thresholds.overtime_window_seconds
            current_overtime = sum(1 for event_ts in self._overtime if event_ts >= current_cutoff)
            previous_overtime = sum(
                1
                for event_ts in self._overtime
                if ts - 2 * self.thresholds.overtime_window_seconds <= event_ts < current_cutoff
            )
            return {
                "total": total,
                "completed": completed,
                "failed": total - completed,
                "success_rate": (completed / total) if total else None,
                "overtime_current": current_overtime,
                "overtime_previous": previous_overtime,
            }

    def should_alert(self, kind: str, now: float) -> bool:
        with self._lock:
            last = self._last_alert_at.get(kind, 0.0)
            if now - last < self.thresholds.cooldown_seconds:
                return False
            self._last_alert_at[kind] = now
            return True


_GLOBAL_MONITOR: Optional[SloMonitor] = None
_GLOBAL_LOCK = threading.Lock()


def get_slo_monitor() -> SloMonitor:
    global _GLOBAL_MONITOR
    with _GLOBAL_LOCK:
        if _GLOBAL_MONITOR is None:
            _GLOBAL_MONITOR = SloMonitor()
        return _GLOBAL_MONITOR


def reset_slo_monitor() -> None:
    global _GLOBAL_MONITOR
    with _GLOBAL_LOCK:
        _GLOBAL_MONITOR = None


def record_job_outcome(status: str, *, overtime: bool = False) -> None:
    """Best-effort hook called by the job runner; never raises."""
    try:
        monitor = get_slo_monitor()
        monitor.record_job(status)
        if overtime:
            monitor.record_overtime()
    except Exception:  # pragma: no cover - defensive
        pass


def trace_url_for_job(job_id: Optional[str]) -> str:
    """Build the Langfuse trace link from an env-provided URL template."""
    template = os.getenv("TA_LANGFUSE_TRACE_URL_TEMPLATE", "").strip()
    if not template:
        return ""
    return template.replace("{job_id}", quote(str(job_id or ""), safe=""))


def evaluate_slo(
    monitor: SloMonitor,
    *,
    now: Optional[float] = None,
    healthz_status: Optional[int] = None,
    healthz_payload: Optional[Dict[str, Any]] = None,
    job_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return the alerts that should fire right now (cooldown applied)."""
    ts = time.time() if now is None else now
    snapshot = monitor.snapshot(now=ts)
    alerts: List[Dict[str, Any]] = []

    success_rate = snapshot["success_rate"]
    if (
        snapshot["total"] >= monitor.thresholds.min_samples
        and success_rate is not None
        and success_rate < monitor.thresholds.success_rate_min
        and monitor.should_alert("success_rate", ts)
    ):
        alerts.append(
            {
                "kind": "success_rate",
                "severity": "critical",
                "job_id": job_id,
                "detail": (
                    f"近 {monitor.thresholds.rate_window_seconds}s 成功率 {success_rate:.1%} "
                    f"低于 {monitor.thresholds.success_rate_min:.0%}"
                    f"（completed={snapshot['completed']}, failed={snapshot['failed']}）"
                ),
            }
        )

    baseline = max(snapshot["overtime_previous"], 1)
    if (
        snapshot["overtime_current"] >= monitor.thresholds.overtime_min_count
        and snapshot["overtime_current"] >= baseline * monitor.thresholds.overtime_spike_multiplier
        and monitor.should_alert("job_overtime", ts)
    ):
        alerts.append(
            {
                "kind": "job_overtime",
                "severity": "warning",
                "job_id": job_id,
                "detail": (
                    f"job.overtime 突增：最近 {monitor.thresholds.overtime_window_seconds}s "
                    f"{snapshot['overtime_current']} 次，上一窗口 {snapshot['overtime_previous']} 次"
                ),
            }
        )

    if healthz_status == 503 and monitor.should_alert("healthz", ts):
        executor_queued = (healthz_payload or {}).get("executor_queued")
        alerts.append(
            {
                "kind": "healthz_503",
                "severity": "critical",
                "job_id": job_id,
                "detail": f"/healthz 返回 503（executor_queued={executor_queued}）",
            }
        )
    return alerts


def build_alert_message(alert: Dict[str, Any]) -> str:
    job_id = str(alert.get("job_id") or "-")
    trace_url = trace_url_for_job(job_id if job_id != "-" else None)
    if trace_url:
        trace_line = f"Langfuse 排查: {trace_url}"
    else:
        trace_line = (
            "Langfuse 排查: 请配置 TA_LANGFUSE_TRACE_URL_TEMPLATE"
            "（示例 http://<langfuse-host>/trace/{job_id}）"
        )
    return "\n".join(
        [
            "[TradingAgents SLO 告警]",
            f"类型: {alert.get('kind')} ({alert.get('severity', 'warning')})",
            f"job_id: {job_id}",
            f"详情: {alert.get('detail', '')}",
            trace_line,
        ]
    )


def send_alert(message: str, *, subject: str = "[TradingAgents] SLO 告警") -> Dict[str, str]:
    """Fan out one alert through the existing WeCom/SMTP channels."""
    result: Dict[str, str] = {"wecom": "skipped", "email": "skipped"}
    webhook = os.getenv("TA_ALERT_WECOM_WEBHOOK", "").strip()
    email_to = os.getenv("TA_ALERT_EMAIL_TO", "").strip()

    if webhook:
        try:
            from api.services.wecom_notification_service import send_message

            result["wecom"] = "sent" if send_message(message, webhook) else "failed"
        except Exception as exc:
            result["wecom"] = f"failed:{type(exc).__name__}"

    if email_to:
        try:
            from api.services.email_report_service import send_plain_email

            result["email"] = "sent" if send_plain_email(email_to, subject, message) else "failed"
        except Exception as exc:
            result["email"] = f"failed:{type(exc).__name__}"
    return result


def notify_alerts(alerts: List[Dict[str, Any]], *, dry_run: bool = False) -> List[Dict[str, Any]]:
    """Send evaluated alerts; ``dry_run`` only formats without network calls."""
    delivered: List[Dict[str, Any]] = []
    for alert in alerts:
        message = build_alert_message(alert)
        if dry_run:
            delivery = {"wecom": "dry-run", "email": "dry-run"}
        else:
            delivery = send_alert(message)
        logger.warning("[SLO] %s | delivery=%s", alert.get("kind"), delivery)
        delivered.append({**alert, "message": message, "delivery": delivery})
    return delivered


def probe_healthz(url: Optional[str] = None) -> Tuple[Optional[int], Dict[str, Any]]:
    """Probe /healthz locally; returns ``(status_code, payload)``."""
    target = (url or os.getenv("TA_ALERT_HEALTHZ_URL", "")).strip()
    if not target:
        target = "http://127.0.0.1:8000/healthz"
    try:
        import requests

        response = requests.get(target, timeout=5)
        payload: Dict[str, Any] = {}
        try:
            payload = response.json()
        except Exception:
            payload = {}
        return response.status_code, payload
    except Exception as exc:
        logger.warning("[SLO] healthz probe failed: %s", type(exc).__name__)
        return None, {"error": type(exc).__name__}
