# Удаление

Команды выполняются из корня репозитория.

```bash
# Сначала пулер CNPG и CR: операторы уберут поды, а PVC удалятся вместе
# с CR (кроме Percona — её PVC остаются, удалите их вручную ниже)
kubectl delete -n postgresql-lab-a -f operators/cnpg/poddisruptionbudget-pooler.yaml
kubectl delete -n postgresql-lab-a -f operators/cnpg/pooler.yaml
kubectl delete -n postgresql-lab-a -f operators/cnpg/postgres-cluster.yaml
kubectl delete -n postgresql-lab-a -f operators/zalando/poddisruptionbudget-pooler.yaml
kubectl delete -n postgresql-lab-a -f operators/zalando/postgres-cluster.yaml
kubectl delete -n postgresql-lab-a -f operators/percona/postgres-cluster.yaml
kubectl delete -n postgresql-lab-a -f operators/stackgres/poddisruptionbudget.yaml
kubectl delete -n postgresql-lab-a -f operators/stackgres/postgres-cluster.yaml
kubectl delete -n postgresql-lab-a -f operators/stackgres/pooling-config.yaml
kubectl delete -n postgresql-lab-a -f operators/stackgres/postgres-config.yaml
kubectl delete -n postgresql-lab-a -f operators/stackgres/instance-profile.yaml
kubectl delete -n postgresql-lab-a pvc \
  -l postgres-operator.crunchydata.com/cluster=percona
# Если настраивались бэкапы
kubectl delete -n postgresql-lab-a --ignore-not-found -f operators/backup/s3-configmap.yaml
kubectl delete -n postgresql-lab-a --ignore-not-found -f operators/backup/s3-secret.yaml

# Затем релизы Helm и сами операторы
helm uninstall cnpg -n cnpg-system 2>/dev/null
helm uninstall postgres-operator -n postgres-operator 2>/dev/null
helm uninstall pg-operator -n percona 2>/dev/null
helm uninstall stackgres-operator -n stackgres 2>/dev/null

# Namespace, сети и узлы
kubectl delete --ignore-not-found namespace postgresql-lab-a postgresql-lab-b

cd terraform
terraform destroy
```

Пулер CloudNativePG — отдельный CR, и удаление кластера его не убирает, поэтому в блоке он идёт первым. [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) удаляет PVC по ownerReference, [Zalando](https://github.com/zalando/postgres-operator) — через `enable_persistent_volume_claim_deletion`, [StackGres](https://github.com/ongres/stackgres) — через политику удаления PVC при удалении StatefulSet (`whenDeleted: Delete`) и ownerReference на `SGCluster`. У [Percona](https://github.com/percona/percona-postgresql-operator) StatefulSet создаётся с `whenDeleted: Retain`, а PVC — без ownerReference, поэтому после удаления CR три диска `percona-instance1-*-pgdata` остаются: их удаляют вручную (команда в блоке выше) или вместе с namespace. Порядок в блоке важен: сначала CR, потом операторы — иначе финализаторы CR некому снять. PDB Zalando (`postgres-zalando-pdb`, `postgres-zalando-critical-op-pdb`) и CNPG/StackGres исчезают вместе с CR не мгновенно, а через несколько секунд после удаления подов; зависшими они не остаются.

Yandex Cloud вместе с сетью создаёт группу безопасности по умолчанию (`default-sg-<network_id>`, флаг `default_for_network: true`) вне Terraform. Удалить её вручную нельзя: API отвечает `Can't delete default security group ... manually`. При `terraform destroy` она удаляется вместе с сетью автоматически, отдельная команда не нужна. После destroy проверьте, что не осталось дисков `k8s-csi-*` без экземпляров (`yc compute disk list --folder-id "$YC_FOLDER_ID"`): освободившийся диск занимает квоту, его удаляют `yc compute disk delete --id <disk-id>`.
