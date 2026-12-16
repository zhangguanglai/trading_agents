#!/usr/bin/env python3
"""Offline SLO alert drill for the v0.6.0 observability loop.

Runs the three required scenarios (success rate <95%, job.overtime spike,
/healthz 503) against the real evaluator and formatter, but does not contact
Langfuse.  Channels default to dry-run; pass ``--send`` to use configured
WeCom/SMTP credentials.

Usage::

    python scripts/observability_drill.py
    python scripts/observability_drill.py --record /tmp/drill.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Allow ``python scripts/observability_drill.py`` from the repository root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api.services.observability_alert_service import (  # noqa: E402
    SloMonitor,
    SloThresholds,
    build_alert_message,
    evaluate_slo,
    notify_alerts,
)


def _success_rate_scenario(now: float):
    monitor = SloMonitor(SloThresholds(min_samples=10, cooldown_seconds=0))
    for _ in range(18):
        monitor.record_job("completed", now=now - 30)
    for _ in range(2):
        monitor.record_job("failed", now=now - 20)
    return evaluate_slo(monitor, now=now, job_id="drill-success-rate")


def _overtime_scenario(now: float):
    monitor = SloMonitor(
        SloThresholds(
            min_samples=10_000,
            overtime_window_seconds=300,
            overtime_min_count=3,
            overtime_spike_multiplier=2.0,
            cooldown_seconds=0,
        )
    )
    monitor.record_overtime(now=now - 400)  # previous window baseline
    for offset in (200, 150, 100):
        monitor.record_overtime(now=now - offset)
    return evaluate_slo(monitor, now=now, job_id="drill-overtime")


def _healthz_scenario(now: float):
    monitor = SloMonitor(SloThresholds(min_samples=10_000, cooldown_seconds=0))
    return evaluate_slo(
        monitor,
        now=now,
        healthz_status=503,
        healthz_payload={"status": "thread_pool_starved", "executor_queued": 128},
        job_id="drill-healthz",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the offline SLO alert drill")
    parser.add_argument("--record", default="", help="Path for the JSON drill record")
    parser.add_argument("--send", action="store_true", help="Send through configured channels")
    args = parser.parse_args()

    now = time.time()
    scenarios = {
        "success_rate": _success_rate_scenario(now),
        "job_overtime": _overtime_scenario(now),
        "healthz_503": _healthz_scenario(now),
    }

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "send" if args.send else "dry-run",
        "scenarios": {},
    }
    for name, alerts in scenarios.items():
        delivered = notify_alerts(alerts, dry_run=not args.send)
        report["scenarios"][name] = {
            "alert_count": len(alerts),
            "alerts": delivered,
            "rendered": [build_alert_message(alert) for alert in alerts],
        }
        for alert in delivered:
            print(f"== {name} ==")
            print(alert["message"])
            print(f"delivery: {alert['delivery']}\n")

    if args.record:
        path = Path(args.record)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"record written: {path}")

    missing = [name for name, alerts in scenarios.items() if not alerts]
    if missing:
        print(f"ERROR: scenarios without an alert: {missing}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
