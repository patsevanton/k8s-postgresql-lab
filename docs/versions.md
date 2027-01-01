# Версии и функциональность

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

**Версии сервера** (`SHOW server_version`; `shared_buffers` / `max_connections` — значения из манифестов: 1GB / 400 у всех четырёх):

| Вариант | Версия | `shared_buffers` / `max_connections` |
|---|---|---|
| `cnpg` | 18.7 (Debian 18.7-1.pgdg13+5) | 1GB / 400 |
| `zalando` | 18.3 (Ubuntu 18.3-1.pgdg22.04+1) | 1GB / 400 |
| `percona` | 18.7, Percona Server for PostgreSQL 18.7.1 | 1GB / 400 |
| `stackgres` | 18.7 (OnGres 18.7-build-6.60) | 1GB / 400 |

**Запись и чтение.** Все четыре варианта проходят `CREATE TABLE`, `INSERT` и `SELECT count(*)` через пулер. У всех четырёх в `pg_stat_replication` одна `sync`- и одна `async`-запись при строгой синхронной репликации.

## Актуальность версий

Фиксируйте в таблице: версию сервера из `SHOW server_version`, версию чарта (`helm list`), дату релиза образа и дату последнего коммита оператора. Отдельно отметьте, как быстро вендор подтягивает CVE и новые мажорные версии.

| Компонент | В стенде | Актуально | Что в релизе |
|---|---|---|---|
| PostgreSQL | 18.7 (у Zalando — 18.3) | 18.7 | 18.7 — релиз 2026-11-12 |
| [CloudNativePG](https://github.com/cloudnative-pg/cloudnative-pg) | 1.31.0 | 1.31.0 | релиз 2026-12-10; в стенде образ `18.7-system-trixie` закреплён; `CONNECT` отозван у `PUBLIC`, `lab` владеет базой |
| [Zalando Postgres Operator](https://github.com/zalando/postgres-operator) | 2.0.3, [Spilo](https://github.com/zalando/spilo) 18:4.1-p2 | 2.0.3 | релиз 2026-10-02; Spilo собран с PostgreSQL 18.3; отдельного тега на 18.7 нет |
| [Percona Operator for PostgreSQL](https://github.com/percona/percona-postgresql-operator) | 3.1.1, образ 18.7.1-3, pgBouncer 1.26.1-5 | 3.1.1 | релиз 2026-12-01; исправление pause/resume pgBouncer 1.26 |
| [StackGres](https://github.com/ongres/stackgres) | 1.19.8, образ `patroni` 4.1.5-pg18.7-build-6.60 | 1.19.8 | релиз 2026-12-17; PostgreSQL 18.7 доступен с 1.19.6 |

Расхождение по вине вендора одно: у [Zalando](https://github.com/zalando/postgres-operator) точный минор задаёт сборка [Spilo](https://github.com/zalando/spilo), а не тег оператора. `spilo-18:4.1-p2` — это 18.3, хотя версия PostgreSQL в CR указывается мажором `18`; отдельного тега на 18.7 нет. У вендора открыты запросы на новые образы: [#1244](https://github.com/zalando/spilo/issues/1244) (CVE-2026-116304, исправлен в 18.7) и [#1215](https://github.com/zalando/spilo/issues/1215) (CVE-2026-15742).
