# E2E-прогон стенда

Скрипты прогоняют один и тот же сценарий по всем четырём вариантам из
корневого README: установка, функциональные проверки, PDB и `drain`, отказ
primary и подсчёт потерь подтверждённых записей. Зависимостей кроме `kubectl`
и `helm` нет — только стандартная библиотека Python 3.11+.

Стенд должен быть поднят заранее (`terraform apply` и `kubectl` с доступом к
кластеру). Имя кластера по умолчанию `postgres-lab-e2e`, namespace —
`postgresql-lab`.

## Запуск

```bash
cd e2e
python3 run.py install          # cert-manager, операторы, CR и postgres-ha
python3 run.py collect          # версии, запись/чтение, сервис, PDB, drain
python3 run.py failover         # удалить primary и замерить окно записи
python3 run.py rpo              # писать под нагрузкой и посчитать потери
python3 run.py all              # install + collect + failover
```

`rpo` в `all` не входит: он меняет данные и длится минуты на вариант.

Переменные окружения:

| Переменная | По умолчанию | Что задаёт |
|---|---|---|
| `E2E_CLUSTER_NAME` | `postgres-lab-e2e` | имя кластера в отчёте и проверке «стенд наш» |
| `E2E_RUN_ID` | время запуска | подкаталог отчёта в `artifacts/` |
| `E2E_VARIANTS` | все четыре | список вариантов через запятую |
| `E2E_WRITE_SECONDS` | `180` | длительность записи в `rpo` |
| `E2E_THREADS` | `4` | нитей записи в `rpo` |
| `KUBECONFIG` | из окружения | kubeconfig |

## Что проверяется

- `functional` — `SHOW server_version`, прямое подключение к поду и запись
  через сервис primary (у postgres-ha и Percona — ещё и через pgBouncer).
- `pdb` — PDB всех вариантов в namespace и `drain --dry-run=server` по
  каждому узлу.
- `failover` — под primary удаляется без grace-периода, замеряется время до
  первой успешной записи через сервис primary и через pgBouncer.
- `rpo` — под-клиент пишет подтверждённые строки через сервис, primary
  удаляется, после восстановления считается разница между подтверждённым и
  фактически записанным `seq`.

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
lab/workload.py     под-клиент, который пишет строки через сервис
lab/report.py       JSON и markdown отчёта
lab/stand.py        жизненный цикл стенда: terraform, диски, security groups
variants/base.py    общий интерфейс варианта
variants/*.py       отличия конкретного чарта или оператора
```

Вариант знает только про свои метки, имена сервисов, контейнер и секрет с
паролем. Сценарии работают через общий интерфейс, поэтому новый вариант —
это один файл в `variants/` и строка в `CLASSES` в `run.py`.
