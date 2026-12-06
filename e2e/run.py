#!/usr/bin/env python3
"""E2E-прогон стенда PostgreSQL в Kubernetes.

Запуск из каталога e2e:

    python3 run.py install          # поставить все варианты
    python3 run.py collect          # функциональные проверки, PDB и версии
    python3 run.py drain            # реально вытеснить поды с каждого узла
    python3 run.py failover         # удалить primary у автоfailover-вариантов
    python3 run.py sync-failover    # удалить sync-реплику и проверить переезд
    python3 run.py rpo              # запись + отказ + подсчёт потерь
    python3 run.py load             # pgbench: TPS, перцентили, лаг
    python3 run.py backup           # бэкап в Object Storage и восстановление
    python3 run.py all              # всё подряд

KUBECONFIG берётся из окружения, namespace — postgresql-lab.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

E2E_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(E2E_DIR))

from lab.backup import BackupError, BackupScenario  # noqa: E402
from lab.cluster import Kubectl, KubectlError  # noqa: E402
from lab.config import Config  # noqa: E402
from lab.load import LoadClient  # noqa: E402
from lab.pg import LAG_SQL, replication_lag  # noqa: E402
from lab.report import RunReport, utc_now  # noqa: E402
from lab.workload import ClientWorkload  # noqa: E402
from variants.cnpg import CloudNativePG  # noqa: E402
from variants.percona import Percona  # noqa: E402
from variants.stackgres import StackGres  # noqa: E402
from variants.zalando import Zalando  # noqa: E402

CLASSES = {
    "postgres-cnpg": CloudNativePG,
    "postgres-zalando": Zalando,
    "postgres-percona": Percona,
    "postgres-stackgres": StackGres,
}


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
    name = variant.name
    description = variant.describe()
    report.add_description(name, description)
    print(f"[{name}] {json.dumps(description, ensure_ascii=False)[:400]}")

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
        name,
        "functional",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def collect(variant, report: RunReport) -> None:
    report.add_scenario(
        variant.name,
        "pdb",
        "pass",
        metrics={"pdbs": variant.pdb_info()},
    )


def drain(kubectl: Kubectl, variants, report: RunReport, config: Config) -> None:
    """Реально вытесняет поды с каждого узла и возвращает узел в строй.

    В отличие от проверки одного PDB, `kubectl drain` без `--dry-run`
    действительно выселяет поды: видно, какие поды переехали, а где
    вытеснение встало на бюджете (например, на primary). После каждого узла
    узел возвращается через `uncordon`, дожидаемся Ready и готовности
    вариантов — иначе следующий drain работал бы на полуразобранном стенде.
    """

    nodes: dict[str, Any] = {}
    for node in kubectl.nodes():
        name = node.name
        before = kubectl.pods_on_node(name)
        started = time.monotonic()
        try:
            ok, output = kubectl.drain(name, timeout=config.drain_timeout)
        except KubectlError as exc:
            ok, output = False, str(exc)
        finally:
            # Даже если drain встал на PDB или по таймауту, узел уже
            # переведён в cordon: без uncordon стенд остаётся полуживым.
            kubectl.uncordon(name)
        elapsed = round(time.monotonic() - started, 1)
        after = kubectl.pods_on_node(name)
        restored = True
        try:
            kubectl.wait_node_ready(name, timeout=config.recovery_timeout)
        except TimeoutError:
            restored = False
        for variant in variants.values():
            try:
                variant.wait_healthy(timeout=config.recovery_timeout)
            except TimeoutError:
                restored = False
        nodes[name] = {
            "ok": ok,
            "elapsed_s": elapsed,
            "evicted": sorted(set(before) - set(after)),
            "restored": restored,
            "output": output[-400:],
        }

    report.add_scenario(
        "cluster",
        "drain",
        "pass" if all(node["restored"] for node in nodes.values()) else "fail",
        metrics={"nodes": nodes},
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
        variant.name,
        "failover",
        "pass" if healthy and direct_elapsed >= 0 else "fail",
        metrics=metrics,
        invariants={"single_primary": not variant.split_brain()},
    )


def sync_failover(variant, report: RunReport, config: Config) -> None:
    """Удаляет под sync-реплики и проверяет переезд синхронности.

    Требование к режиму: одна реплика `sync`, вторая `async`. После удаления
    sync-пода вторая должна стать `sync`, а кластер — снова сойтись к одной
    sync-реплике. Кто её держит после возврата пода, зависит от оператора:
    Patroni оставляет sync на выжившей реплике, CloudNativePG возвращает её
    первой по приоритету (по имени) готовой реплике. При строгом режиме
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
            name, "sync_failover", "fail", metrics=metrics, invariants=invariants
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

    def moved() -> list[str] | None:
        pods = variant.synchronous_pods()
        if len(pods) == variant.expected_synchronous and victim not in pods:
            return pods
        return None

    try:
        after = variant.kubectl.wait_for(
            moved,
            timeout=config.recovery_timeout,
            interval=1,
            description=f"{name}: sync-роль перешла на другую реплику",
        )
        invariants["sync_moved"] = True
        metrics["t_sync_moved_s"] = round(time.monotonic() - started, 2)
    except TimeoutError as exc:
        invariants["sync_moved"] = False
        metrics["sync_error"] = str(exc)[:300]
        after = []
    metrics["sync_after"] = after

    elapsed, error = wait_service_write(
        variant,
        timeout=config.failover_timeout,
        started=started,
        sql=probe,
    )
    invariants["write_resumed"] = elapsed >= 0
    metrics["t_first_write_s"] = round(elapsed, 2) if elapsed >= 0 else None
    if error:
        metrics["write_error"] = error[:300]

    try:
        variant.kubectl.wait_pod_ready(victim, timeout=config.recovery_timeout)
        invariants["victim_ready"] = True
        metrics["t_victim_ready_s"] = round(time.monotonic() - started, 2)
    except TimeoutError:
        invariants["victim_ready"] = False

    # Кластер должен снова сойтись к одной sync-реплике. Кто именно её
    # держит — зависит от оператора: Patroni оставляет sync на выжившей
    # реплике, CloudNativePG возвращает её первой по приоритету (по имени)
    # готовой реплике, поэтому вернувшаяся может снова стать sync.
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

    after_report = variant.sync_zone_report()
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
        name,
        "sync_failover",
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def lag_snapshot(variant) -> dict:
    """Снимок лага репликации; ошибка не должна ронять сценарий."""

    try:
        payload = variant.sql_json(LAG_SQL)
    except (KubectlError, TimeoutError, ValueError):
        return {}
    return replication_lag(payload or {})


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


