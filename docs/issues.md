# Issue

Сгруппировано по проектам: upstream-issue, из-за которых в стенде есть обходы.

**Zalando Postgres Operator**

- [#3273](https://github.com/zalando/postgres-operator/issues/3273) — `connectionPooler.numberOfInstances` создаёт Deployment pgBouncer, но поды пулера не получают `spec.topologySpreadConstraints`: все три реплики могут оказаться на одном узле или в одной зоне. Открыт.
- [#3274](https://github.com/zalando/postgres-operator/issues/3274) — оператор не создаёт PDB для пулера; предложено поле `connectionPooler.podDisruptionBudget`. В стенде PDB добавлен отдельным манифестом. Открыт.
- [#3294](https://github.com/zalando/postgres-operator/issues/3294) — оператор не создаёт `PodMonitor` для экспортёра метрик из sidecar; предложено поле `spec.podMonitor`. В стенде скрейп описан вручную в `monitoring/scrapes.yaml`. Открыт.

**Percona Operator for PostgreSQL**

- [#1850](https://github.com/percona/percona-postgresql-operator/issues/1850) — после смены лидера pgBouncer ждёт `server_login_retry` секунд, клиент получает `FATAL: SSL required`. В стенде обход — настройка `server_login_retry: "1"`; в 3.1.1 исправления нет. Мейнтейнеры выбрали `RECONNECT` по колбэку Patroni вместо меньшего ретрая, до реализации настройка остаётся в CR. Открыт.
- [#1948](https://github.com/percona/percona-postgresql-operator/issues/1948) — оператор не создаёт `PodMonitor` для `postgres_exporter` (экспортёр добавляется sidecar'ом вручную); предложено поле `monitoring.podMonitor`. В стенде скрейп описан вручную в `monitoring/scrapes.yaml`. Открыт.
