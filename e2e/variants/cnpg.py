"""CloudNativePG 1.31.0: оператор, CR и сервисы -rw/-ro/-r."""

from __future__ import annotations

import json

from lab.cluster import KubectlError

from variants.base import Variant


class CloudNativePG(Variant):
    name = "cnpg"
    family = "operator"
    chart = "cloudnative-pg 0.30.0 (operator 1.31.0)"
    image = "ghcr.io/cloudnative-pg/postgresql:18.7-system-trixie"
    mode = "managed cluster, operator promotion"
    user = "lab"
    database = "lab"
    superuser = "postgres"
    container = "postgres"
    sslmode = "require"
    expected_replicas = 2
    auto_failover = True
    service_name = "cnpg-rw"
    password_secret = "cnpg-lab"
    password_key = "password"

    def data_pods(self) -> list[str]:
        pods = self.kubectl.pods(selector="cnpg.io/cluster=cnpg")
        # initdb/join Job-поды несут те же cluster-метки; настоящие instance
        # отличаются podRole=instance.
        return sorted(
            pod.name
            for pod in pods
            if (pod.labels or {}).get("cnpg.io/podRole") == "instance"
        )

    def primary_pod(self) -> str:
        cluster = self.kubectl.get("cluster", "cnpg")
        primary = (cluster.raw.get("status") or {}).get("currentPrimary") or ""
        if not primary:
            raise KubectlError(["get", "cluster", "cnpg"], 1, "status.currentPrimary пуст")
        return primary

    def install_operator(self) -> None:
        self.helm_repo_add("cnpg", "https://cloudnative-pg.github.io/charts")
        self.helm_upgrade(
            "cnpg",
            "cnpg/cloudnative-pg",
            version="0.30.0",
            namespace="cnpg-system",
            create_namespace=True,
            values=("helm/cnpg/values.yaml",),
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

    def install_cluster(self) -> None:
        # Bootstrap-секрет CNPG требует оба ключа: username и password.
        # Секрет живёт в namespace копии, у каждой копии он свой.
        import secrets

        try:
            self.kubectl.secret_value("cnpg-lab", "username")
        except KubectlError:
            self.kubectl.apply_secret(
                "cnpg-lab",
                {
                    "username": "lab",
                    "password": secrets.token_urlsafe(24),
                },
            )
        self.apply_file("operators/cnpg/postgres-cluster.yaml")
        self.apply_file("operators/cnpg/pooler.yaml")
        self.apply_file("operators/cnpg/poddisruptionbudget-pooler.yaml")

    def uninstall(self) -> None:
        # Пулер — отдельный CR: удаление кластера его не убирает. PDB пулера
        # удаляем первым, иначе его селектор остаётся без подов.
        self.delete_file("operators/cnpg/poddisruptionbudget-pooler.yaml")
        self.delete_file("operators/cnpg/pooler.yaml")
        self.delete_file("operators/cnpg/postgres-cluster.yaml")
        self.helm_uninstall("cnpg", namespace="cnpg-system")

    def pgbouncer_host(self) -> str:
        return f"cnpg-pooler.{self.config.namespace}.svc.cluster.local"

    def pooler_mode(self) -> str | None:
        try:
            pooler = self.kubectl.get("pooler", "cnpg-pooler")
        except KubectlError:
            return None
        pgbouncer = (pooler.raw.get("spec") or {}).get("pgbouncer") or {}
        return pgbouncer.get("poolMode")

    def set_pool_mode(self, mode: str) -> None:
        self.kubectl.run(
            [
                "patch",
                "pooler",
                "cnpg-pooler",
                "--type=merge",
                "-p",
                json.dumps({"spec": {"pgbouncer": {"poolMode": mode}}}),
            ],
            namespace=self.config.namespace,
        )

    def set_storage_size(self, size: str) -> None:
        self.kubectl.run(
            [
                "patch",
                "cluster",
                "cnpg",
                "--type=merge",
                "-p",
                json.dumps({"spec": {"storage": {"size": size}}}),
            ],
            namespace=self.config.namespace,
        )

    def pooler_pool_size(self) -> str | None:
        try:
            pooler = self.kubectl.get("pooler", "cnpg-pooler")
        except KubectlError:
            return None
        pgbouncer = (pooler.raw.get("spec") or {}).get("pgbouncer") or {}
        parameters = pgbouncer.get("parameters") or {}
        value = parameters.get("default_pool_size")
        return str(value) if value is not None else None

    def pooler_query_wait_timeout(self) -> str:
        try:
            pooler = self.kubectl.get("pooler", "cnpg-pooler")
        except KubectlError:
            return "120 (default)"
        pgbouncer = (pooler.raw.get("spec") or {}).get("pgbouncer") or {}
        parameters = pgbouncer.get("parameters") or {}
        value = parameters.get("query_wait_timeout")
        return str(value) if value is not None else "120 (default)"

    def set_pooler_pool_size(self, size: int) -> None:
        self.kubectl.run(
            [
                "patch",
                "pooler",
                "cnpg-pooler",
                "--type=merge",
                "-p",
                json.dumps(
                    {
                        "spec": {
                            "pgbouncer": {
                                "parameters": {"default_pool_size": str(size)}
                            }
                        }
                    }
                ),
            ],
            namespace=self.config.namespace,
        )

    def restart_pooler(self, *, timeout: float | None = None) -> None:
        # Пулер раскидан по зонам строгим spread с maxSkew 1 и
        # DoNotSchedule. Rolling update создаёт новый под в зоне, где уже
        # стоит старый, и он не планируется, пока не уйдёт старый; деплой
        # встаёт на несколько минут. Удаление подов сразу освобождает зоны,
        # и новые поды поднимаются по одному в каждой.
        timeout = timeout or 300
        self.kubectl.run(
            ["delete", "pod", "-l", "cnpg.io/poolerName=cnpg-pooler",
             "--ignore-not-found", "--timeout=180s"],
            timeout=200,
            namespace=self.config.namespace,
        )
        self.kubectl.run(
            ["rollout", "status", "deployment/cnpg-pooler", f"--timeout={int(timeout)}s"],
            timeout=timeout + 30,
            namespace=self.config.namespace,
        )
