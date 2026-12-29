# Стенд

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

В CR явно задан `server_login_retry: "1"` для pgBouncer. С дефолтом 15 с пулер после неудачного входа на старый primary ждёт до 15 с, прежде чем идти на уже повышенный, и запись через `percona-pgbouncer` встаёт на 5–20 с позже прямого сервиса; клиент при этом видит не «сервер недоступен», а `FATAL: SSL required` ([Percona](https://github.com/percona/percona-postgresql-operator) issue [#1850](https://github.com/percona/percona-postgresql-operator/issues/1850)). С `server_login_retry = 1` окно через пулер сокращается до прямого плюс единицы секунд — замеры в разделе «Результаты прогона».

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

### Ресурсы и раскладка

Все четыре варианта на стенде помещаются с запасом: суммарные запросы подов данных и пулеров — около 2,6 CPU и 14,4 ГиБ, это меньше общего объёма кластера. При строгих spread-ограничениях каждый вариант занимает по одному поду в каждой зоне, поэтому на каждом узле должно найтись место под 4 пода данных и, как правило, по пулеру от трёх вариантов: у [StackGres](https://github.com/ongres/stackgres) пулер — sidecar и отдельного пода не занимает. Если хотя бы на одном узле памяти не хватит, под этого варианта останется `Pending`, а не съедет в другую зону. Запас есть и под замену пода при `drain`, и под нагрузочный профиль. Отказ зоны не требует сокращать набор вариантов: поды с зональными PVC из отказавшей зоны остаются `Pending` и место на живых узлах не занимают, а восемь подов данных и пулеры на четырёх оставшихся узлах запрашивают около 2 CPU и 10 ГиБ — меньше, чем при штатной раскладке. Диск привязан к зоне, поэтому такой под не переезжает и остаётся `Pending`, пока узел не вернётся.

**Ресурсы подов.** У трёх операторов с отдельным пулером лимиты одинаковые: под данных ограничен 3 CPU / 4 ГиБ, пулер — 1 CPU / 512 МиБ; запрос памяти у CloudNativePG 1 ГиБ, у Zalando и Percona — тоже 1 ГиБ (у Zalando и Percona он задан явно в CR, `spec.resources`; `configPostgresPodResources` в `helm/zalando/values.yaml` задаёт только дефолты оператора, которые CR перекрывает). [StackGres](https://github.com/ongres/stackgres) считает иначе: в поде с базой шесть контейнеров, поэтому в таблице указан суммарный запрос и лимит пода, а отдельных подов пулера нет; лимит 3 CPU / 4 ГиБ стоит только у `patroni`, PgBouncer sidecar ограничен 1 CPU / 512 МиБ. У Zalando и Percona в под с базой добавлен sidecar `postgres-exporter` (10m / 32Mi запроса, 100m / 128Mi лимита); у CloudNativePG и StackGres экспортёр уже входит в под, отдельного контейнера не добавляется.

| Вариант | Request, под данных | Limit, под данных | Request, pgBouncer | Limit, pgBouncer | Request, все поды варианта | Limit, все поды варианта |
|---|---|---|---|---|---|---|
| `cnpg` | 100m / 1Gi | 3 / 4Gi | 100m / 128Mi | 1 / 512Mi | 600m / 3,38 ГиБ | 12 / 13,5 ГиБ |
| `zalando` | 110m / 1,03 ГиБ | 3,1 / 4,13 ГиБ | 100m / 128Mi | 1 / 512Mi | 630m / 3,47 ГиБ | 12,3 / 13,88 ГиБ |
| `percona` | 110m / 1,03 ГиБ | 3,1 / 4,13 ГиБ | 100m / 128Mi | 1 / 512Mi | 630m / 3,47 ГиБ | 12,3 / 13,88 ГиБ |
| `stackgres` | 250m / 1,34 ГиБ (шесть контейнеров) | 4 / 4,5 ГиБ | sidecar в поде | sidecar в поде | 750m / 4,03 ГиБ (3 пода) | 12 / 13,5 ГиБ |

При spread на узел приходится 4 пода данных и, как правило, 3 пулера — около 870m CPU и 4,8 ГиБ запросов. Пулер добавляет к трём подам данных ещё три: +300m CPU и +384 МиБ запроса на вариант. На три варианта с отдельными пулерами — 18 подов, 1,9 CPU и 10,3 ГиБ в запросах, 36,6 CPU и 41,3 ГиБ в лимитах; StackGres добавляет 750m / 4,03 ГиБ запросов и 12 CPU / 13,5 ГиБ лимитов на три пода. Сверх подов вариантов у каждого оператора идёт под оператора (50m / 128Mi запроса, 300m / 256Mi лимита; у StackGres — 50m / 128Mi и 500m / 512Mi).
