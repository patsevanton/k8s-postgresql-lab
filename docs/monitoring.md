# Мониторинг: VictoriaMetrics и Grafana

Terraform ставит в кластер [VictoriaMetrics K8s Stack](https://github.com/VictoriaMetrics/helm-charts/tree/master/charts/victoria-metrics-k8s-stack): кластер VictoriaMetrics (VMCluster), VMAgent, vmalert, Alertmanager, Grafana, kube-state-metrics и node-exporter, а также CRD Prometheus Operator и Traefik. Стек и Grafana работают в namespace `vmks`, Traefik — в `traefik`. Наружу они выходят через статичный публичный IP балансировщика и имена `sslip.io`:

```bash
terraform -chdir=terraform output grafana_url
terraform -chdir=terraform output vmselect_url
```

Конфигурация чарта — топология `VMCluster`, spread/PDB, лимиты, дедупликация `kube-state-metrics`, обновление CRD, дашборды Grafana и отключение скрейпов control plane — задана и описана в `terraform/vmks-values.yaml.tftpl`.

Пароль администратора Grafana создаёт чарт:

```bash
kubectl get secret vmks-grafana -n vmks \
  -o jsonpath='{.data.admin-password}' | base64 -d; echo
```

Все компоненты мониторинга запускаются с `priorityClassName: vmks-critical` (PriorityClass 1000000), поэтому при `MemoryPressure` или нагрузочных прогонах первыми вытесняются рабочие поды, а не стек мониторинга.

Метрики PostgreSQL снимаются с экспортёров, которые уже есть в подах: у CloudNativePG это встроенный instance manager на 9187, у StackGres — `prometheus-postgres-exporter` на 9187, у Zalando и Percona — sidecar `postgres-exporter`, добавленный в CR. Отдельно включать метрики не нужно; после установки вариантов примените скрейпы:

```bash
kubectl apply -f monitoring/scrapes.yaml
```

Каждый `VMPodScrape` лежит в namespace `vmks` рядом с VMAgent и через `namespaceSelector` смотрит в `postgresql-lab-a` и `postgresql-lab-b` — обе копии стенда. Скрейпы созданы вручную, без автоматических `PodMonitor`: у CNPG `.spec.monitoring.enablePodMonitor` устарел и будет удалён ([#8075](https://github.com/cloudnative-pg/cloudnative-pg/issues/8075)), у Zalando и Percona генерации `PodMonitor` нет, а StackGres `prometheusAutobind` привязан к Prometheus CR. Поэтому автоматической конвертации `PodMonitor` в `VMPodScrape` ждать не от чего. Для Patroni в варианте Percona в каждой копии создан свой headless-сервис `percona-patroni`: PGO не объявляет порт 8008 в `containerPorts`, поэтому pod-скрейп этого порта отбрасывается, а сервис отдаёт эндпоинты подов на 8008.

Проверка, что экспортёры во всех четырёх вариантах отвечают (по строке на под с базой):

```bash
curl -sG "$(terraform -chdir=terraform output -raw vmselect_url)/select/0/prometheus/api/v1/query" \
  --data-urlencode 'query={__name__=~"pg_up|cnpg_collector_up"}' \
  | jq -r '.data.result[] | "\(.metric.pod) \(.metric.__name__)=\(.value[1])"'
```

У CloudNativePG встроенный экспортёр отдаёт собственные имена метрик (`cnpg_*`) и `cnpg_collector_up` вместо `pg_up`, поэтому в запросе два имени.

Штатные дашборды Kubernetes ставит сам чарт; дашборды для PostgreSQL настроены в `terraform/vmks-values.yaml.tftpl`.

`vmselect` открыт наружу без аутентификации: в одноразовом стенде это допустимо, для постоянного закройте ingress или добавьте basic auth в Traefik. Исторические метрики не переносятся — на стенде они не нужны, а PVC остаётся до ручного удаления. Мониторинг не входит в таблицы подов и запросов выше: он добавляет балансировщик, ещё два пода Traefik и 24 пода стека в `vmks` (включая `node-exporter` на каждом из шести узлов).
