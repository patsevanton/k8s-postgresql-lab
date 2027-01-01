# PostgreSQL в Kubernetes: отказоустойчивость и замеры

## Введение

Как PostgreSQL в Kubernetes переживает отказ primary, узла и зоны, сколько длится восстановление записи и что происходит с подтверждёнными транзакциями? Чтобы ответить на эти вопросы, я сравнил четыре оператора — [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) ([Spilo](https://github.com/zalando/spilo) + [Patroni](https://github.com/patroni/patroni)), [Percona](https://github.com/percona/percona-postgresql-operator) (PGO + Patroni) и [StackGres](https://github.com/ongres/stackgres) (Patroni + PgBouncer и служебные sidecar).

Terraform поднимает управляемый кластер в Yandex Cloud. Все четыре варианта разворачиваются Helm-чартами и CR-манифестами одновременно на одних и тех же узлах и проходят одинаковые проверки: функциональность, отказ primary, узла и зоны, плановое обслуживание, деградацию сети, работу пулера и нагрузочные профили. Сравниваются не только отказоустойчивость, но и актуальность версий, потребление ресурсов, пропускная способность, задержки, бэкап и PITR на БД 50 и 100 ГиБ.

## Что разворачивается

У PostgreSQL нет официального Helm-чарта, а community-чарты не закрывают нужные сценарии отказоустойчивости, поэтому стенд сравнивает четыре операторских решения. Все 4 варианта управляют кластером через собственные CRD и переключают лидера сами.

![Расположение подов: cnpg, zalando, percona — 3 пода с данными и 3 отдельных пода pgBouncer](docs/pods-separate-pooler.svg)

У StackGres отдельных подов пулера нет: Envoy и PgBouncer — sidecar-контейнеры в каждом поде с базой. Сервис `stackgres:5432` принимает Envoy и передаёт соединение локальному PgBouncer по Unix-сокету, а трафик идёт только в текущий primary-под.

![Расположение подов: stackgres — 3 пода, pgBouncer и служебные контейнеры внутри пода](docs/pods-stackgres.svg)

У всех четырёх вариантов три пода с данными (primary и две реплики), автоfailover и pgBouncer. Строгий зональный spread для подов с данными задан в CR у всех четырёх вариантов (`topologySpreadConstraints`). Класс хранения задан явно — `yc-network-ssd`; образы закреплены тегом или digest.

![Размещение подов по зонам](docs/placement.svg)

Для одинаковых условий замера выбран режим `session`: 240 клиентов нагрузочного профиля требуют пул не меньше числа клиентов, поэтому во всех вариантах пул задан про запас — 270 серверных соединений. `transaction` даёт настоящее мультиплексирование, но ломает состояние сессии и подготовленные выражения — это отдельный сценарий. Подробности о составе подов, spread, PDB и ресурсах — в [docs/failover.md](docs/failover.md#отказ-пода-узла-и-зоны).

[Bitnami-чарты](https://github.com/bitnami/charts/tree/main/bitnami/postgresql) в стенд не входят: их образы публикуются только как `latest`, без неизменяемых версий в основном репозитории. [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/postgres) не форк [Bitnami](https://github.com/bitnami/charts/tree/main/bitnami/postgresql) и работает на официальном образе `docker.io/postgres`, но исключён по другой причине: повторяет профиль `bitnami/postgresql` без failover (см. [docs/untested.md](docs/untested.md)).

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

Проверяю версии сервера (`SHOW server_version`), параметры из манифестов (`shared_buffers = 1GB`, `max_connections = 400`, строгий синхронный режим ровно на одну реплику), запись и чтение через под, сервис primary и pgBouncer, роль primary и метки подов. Отдельно сравниваю версии PostgreSQL и операторов в стенде и у upstream. Команды — в [docs/failover.md](docs/failover.md#функциональность-и-версия).

Актуальность версий для 18 мажорной версии:

| Компонент | В стенде | Актуально |
|---|---|---|
| [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) | 1.31.0 (PostgreSQL 18.7) | 1.31.0 |
| [Zalando Postgres Operator](https://github.com/zalando/postgres-operator) | 2.0.3, [Spilo](https://github.com/zalando/spilo) 18:4.1-p2 (PostgreSQL 18.3) | 2.0.3 |
| [Percona Operator for PostgreSQL](https://github.com/percona/percona-postgresql-operator) | 3.1.1 (PostgreSQL 18.7.1) | 3.1.1 |
| [StackGres](https://github.com/ongres/stackgres) | 1.19.8 (PostgreSQL 18.7) | 1.19.8 |

### Отказ пода, узла и зоны

Отказ пода, узла и зоны — разные события, и кластер ведёт себя в них по-разному. Сводная таблица сценариев и ожидаемого поведения — в [docs/failover.md](docs/failover.md#отказ-пода-узла-и-зоны).

#### Отказ пода primary

Сценарии измеряют, как быстро выбирается новый primary и проходит первая подтверждённая запись при удалении пода primary: `run.py failover`, `run.py pool-mode`, `run.py rpo` и `run.py sync-failover` удаляют primary или sync-реплику и сверяют подтверждённые строки с фактически записанными по ledger'у.

![Отказ primary: новая запись и RPO](docs/failover-primary.svg)

**Вывод:** все четыре варианта переживают отказ primary и восстанавливают запись сами, подтверждённые строки не теряются (`lost_total = 0`), окно двух primary нулевое (`acked_on_old_after_promotion = 0`). Первая запись через pooler проходит за 4,7–40,7 с (`percona` 4,7 с, `zalando` 8,5 с, `stackgres` 32,5 с, `cnpg` 40,7 с), под нагрузкой на БД 50 ГиБ напрямую, без pooler — за 17,0–35,0 с (`zalando` 17,0 с, `stackgres` 19,3 с, `percona` 25,0 с, `cnpg` 35,0 с). На БД 100 ГиБ первая запись напрямую прошла за 3,9–34,7 с, через pooler — за 7,9–39,5 с, healthy — за 17,9–85,8 с; у Zalando после отказа primary реплика один раз зависла на старой timeline из-за малого `wal_keep_size`, после переинициализации оба сценария прошли. При удалении sync-реплики на 100 ГиБ первая запись проходит за 4,0–5,3 с, а кластер снова сходится к одной sync-реплике за 24,4–72,1 с. При изоляции primary от API server (`./chaos/run.sh node-fence cnpg primary`) старый primary отказывает в записи через 97 с, сервис восстанавливается через 1 с после снятия правил. Подробности и таблицы — в [docs/failover.md](docs/failover.md#отказ-пода-узла-и-зоны).

#### Сохранность записей

Отдельно проверяю, теряются ли подтверждённые записи при отказе primary под нагрузкой: `run.py rpo` держит постоянные соединения и сверяет подтверждённый `seq` с фактически записанным; то же в `run.py pool-mode`.

**Вывод:** подтверждённые записи не теряются (`lost_total = 0`): на БД 50 ГиБ у Percona в `rpo` 7 записей попали в `in_doubt`, но фактически сохранились; на БД 100 ГиБ у всех четырёх `lost_total = 0` и `in_doubt_total = 0` (подтверждено 67 383–76 936 строк, первая запись 4,2–34,4 с, healthy 22,0–60,1 с). Строгий sync останавливает запись без sync-реплики; RPO 0 — контракт клиента, а не свойство кластера: `SET synchronous_commit = local` или `off` позволяет закоммитить, не дождавшись sync-реплики. Границу показывает `run.py sync-commit` (у CloudNativePG `ALTER SYSTEM` запрещён, поэтому остановку записи там показать нельзя). Подробности — в [docs/failover.md](docs/failover.md#отказ-пода-узла-и-зоны) и [docs/backups.md](docs/backups.md).

#### Отказ узла

Останавливаю одну ВМ с узлом Kubernetes (`yc compute instance stop`), когда второй узел в той же зоне остаётся жив. Тест фиксирует переезд подов, кворум Patroni/оператора и переключение primary.

![Отказ узла: под переезжает в свою же зону](docs/node-failure.svg)

**Вывод:** отказ одного узла не равен отказу зоны — поды переезжают на второй узел той же зоны, зональный PVC монтируется там же. PDB ограничивает только добровольное вытеснение; при отказе одного узла-primary оператор или Patroni повышает replicas на живом узле. У всех четырёх CR стоят толеранции на `unreachable` и `not-ready`, чтобы kubelet-контроллер не ждал стандартные 300 с. На БД 100 ГиБ сценарий `node-failure` прошёл у всех четырёх: ВМ в `STOPPED` через 35,7–44,9 с, узел `NotReady` через 9,6–10,6 с, `Unknown` через 76,9–81,9 с, primary сменился, потерь подтверждённых строк нет (`lost_total = 0`), ручной чистки не потребовалось; у Zalando, Percona и StackGres под переехал на второй узел той же зоны с одним `Multi-Attach`, у CloudNativePG под ждал возврата узла. Для длительного отказа зоны `auto_repair` выключается, иначе стенд проверяет короткий рестарт. Подробности — в [docs/failover.md](docs/failover.md#отказ-пода-узла-и-зоны).

#### Отказ зоны

Проверяю полную потерю зоны: живых узлов для переезда подов с зональными PVC не остаётся. Сценарий `run.py zone-outage --zone ru-central1-a --variants <v>` выключает `auto_repair`, останавливает ВМ узлов зоны, пишет через сервис primary, фиксирует `Pending`, потери и состояние кворума, затем возвращает зону.

![Отказ зоны: PVC ждёт возврата зоны](docs/zone-failure.svg)

**Вывод:** при отказе железа зоны под с зональным PVC остаётся `Pending` до возврата зоны и в другую зону не переезжает; возвращается кластер сам, без ручного удаления PVC. Пока зона доступна control plane, строгий sync-режим переводит sync-роль на живую реплику, и подтверждённые строки не теряются (`lost_total = 0`); если живых реплик не осталось, запись стоит до возврата зоны. Отказ зоны с мастером стенд не покрывает: API server уходит вместе с зоной, и автоматического повышения не будет ни у одного варианта. Сетевой `zone-partition` — отдельный сценарий и отказом зоны не считается. У Patroni-вариантов репликационные слоты удерживают WAL, пока реплика отсутствует. Подробности — в [docs/failover.md](docs/failover.md#отказ-пода-узла-и-зоны).

#### Плановое обслуживание: drain узла

Проверяю, как операторы ведут себя при `kubectl drain` и что защищает PDB. Тест `run.py drain` реально вытесняет поды с каждого узла.

**Вывод:** у CloudNativePG и Zalando PDB лидера запрещает вытеснение (`disruptionsAllowed: 0`), поэтому `drain` узла с primary встаёт и требует предварительного switchover; у Percona (`minAvailable: 1` на три пода) и StackGres (`maxUnavailable: 1` отдельным манифестом) eviction разрешён и лидера переключает Patroni. У пулеров бюджет `maxUnavailable: 1` во всех четырёх вариантах. PDB ограничивает только добровольное вытеснение и не участвует в отказе зоны. Подробности — в [docs/failover.md](docs/failover.md#результаты-прогона).

### Деградация сети и отставание реплик

Между primary и репликами добавляю задержку (`run.py lag-failover --delay 300ms`, `NetworkChaos` `delay`), отдельно проверяю сетевую изоляцию подов зоны.

**Вывод:** при задержке 300 мс у `cnpg` максимальный `replay_lag` 0,98 с, окно записи 51,3 с, восстановление 127,1 с, потерь 0; у `zalando` максимум 1,22 с, окно записи 25,0 с, восстановление 48,1 с, 41 ошибка `read_only`, потерь 0. Порог Patroni `maximum_lag_on_failover` (1 MiB) за 60 с задержки не превышен — чтобы воспроизвести отказ повышения, нужен больший лаг или потери пакетов. При `zone-partition` запись восстанавливается после снятия правил, двух primary нет. Подробности — в [docs/failover.md](docs/failover.md#деградация-сети-и-отставание-реплик).

### Длительный soak

Серия отказов нужна, чтобы проверить накопление проблем: `run.py soak` удаляет primary каждые `--kill-interval` и считает распределение времени восстановления, `Pending`-поды, рестарты и потери по ledger'у.

**Вывод:** на проверочном прогоне `cnpg --duration 240s --kill-interval 60s` — две смены лидера, первая запись p50 51,3 с / max 60,4 с, готовность p50 135,4 с / max 180,4 с, WAL 800 MB, потерь 0, после последнего цикла `Pending` пуст. Для вывода о накоплении проблем нужен прогон на 30–60 минут. Без WAL-архива длинный soak у CloudNativePG и Zalando может остаться с нездоровой репликой после `pg_rewind` — нужен бэкап/WAL-архив или пересоздание PVC реплики. Подробности — в [docs/failover.md](docs/failover.md#длительный-soak).

### Режим пулера: session и transaction

Проверяю, не становится ли пулер узким местом и что меняет `transaction`. Базовый прогон идёт в `session`; флаг `--pool-mode` патчит CR, перезапускает пулер и сравнивает TPS, задержки и число серверных соединений (`run.py load --load-profile business`).

**Вывод:** пропускной способности пулер не добавляет: на БД 100 ГиБ одиночные INSERT через pgBouncer дали меньше TPS, чем прямой сервис, — −17,3 % у CloudNativePG, −11,1 % у Zalando и −8,7 % у Percona; у StackGres отдельного пути нет, PgBouncer у него sidecar. В режиме `session` пул обязан покрывать всех клиентов — 90 серверных соединений на под (270 у StackGres); в `transaction` бизнес-транзакции дают практически тот же TPS (от −7,0 % у StackGres на сервисе до +0,7 % у Zalando через пулер), а пул 30–40 серверных соединений на под обслуживает 240 клиентов (при 20 TPS падает на 24–45 %). У `transaction` есть цена: состояние остаётся на серверном соединении (`server_reset_query_always = 0`), и следующий клиент видит временную таблицу, курсор `WITH HOLD`, подготовленный запрос и `LISTEN`-канал. Отдельно видно окно восстановления Percona: с `server_login_retry: "1"` запись через пулер всё равно восстанавливается позже прямого сервиса, пока upstream не заменит ретрай на `RECONNECT` по колбэку Patroni. Подробности — в [docs/benchmarks.md](docs/benchmarks.md#бизнес-транзакции-в-session-и-transaction) и [docs/failover.md](docs/failover.md#режим-пулера-session-и-transaction).

### Две копии в разных namespace

Две одинаковые копии стенда в `postgresql-lab-a` и `postgresql-lab-b` не должны мешать друг другу. Сценарий `run.py coexistence` поднимает обе копии (42 пода данных и пулеров плюс 4 пода операторов, 480 ГиБ PVC) и проверяет совместную работу и изоляцию.

**Вывод:** копии `a` и `b` изолированы по данным, метрикам и нагрузке; `load` на копии `a` дополнительно проверяет, что копия `b` не получает трафик. Описание сценариев и флагов — в [e2e/README.md](e2e/README.md).

### Пропускная способность и задержка

На одинаковом профиле измеряю, какой оператор быстрее и где упирается стенд: `run.py load` запускает `pgbench` с постоянными соединениями с пяти генераторов (240 клиентов, payload 4096 Б) по путям `service` и `pgbouncer`. Каждый вариант проверяется отдельно, иначе варианты делят процессор и искажают сравнение. Лимит контейнера PostgreSQL — 3 CPU / 4 ГиБ, PgBouncer — 1 CPU / 512 МиБ; выровнены только `shared_buffers = 1GB` и `max_connections = 400`, а настройки WAL и checkpoint остаются операторскими. Общий расклад ресурсов — в [docs/stand.md](docs/stand.md#ресурсы-и-раскладка).

Начиная с issue #162 замеры идут на заполненной БД 100 ГиБ по 60 секунд: после заливки на 110-гигабайтном PVC остаётся 4,9–7 ГиБ, и 600-секундный поток INSERT туда не помещается. Старые 600-секундные цифры на пустой БД (7 823,8–9 152,7 TPS) оставлены в [docs/benchmarks.md](docs/benchmarks.md#замеры-до-issue-162-декабрь-2026-без-фиксации-размера-бд) как исторический раздел и с новыми не смешиваются.

| Вариант | TPS `service` | TPS `pgbouncer` |
|---|---|---|
| `cnpg` | 13 069,1 | 10 806,0 |
| `zalando` | 10 383,9 | 9 226,1 |
| `percona` | 9 601,0 | 8 763,2 |
| `stackgres` | 11 265,1 | sidecar, тот же путь |

**Вывод:** на прямом пути к primary на БД 100 ГиБ TPS 9 601,0–13 069,1 — быстрее всех CloudNativePG, затем StackGres, Zalando и Percona; разница отражает не только движок: у всех четырёх включена строгая синхронная репликация, а настройки WAL и checkpoint операторы задают сами. Узкое место — процессор пода с primary (89 % лимита у CloudNativePG, 73 % у Zalando, 60 % у Percona, 53 % у StackGres), а не пулер и не генераторы (`client_side_limited = False`). p99.9 — 66–97 мс на прямом пути и 87–101 мс через пулер, максимальный лаг воспроизведения 0,014–0,037 с, максимальные соединения 241–257. Все прогоны завершаются с нулём failed-транзакций. Подробности, лаг реплик, бизнес-транзакции, `default_pool_size` и отказ primary через пулер — в [docs/benchmarks.md](docs/benchmarks.md).

### Бэкапы, PITR и расширение PVC

Полный цикл бэкапа в S3-совместимый [Yandex Object Storage](https://yandex.cloud/ru/docs/storage/): базовый бэкап, изменение данных, PITR-восстановление в клон и проверка контрольной строки. У каждого оператора свой штатный инструмент: CNPG-I плагин Barman Cloud (или WAL-G) у CloudNativePG, WAL-G у Zalando, pgBackRest у Percona, WAL-G через `SGObjectStorage` у StackGres. Отдельно проверены заполнение БД ~50 и ~100 ГиБ, бэкап, PITR, готовность реплики клона, RPO под нагрузкой и расширение PVC.

**Вывод:** расширение PVC проходит онлайн без потери данных и обрыва записи (`probe_failures = 0`). На 50 ГиБ: 57,7–113,8 с у CloudNativePG, Zalando и StackGres и 350,2 с со сменой primary у Percona; на 100 ГиБ (PVC 20 → 110 ГиБ) — 51,6–117,3 с без перезапусков, смены primary и неудачных проб. На БД ~50,1 ГиБ полный бэкап занимает 20–26 мин (у Percona и StackGres повторный бэкап в тот же префикс инкрементальный, +0,002 ГиБ), восстановление primary по PITR — 21–24 мин, готовность реплики клона — 43–62 мин суммарно (22–38 мин после масштабирования). На БД 100,1 ГиБ бэкап занимает 31,5–46,3 мин (1,5–1,8× к 50 ГиБ), объём в S3 — 1,79–5,70 ГиБ, архивация WAL — 3,4–3,9 с на 16-МБ сегмент (~4,3–5,0 МБ/с), primary клона готов через 29,9–36,8 мин, реплика клона — через 64,8–94,1 мин суммарно; перезапусков контейнеров и ошибок мониторинга нет. При отказе primary под нагрузкой на 50 ГиБ `lost_total = 0` (у Percona 7 записей попали в `in_doubt`, но фактически сохранились), на 100 ГиБ — `lost_total = 0` и `in_doubt_total = 0` у всех четырёх. Ограничения: расширение PVC необратимо, 12 дисков по 80 ГиБ (50 ГиБ) или 110 ГиБ (100 ГиБ) занимают почти всю квоту зоны и требуют последовательного клонирования; после удаления PVC клона CSI-драйвер может ненадолго оставить unattached-диски, которые надо удалять до следующего прогона. Подробности, таблицы и ограничения — в [docs/backups.md](docs/backups.md).

## Сводка по операторам

| Вариант | PG в стенде | TPS на 100 ГиБ (`service` / `pgbouncer`) | Отказ primary через `transaction`-пулер: запись / recovery, с | Бэкап / primary клона (50 ГиБ), с | Бэкап / primary клона (100 ГиБ), с | Ключевая особенность в K8s |
|---|---|---|---|---|---|---|
| `cnpg` | 18.7 | 13 069,1 / 10 806,0 | 48,4 / 61,4, 0 потерь | 1 549,7 / 1 269,4 | 2 779,9 / 1 838,9 | без Patroni, `ALTER SYSTEM` запрещён, отдельный `Pooler` CR + PDB манифестом |
| `zalando` | 18.3 | 10 383,9 / 9 226,1 | 19,1 / 24,4, 0 потерь | 1 296,3 / 1 233,3 | 1 951,1 / 1 791,7 | Patroni + Spilo; нет spread ([#3273](https://github.com/zalando/postgres-operator/issues/3273)) и PDB ([#3274](https://github.com/zalando/postgres-operator/issues/3274)) у пулера |
| `percona` | 18.7.1 | 9 601,0 / 8 763,2 | 4,0 / 20,6, 0 потерь | 1 224,6 / 1 467,1 | 1 889,6 / 2 206,9 | инкрементальный pgBackRest; нужен `server_login_retry: "1"` ([#1850](https://github.com/percona/percona-postgresql-operator/issues/1850)) |
| `stackgres` | 18.7 | 11 265,1 (sidecar) | 9,1 / 19,4, 0 потерь | 1 259,9 / 1 279,5 | 1 894,2 / 1 856,1 | sidecar PgBouncer через Envoy; PVC удаляются вместе с CR |

«Бэкап» — время снятия базового бэкапа, «primary клона» — готовность после PITR. На 50 ГиБ реплика клона становится готова за 43–62 минуты суммарно, на 100 ГиБ — за 65–94 минуты. Подробности — в [сценарии pool-mode](docs/benchmarks.md#бизнес-транзакции-в-session-и-transaction) и [таблицах бэкапа](docs/backups.md#прогон-на-бд-100-гиб).

## Ограничения стенда

Стенд не проверяет потерю региона и самого диска: переключение на бэкап в другом регионе и восстановление после отказа диска в живом сценарии не выполнялись. Также не проверяются отказ зоны с control plane и длительная деградация на многочасовом профиле. RPO при отказе железа зоны измеряется в составе `zone-outage` при остановке ВМ зоны. Отказ сети зоны (`zone-partition`) — это проверка потери связи primary с репликами, а не отказ зоны. Подробности — в [docs/limitations.md](docs/limitations.md) и [docs/failover.md](docs/failover.md#отказ-пода-узла-и-зоны).

## Какие проекты не тестируются и почему

Какие проекты не вошли в стенд и почему — в [docs/untested.md](docs/untested.md).

## Удаление

Порядок удаления вариантов, операторов, namespace и стенда, а также очистка оставшихся ресурсов — в [docs/uninstall.md](docs/uninstall.md).

## Заключение

Все четыре варианта переживают отказ primary, узла и зоны, пока доступен control plane, и не теряют подтверждённые записи (`lost_total = 0`, окно двух primary нулевое). Поэтому выбирать между ними нужно по эксплуатационной цене, а не по сохранности данных. Для приложений с временными таблицами, `SET` на сессию и advisory locks оставляйте режим `session` и пул по числу клиентов; `transaction` подходит stateless-нагрузке.

**Мой выбор по умолчанию — [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg).** В нём актуальный PostgreSQL 18.7, нативный контроллер без Patroni, отдельный CR пулера и строгий запрет `ALTER SYSTEM`. Это самый понятный вариант для типовой установки: кластером, пулером и PDB управляют через отдельные манифесты, а минорные версии PostgreSQL обновляются предсказуемо. Остальные варианты не стали основным выбором по конкретным причинам:

- **[Zalando](https://github.com/zalando/postgres-operator) — быстрее, но отстаёт по версии PostgreSQL.** У него самый высокий TPS и самое быстрое переключение через пулер (8,5 с), но Spilo собран с PostgreSQL 18.3, а не 18.7. Пулер не получает зональный spread от оператора, а его PDB нужно создавать вручную. Вариант оправдан там, где Patroni/Spilo уже эксплуатируются и скорость переключения важнее отставания образа.
- **[Percona](https://github.com/percona/percona-postgresql-operator) — сильные бэкапы, но более тяжёлая эксплуатация.** pgBackRest даёт инкрементальные бэкапы, а PDB пулера создаёт оператор. Но для приемлемого окна восстановления через пулер нужен `server_login_retry: "1"`; на БД 50 ГиБ возврат кластера к healthy занял 172,2 с — дольше остальных. Выбирать его стоит ради инкрементальных бэкапов pgBackRest и при готовности учесть эти особенности.
- **[StackGres](https://github.com/ongres/stackgres) — единый под, но пулер связан с подом базы.** У PgBouncer нет отдельных подов: его ресурсы и жизненный цикл связаны с подом PostgreSQL. Возврат записи через `transaction`-пулер занял 32,5 с — дольше Zalando и Percona. Вариант подходит тем, кому удобна такая модель и явно заданный жизненный цикл PVC.

Цена выбора CloudNativePG тоже есть: возврат записи через `transaction`-пулер занял 40,7 с — дольше, чем у остальных, а `drain` узла с primary требует предварительного switchover. Без WAL-архива длинный soak может оставить нездоровную реплику после `pg_rewind`, поэтому для длительной эксплуатации нужен бэкап/WAL-архив или заранее заданная процедура пересоздания PVC. Бэкап, PITR и восстановление клона на БД 50 ГиБ занимают 20–62 мин, на 100 ГиБ — 31–94 мин; расширение PVC необратимо и упирается в квоту зоны.

Нагрузочный вывод выбора не меняет: пулер не добавляет пропускной способности, а TPS 9 601,0–13 069,1 на БД 100 ГиБ определяется прежде всего оператором, настройками WAL/checkpoint и топологией. Узкое место — процессор primary, а не PgBouncer. Стенд не проверяет потерю региона и самого диска, отказ зоны с control plane и длительную многочасовую деградацию — для них нужны отдельные бэкапы и профили.
