"""StackGres 1.19.8: Patroni, sidecar-контейнеры и встроенный PgBouncer."""

from __future__ import annotations

import json
import time

from lab.cluster import KubectlError

from variants.base import Variant


class StackGres(Variant):
    name = "stackgres"
    family = "operator"
    chart = "stackgres-operator 1.19.8"
    image = "quay.io/ongres/patroni:v4.1.5-pg18.7-build-6.60"
    mode = "managed cluster, Patroni + PgBouncer sidecar"
    # Пользователя lab StackGres не создаёт: оператор заводит только
    # superuser, replication и authenticator. Стенд ходит суперпользователем.
    user = "postgres"
    database = "postgres"
    superuser = "postgres"
    # psql есть только в sidecar postgres-util: в patroni лежат бинарники
    # Patroni и сервера, но не клиент.
    container = "postgres-util"
    sslmode = "require"
    expected_replicas = 2
    auto_failover = True
    service_name = "stackgres"
    password_secret = "stackgres"
    password_key = "superuser-password"

    def data_pods(self) -> list[str]:
        pods = self.kubectl.pods(
            selector="app=StackGresCluster,"
            "stackgres.io/cluster-name=stackgres,"
            "stackgres.io/cluster=true"
        )
        return sorted(pod.name for pod in pods)

    def primary_pod(self) -> str:
        # Patroni 4 помечает лидера role=primary, старые версии — role=master.
        for role in ("primary", "master"):
            pods = self.kubectl.pods(
                selector="app=StackGresCluster,"
                "stackgres.io/cluster-name=stackgres,"
                f"role={role}"
            )
            if len(pods) == 1:
                return pods[0].name
            if len(pods) > 1:
                raise KubectlError(
                    ["get", "pods", "-l", f"role={role}"], 1,
                    f"ожидался один {role}, найдено {len(pods)}",
                )
        raise KubectlError(
            ["get", "pods", "-l", "role=primary"], 1,
            "нет пода с role=primary или role=master",
        )

    def _webhook_ca_ready(self) -> bool:
        try:
            payload = self.kubectl.json(
                ["get", "mutatingwebhookconfiguration", "stackgres-operator"]
            )
        except KubectlError:
            return False
        bundles = [
            (hook.get("clientConfig") or {}).get("caBundle")
            for hook in payload.get("webhooks", [])
        ]
        return bool(bundles) and all(bundles)

    def install_operator(self) -> None:
        self.helm_repo_add(
            "stackgres-charts",
            "https://stackgres.io/downloads/stackgres-k8s/stackgres/helm/",
        )
        self.helm_upgrade(
            "stackgres-operator",
            "stackgres-charts/stackgres-operator",
            version="1.19.8",
            namespace="stackgres",
            create_namespace=True,
            values=("helm/stackgres/values.yaml",),
        )
        self.kubectl.run(
            ["rollout", "status", "deployment/stackgres-operator",
             "-n", "stackgres", "--timeout=300s"],
            timeout=330,
        )
        # SGCluster ссылается на профиль и конфигурации, поэтому сначала ждём
        # все CRD, затем создаём объекты по порядку.
        for crd in (
            "sgclusters.stackgres.io",
            "sginstanceprofiles.stackgres.io",
            "sgpgconfigs.stackgres.io",
            "sgpoolconfigs.stackgres.io",
        ):
            self.wait_crd(crd)
        # При первом старте оператор выпускает сертификат webhook и
        # перезапускает сам себя, чтобы подхватить его. rollout status
        # возвращается ещё до этого перезапуска, caBundle webhook пуст, и
        # apply CR падает с x509 unknown authority. Ждём заполнения caBundle.
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            if self._webhook_ca_ready():
                break
            time.sleep(5)
        else:
            raise TimeoutError("stackgres webhook caBundle не заполнен за 300с")
        self.kubectl.run(
            ["rollout", "status", "deployment/stackgres-operator",
             "-n", "stackgres", "--timeout=300s"],
            timeout=330,
        )

    def install_cluster(self) -> None:
        self.apply_file("operators/stackgres/instance-profile.yaml")
        self.apply_file("operators/stackgres/postgres-config.yaml")
        self.apply_file("operators/stackgres/pooling-config.yaml")
        self.apply_file("operators/stackgres/postgres-cluster.yaml")
        self.apply_file("operators/stackgres/poddisruptionbudget.yaml")

    def uninstall(self) -> None:
        # Сначала PDB и CR: оператор снимает StatefulSet и сервисы, но PVC
        # не удаляет — диски остаются и чистятся вручную.
        for relative in (
            "operators/stackgres/poddisruptionbudget.yaml",
            "operators/stackgres/postgres-cluster.yaml",
            "operators/stackgres/pooling-config.yaml",
            "operators/stackgres/postgres-config.yaml",
            "operators/stackgres/instance-profile.yaml",
        ):
            self.delete_file(relative)
        self.helm_uninstall("stackgres-operator", namespace="stackgres")

    def pgbouncer_host(self) -> str:
        # PgBouncer — sidecar, и сервис primary на порту 5432 идёт через
        # Envoy в пулер этого же пода. Отдельного хоста пулера нет, поэтому
        # клиентский путь и путь через пулер здесь совпадают.
        return self.service_host

    def pooler_probe_endpoint(self) -> str:
        # Сервис StackGres уже указывает на primary, и pgbouncer — sidecar
        # этого же пода. Pod IP здесь брать нельзя: при перекатке пода он
        # меняется, а DNS-имя сервиса остаётся стабильным.
        return self.pgbouncer_host()

    def pooler_mode(self) -> str | None:
        try:
            config = self.kubectl.get("sgpoolingconfig", "stackgres")
        except KubectlError:
            return None
        spec = config.raw.get("spec") or {}
        pgbouncer = spec.get("pgBouncer") or {}
        ini = pgbouncer.get("pgbouncer.ini") or {}
        section = ini.get("pgbouncer") or {}
        return section.get("pool_mode")

    def set_pool_mode(self, mode: str) -> None:
        self.kubectl.run(
            [
                "patch",
                "sgpoolingconfig",
                "stackgres",
                "--type=merge",
                "-p",
                json.dumps(
                    {
                        "spec": {
                            "pgBouncer": {
                                "pgbouncer.ini": {"pgbouncer": {"pool_mode": mode}}
                            }
                        }
                    }
                ),
            ],
            namespace=self.config.namespace,
        )
        self._requested_pool_mode = mode

    def set_storage_size(self, size: str) -> None:
        self.kubectl.run(
            [
                "patch",
                "sgcluster",
                "stackgres",
                "--type=merge",
                "-p",
                json.dumps(
                    {"spec": {"pods": {"persistentVolume": {"size": size}}}}
                ),
            ],
            namespace=self.config.namespace,
        )

    def pooler_pool_size(self) -> str | None:
        try:
            config = self.kubectl.get("sgpoolingconfig", "stackgres")
        except KubectlError:
            return None
        spec = config.raw.get("spec") or {}
        pgbouncer = spec.get("pgBouncer") or {}
        ini = pgbouncer.get("pgbouncer.ini") or {}
        section = ini.get("pgbouncer") or {}
        value = section.get("default_pool_size")
        return str(value) if value is not None else None

    def pooler_query_wait_timeout(self) -> str:
        try:
            config = self.kubectl.get("sgpoolingconfig", "stackgres")
        except KubectlError:
            return "120 (default)"
        spec = config.raw.get("spec") or {}
        pgbouncer = spec.get("pgBouncer") or {}
        ini = pgbouncer.get("pgbouncer.ini") or {}
        section = ini.get("pgbouncer") or {}
        value = section.get("query_wait_timeout")
        return str(value) if value is not None else "120 (default)"

    def set_pooler_pool_size(self, size: int) -> None:
        self.kubectl.run(
            [
                "patch",
                "sgpoolingconfig",
                "stackgres",
                "--type=merge",
                "-p",
                json.dumps(
                    {
                        "spec": {
                            "pgBouncer": {
                                "pgbouncer.ini": {
                                    "pgbouncer": {
                                        "default_pool_size": str(size)
                                    }
                                }
                            }
                        }
                    }
                ),
            ],
            namespace=self.config.namespace,
        )
        self._requested_pool_size = size

    def restart_pooler(self, *, timeout: float | None = None) -> None:
        # Пулер — sidecar в подах с данными. Менеджер StackGres сам
        # перекатывает поды после правки SGPoolingConfig, а StatefulSet
        # использует OnDelete: `kubectl rollout status` для него не работает.
        # Поэтому ждём, пока в pgbouncer.ini каждого пода появится режим.
        timeout = timeout or 900
        mode = getattr(self, "_requested_pool_mode", None)
        pool_size = getattr(self, "_requested_pool_size", None)
        if mode or pool_size:
            def applied() -> bool:
                pods = self.data_pods()
                if not pods:
                    return False
                pattern = "^pool_mode|^default_pool_size"
                for pod in pods:
                    try:
                        output = self.kubectl.exec(
                            pod,
                            ["grep", "-E", pattern, "/etc/pgbouncer/pgbouncer.ini"],
                            container="pgbouncer",
                            timeout=20,
                            check=False,
                        )
                    except (KubectlError, TimeoutError):
                        return False
                    if mode and f"pool_mode = {mode}" not in output:
                        return False
                    if pool_size and f"default_pool_size = {pool_size}" not in output:
                        return False
                return True

            self.kubectl.wait_for(
                applied,
                timeout=timeout,
                interval=5,
                description=f"pgbouncer в подах StackGres перешёл в {mode}",
            )
            # Менеджер может перекатить под уже после того, как в файле
            # появился новый режим. Даём перекатке закончиться, иначе
            # следующий клиент попадёт в перезапускаемый под и проверка
            # утечки состояния даст ложный отрицательный результат.
            time.sleep(20)
        self.wait_ready(timeout=timeout)

    def wait_ready(self, timeout: float | None = None) -> None:
        # Базовый wait_ready ждёт Deployment пулера по имени хоста. У StackGres
        # пулер — sidecar, отдельного Deployment нет, поэтому проверяем только
        # готовность подов данных и потоковую репликацию.
        # Три пода по шесть контейнеров с Patroni поднимаются дольше
        # десяти минут, поэтому базового лимита 600с не хватает.
        timeout = timeout or max(self.config.ready_timeout, 1200)

        def ready() -> bool:
            pods = {pod.name: pod for pod in self.kubectl.pods()}
            for name in self.data_pods():
                pod = pods.get(name)
                if pod is None or not self.kubectl.pod_is_ready(pod):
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
            ready,
            timeout=timeout,
            interval=3,
            description=f"{self.name}: кластер готов",
        )
