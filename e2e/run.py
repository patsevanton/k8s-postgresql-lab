#!/usr/bin/env python3
"""E2E-прогон стенда PostgreSQL в Kubernetes.

Запуск из каталога e2e:

    python3 run.py install          # поставить все варианты
    python3 run.py collect          # функциональные проверки, PDB и версии
    python3 run.py coexistence      # две копии каждого варианта в namespace a и b
    python3 run.py drain            # реально вытеснить поды с каждого узла
    python3 run.py failover         # удалить primary у автоfailover-вариантов
    python3 run.py sync-failover    # удалить sync-реплику и проверить переезд
    python3 run.py sync-commit      # показать обход sync через synchronous_commit
    python3 run.py rpo              # запись + отказ + подсчёт потерь
    python3 run.py lag-failover --variants cnpg --delay 300ms
                                    # задержка сети, лаг и отказ primary
    python3 run.py soak --variants cnpg --duration 30m --kill-interval 90s
                                    # серия отказов primary
    python3 run.py zone-outage --zone ru-central1-a --variants cnpg
                                    # остановка узлов зоны и возврат в строй
    python3 run.py recover          # вернуть зону после прерванного zone-outage
    python3 run.py load --variants cnpg --pool-mode transaction
                                    # TPS и соединения в transaction-режиме
    python3 run.py pool-mode --variants cnpg
                                    # что ломает transaction-режим пулера
    python3 run.py load             # pgbench: TPS, перцентили, лаг
    python3 run.py pvc-expand --variants cnpg --size 22Gi
                                    # расширение PVC с данными
    python3 run.py backup           # бэкап в Object Storage и восстановление
    python3 run.py data-prep --variants cnpg --target-gib 50
                                    # детерминированные 50 ГиБ данных (issue #123)
    python3 run.py all              # install + collect + failover + sync-failover

KUBECONFIG берётся из окружения, namespace — postgresql-lab-a (копия a).
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

E2E_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(E2E_DIR))

from lab.backup import BackupError, BackupScenario  # noqa: E402
from lab.cluster import Kubectl, KubectlError  # noqa: E402
from lab.config import Config  # noqa: E402
from lab.dataset import DatasetScenario  # noqa: E402
from lab.load import LoadClient, resolved_protocol  # noqa: E402
from lab.pg import (  # noqa: E402
    CONNECTIONS_SQL,
    LAG_SQL,
    connection_stats,
    replication_lag,
)
from lab.pvc import DEFAULT_TARGET, PvcExpansionScenario  # noqa: E402
from lab.report import RunReport, utc_now  # noqa: E402
from lab.rpo import writer_identity_report  # noqa: E402
from lab.stand import (  # noqa: E402
    Stand,
    StandError,
    assert_e2e_context,
    assert_owned,
)
from lab.workload import ClientWorkload  # noqa: E402
from variants.cnpg import CloudNativePG  # noqa: E402
from variants.percona import Percona  # noqa: E402
from variants.stackgres import StackGres  # noqa: E402
from variants.zalando import Zalando  # noqa: E402

CLASSES = {
    "cnpg": CloudNativePG,
    "zalando": Zalando,
    "percona": Percona,
    "stackgres": StackGres,
}

# Дольше этого soak без WAL-архива запрещён: после серии убийств primary
# pg_rewind может застрять без нужного WAL (docs/failover.md).
SOAK_WAL_ARCHIVE_MIN_DURATION_S = 600.0


def kube(config: Config) -> Kubectl:
    return Kubectl(namespace=config.namespace, kubeconfig=config.kubeconfig)


def build_variants(config: Config, selected: tuple[str, ...] | None = None):
    kubectl = kube(config)
    names = selected or config.variants
    return {name: CLASSES[name](kubectl, config) for name in names}


def ensure_namespace(kubectl: Kubectl) -> None:
    completed = kubectl.run(
        ["create", "namespace", kubectl.namespace, "--dry-run=client", "-o", "yaml"],
        check=False,
    )
    if completed.returncode == 0:
        kubectl.run(["apply", "-f", "-"], input_text=completed.stdout)


def preflight_stand(config: Config) -> None:
    """Проверки до первого действия: стенд наш и context одноразовый."""

    assert_owned(config.cluster_name)
    assert_e2e_context(config.kubeconfig)


def database_size_bytes(variant) -> int:
    """Фактический размер текущей БД PostgreSQL в байтах (issue #162)."""

    raw = variant.psql(
        "SELECT pg_database_size(current_database())",
        database=variant.database,
    ).strip()
    return int(raw or 0)


def database_size_gib(variant) -> float | None:
    try:
        return round(database_size_bytes(variant) / 1024**3, 2)
    except (KubectlError, TimeoutError, ValueError):
        return None


def dataset_preflight(variant, config: Config) -> tuple[bool, dict[str, Any]]:
    """Проверяет, что сценарий запускается на наполненной e2e.dataset БД.

    Объём параметризуется `--target-gib` (по умолчанию 50 ГиБ, для issue
    #157 — 100 ГиБ). Пустая или недонаполненная база — причина не запускать
    сценарий: иначе замеры несравнимы и отчёт смешивает разные условия.
    """

    metrics: dict[str, Any] = {
        "target_gib": config.database_target_gib,
        "database_size_gib": None,
        "dataset_present": False,
    }
    try:
        size_bytes = database_size_bytes(variant)
        size_gib = round(size_bytes / 1024**3, 2)
        metrics["database_size_bytes"] = size_bytes
        metrics["database_size_gib"] = size_gib
        raw = variant.psql(
            "SELECT CASE WHEN to_regclass('e2e.dataset') IS NULL THEN '{}' "
            "ELSE (SELECT CAST(json_build_object("
            "'rows', GREATEST(CAST(reltuples AS bigint), 0), "
            "'bytes', pg_total_relation_size(oid)) AS text) "
            "FROM pg_class WHERE oid = to_regclass('e2e.dataset')) END",
            database=variant.database,
        ).strip()
        info = json.loads(raw or "{}")
        present = bool(info)
        metrics["dataset_present"] = present
        metrics["dataset_estimated_rows"] = int(info.get("rows") or 0)
        metrics["dataset_total_gib"] = round(
            int(info.get("bytes") or 0) / 1024**3, 2
        )
    except (KubectlError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
        metrics["error"] = str(exc)[:300]
        return False, metrics
    threshold = config.database_target_gib * 0.95
    metrics["threshold_gib"] = round(threshold, 2)
    ok = (
        present
        and size_gib >= threshold
        and metrics["dataset_estimated_rows"] > 0
    )
    return ok, metrics


def enforce_dataset_precondition(
    variants: list, config: Config, report: RunReport
) -> set[str]:
    """Записывает размер БД в отчёт и отсекает сценарии на пустой базе (#162)."""

    blocked: set[str] = set()
    if not config.dataset_check:
        return blocked
    for variant in variants:
        ok, metrics = dataset_preflight(variant, config)
        report.set_database_size(variant.key, metrics.get("database_size_gib"))
        if ok:
            print(
                f"[{variant.key}] база наполнена: "
                f"{metrics['database_size_gib']} ГиБ "
                f"(цель {config.database_target_gib:g})",
                flush=True,
            )
            continue
        blocked.add(variant.key)
        report.add_scenario(
            variant.key,
            "dataset",
            "fail",
            metrics=metrics,
            note=(
                "предусловие не выполнено: e2e.dataset отсутствует или БД "
                f"меньше {config.database_target_gib * 0.95:.2f} ГиБ; выполните "
                f"run.py data-prep --variants {variant.name} "
                f"--target-gib {config.database_target_gib:g} (issue #162)"
            ),
        )
        print(
            f"[{variant.key}] предусловие БД не выполнено: "
            f"{metrics.get('database_size_gib')} ГиБ, "
            f"dataset_present={metrics.get('dataset_present')}",
            file=sys.stderr,
        )
    return blocked


def zone_outage_state(config: Config) -> dict[str, Any] | None:
    path = config.zone_outage_state_file
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise StandError(f"не удалось прочитать {path}: {exc}") from exc


def write_zone_outage_state(config: Config, state: dict[str, Any]) -> None:
    path = config.zone_outage_state_file
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    tmp.replace(path)


def clear_zone_outage_state(config: Config) -> None:
    try:
        config.zone_outage_state_file.unlink()
    except FileNotFoundError:
        pass


def node_failure_state(config: Config) -> dict[str, Any] | None:
    path = config.node_failure_state_file
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise StandError(f"не удалось прочитать {path}: {exc}") from exc


def write_node_failure_state(config: Config, state: dict[str, Any]) -> None:
    path = config.node_failure_state_file
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    tmp.replace(path)


def clear_node_failure_state(config: Config) -> None:
    try:
        config.node_failure_state_file.unlink()
    except FileNotFoundError:
        pass


def recover_node_failure(config: Config) -> int:
    """Возвращает остановленный в node-failure узел после прерванного прогона."""

    try:
        state = node_failure_state(config)
    except StandError as exc:
        print(f"[recover] {exc}", file=sys.stderr)
        return 1
    if state is None:
        return 0
    if state.get("cluster_name") != config.cluster_name:
        print(
            f"[recover] state относится к кластеру {state.get('cluster_name')!r}, "
            f"а не {config.cluster_name!r}: проверьте файл "
            f"{config.node_failure_state_file}",
            file=sys.stderr,
        )
        return 1
    instance = str(state.get("instance_id") or "")
    yc_profile = config.yc_profile or state.get("yc_profile")
    stand = Stand(cluster_name=config.cluster_name, yc_profile=yc_profile)
    try:
        if instance:
            print(f"[recover] start instance {instance}", flush=True)
            stand.node_start(instance)
        if state.get("auto_repair_disabled"):
            stand.set_auto_repair(True)
    except StandError as exc:
        print(
            f"[recover] узел не вернулся, state оставлен для повтора: {exc}",
            file=sys.stderr,
        )
        return 1
    clear_node_failure_state(config)
    print(
        f"[recover] узел {state.get('node')}: ВМ запущена, state удалён",
        flush=True,
    )
    return 0


def recover_zone_outage(config: Config) -> int:
    """Возвращает узлы и auto_repair после прерванного zone-outage."""

    try:
        state = zone_outage_state(config)
    except StandError as exc:
        print(f"[recover] {exc}", file=sys.stderr)
        return 1
    if state is None:
        print("[recover] состояния zone-outage нет: возвращать нечего", flush=True)
        return 0
    if state.get("cluster_name") != config.cluster_name:
        print(
            f"[recover] state относится к кластеру {state.get('cluster_name')!r}, "
            f"а не {config.cluster_name!r}: проверьте файл "
            f"{config.zone_outage_state_file}",
            file=sys.stderr,
        )
        return 1
    instances = [str(item) for item in state.get("instances") or []]
    yc_profile = config.yc_profile or state.get("yc_profile")
    stand = Stand(cluster_name=config.cluster_name, yc_profile=yc_profile)
    errors: list[str] = []
    for instance in instances:
        try:
            print(f"[recover] start instance {instance}", flush=True)
            stand.node_start(instance)
        except StandError as exc:
            errors.append(f"start {instance}: {exc}")
    try:
        stand.set_auto_repair(True)
        print("[recover] auto_repair возвращён", flush=True)
    except StandError as exc:
        errors.append(f"auto_repair: {exc}")
    if errors:
        print(
            "[recover] не всё вернулось, state оставлен для повтора: "
            + "; ".join(errors),
            file=sys.stderr,
        )
        return 1
    clear_zone_outage_state(config)
    print(
        f"[recover] зона {state.get('zone')}: узлы запущены, auto_repair включён, "
        "state удалён",
        flush=True,
    )
    return 0


def service_probe(
    variant,
    *,
    host: str | None = None,
    user: str | None = None,
    database: str | None = None,
    sql: str = "SELECT 1",
    timeout: float = 15.0,
) -> str:
    """psql из пода с данными в сервис — настоящий клиентский путь."""

    target = None
    for name in variant.data_pods():
        try:
            if variant.kubectl.pod_is_ready(name):
                target = name
                break
        except KubectlError:
            continue
    if target is None:
        raise KubectlError(["get", "pods"], 1, "нет готового пода с данными")

    password = variant.password()
    command = [
        "env",
        "PGPASSWORD=" + password,
        f"PGSSLMODE={variant.sslmode}",
        "PGCONNECT_TIMEOUT=5",
        "psql",
        "-X",
        "-q",
        "-A",
        "-t",
        "-v",
        "ON_ERROR_STOP=1",
        "-h",
        host or variant.service_host,
        "-p",
        "5432",
        "-U",
        user or variant.user,
        "-d",
        database or variant.database,
        "-c",
        sql,
    ]
    return variant.kubectl.exec(
        target,
        command,
        container=variant.container,
        timeout=timeout,
    )


def pool_sql(variant, *, host: str, steps: list[str], timeout: float = 30.0) -> str:
    """Команды на одном клиентском соединении через пулер.

    Отдельные `-c` — это отдельные транзакции на одном соединении. Чтобы
    увидеть, переживает ли состояние сессии разрыв клиентского соединения,
    сценарий `pool-mode` вызывает функцию дважды: setup и check.
    """

    target = None
    for name in variant.data_pods():
        try:
            if variant.kubectl.pod_is_ready(name):
                target = name
                break
        except KubectlError:
            continue
    if target is None:
        raise KubectlError(["get", "pods"], 1, "нет готового пода с данными")

    password = variant.password()
    command = [
        "env",
        "PGPASSWORD=" + password,
        f"PGSSLMODE={variant.sslmode}",
        "PGCONNECT_TIMEOUT=5",
        "psql",
        "-X",
        "-q",
        "-A",
        "-t",
        "-v",
        "ON_ERROR_STOP=1",
        "-h",
        host,
        "-p",
        "5432",
        "-U",
        variant.user,
        "-d",
        variant.database,
    ]
    for step in steps:
        command.extend(["-c", step])
    return variant.kubectl.exec(
        target, command, container=variant.container, timeout=timeout
    )


def pool_mode_probes(variant, report: RunReport, config: Config) -> None:
    """Поведение пулера в session и transaction режимах (issue #81).

    Каждая проверка — два отдельных клиентских соединения через один и тот
    же под пулера: setup создаёт состояние сессии, check смотрит, увидел ли
    его следующий клиент. В session-режиме серверное соединение закреплено
    за клиентом и после разрыва закрывается, поэтому состояние не должно
    переживать setup. В transaction-режиме соединение возвращается в пул,
    и следующий клиент может получить его вместе с временной таблицей,
    курсором или подготовленным запросом.
    """

    mode = config.pool_mode or "transaction"
    host = variant.pgbouncer_host()
    if not host:
        report.add_scenario(
            variant.key,
            "pool_mode",
            "skip",
            metrics={"requested": mode},
            note="у варианта нет отдельного пулера",
        )
        return
    try:
        actual = variant.ensure_pool_mode(mode)
    except (KubectlError, TimeoutError, NotImplementedError) as exc:
        report.add_scenario(
            variant.key,
            "pool_mode",
            "fail",
            metrics={"requested": mode, "error": str(exc)[:300]},
        )
        return

    endpoint = variant.pooler_probe_endpoint()
    probes = {
        "session_set": {
            "setup": ["SET application_name = 'e2e_pool_probe'"],
            "check": ["SHOW application_name"],
            "marker": "e2e_pool_probe",
        },
        "temp_table": {
            "setup": [
                "CREATE TEMP TABLE e2e_pool_tmp (v int)",
                "INSERT INTO e2e_pool_tmp VALUES (1)",
            ],
            "check": ["SELECT count(*) FROM e2e_pool_tmp"],
            "marker": "1",
        },
        "cursor_with_hold": {
            "setup": [
                "BEGIN",
                "DECLARE e2e_cur CURSOR WITH HOLD FOR SELECT 1",
                "COMMIT",
            ],
            "check": ["FETCH 1 FROM e2e_cur"],
            "marker": "1",
        },
        "prepared_statement": {
            "setup": ["PREPARE e2e_plan AS SELECT 1"],
            "check": ["EXECUTE e2e_plan"],
            "marker": "1",
        },
        "listen_channels": {
            "setup": ["LISTEN e2e_chan"],
            "check": [
                "SELECT coalesce(array_to_string(array_agg(channel), ','), '') "
                "FROM pg_listening_channels() AS t(channel)"
            ],
            "marker": "e2e_chan",
        },
    }
    results: dict[str, dict[str, Any]] = {}
    for probe, steps in probes.items():
        result: dict[str, Any] = {"setup_ok": False, "check_ok": False, "visible": False}
        try:
            pool_sql(variant, host=endpoint, steps=steps["setup"])
            result["setup_ok"] = True
        except (KubectlError, TimeoutError) as exc:
            result["setup_error"] = str(exc)[:300]
            results[probe] = result
            continue
        try:
            output = pool_sql(variant, host=endpoint, steps=steps["check"]).strip()
            result["check_ok"] = True
            result["output"] = output[-200:]
            result["visible"] = steps["marker"] in output
        except (KubectlError, TimeoutError) as exc:
            result["check_error"] = str(exc)[:300]
        results[probe] = result

    leaked = sorted(probe for probe, result in results.items() if result["visible"])
    no_leak = not (mode == "session" and leaked)
    report.add_scenario(
        variant.key,
        "pool_mode",
        "pass" if no_leak else "fail",
        metrics={
            "requested": mode,
            "actual": actual,
            "host": host,
            "endpoint": endpoint,
            "leaked_between_clients": leaked,
            "probes": results,
        },
        invariants={"no_session_state_leak": no_leak},
        note=(
            "visible=true — состояние, созданное одним клиентом, увидел "
            "следующий клиент через тот же пулер. В session-режиме такого "
            "быть не должно, в transaction-режиме PgBouncer не выполняет "
            "server_reset_query и состояние может утечь между клиентами"
        ),
    )


def wait_service_write(
    variant,
    *,
    timeout: float,
    host: str | None = None,
    started: float | None = None,
    sql: str = "SELECT 1",
) -> tuple[float, str]:
    started = time.monotonic() if started is None else started
    last = ""
    while time.monotonic() - started < timeout:
        try:
            value = service_probe(variant, host=host, sql=sql).strip()
        except (KubectlError, TimeoutError) as exc:
            last = str(exc)
        else:
            # INSERT не печатает результат: успешный запуск уже означает,
            # что коммит прошёл. У SELECT проверяем само значение.
            if sql != "SELECT 1" or value == "1":
                return time.monotonic() - started, ""
        time.sleep(0.5)
    return -1.0, last


def functional(variant, report: RunReport) -> None:
    description = variant.describe()
    report.add_description(variant.key, description)
    print(f"[{variant.key}] {json.dumps(description, ensure_ascii=False)[:400]}")

    health = description.get("health") or {}
    separation = variant.sync_zone_report()
    invariants = {
        "server_version": bool(description.get("server_version")),
        "replicas_expected": health.get("streaming_replicas", 0)
        >= variant.expected_replicas,
        "synchronous_expected": health.get("synchronous_replicas", 0)
        == variant.expected_synchronous,
        "sync_zone_separated": bool(separation.get("separated")),
        "all_zones": len(description.get("zones") or []) == 3,
    }

    metrics = {"sync_zone": separation}
    try:
        variant.psql(
            "CREATE TABLE IF NOT EXISTS e2e_check (id serial primary key, v text, ts timestamptz default now())",
            database="postgres",
        )
        variant.psql("INSERT INTO e2e_check(v) VALUES ('direct')", database="postgres")
        metrics["direct_select"] = variant.psql(
            "SELECT count(*) FROM e2e_check", database="postgres"
        ).strip()
        invariants["direct_write"] = int(metrics["direct_select"]) >= 1
    except (KubectlError, TimeoutError) as exc:
        invariants["direct_write"] = False
        metrics["direct_error"] = str(exc)[:300]

    try:
        service_probe(
            variant,
            sql="CREATE TABLE IF NOT EXISTS e2e_service (id serial primary key, v text)",
        )
        service_probe(variant, sql="INSERT INTO e2e_service(v) VALUES ('service')")
        metrics["service_select"] = service_probe(
            variant, sql="SELECT count(*) FROM e2e_service"
        ).strip()
        invariants["service_write"] = int(metrics["service_select"]) >= 1
    except (KubectlError, TimeoutError) as exc:
        invariants["service_write"] = False
        metrics["service_error"] = str(exc)[:300]

    pgbouncer_host = variant.pgbouncer_host()
    if pgbouncer_host:
        try:
            service_probe(variant, host=pgbouncer_host, sql="SELECT 1")
            invariants["pgbouncer"] = True
        except (KubectlError, TimeoutError) as exc:
            invariants["pgbouncer"] = False
            metrics["pgbouncer_error"] = str(exc)[:300]

    report.add_scenario(
        variant.key,
        "functional",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def collect(variant, report: RunReport) -> None:
    report.add_scenario(
        variant.key,
        "pdb",
        "pass",
        metrics={"pdbs": variant.pdb_info()},
    )


def drain(
    kubectls: dict[str, Kubectl],
    variants_by_copy: dict[str, dict[str, Any]],
    report: RunReport,
    config: Config,
) -> None:
    """Реально вытесняет поды с каждого узла и возвращает узел в строй.

    В отличие от проверки одного PDB, `kubectl drain` без `--dry-run`
    действительно выселяет поды: видно, какие поды переехали, а где
    вытеснение встало на бюджете (например, на primary). После каждого узла
    узел возвращается через `uncordon`, дожидаемся Ready и готовности
    вариантов — иначе следующий drain работал бы на полуразобранном стенде.

    Поды считаются по всем копиям стенда: у каждого namespace свой kubectl,
    а в отчёте поды подписаны namespace, чтобы копия b не потерялась.
    """

    any_kubectl = next(iter(kubectls.values()))
    variants = [variant for group in variants_by_copy.values() for variant in group.values()]

    def node_pods(node: str) -> list[str]:
        return sorted(
            f"{kubectl.namespace}/{pod}"
            for kubectl in kubectls.values()
            for pod in kubectl.pods_on_node(node)
        )

    nodes: dict[str, Any] = {}
    for node in any_kubectl.nodes():
        name = node.name
        before = node_pods(name)
        started = time.monotonic()
        try:
            ok, output = any_kubectl.drain(name, timeout=config.drain_timeout)
        except KubectlError as exc:
            ok, output = False, str(exc)
        finally:
            # Даже если drain встал на PDB или по таймауту, узел уже
            # переведён в cordon: без uncordon стенд остаётся полуживым.
            any_kubectl.uncordon(name)
        elapsed = round(time.monotonic() - started, 1)
        after = node_pods(name)
        node_ready = True
        try:
            any_kubectl.wait_node_ready(name, timeout=config.recovery_timeout)
        except TimeoutError:
            node_ready = False
        # 300 с хватает на один namespace; две копии сразу — это 42 пода,
        # и StackGres/Percona после вытеснения поднимаются дольше. Один
        # общий дедлайн на все варианты вместо таймаута на каждый: иначе
        # отчёт врёт про восстановление, хотя стенд уже ожил.
        deadline = time.monotonic() + config.recovery_timeout * 2
        health: dict[str, bool] = {}
        for variant in variants:
            remaining = max(1.0, deadline - time.monotonic())
            try:
                variant.wait_healthy(timeout=remaining)
            except TimeoutError:
                health[variant.key] = False
            else:
                health[variant.key] = True
        restored = node_ready and all(health.values())
        by_copy = {
            copy: all(value for key, value in health.items() if key.endswith(f"/{copy}"))
            for copy in variants_by_copy
        }
        nodes[name] = {
            "ok": ok,
            "elapsed_s": elapsed,
            "node_ready": node_ready,
            "evicted": sorted(set(before) - set(after)),
            "restored": restored,
            "restored_by_copy": by_copy,
            "variants": health,
            "output": output[-400:],
        }

    report.add_scenario(
        "cluster",
        "drain",
        "pass" if all(node["restored"] for node in nodes.values()) else "fail",
        metrics={"nodes": nodes},
    )


def placement(variant) -> list[dict[str, str]]:
    """Под → узел → зона для копии стенда."""

    return [
        {"pod": node.pod, "node": node.node, "zone": node.zone, "role": node.role}
        for node in variant.nodes()
    ]


def coexistence(
    variants_by_copy: dict[str, dict[str, Any]], report: RunReport, config: Config
) -> None:
    """Две копии каждого варианта в разных namespace (issue #93).

    Проверяет то, что не видно при одной копии: поды копий не пересекаются,
    каждая копия раскладывается по трём зонам и трём узлам, маркерная
    запись одной копии не видна в другой, а отказ primary копии `a` не
    меняет primary копии `b` и не рвёт запись в неё.
    """

    import secrets

    for name, left in variants_by_copy["a"].items():
        right = variants_by_copy["b"][name]
        metrics: dict[str, Any] = {}
        invariants: dict[str, bool] = {}

        pods_a = left.data_pods()
        pods_b = right.data_pods()
        metrics["pods_a"] = pods_a
        metrics["pods_b"] = pods_b
        full_a = {f"{left.kubectl.namespace}/{pod}" for pod in pods_a}
        full_b = {f"{right.kubectl.namespace}/{pod}" for pod in pods_b}
        # Голые имена подов у копий могут совпадать (cnpg-1 в обоих
        # namespace) — это не общий под. Пересечение проверяем по полному
        # имени namespace/pod, а для совпавших имён — по UID.
        invariants["pods_disjoint"] = not (full_a & full_b)
        same_named = sorted(set(pods_a) & set(pods_b))
        metrics["same_named_pods"] = same_named
        try:
            invariants["same_named_are_distinct"] = all(
                left.kubectl.pod(pod).raw["metadata"]["uid"]
                != right.kubectl.pod(pod).raw["metadata"]["uid"]
                for pod in same_named
            )
        except (KubectlError, KeyError, TypeError):
            invariants["same_named_are_distinct"] = False
        invariants["three_pods_a"] = len(pods_a) == 3
        invariants["three_pods_b"] = len(pods_b) == 3

        spread_a = placement(left)
        spread_b = placement(right)
        metrics["spread_a"] = spread_a
        metrics["spread_b"] = spread_b
        for copy, spread in (("a", spread_a), ("b", spread_b)):
            zones = {row["zone"] for row in spread if row["zone"]}
            nodes = {row["node"] for row in spread if row["node"]}
            invariants[f"zones_three_{copy}"] = len(zones) == 3
            invariants[f"hosts_three_{copy}"] = len(nodes) == 3
        shared_nodes = sorted(
            {row["node"] for row in spread_a} & {row["node"] for row in spread_b}
        )
        # Совпадение узлов у двух копий — не ошибка: на шести узлах обе
        # копии получают по поду в каждом узле, но каждая всё равно лежит
        # 1/1/1 по зонам. Значение пишется в отчёт, инвариантом не является.
        metrics["shared_nodes"] = shared_nodes

        marker = f"coexist-{int(time.time())}-{secrets.token_hex(4)}"
        metrics["marker"] = marker
        try:
            for variant in (left, right):
                variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=variant.database)
                variant.psql(
                    "CREATE TABLE IF NOT EXISTS e2e.coexist ("
                    "marker text primary key, ts timestamptz default now())",
                    database=variant.database,
                )
                variant.psql(
                    f"GRANT ALL ON TABLE e2e.coexist TO {variant.user}",
                    database=variant.database,
                )
                variant.psql(
                    f"GRANT USAGE, CREATE ON SCHEMA e2e TO {variant.user}",
                    database=variant.database,
                )
            left.psql(
                f"INSERT INTO e2e.coexist(marker) VALUES ('{marker}')",
                database=left.database,
            )
            visible_in_b = right.psql(
                f"SELECT count(*) FROM e2e.coexist WHERE marker = '{marker}'",
                database=right.database,
            ).strip()
            metrics["marker_visible_in_b"] = visible_in_b
            invariants["marker_isolated"] = visible_in_b == "0"
        except (KubectlError, TimeoutError) as exc:
            invariants["marker_isolated"] = False
            metrics["marker_error"] = str(exc)[:300]

        # Отказ primary копии a не должен трогать копию b.
        try:
            b_primary = right.primary_pod()
            a_primary = left.primary_pod()
            metrics["b_primary_before"] = b_primary
            metrics["a_primary"] = a_primary
            started = time.monotonic()
            left.kubectl.delete_pod(a_primary, wait=False)
            elapsed, write_error = wait_service_write(
                left, timeout=config.failover_timeout, started=started
            )
            metrics["a_write_restored_s"] = round(elapsed, 2) if elapsed >= 0 else None
            if write_error:
                metrics["a_write_error"] = write_error[:300]
            invariants["a_write_restored"] = elapsed >= 0
            try:
                b_write = service_probe(
                    right,
                    sql=f"INSERT INTO e2e.coexist(marker) VALUES ('{marker}-b')",
                )
                metrics["b_write_during_failover"] = b_write.strip() or "ok"
                invariants["b_write_during_failover"] = True
            except (KubectlError, TimeoutError) as exc:
                invariants["b_write_during_failover"] = False
                metrics["b_write_error"] = str(exc)[:300]
            metrics["b_primary_after"] = right.primary_pod()
            invariants["b_primary_unchanged"] = metrics["b_primary_after"] == b_primary
            try:
                left.wait_healthy(timeout=config.recovery_timeout)
                invariants["a_healthy"] = True
            except TimeoutError:
                invariants["a_healthy"] = False
        except (KubectlError, TimeoutError) as exc:
            metrics["failover_error"] = str(exc)[:300]
            for key in (
                "a_write_restored",
                "b_write_during_failover",
                "b_primary_unchanged",
                "a_healthy",
            ):
                invariants.setdefault(key, False)

        report.add_scenario(
            left.key,
            "coexistence",
            "pass" if all(invariants.values()) else "fail",
            metrics=metrics,
            invariants=invariants,
        )


def failover(variant, report: RunReport, config: Config) -> None:
    """Удаляет под текущего primary и меряет окно недоступности записи.

    Главная метрика — время до первой успешной записи через сервис primary:
    именно её видит приложение. Смена имени primary фиксируется отдельно:
    StatefulSet успевает пересоздать под раньше, чем истечёт лидерский ключ,
    и тогда Patroni возвращает лидерство тому же поду — это не ошибка, а
    отсутствие простоя.
    """

    old = variant.primary_pod()
    metrics = {"old_primary": old}
    try:
        resource = variant.kubectl.pod(old)
        metrics["old_node"] = variant.kubectl.pod_node(resource)
        metrics["old_zone"] = variant.kubectl.pod_zone(resource)
    except KubectlError:
        pass

    pgbouncer_host = variant.pgbouncer_host()

    started = time.monotonic()
    variant.kubectl.delete_pod(old, wait=False)

    direct_elapsed, error = wait_service_write(
        variant, timeout=config.failover_timeout, started=started
    )
    metrics["t_first_write_s"] = round(direct_elapsed, 2) if direct_elapsed >= 0 else None
    if error:
        metrics["write_error"] = error[:300]

    changed_at = None
    try:
        new = variant.wait_for_new_primary(old, timeout=15)
        changed_at = round(time.monotonic() - started, 2)
    except TimeoutError:
        try:
            new = variant.primary_pod()
        except (KubectlError, TimeoutError):
            new = None
    metrics["new_primary"] = new
    metrics["primary_changed"] = new is not None and new != old
    metrics["t_primary_changed_s"] = changed_at

    # Замер через pgBouncer идёт от того же удаления: у Percona пулер
    # переживает смену лидера хуже прямого сервиса (issue #1850).
    if pgbouncer_host:
        elapsed, error = wait_service_write(
            variant,
            host=pgbouncer_host,
            timeout=config.failover_timeout,
            started=started,
        )
        metrics["t_first_write_pgbouncer_s"] = round(elapsed, 2) if elapsed >= 0 else None
        if error:
            metrics["pgbouncer_write_error"] = error[:300]

    try:
        variant.wait_healthy(timeout=config.recovery_timeout)
        metrics["t_healthy_s"] = round(time.monotonic() - started, 2)
        healthy = True
    except TimeoutError:
        healthy = False
    report.add_scenario(
        variant.key,
        "failover",
        "pass" if healthy and direct_elapsed >= 0 else "fail",
        metrics=metrics,
        invariants={"single_primary": not variant.split_brain()},
    )


def sync_failover(variant, report: RunReport, config: Config) -> None:
    """Удаляет под sync-реплики и проверяет переезд синхронности.

    Требование к режиму: одна реплика `sync`, вторая `async`. После удаления
    sync-пода параллельно замеряется окно записи, а затем проверяется, что
    запись возобновилась, sync снова ровно одна и она в другой зоне, чем
    primary. Личность держателя sync после возврата пода не проверяется:
    смена sync на выжившую реплику — наблюдаемый факт. При строгом режиме
    запись в это время стоит, поэтому отдельно меряется время до первой
    успешной записи через сервис primary.
    """

    name = variant.name
    metrics: dict[str, Any] = {}
    invariants: dict[str, bool] = {}

    before = variant.sync_zone_report()
    metrics["sync_before"] = before
    sync_before = list(before.get("sync_pods") or [])
    invariants["sync_found"] = len(sync_before) == variant.expected_synchronous
    invariants["separated_before"] = bool(before.get("separated"))
    if len(sync_before) != variant.expected_synchronous:
        report.add_scenario(
            variant.key, "sync_failover", "fail", metrics=metrics, invariants=invariants
        )
        return

    victim = sync_before[0]
    metrics["victim"] = victim

    # Таблица для измерения окна записи: SELECT 1 проходит и при
    # заблокированных коммитах, поэтому нужна настоящая запись в WAL.
    try:
        variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=variant.database)
        variant.psql(
            "CREATE TABLE IF NOT EXISTS e2e.sync_probe (ts timestamptz default now())",
            database=variant.database,
        )
        variant.psql(
            f"GRANT ALL ON TABLE e2e.sync_probe TO {variant.user}",
            database=variant.database,
        )
        variant.psql(
            f"GRANT USAGE ON SCHEMA e2e TO {variant.user}",
            database=variant.database,
        )
        probe = "INSERT INTO e2e.sync_probe DEFAULT VALUES"
    except (KubectlError, TimeoutError) as exc:
        metrics["probe_error"] = str(exc)[:300]
        probe = "SELECT 1"

    started = time.monotonic()
    variant.kubectl.delete_pod(victim, wait=False)

    # Наблюдаем за сменой sync-реплики в фоне, пока меряем окно записи.
    # Окно смены sync может быть коротким, поэтому проверка `moved()` в
    # основном потоке после записи может его пропустить. Смена sync —
    # наблюдаемый факт, а не требование: контракт держится на том, что запись
    # возобновилась, sync-реплика одна и она в другой зоне, чем primary.
    observed: list[str] = []
    stop_watch = threading.Event()

    def watch_sync() -> None:
        while not stop_watch.is_set():
            try:
                pods = variant.synchronous_pods()
            except (KubectlError, TimeoutError):
                pods = []
            if len(pods) == variant.expected_synchronous and victim not in pods:
                observed.append(pods[0])
                return
            time.sleep(0.5)

    watcher = threading.Thread(target=watch_sync, daemon=True)
    watcher.start()
    elapsed, error = wait_service_write(
        variant,
        timeout=config.failover_timeout,
        started=started,
        sql=probe,
    )
    stop_watch.set()
    watcher.join(timeout=10)

    invariants["write_resumed"] = elapsed >= 0
    metrics["t_first_write_s"] = round(elapsed, 2) if elapsed >= 0 else None
    metrics["sync_moved_observed"] = observed[0] if observed else None
    if error:
        metrics["write_error"] = error[:300]

    try:
        variant.kubectl.wait_pod_ready(victim, timeout=config.recovery_timeout)
        invariants["victim_ready"] = True
        metrics["t_victim_ready_s"] = round(time.monotonic() - started, 2)
    except TimeoutError:
        invariants["victim_ready"] = False

    # Кластер должен снова сойтись к одной sync-реплике. Кто именно её
    # держит после возврата пода, сценарий не проверяет: важно, что sync
    # снова ровно одна и она в другой зоне, чем primary.
    def sync_restored() -> dict[str, str] | None:
        states = variant.replication_states_by_pod()
        sync_pods = [
            pod for pod, state in states.items() if state in {"sync", "quorum"}
        ]
        if len(sync_pods) == variant.expected_synchronous:
            return states
        return None

    try:
        states_after = variant.kubectl.wait_for(
            sync_restored,
            timeout=config.recovery_timeout,
            interval=1,
            description=f"{name}: снова {variant.expected_synchronous} sync-реплика",
        )
        invariants["sync_restored"] = True
        metrics["t_sync_restored_s"] = round(time.monotonic() - started, 2)
    except TimeoutError:
        invariants["sync_restored"] = False
        try:
            states_after = variant.replication_states_by_pod()
        except (KubectlError, TimeoutError):
            states_after = {}
    metrics["sync_state_by_pod_after"] = states_after
    metrics["victim_state_after"] = states_after.get(victim)

    after_report = variant.sync_zone_report(states=states_after)
    metrics["sync_after_report"] = after_report
    invariants["sync_count_after"] = (
        len(after_report.get("sync_pods") or []) == variant.expected_synchronous
    )
    invariants["separated_after"] = bool(after_report.get("separated"))

    invariants["healthy"] = True
    try:
        variant.wait_healthy(timeout=config.recovery_timeout)
        metrics["t_healthy_s"] = round(time.monotonic() - started, 2)
    except TimeoutError:
        invariants["healthy"] = False

    report.add_scenario(
        variant.key,
        "sync_failover",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def spread_rows(kubectl: Kubectl, variant) -> list[dict[str, str]]:
    """Таблица «под → узел → зона → роль» для preflight и отчёта."""

    rows: list[dict[str, str]] = []
    for pod in variant.data_pods():
        try:
            resource = kubectl.pod(pod)
            node = kubectl.pod_node(resource)
            zone = kubectl.node_zone(node)
        except (KubectlError, TimeoutError):
            rows.append({"pod": pod, "node": "", "zone": "", "role": "unavailable"})
            continue
        rows.append(
            {"pod": pod, "node": node, "zone": zone, "role": variant.pod_role(pod)}
        )
    return rows


def pending_pods(kubectl: Kubectl, prefix: str) -> list[str]:
    """Поды варианта, застрявшие в Pending: обычно ждут зональный PVC."""

    result = []
    for pod in kubectl.pods():
        if not pod.name.startswith(prefix):
            continue
        if (pod.raw.get("status") or {}).get("phase") == "Pending":
            result.append(pod.name)
    return sorted(result)


def measure_write_window(
    variant, *, started: float, timeout: float, on_tick=None
) -> tuple[float | None, float | None, str]:
    """Окно, в которое запись не проходила: первая ошибка и возврат записи.

    SELECT 1 проходит и на изолированном primary, поэтому пробой — реальный
    INSERT: он подтверждает коммит через сервис primary. `on_tick` вызывается
    на каждой итерации: сценарий удерживает зону выключенной, даже если
    платформа поднимает ВМ сама.
    """

    first_failure: float | None = None
    recovered: float | None = None
    last_error = ""
    while time.monotonic() - started < timeout:
        if on_tick is not None:
            on_tick()
        try:
            service_probe(variant, sql="INSERT INTO e2e.zone_probe DEFAULT VALUES")
        except (KubectlError, TimeoutError) as exc:
            last_error = str(exc)[:300]
            if first_failure is None:
                first_failure = round(time.monotonic() - started, 2)
        else:
            if first_failure is not None:
                recovered = round(time.monotonic() - started, 2)
                break
        time.sleep(0.5)
    return first_failure, recovered, last_error


def zone_outage(variant, report: RunReport, config: Config, zone: str) -> None:
    """Обёртка: любой сбой сценария попадает в отчёт, а не роняет прогон."""

    try:
        _zone_outage(variant, report, config, zone)
    except Exception as exc:  # noqa: BLE001 - отчёт важнее трейса
        report.add_scenario(
            variant.key,
            "zone_outage",
            "fail",
            metrics={"zone": zone, "error": f"{type(exc).__name__}: {exc}"[:500]},
        )


def _zone_outage(variant, report: RunReport, config: Config, zone: str) -> None:
    """Остановка узлов зоны и возврат её в строй (issue #58).

    Это отказ зоны, а не сетевая изоляция: ВМ выключаются, kubelet и
    поды умирают, зональные PVC остаются привязанными к зоне. Сценарий
    проверяет то, чего не видит `zone-partition`: пересоздание подов,
    `Pending` у зональных PVC, сходимость `pg_rewind` на возврате и
    отсутствие ручного удаления PVC. Мастер обязан быть в другой зоне,
    иначе отказ уносит API server и проверять нечего.
    """

    name = variant.name
    metrics: dict[str, Any] = {
        "zone": zone,
        "threads_configured": config.threads,
        "payload_bytes": config.payload_bytes,
        "client_path": "service",
        "target_gib": config.database_target_gib,
    }
    invariants: dict[str, bool] = {}
    kubectl = variant.kubectl

    try:
        assert_owned(config.cluster_name)
        leftover = zone_outage_state(config)
    except StandError as exc:
        report.add_scenario(
            variant.key, "zone_outage", "invalid", metrics={"error": str(exc)[:300]}
        )
        return
    if leftover is not None:
        report.add_scenario(
            variant.key,
            "zone_outage",
            "invalid",
            metrics={
                **metrics,
                "state_file": str(config.zone_outage_state_file),
                "leftover_zone": leftover.get("zone"),
                "leftover_instances": leftover.get("instances"),
            },
            note="есть состояние прерванного zone-outage: сначала выполните python3 run.py recover",
        )
        return

    nodes = kubectl.nodes()
    zones = sorted({kubectl.node_zone(node) for node in nodes})
    zone_nodes = [node for node in nodes if kubectl.node_zone(node) == zone]
    metrics["node_zones"] = zones
    metrics["zone_nodes"] = [node.name for node in zone_nodes]
    if not zone_nodes:
        report.add_scenario(
            variant.key,
            "zone_outage",
            "invalid",
            metrics={**metrics, "error": f"зоны {zone} нет среди узлов"},
        )
        return
    if len(zone_nodes) == len(nodes):
        report.add_scenario(
            variant.key,
            "zone_outage",
            "invalid",
            metrics={**metrics, "error": "в зоне все узлы: отказ уносит стенд целиком"},
        )
        return

    stand = Stand(cluster_name=config.cluster_name, yc_profile=config.yc_profile)
    try:
        master_zone = stand.master_zone()
        metrics["master_zone"] = master_zone
    except (StandError, KubectlError) as exc:
        master_zone = ""
        metrics["master_zone_error"] = str(exc)[:300]
    if not master_zone:
        report.add_scenario(
            variant.key,
            "zone_outage",
            "invalid",
            metrics={
                **metrics,
                "error": "не удалось определить зону мастера",
            },
            note="fail-closed: без зоны мастера нельзя убедиться, что отказ не уносит API server",
        )
        return
    if master_zone == zone:
        report.add_scenario(
            variant.key,
            "zone_outage",
            "invalid",
            metrics={
                **metrics,
                "error": "мастер в этой зоне: отказ уносит API server, сценарий не покрывает",
            },
        )
        return

    spread = spread_rows(kubectl, variant)
    metrics["spread_before"] = spread
    separation = variant.sync_zone_report()
    metrics["sync_before"] = separation
    sync_zones = list((separation.get("sync_zones") or {}).values())
    invariants["preflight_spread"] = bool(separation.get("separated")) and bool(sync_zones)
    # Sync-реплика в отказывающей зоне — не повод пропускать сценарий:
    # primary переизберёт sync среди живых кандидатов, запись встанет на
    # время выборов, RPO останется нулевым. Это фиксируется метрикой.
    metrics["sync_in_failing_zone"] = any(z == zone for z in sync_zones)
    if not all(invariants.values()):
        report.add_scenario(
            variant.key,
            "zone_outage",
            "invalid",
            metrics=metrics,
            invariants=invariants,
            note="preflight: primary и sync-реплика должны быть в разных зонах",
        )
        return

    instances: list[str] = []
    for node in zone_nodes:
        try:
            instances.append(kubectl.node_instance_id(node))
        except KubectlError as exc:
            metrics.setdefault("instance_errors", []).append(str(exc)[:200])
    invariants["instances_found"] = len(instances) == len(zone_nodes)
    if not instances:
        report.add_scenario(
            variant.key,
            "zone_outage",
            "invalid",
            metrics=metrics,
            invariants=invariants,
            note="не удалось получить instance id узлов зоны из providerID",
        )
        return

    # auto_repair выключается до старта писателя: если политика не
    # применилась, сценарий не должен останавливать ВМ, иначе проверялось бы
    # пересоздание узла, а не отказ зоны.
    try:
        stand.set_auto_repair(False)
    except StandError as exc:
        report.add_scenario(
            variant.key,
            "zone_outage",
            "invalid",
            metrics={**metrics, "auto_repair_error": str(exc)[:300]},
            note="не удалось выключить auto_repair: остановка узлов проверяла бы "
            "пересоздание, а не отказ зоны",
        )
        return

    state = {
        "cluster_name": config.cluster_name,
        "yc_profile": config.yc_profile,
        "namespace": config.namespace,
        "zone": zone,
        "instances": instances,
        "auto_repair_disabled": True,
        "started_at": utc_now(),
    }
    try:
        write_zone_outage_state(config, state)
    except OSError as exc:
        try:
            stand.set_auto_repair(True)
        except StandError:
            pass
        report.add_scenario(
            variant.key,
            "zone_outage",
            "invalid",
            metrics={**metrics, "state_error": str(exc)[:300]},
            note="не удалось записать state zone-outage: без него прерванный "
            "прогон не восстановить автоматически",
        )
        return

    try:
        variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=variant.database)
        variant.psql(
            "CREATE TABLE IF NOT EXISTS e2e.zone_probe ("
            "ts timestamptz not null default clock_timestamp())",
            database=variant.database,
        )
        variant.psql(
            "CREATE TABLE IF NOT EXISTS e2e.writer ("
            "thread int not null, seq bigint not null, payload text, "
            "ts timestamptz default now(), primary key (thread, seq))",
            database=variant.database,
        )
        variant.psql("TRUNCATE e2e.writer", database=variant.database)
        for table in ("e2e.writer", "e2e.zone_probe"):
            variant.psql(
                f"GRANT ALL ON TABLE {table} TO {variant.user}",
                database=variant.database,
            )
        variant.psql(
            f"GRANT USAGE, CREATE ON SCHEMA e2e TO {variant.user}",
            database=variant.database,
        )
    except (KubectlError, TimeoutError) as exc:
        metrics["probe_error"] = str(exc)[:300]

    # Писатель живёт на узле вне отказывающей зоны: иначе отказ зоны убил
    # бы клиента, и RPO считался бы по пустому логу.
    outside_node = next(
        (node.name for node in nodes if kubectl.node_zone(node) != zone), None
    )
    writer_seconds = int(config.zone_outage_seconds + config.recovery_timeout + 180)
    workload = ClientWorkload(
        kubectl,
        variant.client_config(
            threads=config.threads,
            payload_bytes=config.payload_bytes,
            write_seconds=writer_seconds,
            node_name=outside_node,
        ),
    )
    workload.create()
    time.sleep(config.warmup_seconds)
    metrics["lag_before"] = lag_snapshot(variant)

    stopped_at = started = time.monotonic()

    # Managed Kubernetes возвращает остановленный узел сам: instance group
    # поднимает ВМ через несколько десятков секунд. Для отказа зоны узел
    # должен оставаться выключенным весь window, поэтому сценарий проверяет
    # статус и останавливает ВМ повторно.
    hold_interval = 20.0
    next_hold = time.monotonic()
    platform_restarts = 0

    def hold_zone() -> None:
        nonlocal next_hold, platform_restarts
        if time.monotonic() < next_hold:
            return
        next_hold = time.monotonic() + hold_interval
        for instance in instances:
            try:
                status = stand.node_status(instance)
            except StandError as exc:
                metrics.setdefault("hold_errors", []).append(str(exc)[:200])
                continue
            if status not in {"RUNNING", "STARTING"}:
                continue
            platform_restarts += 1
            print(
                f"[{name}] zone-outage: платформа подняла {instance} ({status}), "
                "останавливаю снова",
                flush=True,
            )
            try:
                stand.node_stop(instance, wait=False)
            except StandError as exc:
                # Гонка с платформой: ВМ уже останавливается или стартует
                # снова. Следующая итерация увидит статус и повторит stop.
                try:
                    status = stand.node_status(instance)
                except StandError:
                    status = ""
                if status not in {"STOPPING", "STOPPED", "STARTING"}:
                    metrics.setdefault("hold_errors", []).append(str(exc)[:200])

    try:
        for instance in instances:
            print(f"[{name}] zone-outage: stop instance {instance}", flush=True)
            stand.node_stop(instance, wait=False)
        # Instance group может поднять остановленную ВМ раньше, чем мы увидим
        # STOPPED, поэтому ждём с повторной остановкой, а не одним
        # wait_node_status: иначе гонка с платформой валит весь сценарий.
        deadline = time.monotonic() + config.recovery_timeout * 3
        pending = set(instances)
        print(f"[{name}] zone-outage: wait instances STOPPED", flush=True)
        while pending:
            for instance in list(pending):
                try:
                    status = stand.node_status(instance)
                except StandError:
                    continue
                if status == "STOPPED":
                    pending.discard(instance)
                    continue
                if status in {"RUNNING", "STARTING"}:
                    platform_restarts += 1
                    print(
                        f"[{name}] zone-outage: платформа подняла {instance} "
                        f"({status}) до STOPPED, останавливаю снова",
                        flush=True,
                    )
                    try:
                        stand.node_stop(instance, wait=False)
                    except StandError as exc:
                        try:
                            status_after = stand.node_status(instance)
                        except StandError:
                            status_after = ""
                        if status_after not in {"STOPPING", "STOPPED", "STARTING"}:
                            metrics.setdefault("hold_errors", []).append(
                                str(exc)[:200]
                            )
            if pending:
                if time.monotonic() >= deadline:
                    raise StandError(
                        "инстансы зоны не перешли в STOPPED за "
                        f"{config.recovery_timeout * 3:.0f}с: {sorted(pending)}"
                    )
                time.sleep(2)
        stopped_at = time.monotonic()
        metrics["t_nodes_stopped_s"] = round(stopped_at - started, 2)
        print(
            f"[{name}] zone-outage: nodes stopped за {metrics['t_nodes_stopped_s']}с, "
            "считаю окно записи",
            flush=True,
        )

        first_failure, recovered, write_error = measure_write_window(
            variant,
            started=started,
            timeout=config.failover_timeout + config.zone_outage_seconds,
            on_tick=hold_zone,
        )
        metrics["t_write_failed_s"] = first_failure
        metrics["t_write_resumed_s"] = recovered
        if write_error:
            metrics["write_error"] = write_error
        # Запись могла ни разу не прерваться: primary был в живой зоне.
        # Это не ошибка сценария — отказ зоны проверяется по PVC и возврату.
        invariants["write_resumed"] = recovered is not None or first_failure is None

        try:
            new_primary = variant.primary_pod()
        except (KubectlError, TimeoutError):
            new_primary = None
        metrics["new_primary"] = new_primary
        invariants["single_primary"] = not variant.split_brain()
        metrics["pending_during"] = pending_pods(kubectl, name)

        # Зона остаётся выключенной заданное время: короткая остановка
        # проверяет только failover, а не застревание подов на PVC.
        remaining = config.zone_outage_seconds - (time.monotonic() - stopped_at)
        while remaining > 0:
            hold_zone()
            step = min(10.0, remaining)
            time.sleep(step)
            remaining -= step
        metrics["platform_restarts"] = platform_restarts
        metrics["pending_before_return"] = pending_pods(kubectl, name)
    finally:
        # Возврат зоны обязателен даже при ошибке: иначе стенд остаётся
        # без двух узлов и следующие сценарии бессмысленны.
        for instance in instances:
            try:
                print(f"[{name}] zone-outage: start instance {instance}", flush=True)
                stand.node_start(instance)
            except StandError as exc:
                # Платформа могла поднять ВМ между проверкой статуса и start.
                try:
                    status = stand.node_status(instance)
                except StandError:
                    status = ""
                if status not in {"RUNNING", "STARTING"}:
                    metrics.setdefault("start_errors", []).append(str(exc)[:200])
        try:
            stand.set_auto_repair(True)
            print(f"[{name}] zone-outage: auto_repair возвращён", flush=True)
        except StandError as exc:
            metrics.setdefault("auto_repair_restore_error", []).append(
                str(exc)[:200]
            )
        if not metrics.get("start_errors") and not metrics.get(
            "auto_repair_restore_error"
        ):
            clear_zone_outage_state(config)
        else:
            metrics["recover_required"] = str(config.zone_outage_state_file)

    returned = time.monotonic()
    nodes_returned = True
    for node in zone_nodes:
        try:
            kubectl.wait_node_ready(node.name, timeout=config.recovery_timeout * 2)
        except TimeoutError:
            nodes_returned = False
    invariants["nodes_returned"] = nodes_returned
    metrics["t_nodes_ready_s"] = round(time.monotonic() - returned, 2)

    healthy = True
    try:
        # После возврата зоны CNPG прогоняет pg_rewind и догоняет WAL:
        # 300с не хватает, когда писатель успел накопить сотни тысяч строк.
        variant.wait_healthy(timeout=config.recovery_timeout * 3)
    except TimeoutError:
        healthy = False
    invariants["cluster_healthy"] = healthy
    metrics["t_healthy_s"] = round(time.monotonic() - returned, 2)
    metrics["t_healthy_from_stop_s"] = round(time.monotonic() - started, 2)
    metrics["pending_after"] = pending_pods(kubectl, name)
    invariants["pods_not_pending"] = not metrics["pending_after"]
    metrics["spread_after"] = spread_rows(kubectl, variant)
    try:
        health = variant.health().to_dict()
    except (KubectlError, TimeoutError):
        health = {}
    metrics["health_after"] = health
    invariants["replicas_rejoined"] = (
        (health or {}).get("streaming_replicas", 0) >= variant.expected_replicas
    )

    workload.stop()
    try:
        workload.wait_finished(timeout=config.recovery_timeout)
    except TimeoutError:
        pass
    summary = workload.summary()
    workload.delete()

    present, present_error = read_present_seqs(variant)
    from lab.rpo import compute_loss

    loss = compute_loss(summary.confirmed, present, summary.errors)
    metrics["rpo"] = loss.to_dict()
    invariants["present_read"] = bool(present)
    if present_error:
        metrics["present_error"] = present_error
    invariants["rpo_zero"] = (
        loss.confirmed_total > 0 and loss.lost_total == 0
    )
    metrics["duration_s"] = round(time.monotonic() - started, 1)

    note = ""
    if platform_restarts:
        note = (
            "Managed Kubernetes сам поднимал остановленные ВМ; сценарий "
            f"останавливал их повторно ({platform_restarts} раз), чтобы "
            "удержать зону выключенной весь window"
        )
    report.add_scenario(
        variant.key,
        "zone_outage",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
        note=note,
    )


def _node_conditions(kubectl: Kubectl, node_name: str) -> dict[str, str]:
    try:
        node = kubectl.node(node_name)
    except (KubectlError, TimeoutError):
        return {}
    conditions: dict[str, str] = {}
    for item in (node.raw.get("status") or {}).get("conditions") or []:
        conditions[str(item.get("type") or "")] = str(item.get("status") or "")
    return conditions


def _unknown_container_pods(kubectl: Kubectl, prefix: str) -> list[str]:
    """Поды варианта с ContainerStatusUnknown/Unknown после возврата узла."""

    result: list[str] = []
    try:
        pods = kubectl.pods()
    except (KubectlError, TimeoutError):
        return result
    for pod in pods:
        if not pod.name.startswith(prefix):
            continue
        status = pod.raw.get("status") or {}
        phase = str(status.get("phase") or "")
        unknown = phase == "Unknown"
        for container in (status.get("containerStatuses") or []) + (
            status.get("initContainerStatuses") or []
        ):
            waiting = (container.get("state") or {}).get("waiting") or {}
            if waiting.get("reason") == "ContainerStatusUnknown":
                unknown = True
        if unknown:
            result.append(pod.name)
    return sorted(result)


def _cleanup_node_failure(
    variant, node_name: str, metrics: dict[str, Any]
) -> None:
    """Чистит ContainerStatusUnknown-поды и зависшие taint-и, фиксируя в отчёте."""

    kubectl = variant.kubectl
    unknown_before = _unknown_container_pods(kubectl, variant.name)
    deleted: list[str] = []
    for pod in unknown_before:
        try:
            kubectl.delete_pod(pod, wait=False)
            deleted.append(pod)
        except (KubectlError, TimeoutError):
            pass
    taints = []
    try:
        node = kubectl.node(node_name)
        taints = list((node.raw.get("spec") or {}).get("taints") or [])
    except (KubectlError, TimeoutError):
        pass
    stuck_taints = [
        f"{item.get('key')}:{item.get('effect')}"
        for item in taints
        if str(item.get("key") or "").startswith("node.kubernetes.io/")
    ]
    removed_taints: list[str] = []
    for item in taints:
        key = str(item.get("key") or "")
        effect = str(item.get("effect") or "")
        if not key.startswith("node.kubernetes.io/"):
            continue
        try:
            kubectl.run(
                ["taint", "nodes", node_name, f"{key}:{effect}-"],
                check=False,
                timeout=30,
            )
            removed_taints.append(f"{key}:{effect}")
        except (KubectlError, TimeoutError):
            pass
    time.sleep(2)
    unknown_after = _unknown_container_pods(kubectl, variant.name)
    metrics["manual_cleanup"] = {
        "unknown_pods_before": unknown_before,
        "unknown_pods_deleted": deleted,
        "unknown_pods_after": unknown_after,
        "stuck_taints_before": stuck_taints,
        "taints_removed": removed_taints,
    }


def node_failure(
    variant, report: RunReport, config: Config, zone: str = "", node: str = ""
) -> None:
    """Обёртка: сбой сценария попадает в отчёт, а не роняет прогон."""

    try:
        _node_failure(variant, report, config, zone=zone, node=node)
    except Exception as exc:  # noqa: BLE001 - отчёт важнее трейса
        report.add_scenario(
            variant.key,
            "node_failure",
            "fail",
            metrics={
                "zone": zone,
                "node": node,
                "error": f"{type(exc).__name__}: {exc}"[:500],
            },
        )


def _node_failure(
    variant, report: RunReport, config: Config, *, zone: str, node: str
) -> None:
    """Отказ одного узла через yc compute instance stop (issue #164).

    В отличие от zone-outage останавливается одна ВМ, а второй узел той же
    зоны остаётся жив: поды с зональными PVC могут переехать на него. ВМ
    удерживается выключенной окно `node_failure_seconds`; если платформа
    Managed Kubernetes поднимает её сама, это считается `platform_restarts` и
    `t_vm_return_s`, а не «возвратом того же узла». Сценарий измеряет
    STOPPED/NotReady/Unknown/Ready, переезд подов внутри зоны, Multi-Attach,
    смену primary/sync, кворум, RPO под нагрузкой и ручную чистку.
    """

    name = variant.name
    kubectl = variant.kubectl
    metrics: dict[str, Any] = {
        "zone": zone,
        "node": node,
        "threads_configured": config.threads,
        "payload_bytes": config.payload_bytes,
        "client_path": "service",
        "target_gib": config.database_target_gib,
    }
    invariants: dict[str, bool] = {}

    try:
        assert_owned(config.cluster_name)
        leftover = node_failure_state(config)
    except StandError as exc:
        report.add_scenario(
            variant.key, "node_failure", "invalid", metrics={"error": str(exc)[:300]}
        )
        return
    if leftover is not None:
        report.add_scenario(
            variant.key,
            "node_failure",
            "invalid",
            metrics={
                **metrics,
                "state_file": str(config.node_failure_state_file),
                "leftover_node": leftover.get("node"),
                "leftover_instance": leftover.get("instance_id"),
            },
            note="есть состояние прерванного node-failure: сначала выполните python3 run.py recover",
        )
        return

    nodes = kubectl.nodes()
    by_name = {item.name: item for item in nodes}
    spread = spread_rows(kubectl, variant)
    metrics["spread_before"] = spread
    pod_nodes = {row["pod"]: row for row in spread}
    primary = variant.primary_pod()
    metrics["old_primary"] = primary
    target_node = node
    if not target_node:
        if zone:
            candidates = [
                item.name for item in nodes if kubectl.node_zone(item) == zone
            ]
        else:
            candidates = [item.name for item in nodes]
        if not candidates:
            report.add_scenario(
                variant.key,
                "node_failure",
                "invalid",
                metrics={**metrics, "error": f"нет узлов для zone={zone or 'any'}"},
            )
            return
        # По умолчанию — узел с primary варианта: тогда проверяется и
        # переезд пода с зональным PVC, и смена primary. Если primary в зоне
        # не входит в кандидаты, берём любой узел с подом варианта.
        primary_row = pod_nodes.get(primary) or {}
        primary_node = primary_row.get("node") or ""
        if primary_node in candidates:
            target_node = primary_node
        else:
            with_pod = [
                item for item in candidates
                if any(row.get("node") == item for row in spread)
            ]
            target_node = (with_pod or candidates)[0]
    if target_node not in by_name:
        report.add_scenario(
            variant.key,
            "node_failure",
            "invalid",
            metrics={**metrics, "error": f"узел {target_node} не найден"},
        )
        return
    target_zone = kubectl.node_zone(target_node)
    metrics["node"] = target_node
    metrics["zone"] = target_zone
    zone_nodes = [
        item.name for item in nodes if kubectl.node_zone(item) == target_zone
    ]
    metrics["zone_nodes"] = zone_nodes
    invariants["second_node_in_zone"] = len(zone_nodes) >= 2
    if not invariants["second_node_in_zone"]:
        report.add_scenario(
            variant.key,
            "node_failure",
            "invalid",
            metrics=metrics,
            invariants=invariants,
            note="в зоне нет второго узла: отказ узла не отличить от отказа зоны",
        )
        return
    try:
        instance_id = kubectl.node_instance_id(target_node)
    except (KubectlError, TimeoutError) as exc:
        report.add_scenario(
            variant.key,
            "node_failure",
            "invalid",
            metrics={**metrics, "error": str(exc)[:300]},
        )
        return
    metrics["instance_id"] = instance_id
    pods_on_node_before = kubectl.pods_on_node(target_node)
    metrics["pods_on_node_before"] = pods_on_node_before
    separation = variant.sync_zone_report()
    metrics["sync_before"] = separation
    invariants["preflight_sync"] = bool(separation.get("separated"))
    metrics["quorum_before"] = variant.health().to_dict()

    stand = Stand(cluster_name=config.cluster_name, yc_profile=config.yc_profile)
    try:
        variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=variant.database)
        variant.psql(
            "CREATE TABLE IF NOT EXISTS e2e.writer ("
            "thread int not null, seq bigint not null, payload text, "
            "ts timestamptz default now(), primary key (thread, seq))",
            database=variant.database,
        )
        variant.psql("TRUNCATE e2e.writer", database=variant.database)
        variant.psql(
            "CREATE TABLE IF NOT EXISTS e2e.node_probe ("
            "ts timestamptz not null default clock_timestamp())",
            database=variant.database,
        )
        for table in ("e2e.writer", "e2e.node_probe"):
            variant.psql(
                f"GRANT ALL ON TABLE {table} TO {variant.user}",
                database=variant.database,
            )
        variant.psql(
            f"GRANT USAGE, CREATE ON SCHEMA e2e TO {variant.user}",
            database=variant.database,
        )
    except (KubectlError, TimeoutError) as exc:
        metrics["probe_error"] = str(exc)[:300]

    other_nodes = [item.name for item in nodes if item.name != target_node]
    writer_node = next(
        (item for item in other_nodes if kubectl.node_zone(item) != target_zone),
        other_nodes[0] if other_nodes else None,
    )
    metrics["writer_node"] = writer_node
    workload = ClientWorkload(
        kubectl,
        variant.client_config(
            threads=config.threads,
            payload_bytes=config.payload_bytes,
            write_seconds=int(
                config.node_failure_seconds + config.recovery_timeout + 300
            ),
            node_name=writer_node,
        ),
    )
    workload.create()
    time.sleep(config.warmup_seconds)
    metrics["lag_before"] = lag_snapshot(variant)

    state = {
        "cluster_name": config.cluster_name,
        "yc_profile": config.yc_profile,
        "namespace": config.namespace,
        "node": target_node,
        "zone": target_zone,
        "instance_id": instance_id,
        "auto_repair_disabled": False,
        "started_at": utc_now(),
    }
    try:
        write_node_failure_state(config, state)
    except OSError as exc:
        workload.stop()
        workload.delete()
        report.add_scenario(
            variant.key,
            "node_failure",
            "invalid",
            metrics={**metrics, "state_error": str(exc)[:300]},
            note="не удалось записать state node-failure",
        )
        return

    started = time.monotonic()
    t_stopped: float | None = None
    t_not_ready: float | None = None
    t_unknown: float | None = None
    t_vm_return: float | None = None
    t_write_failure: float | None = None
    t_write_recovered: float | None = None
    platform_restarts = 0
    write_errors = 0
    pending_seen: set[str] = set()
    last_write_error = ""

    def sample_conditions() -> None:
        nonlocal t_not_ready, t_unknown
        conditions = _node_conditions(kubectl, target_node)
        ready = conditions.get("Ready")
        elapsed = round(time.monotonic() - started, 2)
        if ready == "False" and t_not_ready is None:
            t_not_ready = elapsed
        if ready == "Unknown" and t_unknown is None:
            t_unknown = elapsed

    last_hold_stop = 0.0

    def stop_if_platform_returned() -> None:
        nonlocal platform_restarts, t_vm_return, last_hold_stop
        try:
            status = stand.node_status(instance_id)
        except StandError as exc:
            metrics.setdefault("hold_errors", []).append(str(exc)[:200])
            return
        if status not in {"RUNNING", "STARTING"}:
            return
        # stop асинхронный: статус ещё несколько секунд остаётся RUNNING,
        # поэтому повторяем stop и считаем возврат не чаще раза в 20 с.
        if time.monotonic() - last_hold_stop < 20:
            return
        last_hold_stop = time.monotonic()
        if t_vm_return is None:
            t_vm_return = round(time.monotonic() - started, 2)
        platform_restarts += 1
        print(
            f"[{name}] node-failure: платформа подняла {instance_id} ({status}), "
            "останавливаю снова для удержания окна",
            flush=True,
        )
        try:
            stand.node_stop(instance_id, wait=False)
        except StandError as exc:
            metrics.setdefault("hold_errors", []).append(str(exc)[:200])

    try:
        print(
            f"[{name}] node-failure: stop {target_node} ({instance_id}) в зоне "
            f"{target_zone}, окно {config.node_failure_seconds:.0f}с",
            flush=True,
        )
        stand.node_stop(instance_id, wait=False)
        deadline = started + config.node_failure_seconds
        while time.monotonic() < deadline:
            sample_conditions()
            if t_stopped is None:
                try:
                    if stand.node_status(instance_id) == "STOPPED":
                        t_stopped = round(time.monotonic() - started, 2)
                except StandError as exc:
                    metrics.setdefault("hold_errors", []).append(str(exc)[:200])
            else:
                stop_if_platform_returned()
            try:
                service_probe(
                    variant, sql="INSERT INTO e2e.node_probe DEFAULT VALUES", timeout=10
                )
            except (KubectlError, TimeoutError) as exc:
                write_errors += 1
                last_write_error = str(exc)[:300]
                if t_write_failure is None:
                    t_write_failure = round(time.monotonic() - started, 2)
            else:
                if t_write_failure is not None and t_write_recovered is None:
                    t_write_recovered = round(time.monotonic() - started, 2)
            for pod_name in pending_pods(kubectl, name):
                pending_seen.add(pod_name)
            time.sleep(2)
        metrics["t_nodes_stopped_s"] = t_stopped
        metrics["t_not_ready_s"] = t_not_ready
        metrics["t_unknown_s"] = t_unknown
        metrics["t_vm_return_s"] = t_vm_return
        metrics["platform_restarts"] = platform_restarts
        metrics["pending_during"] = sorted(pending_seen)
    finally:
        # Возврат узла обязателен при любой ошибке или Ctrl-C.
        try:
            print(f"[{name}] node-failure: start instance {instance_id}", flush=True)
            stand.node_start(instance_id)
        except StandError as exc:
            metrics.setdefault("start_errors", []).append(str(exc)[:200])
        if not metrics.get("start_errors"):
            clear_node_failure_state(config)
        else:
            metrics["recover_required"] = str(config.node_failure_state_file)

    returned = time.monotonic()
    metrics["t_write_failed_s"] = t_write_failure
    metrics["t_write_resumed_s"] = t_write_recovered
    metrics["write_errors"] = write_errors
    if last_write_error:
        metrics["write_error"] = last_write_error
    invariants["write_resumed"] = (
        t_write_failure is None or t_write_recovered is not None
    )

    nodes_returned = True
    try:
        kubectl.wait_node_ready(target_node, timeout=config.recovery_timeout * 2)
    except TimeoutError:
        nodes_returned = False
    invariants["nodes_returned"] = nodes_returned
    metrics["t_ready_s"] = round(time.monotonic() - started, 2)
    metrics["t_ready_after_return_s"] = round(time.monotonic() - returned, 2)

    healthy = True
    try:
        variant.wait_healthy(timeout=config.recovery_timeout * 3)
    except TimeoutError:
        healthy = False
    invariants["cluster_healthy"] = healthy
    metrics["t_healthy_s"] = round(time.monotonic() - returned, 2)
    metrics["t_healthy_from_stop_s"] = round(time.monotonic() - started, 2)

    # Чистим ContainerStatusUnknown-поды и зависшие taint-и после возврата.
    _cleanup_node_failure(variant, target_node, metrics)
    pods_not_pending = True
    try:
        variant.wait_healthy(timeout=config.recovery_timeout)
    except TimeoutError:
        pods_not_pending = False
    metrics["pending_after"] = pending_pods(kubectl, name)
    invariants["pods_not_pending"] = pods_not_pending and not metrics["pending_after"]
    metrics["t_pods_ready_s"] = round(time.monotonic() - returned, 2)
    metrics["t_pods_ready_from_stop_s"] = round(time.monotonic() - started, 2)

    try:
        new_primary = variant.primary_pod()
    except (KubectlError, TimeoutError):
        new_primary = None
    metrics["new_primary"] = new_primary
    metrics["primary_changed"] = new_primary is not None and new_primary != primary
    invariants["single_primary"] = not variant.split_brain()
    after_report = variant.sync_zone_report()
    metrics["sync_after"] = after_report
    invariants["sync_quorum"] = len(after_report.get("sync_pods") or []) == (
        variant.expected_synchronous
    )
    invariants["sync_separated"] = bool(after_report.get("separated"))
    try:
        health = variant.health().to_dict()
    except (KubectlError, TimeoutError):
        health = {}
    metrics["health_after"] = health
    invariants["replicas_rejoined"] = (
        int((health or {}).get("streaming_replicas") or 0)
        >= variant.expected_replicas
    )

    spread_after = spread_rows(kubectl, variant)
    metrics["spread_after"] = spread_after
    moved = []
    for row in spread_after:
        before = pod_nodes.get(row["pod"])
        if before and before.get("node") != row.get("node"):
            moved.append(
                {
                    "pod": row["pod"],
                    "from_node": before.get("node"),
                    "to_node": row.get("node"),
                    "from_zone": before.get("zone"),
                    "to_zone": row.get("zone"),
                    "same_zone": before.get("zone") == row.get("zone"),
                }
            )
    metrics["pods_moved"] = moved
    metrics["pods_moved_within_zone"] = [
        item for item in moved if item["same_zone"]
    ]

    from lab.events import scenario_events

    events_after = scenario_events(
        kubectl,
        [name],
        since_epoch=time.time() - (time.monotonic() - started) - 5,
    )
    metrics["events"] = events_after
    multi_attach = [
        item for item in events_after
        if "multi-attach" in json.dumps(item, ensure_ascii=False).lower()
    ]
    metrics["multi_attach_events"] = multi_attach

    workload.stop()
    try:
        workload.wait_finished(timeout=config.recovery_timeout)
    except TimeoutError:
        pass
    summary = workload.summary()
    workload.delete()
    present, present_error = read_present_seqs(variant)
    from lab.rpo import compute_loss

    loss = compute_loss(summary.confirmed, present, summary.errors)
    metrics["rpo"] = loss.to_dict()
    invariants["present_read"] = bool(present)
    if present_error:
        metrics["present_error"] = present_error
    invariants["rpo_zero"] = loss.confirmed_total > 0 and loss.lost_total == 0
    metrics["duration_s"] = round(time.monotonic() - started, 1)

    report.add_scenario(
        variant.key,
        "node_failure",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
        note=(
            "ВМ узла удерживалась выключенной окно node-failure; "
            f"платформа поднимала её {platform_restarts} раз"
            if platform_restarts
            else "ВМ узла вернулась после возврата сценарием"
        ),
    )


