# Chaos Mesh

Ручные сценарии выше зависят от человека. [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh) делает отказы воспроизводимыми: эксперимент — это CR с selector, duration и статусом. Установка чарта (namespace-scoped режим для `postgresql-lab-a` на containerd), values и детали обёртки лежат в [`chaos/README.md`](../chaos/README.md).

| Сценарий | Команда | Что проверяет | Критерий |
|---|---|---|---|
| убить primary | `./chaos/run.sh pod-kill cnpg` | выборы, переподключение клиентов, RPO | первая запись через пулер, нет двух primary |
| под недоступен | `./chaos/run.sh pod-failure zalando 60s` | readiness, Lease/DCS, поведение пулера | кластер возвращается, нет split-brain |
| сетевая изоляция подов зоны | `./chaos/run.sh zone-partition ru-central1-a 120s` | потерю связи primary с репликами, кворум, окно записи | запись восстанавливается после снятия; нет двух primary; это не отказ зоны |
| primary без реплик | `./chaos/run.sh primary-partition percona 120s` | деградация sync/async, лаг | нет потери подтверждённого сверх ожидаемого |
| узел без API server | `./chaos/run.sh node-fence cnpg primary 120s` | fencing: старый primary теряет API server и реплики, поды и сеть подов живы | запись на старом primary отклоняется, `acked_on_old_after_promotion = 0`, пишущий primary один, запись через пулер восстанавливается после снятия |
| задержка сети | `./chaos/run.sh delay percona 50ms 120s` | latency коммита, очередь пулера | p99 в заданном бюджете |
| давление CPU | `./chaos/run.sh stress cnpg 120s` | троттлинг, продление Lease | нет ложного failover |
| убрать всё | `./chaos/run.sh cleanup` | — | CR удалены, кластер здоров |

Скрипт отказывается работать, если текущий context не заканчивается на `-e2e`: эксперименты разрушительные. Селекторы primary различаются у вариантов и уже зашиты в `chaos/run.sh`.

