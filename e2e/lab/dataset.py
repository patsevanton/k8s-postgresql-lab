"""Подготовка детерминированной БД большого объёма (issue #123).

Сценарий наполняет таблицу `e2e.dataset` до заданного размера базы
(`--target-gib`, по умолчанию 100 ГиБ). Строка состоит из `id` и текстового
поля на 8000 байт; поле собирается из `md5(id)`, повторённого 250 раз, а
колонка переведена в `STORAGE EXTERNAL`, чтобы PostgreSQL не сжимал
повторяющийся шаблон и объём на диске совпадал с логическим. Данные
детерминированы: для одного и того же `id` всегда одна и та же строка.

Вставка идёт батчами на primary, поэтому сценарий не держит один огромный
WAL-сегмент и позволяет видеть прогресс. Результат — `pg_database_size`,
размер таблицы и её частей, число строк, сгенерированный WAL, время и
перезапуски подов. PVC под такой объём расширяется отдельно (`pvc-expand`
или манифестом до 80–100 ГиБ): 20 ГиБ из базовых манифестов не хватит.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Any

from lab.cluster import Kubectl, KubectlError
from lab.config import Config

SCHEMA = "e2e"
TABLE = "e2e.dataset"
PAYLOAD_REPEAT = 250
PAYLOAD_BYTES = 32 * PAYLOAD_REPEAT  # md5() в hex — 32 символа
DEFAULT_TARGET_GIB = 100.0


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


def _int_from_json(raw: str) -> int:
    return int(raw.strip() or "0")


@dataclass
class DatasetScenario:
    variant: Any
    config: Config
    target_gib: float = DEFAULT_TARGET_GIB
    batch_rows: int = 32768

    def __post_init__(self) -> None:
        self.kubectl: Kubectl = self.variant.kubectl
        self.resume = os.environ.get("E2E_DATA_PREP_RESUME", "").lower() in {
            "1",
            "true",
            "yes",
        }
        self.metrics: dict[str, Any] = {
            "operator": self.variant.name,
            "target_gib": self.target_gib,
            "payload_bytes": PAYLOAD_BYTES,
            "batch_rows": self.batch_rows,
            "generation": (
                "e2e.dataset(id bigint primary key, payload text STORAGE EXTERNAL); "
                "payload = repeat(md5(i::text), 250), id = 1..rows"
            ),
        }
        self.invariants: dict[str, bool] = {}

    def run(self) -> tuple[dict[str, Any], dict[str, bool], str]:
        started = time.monotonic()
        started_epoch = time.time()
        error = ""
        try:
            self.variant.wait_healthy(timeout=self.config.recovery_timeout)
            pods_before = self.variant.data_pods()
            restarts_before = _pod_restarts(self.kubectl, pods_before)
            self.metrics["zones"] = self._zones()
            self.metrics["primary"] = self.variant.primary_pod()

            self.metrics["database_size_before"] = self._database_size()
            existing = self._prepare_table()
            self.metrics["resumed_from_row"] = existing
            wal_before = self._wal_lsn()
            target_bytes = int(self.target_gib * 1024**3)
            inserted = existing
            batches = 0
            replica_wait_s = 0.0
            batch_started = time.monotonic()
            while self._database_size() < target_bytes:
                start = inserted + 1
                # Подготовка 50 ГиБ идёт через сетевой диск и синхронную
                # реплику; обычный synchronous_commit=on и включённый
                # autovacuum растягивают её на часы. Для детерминированного
                # набора данных отключаем autovacuum таблицы и WAL-синхронизацию
                # вставки. Но реплей WAL на реплике медленнее записи на primary
                # (случайные записи страниц), и без паузы реплика уходит на
                # десятки гигабайт: там, где у оператора нет replication slots,
                # WAL старше wal_keep_size удаляется и реплика ломается. Поэтому
                # после каждого батча ждём, пока реплики догонят WAL.
                sql = (
                    "SET synchronous_commit = off; "
                    "SET wal_compression = 'zstd'; "
                    f"INSERT INTO {TABLE}(id, payload) "
                    f"SELECT g, repeat(md5(g::text), {PAYLOAD_REPEAT}) "
                    f"FROM generate_series({start}, {start + self.batch_rows - 1}) AS g"
                )
                self.variant.psql(sql, database=self.variant.database, timeout=600)
                inserted += self.batch_rows
                batches += 1
                size = self._database_size()
                print(
                    f"[{self.variant.key}] data-prep: {inserted} строк, "
                    f"{size / 1024**3:.1f} ГиБ "
                    f"({time.monotonic() - batch_started:.1f}с)",
                    flush=True,
                )
                replica_wait_s += self._wait_replicas_synced()
                if inserted > 50_000_000:
                    raise RuntimeError(
                        "вставлено больше 50 млн строк, а размер базы не достиг цели"
                    )
            self.metrics["replica_wait_s"] = round(replica_wait_s, 1)
            self.metrics["insert_s"] = round(time.monotonic() - batch_started, 1)
            self.metrics["batches"] = batches
            self.metrics["inserted_rows"] = inserted

            # ANALYZE — обычная транзакция с synchronous_commit=on. Если
            # синхронная реплика ещё догоняет WAL после последнего батча,
            # commit ANALYZE ждёт SyncRep. Дожидаемся реплик явно, чтобы
            # таймаут ANALYZE не срабатывал на ожидании синхронизации.
            self.metrics["pre_analyze_replica_wait_s"] = round(
                self._wait_replicas_synced(timeout=3600.0), 1
            )
            analyze_started = time.monotonic()
            self.variant.psql(
                f"ANALYZE {TABLE}",
                database=self.variant.database,
                timeout=3600,
            )
            self.metrics["analyze_s"] = round(time.monotonic() - analyze_started, 1)
            checkpoint_started = time.monotonic()
            self.variant.psql(
                "CHECKPOINT", database=self.variant.database, timeout=1800
            )
            self.metrics["checkpoint_s"] = round(
                time.monotonic() - checkpoint_started, 1
            )

            wal_after = self._wal_lsn()
            self.metrics["wal_bytes"] = self._wal_diff(wal_before, wal_after)
            self.metrics.update(self._table_stats())
            self.metrics["sample_hashes"] = self._sample_hashes()

            pods_after = self.variant.data_pods()
            restarts_after = _pod_restarts(self.kubectl, pods_after)
            self.metrics["restarts_before"] = restarts_before
            self.metrics["restarts_after"] = restarts_after
            self.metrics["restart_delta"] = {
                pod: restarts_after.get(pod, 0) - restarts_before.get(pod, 0)
                for pod in sorted(set(restarts_before) | set(restarts_after))
            }
            health: dict[str, Any] = {}
            healthy = True
            try:
                self.variant.wait_healthy(timeout=self.config.recovery_timeout)
                health = self.variant.health().to_dict()
            except (KubectlError, TimeoutError):
                healthy = False
            self.metrics["health_after"] = health
            self.metrics["database_size_gib"] = round(
                self.metrics["database_size_bytes"] / 1024**3, 2
            )
            from lab.pvc import (
                _all_claims,
                _data_pvcs_for_pods,
                _df_by_pod,
                _pvc_status,
            )

            try:
                mounts = _data_pvcs_for_pods(
                    self.kubectl, pods_after, self.variant.container
                )
                claims = _all_claims(mounts)
                self.metrics["disk_after"] = _df_by_pod(
                    self.kubectl, mounts, self.variant.container
                )
                self.metrics["pvc_status_after"] = _pvc_status(
                    self.kubectl, claims
                )
            except (KubectlError, TimeoutError) as exc:
                self.metrics["disk_after_error"] = str(exc)[:250]
            from lab.events import scenario_events

            self.metrics["events"] = scenario_events(
                self.kubectl,
                [self.variant.name],
                since_epoch=started_epoch,
            )
            self.invariants.update(
                {
                    "target_reached": (
                        self.metrics["database_size_gib"] >= self.target_gib * 0.95
                    ),
                    "rows_match": (
                        self.metrics.get("rows", 0) == inserted
                        and self.metrics.get("max_id", 0) == inserted
                    ),
                    "wal_generated": int(self.metrics.get("wal_bytes") or 0) > 0,
                    "sample_hashes_present": bool(self.metrics["sample_hashes"]),
                    "cluster_healthy": healthy,
                    "no_pod_restarts": all(
                        delta == 0 for delta in self.metrics["restart_delta"].values()
                    ),
                }
            )
        except Exception as exc:  # noqa: BLE001 - сбой идёт в отчёт
            error = f"{type(exc).__name__}: {exc}"
        finally:
            self.metrics["elapsed_s"] = round(time.monotonic() - started, 1)
        return self.metrics, self.invariants, error

    # -- SQL -------------------------------------------------------------

    def _prepare_table(self) -> int:
        """Создаёт таблицу или продолжает прерванную заливку.

        Возвращает число уже вставленных строк, с которого продолжается
        загрузка. Продолжать можно только при `E2E_DATA_PREP_RESUME=1` и
        только если строки идут без пропусков (count == max_id, min_id == 1):
        батч пишется одной транзакцией, поэтому недописанных батчей не
        бывает, а пропуск id означает чужие/ручные данные и таблица
        пересоздаётся.
        """

        variant = self.variant
        variant.psql(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}", database=variant.database)
        existing = 0
        if self.resume:
            exists = variant.psql(
                f"SELECT CASE WHEN to_regclass('{TABLE}') IS NULL THEN 0 ELSE 1 END",
                database=variant.database,
            ).strip()
            if exists == "1":
                raw = variant.psql(
                    "SELECT CAST(json_build_object("
                    "'rows', count(*), 'min_id', min(id), 'max_id', max(id)) AS text) "
                    f"FROM {TABLE}",
                    database=variant.database,
                    timeout=300,
                )
                stats = json.loads(raw)
                rows = int(stats.get("rows") or 0)
                min_id = int(stats.get("min_id") or 0)
                max_id = int(stats.get("max_id") or 0)
                if rows and rows == max_id and min_id == 1:
                    existing = rows
                    print(
                        f"[{variant.key}] data-prep: продолжаю с {existing + 1}-й строки",
                        flush=True,
                    )
                    return existing
        variant.psql(f"DROP TABLE IF EXISTS {TABLE}", database=variant.database)
        variant.psql(
            f"CREATE TABLE {TABLE} (id bigint primary key, payload text not null) "
            "WITH (autovacuum_enabled = false)",
            database=variant.database,
        )
        variant.psql(
            f"ALTER TABLE {TABLE} ALTER COLUMN payload SET STORAGE EXTERNAL",
            database=variant.database,
        )
        return existing

    def _wait_replicas_synced(
        self, allowed_lag_bytes: int = 8 * 1024 * 1024, timeout: float = 3600.0
    ) -> float:
        """Ждёт, пока все реплики применят WAL почти без отставания.

        Lag измеряется в байтах WAL от текущего LSN primary до `replay_lsn`
        реплик. Порог мал намеренно: `wal_keep_size` — 128 МиБ, и батч
        успевает сгенерировать около 100 МиБ WAL; реплики с replication slots
        удержат WAL, но большой лаг всё равно растягивает подготовку.
        """

        expected = int(getattr(self.variant, "expected_replicas", 2))
        started = time.monotonic()

        def synced() -> bool | None:
            raw = self.variant.psql(
                "SELECT CAST(json_build_object("
                "'replicas', count(*) FILTER (WHERE replay_lsn IS NOT NULL), "
                "'max_lag', coalesce(max(pg_wal_lsn_diff("
                "  pg_current_wal_lsn(), replay_lsn)) FILTER ("
                "  WHERE replay_lsn IS NOT NULL), 0)"
                ") AS text) FROM pg_stat_replication",
                database=self.variant.database,
                timeout=60,
            )
            stats = json.loads(raw)
            replicas = int(stats.get("replicas") or 0)
            lag = int(stats.get("max_lag") or 0)
            if replicas < expected:
                return None
            return True if lag <= allowed_lag_bytes else None

        self.kubectl.wait_for(
            synced,
            timeout=timeout,
            interval=2,
            description=(
                f"{self.variant.key}: реплики догнали WAL "
                f"(лаг <= {allowed_lag_bytes / 1024**2:.0f} МиБ)"
            ),
        )
        return time.monotonic() - started

    def _database_size(self) -> int:
        return _int_from_json(
            self.variant.psql(
                "SELECT pg_database_size(current_database())",
                database=self.variant.database,
            )
        )

    def _wal_lsn(self) -> str:
        return self.variant.psql(
            "SELECT pg_current_wal_lsn()", database=self.variant.database
        ).strip()

    def _wal_diff(self, before: str, after: str) -> int:
        return _int_from_json(
            self.variant.psql(
                f"SELECT pg_wal_lsn_diff('{after}', '{before}')::bigint",
                database=self.variant.database,
            )
        )

    def _table_stats(self) -> dict[str, Any]:
        raw = self.variant.psql(
            "SELECT CAST(json_build_object("
            "'rows', count(*), 'min_id', min(id), 'max_id', max(id)) AS text) "
            f"FROM {TABLE}",
            database=self.variant.database,
            timeout=300,
        )
        stats = json.loads(raw)
        result: dict[str, Any] = {
            "rows": int(stats.get("rows") or 0),
            "min_id": int(stats.get("min_id") or 0),
            "max_id": int(stats.get("max_id") or 0),
            "database_size_bytes": self._database_size(),
        }
        sizes = self.variant.psql(
            "SELECT CAST(json_build_object("
            "'table_bytes', pg_table_size('e2e.dataset'::regclass), "
            "'total_bytes', pg_total_relation_size('e2e.dataset'::regclass), "
            "'relation_bytes', pg_relation_size('e2e.dataset'::regclass), "
            "'toast_bytes', pg_table_size('e2e.dataset'::regclass) "
            "  - pg_relation_size('e2e.dataset'::regclass), "
            "'indexes_bytes', pg_indexes_size('e2e.dataset'::regclass)"
            ") AS text)",
            database=self.variant.database,
        )
        result.update(json.loads(sizes))
        return result

    def _sample_hashes(self) -> dict[str, str]:
        raw = self.variant.psql(
            "SELECT CAST(json_object_agg(id::text, md5(payload)) AS text) "
            f"FROM {TABLE} "
            "WHERE id IN (1, 100, 100000, 1000000)",
            database=self.variant.database,
            timeout=120,
        )
        return json.loads(raw) if raw.strip() else {}

    # -- наблюдение ------------------------------------------------------

    def _zones(self) -> list[dict[str, str]]:
        try:
            return [node.to_dict() for node in self.variant.nodes()]
        except (KubectlError, TimeoutError):
            return []
