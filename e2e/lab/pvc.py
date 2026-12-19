"""Проверка расширения PVC с данными PostgreSQL (issue #122).

Сценарий увеличивает размер PVC в CR каждого варианта, ждёт, пока CSI
Яндекса расширит диск и файловую систему, и фиксирует время, статусы PVC,
перезапуски подов, сохранность данных и доступность записи через сервис.

PVC нельзя уменьшить обратно, поэтому сценарий не входит в `all` и запускается
отдельной командой `run.py pvc-expand`. По умолчанию размер увеличивается с
20Gi до 22Gi.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

from lab.cluster import Kubectl, KubectlError
from lab.config import Config

SCHEMA = "e2e"
PROBE_TABLE = "e2e.pvc_probe"
DEFAULT_TARGET = "22Gi"


def parse_quantity(value: str | None) -> float:
    """Размер Kubernetes в ГиБ (или байтах для нестандартных суффиксов)."""

    if not value:
        return 0.0
    text = str(value).strip()
    match = re.fullmatch(r"([0-9.]+)\s*([EPTGMK]i?)?", text)
    if not match:
        return 0.0
    number = float(match.group(1))
    suffix = match.group(2) or ""
    factors = {
        "": 1.0 / (1024**3),
        "Ki": 1.0 / (1024**2),
        "Mi": 1.0 / 1024.0,
        "Gi": 1.0,
        "Ti": 1024.0,
        "Pi": 1024.0**2,
        "K": 1e3 / (1024**3),
        "M": 1e6 / (1024**3),
        "G": 1e9 / (1024**3),
        "T": 1e12 / (1024**3),
    }
    return number * factors.get(suffix, 1.0)


def _data_pvcs_for_pods(
    kubectl: Kubectl, pods: list[str], container: str
) -> dict[str, dict[str, str]]:
    """Под -> {PVC: путь монтирования} для томов с данными PostgreSQL.

    В поде PostgreSQL есть только один PVC с данными, поэтому берём тома
    контейнера с базой; служебные тома (конфиги, секреты) — не PVC.
    """

    result: dict[str, dict[str, str]] = {}
    for pod_name in pods:
        try:
            pod = kubectl.pod(pod_name)
        except KubectlError:
            continue
        spec = pod.raw.get("spec") or {}
        volume_names: dict[str, str] = {}
        for volume in spec.get("volumes") or []:
            claim = (volume.get("persistentVolumeClaim") or {}).get("claimName")
            if claim:
                volume_names[volume.get("name")] = claim
        mounts: dict[str, str] = {}
        for item in spec.get("containers") or []:
            if not isinstance(item, dict):
                continue
            if item.get("name") != container:
                continue
            for mount in item.get("volumeMounts") or []:
                claim = volume_names.get(mount.get("name"))
                if claim:
                    mounts[claim] = str(mount.get("mountPath") or "")
        if not mounts:
            # Контейнер мог называться иначе — берём все PVC пода.
            for item in spec.get("containers") or []:
                if not isinstance(item, dict):
                    continue
                for mount in item.get("volumeMounts") or []:
                    claim = volume_names.get(mount.get("name"))
                    if claim:
                        mounts.setdefault(claim, str(mount.get("mountPath") or ""))
        if mounts:
            result[pod_name] = mounts
    return result


def _df_container(kubectl: Kubectl, pod_name: str, preferred: str) -> str:
    """Контейнер пода, в котором смонтирован PVC с данными PostgreSQL.

    У StackGres контейнер `postgres-util` (через него идёт psql) не монтирует
    том с данными: PGDATA смонтирован только в `patroni` и
    `cluster-controller`. Поэтому `df` надо запускать в контейнере с томом,
    иначе он покажет файловую систему образа пода, а не PVC.
    """

    try:
        pod = kubectl.pod(pod_name)
    except KubectlError:
        return preferred
    spec = pod.raw.get("spec") or {}
    pvc_volume_names = {
        volume.get("name")
        for volume in spec.get("volumes") or []
        if (volume.get("persistentVolumeClaim") or {}).get("claimName")
    }
    candidates: list[str] = []
    for item in spec.get("containers") or []:
        if not isinstance(item, dict):
            continue
        mounts = item.get("volumeMounts") or []
        if any(mount.get("name") in pvc_volume_names for mount in mounts):
            candidates.append(str(item.get("name") or ""))
    if preferred in candidates:
        return preferred
    return candidates[0] if candidates else preferred


def _df_by_pod(
    kubectl: Kubectl,
    mounts_by_pod: dict[str, dict[str, str]],
    container: str,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for pod, mounts in mounts_by_pod.items():
        if not mounts:
            continue
        path = next(iter(mounts.values()))
        actual_container = _df_container(kubectl, pod, container)
        result[pod] = _df_gib(kubectl, pod, actual_container, path)
    return result


def _all_claims(mounts_by_pod: dict[str, dict[str, str]]) -> list[str]:
    claims: set[str] = set()
    for mounts in mounts_by_pod.values():
        claims.update(mounts)
    return sorted(claims)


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


def _pvc_status(kubectl: Kubectl, names: list[str]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for name in names:
        try:
            pvc = kubectl.get("pvc", name)
        except KubectlError as exc:
            result[name] = {"error": str(exc)[:200]}
            continue
        raw = pvc.raw
        status = raw.get("status") or {}
        conditions = []
        for condition in status.get("conditions") or []:
            conditions.append(
                {
                    "type": condition.get("type"),
                    "status": condition.get("status"),
                    "reason": condition.get("reason"),
                    "message": str(condition.get("message") or "")[:200],
                }
            )
        result[name] = {
            "phase": status.get("phase"),
            "capacity": (status.get("capacity") or {}).get("storage"),
            "requested": (
                ((raw.get("spec") or {}).get("resources") or {})
                .get("requests", {})
                .get("storage")
            ),
            "conditions": conditions,
        }
    return result


def _resize_events(kubectl: Kubectl, names: list[str]) -> list[dict[str, Any]]:
    try:
        raw = kubectl.json(
            ["get", "events"], namespace=kubectl.namespace, timeout=30
        )
    except (KubectlError, TimeoutError):
        return []
    wanted = set(names)
    events: list[dict[str, Any]] = []
    for item in raw.get("items") or []:
        involved = (item.get("involvedObject") or {}).get("name")
        if involved not in wanted:
            continue
        reason = item.get("reason") or ""
        if "Resiz" not in reason and "Expand" not in reason and "Volume" not in reason:
            continue
        events.append(
            {
                "object": involved,
                "reason": reason,
                "message": str(item.get("message") or "")[:250],
                "count": item.get("count"),
                "lastTimestamp": item.get("lastTimestamp"),
            }
        )
    return events[-50:]


def _df_gib(kubectl: Kubectl, pod: str, container: str, path: str) -> dict[str, Any]:
    """Размер файловой системы изнутри пода через POSIX `df -Pk`.

    `-Pk` есть и в GNU coreutils, и в busybox, и в UBI-образах, а единица
    измерения всегда 1024 байта. `df -B1` есть не везде.
    """

    mount = path or "/var/lib/postgresql"
    script = (
        f"p={json.dumps(mount)}; "
        "[ -d \"$p\" ] || p=${PGDATA:-/var/lib/postgresql}; "
        "echo \"$p\"; df -Pk \"$p\" | tail -1"
    )
    try:
        output = kubectl.exec(
            pod,
            ["sh", "-c", script],
            container=container,
            timeout=30,
        )
    except (KubectlError, TimeoutError) as exc:
        return {"error": str(exc)[:200], "path": mount}
    lines = [line for line in output.splitlines() if line.strip()]
    if len(lines) < 2:
        return {"path": mount, "raw": output[-200:]}
    path_used = lines[0].strip()
    fields = lines[-1].split()
    result: dict[str, Any] = {"path": path_used}
    if len(fields) >= 4:
        try:
            result["size_gib"] = round(int(fields[1]) * 1024 / (1024**3), 2)
            result["used_gib"] = round(int(fields[2]) * 1024 / (1024**3), 2)
            result["avail_gib"] = round(int(fields[3]) * 1024 / (1024**3), 2)
        except ValueError:
            result["raw"] = lines[-1]
    return result


@dataclass
class PvcExpansionScenario:
    variant: Any
    config: Config
    target: str = DEFAULT_TARGET

    def __post_init__(self) -> None:
        self.kubectl: Kubectl = self.variant.kubectl
        self.metrics: dict[str, Any] = {
            "operator": self.variant.name,
            "target_size": self.target,
            "target_gib": parse_quantity(self.target),
        }
        self.invariants: dict[str, bool] = {}
        self._last_write_error = ""

    # -- сценарий --------------------------------------------------------

    def run(self) -> tuple[dict[str, Any], dict[str, bool], str]:
        started = time.monotonic()
        error = ""
        try:
            self._check_storageclass()
            self._prepare_data()
            pods = self.variant.data_pods()
            mounts_by_pod = _data_pvcs_for_pods(
                self.kubectl, pods, self.variant.container
            )
            names = _all_claims(mounts_by_pod)
            if not names:
                raise RuntimeError("не найдено PVC в подах с данными PostgreSQL")
            self.metrics["pvc_names"] = names
            self.metrics["pvc_mounts"] = mounts_by_pod
            self.metrics["storage_before"] = _pvc_status(self.kubectl, names)
            self.metrics["df_before"] = _df_by_pod(
                self.kubectl, mounts_by_pod, self.variant.container
            )
            self.metrics["primary_before"] = self._safe(self.variant.primary_pod)
            self.metrics["zones_before"] = self._zones()
            self.metrics["sync_before"] = self._safe(self.variant.sync_zone_report)
            restarts_before = _pod_restarts(self.kubectl, pods)

            write_before = self._write_probe("before")
            self.invariants["write_before"] = write_before
            if not write_before:
                if self._last_write_error:
                    self.metrics["write_before_error"] = self._last_write_error
                raise RuntimeError("запись через сервис не работает до расширения")

            resize_started = time.monotonic()
            self.variant.set_storage_size(self.target)
            self.metrics["patch_s"] = round(time.monotonic() - resize_started, 2)

            deadline = time.monotonic() + max(self.config.ready_timeout, 600)
            failures: list[float] = []
            recovered_at: float | None = None
            last_probe_error = ""
            probes_ok = 1
            target_gib = self.metrics["target_gib"]
            last: dict[str, dict[str, Any]] = {}
            last_df: dict[str, Any] = {}
            while time.monotonic() < deadline:
                last = _pvc_status(self.kubectl, names)
                current_pods = self.variant.data_pods()
                current_mounts = _data_pvcs_for_pods(
                    self.kubectl, current_pods, self.variant.container
                )
                last_df = _df_by_pod(
                    self.kubectl, current_mounts, self.variant.container
                )
                # Клиентская запись через сервис: видно, был ли простой.
                if self._write_probe("during"):
                    probes_ok += 1
                    if failures and recovered_at is None:
                        recovered_at = round(time.monotonic() - resize_started, 2)
                else:
                    failures.append(round(time.monotonic() - resize_started, 2))
                    try:
                        self.variant.psql_via_service("SELECT 1", timeout=10)
                    except (KubectlError, TimeoutError) as exc:
                        last_probe_error = str(exc)[:250]

                all_capacity = all(
                    parse_quantity(info.get("capacity")) >= target_gib - 0.01
                    for info in last.values()
                )
                no_pending = all(
                    not any(
                        condition.get("type") == "FileSystemResizePending"
                        and condition.get("status") == "True"
                        for condition in info.get("conditions", [])
                    )
                    for info in last.values()
                )
                # df должен быть снят со всех текущих подов с данными: если
                # под в этот момент перезапускается, его запись с ошибкой или
                # отсутствует, и ждать ещё рано.
                files_ok = len(last_df) >= len(current_pods) and all(
                    "error" not in info
                    and info.get("size_gib", 0) >= target_gib * 0.92
                    for info in last_df.values()
                )
                if all_capacity and no_pending and files_ok:
                    break
                time.sleep(5)
            self.metrics["resize_s"] = round(time.monotonic() - resize_started, 2)
            self.metrics["storage_after"] = last
            self.metrics["df_after"] = last_df
            self.metrics["events"] = _resize_events(self.kubectl, names)
            self.metrics["write_probe_failed_samples"] = len(failures)
            self.metrics["write_probe_first_failure_s"] = failures[0] if failures else None
            self.metrics["write_probe_recovered_s"] = recovered_at
            if last_probe_error:
                self.metrics["write_probe_error"] = last_probe_error
            self.metrics["restarts_before"] = restarts_before
            self.metrics["restarts_after"] = _pod_restarts(
                self.kubectl, self.variant.data_pods()
            )
            self.metrics["restart_delta"] = {
                pod: self.metrics["restarts_after"].get(pod, 0)
                - restarts_before.get(pod, 0)
                for pod in sorted(
                    set(restarts_before) | set(self.metrics["restarts_after"])
                )
            }

            after_pods = self.variant.data_pods()
            claims_after = _data_pvcs_for_pods(
                self.kubectl, after_pods, self.variant.container
            )
            self.metrics["primary_after"] = self._safe(self.variant.primary_pod)
            self.metrics["primary_changed"] = (
                self.metrics["primary_before"] != self.metrics["primary_after"]
            )
            self.metrics["zones_after"] = self._zones()
            self.metrics["sync_after"] = self._safe(self.variant.sync_zone_report)

            healthy = True
            try:
                self.variant.wait_healthy(timeout=self.config.recovery_timeout)
            except (KubectlError, TimeoutError):
                healthy = False
            health_after: dict[str, Any] = {}
            try:
                health_after = self.variant.health().to_dict()
            except (KubectlError, TimeoutError) as exc:
                health_after = {"error": str(exc)[:250]}
            self.metrics["health_after"] = health_after
            write_after = self._write_probe("after")
            marker = self._marker_count()
            marker_after = self._marker_count("after")

            self.invariants.update(
                {
                    "storageclass_expansion": self.invariants.get(
                        "storageclass_expansion", False
                    ),
                    "pvcs_resized": bool(last)
                    and all(
                        parse_quantity(info.get("capacity")) >= target_gib - 0.01
                        for info in last.values()
                    ),
                    "filesystem_resized": bool(last_df)
                    and all(
                        "error" not in info
                        and info.get("size_gib", 0) >= target_gib * 0.92
                        for info in last_df.values()
                    ),
                    "no_filesystem_resize_pending": all(
                        not any(
                            condition.get("type") == "FileSystemResizePending"
                            and condition.get("status") == "True"
                            for condition in info.get("conditions", [])
                        )
                        for info in last.values()
                    ),
                    "cluster_healthy": healthy,
                    "replicas_streaming": int(
                        health_after.get("streaming_replicas") or 0
                    )
                    >= self.variant.expected_replicas,
                    "synchronous_replica": int(
                        health_after.get("synchronous_replicas") or 0
                    )
                    >= self.variant.expected_synchronous,
                    "single_primary": not self.variant.split_brain(),
                    "write_after": write_after,
                    "marker_present": marker_after >= 1,
                    "no_row_loss": marker >= probes_ok + 1,
                }
            )
            self.metrics["probe_rows"] = marker
            self.metrics["probe_after_rows"] = marker_after
            self.metrics["probe_successes"] = probes_ok
            self.metrics["pvc_names_after"] = _all_claims(claims_after)
        except Exception as exc:  # noqa: BLE001 - сбой идёт в отчёт
            error = f"{type(exc).__name__}: {exc}"
        finally:
            self.metrics["elapsed_s"] = round(time.monotonic() - started, 2)
        return self.metrics, self.invariants, error

    # -- шаги ------------------------------------------------------------

    def _check_storageclass(self) -> None:
        try:
            storageclass = self.kubectl.get("storageclass", "yc-network-ssd")
        except KubectlError as exc:
            self.metrics["storageclass_error"] = str(exc)[:250]
            self.invariants["storageclass_expansion"] = False
            raise RuntimeError("нет StorageClass yc-network-ssd") from exc
        raw = storageclass.raw
        allow = bool(raw.get("allowVolumeExpansion"))
        self.metrics["storageclass"] = {
            "name": "yc-network-ssd",
            "allowVolumeExpansion": allow,
            "provisioner": raw.get("provisioner"),
            "volumeBindingMode": raw.get("volumeBindingMode"),
        }
        self.invariants["storageclass_expansion"] = allow
        if not allow:
            raise RuntimeError("yc-network-ssd: allowVolumeExpansion=false")

    def _prepare_data(self) -> None:
        variant = self.variant
        variant.psql(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}", database=variant.database)
        variant.psql(
            f"CREATE TABLE IF NOT EXISTS {PROBE_TABLE} ("
            "id serial primary key, marker text not null, "
            "ts timestamptz not null default now())",
            database=variant.database,
        )
        variant.psql(f"TRUNCATE {PROBE_TABLE}", database=variant.database)
        variant.psql(
            f"GRANT ALL ON TABLE {PROBE_TABLE} TO {variant.user}",
            database=variant.database,
        )
        variant.psql(
            f"GRANT USAGE, CREATE ON SCHEMA {SCHEMA} TO {variant.user}",
            database=variant.database,
        )
        # `id serial` создаёт последовательность; GRANT на таблицу не даёт
        # права на nextval, поэтому lab-пользователь получал permission denied
        # на INSERT (у StackGres пользователь postgres — суперпользователь).
        variant.psql(
            "GRANT USAGE, SELECT ON SEQUENCE "
            f"e2e.pvc_probe_id_seq TO {variant.user}",
            database=variant.database,
        )

    def _write_probe(self, marker: str) -> bool:
        try:
            self.variant.psql_via_service(
                f"INSERT INTO {PROBE_TABLE}(marker) VALUES ('{marker}')",
                timeout=10,
            )
            return True
        except (KubectlError, TimeoutError) as exc:
            self._last_write_error = str(exc)[:250]
            return False

    def _marker_count(self, marker: str | None = None) -> int:
        sql = f"SELECT count(*) FROM {PROBE_TABLE}"
        if marker is not None:
            sql += f" WHERE marker = '{marker}'"
        try:
            raw = self.variant.psql_via_service(sql, timeout=30)
            return int(raw.strip())
        except (KubectlError, TimeoutError, ValueError):
            return 0

    def _zones(self) -> list[dict[str, str]]:
        try:
            return [node.to_dict() for node in self.variant.nodes()]
        except (KubectlError, TimeoutError):
            return []

    @staticmethod
    def _safe(function):
        try:
            return function()
        except Exception as exc:  # noqa: BLE001
            return f"error: {exc}"[:250]