def lag_snapshot(variant) -> dict:
    """Снимок лага репликации; ошибка не должна ронять сценарий."""

    try:
        payload = variant.sql_json(LAG_SQL)
    except (KubectlError, TimeoutError, ValueError):
        return {}
    return replication_lag(payload or {})


def connection_snapshot(variant) -> dict[str, int]:
    """Серверные соединения на primary; для сравнения режимов пулера (#81)."""

    try:
        payload = variant.sql_json(CONNECTIONS_SQL)
    except (KubectlError, TimeoutError, ValueError):
        return {}
    return connection_stats(payload or {})


def merge_connections(
    peaks: dict[str, int], snapshot: dict[str, int]
) -> None:
    for key, value in snapshot.items():
        peaks[key] = max(peaks.get(key, 0), value)


def _cpu_millicores(value: str) -> int:
    if value.endswith("m"):
        return int(float(value[:-1]))
    return int(float(value) * 1000)


def _memory_mi(value: str) -> int:
    if value.endswith("Mi"):
        return int(float(value[:-2]))
    if value.endswith("Gi"):
        return int(float(value[:-2]) * 1024)
    if value.endswith("Ki"):
        return int(float(value[:-2]) / 1024)
    return int(float(value) / (1024 * 1024))


def top_usage(
    kubectl: Kubectl, *, prefixes: tuple[str, ...] = (), names: tuple[str, ...] = ()
) -> dict[str, dict[str, int]]:
    """Текущее потребление подов по `kubectl top`.

    Без фильтров возвращает все поды namespace: для нагрузки нужны и поды
    варианта, и генераторы, иначе узкое место клиента выглядит как узкое
    место базы.
    """

    try:
        completed = kubectl.run(
            ["top", "pods", "--no-headers"],
            namespace=kubectl.namespace,
            check=False,
            timeout=30,
        )
    except (KubectlError, TimeoutError):
        return {}
    wanted = set(names)
    usage: dict[str, dict[str, int]] = {}
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        name, cpu, memory = parts[0], parts[1], parts[2]
        if wanted:
            if name not in wanted:
                continue
        elif prefixes and not name.startswith(prefixes):
            continue
        try:
            usage[name] = {
                "cpu_m": _cpu_millicores(cpu),
                "memory_mi": _memory_mi(memory),
            }
        except ValueError:
            continue
    return usage


