"""Общий интерфейс варианта и всё, что не зависит от конкретного чарта."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from lab.cluster import Kubectl, KubectlError, Resource, selector
from lab.config import Config, REPO_ROOT
from lab.load import LoadConfig
from lab.pg import HEALTH_SQL, ReplicationHealth, replication_health, split_brain
from lab.workload import WorkloadConfig


@dataclass(frozen=True)
class PgNode:
    pod: str
    node: str
    zone: str
    role: str

    def to_dict(self) -> dict[str, str]:
        return {"pod": self.pod, "node": self.node, "zone": self.zone, "role": self.role}


class Variant(ABC):
    """Один способ поставки PostgreSQL.

    Сценарии знают только об этом интерфейсе: кто primary, какие поды с
    данными, как выполнить SQL и как выглядит health. Всё, что различается
    (лейблы, имена сервисов, контейнер, суперпользователь, TLS), — поля
    класса или переопределённые методы.
    """

    name: str
    family: str
    chart: str
    image: str
    mode: str
    user: str = "lab"
    database: str = "lab"
    superuser: str = "postgres"
    container: str = "postgres"
    sslmode: str = "require"
    expected_replicas: int = 2
    expected_synchronous: int = 1
    auto_failover: bool = True
    durable: bool = True
    service_name: str = ""
    password_secret: str = ""
    password_key: str = "password"

    def __init__(self, kubectl: Kubectl, config: Config):
        self.kubectl = kubectl
        self.config = config

    @property
    def key(self) -> str:
        """Ключ отчёта: вариант и копия стенда (`cnpg/a`)."""

        return f"{self.name}/{self.config.copy}"

    # -- установка -------------------------------------------------------

    def install(self) -> None:
        """Оператор ставится один раз, кластер — на каждую копию (issue #93)."""

        self.install_operator()
        self.install_cluster()

    def install_operator(self) -> None:
        """Один релиз оператора и его CRD; namespace оператора фиксирован."""

        raise NotImplementedError(f"{self.name}: установка оператора не реализована")

    def install_cluster(self) -> None:
        """CR и вспомогательные объекты в namespace копии стенда."""

        raise NotImplementedError(f"{self.name}: установка кластера не реализована")

    @abstractmethod
    def uninstall(self) -> None:
        raise NotImplementedError

    # -- поды ------------------------------------------------------------

    @abstractmethod
    def data_pods(self) -> list[str]:
        """Имена подов с PostgreSQL, без пулеров и служебных контейнеров."""

    @abstractmethod
    def primary_pod(self) -> str:
        raise NotImplementedError

    def replicas(self) -> list[str]:
        primary = self.primary_pod()
        return [pod for pod in self.data_pods() if pod != primary]

    def pod_role(self, pod: str) -> str:
        try:
            value = self.psql("SELECT pg_is_in_recovery()", pod=pod).strip()
        except (KubectlError, TimeoutError):
            return "unavailable"
        if value == "t":
            return "replica"
        if value == "f":
            return "primary"
        return "unknown"

    def nodes(self) -> list[PgNode]:
        result: list[PgNode] = []
        for pod in self.data_pods():
            try:
                resource = self.kubectl.pod(pod)
                node = self.kubectl.pod_node(resource)
                zone = self.kubectl.node_zone(node)
            except KubectlError:
                continue
            result.append(
                PgNode(pod=pod, node=node, zone=zone, role=self.pod_role(pod))
            )
        return result

    # -- SQL -------------------------------------------------------------

    def psql(
        self,
        sql: str,
        *,
        pod: str | None = None,
        user: str | None = None,
        database: str | None = None,
        container: str | None = None,
        timeout: float = 60,
    ) -> str:
        target = pod or self.primary_pod()
        command = [
            "psql",
            "-X",
            "-q",
            "-A",
            "-t",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            user or self.superuser,
            "-d",
            database or "postgres",
            "-c",
            sql,
        ]
        return self.kubectl.exec(
            target,
            command,
            container=container or self.container,
            timeout=timeout,
        )

    def sql_json(self, sql: str, *, pod: str | None = None, timeout: float = 60) -> Any:
        import json

        raw = self.psql(sql, pod=pod, timeout=timeout).strip()
        if not raw:
            return None
        return json.loads(raw)

    def health(self, *, pod: str | None = None) -> ReplicationHealth:
        import json

        raw = self.psql(HEALTH_SQL, pod=pod).strip()
        payload = json.loads(raw) if raw else {}
        return replication_health(payload)

    def replication_states_by_pod(self) -> dict[str, str]:
        """Состояние репликации по подам: имя → `sync_state`.

        `client_addr` в `pg_stat_replication` — это IP реплики, поэтому имя
        пода ищется по `status.podIP`, а не по `application_name`: у разных
        операторов имя приложения может не совпадать с именем пода. Поды без
        IP (удалённые, ещё не запущенные) в результат не попадают.
        """

        health = self.health()
        data_pods = set(self.data_pods())
        by_ip: dict[str, str] = {}
        for resource in self.kubectl.pods():
            ip = (resource.raw.get("status") or {}).get("podIP")
            if ip and resource.name in data_pods:
                by_ip[ip] = resource.name
        states: dict[str, str] = {}
        for replica in health.replicas:
            name = by_ip.get(replica.client_addr or "")
            if name is None:
                candidate = replica.application_name or ""
                name = candidate if candidate in data_pods else None
            if name:
                states[name] = replica.sync_state
        return states

    def synchronous_pods(self) -> list[str]:
        """Поды, которые primary считает синхронными репликами."""

        return sorted(
            pod
            for pod, state in self.replication_states_by_pod().items()
            if state in {"sync", "quorum"}
        )

    def sync_zone_report(
        self, states: Mapping[str, str] | None = None
    ) -> dict[str, Any]:
        """Где primary и sync-реплика и разнесены ли они по зонам.

        `states` — заранее снятый снимок `replication_states_by_pod()`. Он
        нужен после возврата sync-пода: оператор на секунду снимает `sync`
        со всех реплик, и повторный запрос к primary в этот момент даёт
        ложный «нет sync-реплики», хотя сценарий только что дождался её.
        """

        try:
            primary = self.primary_pod()
            primary_zone = self.kubectl.pod_zone(primary)
        except (KubectlError, TimeoutError) as exc:
            return {"error": str(exc)[:300], "separated": False}
        if states is None:
            sync_pods = self.synchronous_pods()
        else:
            sync_pods = sorted(
                pod for pod, state in states.items() if state in {"sync", "quorum"}
            )
        sync_zones: dict[str, str] = {}
        for pod in sync_pods:
            try:
                sync_zones[pod] = self.kubectl.pod_zone(pod)
            except (KubectlError, TimeoutError):
                sync_zones[pod] = ""
        return {
            "primary": primary,
            "primary_zone": primary_zone,
            "sync_pods": sync_pods,
            "sync_zones": sync_zones,
            "separated": bool(sync_pods)
            and all(zone and zone != primary_zone for zone in sync_zones.values()),
        }

    def replication_states(self) -> dict[str, bool | None]:
        states: dict[str, bool | None] = {}
        for pod in self.data_pods():
            try:
                value = self.psql("SELECT pg_is_in_recovery()", pod=pod, timeout=15).strip()
            except (KubectlError, TimeoutError):
                states[pod] = None
                continue
            states[pod] = value == "t" if value in {"t", "f"} else None
        return states

    def split_brain(self) -> list[str]:
        return split_brain(self.replication_states())

    def server_version(self) -> str:
        return self.psql("SHOW server_version").strip()

    # -- готовность ------------------------------------------------------

    def wait_ready(self, timeout: float | None = None) -> None:
        timeout = timeout or self.config.ready_timeout

        def ready() -> bool:
            pods = {pod.name: pod for pod in self.kubectl.pods()}
            for name in self.data_pods():
                pod = pods.get(name)
                if pod is None or not self.kubectl.pod_is_ready(pod):
                    return False
            pooler = self.pgbouncer_host()
            if pooler:
                try:
                    deployment = self.kubectl.get(
                        "deployment", pooler.split(".")[0]
                    )
                except KubectlError:
                    return False
                spec = deployment.raw.get("spec") or {}
                status = deployment.raw.get("status") or {}
                desired = spec.get("replicas") or 1
                if (status.get("readyReplicas") or 0) < desired:
                    return False
            try:
                health = self.health()
            except (KubectlError, TimeoutError):
                return False
            return (
                health.streaming >= self.expected_replicas
                and health.synchronous >= self.expected_synchronous
            )

        self.kubectl.wait_for(
            ready, timeout=timeout, interval=3, description=f"{self.name}: кластер готов"
        )

    def restart_pod(self, pod: str, *, force: bool = False) -> None:
        if force:
            self.kubectl.run(["delete", "pod", pod, "--grace-period=0", "--force"])
        else:
            self.kubectl.delete_pod(pod)

    # -- клиент ----------------------------------------------------------

    def password(self) -> str:
        return self.kubectl.secret_value(self.password_secret, self.password_key)

    def ensure_secret(self, name: str, key: str, value: str | None = None) -> str:
        """Создаёт секрет один раз и возвращает пароль.

        Повторный install не должен менять пароль: иначе старые данные
        останутся, а приложение перестанет подключаться.
        """

        import secrets

        try:
            return self.kubectl.secret_value(name, key)
        except KubectlError:
            generated = value or secrets.token_urlsafe(24)
            self.kubectl.apply_secret(name, {key: generated})
            return generated

    @property
    def service_host(self) -> str:
        return f"{self.service_name}.{self.config.namespace}.svc.cluster.local"

    def pgbouncer_host(self) -> str | None:
        """Хост пулера, если вариант его разворачивает."""
        return None

    def pooler_probe_endpoint(self) -> str:
        """Адрес одного процесса пулера для пары setup/check в pool-mode.

        Сервис с тремя подами пулера балансирует соединения, поэтому для
        проверки утечки состояния между клиентами нужен один pod IP.
        Варианты с пулером-sidecar переопределяют метод: у них сервис уже
        ведёт на один под.
        """

        host = self.pgbouncer_host()
        if not host:
            return ""
        service = host.split(".")[0]
        try:
            endpoints = self.kubectl.get("endpoints", service)
        except KubectlError:
            return host
        for subset in endpoints.raw.get("subsets") or []:
            for address in subset.get("addresses") or []:
                ip = address.get("ip")
                if ip:
                    return ip
        return host

    # -- режим пулера (issue #81) -----------------------------------------

    def pooler_mode(self) -> str | None:
        """Текущий pool_mode из CR или конфигурации пулера."""

        return None

    def set_pool_mode(self, mode: str) -> None:
        """Патчит CR пулера. Перезапуск подов делает restart_pooler()."""

        raise NotImplementedError(f"{self.name}: смена pool_mode не реализована")

    def restart_pooler(self, *, timeout: float | None = None) -> None:
        """Перезапускает поды пулера и ждёт готовности Deployment."""

        raise NotImplementedError(f"{self.name}: перезапуск пулера не реализован")

    def pooler_pool_size(self) -> str | None:
        """`default_pool_size` на под пулера, если его можно прочитать из CR."""

        return None

    def pooler_query_wait_timeout(self) -> str:
        """`query_wait_timeout` пулера или явное указание на дефолт PgBouncer."""

        return "120 (default)"

    def set_pooler_pool_size(self, size: int) -> None:
        """Меняет размер пула на под пулера в CR (issue #121)."""

        raise NotImplementedError(f"{self.name}: смена default_pool_size не реализована")

    def ensure_pool_mode(self, mode: str) -> str:
        """Приводит пулер к режиму и возвращает фактическое значение.

        Пулер перезапускается только при реальной смене режима: лишний
        рестарт перед нагрузкой искажает замер и рвёт сессии.
        """

        before = self.pooler_mode()
        if before == mode:
            return before
        self.set_pool_mode(mode)
        self.restart_pooler()
        return self.pooler_mode() or "unknown"

    def set_storage_size(self, size: str) -> None:
        """Меняет размер PVC с данными PostgreSQL в CR (issue #122)."""

        raise NotImplementedError(f"{self.name}: расширение PVC не реализовано")

    def ensure_pool_size(self, size: int) -> str:
        """Приводит `default_pool_size` на под пулера к size и возвращает факт."""

        if size <= 0:
            return self.pooler_pool_size() or ""
        before = self.pooler_pool_size()
        if before == str(size):
            return before
        self.set_pooler_pool_size(size)
        self.restart_pooler()
        return self.pooler_pool_size() or str(size)

    def client_config(
        self,
        *,
        threads: int | None = None,
        payload_bytes: int | None = None,
        write_seconds: int | None = None,
        node_name: str | None = None,
    ) -> WorkloadConfig:
        secret = self.password()
        return WorkloadConfig(
            namespace=self.config.namespace,
            threads=threads or self.config.threads,
            payload_bytes=payload_bytes or self.config.payload_bytes,
            write_seconds=write_seconds or int(self.config.write_seconds),
            node_name=node_name,
            service_host=self.service_host,
            user=self.user,
            database=self.database,
            password=secret,
        )

    def load_config(
        self,
        *,
        clients: int | None = None,
        jobs: int | None = None,
        seconds: int | None = None,
        payload_bytes: int | None = None,
        generators: int | None = None,
        nodes: Sequence[str] = (),
        node_name: str | None = None,
        host: str | None = None,
        name: str = "e2e-load",
        sync_commit: str = "",
        profile: str = "single",
        protocol: str = "",
    ) -> LoadConfig:
        secret = self.password()
        return LoadConfig(
            namespace=self.config.namespace,
            name=name,
            clients=clients or self.config.load_clients,
            jobs=jobs or self.config.load_jobs,
            seconds=seconds or int(self.config.load_seconds),
            payload_bytes=payload_bytes or self.config.load_payload_bytes,
            profile=profile,
            protocol=protocol,
            generators=self.config.load_generators if generators is None else generators,
            nodes=tuple(nodes),
            node_name=node_name,
            service_host=host or self.service_host,
            user=self.user,
            database=self.database,
            password=secret,
            sync_commit=sync_commit,
        )

    # -- описание --------------------------------------------------------

    def describe(self) -> dict[str, Any]:
        nodes = self.nodes()
        try:
            health = self.health()
            health_dict = health.to_dict()
        except (KubectlError, TimeoutError) as exc:
            health_dict = {"error": str(exc)}
        return {
            "family": self.family,
            "chart": self.chart,
            "image": self.image,
            "mode": self.mode,
            "server_version": self._safe(self.server_version),
            "service": self.service_host,
            "pgbouncer": self.pgbouncer_host(),
            "auto_failover": self.auto_failover,
            "durable": self.durable,
            "expected_replicas": self.expected_replicas,
            "expected_synchronous": self.expected_synchronous,
            "nodes": [node.to_dict() for node in nodes],
            "zones": sorted({node.zone for node in nodes}),
            "health": health_dict,
        }

    @staticmethod
    def _safe(function: Callable[[], Any]) -> Any:
        try:
            return function()
        except Exception as exc:  # noqa: BLE001 - отчёт не должен падать
            return f"error: {exc}"

    # -- helm / kubectl ---------------------------------------------------

    def repo_path(self, relative: str) -> Path:
        return REPO_ROOT / relative

    def helm_repo_add(self, name: str, url: str) -> None:
        self.kubectl.run(["helm", "repo", "add", name, url, "--force-update"], timeout=120)

    def helm_repo_update(self) -> None:
        self.kubectl.run(["helm", "repo", "update"], timeout=180)

    def helm_upgrade(
        self,
        release: str,
        chart: str,
        *,
        version: str | None = None,
        values: Sequence[str] = (),
        sets: Sequence[str] = (),
        namespace: str | None = None,
        create_namespace: bool = False,
    ) -> None:
        command = [
            "helm",
            "upgrade",
            "--install",
            release,
            chart,
            "-n",
            namespace or self.config.namespace,
            # У pre-install hook свой таймаут, независимый от timeout
            # subprocess: дефолтные 5 минут не хватает, когда образ хука
            # (quay.io/ongres/kubectl) тянется впервые. StackGres на первом
            # прогоне упирался в это и релиз оставался в статусе failed.
            "--timeout",
            "15m",
        ]
        if create_namespace:
            command.append("--create-namespace")
        if version:
            command.extend(["--version", version])
        for value in values:
            command.extend(["-f", str(self.repo_path(value))])
        for item in sets:
            command.extend(["--set", item])
        # helm — не kubectl, но обёртка даёт таймаут и понятную ошибку.
        self.kubectl.run(command, timeout=900)

    def helm_uninstall(self, *releases: str, namespace: str | None = None) -> None:
        for release in releases:
            self.kubectl.run(
                [
                    "helm",
                    "uninstall",
                    release,
                    "-n",
                    namespace or self.config.namespace,
                    "--ignore-not-found",
                ],
                timeout=300,
                check=False,
            )

    def apply_file(
        self, relative: str, *, namespace: str | None = None, timeout: float = 300
    ) -> None:
        # В манифестах namespace больше не прописан: он приходит из -n, чтобы
        # один и тот же файл ставился в копию a и копию b (issue #93).
        self.kubectl.run(
            ["apply", "-f", str(self.repo_path(relative))],
            namespace=namespace or self.kubectl.namespace,
            timeout=timeout,
        )

    def delete_file(
        self,
        relative: str,
        *,
        namespace: str | None = None,
        timeout: float = 330,
    ) -> None:
        self.kubectl.run(
            [
                "delete",
                "-f",
                str(self.repo_path(relative)),
                "--ignore-not-found",
                "--timeout=300s",
            ],
            namespace=namespace or self.kubectl.namespace,
            check=False,
            timeout=timeout,
        )

    def wait_crd(self, name: str, timeout: float = 180) -> None:
        self.kubectl.wait_for(
            lambda: self._crd_exists(name),
            timeout=timeout,
            interval=2,
            description=f"CRD {name}",
        )

    def _crd_exists(self, name: str) -> bool:
        completed = self.kubectl.run(
            ["get", "customresourcedefinition", name], check=False, timeout=20
        )
        return completed.returncode == 0

    def pdb_info(self) -> list[dict[str, Any]]:
        result = []
        for pdb in self.kubectl.list("poddisruptionbudgets"):
            status = pdb.raw.get("status") or {}
            result.append(
                {
                    "name": pdb.name,
                    "disruptions_allowed": status.get("disruptionsAllowed"),
                    "expected_pods": status.get("expectedPods"),
                    "current_healthy": status.get("currentHealthy"),
                }
            )
        return sorted(result, key=lambda item: item["name"])

    def psql_via_service(self, sql: str, *, timeout: float = 30) -> str:
        """Клиентский путь: psql из пода в сервис primary по DNS.

        Так проверяется то, что увидит приложение: Service и его endpoints,
        а не локальный сокет внутри пода с базой.
        """

        secret = self.password()
        command = [
            "env",
            "PGPASSWORD=" + secret,
            f"PGSSLMODE={self.sslmode}",
            "PGCONNECT_TIMEOUT=5",
            "psql",
            "-X",
            "-q",
            "-A",
            "-t",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            self.service_host,
            "-p",
            "5432",
            "-U",
            self.user,
            "-d",
            self.database,
            "-c",
            sql,
        ]
        return self.kubectl.exec(
            self.primary_pod(), command, container=self.container, timeout=timeout
        )

    def service_reachable(self) -> bool:
        """Проверка клиентского пути через сервис, а не через под."""

        try:
            self.psql_via_service("SELECT 1")
        except (KubectlError, TimeoutError):
            return False
        return True

    def switchover(self) -> None:
        raise NotImplementedError(f"{self.name}: плановое переключение не реализовано")

    def wait_for_new_primary(self, old: str, *, timeout: float) -> str:
        def changed() -> str | None:
            try:
                current = self.primary_pod()
            except (KubectlError, TimeoutError):
                return None
            return current if current and current != old else None

        return self.kubectl.wait_for(
            changed,
            timeout=timeout,
            interval=0.5,
            description=f"{self.name}: новый primary вместо {old}",
        )

    def is_healthy(self) -> bool:
        try:
            health = self.health()
        except (KubectlError, TimeoutError):
            return False
        return (
            health.primary
            and health.streaming >= self.expected_replicas
            and health.synchronous >= self.expected_synchronous
            and not self.split_brain()
        )

    def wait_healthy(self, *, timeout: float | None = None) -> None:
        timeout = timeout or self.config.recovery_timeout
        self.kubectl.wait_for(
            self.is_healthy,
            timeout=timeout,
            interval=2,
            description=f"{self.name}: healthy",
        )

    def pod_selector(self, **labels: str) -> list[Resource]:
        return self.kubectl.pods(selector=selector(**labels))

    def eval_psql(self, sql: str, *, pod: str | None = None, timeout: float = 60) -> str:
        return self.psql(sql, pod=pod, timeout=timeout)


def pod_names_by_prefix(kubectl: Kubectl, prefix: str) -> list[str]:
    return sorted(
        pod.name for pod in kubectl.pods() if pod.name.startswith(prefix)
    )


def sleep_until(epoch: float) -> None:
    delay = epoch - time.time()
    if delay > 0:
        time.sleep(delay)
