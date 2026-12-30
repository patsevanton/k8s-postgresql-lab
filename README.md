# PostgreSQL в Kubernetes: отказоустойчивость и замеры

## Введение

В этой статье тестируются решения для запуска PostgreSQL в Kubernetes на отказоустойчивость. Рассматриваются четыре оператора — [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) ([Spilo](https://github.com/zalando/spilo) + [Patroni](https://github.com/patroni/patroni)), [Percona](https://github.com/percona/percona-postgresql-operator) (PGO + Patroni) и [StackGres](https://github.com/ongres/stackgres) (Patroni + PgBouncer и служебные sidecar). Terraform поднимает управляемый кластер в Yandex Cloud, а четыре варианта разворачиваются Helm-чартами и CR-манифестами одновременно на одних и тех же узлах, и дальше каждый проходит одинаковые проверки: функциональность, отказ primary, отказ узла и зоны, плановое обслуживание, деградация сети, пулер и нагрузочные профили. Кроме отказоустойчивости, варианты сравниваются по актуальности версий, потреблению ресурсов, пропускной способности, задержкам, бэкапу и PITR на БД 50 ГиБ.

## Что разворачивается

Четыре варианта — четыре оператора. [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator), [Percona](https://github.com/percona/percona-postgresql-operator) и [StackGres](https://github.com/ongres/stackgres) управляют кластером через CR (Custom Resource) и переключают лидера сами. Пулер есть у всех четырёх, и у каждого он родной: отдельный CR `Pooler` у CloudNativePG, секция `connectionPooler` в CR кластера у Zalando, `proxy.pgBouncer` у Percona и sidecar `pgbouncer` в поде с базой у StackGres.

![Расположение подов: cnpg, zalando, percona — 3 пода с данными и 3 отдельных пода pgBouncer](docs/pods-separate-pooler.svg)

![Расположение подов: stackgres — 3 пода, pgBouncer и служебные контейнеры внутри пода](docs/pods-stackgres.svg)

У всех четырёх вариантов три пода с данными (primary и две реплики), автоfailover и pgBouncer. Версии PostgreSQL в стенде: у `cnpg` — 18.7, у `zalando` — 18.3 ([Spilo](https://github.com/zalando/spilo) 18:4.1-p2; у вендора открыт [запрос на обновление образа](https://github.com/zalando/spilo/issues/1244)), у `percona` — 18.7.1, у `stackgres` — 18.7. Строгий зональный spread для подов с данными задан в CR у всех четырёх вариантов (`topologySpreadConstraints`). Класс хранения задан явно — `yc-network-ssd`; образы закреплены тегом или digest.

![Размещение подов по зонам](docs/placement.svg)

Режим `session` выбран для одинаковых условий замера: 240 клиентов нагрузочного профиля требуют пул не меньше числа клиентов, во всех вариантах пул задан про запас — 270 серверных соединений. `transaction` даёт настоящее мультиплексирование, но ломает состояние сессии и подготовленные выражения — это отдельный сценарий. Подробности о составе подов, spread, PDB и ресурсах — в [docs/failover.md](docs/failover.md#отказ-пода-узла-и-зоны).

[Bitnami-чарты](https://github.com/bitnami/charts/tree/main/bitnami/postgresql) в стенд сознательно не входят: их образы публикуются только как `latest`, без неизменяемых версий в основном репозитории. [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/postgres) не форк [Bitnami](https://github.com/bitnami/charts/tree/main/bitnami/postgresql) и работает на официальном образе `docker.io/postgres`, но исключён по другой причине: повторяет профиль `bitnami/postgresql` без failover (см. [docs/untested.md](docs/untested.md)).

## Стенд

Как поднять стенд и получить kubeconfig — в [docs/stand.md](docs/stand.md).

![Стенд: сеть, зоны и точки входа](docs/stand.svg)

## Установка вариантов

Все рабочие нагрузки ставятся в namespace `postgresql-lab-a` (копия `a` стенда; копия `b` живёт в `postgresql-lab-b`). Namespace не прописан в манифестах, поэтому один и тот же файл ставится в любую копию через `-n`. Конфигурации лежат в репозитории:

- `cnpg` — values: [helm/cnpg/values.yaml](helm/cnpg/values.yaml), CR: [operators/cnpg/postgres-cluster.yaml](operators/cnpg/postgres-cluster.yaml), пулер и PDB: [operators/cnpg/pooler.yaml](operators/cnpg/pooler.yaml), [operators/cnpg/poddisruptionbudget-pooler.yaml](operators/cnpg/poddisruptionbudget-pooler.yaml)
- `zalando` — values: [helm/zalando/values.yaml](helm/zalando/values.yaml), CR и PDB пулера: [operators/zalando/postgres-cluster.yaml](operators/zalando/postgres-cluster.yaml), [operators/zalando/poddisruptionbudget-pooler.yaml](operators/zalando/poddisruptionbudget-pooler.yaml)
- `percona` — values: [helm/percona/values.yaml](helm/percona/values.yaml), CR: [operators/percona/postgres-cluster.yaml](operators/percona/postgres-cluster.yaml)
- `stackgres` — values: [helm/stackgres/values.yaml](helm/stackgres/values.yaml), манифесты: [operators/stackgres/](operators/stackgres/)
- бэкапы — общие ConfigMap и Secret: [operators/backup/](operators/backup/)

Паролей в манифестах нет: CloudNativePG читает секрет, StackGres генерирует пароли сам, остальные пароли создаёт оператор. Команды установки, параметры CR и обходы (таймеры CloudNativePG, `server_login_retry` Percona, PDB и сервисы) — в [docs/stand.md](docs/stand.md#установка-вариантов), подробности о сценариях — в [docs/failover.md](docs/failover.md).

## Мониторинг: VictoriaMetrics и Grafana

Установка VictoriaMetrics K8s Stack, Traefik, Grafana, скрейпов и дашборда — в [docs/monitoring.md](docs/monitoring.md).

## Сценарии сравнения

Автоматизация проверок и устройство сценариев описаны в [e2e/README.md](e2e/README.md), полные команды, таблицы замеров и разбор отказов — в [docs/failover.md](docs/failover.md), [docs/benchmarks.md](docs/benchmarks.md) и [docs/backups.md](docs/backups.md). [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh) — в [docs/chaos.md](docs/chaos.md), ограничения стенда — в [docs/limitations.md](docs/limitations.md), upstream-issues — в [docs/issues.md](docs/issues.md).

### Функциональность и версия

Проверялись версии сервера (`SHOW server_version`), параметры из манифестов (`shared_buffers = 1GB`, `max_connections = 400`, строгий синхронный режим ровно на одну реплику), запись и чтение через под, сервис primary и pgBouncer, роль primary и метки подов. Также сверялись версии PostgreSQL и операторов в стенде и у upstream. Команды и таблица версий — в [docs/failover.md](docs/failover.md#функциональность-и-версия), таблица версий и дат релизов — в [docs/failover.md](docs/failover.md#актуальность-версий).

**Вывод:** PostgreSQL 18.7 работает у CloudNativePG 1.31.0, Percona 3.1.1 и StackGres 1.19.8; отстаёт только Zalando 2.0.3 — его образ [Spilo](https://github.com/zalando/spilo) (`spilo-18:4.1-p2`) собран с PostgreSQL 18.3, отдельного тега на 18.7 у вендора нет ([#1244](https://github.com/zalando/spilo/issues/1244)). У всех четырёх в `pg_stat_replication` одна `sync`- и одна `async`-реплика.

### Отказ пода, узла и зоны

Отказ пода, узла и зоны — разные события, и данные с кворумом переживают их по-разному. Сводная таблица сценариев и ожидаемого поведения — в [docs/failover.md](docs/failover.md#отказ-пода-узла-и-зоны).

#### Отказ пода primary

Проверялось, как быстро выбирается новый primary и проходит первая подтверждённая запись при удалении пода primary: `run.py failover`, `run.py pool-mode`, `run.py rpo` и `run.py sync-failover` удаляют primary или sync-реплику и сверяют подтверждённые строки с фактически записанными по ledger'у.

![Отказ primary: новая запись и RPO](docs/failover-primary.svg)

**Вывод:** все четыре варианта переживают отказ primary и восстанавливают запись сами, подтверждённые строки не теряются (`lost_total = 0`), окно двух primary нулевое (`acked_on_old_after_promotion = 0`). Первая запись через `transaction`-пулер проходит за 4,7–40,7 с (`percona` 4,7 с, `zalando` 8,5 с, `stackgres` 32,5 с, `cnpg` 40,7 с), под нагрузкой на БД 50 ГиБ через сервис — за 17,0–35,0 с (`zalando` 17,0 с, `stackgres` 19,3 с, `percona` 25,0 с, `cnpg` 35,0 с). При удалении sync-реплики первая запись проходит за 4,6–19,9 с, а кластер снова сходится к одной sync-реплике за 14,0–28,0 с. При изоляции primary от API server (`./chaos/run.sh node-fence cnpg primary`) старый primary отказывает в записи через 97 с, сервис восстанавливается через 1 с после снятия правил. Подробности и таблицы — в [docs/failover.md](docs/failover.md#отказ-пода-узла-и-зоны).

#### Сохранность записей

Проверялось, теряются ли подтверждённые записи при отказе primary под нагрузкой: `run.py rpo` держит постоянные соединения и сверяет подтверждённый `seq` с фактически записанным; то же в `run.py pool-mode`.

**Вывод:** подтверждённые записи не теряются (`lost_total = 0`), у Percona в `rpo` 7 записей попали в `in_doubt`, но фактически сохранились. Строгий sync останавливает запись без sync-реплики; RPO 0 — контракт клиента, а не свойство кластера: `SET synchronous_commit = local` или `off` позволяет закоммитить, не дождавшись sync-реплики. Границу показывает `run.py sync-commit` (у CloudNativePG `ALTER SYSTEM` запрещён, поэтому остановку записи там показать нельзя). Подробности — в [docs/failover.md](docs/failover.md#отказ-пода-узла-и-зоны) и [docs/backups.md](docs/backups.md).

#### Отказ узла

Проверялось поведение при остановке одной ВМ с узлом Kubernetes (`yc compute instance stop`), когда второй узел в той же зоне остаётся жив. Тест фиксирует переезд подов, кворум Patroni/оператора и переключение primary.

![Отказ узла: под переезжает в свою же зону](docs/node-failure.svg)

**Вывод:** отказ одного узла не равен отказу зоны — поды переезжают на второй узел той же зоны, зональный PVC монтируется там же. PDB ограничивает только добровольное вытеснение; при отказе одного узла-primary оператор или Patroni повышает replicas на живом узле. У всех четырёх CR стоят толеранции на `unreachable` и `not-ready`, чтобы kubelet-контроллер не ждал стандартные 300 с. Для длительного отказа зоны `auto_repair` выключается, иначе стенд проверяет короткий рестарт. Подробности — в [docs/failover.md](docs/failover.md#отказ-пода-узла-и-зоны).

#### Отказ зоны

Проверялось, переживают ли варианты полную потерю зоны, где не остаётся живых узлов для переезда подов с зональными PVC. Сценарий `run.py zone-outage --zone ru-central1-a --variants <v>` выключает `auto_repair`, останавливает ВМ узлов зоны, пишет через сервис primary, фиксирует `Pending`, потери и состояние кворума, затем возвращает зону.

![Отказ зоны: PVC ждёт возврата зоны](docs/zone-failure.svg)

**Вывод:** при отказе железа зоны под с зональным PVC остаётся `Pending` до возврата зоны и в другую зону не переезжает; возвращается кластер сам, без ручного удаления PVC. Пока зона доступна control plane, строгий sync-режим переводит sync-роль на живую реплику, и подтверждённые строки не теряются (`lost_total = 0`); если живых реплик не осталось, запись стоит до возврата зоны. Отказ зоны с мастером стенд не покрывает: API server уходит вместе с зоной, и автоматического повышения не будет ни у одного варианта. Сетевой `zone-partition` — отдельный сценарий и отказом зоны не считается. У Patroni-вариантов репликационные слоты удерживают WAL, пока реплика отсутствует. Подробности — в [docs/failover.md](docs/failover.md#отказ-пода-узла-и-зоны).

#### Плановое обслуживание: drain узла

Проверялось, как операторы ведут себя при `kubectl drain` и что защищает PDB. Тест `run.py drain` реально вытесняет поды с каждого узла.

**Вывод:** у CloudNativePG и Zalando PDB лидера запрещает вытеснение (`disruptionsAllowed: 0`), поэтому `drain` узла с primary встаёт и требует предварительного switchover; у Percona (`minAvailable: 1` на три пода) и StackGres (`maxUnavailable: 1` отдельным манифестом) eviction разрешён и лидера переключает Patroni. У пулеров бюджет `maxUnavailable: 1` во всех четырёх вариантах. PDB ограничивает только добровольное вытеснение и не участвует в отказе зоны. Подробности — в [docs/failover.md](docs/failover.md#результаты-прогона).

### Деградация сети и отставание реплик

Проверялось поведение при деградации сети между primary и репликами (`run.py lag-failover --delay 300ms`, `NetworkChaos` `delay`) и при сетевой изоляции подов зоны.

**Вывод:** при задержке 300 мс у `cnpg` максимальный `replay_lag` 0,98 с, окно записи 51,3 с, восстановление 127,1 с, потерь 0; у `zalando` максимум 1,22 с, окно записи 25,0 с, восстановление 48,1 с, 41 ошибка `read_only`, потерь 0. Порог Patroni `maximum_lag_on_failover` (1 MiB) за 60 с задержки не превышен — чтобы воспроизвести отказ повышения, нужен больший лаг или потери пакетов. При `zone-partition` запись восстанавливается после снятия правил, двух primary нет. Подробности — в [docs/failover.md](docs/failover.md#деградация-сети-и-отставание-реплик).

### Длительный soak

Проверялось накопление проблем на серии отказов: `run.py soak` удаляет primary каждые `--kill-interval` и считает распределение времени восстановления, `Pending`-поды, рестарты и потери по ledger'у.

**Вывод:** на проверочном прогоне `cnpg --duration 240s --kill-interval 60s` — две смены лидера, первая запись p50 51,3 с / max 60,4 с, готовность p50 135,4 с / max 180,4 с, WAL 800 MB, потерь 0, после последнего цикла `Pending` пуст. Для вывода о накоплении проблем нужен прогон на 30–60 минут. Без WAL-архива длинный soak у CloudNativePG и Zalando может остаться с нездоровой репликой после `pg_rewind` — нужен бэкап/WAL-архив или пересоздание PVC реплики. Подробности — в [docs/failover.md](docs/failover.md#длительный-soak).

### Режим пулера: session и transaction

Проверялось, не становится ли пулер узким местом и что меняет `transaction`. Базовый прогон идёт в `session`; флаг `--pool-mode` патчит CR, перезапускает пулер и сравнивает TPS, задержки и число серверных соединений (`run.py load --load-profile business`).

**Вывод:** пропускной способности пулер не добавляет: путь через pgBouncer даёт +1,5–4 % у CloudNativePG и Percona и −2,5 % у Zalando, у StackGres оба пути совпадают. В режиме `session` пул обязан покрывать всех клиентов — 270 серверных соединений на вариант; в `transaction` бизнес-транзакции дают практически тот же TPS (разница 0,7–6,7 %), а пул 30–40 серверных соединений на под обслуживает 240 клиентов (при 20 TPS падает на 24–42 %). Цена `transaction` — не пропускная способность, а семантика: состояние остаётся на серверном соединении (`server_reset_query_always = 0`), и следующий клиент видит временную таблицу, курсор `WITH HOLD`, подготовленный запрос и `LISTEN`-канал. Отдельно видно окно восстановления Percona: с `server_login_retry: "1"` запись через пулер всё равно восстанавливается позже прямого сервиса, пока upstream не заменит ретрай на `RECONNECT` по колбэку Patroni. Подробности — в [docs/benchmarks.md](docs/benchmarks.md#бизнес-транзакции-в-session-и-transaction) и [docs/failover.md](docs/failover.md#режим-пулера-session-и-transaction).

### Две копии в разных namespace

Проверялось, не мешают ли друг другу две одинаковые копии стенда в `postgresql-lab-a` и `postgresql-lab-b`. Сценарий `run.py coexistence` поднимает обе копии (42 пода данных и пулеров плюс 4 пода операторов, 480 ГиБ PVC) и проверяет совместную работу и изоляцию.

**Вывод:** копии `a` и `b` изолированы по данным, метрикам и нагрузке; `load` на копии `a` дополнительно проверяет, что копия `b` не получает трафик. Описание сценариев и флагов — в [e2e/README.md](e2e/README.md).

### Пропускная способность и задержка

Проверялось, какой оператор быстрее на одинаковом профиле и где упирается стенд: `run.py load` запускает `pgbench` с постоянными соединениями с пяти генераторов (240 клиентов, 600 секунд, payload 4096 Б) по путям `service` и `pgbouncer`.

| Вариант | TPS `service` | TPS `pgbouncer` |
|---|---|---|
| `cnpg` | 7 827,0 | 7 943,8 |
| `zalando` | 9 152,7 | 8 926,2 |
| `percona` | 7 823,8 | 8 136,3 |
| `stackgres` | 8 856,1 | sidecar, тот же путь |

**Вывод:** на прямом пути к primary TPS 7 823,8–9 152,7 — быстрее всех Zalando, затем StackGres, CloudNativePG и Percona; разница отражает не только движок: у всех четырёх включена строгая синхронная репликация, а настройки WAL и checkpoint операторы задают сами. Узкое место — процессор пода с primary (88 % лимита у CloudNativePG, 82 % у Percona, 74 % у Zalando, 53 % у StackGres), а не пулер и не генераторы (`client_side_limited = False`). Хвост p99.9 0,6–1,3 с — отдельные коммиты на checkpoint, а не систематическая деградация. Все прогоны завершаются с нулём failed-транзакций. Подробности, лаг реплик, `default_pool_size` и отказ primary через пулер — в [docs/benchmarks.md](docs/benchmarks.md).

### Бэкапы, PITR и расширение PVC

Проверялся полный цикл бэкапа в S3-совместимый [Yandex Object Storage](https://yandex.cloud/ru/docs/storage/): базовый бэкап, изменение данных, PITR-восстановление в клон и проверка контрольной строки. У каждого оператора свой штатный инструмент: CNPG-I плагин Barman Cloud (или WAL-G) у CloudNativePG, WAL-G у Zalando, pgBackRest у Percona, WAL-G через `SGObjectStorage` у StackGres. Отдельно проверены заполнение БД ~50 ГиБ, бэкап, PITR, готовность реплики клона, RPO под нагрузкой и расширение PVC с 22 до 80 ГиБ.

**Вывод:** расширение PVC проходит онлайн без потери данных и обрыва записи (`probe_failures = 0`): 57,7–113,8 с у CloudNativePG, Zalando и StackGres и 350,2 с со сменой primary у Percona. На БД ~50,1 ГиБ полный бэкап занимает 20–26 мин (у Percona и StackGres повторный бэкап в тот же префикс инкрементальный, +0,002 ГиБ), восстановление primary по PITR — 21–24 мин, готовность реплики клона — 43–62 мин суммарно (22–38 мин после масштабирования); при отказе primary под нагрузкой на 50 ГиБ `lost_total = 0` (у Percona 7 записей попали в `in_doubt`, но фактически сохранились). Ограничения: расширение PVC необратимо, 12 дисков по 80 ГиБ упираются в квоту зоны и требуют последовательного клонирования. Подробности, таблицы и ограничения — в [docs/backups.md](docs/backups.md).

## Ограничения стенда

Стенд не проверяет потерю региона и самого диска: переключение на бэкап в другом регионе и восстановление после отказа диска в живом сценарии не выполнялись. Также не проверяются отказ зоны с control plane и длительная деградация на многочасовом профиле. RPO при отказе железа зоны измеряется в составе `zone-outage` при остановке ВМ зоны. Отказ сети зоны (`zone-partition`) — это проверка потери связи primary с репликами, а не отказ зоны. Подробности — в [docs/limitations.md](docs/limitations.md) и [docs/failover.md](docs/failover.md#отказ-пода-узла-и-зоны).

## Какие проекты не тестируются и почему

Какие проекты не вошли в стенд и почему — в [docs/untested.md](docs/untested.md).

## Удаление

Порядок удаления вариантов, операторов, namespace и стенда, а также очистка оставшихся ресурсов — в [docs/uninstall.md](docs/uninstall.md).

## Заключение

Все четыре варианта восстанавливают запись после отказа primary, узла и зоны, пока доступен control plane, и не теряют подтверждённые записи (`lost_total = 0`, окно двух primary нулевое). Отказ одного узла — не отказ зоны: поды переезжают на второй узел той же зоны; при отказе железа зоны под с зональным PVC остаётся `Pending` до возврата зоны. PDB ограничивает только добровольное вытеснение: у CloudNativePG и Zalando `drain` узла с primary требует switchover, у Percona и StackGres eviction разрешён и лидера переключает Patroni. Бэкап, PITR и восстановление клона на БД 50 ГиБ занимают 20–62 мин в зависимости от этапа; расширение PVC необратимо и упирается в квоту зоны.

Пропускной способности пулер не добавляет: путь через pgBouncer даёт от −2,5 % до +4 % TPS. В `transaction` TPS практически тот же, что в `session`, а серверных соединений нужно в разы меньше (30–40 на под вместо 240), но состояние сессии может достаться чужому клиенту. На прямом пути к primary быстрее всех Zalando (9 152,7 TPS), затем StackGres (8 856,1), CloudNativePG (7 827,0) и Percona (7 823,8); узкое место — процессор пода с primary, а не пулер и не генераторы. Движок и версия PostgreSQL на результат почти не влияют — разница определяется оператором, настройками WAL/checkpoint и топологией. Отстаёт по версии только Zalando (PostgreSQL 18.3 в Spilo вместо 18.7).

**Рекомендация:** для типовой установки с одним primary выбирайте оператор по эксплуатационной цене, а не по сохранности данных. [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) — если нужен нативный контроллер без Patroni, предсказуемое обновление миноров PostgreSQL и строгий запрет `ALTER SYSTEM`; [Zalando](https://github.com/zalando/postgres-operator) — если уже используется Patroni/Spilo и важна скорость переключения, с ручным PDB для пулера и без зонального spread у пулера; [Percona](https://github.com/percona/percona-postgresql-operator) — если приоритетны инкрементальные бэкапы pgBackRest и встроенный PDB пулера, с настройкой `server_login_retry: "1"`; [StackGres](https://github.com/ongres/stackgres) — если удобен единый под с sidecar PgBouncer/Envoy и явное управление жизненным циклом PVC. Для приложений с временными таблицами, `SET` на сессию и advisory locks оставляйте `session` и пул по числу клиентов; `transaction` — для stateless-нагрузки. Стенд не проверяет потерю региона и самого диска, отказ зоны с control plane и длительную многочасовую деградацию — для них нужны отдельные бэкапы и профили.