def node_usage(kubectl: Kubectl) -> dict[str, dict[str, float]]:
    """CPU и память узлов: на шести узлах 4 vCPU общий потолок виден сразу."""

    try:
        completed = kubectl.run(
            ["top", "nodes", "--no-headers"], check=False, timeout=30
        )
    except (KubectlError, TimeoutError):
        return {}
    usage: dict[str, dict[str, float]] = {}
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        name, cpu, cpu_percent, memory = parts[0], parts[1], parts[2], parts[3]
        try:
            usage[name] = {
                "cpu_m": float(_cpu_millicores(cpu)),
                "cpu_percent": float(cpu_percent.rstrip("%")),
                "memory_mi": float(_memory_mi(memory)),
                "memory_percent": float(parts[4].rstrip("%")) if len(parts) > 4 else 0.0,
            }
        except ValueError:
            continue
    return usage


def pod_limits(kubectl: Kubectl, *, prefixes: tuple[str, ...]) -> dict[str, dict[str, int]]:
    """Суммарные лимиты контейнеров пода: без них `kubectl top` не говорит,
    упёрся под в потолок или просто работал."""

    limits: dict[str, dict[str, int]] = {}
    for pod in kubectl.pods():
        if prefixes and not pod.name.startswith(prefixes):
            continue
        cpu_m = 0
        memory_mi = 0
        spec = pod.raw.get("spec") or {}
        for container in spec.get("containers") or []:
            resources = (container.get("resources") or {}).get("limits") or {}
            try:
                cpu_m += _cpu_millicores(str(resources.get("cpu") or "0"))
                memory_mi += _memory_mi(str(resources.get("memory") or "0"))
            except ValueError:
                continue
        limits[pod.name] = {"cpu_m": cpu_m, "memory_mi": memory_mi}
    return limits


