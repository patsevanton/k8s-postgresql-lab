# k8s-postgresql-lab

Стенд проверяет, как решения для запуска PostgreSQL в Kubernetes переживают отказы. Terraform поднимает управляемый кластер в Yandex Cloud, Helm-чарт и CR-манифесты разворачивают пять вариантов рядом, и каждый проходит одинаковые проверки: функциональность, отказ primary, PDB и плановое обслуживание. Отказ узла и отказ зоны — отдельные воспроизводимые сценарии: их результаты публикуются отдельно и не выводятся из отказа пода.

Рассматриваются [Helm-чарт Bugs5382/helm-postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) 1.0.3 без оператора и четыре оператора — [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) ([Spilo](https://github.com/zalando/spilo) + [Patroni](https://github.com/patroni/patroni)), [Percona](https://github.com/percona/percona-postgresql-operator) (PGO + Patroni) и [StackGres](https://github.com/ongres/stackgres) (Patroni + PgBouncer и служебные sidecar). Кроме отказоустойчивости, варианты сравниваются по функциональности и актуальности версии, потреблению ресурсов и ограничениям при эксплуатации.

Дальше в статье — команды установки и проверок, ожидаемое поведение при отказах и результаты живого прогона: версии серверов, время переключения primary, память подов. Живой прогон прошёл на четырёх вариантах: [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha), [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator) развернулись и прошли проверки из «Сценариев сравнения», а замеры и ограничения собраны в разделе «Результаты прогона». [StackGres](https://github.com/ongres/stackgres) добавлен в репозиторий позже: манифесты и e2e-класс готовы, но живого прогона с ним ещё не было, поэтому в таблицах замеров его нет. Повторить прогон можно скриптами из `e2e/` (см. «E2E-прогон») или расширить новыми сценариями.

## Что разворачивается

Пять вариантов делятся на два семейства. Helm-чарт запускает PostgreSQL напрямую: [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) — три члена с автоматическим failover на Kubernetes Lease. Операторы управляют кластером через CR: [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) и [StackGres](https://github.com/ongres/stackgres) переключают лидера сами. Пулер есть у всех пяти, и у каждого он родной: `pgbouncer` в чарте postgres-ha, отдельный CR `Pooler` у CloudNativePG, секция `connectionPooler` в CR кластера у Zalando, `proxy.pgBouncer` у [Percona](https://github.com/percona/percona-postgresql-operator) и sidecar `pgbouncer` в поде с базой у [StackGres](https://github.com/ongres/stackgres).

| Вариант | Режим | Поды с данными | Всего подов | PostgreSQL в стенде |
|---|---|---|---|---|
| [`postgres-ha`](https://github.com/Bugs5382/helm-postgres-ha) — Helm-чарт Bugs5382/helm-postgres-ha 1.0.3 | управляемый кластер, автоfailover по Lease | 3 | 6 (3 PostgreSQL + 3 pgBouncer) | 18.7 (чарт по умолчанию 18.6) |
| [`postgres-cnpg`](https://github.com/cloudnative-pg/cloudnative-pg) — оператор CloudNativePG 1.30.2 | управляемый кластер, автоfailover, pgBouncer | 3 (primary + 2 реплики) | 6 (3 PostgreSQL + 3 pgBouncer) | 18.7 |
| [`postgres-zalando`](https://github.com/zalando/postgres-operator) — оператор Zalando 2.0.3, Spilo + Patroni | управляемый кластер, автоfailover, pgBouncer | 3 | 6 (3 PostgreSQL + 3 pgBouncer) | 18.3 (Spilo 18:4.1-p2) |
| [`postgres-percona`](https://github.com/percona/percona-postgresql-operator) — оператор Percona 3.1.1, PGO-форк + Patroni | управляемый кластер, автоfailover, pgBouncer | 3 | 6 (3 PostgreSQL + 3 pgBouncer) | 18.7.1 |
| [`postgres-stackgres`](https://github.com/ongres/stackgres) — оператор StackGres 1.19.7, Patroni + sidecar-контейнеры | управляемый кластер, автоfailover, pgBouncer sidecar | 3 | 3 (PgBouncer и служебные контейнеры в поде с базой) | 18.7 |

Всего подов — поды с данными и отдельные поды пулеров. Поды контроллеров в подсчёт не входят: [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator), [Percona](https://github.com/percona/percona-postgresql-operator) и [StackGres](https://github.com/ongres/stackgres) добавляют по одному поду в свои namespace, а [cert-manager](https://github.com/cert-manager/cert-manager), нужный [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) для mTLS, — ещё три в `cert-manager`. Первые четыре варианта вместе — 24 пода, [StackGres](https://github.com/ongres/stackgres) добавляет три пода без отдельных пулеров: всего 27. Расчёт памяти на узле 2 vCPU / 16 ГБ, раскладка при жёстком spread и ограничение нагрузочного профиля — в разделе «Установка вариантов».

**Пулер.** У четырёх вариантов — три отдельные реплики [pgBouncer](https://github.com/pgbouncer/pgbouncer), столько же, сколько подов с данными; у [StackGres](https://github.com/ongres/stackgres) PgBouncer — sidecar в каждом из трёх подов с базой, отдельных подов пулера нет. Режим везде `session`. Жёсткий зональный spread задан у [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Percona](https://github.com/percona/percona-postgresql-operator) и [StackGres](https://github.com/ongres/stackgres); у [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) раскладка мягкая, у [Zalando](https://github.com/zalando/postgres-operator) ограничений нет и поды разводит планировщик.

Режим `session` выбран для одинаковых условий замера: у [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) и [Zalando](https://github.com/zalando/postgres-operator) в дефолте `transaction`, у [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) режим задаётся в CR, PGO собирает `pgbouncer.ini` с `pool_mode = session` и отдельного поля в CR не имеет, а [StackGres](https://github.com/ongres/stackgres) получает `pool_mode` через `SGPoolingConfig`, хотя у PgBouncer значение по умолчанию и так `session`. `transaction` даёт настоящее мультиплексирование, но ломает состояние сессии и подготовленные выражения — это отдельный сценарий, а не базовый. Размер пула: 20 серверных соединений на реплику у postgres-ha, CloudNativePG и Percona, у Zalando оператор делит `max_db_connections = 60` на три реплики и берёт половину — 10 на реплику с потолком 60 на кластер, у StackGres — 20 на каждый под с базой. С учётом служебных подключений `auth_query` это около 60 серверных соединений на вариант; `max_connections = 200` оставляет запас на прямые клиентские подключения и нагрузочный профиль.

Для сравнения выбран PostgreSQL 18.7 — последний минор ветки 18 (релиз 2026-11-12). Upstream 19.0 вышел 2026-11-19; в стенде он не запущен, чтобы сравнивать одинаковый минор: [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) 1.30 поставляет 18.7, [Spilo](https://github.com/zalando/spilo) собран с 18.3, [Percona](https://github.com/percona/percona-postgresql-operator) 3.1.1 уже умеет 19.0.1 (образ 19.0.1-2), но здесь запущен 18.7 (образ 18.7.1-2), чарт postgres-ha по умолчанию несёт 18.6, а [StackGres](https://github.com/ongres/stackgres) 1.19.6+ поставляет 18.7. Поэтому в таблице две колонки: что реально запустится и насколько упаковка отстаёт от upstream.

### Состав подов

| Вариант | Поды | Контейнеры | PDB | Разложение по зонам |
|---|---|---|---|---|
| `postgres-ha` | `postgres-ha-0..2` и `postgres-ha-pgbouncer-*` (3) | `postgres`; у pgbouncer — `pgbouncer` | два PDB с `maxUnavailable: 1`: для членов и для pgBouncer | жёсткая anti-affinity по хосту плюс `zoneSpread`; pgBouncer — preferred anti-affinity по хосту |
| `postgres-cnpg` | `postgres-cnpg-1..3` и `postgres-cnpg-pooler-*` (3) | `postgres`; у пулера — `pgbouncer` | два PDB с `minAvailable: 1`: для реплик и отдельно для primary; у пулера PDB нет | `topologySpreadConstraints` по зоне и хосту, `DoNotSchedule`; у пулера — по зоне |
| `postgres-zalando` | `postgres-zalando-0..2` и `postgres-zalando-pooler-*` (3) | `postgres`; у пулера — `pgbouncer` | PDB с `minAvailable: 1` выбирает только под с `spilo-role: master`, поэтому eviction лидера запрещён; плюс PDB `maxUnavailable: 0` для критических операций; у пулера PDB нет | `topologySpreadConstraints` по зоне и хосту, `DoNotSchedule`; пулер раскладывает планировщик |
| `postgres-percona` | `postgres-percona-instance1-*` (3) и `postgres-percona-pgbouncer-*` (3) | `database` и служебные; у pgBouncer — `pgbouncer` | два PDB с `minAvailable: 1`: для PostgreSQL (3 пода, допускается 2 eviction) и для pgBouncer | spread у PostgreSQL-подов; pgBouncer — жёсткая anti-affinity по зоне |
| `postgres-stackgres` | `postgres-stackgres-0..2` | `patroni` (PostgreSQL и Patroni), `envoy`, `pgbouncer`, `postgres-util`, `prometheus-postgres-exporter`, `cluster-controller` | PDB с `maxUnavailable: 1` на три пода создаётся отдельным манифестом `operators/stackgres/poddisruptionbudget.yaml` | `topologySpreadConstraints` по зоне, `DoNotSchedule`, плюс anti-affinity по хосту из production-профиля |

Класс хранения задан явно — `yc-network-ssd`: default StorageClass в кластере `yc-network-hdd`, и без явного класса диски всех вариантов оказались бы на HDD. У [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) PVC на каждого из трёх членов (PgBouncer диск не нужен), у операторов — на каждый под с данными.

Образы закреплены тегом или digest — плавающих `latest` нет. [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) фиксирует и тег, и digest (включая digest агента); [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator) — тегом или тегом сборки Spilo, [StackGres](https://github.com/ongres/stackgres) — тегом сборки `patroni` (`v4.1.5-pg18.7-build-6.60`), внутри которой лежат PostgreSQL и Patroni.

[Bitnami-чарты](https://github.com/bitnami/charts/tree/main/bitnami/postgresql) в стенд сознательно не входят: их образы публикуются только как `latest`, без неизменяемых версий в основном репозитории. [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/postgres) не форк [Bitnami](https://github.com/bitnami/charts/tree/main/bitnami/postgresql) и работает на официальном образе `docker.io/postgres` — он исключён по другой причине: повторяет профиль `bitnami/postgresql` без failover (см. «Какие проекты не тестируются и почему»).

## Требования

- Авторизованный `yc` CLI и права создавать сеть, кластер Kubernetes, сервисные аккаунты и IAM-привязки в каталоге.
- Terraform 1.5+.
- `kubectl` и Helm 3.8+ (для OCI-чартов).
- [cert-manager](https://github.com/cert-manager/cert-manager) 1.21+ для mTLS в [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha); вместо него можно принести свой TLS-секрет.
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

Узлы должны распределиться по трём зонам, по одному в каждой. Control plane зональный, поэтому отказ зоны с мастером стенд не покрывает (см. «Отказ пода, узла и зоны»).

## Установка вариантов

Рабочие нагрузки кладутся в namespace `postgresql-lab`:

```bash
kubectl create namespace postgresql-lab
```

Паролей в чарте и манифестах нет: [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) читает секрет, созданный один раз, [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) генерирует свои секреты сам и не перезаписывает их при обновлении, [StackGres](https://github.com/ongres/stackgres) генерирует пароли superuser, replication и authenticator при создании кластера. Прочитать пароль можно из секрета:

```bash
# CloudNativePG: пользователь и база создаются из этого секрета при bootstrap
kubectl create secret generic postgres-cnpg-lab -n postgresql-lab \
  --from-literal=username=lab \
  --from-literal=password="$(openssl rand -hex 16)"
```

Пароль прикладного пользователя [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) (его создаёт чарт):

```bash
kubectl get secret postgres-ha-role-lab -n postgresql-lab \
  -o jsonpath='{.data.password}' | base64 -d
```

Пароль суперпользователя [StackGres](https://github.com/ongres/stackgres) (его создаёт оператор):

```bash
kubectl get secret postgres-stackgres -n postgresql-lab \
  -o jsonpath='{.data.superuser-password}' | base64 -d
```

### Helm: PostgreSQL, чарт Bugs5382/helm-postgres-ha

Чарт ставится по OCI и требует [cert-manager](https://github.com/cert-manager/cert-manager): через него выпускаются mTLS-сертификаты членов и PgBouncer. Отдельно ставить NetworkPolicy не нужно — чарт создаёт её сам. Если кластер на [Cilium](https://github.com/cilium/cilium), включите `networkPolicy.cilium.enabled: true`: обычная NetworkPolicy не может пропустить агента к API server, который стоит вне pod-сети и не выбирается по CIDR, а без доступа к API server член не получит Lease.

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

Чарт поднимает три члена и три [PgBouncer](https://github.com/pgbouncer/pgbouncer), сам создаёт базу и пользователя `lab`. Точки входа: `postgres-ha-primary:5432` (запись), `postgres-ha-replica:5432` (чтение), `postgres-ha-pgbouncer:5432` (пулер). Подключение только по TLS с `sslmode=verify-full`; CA лежит в секрете `postgres-ha-tls` (ключ `ca.crt`). В values у пулера `poolMode: session` и `defaultPoolSize: 20` — в дефолте чарта был `transaction` и 25 соединений на реплику.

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

Пулер включён в CR кластера секцией `connectionPooler`: три реплики, сервис `postgres-zalando-pooler:5432`. Оператор сам создаёт роль `pooler` и схему `pooler` с функцией `user_lookup` в базе `lab`, приложение ходит пользователем `lab` с паролем из секрета `lab.postgres-zalando.credentials.postgresql.acid.zalan.do`. Клиентские соединения к пулеру только по TLS, поэтому `sslmode=require`. PDB для пулера оператор не создаёт — `enable_pod_disruption_budget` Подов [Spilo](https://github.com/zalando/spilo). Ресурсы в CR уменьшены относительно дефолта чарта: 50m/64Mi в запросе вместо 500m/100Mi на реплику.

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

Чарт ставит только оператор: REST API, веб-консоль и collector в `helm/stackgres/values.yaml` выключены. Сертификаты для webhook оператор выпускает сам, [cert-manager](https://github.com/cert-manager/cert-manager) ему не нужен. Кластер описывается CR `SGCluster`: три инстанса, PostgreSQL 18.7, `SGInstanceProfile` с лимитом 1 CPU / 2 ГиБ, `SGPostgresConfig` с `shared_buffers = 512MB` и `max_connections = 200`, `SGPoolingConfig` с `pool_mode = session` и `default_pool_size = 20`.

[StackGres](https://github.com/ongres/stackgres) раскладывает поды по зонам через `pods.scheduling.topologySpreadConstraints`, а запросы уменьшает через `pods.resources.containers`: без этого production-профиль ставит запрос равным лимиту и каждый под с базой просил бы 1 CPU / 2 ГиБ. Сервис `postgres-stackgres:5432` ведёт через Envoy в PgBouncer sidecar, реплики доступны через `postgres-stackgres-replicas`; отдельного порта для прямого PostgreSQL у сервиса нет — порт 5433 в сервисе предназначен для репликации. PgBouncer — sidecar, отдельных подов пулера нет. TLS включён по умолчанию с самоподписанным сертификатом, поэтому клиент подключается с `sslmode=require`. Пользователя `lab` оператор не создаёт — стенд ходит суперпользователем `postgres`, пароль лежит в секрете `postgres-stackgres` (ключ `superuser-password`).

PDB оператор для `SGCluster` не создаёт, поэтому бюджет на три пода добавлен отдельным манифестом `operators/stackgres/poddisruptionbudget.yaml` (`maxUnavailable: 1`). PVC при удалении кластера StackGres не чистит: диски остаются, пока их не удалить вручную.

### Ресурсы и раскладка

Все пять вариантов на трёх узлах помещаются с запасом по памяти на 2 vCPU / 16 ГБ (`node_memory`); изменение этого параметра пересоздаёт узлы группы. При жёстких spread-ограничениях каждый вариант занимает по одному поду в каждой зоне, поэтому на каждом узле должно найтись место под 5 подов данных и, как правило, по пулеру от четырёх вариантов: у [StackGres](https://github.com/ongres/stackgres) пулер — sidecar и отдельного пода не занимает. Если хотя бы на одном узле памяти не хватит, под этого варианта останется `Pending`, а не съедет в другую зону. При 16 Ги на узел запросы подов данных первых четырёх вариантов занимают около 1 ГиБ на вариант, StackGres — около 1,6 ГиБ на три пода; запас есть и под замену пода при `drain`, но не под пять вариантов с нагрузочным профилем одновременно. Для сценариев с отказом зоны запускайте по одному-два варианта и удаляйте предыдущие, либо увеличьте `node_count` до 4–5. Поды с зональными PVC при отказе зоны никуда не переезжают: диск привязан к зоне, поэтому пересозданный под остаётся `Pending`, пока узел не вернётся.

**Ресурсы подов.** У первых четырёх вариантов запросы одинаковые, различаются только лимиты: `postgres-ha` не ставит CPU-лимит ни подам данных, ни пулеру, у операторов под данных ограничен 1 CPU, пулер — 200m. [StackGres](https://github.com/ongres/stackgres) считает иначе: в поде с базой шесть контейнеров, поэтому в таблице указан суммарный запрос и лимит пода, а отдельных подов пулера нет; лимит 1 CPU / 2 ГиБ стоит только у `patroni`, у sidecar-контейнеров лимитов нет.

| Вариант | Request, под данных | Limit, под данных | Request, pgBouncer | Limit, pgBouncer | Request, все поды варианта | Limit, все поды варианта |
|---|---|---|---|---|---|---|
| `postgres-ha` | 100m / 256Mi | — / 2Gi | 50m / 64Mi | — / 128Mi | 450m / 960Mi | CPU не задан / 6,38 ГиБ |
| `postgres-cnpg` | 100m / 256Mi | 1 / 2Gi | 50m / 64Mi | 200m / 128Mi | 450m / 960Mi | 3,6 / 6,38 ГиБ |
| `postgres-zalando` | 100m / 256Mi | 1 / 2Gi | 50m / 64Mi | 200m / 128Mi | 450m / 960Mi | 3,6 / 6,38 ГиБ |
| `postgres-percona` | 100m / 256Mi | 1 / 2Gi | 50m / 64Mi | 200m / 128Mi | 450m / 960Mi | 3,6 / 6,38 ГиБ |
| `postgres-stackgres` | 200m / 544Mi (шесть контейнеров) | 1 / 2Gi (только `patroni`) | sidecar в поде | sidecar в поде | 600m / 1,59 ГиБ (3 пода) | 3 / 6 ГиБ |

При spread на узел приходится 5 подов данных и, как правило, 4 пулера — 800m CPU и около 1,8 ГиБ запросов. Пулер добавляет к трём подам данных ещё три: +150m CPU и +192 МиБ запроса на вариант; без него те же кластеры занимали бы 300m / 768Mi. На первые четыре варианта — 24 пода, 1,8 CPU и 3,75 ГиБ в запросах, 25,5 ГиБ в лимитах памяти; StackGres добавляет 600m / 1,59 ГиБ запросов и 3 / 6 ГиБ лимитов на три пода. Сверх подов вариантов у каждого оператора идёт под контроллера (50m / 128Mi запроса, 300m / 256Mi лимита; у StackGres — 50m / 128Mi и 500m / 512Mi), а у `postgres-ha` — три пода cert-manager, которым чарт не задаёт requests.

## Сценарии сравнения

### Функциональность и версия

```bash
# Версия сервера
kubectl exec -n postgresql-lab postgres-ha-0 -- \
  psql -U postgres -c 'SHOW server_version;'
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

У [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) один релиз и один StatefulSet на три члена: `helm list` покажет один релиз, а роль primary/replica агент раздаёт через Lease.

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

Для [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator) роль показывает `patronictl list`, у [StackGres](https://github.com/ongres/stackgres) — метка `role=primary`/`role=replica`, которую выставляет Patroni. У [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) роль видна по держателю Lease и метке `postgres-ha/role`: после удаления пода агент на реплике повышает её сам, а вернувшийся primary проходит `pg_rewind` или переклонируется.

**Потеря данных.** До отказа непрерывно писать строки с монотонным счётчиком, после — сравнить подтверждённый и фактически записанный `seq`. У CloudNativePG, Percona и StackGres репликация по умолчанию асинхронная, поэтому потеря подтверждённых записей при отказе primary возможна. У [Zalando](https://github.com/zalando/postgres-operator) включён `patroni.synchronous_mode: true`, у [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) — `synchronous.mode: quorum` с `count: 1`: подтверждённый коммит есть на primary и одной стримящей реплике, пока такая есть.

Жёсткий зональный spread держит по одному поду в каждой зоне, поэтому primary и sync-реплика в одной зоне оказаться не могут. Риск отказа зоны другой: отказала зона, где стоит единственная sync-реплика, а нестрогий режим (`strict: false` у [Zalando](https://github.com/zalando/postgres-operator), `quorum` у [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha)) переходит в async и больше не ждёт новую sync. Тогда последние подтверждённые коммиты могут остаться только на primary, а он тоже в отказавшей зоне. Гарантия RPO 0 для отказа зоны требует строгого режима (`synchronous_mode_strict: true` или `required`) — ценой остановки записи, если реплик не осталось.

Для вывода о высокой нагрузке нужен отдельный профиль: при 4–7 коммитах в секунду окно асинхронной репликации меньше интервала между коммитами, и «потеряно 0» ничего не доказывает. В `e2e/` для этого есть `run.py load` (pgbench: TPS и p50/p95/p99) и писатель с постоянными соединениями в `run.py rpo`.

**Отказ узла.** Остановить один узел (`yc compute instance stop` для инстанса из `yc managed-kubernetes node-group list-nodes`) или удалить его, затем проверить, что поды вернулись, а кворум [Patroni](https://github.com/patroni/patroni), Lease [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) или оператора сохранился. При `node_count = 3` в каждой зоне по одному узлу, поэтому отказ узла совпадает с отказом зоны только пока узел не вернулся. По умолчанию `node_auto_repair = true`, то есть `auto_repair` включён: остановленный инстанс может быть пересоздан автоматически. Для длительного отказа зоны `node_auto_repair` надо выключить, иначе стенд проверяет короткий рестарт, а не отказ зоны.

**Отказ зоны.** Есть два разных сценария, и их нельзя смешивать. Сетевой — это `NetworkChaos` `partition` для подов зоны: они теряют связь с остальными, но узлы, kubelet, API server и диски остаются живы. Это **не отказ зоны**, а проверка потери связи primary с репликами: кворум, окно записи и возврат после `duration`; лидерства кластер от одной изоляции не теряет, потому что Lease и лидерский ключ продлеваются через доступный API server. Отказ железа — это `yc compute instance stop` с выключенным `auto_repair`: уходят узел, kubelet и доступ к диску, под с зональным PVC остаётся `Pending`, пока зона не вернётся. Ни один из сценариев не проверяет потерю самого диска.

Control plane Kubernetes (мастер) зональный в `ru-central1-d`: падение этой зоны уносит API server, поэтому автоматического повышения не будет ни у одного варианта. Отказ зоны проверяется на `ru-central1-a` и `ru-central1-e`; отказ `ru-central1-d` — отдельный сценарий, который стенд не покрывает.

**Плановое обслуживание.** `kubectl drain` узла: проверьте PDB, время переезда и потерю данных. У [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator) PDB создаёт оператор, у [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) — два PDB с `maxUnavailable: 1` (члены и pgBouncer). У CloudNativePG и Zalando PDB primary запрещает eviction (`disruptionsAllowed: 0`), поэтому drain узла с лидером сначала требует switchover; у Percona eviction разрешён, лидера переключает Patroni; у postgres-ha drain вытесняет одного из трёх членов, кворум сохраняется, а лидера переизбирает агент. Бюджет для пулера есть только у postgres-ha (`maxUnavailable: 1`) и Percona (`minAvailable: 1`): CloudNativePG и Zalando PDB для пулера не создают, и его под вытесняется без проверки — из трёх реплик остаются две. PDB не участвует в отказе зоны: он ограничивает только добровольное вытеснение.

### Ожидаемое поведение при отказе

| Вариант | Кто повышает реплику | Отказ пода primary | Отказ железа зоны, где был primary |
|---|---|---|---|
| `postgres-ha` | агент чарта по Lease | новый primary; RPO 0, если sync-реплика жива | новый primary, если control plane доступен; RPO зависит от зоны sync-реплики |
| `postgres-cnpg` | оператор | новый primary; репликация async, возможна потеря | то же, плюс нужен API server; при отказе зоны с control plane повышения не будет |
| `postgres-zalando` | Patroni | новый лидер; RPO 0, если sync-реплика жива | новый лидер, если control plane доступен; при отказе зоны с sync-репликой возможна потеря |
| `postgres-percona` | Patroni | новый лидер; репликация async, возможна потеря | то же, плюс нужен API server |
| `postgres-stackgres` | Patroni | новый primary; репликация async, возможна потеря | то же, плюс нужен API server |

RPO 0 в таблице относится к отказу пода: подтверждённый коммит есть на primary и sync-реплике. При отказе железа зоны этого недостаточно: sync-реплика могла быть в отказавшей зоне, а нестрогий режим переходит в async. Жёсткий spread не позволяет primary и sync-реплике делить зону, поэтому риск — не совместное размещение, а потеря единственной sync-реплики. Поэтому RPO при отказе зоны измеряется отдельно, остановкой узла, и не выводится из отказа пода. `zone-partition` в этой таблице не участвует: это сетевой сценарий, а не отказ зоны.

### Результаты прогона

**Замеры ниже относятся к четырём вариантам:** `postgres-ha`, `postgres-cnpg`, `postgres-zalando` и `postgres-percona`. [StackGres](https://github.com/ongres/stackgres) в этом прогоне не участвовал — манифесты и e2e-класс добавлены позже. Его колонок в таблицах замеров нет, и числа для него не выводятся из чужих результатов.

Кластер `postgres-lab-e2e`, Kubernetes 1.35.1, зональный мастер в `ru-central1-d`, узлы `rc1a-pg-emek`, `rc1d-pg-evyv` и `rc1e-pg-ific` (2 vCPU / 16 ГБ, по одному в `ru-central1-a`, `ru-central1-d`, `ru-central1-e`), публичных IP у узлов нет. Все 17 ресурсов Terraform созданы одним `apply`, все четыре варианта развернулись по 6 подов — 24 пода вместе. Замеры сняты при включённых пулерах: у каждого варианта три реплики pgBouncer, и путь через пулер проверен и в `functional`, и в `failover`.

**Память.** Requests подов данных и пулеров — по 1,25 ГиБ на узел, фактическое потребление узла — 1,62–1,79 ГиБ, это 12–13% allocatable (12,8 ГиБ). Поды всех четырёх вариантов помещаются с запасом: OOM и eviction за прогон не было. Лимит памяти пода данных в текущих манифестах — 2 ГиБ: 512 МБ `shared_buffers` и 200 соединений в прежний 1 ГиБ не помещаются.

**Версии сервера** (`SHOW server_version`; `shared_buffers` / `max_connections` — значения на момент прогона, в текущих манифестах для нагрузочного профиля 512MB / 200):

| Вариант | Версия | `shared_buffers` / `max_connections` |
|---|---|---|
| `postgres-ha` | 18.7 (Debian 18.7-1.pgdg12+5) | 256MB / 100 |
| `postgres-cnpg` | 18.7 (Debian 18.7-1.pgdg13+5) | 256MB / 100 |
| `postgres-zalando` | 18.3 (Ubuntu 18.3-1.pgdg22.04+1) | 256MB / 100 |
| `postgres-percona` | 18.7, Percona Server for PostgreSQL 18.7.1 | 128MB / 100 |

**Запись и чтение.** Все четыре варианта прошли `CREATE TABLE`, `INSERT` и `SELECT count(*)` напрямую через под, через сервис primary и через pgBouncer. У [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) и [Percona](https://github.com/percona/percona-postgresql-operator) в `pg_stat_replication` по две записи `streaming` (async), у [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) — две `quorum` при `synchronous_standby_names = ANY 1 (...)`, у [Zalando](https://github.com/zalando/postgres-operator) — одна `sync` и одна `async` при `synchronous_mode`.

**Переключение primary** (под текущего primary удалён без grace-периода; каждые 0,5 с открывается новое соединение `psql` через сервис primary; один замер на вариант без нагрузки):

| Вариант | Было → стало | Первая запись, с | Через pgBouncer, с | Healthy, с | Комментарий |
|---|---|---|---|---|---|
| `postgres-ha` | `postgres-ha-0` (D) → `postgres-ha-1` | 10,4 | 15,9 | 26,0 | агент по Lease, fencing; пулер дольше на 5,6 с |
| `postgres-cnpg` | `postgres-cnpg-1` (D) → `postgres-cnpg-2` | 26,4 | 32,1 | 57,9 | оператор дожидается завершения старого пода; пулер дольше на 5,6 с |
| `postgres-zalando` | `postgres-zalando-0` (E) → тот же под | 18,4 | 39,3 | 45,6 | StatefulSet вернул под раньше, чем истёк лидерский ключ: смены лидера не было, простой равен запуску пода |
| `postgres-percona` | `postgres-percona-instance1-krzq-0` (A) → `…-pzv8-0` | 9,6 | 15,1 | 25,3 | Patroni; `server_login_retry = 1` |

При удалении пода StatefulSet может вернуть тот же под раньше, чем истечёт лидерский ключ, и Patroni оставит лидерство ему. У Percona лидер сменился, и окно записи осталось в пределах запуска нового пода.

**Исправление pgBouncer у Percona.** С дефолтным `server_login_retry = 15` запись через пулер в прошлых замерах восстанавливалась за 15,1 и 43,0 с при прямых 9,5 и 21,2 с. С `server_login_retry = 1` — за 9,3 и 10,2 с при прямых 4,6 и 5,5 с. В этом прогоне на операторе 3.1.1 пулер дал 15,1 с при 9,6 с напрямую: настройка сокращает окно, но не убирает его, пока upstream не заменит ретрай на `RECONNECT` по колбэку Patroni (issue #1850).

**RPO, низконагрузочный baseline** (две нити пишут подтверждённые строки через сервис, primary удаляется через 8 с, после восстановления сравнивается подтверждённый и фактически записанный `seq`):

| Вариант | Подтверждено коммитов | Потеряно | Первая запись после отказа, с |
|---|---|---|---|
| `postgres-ha` | 320 | 0 | 18,8 |
| `postgres-cnpg` | 337 | 0 | 21,3 |
| `postgres-zalando` | 245 | 0 | 17,6 |
| `postgres-percona` | 419 | 0 | 17,2 |

На такой нагрузке (4–7 подтверждённых коммитов в секунду на вариант) окно асинхронной репликации у [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) и [Percona](https://github.com/percona/percona-postgresql-operator) короче интервала между коммитами, поэтому потерянных подтверждённых записей не было ни у одного варианта. [Zalando](https://github.com/zalando/postgres-operator) и [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) на этой нагрузке тоже не теряли: у них синхронная репликация, и sync-реплика была жива. Это результат для отказа пода, а не для отказа зоны: RPO при отказе зоны этим прогоном не измерялся. Таблица оставлена как baseline — она не доказывает поведение на высокой нагрузке.

**Нагрузочный профиль.** В `e2e/` добавлены два инструмента, которых не хватало для вывода о высокой нагрузке:

```bash
cd e2e
python3 run.py load --variants postgres-cnpg    # TPS, p50/p95/p99, лаг
python3 run.py rpo  --variants postgres-cnpg    # отказ под нагрузкой
```

`load` запускает `pgbench` через сервис primary с постоянными соединениями (`-c 32 -j 8 -T 300 -M prepared`) и пишет в отчёт TPS, среднюю задержку, p50/p95/p99, число failed-транзакций и максимальный лаг репликации. `rpo` теперь держит постоянное соединение на поток (по умолчанию 16 потоков, 180 секунд), поэтому подтверждённых коммитов на порядки больше прежних 4–7 в секунду. Отдельно считается `in_doubt_total`: записи, на которые клиент получил ошибку, но строка всё-таки оказалась в таблице.

Профиль рассчитан на один вариант за прогон: пять вариантов одновременно на трёх узлах 2 vCPU делят процессор. PVC в манифестах увеличен до 20 ГиБ, `shared_buffers` — до 512 МБ, `max_connections` — до 200: на 1 ГиБ диск заполняется за минуты нагрузки. Числа этого профиля в статью нужно добавлять после прогона на стенде; выдумывать их нельзя.

**PDB и `drain`** (`kubectl drain --dry-run=server` по каждому узлу, состояние на момент замера):

| Узел | Что стоит на узле | Результат |
|---|---|---|
| `rc1a-pg-emek` | primary [Percona](https://github.com/percona/percona-postgresql-operator), реплики [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) и [Zalando](https://github.com/zalando/postgres-operator), pgBouncer | drain проходит |
| `rc1d-pg-evyv` | primary [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) и [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha), реплики [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator), pgBouncer | заблокирован: PDB `postgres-cnpg-primary` (`minAvailable: 1`, `disruptionsAllowed: 0`) |
| `rc1e-pg-ific` | master [Zalando](https://github.com/zalando/postgres-operator), реплики остальных трёх вариантов, pgBouncer | заблокирован: PDB `postgres-postgres-zalando-pdb` (`minAvailable: 1`, `disruptionsAllowed: 0`) |

Остальные PDB eviction разрешают: у [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) оба PDB с `maxUnavailable: 1`, у [Percona](https://github.com/percona/percona-postgresql-operator) — `minAvailable: 1` на трёх подах (допускается 2 eviction, поэтому primary тоже выселяется), у [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) PDB реплик — 1 из 2, у [Zalando](https://github.com/zalando/postgres-operator) PDB мастера не даёт выселить лидера, но не мешает остальным подам.

Отдельно у [Zalando](https://github.com/zalando/postgres-operator) остаётся PDB `postgres-postgres-zalando-critical-op-pdb` (`maxUnavailable: 0`) со статусом `expectedPods: 3`, `currentHealthy: 1`, `disruptionsAllowed: 0`, хотя селектор `critical-operation: "true"` не матчит ни одного пода. На `drain` это не влияет, его блокирует PDB мастера, но статус PDB после снятия метки не пересчитался.

**Найденные дефекты стенда.** Клиент из пода в namespace не мог подключиться к [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha): `allowedClients` с `ipBlock: 10.112.0.0/16` на [Cilium](https://github.com/cilium/cilium) в Managed Kubernetes не матчит источник, и соединение падало по таймауту. Работали только соединения между подами самого чарта, которые разрешены отдельным `podSelector`. В `helm/postgres-ha/values.yaml` добавлен `podSelector: {}` (все поды namespace), ipBlock оставлен для внешних адресов; после правки запись из клиентского пода проходит.

Второй дефект нашёлся в манифесте пулера [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg): в `operators/cnpg/pooler.yaml` была устаревшая группа `pooler.cnpg.io/v1`. Оператор 1.30 ставит CRD `poolers.postgresql.cnpg.io`, поэтому `kubectl apply` падал с `no matches for kind "Pooler"`, и пулер не создавался. Манифест переведён на `postgresql.cnpg.io/v1`, e2e-харнесс после установки оператора ждёт и CRD `poolers.postgresql.cnpg.io`. После правки все три реплики пулера поднимаются, а `failover` измеряет путь через pgBouncer у CloudNativePG.

### Актуальность версий

Фиксируйте в таблице: версию сервера из `SHOW server_version`, версию чарта (`helm list`), дату релиза образа и дату последнего коммита оператора. Отдельно отметьте, как быстро вендор подтягивает CVE и новые мажорные версии.

| Компонент | В стенде | Актуально | Что изменилось |
|---|---|---|---|
| PostgreSQL | 18.7 | 19.0 | 18.7 — релиз 2026-11-12, 19.0 — 2026-11-19; мажор 19 уже есть у [Percona](https://github.com/percona/percona-postgresql-operator), но в стенде оставлен 18.7 для сравнения одинаковых миноров |
| Bugs5382 [`postgres-ha`](https://github.com/Bugs5382/helm-postgres-ha) | 1.0.3, образ 18.7-bookworm | 1.0.3 | релиз 2026-11-16; чарт по умолчанию несёт 18.6, в стенде закреплён 18.7 тегом и digest |
| cert-manager | v1.21.3 | v1.21.3 | нужен [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) для mTLS; CRD ставятся вместе с чартом |
| [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) | 1.30.2 | 1.30.2 | релиз 2026-11-17; PostgreSQL 14 больше не поддерживается, по умолчанию 18.7 |
| [Zalando Postgres Operator](https://github.com/zalando/postgres-operator) | 2.0.3, [Spilo](https://github.com/zalando/spilo) 18:4.1-p2 | 2.0.3 | релиз 2026-10-02; Spilo собран с PostgreSQL 18.3; отдельного тега на 18.7 нет |
| [Percona Operator for PostgreSQL](https://github.com/percona/percona-postgresql-operator) | 3.1.1, образ 18.7.1-2, pgBouncer 1.26.1-2 | 3.1.1 | релиз 2026-12-01; добавлена поддержка PostgreSQL 19 (образ 19.0.1-2) и исправлен pause/resume pgBouncer 1.26 |
| [StackGres](https://github.com/ongres/stackgres) | 1.19.7, образ `patroni` 4.1.5-pg18.7-build-6.60 | 1.19.7 | релиз 2026-12-04; PostgreSQL 18.7 добавлен в 1.19.6; в живом прогоне не участвовал |

Расхождение по вине вендора осталось одно: у [Zalando](https://github.com/zalando/postgres-operator) точный минор задаёт сборка [Spilo](https://github.com/zalando/spilo), а не тег оператора. `spilo-18:4.1-p2` — это 18.3, хотя версия PostgreSQL в CR указывается мажором `18`; отдельного тега на 18.7 нет. [Percona](https://github.com/percona/percona-postgresql-operator) после обновления образа сравнялась с upstream 18.7, у [StackGres](https://github.com/ongres/stackgres) 1.19.7 тоже 18.7.

**Что изменилось в issue с прошлого прогона:**

- Percona [#1850](https://github.com/percona/percona-postgresql-operator/issues/1850) — pgBouncer после смены лидера ждёт `server_login_retry` секунд, клиент получает `FATAL: SSL required`. В стенде обойдено настройкой `server_login_retry: "1"`; в 3.1.1 исправления нет. 2026-11-25 мейнтейнеры решили не уменьшать ретрай, а слать `RECONNECT` по колбэку Patroni при смене роли; настройка остаётся в CR до реализации.
- [Bugs5382/helm-postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) [#94](https://github.com/Bugs5382/helm-postgres-ha/issues/94) — issue остаётся открытым: PR #95 убрал гонку switchover в e2e-тестах чарта, но таймауты записи через пулер и переполнение диска в матрице не воспроизведены. В 1.0.3 исправления нет; в стенде `drain --dry-run=server` и удаление primary проходят без ошибок чарта.
- В самом репозитории открытых issue нет: четырнадцать PR смержены.

## E2E-прогон

Сценарии из раздела «Сценарии сравнения» собраны в скрипты `e2e/`. Зависимостей кроме `kubectl` и `helm` нет: только стандартная библиотека Python 3.11+. Стенд должен быть уже поднят, имя кластера по умолчанию `postgres-lab-e2e` (суффикс `-e2e` — обещание, что стенд одноразовый).

```bash
cd e2e
python3 run.py install     # cert-manager, postgres-ha и четыре оператора, CR
python3 run.py collect     # версии, запись, сервис, pgBouncer, PDB, drain
python3 run.py failover    # удалить primary и замерить окно записи
python3 run.py rpo         # писать под нагрузкой и посчитать потери
python3 run.py load        # pgbench: TPS и перцентили задержки
python3 run.py all         # install + collect + failover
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
| задержка сети | `./chaos/run.sh delay postgres-ha 50ms 120s` | latency коммита, очередь пулера | p99 в заданном бюджете |
| давление CPU | `./chaos/run.sh stress postgres-cnpg 120s` | троттлинг, продление Lease | нет ложного failover |
| убрать всё | `./chaos/run.sh cleanup` | — | CR удалены, кластер здоров |

Скрипт отказывается работать, если текущий context не заканчивается на `-e2e`: эксперименты разрушительные. Селекторы primary различаются у вариантов и уже зашиты в `chaos/run.sh`.

**Ограничения.** `zone-partition` — это `NetworkChaos partition`, а не отказ зоны (см. «Отказ пода, узла и зоны»). [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh) не умеет отказ зоны как железа: `PodChaos` и `NetworkChaos` проверяют процесс и сеть, но не потерю узла и диска. Для отказа железа нужен `yc compute instance stop` с выключенным `auto_repair`. `primary-partition` изолирует primary от реплик, но не от API server; для проверки fencing нужно отдельно блокировать API или останавливать kubelet. На [Cilium](https://github.com/cilium/cilium) `NetworkChaos` надо прогнать отдельно: если `tc` в netns пода не срабатывает, остаётся cloud-level остановка узла. `PodChaos pod-failure` подменяет образ на pause, поэтому в закрытом registry нужен доступный pause-образ. IOChaos в скрипт не включён: путь к `PGDATA` у вариантов разный, а ошибка в `path` может повредить данные.

## Ограничения стенда

- **У PostgreSQL нет официального Helm-чарта.** В Helm есть только community-чарты; из них в стенде остался [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) — полноценный failover без CRD, но с агентом внутри пода. Операторы дают больше готовых сценариев и управление через CR, поэтому в стенде один чарт и четыре оператора: сравнение идёт не только между чартами, как в [лаборатории Redis/Valkey](https://github.com/patsevanton/k8s-redis-valkey-lab).
- **[postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) требует [cert-manager](https://github.com/cert-manager/cert-manager), а на [Cilium](https://github.com/cilium/cilium) — Cilium-политики.** NetworkPolicy чарт создаёт сам, отдельно её ставить не нужно; mTLS выпускается через cert-manager. На Cilium одной NetworkPolicy мало: API server стоит вне pod-сети, обычная политика не может его выбрать, и без `networkPolicy.cilium.enabled: true` агент не получит Lease (см. «Установка вариантов»). Чарт 1.0.3 вышел 2026-11-16. Жёсткая anti-affinity требует по узлу на каждого из трёх членов — на меньшем кластере её надо переключить в `soft`.
- **Бэкапы у Percona и postgres-ha выключены.** У [Percona](https://github.com/percona/percona-postgresql-operator) в CR стоит `backups.enabled: false`, у [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) — `backup.enabled: false`: с [WAL-G](https://github.com/wal-g/wal-g) и [pgBackRest](https://github.com/pgbackrest/pgbackrest) добавляются объектное хранилище, PVC и отдельные задания. Для сравнения базового кластера они не нужны, включаются отдельно.
- **RPO 0 не выводится из отказа зоны.** Подтверждённый коммит лежит на primary и sync-реплике, пока та жива и режим строгий; отказ зоны с единственной sync-репликой переводит нестрогий режим в async. Потеря двух зон, региона или диска — это уже бэкапы и PITR; стенд их не проверяет.
- **Нагрузочный профиль — один вариант за прогон.** Честное сравнение TPS получается только при `--variants <один>`. PVC в манифестах — 20 ГиБ: `helm upgrade` у [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) не расширяет уже созданный PVC.
- **[Zalando](https://github.com/zalando/postgres-operator) тянет образ [Spilo](https://github.com/zalando/spilo) целиком.** Обновление до 18.7 требует новой сборки Spilo.

## Какие проекты не тестируются и почему

Просмотрены чарты и операторы PostgreSQL из ArtifactHub и GitHub, которые ставятся на обычный Kubernetes. Отбор механический: проект без коммитов за последние 12 месяцев в охват не входит. Из оставшихся берутся решения, которые устанавливаются в обычный кластер через `helm install` или `kubectl apply`, не требуют коммерческого доступа и не повторяют профиль, который в стенде уже измеряется.

[Bitnami](https://github.com/bitnami/containers) и чарты на его образах исключены из-за образов: в основном репозитории они публикуются только как `latest`, неизменяемые версии вынесены в `bitnamilegacy`, но это те же образы — закрепить тег или digest нечем. [Crunchy PGO](https://github.com/CrunchyData/postgres-operator) и [KubeDB](https://kubedb.com/docs/latest/setup/) — коммерческие: PGO ставится через kustomize и тянет образы из Crunchy Data Developer Portal с отдельными условиями, KubeDB требует подписку. Juju-чармы и платформенные каталоги (OpenShift OperatorHub, VMware VKS) — не чарты и не операторы для обычного кластера: `helm install` и `kubectl apply` вне своей платформы для них не работают. [cetic/helm-postgresql](https://github.com/cetic/helm-postgresql) в архиве: последний коммит 2024-02-12, чарт не догоняет ни версии PostgreSQL, ни версии Kubernetes. [CloudPirates `postgres`](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/postgres) не форк Bitnami и работает на официальном образе `docker.io/postgres`, но повторяет [`bitnami/postgresql`](https://github.com/bitnami/charts/tree/main/bitnami/postgresql): мастер и standby без повышения. Аналога [`bitnami/postgresql-ha`](https://github.com/bitnami/charts/tree/main/bitnami/postgresql-ha) с repmgr и Pgpool-II в наборе нет, поэтому failover CloudPirates не покрывает, а [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) в стенде его уже измеряет.

[StackGres](https://github.com/ongres/stackgres) в охват входит и уже добавлен в стенд: манифесты, e2e-класс и селекторы Chaos Mesh лежат в репозитории, живого прогона с ним пока не было. В таблицу исключённых он не входит.

| Причина | Кто | Что именно |
|---|---|---|
| Bitnami и его форки | [bitnami/containers](https://github.com/bitnami/containers) и чарты на его образах | В основном репозитории образы публикуются только как `latest`; неизменяемые версии перенесены в `bitnamilegacy`, но это те же образы |
| Коммерческая лицензия или портал | [Crunchy PGO](https://github.com/CrunchyData/postgres-operator), [KubeDB](https://kubedb.com/docs/latest/setup/) | PGO ставится через kustomize и тянет образы из Crunchy Data Developer Portal с отдельными условиями; KubeDB требует подписку |
| Репозиторий в архиве | [cetic/helm-postgresql](https://github.com/cetic/helm-postgresql) | Последний коммит 2024-02-12: чарт не догоняет ни версии PostgreSQL, ни версии Kubernetes |
| Не чарт и не оператор для обычного кластера | Juju-чармы и платформенные каталоги (OpenShift OperatorHub, VMware VKS) | `helm install` и `kubectl apply` для них не работают вне своей платформы |
| Дублирование уже покрытого профиля | [CloudPirates `postgres`](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/postgres) | Повторяет [`bitnami/postgresql`](https://github.com/bitnami/charts/tree/main/bitnami/postgresql): мастер и standby без повышения. Аналога [`bitnami/postgresql-ha`](https://github.com/bitnami/charts/tree/main/bitnami/postgresql-ha) (repmgr + Pgpool-II) в наборе нет, поэтому failover не покрывается, а [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) в стенде его уже измеряет |

В репозитории пока собраны пять вариантов; остальные добавляются по мере подготовки манифестов, по одному-два за прогон.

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

# Затем релизы Helm, cert-manager и сами операторы
helm uninstall postgres-ha -n postgresql-lab 2>/dev/null
helm uninstall cert-manager -n cert-manager 2>/dev/null
helm uninstall cnpg -n cnpg-system 2>/dev/null
helm uninstall postgres-operator -n postgres-operator 2>/dev/null
helm uninstall pg-operator -n percona 2>/dev/null
helm uninstall stackgres-operator -n stackgres 2>/dev/null

# Namespace, сети и узлы
kubectl delete namespace postgresql-lab

cd terraform
terraform destroy
```

Пулер CloudNativePG — отдельный CR, и удаление кластера его не убирает, поэтому в блоке он идёт первым. PVC за собой оставляет Helm-вариант: StatefulSet не задаёт политику удаления PVC и по умолчанию их сохраняет (`Retain`), а `helm uninstall` сносит StatefulSet. У [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha) PVC трёх членов и его секреты с Lease переживают удаление релиза. Операторы, наоборот, удаляют PVC вместе со своим CR: у [Zalando](https://github.com/zalando/postgres-operator) это `enable_persistent_volume_claim_deletion`, [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) и [Percona](https://github.com/percona/percona-postgresql-operator) чистят диски при удалении кластера. [StackGres](https://github.com/ongres/stackgres) PVC не удаляет: после `kubectl delete sgcluster` поды и StatefulSet уходят, а диски остаются — их удаляют отдельно, с `kubectl get pvc -l app=StackGresCluster` и проверкой reclaim policy у PV. Поэтому порядок в блоке выше важен: сначала CR, потом операторы — иначе финализаторы CR некому снять. [cert-manager](https://github.com/cert-manager/cert-manager) удаляется после [postgres-ha](https://github.com/Bugs5382/helm-postgres-ha): его CRD чарт не снимает, и Certificate-объекты должны уйти вместе с релизом.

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
- cert-manager: <https://github.com/cert-manager/cert-manager>
- Чарт CloudPirates: <https://github.com/CloudPirates-io/helm-charts>
- CloudNativePG: <https://github.com/cloudnative-pg/cloudnative-pg>
- Zalando Postgres Operator: <https://github.com/zalando/postgres-operator>
- Percona Operator for PostgreSQL: <https://github.com/percona/percona-postgresql-operator>
- StackGres: <https://github.com/ongres/stackgres>
- Чарт StackGres и релизы: <https://stackgres.io/doc/latest/install/helm/> и <https://gitlab.com/ongresinc/stackgres/-/releases>
- PGO (Crunchy Data Postgres Operator), форк которого развивает Percona: <https://github.com/CrunchyData/postgres-operator>
- Официальный образ PostgreSQL: <https://hub.docker.com/_/postgres>
