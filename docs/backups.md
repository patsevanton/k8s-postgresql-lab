# Бэкапы и восстановление

Стенд проверяет не только отказ, но и полный цикл бэкапа: снять базовый бэкап в объектное хранилище, изменить данные, восстановить кластер на момент сразу после бэкапа и убедиться, что контрольная строка вернулась, а изменение после точки восстановления — нет. Хранилище — S3-совместимый [Yandex Object Storage](https://yandex.cloud/ru/docs/storage/), у каждого оператора свой штатный инструмент.

| Вариант | Бэкап | Восстановление |
|---|---|---|
| `cnpg` | CNPG-I плагин: [Barman Cloud](https://github.com/cloudnative-pg/plugin-barman-cloud) (`ObjectStore` + CR `Backup`) или WAL-G (`BackupConfig` + CR `Backup`) | `bootstrap.recovery` из `externalClusters[].plugin`, PITR по `targetTime` |
| `zalando` | WAL-G в поде мастера: `postgres_backup.sh` + `wal-g backup-push` | `spec.clone` с `timestamp` и `s3_wal_path` |
| `percona` | [pgBackRest](https://github.com/pgbackrest/pgbackrest): CR `PerconaPGBackup` и репозиторий `repo1` | `dataSource.postgresCluster` и `--type=time --target` |
| `stackgres` | WAL-G через `SGObjectStorage`: CR `SGBackup` | `initialData.restore.fromBackup` и `pointInTimeRecovery.restoreToTimestamp` |

Встроенный `barmanObjectStore` в CloudNativePG здесь намеренно не используется: в 1.30 и 1.31 он оставлен для совместимости, а развитие перешло к CNPG-I плагинам. Оба плагина — Barman Cloud и WAL-G — требуют cert-manager, ставятся в namespace оператора (`cnpg-system`) и включаются флагом: два WAL-архиватора на одном кластере не уживаются. Базовой установке (`run.py install`) плагины и S3-ключи не нужны.

**Отличия Barman Cloud и WAL-G.** Базовый цикл — базовый бэкап, WAL-архив, PITR и восстановление в новый кластер — у обоих плагинов одинаковый. Выбор зависит от того, что нужно сверх него: инкрементальные бэкапы и клиентское шифрование есть у WAL-G, поддержка Azure в плагине — у Barman Cloud. `wal-verify`, частичное восстановление и `wal-g copy` живут только в CLI и через CNPG-плагин не выставляются. Плагин сам проверяет непрерывность WAL через `wal-g wal-show` и отражает результат в condition `WALIntegrityCheckPassed` и фазе `BackupConfig` ([исходник](https://github.com/wal-g/cnpg-plugin-wal-g/blob/main/internal/controller/backupconfig_status_controller.go)). У этой проверки есть открытые дефекты: retention удаляет WAL после permanent-бэкапа ([#113](https://github.com/wal-g/cnpg-plugin-wal-g/issues/113)), а при ошибке `wal-show` condition выставляется в `True` ([#114](https://github.com/wal-g/cnpg-plugin-wal-g/issues/114)).

| Возможность | Barman Cloud | WAL-G |
|---|---|---|
| Инкрементальный бэкап | нет, запрос открыт в [plugin-barman-cloud#403](https://github.com/cloudnative-pg/plugin-barman-cloud/issues/403) | да, delta-бэкапы (`WALG_DELTA_MAX_STEPS`), в плагине заявлены full и incremental ([README](https://github.com/wal-g/cnpg-plugin-wal-g)) |
| Шифрование | только серверное: SSE-S3, SSE-KMS, SSE-C и Azure encryption scope; клиентского нет ([cloud_backup.py](https://github.com/EnterpriseDB/barman/blob/release/3.21.0/src/barman/clients/cloud_backup.py)) | клиентское: libsodium, PGP и KMS, в плагине — libsodium ([README](https://github.com/wal-g/cnpg-plugin-wal-g)) |
| Хранилища в плагине | S3, GCS, Azure ([docs](https://cloudnative-pg.io/plugin-barman-cloud/docs/intro/)) | S3 и GCS; Azure есть в ядре WAL-G, но в плагине не планируется ([README](https://github.com/wal-g/cnpg-plugin-wal-g)) |
| Политика хранения | одно окно восстановления (`retentionPolicy: 30d`), GFS-политик нет ([docs](https://cloudnative-pg.io/plugin-barman-cloud/docs/retention/), [#677](https://github.com/cloudnative-pg/plugin-barman-cloud/issues/677)) | `minBackupsToKeep`, `deleteBackupsAfter`, `ignoreForManualBackups`; в CLI — `retain`/`before`/`target` и permanent-метки ([docs](https://github.com/wal-g/wal-g/blob/master/docs/PostgreSQL.md)) |
| Сжатие | gzip, bzip2, lz4, snappy, zstd (xz только для WAL), по умолчанию без сжатия ([docs](https://cloudnative-pg.io/plugin-barman-cloud/docs/compression/)) | lz4, lzma, zstd, brotli, по умолчанию lz4 ([README](https://github.com/wal-g/wal-g)) |
| Проверка целостности | `barman-cloud-check-wal-archive` — проверяет, что WAL-архив пригоден для нового сервера ([исходник](https://github.com/EnterpriseDB/barman/blob/release/3.21.0/src/barman/clients/cloud_check_wal_archive.py)) | `wal-verify integrity`/`timeline` и `--verify` page checksums при бэкапе ([docs](https://github.com/wal-g/wal-g/blob/master/docs/PostgreSQL.md)) |
| Формат и совместимость | совместим со встроенным `barmanObjectStore`: бэкапы in-tree поддерживаются и читаются ([docs](https://cloudnative-pg.io/plugin-barman-cloud/docs/migration/)) | свой формат; тот же WAL-G используется в варианте Zalando |
| Статус плагина | официальный плагин CloudNativePG, замена in-tree | помечен EXPERIMENTAL ([README](https://github.com/wal-g/cnpg-plugin-wal-g)) |

**Хранилище.** Terraform создаёт бакет и отдельный сервисный аккаунт бэкапов со статическим ключом:

```bash
cd terraform
terraform apply
terraform output -raw backup_bucket
terraform output -raw backup_access_key
terraform output -raw backup_secret_key
```

Имя бакета по умолчанию — `<cluster_name>-pg-backups-<folder_id>`, переопределяется переменной `backup_bucket`. У сервисного аккаунта только `storage.editor` на этот бакет, а не на весь каталог. `force_destroy` намеренно не выставлен: `terraform destroy` удаляет кластер стенда, но не бэкапы — бакет нужно очистить вручную. Endpoint — `https://storage.yandexcloud.net`, регион — `ru-central1`, стиль адресации — path-style: Object Storage не поддерживает виртуальный стиль `bucket.endpoint`.

**Параметры и ключи.** Общие для всех четырёх вариантов значения лежат в ConfigMap и Secret `pg-backup-s3`; операторы читают их по-разному (Zalando — через `spec.env`, CloudNativePG — ссылками на Secret, остальные — в CR):

```bash
cp operators/backup/s3-configmap.example.yaml operators/backup/s3-configmap.yaml
cp operators/backup/s3-secret.example.yaml operators/backup/s3-secret.yaml
# подставьте бакет и ключи из terraform output
kubectl apply -f operators/backup/s3-configmap.yaml -n postgresql-lab-a
kubectl apply -f operators/backup/s3-secret.yaml -n postgresql-lab-a
```

Заполненные `s3-configmap.yaml`, `s3-secret.yaml` и `operators/percona/backup-pgbackrest-secret.yaml` в `.gitignore`: имя бакета и ключ в репозиторий не попадают.

**Сценарий.** `e2e` патчит живой CR оператора, снимает бэкап штатным инструментом, пишет строку `id = 2` после точки восстановления, поднимает клон в новый кластер и проверяет, что строка `id = 1` вернулась, а `id = 2` — нет. Исходный `spec` восстанавливается в `finally`, поэтому базовые CR в репозитории не меняются:

```bash
cd e2e
python3 run.py backup --variants cnpg
python3 run.py backup --variants cnpg --cnpg-plugin walg
python3 run.py backup --variants cnpg --restore-size 80Gi
```

Сценарий рассчитан на один вариант за прогон: каждый прогон создаёт клон в хранилище. Отчёт с `backup_s`, `s3_backup_diff`, `wal_archive_s`, `restore_primary_ready_s`, `restore_s` и готовностью реплики клона после масштабирования пишется в `artifacts/<run_id>/`. Это замер времени бэкапа, PITR и готовности primary и реплики (RTO), а не потери подтверждённых строк под нагрузкой: RPO измеряет отдельный сценарий `rpo`. После `finally` патчи бэкапа откатываются, и операторы пересоздают поды данных rolling update'ом; перед следующим сценарием на том же варианте нужно дождаться его готовности.

Живой прогон на БД 50 ГиБ со всеми четырьмя вариантами — в разделе «[Прогон на БД 50 ГиБ](#прогон-на-бд-50-гиб)».

## Прогон на БД 50 ГиБ

Проверка на объёме, близком к реальной базе: диск с данными расширен с 22 до 80 ГиБ, в таблицу `e2e.dataset` залито около 50 ГиБ, затем измерены бэкап, PITR, готовность primary и реплики клона, поведение подов и RPO при отказе primary под нагрузкой.

**Расширение PVC до 80 ГиБ.** Сценарий `pvc-expand --size 80Gi` прогнан на всех четырёх вариантах после расширения до 22 ГиБ; исходные данные на диске сохранились:

| Вариант | `patch_s` | Расширение до 80Gi, с | `df` после, ГиБ | Перезапуски подов | Смена primary | Инварианты |
|---|---|---|---|---|---|---|
| `cnpg` | 0,96 | 113,8 | 78,57 | 0 | нет | pass |
| `zalando` | 0,86 | 57,7 | 78,57 | 0 | нет | pass |
| `percona` | 0,89 | 350,2 | 78,57 | 0 | `percona-instance1-t7ql-0` → `percona-instance1-2wkx-0` | pass |
| `stackgres` | 1,00 | 84,3 | 78,57 | 0 | нет | pass |

Во всех прогонах запись через сервис не прерывалась (`probe_failures` = 0), кворум и streaming-репликация сохранялись, `FileSystemResizePending` после завершения не осталось. У Percona расширение заняло 350 с и primary сменился: оператор пересоздал под с новым именем, но данные и запись сохранились. После расширения 12 дисков с данными занимают 12 × 80 = 960 ГиБ; при квоте 512–640 ГиБ на зону клон восстанавливается с двумя дисками по 80 ГиБ, поэтому restore-прогоны шли последовательно, а не параллельно.

**Наполнение БД 50 ГиБ.**

```bash
cd e2e
python3 run.py data-prep --variants cnpg,zalando,percona,stackgres --target-gib 50
```

`e2e.dataset` — таблица `id bigint primary key, payload text STORAGE EXTERNAL` со строками `repeat(md5(i::text), 250)` (8000 байт на строку). Заливка идёт батчами по 32 768 строк с `synchronous_commit = off` и `wal_compression = zstd`, с ожиданием реплик после каждого батча и перед `ANALYZE` (лаг не более 8 МиБ), чтобы `ANALYZE` не ждал `SyncRep` на отставших репликах. Итог у всех четырёх одинаковый: 6 356 992 строки, `pg_database_size` 50,06–50,09 ГиБ (таблица с TOAST 49,9 ГиБ, индексы 0,13 ГиБ), на диске занято 50,3–54,1 ГиБ (у StackGres больше всего — 53,1–54,1 ГиБ), перезапусков подов нет.

**Бэкап, PITR и готовность клона.** `run.py backup --variants <v> --restore-size 80Gi` снимает базовый бэкап в Object Storage, пишет контрольную строку после точки восстановления, поднимает клон на момент бэкапа (строка после точки отсутствует, контрольная присутствует), затем масштабирует клон с одного инстанса до двух и ждёт настоящей готовности реплики: под Ready, `pg_stat_replication.state = 'streaming'` с непустым `replay_lsn` и отставанием не больше 64 МиБ, `pg_is_in_recovery() = true`.

| Вариант | БД, ГиБ | Бэкап, с | Размер бэкапа в S3, ГиБ | WAL, с / МБ/с | `restore_apply_s` | Primary готов, с | `restore_s` | Реплика: патч / готовность после патча / всего, с |
|---|---|---|---|---|---|---|---|---|
| `cnpg` | 50,14 | 1 549,7 | 0,905 | 3,94 / 4,26 | 2,7 | 1 269,4 | 1 274,5 | 1,0 / 1 496,4 / 2 770,9 |
| `zalando` | 50,12 | 1 296,3 | 2,879 | 3,85 / 4,36 | 2,7 | 1 233,3 | 1 238,1 | 0,9 / 1 336,4 / 2 574,5 |
| `percona` | 50,11 | 1 224,6 | 0,926 (повтор +0,002) | 4,01 / 4,18 | 2,8 | 1 467,1 | 1 472,8 | 1,7 / 2 256,9 / 3 729,7 |
| `stackgres` | 50,13 | 1 259,9 | 1,418 (повтор +0,002) | 4,46 / 3,76 | 2,7 | 1 279,5 | 1 285,4 | 1,0 / 1 482,0 / 2 767,4 |

Размер бэкапа в S3 сильно меньше 50 ГиБ, потому что payload из повторяющегося `md5` хорошо сжимается штатным сжатием инструментов; это не распакованный объём БД. У Percona и StackGres при повторном прогоне в тот же префикс S3 вырос всего на 0,002 ГиБ — pgBackRest и WAL-G сделали инкрементальный бэкап; полные размеры в таблице взяты из первого прогона на пустой префикс (у CloudNativePG и Zalando бэкап каждого прогона полный, 0,905 и 2,879 ГиБ).

Во время бэкапа у всех четырёх перезапусков подов нет, мониторинг не зафиксировал ошибок, максимальный лаг реплик 0,02–0,22 с (у Zalando 0,215 с); у StackGres один сэмпл с `Pending`-подом во время служебного backup-пода. Восстановление первичного инстанса занимает 21–24 мин, реплика клона после масштабирования догоняет и начинает стримить через 22–38 мин (43–62 мин суммарно от начала восстановления): у Percona дольше всех (2 257 с) из-за создания второго пода и `pg_basebackup`, у CloudNativePG и StackGres — около 25 мин. Восстановленные поды во время ожидания PVC были в `Pending`, перезапусков контейнеров нет. После прогона CR и PVC клона удаляются, исходный кластер остаётся healthy; откат патчей бэкапа запускает rolling update подов данных, поэтому перед следующим сценарием на том же варианте нужно дождаться готовности.

**RPO при отказе primary под нагрузкой на БД 50 ГиБ.** `run.py rpo --variants <v>` пишет через сервис 16 потоками с подтверждением каждого `COMMIT`, удаляет под primary и сверяет подтверждённые `seq` с фактически записанными строками:

| Вариант | БД, ГиБ | Первая запись, с | Кластер healthy, с | Подтверждено | Потеряно / in_doubt | Ошибки клиентов | Лаг реплик до отказа, с | Двойной primary, с |
|---|---|---|---|---|---|---|---|---|
| `cnpg` | 50,10 | 35,0 | 62,0 | 72 568 | 0 / 0 | connection 1 138, timeout 5 | 0,006 | 0 |
| `zalando` | 50,09 | 17,0 | 28,3 | 58 345 | 0 / 0 | connection 473, read_only 35, timeout 4 | 0,009 | 0 |
| `percona` | 50,09 | 25,0 | 172,2 | 43 198 | 0 / 7 | connection 453, read_only 48, timeout 80 | 1,536 | 0 |
| `stackgres` | 50,09 | 19,3 | 30,9 | 68 903 | 0 / 0 | connection 81, read_only 23, timeout 48 | 0,006 | 0 |

Подтверждённые строки не потеряны (`lost_total = 0`), подтверждений на старом primary после повышения нового нет (`acked_on_old_after_promotion = 0`), перезапусков подов нет. У Zalando, Percona и StackGres под StatefulSet после удаления пересоздаётся с тем же именем, поэтому `primary_changed = false`, но у Zalando и StackGres в ledger'е виден новый `postmaster_start` и новая timeline; у CloudNativePG primary переехал с `cnpg-1` на `cnpg-2`. У Percona дольше всех шёл возврат к healthy (172 с) и семь записей попали в `in_doubt`: клиент получил ошибку, но строка в таблице оказалась — подтверждённая запись при этом не потеряна.

**Эксплуатационные ограничения на 50 ГиБ в Kubernetes.** На объёме 50 ГиБ все четыре оператора проходят бэкап, PITR и отказ primary под нагрузкой, но проявляются практические ограничения Kubernetes-установки: PVC расширяется необратимо, 12 дисков по 80 ГиБ упираются в квоту зоны и заставляют восстанавливать клоны последовательно, бэкап занимает 20–26 мин, готовность primary — 21–24 мин, реплики клона — 43–62 мин суммарно (22–38 мин после масштабирования), а у Percona и StackGres патч настроек бэкапа и его откат пересоздают поды. Поэтому при выборе оператора для кластера в Kubernetes важно закладывать запас по квотам на диски, учитывать время разворота реплик и регулярно проверять PITR.

## Прогон на БД 100 ГиБ

Повторение прогона #123 на объёме около 100 ГиБ (issue #157): 12 PVC с данными расширены с 20 до 110 ГиБ, в `e2e.dataset` залито 100 ГиБ, затем проверяются бэкап, PITR, готовность клона и RPO под нагрузкой. Диски 110 ГиБ выбраны с запасом под WAL, временные файлы и рост: после заливки на PVC остаётся 4,9–7 ГиБ.

**Расширение PVC до 110 ГиБ.** Сценарий `pvc-expand --size 110Gi` прогнан на всех четырёх вариантах до заливки данных; исходные данные сохранились:

| Вариант | `patch_s` | Расширение до 110Gi, с | `df` после, ГиБ | Перезапуски подов | Смена primary | Неудачные пробы записи | Инварианты |
|---|---|---|---|---|---|---|---|
| `cnpg` | 0,99 | 110,5 | 108,09 | 0 | нет | 0 | pass |
| `zalando` | 0,88 | 51,6 | 108,09 | 0 | нет | 0 | pass |
| `percona` | 0,87 | 53,5 | 108,09 | 0 | нет | 0 | pass |
| `stackgres` | 0,93 | 117,3 | 108,09 | 0 | нет | 0 | pass |

Во всех прогонах запись через сервис не прерывалась (`write_probe_failed_samples` = 0), кворум и streaming-репликация сохранялись, `FileSystemResizePending` после завершения не осталось. 12 дисков по 110 ГиБ занимают 1 320 ГиБ, то есть по 440 ГиБ в каждой зоне; при квоте `compute.ssdDisks.size` 640 ГиБ на зону (на момент прогона; затем она увеличена до 768 ГиБ) свободной квоты в зоне остаётся около 125–126 ГиБ. Restore-клон с двумя дисками по 115 ГиБ занимает почти всю оставшуюся квоту двух зон, поэтому прогоны `backup` идут строго по одному и не перекрываются.

**Наполнение БД 100 ГиБ.**

```bash
cd e2e
python3 run.py data-prep --variants cnpg,zalando,percona,stackgres --target-gib 100
```

Итог у всех четырёх одинаковый: 12 713 984 строки, `pg_database_size` 100,06–100,07 ГиБ. Заливка заняла 9 097–9 464 с (2,5–2,6 ч), перезапусков подов нет; на диске 110 ГиБ занято 101,1–103,1 ГиБ (у StackGres больше всего, свободно 4,9–5,3 ГиБ), у остальных свободно 6,8–7,0 ГиБ.

**Бэкап, PITR и готовность клона на 100 ГиБ.** `run.py backup --variants <v> --restore-size 115Gi` снимает бэкап, пишет контрольную строку после точки восстановления, поднимает клон на момент бэкапа и масштабирует его до двух инстансов. Прогоны шли строго по одному: каждый клон занимает два диска по 115 ГиБ, а после удаления PVC клона CSI-драйвер иногда оставляет unattached-диски, которые удалялись до следующего варианта.

| Вариант | БД, ГиБ | Бэкап, с | Размер бэкапа в S3, ГиБ | WAL, с / МБ/с | `restore_apply_s` | Primary готов, с | `restore_s` | Реплика: патч / готовность после патча / всего, с |
|---|---|---|---|---|---|---|---|---|
| `cnpg` | 100,15 | 2 779,9 | 1,794 (5 объектов) | 3,41 / 4,92 | 2,2 | 1 838,9 | 1 842,6 | 0,8 / 2 045,2 / 3 887,9 |
| `zalando` | 100,14 | 1 951,1 | 5,695 (219 объектов) | 3,37 / 4,98 | 2,2 | 1 791,7 | 1 794,0 | 0,7 / 3 790,4 / 5 584,5 |
| `percona` | 100,14 | 1 889,6 | 1,845 (1 436 объектов) | 3,45 / 4,86 | 2,2 | 2 206,9 | 2 209,4 | 1,5 / 3 437,4 / 5 646,8 |
| `stackgres` | 100,15 | 1 894,2 | 2,843 (107 объектов) | 3,88 / 4,32 | 2,2 | 1 856,1 | 1 858,7 | 0,8 / 2 045,8 / 3 904,5 |

Размер бэкапа в S3 сильно меньше 100 ГиБ из-за сжатия повторяющегося payload: у Zalando WAL-G архивирует 219 объектов (5,695 ГиБ), у Percona pgBackRest — 1 436 объектов (1,845 ГиБ), у CloudNativePG — 5 объектов (1,794 ГиБ), у StackGres — 107 объектов (2,843 ГиБ). Во время бэкапа перезапусков подов нет, мониторинг не зафиксировал ошибок, максимальный лаг реплик 0–0,095 с; у Percona один сэмпл с `Pending`-подом во время служебного backup-пода, у StackGres — два. Восстановленный primary готов через 29,9–36,8 мин, реплика клона после масштабирования догоняет и начинает стримить через 34–63 мин после патча (64,8–94,1 мин суммарно от начала восстановления). Поды клона в ожидании PVC были в `Pending`, перезапусков контейнеров нет (`restarts = 0` у всех восстановленных подов), `restore_monitor` фиксировал только `Pending` и ошибок не видел. После прогона CR и PVC клона удаляются, исходный кластер остаётся healthy, перезапусков и потерь нет. По сравнению с 50 ГиБ бэкап занял в 1,5–1,8 раза больше, готовность primary — в 1,45–1,5 раза больше, а готовность реплики клона — в 1,4–2,2 раза больше; у Zalando и Percona масштабирование клона до второй реплики на 100 ГиБ заняло 57–63 мин против 22–38 мин на 50 ГиБ.

## Расширение PVC с данными

StorageClass `yc-network-ssd` разрешает расширение (`allowVolumeExpansion: true`), а CSI-драйвер блочных дисков в Managed Kubernetes увеличивает уже созданный зональный диск без пересоздания кластера. У всех четырёх операторов достаточно поменять размер в CR: CloudNativePG — `spec.storage.size`, Zalando — `spec.volume.size`, Percona — `spec.instances[].dataVolumeClaimSpec.resources.requests.storage`, StackGres — `spec.pods.persistentVolume.size`. Манифест базовой установки при этом остаётся с 20 ГиБ: обновление CR расширяет существующие PVC, а `helm upgrade` оператора — нет.

```bash
cd e2e
python3 run.py pvc-expand --variants cnpg,zalando,percona,stackgres --size 22Gi
```

Сценарий патчит CR, ждёт обновления capacity и файловой системы на всех трёх репликах, каждые несколько секунд пишет контрольную строку через сервис primary и сравнивает перезапуски, primary и состояние репликации до и после. PVC уменьшить обратно нельзя, поэтому в `all` сценарий не входит.

| Вариант | `patch_s` | Расширение до 22Gi, с | `df` до → после, ГиБ | Перезапуски подов | Смена primary | Неудачные пробы записи | `FileSystemResizePending` |
|---|---|---|---|---|---|---|---|
| `cnpg` | 0,97 | 79,2 | 19,52 → 21,49 | 0 | нет | 0 | нет |
| `zalando` | 0,91 | 57,3 | 19,52 → 21,49 | 0 | нет | 0 | нет |
| `percona` | 0,98 | 59,0 | 19,52 → 21,49 | 0 | нет | 0 | нет |
| `stackgres` | 0,94 | 82,5 | 19,52 → 21,49 | 0 | нет | 0 | нет |

Во всех прогонах события PVC прошли одну цепочку: `ExternalExpanding` → `Resizing` → `FileSystemResizeRequired` → `FileSystemResizeSuccessful`; промежуточное `FileSystemResizePending` снималось само после `NodeExpandVolume`, ручных действий с PVC и подами не потребовалось. Кворум и строгая синхронная репликация сохранялись, `single_primary` и `replicas_streaming` — true, контрольные строки не потеряны (`no_row_loss`). Расширение занимает около минуты и не прерывает запись; `resize_s` включает ожидание готовности всех подов и `df` на них, поэтому у StackGres и CloudNativePG оно длиннее, чем у Zalando и Percona.
