# AGENTS.md

## Стенд

Факты о размещении стенда живут только здесь. В README и других документах их не дублировать: там остаются команды, сценарии, ожидаемое поведение и результаты.

- Зоны доступности: только ADE — `ru-central1-a`, `ru-central1-d` и `ru-central1-e`. Это захардкожено валидацией `zone` и `node_zones` в `terraform/variables.tf`; `ru-central1-b`, `ru-central1-c`, `ru-central1-f` и `ru-central1-k` не использовать.
- Узлы: шесть узлов по 4 vCPU / 32 ГиБ (`node_count`, `node_cores`, `node_memory`), по два в каждой из трёх зон ADE. Узлы не прерываемые (`node_preemptible = false`).
- Control plane: зональный мастер в `ru-central1-d`.
- Публичных IP у узлов нет. Исходящий трафик узлов идёт через NAT-шлюз (`yandex_vpc_gateway` с `shared_egress_gateway` и таблица маршрутов `0.0.0.0/0`). Публичный IP есть только у мастера (`master_public_ip = true`) для доступа к API.
- Сеть и NAT создаются Terraform.
- Следствие для сценариев: отказ зоны проверяется на `ru-central1-a` и `ru-central1-e`. Отказ `ru-central1-d` стенд не покрывает, потому что там API server: падение зоны уносит control plane, и автоматического повышения не будет ни у одного варианта. Сценарий `zone-outage` отвергает зону мастера на preflight.
