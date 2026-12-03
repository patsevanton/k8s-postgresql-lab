"""Нагрузочный профиль pgbench через сервис primary.

Профиль отвечает на вопрос «что стенд держит на нагрузке», а не «переживает
ли он отказ»: отказ проверяет `rpo` и сценарии Chaos Mesh. pgbench держит
постоянные соединения, готовит операторы (`-M prepared`) и пишет один INSERT
на транзакцию, поэтому TPS и перцентили отражают настоящий клиентский путь,
а не стоимость нового подключения.

pgbench пишет по строке на транзакцию в лог: `<client> <trx> <latency_us>
<script> <epoch> <us>`. Перцентили считаются по третьей колонке уже в поде
(`sort -n`), поэтому наружу не нужно тащить файлы: под завершается и
`kubectl exec` в него уже не работает.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from lab.cluster import Kubectl, KubectlError

LOAD_SCRIPT = r"""#!/bin/bash
set -u
log_prefix=/tmp/pgbench
# Без очистки pgbench дописывает в старые файлы, и перцентили смешиваются
# с прошлым прогоном.
rm -f "$log_prefix".*
echo "START $(date +%s.%N)"
pgbench -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$PGDATABASE" \
  -n -c "$CLIENTS" -j "$JOBS" -T "$DURATION" -M prepared \
  --progress=15 \
  -l --log-prefix="$log_prefix" \
  -f /scripts/load.sql
rc=$?
echo "STOP $(date +%s.%N) RC $rc"

awk '{print $3}' "$log_prefix".* 2>/dev/null | sort -n -S 256M > /tmp/latency.txt
total=$(wc -l < /tmp/latency.txt)
if [ "$total" -gt 0 ]; then
  p50=$(sed -n "$(( (total * 50 + 99) / 100 ))p" /tmp/latency.txt)
  p95=$(sed -n "$(( (total * 95 + 99) / 100 ))p" /tmp/latency.txt)
  p99=$(sed -n "$(( (total * 99 + 99) / 100 ))p" /tmp/latency.txt)
  max=$(tail -1 /tmp/latency.txt)
  echo "LATENCY count=$total p50_us=$p50 p95_us=$p95 p99_us=$p99 max_us=$max"
