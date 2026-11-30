"""Нагрузочный под: пишет подтверждённые строки через сервис primary.

Пишем из пода, а не с ноутбука, по двум причинам. Во-первых, клиент видит
настоящий путь приложения: DNS сервиса и его endpoints, которые переключаются
при failover. Во-вторых, исходный IP клиента попадает в pod CIDR, который
разрешён в pg_hba всех вариантов; `kubectl port-forward` пришёл бы с
127.0.0.1 и у postgres-ha упёрся бы в mTLS-правила.

Каждая нить открывает новое соединение на каждый INSERT: это медленнее
пула, зато при отказе не нужно угадывать, жив ли старый сокет. `seq` растёт
только после успешного коммита, поэтому подтверждённые префиксы непрерывны.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from lab.cluster import Kubectl, KubectlError
from lab.rpo import ConfirmedEvent, WriteError, parse_confirmed_events, parse_writer_log

WRITER_SCRIPT = r"""#!/bin/sh
set -u
thread=$1
seq=0
base=$((thread * 1000000000))
while [ ! -e /tmp/stop ]; do
  n=$((base + seq))
  out=$(psql -X -q -A -t -v ON_ERROR_STOP=1 \
    -c "insert into e2e.writer(thread, seq, payload) values ($thread, $n, repeat('x', $PAYLOAD_BYTES)) returning extract(epoch from clock_timestamp())" 2>&1)
  rc=$?
  if [ "$rc" -eq 0 ]; then
    echo "CONFIRMED $thread $n $out"
    seq=$((seq + 1))
  else
    msg=$(printf '%s' "$out" | tr '\n' ' ')
    echo "ERROR $thread $n $(date +%s.%N) $msg"
    sleep 0.2
  fi
done
"""

RUN_SCRIPT = r"""#!/bin/sh
set -u
echo "START $(date +%s.%N)"
i=0
while [ "$i" -lt "$THREADS" ]; do
  /scripts/writer.sh "$i" &
  i=$((i + 1))
done
echo "READY $(date +%s.%N)"
deadline=$(( $(date +%s) + ${WRITE_SECONDS:-180} ))
while [ ! -e /tmp/stop ] && [ "$(date +%s)" -lt "$deadline" ]; do
  sleep 1
done
touch /tmp/stop
wait
echo "STOP $(date +%s.%N)"
"""


@dataclass(frozen=True)
class WorkloadConfig:
    namespace: str = "postgresql-lab"
    name: str = "e2e-client"
    image: str = "postgres:18.7-bookworm"
    threads: int = 4
    payload_bytes: int = 1024
    write_seconds: int = 180
    node_name: str | None = None
    service_host: str = ""
    service_port: int = 5432
    user: str = "lab"
    database: str = "lab"
    password: str = ""


def build_client_manifest(config: WorkloadConfig) -> list[dict[str, Any]]:
    """ConfigMap со скриптами и под-клиент. JSON — это валидный YAML для kubectl."""

    env = [
        {"name": "PGHOST", "value": config.service_host},
        {"name": "PGPORT", "value": str(config.service_port)},
        {"name": "PGUSER", "value": config.user},
        {"name": "PGPASSWORD", "value": config.password},
        {"name": "PGDATABASE", "value": config.database},
        {"name": "PGSSLMODE", "value": "require"},
        {"name": "PGCONNECT_TIMEOUT", "value": "3"},
        {"name": "PGOPTIONS", "value": "-c statement_timeout=5000 -c lock_timeout=5000"},
        {"name": "THREADS", "value": str(config.threads)},
        {"name": "PAYLOAD_BYTES", "value": str(config.payload_bytes)},
        {"name": "WRITE_SECONDS", "value": str(config.write_seconds)},
    ]
    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "terminationGracePeriodSeconds": 0,
        "containers": [
            {
                "name": "client",
                "image": config.image,
                "imagePullPolicy": "IfNotPresent",
                "command": ["/bin/sh", "/scripts/run.sh"],
                "env": env,
                "resources": {
                    "requests": {"cpu": "50m", "memory": "64Mi"},
                    "limits": {"cpu": "500m", "memory": "256Mi"},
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
            "data": {"writer.sh": WRITER_SCRIPT, "run.sh": RUN_SCRIPT},
        },
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": config.name,
                "namespace": config.namespace,
                "labels": {"app.kubernetes.io/name": "e2e-client"},
            },
            "spec": pod_spec,
        },
    ]


@dataclass(frozen=True)
class LogSummary:
    confirmed: dict[int, int]
    errors: tuple[WriteError, ...]
    events: tuple[ConfirmedEvent, ...]
    started_at: float | None
    stopped_at: float | None

    def first_confirmed_after(self, epoch: float) -> ConfirmedEvent | None:
        for event in self.events:
            if event.epoch >= epoch:
                return event
        return None


def parse_markers(lines: Iterable[str]) -> tuple[float | None, float | None]:
    started = stopped = None
    for raw in lines:
        parts = raw.strip().split()
        if len(parts) == 2 and parts[0] == "START":
            started = float(parts[1])
        elif len(parts) == 2 and parts[0] == "STOP":
            stopped = float(parts[1])
    return started, stopped


def summarize_log(lines: Iterable[str]) -> LogSummary:
    materialized = list(lines)
    confirmed, errors = parse_writer_log(materialized)
    started, stopped = parse_markers(materialized)
    return LogSummary(
        confirmed=confirmed,
        errors=errors,
        events=parse_confirmed_events(materialized),
        started_at=started,
        stopped_at=stopped,
    )


class ClientWorkload:
    def __init__(self, kubectl: Kubectl, config: WorkloadConfig):
        self.kubectl = kubectl
        self.config = config

    def create(self, *, timeout: float = 120) -> None:
        self.delete()
        self.kubectl.apply(build_client_manifest(self.config))
        self.kubectl.wait_pod_ready(self.config.name, timeout=timeout)

    def stop(self, *, timeout: float = 60) -> None:
        try:
            self.kubectl.exec(
                self.config.name, ["touch", "/tmp/stop"], timeout=timeout, check=False
            )
        except KubectlError:
            return

    def wait_finished(self, *, timeout: float = 120) -> None:
        def finished() -> bool:
            try:
                pod = self.kubectl.pod(self.config.name)
            except KubectlError:
                return True
            return (pod.raw.get("status") or {}).get("phase") in {"Succeeded", "Failed"}

        self.kubectl.wait_for(finished, timeout=timeout, description="клиент завершился")

    def logs(self) -> str:
        try:
            return self.kubectl.logs(self.config.name)
        except KubectlError:
            return ""

    def summary(self) -> LogSummary:
        return summarize_log(self.logs().splitlines())

    def delete(self) -> None:
        payload = build_client_manifest(self.config)
        try:
            self.kubectl.delete_manifest(payload)
        except KubectlError:
            pass

    def __enter__(self) -> "ClientWorkload":
        self.create()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()
        try:
            self.wait_finished(timeout=30)
        except TimeoutError:
            pass
        self.delete()


def wait_for_first_write(
    summary_provider: Callable[[], LogSummary],
    after: float,
    *,
    timeout: float,
    interval: float = 0.5,
) -> ConfirmedEvent | None:
    """Ждёт первую подтверждённую запись после события, читая лог клиента."""

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        event = summary_provider().first_confirmed_after(after)
        if event is not None:
            return event
        time.sleep(interval)
    return None
