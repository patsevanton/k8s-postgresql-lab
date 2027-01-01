# Сценарии сравнения и отказоустойчивость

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

При потере sync-реплики синхронность переходит на оставшуюся реплику. Проверка `run.py sync-failover` удаляет под текущей sync-реплики, пишет через сервис primary до первой успешной записи и после возврата пода проверяет контракт: запись возобновилась, sync-реплика снова ровно одна и она в другой зоне, чем primary. Личность держателя sync после возврата пода сценарий не требует: смена sync на выжившую реплику пишется как наблюдаемый факт (`sync_moved_observed`). В таблице — результат конкретного исторического прогона, а не инвариант сценария:

| Вариант | Sync до → после (исторический прогон) | Первая запись, с | Sync снова одна, с | Healthy, с |
|---|---|---|---|---|
| `cnpg` | `cnpg-2` → `cnpg-2`; на время отказа sync переходит на `cnpg-3` | 4,6 | 26,0 | 40,0 |
| `zalando` | `zalando-1` → `zalando-1` | 8,7 | 14,0 | 27,8 |
| `percona` | `percona-instance1-p9jq-0` → тот же под | 19,9 | 28,0 | 42,3 |
| `stackgres` | `stackgres-1` → `stackgres-1` | 17,4 | 25,6 | 40,2 |

В этом прогоне промежуточная смена sync на выжившую реплику зафиксирована у CloudNativePG (`cnpg-3`), а у Patroni её не видно: окно короче интервала опроса `pg_stat_replication`, поэтому `sync_moved_observed` пусто. Сценарий проверяет только итоговые инварианты — одна sync-реплика и разнесение с primary, а не личность sync-пода. У CloudNativePG дополнительно включён `syncReplicaElectionConstraint` с anti-affinity по `topology.kubernetes.io/zone`: sync-реплика не может оказаться в зоне primary. У Patroni-операторов такого поля нет, там разнесение держится на строгом зональном spread.

**Потеря данных.** До отказа непрерывно писать строки с монотонным счётчиком, после — сравнить подтверждённый и фактически записанный `seq`. Синхронная репликация делает потерю подтверждённых записей при отказе primary невозможной, пока sync-реплика жива: коммит уже лежит на двух узлах. Цена — остановка записи, если sync-реплики нет совсем, и пауза, пока синхронность переходит на оставшуюся реплику.

**RPO 0 — это контракт клиента, а не абсолютная гарантия кластера.** `synchronous_commit` действует на уровне транзакции и сессии: любая сессия может выполнить `SET synchronous_commit = local` или `off` и получить COMMIT, не дождавшись sync-реплики. `ALTER ROLE ... SET synchronous_commit` задаёт только дефолт для новых сессий и не запрещает `SET`; PgBouncer в режиме `session` и миграционные инструменты могут менять параметр на время сессии. При кворумном коммите (`ANY 1`) старый primary тоже может подтвердить запись, пока её подтверждает другая реплика. Поэтому утверждение «подтверждённая запись есть минимум на двух узлах» верно только для клиентов, которые не понижают `synchronous_commit`. Если приложению нужен RPO 0, это должно быть частью контракта: клиент не выставляет `local`/`off` и не подключается через пул, который это делает. Разницу `on` и `local` воспроизводит отдельная проверка `e2e`.

Строгий зональный spread держит по одному поду в каждой зоне, поэтому primary и sync-реплика в одной зоне оказаться не могут. Отказ зоны с sync-репликой не переводит кластер в async: строгий режим ждёт, пока sync-роль перейдёт на реплику из живой зоны, а до этого запись стоит. Если живых реплик не осталось, запись не возобновится до возврата зоны — это осознанный выбор в пользу RPO 0.

Для вывода о высокой нагрузке нужен отдельный профиль: при 4–7 коммитах в секунду окно асинхронной репликации меньше интервала между коммитами, и «потеряно 0» ничего не доказывает. В `e2e/` для этого есть `run.py load` (pgbench: TPS и p50/p95/p99) и писатель с постоянными соединениями в `run.py rpo`.

**Отказ узла.** Автоматический сценарий — `python3 e2e/run.py node-failure --variants <v>` (алиас `node-stop`). Он выбирает узел с primary (или `--node`/`--zone`), пишет state-файл, останавливает одну ВМ через `yc compute instance stop` и держит её выключенной окно `E2E_NODE_FAILURE_SECONDS` (180 с по умолчанию), после чего обязательно возвращает ВМ в `finally`; `python3 e2e/run.py recover` поднимает узел, если прогон прерван. Пока узел выключен, второй узел той же зоны жив: поды с зональными PVC могут переехать на него, а не ждать возврата зоны. Сценарий измеряет время до `STOPPED`, `NotReady`, `Unknown`, `Ready` и готовности подов, переезд подов и его зону, `Multi-Attach`-события, смену primary и sync-реплики, кворум, RPO под нагрузкой, ручную чистку `ContainerStatusUnknown`-подов и зависших taint-ов.

При `node_count = 6` в каждой зоне по два узла, поэтому отказ одного узла не равен отказу зоны. По умолчанию `node_auto_repair = true`: instance group Managed Kubernetes сама поднимает остановленную ВМ, и это штатное поведение платформы. Сценарий не выдаёт его за возврат того же узла: возврат платформой считается в `platform_restarts` и `t_vm_return_s`, а ВМ останавливается повторно, чтобы удержать окно отказа. Для длительного отказа зоны `node_auto_repair` выключается, иначе стенд проверяет короткий рестарт, а не отказ зоны.

**Живой прогон на БД 100 ГиБ.** По одному узлу с primary на вариант; окно удержания ВМ 180 с (у Zalando — 300 с, см. ниже). T0 — начало `yc compute instance stop`, времена в секундах:

| Вариант | Узел (зона) | Primary до → после | STOPPED | NotReady | Unknown | Ready от T0 / после возврата | Поды готовы от возврата | Запись: ошибка → восстановление |
|---|---|---|---|---|---|---|---|---|
| `cnpg` | `rc1f-pg-ahak` (`ru-central1-f`) | `cnpg-1` → `cnpg-2` | 35,9 | 9,6 | 81,9 | 286,3 / 75,4 | 190,4 | 14,4 → 53,1 (4 ошибки) |
| `zalando` | `rc1a-pg-uquv` (`ru-central1-a`) | `zalando-0` → `zalando-2` | 35,7 | 10,6 | 76,9 | 411,2 / 75,4 | 194,7 | 14,5 → 22,8 (1 ошибка) |
| `percona` | `rc1d-pg-arup` (`ru-central1-d`) | `percona-instance1-4hs8-0` → `percona-instance1-pq4r-0` | 44,9 | 9,6 | 79,1 | 286,2 / 75,4 | 92,2 | 5,9 → 14,4 (10 ошибок) |
| `stackgres` | `rc1f-pg-ydil` (`ru-central1-f`) | `stackgres-0` → `stackgres-1` | 44,1 | 9,6 | 77,4 | 287,0 / 75,6 | 96,6 | 13,6 → 22,6 (1 ошибка) |

