# Chaos Mesh на стенде

Раздел «Отказ пода, узла и зоны» в корневом README описывает отказы вручную.
Chaos Mesh делает их воспроизводимыми: эксперимент — это CR с selector,
duration и статусом, а не последовательность команд в терминале. Здесь
лежат значения Helm и обёртка `run.sh`; сами сценарии остаются в статье,
потому что их результат — часть сравнения вариантов.

## Что ставится

```bash
helm repo add chaos-mesh https://charts.chaos-mesh.org
helm repo update
helm install chaos-mesh chaos-mesh/chaos-mesh \
  --version 2.8.9 -n chaos-mesh --create-namespace \
  -f chaos/values.yaml
kubectl apply -f chaos/rbac-remotecluster.yaml
kubectl -n chaos-mesh rollout status deployment/chaos-controller-manager
kubectl -n chaos-mesh get pods
```

`values.yaml` включает namespace-scoped режим: `clusterScoped: false`,
`controllerManager.targetNamespace: postgresql-lab-a`. Controller-manager видит
только namespace стенда, dashboard и DNS-сервер выключены, `chaos-daemon`
настроен на containerd. ClusterRole чарт всё равно создаёт: заменить его на
Role он не умеет, это ограничение самого чарта, а не стенда.

В 2.8.9 этого мало: кэш controller-manager смотрит cluster-scoped
`RemoteCluster`, а ClusterRole при `clusterScoped: false` не даёт на него
прав. Без `chaos/rbac-remotecluster.yaml` под падает в CrashLoop с
`cannot list resource "remoteclusters" ... at the cluster scope`, и вебхук
отвечает `no endpoints available`. Отдельная ClusterRole только читает
RemoteCluster; Helm-объект она не трогает и переживает `helm upgrade`.

Проверка, что daemon поднялся на всех узлах:

```bash
kubectl -n chaos-mesh get daemonset chaos-daemon
kubectl -n chaos-mesh get pods -l app.kubernetes.io/component=chaos-daemon -o wide
```

## Запуск

```bash
./chaos/run.sh help
./chaos/run.sh pod-kill cnpg
./chaos/run.sh pod-failure zalando 60s
./chaos/run.sh zone-partition ru-central1-a 120s
./chaos/run.sh nlb-disable ru-central1-a 180s
./chaos/run.sh primary-partition percona 120s
./chaos/run.sh node-fence cnpg primary 120s
./chaos/run.sh delay percona 50ms 120s
./chaos/run.sh stress cnpg 120s
./chaos/run.sh status
./chaos/run.sh cleanup
```

Перед `pod-kill`, `primary-partition` и `zone-partition` скрипт печатает
таблицу «под → узел → зона → роль» и отказывается запускать эксперимент,
если у primary нет реплики в другой зоне: иначе изоляция проверяет весь
кластер сразу, а не отказоустойчивость. Для `zone-partition` проверяется,
что изолируемая зона не содержит все поды варианта. Осознанный обход —
флаг `--force`:

```bash
./chaos/run.sh primary-partition cnpg 10s --force
```

Скрипт отказывается работать, если `kubectl config current-context` не
заканчивается на `-e2e`: эксперименты разрушительные. Суффикс можно
переопределить через `CHAOS_CONTEXT_SUFFIX`, namespace — через
`CHAOS_NAMESPACE`.

Длительность принимает `60s`, `2m`, `1h`; число без единицы считается
секундами. После `apply` скрипт ждёт фазу `Finished` у эксперимента, поэтому
команда блокируется на duration плюс запас. Для `pod-kill` ждать почти
нечего: под убивается сразу, дальше скрипт только проверяет статус.

## Сценарии

| Сценарий | Что делает | Что проверять |
|---|---|---|
| `pod-kill <вариант>` | убивает под primary через `PodChaos` `pod-kill` | новый primary, время до первой записи через сервис и пулер, нет двух primary |
| `pod-failure <вариант> [длит.]` | под primary остаётся, но контейнеры заменены на pause | readiness, Lease/Patroni DCS, поведение пулера, возврат после duration |
| `primary-partition <вариант> [длит.]` | изолирует primary от реплик данных и реплики от S3, API server доступен | деградация sync-режима, лаг, `pg_stat_wal_receiver`, остаётся ли один primary |
| `zone-partition <зона> [длит.]` | изолирует сеть подов стенда в зоне от подов в остальных зонах и от S3 | потерю связи primary с репликами, кворум, окно записи, `receive_lsn`/`replay_lsn`, возврат после duration; это **не** отказ зоны |
| `nlb-disable <зона> [длит.]` | выключает зону на Network Load Balancer Traefik через `yc load-balancer nlb disable-zones`; узлы, поды и диски живы, гаснет только внешний трафик | доступность Grafana и vmselect через балансировщик всё окно, отсутствие обрыва записи в базу, возврат зоны в балансировку; это **не** отказ зоны |
| `node-fence <вариант> <узел> [длит.]` | привилегированный под с `hostNetwork` режет на узле исходящий TCP 443/6443 к API server и входящий 5432 от подов реплик (кроме проверяющего); поды и сеть подов живы | отказ записи на старом primary по его IP, окно записи через сервис, окно двух primary по ledger'у (`overlap_seconds`, `acked_on_old_after_promotion`) и по опросу ролей (`max_writable_primaries`, `two_primary_from_s`), возврат после duration |
| `delay <вариант> [задержка] [длит.]` | добавляет latency на всех подах данных варианта | p50/p99 коммита, очередь pgBouncer, таймауты клиентов |
| `stress <вариант> [длит.]` | грузит CPU на primary | троттлинг, продление Lease, ложный failover |

