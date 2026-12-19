"""Сбор событий Kubernetes по подам и PVC сценария (issue #123).

События нужны, чтобы в отчёт попадали OOM, eviction, ошибки монтирования и
расширения PVC, а не только итоговые статусы подов. Фильтр по имени объекта:
у вариантов имена подов и PVC содержат имя варианта (`cnpg`, `zalando`,
`percona`, `stackgres`), а у Zalando PVC называются `pgdata-zalando-*`.
"""

from __future__ import annotations

import time
from typing import Any

from lab.cluster import Kubectl, KubectlError


def scenario_events(
    kubectl: Kubectl,
    needles: list[str],
    *,
    since_epoch: float,
    limit: int = 80,
) -> list[dict[str, Any]]:
    """События namespace за время сценария по объектам с нужными именами."""

    try:
        raw = kubectl.json(["get", "events"], namespace=kubectl.namespace, timeout=30)
    except (KubectlError, TimeoutError):
        return []
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since_epoch - 1))
    needles = [item for item in needles if item]
    events: list[dict[str, Any]] = []
    for item in raw.get("items") or []:
        involved = item.get("involvedObject") or {}
        name = str(involved.get("name") or "")
        if not any(needle in name for needle in needles):
            continue
        timestamp = str(
            item.get("lastTimestamp")
            or item.get("eventTime")
            or item.get("firstTimestamp")
            or ""
        )
        if timestamp and timestamp < since:
            continue
        events.append(
            {
                "type": item.get("type"),
                "reason": item.get("reason"),
                "object": f"{involved.get('kind', '')}/{name}",
                "message": str(item.get("message") or "")[:300],
                "count": item.get("count"),
                "lastTimestamp": timestamp,
            }
        )
    events.sort(key=lambda item: str(item.get("lastTimestamp") or ""))
    return events[-limit:]
