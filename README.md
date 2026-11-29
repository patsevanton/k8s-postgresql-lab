# k8s-postgresql-lab

Стенд для сравнения PostgreSQL в Kubernetes. Terraform поднимает управляемый кластер в Yandex Cloud, Helm-значения и CR-манифесты разворачивают пять вариантов: два Helm-чарта и три оператора. Дальше на одном и том же железе можно сравнивать функциональность, поведение при отказе, потребление ресурсов и актуальность версий.

Инфраструктура: зональный мастер Kubernetes 1.35 в `ru-central1-d`, три узла 2 vCPU / 16 ГБ по одному в `ru-central1-d`, `ru-central1-a` и `ru-central1-e` без публичных IP, сеть `10.10.0.0/16` с NAT-шлюзом для исходящего трафика, Cilium в туннельном режиме VxLAN (он же CNI кластера).

Стенд проверен живым прогоном 2026-11-29: `terraform apply` создал 17 ресурсов, все пять вариантов (тогда — с groundhog2k) развернулись на трёх узлах, версии сервера сняты через `SHOW server_version`, переключение мастера у CloudNativePG, Zalando и Percona измерено удалением пода, PDB проверены через `kubectl drain --dry-run=server`. По итогам прогона groundhog2k заменён на Bugs5382/helm-postgres-ha: новый вариант добавлен после замеров и в таблицах результатов отмечен отдельно. Замеры и ограничения — в разделе «Результаты прогона 2026-11-29».

## Что разворачивается

Пять вариантов делятся на два семейства. Helm-чарты запускают PostgreSQL напрямую: postgres-ha — три члена с автоматическим failover на Kubernetes Lease, CloudPirates — мастер плюс standby, которого поднимают отдельным релизом. Операторы управляют кластером через CR: CloudNativePG и Zalando переключают лидера сами, Percona дополнительно разворачивает pgBouncer.

| Вариант | Способ | Режим | Поды с данными | Всего подов | PostgreSQL в стенде |
|---|---|---|---|---|---|
| `postgres-ha` | Helm, community-чарт Bugs5382/helm-postgres-ha 1.0.3 | управляемый кластер, автоfailover по Lease | 3 | 5 (3 PostgreSQL + 2 pgBouncer) | 18.7 (чарт по умолчанию 18.6) |
| `postgres-cloudpirates` | Helm, community-чарт CloudPirates 0.22.1 | физическая репликация, без автоfailover | 2 (мастер + standby) | 2 | 18.7 |
| `postgres-cnpg` | Оператор CloudNativePG 1.30.2 | управляемый кластер, автоfailover | 3 (primary + 2 реплики) | 3 | 18.7 |
| `postgres-zalando` | Оператор Zalando 2.0.3, Spilo + Patroni | управляемый кластер, автоfailover | 3 | 3 | 18.3 (Spilo 18:4.1-p2) |
| `postgres-percona` | Оператор Percona 3.1.0, PGO-форк + Patroni | управляемый кластер, автоfailover, pgBouncer | 3 | 6 (3 PostgreSQL + 3 pgBouncer) | 18.7.1 |

Всего подов — это поды с данными и пулеры. Поды контроллеров в подсчёт не входят: CloudNativePG, Zalando и Percona добавляют по одному поду в свои namespace, а cert-manager, нужный postgres-ha для mTLS, — ещё три в `cert-manager`. Все пять вариантов вместе — 19 подов; при жёстком spread каждый узел получает по одному поду данных каждого варианта (и, как правило, один pgBouncer), поэтому одновременно на узле оказываются поды всех пяти вариантов с лимитом 1 Ги каждый. На узлах 2 vCPU / 16 ГБ такой прогон с нагрузкой помещается: суммарный лимит подов данных на узле около 5 Ги оставляет память ядру, kubelet и Cilium, а PostgreSQL может занять shared_buffers и кэш страниц (см. «Установка вариантов»).

Для сравнения выбран PostgreSQL 18.7 — последний минор ветки 18 (релиз 2026-11-12). Upstream 19.0 вышел 2026-11-19, но упаковка его ещё не подтянула: CloudNativePG поставляет 18.7, Spilo собран с 18.3, Percona — с 18.7 (образ 18.7.1-2), чарт postgres-ha по умолчанию несёт 18.6. Поэтому в таблице две колонки: что реально запустится и насколько упаковка отстаёт от upstream.

### Состав подов

