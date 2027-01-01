"""Zalando Postgres Operator 2.0.3: Spilo + Patroni."""

from __future__ import annotations

import json

from lab.cluster import KubectlError

from variants.base import Variant


class Zalando(Variant):
    name = "zalando"
    family = "operator"
    chart = "postgres-operator 2.0.3"
    image = "ghcr.io/zalando/spilo-18:4.1-p2"
    mode = "managed cluster, Patroni"
    user = "lab"
    database = "lab"
    superuser = "postgres"
    container = "postgres"
    sslmode = "require"
    expected_replicas = 2
    auto_failover = True
    durable = True
    service_name = "zalando"
    password_secret = "lab.zalando.credentials.postgresql.acid.zalan.do"
    password_key = "password"

    def data_pods(self) -> list[str]:
        pods = self.kubectl.pods(selector="application=spilo,cluster-name=zalando")
        return sorted(pod.name for pod in pods)

    def primary_pod(self) -> str:
        pods = self.kubectl.pods(selector="application=spilo,cluster-name=zalando,spilo-role=master")
        if len(pods) != 1:
            raise KubectlError(
                ["get", "pods", "-l", "spilo-role=master"], 1,
                f"ожидался один master, найдено {len(pods)}",
            )
        return pods[0].name

    def install_operator(self) -> None:
        self.helm_repo_add(
            "postgres-operator-charts",
            "https://opensource.zalando.com/postgres-operator/charts/postgres-operator",
        )
        self.helm_upgrade(
            "postgres-operator",
            "postgres-operator-charts/postgres-operator",
            version="2.0.3",
            namespace="postgres-operator",
            create_namespace=True,
            values=("helm/zalando/values.yaml",),
        )
        self.kubectl.run(
            ["rollout", "status", "deployment/postgres-operator",
             "-n", "postgres-operator", "--timeout=300s"],
            timeout=330,
        )
        self.wait_crd("postgresqls.acid.zalan.do")

    def install_cluster(self) -> None:
        self.apply_file("operators/zalando/postgres-cluster.yaml")
        self.apply_file("operators/zalando/poddisruptionbudget-pooler.yaml")

    def uninstall(self) -> None:
        self.delete_file("operators/zalando/poddisruptionbudget-pooler.yaml")
        self.delete_file("operators/zalando/postgres-cluster.yaml")
        self.helm_uninstall("postgres-operator", namespace="postgres-operator")

    def pgbouncer_host(self) -> str:
        return f"zalando-pooler.{self.config.namespace}.svc.cluster.local"

    def pooler_mode(self) -> str | None:
        try:
            cluster = self.kubectl.get("postgresql", "zalando")
        except KubectlError:
            return None
        pooler = (cluster.raw.get("spec") or {}).get("connectionPooler") or {}
        return pooler.get("mode")

    def set_pool_mode(self, mode: str) -> None:
        self.kubectl.run(
            [
                "patch",
                "postgresql",
                "zalando",
                "--type=merge",
                "-p",
                json.dumps({"spec": {"connectionPooler": {"mode": mode}}}),
            ],
            namespace=self.config.namespace,
        )

    def set_storage_size(self, size: str) -> None:
        self.kubectl.run(
            [
                "patch",
                "postgresql",
                "zalando",
                "--type=merge",
                "-p",
                json.dumps({"spec": {"volume": {"size": size}}}),
            ],
            namespace=self.config.namespace,
        )

    def _pooler_instances(self, pooler: dict, cluster: dict) -> int:
        value = (
            pooler.get("numberOfInstances")
            or ((cluster.get("spec") or {}).get("numberOfInstances"))
            or 3
        )
        return int(value)

    def pooler_pool_size(self) -> str | None:
        try:
            cluster = self.kubectl.get("postgresql", "zalando")
        except KubectlError:
            return None
        spec = cluster.raw.get("spec") or {}
        pooler = spec.get("connectionPooler") or {}
        max_db = pooler.get("maxDBConnections")
        if max_db is None:
            return None
        # Оператор делит maxDBConnections на число подов пулера и берёт
        # половину: 540 / 3 / 2 = 90 серверных соединений на под.
        return str(int(max_db) // (self._pooler_instances(pooler, cluster.raw) * 2))

    def set_pooler_pool_size(self, size: int) -> None:
        try:
            cluster = self.kubectl.get("postgresql", "zalando")
        except KubectlError as exc:
            raise NotImplementedError(f"zalando: нет CR postgresql: {exc}") from exc
        spec = cluster.raw.get("spec") or {}
        pooler = spec.get("connectionPooler") or {}
        instances = self._pooler_instances(pooler, cluster.raw)
        max_db = size * instances * 2
        self.kubectl.run(
            [
                "patch",
                "postgresql",
                "zalando",
                "--type=merge",
                "-p",
                json.dumps(
                    {
                        "spec": {
                            "connectionPooler": {
                                "maxDBConnections": max_db,
                            }
                        }
                    }
                ),
            ],
            namespace=self.config.namespace,
        )

    def restart_pooler(self, *, timeout: float | None = None) -> None:
        timeout = timeout or 300
        self.kubectl.run(
            [
                "rollout",
                "restart",
                "deployment/zalando-pooler",
            ],
            timeout=120,
            namespace=self.config.namespace,
        )
        self.kubectl.run(
            ["rollout", "status", "deployment/zalando-pooler", f"--timeout={int(timeout)}s"],
            timeout=timeout + 30,
            namespace=self.config.namespace,
        )