Селекторы primary различаются: у CloudNativePG это `status.currentPrimary`,
у Zalando — метка `spilo-role=master`, у Percona — метка `role=primary`,
у StackGres — метка `role=primary` (в старых версиях Patroni — `role=master`). `run.sh` резолвит
их сам и передаёт в эксперимент явные имена подов, поэтому подмена пода во
время эксперимента не расширяет область поражения.

### WAL-архив и «отставшая» реплика

Если у реплики остаётся доступ к объектному хранилищу, она продолжает
получать WAL через `restore_command`, даже когда streaming-соединение с
primary разорвано. `pg_last_wal_replay_lsn()` при этом растёт, replay lag
около нуля, а `pg_stat_wal_receiver` пуст — проверка «реплика отстала»
врёт. Поэтому `primary-partition` и `zone-partition` дополнительно режут
трафик изолированных подов к S3 отдельным `NetworkChaos` с
`externalTargets`; адрес задаётся `CHAOS_S3_ENDPOINT` (по умолчанию
`storage.yandexcloud.net`) и резолвится в IPv4 перед запуском, потому что
`externalTargets` принимает IP и CIDR, а не hostname. В отчёте фиксируйте оба LSN — `receive_lsn` и
`replay_lsn`, а не только replay lag.

### `zone-partition` — это не отказ зоны

`NetworkChaos partition` меняет только сетевые правила между подами. Узлы
зоны продолжают работать, kubelet продлевает аренды, API server отвечает, а
диски с данными остаются на месте. Поэтому сценарий отвечает на вопрос
«что будет, если primary потеряет связь с репликами в других зонах», а не
«что будет, если зона выключится целиком».

Разница принципиальная:

- Patroni у Zalando и Percona продолжает держать лидерский ключ в
  Kubernetes, поэтому повышения может не быть;
- CloudNativePG видит primary через API и тоже не повышает реплику.

Отказ зоны как железа проверяется отдельно: `yc compute instance stop` с
выключенным `auto_repair`, чтобы узел не пересоздался автоматически. Только
тогда под с зональным PVC останется `Pending`, а кластер потеряет и узел, и
kubelet, и доступ к диску. Результаты этих двух сценариев нельзя смешивать.

### `nlb-disable` — это не отказ зоны

`nlb-disable` — единственный сценарий, который меняет ресурс облака. Зона
выключается не на узлах, а на Network Load Balancer Traefik: `yc
load-balancer nlb disable-zones` перестаёт отдавать внешний трафик на узлы
этой зоны. Узлы, поды, диски и API server при этом живы, поэтому проверяется
не кворум Postgres, а внешний маршрут до Grafana и vmselect и то, что запись
в базу не прерывается.

Перед выключением скрипт печатает раскладку подов Traefik по узлам и зонам и
отказывается запускаться, если реплик меньше двух или все живые реплики стоят
в выключаемой зоне: тогда сценарий проверяет не отказоустойчивость, а
отсутствие внешнего доступа. Обход — `--force`. Зона мастера запрещена: на
NLB это не отказ control plane, и мастер в `ru-central1-d` остаётся
единственной точкой API.

YC принимает изменение зон NLB не чаще раза в две минуты, а `--duration`
считает минуты. Скрипт округляет окно вверх до минуты, а возврат зоны
повторяет с паузой 130 с. Отключение записывается в файл состояния
(`CHAOS_NLB_STATE_FILE`), поэтому `cleanup` вернёт зону, даже если скрипт
упал или его прервали; `trap` на `EXIT`, `INT` и `TERM` делает то же самое
при штатном выходе. Если `enable-zones` не проходит, но зона уже вернулась по
`--duration`, это не ошибка восстановления.

## Чего эти эксперименты не проверяют

- **Отказ зоны как железа.** `NetworkChaos` изолирует сеть, но диски, узлы,
  kubelet и API server остаются на месте. `zone-partition` — это проверка
  сетевой изоляции, а не отказа зоны. `nlb-disable` выключает зону только на
  балансировщике: внешний трафик гаснет, но узлы и поды живы. Потерю зоны
  проверяет `yc compute instance stop` с выключенным `auto_repair`: под с
  зональным PVC останется `Pending`, пока зона не вернётся.