| Вариант | Поды | Контейнеры | PDB | Разложение по зонам |
|---|---|---|---|---|
| `postgres-ha` | `postgres-ha-0..2` и `postgres-ha-pgbouncer-*` (2) | `postgres`; у pgbouncer — `pgbouncer` | два PDB с `maxUnavailable: 1`: для членов и для pgBouncer | жёсткая anti-affinity по хосту плюс `zoneSpread`; pgBouncer — preferred anti-affinity |
| `postgres-cloudpirates` | `postgres-cloudpirates-0`, `postgres-cloudpirates-standby-0` | `postgres`; у standby ещё init-контейнер `replication-standby-init` | `maxUnavailable: 1` через `extraObjects` | жёсткая anti-affinity по зоне между мастером и standby |
| `postgres-cnpg` | `postgres-cnpg-1..3` | `postgres` (внутри работает instance-manager) | два PDB с `minAvailable: 1`: для реплик и отдельно для primary | `topologySpreadConstraints` по зоне и хосту, `DoNotSchedule` |
| `postgres-zalando` | `postgres-zalando-0..2` | `postgres` | PDB с `minAvailable: 1` выбирает только под с `spilo-role: master`, поэтому eviction лидера запрещён; плюс PDB `maxUnavailable: 0` для критических операций | `topologySpreadConstraints` по зоне и хосту, `DoNotSchedule` |
| `postgres-percona` | `postgres-percona-instance1-*` (3) и `postgres-percona-pgbouncer-*` (3) | `database` и служебные; у pgBouncer — `pgbouncer` | два PDB с `minAvailable: 1`: для PostgreSQL (3 пода, допускается 2 eviction) и для pgBouncer | spread у PostgreSQL-подов; pgBouncer разведён anti-affinity по зоне |

Класс хранения задан явно — `yc-network-ssd`: default StorageClass в кластере `yc-network-hdd`, и без явного класса диски всех вариантов оказались бы на HDD. У CloudPirates PVC 1 Gi на каждый из двух подов, у postgres-ha — на каждого из трёх членов (PgBouncer диск не нужен), у операторов — на каждый под с данными.

Образы закреплены тегом или digest — плавающих `latest` нет. CloudPirates и postgres-ha фиксируют и тег, и digest (у postgres-ha ещё и digest агента); CloudNativePG, Zalando и Percona — тегом или тегом сборки Spilo.

Bitnami-чарты в стенд сознательно не входят: их образы публикуются только как `latest`, без неизменяемых версий в основном репозитории.

## Требования

