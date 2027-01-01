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