| Вариант | Переезд пода | Multi-Attach | Platform restarts / `t_vm_return_s` | RPO подтверждено / потеряно | Ручная чистка |
|---|---|---|---|---|---|
| `cnpg` | под `cnpg-1` не переехал на второй узел зоны и дождался возврата узла (`pending_during`: `cnpg-1`) | 0 | 2 / 108,1 с | 536 375 / 0 | не требовалась |
| `zalando` | `zalando-0`: `rc1a-pg-uquv` → `rc1a-pg-iqor`, та же зона `ru-central1-a` | 1 | 2 / 161,3 с | 988 608 / 0 | не требовалась |
| `percona` | `percona-instance1-4hs8-0`: `rc1d-pg-arup` → `rc1d-pg-ekup`, та же зона `ru-central1-d` | 1 | 2 / 97,2 с | 523 765 / 0 | не требовалась |
| `stackgres` | `stackgres-0`: `rc1f-pg-ydil` → `rc1f-pg-ahak`, та же зона `ru-central1-f` | 1 | 0 / — | 362 819 / 0 | не требовалась |

Во всех четырёх прогонах после возврата узла кластер healthy, streaming-реплик две, sync-реплика ровно одна и отделена от primary, `pending_after` пуст, `ContainerStatusUnknown`-подов и зависших taint-ов не осталось, потери подтверждённых строк нет (`lost_total = 0`). `platform_restarts` — это возвраты ВМ самой платформой, а не возврат узла сценарием: ВМ останавливалась повторно, чтобы удержать окно; у StackGres платформа узел не поднимала. У `percona` и `stackgres` под с зональным PVC переехал на второй узел той же зоны, у `zalando` — тоже; при переезде зафиксировано по одному событию `Multi-Attach`/`FailedAttachVolume`, пока диск ещё числился за остановленной ВМ. У `cnpg` под остался `Pending` до возврата узла и вернулся на тот же узел: в событиях `FailedScheduling` с topology spread и привязкой PV, то есть переезд внутри зоны у этого варианта в данном прогоне не произошёл.

У `zalando` первый прогон с окном 180 с не выполнил инвариант `write_resumed`: запись через сервис не восстановилась до конца окна, хотя primary сменился на `zalando-2`, а под `zalando-0` переехал на второй узел; на втором узле он заново тянул образ Spilo (около 86 с) и стал готов только к концу окна. Повторный прогон с окном 300 с прошёл: запись восстановилась через 22,8 с, под готов через 194,7 с после возврата узла. В таблице — повторный прогон; первый оставлен как наблюдение о времени готовности пода на узле без прогретого образа.

**Толерации NoExecute.** Во всех четырёх CR стоят толерации на `node.kubernetes.io/unreachable` (15 с) и `node.kubernetes.io/not-ready` (60 с), плюс 15 с на `network-unavailable`. Без них kubelet-контроллер снимает поды с упавшего узла только через стандартные 300 с. Зональный PVC при отказе всей зоны всё равно не переедет — под останется `Pending` до возврата зоны; выигрыш заметен при отказе одного узла внутри живой зоны и у подов без PVC (пулеры, поды операторов). Поля заданы в `affinity.tolerations` у CloudNativePG, `spec.tolerations` у Zalando, `instances[].tolerations` у Percona и `pods.scheduling.tolerations` у StackGres.

