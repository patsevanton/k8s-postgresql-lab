"""Бэкап в Object Storage и восстановление в новый кластер.

Сценарий проверяет полный цикл: снять бэкап, изменить данные, восстановить
на момент сразу после бэкапа и убедиться, что маркер вернулся, а изменение
после точки восстановления — нет.

Бэкапы кладутся в S3-совместимый Object Storage. Параметры бакета и ключ
берутся из ConfigMap и Secret `pg-backup-s3`
(operators/backup/s3-configmap.example.yaml и s3-secret.example.yaml), поэтому
базовая установка (`run.py install`) от S3 не зависит: без этих объектов
падает только `run.py backup` с понятным сообщением.

Манифесты и патчи операторов лежат в `operators/*/backup*`. Базовые CR
(`postgres-cluster.yaml`) сценарий не меняет: он накладывает merge-патч на
живой объект и в finally возвращает исходное поддерево `spec`. Файлы патчей
хранятся в JSON, потому что e2e — stdlib-only и не умеет разбирать YAML;
полные манифесты применяются как текст после подстановки `${S3_*}`.

Для прогона нужен бакет и статический ключ (`pg-backup-s3`). Сценарий
измеряет длительность бэкапа, объём в S3, время архивации WAL, время
готовности восстановленного primary и реплики (клон сначала восстанавливается
с одним инстансом, затем масштабируется до двух) и суммарное время
восстановления до проверки PITR; RPO под нагрузкой измеряет отдельный сценарий
`rpo`.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any

from lab.cluster import Kubectl, KubectlError, Resource, WaitAbort
from lab.config import REPO_ROOT, Config

CONFIGMAP_NAME = "pg-backup-s3"
SECRET_NAME = "pg-backup-s3"

# Монитор восстановления: строка id=1 пишется до бэкапа, id=2 — после
# точки восстановления. После PITR первая должна вернуться, второй быть не
# должно.
PROBE_SCHEMA = "e2e"
PROBE_TABLE = "e2e.backup_probe"

CERT_MANAGER_MANIFEST = (
    "https://github.com/cert-manager/cert-manager/releases/download/"
    "v1.22.0/cert-manager.yaml"
)

# Плагины CloudNativePG. Оба требуют cert-manager и живут в namespace
# оператора; `crd` — признак того, что плагин уже стоит.
CNPG_PLUGINS: dict[str, dict[str, str]] = {
    "barman": {
        "crd": "objectstores.barmancloud.cnpg.io",
        "deployment": "barman-cloud",
        "manifest": (
            "https://github.com/cloudnative-pg/plugin-barman-cloud/releases/"
            "download/v0.16.0/manifest.yaml"
        ),
        "store": "operators/cnpg/backup-barman.yaml",
        "patch": "operators/cnpg/backup-enable-barman.patch.json",
        "restore": "operators/cnpg/backup-restore-barman.yaml",
        "name": "barman-cloud.cloudnative-pg.io",
    },
    "walg": {
        "crd": "backupconfigs.cnpg-extensions.yandex.cloud",
        "deployment": "cnpg-plugin-wal-g-controller-manager",
        "manifest": (
            "https://raw.githubusercontent.com/wal-g/cnpg-plugin-wal-g/"
            "v0.3.2/dist/install.yaml"
        ),
        "store": "operators/cnpg/backup-walg.yaml",
        "patch": "operators/cnpg/backup-enable-walg.patch.json",
        "restore": "operators/cnpg/backup-restore-walg.yaml",
        "name": "cnpg-extensions.yandex.cloud",
    },
}

RESTORE_NAMES = {
    "cnpg": ("cluster", "cnpg-restore"),
    "zalando": ("postgresql", "zalando-restore"),
    "percona": ("perconapgcluster", "percona-restore"),
    "stackgres": ("sgcluster", "stackgres-restore"),
}

RESTORE_CONTAINERS = {
    "cnpg": "postgres",
    "zalando": "postgres",
    "percona": "database",
    "stackgres": "postgres-util",
}


def _s3_diff(before: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    """Разница двух снимков S3: сколько байт/объектов добавилось."""

    if "bytes" not in before or "bytes" not in base:
        return {"error": "нет байтов в одном из снимков S3"}
    return {
        "bytes": int(before["bytes"]) - int(base["bytes"]),
        "gib": round((int(before["bytes"]) - int(base["bytes"])) / 1024**3, 3),
        "objects": int(before.get("objects") or 0) - int(base.get("objects") or 0),
    }


def _pod_restarts(kubectl: Kubectl, pods: list[str]) -> dict[str, int]:
    restarts: dict[str, int] = {}
    for pod_name in pods:
        try:
            pod = kubectl.pod(pod_name)
        except KubectlError:
            continue
        total = 0
        status = pod.raw.get("status") or {}
        for item in (status.get("containerStatuses") or []) + (
            status.get("initContainerStatuses") or []
        ):
            total += int(item.get("restartCount") or 0)
        restarts[pod_name] = total
    return restarts


class BackupError(WaitAbort):
    """Бэкап или восстановление не сошлись; текст уходит в отчёт."""


@dataclass(frozen=True)
class S3Settings:
    endpoint: str
    bucket: str
    region: str
    prefix: str
    access_key: str
    secret_key: str

    @classmethod
    def from_kubectl(cls, kubectl: Kubectl) -> S3Settings:
        try:
            configmap = kubectl.get("configmap", CONFIGMAP_NAME)
        except KubectlError as exc:
            raise BackupError(
                f"нет ConfigMap {CONFIGMAP_NAME}: создайте "
                "operators/backup/s3-configmap.yaml из примера и примените его"
            ) from exc
        data = configmap.raw.get("data") or {}
        missing = [
            key
            for key in ("S3_ENDPOINT", "S3_BUCKET", "S3_REGION", "S3_PREFIX")
            if not data.get(key)
        ]
        if missing:
            raise BackupError(
                f"в ConfigMap {CONFIGMAP_NAME} нет ключей: {', '.join(missing)}"
            )
        try:
            access_key = kubectl.secret_value(SECRET_NAME, "AWS_ACCESS_KEY_ID")
            secret_key = kubectl.secret_value(SECRET_NAME, "AWS_SECRET_ACCESS_KEY")
        except KubectlError as exc:
            raise BackupError(
                f"нет Secret {SECRET_NAME} с ключами AWS_ACCESS_KEY_ID и "
                "AWS_SECRET_ACCESS_KEY: создайте operators/backup/s3-secret.yaml"
            ) from exc
        return cls(
            endpoint=data["S3_ENDPOINT"],
            bucket=data["S3_BUCKET"],
            region=data["S3_REGION"],
            prefix=data["S3_PREFIX"],
            access_key=access_key,
            secret_key=secret_key,
        )

    def template_values(self) -> dict[str, str]:
        return {
            "S3_ENDPOINT": self.endpoint,
            "S3_BUCKET": self.bucket,
            "S3_REGION": self.region,
            "S3_PREFIX": self.prefix,
            "S3_ACCESS_KEY": self.access_key,
            "S3_SECRET_KEY": self.secret_key,
        }

    def public(self) -> dict[str, str]:
        """Что можно писать в отчёт: без ключей доступа."""

        return {
            "endpoint": self.endpoint,
            "bucket": self.bucket,
            "region": self.region,
            "prefix": self.prefix,
        }


def render_text(text: str, values: dict[str, str]) -> str:
    """Подставляет только `${ИМЯ}`.

    В комментариях манифестов встречаются `${S3_*}` и `$(terraform ...)`:
    `string.Template` на них падает, а комментарии всё равно не нужны
    kubectl, поэтому подставляем по регулярке и оставляем остальное как есть.
    """

    def substitute(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in values:
            raise BackupError(f"в шаблоне нет значения для {key}")
        return values[key]

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", substitute, text)


def render_file(relative: str, values: dict[str, str]) -> str:
    path = REPO_ROOT / relative
    return render_text(path.read_text(encoding="utf-8"), values)


def _crd_exists(kubectl: Kubectl, name: str) -> bool:
    completed = kubectl.run(
        ["get", "customresourcedefinition", name], check=False, timeout=20
    )
    return completed.returncode == 0


def psql_pod(
    kubectl: Kubectl,
    pod: str,
    container: str,
    sql: str,
    *,
    database: str = "postgres",
    timeout: float = 60,
) -> str:
    """SQL через локальный сокет: psql в поде идёт суперпользователем."""

    return kubectl.exec(
        pod,
        [
            "psql",
            "-X",
            "-q",
            "-A",
            "-t",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "postgres",
            "-d",
            database,
            "-c",
            sql,
        ],
        container=container,
        timeout=timeout,
    )


def _revert_value(original: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Merge-патч, возвращающий ровно те ключи, которые менял patch.

    Просто отправить исходный spec нельзя: merge-патч не удаляет ключи,
    которых нет в теле. Поэтому для каждого изменённого ключа берём исходное
    значение, а если ключа не было — null, который merge-патч трактует как
    удаление.
    """

    result: dict[str, Any] = {}
    for key, value in patch.items():
        current = original.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            nested = _revert_value(current, value)
            if nested:
                result[key] = nested
        elif key in original:
            result[key] = current
        else:
            result[key] = None
    return result


