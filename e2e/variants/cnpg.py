"""CloudNativePG 1.30.2: оператор, CR и сервисы -rw/-ro/-r."""

from __future__ import annotations

from lab.cluster import KubectlError
from variants.base import Variant


class CloudNativePG(Variant):
    name = "postgres-cnpg"
    family = "operator"
    chart = "cloudnative-pg 0.29.2 (operator 1.30.2)"
    image = "ghcr.io/cloudnative-pg/postgresql:18.7-system-trixie"
    mode = "managed cluster, operator promotion"
    user = "lab"
    database = "lab"
    superuser = "postgres"
    container = "postgres"
    sslmode = "require"
    expected_replicas = 2
    auto_failover = True
    durable = False
    service_name = "postgres-cnpg-rw"
    password_secret = "postgres-cnpg-lab"
    password_key = "password"

    def data_pods(self) -> list[str]:
        pods = self.kubectl.pods(selector="cnpg.io/cluster=postgres-cnpg")
        # initdb/join Job-поды несут те же cluster-метки; настоящие instance
        # отличаются podRole=instance.
        return sorted(
            pod.name
            for pod in pods
            if (pod.labels or {}).get("cnpg.io/podRole") == "instance"
        )

    def primary_pod(self) -> str:
        cluster = self.kubectl.get("cluster", "postgres-cnpg")
        primary = (cluster.raw.get("status") or {}).get("currentPrimary") or ""
        if not primary:
            raise KubectlError(["get", "cluster", "postgres-cnpg"], 1, "status.currentPrimary пуст")
        return primary

    def install(self) -> None:
        self.helm_repo_add("cnpg", "https://cloudnative-pg.github.io/charts")
        self.helm_upgrade(
            "cnpg",
            "cnpg/cloudnative-pg",
            version="0.29.2",
            namespace="cnpg-system",
            create_namespace=True,
            values=("helm/postgres-cnpg/values.yaml",),
        )
        self.kubectl.run(
            ["rollout", "status", "deployment/cnpg-cloudnative-pg",
             "-n", "cnpg-system", "--timeout=300s"],
            timeout=330,
        )
        self.wait_crd("clusters.postgresql.cnpg.io")
        # Pooler — отдельный CRD. Ждём его отдельно: CRD clusters появляется
        # раньше, и apply пулера может обогнать регистрацию poolers
        # в discovery и упасть с "no matches for kind Pooler".
        self.wait_crd("poolers.postgresql.cnpg.io")
        # Bootstrap-секрет CNPG требует оба ключа: username и password.
        import secrets

        try:
            self.kubectl.secret_value("postgres-cnpg-lab", "username")
        except KubectlError:
            self.kubectl.apply_secret(
                "postgres-cnpg-lab",
                {
                    "username": "lab",
                    "password": secrets.token_urlsafe(24),
                },
            )
        self.apply_file("operators/cnpg/postgres-cluster.yaml")
        self.apply_file("operators/cnpg/pooler.yaml")

    def uninstall(self) -> None:
        # Пулер — отдельный CR: удаление кластера его не убирает.
        self.kubectl.run(
            ["delete", "-f", str(self.repo_path("operators/cnpg/pooler.yaml")),
             "--ignore-not-found", "--timeout=300s"],
            check=False,
            timeout=330,
        )
        self.kubectl.run(
            ["delete", "-f", str(self.repo_path("operators/cnpg/postgres-cluster.yaml")),
             "--ignore-not-found", "--timeout=300s"],
            check=False,
            timeout=330,
        )
        self.helm_uninstall("cnpg", namespace="cnpg-system")

    def pgbouncer_host(self) -> str:
        return f"postgres-cnpg-pooler.{self.config.namespace}.svc.cluster.local"
