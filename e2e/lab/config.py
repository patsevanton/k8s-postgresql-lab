"""Настройки прогона: всё, что читается из окружения один раз."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS_DIR = REPO_ROOT / "e2e" / "artifacts"

VARIANTS = (
    "cnpg",
    "zalando",
    "percona",
    "stackgres",
)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return float(raw)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    """Параметры одного прогона.

    Значения по умолчанию рассчитаны на стенд из шести узлов 4 vCPU / 32 ГБ.
    RPO-писатель держит постоянное соединение на поток, поэтому 16 потоков
    дают на порядки больше коммитов, чем 4–7 в секунду при подключении на
    каждый INSERT, и окно асинхронной репликации становится измеримым.
    Нагрузочный профиль pgbench запускается отдельно (`run.py load`) и
    рассчитан на один вариант за прогон: четыре варианта одновременно делят
    CPU и искажают сравнение. Профиль идёт по двум путям — напрямую в сервис
    primary и через pgBouncer: второй показывает потолок пулера, который на
    session-режиме упирается в число серверных соединений.
    """

    # База namespace и копия стенда (issue #93): копия «a» живёт в
    # postgresql-lab-a, копия «b» — в postgresql-lab-b. Свойство namespace
    # отдаёт фактический namespace копии, поэтому остальной код продолжает
    # обращаться к config.namespace так же, как раньше.
    base_namespace: str = "postgresql-lab"
    copy: str = "a"
    variants: tuple[str, ...] = VARIANTS
    # RPO-писатель: постоянные соединения, каждый поток держит один INSERT в
    # полёте. Это на порядки быстрее подключения на каждый INSERT, поэтому
    # окно асинхронной репликации становится измеримым.
    threads: int = 16
    payload_bytes: int = 1024
    warmup_seconds: float = 15.0
    write_seconds: float = 180.0
    # Нагрузочный профиль pgbench: TPS и перцентили задержки. clients/jobs
    # относятся к одному генератору; E2E_LOAD_GENERATORS=0 — по генератору
    # на каждый узел без primary. 48 клиентов на генератор при пяти узлах без
    # primary дают 240 соединений: это больше прежних 160 и всё ещё помещается
    # в max_connections = 400 прямого пути и в пул 270 серверных соединений.
    load_clients: int = 48
    load_jobs: int = 12
    load_seconds: float = 600.0
    load_payload_bytes: int = 4096
    # Профиль нагрузки: single — один INSERT на транзакцию (базовый замер),
    # business — явная транзакция BEGIN/COMMIT с чтением, изменением и
    # записью в журнал (issue #121).
    load_profile: str = "single"
    # Протокол pgbench: пусто — prepared для single и extended для business
    # (в transaction-режиме PgBouncer именованные prepared statements без
    # max_prepared_statements не работают). Можно задать явно:
    # simple, extended или prepared.
    load_protocol: str = ""
    # Явный размер пула на под пулера для проверки transaction-режима
    # (issue #121). 0 — не менять значение из манифеста.
    pooler_pool_size: int = 0
    load_generators: int = 0
    # Пути нагрузки: service — прямой сервис primary, pgbouncer — пулер.
    # У StackGres пулер это sidecar, и оба пути совпадают: второй пропускается.
    load_paths: tuple[str, ...] = ("service", "pgbouncer")
    # Режим пулера для прогона: session — базовый, transaction — отдельный
    # сценарий (issue #81). Значение применяется к CR перед нагрузкой.
    pool_mode: str = "session"
    # synchronous_commit клиентской сессии для сравнения режимов (issue #65).
    # Пустая строка — дефолт кластера (обычно on).
    load_sync_commit: str = ""
    # Сколько ждать COMMIT при проверке понижения synchronous_commit (#66).
    # Достаточно, чтобы отличить «commit не проходит» от «commit медленный».
    sync_commit_block_seconds: float = 6.0
    failover_timeout: float = 180.0
    recovery_timeout: float = 300.0
    drain_timeout: float = 120.0
    # Сколько зона остаётся выключенной в zone-outage: короткая остановка
    # проверяет только failover, а не застревание подов на зональных PVC.
    zone_outage_seconds: float = 180.0
    # Файл состояния zone-outage: переживает падение скрипта, по нему
    # команда recover возвращает узлы и auto_repair.
    zone_outage_state_file: Path = Path(
        "/tmp/k8s-postgresql-lab-zone-outage.state"
    )
    # Отказ одного узла (issue #164): сколько держать ВМ остановленной и
    # файл состояния для recover после прерванного прогона.
    node_failure_seconds: float = 180.0
    node_failure_state_file: Path = Path(
        "/tmp/k8s-postgresql-lab-node-failure.state"
    )
    # Наполнение БД — предусловие сценариев (issue #162): целевой объём
    # детерминированного набора e2e.dataset. 50 ГиБ по умолчанию, для #157
    # передаётся --target-gib 100.
    database_target_gib: float = 50.0
    # Проверять предусловие наполненной БД перед сценариями. Pvc-expand и
    # data-prep исключены: диск расширяют до заливки, а data-prep её и делает.
    dataset_check: bool = True
    # lag-failover (issue #64): задержка между primary и репликами и сколько
    # её держать до отказа. 300 мс на постоянной записи уже копит мегабайты
    # WAL и переводит Patroni в «нет безопасного кандидата».
    lag_delay: str = "300ms"
    lag_seconds: float = 60.0
    # soak (issue #68): длительность и интервал удаления primary.
    soak_duration: float = 1800.0
    soak_kill_interval: float = 90.0
    ready_timeout: float = 600.0
    # Бэкап и восстановление: маленькая база укладывается в полчаса, но на
    # холодном образе плагина и на 50 ГиБ данных (issue #123) дольше —
    # таймауты увеличиваются через E2E_BACKUP_TIMEOUT и E2E_RESTORE_TIMEOUT.
    # Таймауты раздельные, чтобы ожидание бэкапа не съедало лимит
    # восстановления.
    backup_timeout: float = 1800.0
    restore_timeout: float = 1800.0
    # Плагин CloudNativePG выбирается флагом: Barman Cloud и WAL-G — два
    # разных CNPG-I плагина, одновременно они на одном кластере не живут.
    cnpg_plugin: str = "barman"
    # Размер PVC восстановленного клона в backup (issue #123: под 50 ГиБ
    # данных нужно 80 ГиБ; по умолчанию клон маленький, как в манифестах).
    restore_size: str = "10Gi"
    report_dir: Path = field(default_factory=lambda: ARTIFACTS_DIR)
    run_id: str = ""
    destructive: bool = False
    auto_install: bool = False
    cluster_name: str = "postgres-lab-e2e"
    kubeconfig: str | None = None
    yc_profile: str | None = None

    @property
    def namespace(self) -> str:
        return f"{self.base_namespace}-{self.copy}"

    def with_copy(self, copy: str) -> "Config":
        """Копия стенда — отдельный namespace, остальные параметры общие."""

        if copy not in {"a", "b"}:
            raise ValueError(f"неизвестная копия стенда: {copy} (ожидались a или b)")
        return replace(self, copy=copy)

    @classmethod
    def from_env(cls) -> "Config":
        raw_variants = os.environ.get("E2E_VARIANTS", "")
        variants = tuple(v.strip() for v in raw_variants.split(",") if v.strip())
        if not variants:
            variants = VARIANTS
        unknown = sorted(set(variants) - set(VARIANTS))
        if unknown:
            raise ValueError(f"неизвестные варианты: {', '.join(unknown)}")
        raw_paths = os.environ.get("E2E_LOAD_PATHS", "")
        load_paths = tuple(p.strip() for p in raw_paths.split(",") if p.strip())
        if not load_paths:
            load_paths = cls.load_paths
        unknown_paths = sorted(set(load_paths) - {"service", "pgbouncer"})
        if unknown_paths:
            raise ValueError(f"неизвестные пути нагрузки: {', '.join(unknown_paths)}")
        cnpg_plugin = os.environ.get("E2E_CNPG_PLUGIN", cls.cnpg_plugin)
        restore_size = os.environ.get("E2E_RESTORE_SIZE", cls.restore_size)
        if cnpg_plugin not in {"barman", "walg"}:
            raise ValueError(
                f"неизвестный плагин CloudNativePG: {cnpg_plugin} "
                "(ожидался barman или walg)"
            )
        pool_mode = os.environ.get("E2E_POOL_MODE", cls.pool_mode)
        if pool_mode not in {"session", "transaction"}:
            raise ValueError(
                f"неизвестный режим пулера: {pool_mode} "
                "(ожидался session или transaction)"
            )
        load_profile = os.environ.get("E2E_LOAD_PROFILE", cls.load_profile)
        if load_profile not in {"single", "business"}:
            raise ValueError(
                f"неизвестный профиль нагрузки: {load_profile} "
                "(ожидался single или business)"
            )
        load_protocol = os.environ.get("E2E_LOAD_PROTOCOL", cls.load_protocol)
        if load_protocol not in {"", "simple", "extended", "prepared"}:
            raise ValueError(
                f"неизвестный протокол pgbench: {load_protocol} "
                "(ожидался simple, extended или prepared)"
            )
        return cls(
            base_namespace=os.environ.get("E2E_NAMESPACE", cls.base_namespace),
            copy=os.environ.get("E2E_COPY", cls.copy),
            variants=variants,
            threads=_env_int("E2E_THREADS", cls.threads),
            payload_bytes=_env_int("E2E_PAYLOAD_BYTES", cls.payload_bytes),
            warmup_seconds=_env_float("E2E_WARMUP_SECONDS", cls.warmup_seconds),
            write_seconds=_env_float("E2E_WRITE_SECONDS", cls.write_seconds),
            load_clients=_env_int("E2E_LOAD_CLIENTS", cls.load_clients),
            load_jobs=_env_int("E2E_LOAD_JOBS", cls.load_jobs),
            load_seconds=_env_float("E2E_LOAD_SECONDS", cls.load_seconds),
            load_payload_bytes=_env_int(
                "E2E_LOAD_PAYLOAD_BYTES", cls.load_payload_bytes
            ),
            load_profile=load_profile,
            load_protocol=load_protocol,
            pooler_pool_size=_env_int(
                "E2E_POOLER_POOL_SIZE", cls.pooler_pool_size
            ),
            load_generators=_env_int("E2E_LOAD_GENERATORS", cls.load_generators),
            load_paths=load_paths,
            pool_mode=pool_mode,
            load_sync_commit=os.environ.get("E2E_LOAD_SYNC_COMMIT", cls.load_sync_commit),
            sync_commit_block_seconds=_env_float(
                "E2E_SYNC_COMMIT_BLOCK_SECONDS", cls.sync_commit_block_seconds
            ),
            failover_timeout=_env_float("E2E_FAILOVER_TIMEOUT", cls.failover_timeout),
            recovery_timeout=_env_float("E2E_RECOVERY_TIMEOUT", cls.recovery_timeout),
            drain_timeout=_env_float("E2E_DRAIN_TIMEOUT", cls.drain_timeout),
            zone_outage_seconds=_env_float(
                "E2E_ZONE_OUTAGE_SECONDS", cls.zone_outage_seconds
            ),
            zone_outage_state_file=Path(
                os.environ.get(
                    "E2E_ZONE_OUTAGE_STATE", str(cls.zone_outage_state_file)
                )
            ),
            node_failure_seconds=_env_float(
                "E2E_NODE_FAILURE_SECONDS", cls.node_failure_seconds
            ),
            node_failure_state_file=Path(
                os.environ.get(
                    "E2E_NODE_FAILURE_STATE", str(cls.node_failure_state_file)
                )
            ),
            database_target_gib=_env_float(
                "E2E_TARGET_GIB", cls.database_target_gib
            ),
            dataset_check=_env_bool("E2E_DATASET_CHECK", cls.dataset_check),
            lag_delay=os.environ.get("E2E_LAG_DELAY", cls.lag_delay),
            lag_seconds=_env_float("E2E_LAG_SECONDS", cls.lag_seconds),
            soak_duration=_env_float("E2E_SOAK_DURATION", cls.soak_duration),
            soak_kill_interval=_env_float(
                "E2E_SOAK_KILL_INTERVAL", cls.soak_kill_interval
            ),
            ready_timeout=_env_float("E2E_READY_TIMEOUT", cls.ready_timeout),
            backup_timeout=_env_float("E2E_BACKUP_TIMEOUT", cls.backup_timeout),
            restore_timeout=_env_float("E2E_RESTORE_TIMEOUT", cls.restore_timeout),
            cnpg_plugin=cnpg_plugin,
            restore_size=restore_size,
            report_dir=Path(os.environ.get("E2E_REPORT_DIR", ARTIFACTS_DIR)),
            run_id=os.environ.get("E2E_RUN_ID", ""),
            destructive=_env_bool("E2E_DESTRUCTIVE", False),
            auto_install=_env_bool("E2E_AUTO_INSTALL", False),
            cluster_name=os.environ.get("E2E_CLUSTER_NAME", cls.cluster_name),
            kubeconfig=os.environ.get("KUBECONFIG"),
            yc_profile=os.environ.get("YC_PROFILE"),
        )

    def with_variants(self, variants: tuple[str, ...]) -> "Config":
        return type(self)(**{**self.__dict__, "variants": variants})