- **Потерю диска.** Ни `PodChaos`, ни `NetworkChaos` не удаляют данные;
  сценарий с потерей диска требует отдельного стенда и бэкапов.
- **Fencing при split-brain.** `primary-partition` рвёт связь primary с
  репликами и S3, но не с API server. Fencing проверяет `node-fence`: он
  режет узлу исходящий трафик к API server и входящий PostgreSQL-трафик от
  реплик, поэтому потерявший Lease primary действительно перестаёт
  принимать записи; это проверяется прямым подключением к старому primary по
  его IP (проверяющий под исключён из правил). `node-fence` работает только с
  доступом к API server с рабочей станции и не входит в регулярный
  `e2e`-прогон. Пока действует изоляция, команда раз в пять секунд считает
  поды с `pg_is_in_recovery() = f` и печатает худший момент
  (`max_writable_primaries`, `two_primary_from_s`). Дополнительно каждая
  прямая и сервисная запись пишется в ledger с `inet_server_addr()`,
  `pg_postmaster_start_time()` и timeline: `overlap_seconds` показывает,
  сколько секунд старый primary подтверждал записи после первого ответа
  нового, а `acked_on_old_after_promotion` — сколько таких записей. Опрос
  ролей этого не видит: к моменту опроса старый под уже может быть понижён,
  хотя клиент только что получил от него подтверждение. Это замер окна двух
  primary из issue #63: старый primary жив и пишет, пока оператор его не
  остановит, а новый уже повышен. Обе проверки завершают эксперимент с
  ошибкой, если окно найдено. Время в ledger'е серверное: при заметном
  расхождении часов узлов `overlap_seconds` искажается, поэтому в отчёт
  выводятся сами epoch'и первого ответа нового primary и последней записи
  старого.
- **Отказ control plane.** Мастер Kubernetes зональный в `ru-central1-d`.
  Если узел зоны `d` выключится, вместе с ним уйдёт API server: это уже
  проверка отказа control plane, а не кворума данных, и автоматического
  повышения в ней не будет. `zone-partition` зоны `d` такого не проверяет:
  он изолирует поды зоны от подов других зон, но API server остаётся
  доступен.

`NetworkChaos` работает через `tc` в network namespace пода. На Cilium в
туннельном режиме VxLAN правила надо проверить отдельно: если `tc` не
видит трафик до инкапсуляции, остаётся cloud-level остановка узла. Для
`pod-failure` нужен доступный pause-образ; в `values.yaml` указан
`registry.k8s.io/pause:3.10`.

## Что записывать в отчёт

До эксперимента и после него снимите одинаковый набор:

```bash
# размещение подов и зоны
kubectl -n postgresql-lab-a get pods -o wide

# лаг и sync-состояние на primary (подставьте свой вариант)
kubectl -n postgresql-lab-a exec <primary> -c postgres -- \
  psql -U postgres -c \
  'SELECT client_addr, state, sync_state, write_lag, flush_lag, replay_lag FROM pg_stat_replication;'

# текущий LSN до отказа
kubectl -n postgresql-lab-a exec <primary> -c postgres -- \
  psql -U postgres -Atc 'SELECT pg_current_wal_lsn();'
```

Для RPO нужен непрерывный писатель с монотонным `seq`: подтверждённый
клиентом максимум сравнивается с фактическим после восстановления. Отдельно
считайте записи, на которые клиент получил ошибку: они не подтверждены, но
могли попасть в WAL. Метрики latency и ошибок снимайте на клиенте, а не на
primary: иначе в них попадёт только серверная часть.

Нагрузочный профиль удобнее снимать до Chaos-эксперимента и повторять его
под тем же экспериментом: `python3 e2e/run.py load --variants <вариант>`
даёт TPS, p50/p95/p99 и лаг, а `chaos/run.sh delay` или `stress` — условия,
в которых эти числа получены. Смешивать baseline без нагрузки с выводом о
p99 под задержкой нельзя.

Готового сборщика метрик в `run.sh` нет: слой Chaos Mesh отвечает за
воспроизводимость отказа, а измерения остаются за `e2e/` и внешним
нагрузочным клиентом. Это сознательно: `PodChaos` не должен зависеть от
формата отчёта.

## Уборка

```bash
./chaos/run.sh cleanup
kubectl -n postgresql-lab-a get podchaos,networkchaos,stresschaos
```

Завершённые CR остаются в namespace до `cleanup` — по ним видно, что именно
применялось. `cleanup` также возвращает зону на NLB, если в файле состояния
осталось отключение от `nlb-disable`. Удаление Chaos Mesh (`helm uninstall
chaos-mesh -n chaos-mesh`) эксперименты не отменяет, поэтому сначала
`cleanup`, потом uninstall.