fi
exit "$rc"
"""


@dataclass(frozen=True)
class LoadConfig:
    namespace: str = "postgresql-lab"
    name: str = "e2e-load"
    image: str = "postgres:18.7-bookworm"
    clients: int = 32
    jobs: int = 8
    seconds: int = 300
    payload_bytes: int = 1024
    node_name: str | None = None
    service_host: str = ""
    service_port: int = 5432
    user: str = "lab"
    database: str = "lab"
    password: str = ""


@dataclass(frozen=True)
class LoadResult:
    rc: int
    started_at: float | None
    stopped_at: float | None
    tps: float | None
    latency_avg_ms: float | None
    latency_stddev_ms: float | None
    transactions: int | None
    failed: int | None
    latency_count: int | None
    p50_us: int | None
    p95_us: int | None
    p99_us: int | None
    max_us: int | None
    progress: tuple[dict[str, float], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rc": self.rc,
            "tps": _round(self.tps, 2),
            "latency_avg_ms": _round(self.latency_avg_ms, 3),
            "latency_stddev_ms": _round(self.latency_stddev_ms, 3),
            "transactions": self.transactions,
            "failed": self.failed,
            "p50_ms": _round(_us_to_ms(self.p50_us), 3),
            "p95_ms": _round(_us_to_ms(self.p95_us), 3),
            "p99_ms": _round(_us_to_ms(self.p99_us), 3),
            "max_ms": _round(_us_to_ms(self.max_us), 3),
            "latency_samples": self.latency_count,
            "duration_s": _round(
                None
                if self.started_at is None or self.stopped_at is None
                else self.stopped_at - self.started_at,
                2,
            ),
            "progress": list(self.progress),
        }


def _round(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)


def _us_to_ms(value: int | None) -> float | None:
    return None if value is None else value / 1000.0


def build_load_manifest(config: LoadConfig) -> list[dict[str, Any]]:
    load_sql = (
        "INSERT INTO e2e.load(client, payload) "
        f"VALUES (:client_id, repeat('x', {config.payload_bytes}));\n"
    )
    env = [
        {"name": "PGHOST", "value": config.service_host},
        {"name": "PGPORT", "value": str(config.service_port)},
        {"name": "PGUSER", "value": config.user},
        {"name": "PGPASSWORD", "value": config.password},
        {"name": "PGDATABASE", "value": config.database},
        {"name": "PGSSLMODE", "value": "require"},
        {"name": "PGCONNECT_TIMEOUT", "value": "3"},
        {"name": "PGOPTIONS", "value": "-c statement_timeout=30000 -c lock_timeout=5000"},
        {"name": "CLIENTS", "value": str(config.clients)},
        {"name": "JOBS", "value": str(config.jobs)},
        {"name": "DURATION", "value": str(config.seconds)},
    ]
    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "terminationGracePeriodSeconds": 0,
        "containers": [
            {
                "name": "client",
                "image": config.image,
                "imagePullPolicy": "IfNotPresent",
                "command": ["/bin/bash", "/scripts/run.sh"],
                "env": env,
                "resources": {
                    "requests": {"cpu": "200m", "memory": "128Mi"},
                    "limits": {"cpu": "1", "memory": "1Gi"},
                },
                "volumeMounts": [{"name": "scripts", "mountPath": "/scripts"}],
            }
        ],
        "volumes": [
            {
                "name": "scripts",
                "configMap": {"name": config.name, "defaultMode": 0o755},
            }
        ],
    }
    if config.node_name:
        pod_spec["nodeName"] = config.node_name
    return [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": config.name, "namespace": config.namespace},
            "data": {"load.sql": load_sql, "run.sh": LOAD_SCRIPT},
        },
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": config.name,
                "namespace": config.namespace,
                "labels": {"app.kubernetes.io/name": "e2e-load"},
            },
            "spec": pod_spec,
        },
    ]


TOTAL_RE = re.compile(r"number of transactions actually processed:\s+(\d+)")
FAILED_RE = re.compile(r"number of failed transactions:\s+(\d+)")
TPS_RE = re.compile(r"^tps = ([0-9.]+)", re.MULTILINE)
LAT_AVG_RE = re.compile(r"^latency average = ([0-9.]+) ms", re.MULTILINE)
LAT_STD_RE = re.compile(r"^latency stddev = ([0-9.]+) ms", re.MULTILINE)
LATENCY_RE = re.compile(
    r"^LATENCY count=(\d+) p50_us=(\d+) p95_us=(\d+) p99_us=(\d+) max_us=(\d+)",
    re.MULTILINE,
)
PROGRESS_RE = re.compile(
    r"^progress: ([0-9.]+) s, ([0-9.]+) tps, lat ([0-9.]+) ms stddev ([0-9.]+)",
    re.MULTILINE,
)
MARKER_RE = re.compile(r"^(START|STOP) ([0-9.]+)(?: RC (\d+))?$", re.MULTILINE)


def parse_load_log(text: str) -> LoadResult:
    markers = {name: float(value) for name, value, _ in MARKER_RE.findall(text)}
    rc_match = re.search(r"^STOP [0-9.]+ RC (\d+)$", text, re.MULTILINE)
    total = TOTAL_RE.search(text)
    failed = FAILED_RE.search(text)
    tps = TPS_RE.search(text)
    avg = LAT_AVG_RE.search(text)
    std = LAT_STD_RE.search(text)
    lat = LATENCY_RE.search(text)
    return LoadResult(
        rc=int(rc_match.group(1)) if rc_match else 0,
        started_at=markers.get("START"),
        stopped_at=markers.get("STOP"),
        tps=float(tps.group(1)) if tps else None,
        latency_avg_ms=float(avg.group(1)) if avg else None,
        latency_stddev_ms=float(std.group(1)) if std else None,
        transactions=int(total.group(1)) if total else None,
        failed=int(failed.group(1)) if failed else None,
        latency_count=int(lat.group(1)) if lat else None,
        p50_us=int(lat.group(2)) if lat else None,
        p95_us=int(lat.group(3)) if lat else None,
        p99_us=int(lat.group(4)) if lat else None,
        max_us=int(lat.group(5)) if lat else None,
        progress=tuple(
            {
                "seconds": float(seconds),
                "tps": float(tps_value),
                "latency_ms": float(latency),
                "stddev_ms": float(stddev),
            }
            for seconds, tps_value, latency, stddev in PROGRESS_RE.findall(text)
        ),
    )


class LoadClient:
    def __init__(self, kubectl: Kubectl, config: LoadConfig):
        self.kubectl = kubectl
        self.config = config

    def create(self, *, timeout: float = 120) -> None:
        self.delete()
        self.kubectl.apply(build_load_manifest(self.config))
        self.kubectl.wait_pod_ready(self.config.name, timeout=timeout)

    def wait_finished(self, *, timeout: float = 120) -> None:
        def finished() -> bool:
            try:
                pod = self.kubectl.pod(self.config.name)
            except KubectlError:
                return True
            return (pod.raw.get("status") or {}).get("phase") in {"Succeeded", "Failed"}

        self.kubectl.wait_for(finished, timeout=timeout, description="нагрузка завершилась")

    def finished(self) -> bool:
        try:
            pod = self.kubectl.pod(self.config.name)
        except KubectlError:
            return True
        return (pod.raw.get("status") or {}).get("phase") in {"Succeeded", "Failed"}

    def logs(self) -> str:
        try:
            return self.kubectl.logs(self.config.name)
        except KubectlError:
            return ""

    def result(self) -> LoadResult:
        return parse_load_log(self.logs())

    def delete(self) -> None:
        try:
            self.kubectl.delete_manifest(build_load_manifest(self.config))
        except KubectlError:
            pass
