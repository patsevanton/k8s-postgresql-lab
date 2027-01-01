"""Жизненный цикл эфемерного стенда: terraform, yc, уборка дисков."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lab.config import REPO_ROOT

TERRAFORM_DIR = REPO_ROOT / "terraform"


class StandError(RuntimeError):
    pass


def assert_owned(cluster_name: str, suffix: str = "-e2e") -> None:
    """Разрушительные сценарии запускаются только на стенде, который наш.

    Имя кластера задаёт человек в terraform.tfvars; суффикс -e2e — обещание,
    что стенд одноразовый. Без него прогон отказывается стартовать, чтобы
    случайно не уронить чужой кластер.
    """

    if not cluster_name.endswith(suffix):
        raise StandError(
            f"кластер {cluster_name!r} не заканчивается на {suffix!r}: "
            "разрушительные сценарии разрешены только на одноразовом стенде"
        )


def assert_e2e_context(
    kubeconfig: str | None = None, suffix: str = "-e2e"
) -> str:
    """Текущий context kubectl должен быть одноразовым стендом.

    Как require_e2e_context в chaos/run.sh: суффикс -e2e в имени context —
    обещание, что стенд можно ломать. Без него сценарий не стартует.
    """

    command = ["kubectl"]
    if kubeconfig:
        command.extend(["--kubeconfig", kubeconfig])
    command.extend(["config", "current-context"])
    completed = _run(command, check=False)
    context = completed.stdout.strip()
    if completed.returncode != 0 or not context:
        raise StandError(
            "kubectl не видит текущий context: "
            f"{completed.stderr.strip() or completed.stdout.strip() or 'пусто'}"
        )
    if not context.endswith(suffix):
        raise StandError(
            f"context {context!r} не заканчивается на {suffix!r}: "
            "сценарии разрешены только на одноразовом стенде"
        )
    return context


def is_orphan_disk(disk: dict[str, Any]) -> bool:
    """Диск, оставшийся после destroy: нет ВМ и имя из CSI-провижинера."""

    name = disk.get("name") or ""
    instance_ids = disk.get("instance_ids") or disk.get("instanceIds") or []
    return not instance_ids and name.startswith("k8s-csi-")


def _run(
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    input_text: str | None = None,
    timeout: float = 3600,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    try:
        completed = subprocess.run(
            list(command),
            cwd=str(cwd) if cwd else None,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise StandError(f"{' '.join(command)}: timeout {timeout}s") from exc
    if check and completed.returncode != 0:
        raise StandError(
            f"{' '.join(command)} завершился с кодом {completed.returncode}: "
            f"{completed.stderr.strip() or completed.stdout.strip()}"
        )
    return completed


@dataclass
class Stand:
    cluster_name: str = "postgres-lab-e2e"
    terraform_dir: Path = TERRAFORM_DIR
    yc_profile: str | None = None

    def __post_init__(self) -> None:
        self._yc = ["yc"]
        if self.yc_profile:
            self._yc.extend(["--profile", self.yc_profile])

    # -- terraform -------------------------------------------------------

    def create(
        self,
        *,
        node_count: int | None = None,
        node_zones: Sequence[str] | None = None,
    ) -> None:
        assert_owned(self.cluster_name)
        command = [
            "terraform",
            f"-chdir={self.terraform_dir}",
            "apply",
            "-auto-approve",
            f"-var=cluster_name={self.cluster_name}",
        ]
        if node_count is not None:
            command.append(f"-var=node_count={node_count}")
        if node_zones:
            command.append(f"-var=node_zones=[{','.join(node_zones)}]")
        _run(command, timeout=3600)

    def destroy(self) -> None:
        assert_owned(self.cluster_name)
        _run(
            [
                "terraform",
                f"-chdir={self.terraform_dir}",
                "destroy",
                "-auto-approve",
                f"-var=cluster_name={self.cluster_name}",
            ],
            timeout=3600,
        )

    def _terraform_output(self, name: str) -> str:
        completed = _run(
            [
                "terraform",
                f"-chdir={self.terraform_dir}",
                "output",
                "-raw",
                name,
            ],
            check=False,
        )
        return completed.stdout.strip() if completed.returncode == 0 else ""

    def get_credentials(self) -> None:
        cluster_id = _run(
            [
                "terraform",
                f"-chdir={self.terraform_dir}",
                "output",
                "-raw",
                "cluster_id",
            ]
        ).stdout.strip()
        if not cluster_id:
            raise StandError("terraform output cluster_id пуст")
        _run(
            [
                "yc",
                "managed-kubernetes",
                "cluster",
                "get-credentials",
                "--id",
                cluster_id,
                "--external",
                "--force",
            ]
        )

    # -- yc --------------------------------------------------------------

    def cluster_id(self) -> str:
        """ID кластера из terraform: по нему yc находит мастер и node group.

        `yc ... list` без folder-id смотрит только в каталог профиля, а стенд
        живёт в отдельном каталоге из terraform.tfvars. Terraform output
        читается из state и не ходит в облако.
        """

        cluster_id = _run(
            [
                "terraform",
                f"-chdir={self.terraform_dir}",
                "output",
                "-raw",
                "cluster_id",
            ]
        ).stdout.strip()
        if not cluster_id:
            raise StandError("terraform output cluster_id пуст")
        return cluster_id

    def cluster_info(self) -> dict[str, Any]:
        raw = _run(
            [
                *self._yc,
                "managed-kubernetes",
                "cluster",
                "get",
                "--id",
                self.cluster_id(),
                "--format",
                "json",
            ]
        ).stdout
        return json.loads(raw)

    def master_zone(self) -> str:
        master = (self.cluster_info().get("master") or {})
        # CLI отдаёт zonal_master.zone_id, terraform-провайдер — zonal.zone.
        for key in ("zonal_master", "zonal"):
            zonal = master.get(key) or {}
            zone = zonal.get("zone_id") or zonal.get("zone")
            if zone:
                return str(zone).strip()
        return ""

    def node_group(self) -> dict[str, Any]:
        info = self.cluster_info()
        folder_id = info.get("folder_id") or ""
        # `yc ... node-group list` смотрит только в каталог профиля, а стенд
        # живёт в каталоге из terraform.tfvars, поэтому folder-id задаём явно.
        command = [*self._yc]
        if folder_id:
            command.extend(["--folder-id", folder_id])
        command.extend(
            ["managed-kubernetes", "node-group", "list", "--format", "json"]
        )
        groups = json.loads(_run(command).stdout)
        if not groups:
            raise StandError(f"у кластера {self.cluster_name} нет node group")
        for group in groups:
            if group.get("cluster_id") == info.get("id"):
                return group
        return groups[0]

    def node_group_id(self) -> str:
        return self.node_group().get("id") or ""

    def set_auto_repair(self, enabled: bool, *, timeout: float = 180) -> None:
        """auto_repair пересоздаёт сломанный узел: на время отказа зоны его мало.

        Остановленную ВМ Managed Kubernetes поднимает и сам — это поведение
        instance group, а не maintenance policy; сценарий дополнительно
        выключает auto_repair, чтобы после долгого отказа узел не
        пересоздавался. После update политика появляется в list не сразу,
        поэтому значение проверяется опросом.
        """

        import time

        flag = "--auto-repair" if enabled else "--auto-repair=false"
        _run(
            [
                *self._yc,
                "managed-kubernetes",
                "node-group",
                "update",
                "--id",
                self.node_group_id(),
                flag,
            ],
            timeout=900,
        )
        deadline = time.monotonic() + timeout
        group_id = self.node_group_id()
        while True:
            policy = self.node_group().get("maintenance_policy") or {}
            if bool(policy.get("auto_repair")) == enabled:
                return
            if time.monotonic() >= deadline:
                raise StandError(
                    f"auto_repair группы {group_id} не переключился в {enabled} "
                    f"за {timeout:.0f}с"
                )
            time.sleep(5)

    def node_stop(self, instance_id: str, *, wait: bool = True) -> None:
        command = [*self._yc, "compute", "instance", "stop", "--id", instance_id]
        if not wait:
            command.append("--async")
        _run(command, timeout=600)

    def node_start(self, instance_id: str) -> None:
        """Поднять ВМ, если платформа не сделала это сама.

        Managed Kubernetes сам возвращает остановленный узел через несколько
        десятков секунд, поэтому `start` для уже запущенной ВМ — не ошибка.
        """

        status = self.node_status(instance_id)
        if status in {"RUNNING", "STARTING"}:
            return
        if status == "STOPPING":
            self.wait_node_status(instance_id, "STOPPED", timeout=300)
        _run([*self._yc, "compute", "instance", "start", "--id", instance_id], timeout=600)

    def node_status(self, instance_id: str) -> str:
        raw = _run(
            [*self._yc, "compute", "instance", "get", "--id", instance_id, "--format", "json"]
        ).stdout
        return (json.loads(raw).get("status") or "").upper()

    def wait_node_status(self, instance_id: str, status: str, timeout: float = 600) -> None:
        import time

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.node_status(instance_id) == status.upper():
                return
            time.sleep(5)
        raise StandError(f"инстанс {instance_id} не перешёл в {status} за {timeout:.0f}с")

    def disks(self, *, folder_id: str | None = None) -> list[dict[str, Any]]:
        folder = folder_id or self._terraform_output("folder_id")
        if not folder:
            raise StandError(
                "не удалось определить folder_id стенда: нужен terraform state "
                "или параметр folder_id"
            )
        raw = _run(
            [
                *self._yc,
                "compute",
                "disk",
                "list",
                "--folder-id",
                folder,
                "--format",
                "json",
            ]
        ).stdout
        return json.loads(raw)

    def cleanup_disks(
        self, *, dry_run: bool = True, folder_id: str | None = None
    ) -> list[str]:
        """Убирает осиротевшие CSI-диски только в каталоге стенда.

        dry_run по умолчанию: удаление чужих дисков в общем каталоге
        необратимо, поэтому сначала показываем список и удаляем только
        явным dry_run=False.
        """

        assert_owned(self.cluster_name)
        removed: list[str] = []
        for disk in self.disks(folder_id=folder_id):
            if not is_orphan_disk(disk):
                continue
            disk_id = disk.get("id") or ""
            if not disk_id:
                continue
            removed.append(disk_id)
            if not dry_run:
                _run([*self._yc, "compute", "disk", "delete", "--id", disk_id], timeout=600)
        return removed

    def cleanup_security_groups(
        self,
        *,
        dry_run: bool = True,
        folder_id: str | None = None,
        network_id: str | None = None,
    ) -> list[str]:
        """Убирает default-sg-* только в сети стенда.

        Terraform такую группу не создаёт и не удаляет, без этого сеть не
        удаляется и destroy висит на зависимостях. Фильтр по сети из
        terraform state не даёт задеть default-sg-* других кластеров в
        каталоге.
        """

        assert_owned(self.cluster_name)
        folder = folder_id or self._terraform_output("folder_id")
        network = network_id or self._terraform_output("vpc_network_id")
        if not folder:
            raise StandError(
                "не удалось определить folder_id стенда: нужен terraform state "
                "или параметр folder_id"
            )
        if not network:
            raise StandError(
                "не удалось определить vpc_network_id стенда: нужен terraform "
                "state или параметр network_id"
            )
        raw = _run(
            [
                *self._yc,
                "vpc",
                "security-group",
                "list",
                "--folder-id",
                folder,
                "--format",
                "json",
            ]
        ).stdout
        removed: list[str] = []
        for group in json.loads(raw):
            if group.get("network_id") != network:
                continue
            name = group.get("name") or ""
            if not name.startswith("default-sg-"):
                continue
            group_id = group.get("id") or ""
            if not group_id:
                continue
            removed.append(group_id)
            if not dry_run:
                _run([*self._yc, "vpc", "security-group", "delete", "--id", group_id], timeout=300)
        return removed
