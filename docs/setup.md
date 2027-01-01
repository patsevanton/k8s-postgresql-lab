# Установка стенда

## Требования

- Авторизованный `yc` CLI и права создавать сеть, кластер Kubernetes, сервисные аккаунты и IAM-привязки в каталоге.
- Terraform 1.5+.
- `kubectl` и Helm 3.8+ (для OCI-чартов).
- Квоты Yandex Cloud на узлы и один мастер Kubernetes.
- Трафик и ресурсы мониторинга: статичный публичный IP, сетевой балансировщик и диски vmstorage/Alertmanager — платные ресурсы.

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

Раскладка узлов и зон описана в `AGENTS.md`. Отказ зоны с мастером стенд не покрывает (см. [failover.md](failover.md#отказ-пода-узла-и-зоны)).

## Установка вариантов

Рабочие нагрузки кладутся в namespace `postgresql-lab-a` — это копия `a` стенда; копия `b` живёт в `postgresql-lab-b`. Namespace не прописан в манифестах, поэтому один и тот же файл ставится в любую копию через `-n`:

```bash
kubectl create namespace postgresql-lab-a
```

Паролей в манифестах нет: [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) читает секрет, созданный один раз, [StackGres](https://github.com/ongres/stackgres) генерирует пароли superuser, replication и authenticator при создании кластера. Прочитать пароль можно из секрета:

```bash
# CloudNativePG: пользователь и база создаются из этого секрета при bootstrap
kubectl create secret generic cnpg-lab -n postgresql-lab-a \
  --from-literal=username=lab \
  --from-literal=password="$(openssl rand -hex 16)"
```

Пароль суперпользователя [StackGres](https://github.com/ongres/stackgres) (его создаёт оператор):

```bash
kubectl get secret stackgres -n postgresql-lab-a \
  -o jsonpath='{.data.superuser-password}' | base64 -d
```

### Оператор CloudNativePG

```bash
helm repo add cnpg https://cloudnative-pg.github.io/charts
helm repo update
helm install cnpg cnpg/cloudnative-pg \
  --version 0.30.0 -n cnpg-system --create-namespace \
  -f helm/cnpg/values.yaml

kubectl apply -f operators/cnpg/postgres-cluster.yaml -n postgresql-lab-a
kubectl apply -f operators/cnpg/pooler.yaml -n postgresql-lab-a
kubectl apply -f operators/cnpg/poddisruptionbudget-pooler.yaml -n postgresql-lab-a
```

Пулер — отдельный CR `Pooler` (`operators/cnpg/pooler.yaml`): три реплики по зонам и сервис `cnpg-pooler:5432`, который смотрит на primary. Роль `cnpg_pooler_pgbouncer`, функцию `user_search` и сертификат для `auth_query` оператор создаёт сам и убирает, когда пулеров у кластера не остаётся. PDB для пулера оператор не создаёт, поэтому бюджет добавлен отдельным манифестом `operators/cnpg/poddisruptionbudget-pooler.yaml` (`maxUnavailable: 1`). Подключение — пользователем `lab` с паролем из секрета `cnpg-lab` и `sslmode=require`; пулер принимает TLS, сертификат выдаёт оператор.

**Таймеры против окна двух primary.** В CR явно заданы `smartShutdownTimeout: 0` и `failoverDelay: 30`. С дефолтами `smartShutdownTimeout: 180` и `failoverDelay: 0` изолированный от API server primary остаётся живым до трёх минут и продолжает подтверждать записи, пока оператор уже повысил реплику: в [эксперименте Coroot](https://coroot.com/blog/reproducing-split-brain-on-cloudnativepg/) окно дошло до 177 секунд. `smartShutdownTimeout: 0` выключает graceful shutdown и ускоряет fencing; плата — плановый switchover не ждёт завершения транзакций, а обрывает сессии. `failoverDelay: 30` не даёт оператору повышать реплику, пока старый primary ещё может быть жив, и оставляет запас на смену лидера. Альтернатива — `failoverDelay` больше `smartShutdownTimeout` (например, 210): failover дольше, но graceful drain сохраняется. Окно измеряется по ledger'у писателя: каждая подтверждённая строка несёт `inet_server_addr()`, `pg_postmaster_start_time()` и timeline, поэтому `overlap_seconds` и `acked_on_old_after_promotion` видны даже когда проверка ролей в один момент уже показывает одного primary. Сценарий изоляции — `./chaos/run.sh node-fence`. Живой CR отдаёт `failoverDelay: 30` и `smartShutdownTimeout: 0`; результат `node-fence` — в разделе «Отказ пода, узла и зоны».

### Оператор Zalando

```bash
helm repo add postgres-operator-charts \
  https://opensource.zalando.com/postgres-operator/charts/postgres-operator
helm repo update
helm install postgres-operator postgres-operator-charts/postgres-operator \
  --version 2.0.3 -n postgres-operator --create-namespace \
  -f helm/zalando/values.yaml

kubectl apply -f operators/zalando/postgres-cluster.yaml -n postgresql-lab-a
kubectl apply -f operators/zalando/poddisruptionbudget-pooler.yaml -n postgresql-lab-a
```

Пулер включён в CR кластера секцией `connectionPooler`: три пода пулера, сервис `zalando-pooler:5432`. Оператор сам создаёт роль `pooler` и схему `pooler` с функцией `user_lookup` в базе `lab`, приложение ходит пользователем `lab` с паролем из секрета `lab.zalando.credentials.postgresql.acid.zalan.do`. Клиентские соединения к пулеру только по TLS, поэтому `sslmode=require`. PDB для пулера оператор не создаёт: `enable_pod_disruption_budget` относится только к подам [Spilo](https://github.com/zalando/spilo), поэтому бюджет добавлен отдельным манифестом `operators/zalando/poddisruptionbudget-pooler.yaml` (`maxUnavailable: 1`). Ресурсы в CR изменены относительно дефолта чарта: 100m/128Mi в запросе вместо 500m/100Mi и 1/512Mi в лимите на под пулера.

**Дополнительно.** О стабильности Zalando в production и о том, как на кластеры влияет DCS, — статья Фланта [«Несколько слов о стабильности работы Zalando Postgres Operator в production: различные проблемы DCS»](https://habr.com/ru/companies/flant/articles/1116716/). В ней разобраны демоут лидера при деградации Kubernetes API server, переход на выделенный etcd и режим `failsafe_mode`, в котором Patroni не снимает лидера, пока реплики отвечают. В стенде `enable_patroni_failsafe_mode` не включён: проверяется штатное поведение при отказе пода, а деградацию API server сценарии не воспроизводят.

### Оператор Percona

```bash
helm repo add percona https://percona.github.io/percona-helm-charts/
helm repo update
helm install pg-operator percona/pg-operator \
  --version 3.1.1 -n percona --create-namespace \
  -f helm/percona/values.yaml

kubectl apply -f operators/percona/postgres-cluster.yaml -n postgresql-lab-a
```

pgBouncer в CR включён и работает в трёх репликах; режим — `session`, как и у остальных трёх вариантов. PDB для pgBouncer оператор создаёт сам из `proxy.pgBouncer.minAvailable`; в CR стоит `2`, и при трёх репликах это тот же бюджет, что `maxUnavailable: 1` у остальных вариантов: вытеснить можно только один под. Дефолт оператора — `1`, он разрешает вытеснить два пода из трёх. Подключение выполняется пользователем `lab` к базе `lab`, и `sslmode=require` обязателен — без него pgBouncer отвечает `SSL required`. Пароль берётся из секрета, который оператор создаёт сам:

```bash
PGPASS=$(kubectl get secret percona-pguser-lab -n postgresql-lab-a \
  -o jsonpath='{.data.password}' | base64 -d)
kubectl exec -n postgresql-lab-a "$(kubectl get pod -n postgresql-lab-a \
  -l postgres-operator.crunchydata.com/role=primary \
  -o jsonpath='{.items[0].metadata.name}')" -c database -- \
  env PGPASSWORD="$PGPASS" psql \
  "host=percona-pgbouncer user=lab dbname=lab sslmode=require" \
  -c 'select current_user;'
```

Роль пода задаётся меткой `postgres-operator.crunchydata.com/role=primary`; `role=master` в 3.1.1 не встречается, и выборка по ней возвращает пустой список.

В CR явно задан `server_login_retry: "1"` для pgBouncer — обход [Percona issue #1850](issues.md). Поведение и задержка с настройкой — в разделе [«Результаты прогона»](failover.md#результаты-прогона).

### Оператор StackGres

```bash
helm repo add stackgres-charts \
  https://stackgres.io/downloads/stackgres-k8s/stackgres/helm/
helm repo update
helm install stackgres-operator stackgres-charts/stackgres-operator \
  --version 1.19.8 -n stackgres --create-namespace \
  -f helm/stackgres/values.yaml

kubectl apply -f operators/stackgres/instance-profile.yaml -n postgresql-lab-a
kubectl apply -f operators/stackgres/postgres-config.yaml -n postgresql-lab-a
kubectl apply -f operators/stackgres/pooling-config.yaml -n postgresql-lab-a
kubectl apply -f operators/stackgres/postgres-cluster.yaml -n postgresql-lab-a
kubectl apply -f operators/stackgres/poddisruptionbudget.yaml -n postgresql-lab-a
```

Чарт ставит только оператор: REST API, веб-консоль и collector в `helm/stackgres/values.yaml` выключены. Кластер описывается CR `SGCluster`: три инстанса, PostgreSQL 18.7, `SGInstanceProfile` с лимитом 3 CPU / 4 ГиБ, `SGPostgresConfig` с `shared_buffers = 1GB` и `max_connections = 400`, `SGPoolingConfig` с `pool_mode = session`, `default_pool_size = 270` и `max_client_conn = 400`.

[StackGres](https://github.com/ongres/stackgres) раскладывает поды по зонам через `pods.scheduling.topologySpreadConstraints`, а запросы уменьшает через `pods.resources.containers`: без этого production-профиль ставит запрос равным лимиту и каждый под с базой просил бы 3 CPU / 4 ГиБ. Сервис `stackgres:5432` ведёт через Envoy в PgBouncer sidecar, реплики доступны через `stackgres-replicas`; отдельного порта для прямого PostgreSQL у сервиса нет — порт 5433 в сервисе предназначен для репликации. PgBouncer — sidecar, отдельных подов пулера нет. TLS включён по умолчанию с самоподписанным сертификатом, поэтому клиент подключается с `sslmode=require`. Пользователя `lab` оператор не создаёт — стенд ходит суперпользователем `postgres`, пароль лежит в секрете `stackgres` (ключ `superuser-password`).

PDB оператор для `SGCluster` не создаёт, поэтому бюджет на три пода добавлен отдельным манифестом `operators/stackgres/poddisruptionbudget.yaml` (`maxUnavailable: 1`). PVC удаляются вместе с CR: для StatefulSet задана политика удаления PVC при удалении (`whenDeleted: Delete`), а у PVC есть ownerReference на `SGCluster`.
