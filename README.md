# k8s-postgresql-lab

Стенд проверяет, как решения для запуска PostgreSQL в Kubernetes переживают отказы. Terraform поднимает управляемый кластер в Yandex Cloud, Helm-чарт и CR-манифесты разворачивают четыре варианта рядом, и каждый проходит одинаковые проверки: функциональность, отказ primary, PDB и плановое обслуживание. Отказ узла и отказ зоны — отдельные воспроизводимые сценарии: их результаты публикуются отдельно и не выводятся из отказа пода.

Рассматриваются четыре оператора — [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) ([Spilo](https://github.com/zalando/spilo) + [Patroni](https://github.com/patroni/patroni)), [Percona](https://github.com/percona/percona-postgresql-operator) (PGO + Patroni) и [StackGres](https://github.com/ongres/stackgres) (Patroni + PgBouncer и служебные sidecar). Кроме отказоустойчивости, варианты сравниваются по функциональности и актуальности версии, потреблению ресурсов и ограничениям при эксплуатации.

Дальше в статье — команды установки и проверок, ожидаемое поведение при отказах и результаты живого прогона: версии серверов, время переключения primary, TPS и память подов. Живой прогон прошли все четыре варианта: [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator), [Percona](https://github.com/percona/percona-postgresql-operator) и [StackGres](https://github.com/ongres/stackgres) развернулись и прошли проверки из «Сценариев сравнения», а замеры и ограничения собраны в разделе «Результаты прогона». Повторить прогон можно скриптами из `e2e/` (см. «E2E-прогон») или расширить новыми сценариями.

## Что разворачивается

Четыре варианта — четыре оператора. [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator), [Percona](https://github.com/percona/percona-postgresql-operator) и [StackGres](https://github.com/ongres/stackgres) управляют кластером через CR и переключают лидера сами. Пулер есть у всех четырёх, и у каждого он родной: отдельный CR `Pooler` у CloudNativePG, секция `connectionPooler` в CR кластера у Zalando, `proxy.pgBouncer` у Percona и sidecar `pgbouncer` в поде с базой у StackGres.

| Вариант | Режим | Поды с данными | Всего подов | PostgreSQL в стенде |
|---|---|---|---|---|
| [`postgres-cnpg`](https://github.com/cloudnative-pg/cloudnative-pg) — оператор CloudNativePG 1.30.2 | управляемый кластер, автоfailover, pgBouncer | 3 (primary + 2 реплики) | 6 (3 PostgreSQL + 3 pgBouncer) | 18.7 |
| [`postgres-zalando`](https://github.com/zalando/postgres-operator) — оператор Zalando 2.0.3, Spilo + Patroni | управляемый кластер, автоfailover, pgBouncer | 3 | 6 (3 PostgreSQL + 3 pgBouncer) | 18.3 (Spilo 18:4.1-p2) |
| [`postgres-percona`](https://github.com/percona/percona-postgresql-operator) — оператор Percona 3.1.1, PGO-форк + Patroni | управляемый кластер, автоfailover, pgBouncer | 3 | 6 (3 PostgreSQL + 3 pgBouncer) | 18.7.1 |
| [`postgres-stackgres`](https://github.com/ongres/stackgres) — оператор StackGres 1.19.7, Patroni + sidecar-контейнеры | управляемый кластер, автоfailover, pgBouncer sidecar | 3 | 3 (PgBouncer и служебные контейнеры в поде с базой) | 18.7 |

Всего подов — поды с данными и отдельные поды пулеров. Поды контроллеров в подсчёт не входят: [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator), [Percona](https://github.com/percona/percona-postgresql-operator) и [StackGres](https://github.com/ongres/stackgres) добавляют по одному поду в свои namespace. Три варианта с отдельными пулерами вместе — 18 подов, [StackGres](https://github.com/ongres/stackgres) добавляет три пода без отдельных пулеров: всего 21. Расчёт памяти на узле 4 vCPU / 32 ГБ, раскладка при жёстком spread и ограничение нагрузочного профиля — в разделе «Установка вариантов».

**Пулер.** У трёх вариантов — три отдельные реплики [pgBouncer](https://github.com/pgbouncer/pgbouncer), столько же, сколько подов с данными; у [StackGres](https://github.com/ongres/stackgres) PgBouncer — sidecar в каждом из трёх подов с базой, отдельных подов пулера нет. Режим везде `session`. Жёсткий зональный spread задан у всех четырёх вариантов: у [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Percona](https://github.com/percona/percona-postgresql-operator) и [StackGres](https://github.com/ongres/stackgres) — в CR, у [Zalando](https://github.com/zalando/postgres-operator) — через `topologySpreadConstraints` в CR.

Режим `session` выбран для одинаковых условий замера: у [Zalando](https://github.com/zalando/postgres-operator) в дефолте `transaction`, у [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) режим задаётся в CR, PGO собирает `pgbouncer.ini` с `pool_mode = session` и отдельного поля в CR не имеет, а [StackGres](https://github.com/ongres/stackgres) получает `pool_mode` через `SGPoolingConfig`, хотя у PgBouncer значение по умолчанию и так `session`. `transaction` даёт настоящее мультиплексирование, но ломает состояние сессии и подготовленные выражения — это отдельный сценарий, а не базовый. Размер пула: 60 серверных соединений на реплику у CloudNativePG и Percona (3 × 60 = 180 на вариант), у Zalando оператор делит `max_db_connections = 360` на три реплики и берёт половину — 60 на реплику с потолком 180 на кластер, у StackGres — 180 на PgBouncer primary-пода. Запись у StackGres идёт только через PgBouncer того пода, который сейчас primary, поэтому его пул должен покрывать всех клиентов один. Нагрузочный профиль открывает 160 клиентов по 32 на каждом из пяти узлов без primary, и в режиме `session` каждый держит серверное соединение: при прежних пулах 20/10/70 у CloudNativePG, Zalando и StackGres клиенты получали `query_wait_timeout` и обрывались, а у Percona путь через пулер не поднимался из-за startup-параметра `options` со `statement_timeout`. `max_connections = 400` оставляет запас на прямые клиентские подключения и этот профиль.

Для сравнения выбран PostgreSQL 18.7 — последний минор ветки 18 (релиз 2026-11-12). Upstream 19.0 вышел 2026-11-19; в стенде он не запущен, чтобы сравнивать одинаковый минор: [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) 1.30 поставляет 18.7, [Spilo](https://github.com/zalando/spilo) собран с 18.3, [Percona](https://github.com/percona/percona-postgresql-operator) 3.1.1 уже умеет 19.0.1 (образ 19.0.1-2), но здесь запущен 18.7 (образ 18.7.1-2), а [StackGres](https://github.com/ongres/stackgres) 1.19.6+ поставляет 18.7. Поэтому в таблице две колонки: что реально запустится и насколько упаковка отстаёт от upstream.

### Состав подов

| Вариант | Поды | Контейнеры | PDB | Разложение по зонам |
|---|---|---|---|---|
| `postgres-cnpg` | `postgres-cnpg-1..3` и `postgres-cnpg-pooler-*` (3) | `postgres`; у пулера — `pgbouncer` | два PDB с `minAvailable: 1`: для реплик и отдельно для primary; у пулера PDB нет | `topologySpreadConstraints` по зоне и хосту, `DoNotSchedule`; у пулера — по зоне |
| `postgres-zalando` | `postgres-zalando-0..2` и `postgres-zalando-pooler-*` (3) | `postgres`; у пулера — `pgbouncer` | PDB с `minAvailable: 1` выбирает только под с `spilo-role: master`, поэтому eviction лидера запрещён; плюс PDB `maxUnavailable: 0` для критических операций; у пулера PDB нет | `topologySpreadConstraints` по зоне и хосту, `DoNotSchedule`; пулер раскладывает планировщик |
| `postgres-percona` | `postgres-percona-instance1-*` (3) и `postgres-percona-pgbouncer-*` (3) | `database` и служебные; у pgBouncer — `pgbouncer` | два PDB с `minAvailable: 1`: для PostgreSQL (3 пода, допускается 2 eviction) и для pgBouncer | spread у PostgreSQL-подов; pgBouncer — жёсткая anti-affinity по зоне |
| `postgres-stackgres` | `postgres-stackgres-0..2` | `patroni` (PostgreSQL и Patroni), `envoy`, `pgbouncer`, `postgres-util`, `prometheus-postgres-exporter`, `cluster-controller` | PDB с `maxUnavailable: 1` на три пода создаётся отдельным манифестом `operators/stackgres/poddisruptionbudget.yaml` | `topologySpreadConstraints` по зоне, `DoNotSchedule`, плюс anti-affinity по хосту из production-профиля |

Класс хранения задан явно — `yc-network-ssd`: default StorageClass в кластере `yc-network-hdd`, и без явного класса диски всех вариантов оказались бы на HDD. У операторов PVC — на каждый под с данными; пулеру диск не нужен.

Образы закреплены тегом или digest — плавающих `latest` нет. [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator) фиксируют тег или тег сборки Spilo, [StackGres](https://github.com/ongres/stackgres) — тегом сборки `patroni` (`v4.1.5-pg18.7-build-6.60`), внутри которой лежат PostgreSQL и Patroni.

[Bitnami-чарты](https://github.com/bitnami/charts/tree/main/bitnami/postgresql) в стенд сознательно не входят: их образы публикуются только как `latest`, без неизменяемых версий в основном репозитории. [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/postgres) не форк [Bitnami](https://github.com/bitnami/charts/tree/main/bitnami/postgresql) и работает на официальном образе `docker.io/postgres` — он исключён по другой причине: повторяет профиль `bitnami/postgresql` без failover (см. «Какие проекты не тестируются и почему»).

## Требования

- Авторизованный `yc` CLI и права создавать сеть, кластер Kubernetes, сервисные аккаунты и IAM-привязки в каталоге.
- Terraform 1.5+.
- `kubectl` и Helm 3.8+ (для OCI-чартов).
- Квоты Yandex Cloud на шесть узлов 4 vCPU / 32 ГБ и один мастер Kubernetes.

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

Узлы должны распределиться по трём зонам, по два в каждой: `terraform` допускает только зоны ADE — `ru-central1-a`, `ru-central1-d` и `ru-central1-e`. Control plane зональный, поэтому отказ зоны с мастером стенд не покрывает (см. «Отказ пода, узла и зоны»).

## Установка вариантов

Рабочие нагрузки кладутся в namespace `postgresql-lab`:

```bash
kubectl create namespace postgresql-lab
```

Паролей в манифестах нет: [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) читает секрет, созданный один раз, [StackGres](https://github.com/ongres/stackgres) генерирует пароли superuser, replication и authenticator при создании кластера. Прочитать пароль можно из секрета:

```bash
# CloudNativePG: пользователь и база создаются из этого секрета при bootstrap
kubectl create secret generic postgres-cnpg-lab -n postgresql-lab \
  --from-literal=username=lab \
  --from-literal=password="$(openssl rand -hex 16)"
```

Пароль суперпользователя [StackGres](https://github.com/ongres/stackgres) (его создаёт оператор):

```bash
kubectl get secret postgres-stackgres -n postgresql-lab \
  -o jsonpath='{.data.superuser-password}' | base64 -d
```

### Оператор CloudNativePG

```bash
helm repo add cnpg https://cloudnative-pg.github.io/charts
helm repo update
helm install cnpg cnpg/cloudnative-pg \
  --version 0.29.2 -n cnpg-system --create-namespace \
  -f helm/postgres-cnpg/values.yaml

kubectl apply -f operators/cnpg/postgres-cluster.yaml
kubectl apply -f operators/cnpg/pooler.yaml
```

Пулер — отдельный CR `Pooler` (`operators/cnpg/pooler.yaml`): три реплики по зонам и сервис `postgres-cnpg-pooler:5432`, который смотрит на primary. Роль `cnpg_pooler_pgbouncer`, функцию `user_search` и сертификат для `auth_query` оператор создаёт сам и убирает, когда пулеров у кластера не остаётся. PDB для пулера оператор не создаёт, поэтому `drain` вытесняет под пулера без бюджета. Подключение — пользователем `lab` с паролем из секрета `postgres-cnpg-lab` и `sslmode=require`; пулер принимает TLS, сертификат выдаёт оператор.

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

Пулер включён в CR кластера секцией `connectionPooler`: три реплики, сервис `postgres-zalando-pooler:5432`. Оператор сам создаёт роль `pooler` и схему `pooler` с функцией `user_lookup` в базе `lab`, приложение ходит пользователем `lab` с паролем из секрета `lab.postgres-zalando.credentials.postgresql.acid.zalan.do`. Клиентские соединения к пулеру только по TLS, поэтому `sslmode=require`. PDB для пулера оператор не создаёт: `enable_pod_disruption_budget` относится только к подам [Spilo](https://github.com/zalando/spilo). Ресурсы в CR уменьшены относительно дефолта чарта: 50m/64Mi в запросе вместо 500m/100Mi на реплику.

### Оператор Percona

```bash
helm repo add percona https://percona.github.io/percona-helm-charts/
helm repo update
helm install pg-operator percona/pg-operator \
  --version 3.1.1 -n percona --create-namespace \
  -f helm/postgres-percona/values.yaml

kubectl apply -f operators/percona/postgres-cluster.yaml
```

pgBouncer в CR включён и работает в трёх репликах; режим — `session`, как и у остальных трёх вариантов. Подключение выполняется пользователем `lab` к базе `lab`, и `sslmode=require` обязателен — без него pgBouncer отвечает `SSL required`. Пароль берётся из секрета, который оператор создаёт сам:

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

Роль пода задаётся меткой `postgres-operator.crunchydata.com/role=primary`; `role=master` в 3.1.1 не встречается, и выборка по ней возвращает пустой список.

В CR явно задан `server_login_retry: "1"` для pgBouncer. С дефолтом 15 с пулер после неудачного входа на старый primary ждёт до 15 с, прежде чем идти на уже повышенный, и запись через `postgres-percona-pgbouncer` встаёт на 5–20 с позже прямого сервиса; клиент при этом видит не «сервер недоступен», а `FATAL: SSL required` ([Percona](https://github.com/percona/percona-postgresql-operator) issue [#1850](https://github.com/percona/percona-postgresql-operator/issues/1850)). С `server_login_retry = 1` окно через пулер сокращается до прямого плюс единицы секунд — замеры в разделе «Результаты прогона».

### Оператор StackGres

```bash
helm repo add stackgres-charts \
  https://stackgres.io/downloads/stackgres-k8s/stackgres/helm/
helm repo update
helm install stackgres-operator stackgres-charts/stackgres-operator \
  --version 1.19.7 -n stackgres --create-namespace \
  -f helm/stackgres/values.yaml

kubectl apply -f operators/stackgres/instance-profile.yaml
kubectl apply -f operators/stackgres/postgres-config.yaml
kubectl apply -f operators/stackgres/pooling-config.yaml
kubectl apply -f operators/stackgres/postgres-cluster.yaml
kubectl apply -f operators/stackgres/poddisruptionbudget.yaml
```

Чарт ставит только оператор: REST API, веб-консоль и collector в `helm/stackgres/values.yaml` выключены. Сертификаты для webhook оператор выпускает сам, [cert-manager](https://github.com/cert-manager/cert-manager) ему не нужен. Кластер описывается CR `SGCluster`: три инстанса, PostgreSQL 18.7, `SGInstanceProfile` с лимитом 2 CPU / 4 ГиБ, `SGPostgresConfig` с `shared_buffers = 1GB` и `max_connections = 400`, `SGPoolingConfig` с `pool_mode = session`, `default_pool_size = 180` и `max_client_conn = 400`.

[StackGres](https://github.com/ongres/stackgres) раскладывает поды по зонам через `pods.scheduling.topologySpreadConstraints`, а запросы уменьшает через `pods.resources.containers`: без этого production-профиль ставит запрос равным лимиту и каждый под с базой просил бы 2 CPU / 4 ГиБ. Сервис `postgres-stackgres:5432` ведёт через Envoy в PgBouncer sidecar, реплики доступны через `postgres-stackgres-replicas`; отдельного порта для прямого PostgreSQL у сервиса нет — порт 5433 в сервисе предназначен для репликации. PgBouncer — sidecar, отдельных подов пулера нет. TLS включён по умолчанию с самоподписанным сертификатом, поэтому клиент подключается с `sslmode=require`. Пользователя `lab` оператор не создаёт — стенд ходит суперпользователем `postgres`, пароль лежит в секрете `postgres-stackgres` (ключ `superuser-password`).

PDB оператор для `SGCluster` не создаёт, поэтому бюджет на три пода добавлен отдельным манифестом `operators/stackgres/poddisruptionbudget.yaml` (`maxUnavailable: 1`). PVC при удалении кластера StackGres не чистит: диски остаются, пока их не удалить вручную.

### Ресурсы и раскладка

Все четыре варианта на шести узлах 4 vCPU / 32 ГБ (`node_cores`, `node_memory`; по два узла в каждой из зон `ru-central1-a`, `ru-central1-d` и `ru-central1-e`) помещаются с запасом: суммарные запросы подов данных и пулеров — около 2,6 CPU и 14 ГиБ на 24 CPU и 192 ГиБ кластера. При жёстких spread-ограничениях каждый вариант занимает по одному поду в каждой зоне, поэтому на каждом узле должно найтись место под 4 пода данных и, как правило, по пулеру от трёх вариантов: у [StackGres](https://github.com/ongres/stackgres) пулер — sidecar и отдельного пода не занимает. Если хотя бы на одном узле памяти не хватит, под этого варианта останется `Pending`, а не съедет в другую зону. Запас есть и под замену пода при `drain`, и под нагрузочный профиль. Для сценариев с отказом зоны запускайте по одному-два варианта и удаляйте предыдущие. Поды с зональными PVC при отказе зоны никуда не переезжают: диск привязан к зоне, поэтому пересозданный под остаётся `Pending`, пока узел не вернётся.

**Ресурсы подов.** У трёх операторов с отдельным пулером лимиты одинаковые: под данных ограничен 2 CPU / 4 ГиБ, пулер — 1 CPU / 512 МиБ; запрос памяти у CloudNativePG 1 ГиБ, у Zalando и Percona — тоже 1 ГиБ (Zalando получает его из `configPostgresPodResources`, иначе производный под вернулся бы к дефолту оператора). [StackGres](https://github.com/ongres/stackgres) считает иначе: в поде с базой шесть контейнеров, поэтому в таблице указан суммарный запрос и лимит пода, а отдельных подов пулера нет; лимит 2 CPU / 4 ГиБ стоит только у `patroni`, PgBouncer sidecar ограничен 1 CPU / 512 МиБ.

| Вариант | Request, под данных | Limit, под данных | Request, pgBouncer | Limit, pgBouncer | Request, все поды варианта | Limit, все поды варианта |
|---|---|---|---|---|---|---|
| `postgres-cnpg` | 100m / 1Gi | 2 / 4Gi | 100m / 128Mi | 1 / 512Mi | 600m / 3,38 ГиБ | 9 / 13,5 ГиБ |
| `postgres-zalando` | 100m / 1Gi | 2 / 4Gi | 100m / 128Mi | 1 / 512Mi | 600m / 3,38 ГиБ | 9 / 13,5 ГиБ |
| `postgres-percona` | 100m / 1Gi | 2 / 4Gi | 100m / 128Mi | 1 / 512Mi | 600m / 3,38 ГиБ | 9 / 13,5 ГиБ |
| `postgres-stackgres` | 250m / 1,34 ГиБ (шесть контейнеров) | 3 / 4,5 ГиБ | sidecar в поде | sidecar в поде | 750m / 4,03 ГиБ (3 пода) | 9 / 13,5 ГиБ |

При spread на узел приходится 4 пода данных и, как правило, 3 пулера — 700m CPU и около 4,4 ГиБ запросов. Пулер добавляет к трём подам данных ещё три: +300m CPU и +384 МиБ запроса на вариант. На три варианта с отдельными пулерами — 18 подов, 1,8 CPU и 10,1 ГиБ в запросах, 27 CPU и 40,5 ГиБ в лимитах; StackGres добавляет 750m / 4,03 ГиБ запросов и 9 / 13,5 ГиБ лимитов на три пода. Сверх подов вариантов у каждого оператора идёт под контроллера (50m / 128Mi запроса, 300m / 256Mi лимита; у StackGres — 50m / 128Mi и 500m / 512Mi).

## Сценарии сравнения

### Функциональность и версия

```bash
# Версия сервера
kubectl exec -n postgresql-lab postgres-cnpg-1 -- \
  psql -U postgres -c 'SHOW server_version;'
kubectl exec -n postgresql-lab postgres-zalando-0 -- \
  psql -U postgres -c 'SHOW server_version;'
kubectl exec -n postgresql-lab "$(kubectl get pod -n postgresql-lab \
  -l postgres-operator.crunchydata.com/cluster=postgres-percona,postgres-operator.crunchydata.com/role=primary \
  -o jsonpath='{.items[0].metadata.name}')" -- \
  psql -U postgres -c 'SHOW server_version;'
kubectl exec -n postgresql-lab postgres-stackgres-0 -c postgres-util -- \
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

# StackGres: статус и роли
kubectl get sgcluster -n postgresql-lab postgres-stackgres
kubectl get pods -n postgresql-lab \
  -l app=StackGresCluster,stackgres.io/cluster-name=postgres-stackgres \
  -L role
```


### Отказ пода, узла и зоны

Отказ пода, отказ узла и отказ зоны — разные события. Их проверяют по отдельности, потому что данные, кворум и control plane переживают их по-разному.

| Что отказывает | Как воспроизвести | Что проверяется | Что этим не проверяется |
|---|---|---|---|
| под PostgreSQL | `kubectl delete pod` или Chaos Mesh `pod-kill` | выборы primary, переподключение клиентов, RPO | потеря узла и диска |
| узел | `kubectl drain` или `yc compute instance stop` | PDB, переезд подов, кворум | длительный отказ зоны |
| зона, сеть | Chaos Mesh `NetworkChaos` `partition` | потеря связи primary с репликами, кворум, окно записи | остановка узлов, kubelet, API server и диска — это не отказ зоны |
| зона, железо | `yc compute instance stop` при `auto_repair = false` | потеря узла, kubelet и диска зоны, PVC `Pending`, возврат зоны | потеря самого диска и зона control plane |
| регион | не воспроизводится | RPO за пределами sync-репликации | нужны бэкапы и PITR |

**Отказ пода.** Удалить под текущего primary и замерить время до появления нового:

```bash
# CloudNativePG: роль видна в метке пода
kubectl get pods -n postgresql-lab -l cnpg.io/cluster=postgres-cnpg \
  -L cnpg.io/instanceRole
kubectl delete pod -n postgresql-lab <под-primary> --wait=false
kubectl get pods -n postgresql-lab -w
```

Для [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator) роль показывает `patronictl list`, у [StackGres](https://github.com/ongres/stackgres) — метка `role=primary`/`role=replica`, которую выставляет Patroni.

**Синхронная репликация.** У всех четырёх вариантов включён строгий синхронный режим ровно на одну реплику: коммит подтверждается на primary и одной реплике, вторая принимает WAL асинхронно. Если sync-реплики нет совсем, запись останавливается, а не уходит молча в async.

| Вариант | Настройка | Кто ведёт sync-роль |
|---|---|---|
| CloudNativePG | `postgresql.synchronous.method: first`, `number: 1`, `dataDurability: required` | PostgreSQL по приоритетному списку; дополнительно `syncReplicaElectionConstraint` с anti-affinity по зоне |
| Zalando | `patroni.synchronous_mode: true`, `synchronous_node_count: 1`, `synchronous_mode_strict: true` | Patroni |
| Percona | `patroni.dynamicConfiguration.synchronous_mode: true`, `synchronous_node_count: 1`, `synchronous_mode_strict: true` | Patroni |
| StackGres | `replication.mode: strict-sync`, `syncInstances: 1` | Patroni |

При потере sync-реплики синхронность переходит на оставшуюся реплику. Дальше поведение зависит от оператора. У Patroni (Zalando, Percona, StackGres) текущая sync-реплика всегда в приоритете: выжившая остаётся sync, а вернувшаяся принимает WAL асинхронно. У CloudNativePG sync получает первая по приоритету (по имени) готовая реплика, поэтому вернувшаяся может снова стать sync. У CloudNativePG дополнительно включён `syncReplicaElectionConstraint` с anti-affinity по `topology.kubernetes.io/zone`: sync-реплика не может оказаться в зоне primary. У Patroni-операторов такого поля нет, там разнесение держится на жёстком зональном spread.

> **ВАЖНО, ОТЛИЧИЕ CLOUDNATIVEPG — ПОСМОТРЕТЬ В БУДУЩЕМ.** У CLOUDNATIVEPG SYNC-РОЛЬ НЕ ЗАКРЕПЛЯЕТСЯ ЗА ВЫЖИВШЕЙ РЕПЛИКОЙ: ОПЕРАТОР СОРТИРУЕТ ГОТОВЫЕ РЕПЛИКИ ПО ИМЕНИ И СТАВИТ `FIRST 1`, ПОЭТОМУ ВЕРНУВШАЯСЯ РЕПЛИКА СНОВА СТАНОВИТСЯ SYNC, А ВЫЖИВШАЯ УХОДИТ В ASYNC. У PATRONI (ZALANDO, PERCONA, STACKGRES) НАОБОРОТ: ТЕКУЩАЯ SYNC-РЕПЛИКА ВСЕГДА В ПРИОРИТЕТЕ, И ВЕРНУВШАЯСЯ ОСТАЁТСЯ ASYNC. ЭТО НЕ ОШИБКА СТЕНДА, А РАЗНИЦА РЕАЛИЗАЦИЙ; ПОЭТОМУ E2E ТРЕБУЕТ «РОВНО ОДНА SYNC И ОДНА ASYNC», А НЕ «ВЕРНУВШАЯСЯ — ASYNC».

**Потеря данных.** До отказа непрерывно писать строки с монотонным счётчиком, после — сравнить подтверждённый и фактически записанный `seq`. Синхронная репликация делает потерю подтверждённых записей при отказе primary невозможной, пока sync-реплика жива: коммит уже лежит на двух узлах. Цена — остановка записи, если sync-реплики нет совсем, и пауза, пока синхронность переходит на оставшуюся реплику.

Жёсткий зональный spread держит по одному поду в каждой зоне, поэтому primary и sync-реплика в одной зоне оказаться не могут. Отказ зоны с sync-репликой не переводит кластер в async: строгий режим ждёт, пока sync-роль перейдёт на реплику из живой зоны, а до этого запись стоит. Если живых реплик не осталось, запись не возобновится до возврата зоны — это осознанный выбор в пользу RPO 0.

Для вывода о высокой нагрузке нужен отдельный профиль: при 4–7 коммитах в секунду окно асинхронной репликации меньше интервала между коммитами, и «потеряно 0» ничего не доказывает. В `e2e/` для этого есть `run.py load` (pgbench: TPS и p50/p95/p99) и писатель с постоянными соединениями в `run.py rpo`.

**Отказ узла.** Остановить один узел (`yc compute instance stop` для инстанса из `yc managed-kubernetes node-group list-nodes`) или удалить его, затем проверить, что поды вернулись, а кворум [Patroni](https://github.com/patroni/patroni) или оператора сохранился. При `node_count = 6` в каждой зоне по два узла, поэтому отказ одного узла не равен отказу зоны: поды переезжают на второй узел той же зоны. По умолчанию `node_auto_repair = true`, то есть `auto_repair` включён: остановленный инстанс может быть пересоздан автоматически. Для длительного отказа зоны `node_auto_repair` надо выключить, иначе стенд проверяет короткий рестарт, а не отказ зоны.

**Отказ зоны.** Есть два разных сценария, и их нельзя смешивать. Сетевой — это `NetworkChaos` `partition` для подов зоны: они теряют связь с остальными, но узлы, kubelet, API server и диски остаются живы. Это **не отказ зоны**, а проверка потери связи primary с репликами: кворум, окно записи и возврат после `duration`; лидерства кластер от одной изоляции не теряет, потому что Lease и лидерский ключ продлеваются через доступный API server. Отказ железа — это `yc compute instance stop` с выключенным `auto_repair`: уходят узел, kubelet и доступ к диску, под с зональным PVC остаётся `Pending`, пока зона не вернётся. Ни один из сценариев не проверяет потерю самого диска.

Control plane Kubernetes (мастер) зональный в `ru-central1-d`: падение этой зоны уносит API server, поэтому автоматического повышения не будет ни у одного варианта. Отказ зоны проверяется на `ru-central1-a` и `ru-central1-e`; отказ `ru-central1-d` — отдельный сценарий, который стенд не покрывает.

**Плановое обслуживание.** `kubectl drain` узла: проверьте PDB, время переезда и потерю данных. У [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator) PDB создаёт оператор. У CloudNativePG и Zalando PDB primary запрещает eviction (`disruptionsAllowed: 0`), поэтому drain узла с лидером сначала требует switchover; у Percona eviction разрешён, лидера переключает Patroni. Бюджет для пулера есть только у Percona (`minAvailable: 1`): CloudNativePG и Zalando PDB для пулера не создают, и его под вытесняется без проверки — из трёх реплик остаются две. PDB не участвует в отказе зоны: он ограничивает только добровольное вытеснение.

### Ожидаемое поведение при отказе

| Вариант | Кто повышает реплику | Отказ пода primary | Отказ железа зоны, где был primary |
|---|---|---|---|
| `postgres-cnpg` | оператор | новый primary; RPO 0, sync-роль переносит PostgreSQL | то же, плюс нужен API server; при отказе зоны с control plane повышения не будет |
| `postgres-zalando` | Patroni | новый лидер; RPO 0 | новый лидер, если control plane доступен; при потере sync-реплики запись ждёт новую |
| `postgres-percona` | Patroni | новый лидер; RPO 0 | то же, плюс нужен API server |
| `postgres-stackgres` | Patroni | новый primary; RPO 0 | то же, плюс нужен API server |

RPO 0 в таблице относится к отказу пода: подтверждённый коммит есть на primary и sync-реплике. При отказе железа зоны этого достаточно, если жива хотя бы одна реплика: строгий режим переводит sync-роль на неё, и запись продолжается после паузы. Если живых реплик не осталось, запись стоит до возврата зоны, поэтому потери подтверждённого нет, но есть простой. Жёсткий spread не позволяет primary и sync-реплике делить зону. Поэтому RPO при отказе зоны измеряется отдельно, остановкой узла, и не выводится из отказа пода. `zone-partition` в этой таблице не участвует: это сетевой сценарий, а не отказ зоны.

### Результаты прогона

**Замеры ниже относятся ко всем четырём вариантам:** `postgres-cnpg`, `postgres-zalando`, `postgres-percona` и `postgres-stackgres`. Каждый прогнан отдельно на одном и том же стенде, чтобы варианты не делили процессор.

Замеры сняты до включения синхронной репликации во всех вариантах: тогда `synchronous_mode` был только у Zalando, а остальные три работали в async. После изменения конфигурации TPS, лаг и окна записи нужно перемерять; таблицы ниже — результат того прогона, а не текущего режима.

Кластер `postgres-lab-e2e`, Kubernetes 1.35.1, зональный мастер в `ru-central1-d`, шесть узлов `rc1a-pg-ibyn`, `rc1a-pg-izux`, `rc1d-pg-etoq`, `rc1d-pg-idin`, `rc1e-pg-egiw` и `rc1e-pg-irys` (4 vCPU / 32 ГБ, по два в `ru-central1-a`, `ru-central1-d` и `ru-central1-e`), публичных IP у узлов нет. Три варианта с отдельными пулерами развернулись по 6 подов, [StackGres](https://github.com/ongres/stackgres) — по 3: 21 под с данными и пулерами вместе. Замеры сняты при включённых пулерах: у CloudNativePG, Zalando и Percona три реплики pgBouncer, у StackGres — sidecar в поде с базой; путь через пулер проверен отдельным нагрузочным профилем, а также в `functional` и `failover`.

**Память.** Requests подов данных — 1 ГиБ у CloudNativePG, Zalando и Percona и 1,34 ГиБ у StackGres (сумма шести контейнеров); лимит контейнера с PostgreSQL — 4 ГиБ у всех. Пулеры запрашивают 128 МиБ при лимите 512 МиБ; у StackGres PgBouncer — sidecar с 128 МиБ запроса и 512 МиБ лимита. Запас нужен на `shared_buffers = 1GB` и 400 соединений: при 512 МБ буферов и 200 соединениях лимита 2 ГиБ хватало впритык, и 160 клиентов профиля упирались в память бэкендов.

**Версии сервера** (`SHOW server_version`; `shared_buffers` / `max_connections` — значения из манифестов: 1GB / 400 у всех четырёх):

| Вариант | Версия | `shared_buffers` / `max_connections` |
|---|---|---|
| `postgres-cnpg` | 18.7 (Debian 18.7-1.pgdg13+5) | 1GB / 400 |
| `postgres-zalando` | 18.3 (Ubuntu 18.3-1.pgdg22.04+1) | 1GB / 400 |
| `postgres-percona` | 18.7, Percona Server for PostgreSQL 18.7.1 | 1GB / 400 |
| `postgres-stackgres` | 18.7 (OnGres 18.7-build-6.60) | 1GB / 400 |

**Запись и чтение.** Все четыре варианта прошли `CREATE TABLE`, `INSERT` и `SELECT count(*)` напрямую через под, через сервис primary и через pgBouncer. У [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Percona](https://github.com/percona/percona-postgresql-operator) и [StackGres](https://github.com/ongres/stackgres) в `pg_stat_replication` по две записи `streaming` (async), у [Zalando](https://github.com/zalando/postgres-operator) — одна `sync` и одна `async` при `synchronous_mode`.

**Переключение primary** (под текущего primary удалён без grace-периода; каждые 0,5 с открывается новое соединение `psql` через сервис primary; один замер на вариант без нагрузки):

| Вариант | Было → стало | Первая запись, с | Через pgBouncer, с | Healthy, с | Комментарий |
|---|---|---|---|---|---|
| `postgres-cnpg` | `postgres-cnpg-1` (A) → `postgres-cnpg-2` (D) | 25,8 | 31,4 | 60,9 | оператор дождался удаления старого пода; лидер сменился через 26,6 с |
| `postgres-zalando` | `postgres-zalando-0` (D) → тот же под | 18,9 | 39,8 | 45,6 | StatefulSet вернул под раньше, чем истёк лидерский ключ: смены лидера не было |
| `postgres-percona` | `postgres-percona-instance1-gnzd-0` (D) → тот же под | 23,2 | 43,8 | 156,0 | Patroni; `server_login_retry = 1`; смены лидера не было |
| `postgres-stackgres` | `postgres-stackgres-0` (D) → тот же под | 25,5 | 45,9 | 52,2 | Patroni; смены лидера не было |

При удалении пода StatefulSet может вернуть тот же под раньше, чем истечёт лидерский ключ, и Patroni оставит лидерство ему. У Zalando, Percona и StackGres так и произошло: это простой пода, а не смена лидера, и его окно равно запуску пода. У CloudNativePG лидер сменился на другой под в другой зоне.

**Исправление pgBouncer у Percona.** С дефолтным `server_login_retry = 15` запись через пулер восстанавливалась за 15,1 и 43,0 с при прямых 9,5 и 21,2 с. С `server_login_retry = 1` — за 9,3 и 10,2 с при прямых 4,6 и 5,5 с. В этом прогоне на операторе 3.1.1 пулер дал 43,8 с при 23,2 с напрямую: настройка сокращает окно, но не убирает его, пока upstream не заменит ретрай на `RECONNECT` по колбэку Patroni (issue #1850).

**RPO под нагрузкой** (16 потоков держат постоянные соединения и пишут подтверждённые строки через сервис, primary удаляется через 8 с, после восстановления сравнивается подтверждённый и фактически записанный `seq`; учёт — по числу строк, а не по абсолютному `seq`):

| Вариант | Подтверждено строк | Найдено после отказа | Потеряно | Доля потерь | Первая запись после отказа, с |
|---|---|---|---|---|---|
| `postgres-cnpg` | 159 058 | 159 058 | 0 | 0,000 | 25,8 |
| `postgres-zalando` | 47 656 | 47 656 | 0 | 0,000 | 30,4 |
| `postgres-percona` | 313 479 | 313 479 | 0 | 0,000 | 36,8 |
| `postgres-stackgres` | 78 152 | 78 152 | 0 | 0,000 | 45,4 |

Ошибки соединений во время переключения (`connection`, `read_only`, `timeout` в отчёте) — это клиенты, которые не дождались нового primary; подтверждёнными они не считаются. Потерь подтверждённых строк не было ни у одного варианта: у Zalando синхронная реплика была жива, у CloudNativePG, Percona и StackGres окно асинхронной репликации оказалось короче интервала между коммитами на этой нагрузке. Это результат для отказа пода, а не для отказа зоны: RPO при отказе зоны этим прогоном не измерялся.

**Нагрузочный профиль.** В `e2e/` для вывода о высокой нагрузке есть два инструмента:

```bash
cd e2e
python3 run.py load --variants postgres-cnpg    # TPS, p50/p95/p99, лаг
python3 run.py rpo  --variants postgres-cnpg    # отказ под нагрузкой
```

`load` запускает `pgbench` с постоянными соединениями сразу с нескольких подов-генераторов — по одному на каждый узел без primary, по 32 клиента и 8 потоков на генератор (`-c 32 -j 8 -T 600 -M prepared`, payload 4096 байт). На шести узлах это пять генераторов и 160 клиентов на вариант. Профиль идёт по двум путям: `service` — напрямую в сервис primary, `pgbouncer` — в пулер; второй показывает потолок пулера, потому что в режиме `session` каждый клиент занимает серверное соединение до конца сессии. У StackGres пулер — sidecar в том же сервисе, поэтому путь `pgbouncer` совпадает с `service` и пропускается. TPS и число транзакций в отчёте суммарные, перцентиль — худший из генераторов: склеить выборки после завершения подов нельзя, а среднее по перцентилям занижает хвост. В отчёт попадают TPS, средняя задержка, p50/p95/p99/p99.9, число failed-транзакций, метрики каждого генератора, пиковое потребление подов по `kubectl top` и максимальный лаг репликации. Перед стартом `load` ждёт `wait_ready()`: после `rpo` primary уже переключён, и без ожидания генераторы стартуют раньше, чем кластер вернулся.

`rpo` держит постоянное соединение на поток (по умолчанию 16 потоков, 180 секунд), поэтому подтверждённых коммитов на порядки больше 4–7 в секунду, которые даёт подключение на каждый INSERT. Отдельно считается `in_doubt_total`: записи, на которые клиент получил ошибку, но строка всё-таки оказалась в таблице.

Профиль рассчитан на один вариант за прогон: четыре варианта одновременно на шести узлах делят процессор и искажают сравнение. PVC в манифестах — 20 ГиБ, `shared_buffers` — 1 ГБ, `max_connections` — 400.

**Результаты нагрузки** (каждый вариант — отдельный прогон после применения исправлений; 160 клиентов, 600 секунд, ноль failed-транзакций у всех):

| Вариант | Путь | TPS | Транзакций | p50, мс | p95, мс | p99, мс | p99.9, мс | Макс. лаг записи, с |
|---|---|---|---|---|---|---|---|---|
| `postgres-cnpg` | `service` | 7 219,6 | 4 329 350 | 14,6 | 59,8 | 67,9 | 625,2 | 0,073 |
| `postgres-cnpg` | `pgbouncer` | 7 436,3 | 4 459 069 | 15,6 | 57,6 | 65,0 | 79,9 | 2,86 |
| `postgres-zalando` | `service` | 5 692,6 | 3 412 836 | 23,0 | 50,4 | 57,3 | 1 243,5 | 0,072 |
| `postgres-zalando` | `pgbouncer` | 5 862,7 | 3 515 226 | 23,3 | 48,1 | 54,3 | 626,9 | 0,050 |
| `postgres-percona` | `service` | 6 494,8 | 3 893 925 | 16,1 | 62,6 | 75,8 | 106,1 | 3,56 |
| `postgres-percona` | `pgbouncer` | 6 814,5 | 4 086 300 | 17,5 | 56,4 | 65,8 | 85,3 | 0,571 |
| `postgres-stackgres` | `service` | 10 854,7 | 6 503 537 | 13,4 | 28,2 | 37,5 | 706,8 | 0,590 |

TPS и число транзакций — сумма по пяти генераторам, перцентили — худший из них. У [StackGres](https://github.com/ongres/stackgres) путь `pgbouncer` совпадает с `service`: PgBouncer — sidecar в том же поде, отдельного сервиса пулера нет. Видно, что пулер не срезает TPS: у CloudNativePG, Zalando и Percona путь через pgBouncer дал на 2–5 % больше, чем прямой, при меньшем p99.9. Разница между вариантами отражает не только движок: у [Zalando](https://github.com/zalando/postgres-operator) включён `synchronous_mode`, и коммит ждёт sync-реплику; у StackGres клиентский сервис по устройству идёт через PgBouncer sidecar. Настройки WAL и checkpoint операторы задают сами: в стенде выровнены только `shared_buffers` и `max_connections`. Лаг записи у асинхронных вариантов доходит до 3,6 с: 180 серверных соединений и 160 клиентов держат запись, но реплика не всегда успевает за primary; у Zalando с синхронной репликой — 0,07 с.

**Где упёрся стенд.** После исправления пула узким местом стал процессор primary. Пик `kubectl top` у Zalando и Percona — 1994 и 2000 m при лимите 2 CPU, у StackGres под с базой — 2309 m (2 CPU у `patroni` плюс sidecar). Пулеры при этом брали 155–288 m из 1 CPU, то есть запас пула и его лимита ещё есть. Дальнейший рост TPS на этом стенде требует поднять лимит CPU пода с базой до 3 CPU из 4 на узле (оставив запас kubelet и соседним подам) либо развести primary и генераторы по узлам с большим числом vCPU. Это ограничение профиля, а не отказ: все прогоны завершились с нулём failed-транзакций.

**PDB и `drain`** (`kubectl drain --dry-run=server` по каждому узлу, состояние на момент замера):

| Узел | Что стоит на узле | Результат |
|---|---|---|
| `rc1a-pg-ibyn` | primary [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) (в момент замера), реплика [Percona](https://github.com/percona/percona-postgresql-operator) | заблокирован PDB `postgres-cnpg-primary` |
| `rc1a-pg-izux` | реплика Zalando и пулер CloudNativePG | drain проходит |
| `rc1d-pg-etoq` | primary Zalando и StackGres | заблокирован PDB `postgres-postgres-zalando-pdb` |
| `rc1d-pg-idin` | primary Percona, пулер CloudNativePG | drain проходит |
| `rc1e-pg-egiw` | реплики Percona и StackGres, пулер CloudNativePG и pgBouncer Percona | drain проходит |
| `rc1e-pg-irys` | реплика CloudNativePG, пулер Zalando, системные поды | drain проходит |

Остальные PDB eviction разрешают: у [Percona](https://github.com/percona/percona-postgresql-operator) оба PDB (`set-instance1` и `pgbouncer`) допускают 2 eviction из 3, у [StackGres](https://github.com/ongres/stackgres) — 1 из 3, у [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) PDB реплик — 1 из 2. PDB `postgres-cnpg-primary` (`minAvailable: 1` на одном поде) и PDB мастера [Zalando](https://github.com/zalando/postgres-operator) (`disruptionsAllowed: 0`) не дают выселить лидера, поэтому `drain` узла с primary встаёт.

Отдельно у [Zalando](https://github.com/zalando/postgres-operator) остаётся PDB `postgres-postgres-zalando-critical-op-pdb` (`maxUnavailable: 0`) со статусом `expectedPods: 3`, `currentHealthy: 1`, `disruptionsAllowed: 0`, хотя селектор `critical-operation: "true"` не матчит ни одного пода. На `drain` это не влияет, его блокирует PDB мастера, но статус PDB после снятия метки не пересчитался.

**Найденные дефекты стенда.** По ходу прогонов исправлено шесть проблем, из-за которых вариант не проходил проверки:

- [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg): в `operators/cnpg/pooler.yaml` была устаревшая группа `pooler.cnpg.io/v1`. Оператор 1.30 ставит CRD `poolers.postgresql.cnpg.io`, поэтому `kubectl apply` падал с `no matches for kind "Pooler"`, и пулер не создавался. Манифест переведён на `postgresql.cnpg.io/v1`, скрипты прогона после установки оператора ждут и CRD `poolers.postgresql.cnpg.io`.
- [StackGres](https://github.com/ongres/stackgres): это штатный порядок установки, а не дефект оператора. Сертификат webhook оператор выпускает при первом старте и перезапускает себя, а `caBundle` заполняет только после перезапуска. `install()` возвращался после `rollout status` раньше этого момента, `caBundle` был пуст, и `kubectl apply` CR падал с `x509: certificate signed by unknown authority`. Теперь скрипты прогона ждут непустой `caBundle` у `mutatingwebhookconfiguration/stackgres-operator`.
- Пулеры: профиль на 160 клиентов в режиме `session` упирался в пул серверных соединений (20 на реплику у CloudNativePG, 10 у Zalando, 70 у StackGres) — на пути через пулер генераторы получали `query_wait_timeout` и завершались с ошибкой. У Percona путь через пулер не поднимался вовсе: PgBouncer отклонял startup-параметр `options` со `statement_timeout` (`unsupported startup parameter in options`). Пул поднят до 60 на реплику (180 на вариант), `max_connections` — до 400, `shared_buffers` — до 1 ГБ, лимиты подов данных — 2 CPU / 4 ГиБ, пулеров — 1 CPU / 512 МиБ. У StackGres пулер — sidecar primary-пода, поэтому 180 серверных соединений и `max_client_conn = 400` стоят на один под, а `track_extra_parameters` пропускает `statement_timeout` и `lock_timeout` из startup options pgbench. Percona получила `ignore_startup_parameters = extra_float_digits,options`, как у CloudNativePG. После правки оба пути проходят без failed-транзакций.
- [StackGres](https://github.com/ongres/stackgres): pre-install hook Helm по умолчанию ждёт 5 минут, а первый запуск тянет образ `quay.io/ongres/kubectl` дольше. Релиз оставался в статусе `failed`, хотя job завершался. Скрипты прогона ставят `--timeout 15m`; таймаут хука не связан с таймаутом `subprocess`.
- [Percona](https://github.com/percona/percona-postgresql-operator): `uninstall()` снимал оператор раньше, чем завершался финализатор upstream `PostgresCluster`, и namespace навсегда оставался в `Terminating`. Теперь оба CR удаляются и дожидаются, при необходимости финализатор снимается вручную.
- Скрипты прогона: `load` стартовал сразу после `rpo`, пока primary ещё не восстановился, и генераторы не подключались; добавлено ожидание `wait_ready()`. Генератор без readiness probe мог завершиться с ошибкой подключения раньше, чем стать `Ready`, и это роняло весь прогон вместо записи результата; теперь прогон ждёт старта или терминальной фазы и разбирает лог. В учёте RPO абсолютный `seq` суммировался как число строк — переведено на счётчик строк; гейт валидности требовал маркеры START/STOP, которые терялись при обрыве, — заменён на `confirmed_total > 0`.

Отдельно про обновление на живом стенде: при жёстком зональном spread и обязательном anti-affinity rolling update не всегда может поставить новый под, пока старый занимает узел. У CloudNativePG под с PVC привязан к своей зоне, а пулеры занимают узлы: при `maxSkew: 1` новый инстанс остаётся `Pending`, и один пулер приходится удалить, чтобы освободить узел. У Percona pgBouncer-деплой не катится, пока на всех шести узлах стоят его старые поды, — их удаляют по одному. StackGres обновляет StatefulSet через `OnDelete`, поэтому поды пересоздают вручную с реплик на primary.

### Актуальность версий

Фиксируйте в таблице: версию сервера из `SHOW server_version`, версию чарта (`helm list`), дату релиза образа и дату последнего коммита оператора. Отдельно отметьте, как быстро вендор подтягивает CVE и новые мажорные версии.

| Компонент | В стенде | Актуально | Что изменилось |
|---|---|---|---|
| PostgreSQL | 18.7 | 19.0 | 18.7 — релиз 2026-11-12, 19.0 — 2026-11-19; мажор 19 уже есть у [Percona](https://github.com/percona/percona-postgresql-operator), но в стенде оставлен 18.7 для сравнения одинаковых миноров |
| [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) | 1.30.2 | 1.30.2 | релиз 2026-11-17; PostgreSQL 14 больше не поддерживается, по умолчанию 18.7 |
| [Zalando Postgres Operator](https://github.com/zalando/postgres-operator) | 2.0.3, [Spilo](https://github.com/zalando/spilo) 18:4.1-p2 | 2.0.3 | релиз 2026-10-02; Spilo собран с PostgreSQL 18.3; отдельного тега на 18.7 нет |
| [Percona Operator for PostgreSQL](https://github.com/percona/percona-postgresql-operator) | 3.1.1, образ 18.7.1-2, pgBouncer 1.26.1-2 | 3.1.1 | релиз 2026-12-01; добавлена поддержка PostgreSQL 19 (образ 19.0.1-2) и исправлен pause/resume pgBouncer 1.26 |
| [StackGres](https://github.com/ongres/stackgres) | 1.19.7, образ `patroni` 4.1.5-pg18.7-build-6.60 | 1.19.7 | релиз 2026-12-04; PostgreSQL 18.7 добавлен в 1.19.6 |

Расхождение по вине вендора осталось одно: у [Zalando](https://github.com/zalando/postgres-operator) точный минор задаёт сборка [Spilo](https://github.com/zalando/spilo), а не тег оператора. `spilo-18:4.1-p2` — это 18.3, хотя версия PostgreSQL в CR указывается мажором `18`; отдельного тега на 18.7 нет. [Percona](https://github.com/percona/percona-postgresql-operator) 3.1.1 работает на upstream 18.7, у [StackGres](https://github.com/ongres/stackgres) 1.19.7 тоже 18.7.

**Состояние upstream-issue и репозитория:**

- Percona [#1850](https://github.com/percona/percona-postgresql-operator/issues/1850) — pgBouncer после смены лидера ждёт `server_login_retry` секунд, клиент получает `FATAL: SSL required`. В стенде обойдено настройкой `server_login_retry: "1"`; в 3.1.1 исправления нет. 2026-11-25 мейнтейнеры решили не уменьшать ретрай, а слать `RECONNECT` по колбэку Patroni при смене роли; настройка остаётся в CR до реализации.
- Открытых issue, кроме этой задачи, в репозитории нет; все PR смержены.

## E2E-прогон

Сценарии из раздела «Сценарии сравнения» собраны в скрипты `e2e/`. Зависимостей кроме `kubectl` и `helm` нет: только стандартная библиотека Python 3.11+. Стенд должен быть уже поднят, имя кластера по умолчанию `postgres-lab-e2e` (суффикс `-e2e` — обещание, что стенд одноразовый).

```bash
cd e2e
python3 run.py install     # четыре оператора и их CR
python3 run.py collect     # версии, запись, сервис, pgBouncer, PDB, drain
python3 run.py failover    # удалить primary и замерить окно записи
python3 run.py sync-failover  # удалить sync-реплику и проверить переезд
python3 run.py rpo         # писать под нагрузкой и посчитать потери
python3 run.py load        # pgbench: TPS и перцентили задержки
python3 run.py all         # install + collect + failover + sync-failover
```

`rpo` и `load` меняют данные и в `all` не входят. Отчёт (`report.json` и
`report.md` с таблицами) пишется в `e2e/artifacts/<run_id>/`; каталог в
`.gitignore`, потому что содержит адреса подов. Подробности и переменные
окружения — в `e2e/README.md`.

## Chaos Mesh

Ручные сценарии выше зависят от человека. [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh) делает отказы воспроизводимыми: эксперимент — это CR с selector, duration и статусом. Values, обёртка и пояснения лежат в [`chaos/`](chaos/README.md).

### Установка

```bash
helm repo add chaos-mesh https://charts.chaos-mesh.org
helm repo update
helm install chaos-mesh chaos-mesh/chaos-mesh \
  --version 2.8.9 -n chaos-mesh --create-namespace \
  -f chaos/values.yaml
kubectl get pods -n chaos-mesh
```

`chaos/values.yaml` ставит Chaos Mesh в namespace-scoped режим: `clusterScoped: false`, `controllerManager.targetNamespace: postgresql-lab`. Эксперименты создаются в `postgresql-lab`, а `chaos-daemon` настроен на containerd.

### Сценарии

| Сценарий | Команда | Что проверяем | Критерий |
|---|---|---|---|
| убить primary | `./chaos/run.sh pod-kill postgres-cnpg` | выборы, переподключение клиентов, RPO | первая запись через сервис, нет двух primary |
| под недоступен | `./chaos/run.sh pod-failure postgres-zalando 60s` | readiness, Lease/DCS, поведение пулера | кластер возвращается, нет split-brain |
| сетевая изоляция подов зоны | `./chaos/run.sh zone-partition ru-central1-a 120s` | потерю связи primary с репликами, кворум, окно записи | запись восстанавливается после снятия; нет двух primary; это не отказ зоны |
| primary без реплик | `./chaos/run.sh primary-partition postgres-percona 120s` | деградация sync/async, лаг | нет потери подтверждённого сверх ожидаемого |
| задержка сети | `./chaos/run.sh delay postgres-percona 50ms 120s` | latency коммита, очередь пулера | p99 в заданном бюджете |
| давление CPU | `./chaos/run.sh stress postgres-cnpg 120s` | троттлинг, продление Lease | нет ложного failover |
| убрать всё | `./chaos/run.sh cleanup` | — | CR удалены, кластер здоров |

Скрипт отказывается работать, если текущий context не заканчивается на `-e2e`: эксперименты разрушительные. Селекторы primary различаются у вариантов и уже зашиты в `chaos/run.sh`.

**Ограничения.** `zone-partition` — это `NetworkChaos partition`, а не отказ зоны (см. «Отказ пода, узла и зоны»). [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh) не умеет отказ зоны как железа: `PodChaos` и `NetworkChaos` проверяют процесс и сеть, но не потерю узла и диска. Для отказа железа нужен `yc compute instance stop` с выключенным `auto_repair`. `primary-partition` изолирует primary от реплик, но не от API server; для проверки fencing нужно отдельно блокировать API или останавливать kubelet. На [Cilium](https://github.com/cilium/cilium) `NetworkChaos` надо прогнать отдельно: если `tc` в netns пода не срабатывает, остаётся cloud-level остановка узла. `PodChaos pod-failure` подменяет образ на pause, поэтому в закрытом registry нужен доступный pause-образ. IOChaos в скрипт не включён: путь к `PGDATA` у вариантов разный, а ошибка в `path` может повредить данные.

## Ограничения стенда

- **У PostgreSQL нет официального Helm-чарта.** В Helm есть только community-чарты. Community-чарт с полноценным failover без оператора ([Bugs5382/helm-postgres-ha](https://github.com/Bugs5382/helm-postgres-ha)) из стенда убран: его репозиторий и пакет в GHCR удалены, чарт больше не скачивается. Операторы дают больше готовых сценариев и управление через CR, поэтому в стенде четыре оператора: сравнение идёт не только между чартами, как в [лаборатории Redis/Valkey](https://github.com/patsevanton/k8s-redis-valkey-lab).
- **Бэкапы у Percona выключены.** У [Percona](https://github.com/percona/percona-postgresql-operator) в CR стоит `backups.enabled: false`: с [pgBackRest](https://github.com/pgbackrest/pgbackrest) добавляются объектное хранилище, PVC и отдельные задания. Для сравнения базового кластера они не нужны, включаются отдельно.
- **RPO 0 не выводится из отказа зоны.** Подтверждённый коммит лежит на primary и sync-реплике. В строгом режиме отказ зоны с sync-репликой не теряет подтверждённое: sync-роль переходит на живую реплику, а до этого запись стоит. Если живых реплик не осталось, запись не возобновится до возврата зоны. Потеря двух зон, региона или диска — это уже бэкапы и PITR; стенд их не проверяет.
- **Нагрузочный профиль — один вариант за прогон.** Честное сравнение TPS получается только при `--variants <один>`. PVC в манифестах — 20 ГиБ: `helm upgrade` оператора не расширяет уже созданный PVC.
- **[Zalando](https://github.com/zalando/postgres-operator) тянет образ [Spilo](https://github.com/zalando/spilo) целиком.** Обновление до 18.7 требует новой сборки Spilo.

## Какие проекты не тестируются и почему

Просмотрены чарты и операторы PostgreSQL из ArtifactHub и GitHub, которые ставятся на обычный Kubernetes. Отбор механический: проект без коммитов за последние 12 месяцев в охват не входит. Из оставшихся берутся решения, которые устанавливаются в обычный кластер через `helm install` или `kubectl apply`, не требуют коммерческого доступа и не повторяют профиль, который в стенде уже измеряется.

[Bitnami](https://github.com/bitnami/containers) и чарты на его образах исключены из-за образов: в основном репозитории они публикуются только как `latest`, неизменяемые версии вынесены в `bitnamilegacy`, но это те же образы — закрепить тег или digest нечем. [Crunchy PGO](https://github.com/CrunchyData/postgres-operator) и [KubeDB](https://kubedb.com/docs/latest/setup/) — коммерческие: PGO ставится через kustomize и тянет образы из Crunchy Data Developer Portal с отдельными условиями, KubeDB требует подписку. Juju-чармы и платформенные каталоги (OpenShift OperatorHub, VMware VKS) — не чарты и не операторы для обычного кластера: `helm install` и `kubectl apply` вне своей платформы для них не работают. [cetic/helm-postgresql](https://github.com/cetic/helm-postgresql) в архиве: последний коммит 2024-02-12, чарт не догоняет ни версии PostgreSQL, ни версии Kubernetes. [CloudPirates `postgres`](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/postgres) не форк Bitnami и работает на официальном образе `docker.io/postgres`, но повторяет [`bitnami/postgresql`](https://github.com/bitnami/charts/tree/main/bitnami/postgresql): мастер и standby без повышения. Аналога [`bitnami/postgresql-ha`](https://github.com/bitnami/charts/tree/main/bitnami/postgresql-ha) с repmgr и Pgpool-II в наборе нет, поэтому failover CloudPirates не покрывает.

[StackGres](https://github.com/ongres/stackgres) в охват входит и добавлен в стенд: манифесты, e2e-класс и селекторы Chaos Mesh лежат в репозитории, вариант прошёл живой прогон (см. «Результаты прогона»). В таблицу исключённых он не входит.

| Причина | Кто | Что именно |
|---|---|---|
| Bitnami и его форки | [bitnami/containers](https://github.com/bitnami/containers) и чарты на его образах | В основном репозитории образы публикуются только как `latest`; неизменяемые версии перенесены в `bitnamilegacy`, но это те же образы |
| Коммерческая лицензия или портал | [Crunchy PGO](https://github.com/CrunchyData/postgres-operator), [KubeDB](https://kubedb.com/docs/latest/setup/) | PGO ставится через kustomize и тянет образы из Crunchy Data Developer Portal с отдельными условиями; KubeDB требует подписку |
| Репозиторий в архиве | [cetic/helm-postgresql](https://github.com/cetic/helm-postgresql) | Последний коммит 2024-02-12: чарт не догоняет ни версии PostgreSQL, ни версии Kubernetes |
| Не чарт и не оператор для обычного кластера | Juju-чармы и платформенные каталоги (OpenShift OperatorHub, VMware VKS) | `helm install` и `kubectl apply` для них не работают вне своей платформы |
| Дублирование уже покрытого профиля | [CloudPirates `postgres`](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/postgres) | Повторяет [`bitnami/postgresql`](https://github.com/bitnami/charts/tree/main/bitnami/postgresql): мастер и standby без повышения. Аналога [`bitnami/postgresql-ha`](https://github.com/bitnami/charts/tree/main/bitnami/postgresql-ha) (repmgr + Pgpool-II) в наборе нет, поэтому failover не покрывается |

В репозитории пока собраны четыре варианта; остальные добавляются по мере подготовки манифестов, по одному-два за прогон.

## Удаление

```bash
# Сначала пулер CNPG и CR: операторы сами уберут поды и PVC, а StackGres
# диски оставляет, иначе финализаторы висят
kubectl delete -f operators/cnpg/pooler.yaml
kubectl delete -f operators/cnpg/postgres-cluster.yaml
kubectl delete -f operators/zalando/postgres-cluster.yaml
kubectl delete -f operators/percona/postgres-cluster.yaml
kubectl delete -f operators/stackgres/poddisruptionbudget.yaml
kubectl delete -f operators/stackgres/postgres-cluster.yaml
kubectl delete -f operators/stackgres/pooling-config.yaml
kubectl delete -f operators/stackgres/postgres-config.yaml
kubectl delete -f operators/stackgres/instance-profile.yaml

# Затем релизы Helm и сами операторы
helm uninstall cnpg -n cnpg-system 2>/dev/null
helm uninstall postgres-operator -n postgres-operator 2>/dev/null
helm uninstall pg-operator -n percona 2>/dev/null
helm uninstall stackgres-operator -n stackgres 2>/dev/null

# Namespace, сети и узлы
kubectl delete namespace postgresql-lab

cd terraform
terraform destroy
```

Пулер CloudNativePG — отдельный CR, и удаление кластера его не убирает, поэтому в блоке он идёт первым. Операторы удаляют PVC вместе со своим CR: у [Zalando](https://github.com/zalando/postgres-operator) это `enable_persistent_volume_claim_deletion`, [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) и [Percona](https://github.com/percona/percona-postgresql-operator) чистят диски при удалении кластера. [StackGres](https://github.com/ongres/stackgres) PVC не удаляет: после `kubectl delete sgcluster` поды и StatefulSet уходят, а диски остаются — их удаляют отдельно, с `kubectl get pvc -l app=StackGresCluster` и проверкой reclaim policy у PV. Поэтому порядок в блоке выше важен: сначала CR, потом операторы — иначе финализаторы CR некому снять.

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
- Чарт CloudPirates: <https://github.com/CloudPirates-io/helm-charts>
- CloudNativePG: <https://github.com/cloudnative-pg/cloudnative-pg>
- Zalando Postgres Operator: <https://github.com/zalando/postgres-operator>
- Percona Operator for PostgreSQL: <https://github.com/percona/percona-postgresql-operator>
- StackGres: <https://github.com/ongres/stackgres>
- Чарт StackGres и релизы: <https://stackgres.io/doc/latest/install/helm/> и <https://gitlab.com/ongresinc/stackgres/-/releases>
- PGO (Crunchy Data Postgres Operator), форк которого развивает Percona: <https://github.com/CrunchyData/postgres-operator>
- Официальный образ PostgreSQL: <https://hub.docker.com/_/postgres>
