# Сценарии отказа

## Отказ пода, узла и зоны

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

При потере sync-реплики синхронность переходит на оставшуюся реплику. Проверка `run.py sync-failover` удаляет под текущей sync-реплики, пишет через пулер до первой успешной записи и после возврата пода проверяет контракт: запись возобновилась, sync-реплика снова ровно одна и она в другой зоне, чем primary. Личность держателя sync после возврата пода сценарий не требует: смена sync на выжившую реплику пишется как наблюдаемый факт (`sync_moved_observed`). Числовые результаты старого прогона через сервис primary удалены; новые прогоны `sync-failover` через пулер нужны по [issue #171](https://github.com/patsevanton/k8s-postgresql-lab/issues/171).

В историческом прогоне промежуточная смена sync на выжившую реплику зафиксирована у CloudNativePG (`cnpg-3`), а у Patroni её не видно: окно короче интервала опроса `pg_stat_replication`, поэтому `sync_moved_observed` пусто. Сценарий проверяет только итоговые инварианты — одна sync-реплика и разнесение с primary, а не личность sync-пода. У CloudNativePG дополнительно включён `syncReplicaElectionConstraint` с anti-affinity по `topology.kubernetes.io/zone`: sync-реплика не может оказаться в зоне primary. У Patroni-операторов такого поля нет, там разнесение держится на строгом зональном spread.

**Потеря данных.** До отказа непрерывно писать строки с монотонным счётчиком, после — сравнить подтверждённый и фактически записанный `seq`. Синхронная репликация делает потерю подтверждённых записей при отказе primary невозможной, пока sync-реплика жива: коммит уже лежит на двух узлах. Цена — остановка записи, если sync-реплики нет совсем, и пауза, пока синхронность переходит на оставшуюся реплику.

**RPO 0 — это контракт клиента, а не абсолютная гарантия кластера.** `synchronous_commit` действует на уровне транзакции и сессии: любая сессия может выполнить `SET synchronous_commit = local` или `off` и получить COMMIT, не дождавшись sync-реплики. `ALTER ROLE ... SET synchronous_commit` задаёт только дефолт для новых сессий и не запрещает `SET`; PgBouncer в режиме `session` и миграционные инструменты могут менять параметр на время сессии. При кворумном коммите (`ANY 1`) старый primary тоже может подтвердить запись, пока её подтверждает другая реплика. Поэтому утверждение «подтверждённая запись есть минимум на двух узлах» верно только для клиентов, которые не понижают `synchronous_commit`. Если приложению нужен RPO 0, это должно быть частью контракта: клиент не выставляет `local`/`off` и не подключается через пул, который это делает. Разницу `on` и `local` воспроизводит отдельная проверка `e2e`.

Строгий зональный spread держит по одному поду в каждой зоне, поэтому primary и sync-реплика в одной зоне оказаться не могут. Что происходит с записью при отказе зоны с sync-репликой и без живых реплик — в [ограничениях](limitations.md).

Для вывода о высокой нагрузке нужен отдельный профиль: при 4–7 коммитах в секунду окно асинхронной репликации меньше интервала между коммитами, и «потеряно 0» ничего не доказывает. В `e2e/` для этого есть `run.py load` (pgbench: TPS и p50/p95/p99) и писатель с постоянными соединениями в `run.py rpo`.

**Отказ узла.** Автоматический сценарий — `python3 e2e/run.py node-failure --variants <v>` (алиас `node-stop`). Он выбирает узел с primary (или `--node`/`--zone`), пишет state-файл, останавливает одну ВМ через `yc compute instance stop` и держит её выключенной окно `E2E_NODE_FAILURE_SECONDS` (180 с по умолчанию), после чего обязательно возвращает ВМ в `finally`; `python3 e2e/run.py recover` поднимает узел, если прогон прерван. Пока узел выключен, второй узел той же зоны жив: поды с зональными PVC могут переехать на него, а не ждать возврата зоны. Сценарий измеряет время до `STOPPED`, `NotReady`, `Unknown`, `Ready` и готовности подов, переезд подов и его зону, `Multi-Attach`-события, смену primary и sync-реплики, кворум, RPO под нагрузкой, ручную чистку `ContainerStatusUnknown`-подов и зависших taint-ов.

При `node_count = 6` в каждой зоне по два узла, поэтому отказ одного узла не равен отказу зоны. По умолчанию `node_auto_repair = true`: instance group Managed Kubernetes сама поднимает остановленную ВМ, и это штатное поведение платформы. Сценарий не выдаёт его за возврат того же узла: возврат платформой считается в `platform_restarts` и `t_vm_return_s`, а ВМ останавливается повторно, чтобы удержать окно отказа. Для длительного отказа зоны `node_auto_repair` выключается, иначе стенд проверяет короткий рестарт, а не отказ зоны.

**Живой прогон на БД 100 ГиБ.** По одному узлу с primary на вариант; окно удержания ВМ 180 с (у Zalando — 300 с, см. ниже). T0 — начало `yc compute instance stop`; времена — на [графике отказа узла](../README.md#отказ-узла-и-зоны-диск-определяет-границы-восстановления) в README. Узлы и смена primary: `cnpg` — `rc1f-pg-ahak` (`ru-central1-f`), `cnpg-1` → `cnpg-2`; `zalando` — `rc1a-pg-uquv` (`ru-central1-a`), `zalando-0` → `zalando-2`; `percona` — `rc1d-pg-arup` (`ru-central1-d`), `percona-instance1-4hs8-0` → `percona-instance1-pq4r-0`; `stackgres` — `rc1f-pg-ydil` (`ru-central1-f`), `stackgres-0` → `stackgres-1`.

Во всех четырёх прогонах после возврата узла кластер healthy, streaming-реплик две, sync-реплика ровно одна и отделена от primary, `pending_after` пуст, `ContainerStatusUnknown`-подов и зависших taint-ов не осталось, потери подтверждённых строк нет (`lost_total = 0`), подтверждено 362 819–988 608 строк. `platform_restarts` — это возвраты ВМ самой платформой, а не возврат узла сценарием: ВМ останавливалась повторно, чтобы удержать окно; у StackGres платформа узел не поднимала. У `percona` и `stackgres` под с зональным PVC переехал на второй узел той же зоны, у `zalando` — тоже; при переезде зафиксировано по одному событию `Multi-Attach`/`FailedAttachVolume`, пока диск ещё числился за остановленной ВМ. У `cnpg` под остался `Pending` до возврата узла и вернулся на тот же узел: в событиях `FailedScheduling` с topology spread и привязкой PV, то есть переезд внутри зоны у этого варианта в данном прогоне не произошёл.

У `zalando` первый прогон с окном 180 с не выполнил инвариант `write_resumed`: запись через пулер не восстановилась до конца окна, хотя primary сменился на `zalando-2`, а под `zalando-0` переехал на второй узел; на втором узле он заново тянул образ Spilo (около 86 с) и стал готов только к концу окна. Повторный прогон с окном 300 с прошёл: запись восстановилась через 22,8 с, под готов через 194,7 с после возврата узла. На графике — повторный прогон; первый оставлен как наблюдение о времени готовности пода на узле без прогретого образа.

**Толерации NoExecute.** Во всех четырёх CR стоят толерации на `node.kubernetes.io/unreachable` (15 с) и `node.kubernetes.io/not-ready` (60 с), плюс 15 с на `network-unavailable`. Без них kubelet-контроллер снимает поды с упавшего узла только через стандартные 300 с. Зональный PVC при отказе всей зоны всё равно не переедет — под останется `Pending` до возврата зоны; выигрыш заметен при отказе одного узла внутри живой зоны и у подов без PVC (пулеры, поды операторов). Поля заданы в `affinity.tolerations` у CloudNativePG, `spec.tolerations` у Zalando, `instances[].tolerations` у Percona и `pods.scheduling.tolerations` у StackGres.

**CloudNativePG и изоляция primary.** В стенде CloudNativePG 1.31.0 (чарт 0.30.0). Начиная с [1.27](https://github.com/cloudnative-pg/cloudnative-pg/releases/tag/v1.27.0) в операторе есть Primary Isolation Check: primary, потерявший связь с API server, не остаётся лидером; с [1.28](https://github.com/cloudnative-pg/cloudnative-pg/releases/tag/v1.28.0) для репликационных соединений выставлен `tcp_user_timeout` около 5 с, чтобы зависший primary быстрее терял реплики; с [1.28.3](https://github.com/cloudnative-pg/cloudnative-pg/releases/tag/v1.28.3) условие `Ready` кластера отражает готовность, а не только наличие подов ([docs](https://cloudnative-pg.io/docs/1.31/)). Дополнительно настраивать для этих механизмов ничего не нужно, но `primary-partition` изолирует primary только от реплик, а API server остаётся доступен, поэтому Primary Isolation Check этим сценарием не проверяется. Отдельный `./chaos/run.sh node-fence cnpg primary 120s` режет узлу исходящий трафик к API server и входящий PostgreSQL-трафик от реплик, а проверяющему поду оставляет исключение, поэтому старый primary действительно перестаёт принимать записи не только на новых соединениях. **Проверка `node-fence cnpg primary 150s`:** запись на старом primary отказывает через 97 с, запись через пулер восстанавливается через 1 с после снятия правил, `max_writable_primaries = 1`, `two_primary_from_s = none`, `overlap_seconds = 0`, `acked_on_old_after_promotion = 0`; ошибка старого primary — `the database system is shutting down`.

**Отказ зоны.** Есть два разных сценария, и их нельзя смешивать. Сетевой — это `NetworkChaos` `partition` для подов зоны: они теряют связь с остальными, но узлы, kubelet, API server и диски остаются живы. Это **не отказ зоны**, а проверка потери связи primary с репликами: кворум, окно записи и возврат после `duration`; лидерства кластер от одной изоляции не теряет, потому что Lease и лидерский ключ продлеваются через доступный API server. Отказ железа — это `yc compute instance stop` с выключенным `auto_repair`: уходят узел, kubelet и доступ к диску, под с зональным PVC остаётся `Pending`, пока зона не вернётся. Ни один из сценариев не проверяет потерю самого диска.

Control plane Kubernetes (мастер) зональный: падение зоны с мастером уносит API server, поэтому автоматического повышения не будет ни у одного варианта, и отказ зоны проверяется только на зонах без мастера. Автоматический прогон — `python3 e2e/run.py zone-outage --zone ru-central1-a --variants cnpg`: он выключает `auto_repair`, останавливает ВМ узлов зоны через `yc compute instance stop`, пишет через пулер, считает окно записи и RPO, фиксирует `Pending` у подов с зональными PVC, возвращает узлы и проверяет вход реплик в кластер без ручного удаления PVC. Мастер в отказывающей зоне сценарий отвергает на preflight. Node group Managed Kubernetes возвращает остановленную ВМ сама (instance group считает её сломанной), поэтому сценарий проверяет статус и останавливает узлы повторно, пока не истечёт окно отказа: число таких возвратов пишется в `platform_restarts`. Пока реплика из упавшей зоны отсутствует, Patroni-варианты удерживают для неё WAL через replication slots (`use_slots: true` у Zalando, Percona и StackGres). Без слота WAL старше `wal_keep_size` (128 МиБ) удаляется: вернувшаяся реплика не находит нужный сегмент, остаётся в состоянии `running` без потока репликации, и кластер не становится здоровым без пересоздания её PVC.

**Плановое обслуживание.** `kubectl drain` узла: проверьте PDB, время переезда и потерю данных. У [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) и [Zalando](https://github.com/zalando/postgres-operator) PDB primary запрещает eviction (`disruptionsAllowed: 0`), поэтому drain узла с лидером сначала требует switchover; у Percona и StackGres eviction разрешён, лидера переключает Patroni. Состав PDB и бюджеты пулеров — в таблицах раздела [«Состав подов, spread, PDB и ресурсы»](layout.md#состав-подов-spread-pdb-и-ресурсы). PDB не участвует в отказе зоны: он ограничивает только добровольное вытеснение.

## Длительный soak

Один отказ не показывает накопление проблем: повторные `pg_rewind`, рост WAL, застревание подов и деградацию времени восстановления видно только на серии.

```bash
cd e2e
python3 run.py soak --variants cnpg --duration 30m --kill-interval 90s
python3 run.py soak --variants zalando --duration 30m --kill-interval 90s
```

Непрерывный писатель держит постоянные соединения, primary удаляется каждые `--kill-interval`, а на каждом цикле фиксируются время до первого COMMIT и до готовности, смена лидера, ошибки клиентов, `Pending` поды, рестарты контейнеров и размер WAL. Итог — распределение p50/p95/max, а не среднее, и список аномалий. Два primary проверяются по ledger'у: у каждой подтверждённой строки есть адрес сервера, время старта postmaster и timeline, поэтому окно видно, даже если проверка ролей в один момент уже показывает одного primary. Сценарий падает, если хотя бы один цикл не дождался готовности (`all_kills_recovered`) или кластер нездоров после последнего цикла (`final_healthy`), а не только по `Pending` подам. Сценарий рассчитан на длительный прогон и в `all` не входит.

**Проверка `cnpg --duration 240s --kill-interval 60s`:** сценарий выполняет два убийства primary и фиксирует две смены лидера, первая запись p50 51,3 с / max 60,4 с, готовность p50 135,4 с / max 180,4 с, WAL 800 MB, потерянных подтверждённых строк 0, `acked_on_old_after_promotion = 0`. На время каждого failover появляется `Pending` под, после последнего цикла `final_pending` пуст. Для вывода о накоплении проблем нужен прогон на 30–60 минут: 240 с хватает только на проверку самого сценария.

**Без WAL-архива у CloudNativePG.** В базовой установке плагин бэкапа не подключён, поэтому `archive_mode = on`, но `pg_stat_archiver` не получает архив (`Backup not configured`). После серии убийств primary `pg_rewind` может потребовать WAL-сегмент, которого уже нет на бывшем primary: в логах реплики `could not restore file ... from archive` / `could not find previous WAL record`, под остаётся в `Init`/`NotReady` и `Pending`, а кластер — не `Cluster in healthy state` (так завершился прогон `cnpg` на 30 минут: 6 убийств, 5 смен лидера, `not_healthy` на 4–6 циклах). Это штатное ограничение CloudNativePG без настроенного WAL-архива; оператор восстанавливает реплику только после удаления её PVC (`kubectl delete pod <pod> -n <ns>` и `kubectl delete pvc <pod> -n <ns>`), после чего она пересоздаётся и клонируется через `pg_basebackup`. Для длинного soak с CNPG нужен бэкап/WAL-архив (`operators/cnpg/backup-restore*.yaml`) или больший запас WAL; сценарий теперь отличает такой исход от чистого `pass`.

**Без WAL-архива у Zalando.** У Spilo в базовой установке тоже `archive_command = /bin/true`. Прогон `zalando --duration 30m --kill-interval 90s` (5 убийств, 2 смены лидера) завершился `all_kills_recovered = false` и `final_healthy = false`: после серии убийств `pg_rewind` оставил у `zalando-0` `backup_label` с началом на timeline 11 (`0000000B0000000100000015`), а primary к этому моменту ушёл на timeline 15 и удалил этот сегмент (`requested WAL segment ... has already been removed`). Реплика осталась `starting` (`Still starting up as a standby`), `streaming_replicas = 1`, но подтверждённые строки не потеряны (`lost_total = 0`, `acked_on_old_after_promotion = 0`) и запись через primary работает. Восстановление — удалить PVC реплики и дать ей клонироваться заново; для длинного soak нужен WAL-архив (сценарий `backup`).

## Ожидаемое поведение при отказе

| Вариант | Кто повышает реплику | Отказ пода primary | Отказ железа зоны, где primary |
|---|---|---|---|
| `cnpg` | оператор | новый primary; RPO 0, sync-роль переносит PostgreSQL | то же, плюс нужен API server; при отказе зоны с control plane повышения не будет |
| `zalando` | Patroni | новый лидер; RPO 0 | новый лидер, если control plane доступен; при потере sync-реплики запись ждёт новую |
| `percona` | Patroni | новый лидер; RPO 0 | то же, плюс нужен API server |
| `stackgres` | Patroni | новый primary; RPO 0 | то же, плюс нужен API server |

RPO 0 в таблице относится к отказу пода. Границы RPO 0 при отказе зоны — в [ограничениях](limitations.md). RPO при отказе зоны измеряется в составе `zone-outage`, а `zone-partition` — сетевой сценарий, а не отказ зоны.

## Результаты прогона

**Замеры относятся ко всем четырём вариантам:** `cnpg`, `zalando`, `percona` и `stackgres`. Каждый вариант прогоняется отдельно на одном стенде, при строгой синхронной репликации и профиле на 240 клиентов; клиентский путь во всех сценариях идёт через пулер. Кластер `postgres-lab-e2e`, Kubernetes 1.35.1.

**Переключение primary.** Сценарий `run.py failover` удаляет под текущего primary без grace-периода, каждые 0,5 с открывает новое соединение `psql` через пулер и измеряет время до первой записи через пулер, готовность и смену лидера. При удалении пода StatefulSet может вернуть тот же под раньше, чем истечёт лидерский ключ, и Patroni оставляет лидерство ему: это простой пода, а не смена лидера, и его окно равно запуску пода.

**pgBouncer у Percona.** В CR задан `server_login_retry: "1"` — обход [Percona issue #1850](issues.md). С ним запись через `percona-pgbouncer` после смены лидера задерживается примерно на секунду: клиент видит `FATAL: SSL required`, прежде чем пулер переподключится к повышенному primary.

**RPO под нагрузкой.** Сценарий `run.py rpo` пишет подтверждённые строки через пулер, удаляет primary и после восстановления сравнивает подтверждённый и фактически записанный `seq` по числу строк. Ошибки соединений во время переключения (`connection`, `read_only`, `timeout` в отчёте) — это клиенты, которые не дождались нового primary; подтверждёнными они не считаются. Устройство сценария и метрики — в [e2e/README.md](../e2e/README.md#что-проверяется). При отказе пода подтверждённые строки не теряются; RPO при отказе зоны этим сценарием не измеряется.

Стоимость режима `synchronous_commit` измеряется отдельным прогоном: `--sync-commit on|remote_apply|remote_write|local|off` выставляет режим для сессии pgbench, а отчёт сохраняет `pg_settings` primary (`synchronous_commit`, `synchronous_standby_names`, `shared_buffers`, `max_connections`). Так TPS и латентность сравнимы между прогонами: видно и режим клиента, и настройки кластера.

`sync-commit` показывает границу гарантии RPO 0: сессия с `SET synchronous_commit = local` коммитит, а сессия с дефолтным `on` попадает в `wait_event = SyncRep`. Механика проверки, снятие настройки через `ALTER SYSTEM RESET` и слабый режим у CloudNativePG — в [e2e/README.md](../e2e/README.md#что-проверяется). Строка, записанная с `local`, есть на primary, но не гарантирована ни одной реплике и может пропасть при его отказе — это контракт приложения, а не свойство кластера.

**Результат проверки `sync-commit`:** у Zalando, Percona и StackGres (`sync_check_scope = cluster`) сессия с `local` коммитит за 1,9 с, дефолтная висит в `wait_event = SyncRep` и снимается через `pg_terminate_backend`; после `ALTER SYSTEM RESET` sync-реплика снова одна (Patroni может выбрать другую), обычная запись проходит. У CloudNativePG `local_accepted = true`: сессия принимает `local` и коммитит, но без правки конфигурации оператора остановку записи показать нельзя.

`rpo` держит постоянное соединение на поток, поэтому подтверждённых коммитов на порядки больше 4–7 в секунду, которые даёт подключение на каждый INSERT. Отдельно считается `in_doubt_total`: записи, на которые клиент получил ошибку, но строка всё-таки оказалась в таблице.

**Живой прогон на БД 100 ГиБ: отказ primary и sync-реплики (issue #162).** Сценарии `failover` и `sync-failover` повторены на базе 100,47–101,17 ГиБ с предусловием `e2e.dataset` и `database_size_gib` в каждом отчёте. T0 — удаление пода без grace-периода; времена отказа через пулер — на [графике отказа primary](../README.md#отказ-primary-данные-сохраняются-простой-различается) в README (CloudNativePG, Zalando и Percona; для StackGres нужен новый прогон по [issue #171](https://github.com/patsevanton/k8s-postgresql-lab/issues/171)). Числовые результаты `sync-failover` через сервис primary удалены; новые прогоны через пулер нужны по [issue #171](https://github.com/patsevanton/k8s-postgresql-lab/issues/171). Primary сменился у `cnpg` (`cnpg-1` → `cnpg-2`), `zalando` (`zalando-1` → `zalando-0`), `percona` (`percona-instance1-4hs8-0` → `percona-instance1-lzz2-0`), `stackgres` (`stackgres-1` → `stackgres-0`).

У всех четырёх оба сценария прошли: primary сменился, запись возобновилась, кластер вернулся к healthy, ровно одна sync-реплика снова отделена от primary, подтверждённые строки не потеряны. У `stackgres` sync-реплика после удаления вернулась на `stackgres-1` в другой зоне и стала async, sync перешла на `stackgres-2`; у `percona` sync перешла на `percona-instance1-4hs8-0` после пересоздания пода; у `zalando` sync после удаления `zalando-2` перешла на `zalando-1`, а пересозданная `zalando-2` вернулась async. Первый прогон `failover` и `sync-failover` для `zalando` на 100 ГиБ упал по инварианту `healthy`; после временного `wal_keep_size = 2GB` в живом CR и переинициализации реплики оба сценария прошли. Причина и обход — в [docs/limitations.md](limitations.md).

**RPO под нагрузкой на БД 100 ГиБ.** `run.py rpo` пишет через пулер: 16 постоянных потоков, payload 1024 байта, запись 180 секунд, удаление пода primary и сверка подтверждённых `seq` с таблицей. Для 100 ГиБ новых прогонов через пулер пока нет ([issue #171](https://github.com/patsevanton/k8s-postgresql-lab/issues/171)).

Во всех прогонах `lost_total = 0`, `in_doubt_total = 0`, окно двух primary нулевое. До начала сценария `database_size_gib` проверялся предусловием `e2e.dataset` и попал в отчёт каждого сценария; отчёты лежат в `e2e/artifacts/162-*100*/`.
