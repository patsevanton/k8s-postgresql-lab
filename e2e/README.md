# E2E-прогон стенда

Скрипты прогоняют один и тот же сценарий по всем четырём вариантам из
корневого README: установка, функциональные проверки, PDB и `drain`, отказ
primary, подсчёт потерь подтверждённых записей и бэкап в Object Storage с
восстановлением в новый кластер. Зависимостей кроме `kubectl`, `helm` и `yc`
(последний нужен для подсчёта объектов в S3 в сценарии `backup`) нет — только
стандартная библиотека Python 3.11+.

Стенд должен быть поднят заранее (`terraform apply` и `kubectl` с доступом к
кластеру). Имя кластера по умолчанию `postgres-lab-e2e`, namespace копии
`a` — `postgresql-lab-a`, копии `b` — `postgresql-lab-b`.

## Запуск

```bash
cd e2e
python3 run.py install          # операторы и CR копии a
python3 run.py coexistence      # две копии каждого варианта в двух namespace
python3 run.py collect          # версии, запись/чтение, сервис, PDB
python3 run.py drain            # реально вытеснить поды с каждого узла
python3 run.py failover         # удалить primary и замерить окно записи
python3 run.py sync-failover    # удалить sync-реплику и проверить переезд
python3 run.py sync-commit      # показать обход sync через synchronous_commit
python3 run.py rpo              # писать под нагрузкой и посчитать потери
python3 run.py lag-failover --variants cnpg --delay 300ms
                                # задержка сети, отставание реплик и отказ
python3 run.py soak --variants cnpg --duration 30m --kill-interval 90s
                                # серия отказов primary под записью
python3 run.py zone-outage --zone ru-central1-a --variants cnpg
                                # остановить узлы зоны и вернуть в строй
python3 run.py node-failure --variants cnpg
                                # остановить один узел с primary (issue #164)
python3 run.py node-failure --variants cnpg --zone ru-central1-a
                                # то же для узла выбранной зоны; --node <имя>
python3 run.py recover          # вернуть узел/зону после прерванного прогона
python3 run.py load --variants cnpg  # TPS, p50/p95/p99, лаг
python3 run.py load --variants cnpg --pool-mode transaction
                                # то же в transaction-режиме пулера
python3 run.py load --variants cnpg --pool-mode transaction \
  --load-profile business --pooler-pool-size 30
                                # бизнес-транзакции BEGIN/COMMIT и пул 30
python3 run.py pool-mode --variants cnpg --pool-mode transaction
                                # что ломает transaction: SET, temp, locks
python3 run.py pvc-expand --variants cnpg --size 22Gi
                                # расширение PVC с данными (необратимо)
python3 run.py pvc-expand --variants cnpg --size 80Gi
                                # диск под 50 ГиБ данных (issue #123)
python3 run.py data-prep --variants cnpg --target-gib 50
                                # детерминированные 50 ГиБ в e2e.dataset
python3 run.py data-prep --variants cnpg --target-gib 100
                                # 100 ГиБ для сценариев issue #157
python3 run.py backup --variants cnpg  # бэкап в S3 и восстановление
python3 run.py backup --variants cnpg --restore-size 80Gi
                                # восстановление клона на диск 80 ГиБ
python3 run.py backup --variants cnpg --cnpg-plugin walg
python3 run.py all              # install + collect + failover + sync-failover
```

Перед любым действием `run.py` проверяет, что `kubectl config
current-context` заканчивается на `-e2e` и что стенд принадлежит `E2E_CLUSTER_NAME`;
без этого команда не запускается. Исключение — `recover`: он тоже требует
наш стенд и `-e2e`.