def top_snapshot(variant) -> dict[str, dict[str, int]]:
    """Пиковое потребление подов варианта по `kubectl top`.

    Снимок нужен, чтобы отличить узкое место пулера от узкого места
    PostgreSQL: при провале pooler-пути видно, во что упирался каждый под.
    """

    try:
        completed = variant.kubectl.run(
            ["top", "pods", "--no-headers"],
            namespace=variant.kubectl.namespace,
            check=False,
            timeout=30,
        )
    except (KubectlError, TimeoutError):
        return {}
    usage: dict[str, dict[str, int]] = {}
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        name, cpu, memory = parts[0], parts[1], parts[2]
        if not name.startswith(variant.name):
            continue
        try:
            usage[name] = {
                "cpu_m": _cpu_millicores(cpu),
                "memory_mi": _memory_mi(memory),
            }
        except ValueError:
            continue
    return usage


def merge_usage(
    peaks: dict[str, dict[str, int]], snapshot: dict[str, dict[str, int]]
) -> None:
    for pod, values in snapshot.items():
        current = peaks.setdefault(pod, {"cpu_m": 0, "memory_mi": 0})
        current["cpu_m"] = max(current["cpu_m"], values["cpu_m"])
        current["memory_mi"] = max(current["memory_mi"], values["memory_mi"])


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
    try:
        variant.psql(f"GRANT ALL ON TABLE e2e.load TO {variant.user}", database=variant.database)
        variant.psql(f"GRANT USAGE, CREATE ON SCHEMA e2e TO {variant.user}", database=variant.database)
        variant.psql(f"GRANT ALL ON SEQUENCE e2e.load_id_seq TO {variant.user}", database=variant.database)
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
            print(f"[{variant.name}] пулера нет, путь pgbouncer пропущен")
            return
        pod_name = "e2e-load-pooler"
        scenario = "load_pgbouncer"
    else:
        host = variant.service_host
        pod_name = "e2e-load"
        scenario = "load"

    client = LoadClient(
        variant.kubectl,
        variant.load_config(
            generators=generators, nodes=nodes, host=host, name=pod_name
        ),
    )
    client.create()
    started = time.monotonic()
    samples: list[dict] = []
    usage_peaks: dict[str, dict[str, int]] = {}
    finished = False
    try:
        while time.monotonic() - started < config.load_seconds + 180:
            samples.append(lag_snapshot(variant))
            merge_usage(usage_peaks, top_snapshot(variant))
            if client.finished():
                finished = True
                break
            time.sleep(5)
    finally:
        result = client.result()
        client.delete()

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
        "pod_peak_usage": usage_peaks,
    }
    invariants = {
        "finished": finished,
        "no_failed_transactions": result.failed in {0, None},
        "throughput_measured": result.tps is not None,
    }
    report.add_scenario(
        variant.name,
        scenario,
        "pass" if all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def backup(variant, report: RunReport, config: Config) -> None:
    """Бэкап в Object Storage и восстановление в новый кластер.

    Сценарий прогоняется по одному варианту: оператор получает патч на живой
    CR, снимает бэкап, пишет контрольную строку после точки восстановления и
    поднимает клон из хранилища. Проверяется, что маркер вернулся, а запись
    после точки восстановления — нет. Замеров RTO/RPO нет: это отдельная
    задача, а не проверка корректности.
    """

    try:
        metrics, invariants, error = BackupScenario(variant, config).run()
    except BackupError as exc:
        report.add_scenario(
            variant.name,
            "backup",
            "fail",
            metrics={"error": str(exc)[:500]},
            note="нет ConfigMap/Secret pg-backup-s3: сценарий не запускался",
        )
        return
    if error:
        metrics["error"] = error[:500]
    report.add_scenario(
        variant.name,
        "backup",
        "pass" if not error and all(invariants.values()) else "fail",
        metrics=metrics,
        invariants=invariants,
    )


def rpo(variant, report: RunReport, config: Config) -> None:
    name = variant.name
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

    old = variant.primary_pod()
    started = time.monotonic()
    variant.kubectl.delete_pod(old, wait=False)
    # Ждём восстановление записи, а не смену имени primary: StatefulSet может
    # вернуть тот же под, и тогда ожидание имени съедает таймаут впустую.
    write_elapsed, write_error = wait_service_write(
        variant, timeout=config.failover_timeout, started=started
    )
    failover_ok = write_elapsed >= 0
    try:
        variant.wait_healthy(timeout=config.recovery_timeout)
        time.sleep(5)
    except TimeoutError:
        pass

    workload.stop()
    try:
        workload.wait_finished(timeout=config.recovery_timeout)
    except TimeoutError:
        pass
    summary = workload.summary()
    workload.delete()

    present: dict[int, int] = {}
    try:
        raw = variant.psql(
            "SELECT thread || ':' || max(seq) FROM e2e.writer GROUP BY thread",
            database=variant.database,
        )
        for line in raw.splitlines():
            if ":" in line:
                thread, seq = line.strip().split(":", 1)
                present[int(thread)] = int(seq)
    except (KubectlError, TimeoutError):
        pass

    from lab.rpo import compute_loss

    loss = compute_loss(summary.confirmed, present, summary.errors)
    elapsed = time.monotonic() - started
    confirmed_total = loss.confirmed_total
    # Критерий валидности RPO — не маркеры START/STOP, а подтверждённый
    # префикс: если клиент подтвердил хотя бы одну строку, потери считаются
    # по непрерывному префиксу seq и результат достоверен. Маркеры нужны
    # только для скорости записи; при чтении большого лога через туннель
    # они иногда теряются, и это ошибочно валило прогон.
    writer_ok = confirmed_total > 0
    markers_ok = summary.started_at is not None and summary.stopped_at is not None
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
        name,
        "rpo",
        "pass" if (failover_ok and writer_ok) else "fail",
        metrics={
            "old_primary": old,
            "t_first_write_s": round(write_elapsed, 2) if write_elapsed >= 0 else None,
            "write_error": write_error[:300] if write_error else "",
            "duration_s": round(elapsed, 2),
            "write_duration_s": round(write_duration, 2) if write_duration else None,
            "writer_log": "ok" if writer_ok else "empty",
            "writer_markers": "ok" if markers_ok else "missing",
            "threads_configured": config.threads,
            "payload_bytes": config.payload_bytes,
            "confirmed_per_s": (
                round(confirmed_total / write_duration, 1)
                if write_duration and write_duration > 0
                else None
            ),
            "replication_lag_before": lag_before,
            **loss.to_dict(),
        },
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=[
            "install",
            "collect",
            "drain",
            "failover",
            "sync-failover",
            "rpo",
            "load",
            "backup",
            "all",
        ],
    )
    parser.add_argument("--variants", default="")
    parser.add_argument("--no-install", action="store_true")
    parser.add_argument(
        "--cnpg-plugin",
        choices=["barman", "walg"],
        default="",
        help="плагин бэкапов CloudNativePG (по умолчанию barman или E2E_CNPG_PLUGIN)",
    )
    args = parser.parse_args()

    config = Config.from_env()
    if args.cnpg_plugin:
        config = replace(config, cnpg_plugin=args.cnpg_plugin)
    selected = tuple(v.strip() for v in args.variants.split(",") if v.strip()) or None
    report = RunReport(
        run={
            "started_at": utc_now(),
            "namespace": config.namespace,
            "cluster_name": config.cluster_name,
            "variants": list(selected or config.variants),
        }
    )
    kubectl = kube(config)
    ensure_namespace(kubectl)
    variants = build_variants(config, selected)

    if args.command in {"install", "all"} and not args.no_install:
        for variant in variants.values():
            print(f"[{variant.name}] install")
            variant.install()

    if args.command in {"install", "all"}:
        for variant in variants.values():
            print(f"[{variant.name}] wait ready")
            variant.wait_ready()

    if args.command in {"collect", "all"}:
        for variant in variants.values():
            functional(variant, report)
            collect(variant, report)

    if args.command == "drain":
        drain(kubectl, variants, report, config)

    if args.command in {"failover", "all"}:
        for variant in variants.values():
            if not variant.auto_failover:
                continue
            failover(variant, report, config)

    if args.command in {"sync-failover", "all"}:
        for variant in variants.values():
            sync_failover(variant, report, config)

    if args.command == "rpo":
        for variant in variants.values():
            if variant.auto_failover:
                rpo(variant, report, config)

    if args.command == "load":
        if len(variants) > 1:
            print(
                "предупреждение: нагрузочный профиль лучше гонять по одному "
                "варианту (--variants), иначе варианты делят CPU узлов",
                file=sys.stderr,
            )
        for variant in variants.values():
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

    if args.command == "backup":
        if len(variants) > 1:
            print(
                "предупреждение: сценарий backup лучше гонять по одному "
                "варианту (--variants): каждый прогон создаёт клон в хранилище",
                file=sys.stderr,
            )
        for variant in variants.values():
            backup(variant, report, config)

    report.run["finished_at"] = utc_now()
    report_dir = config.report_dir / (config.run_id or time.strftime("%Y%m%d-%H%M%S"))
    json_path, md_path = report.write(report_dir)
    print(f"report: {json_path} {md_path}")
    print(report.to_markdown())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
