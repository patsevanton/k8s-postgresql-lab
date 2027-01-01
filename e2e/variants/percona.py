"""Percona Operator for PostgreSQL 3.1.1: PGO-форк, Patroni, pgBouncer."""

from __future__ import annotations

import json

from lab.cluster import KubectlError
from lab.config import Config

from variants.base import Variant


class Percona(Variant):
    name = "percona"
    family = "operator"
    chart = "pg-operator 3.1.1"
    image = "docker.io/percona/percona-distribution-postgresql:18.7.1-3"
    mode = "managed cluster, Patroni + pgBouncer"
    user = "lab"
    database = "lab"
    superuser = "postgres"
    container = "database"
    sslmode = "require"
    expected_replicas = 2
    auto_failover = True
    service_name = "percona-primary"
    password_secret = "percona-pguser-lab"
    password_key = "password"

    def __init__(self, kubectl, config: Config):
        super().__init__(kubectl, config)

    def data_pods(self) -> list[str]:
        pods = self.kubectl.pods(
            selector="postgres-operator.crunchydata.com/cluster=percona,"
            "postgres-operator.crunchydata.com/data=postgres"
        )
        return sorted(pod.name for pod in pods)

    def primary_pod(self) -> str:
        pods = self.kubectl.pods(
            selector="postgres-operator.crunchydata.com/cluster=percona,"
            "postgres-operator.crunchydata.com/role=primary"
        )
        if len(pods) != 1:
            raise KubectlError(
                ["get", "pods", "-l", "role=primary"], 1,
                f"ожидался один primary, найдено {len(pods)}",
            )
        return pods[0].name

    def install_operator(self) -> None:
        self.helm_repo_add("percona", "https://percona.github.io/percona-helm-charts/")
        self.helm_upgrade(
            "pg-operator",
            "percona/pg-operator",
            version="3.1.1",
            namespace="percona",
            create_namespace=True,
            values=("helm/percona/values.yaml",),
        )
        self.kubectl.run(
            ["rollout", "status", "deployment/pg-operator",
             "-n", "percona", "--timeout=300s"],
            timeout=330,
        )
        self.wait_crd("perconapgclusters.pgv2.percona.com")

    def install_cluster(self) -> None:
        self.apply_file("operators/percona/postgres-cluster.yaml")

    def uninstall(self) -> None:
        # Оператор снимаем первым. Пока он жив, он возвращает финализатор
        # upstream PostgresCluster обратно, и patch финализатора не держится.
        self.helm_uninstall("pg-operator", namespace="percona")
        # PGO заводит поверх PerconaPGCluster ещё и upstream PostgresCluster с
        # финализатором. Без оператора удаление такого CR зависает, а
        # namespace навсегда остаётся в Terminating. Ставим удаление без
        # ожидания и сразу снимаем финализатор.
        for resource in (
            "perconapgcluster.pgv2.percona.com/percona",
            "postgrescluster.upstream.pgv2.percona.com/percona",
        ):
            self.kubectl.run(
                ["delete", resource, "--ignore-not-found", "--wait=false"],
                namespace=self.kubectl.namespace,
                check=False,
                timeout=30,
            )
            if self.kubectl.run(
                ["get", resource], namespace=self.kubectl.namespace, check=False, timeout=30
            ).returncode == 0:
                self.kubectl.run(
                    ["patch", resource, "--type=merge",
                     "-p", '{"metadata":{"finalizers":null}}'],
                    namespace=self.kubectl.namespace,
                    check=False,
                    timeout=60,
                )

    def pgbouncer_host(self) -> str:
        return f"percona-pgbouncer.{self.config.namespace}.svc.cluster.local"

    def pooler_mode(self) -> str | None:
        # PGO не выносит pool_mode в отдельное поле: значение лежит в
        # config.global и уходит в pgbouncer.ini как есть. Если ключа нет,
        # действует дефолт PgBouncer — session.
        try:
            cluster = self.kubectl.get("perconapgcluster", "percona")
        except KubectlError:
            return None
        proxy = (cluster.raw.get("spec") or {}).get("proxy") or {}
        pgbouncer = proxy.get("pgBouncer") or {}
        config = pgbouncer.get("config") or {}
        global_config = config.get("global") or {}
        return global_config.get("pool_mode") or "session"

    def set_pool_mode(self, mode: str) -> None:
        self.kubectl.run(
            [
                "patch",
                "perconapgcluster",
                "percona",
                "--type=merge",
                "-p",
                json.dumps(
                    {
                        "spec": {
                            "proxy": {
                                "pgBouncer": {
                                    "config": {"global": {"pool_mode": mode}}
                                }
                            }
                        }
                    }
                ),
            ],
            namespace=self.config.namespace,
        )

    def set_storage_size(self, size: str) -> None:
        self.kubectl.run(
            [
                "patch",
                "perconapgcluster",
                "percona",
                "--type=json",
                "-p",
                json.dumps(
                    [
                        {
                            "op": "replace",
                            "path": (
                                "/spec/instances/0/dataVolumeClaimSpec/"
                                "resources/requests/storage"
                            ),
                            "value": size,
                        }
                    ]
                ),
            ],
            namespace=self.config.namespace,
        )

    def pooler_pool_size(self) -> str | None:
        try:
            cluster = self.kubectl.get("perconapgcluster", "percona")
        except KubectlError:
            return None
        proxy = (cluster.raw.get("spec") or {}).get("proxy") or {}
        pgbouncer = proxy.get("pgBouncer") or {}
        config = pgbouncer.get("config") or {}
        global_config = config.get("global") or {}
        value = global_config.get("default_pool_size")
        return str(value) if value is not None else None

    def pooler_query_wait_timeout(self) -> str:
        try:
            cluster = self.kubectl.get("perconapgcluster", "percona")
        except KubectlError:
            return "120 (default)"
        proxy = (cluster.raw.get("spec") or {}).get("proxy") or {}
        pgbouncer = proxy.get("pgBouncer") or {}
        config = pgbouncer.get("config") or {}
        global_config = config.get("global") or {}
        value = global_config.get("query_wait_timeout")
        return str(value) if value is not None else "120 (default)"

    def set_pooler_pool_size(self, size: int) -> None:
        self.kubectl.run(
            [
                "patch",
                "perconapgcluster",
                "percona",
                "--type=merge",
                "-p",
                json.dumps(
                    {
                        "spec": {
                            "proxy": {
                                "pgBouncer": {
                                    "config": {
                                        "global": {
                                            "default_pool_size": str(size)
                                        }
                                    }
                                }
                            }
                        }
                    }
                ),
            ],
            namespace=self.config.namespace,
        )

    def restart_pooler(self, *, timeout: float | None = None) -> None:
        # У PgBouncer обязательная anti-affinity по зоне (не больше одного
        # пода на зону) и maxUnavailable: 0. Rolling update создаёт четвертый
        # под, которому нет зоны, и встаёт навсегда; PGO возвращает
        # maxUnavailable обратно в 0, поэтому патчить стратегию бесполезно.
        # Удаление Deployment освобождает все зоны, а PGO создаёт его заново.
        timeout = timeout or 300
        self.kubectl.run(
            [
                "delete",
                "deployment",
                "percona-pgbouncer",
                "--ignore-not-found",
                "--timeout=120s",
            ],
            timeout=140,
            namespace=self.config.namespace,
        )

        def recreated() -> bool:
            try:
                self.kubectl.get("deployment", "percona-pgbouncer")
            except KubectlError:
                return False
            return True

        self.kubectl.wait_for(
            recreated,
            timeout=120,
            interval=2,
            description="PGO пересоздал deployment percona-pgbouncer",
        )
        self.kubectl.run(
            [
                "rollout",
                "status",
                "deployment/percona-pgbouncer",
                f"--timeout={int(timeout)}s",
            ],
            timeout=timeout + 30,
            namespace=self.config.namespace,
        )
