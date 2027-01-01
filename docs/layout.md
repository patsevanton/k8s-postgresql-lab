# Состав подов, spread, PDB и ресурсы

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

## Разложение по зонам — поды PostgreSQL

Во всех вариантах `whenUnsatisfiable: DoNotSchedule` и `maxSkew: 1`.

| Вариант | Механизм | `topologyKey` |
|---|---|---|
| `cnpg` | `topologySpreadConstraints`, две записи | `topology.kubernetes.io/zone`, `kubernetes.io/hostname` |
| `zalando` | `topologySpreadConstraints`, две записи | `topology.kubernetes.io/zone`, `kubernetes.io/hostname` |
| `percona` | `topologySpreadConstraints`, две записи | `topology.kubernetes.io/zone`, `kubernetes.io/hostname` |
| `stackgres` | `topologySpreadConstraints` по зоне; anti-affinity по хосту даёт профиль `production` (значение по умолчанию, в CR не задано) | `topology.kubernetes.io/zone` |

При отказе зоны под остаётся `Pending`: зональный PVC не монтируется в других зонах. Подробнее — в разделе [«Отказ пода, узла и зоны»](failover.md#отказ-пода-узла-и-зоны).

## Разложение по зонам — пулер

| Вариант | Механизм | `topologyKey` | `whenUnsatisfiable` | `maxSkew` |
|---|---|---|---|---|
| `cnpg` | `topologySpreadConstraints` | `topology.kubernetes.io/zone` | `DoNotSchedule` | 1 |
| `zalando` | ограничения по зоне нет: оператор не прокидывает `spec.topologySpreadConstraints` в Deployment пулера ([#3273](https://github.com/zalando/postgres-operator/issues/3273)), все три реплики могут оказаться в одной зоне | — | — | — |
| `percona` | `podAntiAffinity` с `requiredDuringSchedulingIgnoredDuringExecution` только по зоне, без хоста | зона | — (anti-affinity) | — |
| `stackgres` | отдельных подов нет: PgBouncer — sidecar в поде с базой и наследует его планирование | `topology.kubernetes.io/zone` | `DoNotSchedule` | 1 |

У пулера нет PVC, поэтому после отказа зоны под пересоздаётся в живой зоне и не остаётся `Pending`; исключение — Zalando, где spread в Deployment пулера не применяется. Подробнее — в разделе [«Отказ пода, узла и зоны»](failover.md#отказ-пода-узла-и-зоны).

## PDB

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

## Ресурсы и раскладка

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