class _BackupMonitor:
    """Фоновые наблюдения за подом/узлом во время базового бэкапа.

    `kubectl top` и `pg_stat_replication` опрашиваются, пока идёт бэкап;
    пики и число выборок попадают в отчёт. Ошибки монитора не валят
    сценарий: метрика вспомогательная.
    """

    def __init__(self, variant, interval: float = 5.0):
        self.variant = variant
        self.kubectl: Kubectl = variant.kubectl
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.started = 0.0
        self.samples = 0
        self.pod_peaks: dict[str, dict[str, int]] = {}
        self.node_peaks: dict[str, dict[str, float]] = {}
        self.max_replay_lag_s = 0.0
        self.pending_samples = 0
        self.restart_samples: dict[str, int] = {}
        self.errors: list[str] = []
        self._last_lag = 0.0

    def start(self) -> None:
        self.started = time.monotonic()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=20)

    @staticmethod
    def _cpu_millicores(value: str) -> int:
        if value.endswith("m"):
            return int(float(value[:-1]))
        return int(float(value) * 1000)

    @staticmethod
    def _memory_mi(value: str) -> int:
        if value.endswith("Mi"):
            return int(float(value[:-2]))
        if value.endswith("Gi"):
            return int(float(value[:-2]) * 1024)
        if value.endswith("Ki"):
            return int(float(value[:-2]) / 1024)
        return int(float(value) / (1024 * 1024))

    def _sample_top(self) -> None:
        try:
            done = self.kubectl.run(
                ["top", "pods", "--no-headers"],
                namespace=self.kubectl.namespace,
                check=False,
                timeout=30,
            )
            for line in done.stdout.splitlines():
                parts = line.split()
                if len(parts) < 3:
                    continue
                name, cpu, memory = parts[0], parts[1], parts[2]
                if not name.startswith(self.variant.name):
                    continue
                peak = self.pod_peaks.setdefault(
                    name, {"cpu_m": 0, "memory_mi": 0}
                )
                peak["cpu_m"] = max(peak["cpu_m"], self._cpu_millicores(cpu))
                peak["memory_mi"] = max(
                    peak["memory_mi"], self._memory_mi(memory)
                )
        except Exception as exc:  # noqa: BLE001 - метрика не должна валить сценарий
            self.errors.append(f"top pods: {exc}"[:200])
        try:
            done = self.kubectl.run(
                ["top", "nodes", "--no-headers"], check=False, timeout=30
            )
            for line in done.stdout.splitlines():
                parts = line.split()
                if len(parts) < 4:
                    continue
                name = parts[0]
                peak = self.node_peaks.setdefault(
                    name,
                    {"cpu_m": 0.0, "cpu_percent": 0.0, "memory_mi": 0.0, "memory_percent": 0.0},
                )
                peak["cpu_m"] = max(peak["cpu_m"], float(self._cpu_millicores(parts[1])))
                peak["cpu_percent"] = max(
                    peak["cpu_percent"], float(parts[2].rstrip("%"))
                )
                peak["memory_mi"] = max(
                    peak["memory_mi"], float(self._memory_mi(parts[3]))
                )
                if len(parts) > 4:
                    peak["memory_percent"] = max(
                        peak["memory_percent"], float(parts[4].rstrip("%"))
                    )
        except Exception as exc:  # noqa: BLE001
            self.errors.append(f"top nodes: {exc}"[:200])

    def _sample_pods(self) -> None:
        try:
            for pod in self.kubectl.pods():
                if not pod.name.startswith(self.variant.name):
                    continue
                status = pod.raw.get("status") or {}
                if str(status.get("phase") or "") == "Pending":
                    self.pending_samples += 1
                restarts = sum(
                    int(item.get("restartCount") or 0)
                    for item in (status.get("containerStatuses") or [])
                    + (status.get("initContainerStatuses") or [])
                )
                previous = self.restart_samples.get(pod.name, 0)
                self.restart_samples[pod.name] = max(previous, restarts)
        except Exception as exc:  # noqa: BLE001
            self.errors.append(f"pods: {exc}"[:200])

    def _sample_lag(self) -> None:
        try:
            raw = self.variant.psql(
                "SELECT coalesce(max(extract(epoch from replay_lag)), 0) "
                "FROM pg_stat_replication",
                database=self.variant.database,
            )
            self._last_lag = float(raw.strip() or 0)
            self.max_replay_lag_s = max(self.max_replay_lag_s, self._last_lag)
        except Exception as exc:  # noqa: BLE001
            self.errors.append(f"lag: {exc}"[:200])

    def _loop(self) -> None:
        tick = 0
        while not self._stop.is_set():
            self.samples += 1
            self._sample_top()
            self._sample_pods()
            if tick % 3 == 0:
                self._sample_lag()
            tick += 1
            self._stop.wait(self.interval)

    def report(self) -> dict[str, Any]:
        return {
            "seconds": round(time.monotonic() - self.started, 1) if self.started else 0.0,
            "samples": self.samples,
            "pod_peaks": self.pod_peaks,
            "node_peaks": self.node_peaks,
            "max_replay_lag_s": round(self.max_replay_lag_s, 3),
            "pending_samples": self.pending_samples,
            "restarts": self.restart_samples,
            "errors": self.errors[:10],
        }