**Ограничения.** [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh) проверяет процесс и сеть, но не отказ железа/диска (для отказа зоны нужен `yc compute instance stop` с выключенным `auto_repair`). На [Cilium](https://github.com/cilium/cilium) `NetworkChaos` нужно проверять отдельно: если `tc` в netns пода не срабатывает, остаётся остановка узла. Для `pod-failure` нужен доступный pause-образ, а `IOChaos` в скрипт не включён, потому что путь к `PGDATA` у вариантов разный и ошибка в `path` может повредить данные.

## Деградация сети и отставание реплик

Это не отказ пода и не отказ зоны: primary жив и принимает клиентов, но сеть между ним и репликами деградировала. В [разборе Datadog](https://www.datadoghq.com/blog/engineering/postgresql-ha-kubernetes/) такая деградация привела к тому, что Patroni отказался повышать реплику — `maximum_lag_on_failover` (по умолчанию 1 MiB) превышен у всех кандидатов, и кластер остался без безопасного failover, хотя запись шла.

```bash
cd e2e
python3 run.py lag-failover --variants zalando --delay 300ms
python3 run.py lag-failover --variants cnpg --delay 300ms
```

Сценарий ставит `NetworkChaos` `delay` между подом primary и репликами (клиентский путь не затрагивается), держит постоянную запись и снимает `pg_stat_replication` (`write_lag`, `flush_lag`, `replay_lag`). Затем удаляет primary и измеряет `failover_attempted`, `write_window_s`, `recovery_s` и потери подтверждённых строк по ledger'у. У Patroni при лаге выше порога повышения не происходит: кандидаты не проходят проверку, запись стоит дольше обычного, а после снятия задержки реплики догоняют и кластер сходится. У CloudNativePG аналога `maximum_lag_on_failover` нет: при `synchronous.method: first` и `dataDurability: required` коммиты блокируются, пока sync-реплика отстаёт, поэтому окно записи растёт, а потерь подтверждённого нет. Разница с `zone-outage` в том, что узлы, kubelet, API server и диски живы; разница с `primary-partition` в том, что задержка задаётся в обе стороны и не является строгой изоляцией. Для сценария нужен Chaos Mesh (`chaos/README.md`); без CRD `NetworkChaos` он пишет `skip`, а если эксперимент не перешёл в `AllInjected`, сценарий завершается ошибкой, а не тихим `pass`.

**При `--delay 300ms` (прогон 2027-01-02 на БД 100 ГиБ, `target_gib = 100`).** Результаты всех четырёх вариантов — на [графике деградации сети](../README.md#деградация-сети-кластер-жив-но-писать-может-быть-некому) в README. Максимальный `replay_lag`: `cnpg` — 1,46 с, `zalando` — 2,57 с, `percona` — 7,83 с, `stackgres` — 5,02 с. Окно записи / восстановление: `cnpg` — 63,67 / 470,86 с, `zalando` — 18,94 / 85,79 с, `percona` — 35,51 / 160,69 с, `stackgres` — 58,70 / 125,91 с. У `cnpg` и `percona` primary сменился (`cnpg-1` → `cnpg-2`, `percona-instance1-n5f6-0` → `percona-instance1-7bqp-0`, `failover_attempted = true`); у `zalando` и `stackgres` под с тем же именем вернулся на место, `new_primary = null`, `failover_attempted = false`. Во всех четырёх прогонах `errors = 0`, `lost_total = 0`, `in_doubt_total = 0`, `acked_on_old_after_promotion = 0`, подтверждено 100 791–495 900 строк. Порог `maximum_lag_on_failover` в 1 MiB отказа повышения не воспроизвёл; чтобы проверить именно отказ Patroni, нужен больший лаг или потеря пакетов, а не 300 мс.

## Живой прогон Chaos Mesh на БД 100 ГиБ (2027-01-02)

Все проверки записи идут через пулер, `target_gib = 100`, БД 100,06–100,91 ГиБ. `pod-kill` и `node-fence` запускались на одном стенде; `node-fence` изолирует узел от API server и реплик, поэтому узел становится `NotReady`, а `TaintManagerEviction` удаляет поды на нём (включая поды других вариантов). После каждого эксперимента скрипт ждёт снятия правил и возврата узла в `Ready`.

### `pod-kill`

Скрипт убивает под текущего primary через `PodChaos` `pod-kill`, после `AllInjected=True` до трёх минут пишет через пулер и по ledger'у считает роли и подтверждённые записи; ошибки клиента — это обрывы соединений и переподключения во время выборов.

| Вариант | Убитый primary (узел) | Первая ошибка / запись снова, с | Ошибок клиента | Подтверждено записей | Пишущих primary (max) |
|---|---|---|---|---|---|
| `cnpg` | `cnpg-1` (`rc1d-pg-yvuv`) | 1,77 / 38,86 | 24 | 2 | 1 |
| `zalando` | `zalando-2` (`rc1d-pg-yvuv`) | 1,69 / 5,85 | 1 | 3 | 1 |
| `percona` | `percona-instance1-7bqp-0` (`rc1f-pg-idug`) | без ошибок / 0,52 | 0 | 5 | 1 |
| `stackgres` | `stackgres-0` (`rc1d-pg-yvuv`) | 0,64 / 3,47 | 2 | 2 | 1 |

Во всех четырёх прогонах `writable_primaries = 1`, `max_writable_primaries = 1`: второго пишущего primary не появилось. Дольше всего запись через пулер возвращается у CloudNativePG (38,86 с), у остальных — 0,52–5,85 с.

### `node-fence`

Изоляция узла от API server и реплик на 150 с; запись через пулер и напрямую в старый primary по его IP. Подробный разбор и таблица — в [docs/failover.md](failover.md#отказ-пода-узла-и-зоны). Кратко:

| Вариант | Узел / старый primary | Правила сняты, с | Запись через пулер: ошибка / снова, с | Прямой IP старого primary | `overlap_seconds` / `acked_on_old` | Итог |
|---|---|---|---|---|---|---|
| `cnpg` | `rc1f-pg-idug` / `cnpg-2` | 152 | без ошибок / 1 | отказ через 127 с | 0 / 0 | pass |
| `zalando` | `rc1a-pg-yhew` / `zalando-1` | 151 | без ошибок / 1 | принимал записи всё окно | 0 / 0 | ошибка инварианта |
| `percona` | `rc1d-pg-ogal` / `percona-instance1-n5f6-0` | 150 | без ошибок / 25 | принимал записи всё окно | 0 / 0 | ошибка инварианта |
| `stackgres` | `rc1f-pg-idug` / `stackgres-2` | 153 | ошибка через 150 с / 1 | отказ через 152 с | 143,506 / 36 | ошибка инварианта |

**Вывод.** `node-fence` режет узлу исходящий трафик к API server и входящий PostgreSQL от реплик, но не отключает старый primary от клиентов. CloudNativePG переключил primary на `cnpg-1`, старый primary перестал принимать записи через 127 с. У Zalando и Percona Patroni не понизил старый primary, и он принимал записи всё окно. У StackGres Patroni повысил новый primary, а старый на изолированном узле продолжал подтверждать записи: по ledger'у окно двух primary — 143,506 с, после повышения нового на старом подтверждено 36 записей. Опрос ролей через API этого не видит (`kubectl exec` в под на изолированном узле не проходит), поэтому окно ловит только ledger. Для Patroni-вариантов нужен внешний fencing, который останавливает старый primary или режет ему клиентский трафик.