Перед сценариями (кроме `install`, `data-prep` и `pvc-expand`) `run.py`
проверяет предусловие наполненной БД (issue #162): в базе должна быть таблица
`e2e.dataset` с ненулевым числом строк, а `pg_database_size` — не меньше
`0,95 × --target-gib` (по умолчанию 50 ГиБ, для #157 — 100 ГиБ; переменная
`E2E_TARGET_GIB`). Фактический размер БД измеряется до сценария и попадает
в метрики каждого сценария как `database_size_gib` вместе с `threads_configured`,
`payload_bytes` и `target_gib`. Если предусловие не выполнено, вариант
получает сценарий `dataset` со статусом `fail` с подсказкой запустить
`data-prep`, а остальные сценарии для него не выполняются. Отключить проверку
можно только явно через `E2E_DATASET_CHECK=0` — для экспериментов на пустой БД.

Необратимые сценарии `backup`, `pvc-expand` и `data-prep` отказываются
работать более чем с одним вариантом или копией без явного `--allow-multi`.

Копия стенда выбирается флагом `--copy a` (по умолчанию) или `--copy b`;
`--copy a,b` прогоняет команду по обеим копиям. Namespace копии —
`<E2E_NAMESPACE>-<copy>`, то есть `postgresql-lab-a` и `postgresql-lab-b`.
Команда `coexistence` игнорирует `--copy`: она ставит один релиз каждого
оператора и по два одинаковых CR в namespace `a` и `b`, а затем проверяет
непересечение подов по полному имени `namespace/pod` (одинаковые имена вроде
`cnpg-1` — разные объекты, это проверяется по UID), раскладку 1/1/1 по зонам
и узлам в каждой копии, изоляцию маркерной записи и то, что отказ primary
копии `a` не трогает primary и запись копии `b`.

`rpo`, `load`, `drain`, `zone-outage`, `node-failure` и `backup` в `all` не
входят: `rpo` и `load` меняют данные и длятся минуты на вариант, `drain`
реально вытесняет поды и оставляет узел в восстановлении, `zone-outage`
останавливает ВМ целой зоны, `node-failure` останавливает ВМ узла и может
вернуть его, а `backup` требует бакет и ключи `pg-backup-s3` и создаёт клон
в хранилище. `load` и `backup` лучше запускать по одному варианту: четыре
варианта на одном стенде делят процессор, и сравнение TPS получается
нечестным.

`soak` дольше 10 минут отказывается стартовать без настроенного WAL-архива:
у CloudNativePG нужен WAL-архивирующий плагин, у остальных — `archive_mode = on`
и рабочий `archive_command`/`archive_library` (пустышка `/bin/true` не считается).
Без архива после серии убийств primary `pg_rewind` может застрять, как описано в
`docs/failover.md`.

Для `backup` сначала создайте ConfigMap и Secret `pg-backup-s3` из примеров
`operators/backup/` (бакет и ключи — из `terraform output`). Без них
сценарий не запускается и пишет об этом в отчёт. Плагин CloudNativePG
выбирается флагом `--cnpg-plugin barman|walg` или переменной
`E2E_CNPG_PLUGIN`: Barman Cloud и WAL-G одновременно на одном кластере не
живут. Оба плагина и cert-manager сценарий ставит сам, если их CRD в
кластере нет. Исходный `spec` кластера восстанавливается в `finally`.

Нагрузку создают несколько подов-генераторов — по одному на каждый узел без
primary, чтобы клиент не делил CPU с PostgreSQL. Профиль идёт по двум путям:
`service` напрямую в сервис primary и `pgbouncer` через пулер; у StackGres оба
пути совпадают, поэтому второй пропускается.

Переменные окружения:

| Переменная | По умолчанию | Что задаёт |
|---|---|---|
| `E2E_CLUSTER_NAME` | `postgres-lab-e2e` | имя кластера в отчёте и проверке «стенд наш» |
| `E2E_NAMESPACE` | `postgresql-lab` | база namespace; копия добавляет суффикс `-a` или `-b` |
| `E2E_COPY` | `a` | копия стенда по умолчанию (`--copy` перекрывает) |
| `E2E_RUN_ID` | время запуска | подкаталог отчёта в `artifacts/` |
| `E2E_VARIANTS` | все четыре | список вариантов через запятую |
| `E2E_WARMUP_SECONDS` | `15` | прогрев писателя до отказа в `rpo` |
| `E2E_WRITE_SECONDS` | `180` | длительность записи в `rpo` |
| `E2E_THREADS` | `16` | постоянных соединений в `rpo` |
| `E2E_PAYLOAD_BYTES` | `1024` | размер строки в `rpo` |
| `E2E_LOAD_CLIENTS` | `48` | клиентов pgbench на один генератор `load` |
| `E2E_LOAD_JOBS` | `12` | потоков pgbench на один генератор `load` |
| `E2E_LOAD_SECONDS` | `600` | длительность `load` |
| `E2E_LOAD_PAYLOAD_BYTES` | `4096` | размер строки в `load` |
| `E2E_RESTORE_SIZE` | `10Gi` | размер PVC восстановленного клона в `backup` |
| `E2E_DATA_PREP_RESUME` | пусто | `1` — продолжать прерванный `data-prep` с `max(id) + 1`, если таблица уже есть и строки идут без пропусков |
| `E2E_LOAD_PROFILE` | `single` | профиль нагрузки: `single` (один INSERT) или `business` (явная транзакция `BEGIN`/`COMMIT` с чтением счёта, изменением баланса и записью в журнал) |
| `E2E_LOAD_PROTOCOL` | пусто | протокол pgbench: `simple`, `extended` или `prepared`; пусто — `prepared` для `single` и `extended` для `business` |
| `E2E_POOLER_POOL_SIZE` | `0` | `default_pool_size` на под пулера для `load`; `0` — значение из манифеста |
| `E2E_LOAD_GENERATORS` | `0` | число подов-генераторов; `0` — по одному на узел без primary |
| `E2E_LOAD_PATHS` | `service,pgbouncer` | пути нагрузки: сервис primary и пулер |
| `E2E_POOL_MODE` | `session` | режим пулера для `load` и `pool-mode`: `session` или `transaction` |
| `E2E_LAG_DELAY` | `300ms` | задержка `NetworkChaos` в `lag-failover` |
| `E2E_LAG_SECONDS` | `60` | сколько держать задержку до отказа primary |
| `E2E_SOAK_DURATION` | `1800` | длительность `soak`, секунды |
| `E2E_SOAK_KILL_INTERVAL` | `90` | интервал удаления primary в `soak`, секунды |
| `E2E_DRAIN_TIMEOUT` | `120` | таймаут одного `kubectl drain`, секунды |
| `E2E_ZONE_OUTAGE_SECONDS` | `180` | сколько зона остаётся выключенной в `zone-outage`, секунды |
| `E2E_ZONE_OUTAGE_STATE` | `/tmp/k8s-postgresql-lab-zone-outage.state` | файл состояния `zone-outage` для `recover` после прерванного прогона |
| `E2E_NODE_FAILURE_SECONDS` | `180` | сколько ВМ узла удерживается остановленной в `node-failure`, секунды |
| `E2E_NODE_FAILURE_STATE` | `/tmp/k8s-postgresql-lab-node-failure.state` | файл состояния `node-failure` для `recover` после прерванного прогона |
| `E2E_TARGET_GIB` | `50` | целевой объём `e2e.dataset` в ГиБ: предопределяет проверку БД и `data-prep` (для #157 — `100`); `--target-gib` перекрывает |
| `E2E_DATASET_CHECK` | `1` | проверять предусловие наполненной БД перед сценариями; `0` — отключить явно |
| `E2E_BACKUP_TIMEOUT` | `1800` | ожидание базового бэкапа и WAL-архивации, секунды |
| `E2E_RESTORE_TIMEOUT` | `1800` | ожидание восстановленного кластера, секунды |
| `E2E_RECOVERY_TIMEOUT` | `300` | ожидание готовности кластера после отказа и расширения PVC, секунды |
| `E2E_CNPG_PLUGIN` | `barman` | плагин бэкапов CloudNativePG: `barman` или `walg` |
| `KUBECONFIG` | из окружения | kubeconfig |

Для нагрузочного профиля нужен запас по диску: 1 ГиБ на диске заполняется за
минуты. В манифестах стенда PVC — 20 ГиБ, `shared_buffers` — 1 ГБ,
`max_connections` — 400; этого хватает на 240 клиентов pgbench (пять
генераторов по 48) и sustained-нагрузку в течение всего прогона. Если стенд
уже создан с PVC 20 ГиБ, размер меняют в CR оператора или сценарием
`python3 run.py pvc-expand --variants <вариант> --size 22Gi`: `yc-network-ssd`
поддерживает `allowVolumeExpansion`, и CSI-драйвер расширяет уже созданный
зональный диск. Размер меняют в CR варианта (или в его манифесте с последующим
`kubectl apply`): оператор передаёт новую заявку в PVC, и CSI расширяет
существующий диск. `helm upgrade` оператора сам PVC не расширяет; PVC нельзя
уменьшить обратно, а сценарий не входит в `all`.

## Что проверяется

- `functional` — `SHOW server_version`, прямое подключение к поду и запись
  через сервис primary и через pgBouncer, а также что у кластера ровно одна
  sync-реплика и она в другой зоне, чем primary.
- `pdb` — PDB всех вариантов в namespace.
- `coexistence` — два одинаковых набора CR в `postgresql-lab-a` и
  `postgresql-lab-b` при одном релизе оператора. Проверяет, что поды копий
  не пересекаются по полному имени `namespace/pod` (по три пода в каждой;
  совпавшие имена вроде `cnpg-1` различаются по UID), каждая копия лежит в
  трёх зонах и на трёх разных узлах, маркерная запись копии `a` не видна в
  `b`, а отказ primary копии `a` не меняет primary `b` и не рвёт запись в
  неё. Общая посадка двух копий пишется в `shared_nodes`: на шести узлах
  совпадение hostname — ожидаемый факт, а не ошибка.
- `drain` — по каждому узлу выполняется настоящий `kubectl drain` (без
  `--dry-run`): видно, какие поды вытеснены, где вытеснение встало на PDB, а
  после каждого узла он возвращается через `uncordon` и ожидается готовность
  кластеров.
- `failover` — под primary удаляется без grace-периода, замеряется время до
  первой успешной записи через сервис primary и через pgBouncer каждого
  варианта.
- `sync-failover` — удаляется под текущей sync-реплики; параллельно с
  ожиданием смены sync замеряется время до первой успешной записи через
  сервис, а после возврата пода проверяется, что кластер снова сошёлся к
  одной sync-реплике в другой зоне, чем primary. Обязательные инварианты —
  запись возобновилась, sync снова ровно одна и она в другой зоне, чем
  primary. Личность sync-пода после возврата не проверяется: смена sync на
  выжившую реплику пишется как наблюдаемый факт (`sync_moved_observed`).
- `sync-commit` — подменяет `synchronous_standby_names` именем несуществующей
  реплики и показывает, что сессия с `SET synchronous_commit = local`
  коммитит, а сессия с дефолтным `on` висит в `wait_event = SyncRep`.
  Настройка снимается через `ALTER SYSTEM RESET`, чтобы не оставлять строку
  в `postgresql.auto.conf` поверх `postgresql.conf` Patroni; у CloudNativePG
  `ALTER SYSTEM` запрещён, и сценарий проверяет только то, что сессия
  принимает `local`.
- `rpo` — под-клиент держит постоянное соединение на поток, пишет
  подтверждённые строки через сервис, primary удаляется, после восстановления
  считается разница между подтверждённым и фактически записанным `seq`.
  Отдельно считается `in_doubt_total`: записи, на которые клиент получил
  ошибку, но строка всё-таки оказалась в таблице. Потеря хотя бы одной
  подтверждённой строки валит сценарий: `lost_total` должен быть нулевым.
  Таблица после отказа читается через сервис primary с повторами — сразу
  после failover прямой `kubectl exec` в под из `status.currentPrimary` падает
  на поде, которого уже нет. Если выборка так и не удалась, причина попадает
  в отчёт как `present_error`, а сценарий падает инвариантом `present_read`,
  а не выдаёт выдуманную потерю. Каждая подтверждённая строка несёт
  `inet_server_addr()`, `pg_postmaster_start_time()` и timeline, поэтому в
  отчёт попадают `overlap_seconds` и `acked_on_old_after_promotion` — окно,
  в котором старый primary ещё подтверждал записи после повышения нового.
  На БД 50 ГиБ (issue #123) подтверждённые строки не потеряны у всех
  четырёх (`lost_total = 0`): первая запись через сервис прошла за 17,0–35,0 с,
  кластер стал healthy за 28,3–172,2 с (у Percona дольше всех и 7 записей
  `in_doubt`), окно двух primary нулевое.
  На БД 100 ГиБ (issue #162): `database_size_gib` 100,08–100,10 ГиБ,
  подтверждено 67 383–76 936 строк, `lost_total = 0` и `in_doubt_total = 0`
  у всех четырёх; первая запись через сервис 4,2–34,4 с, healthy 22,0–60,1 с,
  окно двух primary нулевое.
- `lag-failover` — ставит `NetworkChaos` `delay` между primary и репликами,
  пишет под нагрузкой, снимает `write_lag`/`flush_lag`/`replay_lag`, затем
  удаляет primary. Метрики: `max_lag`, `failover_attempted`,
  `write_window_s`, `recovery_s` и потери подтверждённых строк. Нужен Chaos
  Mesh; без CRD `NetworkChaos` сценарий пишет `skip`, а если эксперимент не
  перешёл в `AllInjected`, сценарий падает, а не отчитывается о `pass`. Это не `zone-outage`
  (узлы живы) и не `primary-partition` (задержка в обе стороны, а не
  строгая изоляция).
- `soak` — непрерывная запись и удаление primary каждые `--kill-interval`
  в течение `--duration`. На каждом цикле фиксируются время до первого
  COMMIT и до готовности, смена лидера, ошибки клиентов, `Pending` поды,
  рестарты контейнеров и размер WAL; итог — p50/p95/max и список аномалий.
  Два primary проверяются по ledger'у идентичностей сервера, а не по ролям
  в один момент. Инварианты `all_kills_recovered` и `final_healthy` требуют,
  чтобы каждый цикл дождался готовности, а кластер был здоров после
  последнего цикла. Без WAL-архива после серии убийств `pg_rewind` может
  застрять без нужного WAL: у CloudNativePG под остаётся в `Init`/`NotReady`,
  у Zalando (`archive_command = /bin/true`) реплика висит в `starting` с
  `backup_label` на удалённый сегмент старого timeline. Под/реплика
  восстанавливается после удаления её PVC и повторного клонирования с primary.
- `pool-mode` — патчит CR пулера в `session`/`transaction`, перезапускает
  поды и прогоняет пробы двумя соединениями через один под пулера: setup
  создаёт `SET` на сессию, временную таблицу, advisory lock, курсор
  `WITH HOLD`, prepared statement или `LISTEN`, check смотрит, увидел ли
  состояние следующий клиент. В `session` серверное соединение закрывается
  вместе с клиентским, поэтому состояние не переходит; в `transaction` оно
  возвращается в пул и может достаться чужому клиенту (`leaked_between_clients`).
  В `transaction` дополнительно удаляет primary под записью через пулер и
  пишет `first_write_s`, `recovery_s` и ошибки клиента по классам.
  Живой прогон на БД 100 ГиБ (issue #162, `database_size_gib` 100,47–101,17):
  в `transaction` у всех четырёх утекают временная таблица, курсор
  `WITH HOLD`, prepared statement и `LISTEN`, а `application_name` — нет;
  `pool_failover` прошёл у всех четырёх без потерь (`lost_total = 0`,
  `in_doubt_total = 0`), `first_write_s` 4,0–48,4 с, `recovery_s` 19,4–61,4 с.
- `zone-outage` — останавливает ВМ узлов выбранной зоны (`yc compute
  instance stop`, `auto_repair` на время сценария выключается), пишет через
  сервис и возвращает зону в строй. Preflight требует, чтобы primary и
  sync-реплика были в разных зонах; если sync оказался в отказывающей зоне,
  primary переизберёт его среди живых кандидатов, запись встанет на время
  выборов, а RPO останется нулевым — это видно в метрике
  `sync_in_failing_zone`. Мастер в отказывающей зоне сценарий не покрывает;
  если зону мастера определить не удалось, сценарий тоже отказывает
  (fail-closed). До остановки ВМ пишется файл состояния (`E2E_ZONE_OUTAGE_STATE`),
  по нему `run.py recover` возвращает узлы и `auto_repair` после прерванного
  прогона.
  Managed Kubernetes сам поднимает остановленные ВМ узловой группы, поэтому
  сценарий проверяет статус и останавливает их повторно, пока не истечёт
  окно (`platform_restarts`). Это делается и на ожидании `STOPPED`: если
  платформа подняла ВМ раньше, чем сценарий увидел остановку, он повторяет
  `stop`, а не падает по таймауту. Считаются окно без записи, новый primary,
  `Pending` у подов с зональными PVC, RPO по ledger'у и время до готовности
  кластера после возврата. PVC не удаляются: если под вернулся без ручного
  вмешательства, инвариант `pods_not_pending` проходит.
- `node-failure` (алиас `node-stop`) — отказ одного узла через `yc compute
  instance stop`: выбирает узел с primary варианта (или `--node`/`--zone`),
  пишет файл состояния до остановки и в `finally` возвращает ВМ, даже при
  ошибке или `Ctrl-C`; сценарий не входит в `all`. ВМ удерживается
  выключенной окно `E2E_NODE_FAILURE_SECONDS`; если platform Managed
  Kubernetes поднимает её сама, это пишется как `platform_restarts` и
  `t_vm_return_s`, а ВМ останавливается снова. Метрики: `t_nodes_stopped_s`
  (до `STOPPED`), `t_not_ready_s`, `t_unknown_s`, `t_ready_s` и
  `t_ready_after_return_s` (узел `Ready`), `t_pods_ready_s` /
  `t_pods_ready_from_stop_s`, `t_healthy_s` / `t_healthy_from_stop_s`;
  переезд подов (`pods_moved`, `pods_moved_within_zone`), события
  `multi_attach_events`, смена primary (`new_primary`, `primary_changed`),
  sync-реплики (`sync_before`/`sync_after`) и кворум, `pending_during` /
  `pending_after`, RPO по ledger'у (`rpo`), ручная чистка
  `ContainerStatusUnknown`-подов и зависших taint-ов (`manual_cleanup`).
  `run.py recover` читает файл `E2E_NODE_FAILURE_STATE` и поднимает ВМ, если
  прогон был прерван.
  Живой прогон на БД 100 ГиБ (issue #164) прошёл у всех четырёх: `STOPPED`
  35,7–44,9 с, `NotReady` 9,6–10,6 с, `Unknown` 76,9–81,9 с, primary
  сменился у всех; у `percona`, `stackgres` и `zalando` под с PVC переехал
  на второй узел той же зоны (по одному `Multi-Attach`), у `cnpg` под
  `cnpg-1` остался `Pending` до возврата узла; потерь подтверждённых строк
  нет (`lost_total = 0`), ручная чистка не потребовалась. `platform_restarts`
  — 2/2/2/0 (`cnpg`/`zalando`/`percona`/`stackgres`); у Zalando повторный
  прогон с окном 300 с прошёл после того, как первый с окном 180 с не
  дождался готовности пода на узле без прогретого образа Spilo.
- `load` на БД 100 ГиБ (issue #162): 240 клиентов, payload 4096 байт,
  60 секунд (на 110-гигабайтном PVC после заливки остаётся 4,9–7 ГиБ,
  600-секундный поток туда не помещается). Одиночные INSERT через сервис:
  `cnpg` 13 069,1 TPS, `zalando` 10 383,9, `percona` 9 601,0,
  `stackgres` 11 265,1 (sidecar); через пулер: `cnpg` 10 806,0,
  `zalando` 9 226,1, `percona` 8 763,2. Бизнес-профиль в `session`:
  2 399,2–3 058,3 TPS на сервисе и 2 405,4–2 796,2 через пулер,
  в `transaction` — 2 410,4–2 843,9 на сервисе и 2 390,4–2 676,4
  через пулер; при `default_pool_size` 20/30/40 transaction TPS через
  пулер 1 723,7–2 544,3 / 2 137,5–2 370,8 / 2 322,4–2 544,3
  (StackGres sidecar 881,1 / 1 264,9 / 1 602,9). Все прогоны `pass`,
  `failed = 0`, `database_size_gib` 100,14–100,25, максимальный лаг
  реплики 0,014–0,125 с; старые 600-секундные замеры на пустой БД
  вынесены в исторический раздел `docs/benchmarks.md`.
- `load` с `--load-profile business` — то же для профиля бизнес-транзакций:
  pgbench-скрипт выполняет `BEGIN`, `SELECT` баланса, `UPDATE` счёта, `INSERT`
  в `e2e.business_ledger` и `COMMIT`; в `transaction`-режиме пулера все
  запросы одной транзакции идут через одно серверное соединение. В отчёт
  попадают `profile`, `pool_mode`, `pooler_pool_size`,
  `query_wait_timeout` и пик `max_server_connections`.
- `pvc-expand` — увеличивает PVC с данными PostgreSQL в CR каждого варианта
  (по умолчанию с 20 ГиБ до 22 ГиБ), проверяет `allowVolumeExpansion` у
  `yc-network-ssd`, статусы PVC и `FileSystemResizePending`, `df` внутри пода,
  перезапуски подов, сохранение primary/кворума и запись через сервис до и
  после. PVC нельзя уменьшить обратно, поэтому сценарий не входит в `all`.
  Под 50 ГиБ данных диск расширяют заранее до 80 ГиБ (тот же сценарий с
  `--size 80Gi` или через CR оператора). На живом стенде расширение с 20 до
  22 ГиБ прошло без перезапусков подов, смены primary и неудачных проб записи
  у всех четырёх вариантов: `cnpg` 79,2 с, `zalando` 57,3 с, `percona`
  59,0 с, `stackgres` 82,5 с; `df` вырос с 19,52 до 21,49 ГиБ, событий
  `FileSystemResizePending` после завершения не осталось. Расширение с 22 до
  80 ГиБ (issue #123) прошло у всех четырёх с `df` 78,57 ГиБ и нулём
  перезапусков и неудачных проб: `cnpg` 113,8 с, `zalando` 57,7 с,
  `stackgres` 84,3 с; у `percona` 350,2 с и сменился primary
  (`percona-instance1-t7ql-0` → `percona-instance1-2wkx-0`) при сохранённых
  данных и записи. После расширения 12 PVC занимают 960 ГиБ, поэтому
  restore-клоны с двумя дисками по 80 ГиБ запускаются последовательно.
  Расширение с 20 до 110 ГиБ (issue #157) прошло у всех четырёх без
  перезапусков, смены primary и неудачных проб записи: `cnpg` 110,5 с,
  `zalando` 51,6 с, `percona` 53,5 с, `stackgres` 117,3 с (`resize_s`);
  `df` вырос с 19,52 до 108,09 ГиБ. 12 дисков по 110 ГиБ занимают 1 320 ГиБ,
  поэтому restore-клоны с дисками по 115 ГиБ запускаются строго по одному.
- `data-prep` — наполняет `e2e.dataset` детерминированными строками до
  `--target-gib` (по умолчанию 50 ГиБ): `id bigint primary key` и
  `payload text STORAGE EXTERNAL` из `repeat(md5(id::text), 250)` (8000 байт
  на строку). Вставка идёт батчами по 32 768 строк на primary, затем
  `ANALYZE` и `CHECKPOINT`. Чтобы 50 ГиБ на сетевом SSD не наполнялись часами,
  таблица создаётся с `autovacuum_enabled = false`, а батчи идут с
  `synchronous_commit = off` и `wal_compression = zstd`. После каждого батча
  сценарий ждёт, пока все реплики применят WAL с лагом не больше 8 МиБ, а
  перед `ANALYZE` — ещё раз; иначе реплики не успевают за вставкой, забирают
  десятки гигабайт WAL на 80-гигабайтном PVC; без паузы реплика может
  отстать настолько, что старый WAL уже удалён (если у оператора нет
  replication slots, как было у Percona до включения `use_slots`).
  Финальные `ANALYZE` и `CHECKPOINT` дожидаются консистентного состояния. В
  отчёт попадают `pg_database_size`, размеры таблицы/TOAST/индексов, число
  строк, сгенерированный WAL, время вставки и ожидания реплик
  (`replica_wait_s`, `pre_analyze_replica_wait_s`), `ANALYZE` и checkpoint,
  хеши выборки строк, перезапуски подов, здоровье репликации, `df` и статусы
  PVC. По умолчанию таблица пересоздаётся при каждом запуске; с
  `E2E_DATA_PREP_RESUME=1` прерванная заливка продолжается с `max(id) + 1`,
  если в таблице нет пропусков id, и довыполняет `ANALYZE`/`CHECKPOINT` и
  сбор метрик. На 20 ГиБ данные не помещаются, диск нужен 80–100 ГиБ.
  Живой прогон на 50 ГиБ (issue #123): первая вставка заняла 4 305–4 934 с
  (72–82 мин) на вариант и упала только на `ANALYZE` по таймауту 900 с —
  реплики отставали, а `ANALYZE` ждал `SyncRep`; после ожидания реплик
  перед `ANALYZE` заливка доведена через `E2E_DATA_PREP_RESUME=1` до
  6 356 992 строк и 50,06–50,09 ГиБ у всех четырёх, без перезапусков подов.
  Живой прогон на 100 ГиБ (issue #157): 12 713 984 строки и 100,06–100,07 ГиБ
  у всех четырёх, заливка заняла 9 097–9 464 с (2,5–2,6 ч), перезапусков
  подов нет; на 110-гигабайтном PVC занято 101,1–103,1 ГиБ, свободно
  4,9–7,0 ГиБ.
- `load` — pgbench через сервис primary: суммарный TPS флота генераторов,
  средняя задержка, p50/p95/p99/p99.9 (худший генератор), число
  failed-транзакций, максимальный лаг репликации за прогон, пики подов и
  узлов по `kubectl top` и список `bottlenecks` (пик выше 85 % лимита).
  Флаг `client_side_limited` отмечает упор генераторов в свой лимит: тогда
  TPS ограничен клиентом, а не базой. Это baseline производительности, а не
  проверка отказа.
  С `--pool-mode` перед стартом пулер переключается и перезапускается, а в
  отчёт попадают `pool_mode` и пик серверных соединений
  `max_server_connections` — по ним видно, сколько соединений реально
  занимает режим.
- `load_isolation` — проверка после `load` на копии `a`: в копии `b`
  таблицы `e2e.load` нет (или в ней ноль строк), то есть трафик не утёк во
  вторую копию. Отсутствие таблицы пишется как `copy_b_rows: -1`.
- `backup` — снимает базовый бэкап в Object Storage штатным инструментом
  оператора, меняет данные после точки восстановления и поднимает клон в
  новом кластере. Инварианты: бэкап создан, WAL после изменения
  заархивирован, контрольная строка `id = 1` вернулась, строка `id = 2`
  после точки восстановления отсутствует. В отчёт попадают размер базы,
  `backup_s`, прирост в S3 (`s3_backup_diff`), время архивации WAL
  (`wal_archive_s`, `wal_archive_bytes_per_s`), наблюдения за подами и
  репликацией во время бэкапа и восстановления (`backup_monitor`,
  `restore_monitor`, `restore_pod_observation`), время от применения CR
  клона до готовности primary (`restore_apply_s`,
  `restore_primary_ready_s`) и суммарное `restore_s` до проверки PITR.
  Затем клон масштабируется до двух инстансов, и сценарий ждёт настоящей
  готовности реплики: под реплики в `Running`/Ready, primary видит её в
  `pg_stat_replication` как `streaming` с непустым `replay_lsn` и отставанием
  не больше 64 МиБ, а сама реплика отвечает `pg_is_in_recovery() = true`.
  Одного `state = 'streaming'` мало: во время `pg_basebackup`/join в
  `pg_stat_replication` уже появляется поток с `replay_lsn = NULL`, пока под
  ещё в `Init`/`Pending` и данные не скопированы. В отчёт попадают
  `restore_replica_scale_apply_s`, `restore_replica_ready_s` (от начала
  восстановления), `restore_replica_scale_s` (от патча масштабирования) и
  `restore_replica_streaming`. После прогона клон и его PVC удаляются.
  `--restore-size` задаёт размер диска клона (по умолчанию 10Gi; для большой
  базы — 80Gi). Это не замер RPO: допустимую потерю подтверждённых строк под
  нагрузкой измеряет отдельный `rpo`. Патчи `spec` на время бэкапа (Zalando
  `spec.env`, Percona `backups.enabled`, plugin-патч CloudNativePG, StackGres
  `SGObjectStorage`) в `finally` откатываются, и операторы запускают rolling
  update подов данных: перед следующим сценарием на этом варианте нужно
  дождаться `ready`/healthy. У Zalando сценарий дополнительно ждёт, пока
  rolling update после патча завершится и в подах появится
  `/run/etc/wal-e.d/env`, иначе бэкап падает с кодом 111 на старом поде.
  У Percona 3.1.1 в манифесте задан явный образ pgBackRest
  `docker.io/percona/percona-pgbackrest:2.60.1-2`, `--target` времени
  восстановления закавычен в shell-строке, а чтобы при откате
  `backups.enabled: false` оператор не ставил реконсиляцию на паузу
  (`Progressing=False`), на исходном кластере стоит
  `postgres-operator.crunchydata.com/authorizeBackupRemoval: "true"`.
  Живой прогон на БД 50 ГиБ (issue #123) на `--restore-size 80Gi`: бэкап
  1 225–1 550 с, готовность primary клона 1 233–1 467 с, готовность реплики
  после масштабирования до двух инстансов 1 336–2 257 с (всего 2 574–3 730 с
  от начала восстановления), перезапусков контейнеров и ошибок мониторинга
  нет. Размер бэкапа в S3 — 0,905–2,879 ГиБ у CNPG/Zalando и 0,926–1,418 ГиБ
  у Percona/StackGres (сжатие payload; у Percona и StackGres повторный прогон
  в тот же префикс даёт инкремент 0,002 ГиБ).
  Живой прогон на БД 100 ГиБ (issue #157) на `--restore-size 115Gi`: бэкап
  1 890–2 780 с (31,5–46,3 мин), primary клона готов через 1 792–2 207 с
  (29,9–36,8 мин), реплика после масштабирования — через 2 045–3 790 с
  (34,1–63,2 мин, всего 3 888–5 647 с от начала восстановления); размер
  бэкапа в S3 1,794–5,695 ГиБ, WAL-сегмент 16 МиБ архивируется за 3,37–3,88 с
  (4,32–4,98 МБ/с). Перезапусков контейнеров и ошибок мониторинга нет,
  восстановленные поды клона в `Running`/`Succeeded` с `restarts = 0`;
  во время ожидания PVC поды клона были в `Pending`. Прогоны шли строго по
  одному из-за квоты дисков, после удаления PVC клона CSI-драйвер может
  оставить unattached-диск на несколько минут — его удаляют до следующего
  прогона.

## Отчёты

`artifacts/<run_id>/report.json` и `report.md`. В отчёт попадают адреса подов
и узлов, поэтому каталог в `.gitignore`. Для статьи из `report.md` берутся
таблицы: сводка по сценариям и метрики каждого варианта.

## Устройство

```
run.py              сценарии и CLI
lab/cluster.py      обёртка над kubectl без kubernetes-клиента
lab/config.py       параметры прогона из окружения
lab/pg.py           SQL проверки репликации и split-brain
lab/rpo.py          разбор лога писателя и подсчёт потерь
lab/workload.py     под-клиент с постоянными соединениями
lab/load.py         нагрузочный профиль pgbench и разбор его лога
lab/backup.py       бэкап в S3, восстановление клона и проверка PITR
lab/pvc.py          расширение PVC с данными PostgreSQL
lab/report.py       JSON и markdown отчёта
lab/stand.py        жизненный цикл стенда: terraform, диски, security groups
variants/base.py    общий интерфейс варианта
variants/*.py       отличия конкретного чарта или оператора
```

Вариант знает только про свои метки, имена сервисов, контейнер и секрет с
паролем. Сценарии работают через общий интерфейс, поэтому новый вариант —
это один файл в `variants/` и строка в `CLASSES` в `run.py`.
