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

**При `--delay 300ms`.** На `cnpg` максимальный `replay_lag` — 0,98 с, окно записи через пулер — 51,3 с, восстановление — 127,1 с, потерянных подтверждённых строк — 0, `acked_on_old_after_promotion = 0`. На `zalando` максимум — 1,22 с: Patroni повышает реплику примерно через 23 с, окно записи — 25,0 с, восстановление — 48,1 с, 41 ошибка `read_only` (клиент пытается писать в уже понижённый primary), потерянных подтверждённых строк — 0. Порог `maximum_lag_on_failover` в 1 MiB за 60 с задержки не превышен, поэтому отказа от повышения нет; чтобы воспроизвести именно отказ Patroni, нужен больший лаг или потеря пакетов, а не 300 мс.