**CloudNativePG и изоляция primary.** В стенде CloudNativePG 1.31.0 (чарт 0.30.0). Начиная с [1.27](https://github.com/cloudnative-pg/cloudnative-pg/releases/tag/v1.27.0) в операторе есть Primary Isolation Check: primary, потерявший связь с API server, не остаётся лидером; с [1.28](https://github.com/cloudnative-pg/cloudnative-pg/releases/tag/v1.28.0) для репликационных соединений выставлен `tcp_user_timeout` около 5 с, чтобы зависший primary быстрее терял реплики; с [1.28.3](https://github.com/cloudnative-pg/cloudnative-pg/releases/tag/v1.28.3) условие `Ready` кластера отражает готовность, а не только наличие подов ([docs](https://cloudnative-pg.io/docs/1.31/)). Дополнительно настраивать для этих механизмов ничего не нужно, но `primary-partition` изолирует primary только от реплик, а API server остаётся доступен, поэтому Primary Isolation Check этим сценарием не проверяется. Отдельный `./chaos/run.sh node-fence cnpg primary 120s` режет узлу исходящий трафик к API server и входящий PostgreSQL-трафик от реплик, а проверяющему поду оставляет исключение, поэтому старый primary действительно перестаёт принимать записи не только на новых соединениях. **Проверка `node-fence cnpg primary 150s`:** запись на старом primary отказывает через 97 с, сервис восстанавливается через 1 с после снятия правил, `max_writable_primaries = 1`, `two_primary_from_s = none`, `overlap_seconds = 0`, `acked_on_old_after_promotion = 0`; ошибка старого primary — `the database system is shutting down`.

**Отказ зоны.** Есть два разных сценария, и их нельзя смешивать. Сетевой — это `NetworkChaos` `partition` для подов зоны: они теряют связь с остальными, но узлы, kubelet, API server и диски остаются живы. Это **не отказ зоны**, а проверка потери связи primary с репликами: кворум, окно записи и возврат после `duration`; лидерства кластер от одной изоляции не теряет, потому что Lease и лидерский ключ продлеваются через доступный API server. Отказ железа — это `yc compute instance stop` с выключенным `auto_repair`: уходят узел, kubelet и доступ к диску, под с зональным PVC остаётся `Pending`, пока зона не вернётся. Ни один из сценариев не проверяет потерю самого диска.

Control plane Kubernetes (мастер) зональный: падение зоны с мастером уносит API server, поэтому автоматического повышения не будет ни у одного варианта. Отказ зоны проверяется на зонах без мастера; отказ зоны с мастером — отдельный сценарий, который стенд не покрывает. Автоматический прогон — `python3 e2e/run.py zone-outage --zone ru-central1-a --variants cnpg`: он выключает `auto_repair`, останавливает ВМ узлов зоны через `yc compute instance stop`, пишет через сервис primary, считает окно записи и RPO, фиксирует `Pending` у подов с зональными PVC, возвращает узлы и проверяет вход реплик в кластер без ручного удаления PVC. Мастер в отказывающей зоне сценарий отвергает на preflight. Node group Managed Kubernetes возвращает остановленную ВМ сама (instance group считает её сломанной), поэтому сценарий проверяет статус и останавливает узлы повторно, пока не истечёт окно отказа: число таких возвратов пишется в `platform_restarts`. Пока реплика из упавшей зоны отсутствует, Patroni-варианты удерживают для неё WAL через replication slots (`use_slots: true` у Zalando, Percona и StackGres). Без слота WAL старше `wal_keep_size` (128 МиБ) удаляется: вернувшаяся реплика не находит нужный сегмент, остаётся в состоянии `running` без потока репликации, и кластер не становится здоровым без пересоздания её PVC.

**Плановое обслуживание.** `kubectl drain` узла: проверьте PDB, время переезда и потерю данных. У [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator) PDB создаёт оператор. У CloudNativePG и Zalando PDB primary запрещает eviction (`disruptionsAllowed: 0`), поэтому drain узла с лидером сначала требует switchover; у Percona eviction разрешён, лидера переключает Patroni. У пулеров бюджет `maxUnavailable: 1` у всех четырёх вариантов: у CloudNativePG и Zalando он добавлен отдельными манифестами, у Percona оператор берёт `minAvailable: 2` из CR, у StackGres PgBouncer — sidecar в подах, покрытых общим PDB. Из трёх реплик пулера вытесняется только одна. PDB не участвует в отказе зоны: он ограничивает только добровольное вытеснение.

## Деградация сети и отставание реплик

Это не отказ пода и не отказ зоны: primary жив и принимает клиентов, но сеть между ним и репликами деградировала. В [разборе Datadog](https://www.datadoghq.com/blog/engineering/postgresql-ha-kubernetes/) такая деградация привела к тому, что Patroni отказался повышать реплику — `maximum_lag_on_failover` (по умолчанию 1 MiB) превышен у всех кандидатов, и кластер остался без безопасного failover, хотя запись шла.

```bash
cd e2e
python3 run.py lag-failover --variants zalando --delay 300ms
python3 run.py lag-failover --variants cnpg --delay 300ms
```

Сценарий ставит `NetworkChaos` `delay` между подом primary и репликами (клиентский путь не затрагивается), держит постоянную запись и снимает `pg_stat_replication` (`write_lag`, `flush_lag`, `replay_lag`). Затем удаляет primary и измеряет `failover_attempted`, `write_window_s`, `recovery_s` и потери подтверждённых строк по ledger'у. У Patroni при лаге выше порога повышения не происходит: кандидаты не проходят проверку, запись стоит дольше обычного, а после снятия задержки реплики догоняют и кластер сходится. У CloudNativePG аналога `maximum_lag_on_failover` нет: при `synchronous.method: first` и `dataDurability: required` коммиты блокируются, пока sync-реплика отстаёт, поэтому окно записи растёт, а потерь подтверждённого нет. Разница с `zone-outage` в том, что узлы, kubelet, API server и диски живы; разница с `primary-partition` в том, что задержка задаётся в обе стороны и не является строгой изоляцией. Для сценария нужен Chaos Mesh (`chaos/README.md`); без CRD `NetworkChaos` он пишет `skip`, а если эксперимент не перешёл в `AllInjected`, сценарий завершается ошибкой, а не тихим `pass`.

**При `--delay 300ms`.** На `cnpg` максимальный `replay_lag` — 0,98 с, окно записи через сервис — 51,3 с, восстановление — 127,1 с, потерянных подтверждённых строк — 0, `acked_on_old_after_promotion = 0`. На `zalando` максимум — 1,22 с: Patroni повышает реплику примерно через 23 с, окно записи — 25,0 с, восстановление — 48,1 с, 41 ошибка `read_only` (клиент пытается писать в уже понижённый primary), потерянных подтверждённых строк — 0. Порог `maximum_lag_on_failover` в 1 MiB за 60 с задержки не превышен, поэтому отказа от повышения нет; чтобы воспроизвести именно отказ Patroni, нужен больший лаг или потеря пакетов, а не 300 мс.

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

**Без WAL-архива у Zalando.** У Spilo в базовой установке тоже `archive_command = /bin/true`. Прогон `zalando --duration 30m --kill-interval 90s` (5 убийств, 2 смены лидера) завершился `all_kills_recovered = false` и `final_healthy = false`: после серии убийств `pg_rewind` оставил у `zalando-0` `backup_label` с началом на timeline 11 (`0000000B0000000100000015`), а primary к этому моменту ушёл на timeline 15 и удалил этот сегмент (`requested WAL segment ... has already been removed`). Реплика осталась `starting` (`Still starting up as a standby`), `streaming_replicas = 1`, но подтверждённые строки не потеряны (`lost_total = 0`, `acked_on_old_after_promotion = 0`) и запись через primary работает. Восстановление — удалить PVC реплики и дать ей клонироваться заново; для длинного soak нужен WAL-архив (сценарий `backup`). Тот же сценарий для CloudNativePG описан в `e2e/README.md`.

## Режим пулера: session и transaction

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
| `default_pool_size` под 240 клиентов | нужен пул не меньше числа клиентов (270 у StackGres) | 30–40 серверных соединений на под PgBouncer держат нагрузку без таймаутов; 20 снижает TPS на 24–45 % |

`python3 run.py pool-mode` проверяет поведение из таблицы двумя соединениями через один и тот же под пулера: setup создаёт состояние, check смотрит, видит ли его следующий клиент. В `session` ни одна проба не переходит к следующему клиенту: серверное соединение закрывается вместе с клиентским. В `transaction` у CloudNativePG, Zalando, Percona и StackGres следующий клиент видит временную таблицу, курсор `WITH HOLD`, подготовленный запрос и `LISTEN`-канал; `application_name` не утекает, потому что PgBouncer передаёт его в стартовом пакете. Причина — `server_reset_query_always = 0`: `DISCARD ALL` выполняется только в session-режиме, поэтому состояние остаётся на серверном соединении, которое возвращается в пул. Это и есть цена `transaction`: состояние не просто «теряется», а может достаться чужому клиенту. В `transaction` команда дополнительно удаляет primary под записью через пулер и пишет `first_write_s`, `recovery_s` и ошибки клиента по классам: видно, что незавершённая транзакция рвётся, а следующая уходит на новый primary. `transaction` уместен для stateless-нагрузки без временных таблиц, `SET` на сессию и advisory locks; если приложение этим пользуется, остаётся `session` и пул по числу клиентов.

Измеренные TPS, перцентили, число серверных соединений, `query_wait_timeout`, подбор `default_pool_size` и отказ primary через пулер — в [benchmarks.md](benchmarks.md#бизнес-транзакции-в-session-и-transaction). Коротко: на БД 100 ГиБ в профиле бизнес-транзакций `transaction` даёт практически тот же TPS, что `session` (разница от −7,0 % у StackGres на сервисе до +0,7 % у Zalando через пулер), при 90 серверных соединениях на под вместо 240; при `default_pool_size` 30–40 TPS составляет 79–93 % от пула 40, а при 20 проседает на 24–45 % из-за очереди за серверными соединениями.


## Ожидаемое поведение при отказе

| Вариант | Кто повышает реплику | Отказ пода primary | Отказ железа зоны, где primary |
|---|---|---|---|
| `cnpg` | оператор | новый primary; RPO 0, sync-роль переносит PostgreSQL | то же, плюс нужен API server; при отказе зоны с control plane повышения не будет |
| `zalando` | Patroni | новый лидер; RPO 0 | новый лидер, если control plane доступен; при потере sync-реплики запись ждёт новую |
| `percona` | Patroni | новый лидер; RPO 0 | то же, плюс нужен API server |
| `stackgres` | Patroni | новый primary; RPO 0 | то же, плюс нужен API server |

RPO 0 в таблице относится к отказу пода: подтверждённый коммит есть на primary и sync-реплике. При отказе железа зоны этого достаточно, если жива хотя бы одна реплика: строгий режим переводит sync-роль на неё, и запись продолжается после паузы. Если живых реплик не осталось, запись стоит до возврата зоны, поэтому потери подтверждённого нет, но есть простой. Строгий spread не позволяет primary и sync-реплике делить зону. Поэтому RPO при отказе зоны измеряется в составе `zone-outage` при остановке ВМ зоны, а не отдельной командой `rpo` и не остановкой одного узла, и не выводится из отказа пода. `zone-partition` в этой таблице не участвует: это сетевой сценарий, а не отказ зоны.

## Результаты прогона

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

`sync-commit` показывает границу гарантии RPO 0: на время проверки `synchronous_standby_names` подменяется через `ALTER SYSTEM` именем несуществующей реплики, затем сессия с `SET synchronous_commit = local` коммитит, а сессия с дефолтным `on` попадает в `wait_event = SyncRep` и снимается через `pg_terminate_backend`. Настройка снимается в `finally` через `ALTER SYSTEM RESET`: возврат исходного значения через `ALTER SYSTEM SET` оставил бы строку в `postgresql.auto.conf`, которая перекрывает `postgresql.conf` Patroni, и после такого прогона Patroni не смог бы переключить sync-реплику при отказе зоны. После снятия проверяется обычная запись. Строка, записанная с `local`, есть на primary, но не гарантирована ни одной реплике и может пропасть при его отказе — это контракт приложения, а не свойство кластера.

У CloudNativePG `ALTER SYSTEM` запрещён (`allow_alter_system = off`), поэтому для него сценарий переходит в слабый режим: проверяется, что при кластерном `on` сессия принимает `local` и коммитит, но остановку записи без правки конфигурации оператора показать нельзя. Это ограничение проверки, а не отсутствие обхода: `SET synchronous_commit = local` доступен клиенту в любом варианте.

**Проверка `sync-commit`:** у Zalando, Percona и StackGres подмена применяется (`sync_check_scope = cluster`), сессия с `local` коммитит за 1,9 с, дефолтная сессия висит в `wait_event = SyncRep` и снимается через `pg_terminate_backend`, после чего `postgresql.auto.conf` очищается и sync-реплика снова одна (Patroni может выбрать другую, чем до проверки), обычная запись проходит. У CloudNativePG `local_accepted = true`: сессия принимает `local` и коммитит, но без правки конфигурации оператора остановку записи показать нельзя.

`rpo` держит постоянное соединение на поток (по умолчанию 16 потоков, 180 секунд), поэтому подтверждённых коммитов на порядки больше 4–7 в секунду, которые даёт подключение на каждый INSERT. Отдельно считается `in_doubt_total`: записи, на которые клиент получил ошибку, но строка всё-таки оказалась в таблице.

Профиль рассчитан на один вариант за прогон: четыре варианта одновременно на стенде делят процессор и искажают сравнение. PVC в манифестах — 20 ГиБ, `shared_buffers` — 1 ГБ, `max_connections` — 400.

**PDB и `drain`.** У пулеров бюджет `maxUnavailable: 1`: у CloudNativePG и Zalando он задан отдельными манифестами, у Percona в CR стоит `minAvailable: 2`, у StackGres PgBouncer — sidecar в подах, покрытых общим PDB. Из трёх подов пулера вытесняется только один. PDB `cnpg-primary` (`minAvailable: 1` на одном поде) и PDB мастера [Zalando](https://github.com/zalando/postgres-operator) (`disruptionsAllowed: 0`) не дают выселить лидера, поэтому `drain` узла с primary встаёт. PDB `postgres-zalando-critical-op-pdb` (`maxUnavailable: 0`) у Zalando не матчит селектором `critical-operation: "true"` ни одного пода и на `drain` не влияет.

**Живой прогон на БД 100 ГиБ: отказ primary и sync-реплики (issue #162).** Сценарии `failover` и `sync-failover` повторены на базе 100,47–101,17 ГиБ с предусловием `e2e.dataset` и `database_size_gib` в каждом отчёте. T0 — удаление пода без grace-периода, времена в секундах:

| Вариант | БД, ГиБ | Primary до → после | Первая запись через сервис | Через pgBouncer | Healthy | Sync-реплика: первая запись / снова одна / healthy | Sync-реплика после |
|---|---|---|---|---|---|---|---|
| `cnpg` | 100,67 | `cnpg-1` → `cnpg-2` | 34,7 | 39,5 | 85,8 | 4,7 / 24,4 / 33,4 | `cnpg-1` (victim), на время отказа `cnpg-3` |
| `zalando` | 101,17 | `zalando-1` → `zalando-0` | 3,9 | 7,9 | 46,2 | 4,0 / 41,1 / 50,0 | `zalando-2` (victim) → sync перешла на `zalando-1` |
| `percona` | 100,65 | `percona-instance1-4hs8-0` → `percona-instance1-lzz2-0` | 8,8 | 13,7 | 52,8 | 5,3 / 47,2 / 56,4 | `percona-instance1-4hs8-0`; вернувшаяся `pq4r-0` — async |
| `stackgres` | 100,47 | `stackgres-1` → `stackgres-0` | 4,2 | 8,3 | 17,9 | 5,3 / 72,1 / 81,6 | `stackgres-1`; sync перешла на `stackgres-2` |

У всех четырёх оба сценария прошли: primary сменился, запись возобновилась, кластер вернулся к healthy, ровно одна sync-реплика снова отделена от primary, подтверждённые строки не потеряны. У `stackgres` sync-реплика после удаления вернулась на `stackgres-1` в другой зоне и стала async, sync перешла на `stackgres-2`; у `percona` sync перешла на `percona-instance1-4hs8-0` после пересоздания пода; у `zalando` sync после удаления `zalando-2` перешла на `zalando-1`, а пересозданная `zalando-2` вернулась async. Первый прогон `failover` и `sync-failover` для `zalando` на 100 ГиБ упал по инварианту `healthy`: после удаления primary реплика `zalando-2` осталась в `starting` на старой timeline. `pg_rewind` завершился, но восстановление ждало уже удалённый сегмент `000000050000001A000000BD`; при `wal_keep_size = 128MB` расстояния checkpoint → redo (~192 МиБ) не хватило. На стенде в живой CR `zalando` временно выставлен `wal_keep_size = 2GB`, реплика переинициализирована полным `pg_basebackup` (около 33 минут на 100 ГиБ), после чего оба сценария прошли; это ограничение и его обход описаны в [docs/limitations.md](limitations.md).

**RPO под нагрузкой на БД 100 ГиБ.** `run.py rpo` на базе 100,08–100,10 ГиБ: 16 постоянных потоков напрямую через сервис primary, payload 1024 байта, запись 180 секунд, удаление пода primary и сверка подтверждённых `seq` с таблицей:

| Вариант | БД, ГиБ | Primary до → после | Первая запись, с | Healthy, с | Подтверждено | Потеряно / in_doubt | Ошибки клиентов | Макс. лаг до отказа, с | Двойной primary, с |
|---|---|---|---|---|---|---|---|---|---|
| `cnpg` | 100,10 | `cnpg-1` → `cnpg-2` | 34,4 | 60,1 | 75 527 | 0 / 0 | connection 1 092, timeout 5 | 0,005 | 0 |
| `zalando` | 100,10 | `zalando-0` → `zalando-1` | 8,0 | 22,0 | 67 383 | 0 / 0 | connection 43 | 0,007 | 0 |
| `percona` | 100,09 | `percona-instance1-4hs8-0` → `percona-instance1-pq4r-0` | 8,6 | 22,9 | 69 238 | 0 / 0 | connection 40 | 0,006 | 0 |
| `stackgres` | 100,09 | `stackgres-1` → `stackgres-2` | 4,2 | 30,2 | 76 936 | 0 / 0 | connection 49, read_only 2 | 0,009 | 0 |

Подтверждённые строки не потеряны (`lost_total = 0`, `in_doubt_total = 0`), подтверждений на старом primary после повышения нового нет, перезапусков и `Pending`-подов после сценария нет. Скорость подтверждённой записи 876–1 405 строк/с; у CloudNativePG дольше всех шла первая запись (34,4 с) и готовность (60,1 с).

**Отказ primary через `transaction`-пулер на БД 100 ГиБ.** `run.py pool-mode --pool-mode transaction` на тех же заполненных базах: пробы поведения пулера и удаление primary под записью через пулер (4 потока, payload 1024 байта). В `transaction` у всех четырёх клиенты видят `temp_table`, `cursor_with_hold`, `prepared_statement` и `listen_channels`, но не `application_name`; в `session` утечек нет.

| Вариант | БД, ГиБ | `first_write_s` | `recovery_s` | Ошибки клиентов | Подтверждено / потеряно / in_doubt | Двойной primary, с |
|---|---|---|---|---|---|---|
| `cnpg` | 100,67 | 48,4 | 61,4 | 492: connection 487, timeout 5 | 13 755 / 0 / 0 | 0 |
| `zalando` | 101,17 | 19,1 | 24,4 | 78: connection 73, timeout 5 | 8 015 / 0 / 0 | 0 |
| `percona` | 100,65 | 4,0 | 20,6 | 5: connection 5 | 11 873 / 0 / 0 | 0 |
| `stackgres` | 100,47 | 9,1 | 19,4 | 25: connection 22, read_only 3 | 12 665 / 0 / 0 | 0 |

Во всех прогонах `lost_total = 0`, `in_doubt_total = 0`, окно двух primary нулевое. До начала сценария `database_size_gib` проверялся предусловием `e2e.dataset` и попал в отчёт каждого сценария; отчёты лежат в `e2e/artifacts/162-*100*/`.

## Актуальность версий

Фиксируйте в таблице: версию сервера из `SHOW server_version`, версию чарта (`helm list`), дату релиза образа и дату последнего коммита оператора. Отдельно отметьте, как быстро вендор подтягивает CVE и новые мажорные версии.

| Компонент | В стенде | Актуально | Что в релизе |
|---|---|---|---|
| PostgreSQL | 18.7 (у Zalando — 18.3) | 18.7 | 18.7 — релиз 2026-11-12 |
| [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) | 1.31.0 | 1.31.0 | релиз 2026-12-10; в стенде образ `18.7-system-trixie` закреплён; `CONNECT` отозван у `PUBLIC`, `lab` владеет базой |
| [Zalando Postgres Operator](https://github.com/zalando/postgres-operator) | 2.0.3, [Spilo](https://github.com/zalando/spilo) 18:4.1-p2 | 2.0.3 | релиз 2026-10-02; Spilo собран с PostgreSQL 18.3; отдельного тега на 18.7 нет |
| [Percona Operator for PostgreSQL](https://github.com/percona/percona-postgresql-operator) | 3.1.1, образ 18.7.1-3, pgBouncer 1.26.1-5 | 3.1.1 | релиз 2026-12-01; исправление pause/resume pgBouncer 1.26 |
| [StackGres](https://github.com/ongres/stackgres) | 1.19.8, образ `patroni` 4.1.5-pg18.7-build-6.60 | 1.19.8 | релиз 2026-12-17; PostgreSQL 18.7 доступен с 1.19.6 |

У всех вариантов, кроме Zalando, PostgreSQL 18.7; у Zalando 18.3. Расхождение по вине вендора одно: у [Zalando](https://github.com/zalando/postgres-operator) точный минор задаёт сборка [Spilo](https://github.com/zalando/spilo), а не тег оператора. `spilo-18:4.1-p2` — это 18.3, хотя версия PostgreSQL в CR указывается мажором `18`; отдельного тега на 18.7 нет. У вендора открыты запросы на новые образы: [#1244](https://github.com/zalando/spilo/issues/1244) (CVE-2026-116304, исправлен в 18.7) и [#1215](https://github.com/zalando/spilo/issues/1215) (CVE-2026-15742). [Percona](https://github.com/percona/percona-postgresql-operator) 3.1.1 работает на upstream 18.7, у [StackGres](https://github.com/ongres/stackgres) 1.19.8 тоже 18.7.

## E2E-прогон

Сценарии из раздела «Сценарии сравнения» собраны в скрипты `e2e/`. Зависимостей кроме `kubectl`, `helm` и `yc` (нужен для `backup` и `zone-outage`) нет: только стандартная библиотека Python 3.11+. Стенд должен быть уже поднят, имя кластера по умолчанию `postgres-lab-e2e` (суффикс `-e2e` — обещание, что стенд одноразовый).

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

По умолчанию скрипты работают с копией `a` (`postgresql-lab-a`), контрольная копия `b` (`postgresql-lab-b`) остаётся без трафика; выбор задаётся `--copy a|b|a,b`. Совместную работу двух копий проверяет `python3 run.py coexistence` (42 пода данных и пулеров плюс 4 пода операторов, 480 ГиБ PVC), а `load` на копии `a` дополнительно проверяет изоляцию копии `b`.

`all` запускает только `install`, `collect`, `failover` и `sync-failover`; сценарии с нагрузкой, изменением данных или разрушительными действиями (`rpo`, `load`, `pool-mode`, `pvc-expand`, `data-prep`, `drain`, `zone-outage`, `backup`, `sync-commit`, `lag-failover`, `soak`) вызываются отдельно.

Отчёт (`report.json` и `report.md`) пишется в `e2e/artifacts/<run_id>/` (каталог в `.gitignore`). Подробное описание команд, флагов и переменных окружения — в [`e2e/README.md`](../e2e/README.md).

Манифесты проверяются и без кластера: `scripts/validate-manifests.sh` сначала прогоняет `yamllint`, затем `kubeconform -strict` по схемам Kubernetes 1.35 и CRD из `datreeio/CRDs-catalog` для `operators/` и `monitoring/`. Ресурсы без схемы в каталоге (часть CRD Percona и StackGres) уходят в `skipped`, гейт стоит на `invalid = 0`. Тот же скрипт запускает GitHub Actions на pull request и push; второй job рендерит четыре чарта через `helm template` и проверяет результат, но он не блокирующий — ему нужна сеть до helm-репозиториев.

## Состав подов, spread, PDB и ресурсы

Четыре варианта — четыре оператора. [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator), [Percona](https://github.com/percona/percona-postgresql-operator) и [StackGres](https://github.com/ongres/stackgres) управляют кластером через CR (Custom Resource) и переключают лидера сами. Пулер есть у всех четырёх, и у каждого он родной: отдельный CR `Pooler` у CloudNativePG, секция `connectionPooler` в CR кластера у Zalando, `proxy.pgBouncer` у Percona и sidecar `pgbouncer` в поде с базой у StackGres.

| Вариант | Поды с данными | Всего подов |
|---|---|---|
| [`cnpg`](https://github.com/cloudnative-pg/cloudnative-pg) — оператор CloudNativePG 1.31.0 | 3 | 6 (3 PostgreSQL + 3 pgBouncer) |
| [`zalando`](https://github.com/zalando/postgres-operator) — оператор Zalando 2.0.3, Spilo + Patroni | 3 | 6 (3 PostgreSQL + 3 pgBouncer) |
| [`percona`](https://github.com/percona/percona-postgresql-operator) — оператор Percona 3.1.1, PGO-форк + Patroni | 3 | 6 (3 PostgreSQL + 3 pgBouncer) |
| [`stackgres`](https://github.com/ongres/stackgres) — оператор StackGres 1.19.8, Patroni + sidecar-контейнеры | 3 | 3 (PgBouncer и служебные контейнеры в поде с базой) |

Версии PostgreSQL в стенде: у `cnpg` — 18.7, у `zalando` — 18.3 (Spilo 18:4.1-p2; у вендора открыт [запрос на обновление образа](https://github.com/zalando/spilo/issues/1244)), у `percona` — 18.7.1, у `stackgres` — 18.7.

У всех четырёх вариантов три пода с данными (primary и две реплики), автоfailover и pgBouncer. Три варианта с отдельными пулерами занимают по 6 подов (18 вместе), [StackGres](https://github.com/ongres/stackgres) — 3, где PgBouncer работает sidecar (всего 21 под, плюс по одному поду каждого оператора в своих namespace).

Строгий зональный spread для подов с данными задан в CR у всех четырёх вариантов: у [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Percona](https://github.com/percona/percona-postgresql-operator), [StackGres](https://github.com/ongres/stackgres) и [Zalando](https://github.com/zalando/postgres-operator) (`topologySpreadConstraints`).

Режим `session` выбран для одинаковых условий замера. `transaction` даёт настоящее мультиплексирование, но ломает состояние сессии и подготовленные выражения — это отдельный сценарий.

В режиме `session` 240 клиентов нагрузочного профиля требуют не меньше 240 серверных соединений; во всех вариантах в PgBouncer пул задан про запас — 270.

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

Зачем Envoy: PgBouncer в поде StackGres слушает Unix-сокет, а не TCP-порт на pod IP, поэтому Service `stackgres:5432` попадает в сетевой вход пода — Envoy, который принимает соединение и передаёт его локальному PgBouncer по сокету. Подробнее — в [архитектуре StackGres](https://stackgres.io/doc/latest/intro/architecture/).

Пула меньше 90 серверных соединений на под PgBouncer (и меньше 270 у единственного PgBouncer в StackGres) на профиль из 240 клиентов не хватает: клиенты получают `query_wait_timeout` и обрывы.

Результаты отдельного прогона в этом режиме — в разделе [«Режим пулера: session и transaction»](#режим-пулера-session-и-transaction).

Для сравнения выбран PostgreSQL 18.7 — последний минор ветки 18 (релиз 2026-11-12): в стенде образ [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) 1.31 закреплён на 18.7, [Spilo](https://github.com/zalando/spilo) собран с 18.3, у [Percona](https://github.com/percona/percona-postgresql-operator) 3.1.1 запущен 18.7 (образ 18.7.1-3), а [StackGres](https://github.com/ongres/stackgres) 1.19.6+ поставляет 18.7. Сравнение версий в стенде и актуального upstream вынесено в раздел «Актуальность версий».

## Состав подов

Поды с данными и поды пулера — разные уровни: у CloudNativePG, Zalando и Percona пулер это отдельные поды, у StackGres — sidecar в поде с базой. Поэтому spread и PDB ниже разведены по двум таблицам: одна описывает поды PostgreSQL, вторая — пулер.

**Разложение по зонам — поды PostgreSQL.** Во всех вариантах `whenUnsatisfiable: DoNotSchedule` и `maxSkew: 1`.

| Вариант | Механизм | `topologyKey` |
|---|---|---|
| `cnpg` | `topologySpreadConstraints`, две записи | `topology.kubernetes.io/zone`, `kubernetes.io/hostname` |
| `zalando` | `topologySpreadConstraints`, две записи | `topology.kubernetes.io/zone`, `kubernetes.io/hostname` |
| `percona` | `topologySpreadConstraints`, две записи | `topology.kubernetes.io/zone`, `kubernetes.io/hostname` |
| `stackgres` | `topologySpreadConstraints` по зоне; anti-affinity по хосту даёт профиль `production` (значение по умолчанию, в CR не задано) | `topology.kubernetes.io/zone` |

Строгий spread (`whenUnsatisfiable: DoNotSchedule`, `maxSkew: 1`) запрещает сажать больше одного пода данных в одну из трёх зон кластера, поэтому три пода ложатся по одному в зоне; при отказе зоны под остаётся `Pending`, потому что его зональный PVC привязан к той же зоне и не монтируется в других. Подробнее — в разделе «Отказ пода, узла и зоны».

**Разложение по зонам — пулер.**

| Вариант | Механизм | `topologyKey` | `whenUnsatisfiable` | `maxSkew` |
|---|---|---|---|---|
| `cnpg` | `topologySpreadConstraints` | `topology.kubernetes.io/zone` | `DoNotSchedule` | 1 |
| `zalando` | ограничения по зоне нет: оператор не прокидывает `spec.topologySpreadConstraints` в Deployment пулера ([#3273](https://github.com/zalando/postgres-operator/issues/3273)), все три реплики могут оказаться в одной зоне | — | — | — |
| `percona` | `podAntiAffinity` с `requiredDuringSchedulingIgnoredDuringExecution` только по зоне, без хоста | зона | — (anti-affinity) | — |
| `stackgres` | отдельных подов нет: PgBouncer — sidecar в поде с базой и наследует его планирование | `topology.kubernetes.io/zone` | `DoNotSchedule` | 1 |

У пулера нет PVC, поэтому после отказа зоны под пересоздаётся в живой зоне и не остаётся `Pending`; исключение — Zalando, где spread в Deployment пулера не применяется. Подробнее — в разделе «Отказ пода, узла и зоны».

**PDB — поды PostgreSQL.** Бюджет ограничивает только добровольное вытеснение при `drain`; к отказу зоны он не относится.

| Вариант | Кто создаёт | Поле | Значение | Селектор |
|---|---|---|---|---|
| `cnpg` | оператор, два PDB | `minAvailable` | реплики — `instances - 2` (1 при трёх подах), primary — 1 | `cnpg.io/cluster: cnpg`; у primary дополнительно `cnpg.io/instanceRole: primary` |
| `zalando` | оператор, два PDB | `minAvailable` / `maxUnavailable` | primary — 1, критические операции — 0 | `spilo-role: master`; `critical-operation: "true"` |
| `percona` | PGO | `minAvailable` | 1 | `postgres-operator.crunchydata.com/cluster: percona`, `postgres-operator.crunchydata.com/data: postgres` |
| `stackgres` | отдельный манифест | `maxUnavailable` | 1 | `app: StackGresCluster`, `stackgres.io/cluster-name: stackgres`, `stackgres.io/cluster: "true"` |

**PDB — пулер.** Бюджет ограничивает только добровольное вытеснение при `drain`; к отказу зоны он не относится.

| Вариант | Кто создаёт | Поле | Значение |
|---|---|---|---|
| `cnpg` | отдельный манифест | `maxUnavailable` | 1 |
| `zalando` | отдельный манифест | `maxUnavailable` | 1 |
| `percona` | PGO из `proxy.pgBouncer.minAvailable` | `minAvailable` | 2 |
| `stackgres` | отдельных подов нет: PgBouncer — sidecar и вытесняется вместе с подом, поэтому наследует PDB подов с базой | `maxUnavailable` | 1 |

Класс хранения задан явно — `yc-network-ssd`: default StorageClass в кластере `yc-network-hdd`, и без явного класса диски всех вариантов оказались бы на HDD. У операторов PVC — на каждый под с данными; пулеру диск не нужен.

Образы закреплены тегом или digest — плавающих `latest` нет. [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg), [Zalando](https://github.com/zalando/postgres-operator) и [Percona](https://github.com/percona/percona-postgresql-operator) фиксируют тег или тег сборки Spilo, [StackGres](https://github.com/ongres/stackgres) — тегом сборки `patroni` (`v4.1.5-pg18.7-build-6.60`), внутри которой лежат PostgreSQL и Patroni.

[Bitnami-чарты](https://github.com/bitnami/charts/tree/main/bitnami/postgresql) в стенд сознательно не входят: их образы публикуются только как `latest`, без неизменяемых версий в основном репозитории. [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/postgres) не форк [Bitnami](https://github.com/bitnami/charts/tree/main/bitnami/postgresql) и работает на официальном образе `docker.io/postgres` — он исключён по другой причине: повторяет профиль `bitnami/postgresql` без failover (см. «Какие проекты не тестируются и почему»).

**Отличительные функции.** Часть возможностей в стенде есть только у одного варианта:

- `zalando` — PDB `maxUnavailable: 0` для критических операций (`postgres-zalando-critical-op-pdb`);
- `percona` — PDB пулера оператор создаёт сам из `proxy.pgBouncer.minAvailable` в CR, у остальных бюджет пулера задан отдельным манифестом или покрыт общим PDB;
- `stackgres` — PgBouncer работает sidecar в поде с базой, отдельных подов пулера нет; PVC удаляются вместе с CR.

## Сводка по операторам в Kubernetes

| Вариант | PG в стенде | TPS на 100 ГиБ (`service` / `pgbouncer`) | Отказ primary через `transaction`-пулер на 100 ГиБ | Бэкап / primary клона 50 → 100 ГиБ, с | Ключевая особенность в K8s |
|---|---|---|---|---|---|
| `cnpg` | 18.7 | 13 069,1 / 10 806,0 | 48,4 с запись / 61,4 с recovery, 0 потерь | 1 549,7 / 1 269,4 → 2 779,9 / 1 838,9 | без Patroni, `ALTER SYSTEM` запрещён, отдельный `Pooler` CR + PDB манифестом |
| `zalando` | 18.3 | 10 383,9 / 9 226,1 | 19,1 с запись / 24,4 с recovery, 0 потерь | 1 296,3 / 1 233,3 → 1 951,1 / 1 791,7 | Patroni + Spilo; нет spread (`#3273`) и PDB (`#3274`) у пулера |
| `percona` | 18.7.1 | 9 601,0 / 8 763,2 | 4,0 с запись / 20,6 с recovery, 0 потерь | 1 224,6 / 1 467,1 → 1 889,6 / 2 206,9 | инкрементальный pgBackRest; нужен `server_login_retry: "1"` (`#1850`) |
| `stackgres` | 18.7 | 11 265,1 (sidecar) | 9,1 с запись / 19,4 с recovery, 0 потерь | 1 259,9 / 1 279,5 → 1 894,2 / 1 856,1 | sidecar PgBouncer через Envoy; PVC удаляются вместе с CR |

- **`cnpg`** — если нужен нативный контроллер без Patroni, предсказуемое обновление миноров PostgreSQL и строгий запрет `ALTER SYSTEM`.
- **`zalando`** — если уже используется Patroni/Spilo и важна скорость переключения, но нужен ручной PDB для пулера и не критичен один под пулера без зонального spread.
- **`percona`** — если приоритетны инкрементальные бэкапы pgBackRest и встроенный PDB пулера, с учётом настройки `server_login_retry: "1"`.
- **`stackgres`** — если удобен единый под с sidecar PgBouncer/Envoy без отдельного Deployment пулера и требуется явное управление жизненным циклом PVC.

## Ответы на вопросы стенда

**1. Переживают ли все четыре варианта отказ primary, и с каким окном записи?**  
Да, все четыре восстанавливают запись сами. Через `transaction`-пулер (`run.py pool-mode`) первая запись после удаления primary проходит за 4,7–40,7 с (`percona` 4,7 с, `zalando` 8,5 с, `stackgres` 32,5 с, `cnpg` 40,7 с), под нагрузкой на БД 50 ГиБ через сервис (`run.py rpo`) — за 17,0–35,0 с (`zalando` 17,0 с, `stackgres` 19,3 с, `percona` 25,0 с, `cnpg` 35,0 с). При удалении sync-реплики первая запись проходит за 4,6–19,9 с, а кластер снова сходится к одной sync-реплике за 14,0–28,0 с. На БД 100 ГиБ через `transaction`-пулер первая запись проходит за 4,0–48,4 с, recovery — за 19,4–61,4 с; при удалении sync-реплики первая запись — за 4,0–5,3 с, сходимость к одной sync-реплике — за 24,4–72,1 с. Во всех прогонах `pool-mode`, `rpo` и `node-fence` окно двух primary нулевое (`0 с`, `acked_on_old_after_promotion = 0`); при изоляции primary от API server (`./chaos/run.sh node-fence cnpg primary`) старый primary отказывает в записи через 97 с, а сервис восстанавливается через 1 с после снятия правил.

**2. Теряются ли подтверждённые записи при отказе primary под нагрузкой?**  
Нет. Подтверждённые записи при отказе primary под нагрузкой не теряются (`lost_total = 0` и в `rpo` на БД 50 ГиБ, и в `pool-mode`; у Percona в `rpo` на 50 ГиБ 7 записей попали в `in_doubt`, но фактически сохранились в таблице; на 100 ГиБ у всех четырёх `lost_total = 0` и `in_doubt_total = 0`): `run.py rpo` держит постоянные соединения и сверяет подтверждённый `seq` с фактически записанным, а строгая синхронная репликация останавливает запись без sync-реплики. RPO 0 при этом — контракт клиента, а не свойство кластера: `SET synchronous_commit = local` или `off` позволяет сессии закоммитить, не дождавшись sync-реплики. Проверка `run.py sync-commit` показывает границу: у Zalando, Percona и StackGres сессия с `local` коммитит за 1,9 с, а сессия с дефолтным `on` висит в `wait_event = SyncRep`; у CloudNativePG `local` тоже принимается, но `ALTER SYSTEM` запрещён, поэтому остановку записи там показать нельзя.

**3. Переживает ли кластер отказ узла и отказ зоны и возвращается ли в норму сам?**  
Да, пока доступен control plane. Отказ одного узла — это не отказ зоны: зона остаётся живой, и поды переезжают на другой узел той же зоны. При отказе железа зоны под с зональным PVC остаётся `Pending` до возврата зоны: `run.py zone-outage` выключает `auto_repair`, останавливает ВМ зоны, фиксирует `Pending`, возвращает узлы и проверяет вход реплик в кластер без ручного удаления PVC. Отказ зоны с мастером стенд не покрывает — API server уходит вместе с зоной, и автоматического повышения не будет ни у одного варианта. Сетевой `zone-partition` — отдельный сценарий и отказом зоны не считается.

**4. Не становится ли пулер узким местом, и что меняет режим `transaction`?**  
Пропускной способности пулер не добавляет: на БД 100 ГиБ одиночные INSERT через pgBouncer дали меньше TPS, чем прямой сервис, — −17,3 % у CloudNativePG, −11,1 % у Zalando и −8,7 % у Percona; у StackGres отдельного пути нет, PgBouncer у него sidecar. В режиме `session` пул обязан покрывать всех клиентов — 90 серверных соединений на под (270 у StackGres); в `transaction` бизнес-транзакции дают практически тот же TPS (от −7,0 % у StackGres на сервисе до +0,7 % у Zalando через пулер), а пул 30–40 серверных соединений на под обслуживает 240 клиентов (при 20 TPS падает на 24–45 %). Отдельная цена — окно восстановления: у Percona с `server_login_retry: "1"` запись через пулер восстанавливается позже прямого сервиса; настройка сокращает окно, но не убирает его, пока upstream не заменит ретрай на `RECONNECT` по колбэку Patroni. `transaction` даёт мультиплексирование, но состояние остаётся на серверном соединении: на стенде в `pool-mode` следующий клиент видит временную таблицу, курсор `WITH HOLD`, подготовленный запрос и `LISTEN`-канал (`server_reset_query_always = 0`).

**5. Какой вариант быстрее на одинаковом профиле и где упирается стенд?**  
На прямом пути к primary на БД 100 ГиБ TPS 9 601,0–13 069,1: быстрее всех CloudNativePG (13 069,1), затем StackGres (11 265,1), Zalando (10 383,9) и Percona (9 601,0); исторические 600-секундные замеры на пустой БД (7 823,8–9 152,7) лежат в отдельном разделе [benchmarks.md](benchmarks.md#замеры-до-issue-162-декабрь-2026-без-фиксации-размера-бд). Разница отражает не только движок: у всех четырёх включена строгая синхронная репликация, а настройки WAL и checkpoint операторы задают сами. Узкое место — процессор пода с primary: 89 % лимита у CloudNativePG, 73 % у Zalando, 60 % у Percona и 53 % у StackGres, а `client_side_limited` равен `False` — генераторы в свой лимит не упираются.

**6. Как операторы ведут себя при плановом `kubectl drain` и что защищает PDB?**  
У [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) и [Zalando](https://github.com/zalando/postgres-operator) PDB лидера запрещает выселение (`disruptionsAllowed: 0`), поэтому `drain` узла с primary встаёт и требует предварительного switchover; у [Percona](https://github.com/percona/percona-postgresql-operator) (`minAvailable: 1` на три пода) и [StackGres](https://github.com/ongres/stackgres) (`maxUnavailable: 1` отдельным манифестом) eviction разрешён и лидера переключает Patroni. У пулеров бюджет `maxUnavailable: 1` во всех четырёх вариантах: у CloudNativePG и Zalando он добавлен отдельными манифестами, у Percona оператор ставит `minAvailable: 2` из CR, у StackGres PgBouncer работает sidecar под общим PDB. PDB ограничивает только добровольное вытеснение и не участвует в отказе зоны.

**7. Сколько занимают бэкап, PITR-восстановление и расширение PVC на реальном объёме (50 и 100 ГиБ)?**

Расширение PVC до 80 ГиБ проходит онлайн без потери данных и обрыва записи (`probe_failures = 0`): 57,7–113,8 с у CloudNativePG, Zalando и StackGres и 350,2 с со сменой primary у Percona; до 110 ГиБ на БД 100 ГиБ — 51,6–117,3 с без перезапусков, смены primary и неудачных проб. На БД ~50,1 ГиБ полный бэкап в Yandex Object Storage занимает 20–26 мин (у Percona и StackGres повторный бэкап в тот же префикс инкрементальный, +0,002 ГиБ), восстановление primary по PITR — 21–24 мин, готовность реплики клона — 43–62 мин суммарно (22–38 мин после масштабирования); при отказе primary под нагрузкой на 50 ГиБ `lost_total = 0`. На БД 100,1 ГиБ бэкап занимает 31,5–46,3 мин, primary клона готов через 29,9–36,8 мин, реплика — через 64,8–94,1 мин суммарно, потерь подтверждённых строк нет (`lost_total = 0`, `in_doubt_total = 0`). Ограничения: расширение PVC необратимо, 12 дисков по 80 или 110 ГиБ упираются в квоту зоны и требуют последовательного клонирования, а откат патчей бэкапа пересоздаёт поды данных.

**8. Насколько актуальны версии PostgreSQL и операторов в стенде?**  
В стенде закреплён PostgreSQL 18.7. CloudNativePG 1.31.0, Percona 3.1.1 и StackGres 1.19.8 работают на 18.7. Отстаёт только Zalando 2.0.3: образ [Spilo](https://github.com/zalando/spilo) (`spilo-18:4.1-p2`) собран с PostgreSQL 18.3, и отдельного тега на 18.7 у вендора нет.

**9. Какие гарантии стенд не проверяет?**  
Потерю региона и самого диска: бэкап, PITR и восстановление клона на БД 50 ГиБ проверены на живом стенде, но переключение на бэкап в другом регионе и восстановление после отказа диска в живом сценарии не выполнялись. Также не проверяются отказ зоны с control plane и длительная деградация на многочасовом профиле. RPO при отказе железа зоны измеряется в составе `zone-outage` при остановке ВМ зоны. Отказ сети зоны (`zone-partition`) — это проверка потери связи primary с репликами, а не отказ зоны.