def merge_usage(
    peaks: dict[str, dict[str, int]], snapshot: dict[str, dict[str, int]]
) -> None:
    for pod, values in snapshot.items():
        current = peaks.setdefault(pod, {"cpu_m": 0, "memory_mi": 0})
        current["cpu_m"] = max(current["cpu_m"], values["cpu_m"])
        current["memory_mi"] = max(current["memory_mi"], values["memory_mi"])


def merge_node_usage(
    peaks: dict[str, dict[str, float]], snapshot: dict[str, dict[str, float]]
) -> None:
    for node, values in snapshot.items():
        current = peaks.setdefault(
            node,
            {"cpu_m": 0.0, "cpu_percent": 0.0, "memory_mi": 0.0, "memory_percent": 0.0},
        )
        for key, value in values.items():
            current[key] = max(current.get(key, 0.0), value)


def bottleneck(
    usage: dict[str, dict[str, int]],
    limits: dict[str, dict[str, int]],
    *,
    threshold: float = 0.85,
) -> list[dict[str, Any]]:
    """Поды, которые подошли к своему лимиту CPU или памяти.

    Список отсортирован по доле лимита: первый элемент — самый вероятный
    ограничитель, из-за которого TPS перестал расти. Именно это и нужно
    предлагать в PR — поднять лимит или добавить реплик, а не гадать.
    """

    items: list[dict[str, Any]] = []
    for pod, peak in usage.items():
        limit = limits.get(pod) or {}
        for resource, peak_key, limit_key in (
            ("cpu", "cpu_m", "cpu_m"),
            ("memory", "memory_mi", "memory_mi"),
        ):
            peak_value = peak.get(peak_key) or 0
            limit_value = limit.get(limit_key) or 0
            if not limit_value:
                continue
            ratio = peak_value / limit_value
            items.append(
                {
                    "pod": pod,
                    "resource": resource,
                    "peak": peak_value,
                    "limit": limit_value,
                    "ratio": round(ratio, 3),
                    "at_limit": ratio >= threshold,
                }
            )
    return sorted(items, key=lambda item: item["ratio"], reverse=True)