@dataclass
class ClusterPatch:
    kubectl: Kubectl
    kind: str
    name: str
    original_spec: dict[str, Any]
    applied_spec: dict[str, Any]

    def revert(self) -> None:
        body = _revert_value(self.original_spec, self.applied_spec)
        if not body:
            return
        self.kubectl.run(
            [
                "patch",
                self.kind,
                self.name,
                "--type=merge",
                "-p",
                json.dumps({"spec": body}, ensure_ascii=False),
            ],
            namespace=self.kubectl.namespace,
            timeout=180,
        )


class BackupScenario:
    """Один прогон бэкапа и восстановления для одного варианта."""

    def __init__(self, variant, config: Config):
        self.variant = variant
        self.config = config
        self.kubectl: Kubectl = variant.kubectl
        self.settings = S3Settings.from_kubectl(self.kubectl)
        self.values = {
            **self.settings.template_values(),
            "RESTORE_SIZE": self.config.restore_size,
        }
        self.database = variant.database
        self.container = RESTORE_CONTAINERS[variant.name]
        self.marker = ""
        self.metrics: dict[str, Any] = {
            "operator": variant.name,
            "s3": self.settings.public(),
            "restore_size": self.config.restore_size,
        }
        self.invariants: dict[str, bool] = {
            "backup_created": False,
            "data_changed": False,
            "wal_archived": False,
            "restored": False,
            "marker_present": False,
            "change_absent": False,
            "replica_ready": False,
        }
        self._manifests: list[str] = []
        self._patches: list[ClusterPatch] = []
        self._backup_kind = ""
        self._backup_name = ""
        self._restore_kind = ""
        self._restore_name = ""

    # -- сценарий --------------------------------------------------------

    def run(self) -> tuple[dict[str, Any], dict[str, bool], str]:
        started = time.monotonic()
        started_epoch = time.time()
        error = ""
        try:
            self._prepare_marker()
            self.metrics["database_size_bytes"] = self._database_size()
            self.metrics["database_size_gib"] = round(
                int(self.metrics["database_size_bytes"]) / 1024**3, 2
            )
            self.metrics["s3_before"] = self._s3_usage()
            self._enable_backup()
            pods_before = self.variant.data_pods()
            self.metrics["disk_before"] = self._disk_observation(pods_before)
            restarts_before = _pod_restarts(self.kubectl, pods_before)
            self._take_backup()
            self.metrics["s3_after_backup"] = self._s3_usage()
            self.metrics["s3_backup_diff"] = _s3_diff(
                self.metrics["s3_after_backup"], self.metrics["s3_before"]
            )
            self.metrics["pod_observation"] = self._pod_observation(
                pods_before, restarts_before
            )
            target = self._read_clock()
            self.metrics["restore_target_time"] = target
            self._change_data()
            self._wait_wal_archived()
            self.metrics["s3_after_wal"] = self._s3_usage()
            self.metrics["s3_wal_diff"] = _s3_diff(
                self.metrics["s3_after_wal"], self.metrics["s3_after_backup"]
            )
            self.invariants["wal_archived"] = True
            restore_started = time.monotonic()
            restore_monitor = _BackupMonitor(self.variant)
            restore_monitor.start()
            try:
                self._restore(target)
                self.metrics["restore_apply_s"] = round(
                    time.monotonic() - restore_started, 1
                )
                self._verify_restore(restore_started)
            finally:
                restore_monitor.stop()
                self.metrics["restore_monitor"] = restore_monitor.report()
            self.metrics["restore_s"] = round(
                time.monotonic() - restore_started, 1
            )
            self._verify_restore_replica(restore_started)
            self.metrics["restore_pod_observation"] = self._restore_pods_observation()
            self.metrics["disk_after"] = self._disk_observation(
                self.variant.data_pods()
            )
            try:
                self.metrics["source_health_after_restore"] = (
                    self.variant.health().to_dict()
                )
            except (KubectlError, TimeoutError) as exc:
                self.metrics["source_health_after_restore"] = {
                    "error": str(exc)[:250]
                }
            from lab.events import scenario_events

            self.metrics["events"] = scenario_events(
                self.kubectl,
                [self.variant.name, self._restore_name],
                since_epoch=started_epoch,
            )
        except (BackupError, KubectlError, TimeoutError) as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            self.metrics["elapsed_s"] = round(time.monotonic() - started, 1)
            try:
                self._cleanup()
            except Exception as exc:  # noqa: BLE001 - чистка не должна съедать итог
                self.metrics.setdefault("cleanup_errors", []).append(str(exc)[:300])
        return self.metrics, self.invariants, error

    # -- данные ----------------------------------------------------------

    def _database_size(self) -> int:
        raw = self.variant.psql(
            "SELECT pg_database_size(current_database())",
            database=self.database,
        )
        return int(raw.strip() or 0)

    def _s3_prefix(self) -> str:
        """Префикс объектов конкретного варианта в бакете.

        У CloudNativePG, Zalando и Percona путь начинается с общего
        `S3_PREFIX`, а StackGres кладёт бэкапы в `sgbackups.stackgres.io/
        <namespace>/<cluster>/`. Считать общий префикс для всех нельзя:
        бэкапы и WAL соседних вариантов попадали бы в чужой diff.
        """

        if self.variant.name == "stackgres":
            return (
                f"sgbackups.stackgres.io/{self.kubectl.namespace}/"
                f"{self.variant.name}/"
            )
        return (
            f"{str(self.settings.prefix).strip('/')}/{self.variant.name}/"
        )

    def _s3_usage(self) -> dict[str, Any]:
        """Сколько объектов и байт в S3 под префиксом варианта.

        Через `yc storage s3api` (тот же CLI, которым создаётся стенд), без
        ключей в командной строке. Если `yc` недоступен, метрика пустая и
        сценарий не падает.
        """

        prefix = self._s3_prefix()
        total_bytes = 0
        total_objects = 0
        token = ""
        try:
            for _ in range(1000):
                command = [
                    "yc",
                    "storage",
                    "s3api",
                    "list-objects-v2",
                    "--bucket",
                    self.settings.bucket,
                    "--prefix",
                    prefix,
                    "--max-keys",
                    "1000",
                    "--format",
                    "json",
                ]
                if token:
                    command.extend(["--continuation-token", token])
                completed = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
                if completed.returncode != 0:
                    return {
                        "error": completed.stderr.strip()[-300:],
                        "prefix": prefix,
                    }
                payload = json.loads(completed.stdout or "{}")
                # `yc storage s3api` печатает ответ в snake_case:
                # contents/size/is_truncated/next_continuation_token.
                for item in payload.get("contents") or []:
                    total_objects += 1
                    total_bytes += int(item.get("size") or 0)
                if not payload.get("is_truncated"):
                    break
                token = str(payload.get("next_continuation_token") or "")
                if not token:
                    break
        except Exception as exc:  # noqa: BLE001 - метрика не должна валить сценарий
            return {"error": str(exc)[:300], "prefix": prefix}
        return {
            "prefix": prefix,
            "objects": total_objects,
            "bytes": total_bytes,
            "gib": round(total_bytes / 1024**3, 2),
        }

    def _pod_observation(
        self, pods_before: list[str], restarts_before: dict[str, int]
    ) -> dict[str, Any]:
        pods_after = self.variant.data_pods()
        restarts_after = _pod_restarts(self.kubectl, pods_after)
        pending: list[str] = []
        phases: dict[str, str] = {}
        for pod_name in pods_after:
            try:
                pod = self.kubectl.pod(pod_name)
            except KubectlError:
                pending.append(pod_name)
                continue
            phase = str((pod.raw.get("status") or {}).get("phase") or "")
            phases[pod_name] = phase
            if phase != "Running":
                pending.append(pod_name)
        health: dict[str, Any] = {}
        try:
            health = self.variant.health().to_dict()
        except (KubectlError, TimeoutError) as exc:
            health = {"error": str(exc)[:250]}
        return {
            "pods": pods_after,
            "phases": phases,
            "pending": pending,
            "restart_delta": {
                pod: restarts_after.get(pod, 0) - restarts_before.get(pod, 0)
                for pod in sorted(set(restarts_before) | set(restarts_after))
            },
            "health": health,
        }

    def _disk_observation(self, pods: list[str]) -> dict[str, Any]:
        """Использование PVC с данными PostgreSQL в подах варианта."""

        from lab.pvc import (
            _all_claims,
            _data_pvcs_for_pods,
            _df_by_pod,
            _pvc_status,
        )

        try:
            mounts = _data_pvcs_for_pods(
                self.kubectl, pods, self.variant.container
            )
            claims = _all_claims(mounts)
            return {
                "df": _df_by_pod(self.kubectl, mounts, self.variant.container),
                "pvcs": _pvc_status(self.kubectl, claims),
            }
        except (KubectlError, TimeoutError) as exc:
            return {"error": str(exc)[:250]}

    def _restore_pods_observation(self) -> dict[str, Any]:
        pods: list[dict[str, Any]] = []
        pvcs: dict[str, Any] = {}
        try:
            raw = self.kubectl.json(
                ["get", "pods"], namespace=self.kubectl.namespace
            )
        except (KubectlError, TimeoutError) as exc:
            return {"error": str(exc)[:250]}
        for item in raw.get("items") or []:
            metadata = item.get("metadata") or {}
            name = str(metadata.get("name") or "")
            if self._restore_name not in name:
                continue
            status = item.get("status") or {}
            restarts = sum(
                int(container.get("restartCount") or 0)
                for container in (status.get("containerStatuses") or [])
                + (status.get("initContainerStatuses") or [])
            )
            pods.append(
                {
                    "name": name,
                    "phase": status.get("phase"),
                    "restarts": restarts,
                }
            )
        result: dict[str, Any] = {
            "pods": sorted(pods, key=lambda item: item["name"]),
        }
        try:
            from lab.pvc import (
                _all_claims,
                _data_pvcs_for_pods,
                _df_by_pod,
                _pvc_status,
            )

            names = [pod["name"] for pod in pods]
            mounts = _data_pvcs_for_pods(
                self.kubectl, names, self.variant.container
            )
            claims = _all_claims(mounts)
            # У клона своё имя PVC, поэтому ищем по имени клона, а не по
            # меткам исходного кластера.
            raw_pvc = self.kubectl.json(
                ["get", "pvc"], namespace=self.kubectl.namespace
            )
            claims = sorted(
                {
                    str((item.get("metadata") or {}).get("name") or "")
                    for item in (raw_pvc.get("items") or [])
                    if self._restore_name
                    in str((item.get("metadata") or {}).get("name") or "")
                }
                | set(claims)
            )
            if mounts:
                result["df"] = _df_by_pod(
                    self.kubectl, mounts, self.variant.container
                )
            if claims:
                pvcs = _pvc_status(self.kubectl, claims)
                result["pvcs"] = pvcs
        except (KubectlError, TimeoutError) as exc:
            result["disk_error"] = str(exc)[:250]
        return result

    def _suffix(self) -> str:
        return time.strftime("%Y%m%d%H%M%S", time.gmtime())

    def _prepare_marker(self) -> None:
        self.marker = f"backup-{self._suffix()}-{int(time.time() * 1000) % 1000:03d}"
        self.variant.psql(
            f"CREATE SCHEMA IF NOT EXISTS {PROBE_SCHEMA}", database=self.database
        )
        self.variant.psql(
            f"CREATE TABLE IF NOT EXISTS {PROBE_TABLE} "
            "(id integer primary key, value text not null, "
            "ts timestamptz not null default clock_timestamp())",
            database=self.database,
        )
        self.variant.psql(f"TRUNCATE {PROBE_TABLE}", database=self.database)
        self.variant.psql(
            f"INSERT INTO {PROBE_TABLE}(id, value) VALUES (1, '{self.marker}')",
            database=self.database,
        )
        self.metrics["marker"] = self.marker

    def _change_data(self) -> None:
        self.variant.psql(
            f"INSERT INTO {PROBE_TABLE}(id, value) VALUES (2, 'after-backup')",
            database=self.database,
        )
        self.invariants["data_changed"] = True

    def _read_clock(self) -> str:
        """Время сервера сразу после бэкапа — точка восстановления.

        Микросекунды обязательны: при точности до секунды `to_char` округляет
        вниз, и точка восстановления может оказаться раньше момента, когда
        закончился базовый бэкап. С микросекундами цель гарантированно позже
        бэкапа, а INSERT контрольной строки после неё — позже цели.
        """

        return self.variant.psql(
            "SELECT to_char(now() at time zone 'utc', 'YYYY-MM-DD HH24:MI:SS.US')",
            database=self.database,
        ).strip()

    def _archiver_state(self) -> dict[str, Any]:
        raw = self.variant.psql(
            "SELECT CAST(json_build_object("
            "'archived', extract(epoch from last_archived_time), "
            "'failed', extract(epoch from last_failed_time), "
            "'wal', last_archived_wal, "
            "'failed_wal', last_failed_wal) AS text) "
            "FROM pg_stat_archiver",
            database=self.database,
        ).strip()
        return json.loads(raw) if raw else {}

    def _wait_wal_archived(self) -> None:
        # Ждём именно тот сегмент, в который попало изменение, а не «любую
        # новую архивацию»: случайно заархивированный соседний сегмент иначе
        # закроет ожидание раньше, чем контрольная запись попадёт в хранилище.
        segment = self.variant.psql(
            "SELECT pg_walfile_name(pg_current_wal_lsn())",
            database=self.database,
        ).strip()
        try:
            segment_bytes = int(
                self.variant.psql(
                    "SELECT pg_size_bytes(current_setting('wal_segment_size'))",
                    database=self.database,
                ).strip()
                or 0
            )
        except (KubectlError, TimeoutError, ValueError):
            segment_bytes = 0
        before = self._archiver_state()
        failed_before = float(before.get("failed") or 0)
        archiver_started = time.monotonic()
        self.variant.psql("SELECT pg_switch_wal()", database=self.database)

        def archived() -> dict[str, Any] | None:
            state = self._archiver_state()
            wal = str(state.get("wal") or "")
            if wal and wal >= segment:
                return state
            failed_now = float(state.get("failed") or 0)
            if failed_now > failed_before:
                raise BackupError(
                    "WAL не архивируется: "
                    + str(
                        state.get("failed_wal")
                        or "pg_stat_archiver не сохранил последний неудачный WAL"
                    )
                )
            return None

        state = self.kubectl.wait_for(
            archived,
            timeout=self.config.backup_timeout,
            interval=3,
            description=f"{self.variant.name}: WAL после изменения заархивирован",
        )
        archive_s = round(time.monotonic() - archiver_started, 3)
        self.metrics["last_archived_wal"] = state.get("wal")
        self.metrics["wal_archive_s"] = archive_s
        self.metrics["wal_segment_bytes"] = segment_bytes
        self.metrics["wal_archive_bytes_per_s"] = (
            round(segment_bytes / archive_s, 1) if segment_bytes and archive_s > 0 else None
        )

    # -- подготовка оператора --------------------------------------------

    def _enable_backup(self) -> None:
        if self.variant.name == "cnpg":
            self._enable_cnpg()
        elif self.variant.name == "zalando":
            self._enable_zalando()
        elif self.variant.name == "percona":
            self._enable_percona()
        elif self.variant.name == "stackgres":
            self._enable_stackgres()
        else:
            raise BackupError(f"нет драйвера бэкапа для {self.variant.name}")

    def _enable_cnpg(self) -> None:
        info = CNPG_PLUGINS[self.config.cnpg_plugin]
        self.metrics["cnpg_plugin"] = self.config.cnpg_plugin
        self._ensure_cnpg_plugin(info)
        self._apply(render_file(info["store"], self.values))
        self._patch("cluster", self.variant.name, info["patch"])
        self.variant.wait_ready()

    def _ensure_cnpg_plugin(self, info: dict[str, str]) -> None:
        if _crd_exists(self.kubectl, info["crd"]):
            return
        self._ensure_cert_manager()
        self.kubectl.run(["apply", "-f", info["manifest"]], timeout=900)
        self._wait_crd(info["crd"])
        self.kubectl.run(
            [
                "rollout",
                "status",
                f"deployment/{info['deployment']}",
                "-n",
                "cnpg-system",
                "--timeout=300s",
            ],
            timeout=330,
        )

    def _ensure_cert_manager(self) -> None:
        if _crd_exists(self.kubectl, "certificates.cert-manager.io"):
            return
        self.kubectl.run(["apply", "-f", CERT_MANAGER_MANIFEST], timeout=900)
        for crd in (
            "certificates.cert-manager.io",
            "issuers.cert-manager.io",
            "clusterissuers.cert-manager.io",
        ):
            self._wait_crd(crd)
        for deployment in (
            "cert-manager",
            "cert-manager-cainjector",
            "cert-manager-webhook",
        ):
            self.kubectl.run(
                [
                    "rollout",
                    "status",
                    f"deployment/{deployment}",
                    "-n",
                    "cert-manager",
                    "--timeout=300s",
                ],
                timeout=330,
            )

    def _enable_zalando(self) -> None:
        self._patch(
            "postgresql",
            self.variant.name,
            "operators/zalando/backup-walg.patch.json",
        )
        # Патч `spec.env` запускает rolling update подов: старые поды ещё
        # какое-то время Ready и проходят wait_ready(), но в них нет
        # /run/etc/wal-e.d/env, и бэкап сразу падает с кодом 111.
        self.kubectl.wait_for(
            self._zalando_backup_ready,
            timeout=self.config.backup_timeout,
            interval=5,
            description="zalando: env бэкапа в подах и кластер готов",
        )

    def _zalando_backup_ready(self) -> bool:
        try:
            pods = self.kubectl.pods(
                selector="application=spilo,cluster-name=zalando"
            )
        except KubectlError:
            return False
        if len(pods) < 1 + self.variant.expected_replicas:
            return False
        for pod in pods:
            if not self.kubectl.pod_is_ready(pod):
                return False
            containers = (pod.raw.get("spec") or {}).get("containers") or []
            postgres = next(
                (c for c in containers if c.get("name") == self.variant.container),
                None,
            )
            if postgres is None:
                return False
            names = {item.get("name") for item in (postgres.get("env") or [])}
            if "WALG_S3_PREFIX" not in names:
                return False
        try:
            health = self.variant.health()
        except (KubectlError, TimeoutError):
            return False
        if (
            not health.primary
            or health.streaming < self.variant.expected_replicas
            or health.synchronous < self.variant.expected_synchronous
        ):
            return False
        try:
            primary = self.variant.primary_pod()
            self.kubectl.exec(
                primary,
                ["bash", "-lc", "test -d /run/etc/wal-e.d/env"],
                container=self.variant.container,
                timeout=30,
            )
        except (KubectlError, TimeoutError):
            return False
        return True

    def _enable_percona(self) -> None:
        self._apply(
            render_file(
                "operators/percona/backup-pgbackrest-secret.example.yaml", self.values
            )
        )
        # Разрешаем оператору снять pgBackRest при откате патча в cleanup:
        # иначе 3.1.1 останавливает реконсиляцию и дальнейшие изменения CR
        # (например, размер PVC) не применяются.
        self.kubectl.run(
            [
                "annotate",
                "perconapgcluster",
                self.variant.name,
                "postgres-operator.crunchydata.com/authorizeBackupRemoval=true",
                "--overwrite",
            ],
            namespace=self.kubectl.namespace,
            timeout=60,
        )
        self._patch(
            "perconapgcluster",
            self.variant.name,
            "operators/percona/backup-pgbackrest.patch.json",
        )
        # wait_ready() может вернуться до того, как оператор начнёт rolling
        # update подов с pgBackRest; бэкап до готовности stanza падает
        # мгновенно. Ждём готовности репозитория и stanza.
        self.kubectl.wait_for(
            self._percona_backup_ready,
            timeout=min(self.config.backup_timeout, 900),
            interval=5,
            description="percona: pgBackRest repo host и stanza",
        )
        self.variant.wait_ready()

    def _percona_backup_ready(self) -> bool:
        try:
            cluster = self.kubectl.get("perconapgcluster", self.variant.name)
        except KubectlError:
            return False
        status = cluster.raw.get("status") or {}
        pgbackrest = status.get("pgbackrest") or {}
        repo_host = pgbackrest.get("repoHost") or {}
        if not repo_host.get("ready"):
            return False
        repos = pgbackrest.get("repos") or []
        if not any(
            repo.get("name") == "repo1" and repo.get("stanzaCreated")
            for repo in repos
            if isinstance(repo, dict)
        ):
            return False
        try:
            return bool(self.variant.health().primary)
        except (KubectlError, TimeoutError):
            return False

    def _enable_stackgres(self) -> None:
        self._apply(render_file("operators/stackgres/object-storage.yaml", self.values))
        # SGObjectStorage регистрируется раньше, чем его увидит SGCluster:
        # без паузы патч может уйти до готовности вебхука.
        self.kubectl.wait_for(
            lambda: _resource_exists(
                self.kubectl,
                "sgobjectstorage",
                "stackgres-s3",
                namespace=self.kubectl.namespace,
            ),
            timeout=120,
            interval=2,
            description="SGObjectStorage stackgres-s3",
        )
        self._patch(
            "sgcluster",
            self.variant.name,
            "operators/stackgres/backup-cluster.patch.json",
        )
        self.variant.wait_ready()

    # -- бэкап -----------------------------------------------------------

    def _take_backup(self) -> None:
        started = time.monotonic()
        monitor = _BackupMonitor(self.variant)
        monitor.start()
        try:
            if self.variant.name == "cnpg":
                self._backup_cnpg()
            elif self.variant.name == "zalando":
                self._backup_zalando()
            elif self.variant.name == "percona":
                self._backup_percona()
            elif self.variant.name == "stackgres":
                self._backup_stackgres()
        finally:
            monitor.stop()
            self.metrics["backup_monitor"] = monitor.report()
        self.metrics["backup_s"] = round(time.monotonic() - started, 1)
        self.invariants["backup_created"] = True

    def _backup_cnpg(self) -> None:
        info = CNPG_PLUGINS[self.config.cnpg_plugin]
        name = f"cnpg-backup-{self._suffix()}"
        manifest = {
            "apiVersion": "postgresql.cnpg.io/v1",
            "kind": "Backup",
            "metadata": {
                "name": name,
                "namespace": self.kubectl.namespace,
                "labels": {"app.kubernetes.io/component": "backup-restore"},
            },
            "spec": {
                "cluster": {"name": self.variant.name},
                "method": "plugin",
                "pluginConfiguration": {"name": info["name"]},
            },
        }
        self.kubectl.apply(manifest)
        self._backup_kind = "backup"
        self._backup_name = name
        phase = self.kubectl.wait_for(
            lambda: self._cnpg_backup_phase(name),
            timeout=self.config.backup_timeout,
            interval=5,
            description=f"{self.variant.name}: Backup {name}",
        )
        self.metrics["backup"] = {"kind": "Backup", "name": name, "phase": phase}

    def _cnpg_backup_phase(self, name: str) -> str | None:
        try:
            backup = self.kubectl.get("backup", name)
        except KubectlError:
            return None
        phase = str((backup.raw.get("status") or {}).get("phase") or "")
        if phase in {"failed", "walArchivingFailing", "invalid backup definition"}:
            raise BackupError(f"Backup {name} в состоянии {phase}")
        return phase if phase == "completed" else None

    def _backup_zalando(self) -> None:
        pod = self.variant.primary_pod()
        # kubectl exec в Spilo попадает под root, а скрипт бэкапа ходит в
        # PostgreSQL через локальный сокет под текущим OS-пользователем;
        # без postgres получается `role "root" does not exist`.
        output = self.kubectl.exec(
            pod,
            [
                "bash",
                "-lc",
                (
                    "runuser -u postgres -- envdir /run/etc/wal-e.d/env "
                    '/scripts/postgres_backup.sh "$PGDATA"'
                ),
            ],
            container=self.variant.container,
            timeout=self.config.backup_timeout,
        )
        listing = self.kubectl.exec(
            pod,
            [
                "bash",
                "-lc",
                (
                    "runuser -u postgres -- envdir /run/etc/wal-e.d/env "
                    "wal-g backup-list"
                ),
            ],
            container=self.variant.container,
            timeout=120,
        )
        backups = [line for line in listing.splitlines() if line.strip()]
        if not backups:
            raise BackupError("wal-g backup-list не показал ни одного бэкапа")
        # У Zalando бэкап — файл в S3, а не CR: удалять через kubectl нечего.
        self._backup_kind = ""
        self._backup_name = ""
        self.metrics["backup"] = {
            "kind": "wal-g backup-push",
            "backups": len(backups),
            "output": output[-400:],
        }

    def _backup_percona(self) -> None:
        name = f"percona-backup-{self._suffix()}"
        manifest = {
            "apiVersion": "pgv2.percona.com/v2",
            "kind": "PerconaPGBackup",
            "metadata": {
                "name": name,
                "namespace": self.kubectl.namespace,
                "labels": {"app.kubernetes.io/component": "backup-restore"},
            },
            "spec": {"pgCluster": self.variant.name, "repoName": "repo1"},
        }
        self.kubectl.apply(manifest)
        self._backup_kind = "perconapgbackup"
        self._backup_name = name
        state = self.kubectl.wait_for(
            lambda: self._percona_backup_state(name),
            timeout=self.config.backup_timeout,
            interval=5,
            description=f"{self.variant.name}: PerconaPGBackup {name}",
        )
        self.metrics["backup"] = {"kind": "PerconaPGBackup", "name": name, "state": state}

    def _percona_backup_state(self, name: str) -> str | None:
        try:
            backup = self.kubectl.get("perconapgbackup", name)
        except KubectlError:
            return None
        state = str((backup.raw.get("status") or {}).get("state") or "")
        if state in {"Failed", "Dismissed"}:
            raise BackupError(f"PerconaPGBackup {name} в состоянии {state}")
        return state if state == "Succeeded" else None

    def _backup_stackgres(self) -> None:
        name = f"stackgres-backup-{self._suffix()}"
        manifest = {
            "apiVersion": "stackgres.io/v1",
            "kind": "SGBackup",
            "metadata": {
                "name": name,
                "namespace": self.kubectl.namespace,
                "labels": {"app.kubernetes.io/component": "backup-restore"},
            },
            "spec": {"sgCluster": self.variant.name, "managedLifecycle": True},
        }
        self.kubectl.apply(manifest)
        self._backup_kind = "sgbackup"
        self._backup_name = name
        status = self.kubectl.wait_for(
            lambda: self._stackgres_backup_status(name),
            timeout=self.config.backup_timeout,
            interval=5,
            description=f"{self.variant.name}: SGBackup {name}",
        )
        self.metrics["backup"] = {"kind": "SGBackup", "name": name, "status": status}

    def _stackgres_backup_status(self, name: str) -> str | None:
        try:
            backup = self.kubectl.get("sgbackup", name)
        except KubectlError:
            return None
        status = str(
            ((backup.raw.get("status") or {}).get("process") or {}).get("status") or ""
        )
        if status.lower().startswith("failed"):
            raise BackupError(f"SGBackup {name} в состоянии {status}")
        return status if status.lower() == "completed" else None

    # -- восстановление --------------------------------------------------

    def _restore(self, target: str) -> None:
        kind, name = RESTORE_NAMES[self.variant.name]
        self._delete_resource(kind, name)
        relative = {
            "cnpg": CNPG_PLUGINS[self.config.cnpg_plugin]["restore"],
            "zalando": "operators/zalando/backup-restore.yaml",
            "percona": "operators/percona/backup-restore.yaml",
            "stackgres": "operators/stackgres/backup-restore.yaml",
        }[self.variant.name]
        values = {
            **self.values,
            "RESTORE_TARGET_TIME": self._format_target(target),
            "BACKUP_NAME": self._backup_name,
        }
        self._restore_kind = kind
        self._restore_name = name
        self._apply(render_file(relative, values), timeout=600)
        self.metrics["restore"] = {
            "kind": kind,
            "name": name,
            "target_time": values["RESTORE_TARGET_TIME"],
        }

    def _format_target(self, target: str) -> str:
        if self.variant.name in {"cnpg", "percona"}:
            # pgBackRest и CNPG понимают формат PostgreSQL:
            # `YYYY-MM-DD HH:MM:SS+00`.
            return f"{target}+00"
        if self.variant.name == "zalando":
            # Zalando проверяет RFC3339 со смещением, `Z` не подходит.
            return target.replace(" ", "T") + "+00:00"
        # StackGres: ISO 8601 UTC.
        return target.replace(" ", "T") + "Z"

    def _restore_primary(self) -> str | None:
        if self.variant.name == "cnpg":
            return self._cnpg_restore_primary()
        if self.variant.name == "zalando":
            return self._restore_pod_by_selector(
                "application=spilo,cluster-name=zalando-restore,"
                "spilo-role=master"
            )
        if self.variant.name == "percona":
            return self._restore_pod_by_selector(
                "postgres-operator.crunchydata.com/cluster=percona-restore,"
                "postgres-operator.crunchydata.com/role=primary"
            )
        return self._stackgres_restore_primary()

    def _cnpg_restore_primary(self) -> str | None:
        try:
            cluster = self.kubectl.get("cluster", self._restore_name)
        except KubectlError:
            return None
        status = cluster.raw.get("status") or {}
        if int(status.get("readyInstances") or 0) < 1:
            return None
        return status.get("currentPrimary") or None

    def _restore_pod_by_selector(self, selector: str) -> str | None:
        try:
            pods = self.kubectl.pods(selector=selector)
        except KubectlError:
            return None
        if len(pods) != 1:
            return None
        return pods[0].name

    def _stackgres_restore_primary(self) -> str | None:
        for role in ("primary", "master"):
            pod = self._restore_pod_by_selector(
                "app=StackGresCluster,"
                "stackgres.io/cluster-name=stackgres-restore,"
                f"role={role}"
            )
            if pod:
                return pod
        return None

    def _verify_restore(self, restore_started: float | None = None) -> None:
        marker = self._wait_restore_query(
            f"SELECT coalesce((SELECT value FROM {PROBE_TABLE} WHERE id = 1), '')"
        )
        primary_ready = round(time.monotonic() - restore_started, 1) if restore_started else None
        self.metrics["restore_primary_ready_s"] = primary_ready
        after = self._wait_restore_query(
            f"SELECT count(*) FROM {PROBE_TABLE} WHERE id = 2"
        )
        self.invariants["restored"] = True
        self.invariants["marker_present"] = marker.strip() == self.marker
        self.invariants["change_absent"] = after.strip() == "0"
        self.metrics["restored"] = {
            "marker": marker.strip(),
            "after_backup_rows": after.strip(),
            "instances": 1,
            "note": (
                "клон восстанавливается с одним инстансом; затем масштабируется "
                "до двух, чтобы измерить готовность реплики"
            ),
        }

    def _verify_restore_replica(self, restore_started: float) -> None:
        """Масштабирует восстановленный клон до двух инстансов.

        K8s-операторы восстанавливают клон с одним инстансом, а затем
        создают реплику (копия данных с primary или базовый бэкап). Время
        готовности реплики измеряем от начала восстановления и от патча
        масштабирования; реплика считается готовой, когда primary видит её в
        `pg_stat_replication` как streaming.
        """

        scale_started = time.monotonic()
        self._scale_restore_replicas()
        self.metrics["restore_replica_scale_apply_s"] = round(
            time.monotonic() - scale_started, 1
        )
        streaming = self.kubectl.wait_for(
            self._restore_replica_streaming,
            timeout=self.config.restore_timeout,
            interval=5,
            description=f"{self.variant.name}: реплика восстановленного клона",
        )
        self.metrics["restore_replica_ready_s"] = round(
            time.monotonic() - restore_started, 1
        )
        self.metrics["restore_replica_scale_s"] = round(
            time.monotonic() - scale_started, 1
        )
        self.metrics["restore_replica_streaming"] = streaming
        restored = self.metrics.get("restored")
        if isinstance(restored, dict):
            restored["instances"] = 2
            restored["replica_streaming"] = streaming
        self.invariants["replica_ready"] = streaming >= 1

    def _scale_restore_replicas(self) -> None:
        name = self._restore_name
        if self.variant.name == "cnpg":
            body = {"spec": {"instances": 2}}
            kind = "cluster"
        elif self.variant.name == "zalando":
            # Клон уже восстановлен и primary готов. Снимаем `clone`, чтобы
            # новая реплика строилась от primary, а не повторно тянула
            # бэкап из S3 с тем же timestamp.
            body = {"spec": {"numberOfInstances": 2, "clone": None}}
            kind = "postgresql"
        elif self.variant.name == "percona":
            resource = self.kubectl.get("perconapgcluster", name)
            spec = json.loads(json.dumps(resource.raw.get("spec") or {}))
            instances = spec.get("instances") or []
            if not instances:
                raise BackupError("у percona-restore нет spec.instances")
            instances[0]["replicas"] = 2
            kind = "perconapgcluster"
            body = {"spec": {"instances": instances}}
        else:
            kind = "sgcluster"
            body = {"spec": {"instances": 2}}
        self.kubectl.run(
            [
                "patch",
                kind,
                name,
                "--type=merge",
                "-p",
                json.dumps(body, ensure_ascii=False),
            ],
            namespace=self.kubectl.namespace,
            timeout=120,
        )

    def _restore_data_pods(self) -> list[Resource]:
        labels = {
            "cnpg": f"cnpg.io/cluster={self._restore_name}",
            "zalando": (
                f"application=spilo,cluster-name={self._restore_name}"
            ),
            "percona": (
                "postgres-operator.crunchydata.com/cluster="
                f"{self._restore_name}"
            ),
            "stackgres": (
                "app=StackGresCluster,stackgres.io/cluster-name="
                f"{self._restore_name}"
            ),
        }
        try:
            return self.kubectl.pods(selector=labels[self.variant.name])
        except KubectlError:
            return []

    def _restore_replica_streaming(self) -> int | None:
        primary = self._restore_primary()
        if primary is None or not self.kubectl.pod_is_ready(primary):
            return None
        # Во время pg_basebackup в pg_stat_replication уже виден streaming
        # с `replay_lsn = NULL`, а под реплики ещё в Init/Pending и данные
        # не скопированы. Поэтому ждём готовый под реплики, применённый
        # replay_lsn в пределах 64 МиБ от primary и pg_is_in_recovery() на
        # самой реплике.
        try:
            raw = psql_pod(
                self.kubectl,
                primary,
                self.container,
                "SELECT CAST(json_agg(json_build_object("
                "'client_addr', client_addr, 'state', state, "
                "'replay_lag_bytes', CASE WHEN replay_lsn IS NULL THEN NULL "
                "ELSE pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) END"
                ")) AS text) FROM pg_stat_replication",
                database=self.database,
                timeout=30,
            )
            rows = json.loads(raw.strip() or "null") or []
        except (KubectlError, TimeoutError, ValueError):
            return None
        streaming_addrs = {
            str(row.get("client_addr"))
            for row in rows
            if row.get("state") == "streaming"
            and row.get("replay_lag_bytes") is not None
            and float(row.get("replay_lag_bytes") or 0) <= 64 * 1024 * 1024
        }
        if not streaming_addrs:
            return None
        by_ip: dict[str, Resource] = {}
        for pod in self._restore_data_pods():
            if pod.name == primary:
                continue
            ip = (pod.raw.get("status") or {}).get("podIP")
            if ip:
                by_ip[str(ip)] = pod
        ready = 0
        for addr in streaming_addrs:
            pod = by_ip.get(addr)
            if pod is None or not self.kubectl.pod_is_ready(pod):
                continue
            try:
                value = psql_pod(
                    self.kubectl,
                    pod.name,
                    self.container,
                    "SELECT pg_is_in_recovery()",
                    database=self.database,
                    timeout=30,
                )
            except (KubectlError, TimeoutError):
                continue
            if value.strip().lower() in {"t", "true"}:
                ready += 1
        return ready if ready >= 1 else None

    def _wait_restore_query(self, sql: str) -> str:
        # Пока идёт PITR, hot standby уже принимает SELECT и строка маркера
        # может быть видна до достижения targetTime. Поэтому ждём, пока
        # восстановленный под выйдет из recovery и станет primary.
        wrapped = (
            "SELECT CASE WHEN pg_is_in_recovery() "
            f"THEN '__e2e_recovery__' ELSE CAST(({sql}) AS text) END"
        )

        def query() -> str | None:
            pod = self._restore_primary()
            if pod is None or not self.kubectl.pod_is_ready(pod):
                return None
            try:
                value = psql_pod(
                    self.kubectl,
                    pod,
                    self.container,
                    wrapped,
                    database=self.database,
                    timeout=30,
                )
            except (KubectlError, TimeoutError):
                return None
            if value.strip() == "__e2e_recovery__":
                return None
            return value if value.strip() else None

        return self.kubectl.wait_for(
            query,
            timeout=self.config.restore_timeout,
            interval=5,
            description=f"{self.variant.name}: восстановленный кластер отвечает",
        )

    # -- kubectl ---------------------------------------------------------

    def _apply(self, text: str, timeout: float = 300) -> None:
        # В манифестах бэкапа namespace не прописан: он приходит из -n, чтобы
        # бэкап работал в namespace копии стенда (issue #93).
        self.kubectl.run(
            ["apply", "-f", "-"],
            namespace=self.kubectl.namespace,
            input_text=text,
            timeout=timeout,
        )
        self._manifests.append(text)

    def _patch(self, kind: str, name: str, relative: str) -> ClusterPatch:
        resource = self.kubectl.get(kind, name)
        original = json.loads(json.dumps(resource.raw.get("spec") or {}))
        body = json.loads(render_file(relative, self.values))
        self.kubectl.run(
            [
                "patch",
                kind,
                name,
                "--type=merge",
                "-p",
                json.dumps(body, ensure_ascii=False),
            ],
            namespace=self.kubectl.namespace,
            timeout=180,
        )
        patch = ClusterPatch(
            kubectl=self.kubectl,
            kind=kind,
            name=name,
            original_spec=original,
            applied_spec=body.get("spec") or {},
        )
        self._patches.append(patch)
        return patch

    def _wait_crd(self, name: str) -> None:
        self.kubectl.wait_for(
            lambda: _crd_exists(self.kubectl, name),
            timeout=300,
            interval=3,
            description=f"CRD {name}",
        )

    def _delete_resource(self, kind: str, name: str) -> None:
        namespace = self.kubectl.namespace
        if not _resource_exists(self.kubectl, kind, name, namespace=namespace):
            return
        self.kubectl.run(
            ["delete", kind, name, "--ignore-not-found", "--wait=false"],
            namespace=namespace,
            timeout=120,
        )
        self.kubectl.wait_for(
            lambda: not _resource_exists(
                self.kubectl, kind, name, namespace=namespace
            ),
            timeout=300,
            interval=3,
            description=f"удаление {kind}/{name}",
        )

    def _delete_restore_backups(self) -> None:
        """Удаляет CR бэкапов, созданных для клона восстановления.

        Percona при старте клона запускает replica-create backup и создаёт
        `PerconaPGBackup` с `spec.pgCluster = <restore>`. После удаления
        кластера CR остаётся Failed и копится от прогона к прогону.
        """

        if self.variant.name != "percona":
            return
        namespace = self.kubectl.namespace
        try:
            raw = self.kubectl.json(["get", "perconapgbackup"], namespace=namespace)
        except (KubectlError, TimeoutError):
            return
        for item in raw.get("items") or []:
            metadata = item.get("metadata") or {}
            spec = item.get("spec") or {}
            name = str(metadata.get("name") or "")
            if not name or str(spec.get("pgCluster") or "") != self._restore_name:
                continue
            self.kubectl.run(
                ["delete", "perconapgbackup", name, "--ignore-not-found", "--wait=false"],
                namespace=namespace,
                timeout=120,
            )

    def _delete_restore_pvcs(self) -> None:
        """Удаляет оставшиеся PVC восстановленного клона.

        Часть операторов не удаляет PVC вместе с CR; на объёме 80 ГиБ
        оставленный диск быстро съедает квоту зоны и мешает следующему
        варианту. Исходные PVC не трогаем: у них в имени нет restore.
        """

        namespace = self.kubectl.namespace
        try:
            raw = self.kubectl.json(["get", "pvc"], namespace=namespace)
        except (KubectlError, TimeoutError):
            return
        for item in raw.get("items") or []:
            metadata = item.get("metadata") or {}
            name = str(metadata.get("name") or "")
            if self._restore_name not in name:
                continue
            self.kubectl.run(
                ["delete", "pvc", name, "--ignore-not-found", "--wait=false"],
                namespace=namespace,
                timeout=120,
            )
        self.kubectl.wait_for(
            lambda: not any(
                self._restore_name in str((item.get("metadata") or {}).get("name") or "")
                for item in (
                    self.kubectl.json(["get", "pvc"], namespace=namespace).get("items")
                    or []
                )
            ),
            timeout=180,
            interval=3,
            description=f"удаление PVC {self._restore_name}",
        )

    def _cleanup(self) -> None:
        # Сначала снимаем патчи: иначе оператор продолжит создавать бэкапы по
        # расписанию уже после удаления хранилища.
        for patch in reversed(self._patches):
            try:
                patch.revert()
            except (KubectlError, TimeoutError) as exc:
                self.metrics.setdefault("cleanup_errors", []).append(str(exc)[:300])
        # Восстановленный кластер удаляем до хранилища и Secret: пока он жив,
        # оператор продолжает обращаться к объектам, которые мы убираем.
        if self._restore_kind:
            try:
                self._delete_resource(self._restore_kind, self._restore_name)
                self._delete_restore_backups()
                self._delete_restore_pvcs()
            except (KubectlError, TimeoutError) as exc:
                self.metrics.setdefault("cleanup_errors", []).append(str(exc)[:300])
        # CR бэкапа — до SGObjectStorage: у StackGres managedLifecycle удаляет
        # данные из хранилища и без него не отработает.
        if self._backup_kind:
            try:
                self.kubectl.run(
                    [
                        "delete",
                        self._backup_kind,
                        self._backup_name,
                        "--ignore-not-found",
                        "--wait=false",
                    ],
                    namespace=self.kubectl.namespace,
                    timeout=120,
                )
            except (KubectlError, TimeoutError) as exc:
                self.metrics.setdefault("cleanup_errors", []).append(str(exc)[:300])
        for text in reversed(self._manifests):
            # Percona оставляет pgBackRest sidecar в шаблоне подов и после
            # `backups.enabled=false`, а StatefulSet обновляется OnDelete:
            # удалённый Secret сломал бы следующий перезапуск пода (например,
            # в сценарии rpo). Keys не раскрываются в отчёт; Secret остаётся
            # в namespace стенда до его удаления.
            if self.variant.name == "percona" and "percona-pgbackrest-s3" in text:
                continue
            try:
                self.kubectl.run(
                    ["delete", "-f", "-", "--ignore-not-found", "--wait=false"],
                    namespace=self.kubectl.namespace,
                    input_text=text,
                    timeout=180,
                )
            except (KubectlError, TimeoutError) as exc:
                self.metrics.setdefault("cleanup_errors", []).append(str(exc)[:300])


def _resource_exists(
    kubectl: Kubectl,
    kind: str,
    name: str,
    *,
    namespace: str | None = None,
) -> bool:
    return (
        kubectl.run(
            ["get", kind, name],
            namespace=namespace or kubectl.namespace,
            check=False,
            timeout=20,
        ).returncode
        == 0
    )
