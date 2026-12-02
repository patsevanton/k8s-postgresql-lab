"""Bugs5382 helm-postgres-ha: три члена, Lease и автоfailover, PgBouncer."""

from __future__ import annotations

from lab.cluster import KubectlError
from lab.config import Config
from variants.base import Variant


class PostgresHA(Variant):
    name = "postgres-ha"
    family = "helm"
    chart = "bugs5382/postgres-ha 1.0.3"
    image = "postgres:18.7-bookworm"
    mode = "managed cluster, agent + Lease"
    user = "lab"
    database = "lab"
    superuser = "postgres"
    container = "postgres"
    sslmode = "require"
    expected_replicas = 2
    auto_failover = True
    durable = True
    service_name = "postgres-ha-primary"
    password_secret = "postgres-ha-role-lab"
    password_key = "password"

    def __init__(self, kubectl, config: Config):
        super().__init__(kubectl, config)

    def data_pods(self) -> list[str]:
        pods = self.kubectl.pods(
            selector="app.kubernetes.io/name=postgres-ha,app.kubernetes.io/instance=postgres-ha"
        )
        return sorted(pod.name for pod in pods)

    def primary_pod(self) -> str:
        lease = self.kubectl.get("lease", "postgres-ha")
        holder = (lease.raw.get("spec") or {}).get("holderIdentity") or ""
        if not holder:
            raise KubectlError(["get", "lease", "postgres-ha"], 1, "Lease без holderIdentity")
        return holder

    def install(self) -> None:
        self.helm_repo_add("jetstack", "https://charts.jetstack.io")
        self.helm_upgrade(
            "cert-manager",
            "jetstack/cert-manager",
            version="v1.21.3",
            namespace="cert-manager",
            create_namespace=True,
            values=(),
            sets=("crds.enabled=true",),
        )
        self.kubectl.run(
            ["rollout", "status", "deployment/cert-manager-webhook",
             "-n", "cert-manager", "--timeout=300s"],
            timeout=330,
        )
        self.kubectl.run(
            ["rollout", "status", "deployment/cert-manager",
             "-n", "cert-manager", "--timeout=300s"],
            timeout=330,
        )
        self.helm_upgrade(
            "postgres-ha",
            "oci://ghcr.io/bugs5382/charts/postgres-ha",
            version="1.0.3",
            values=("helm/postgres-ha/values.yaml",),
        )

    def uninstall(self) -> None:
        self.helm_uninstall("postgres-ha")
        self.helm_uninstall("cert-manager", namespace="cert-manager")

    def pgbouncer_host(self) -> str:
        return f"postgres-ha-pgbouncer.{self.config.namespace}.svc.cluster.local"

    def switchover(self) -> None:
        pod = self.primary_pod()
        self.kubectl.exec(pod, ["/pgha/bin/pgha", "switchover", "--to", "any"], timeout=120)

    def wait_crd(self, name, timeout=180):
        # cert-manager CRD нужен чарту до установки.
        super().wait_crd(name, timeout)