def merge_lag(samples: list[dict]) -> dict:
    merged: dict[str, float | int | None] = {}
    for key, aggregate in (
        ("max_write_lag_s", max),
        ("max_flush_lag_s", max),
        ("max_replay_lag_s", max),
        ("streaming", min),
        ("synchronous", min),
    ):
        values = [sample[key] for sample in samples if sample.get(key) is not None]
        merged[key] = aggregate(values) if values else None
    return merged


def pg_sync_settings(variant) -> dict[str, str]:
    """Настройки WAL/репликации с primary: без них TPS несравним между прогонами."""

    keys = (
        "synchronous_commit",
        "synchronous_standby_names",
        "max_connections",
        "shared_buffers",
        "work_mem",
        "wal_level",
    )
    settings: dict[str, str] = {}
    for key in keys:
        try:
            settings[key] = variant.psql(f"SHOW {key}", database="postgres").strip()
        except (KubectlError, TimeoutError):
            settings[key] = "unavailable"
    return settings


def _wait_setting(variant, key: str, expected: str, timeout: float = 15) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if variant.psql(f"SHOW {key}", database="postgres").strip() == expected:
                return True
        except (KubectlError, TimeoutError):
            pass
        time.sleep(0.5)
    return False


def sync_commit(variant, report: RunReport, config: Config) -> None:
    """Показывает, что RPO 0 держится на договорённости клиента, а не на кластере.

    Сильная проверка подменяет `synchronous_standby_names` именем
    несуществующей реплики: сессия с `synchronous_commit = on` не может
    подтвердить COMMIT и упирается в `statement_timeout`, а сессия с
    `synchronous_commit = local` коммитит сразу. Строка `local` есть на
    primary, но не подтверждена ни одной репликой и потеряется при его
    отказе; настройка снимается в `finally` через `ALTER SYSTEM RESET`, а не
    возвратом исходного значения: `ALTER SYSTEM SET` оставляет строку в
    `postgresql.auto.conf`, и она перекрывает `postgresql.conf`, которым
    управляет Patroni, после чего Patroni не может переключить sync-реплику.

    Подмена идёт через `ALTER SYSTEM`, но CloudNativePG запускает PostgreSQL
    с `allow_alter_system = off` и отвечает `ALTER SYSTEM is not allowed in
    this environment`. Для такого варианта остаётся слабая проверка: сервер
    принимает `SET synchronous_commit = local` в сессии при кластерном
    дефолте `on`, то есть клиент может понизить гарантию, но показать
    остановку записи без правки конфигурации оператора нельзя. Это не отказ
    кластера, а демонстрация границы гарантии (issue #66).
    """

    metrics: dict[str, Any] = {}
    invariants: dict[str, bool] = {}
    original = variant.psql("SHOW synchronous_standby_names", database="postgres").strip()
    metrics["synchronous_standby_names_original"] = original
    # Пустое значение — strict sync не настроен, проверять нечего.
    if not original:
        report.add_scenario(
            variant.key,
            "sync_commit",
            "skip",
            metrics=metrics,
            invariants=invariants,
            note="synchronous_standby_names пуст: strict sync не настроен",
        )
        return

    variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=variant.database)
    variant.psql(
        "CREATE TABLE IF NOT EXISTS e2e.sync_commit_probe ("
        "id bigserial primary key, tag text, ts timestamptz default now())",
        database=variant.database,
    )
    variant.psql(
        "DELETE FROM e2e.sync_commit_probe WHERE tag IN "
        "('local', 'default', 'after')",
        database=variant.database,
    )

    bogus = "e2e_sync_commit_absent"
    block_ms = int(config.sync_commit_block_seconds * 1000)
    metrics["bogus_standby"] = bogus
    altered = False
    changed = False
    try:
        try:
            variant.psql(
                f"ALTER SYSTEM SET synchronous_standby_names = '{bogus}'",
                database="postgres",
            )
            altered = True
            variant.psql("SELECT pg_reload_conf()", database="postgres")
            changed = _wait_setting(
                variant, "synchronous_standby_names", bogus, timeout=15
            )
        except (KubectlError, TimeoutError) as exc:
            metrics["alter_system_error"] = str(exc)[:300]
        metrics["sync_check_scope"] = "cluster" if changed else "session"

        if changed:
            # Сессия обходит sync: COMMIT возвращается, не дожидаясь реплики.
            local_started = time.monotonic()
            try:
                variant.psql(
                    f"SET statement_timeout = {block_ms}; "
                    "SET synchronous_commit = local; "
                    "INSERT INTO e2e.sync_commit_probe(tag) VALUES ('local')",
                    database=variant.database,
                    timeout=config.sync_commit_block_seconds + 30,
                )
                invariants["local_committed"] = True
            except (KubectlError, TimeoutError) as exc:
                invariants["local_committed"] = False
                metrics["local_error"] = str(exc)[:300]
            metrics["local_commit_s"] = round(time.monotonic() - local_started, 3)

            # Дефолтная сессия ждёт несуществующую sync-реплику. Клиентский
            # таймаут не рвёт COMMIT на сервере, поэтому ждём появление
            # бэкенда в wait_event=SyncRep и снимаем его сами.
            default_started = time.monotonic()
            blocked: dict[str, Any] = {}

            def _blocked_insert() -> None:
                try:
                    variant.psql(
                        "INSERT INTO e2e.sync_commit_probe(tag) "
                        "VALUES ('default')",
                        database=variant.database,
                        timeout=25,
                    )
                    blocked["committed"] = True
                except (KubectlError, TimeoutError) as exc:
                    blocked["error"] = str(exc)[:300]

            thread = threading.Thread(target=_blocked_insert, daemon=True)
            thread.start()
            blocked_pid = None
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    raw = variant.psql(
                        "SELECT pid FROM pg_stat_activity "
                        "WHERE wait_event = 'SyncRep' "
                        "AND query LIKE '%sync_commit_probe%' "
                        "AND pid <> pg_backend_pid() LIMIT 1",
                        database="postgres",
                    ).strip()
                except (KubectlError, TimeoutError):
                    raw = ""
                if raw:
                    blocked_pid = int(raw)
                    break
                time.sleep(0.25)
            invariants["default_blocked"] = blocked_pid is not None
            metrics["default_wait_s"] = round(time.monotonic() - default_started, 3)
            if blocked_pid is not None:
                try:
                    variant.psql(
                        f"SELECT pg_terminate_backend({blocked_pid})",
                        database="postgres",
                    )
                except (KubectlError, TimeoutError) as exc:
                    metrics["terminate_error"] = str(exc)[:300]
            thread.join(timeout=15)
            # Клиент почти всегда видит ошибку: мы снимаем бэкенд сами.
            # Фактический COMMIT проверяем по строке ниже: Patroni может
            # вернуть synchronous_standby_names, пока бэкенд ещё ждёт.
            metrics["client_saw_error"] = bool(blocked.get("error"))
            if "error" in blocked:
                metrics["default_error"] = blocked["error"]
            # Убираем возможную строку, чтобы следующий прогон считал честно.
            try:
                leftover = variant.psql(
                    "SELECT count(*) FROM e2e.sync_commit_probe "
                    "WHERE tag = 'default'",
                    database=variant.database,
                ).strip()
                if leftover and int(leftover) > 0:
                    metrics["default_rows_left"] = int(leftover)
                    variant.psql(
                        "DELETE FROM e2e.sync_commit_probe "
                        "WHERE tag = 'default'",
                        database=variant.database,
                    )
            except (KubectlError, TimeoutError):
                pass
        else:
            # ALTER SYSTEM запрещён (CloudNativePG). Проверяем контракт
            # сессии: сервер принимает local при дефолте on.
            try:
                accepted = variant.psql(
                    "SET synchronous_commit = local; "
                    "INSERT INTO e2e.sync_commit_probe(tag) VALUES ('local'); "
                    "SHOW synchronous_commit",
                    database=variant.database,
                ).strip()
                invariants["local_accepted"] = accepted == "local"
                invariants["local_committed"] = True
            except (KubectlError, TimeoutError) as exc:
                invariants["local_accepted"] = False
                metrics["local_error"] = str(exc)[:300]
            metrics["mode_note"] = (
                "ALTER SYSTEM запрещён оператором: проверен только контракт "
                "сессии, без остановки записи."
            )
    finally:
        # Восстановление обязательно, если ALTER SYSTEM успел сработать.
        # RESET убирает строку из postgresql.auto.conf: SET оставил бы там
        # исходное значение, и оно перекрыло бы postgresql.conf Patroni.
        if altered:
            restored = False
            restored_value = ""
            deadline = time.monotonic() + 30
            try:
                variant.psql(
                    "ALTER SYSTEM RESET synchronous_standby_names",
                    database="postgres",
                )
                variant.psql("SELECT pg_reload_conf()", database="postgres")
                while time.monotonic() < deadline:
                    try:
                        raw = variant.psql(
                            "SELECT current_setting('synchronous_standby_names') "
                            "|| '|' || count(*) FILTER (WHERE sync_state = 'sync') "
                            "FROM pg_stat_replication",
                            database="postgres",
                        ).strip()
                    except (KubectlError, TimeoutError):
                        time.sleep(0.5)
                        continue
                    setting, _, sync_count = raw.rpartition("|")
                    if (
                        setting
                        and setting != bogus
                        and sync_count.isdigit()
                        and int(sync_count) >= 1
                    ):
                        restored = True
                        restored_value = setting
                        break
                    time.sleep(0.5)
            except (KubectlError, TimeoutError) as exc:
                metrics["restore_error"] = str(exc)[:300]
            invariants["settings_restored"] = restored
            if restored:
                metrics["synchronous_standby_names_restored"] = restored_value
                # Patroni мог выбрать другую sync-реплику, пока действовала
                # подмена: важно, что управление вернулось к нему, а не
                # конкретное имя.
                if restored_value != original:
                    metrics["synchronous_standby_names_changed"] = restored_value

    # Без подмены обычная запись должна проходить: стенд не сломан.
    try:
        variant.psql(
            "INSERT INTO e2e.sync_commit_probe(tag) VALUES ('after')",
            database=variant.database,
        )
        invariants["write_resumed"] = True
    except (KubectlError, TimeoutError) as exc:
        invariants["write_resumed"] = False
        metrics["write_after_error"] = str(exc)[:300]

    # local-строка уже видна на primary, но не подтверждена ни одной репликой:
    # после failover её может не оказаться ни на ком другом. Считаем, сколько
    # таких строк осталось в таблице, чтобы отчёт не был голословным.
    try:
        rows = variant.psql(
            "SELECT tag || ':' || count(*) FROM e2e.sync_commit_probe "
            "WHERE tag IN ('local', 'default', 'after') GROUP BY tag ORDER BY tag",
            database=variant.database,
        )
        metrics["probe_rows"] = rows.strip()
        invariants["blocked_row_absent"] = "default:" not in rows
    except (KubectlError, TimeoutError):
        pass
    metrics["bypass_note"] = (
        "Строка tag=local записана с synchronous_commit=local: она есть на "
        "primary, но не гарантирована ни на одной реплике и может пропасть "
        "при отказе primary."
    )
    report.add_scenario(
        variant.key,
        "sync_commit",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def load(variant, report: RunReport, config: Config, path: str = "service") -> None:
    """Нагрузочный профиль pgbench: TPS, перцентили и лаг репликации.

    Это не отказ, а baseline: сколько вариант держит на постоянных
    соединениях. Запускать по одному варианту за прогон — четыре варианта
    одновременно делят CPU узлов и искажают сравнение. Путь `pgbouncer`
    отдельно показывает потолок пулера: в session-режиме каждый клиент
    занимает серверное соединение до конца сессии.
    """

    # Сценарий rpo только что переключил primary. Если стартовать генераторы
    # сразу, часть клиентов не подключится к ещё не готовому кластеру, и TPS
    # с перцентилями будут занижены. Ждём готовности явно.
    variant.wait_ready()

    variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=variant.database)
    variant.psql(
        "CREATE TABLE IF NOT EXISTS e2e.load ("
        "id bigserial primary key, client int not null, payload text, "
        "ts timestamptz default now())",
        database=variant.database,
    )
    # Чистый старт: иначе диск заполнится прошлыми прогонами, а TPS будет
    # падать на autovacuum.
    variant.psql("TRUNCATE e2e.load", database=variant.database)
    if config.load_profile == "business":
        variant.psql(
            "CREATE TABLE IF NOT EXISTS e2e.business_account ("
            "id int primary key, balance bigint not null default 0, "
            "updated_at timestamptz not null default now())",
            database=variant.database,
        )
        variant.psql(
            "CREATE TABLE IF NOT EXISTS e2e.business_ledger ("
            "id bigserial primary key, client int not null, "
            "account_id int not null, payload text, "
            "ts timestamptz default now())",
            database=variant.database,
        )
        # 10 000 счетов: случайный id в транзакции не создаёт одну горячую
        # строку и не подменяет нагрузку блокировкой единственного счёта.
        variant.psql(
            "INSERT INTO e2e.business_account(id, balance) "
            "SELECT g, 0 FROM generate_series(1, 10000) AS g "
            "ON CONFLICT (id) DO NOTHING",
            database=variant.database,
        )
        variant.psql("TRUNCATE e2e.business_ledger", database=variant.database)
    try:
        tables = ["e2e.load"]
        if config.load_profile == "business":
            tables.extend(["e2e.business_account", "e2e.business_ledger"])
        for table in tables:
            variant.psql(f"GRANT ALL ON TABLE {table} TO {variant.user}", database=variant.database)
        variant.psql(f"GRANT USAGE, CREATE ON SCHEMA e2e TO {variant.user}", database=variant.database)
        variant.psql(f"GRANT ALL ON SEQUENCE e2e.load_id_seq TO {variant.user}", database=variant.database)
        if config.load_profile == "business":
            variant.psql(f"GRANT ALL ON SEQUENCE e2e.business_ledger_id_seq TO {variant.user}", database=variant.database)
    except KubectlError:
        pass

    primary_node = None
    try:
        primary_node = variant.kubectl.pod_node(variant.primary_pod())
    except (KubectlError, TimeoutError):
        pass
    # Генератор на узле с primary делил бы CPU с базой, поэтому нагрузка
    # идёт с остальных узлов. Автоматически — по одному поду на узел.
    load_nodes = [
        node.name for node in variant.kubectl.nodes() if node.name != primary_node
    ]
    if load_nodes:
        generators = min(config.load_generators or len(load_nodes), len(load_nodes))
        nodes: tuple[str, ...] = tuple(load_nodes[:generators])
    else:
        generators = config.load_generators or 1
        nodes = ()

    if path == "pgbouncer":
        host = variant.pgbouncer_host()
        if not host:
            print(f"[{variant.key}] пулера нет, путь pgbouncer пропущен")
            return
        pod_name = "e2e-load-pooler"
        scenario = "load_pgbouncer"
    else:
        host = variant.service_host
        pod_name = "e2e-load"
        scenario = "load"

    sync_settings = pg_sync_settings(variant)
    client = LoadClient(
        variant.kubectl,
        variant.load_config(
            generators=generators,
            nodes=nodes,
            host=host,
            name=pod_name,
            sync_commit=config.load_sync_commit,
            profile=config.load_profile,
            protocol=config.load_protocol,
        ),
    )
    client.create()
    limits = {
        **pod_limits(variant.kubectl, prefixes=(variant.name,)),
        **pod_limits(variant.kubectl, prefixes=tuple(client.pods)),
    }
    started = time.monotonic()
    samples: list[dict] = []
    usage_peaks: dict[str, dict[str, int]] = {}
    node_peaks: dict[str, dict[str, float]] = {}
    connection_peaks: dict[str, int] = {}
    finished = False
    try:
        while time.monotonic() - started < config.load_seconds + 180:
            samples.append(lag_snapshot(variant))
            merge_connections(connection_peaks, connection_snapshot(variant))
            merge_usage(usage_peaks, top_usage(variant.kubectl))
            merge_node_usage(node_peaks, node_usage(variant.kubectl))
            if client.finished():
                finished = True
                break
            time.sleep(5)
    finally:
        result = client.result()
        client.delete()

    # Генераторы — тоже часть стенда: если они упёрлись в свой лимит CPU,
    # TPS ограничен клиентом, а не PostgreSQL, и вывод про узкое место базы
    # делать нельзя.
    generator_pods = set(client.pods)
    generator_peaks = {
        pod: usage for pod, usage in usage_peaks.items() if pod in generator_pods
    }
    # В namespace стоят все четыре варианта: без фильтра по префиксу в отчёт
    # попадут поды соседних кластеров и размоют картину узкого места.
    variant_usage = {
        pod: usage
        for pod, usage in usage_peaks.items()
        if pod.startswith(variant.name) and pod not in generator_pods
    }
    bottlenecks = bottleneck(variant_usage, limits)
    client_limited = any(
        item["at_limit"] for item in bottleneck(generator_peaks, limits)
    )

    metrics = {
        **result.to_dict(),
        "path": path,
        "target_host": host,
        "clients": config.load_clients,
        "jobs": config.load_jobs,
        "clients_total": config.load_clients * result.generators,
        "payload_bytes": config.load_payload_bytes,
        "primary_node": primary_node,
        "load_nodes": list(nodes),
        "lag_samples": len(samples),
        "replication_lag": merge_lag(samples),
        "max_server_connections": connection_peaks,
        "pool_mode": config.pool_mode,
        "profile": config.load_profile,
        "protocol": resolved_protocol(client.config),
        "pooler_pool_size": variant.pooler_pool_size(),
        "pooler_query_wait_timeout": variant.pooler_query_wait_timeout(),
        "query_wait_timeout": variant.pooler_query_wait_timeout(),
        "pod_peak_usage": variant_usage,
        "generator_peak_usage": generator_peaks,
        "node_peak_usage": node_peaks,
        "sync_commit": config.load_sync_commit or "cluster-default",
        "pg_settings": sync_settings,
        "pod_limits": limits,
        "bottlenecks": bottlenecks[:8],
        "client_side_limited": client_limited,
    }
    invariants = {
        "finished": finished,
        "no_failed_transactions": result.failed in {0, None},
        "throughput_measured": result.tps is not None,
    }
    report.add_scenario(
        variant.key,
        scenario,
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def copy_isolation(variant, report: RunReport, config: Config) -> None:
    """Копия `b` не получила записей, пока `load` шёл в `a`.

    `load` пишет в `e2e.load`. Если трафик по ошибке ушёл в копию `b`,
    таблица либо появится с ненулевым числом строк, либо запрос упадёт.
    Отсутствие таблицы (`to_regclass` = NULL) — тоже доказательство: ни
    одной вставки не было. Проверка идёт только когда нагрузка запускалась
    на копии `a` и копия `b` установлена.
    """

    b_config = config.with_copy("b")
    try:
        b_kubectl = kube(b_config)
        b_kubectl.get("namespace", b_config.namespace)
    except KubectlError:
        report.add_scenario(
            variant.key,
            "load_isolation",
            "skip",
            metrics={"reason": f"namespace {b_config.namespace} не установлен"},
        )
        return
    other = CLASSES[variant.name](b_kubectl, b_config)
    # Два запроса: `SELECT count(*) FROM e2e.load` не годится в CASE-ветке,
    # которую не выполняют, — планировщик всё равно разбирает имя таблицы и
    # падает с "relation does not exist". Сначала проверяем существование.
    try:
        exists = other.psql(
            "SELECT to_regclass('e2e.load') IS NOT NULL", database=other.database
        ).strip()
        if exists == "f":
            rows = -1
        else:
            rows = int(
                other.psql("SELECT count(*) FROM e2e.load", database=other.database).strip()
            )
    except (KubectlError, TimeoutError, ValueError) as exc:
        report.add_scenario(
            variant.key,
            "load_isolation",
            "fail",
            metrics={"error": str(exc)[:300]},
            invariants={"b_rows_known": False},
        )
        return
    report.add_scenario(
        variant.key,
        "load_isolation",
        "pass" if rows in (-1, 0) else "fail",
        metrics={
            "copy_b_namespace": b_config.namespace,
            # -1 — таблицы e2e.load в копии b нет, то есть вставок не было.
            "copy_b_rows": rows,
        },
        invariants={"b_untouched": rows in (-1, 0)},
    )


def backup(variant, report: RunReport, config: Config) -> None:
    """Бэкап в Object Storage и восстановление в новый кластер.

    Сценарий прогоняется по одному варианту: оператор получает патч на живой
    CR, снимает бэкап, пишет контрольную строку после точки восстановления и
    поднимает клон из хранилища. Проверяется, что маркер вернулся, а запись
    после точки восстановления — нет. В отчёт попадают длительность бэкапа,
    объём и прирост в S3, время архивации WAL, время готовности restored
    primary и суммарное время восстановления до проверки PITR, наблюдения за
    подами и репликацией. RPO под нагрузкой измеряет отдельный `rpo`.
    """

    try:
        metrics, invariants, error = BackupScenario(variant, config).run()
    except BackupError as exc:
        report.add_scenario(
            variant.key,
            "backup",
            "fail",
            metrics={"error": str(exc)[:500]},
            note="нет ConfigMap/Secret pg-backup-s3: сценарий не запускался",
        )
        return
    if error:
        metrics["error"] = error[:500]
    metrics.setdefault("target_gib", config.database_target_gib)
    report.add_scenario(
        variant.key,
        "backup",
        "pass" if not error and all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def read_present_seqs(
    variant, *, attempts: int = 20, timeout: float = 30
) -> tuple[dict[int, int], str]:
    """Максимальный записанный `seq` по нитям из таблицы после отказа.

    Читаем через сервис primary из готового клиентского пода — тем же путём,
    что писал нагрузочный клиент. Прямой `kubectl exec` в под из
    `primary_pod()` не годится сразу после отказа: у CloudNativePG статус
    кластера ещё указывает на удалённый под, и exec падает с
    `pods "cnpg-1" not found`.

    Пустой ответ или ошибка не должны молча превращаться в «потеряно всё»:
    при `present = {}` каждая нить считалась потерянной целиком, и отчёт
    показывал потерю в миллиарды строк. Поэтому запрос повторяется, пока
    сервис не переключится на нового primary, а причина последней неудачи
    возвращается в отчёт.
    """

    sql = "SELECT thread || ':' || max(seq) FROM e2e.writer GROUP BY thread"
    last_error = ""
    for attempt in range(attempts):
        raw = ""
        errors: list[str] = []
        try:
            raw = service_probe(
                variant,
                user=variant.superuser,
                database=variant.database,
                sql=sql,
                timeout=timeout,
            )
        except (KubectlError, TimeoutError) as exc:
            errors.append(f"через сервис: {str(exc)[:200]}")
        if not raw.strip():
            try:
                raw = variant.psql(sql, database=variant.database, timeout=timeout)
            except (KubectlError, TimeoutError) as exc:
                errors.append(f"напрямую: {str(exc)[:200]}")
        present: dict[int, int] = {}
        for line in raw.splitlines():
            if ":" in line:
                thread, seq = line.strip().split(":", 1)
                present[int(thread)] = int(seq)
        if present:
            return present, ""
        last_error = "; ".join(errors) or "пустой ответ SELECT по e2e.writer"
        if attempt + 1 < attempts:
            time.sleep(3)
    return {}, last_error


def _variant_disk_usage(variant) -> dict[str, Any]:
    """`df` по PVC данных после сценария; ошибка не валит отчёт."""

    try:
        from lab.pvc import _all_claims, _data_pvcs_for_pods, _df_by_pod

        mounts = _data_pvcs_for_pods(
            variant.kubectl, variant.data_pods(), variant.container
        )
        result = _df_by_pod(variant.kubectl, mounts, variant.container)
        return {"claims": _all_claims(mounts), "df": result}
    except Exception as exc:  # noqa: BLE001 - метрика вспомогательная
        return {"error": str(exc)[:250]}


def rpo(variant, report: RunReport, config: Config) -> None:
    scenario_started = time.time()
    variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=variant.database)
    variant.psql(
        "CREATE TABLE IF NOT EXISTS e2e.writer ("
        "thread int not null, seq bigint not null, payload text, "
        "ts timestamptz default now(), primary key (thread, seq))",
        database=variant.database,
    )
    try:
        # Чистый старт: иначе writer с seq=0 упирается в уже записанные
        # строки и ни одна запись не подтверждается.
        variant.psql("TRUNCATE e2e.writer", database=variant.database)
    except KubectlError:
        pass
    try:
        variant.psql(f"GRANT ALL ON TABLE e2e.writer TO {variant.user}", database=variant.database)
    except KubectlError:
        pass
    try:
        variant.psql(f"GRANT USAGE, CREATE ON SCHEMA e2e TO {variant.user}", database=variant.database)
    except KubectlError:
        pass

    workload = ClientWorkload(
        variant.kubectl,
        variant.client_config(
            threads=config.threads,
            payload_bytes=config.payload_bytes,
            write_seconds=int(config.write_seconds),
        ),
    )
    workload.create()
    time.sleep(config.warmup_seconds)
    lag_before = lag_snapshot(variant)

    try:
        database_size_bytes = int(
            variant.psql(
                "SELECT pg_database_size(current_database())",
                database=variant.database,
            ).strip()
            or 0
        )
    except (KubectlError, TimeoutError, ValueError):
        database_size_bytes = 0
    pods_before = variant.data_pods()
    restarts_before: dict[str, int] = {}
    for pod_name in pods_before:
        try:
            pod = variant.kubectl.pod(pod_name)
        except KubectlError:
            continue
        status = pod.raw.get("status") or {}
        restarts_before[pod_name] = sum(
            int(item.get("restartCount") or 0)
            for item in (status.get("containerStatuses") or [])
            + (status.get("initContainerStatuses") or [])
        )
    old = variant.primary_pod()
    from lab.backup import _BackupMonitor

    pod_monitor = _BackupMonitor(variant)
    pod_monitor.start()
    started = time.monotonic()
    variant.kubectl.delete_pod(old, wait=False)
    # Ждём восстановление записи, а не смену имени primary: StatefulSet может
    # вернуть тот же под, и тогда ожидание имени съедает таймаут впустую.
    write_elapsed, write_error = wait_service_write(
        variant, timeout=config.failover_timeout, started=started
    )
    failover_ok = write_elapsed >= 0
    healthy = False
    try:
        variant.wait_healthy(timeout=config.recovery_timeout)
        healthy = True
        time.sleep(5)
    except TimeoutError:
        pass
    t_healthy_s = round(time.monotonic() - started, 2) if healthy else None
    try:
        new_primary = variant.primary_pod()
    except (KubectlError, TimeoutError):
        new_primary = None

    workload.stop()
    try:
        workload.wait_finished(timeout=config.recovery_timeout)
    except TimeoutError:
        pass
    pod_monitor.stop()
    summary = workload.summary()
    workload.delete()

    present, present_error = read_present_seqs(variant)
    pods_after = variant.data_pods()
    restarts_after: dict[str, int] = {}
    pending_after: list[str] = []
    for pod_name in pods_after:
        try:
            pod = variant.kubectl.pod(pod_name)
        except KubectlError:
            pending_after.append(pod_name)
            continue
        status = pod.raw.get("status") or {}
        if str(status.get("phase") or "") != "Running":
            pending_after.append(pod_name)
        restarts_after[pod_name] = sum(
            int(item.get("restartCount") or 0)
            for item in (status.get("containerStatuses") or [])
            + (status.get("initContainerStatuses") or [])
        )
    from lab.rpo import compute_loss

    loss = compute_loss(summary.confirmed, present, summary.errors)
    overlap = writer_identity_report(summary.events)
    elapsed = time.monotonic() - started
    from lab.events import scenario_events

    events_after = scenario_events(
        variant.kubectl,
        [variant.name],
        since_epoch=scenario_started,
    )
    confirmed_total = loss.confirmed_total
    # Критерий валидности RPO — не маркеры START/STOP, а подтверждённый
    # префикс: если клиент подтвердил хотя бы одну строку, потери считаются
    # по непрерывному префиксу seq и результат достоверен. Маркеры нужны
    # только для скорости записи; при чтении большого лога через туннель
    # они иногда теряются, и это ошибочно валило прогон.
    writer_ok = confirmed_total > 0
    markers_ok = summary.started_at is not None and summary.stopped_at is not None
    # Потеря подтверждённых строк — и есть RPO. Без этой проверки сценарий
    # проходил при любом lost_total: в прогоне 2026-12-09 у cnpg потеря
    # составила 14 550 из 14 551 подтверждённых строк, а статус был «pass».
    invariants = {
        "write_resumed": failover_ok,
        "writer_log": writer_ok,
        "present_read": bool(present),
        "rpo_zero": writer_ok and loss.lost_total == 0,
        "no_acked_on_old_after_promotion": (
            overlap["acked_on_old_after_promotion"] == 0
        ),
    }
    # Скорость считаем по времени жизни писателя, а не по всему сценарию:
    # в elapsed входит ожидание failover и восстановления.
    write_duration = None
    if markers_ok:
        write_duration = summary.stopped_at - summary.started_at
    elif summary.events:
        # На длинном логе kubectl logs иногда отдаёт его частями, и маркеры
        # START/STOP теряются, хотя подтверждённые события на месте. Скорость
        # тогда считаем по времени между первым и последним подтверждением —
        # иначе confirmed_per_s остаётся None при валидном результате.
        write_duration = summary.events[-1].epoch - summary.events[0].epoch
    report.add_scenario(
        variant.key,
        "rpo",
        "pass" if all(invariants.values()) else "fail",
        metrics={
            "old_primary": old,
            "new_primary": new_primary,
            "primary_changed": new_primary is not None and new_primary != old,
            "healthy": healthy,
            "t_healthy_s": t_healthy_s,
            "t_first_write_s": round(write_elapsed, 2) if write_elapsed >= 0 else None,
            "write_error": write_error[:300] if write_error else "",
            "present_error": present_error,
            "duration_s": round(elapsed, 2),
            "write_duration_s": round(write_duration, 2) if write_duration else None,
            "writer_log": "ok" if writer_ok else "empty",
            "writer_markers": "ok" if markers_ok else "missing",
            "threads_configured": config.threads,
            "payload_bytes": config.payload_bytes,
            "client_path": "service",
            "target_gib": config.database_target_gib,
            "confirmed_per_s": (
                round(confirmed_total / write_duration, 1)
                if write_duration and write_duration > 0
                else None
            ),
            "replication_lag_before": lag_before,
            **loss.to_dict(),
            "overlap_seconds": overlap["overlap_seconds"],
            "acked_on_old_after_promotion": overlap["acked_on_old_after_promotion"],
            "writer_identities": overlap["identities"],
            "database_size_gib": round(database_size_bytes / 1024**3, 2),
            "pending_after": pending_after,
            "restart_delta": {
                pod: restarts_after.get(pod, 0) - restarts_before.get(pod, 0)
                for pod in sorted(set(restarts_before) | set(restarts_after))
            },
            "pod_monitor": pod_monitor.report(),
            "disk_usage_after": _variant_disk_usage(variant),
            "events": events_after,
        },
        invariants=invariants,
    )


def parse_duration(value: str) -> float:
    """Длительность вида `90`, `30m`, `2h` в секунды (issue #68)."""

    text = value.strip().lower()
    if not text:
        raise ValueError("пустая длительность")
    unit = text[-1]
    if unit in {"s", "m", "h"}:
        number = float(text[:-1])
        factor = {"s": 1.0, "m": 60.0, "h": 3600.0}[unit]
        return number * factor
    return float(text)


def _distribution(values: list[float]) -> dict[str, float | int]:
    if not values:
        return {}
    ordered = sorted(values)
    count = len(ordered)
    return {
        "count": count,
        "p50": round(ordered[int((count - 1) * 0.50)], 2),
        "p95": round(ordered[int((count - 1) * 0.95)], 2),
        "max": round(ordered[-1], 2),
    }


def ensure_chaos_mesh(variant) -> bool:
    completed = variant.kubectl.run(
        ["get", "crd", "networkchaos.chaos-mesh.org"], check=False, timeout=20
    )
    return completed.returncode == 0


def lag_network_chaos(
    variant, *, name: str, delay: str, duration_seconds: int
) -> dict:
    """NetworkChaos: задержка между primary и репликами (issue #64).

    Селектор — под текущего primary, target — поды реплик. Клиентский путь
    через сервис primary не затрагивается, поэтому запись продолжается, а
    отстаёт только репликация: именно это состояние Datadog называет
    сетевым ухудшением, при котором Patroni отказывается от failover.
    """

    primary = variant.primary_pod()
    replicas = variant.replicas()
    manifest = {
        "apiVersion": "chaos-mesh.org/v1alpha1",
        "kind": "NetworkChaos",
        "metadata": {"name": name, "namespace": variant.config.namespace},
        "spec": {
            "action": "delay",
            "mode": "all",
            "duration": f"{duration_seconds}s",
            "direction": "both",
            "delay": {
                "latency": delay,
                "jitter": "20ms",
                "correlation": "50",
            },
            "selector": {
                "namespaces": [variant.config.namespace],
                "pods": {variant.config.namespace: [primary]},
            },
            "target": {
                "mode": "all",
                "selector": {
                    "namespaces": [variant.config.namespace],
                    "pods": {variant.config.namespace: replicas},
                },
            },
        },
    }
    variant.kubectl.apply(manifest)

    def injected() -> bool:
        try:
            chaos = variant.kubectl.get("networkchaos", name)
        except KubectlError:
            return False
        status = chaos.raw.get("status") or {}
        for condition in status.get("conditions") or []:
            if condition.get("type") == "AllInjected" and condition.get("status") == "True":
                return True
        return False

    variant.kubectl.wait_for(
        injected,
        timeout=90,
        interval=3,
        description=f"NetworkChaos {name} применился на всех подах",
    )
    return manifest


def pool_failover(variant, report: RunReport, config: Config, mode: str) -> None:
    """Отказ primary под нагрузкой через пулер в transaction-режиме (#81).

    Клиент между транзакциями уходит на новый primary, незавершённая
    транзакция рвётся. Метрики — окно до первого коммита через пулер, время
    до готовности кластера и ошибки клиента по классам; подтверждённые строки
    и окно двух primary считаются по ledger'у, как в `rpo`.
    """

    host = variant.pgbouncer_host()
    if not host:
        report.add_scenario(
            variant.key, "pool_failover", "skip", metrics={"mode": mode},
            note="у варианта нет отдельного пулера",
        )
        return
    if not variant.auto_failover:
        report.add_scenario(
            variant.key, "pool_failover", "skip", metrics={"mode": mode},
            note="вариант без автоматического failover",
        )
        return

    variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=variant.database)
    variant.psql(
        "CREATE TABLE IF NOT EXISTS e2e.writer ("
        "thread int not null, seq bigint not null, payload text, "
        "ts timestamptz default now(), primary key (thread, seq))",
        database=variant.database,
    )
    variant.psql("TRUNCATE e2e.writer", database=variant.database)
    variant.psql(
        f"GRANT ALL ON TABLE e2e.writer TO {variant.user}", database=variant.database
    )
    variant.psql(
        f"GRANT USAGE, CREATE ON SCHEMA e2e TO {variant.user}",
        database=variant.database,
    )

    workload_config = replace(
        variant.client_config(
            threads=min(4, config.threads),
            payload_bytes=config.payload_bytes,
            write_seconds=int(config.write_seconds),
        ),
        service_host=host,
    )
    workload = ClientWorkload(variant.kubectl, workload_config)
    workload.create()
    time.sleep(config.warmup_seconds)

    metrics: dict[str, Any] = {
        "mode": mode,
        "host": host,
        "threads_configured": min(4, config.threads),
        "payload_bytes": config.payload_bytes,
        "client_path": "pgbouncer",
        "target_gib": config.database_target_gib,
    }
    invariants: dict[str, bool] = {}
    old = variant.primary_pod()
    started = time.monotonic()
    variant.kubectl.delete_pod(old, wait=False)
    elapsed, error = wait_service_write(
        variant,
        host=host,
        timeout=config.failover_timeout,
        started=started,
        sql=f"INSERT INTO e2e.writer(thread, seq) VALUES (-1, {int(time.time() * 1000)})",
    )
    metrics["first_write_s"] = round(elapsed, 2) if elapsed >= 0 else None
    if error:
        metrics["write_error"] = error[:300]
    try:
        variant.wait_healthy(timeout=config.recovery_timeout)
        metrics["recovery_s"] = round(time.monotonic() - started, 2)
        invariants["recovered"] = True
    except (KubectlError, TimeoutError):
        metrics["recovery_s"] = None
        invariants["recovered"] = False

    workload.stop()
    try:
        workload.wait_finished(timeout=config.recovery_timeout)
    except TimeoutError:
        pass
    summary = workload.summary()
    workload.delete()
    present, present_error = read_present_seqs(variant)
    from lab.rpo import compute_loss

    loss = compute_loss(summary.confirmed, present, summary.errors)
    overlap = writer_identity_report(summary.events)
    invariants["write_resumed"] = elapsed >= 0
    invariants["writer_log"] = loss.confirmed_total > 0
    invariants["present_read"] = bool(present)
    invariants["single_primary"] = not variant.split_brain()
    invariants["no_acked_on_old_after_promotion"] = (
        overlap["acked_on_old_after_promotion"] == 0
    )
    metrics.update(
        {
            "old_primary": old,
            "present_error": present_error,
            "overlap_seconds": overlap["overlap_seconds"],
            "acked_on_old_after_promotion": overlap["acked_on_old_after_promotion"],
            "writer_identities": overlap["identities"],
            **loss.to_dict(),
        }
    )
    report.add_scenario(
        variant.key,
        "pool_failover",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def lag_failover(variant, report: RunReport, config: Config, delay: str) -> None:
    """Отказ primary, когда реплики отстают из-за задержки сети (issue #64).

    Сценарий отвечает на вопрос, который не покрывают `failover` (под
    удаляется без задержки) и `zone-outage` (полная остановка зоны):
    что будет, если primary жив и пишет, а репликация отстала настолько,
    что Patroni считает кандидатов небезопасными. Метрики — максимальный лаг
    по `pg_stat_replication`, было ли повышение, окно без записи, время
    восстановления и потери подтверждённых строк по ledger'у.
    """

    name = variant.name
    metrics: dict[str, Any] = {"delay": delay}
    invariants: dict[str, bool] = {}

    if not variant.auto_failover:
        report.add_scenario(
            variant.key,
            "lag_failover",
            "skip",
            metrics=metrics,
            note="вариант без автоматического failover",
        )
        return
    if not ensure_chaos_mesh(variant):
        report.add_scenario(
            variant.key,
            "lag_failover",
            "skip",
            metrics=metrics,
            note="Chaos Mesh не установлен: нет CRD networkchaos.chaos-mesh.org",
        )
        return
    if not variant.replicas():
        report.add_scenario(
            variant.key,
            "lag_failover",
            "skip",
            metrics=metrics,
            note="у кластера нет реплик: задерживать репликацию не с кем",
        )
        return

    variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=variant.database)
    variant.psql(
        "CREATE TABLE IF NOT EXISTS e2e.writer ("
        "thread int not null, seq bigint not null, payload text, "
        "ts timestamptz default now(), primary key (thread, seq))",
        database=variant.database,
    )
    variant.psql("TRUNCATE e2e.writer", database=variant.database)
    variant.psql(
        f"GRANT ALL ON TABLE e2e.writer TO {variant.user}", database=variant.database
    )
    variant.psql(
        f"GRANT USAGE, CREATE ON SCHEMA e2e TO {variant.user}",
        database=variant.database,
    )

    workload_seconds = int(config.lag_seconds + config.failover_timeout + 600)
    workload = ClientWorkload(
        variant.kubectl,
        variant.client_config(
            threads=config.threads,
            payload_bytes=config.payload_bytes,
            write_seconds=workload_seconds,
        ),
    )
    workload.create()
    time.sleep(config.warmup_seconds)

    chaos_name = f"e2e-lag-{name}-{int(time.time())}"
    samples: list[dict] = []
    old = None
    started = time.monotonic()
    write_window: float | None = None
    recovery: float | None = None
    new_primary: str | None = None
    try:
        try:
            lag_network_chaos(
                variant,
                name=chaos_name,
                delay=delay,
                duration_seconds=int(config.lag_seconds + config.recovery_timeout + 300),
            )
        except (TimeoutError, KubectlError) as exc:
            workload.stop()
            workload.delete()
            report.add_scenario(
                variant.key,
                "lag_failover",
                "fail",
                metrics={**metrics, "error": str(exc)[:300]},
            )
            return
        lag_started = time.monotonic()
        while time.monotonic() - lag_started < config.lag_seconds:
            samples.append(lag_snapshot(variant))
            time.sleep(2)
        metrics["max_lag"] = merge_lag(samples)
        metrics["lag_samples"] = len(samples)

        old = variant.primary_pod()
        metrics["old_primary"] = old
        started = time.monotonic()
        variant.kubectl.delete_pod(old, wait=False)
        elapsed, error = wait_service_write(
            variant, timeout=config.failover_timeout, started=started
        )
        write_window = elapsed if elapsed >= 0 else None
        metrics["write_window_before_cleanup_s"] = (
            round(elapsed, 2) if elapsed >= 0 else None
        )
        if error:
            metrics["write_error"] = error[:300]
        try:
            new_primary = variant.wait_for_new_primary(old, timeout=60)
        except (KubectlError, TimeoutError):
            new_primary = None
        metrics["new_primary"] = new_primary
        metrics["failover_attempted"] = new_primary is not None and new_primary != old
        invariants["failover_measured"] = True
    finally:
        try:
            variant.kubectl.run(
                ["delete", "networkchaos", chaos_name, "--ignore-not-found", "--wait=false"],
                namespace=variant.config.namespace,
                check=False,
                timeout=60,
            )
        except (KubectlError, TimeoutError):
            pass
        if old is not None and (write_window is None):
            elapsed, error = wait_service_write(
                variant, timeout=config.recovery_timeout
            )
            write_window = elapsed if elapsed >= 0 else None
            if not write_window and error:
                metrics["write_after_cleanup_error"] = error[:300]
        try:
            variant.wait_healthy(timeout=config.recovery_timeout * 2)
            recovery = round(time.monotonic() - started, 2) if old else None
        except (KubectlError, TimeoutError):
            invariants["recovered"] = False

    if old is None:
        workload.stop()
        workload.delete()
        report.add_scenario(
            variant.key,
            "lag_failover",
            "fail",
            metrics={**metrics, "error": "не удалось выбрать primary до отказа"},
        )
        return
    invariants["recovered"] = recovery is not None
    if write_window is None and "write_window_before_cleanup_s" in metrics:
        write_window = metrics["write_window_before_cleanup_s"]
    metrics["write_window_s"] = (
        round(write_window, 2) if write_window is not None else None
    )
    metrics["recovery_s"] = recovery

    workload.stop()
    try:
        workload.wait_finished(timeout=config.recovery_timeout)
    except TimeoutError:
        pass
    summary = workload.summary()
    workload.delete()
    present, present_error = read_present_seqs(variant)
    from lab.rpo import compute_loss

    loss = compute_loss(summary.confirmed, present, summary.errors)
    overlap = writer_identity_report(summary.events)
    metrics.update(
        {
            "replication_lag_before": merge_lag(samples),
            "present_error": present_error,
            "writer_log": "ok" if loss.confirmed_total > 0 else "empty",
            "overlap_seconds": overlap["overlap_seconds"],
            "acked_on_old_after_promotion": overlap["acked_on_old_after_promotion"],
            "writer_identities": overlap["identities"],
            "errors_by_kind": loss.errors_by_kind,
            **loss.to_dict(),
        }
    )
    invariants["writer_log"] = loss.confirmed_total > 0
    invariants["present_read"] = bool(present)
    invariants["single_primary"] = not variant.split_brain()
    report.add_scenario(
        variant.key,
        "lag_failover",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def wal_archive_status(variant) -> tuple[bool, dict[str, Any]]:
    """Настроен ли у варианта реальный WAL-архив, а не пустышка."""

    details: dict[str, Any] = {}
    try:
        for key in ("archive_mode", "archive_command", "archive_library"):
            try:
                details[key] = variant.psql(
                    f"SHOW {key}", database="postgres"
                ).strip()
            except (KubectlError, TimeoutError) as exc:
                details[f"{key}_error"] = str(exc)[:200]
        if variant.key == "cnpg":
            try:
                spec = variant.kubectl.get("cluster", "cnpg").raw.get("spec") or {}
            except KubectlError as exc:
                details["cluster_error"] = str(exc)[:300]
                spec = {}
            plugins = spec.get("plugins") or []
            plugin_ok = any(
                isinstance(item, dict) and bool(item.get("isWALArchiver"))
                for item in plugins
            )
            legacy_ok = bool((spec.get("backup") or {}).get("barmanObjectStore"))
            details["wal_archiver_plugin"] = bool(plugin_ok or legacy_ok)
            configured = (
                details.get("archive_mode") == "on"
                and bool(plugin_ok or legacy_ok)
            )
        else:
            command = details.get("archive_command") or ""
            library = details.get("archive_library") or ""
            command_ok = command not in {"", "/bin/true", "true", ":"}
            configured = (
                details.get("archive_mode") == "on"
                and (command_ok or bool(library))
            )
    except Exception as exc:  # noqa: BLE001 - fail-closed важнее типа ошибки
        details["error"] = f"{type(exc).__name__}: {exc}"[:300]
        configured = False
    details["configured"] = configured
    return configured, details


def soak(variant, report: RunReport, config: Config, duration: float, interval: float) -> None:
    """Повторяющееся удаление primary с непрерывной записью (issue #68).

    Один отказ мало говорит о накоплении проблем: повторные `pg_rewind`,
    рост WAL, застревание подов и деградация времени восстановления видны
    только на серии. Метрики — распределение времени до первого COMMIT и до
    готовности, смены лидера, ошибки клиента, `Pending` поды, рестарты и
    размер WAL. Проверка двух primary — по ledger'у подтверждённых записей,
    а не по ролям в один момент.
    """

    name = variant.name
    metrics: dict[str, Any] = {"duration_s": duration, "kill_interval_s": interval}
    invariants: dict[str, bool] = {}
    anomalies: list[dict[str, Any]] = []

    variant.psql("CREATE SCHEMA IF NOT EXISTS e2e", database=variant.database)
    variant.psql(
        "CREATE TABLE IF NOT EXISTS e2e.writer ("
        "thread int not null, seq bigint not null, payload text, "
        "ts timestamptz default now(), primary key (thread, seq))",
        database=variant.database,
    )
    variant.psql("TRUNCATE e2e.writer", database=variant.database)
    variant.psql(
        f"GRANT ALL ON TABLE e2e.writer TO {variant.user}", database=variant.database
    )
    variant.psql(
        f"GRANT USAGE, CREATE ON SCHEMA e2e TO {variant.user}",
        database=variant.database,
    )

    workload = ClientWorkload(
        variant.kubectl,
        variant.client_config(
            threads=config.threads,
            payload_bytes=config.payload_bytes,
            write_seconds=int(duration + 900),
        ),
    )
    workload.create()
    time.sleep(config.warmup_seconds)

    kills = 0
    leader_changes = 0
    first_writes: list[float] = []
    recoveries: list[float] = []
    pending_seen: set[str] = set()
    restarts_before = _container_restarts(variant)
    deadline = time.monotonic() + duration
    try:
        while time.monotonic() < deadline:
            old = variant.primary_pod()
            started = time.monotonic()
            variant.kubectl.delete_pod(old, wait=False)
            elapsed, error = wait_service_write(
                variant, timeout=config.failover_timeout, started=started
            )
            if elapsed >= 0:
                first_writes.append(elapsed)
            else:
                anomalies.append(
                    {
                        "kill": kills + 1,
                        "kind": "write_timeout",
                        "error": error[:300],
                    }
                )
            try:
                new = variant.wait_for_new_primary(old, timeout=60)
            except (KubectlError, TimeoutError):
                new = None
            if new and new != old:
                leader_changes += 1
            last_pending = pending_pods(variant.kubectl, name)
            if last_pending:
                pending_seen.update(last_pending)
                anomalies.append(
                    {"kill": kills + 1, "kind": "pending", "pods": last_pending}
                )
            try:
                variant.wait_healthy(timeout=config.recovery_timeout)
                recoveries.append(time.monotonic() - started)
            except (KubectlError, TimeoutError):
                anomalies.append({"kill": kills + 1, "kind": "not_healthy"})
            kills += 1
            next_kill = started + interval
            while time.monotonic() < next_kill and time.monotonic() < deadline:
                time.sleep(1)
    finally:
        workload.stop()
        try:
            workload.wait_finished(timeout=config.recovery_timeout)
        except TimeoutError:
            pass

    summary = workload.summary()
    workload.delete()
    present, present_error = read_present_seqs(variant)
    from lab.rpo import compute_loss

    loss = compute_loss(summary.confirmed, present, summary.errors)
    overlap = writer_identity_report(summary.events)
    restarts_after = _container_restarts(variant)
    final_pending = pending_pods(variant.kubectl, name)
    final_healthy = variant.is_healthy()
    try:
        final_health = variant.health().to_dict()
    except (KubectlError, TimeoutError) as exc:
        final_health = {"error": str(exc)[:300]}
    try:
        wal = variant.psql(
            "SELECT pg_size_pretty(sum(size)) FROM pg_ls_waldir()",
            database="postgres",
        ).strip()
    except (KubectlError, TimeoutError):
        wal = "unavailable"
    failed_recoveries = [
        item
        for item in anomalies
        if item.get("kind") == "not_healthy"
    ]

    invariants.update(
        {
            "writer_log": loss.confirmed_total > 0,
            "present_read": bool(present),
            "single_primary": not variant.split_brain(),
            "no_pending": not final_pending,
            "final_healthy": final_healthy,
            "all_kills_recovered": kills > 0 and not failed_recoveries,
        }
    )
    metrics.update(
        {
            "kills": kills,
            "leader_changes": leader_changes,
            "first_write": _distribution(first_writes),
            "recovery": _distribution(recoveries),
            "pending_pods": sorted(pending_seen),
            "final_pending": final_pending,
            "final_healthy": final_healthy,
            "final_health": final_health,
            "failed_recoveries": len(failed_recoveries),
            "container_restarts": restarts_after - restarts_before,
            "wal_size": wal,
            "present_error": present_error,
            "overlap_seconds": overlap["overlap_seconds"],
            "acked_on_old_after_promotion": overlap["acked_on_old_after_promotion"],
            "writer_identities": overlap["identities"],
            "errors_by_kind": loss.errors_by_kind,
            "anomalies": anomalies[:50],
            **loss.to_dict(),
        }
    )
    report.add_scenario(
        variant.key,
        "soak",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def _container_restarts(variant) -> int:
    total = 0
    try:
        pods = variant.kubectl.pods()
    except (KubectlError, TimeoutError):
        return 0
    for pod in pods:
        if not pod.name.startswith(variant.name):
            continue
        for status in (pod.raw.get("status") or {}).get("containerStatuses") or []:
            total += int(status.get("restartCount") or 0)
    return total


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=[
            "install",
            "collect",
            "coexistence",
            "drain",
            "failover",
            "sync-failover",
            "sync-commit",
            "rpo",
            "zone-outage",
            "node-failure",
            "node-stop",
            "recover",
            "lag-failover",
            "soak",
            "pool-mode",
            "load",
            "pvc-expand",
            "data-prep",
            "backup",
            "all",
        ],
    )
    parser.add_argument("--variants", default="")
    parser.add_argument(
        "--copy",
        default="a",
        help="копия стенда: a, b или a,b через запятую (issue #93)",
    )
    parser.add_argument(
        "--zone",
        default="",
        help="зона для zone-outage или node-failure, например ru-central1-a",
    )
    parser.add_argument(
        "--node",
        default="",
        help="узел Kubernetes для node-failure (по умолчанию узел с primary варианта)",
    )
    parser.add_argument(
        "--pool-mode",
        choices=["", "session", "transaction"],
        default="",
        help="режим пулера для load: session или transaction (issue #81)",
    )
    parser.add_argument(
        "--delay",
        default="",
        help="задержка сети в lag-failover, например 300ms (issue #64)",
    )
    parser.add_argument(
        "--duration",
        default="",
        help="длительность soak, например 30m или 1800 (issue #68)",
    )
    parser.add_argument(
        "--kill-interval",
        default="",
        help="интервал удаления primary в soak, например 90s (issue #68)",
    )
    parser.add_argument("--no-install", action="store_true")
    parser.add_argument(
        "--allow-multi",
        action="store_true",
        help="разрешить необратимому сценарию работу по нескольким вариантам или копиям",
    )
    parser.add_argument(
        "--load-clients",
        type=int,
        default=0,
        help="клиентов pgbench на генератор (по умолчанию из E2E_LOAD_CLIENTS)",
    )
    parser.add_argument(
        "--load-jobs",
        type=int,
        default=0,
        help="потоков pgbench на генератор (по умолчанию из E2E_LOAD_JOBS)",
    )
    parser.add_argument(
        "--load-seconds",
        type=int,
        default=0,
        help="длительность нагрузки, секунды (по умолчанию из E2E_LOAD_SECONDS)",
    )
    parser.add_argument(
        "--load-payload-bytes",
        type=int,
        default=0,
        help="размер строки нагрузки (по умолчанию из E2E_LOAD_PAYLOAD_BYTES)",
    )
    parser.add_argument(
        "--load-generators",
        type=int,
        default=-1,
        help="число подов-генераторов; 0 — по одному на узел без primary",
    )
    parser.add_argument(
        "--load-paths",
        default="",
        help="пути нагрузки через запятую: service,pgbouncer",
    )
    parser.add_argument(
        "--sync-commit",
        choices=["", "on", "remote_apply", "remote_write", "local", "off"],
        default="",
        help="synchronous_commit клиентской сессии нагрузки (issue #65)",
    )
    parser.add_argument(
        "--load-profile",
        choices=["", "single", "business"],
        default="",
        help="профиль нагрузки: single (INSERT) или business (BEGIN/COMMIT, issue #121)",
    )
    parser.add_argument(
        "--load-protocol",
        choices=["", "simple", "extended", "prepared"],
        default="",
        help="протокол pgbench; по умолчанию prepared для single, extended для business (issue #121)",
    )
    parser.add_argument(
        "--pooler-pool-size",
        type=int,
        default=0,
        help="default_pool_size на под пулера для load (issue #121)",
    )
    parser.add_argument(
        "--size",
        default=DEFAULT_TARGET,
        help="новый размер PVC для pvc-expand, например 22Gi (issue #122)",
    )
    parser.add_argument(
        "--target-gib",
        type=float,
        default=0.0,
        help="целевой объём e2e.dataset в ГиБ (по умолчанию E2E_TARGET_GIB или 50)",
    )
    parser.add_argument(
        "--restore-size",
        default="",
        help="размер PVC восстановленного клона в backup, например 80Gi (issue #123)",
    )
    parser.add_argument(
        "--cnpg-plugin",
        choices=["barman", "walg"],
        default="",
        help="плагин бэкапов CloudNativePG (по умолчанию barman или E2E_CNPG_PLUGIN)",
    )
    args = parser.parse_args()

    config = Config.from_env()
    if args.target_gib > 0:
        config = replace(config, database_target_gib=args.target_gib)
    if args.cnpg_plugin:
        config = replace(config, cnpg_plugin=args.cnpg_plugin)
    if args.restore_size:
        config = replace(config, restore_size=args.restore_size)
    if args.load_clients:
        config = replace(config, load_clients=args.load_clients)
    if args.load_jobs:
        config = replace(config, load_jobs=args.load_jobs)
    if args.load_seconds:
        config = replace(config, load_seconds=float(args.load_seconds))
    if args.load_payload_bytes:
        config = replace(config, load_payload_bytes=args.load_payload_bytes)
    if args.load_profile:
        config = replace(config, load_profile=args.load_profile)
    if args.load_protocol:
        config = replace(config, load_protocol=args.load_protocol)
    if args.pooler_pool_size:
        config = replace(config, pooler_pool_size=args.pooler_pool_size)
    if args.load_generators >= 0:
        config = replace(config, load_generators=args.load_generators)
    if args.load_paths:
        paths = tuple(p.strip() for p in args.load_paths.split(",") if p.strip())
        unknown = sorted(set(paths) - {"service", "pgbouncer"})
        if unknown:
            parser.error(f"неизвестные пути нагрузки: {', '.join(unknown)}")
        config = replace(config, load_paths=paths)
    if args.sync_commit:
        config = replace(config, load_sync_commit=args.sync_commit)
    if args.pool_mode:
        config = replace(config, pool_mode=args.pool_mode)
    if args.delay:
        config = replace(config, lag_delay=args.delay)
    if args.duration:
        config = replace(config, soak_duration=parse_duration(args.duration))
    if args.kill_interval:
        config = replace(config, soak_kill_interval=parse_duration(args.kill_interval))
    selected = tuple(v.strip() for v in args.variants.split(",") if v.strip()) or None
    copy_names = tuple(
        name.strip() for name in args.copy.split(",") if name.strip()
    )
    if not copy_names:
        parser.error("--copy: укажите a, b или a,b")
    unknown_copies = sorted(set(copy_names) - {"a", "b"})
    if unknown_copies:
        parser.error(f"неизвестные копии стенда: {', '.join(unknown_copies)}")

    try:
        preflight_stand(config)
    except StandError as exc:
        parser.error(str(exc))

    if args.command == "recover":
        zone_rc = recover_zone_outage(config)
        node_rc = recover_node_failure(config)
        if zone_rc == 0 and node_rc == 0 and not (
            config.zone_outage_state_file.exists()
            or config.node_failure_state_file.exists()
        ):
            print("[recover] состояний нет: возвращать нечего", flush=True)
        return max(zone_rc, node_rc)

    selected_variants = tuple(selected or config.variants)
    if (
        args.command in {"backup", "pvc-expand", "data-prep"}
        and len(selected_variants) * len(copy_names) > 1
        and not args.allow_multi
    ):
        parser.error(
            f"{args.command}: сценарий необратим, запускайте один вариант и одну "
            "копию (--variants <вариант> --copy a) или подтвердите --allow-multi"
        )

    # coexistence ставит и проверяет обе копии; остальные команды работают
    # с копией из --copy, по умолчанию — a.
    if args.command == "coexistence":
        copy_names = ("a", "b")
    configs = {name: config.with_copy(name) for name in copy_names}
    report = RunReport(
        run={
            "started_at": utc_now(),
            "namespace_base": config.base_namespace,
            "namespaces": [cfg.namespace for cfg in configs.values()],
            "cluster_name": config.cluster_name,
            "variants": list(selected or config.variants),
            "copies": list(copy_names),
            "target_gib": config.database_target_gib,
            "threads_configured": config.threads,
            "payload_bytes": config.payload_bytes,
        }
    )
    report.set_conditions(
        threads_configured=config.threads,
        payload_bytes=config.payload_bytes,
        target_gib=config.database_target_gib,
    )
    kubectls = {name: kube(cfg) for name, cfg in configs.items()}
    variants_by_copy = {
        name: build_variants(cfg, selected) for name, cfg in configs.items()
    }
    variants = [
        variant
        for group in variants_by_copy.values()
        for variant in group.values()
    ]

    if (
        args.command == "soak"
        and config.soak_duration > SOAK_WAL_ARCHIVE_MIN_DURATION_S
    ):
        missing: list[str] = []
        seen_variants: set[str] = set()
        for variant in variants:
            if variant.key in seen_variants:
                continue
            seen_variants.add(variant.key)
            configured, details = wal_archive_status(variant)
            if configured:
                continue
            reason = details.get("error") or ""
            if not reason:
                reason = details.get("archive_mode_error") or (
                    f"archive_mode={details.get('archive_mode')}, "
                    f"archive_command={details.get('archive_command')!r}"
                )
            if variant.key == "cnpg":
                reason += (
                    f", wal_archiver_plugin={details.get('wal_archiver_plugin')}"
                )
            missing.append(f"{variant.key} ({reason})")
        if missing:
            parser.error(
                "soak дольше 10 минут требует настроенного WAL-архива: "
                + "; ".join(missing)
            )

    for kubectl in kubectls.values():
        ensure_namespace(kubectl)

    if args.command in {"install", "all", "coexistence"} and not args.no_install:
        # Оператор — один релиз на вариант, кластер — на каждую копию.
        for variant in variants_by_copy[copy_names[0]].values():
            print(f"[{variant.key}] install operator")
            variant.install_operator()
        for copy in copy_names:
            for variant in variants_by_copy[copy].values():
                print(f"[{variant.key}] install cluster")
                variant.install_cluster()

    if args.command in {"install", "all", "coexistence"}:
        for copy in copy_names:
            for variant in variants_by_copy[copy].values():
                print(f"[{variant.key}] wait ready")
                variant.wait_ready()

    dataset_exempt = {"install", "data-prep", "pvc-expand"}
    if args.command not in dataset_exempt:
        blocked = enforce_dataset_precondition(variants, config, report)
        if blocked:
            for group in variants_by_copy.values():
                for key in list(group):
                    if group[key].key in blocked:
                        del group[key]
            variants = [variant for variant in variants if variant.key not in blocked]

    if args.command in {"collect", "all", "coexistence"}:
        for copy in copy_names:
            for variant in variants_by_copy[copy].values():
                functional(variant, report)
                collect(variant, report)

    if args.command == "coexistence":
        coexistence(variants_by_copy, report, config)

    if args.command == "drain":
        drain(kubectls, variants_by_copy, report, config)

    if args.command in {"failover", "all"}:
        for variant in variants:
            if not variant.auto_failover:
                continue
            failover(variant, report, config)

    if args.command in {"sync-failover", "all"}:
        for variant in variants:
            sync_failover(variant, report, config)

    if args.command == "sync-commit":
        for variant in variants:
            sync_commit(variant, report, config)

    if args.command == "rpo":
        for variant in variants:
            if variant.auto_failover:
                rpo(variant, report, config)

    if args.command == "zone-outage":
        if not args.zone:
            parser.error("zone-outage: укажите --zone, например ru-central1-a")
        for variant in variants:
            zone_outage(variant, report, config, args.zone)

    if args.command in {"node-failure", "node-stop"}:
        for variant in variants:
            node_failure(
                variant,
                report,
                config,
                zone=args.zone,
                node=args.node,
            )

    if args.command == "lag-failover":
        for variant in variants:
            lag_failover(variant, report, config, args.delay or config.lag_delay)

    if args.command == "soak":
        for variant in variants:
            soak(
                variant,
                report,
                config,
                config.soak_duration,
                config.soak_kill_interval,
            )

    if args.command == "pool-mode":
        for variant in variants:
            pool_mode_probes(variant, report, config)
            if (config.pool_mode or "transaction") == "transaction":
                pool_failover(variant, report, config, "transaction")

    if args.command == "load":
        if len(variants) > 1:
            print(
                "предупреждение: нагрузочный профиль лучше гонять по одному "
                "варианту (--variants), иначе варианты делят CPU узлов",
                file=sys.stderr,
            )
        for variant in variants:
            if config.pool_mode:
                try:
                    actual = variant.ensure_pool_mode(config.pool_mode)
                except (KubectlError, TimeoutError, NotImplementedError) as exc:
                    print(
                        f"[{variant.name}] не удалось переключить пулер в "
                        f"{config.pool_mode}: {exc}",
                        file=sys.stderr,
                    )
                    actual = variant.pooler_mode() or "unknown"
                print(
                    f"[{variant.name}] pool_mode: {actual} "
                    f"(запрошен {config.pool_mode})",
                    flush=True,
                )
            if config.pooler_pool_size:
                try:
                    pool_size = variant.ensure_pool_size(config.pooler_pool_size)
                except (KubectlError, TimeoutError, NotImplementedError) as exc:
                    print(
                        f"[{variant.name}] не удалось задать default_pool_size="
                        f"{config.pooler_pool_size}: {exc}",
                        file=sys.stderr,
                    )
                    pool_size = variant.pooler_pool_size() or "unknown"
                print(
                    f"[{variant.name}] pooler default_pool_size: {pool_size}",
                    flush=True,
                )
            seen_hosts: set[str] = set()
            for path in config.load_paths:
                host = (
                    variant.pgbouncer_host()
                    if path == "pgbouncer"
                    else variant.service_host
                )
                if host is None or host in seen_hosts:
                    continue
                seen_hosts.add(host)
                load(variant, report, config, path=path)
            if variant.config.copy == "a":
                copy_isolation(variant, report, config)

    if args.command == "pvc-expand":
        for variant in variants:
            print(
                f"[{variant.key}] pvc-expand: увеличиваю PVC до {args.size}",
                flush=True,
            )
            metrics, invariants, error = PvcExpansionScenario(
                variant, config, target=args.size
            ).run()
            if error:
                metrics["error"] = error[:500]
            metrics.setdefault("target_gib", config.database_target_gib)
            size_gib = database_size_gib(variant)
            if size_gib is not None:
                metrics.setdefault("database_size_gib", size_gib)
            report.add_scenario(
                variant.key,
                "pvc_expand",
                "pass" if not error and all(invariants.values()) else "fail",
                metrics=metrics,
                invariants=invariants,
                note=(
                    "PVC нельзя уменьшить обратно: сценарий оставляет диск "
                    f"увеличенным до {args.size}; в all он не входит"
                ),
            )

    if args.command == "data-prep":
        for variant in variants:
            print(
                f"[{variant.key}] data-prep: наполняю e2e.dataset до "
                f"{config.database_target_gib:g} ГиБ",
                flush=True,
            )
            metrics, invariants, error = DatasetScenario(
                variant, config, target_gib=config.database_target_gib
            ).run()
            if error:
                metrics["error"] = error[:500]
            metrics.setdefault("target_gib", config.database_target_gib)
            report.add_scenario(
                variant.key,
                "data_prep",
                "pass" if not error and all(invariants.values()) else "fail",
                metrics=metrics,
                invariants=invariants,
                note=(
                    "таблица e2e.dataset детерминированная; объём PVC должен "
                    "быть с запасом (80–100 ГиБ под 50 ГиБ данных)"
                ),
            )

    if args.command == "backup":
        for variant in variants:
            backup(variant, report, config)

    report.run["finished_at"] = utc_now()
    report_dir = config.report_dir / (config.run_id or time.strftime("%Y%m%d-%H%M%S"))
    json_path, md_path = report.write(report_dir)
    print(f"report: {json_path} {md_path}")
    print(report.to_markdown())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
