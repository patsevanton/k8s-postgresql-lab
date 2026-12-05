"""Percona Operator for PostgreSQL 3.1.1: PGO-форк, Patroni, pgBouncer."""

from __future__ import annotations

from lab.cluster import KubectlError
from lab.config import Config
from variants.base import Variant


class Percona(Variant):
    name = "postgres-percona"
    family = "operator"
    chart = "pg-operator 3.1.1"
    image = "docker.io/percona/percona-distribution-postgresql:18.7.1-2"
    mode = "managed cluster, Patroni + pgBouncer"
    user = "lab"
    database = "lab"
    superuser = "postgres"
    container = "database"
    sslmode = "require"
    expected_replicas = 2
    auto_failover = True
    durable = False
    service_name = "postgres-percona-primary"
    password_secret = "postgres-percona-pguser-lab"
    password_key = "password"

    def __init__(self, kubectl, config: Config):
        super().__init__(kubectl, config)

    def data_pods(self) -> list[str]:
        pods = self.kubectl.pods(
            selector="postgres-operator.crunchydata.com/cluster=postgres-percona,"
            "postgres-operator.crunchydata.com/data=postgres"
        )
        return sorted(pod.name for pod in pods)

    def primary_pod(self) -> str:
        pods = self.kubectl.pods(
            selector="postgres-operator.crunchydata.com/cluster=postgres-percona,"
            "postgres-operator.crunchydata.com/role=primary"
        )
        if len(pods) != 1:
            raise KubectlError(
                ["get", "pods", "-l", "role=primary"], 1,
                f"ожидался один primary, найдено {len(pods)}",
            )
        return pods[0].name

    def install(self) -> None:
        self.helm_repo_add("percona", "https://percona.github.io/percona-helm-charts/")
        self.helm_upgrade(
            "pg-operator",
            "percona/pg-operator",
            version="3.1.1",
            namespace="percona",
            create_namespace=True,
            values=("helm/postgres-percona/values.yaml",),
        )
        self.kubectl.run(
            ["rollout", "status", "deployment/pg-operator",
             "-n", "percona", "--timeout=300s"],
            timeout=330,
        )
        self.wait_crd("perconapgclusters.pgv2.percona.com")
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
            "perconapgcluster.pgv2.percona.com/postgres-percona",
            "postgrescluster.upstream.pgv2.percona.com/postgres-percona",
        ):
            self.kubectl.run(
                ["delete", resource, "--ignore-not-found", "--wait=false"],
                check=False,
                timeout=30,
            )
            if self.kubectl.run(["get", resource], check=False, timeout=30).returncode == 0:
                self.kubectl.run(
                    ["patch", resource, "--type=merge",
                     "-p", '{"metadata":{"finalizers":null}}'],
                    check=False,
                    timeout=60,
                )

    def pgbouncer_host(self) -> str:
        return f"postgres-percona-pgbouncer.{self.config.namespace}.svc.cluster.local"
