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

## Состав подов, spread, PDB и ресурсы

Четыре варианта — четыре оператора. [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator), [Percona](https://github.com/percona/percona-postgresql-operator) и [StackGres](https://github.com/ongres/stackgres) управляют кластером через CR (Custom Resource) и переключают лидера сами. Пулер есть у всех четырёх, и у каждого он родной: отдельный CR `Pooler` у CloudNativePG, секция `connectionPooler` в CR кластера у Zalando, `proxy.pgBouncer` у Percona и sidecar `pgbouncer` в поде с базой у StackGres.

| Вариант | Поды с данными | Всего подов |
|---|---|---|
| [`cnpg`](https://github.com/cloudnative-pg/cloudnative-pg) — оператор CloudNativePG 1.31.0 | 3 | 6 (3 PostgreSQL + 3 pgBouncer) |
| [`zalando`](https://github.com/zalando/postgres-operator) — оператор Zalando 2.0.3, Spilo + Patroni | 3 | 6 (3 PostgreSQL + 3 pgBouncer) |
| [`percona`](https://github.com/percona/percona-postgresql-operator) — оператор Percona 3.1.1, PGO-форк + Patroni | 3 | 6 (3 PostgreSQL + 3 pgBouncer) |
| [`stackgres`](https://github.com/ongres/stackgres) — оператор StackGres 1.19.8, Patroni + sidecar-контейнеры | 3 | 3 (PgBouncer и служебные контейнеры в поде с базой) |

Всего 21 под с данными и пулерами плюс по одному поду каждого оператора в своих namespace.

Схема для `cnpg`, `zalando` и `percona` — 240 клиентов, сервис пулера, три отдельных пода PgBouncer с пулом по 90 и три пода PostgreSQL: [Расположение подов](pods-separate-pooler.svg) и раздел [«Что сравнивается»](../README.md#что-сравнивается).

Итог: `3 пула × 90 = 270` серверных соединений.

Схема для `stackgres` — три пода PostgreSQL, PgBouncer и Envoy как sidecar внутри пода: [Расположение подов для StackGres](pods-stackgres.svg) и раздел [«Что сравнивается»](../README.md#что-сравнивается).

Итог: `1 пул × 270 = 270` серверных соединений.

Зачем Envoy: PgBouncer в поде StackGres слушает Unix-сокет, а не TCP-порт на pod IP, поэтому Service `stackgres:5432` попадает в сетевой вход пода — Envoy, который принимает соединение и передаёт его локальному PgBouncer по сокету. Подробнее — в [архитектуре StackGres](https://stackgres.io/doc/latest/intro/architecture/).

Почему пул выбран именно таким и сколько соединений нужно профилю из 240 клиентов — в разделе [«Режим пулера: session и transaction»](benchmarks.md#режим-пулера-session-и-transaction).

### Разложение по зонам — поды PostgreSQL

Во всех вариантах `whenUnsatisfiable: DoNotSchedule` и `maxSkew: 1`.

| Вариант | Механизм | `topologyKey` |
|---|---|---|
| `cnpg` | `topologySpreadConstraints`, две записи | `topology.kubernetes.io/zone`, `kubernetes.io/hostname` |
| `zalando` | `topologySpreadConstraints`, две записи | `topology.kubernetes.io/zone`, `kubernetes.io/hostname` |
| `percona` | `topologySpreadConstraints`, две записи | `topology.kubernetes.io/zone`, `kubernetes.io/hostname` |
| `stackgres` | `topologySpreadConstraints` по зоне; anti-affinity по хосту даёт профиль `production` (значение по умолчанию, в CR не задано) | `topology.kubernetes.io/zone` |

При отказе зоны под остаётся `Pending`: зональный PVC не монтируется в других зонах. Подробнее — в разделе [«Отказ пода, узла и зоны»](failover.md#отказ-пода-узла-и-зоны).

### Разложение по зонам — пулер

| Вариант | Механизм | `topologyKey` | `whenUnsatisfiable` | `maxSkew` |
|---|---|---|---|---|
| `cnpg` | `topologySpreadConstraints` | `topology.kubernetes.io/zone` | `DoNotSchedule` | 1 |
| `zalando` | ограничения по зоне нет: оператор не прокидывает `spec.topologySpreadConstraints` в Deployment пулера ([#3273](https://github.com/zalando/postgres-operator/issues/3273)), все три реплики могут оказаться в одной зоне | — | — | — |
| `percona` | `podAntiAffinity` с `requiredDuringSchedulingIgnoredDuringExecution` только по зоне, без хоста | зона | — (anti-affinity) | — |
| `stackgres` | отдельных подов нет: PgBouncer — sidecar в поде с базой и наследует его планирование | `topology.kubernetes.io/zone` | `DoNotSchedule` | 1 |

У пулера нет PVC, поэтому после отказа зоны под пересоздаётся в живой зоне и не остаётся `Pending`; исключение — Zalando, где spread в Deployment пулера не применяется. Подробнее — в разделе [«Отказ пода, узла и зоны»](failover.md#отказ-пода-узла-и-зоны).

### PDB

Бюджет ограничивает только добровольное вытеснение при `drain`; к отказу зоны он не относится.

**PDB — поды PostgreSQL.**

| Вариант | Кто создаёт | Поле | Значение | Селектор |
|---|---|---|---|---|
| `cnpg` | оператор, два PDB | `minAvailable` | реплики — `instances - 2` (1 при трёх подах), primary — 1 | `cnpg.io/cluster: cnpg`; у primary дополнительно `cnpg.io/instanceRole: primary` |
| `zalando` | оператор, два PDB | `minAvailable` / `maxUnavailable` | primary — 1, критические операции — 0 | `spilo-role: master`; `critical-operation: "true"` |
| `percona` | PGO | `minAvailable` | 1 | `postgres-operator.crunchydata.com/cluster: percona`, `postgres-operator.crunchydata.com/data: postgres` |
| `stackgres` | отдельный манифест | `maxUnavailable` | 1 | `app: StackGresCluster`, `stackgres.io/cluster-name: stackgres`, `stackgres.io/cluster: "true"` |

**PDB — пулер.**

| Вариант | Кто создаёт | Поле | Значение |
|---|---|---|---|
| `cnpg` | отдельный манифест | `maxUnavailable` | 1 |
| `zalando` | отдельный манифест | `maxUnavailable` | 1 |
| `percona` | PGO из `proxy.pgBouncer.minAvailable` | `minAvailable` | 2 |
| `stackgres` | отдельных подов нет: PgBouncer — sidecar и вытесняется вместе с подом, поэтому наследует PDB подов с базой | `maxUnavailable` | 1 |

**PDB и `drain`.** PDB `cnpg-primary` (`minAvailable: 1` на одном поде) и PDB мастера [Zalando](https://github.com/zalando/postgres-operator) (`disruptionsAllowed: 0`) не дают выселить лидера, поэтому `drain` узла с primary встаёт. PDB `postgres-zalando-critical-op-pdb` (`maxUnavailable: 0`) у Zalando не матчит селектором `critical-operation: "true"` ни одного пода и на `drain` не влияет.

### Ресурсы и раскладка

Все четыре варианта на стенде помещаются с запасом: суммарные запросы подов данных и пулеров — около 2,6 CPU и 14,4 ГиБ, это меньше общего объёма кластера. При строгих spread-ограничениях каждый вариант занимает по одному поду в каждой зоне, поэтому на каждом узле должно найтись место под 4 пода данных и, как правило, по пулеру от трёх вариантов: у [StackGres](https://github.com/ongres/stackgres) пулер — sidecar и отдельного пода не занимает. Если хотя бы на одном узле памяти не хватит, под этого варианта останется `Pending`, а не съедет в другую зону. Запас есть и под замену пода при `drain`, и под нагрузочный профиль. Отказ зоны не требует сокращать набор вариантов: поды с зональными PVC из отказавшей зоны остаются `Pending` и место на живых узлах не занимают, а восемь подов данных и пулеры на четырёх оставшихся узлах запрашивают около 2 CPU и 10 ГиБ — меньше, чем при штатной раскладке. Диск привязан к зоне, поэтому такой под не переезжает и остаётся `Pending`, пока узел не вернётся.

**Память.** Requests подов данных — 1 ГиБ у CloudNativePG, Zalando и Percona и 1,34 ГиБ у StackGres (сумма шести контейнеров); лимит контейнера с PostgreSQL — 4 ГиБ у всех. Пулеры запрашивают 128 МиБ при лимите 512 МиБ; у StackGres PgBouncer — sidecar с 128 МиБ запроса и 512 МиБ лимита. Запас нужен на `shared_buffers = 1GB` и 400 соединений: профиль на 240 клиентов работает при 1 ГиБ буферов и 4 ГиБ лимита.

**Ресурсы подов.** У трёх операторов с отдельным пулером лимиты одинаковые: под данных ограничен 3 CPU / 4 ГиБ, пулер — 1 CPU / 512 МиБ; запрос памяти у CloudNativePG 1 ГиБ, у Zalando и Percona — тоже 1 ГиБ (у Zalando и Percona он задан явно в CR, `spec.resources`; `configPostgresPodResources` в `helm/zalando/values.yaml` задаёт только дефолты оператора, которые CR перекрывает). [StackGres](https://github.com/ongres/stackgres) считает иначе: в поде с базой шесть контейнеров, поэтому в таблице указан суммарный запрос и лимит пода, а отдельных подов пулера нет; лимит 3 CPU / 4 ГиБ стоит только у `patroni`, PgBouncer sidecar ограничен 1 CPU / 512 МиБ. У Zalando и Percona в под с базой добавлен sidecar `postgres-exporter` (10m / 32Mi запроса, 100m / 128Mi лимита); у CloudNativePG и StackGres экспортёр уже входит в под, отдельного контейнера не добавляется.

| Вариант | Request, под данных | Limit, под данных | Request, pgBouncer | Limit, pgBouncer | Request, все поды варианта | Limit, все поды варианта |
|---|---|---|---|---|---|---|
| `cnpg` | 100m / 1Gi | 3 / 4Gi | 100m / 128Mi | 1 / 512Mi | 600m / 3,38 ГиБ | 12 / 13,5 ГиБ |
| `zalando` | 110m / 1,03 ГиБ | 3,1 / 4,13 ГиБ | 100m / 128Mi | 1 / 512Mi | 630m / 3,47 ГиБ | 12,3 / 13,88 ГиБ |
| `percona` | 110m / 1,03 ГиБ | 3,1 / 4,13 ГиБ | 100m / 128Mi | 1 / 512Mi | 630m / 3,47 ГиБ | 12,3 / 13,88 ГиБ |
| `stackgres` | 250m / 1,34 ГиБ (шесть контейнеров) | 4 / 4,5 ГиБ | sidecar в поде | sidecar в поде | 750m / 4,03 ГиБ (3 пода) | 12 / 13,5 ГиБ |

При spread на узел приходится 4 пода данных и, как правило, 3 пулера — около 870m CPU и 4,8 ГиБ запросов. Пулер добавляет к трём подам данных ещё три: +300m CPU и +384 МиБ запроса на вариант. На три варианта с отдельными пулерами — 18 подов, 1,9 CPU и 10,3 ГиБ в запросах, 36,6 CPU и 41,3 ГиБ в лимитах; StackGres добавляет 750m / 4,03 ГиБ запросов и 12 CPU / 13,5 ГиБ лимитов на три пода. Сверх подов вариантов у каждого оператора идёт под оператора (50m / 128Mi запроса, 300m / 256Mi лимита; у StackGres — 50m / 128Mi и 500m / 512Mi).

Класс хранения задан явно — `yc-network-ssd`: default StorageClass в кластере `yc-network-hdd`, и без явного класса диски всех вариантов оказались бы на HDD. У операторов PVC — на каждый под с данными; пулеру диск не нужен. В манифестах PVC — 20 ГиБ.

Образы закреплены тегом или digest — плавающих `latest` нет. [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator) фиксируют тег или тег сборки Spilo, [StackGres](https://github.com/ongres/stackgres) — тегом сборки `patroni` (`v4.1.5-pg18.7-build-6.60`), внутри которой лежат PostgreSQL и Patroni. Почему в стенд не вошли [Bitnami-чарты](https://github.com/bitnami/charts/tree/main/bitnami/postgresql) и [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/postgres) — в [docs/untested.md](untested.md).

## Функциональность и версия

```bash
# Версия сервера
kubectl exec -n postgresql-lab-a cnpg-1 -- \
  psql -U postgres -c 'SHOW server_version;'
kubectl exec -n postgresql-lab-a zalando-0 -- \
  psql -U postgres -c 'SHOW server_version;'
kubectl exec -n postgresql-lab-a "$(kubectl get pod -n postgresql-lab-a \
  -l postgres-operator.crunchydata.com/cluster=percona,postgres-operator.crunchydata.com/role=primary \
  -o jsonpath='{.items[0].metadata.name}')" -- \
  psql -U postgres -c 'SHOW server_version;'
kubectl exec -n postgresql-lab-a stackgres-0 -c postgres-util -- \
  psql -U postgres -c 'SHOW server_version;'
```

Базовые команды и поведение:

```bash
kubectl exec -n postgresql-lab-a cnpg-1 -- \
  psql -U postgres -c "CREATE TABLE IF NOT EXISTS lab(id serial primary key, v text);"
kubectl exec -n postgresql-lab-a cnpg-1 -- \
  psql -U postgres -c "INSERT INTO lab(v) VALUES ('hello'); SELECT * FROM lab;"
```

Сравнивайте одинаковые запросы на одинаковых данных: `SHOW server_version`, `SHOW shared_buffers`, `SHOW max_connections`, время `CREATE INDEX` и `VACUUM`, `pg_stat_replication` на мастере, поведение `COPY`, расширения из образа (`SELECT * FROM pg_available_extensions`).

Полезные команды по вариантам:

```bash
# CloudNativePG: статус кластера и роли подов
kubectl get cluster -n postgresql-lab-a cnpg
kubectl get pods -n postgresql-lab-a -l cnpg.io/cluster=cnpg \
  -L cnpg.io/instanceRole

# Zalando/Patroni: кто лидер
kubectl exec -n postgresql-lab-a zalando-0 -- \
  patronictl -c /home/postgres/postgres.yml list

# Percona: статус и роли
kubectl get perconapgcluster -n postgresql-lab-a percona
kubectl get pods -n postgresql-lab-a \
  -l postgres-operator.crunchydata.com/cluster=percona \
  -L postgres-operator.crunchydata.com/role

# StackGres: статус и роли
kubectl get sgcluster -n postgresql-lab-a stackgres
kubectl get pods -n postgresql-lab-a \
  -l app=StackGresCluster,stackgres.io/cluster-name=stackgres \
  -L role
```

**Версии сервера** (`SHOW server_version`; `shared_buffers` / `max_connections` — значения из манифестов: 1GB / 400 у всех четырёх):

| Вариант | Версия | `shared_buffers` / `max_connections` |
|---|---|---|
| `cnpg` | 18.7 (Debian 18.7-1.pgdg13+5) | 1GB / 400 |
| `zalando` | 18.3 (Ubuntu 18.3-1.pgdg22.04+1) | 1GB / 400 |
| `percona` | 18.7, Percona Server for PostgreSQL 18.7.1 | 1GB / 400 |
| `stackgres` | 18.7 (OnGres 18.7-build-6.60) | 1GB / 400 |

**Запись и чтение.** Все четыре варианта проходят `CREATE TABLE`, `INSERT` и `SELECT count(*)` через пулер. У всех четырёх в `pg_stat_replication` одна `sync`- и одна `async`-запись при строгой синхронной репликации.

## Актуальность версий

Фиксируйте в таблице: версию сервера из `SHOW server_version`, версию чарта (`helm list`), дату релиза образа и дату последнего коммита оператора. Отдельно отметьте, как быстро вендор подтягивает CVE и новые мажорные версии.

| Компонент | В стенде | Актуально | Что в релизе |
|---|---|---|---|
| PostgreSQL | 18.7 (у Zalando — 18.3) | 18.7 | 18.7 — релиз 2026-11-12 |
| [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) | 1.31.0 | 1.31.0 | релиз 2026-12-10; в стенде образ `18.7-system-trixie` закреплён; `CONNECT` отозван у `PUBLIC`, `lab` владеет базой |
| [Zalando Postgres Operator](https://github.com/zalando/postgres-operator) | 2.0.3, [Spilo](https://github.com/zalando/spilo) 18:4.1-p2 | 2.0.3 | релиз 2026-10-02; Spilo собран с PostgreSQL 18.3; отдельного тега на 18.7 нет |
| [Percona Operator for PostgreSQL](https://github.com/percona/percona-postgresql-operator) | 3.1.1, образ 18.7.1-3, pgBouncer 1.26.1-5 | 3.1.1 | релиз 2026-12-01; исправление pause/resume pgBouncer 1.26 |
| [StackGres](https://github.com/ongres/stackgres) | 1.19.8, образ `patroni` 4.1.5-pg18.7-build-6.60 | 1.19.8 | релиз 2026-12-17; PostgreSQL 18.7 доступен с 1.19.6 |

Расхождение по вине вендора одно: у [Zalando](https://github.com/zalando/postgres-operator) точный минор задаёт сборка [Spilo](https://github.com/zalando/spilo), а не тег оператора. `spilo-18:4.1-p2` — это 18.3, хотя версия PostgreSQL в CR указывается мажором `18`; отдельного тега на 18.7 нет. У вендора открыты запросы на новые образы: [#1244](https://github.com/zalando/spilo/issues/1244) (CVE-2026-116304, исправлен в 18.7) и [#1215](https://github.com/zalando/spilo/issues/1215) (CVE-2026-15742).