- Авторизованный `yc` CLI и права создавать сеть, кластер Kubernetes, сервисные аккаунты и IAM-привязки в каталоге.
- Terraform 1.5+.
- `kubectl` и Helm 3.8+ (для OCI-чартов).
- [cert-manager](https://cert-manager.io) 1.21+ для mTLS в postgres-ha; вместо него можно принести свой TLS-секрет.
- Квоты Yandex Cloud на 3–4 узла и один мастер Kubernetes.

## Быстрый старт

```bash
export YC_TOKEN=$(yc iam create-token)
export YC_CLOUD_ID=$(yc config get cloud-id)
export YC_FOLDER_ID=$(yc config get folder-id)

cd terraform
cp terraform.tfvars.example terraform.tfvars
terraform init
terraform plan
terraform apply
```

`terraform.tfvars` уже в `.gitignore`: там может оказаться `folder_id` и ваш домашний адрес. Перед применением сузьте `admin_cidrs` до своего IP — по умолчанию Kubernetes API открыт всему интернету.

Kubeconfig (из корня репозитория):

```bash
yc managed-kubernetes cluster get-credentials \
  --id "$(terraform -chdir=terraform output -raw cluster_id)" \
  --external --force
kubectl get nodes -o wide
```

Узлы должны распределиться по трём зонам, по одному в каждой. Мастер зональный: падение `ru-central1-d` уносит control plane, поэтому стенд проверяет отказоустойчивость данных и подов, а не мастера.

## Установка вариантов

Рабочие нагрузки кладутся в namespace `postgresql-lab`:

```bash
kubectl create namespace postgresql-lab
```

Пароли в values не хранятся. CloudPirates и CloudNativePG читают секреты, созданные один раз; postgres-ha генерирует их сам и не перезаписывает при обновлении. Прочитать пароль можно из секрета:

```bash
# CloudPirates: пароль суперпользователя и пароль репликации
kubectl create secret generic postgres-cloudpirates-auth -n postgresql-lab \
  --from-literal=postgres-password="$(openssl rand -hex 16)"
kubectl create secret generic postgres-cloudpirates-replication -n postgresql-lab \
  --from-literal=replication-password="$(openssl rand -hex 16)"

# CloudNativePG: пользователь и база создаются из этого секрета при bootstrap
kubectl create secret generic postgres-cnpg-lab -n postgresql-lab \
  --from-literal=username=lab \
  --from-literal=password="$(openssl rand -hex 16)"
```

Пароль CloudPirates:

```bash
kubectl get secret postgres-cloudpirates-auth -n postgresql-lab \
  -o jsonpath='{.data.postgres-password}' | base64 -d
```

Пароль прикладного пользователя postgres-ha (его создаёт чарт):

```bash
kubectl get secret postgres-ha-role-lab -n postgresql-lab \
  -o jsonpath='{.data.password}' | base64 -d
```

### Helm: PostgreSQL, чарт Bugs5382/helm-postgres-ha

Чарт ставится по OCI и требует cert-manager: через него выпускаются mTLS-сертификаты членов и PgBouncer. На Cilium нужен ещё `networkPolicy.cilium.enabled: true` — обычный NetworkPolicy не матчит API server по CIDR, и агент не получит Lease.

```bash
helm repo add jetstack https://charts.jetstack.io
helm repo update
helm install cert-manager jetstack/cert-manager \
  --version v1.21.3 -n cert-manager --create-namespace \
  --set crds.enabled=true

helm install postgres-ha oci://ghcr.io/bugs5382/charts/postgres-ha \
  --version 1.0.3 -n postgresql-lab \
  -f helm/postgres-ha/values.yaml
```

Чарт поднимает три члена и два PgBouncer, сам создаёт базу и пользователя `lab`. Точки входа: `postgres-ha-primary:5432` (запись), `postgres-ha-replica:5432` (чтение), `postgres-ha-pgbouncer:5432` (пулер). Подключение только по TLS с `sslmode=verify-full`; CA лежит в секрете `postgres-ha-tls` (ключ `ca.crt`).

### Helm: PostgreSQL, чарт CloudPirates

Чарт распространяется только по OCI. Standby — отдельный релиз того же чарта; имя релиза мастера должно совпадать с `replication.primary.host` в `values-standby.yaml`.

```bash
helm install postgres-cloudpirates \
  oci://registry-1.docker.io/cloudpirates/postgres \
  --version 0.22.1 -n postgresql-lab \
  -f helm/postgres-cloudpirates/values.yaml

helm install postgres-cloudpirates-standby \
  oci://registry-1.docker.io/cloudpirates/postgres \
  --version 0.22.1 -n postgresql-lab \
  -f helm/postgres-cloudpirates/values-standby.yaml
```

Первый релиз создаёт базу и пользователя `lab`, пользователя репликации и init-скрипт. Второй запускает init-контейнер `replication-standby-init`, который делает `pg_basebackup` с сервиса мастера. Автоматического повышения standby нет: при отказе мастера запись встаёт до ручного `pg_ctl promote` и переключения сервиса.

### Оператор CloudNativePG

```bash
helm repo add cnpg https://cloudnative-pg.github.io/charts
helm repo update
helm install cnpg cnpg/cloudnative-pg \
  --version 0.29.2 -n cnpg-system --create-namespace \
  -f helm/postgres-cnpg/values.yaml

kubectl apply -f operators/cnpg/postgres-cluster.yaml
```

### Оператор Zalando

```bash
helm repo add postgres-operator-charts \
  https://opensource.zalando.com/postgres-operator/charts/postgres-operator
helm repo update
helm install postgres-operator postgres-operator-charts/postgres-operator \
  --version 2.0.3 -n postgres-operator --create-namespace \
  -f helm/postgres-zalando/values.yaml

kubectl apply -f operators/zalando/postgres-cluster.yaml
```

### Оператор Percona

```bash
helm repo add percona https://percona.github.io/percona-helm-charts/
helm repo update
helm install pg-operator percona/pg-operator \
  --version 3.1.0 -n percona --create-namespace \
  -f helm/postgres-percona/values.yaml

kubectl apply -f operators/percona/postgres-cluster.yaml
```

pgBouncer в CR включён и работает в трёх репликах. Подключение идёт пользователем `lab` в базу `lab`, и `sslmode=require` обязателен — без него pgBouncer отвечает `SSL required`. Пароль берётся из секрета, который оператор создаёт сам:

```bash
PGPASS=$(kubectl get secret postgres-percona-pguser-lab -n postgresql-lab \
  -o jsonpath='{.data.password}' | base64 -d)
kubectl exec -n postgresql-lab "$(kubectl get pod -n postgresql-lab \
  -l postgres-operator.crunchydata.com/role=primary \
  -o jsonpath='{.items[0].metadata.name}')" -c database -- \
  env PGPASSWORD="$PGPASS" psql \
  "host=postgres-percona-pgbouncer user=lab dbname=lab sslmode=require" \
  -c 'select current_user;'
```

Роль пода задаётся меткой `postgres-operator.crunchydata.com/role=primary`; `role=master` в 3.1.0 не встречается, и выборка по ней возвращает пустой список.

Все пять вариантов на трёх узлах помещаются — 19 подов, три контроллера операторов и три пода cert-manager — с запасом по памяти на 2 vCPU / 16 ГБ (`node_memory`); изменение этого параметра пересоздаёт узлы группы. С жёсткими spread-ограничениями арифметика меняется: каждый вариант занимает по одному поду в каждой зоне, то есть на каждом узле должно найтись место под 5 подов данных и, как правило, один pgBouncer, и если хотя бы на одном узле памяти не хватит, под этого варианта останется `Pending`, а не съедет в другую зону. При 16 Ги на узел лимиты подов данных занимают около 5 Ги, поэтому запас есть и под нагрузку, и под замену пода при `drain`. Для сценариев с отказом зоны запускайте по одному-два варианта и удаляйте предыдущие, либо увеличьте `node_count` до 4–5. Поды с зональными PVC при отказе зоны никуда не переезжают: диск привязан к зоне, поэтому пересозданный под остаётся `Pending`, пока узел не вернётся.

## Сценарии сравнения

### Функциональность и версия

```bash
# Версия сервера
kubectl exec -n postgresql-lab postgres-ha-0 -- \
  psql -U postgres -c 'SHOW server_version;'
kubectl exec -n postgresql-lab postgres-cloudpirates-0 -- \
  psql -U lab -d lab -c 'SHOW server_version;'
kubectl exec -n postgresql-lab postgres-cnpg-1 -- \
  psql -U postgres -c 'SHOW server_version;'
kubectl exec -n postgresql-lab postgres-zalando-0 -- \
  psql -U postgres -c 'SHOW server_version;'
kubectl exec -n postgresql-lab "$(kubectl get pod -n postgresql-lab \
  -l postgres-operator.crunchydata.com/cluster=postgres-percona,postgres-operator.crunchydata.com/role=primary \
  -o jsonpath='{.items[0].metadata.name}')" -- \
  psql -U postgres -c 'SHOW server_version;'
```

Базовые команды и поведение:

```bash
kubectl exec -n postgresql-lab postgres-cnpg-1 -- \
  psql -U postgres -c "CREATE TABLE IF NOT EXISTS lab(id serial primary key, v text);"
kubectl exec -n postgresql-lab postgres-cnpg-1 -- \
  psql -U postgres -c "INSERT INTO lab(v) VALUES ('hello'); SELECT * FROM lab;"
```

Сравнивайте одинаковые запросы на одинаковых данных: `SHOW server_version`, `SHOW shared_buffers`, `SHOW max_connections`, время `CREATE INDEX` и `VACUUM`, `pg_stat_replication` на мастере, поведение `COPY`, расширения из образа (`SELECT * FROM pg_available_extensions`).

Полезные команды по вариантам:

```bash
# CloudNativePG: статус кластера и роли подов
kubectl get cluster -n postgresql-lab postgres-cnpg
kubectl get pods -n postgresql-lab -l cnpg.io/cluster=postgres-cnpg \
  -L cnpg.io/instanceRole

# Zalando/Patroni: кто лидер
kubectl exec -n postgresql-lab postgres-zalando-0 -- \
  patronictl -c /home/postgres/postgres.yml list

# Percona: статус и роли
kubectl get perconapgcluster -n postgresql-lab postgres-percona
kubectl get pods -n postgresql-lab \
  -l postgres-operator.crunchydata.com/cluster=postgres-percona \
  -L postgres-operator.crunchydata.com/role

# CloudPirates: состояние репликации на standby
kubectl exec -n postgresql-lab postgres-cloudpirates-standby-0 -- \
  psql -U lab -d lab -c 'SELECT status, sender_host, latest_end_lsn FROM pg_stat_wal_receiver;'

# postgres-ha: держатель Lease — он же primary
kubectl get lease -n postgresql-lab postgres-ha \
  -o jsonpath='{.spec.holderIdentity}{"\n"}'
kubectl get pods -n postgresql-lab -l postgres-ha/role=primary

# postgres-ha: репликация на primary
kubectl exec -n postgresql-lab "$(kubectl get lease -n postgresql-lab postgres-ha \
  -o jsonpath='{.spec.holderIdentity}')" -c postgres -- \
  psql -U postgres -c 'SELECT client_addr, state, sync_state FROM pg_stat_replication;'

# postgres-ha: плановое переключение
kubectl exec -n postgresql-lab postgres-ha-0 -c postgres -- \
  /pgha/bin/pgha switchover --to any
```

У CloudPirates мастер и standby — разные релизы, поэтому `helm list` показывает два релиза, а `kubectl get sts` — два StatefulSet. Это не ошибка: чарт не умеет запускать мастер и реплику одним релизом. У postgres-ha наоборот: один релиз, один StatefulSet на три члена, а роль primary/replica агент раздаёт через Lease.

### Отказоустойчивость

Сценарии выполняет человек: удаление подов и узлов — это изменение кластера, а не read-only операция.

1. **Отказ мастера.** Удалить под текущего мастера и замерить время до появления нового:

   ```bash
   # CloudNativePG: роль видна в метке пода
   kubectl get pods -n postgresql-lab -l cnpg.io/cluster=postgres-cnpg \
     -L cnpg.io/instanceRole
   kubectl delete pod -n postgresql-lab <под-мастера> --wait=false
   kubectl get pods -n postgresql-lab -w
   ```

   Для Zalando и Percona роль показывает `patronictl list`; для CloudPirates мастера удалять бессмысленно — автоматического переключения нет, standby останется в `pg_stat_wal_receiver` с `status: streaming` до ручного повышения. У postgres-ha роль видна по держателю Lease и метке `postgres-ha/role`: после удаления пода агент на реплике повышает её сам, а вернувшийся primary проходит `pg_rewind` или переклонируется.

2. **Потеря данных.** До отказа непрерывно писать строки с монотонным счётчиком, после — проверить максимальный `id`. У CloudNativePG и Percona репликация по умолчанию асинхронная; у Zalando в CR включён `patroni.synchronous_mode: true`, поэтому подтверждённые записи есть минимум на двух узлах. У postgres-ha в values `synchronous.mode: quorum` с `count: 1`: подтверждённый коммит есть на primary и одной стримящей реплике, пока такая есть, а без реплик запись не блокируется. Сравнивайте RPO на одинаковой нагрузке; при 30–50 записях в секунду окно асинхронной репликации может быть меньше одной записи.

3. **Отказ узла.** Удалить один узел (`yc compute instance delete` для инстанса из `yc managed-kubernetes node-group list-nodes`) или остановить его в консоли, затем проверить, что поды вернулись, а кворум Patroni, Lease postgres-ha или оператора сохранился. При `node_count = 3` в каждой зоне по одному узлу, поэтому отказ узла совпадает с отказом зоны.

4. **Отказ зоны.** Остановить узел одной из зон (например, `ru-central1-a`) и убедиться, что вариант пережил потерю зоны. Разложение по зонам задают `topologySpreadConstraints` с `whenUnsatisfiable: DoNotSchedule`, у CloudPirates — жёсткая anti-affinity, у postgres-ha — `zoneSpread` и жёсткая anti-affinity по хосту. Под с зональным PVC останется `Pending`, пока узел не вернётся: диск привязан к зоне. Для CloudPirates потеря зоны с мастером означает остановку записи до ручного повышения standby — это и есть главное отличие от операторов.

5. **Плановое обслуживание.** `kubectl drain` узла: проверьте PDB, время переезда и потерю данных. У CloudNativePG, Zalando и Percona PDB создаёт оператор, у CloudPirates — объект из `extraObjects`, у postgres-ha — два PDB с `maxUnavailable: 1` (члены и pgBouncer). У CloudNativePG и Zalando PDB мастера запрещает eviction (`disruptionsAllowed: 0`), поэтому drain узла с лидером сначала требует switchover; у Percona eviction разрешён, лидера переключает Patroni; у postgres-ha drain вытесняет одного из трёх членов, кворум сохраняется, а лидера переизбирает агент.

### Ожидаемое поведение при отказе

| Вариант | Кто повышает реплику | Роль в переключении | Что происходит при отказе зоны с мастером |
|---|---|---|---|
| `postgres-ha` | агент чарта по Lease | выбирает реплику с максимальным WAL, потерявший Lease primary останавливает PostgreSQL (fencing) | новый primary в живой зоне, PgBouncer переподключает клиентов |
| `postgres-cloudpirates` | человек | `pg_ctl promote` на standby + переключение сервиса | запись стоит до ручного повышения |
| `postgres-cnpg` | оператор | выбирает реплику с максимальным LSN, обновляет сервисы | новый primary в живой зоне; PDB primary запрещает eviction, поэтому drain узла с первичным требует ручного switchover |
| `postgres-zalando` | Patroni | выборы через Kubernetes DCS, `synchronous_mode` | новый лидер в живой зоне, подтверждённые записи не теряются; PDB мастера запрещает eviction лидера при drain |
| `postgres-percona` | Patroni | те же выборы, клиенты переподключаются через pgBouncer | новый лидер в живой зоне, pgBouncer переживает смену; PDB допускает eviction, Patroni переключает сам |

### Результаты прогона 2026-11-29

Прогон в каталоге `postgresql`: кластер `postgres-lab`, Kubernetes 1.35.1, зональный мастер в `ru-central1-d`, узлы `rc1d-pg-erol`, `rc1a-pg-ylen` и `rc1e-pg-oroq` (2 vCPU / 16 ГБ, по одному в зоне). Все 17 ресурсов Terraform созданы одним `apply`, публичных IP у узлов нет. В прогоне участвовал groundhog2k; postgres-ha добавлен уже после него и в замерах ниже не участвовал.

**Память.** При 16 ГБ на узле kubelet отдаёт под поды 12,8 ГиБ и 1930m CPU. После развёртывания всех пяти вариантов прогона (с groundhog2k) сумма лимитов на узле — 5,25 ГиБ (40% allocatable), фактическое потребление — около 1,5 ГиБ (11%). Поды всех пяти вариантов с лимитом 1 Ги помещаются с запасом, OOM и eviction за прогон не было. postgres-ha занимает три члена по 1 Ги и два pgBouncer вместо одного пода groundhog2k: порядок величин тот же, точные цифры — в следующем прогоне.

**Версии сервера** (`SHOW server_version`):

| Вариант | Версия | `shared_buffers` / `max_connections` |
|---|---|---|
| `postgres-ha` | не измерялся | — | в прогоне не участвовал; чарт 1.0.3, образ 18.7-bookworm закреплён |
| `postgres-cloudpirates` (мастер и standby) | 18.7 (Debian 18.7-1.pgdg13+2) | 128MB / 100 |
| `postgres-cnpg` | 18.7 (Debian 18.7-1.pgdg13+5) | 256MB / 100 |
| `postgres-zalando` | 18.3 (Ubuntu 18.3-1.pgdg22.04+1) | 256MB / 100 |
| `postgres-percona` | 18.7.1, Percona Server for PostgreSQL | 128MB / 100 |

Запись и чтение прошли во всех вариантах прогона: `CREATE TABLE`, `INSERT`, `SELECT count(*)` вернули по одной строке. Репликация подтверждена: у CloudPirates standby в `pg_stat_wal_receiver` со `status: streaming`, у CloudNativePG и Percona по две записи `streaming` в `pg_stat_replication`, у Zalando `patronictl list` показывает лидера, `Sync Standby` и `Replica` без лага. Percona в этом прогоне работала на обновлённых образах: PostgreSQL `18.7.1-2` и pgBouncer `1.26.1-2`; подключение через pgBouncer проверено пользователем `lab` с `sslmode=require`.

**Переключение мастера** (удаление пода текущего primary, один замер на вариант):

| Вариант | Новый мастер | Первая успешная запись | Комментарий |
|---|---|---|---|
| `postgres-cnpg` | 25,4 с | 25,8 с | оператор дожидается завершения старого пода и делает promotion |
| `postgres-zalando` | 4,9 с | 6,1 с | выборы Patroni, `synchronous_mode` |
| `postgres-percona` | 4,4 с | 5,5 с | выборы Patroni; старый под вернулся как реплика |
| `postgres-cloudpirates` | нет | нет | автоfailover не предусмотрен |
| `postgres-ha` | не измерялся | не измерялся | в прогоне не участвовал; по устройству чарта — Lease и fencing |

Числа — один замер на кластере без нагрузки; для сравнения RPO нужен отдельный прогон с записью.

**PDB и `drain`** (`kubectl drain --dry-run=server` по каждому узлу после теста failover):

| Узел | Что стоит на узле | Результат |
|---|---|---|
| `rc1a-pg-ylen` | standby CloudPirates, реплики CNPG, Zalando и Percona, pgBouncer | drain проходит |
| `rc1d-pg-erol` | лидер Zalando | заблокирован PDB `postgres-postgres-zalando-pdb` (`minAvailable: 1`, `expectedPods: 1`, `disruptionsAllowed: 0`) |
| `rc1e-pg-oroq` | primary CloudNativePG | заблокирован PDB `postgres-cnpg-primary` (`minAvailable: 1`, `expectedPods: 1`, `disruptionsAllowed: 0`) |

Поэтому у CloudNativePG и Zalando плановое обслуживание узла с мастером требует сначала ручного switchover, а у Percona PDB допускает eviction (2 из 3 подов), и Patroni переключает лидера сам. У CloudPirates PDB выбирает только под мастера: drain его вытеснит, а standby останется standby. У postgres-ha PDB разрешает вытеснить одного из трёх членов, кворум при этом сохраняется; в прогоне вариант не участвовал.

Реальный `drain` и отказ зоны в этой топологии не переносят поды с данными: PVC зональный, а узел в зоне один, поэтому под после eviction останется `Pending`, пока узел не вернётся. Проверка PDB показывает, что произойдёт с бюджетом, но не заменяет сценарий с четырьмя-пятью узлами.

### Актуальность версий (2026-11-29)

Фиксируйте в таблице: версию сервера из `SHOW server_version`, версию чарта (`helm list`), дату релиза образа и дату последнего коммита оператора. Отдельно отметьте, как быстро вендор подтягивает CVE и новые мажорные версии.

| Компонент | В стенде | Актуально | Что изменилось |
|---|---|---|---|
| PostgreSQL | 18.7 | 19.0 | 18.7 — релиз 2026-11-12, 19.0 — 2026-11-19; мажор 19 в упаковке ещё не разошёлся |
| Bugs5382 `postgres-ha` | 1.0.3, образ 18.7-bookworm | 1.0.3 | релиз 2026-11-16; чарт по умолчанию несёт 18.6, в стенде закреплён 18.7 тегом и digest |
| cert-manager | v1.21.3 | v1.21.3 | нужен postgres-ha для mTLS; CRD ставятся вместе с чартом |
| CloudPirates `postgres` | 0.22.1, образ 18.7 | 0.22.1 | чарт обновлён под 18.7, digest закреплён |
| CloudNativePG | 1.30.2 | 1.30.2 | релиз 2026-11-17; PostgreSQL 14 больше не поддерживается, по умолчанию 18.7 |
| Zalando Postgres Operator | 2.0.3, Spilo 18:4.1-p2 | 2.0.3 | релиз 2026-10-02; Spilo собран с PostgreSQL 18.3; отдельного тега на 18.7 нет |
| Percona Operator for PostgreSQL | 3.1.0, образ 18.7.1-2, pgBouncer 1.26.1-2 | 3.1.0 | релиз 2026-09-09; образ 18.7.1-2 опубликован 2026-11-26 и проверен в прогоне 2026-11-29 |

Расхождение по вине вендора осталось одно: у Zalando точный минор задаёт сборка Spilo, а не тег оператора. `spilo-18:4.1-p2` — это 18.3, хотя версия PostgreSQL в CR указывается мажором `18`; отдельного тега на 18.7 нет. Percona после обновления образа сравнялась с upstream 18.7. Ни один вариант в стенде не запускает 19.0: линейка postgres-ha 1.0.3 собрана под 18-й мажор, а остальные упаковки отстают по минору.

## Ограничения стенда

- **`rc1b` не используется, `rc1c` выведена из эксплуатации.** `ru-central1-c` в `yc compute zone list` имеет статус `DOWN`, поэтому стенд собран из `ru-central1-a`, `ru-central1-d` и `ru-central1-e`. Региональный мастер требует подсетей во всех трёх зонах, поэтому здесь используется зональный.
- **`ru-central1-f` закрыта по квотам.** В ноябре 2026 запрос на квоты в `f` отклонён: `compute.instanceCores.count.ru-central1-f` = 0, SSD — 10 ГиБ, RAM — 16 ГиБ. Узлу нужно 2 vCPU и 32 ГиБ boot-диска, поэтому даже одна нода там не создаётся. Когда квоты откроют, достаточно заменить `ru-central1-e` на `ru-central1-f` в `node_zones`: подсети и имена узлов пересоздадутся автоматически.
- **Сетевую реализацию нельзя сменить после создания.** Cilium включается в Terraform блоком `network_implementation { cilium {} }` и требует у сервисного аккаунта кластера роль `k8s.tunnelClusters.agent`. Вместе с Calico он несовместим, а переключение на Calico или другой CNI возможно только пересозданием кластера.
- **Master не HA.** Падение зоны с мастером остановит API. Это осознанный компромисс по цене; отказоустойчивость данных проверяется на уровне подов и узлов.
- **У PostgreSQL нет официального Helm-чарта.** В Helm PostgreSQL представлен community-чартами: CloudPirates умеет только репликацию, postgres-ha — полноценный failover без CRD, но с агентом внутри пода. Операторы дают больше готовых сценариев (бэкапы, пулер, переключение), поэтому в стенде два чарта и три оператора, а не набор из одних чартов, как в лаборатории Redis/Valkey.
- **CloudPirates не умеет failover.** Чарт делает физическую репликацию с фиксированным `replication.primary.host`, но не повышает standby и не переключает сервис. Это честный пример «Helm-чарт без оператора»: реплика есть, отказоустойчивости нет.
- **postgres-ha молодой и требует cert-manager.** Чарт 1.0.3 вышел 2026-11-16, проект создан в октябре 2026; mTLS выпускается cert-manager, а на Cilium нужен `networkPolicy.cilium.enabled: true`, иначе агент не получит Lease. Жёсткая anti-affinity требует по узлу на каждого из трёх членов — на меньшем кластере её надо переключить в `soft`.
- **Разная цена вариантов.** У CloudPirates два пода, у postgres-ha пять (три члена и два PgBouncer), у операторов три, у Percona — шесть, потому что pgBouncer разворачивается отдельными подами. Сравнивайте не только задержку failover, но и накладные расходы.
- **Бэкапы у Percona и postgres-ha выключены.** У Percona в CR стоит `backups.enabled: false`, у postgres-ha — `backup.enabled: false`: с WAL-G и pgBackRest добавляются объектное хранилище, PVC и отдельные задания. Для сравнения базового кластера они не нужны, включаются отдельно.
- **Zalando тянет образ Spilo целиком.** Точный минор PostgreSQL задаёт сборка Spilo, а не тег оператора, поэтому обновление до 18.7 требует новой сборки Spilo.
- **Публичный IP только у мастера.** Узлы создаются с `nat = false`: публичные IP им не нужны. Исходящий трафик узлов (образы с Docker Hub и ghcr.io, API Yandex Cloud) идёт через NAT-шлюз `yandex_vpc_gateway.nat`, к подсетям узлов привязана таблица маршрутов `yandex_vpc_route_table.nat`. Снаружи доступен только API мастера (`master.public_ip = true`), поэтому `kubectl` с ноутбука работает по внешнему endpoint.
- **Состояние Terraform локальное.** `terraform.tfstate` и `terraform.tfvars` не коммитятся. Для командной работы добавьте S3-backend.
- **Пароли не лежат в репозитории.** CloudPirates и CloudNativePG читают секреты, созданные вручную; postgres-ha генерирует их сам, команды чтения — в разделе «Установка вариантов». Сгенерированные пароли остаются в секретах Kubernetes и переживают `helm uninstall`, пока жив namespace.

## Какие проекты не тестируются и почему

Просмотрены чарты и операторы PostgreSQL из ArtifactHub и GitHub, которые ставятся на обычный Kubernetes. Отбор механический: вне охвата — Bitnami и форки на его образах, репозиторий в архиве и проекты без коммитов 12 месяцев. Блокером считаются только два случая: нельзя закрепить образ (зашит `latest`) и нельзя установить (несовместимость с Kubernetes 1.35 или коммерческая лицензия).

| Причина | Кто | Что именно |
|---|---|---|
| Bitnami и его форки | [bitnami/containers](https://github.com/bitnami/containers) и чарты на его образах | В основном репозитории образы публикуются только как `latest`; неизменяемые версии перенесены в `bitnamilegacy`, но это те же образы |
| Коммерческая лицензия или портал | [Crunchy PGO](https://github.com/CrunchyData/postgres-operator), [KubeDB](https://kubedb.com/docs/latest/setup/) | PGO ставится через kustomize и тянет образы из Crunchy Data Developer Portal с отдельными условиями; KubeDB требует подписку |
| Репозиторий в архиве | [cetic/helm-postgresql](https://github.com/cetic/helm-postgresql) | Последний коммит 2024-02-12: чарт не догоняет ни версии PostgreSQL, ни версии Kubernetes |
| Не чарт и не оператор для обычного кластера | Juju-чармы и платформенные каталоги (OpenShift OperatorHub, VMware VKS) | `helm install` и `kubectl apply` для них не работают вне своей платформы |
| В охвате, но не в этом прогоне | [StackGres](https://github.com/ongres/stackgres) | Проект активен (последний коммит 2026-11-18), но у него своя CRD-модель и собственный способ установки; кандидат на следующий прогон |

Ошибка в чарте проект не исключает: если автор принимает исправление, вариант попадает в стенд. Остальные дефекты — отсутствие PDB, standalone вместо репликации, отсутствие пулера — к исключению не приводят. Такие варианты тестируются как есть: их поведение при `drain` и отказе и есть результат сравнения, а не причина вычеркнуть проект.

В репозитории пока собраны пять вариантов; остальные добавляются по мере подготовки манифестов, по одному-два за прогон.

## Структура репозитория

```text
.
├── terraform/                    # VPC, подсети, NAT-шлюз, security groups, IAM, кластер, node group
│   ├── versions.tf
│   ├── providers.tf
│   ├── variables.tf
│   ├── network.tf
│   ├── iam.tf
│   ├── kubernetes.tf
│   ├── outputs.tf
│   └── terraform.tfvars.example
├── helm/
│   ├── postgres-ha/              # values для HA-кластера из трёх членов и PgBouncer
│   ├── postgres-cloudpirates/    # values мастера и standby
│   ├── postgres-cnpg/            # values оператора CloudNativePG
│   ├── postgres-zalando/         # values оператора Zalando
│   └── postgres-percona/         # values оператора Percona
└── operators/
    ├── cnpg/postgres-cluster.yaml
    ├── zalando/postgres-cluster.yaml
    └── percona/postgres-cluster.yaml
```

## Удаление

```bash
# Сначала CR: операторы сами уберут поды и PVC, иначе финализаторы висят
kubectl delete -f operators/cnpg/postgres-cluster.yaml
kubectl delete -f operators/zalando/postgres-cluster.yaml
kubectl delete -f operators/percona/postgres-cluster.yaml

# Затем релизы Helm, cert-manager и сами операторы
helm uninstall postgres-ha postgres-cloudpirates postgres-cloudpirates-standby \
  -n postgresql-lab 2>/dev/null
helm uninstall cert-manager -n cert-manager 2>/dev/null
helm uninstall cnpg -n cnpg-system 2>/dev/null
helm uninstall postgres-operator -n postgres-operator 2>/dev/null
helm uninstall pg-operator -n percona 2>/dev/null

# Namespace, сети и узлы
kubectl delete namespace postgresql-lab

cd terraform
terraform destroy
```

PVC за собой оставляют Helm-варианты: StatefulSet не задаёт политику удаления PVC и по умолчанию их сохраняет (`Retain`), а `helm uninstall` сносит StatefulSet. У CloudPirates ключ в values выключен, у postgres-ha PVC трёх членов и его секреты с Lease переживают удаление релиза. Операторы, наоборот, удаляют PVC вместе со своим CR: у Zalando это `enable_persistent_volume_claim_deletion: true`, CloudNativePG и Percona чистят диски при удалении кластера. Поэтому порядок в блоке выше важен: сначала CR, потом операторы — иначе финализаторы CR некому снять. cert-manager удаляется после postgres-ha: его CRD чарт не снимает, и Certificate-объекты должны уйти вместе с релизом.

Yandex Cloud вместе с сетью создаёт неуправляемую группу безопасности по умолчанию (`default-sg-<network_id>`, флаг `default_for_network: true`) с открытым в обе стороны доступом. В state её нет, поэтому `terraform destroy` её не удалит, а сеть с висящей на ней группой не удалится. Перед `terraform destroy` удалите её вручную — в коде это отмечено TODO в `terraform/network.tf`:

```bash
yc vpc security-group delete --id "$(yc vpc security-group list --format json \
  | jq -r '.[] | select(.name | startswith("default-sg-")) | .id')"
```

## Источники

- Поддерживаемые версии Kubernetes в Yandex Cloud: <https://yandex.cloud/ru/docs/managed-kubernetes/concepts/k8s-supported-versions>
- Сетевые политики и Cilium в Managed Service for Kubernetes: <https://yandex.cloud/ru/docs/managed-kubernetes/concepts/network-policy>
- Настройка Cilium и Hubble UI: <https://yandex.cloud/ru/docs/managed-kubernetes/operations/cilium>
- Рекомендации по группам безопасности кластера: <https://yandex.cloud/ru/docs/managed-kubernetes/operations/connect/security-groups>
- Создание кластера и сервисных аккаунтов: <https://yandex.cloud/ru/docs/managed-kubernetes/operations/kubernetes-cluster/kubernetes-cluster-create>
- Релизы PostgreSQL: <https://www.postgresql.org/support/versioning/>
- Чарт postgres-ha: <https://github.com/Bugs5382/helm-postgres-ha>
- cert-manager: <https://cert-manager.io>
- Чарт CloudPirates: <https://github.com/CloudPirates-io/helm-charts>
- CloudNativePG: <https://github.com/cloudnative-pg/cloudnative-pg>
- Zalando Postgres Operator: <https://github.com/zalando/postgres-operator>
- Percona Operator for PostgreSQL: <https://github.com/percona/percona-postgresql-operator>
- Официальный образ PostgreSQL: <https://hub.docker.com/_/postgres>
