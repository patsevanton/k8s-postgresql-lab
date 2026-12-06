# Мониторинг стенда: Traefik, VictoriaMetrics K8s Stack и CRD Prometheus Operator.
#
# Почему это в Terraform, а не командами из README: статичный публичный IP
# создаётся в облаке и его адрес нужен в ingress-хостах Grafana и VMSingle.
# Terraform передаёт адрес в values чартов, поэтому установка воспроизводима
# одним `terraform apply`.
#
# Порядок: CRD Prometheus Operator → VictoriaMetrics K8s Stack → Traefik.
# Оператор VictoriaMetrics по умолчанию конвертирует объекты
# monitoring.coreos.com и падает при старте, если CRD нет.

provider "helm" {
  kubernetes = {
    host                   = yandex_kubernetes_cluster.this.master[0].external_v4_endpoint
    cluster_ca_certificate = yandex_kubernetes_cluster.this.master[0].cluster_ca_certificate
    exec = {
      api_version = "client.authentication.k8s.io/v1beta1"
      args        = ["k8s", "create-token"]
      command     = "yc"
    }
  }
}

# Статичный публичный адрес балансировщика Traefik. Адрес зональный, поэтому
# берём зону мастера: она уже ограничена живыми зонами ADE.
resource "yandex_vpc_address" "ingress" {
  name      = "${var.cluster_name}-ingress"
  folder_id = local.folder_id

  external_ipv4_address {
    zone_id = var.zone
  }
}

locals {
  ingress_public_ip = yandex_vpc_address.ingress.external_ipv4_address[0].address
}

resource "helm_release" "prometheus_operator_crds" {
  # CRD кластерные, поэтому отдельный namespace им не нужен: ставим в vmks,
  # чтобы не заводить лишний monitoring ради одного релиза.
  name             = "prometheus-operator-crds"
  chart            = "prometheus-operator-crds"
  repository       = "https://prometheus-community.github.io/helm-charts"
  version          = "33.0.2"
  namespace        = "vmks"
  create_namespace = true

  depends_on = [
    yandex_kubernetes_cluster.this,
    yandex_kubernetes_node_group.workers,
  ]
}

resource "helm_release" "victoriametrics" {
  name             = "vmks"
  chart            = "oci://ghcr.io/victoriametrics/helm-charts/victoria-metrics-k8s-stack"
  version          = "0.99.1"
  namespace        = "vmks"
  create_namespace = true
  timeout          = 900

  depends_on = [
    helm_release.prometheus_operator_crds,
  ]

  values = [
    yamlencode({
      grafana = {
        # Без PVC Grafana держит дашборды и настройки в emptyDir: при переезде
        # пода импортированные дашборды пропадают.
        persistence = {
          enabled          = true
          storageClassName = "yc-network-ssd"
          size             = "1Gi"
        }
        resources = {
          requests = { cpu = "50m", memory = "256Mi" }
          limits   = { cpu = "200m", memory = "512Mi" }
        }
        ingress = {
          enabled          = true
          ingressClassName = "traefik"
          hosts            = ["grafana.${local.ingress_public_ip}.sslip.io"]
        }
        # Отдельный провайдер для дашбордов с grafana.com: свой каталог, чтобы
        # не пересекаться с провайдером sidecar из чарта.
        dashboardProviders = {
          "dashboardproviders.yaml" = {
            apiVersion = 1
            providers = [
              {
                name            = "postgresql"
                orgId           = 1
                folder          = "PostgreSQL"
                type            = "file"
                disableDeletion = false
                editable        = true
                options = {
                  path = "/var/lib/grafana/dashboards-postgresql"
                }
              }
            ]
          }
        }
        # Первый уровень — имя провайдера из dashboardProviders, второй —
        # имя файла дашборда. Одного уровня мало: скрипт обходит дашборды
        # третьим циклом и без него падает на строке со строковым значением.
        dashboards = {
          postgresql = {
            # Штатный postgres_exporter-дашборд: pg_up, pg_stat_*, размеры баз.
            # Подходит Zalando, Percona и StackGres — у них метрики с pg_*.
            postgres-database = {
              gnetId     = 9628
              revision   = 8
              datasource = "VictoriaMetrics"
            }
            # У CloudNativePG собственный экспортёр и имена метрик cnpg_*,
            # поэтому дашборд postgres_exporter его панели не заполнит.
            # Официальный дашборд CNPG подставляет datasource из __inputs,
            # поэтому здесь список, а не строка.
            cloudnativepg = {
              gnetId   = 20417
              revision = 4
              datasource = [
                { name = "DS_PROMETHEUS", value = "VictoriaMetrics" },
                { name = "DS_EXPRESSION", value = "__expr__" },
              ]
            }
          }
        }
      }

      # Кластер управляемый: etcd, scheduler и controller-manager снаружи
      # недоступны. Без этого их target'ы вечно в down.
      kubeEtcd              = { enabled = false }
      kubeScheduler         = { enabled = false }
      kubeControllerManager = { enabled = false }

      kube-state-metrics = {
        resources = {
          requests = { cpu = "10m", memory = "32Mi" }
          limits   = { cpu = "100m", memory = "128Mi" }
        }
      }

      prometheus-node-exporter = {
        resources = {
          requests = { cpu = "10m", memory = "32Mi" }
          limits   = { cpu = "100m", memory = "128Mi" }
        }
      }

      victoria-metrics-operator = {
        resources = {
          requests = { cpu = "50m", memory = "64Mi" }
          limits   = { cpu = "200m", memory = "256Mi" }
        }
      }

      vmsingle = {
        spec = {
          retentionPeriod = "1"
          storage = {
            accessModes      = ["ReadWriteOnce"]
            storageClassName = "yc-network-ssd"
            resources = {
              requests = { storage = "20Gi" }
            }
          }
        }
        ingress = {
          enabled          = true
          ingressClassName = "traefik"
          path             = "/"
          hosts            = ["vmsingle.${local.ingress_public_ip}.sslip.io"]
        }
      }
    })
  ]
}

# Traefik ставится как OCI-чарт из ghcr.io — оттуда же приходит image.
resource "helm_release" "traefik" {
  name             = "traefik"
  chart            = "oci://ghcr.io/traefik/helm/traefik"
  version          = "43.1.0"
  namespace        = "traefik"
  create_namespace = true

  depends_on = [
    yandex_kubernetes_cluster.this,
    yandex_kubernetes_node_group.workers,
  ]

  values = [
    yamlencode({
      image = {
        registry   = "ghcr.io"
        repository = "traefik/traefik"
      }
      deployment = {
        # Две реплики в разных зонах: с одной репликой отказ её зоны роняет
        # весь внешний доступ, пока под переезжает на живой узел.
        replicas = 2
      }
      topologySpreadConstraints = [
        {
          maxSkew           = 1
          topologyKey       = "topology.kubernetes.io/zone"
          whenUnsatisfiable = "DoNotSchedule"
          labelSelector = {
            matchLabels = {
              "app.kubernetes.io/name" = "traefik"
            }
          }
        }
      ]
      # При drain не вытеснять обе реплики сразу.
      podDisruptionBudget = {
        enabled      = true
        minAvailable = 1
      }
      resources = {
        requests = { cpu = "50m", memory = "64Mi" }
        limits   = { cpu = "200m", memory = "256Mi" }
      }
      service = {
        spec = {
          type           = "LoadBalancer"
          loadBalancerIP = local.ingress_public_ip
        }
      }
    })
  ]
}
