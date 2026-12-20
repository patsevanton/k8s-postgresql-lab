# PostgreSQL в Kubernetes: отказоустойчивость и замеры

## Введение

Стенд проверяет, как решения для запуска PostgreSQL в Kubernetes переживают отказы. Рассматриваются четыре оператора — [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) ([Spilo](https://github.com/zalando/spilo) + [Patroni](https://github.com/patroni/patroni)), [Percona](https://github.com/percona/percona-postgresql-operator) (PGO + Patroni) и [StackGres](https://github.com/ongres/stackgres) (Patroni + PgBouncer и служебные sidecar). Terraform поднимает управляемый кластер в Yandex Cloud, Helm-чарт и CR-манифесты разворачивают четыре варианта рядом, и каждый проходит одинаковые проверки: функциональность, отказ primary, PDB и плановое обслуживание. Отказ узла и отказ зоны — отдельные воспроизводимые сценарии: их результаты публикуются отдельно и не выводятся из отказа пода.  Кроме отказоустойчивости, варианты сравниваются по функциональности и актуальности версии, потреблению ресурсов и ограничениям при эксплуатации.

Дальше в статье — команды установки и проверок, ожидаемое поведение при отказах и результаты живого прогона: версии серверов, время переключения primary, TPS и память подов. Живой прогон проходят все четыре варианта: [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator), [Percona](https://github.com/percona/percona-postgresql-operator) и [StackGres](https://github.com/ongres/stackgres) разворачиваются и проходят проверки из «Сценариев сравнения», а замеры и ограничения собраны в разделе «Результаты прогона». Повторить прогон можно скриптами из `e2e/` (см. «E2E-прогон») или расширить новыми сценариями.

### Вопросы, на которые отвечает статья

1. **Переживают ли все четыре варианта отказ primary**, и с каким окном записи?
2. **Теряются ли подтверждённые записи** при отказе primary под нагрузкой?
3. **Переживает ли кластер отказ узла и отказ зоны** и возвращается ли в норму сам?
4. **Не становится ли пулер узким местом**, и что меняет режим `transaction`?
5. **Какой вариант быстрее** на одинаковом профиле и где упирается стенд?
6. **Какие гарантии стенд не проверяет** — что остаётся за рамками прогона?

Ответы — в заключении, после разбора стенда и результатов прогона.

**Содержание:** [Что разворачивается](#что-разворачивается) · [Мониторинг](#мониторинг-victoriametrics-и-grafana) · [Сценарии сравнения](#сценарии-сравнения) · [Результаты прогона](#результаты-прогона) · [Бэкапы и восстановление](#бэкапы-и-восстановление) · [Ограничения стенда](#ограничения-стенда) · [Заключение](#заключение-ответы-на-вопросы)

## Что разворачивается

Четыре варианта — четыре оператора. [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator), [Percona](https://github.com/percona/percona-postgresql-operator) и [StackGres](https://github.com/ongres/stackgres) управляют кластером через CR (Custom Resource) и переключают лидера сами. Пулер есть у всех четырёх, и у каждого он родной: отдельный CR `Pooler` у CloudNativePG, секция `connectionPooler` в CR кластера у Zalando, `proxy.pgBouncer` у Percona и sidecar `pgbouncer` в поде с базой у StackGres.

| Вариант | Поды с данными | Всего подов | PostgreSQL в стенде |
|---|---|---|---|
| [`cnpg`](https://github.com/cloudnative-pg/cloudnative-pg) — оператор CloudNativePG 1.31.0 | 3 | 6 (3 PostgreSQL + 3 pgBouncer) | 18.7 |
| [`zalando`](https://github.com/zalando/postgres-operator) — оператор Zalando 2.0.3, Spilo + Patroni | 3 | 6 (3 PostgreSQL + 3 pgBouncer) | 18.3 (Spilo 18:4.1-p2) |
| [`percona`](https://github.com/percona/percona-postgresql-operator) — оператор Percona 3.1.1, PGO-форк + Patroni | 3 | 6 (3 PostgreSQL + 3 pgBouncer) | 18.7.1 |
| [`stackgres`](https://github.com/ongres/stackgres) — оператор StackGres 1.19.8, Patroni + sidecar-контейнеры | 3 | 3 (PgBouncer и служебные контейнеры в поде с базой) | 18.7 |

У всех четырёх вариантов режим одинаковый — управляемый кластер с автоfailover и pgBouncer; у [StackGres](https://github.com/ongres/stackgres) PgBouncer работает sidecar, отдельных подов пулера нет. Подов с данными у каждого варианта три: primary и две реплики.

Всего подов — поды с данными и отдельные поды пулеров. Поды операторов в подсчёт не входят: [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator), [Percona](https://github.com/percona/percona-postgresql-operator) и [StackGres](https://github.com/ongres/stackgres) добавляют по одному поду в свои namespace. Три варианта с отдельными пулерами вместе — 18 подов, [StackGres](https://github.com/ongres/stackgres) добавляет три пода без отдельных пулеров: всего 21. Расчёт памяти на узлах, раскладка при строгом spread и ограничение нагрузочного профиля — в разделе «Установка вариантов».

**Пулер.** У [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator) — три отдельных пода [pgBouncer](https://github.com/pgbouncer/pgbouncer), столько же, сколько подов с данными; у [StackGres](https://github.com/ongres/stackgres) PgBouncer — sidecar в каждом из трёх подов с базой, отдельных подов пулера нет.  Строгий зональный spread задан у всех четырёх вариантов: у [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Percona](https://github.com/percona/percona-postgresql-operator) и [StackGres](https://github.com/ongres/stackgres) — в CR, у [Zalando](https://github.com/zalando/postgres-operator) — через `topologySpreadConstraints` в CR.

Режим `session` выбран для одинаковых условий замера. `transaction` даёт настоящее мультиплексирование, но ломает состояние сессии и подготовленные выражения — это отдельный сценарий, а не базовый.

Размер пула под 240 клиентов нагрузочного профиля (пять генераторов по 48) в режиме `session`, где каждый клиент держит серверное соединение. `default_pool_size` считает соединения от PgBouncer к PostgreSQL на один пул: у `cnpg`, `zalando` и `percona` пулер — отдельный Deployment из трёх подов и на каждый пул приходится 90 соединений, у `stackgres` PgBouncer один — sidecar в primary-поде, и его пул покрывает всех клиентов целиком (270). У Zalando значение задаётся через `maxDBConnections: 540`, у StackGres клиентский лимит — `max_client_conn: 400`. Во всех вариантах суммарно 270 серверных соединений, различается только число пулов, в которых они разложены.

Схема для `cnpg`, `zalando` и `percona`:

```mermaid
flowchart TD
    C["240 клиентов"] --> S["Service пулера :5432<br/>трафик делится между подами"]

    subgraph D["Deployment пулера — три отдельных пода"]
        direction LR
        P1["pod PgBouncer<br/>пул 90"]
        P2["pod PgBouncer<br/>пул 90"]
        P3["pod PgBouncer<br/>пул 90"]
    end

    subgraph PG["Поды PostgreSQL — три пода"]
        direction LR
        L["pod PostgreSQL<br/>leader (primary)<br/>max_connections = 400"]
        R1["pod PostgreSQL<br/>replica (sync)"]
        R2["pod PostgreSQL<br/>replica (async)"]
    end

    S --> P1
    S --> P2
    S --> P3
    P1 --> L
    P2 --> L
    P3 --> L
    L -.->|sync| R1
    L -.->|async| R2

    classDef pool fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef leader fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef replica fill:#f3f4f6,stroke:#9ca3af,color:#374151
    class P1,P2,P3 pool
    class L leader
    class R1,R2 replica
```

Итог: `3 пула × 90 = 270` серверных соединений.

Схема для `stackgres`:

```mermaid
flowchart TD
    C["240 клиентов"] --> S["Service stackgres:5432"]

    subgraph P1["pod PostgreSQL — leader (primary)"]
        direction LR
        E["Envoy"] --> B1["PgBouncer<br/>пул 270"] --> PG1["PostgreSQL<br/>leader"]
    end

    subgraph P2["pod PostgreSQL — replica (sync)"]
        direction LR
        B2["PgBouncer sidecar<br/>не в клиентском пути"] --- PG2["PostgreSQL<br/>replica"]
    end

    subgraph P3["pod PostgreSQL — replica (async)"]
        direction LR
        B3["PgBouncer sidecar<br/>не в клиентском пути"] --- PG3["PostgreSQL<br/>replica"]
    end

    S --> E
    PG1 -.->|sync| PG2
    PG1 -.->|async| PG3

    classDef pool fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef leader fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef replica fill:#f3f4f6,stroke:#9ca3af,color:#374151
    classDef inactive fill:#ffffff,stroke:#9ca3af,stroke-dasharray:4 3,color:#6b7280
    class E,B1 pool
    class PG1 leader
    class PG2,PG3 replica
    class B2,B3 inactive
```

Итог: `1 пул × 270 = 270` серверных соединений.

Зачем Envoy: PgBouncer в поде StackGres слушает Unix-сокет, а не TCP-порт на pod IP, поэтому Service `stackgres:5432` попадает в сетевой вход пода — Envoy, который принимает соединение и передаёт его локальному PgBouncer по сокету. У реплик такие же sidecar-контейнеры есть, но сервис primary в их путь не ведёт; подробнее — в [архитектуре StackGres](https://stackgres.io/doc/latest/intro/architecture/).

Пула меньше 90 серверных соединений на под PgBouncer (и меньше 270 у единственного PgBouncer в StackGres) на профиль из 240 клиентов не хватает: клиенты получают `query_wait_timeout` и обрывы. Эти соединения идут в primary PostgreSQL, у реплик базы своих пулов нет. У Percona путь через пулер поднимается, потому что в `proxy.pgBouncer.config.global` добавлен `ignore_startup_parameters: extra_float_digits,options` — без него клиент получает `unsupported startup parameter in options: statement_timeout`. `max_connections = 400` оставляет запас на прямые клиентские подключения и этот профиль.

Где задаётся режим и что нужно поменять для `transaction`:

| Вариант | Где задаётся `pool_mode` | Дефолт оператора | Для `transaction` |
|---|---|---|---|
| `cnpg` | `Pooler.spec.pgbouncer.poolMode` — `operators/cnpg/pooler.yaml` | `session` | `poolMode: transaction` |
| `zalando` | `postgresql.connectionPooler.mode` в CR — `operators/zalando/postgres-cluster.yaml` | `transaction` | убрать явный `mode: session` |
| `percona` | отдельного поля нет, `pgbouncer.ini` собирает PGO — `proxy.pgBouncer` | `session` | `proxy.pgBouncer.config.global.pool_mode`; проверить, что оператор не перетирает значение |
| `stackgres` | `SGPoolingConfig.pgBouncer.pgbouncer.ini.pgbouncer.pool_mode` — `operators/stackgres/pooling-config.yaml` | `session` | `pool_mode: transaction` |

Отдельный прогон в этом режиме — [#81](https://github.com/patsevanton/k8s-postgresql-lab/issues/81).

Для сравнения выбран PostgreSQL 18.7 — последний минор ветки 18 (релиз 2026-11-12). Upstream 19.0 доступен с 2026-11-19; в стенде он не запущен, чтобы сравнивать одинаковый минор: [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) 1.31 по умолчанию ставит 19.0, но здесь образ закреплён на 18.7, [Spilo](https://github.com/zalando/spilo) собран с 18.3, [Percona](https://github.com/percona/percona-postgresql-operator) 3.1.1 уже умеет 19.0.1 (образ 19.0.1-2), но здесь запущен 18.7 (образ 18.7.1-3), а [StackGres](https://github.com/ongres/stackgres) 1.19.6+ поставляет 18.7. Сравнение версий в стенде и актуального upstream вынесено в раздел «Актуальность версий».

### Состав подов

Поды с данными и поды пулера — разные уровни: у CloudNativePG, Zalando и Percona пулер это отдельные поды, у StackGres — sidecar в поде с базой. Поэтому spread и PDB ниже разведены по двум таблицам: одна описывает поды PostgreSQL, вторая — пулер.

**Разложение по зонам — поды PostgreSQL.**

| Вариант | Механизм | `topologyKey` | `whenUnsatisfiable` | `maxSkew` | Селектор | Манифест |
|---|---|---|---|---|---|---|
| `cnpg` | `topologySpreadConstraints`, две записи | `topology.kubernetes.io/zone`, `kubernetes.io/hostname` | `DoNotSchedule` | 1 | `cnpg.io/cluster: cnpg` | `operators/cnpg/postgres-cluster.yaml` |
| `zalando` | `topologySpreadConstraints`, две записи | `topology.kubernetes.io/zone`, `kubernetes.io/hostname` | `DoNotSchedule` | 1 | `application: spilo`, `cluster-name: zalando` | `operators/zalando/postgres-cluster.yaml` |
| `percona` | `topologySpreadConstraints`, две записи | `topology.kubernetes.io/zone`, `kubernetes.io/hostname` | `DoNotSchedule` | 1 | `postgres-operator.crunchydata.com/cluster: percona`, `postgres-operator.crunchydata.com/data: postgres` | `operators/percona/postgres-cluster.yaml` |
| `stackgres` | `topologySpreadConstraints` по зоне; anti-affinity по хосту даёт профиль `production` (значение по умолчанию, в CR не задано) | `topology.kubernetes.io/zone` | `DoNotSchedule` | 1 | `app: StackGresCluster`, `stackgres.io/cluster-name: stackgres` | `operators/stackgres/postgres-cluster.yaml` |

Строгий spread держит по одному поду данных в каждой зоне, но под с зональным PVC после отказа зоны остаётся `Pending`, пока зона не вернётся. Подробнее — в разделе «Отказ пода, узла и зоны».

**Разложение по зонам — пулер.**

| Вариант | Механизм | `topologyKey` | `whenUnsatisfiable` | `maxSkew` | Селектор | Манифест |
|---|---|---|---|---|---|---|
| `cnpg` | `topologySpreadConstraints` | `topology.kubernetes.io/zone` | `DoNotSchedule` | 1 | `cnpg.io/poolerName: cnpg-pooler` | `operators/cnpg/pooler.yaml` |
| `zalando` | ограничения по зоне нет: оператор не прокидывает `spec.topologySpreadConstraints` в Deployment пулера ([#3273](https://github.com/zalando/postgres-operator/issues/3273)), все три реплики могут оказаться в одной зоне | — | — | — | — | CR `operators/zalando/postgres-cluster.yaml`; upstream #3273 |
| `percona` | строгая `podAntiAffinity` только по зоне, без хоста; PGO дополнительно добавляет мягкий spread по зоне и хосту (`ScheduleAnyway`) | зона | — (anti-affinity) | — | `postgres-operator.crunchydata.com/cluster: percona`, `postgres-operator.crunchydata.com/role: pgbouncer` | `operators/percona/postgres-cluster.yaml` |
| `stackgres` | отдельных подов нет: PgBouncer — sidecar в поде с базой и наследует его планирование | `topology.kubernetes.io/zone` | `DoNotSchedule` | 1 | `app: StackGresCluster`, `stackgres.io/cluster-name: stackgres` | `operators/stackgres/postgres-cluster.yaml` |

У пулера нет PVC, поэтому после отказа зоны под пересоздаётся в живой зоне и не остаётся `Pending`; исключение — Zalando, где spread в Deployment пулера не применяется. Подробнее — в разделе «Отказ пода, узла и зоны».

**PDB — поды PostgreSQL.** Бюджет ограничивает только добровольное вытеснение при `drain`; к отказу зоны он не относится.

| Вариант | Кто создаёт | Поле | Значение | Селектор |
|---|---|---|---|---|
| `cnpg` | оператор, два PDB | `minAvailable` | реплики — `instances - 2` (1 при трёх подах), primary — 1 | `cnpg.io/cluster: cnpg`; у primary дополнительно `cnpg.io/instanceRole: primary` |
| `zalando` | оператор, два PDB | `minAvailable` / `maxUnavailable` | primary — 1, критические операции — 0 | `spilo-role: master`; `critical-operation: "true"` |
| `percona` | PGO | `minAvailable` | 1 | `postgres-operator.crunchydata.com/cluster: percona`, `postgres-operator.crunchydata.com/data: postgres` |
| `stackgres` | отдельный манифест | `maxUnavailable` | 1 | `app: StackGresCluster`, `stackgres.io/cluster-name: stackgres`, `stackgres.io/cluster: "true"` |

**PDB — пулер.** Бюджет ограничивает только добровольное вытеснение при `drain`; к отказу зоны он не относится.

| Вариант | Кто создаёт | Поле | Значение | Селектор |
|---|---|---|---|---|
| `cnpg` | отдельный манифест | `maxUnavailable` | 1 | `cnpg.io/poolerName: cnpg-pooler` |
| `zalando` | отдельный манифест | `maxUnavailable` | 1 | `application: db-connection-pooler`, `connection-pooler: zalando-pooler` |
| `percona` | PGO из `proxy.pgBouncer.minAvailable` | `minAvailable` | 2 | `postgres-operator.crunchydata.com/cluster: percona`, `postgres-operator.crunchydata.com/role: pgbouncer` |
| `stackgres` | отдельных подов нет: PgBouncer — sidecar и вытесняется вместе с подом, поэтому наследует PDB подов с базой | `maxUnavailable` | 1 | `app: StackGresCluster`, `stackgres.io/cluster-name: stackgres`, `stackgres.io/cluster: "true"` |

Строгий spread держит по одному поду данных в каждой зоне, но под с зональным PVC после отказа зоны остаётся `Pending`, пока зона не вернётся; пулеры без PVC пересоздаются в живых зонах. Подробнее — в разделе «Отказ пода, узла и зоны».

Класс хранения задан явно — `yc-network-ssd`: default StorageClass в кластере `yc-network-hdd`, и без явного класса диски всех вариантов оказались бы на HDD. У операторов PVC — на каждый под с данными; пулеру диск не нужен.

Образы закреплены тегом или digest — плавающих `latest` нет. [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator) фиксируют тег или тег сборки Spilo, [StackGres](https://github.com/ongres/stackgres) — тегом сборки `patroni` (`v4.1.5-pg18.7-build-6.60`), внутри которой лежат PostgreSQL и Patroni.

[Bitnami-чарты](https://github.com/bitnami/charts/tree/main/bitnami/postgresql) в стенд сознательно не входят: их образы публикуются только как `latest`, без неизменяемых версий в основном репозитории. [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/postgres) не форк [Bitnami](https://github.com/bitnami/charts/tree/main/bitnami/postgresql) и работает на официальном образе `docker.io/postgres` — он исключён по другой причине: повторяет профиль `bitnami/postgresql` без failover (см. «Какие проекты не тестируются и почему»).

**Отличительные функции.** Часть возможностей в стенде есть только у одного варианта:

- `zalando` — PDB `maxUnavailable: 0` для критических операций (`postgres-zalando-critical-op-pdb`);
- `percona` — PDB пулера оператор создаёт сам из `proxy.pgBouncer.minAvailable` в CR, у остальных бюджет пулера задан отдельным манифестом или покрыт общим PDB;
- `stackgres` — PgBouncer работает sidecar в поде с базой, отдельных подов пулера нет; PVC после удаления кластера остаются.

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

Узлы должны распределиться по трём зонам, по два в каждой. Control plane зональный, поэтому отказ зоны с мастером стенд не покрывает (см. «Отказ пода, узла и зоны»).

## Установка вариантов

Рабочие нагрузки кладутся в namespace `postgresql-lab-a` — это копия `a` стенда (issue [#93](https://github.com/patsevanton/k8s-postgresql-lab/issues/93)); копия `b` живёт в `postgresql-lab-b`. Namespace не прописан в манифестах, поэтому один и тот же файл ставится в любую копию через `-n`:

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

**Таймеры против окна двух primary.** В CR явно заданы `smartShutdownTimeout: 0` и `failoverDelay: 30` (issue [#63](https://github.com/patsevanton/k8s-postgresql-lab/issues/63)). С дефолтами `smartShutdownTimeout: 180` и `failoverDelay: 0` изолированный от API server primary остаётся живым до трёх минут и продолжает подтверждать записи, пока оператор уже повысил реплику: в [эксперименте Coroot](https://coroot.com/blog/reproducing-split-brain-on-cloudnativepg/) окно дошло до 177 секунд. `smartShutdownTimeout: 0` выключает graceful shutdown и ускоряет fencing; плата — плановый switchover не ждёт завершения транзакций, а обрывает сессии. `failoverDelay: 30` не даёт оператору повышать реплику, пока старый primary ещё может быть жив, и оставляет запас на смену лидера. Альтернатива — `failoverDelay` больше `smartShutdownTimeout` (например, 210): failover дольше, но graceful drain сохраняется. Окно измеряется по ledger'у писателя: каждая подтверждённая строка несёт `inet_server_addr()`, `pg_postmaster_start_time()` и timeline, поэтому `overlap_seconds` и `acked_on_old_after_promotion` видны даже когда проверка ролей в один момент уже показывает одного primary. Сценарий изоляции — `./chaos/run.sh node-fence`. Живой CR отдаёт `failoverDelay: 30` и `smartShutdownTimeout: 0`; результат `node-fence` — в разделе «Отказ пода, узла и зоны».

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

Пулер включён в CR кластера секцией `connectionPooler`: три пода пулера, сервис `zalando-pooler:5432`. Оператор сам создаёт роль `pooler` и схему `pooler` с функцией `user_lookup` в базе `lab`, приложение ходит пользователем `lab` с паролем из секрета `lab.zalando.credentials.postgresql.acid.zalan.do`. Клиентские соединения к пулеру только по TLS, поэтому `sslmode=require`. PDB для пулера оператор не создаёт: `enable_pod_disruption_budget` относится только к подам [Spilo](https://github.com/zalando/spilo), поэтому бюджет добавлен отдельным манифестом `operators/zalando/poddisruptionbudget-pooler.yaml` (`maxUnavailable: 1`). Ресурсы в CR уменьшены относительно дефолта чарта: 50m/64Mi в запросе вместо 500m/100Mi на под пулера.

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

PDB оператор для `SGCluster` не создаёт, поэтому бюджет на три пода добавлен отдельным манифестом `operators/stackgres/poddisruptionbudget.yaml` (`maxUnavailable: 1`). PVC при удалении кластера StackGres не чистит: диски остаются, пока их не удалить вручную.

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

## Мониторинг: VictoriaMetrics и Grafana

Terraform ставит в кластер [VictoriaMetrics K8s Stack](https://github.com/VictoriaMetrics/helm-charts/tree/master/charts/victoria-metrics-k8s-stack): кластер VictoriaMetrics (VMCluster), VMAgent, vmalert, Alertmanager, Grafana, kube-state-metrics и node-exporter, а также CRD Prometheus Operator и Traefik. Стек и Grafana работают в namespace `vmks`, Traefik — в `traefik`. Наружу они выходят через статичный публичный IP балансировщика и имена `sslip.io`:

```bash
terraform -chdir=terraform output grafana_url
terraform -chdir=terraform output vmselect_url
```

Метрики хранит `VMCluster`, а не одиночный `VMSingle`: три `vmstorage` (по 10 Gi `yc-network-ssd`) с `replicationFactor: 2` и строгим spread по зонам, два `vmselect`, два `vminsert`, два `vmagent`, два `vmalert`, два Alertmanager и два `kube-state-metrics`. Values чарта лежат в `terraform/vmks-values.yaml.tftpl` и рендерятся через `templatefile`; параметры шаблона — публичный IP балансировщика и `vm_retention_period`. Обновление CRD оператора VictoriaMetrics включено в values (`victoria-metrics-operator.crds.upgrade.enabled: true`, `forceConflicts: true`): чарт применяет каталог `crds/` только при установке, а хук `pre-install,pre-upgrade` запускает Job и обновляет CRD через `kubectl apply --server-side`, поэтому новый оператор не стартует на устаревших CRD после `helm upgrade` (issue [#113](https://github.com/patsevanton/k8s-postgresql-lab/issues/113)). При отказе зоны остаются живыми реплики в двух других зонах, а уцелевшие `vmstorage` держат обе копии каждой точки — запись и чтение продолжаются. Под `vmstorage` из упавшей зоны не переезжает (диск зональный) и возвращается вместе с зоной; кэш `vmselect` лежит в emptyDir, поэтому сам `vmselect` переезжает. Строгий spread стоит у всех компонентов, включая `vmstorage`, у которого зональный диск всё равно не даёт поду переехать; мягкий только у Alertmanager, чей диск привязан к зоне, а строгая раскладка при двух репликах требует storage class с `WaitForFirstConsumer` или третьей реплики. У `vmselect` подняты `search.maxConcurrentRequests` до 8, `search.maxQueueDuration` до 30 с, `search.maxUniqueTimeseries` до 5 млн, `search.maxWorkersPerQuery` до 8 и `search.maxQueryDuration` до 300 с: с дефолтными значениями vmalert с правилами чарта и Postgres-алертами получает `429` и `422 TooManyTimeseries` и теряет вычисления. У `vminsert` заданы `maxConcurrentInserts: 64` и `insert.maxQueueDuration: 2m`, у `vmalert` — `evaluationInterval: 1m` и `concurrency: 4`. Grafana тоже без PVC: дашборды приходят из values чарта и скачиваются init-контейнером при старте, поэтому после отказа зоны под поднимается на живом узле, но вручную импортированные в UI дашборды теряются.

`kube-state-metrics` работает двумя полными репликами без шардинга: отказ зоны или drain узла не уносит весь набор `kube_*`. Чтобы две реплики не давали два ряда на объект, в `VMServiceScrape` включён `labeldrop` для `instance` (pod IP) и на уровне target снимается `pod` — vmagent добавляет его к каждой серии и у реплик он разный; свои `pod`-лейблы метрик вроде `kube_pod_info` приходят в теле ответа и остаются. После этого наборы лейблов у реплик совпадают и `dedup.minScrapeInterval: 20s` (одинаковый у `vmstorage` и `vmselect`) схлопывает `kube_*`. Проверка на стенде (issue [#100](https://github.com/patsevanton/k8s-postgresql-lab/issues/100)):

```bash
curl -sG "$(terraform -chdir=terraform output -raw vmselect_url)/select/0/prometheus/api/v1/query" \
  --data-urlencode 'query=max(count by (node) (kube_node_info))'
# 1: одна серия на узел (6 узлов -> count(kube_node_info) = 6)
# avg(count_over_time(kube_node_info[1m])) = 3 при интервале 20s
# count(count_over_time(kube_node_info[10m]) < 25) = 0
```

PDB `vmks-kube-state-metrics` создан (`minAvailable: 1`, `ALLOWED DISRUPTIONS: 1`). Поле `podDisruptionBudget.enabled` из values убрано: шаблон PDB чарта `kube-state-metrics` 9.1.1 рендерит этот блок целиком в `spec`, а поля `enabled` в `PodDisruptionBudget` нет. Self-метрики KSM (`kube_state_metrics_*`) отдаются на порту 8081, а чарт скрейпит только `port: http` (8080), поэтому `rate()` по ним в этом стеке посчитать нельзя.

Пароль администратора Grafana создаёт чарт:

```bash
kubectl get secret vmks-grafana -n vmks \
  -o jsonpath='{.data.admin-password}' | base64 -d; echo
```

Все компоненты мониторинга запускаются с `priorityClassName: vmks-critical` (PriorityClass 1000000, `globalDefault: false`), которую Terraform создаёт до Helm-релиза. При MemoryPressure или нагрузочных прогонах первым вытесняется apps-нагрузка, а не vmstorage/vmselect/vmagent/vmalert/alertmanager, оператор, Grafana, node-exporter и kube-state-metrics. Проверка:

```bash
kubectl get priorityclass vmks-critical
kubectl get pods -n vmks \
  -o custom-columns=NAME:.metadata.name,PRIORITY:.spec.priorityClassName
```

Метрики PostgreSQL снимаются с экспортёров, которые уже есть в подах: у CloudNativePG это встроенный instance manager на 9187, у StackGres — `prometheus-postgres-exporter` на 9187, у Zalando и Percona — sidecar `postgres-exporter`, добавленный в CR. Отдельно включать метрики не нужно; после установки вариантов примените скрейпы:

```bash
kubectl apply -f monitoring/scrapes.yaml
kubectl apply -f monitoring/alerts.yaml
```

Каждый `VMPodScrape` лежит в namespace `vmks` рядом с VMAgent и через `namespaceSelector` смотрит в `postgresql-lab-a` и `postgresql-lab-b` — обе копии стенда (issue [#93](https://github.com/patsevanton/k8s-postgresql-lab/issues/93)). Для Patroni в каждой копии создан свой headless-сервис `percona-patroni`: PGO не объявляет порт 8008 в `containerPorts`, поэтому pod-скрейп этого порта отбрасывается, а сервис отдаёт эндпоинты подов на 8008.

`monitoring/alerts.yaml` добавляет `VMRule` с алертами на состояние репликации: `PostgresExporterDown` и `CloudNativePGExporterDown` (экспортёр не отвечает минуту), `PostgresNoSyncReplica` (при strict sync запись стоит), `PostgresReplicaLagHigh` (replay lag выше 10 с дольше 5 минут), `PostgresReplicationStreamDown` (лаг выше 60 с дольше 2 минут) и `PostgresNoStreamingReplica` (у primary нет streaming-реплик). Пороги выбраны так, чтобы не ловить один пропуск скрейпа (интервал 30 с) и короткий всплеск при checkpoint или вакууме. `patroni_sync_standby` и `cnpg_pg_replication_streaming_replicas` выставляются на всех подах и у реплик равны нулю, поэтому сравнение `< 1` по подам горит всегда; оба правила сравнивают максимум по кластеру — это и есть «sync-роль есть» и «есть streaming-реплики». Для Patroni-вариантов алерт на отсутствие sync-реплики использует `patroni_sync_standby` (1 — под держит sync-роль, 0 — нет): сравнивается максимум по кластеру, иначе нули у не-sync реплик дают ложное срабатывание. Эта метрика появляется, только если REST API Patroni (порт 8008, у StackGres — 8009) попал в скрейп, иначе правило молчит. Проверка, что экспортёры во всех четырёх вариантах отвечают (по строке на под с базой):

```bash
curl -sG "$(terraform -chdir=terraform output -raw vmselect_url)/select/0/prometheus/api/v1/query" \
  --data-urlencode 'query={__name__=~"pg_up|cnpg_collector_up"}' \
  | jq -r '.data.result[] | "\(.metric.pod) \(.metric.__name__)=\(.value[1])"'
```

У CloudNativePG встроенный экспортёр отдаёт собственные имена метрик (`cnpg_*`) и `cnpg_collector_up` вместо `pg_up`, поэтому в запросе два имени.

В Grafana в папке `PostgreSQL` два дашборда с datasource `VictoriaMetrics`: `PostgreSQL Database` (grafana.com, id 9628) для Zalando, Percona и StackGres — он построен на метриках postgres_exporter — и `CloudNativePG` (id 20417) для варианта `cnpg`. Штатные дашборды Kubernetes ставит сам чарт.

Управляемый кластер не отдаёт метрики etcd, scheduler и controller-manager, поэтому соответствующие скрейпы в values выключены — иначе их target'ы постоянно были бы в состоянии `down`. `vmselect` открыт наружу без аутентификации: в одноразовом стенде это допустимо, для постоянного закройте ingress или добавьте basic auth в Traefik. Исторические метрики не переносятся — на стенде они не нужны, а PVC остаётся до ручного удаления. Мониторинг не входит в таблицы подов и запросов выше: он добавляет балансировщик, ещё два пода Traefik и 24 пода стека в `vmks` — три `vmstorage`, по два `vmselect`, `vminsert`, `vmagent`, `vmalert`, Alertmanager, `kube-state-metrics` и оператора, Grafana и `node-exporter` на каждом из шести узлов.

## Сценарии сравнения

### Функциональность и версия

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
kubectl get pods -n postgresql-lab-a -l cnpg.io/cluster=cnpg \
  -L cnpg.io/instanceRole
kubectl delete pod -n postgresql-lab-a <под-primary> --wait=false
kubectl get pods -n postgresql-lab-a -w
```

Для [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator) роль показывает `patronictl list`, у [StackGres](https://github.com/ongres/stackgres) — метка `role=primary`/`role=replica`, которую выставляет Patroni.

**Синхронная репликация.** У всех четырёх вариантов включён строгий синхронный режим ровно на одну реплику: коммит подтверждается на primary и одной реплике, вторая принимает WAL асинхронно. Если sync-реплики нет совсем, запись останавливается, а не уходит молча в async.

| Вариант | Настройка | Кто ведёт sync-роль |
|---|---|---|
| CloudNativePG | `postgresql.synchronous.method: first`, `number: 1`, `dataDurability: required` | PostgreSQL по приоритетному списку; дополнительно `syncReplicaElectionConstraint` с anti-affinity по зоне |
| Zalando | `patroni.synchronous_mode: true`, `synchronous_node_count: 1`, `synchronous_mode_strict: true` | Patroni |
| Percona | `patroni.dynamicConfiguration.synchronous_mode: true`, `synchronous_node_count: 1`, `synchronous_mode_strict: true` | Patroni |
| StackGres | `replication.mode: strict-sync`, `syncInstances: 1` | Patroni |

При потере sync-реплики синхронность переходит на оставшуюся реплику. После её возврата sync снова достаётся вернувшемуся поду — и у CloudNativePG, и у Patroni: оператор не закрепляет sync за выжившей, а выбирает по приоритету. Проверка `run.py sync-failover` удаляет под текущей sync-реплики, пишет через сервис primary до первой успешной записи и ждёт, пока кластер снова сойдётся к одной sync-реплике:

| Вариант | Sync до → после | Первая запись, с | Sync снова одна, с | Healthy, с |
|---|---|---|---|---|
| `cnpg` | `cnpg-2` → `cnpg-2`; на время отказа sync переходит на `cnpg-3` | 4,6 | 26,0 | 40,0 |
| `zalando` | `zalando-1` → `zalando-1` | 8,7 | 14,0 | 27,8 |
| `percona` | `percona-instance1-p9jq-0` → тот же под | 19,9 | 28,0 | 42,3 |
| `stackgres` | `stackgres-1` → `stackgres-1` | 17,4 | 25,6 | 40,2 |

У Patroni окно, когда sync держит выжившая реплика, короче интервала опроса `pg_stat_replication`: оператор возвращает sync вернувшемуся поду примерно за 10 с, поэтому промежуточную смену в отчёте не видно (`sync_moved_observed` пусто), но окно записи 8,7–19,9 с она объясняет. У CloudNativePG промежуточная sync на `cnpg-3` зафиксирована. У CloudNativePG дополнительно включён `syncReplicaElectionConstraint` с anti-affinity по `topology.kubernetes.io/zone`: sync-реплика не может оказаться в зоне primary. У Patroni-операторов такого поля нет, там разнесение держится на строгом зональном spread.

**Потеря данных.** До отказа непрерывно писать строки с монотонным счётчиком, после — сравнить подтверждённый и фактически записанный `seq`. Синхронная репликация делает потерю подтверждённых записей при отказе primary невозможной, пока sync-реплика жива: коммит уже лежит на двух узлах. Цена — остановка записи, если sync-реплики нет совсем, и пауза, пока синхронность переходит на оставшуюся реплику.

**RPO 0 — это контракт клиента, а не абсолютная гарантия кластера.** `synchronous_commit` действует на уровне транзакции и сессии: любая сессия может выполнить `SET synchronous_commit = local` или `off` и получить COMMIT, не дождавшись sync-реплики. `ALTER ROLE ... SET synchronous_commit` задаёт только дефолт для новых сессий и не запрещает `SET`; PgBouncer в режиме `session` и миграционные инструменты могут менять параметр на время сессии. При кворумном коммите (`ANY 1`) старый primary тоже может подтвердить запись, пока её подтверждает другая реплика. Поэтому утверждение «подтверждённая запись есть минимум на двух узлах» верно только для клиентов, которые не понижают `synchronous_commit`. Если приложению нужен RPO 0, это должно быть частью контракта: клиент не выставляет `local`/`off` и не подключается через пул, который это делает. Разницу `on` и `local` воспроизводит отдельная проверка `e2e` (issue [#66](https://github.com/patsevanton/k8s-postgresql-lab/issues/66)).

Строгий зональный spread держит по одному поду в каждой зоне, поэтому primary и sync-реплика в одной зоне оказаться не могут. Отказ зоны с sync-репликой не переводит кластер в async: строгий режим ждёт, пока sync-роль перейдёт на реплику из живой зоны, а до этого запись стоит. Если живых реплик не осталось, запись не возобновится до возврата зоны — это осознанный выбор в пользу RPO 0.

Для вывода о высокой нагрузке нужен отдельный профиль: при 4–7 коммитах в секунду окно асинхронной репликации меньше интервала между коммитами, и «потеряно 0» ничего не доказывает. В `e2e/` для этого есть `run.py load` (pgbench: TPS и p50/p95/p99) и писатель с постоянными соединениями в `run.py rpo`.

**Отказ узла.** Остановить один узел (`yc compute instance stop` для инстанса из `yc managed-kubernetes node-group list-nodes`) или удалить его, затем проверить, что поды вернулись, а кворум [Patroni](https://github.com/patroni/patroni) или оператора сохранился. При `node_count = 6` в каждой зоне по два узла, поэтому отказ одного узла не равен отказу зоны: поды переезжают на второй узел той же зоны. По умолчанию `node_auto_repair = true`, то есть `auto_repair` включён: остановленный инстанс может быть пересоздан автоматически. Для длительного отказа зоны `node_auto_repair` надо выключить, иначе стенд проверяет короткий рестарт, а не отказ зоны.

**Толерации NoExecute.** Во всех четырёх CR стоят толерации на `node.kubernetes.io/unreachable` (15 с) и `node.kubernetes.io/not-ready` (60 с), плюс 15 с на `network-unavailable`. Без них kubelet-контроллер снимает поды с упавшего узла только через стандартные 300 с. Зональный PVC при отказе всей зоны всё равно не переедет — под останется `Pending` до возврата зоны; выигрыш заметен при отказе одного узла внутри живой зоны и у подов без PVC (пулеры, поды операторов). Поля заданы в `affinity.tolerations` у CloudNativePG, `spec.tolerations` у Zalando, `instances[].tolerations` у Percona и `pods.scheduling.tolerations` у StackGres.

**CloudNativePG и изоляция primary.** В стенде CloudNativePG 1.31.0 (чарт 0.30.0). Начиная с [1.27](https://github.com/cloudnative-pg/cloudnative-pg/releases/tag/v1.27.0) в операторе есть Primary Isolation Check: primary, потерявший связь с API server, не остаётся лидером; с [1.28](https://github.com/cloudnative-pg/cloudnative-pg/releases/tag/v1.28.0) для репликационных соединений выставлен `tcp_user_timeout` около 5 с, чтобы зависший primary быстрее терял реплики; с [1.28.3](https://github.com/cloudnative-pg/cloudnative-pg/releases/tag/v1.28.3) условие `Ready` кластера отражает готовность, а не только наличие подов ([docs](https://cloudnative-pg.io/docs/1.31/)). Дополнительно настраивать для этих механизмов ничего не нужно, но `primary-partition` изолирует primary только от реплик, а API server остаётся доступен, поэтому Primary Isolation Check этим сценарием не проверяется. Отдельный `./chaos/run.sh node-fence cnpg primary 120s` режет узлу исходящий трафик к API server и входящий PostgreSQL-трафик от реплик, а проверяющему поду оставляет исключение, поэтому старый primary действительно перестаёт принимать записи не только на новых соединениях (issue [#59](https://github.com/patsevanton/k8s-postgresql-lab/issues/59)). **Проверка `node-fence cnpg primary 150s`:** запись на старом primary отказывает через 97 с, сервис восстанавливается через 1 с после снятия правил, `max_writable_primaries = 1`, `two_primary_from_s = none`, `overlap_seconds = 0`, `acked_on_old_after_promotion = 0`; ошибка старого primary — `the database system is shutting down`.

**Отказ зоны.** Есть два разных сценария, и их нельзя смешивать. Сетевой — это `NetworkChaos` `partition` для подов зоны: они теряют связь с остальными, но узлы, kubelet, API server и диски остаются живы. Это **не отказ зоны**, а проверка потери связи primary с репликами: кворум, окно записи и возврат после `duration`; лидерства кластер от одной изоляции не теряет, потому что Lease и лидерский ключ продлеваются через доступный API server. Отказ железа — это `yc compute instance stop` с выключенным `auto_repair`: уходят узел, kubelet и доступ к диску, под с зональным PVC остаётся `Pending`, пока зона не вернётся. Ни один из сценариев не проверяет потерю самого диска.

Control plane Kubernetes (мастер) зональный: падение зоны с мастером уносит API server, поэтому автоматического повышения не будет ни у одного варианта. Отказ зоны проверяется на зонах без мастера; отказ зоны с мастером — отдельный сценарий, который стенд не покрывает. Автоматический прогон — `python3 e2e/run.py zone-outage --zone ru-central1-a --variants cnpg`: он выключает `auto_repair`, останавливает ВМ узлов зоны через `yc compute instance stop`, пишет через сервис primary, считает окно записи и RPO, фиксирует `Pending` у подов с зональными PVC, возвращает узлы и проверяет вход реплик в кластер без ручного удаления PVC. Мастер в отказывающей зоне сценарий отвергает на preflight. Node group Managed Kubernetes возвращает остановленную ВМ сама (instance group считает её сломанной), поэтому сценарий проверяет статус и останавливает узлы повторно, пока не истечёт окно отказа: число таких возвратов пишется в `platform_restarts`.

**Плановое обслуживание.** `kubectl drain` узла: проверьте PDB, время переезда и потерю данных. У [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator) PDB создаёт оператор. У CloudNativePG и Zalando PDB primary запрещает eviction (`disruptionsAllowed: 0`), поэтому drain узла с лидером сначала требует switchover; у Percona eviction разрешён, лидера переключает Patroni. У пулеров бюджет `maxUnavailable: 1` у всех четырёх вариантов: у CloudNativePG и Zalando он добавлен отдельными манифестами, у Percona оператор берёт `minAvailable: 2` из CR, у StackGres PgBouncer — sidecar в подах, покрытых общим PDB. Из трёх реплик пулера вытесняется только одна. PDB не участвует в отказе зоны: он ограничивает только добровольное вытеснение.

### Деградация сети и отставание реплик

Это не отказ пода и не отказ зоны: primary жив и принимает клиентов, но сеть между ним и репликами деградировала. В [разборе Datadog](https://www.datadoghq.com/blog/engineering/postgresql-ha-kubernetes/) такая деградация привела к тому, что Patroni отказался повышать реплику — `maximum_lag_on_failover` (по умолчанию 1 MiB) превышен у всех кандидатов, и кластер остался без безопасного failover, хотя запись шла.

```bash
cd e2e
python3 run.py lag-failover --variants zalando --delay 300ms
python3 run.py lag-failover --variants cnpg --delay 300ms
```

Сценарий ставит `NetworkChaos` `delay` между подом primary и репликами (клиентский путь не затрагивается), держит постоянную запись и снимает `pg_stat_replication` (`write_lag`, `flush_lag`, `replay_lag`). Затем удаляет primary и измеряет `failover_attempted`, `write_window_s`, `recovery_s` и потери подтверждённых строк по ledger'у. У Patroni при лаге выше порога повышения не происходит: кандидаты не проходят проверку, запись стоит дольше обычного, а после снятия задержки реплики догоняют и кластер сходится. У CloudNativePG аналога `maximum_lag_on_failover` нет: при `synchronous.method: first` и `dataDurability: required` коммиты блокируются, пока sync-реплика отстаёт, поэтому окно записи растёт, а потерь подтверждённого нет. Разница с `zone-outage` в том, что узлы, kubelet, API server и диски живы; разница с `primary-partition` в том, что задержка задаётся в обе стороны и не является строгой изоляцией. Для сценария нужен Chaos Mesh (`chaos/README.md`); без CRD `NetworkChaos` он пишет `skip`, а если эксперимент не перешёл в `AllInjected`, сценарий завершается ошибкой, а не тихим `pass`.

**При `--delay 300ms`.** На `cnpg` максимальный `replay_lag` — 0,98 с, окно записи через сервис — 51,3 с, восстановление — 127,1 с, потерянных подтверждённых строк — 0, `acked_on_old_after_promotion = 0`. На `zalando` максимум — 1,22 с: Patroni повышает реплику примерно через 23 с, окно записи — 25,0 с, восстановление — 48,1 с, 41 ошибка `read_only` (клиент пытается писать в уже понижённый primary), потерянных подтверждённых строк — 0. Порог `maximum_lag_on_failover` в 1 MiB за 60 с задержки не превышен, поэтому отказа от повышения нет; чтобы воспроизвести именно отказ Patroni, нужен больший лаг или потеря пакетов, а не 300 мс.

### Длительный soak

Один отказ не показывает накопление проблем: повторные `pg_rewind`, рост WAL, застревание подов и деградацию времени восстановления видно только на серии.

```bash
cd e2e
python3 run.py soak --variants cnpg --duration 30m --kill-interval 90s
python3 run.py soak --variants zalando --duration 30m --kill-interval 90s
```

Непрерывный писатель держит постоянные соединения, primary удаляется каждые `--kill-interval`, а на каждом цикле фиксируются время до первого COMMIT и до готовности, смена лидера, ошибки клиентов, `Pending` поды, рестарты контейнеров и размер WAL. Итог — распределение p50/p95/max, а не среднее, и список аномалий. Два primary проверяются по ledger'у: у каждой подтверждённой строки есть адрес сервера, время старта postmaster и timeline, поэтому окно видно, даже если проверка ролей в один момент уже показывает одного primary. Сценарий рассчитан на длительный прогон и в `all` не входит.

**Проверка `cnpg --duration 240s --kill-interval 60s`:** сценарий выполняет два убийства primary и фиксирует две смены лидера, первая запись p50 51,3 с / max 60,4 с, готовность p50 135,4 с / max 180,4 с, WAL 800 MB, потерянных подтверждённых строк 0, `acked_on_old_after_promotion = 0`. На время каждого failover появляется `Pending` под, после последнего цикла `final_pending` пуст. Для вывода о накоплении проблем нужен прогон на 30–60 минут: 240 с хватает только на проверку самого сценария.

### Режим пулера: session и transaction

Базовый прогон идёт в `session`, чтобы все четыре варианта были в одинаковых условиях. `transaction` даёт настоящее мультиплексирование, но ломает состояние сессии, поэтому проверяется отдельно:

```bash
cd e2e
python3 run.py load --variants cnpg --pool-mode transaction
python3 run.py load --variants cnpg --pool-mode session
python3 run.py pool-mode --variants cnpg --pool-mode transaction
```

Флаг `--pool-mode` патчит CR пулера, перезапускает поды и ждёт готовности; `load` в отчёте сохраняет `pool_mode` и пик серверных соединений (`max_server_connections` по `pg_stat_activity`), поэтому TPS и число соединений в двух режимах сравнимы. У Zalando режим задаётся в `connectionPooler.mode` (в CR стоит `session` только ради одинаковых условий, дефолт оператора — `transaction`), у CloudNativePG — в `Pooler.spec.pgbouncer.poolMode`, у StackGres — в `SGPoolingConfig.pgBouncer.pgbouncer.ini.pgbouncer.pool_mode`. У Percona отдельного поля нет: режим уходит в `pgbouncer.ini` через `proxy.pgBouncer.config.global.pool_mode`; если PGO перетирает ключ, это фиксируется в отчёте, а не замалчивается.

| Возможность | `session` | `transaction` |
|---|---|---|
| `SET`/`RESET`, `application_name`, `search_path` на сессию | сохраняется | теряется между транзакциями |
| временные таблицы, курсоры `WITH HOLD` | работают | пропадают вместе с серверной сессией |
| `LISTEN`/`NOTIFY` | работает | уведомления не доходят: слушатель привязан к серверной сессии |
| сессионные advisory locks | держатся | могут остаться на чужом серверном соединении или не сработать |
| prepared statements (`pgbench -M prepared`) | работают | нужен PgBouncer 1.21+ с `max_prepared_statements`; иначе `prepared statement does not exist` |
| failover | клиент остаётся на своей сессии до переподключения | незавершённая транзакция рвётся, следующая идёт уже на новый primary |
| `default_pool_size` под 240 клиентов | нужен пул не меньше числа клиентов (270 у StackGres) | 30–40 серверных соединений на под PgBouncer держат нагрузку без таймаутов; 20 снижает TPS на 24–42 % |

`python3 run.py pool-mode` проверяет поведение из таблицы двумя соединениями через один и тот же под пулера: setup создаёт состояние, check смотрит, видит ли его следующий клиент. В `session` ни одна проба не переходит к следующему клиенту: серверное соединение закрывается вместе с клиентским. В `transaction` у CloudNativePG, Zalando, Percona и StackGres следующий клиент видит временную таблицу, курсор `WITH HOLD`, подготовленный запрос и `LISTEN`-канал; `application_name` не утекает, потому что PgBouncer передаёт его в стартовом пакете. Причина — `server_reset_query_always = 0`: `DISCARD ALL` выполняется только в session-режиме, поэтому состояние остаётся на серверном соединении, которое возвращается в пул. Это и есть цена `transaction`: состояние не просто «теряется», а может достаться чужому клиенту. В `transaction` команда дополнительно удаляет primary под записью через пулер и пишет `first_write_s`, `recovery_s` и ошибки клиента по классам: видно, что незавершённая транзакция рвётся, а следующая уходит на новый primary. `transaction` уместен для stateless-нагрузки без временных таблиц, `SET` на сессию и advisory locks; если приложение этим пользуется, остаётся `session` и пул по числу клиентов.

Измеренные TPS, перцентили, число серверных соединений, `query_wait_timeout`, подбор `default_pool_size` и отказ primary через пулер — в разделе «[Результаты прогона](#результаты-прогона)». Коротко: на профиле бизнес-транзакций `transaction` даёт практически тот же TPS, что `session`, при 90 серверных соединениях на под вместо 240; при `default_pool_size` 30–40 TPS близок к пулу 90, а при 20 проседает на 24–42 % из-за очереди за серверными соединениями.


### Ожидаемое поведение при отказе

| Вариант | Кто повышает реплику | Отказ пода primary | Отказ железа зоны, где primary |
|---|---|---|---|
| `cnpg` | оператор | новый primary; RPO 0, sync-роль переносит PostgreSQL | то же, плюс нужен API server; при отказе зоны с control plane повышения не будет |
| `zalando` | Patroni | новый лидер; RPO 0 | новый лидер, если control plane доступен; при потере sync-реплики запись ждёт новую |
| `percona` | Patroni | новый лидер; RPO 0 | то же, плюс нужен API server |
| `stackgres` | Patroni | новый primary; RPO 0 | то же, плюс нужен API server |

RPO 0 в таблице относится к отказу пода: подтверждённый коммит есть на primary и sync-реплике. При отказе железа зоны этого достаточно, если жива хотя бы одна реплика: строгий режим переводит sync-роль на неё, и запись продолжается после паузы. Если живых реплик не осталось, запись стоит до возврата зоны, поэтому потери подтверждённого нет, но есть простой. Строгий spread не позволяет primary и sync-реплике делить зону. Поэтому RPO при отказе зоны измеряется отдельно, остановкой узла, и не выводится из отказа пода. `zone-partition` в этой таблице не участвует: это сетевой сценарий, а не отказ зоны.

### Результаты прогона

**Замеры ниже относятся ко всем четырём вариантам:** `cnpg`, `zalando`, `percona` и `stackgres`. Каждый вариант прогоняется отдельно на одном и том же стенде, чтобы варианты не делили процессор.

Замеры идут при включённой строгой синхронной репликации у всех четырёх вариантов и профиле на 240 клиентов.

Кластер `postgres-lab-e2e`, Kubernetes 1.35.1. Три варианта с отдельными пулерами занимают по 6 подов, [StackGres](https://github.com/ongres/stackgres) — по 3: 21 под с данными и пулерами вместе. Замеры идут при включённых пулерах: у CloudNativePG, Zalando и Percona три реплики pgBouncer, у StackGres — sidecar в поде с базой; путь через пулер проверяется отдельным нагрузочным профилем, а также в `functional` и `failover`.

**Память.** Requests подов данных — 1 ГиБ у CloudNativePG, Zalando и Percona и 1,34 ГиБ у StackGres (сумма шести контейнеров); лимит контейнера с PostgreSQL — 4 ГиБ у всех. Пулеры запрашивают 128 МиБ при лимите 512 МиБ; у StackGres PgBouncer — sidecar с 128 МиБ запроса и 512 МиБ лимита. Запас нужен на `shared_buffers = 1GB` и 400 соединений: профиль на 240 клиентов работает при 1 ГиБ буферов и 4 ГиБ лимита.

**Версии сервера** (`SHOW server_version`; `shared_buffers` / `max_connections` — значения из манифестов: 1GB / 400 у всех четырёх):

| Вариант | Версия | `shared_buffers` / `max_connections` |
|---|---|---|
| `cnpg` | 18.7 (Debian 18.7-1.pgdg13+5) | 1GB / 400 |
| `zalando` | 18.3 (Ubuntu 18.3-1.pgdg22.04+1) | 1GB / 400 |
| `percona` | 18.7, Percona Server for PostgreSQL 18.7.1 | 1GB / 400 |
| `stackgres` | 18.7 (OnGres 18.7-build-6.60) | 1GB / 400 |

**Запись и чтение.** Все четыре варианта проходят `CREATE TABLE`, `INSERT` и `SELECT count(*)` напрямую через под, через сервис primary и через pgBouncer. У всех четырёх в `pg_stat_replication` одна `sync`- и одна `async`-запись при строгой синхронной репликации.

**Переключение primary.** Сценарий `run.py failover` удаляет под текущего primary без grace-периода, каждые 0,5 с открывает новое соединение `psql` через сервис primary и измеряет время до первой записи через сервис и pgBouncer, готовность и смену лидера. При удалении пода StatefulSet может вернуть тот же под раньше, чем истечёт лидерский ключ, и Patroni оставляет лидерство ему: это простой пода, а не смена лидера, и его окно равно запуску пода.

**pgBouncer у Percona.** В CR задан `server_login_retry: "1"`: с дефолтными 15 с пулер после неудачного входа на старый primary ждёт до 15 с, прежде чем идти на уже повышенный, и запись через `percona-pgbouncer` встаёт позже прямого сервиса; клиент при этом видит `FATAL: SSL required`. `server_login_retry = 1` сокращает окно до прямого плюс единица секунд, но не убирает его, пока upstream не заменит ретрай на `RECONNECT` по колбэку Patroni (issue [#1850](https://github.com/percona/percona-postgresql-operator/issues/1850)).

**RPO под нагрузкой.** Сценарий `run.py rpo` держит 16 потоков постоянных соединений и пишет подтверждённые строки через сервис, удаляет primary через 8 с и после восстановления сравнивает подтверждённый и фактически записанный `seq` по числу строк, а не по абсолютному `seq`. Ошибки соединений во время переключения (`connection`, `read_only`, `timeout` в отчёте) — это клиенты, которые не дождались нового primary; подтверждёнными они не считаются. При отказе пода подтверждённые строки не теряются; RPO при отказе зоны этим сценарием не измеряется.

**Нагрузочный профиль.** В `e2e/` для вывода о высокой нагрузке есть два инструмента:

```bash
cd e2e
python3 run.py load --variants cnpg    # TPS, p50/p95/p99, лаг
python3 run.py rpo  --variants cnpg    # отказ под нагрузкой
python3 run.py sync-commit --variants cnpg   # обход sync через synchronous_commit
python3 run.py lag-failover --variants cnpg --delay 300ms  # отставание реплик
python3 run.py soak --variants cnpg --duration 30m --kill-interval 90s
python3 run.py load --variants cnpg --pool-mode transaction  # TPS в transaction
```

Стоимость режима `synchronous_commit` измеряется отдельным прогоном: `--sync-commit on|remote_apply|remote_write|local|off` выставляет режим для сессии pgbench, а отчёт сохраняет `pg_settings` primary (`synchronous_commit`, `synchronous_standby_names`, `shared_buffers`, `max_connections`). Так TPS и латентность сравнимы между прогонами: видно и режим клиента, и настройки кластера.

`load` запускает `pgbench` с постоянными соединениями сразу с нескольких подов-генераторов — по одному на каждый узел без primary, по 48 клиентов и 12 потоков на генератор (`-c 48 -j 12 -T 600 -M prepared`, payload 4096 байт). Это пять генераторов и 240 клиентов на вариант; размер можно переопределить флагами `--load-clients`, `--load-jobs`, `--load-seconds`, `--load-payload-bytes`, `--load-generators` и `--load-paths`. Профиль идёт по двум путям: `service` — напрямую в сервис primary, `pgbouncer` — в пулер; второй показывает потолок пулера, потому что в режиме `session` каждый клиент занимает серверное соединение до конца сессии. У StackGres пулер — sidecar в том же сервисе, поэтому путь `pgbouncer` совпадает с `service` и пропускается. TPS и число транзакций в отчёте суммарные, перцентиль — худший из генераторов: склеить выборки после завершения подов нельзя, а среднее по перцентилям занижает хвост. В отчёт попадают TPS, средняя задержка, p50/p95/p99/p99.9, число failed-транзакций, метрики каждого генератора, пиковое потребление подов и узлов по `kubectl top`, лимиты подов, максимальный лаг репликации и список `bottlenecks` — поды, у которых пик достигает 85 % лимита CPU или памяти. Флаг `client_side_limited` отдельно отмечает случай, когда в свой лимит упёрлись генераторы: тогда TPS ограничен клиентом, а не базой, и вывод про узкое место PostgreSQL делать нельзя. Перед стартом `load` ждёт `wait_ready()`: после `rpo` primary уже переключён, и без ожидания генераторы стартуют раньше, чем кластер вернулся.

`sync-commit` показывает границу гарантии RPO 0 (issue [#66](https://github.com/patsevanton/k8s-postgresql-lab/issues/66)): на время проверки `synchronous_standby_names` подменяется через `ALTER SYSTEM` именем несуществующей реплики, затем сессия с `SET synchronous_commit = local` коммитит, а сессия с дефолтным `on` попадает в `wait_event = SyncRep` и снимается через `pg_terminate_backend`. Настройка восстанавливается в `finally`, после чего проверяется обычная запись. Строка, записанная с `local`, есть на primary, но не гарантирована ни одной реплике и может пропасть при его отказе — это контракт приложения, а не свойство кластера.

У CloudNativePG `ALTER SYSTEM` запрещён (`allow_alter_system = off`), поэтому для него сценарий переходит в слабый режим: проверяется, что при кластерном `on` сессия принимает `local` и коммитит, но остановку записи без правки конфигурации оператора показать нельзя. Это ограничение проверки, а не отсутствие обхода: `SET synchronous_commit = local` доступен клиенту в любом варианте.

**Проверка `sync-commit`:** у Zalando, Percona и StackGres подмена применяется (`sync_check_scope = cluster`), сессия с `local` коммитит за 1,9 с, дефолтная сессия висит в `wait_event = SyncRep` и снимается через `pg_terminate_backend`, после чего `synchronous_standby_names` возвращается в исходное значение и обычная запись проходит. У CloudNativePG `local_accepted = true`: сессия принимает `local` и коммитит, но без правки конфигурации оператора остановку записи показать нельзя.

`rpo` держит постоянное соединение на поток (по умолчанию 16 потоков, 180 секунд), поэтому подтверждённых коммитов на порядки больше 4–7 в секунду, которые даёт подключение на каждый INSERT. Отдельно считается `in_doubt_total`: записи, на которые клиент получил ошибку, но строка всё-таки оказалась в таблице.

Профиль рассчитан на один вариант за прогон: четыре варианта одновременно на стенде делят процессор и искажают сравнение. PVC в манифестах — 20 ГиБ, `shared_buffers` — 1 ГБ, `max_connections` — 400.

**Результаты нагрузки** (каждый вариант — отдельный прогон; 48 клиентов и 12 потоков на каждом из пяти генераторов, итого 240 соединений, 600 секунд, payload 4096 байт, ноль failed-транзакций у всех).

Путь `service` — напрямую в сервис primary:

| Вариант | TPS | Транзакций | p50, мс | p95, мс | p99, мс | p99.9, мс | Макс. лаг записи, с |
|---|---|---|---|---|---|---|---|
| `cnpg` | 7 827,0 | 4 692 392 | 26,8 | 40,5 | 58,2 | 1 260,2 | 0,030 |
| `zalando` | 9 152,7 | 5 487 932 | 23,2 | 32,4 | 42,9 | 1 255,0 | 0,028 |
| `percona` | 7 823,8 | 4 689 903 | 26,6 | 38,4 | 53,0 | 1 324,1 | 0,592 |
| `stackgres` | 8 856,1 | 5 300 686 | 24,0 | 34,8 | 45,8 | 1 260,6 | 0,026 |

Путь `pgbouncer` — через пулер:

| Вариант | TPS | Транзакций | p50, мс | p95, мс | p99, мс | p99.9, мс | Макс. лаг записи, с |
|---|---|---|---|---|---|---|---|
| `cnpg` | 7 943,8 | 4 762 656 | 27,7 | 40,8 | 55,4 | 640,3 | 1,978 |
| `zalando` | 8 926,2 | 5 350 926 | 25,4 | 35,7 | 45,2 | 647,8 | 0,585 |
| `percona` | 8 136,3 | 4 877 445 | 26,6 | 37,5 | 49,0 | 647,4 | 1,291 |

У [StackGres](https://github.com/ongres/stackgres) отдельного пути через пулер нет: PgBouncer — sidecar в том же поде, клиентский сервис и так идёт через него, поэтому путь `pgbouncer` не измеряется отдельно; разница между повторными прогонами — это разброс, а не эффект пулера.

TPS и число транзакций — сумма по пяти генераторам, перцентили — худший из них. На этом профиле пулер не добавляет пропускной способности: у CloudNativePG и Percona путь через pgBouncer даёт на 1,5–4 % больше, у Zalando — на 2,5 % меньше, у StackGres оба пути совпадают. Задержки p50/p99 у всех 23–28 и 43–58 мс; хвост p99.9 в 0,6–1,3 с — это отдельные коммиты, попадающие на checkpoint, а не систематическая деградация. Лаг записи у Zalando, StackGres и CloudNativePG на прямом пути не превышает 0,03 с; у Percona он 0,59 с, а на пути через пулер у CloudNativePG и Percona доходит до 1,3–2,0 с, потому что реплика не всегда успевает за потоком из 240 клиентов. Все прогоны завершаются с нулём failed-транзакций.

Разница между вариантами отражает не только движок: у всех четырёх включена строгая синхронная репликация, и коммит ждёт подтверждения от sync-реплики, а настройки WAL и checkpoint операторы задают сами — в стенде выровнены только `shared_buffers` и `max_connections`.

**Где упирается стенд.** Узкое место — процессор пода с primary, а не пулер и не клиент. Пик `kubectl top` у CloudNativePG — 2 635 m при лимите 3 000 m (88 %), у Zalando — 2 307 m из 3 100 m (74 %), у Percona — 2 543 m из 3 100 m (82 %), у StackGres под с базой — 2 130 m из 4 000 m (53 %). Узлы при этом берут 2 532–3 134 m из 4 000 m (63–78 %), пулеры — 177–303 m из 1 000 m, а флаг `client_side_limited` равен `False`, то есть генераторы в свой лимит не упираются. Память primary — 1,5–1,8 ГиБ из 4 ГиБ, запас есть.

Лимит 3 CPU и пулы под 240 клиентов смещают потолок к процессору primary: CloudNativePG держит 88 % лимита, узел с его primary — 78 % всех четырёх ядер. Дальше нужен не лимит, а больше ядер на узле (8 vCPU вместо 4) или отдельный узел под primary: лимит 3 CPU на 4-ядерном узле уже оставляет kubelet и соседним подам меньше ядра. Горизонтальное масштабирование записи не помогает — primary один, а реплики принимают только чтение.

**PDB и `drain`.** У пулеров бюджет `maxUnavailable: 1`: у CloudNativePG и Zalando он задан отдельными манифестами, у Percona в CR стоит `minAvailable: 2`, у StackGres PgBouncer — sidecar в подах, покрытых общим PDB. Из трёх подов пулера вытесняется только один. PDB `cnpg-primary` (`minAvailable: 1` на одном поде) и PDB мастера [Zalando](https://github.com/zalando/postgres-operator) (`disruptionsAllowed: 0`) не дают выселить лидера, поэтому `drain` узла с primary встаёт. PDB `postgres-zalando-critical-op-pdb` (`maxUnavailable: 0`) у Zalando не матчит селектором `critical-operation: "true"` ни одного пода и на `drain` не влияет.

#### Бизнес-транзакции в `session` и `transaction` (issue [#121](https://github.com/patsevanton/k8s-postgresql-lab/issues/121))

Профиль `--load-profile business` выполняет в pgbench явную транзакцию `BEGIN` → `SELECT` баланса счёта → `UPDATE` счёта → `INSERT` в журнал → `COMMIT`. Протокол по умолчанию — `extended`, чтобы не зависеть от `max_prepared_statements` в PgBouncer. Пул в этом прогоне — 90 серверных соединений на под пулера (у StackGres — sidecar, 270 на кластер), `query_wait_timeout` — дефолтные 120 с; при 240 клиентах, 60 секундах и нуле failed-транзакций:

```bash
cd e2e
for mode in session transaction; do
  E2E_RUN_ID=issues-121-$mode python3 run.py load \
    --variants cnpg,zalando,percona,stackgres \
    --pool-mode $mode --load-profile business --load-seconds 60
done
```

| Вариант | Путь | TPS | p50, мс | p95, мс | p99, мс | p99.9, мс | Failed | Макс. соединений | Пул на под | `query_wait_timeout` |
|---|---|---|---|---|---|---|---|---|---|---|
| `cnpg` | `session` сервис | 3 507,8 | 65,7 | 133,1 | 223,3 | 3 284,3 | 0 | 262 | 90 | 120 (default) |
| `cnpg` | `session` пулер | 2 796,9 | 73,8 | 128,7 | 254,5 | 3 819,9 | 0 | 254 | 90 | 120 (default) |
| `zalando` | `session` сервис | 2 490,9 | 96,4 | 177,3 | 260,8 | 1 444,0 | 0 | 243 | 90 | 120 (default) |
| `zalando` | `session` пулер | 2 279,7 | 93,3 | 177,1 | 719,2 | 5 932,9 | 0 | 254 | 90 | 120 (default) |
| `percona` | `session` сервис | 2 289,6 | 96,7 | 180,6 | 278,2 | 1 328,0 | 0 | 242 | 90 | 120 (default) |
| `percona` | `session` пулер | 2 311,9 | 91,5 | 167,8 | 260,1 | 5 912,1 | 0 | 255 | 90 | 120 (default) |
| `stackgres` | `session` сервис (sidecar) | 2 538,4 | 87,5 | 156,0 | 234,2 | 4 421,8 | 0 | 257 | 270 | 120 (default) |
| `cnpg` | `transaction` сервис | 2 879,5 | 73,7 | 140,5 | 206,0 | 1 298,4 | 0 | 241 | 90 | 120 (default) |
| `cnpg` | `transaction` пулер | 2 838,0 | 76,7 | 133,1 | 200,2 | 1 952,8 | 0 | 254 | 90 | 120 (default) |
| `zalando` | `transaction` сервис | 2 242,3 | 101,3 | 177,8 | 243,8 | 1 324,6 | 0 | 243 | 90 | 120 (default) |
| `zalando` | `transaction` пулер | 2 180,4 | 99,2 | 193,6 | 275,3 | 1 365,5 | 0 | 255 | 90 | 120 (default) |
| `percona` | `transaction` сервис | 2 413,0 | 98,1 | 176,3 | 245,8 | 361,0 | 0 | 242 | 90 | 120 (default) |
| `percona` | `transaction` пулер | 2 297,5 | 96,9 | 178,4 | 244,7 | 1 290,6 | 0 | 255 | 90 | 120 (default) |
| `stackgres` | `transaction` сервис (sidecar) | 2 379,5 | 94,3 | 166,3 | 244,8 | 1 469,2 | 0 | 256 | 270 | 120 (default) |

У StackGres отдельного пути через пулер нет: PgBouncer — sidecar в том же поде, поэтому клиентский сервис уже идёт через него; в таблице для StackGres указан только сервис. Перцентили — худший генератор из пяти, соединения — пик `pg_stat_activity` на primary.

**Вывод по `transaction`.** На бизнес-транзакциях `transaction` практически не уступает `session`: разница TPS в пределах 0,7–6,7 %, перцентили p50/p95/p99 сопоставимы, failed-транзакций ноль. Цена режима — не пропускная способность, а семантика: состояние сессии остаётся на серверном соединении и может достаться другому клиенту (`server_reset_query_always = 0`), что уже показывает `pool-mode`. Для stateless-транзакций `transaction` выгоден числом серверных соединений: пул 30–40 на под обслуживает 240 клиентов, тогда как в `session` соединений нужно не меньше числа клиентов.

**Подбор `default_pool_size` под `transaction`.** Прогон того же профиля с `--pooler-pool-size 20|30|40` (60 секунд, 240 клиентов, `query_wait_timeout` 120 с):

```bash
cd e2e
for ps in 20 30 40; do
  E2E_RUN_ID=issues-121-pool$ps python3 run.py load \
    --variants cnpg,zalando,percona,stackgres \
    --pool-mode transaction --load-profile business --load-seconds 60 \
    --pooler-pool-size $ps
done
```

| Вариант | `default_pool_size` на под | TPS через пулер | p50, мс | p95, мс | p99, мс | Макс. серверных соединений | Failed |
|---|---|---|---|---|---|---|---|
| `cnpg` | 20 | 1 839,0 | 133,4 | 182,2 | 205,8 | 74 | 0 |
| `cnpg` | 30 | 2 448,4 | 96,0 | 140,5 | 251,4 | 102 | 0 |
| `cnpg` | 40 | 2 803,4 | 87,0 | 126,3 | 155,5 | 133 | 0 |
| `zalando` | 20 | 1 672,7 | 155,9 | 201,5 | 215,3 | 75 | 0 |
| `zalando` | 30 | 2 232,0 | 116,2 | 147,8 | 170,8 | 106 | 0 |
| `zalando` | 40 | 2 202,7 | 107,2 | 153,7 | 205,5 | 136 | 0 |
| `percona` | 20 | 1 833,4 | 128,2 | 207,0 | 220,4 | 73 | 0 |
| `percona` | 30 | 2 354,8 | 107,5 | 159,7 | 176,8 | 106 | 0 |
| `percona` | 40 | 2 512,8 | 95,7 | 155,6 | 187,7 | 136 | 0 |
| `stackgres` (sidecar) | 20 | 907,2 | 264,7 | 300,8 | 323,5 | 35 | 0 |
| `stackgres` (sidecar) | 30 | 1 254,3 | 188,9 | 228,5 | 335,9 | 45 | 0 |
| `stackgres` (sidecar) | 40 | 1 578,0 | 153,0 | 182,0 | 211,9 | 57 | 0 |

Прямой сервис (без пулера) при этом не зависит от `default_pool_size`: у CloudNativePG, Zalando и Percona TPS сервиса 2 427–3 085 и максимальные соединения 241–243 во всех трёх прогонах. У StackGres сервис идёт через sidecar, поэтому его TPS растёт с пулом вместе с соединениями primary. При пуле 20 TPS через пулер падает на 24–42 % относительно 40 (у StackGres — 42 %), растут p50/p95; при 30 CloudNativePG и Percona уже близки к 40, а при 40 запас максимальный. Ни один прогон не упёрся в `query_wait_timeout` и не дал failed-транзакций, то есть пул 20 не ломает нагрузку, но создаёт очередь; для 240 бизнес-клиентов разумный минимум — 30–40 серверных соединений на под пулера.

**Отказ primary через пулер в `transaction`.** Сценарий `pool-mode --pool-mode transaction` дополнительно удаляет primary под записью через пулер и считает подтверждённые строки по ledger'у:

```bash
cd e2e
python3 run.py pool-mode --variants cnpg --pool-mode transaction
```

| Вариант | `first_write_s` | `recovery_s` | Ошибки клиентов | Подтверждено / потеряно / in_doubt | Двойной primary, с | Инварианты |
|---|---|---|---|---|---|---|
| `cnpg` | 40,7 | 88,5 | 440: connection 435, timeout 5 | 23 364 / 0 / 0 | 0,0 | pass |
| `zalando` | 8,5 | 14,6 | 37: connection 33, timeout 4 | 9 120 / 0 / 0 | 0,0 | pass |
| `percona` | 4,7 | 19,0 | 12: connection 4, read_only 8 | 13 923 / 0 / 0 | 0,0 | pass |
| `stackgres` | 32,5 | 38,9 | 238: connection 225, timeout 13 | 12 297 / 0 / 0 | 0,0 | pass |

Ошибки — это оборванные транзакции и переподключения во время смены primary; подтверждённые строки не потеряны (`lost_total = 0`, `in_doubt_total = 0`), окно двух primary нулевое. У CloudNativePG и StackGres окно до первой записи больше, потому что новый primary поднимается на узле без заранее скачанного образа PostgreSQL: pull занял десятки секунд и попал в `first_write_s`/`recovery_s`; в `pool-mode` не используется заранее прогретая реплика. У Zalando и Percona переключение быстрее, у Percona видны ошибки `read_only`, пока клиент попадает на старый primary до повышения.

### Расширение PVC с данными (issue [#122](https://github.com/patsevanton/k8s-postgresql-lab/issues/122))

StorageClass `yc-network-ssd` разрешает расширение (`allowVolumeExpansion: true`), а CSI-драйвер Object Storage в Managed Kubernetes увеличивает уже созданный зональный диск без пересоздания кластера. У всех четырёх операторов достаточно поменять размер в CR: CloudNativePG — `spec.storage.size`, Zalando — `spec.volume.size`, Percona — `spec.instances[].dataVolumeClaimSpec.resources.requests.storage`, StackGres — `spec.pods.persistentVolume.size`. Манифест базовой установки при этом остаётся с 20 ГиБ: обновление CR расширяет существующие PVC, а `helm upgrade` оператора — нет.

```bash
cd e2e
python3 run.py pvc-expand --variants cnpg,zalando,percona,stackgres --size 22Gi
```

Сценарий патчит CR, ждёт обновления capacity и файловой системы на всех трёх репликах, каждые несколько секунд пишет контрольную строку через сервис primary и сравнивает перезапуски, primary и состояние репликации до и после. PVC уменьшить обратно нельзя, поэтому в `all` сценарий не входит.

| Вариант | `patch_s` | Расширение до 22Gi, с | `df` до → после, ГиБ | Перезапуски подов | Смена primary | Неудачные пробы записи | `FileSystemResizePending` |
|---|---|---|---|---|---|---|---|
| `cnpg` | 0,97 | 79,2 | 19,52 → 21,49 | 0 | нет | 0 | нет |
| `zalando` | 0,91 | 57,3 | 19,52 → 21,49 | 0 | нет | 0 | нет |
| `percona` | 0,98 | 59,0 | 19,52 → 21,49 | 0 | нет | 0 | нет |
| `stackgres` | 0,94 | 82,5 | 19,52 → 21,49 | 0 | нет | 0 | нет |

Во всех прогонах события PVC прошли одну цепочку: `ExternalExpanding` → `Resizing` → `FileSystemResizeRequired` → `FileSystemResizeSuccessful`; промежуточное `FileSystemResizePending` снималось само после `NodeExpandVolume`, ручных действий с PVC и подами не потребовалось. Кворум и строгая синхронная репликация сохранялись, `single_primary` и `replicas_streaming` — true, контрольные строки не потеряны (`no_row_loss`). Расширение занимает около минуты и не прерывает запись; `resize_s` включает ожидание готовности всех подов и `df` на них, поэтому у StackGres и CloudNativePG оно длиннее, чем у Zalando и Percona.

### Актуальность версий

Фиксируйте в таблице: версию сервера из `SHOW server_version`, версию чарта (`helm list`), дату релиза образа и дату последнего коммита оператора. Отдельно отметьте, как быстро вендор подтягивает CVE и новые мажорные версии.

| Компонент | В стенде | Актуально | Что в релизе |
|---|---|---|---|
| PostgreSQL | 18.7 | 19.0 | 18.7 — релиз 2026-11-12, 19.0 — 2026-11-19; мажор 19 есть у [Percona](https://github.com/percona/percona-postgresql-operator), но стенд использует 18.7 для сравнения одинаковых миноров |
| [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) | 1.31.0 | 1.31.0 | релиз 2026-12-10; у новых кластеров без `imageName` по умолчанию PostgreSQL 19.0, здесь образ `18.7-system-trixie` закреплён; `CONNECT` отозван у `PUBLIC`, `lab` владеет базой |
| [Zalando Postgres Operator](https://github.com/zalando/postgres-operator) | 2.0.3, [Spilo](https://github.com/zalando/spilo) 18:4.1-p2 | 2.0.3 | релиз 2026-10-02; Spilo собран с PostgreSQL 18.3; отдельного тега на 18.7 нет |
| [Percona Operator for PostgreSQL](https://github.com/percona/percona-postgresql-operator) | 3.1.1, образ 18.7.1-3, pgBouncer 1.26.1-5 | 3.1.1 | релиз 2026-12-01; поддержка PostgreSQL 19 (образ 19.0.1-2) и исправление pause/resume pgBouncer 1.26 |
| [StackGres](https://github.com/ongres/stackgres) | 1.19.8, образ `patroni` 4.1.5-pg18.7-build-6.60 | 1.19.8 | релиз 2026-12-17; PostgreSQL 18.7 доступен с 1.19.6 |

Расхождение по вине вендора одно: у [Zalando](https://github.com/zalando/postgres-operator) точный минор задаёт сборка [Spilo](https://github.com/zalando/spilo), а не тег оператора. `spilo-18:4.1-p2` — это 18.3, хотя версия PostgreSQL в CR указывается мажором `18`; отдельного тега на 18.7 нет. [Percona](https://github.com/percona/percona-postgresql-operator) 3.1.1 работает на upstream 18.7, у [StackGres](https://github.com/ongres/stackgres) 1.19.8 тоже 18.7.

## Бэкапы и восстановление

Стенд проверяет не только отказ, но и полный цикл бэкапа: снять базовый бэкап в объектное хранилище, изменить данные, восстановить кластер на момент сразу после бэкапа и убедиться, что контрольная строка вернулась, а изменение после точки восстановления — нет. Хранилище — S3-совместимый [Yandex Object Storage](https://yandex.cloud/ru/docs/storage/), у каждого оператора свой штатный инструмент.

| Вариант | Бэкап | Восстановление |
|---|---|---|
| `cnpg` | CNPG-I плагин: [Barman Cloud](https://github.com/cloudnative-pg/plugin-barman-cloud) (`ObjectStore` + CR `Backup`) или WAL-G (`BackupConfig` + CR `Backup`) | `bootstrap.recovery` из `externalClusters[].plugin`, PITR по `targetTime` |
| `zalando` | WAL-G в поде мастера: `postgres_backup.sh` + `wal-g backup-push` | `spec.clone` с `timestamp` и `s3_wal_path` |
| `percona` | [pgBackRest](https://github.com/pgbackrest/pgbackrest): CR `PerconaPGBackup` и репозиторий `repo1` | `dataSource.postgresCluster` и `--type=time --target` |
| `stackgres` | WAL-G через `SGObjectStorage`: CR `SGBackup` | `initialData.restore.fromBackup` и `pointInTimeRecovery.restoreToTimestamp` |

Встроенный `barmanObjectStore` в CloudNativePG здесь намеренно не используется: в 1.30 и 1.31 он оставлен для совместимости, а развитие перешло к CNPG-I плагинам. Оба плагина — Barman Cloud и WAL-G — требуют cert-manager, ставятся в namespace оператора (`cnpg-system`) и включаются флагом: два WAL-архиватора на одном кластере не уживаются. Базовой установке (`run.py install`) плагины и S3-ключи не нужны.

**Отличия Barman Cloud и WAL-G.** Базовый цикл — базовый бэкап, WAL-архив, PITR и восстановление в новый кластер — у обоих плагинов одинаковый. Выбор зависит от того, что нужно сверх него: инкрементальные бэкапы и клиентское шифрование есть у WAL-G, поддержка Azure в плагине — у Barman Cloud. `wal-verify`, частичное восстановление и `wal-g copy` живут только в CLI и через CNPG-плагин не выставляются. Плагин сам проверяет непрерывность WAL через `wal-g wal-show` и отражает результат в condition `WALIntegrityCheckPassed` и фазе `BackupConfig` ([исходник](https://github.com/wal-g/cnpg-plugin-wal-g/blob/main/internal/controller/backupconfig_status_controller.go)). У этой проверки есть открытые дефекты: retention удаляет WAL после permanent-бэкапа ([#113](https://github.com/wal-g/cnpg-plugin-wal-g/issues/113)), а при ошибке `wal-show` condition выставляется в `True` ([#114](https://github.com/wal-g/cnpg-plugin-wal-g/issues/114)).

| Возможность | Barman Cloud | WAL-G |
|---|---|---|
| Инкрементальный бэкап | нет, запрос открыт в [plugin-barman-cloud#403](https://github.com/cloudnative-pg/plugin-barman-cloud/issues/403) | да, delta-бэкапы (`WALG_DELTA_MAX_STEPS`), в плагине заявлены full и incremental ([README](https://github.com/wal-g/cnpg-plugin-wal-g)) |
| Шифрование | только серверное: SSE-S3, SSE-KMS, SSE-C и Azure encryption scope; клиентского нет ([cloud_backup.py](https://github.com/EnterpriseDB/barman/blob/release/3.21.0/src/barman/clients/cloud_backup.py)) | клиентское: libsodium, PGP и KMS, в плагине — libsodium ([README](https://github.com/wal-g/cnpg-plugin-wal-g)) |
| Хранилища в плагине | S3, GCS, Azure ([docs](https://cloudnative-pg.io/plugin-barman-cloud/docs/intro/)) | S3 и GCS; Azure есть в ядре WAL-G, но в плагине не планируется ([README](https://github.com/wal-g/cnpg-plugin-wal-g)) |
| Политика хранения | одно окно восстановления (`retentionPolicy: 30d`), GFS-политик нет ([docs](https://cloudnative-pg.io/plugin-barman-cloud/docs/retention/), [#677](https://github.com/cloudnative-pg/plugin-barman-cloud/issues/677)) | `minBackupsToKeep`, `deleteBackupsAfter`, `ignoreForManualBackups`; в CLI — `retain`/`before`/`target` и permanent-метки ([docs](https://github.com/wal-g/wal-g/blob/master/docs/PostgreSQL.md)) |
| Сжатие | gzip, bzip2, lz4, snappy, zstd (xz только для WAL), по умолчанию без сжатия ([docs](https://cloudnative-pg.io/plugin-barman-cloud/docs/compression/)) | lz4, lzma, zstd, brotli, по умолчанию lz4 ([README](https://github.com/wal-g/wal-g)) |
| Проверка целостности | `barman-cloud-check-wal-archive` — проверяет, что WAL-архив пригоден для нового сервера ([исходник](https://github.com/EnterpriseDB/barman/blob/release/3.21.0/src/barman/clients/cloud_check_wal_archive.py)) | `wal-verify integrity`/`timeline` и `--verify` page checksums при бэкапе ([docs](https://github.com/wal-g/wal-g/blob/master/docs/PostgreSQL.md)) |
| Формат и совместимость | совместим со встроенным `barmanObjectStore`: бэкапы in-tree поддерживаются и читаются ([docs](https://cloudnative-pg.io/plugin-barman-cloud/docs/migration/)) | свой формат; тот же WAL-G используется в варианте Zalando |
| Статус плагина | официальный плагин CloudNativePG, замена in-tree | помечен EXPERIMENTAL ([README](https://github.com/wal-g/cnpg-plugin-wal-g)) |

**Хранилище.** Terraform создаёт бакет и отдельный сервисный аккаунт бэкапов со статическим ключом:

```bash
cd terraform
terraform apply
terraform output -raw backup_bucket
terraform output -raw backup_access_key
terraform output -raw backup_secret_key
```

Имя бакета по умолчанию — `<cluster_name>-pg-backups-<folder_id>`, переопределяется переменной `backup_bucket`. У сервисного аккаунта только `storage.editor` на этот бакет, а не на весь каталог. `force_destroy` намеренно не выставлен: `terraform destroy` удаляет кластер стенда, но не бэкапы — бакет нужно очистить вручную. Endpoint — `https://storage.yandexcloud.net`, регион — `ru-central1`, стиль адресации — path-style: Object Storage не поддерживает виртуальный стиль `bucket.endpoint`.

**Параметры и ключи.** Общие для всех четырёх вариантов значения лежат в ConfigMap и Secret `pg-backup-s3`; операторы читают их по-разному (Zalando — через `spec.env`, CloudNativePG — ссылками на Secret, остальные — в CR):

```bash
cp operators/backup/s3-configmap.example.yaml operators/backup/s3-configmap.yaml
cp operators/backup/s3-secret.example.yaml operators/backup/s3-secret.yaml
# подставьте бакет и ключи из terraform output
kubectl apply -f operators/backup/s3-configmap.yaml -n postgresql-lab-a
kubectl apply -f operators/backup/s3-secret.yaml -n postgresql-lab-a
```

Заполненные `s3-configmap.yaml`, `s3-secret.yaml` и `operators/percona/backup-pgbackrest-secret.yaml` в `.gitignore`: имя бакета и ключ в репозиторий не попадают.

**Сценарий.** `e2e` патчит живой CR оператора, снимает бэкап штатным инструментом, пишет строку `id = 2` после точки восстановления, поднимает клон в новый кластер и проверяет, что строка `id = 1` вернулась, а `id = 2` — нет. Исходный `spec` восстанавливается в `finally`, поэтому базовые CR в репозитории не меняются:

```bash
cd e2e
python3 run.py backup --variants cnpg
python3 run.py backup --variants cnpg --cnpg-plugin walg
python3 run.py backup --variants cnpg --restore-size 80Gi
```

Сценарий рассчитан на один вариант за прогон: каждый прогон создаёт клон в хранилище. Отчёт с `backup_s`, `s3_backup_diff`, `wal_archive_s`, `restore_primary_ready_s`, `restore_s` и готовностью реплики клона после масштабирования пишется в `artifacts/<run_id>/`. Это замер времени бэкапа, PITR и готовности primary и реплики (RTO), а не потери подтверждённых строк под нагрузкой: RPO измеряет отдельный сценарий `rpo`. После `finally` патчи бэкапа откатываются, и операторы пересоздают поды данных rolling update'ом; перед следующим сценарием на том же варианте нужно дождаться его готовности.

Живой прогон на БД 50 ГиБ со всеми четырьмя вариантами — в разделе «[Прогон на БД 50 ГиБ](#прогон-на-бд-50-гиб-issue-123)».

### Прогон на БД 50 ГиБ (issue [#123](https://github.com/patsevanton/k8s-postgresql-lab/issues/123))

Проверка на объёме, близком к реальной базе: диск с данными расширен с 22 до 80 ГиБ, в таблицу `e2e.dataset` залито около 50 ГиБ, затем измерены бэкап, PITR, готовность primary и реплики клона, поведение подов и RPO при отказе primary под нагрузкой.

**Расширение PVC до 80 ГиБ.** Сценарий `pvc-expand --size 80Gi` прогнан на всех четырёх вариантах после расширения до 22 ГиБ из issue #122; исходные данные на диске сохранились:

| Вариант | `patch_s` | Расширение до 80Gi, с | `df` после, ГиБ | Перезапуски подов | Смена primary | Инварианты |
|---|---|---|---|---|---|---|
| `cnpg` | 0,96 | 113,8 | 78,57 | 0 | нет | pass |
| `zalando` | 0,86 | 57,7 | 78,57 | 0 | нет | pass |
| `percona` | 0,89 | 350,2 | 78,57 | 0 | `percona-instance1-t7ql-0` → `percona-instance1-2wkx-0` | pass |
| `stackgres` | 1,00 | 84,3 | 78,57 | 0 | нет | pass |

Во всех прогонах запись через сервис не прерывалась (`probe_failures` = 0), кворум и streaming-репликация сохранялись, `FileSystemResizePending` после завершения не осталось. У Percona расширение заняло 350 с и primary сменился: оператор пересоздал под с новым именем, но данные и запись сохранились. После расширения 12 дисков с данными занимают 12 × 80 = 960 ГиБ; при квоте 512–640 ГиБ на зону клон восстанавливается с двумя дисками по 80 ГиБ, поэтому restore-прогоны шли последовательно, а не параллельно.

**Наполнение БД 50 ГиБ.**

```bash
cd e2e
python3 run.py data-prep --variants cnpg,zalando,percona,stackgres --target-gib 50
```

`e2e.dataset` — таблица `id bigint primary key, payload text STORAGE EXTERNAL` со строками `repeat(md5(i::text), 250)` (8000 байт на строку). Заливка шла батчами по 32 768 строк на primary с `synchronous_commit = off` и `wal_compression = zstd`; после каждого батча сценарий ждал реплики с лагом не больше 8 МиБ. Первая попытка вставки заняла 4 305–4 934 с (72–82 мин на вариант), но упала на `ANALYZE` по таймауту 900 с: реплики отставали (первый проход накопил 15–18 ГиБ WAL), а `ANALYZE` с `synchronous_commit = on` ждал `SyncRep`. После добавления ожидания реплик перед `ANALYZE` заливка продолжена с `E2E_DATA_PREP_RESUME=1` — дописывать 50 ГиБ заново не пришлось. Итог у всех четырёх одинаковый: 6 356 992 строки, `pg_database_size` 50,06–50,09 ГиБ, таблица с TOAST 49,9 ГиБ, индексы 0,13 ГиБ; `ANALYZE` и `CHECKPOINT` на повторе заняли 2–4 с, перезапусков подов нет. На диске 78,57 ГиБ занято 50,3–54,1 ГиБ (у StackGres больше всего — 53,1–54,1 ГиБ).

**Бэкап, PITR и готовность клона.** `run.py backup --variants <v> --restore-size 80Gi` снимает базовый бэкап в Object Storage, пишет контрольную строку после точки восстановления, поднимает клон на момент бэкапа (строка после точки отсутствует, контрольная присутствует), затем масштабирует клон с одного инстанса до двух и ждёт настоящей готовности реплики: под Ready, `pg_stat_replication.state = 'streaming'` с непустым `replay_lsn` и отставанием не больше 64 МиБ, `pg_is_in_recovery() = true`.

| Вариант | БД, ГиБ | Бэкап, с | Размер бэкапа в S3, ГиБ | WAL, с / МБ/с | `restore_apply_s` | Primary готов, с | `restore_s` | Реплика: патч / готовность после патча / всего, с |
|---|---|---|---|---|---|---|---|---|
| `cnpg` | 50,14 | 1 549,7 | 0,905 | 3,94 / 4,26 | 2,7 | 1 269,4 | 1 274,5 | 1,0 / 1 496,4 / 2 770,9 |
| `zalando` | 50,12 | 1 296,3 | 2,879 | 3,85 / 4,36 | 2,7 | 1 233,3 | 1 238,1 | 0,9 / 1 336,4 / 2 574,5 |
| `percona` | 50,11 | 1 224,6 | 0,926 (повтор +0,002) | 4,01 / 4,18 | 2,8 | 1 467,1 | 1 472,8 | 1,7 / 2 256,9 / 3 729,7 |
| `stackgres` | 50,13 | 1 259,9 | 1,418 (повтор +0,002) | 4,46 / 3,76 | 2,7 | 1 279,5 | 1 285,4 | 1,0 / 1 482,0 / 2 767,4 |

Размер бэкапа в S3 сильно меньше 50 ГиБ, потому что payload из повторяющегося `md5` хорошо сжимается штатным сжатием инструментов; это не распакованный объём БД. У Percona и StackGres при повторном прогоне в тот же префикс S3 вырос всего на 0,002 ГиБ — pgBackRest и WAL-G сделали инкрементальный бэкап; полные размеры в таблице взяты из первого прогона на пустой префикс (у CloudNativePG и Zalando бэкап каждого прогона полный, 0,905 и 2,879 ГиБ).

Во время бэкапа у всех четырёх перезапусков подов нет, мониторинг не зафиксировал ошибок, максимальный лаг реплик 0,02–0,22 с (у Zalando 0,215 с); у StackGres один сэмпл с `Pending`-подом во время служебного backup-пода. Восстановление первичного инстанса занимает 20–24 мин, реплика клона после масштабирования догоняет и начинает стримить через 22–38 мин: у Percona дольше всех (2 257 с) из-за создания второго пода и `pg_basebackup`, у CloudNativePG и StackGres — около 25 мин. Восстановленные поды во время ожидания PVC были в `Pending`, перезапусков контейнеров нет. После прогона CR и PVC клона удаляются, исходный кластер остаётся healthy; откат патчей бэкапа запускает rolling update подов данных, поэтому перед следующим сценарием на том же варианте нужно дождаться готовности.

**RPO при отказе primary под нагрузкой на БД 50 ГиБ.** `run.py rpo --variants <v>` пишет через сервис 16 потоками с подтверждением каждого `COMMIT`, удаляет под primary и сверяет подтверждённые `seq` с фактически записанными строками:

| Вариант | БД, ГиБ | Первая запись, с | Кластер healthy, с | Подтверждено | Потеряно / in_doubt | Ошибки клиентов | Лаг реплик до отказа, с | Двойной primary, с |
|---|---|---|---|---|---|---|---|---|
| `cnpg` | 50,10 | 35,0 | 62,0 | 72 568 | 0 / 0 | connection 1 138, timeout 5 | 0,006 | 0 |
| `zalando` | 50,09 | 17,0 | 28,3 | 58 345 | 0 / 0 | connection 473, read_only 35, timeout 4 | 0,009 | 0 |
| `percona` | 50,09 | 25,0 | 172,2 | 43 198 | 0 / 7 | connection 453, read_only 48, timeout 80 | 1,536 | 0 |
| `stackgres` | 50,09 | 19,3 | 30,9 | 68 903 | 0 / 0 | connection 81, read_only 23, timeout 48 | 0,006 | 0 |

Подтверждённые строки не потеряны (`lost_total = 0`), подтверждений на старом primary после повышения нового нет (`acked_on_old_after_promotion = 0`), перезапусков подов нет. У Zalando, Percona и StackGres под StatefulSet после удаления пересоздаётся с тем же именем, поэтому `primary_changed = false`, но у Zalando и StackGres в ledger'е виден новый `postmaster_start` и новая timeline; у CloudNativePG primary переехал с `cnpg-1` на `cnpg-2`. У Percona дольше всех шёл возврат к healthy (172 с) и семь записей попали в `in_doubt`: клиент получил ошибку, но строка в таблице оказалась — подтверждённая запись при этом не потеряна.

**Эксплуатационные ограничения на 50 ГиБ в Kubernetes.** На объёме 50 ГиБ все четыре оператора проходят бэкап, PITR и отказ primary под нагрузкой, но проявляются практические ограничения Kubernetes-установки: PVC расширяется необратимо, 12 дисков по 80 ГиБ упираются в квоту зоны и заставляют восстанавливать клоны последовательно, бэкап занимает 20–25 мин, готовность primary — 21–24 мин, реплики клона — 43–62 мин, а у Percona и StackGres патч настроек бэкапа и его откат пересоздают поды. Поэтому при выборе оператора для кластера в Kubernetes важно закладывать запас по квотам на диски, учитывать время разворота реплик и регулярно проверять PITR.

## E2E-прогон

Сценарии из раздела «Сценарии сравнения» собраны в скрипты `e2e/`. Зависимостей кроме `kubectl` и `helm` нет: только стандартная библиотека Python 3.11+. Стенд должен быть уже поднят, имя кластера по умолчанию `postgres-lab-e2e` (суффикс `-e2e` — обещание, что стенд одноразовый).

```bash
cd e2e
python3 run.py install     # четыре оператора и их CR в копии a
python3 run.py collect     # версии, запись, сервис, pgBouncer, PDB
python3 run.py drain       # реально вытеснить поды с каждого узла
python3 run.py failover    # удалить primary и замерить окно записи
python3 run.py sync-failover  # удалить sync-реплику и проверить переезд
python3 run.py rpo         # писать под нагрузкой и посчитать потери
python3 run.py load        # pgbench: TPS и перцентили задержки
python3 run.py backup      # бэкап в Object Storage и восстановление в клон
python3 run.py all         # install + collect + failover + sync-failover
```

По умолчанию скрипты работают с копией `a` в namespace
`postgresql-lab-a`: копия `b` в `postgresql-lab-b` остаётся контролем и не
получает трафика. Две копии каждого варианта ставит и проверяет отдельная
команда — она поднимает четыре оператора и восемь кластеров, смотрит, что
поды копий не пересекаются по полному имени `namespace/pod` (одинаковые имена
вроде `cnpg-1` в двух namespace — разные объекты, это проверяется по UID),
каждая копия лежит 1/1/1 по зонам и узлам, маркерная запись одной копии не
видна в другой, а отказ primary копии `a` не меняет primary копии `b` и не
рвёт запись в неё:

```bash
python3 run.py coexistence
```

После `load` на копии `a` сценарий `load_isolation` заглядывает в копию `b`
и проверяет, что таблицы `e2e.load` там нет или в ней ноль строк: значит,
трафик не утёк во вторую копию.

Выбрать копию для остальных команд можно флагом `--copy a` или `--copy b`
(`--copy a,b` прогоняет команду по обеим). Ёмкость: одна копия — 21 под
(12 подов с PostgreSQL и 9 подов пулеров), две копии — 42 пода плюс четыре
пода операторов; PVC — 8 кластеров × 3 × 20 ГиБ = 480 ГиБ. Нагрузку и замеры
пулера (`load`, `pool-mode`) гоняйте на одной копии, обычно `a`: копия `b`
занимает место и должна оставаться контролем без трафика, иначе сравнивать
варианты нельзя. Ограничение по числу узлов: на стенде обе копии получают
по поду в каждом узле, и hostname копий совпадают — сценарий пишет это в
отчёт, но не считает ошибкой; каждая копия всё равно раскладывается 1/1/1 по
трём зонам.

`all` — это только `install` + `collect` + `failover` + `sync-failover`. Остальные
сценарии в него не входят: `coexistence` ставит две копии, `rpo`, `load`,
`pool-mode`, `pvc-expand` и `data-prep` меняют данные или длятся минуты,
`drain` реально вытесняет поды, `zone-outage` останавливает ВМ целой зоны,
`backup` требует бакет и ключи `pg-backup-s3`, а `sync-commit`,
`lag-failover` и `soak` проверяют отдельные свойства репликации и под
нагрузкой. Состав и назначение команд — в `e2e/README.md`.
Отчёт (`report.json` и `report.md` с таблицами) пишется в
`e2e/artifacts/<run_id>/`; каталог в `.gitignore`, потому что содержит адреса
подов. Подробности и переменные окружения — в `e2e/README.md`.

Манифесты проверяются и без кластера: `scripts/validate-manifests.sh` сначала прогоняет `yamllint`, затем `kubeconform -strict` по схемам Kubernetes 1.35 и CRD из `datreeio/CRDs-catalog` для `operators/` и `monitoring/`. Ресурсы без схемы в каталоге (часть CRD Percona и StackGres) уходят в `skipped`, гейт стоит на `invalid = 0`. Тот же скрипт запускает GitHub Actions на pull request и push; второй job рендерит четыре чарта через `helm template` и проверяет результат, но он не блокирующий — ему нужна сеть до helm-репозиториев.

## Chaos Mesh

Ручные сценарии выше зависят от человека. [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh) делает отказы воспроизводимыми: эксперимент — это CR с selector, duration и статусом. Values, обёртка и пояснения лежат в [`chaos/`](chaos/README.md).

### Установка

```bash
helm repo add chaos-mesh https://charts.chaos-mesh.org
helm repo update
helm install chaos-mesh chaos-mesh/chaos-mesh \
  --version 2.8.10 -n chaos-mesh --create-namespace \
  -f chaos/values.yaml
kubectl get pods -n chaos-mesh
```

`chaos/values.yaml` ставит Chaos Mesh в namespace-scoped режим: `clusterScoped: false`, `controllerManager.targetNamespace: postgresql-lab-a`. Эксперименты создаются в `postgresql-lab-a`, а `chaos-daemon` настроен на containerd.

### Сценарии

| Сценарий | Команда | Что проверяем | Критерий |
|---|---|---|---|
| убить primary | `./chaos/run.sh pod-kill cnpg` | выборы, переподключение клиентов, RPO | первая запись через сервис, нет двух primary |
| под недоступен | `./chaos/run.sh pod-failure zalando 60s` | readiness, Lease/DCS, поведение пулера | кластер возвращается, нет split-brain |
| сетевая изоляция подов зоны | `./chaos/run.sh zone-partition ru-central1-a 120s` | потерю связи primary с репликами, кворум, окно записи | запись восстанавливается после снятия; нет двух primary; это не отказ зоны |
| primary без реплик | `./chaos/run.sh primary-partition percona 120s` | деградация sync/async, лаг | нет потери подтверждённого сверх ожидаемого |
| узел без API server | `./chaos/run.sh node-fence cnpg primary 120s` | fencing: старый primary теряет API server и реплики, поды и сеть подов живы | запись на старом primary отклоняется, `acked_on_old_after_promotion = 0`, пишущий primary один, сервис восстанавливается после снятия |
| задержка сети | `./chaos/run.sh delay percona 50ms 120s` | latency коммита, очередь пулера | p99 в заданном бюджете |
| давление CPU | `./chaos/run.sh stress cnpg 120s` | троттлинг, продление Lease | нет ложного failover |
| убрать всё | `./chaos/run.sh cleanup` | — | CR удалены, кластер здоров |

Скрипт отказывается работать, если текущий context не заканчивается на `-e2e`: эксперименты разрушительные. Селекторы primary различаются у вариантов и уже зашиты в `chaos/run.sh`.

**Ограничения.** `zone-partition` — это `NetworkChaos partition`, а не отказ зоны (см. «Отказ пода, узла и зоны»). [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh) не умеет отказ зоны как железа: `PodChaos` и `NetworkChaos` проверяют процесс и сеть, но не потерю узла и диска. Для отказа железа нужен `yc compute instance stop` с выключенным `auto_repair`. `primary-partition` изолирует primary от реплик, но не от API server; fencing проверяет `node-fence`: правила ставятся в сетевом namespace узла, а не пода, поэтому под живёт без API server, пока действует эксперимент. На [Cilium](https://github.com/cilium/cilium) `NetworkChaos` надо прогнать отдельно: если `tc` в netns пода не срабатывает, остаётся cloud-level остановка узла. `PodChaos pod-failure` подменяет образ на pause, поэтому в закрытом registry нужен доступный pause-образ. IOChaos в скрипт не включён: путь к `PGDATA` у вариантов разный, а ошибка в `path` может повредить данные.

## Ограничения стенда

- **У PostgreSQL нет официального Helm-чарта.** В Helm есть только community-чарты. Операторы дают больше готовых сценариев и управление через CR, поэтому в стенде четыре оператора.
- **Бэкапы у Percona по умолчанию выключены.** У [Percona](https://github.com/percona/percona-postgresql-operator) в CR стоит `backups.enabled: false`: с [pgBackRest](https://github.com/pgbackrest/pgbackrest) добавляются объектное хранилище, PVC и отдельные задания. Для сравнения базового кластера они не нужны; сценарий `run.py backup` включает их merge-патчем на время прогона и возвращает исходный `spec` в `finally`. В 3.1.1 нужен явный образ pgBackRest `docker.io/percona/percona-pgbackrest:2.60.1-2`, `--target` времени восстановления подставляется в shell-строку и должен быть закавычен, а для удаления восстановленного клона при откате патча нужна аннотация `postgres-operator.crunchydata.com/authorizeBackupRemoval: "true"` на кластере. У Zalando патч `spec.env` запускает rolling update, поэтому сценарий ждёт готовности всех подов и появления `/run/etc/wal-e.d/env`.
- **RPO 0 не выводится из отказа зоны.** Подтверждённый коммит лежит на primary и sync-реплике. В строгом режиме отказ зоны с sync-репликой не теряет подтверждённое: sync-роль переходит на живую реплику, а до этого запись стоит. Если живых реплик не осталось, запись не возобновится до возврата зоны. Потеря двух зон, региона или диска — это уже бэкапы и PITR; стенд их не проверяет.
- **Нагрузочный профиль — один вариант за прогон.** Честное сравнение TPS получается только при `--variants <один>`. Базовые манифесты задают PVC 20 ГиБ; существующий PVC расширяется изменением размера в CR оператора (issue [#122](https://github.com/patsevanton/k8s-postgresql-lab/issues/122)) или сценарием `pvc-expand`, а `helm upgrade` оператора размер PVC не меняет. Для БД 50 ГиБ (issue [#123](https://github.com/patsevanton/k8s-postgresql-lab/issues/123)) диск расширен до 80 ГиБ: 12 PVC занимают 960 ГиБ, а restore-клоны из-за квоты зоны восстанавливаются последовательно. Уменьшить PVC обратно нельзя.
- **Не все сценарии автоматизированы.** Отказ железа целой зоны автоматизирован в `e2e`: `run.py zone-outage --zone ru-central1-a --variants cnpg` останавливает ВМ узлов зоны, пишет через сервис, проверяет окно записи, RPO, `Pending` у зональных PVC и возвращает зону в строй. `run.py soak` удаляет primary серией и считает распределение восстановления и RPO по ledger'у (issue [#68](https://github.com/patsevanton/k8s-postgresql-lab/issues/68)), `run.py lag-failover` ставит `NetworkChaos` delay и проверяет, повышается ли реплика при отставании (issue [#64](https://github.com/patsevanton/k8s-postgresql-lab/issues/64)). Чего нет: длительной утечки памяти и деградации на многочасовом профиле, отказа sync-реплики при непрерывном росте лага и потери региона — это отдельные нагрузочные профили и бэкапы. Fencing узла с потерей API server автоматизирован в `chaos/run.sh node-fence` (issue [#59](https://github.com/patsevanton/k8s-postgresql-lab/issues/59)): команда ставит правила на узле, печатает `overlap_seconds` и `acked_on_old_after_promotion` по ledger'у и снимает правила в `trap`, поэтому в регулярный `e2e`-прогон она не входит.
- **[Zalando](https://github.com/zalando/postgres-operator) тянет образ [Spilo](https://github.com/zalando/spilo) целиком.** Обновление до 18.7 требует новой сборки Spilo.

## Какие проекты не тестируются и почему

Просмотрены чарты и операторы PostgreSQL из ArtifactHub и GitHub, которые ставятся на обычный Kubernetes. Отбор механический: проект без коммитов за последние 12 месяцев в охват не входит. Из оставшихся берутся решения, которые устанавливаются в обычный кластер через `helm install` или `kubectl apply`, не требуют коммерческого доступа и не повторяют профиль, который в стенде уже измеряется.

[Bitnami](https://github.com/bitnami/containers) и чарты на его образах исключены из-за образов: в основном репозитории они публикуются только как `latest`, неизменяемые версии вынесены в `bitnamilegacy`, но это те же образы — закрепить тег или digest нечем. [Crunchy PGO](https://github.com/CrunchyData/postgres-operator) и [KubeDB](https://kubedb.com/docs/latest/setup/) — коммерческие: PGO ставится через kustomize и тянет образы из Crunchy Data Developer Portal с отдельными условиями, KubeDB требует подписку. Juju-чармы и платформенные каталоги (OpenShift OperatorHub, VMware VKS) — не чарты и не операторы для обычного кластера: `helm install` и `kubectl apply` вне своей платформы для них не работают. [cetic/helm-postgresql](https://github.com/cetic/helm-postgresql) в архиве: последний коммит 2024-02-12, чарт не догоняет ни версии PostgreSQL, ни версии Kubernetes. [CloudPirates `postgres`](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/postgres) не форк Bitnami и работает на официальном образе `docker.io/postgres`, но повторяет [`bitnami/postgresql`](https://github.com/bitnami/charts/tree/main/bitnami/postgresql): мастер и standby без повышения. Аналога [`bitnami/postgresql-ha`](https://github.com/bitnami/charts/tree/main/bitnami/postgresql-ha) с repmgr и Pgpool-II в наборе нет, поэтому failover CloudPirates не покрывает.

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
kubectl delete namespace postgresql-lab-a postgresql-lab-b

cd terraform
terraform destroy
```

Пулер CloudNativePG — отдельный CR, и удаление кластера его не убирает, поэтому в блоке он идёт первым. Операторы удаляют PVC вместе со своим CR: у [Zalando](https://github.com/zalando/postgres-operator) это `enable_persistent_volume_claim_deletion`, [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) и [Percona](https://github.com/percona/percona-postgresql-operator) чистят диски при удалении кластера. [StackGres](https://github.com/ongres/stackgres) PVC не удаляет: после `kubectl delete sgcluster` поды и StatefulSet уходят, а диски остаются — их удаляют отдельно, с `kubectl get pvc -l app=StackGresCluster` и проверкой reclaim policy у PV. Поэтому порядок в блоке выше важен: сначала CR, потом операторы — иначе финализаторы CR некому снять.

Yandex Cloud вместе с сетью создаёт неуправляемую группу безопасности по умолчанию (`default-sg-<network_id>`, флаг `default_for_network: true`) с открытым в обе стороны доступом. В state её нет, поэтому `terraform destroy` её не удалит, а сеть с висящей на ней группой не удалится. Перед `terraform destroy` удалите её вручную — в коде это отмечено TODO в `terraform/network.tf`:

```bash
yc vpc security-group delete --id "$(yc vpc security-group list --format json \
  | jq -r '.[] | select(.name | startswith("default-sg-")) | .id')"
```

## Заключение: ответы на вопросы

**1. Переживают ли все четыре варианта отказ primary, и с каким окном записи?**  
Да, все четыре восстанавливают запись сами: `run.py failover` удаляет под primary без grace-периода и измеряет окно записи. При удалении sync-реплики первая запись проходит за 4,6–19,9 с, а кластер снова сходится к одной sync-реплике за 14,0–28,0 с. При изоляции primary от API server (`./chaos/run.sh node-fence cnpg primary`) старый primary отказывает в записи через 97 с, сервис восстанавливается через 1 с после снятия правил, двух primary нет (`overlap_seconds = 0`, `acked_on_old_after_promotion = 0`).

**2. Теряются ли подтверждённые записи при отказе primary под нагрузкой?**  
Нет. Подтверждённые записи при отказе primary под нагрузкой не теряются: `run.py rpo` держит постоянные соединения и сверяет подтверждённый `seq` с фактически записанным. RPO 0 при этом — контракт клиента, а не свойство кластера: `SET synchronous_commit = local` или `off` позволяет сессии закоммитить, не дождавшись sync-реплики. Проверка `run.py sync-commit` показывает границу: у Zalando, Percona и StackGres сессия с `local` коммитит за 1,9 с, а сессия с дефолтным `on` висит в `wait_event = SyncRep`; у CloudNativePG `local` тоже принимается, но `ALTER SYSTEM` запрещён, поэтому остановку записи там показать нельзя.

**3. Переживает ли кластер отказ узла и отказ зоны и возвращается ли в норму сам?**  
Да, пока доступен control plane. Отказ одного узла — это не отказ зоны: зона остаётся живой, и поды переезжают на другой узел той же зоны. При отказе железа зоны под с зональным PVC остаётся `Pending` до возврата зоны: `run.py zone-outage` выключает `auto_repair`, останавливает ВМ зоны, фиксирует `Pending`, возвращает узлы и проверяет вход реплик в кластер без ручного удаления PVC. Отказ зоны с мастером стенд не покрывает — API server уходит вместе с зоной, и автоматического повышения не будет ни у одного варианта. Сетевой `zone-partition` — отдельный сценарий и отказом зоны не считается.

**4. Не становится ли пулер узким местом, и что меняет режим `transaction`?**  
Пропускной способности пулер не добавляет: путь через pgBouncer даёт +1,5–4 % у CloudNativePG и Percona и −2,5 % у Zalando, у StackGres оба пути совпадают. В режиме `session` пул обязан покрывать всех клиентов — 270 серверных соединений на вариант. Отдельная цена — окно восстановления: у Percona с `server_login_retry: "1"` запись через пулер восстанавливается позже прямого сервиса; настройка сокращает окно, но не убирает его, пока upstream не заменит ретрай на `RECONNECT` по колбэку Patroni. `transaction` даёт мультиплексирование, но состояние остаётся на серверном соединении: на стенде в `pool-mode` следующий клиент видит временную таблицу, курсор `WITH HOLD`, подготовленный запрос и `LISTEN`-канал (`server_reset_query_always = 0`).

**5. Какой вариант быстрее на одинаковом профиле и где упирается стенд?**  
На прямом пути к primary TPS 7 823,8–9 152,7: быстрее всех Zalando (9 152,7), затем StackGres (8 856,1), CloudNativePG (7 827,0) и Percona (7 823,8). Разница отражает не только движок: у всех четырёх включена строгая синхронная репликация, а настройки WAL и checkpoint операторы задают сами. Узкое место — процессор пода с primary: 88 % лимита у CloudNativePG, 82 % у Percona, 74 % у Zalando и 53 % у StackGres, при этом пулеры берут 177–303 m из 1 000 m, а `client_side_limited` равен `False` — генераторы в свой лимит не упираются.

**6. Какие гарантии стенд не проверяет?**  
Потерю региона и самого диска: бэкап, PITR и восстановление клона на БД 50 ГиБ проверены на живом стенде (бэкап 20–25 мин, primary готов через 21–24 мин, реплика клона — через 43–62 мин, `lost_total = 0` в RPO под нагрузкой), но переключение на бэкап в другом регионе и восстановление после отказа диска в живом сценарии не выполнялись. Также не проверяются отказ зоны с control plane, RPO при отказе железа зоны (отдельным замером он не проверяется) и длительная деградация на многочасовом профиле. Отказ сети зоны (`zone-partition`) — это проверка потери связи primary с репликами, а не отказ зоны.

### Сводка по операторам в Kubernetes

| Вариант | PG в стенде | TPS (`service` / `pgbouncer`) | Отказ primary через `transaction`-пулер | Бэкап / клон 50 ГиБ (primary → реплика), с | Ключевая особенность в K8s |
|---|---|---|---|---|---|
| `cnpg` | 18.7 | 7 827,0 / 7 943,8 | 40,7 с запись / 88,5 с healthy, 0 потерь | 1 549,7 / 1 269,4 → 2 770,9 | без Patroni, `ALTER SYSTEM` запрещён, отдельный `Pooler` CR + PDB манифестом |
| `zalando` | 18.3 | 9 152,7 / 8 926,2 | 8,5 с запись / 14,6 с healthy, 0 потерь | 1 296,3 / 1 233,3 → 2 574,5 | Patroni + Spilo; нет spread (`#3273`) и PDB (`#3274`) у пулера |
| `percona` | 18.7.1 | 7 823,8 / 8 136,3 | 4,7 с запись / 19,0 с healthy, 0 потерь | 1 224,6 / 1 467,1 → 3 729,7 | инкрементальный pgBackRest; нужен `server_login_retry: "1"` (`#1850`) |
| `stackgres` | 18.7 | 8 856,1 (sidecar) | 32,5 с запись / 38,9 с healthy, 0 потерь | 1 259,9 / 1 279,5 → 2 767,4 | sidecar PgBouncer через Envoy; PVC остаются после удаления кластера |

- **`cnpg`** — если нужен нативный контроллер без Patroni, предсказуемое обновление миноров PostgreSQL и строгий запрет `ALTER SYSTEM`.
- **`zalando`** — если уже используется Patroni/Spilo и важна скорость переключения, но нужен ручной PDB для пулера и не критичен один под пулера без зонального spread.
- **`percona`** — если приоритетны инкрементальные бэкапы pgBackRest и встроенный PDB пулера, с учётом настройки `server_login_retry: "1"`.
- **`stackgres`** — если удобен единый под с sidecar PgBouncer/Envoy без отдельного Deployment пулера и требуется явное управление жизненным циклом PVC.

## Issue

Сгруппировано по проектам: upstream-issue, из-за которых в стенде есть обходы.

**Zalando Postgres Operator**

- [#3273](https://github.com/zalando/postgres-operator/issues/3273) — `connectionPooler.numberOfInstances` создаёт Deployment pgBouncer, но поды пулера не получают `spec.topologySpreadConstraints`: все три реплики могут оказаться на одном узле или в одной зоне. Открыт.
- [#3274](https://github.com/zalando/postgres-operator/issues/3274) — оператор не создаёт PDB для пулера; предложено поле `connectionPooler.podDisruptionBudget`. В стенде PDB добавлен отдельным манифестом. Открыт.

**Percona Operator for PostgreSQL**

- [#1850](https://github.com/percona/percona-postgresql-operator/issues/1850) — после смены лидера pgBouncer ждёт `server_login_retry` секунд, клиент получает `FATAL: SSL required`. В стенде обход — настройка `server_login_retry: "1"`; в 3.1.1 исправления нет. Мейнтейнеры выбрали `RECONNECT` по колбэку Patroni вместо меньшего ретрая, до реализации настройка остаётся в CR. Открыт.
