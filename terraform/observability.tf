# Мониторинг стенда: Traefik, VictoriaMetrics K8s Stack и CRD Prometheus Operator.
#
# Почему это в Terraform, а не командами из README: статичный публичный IP
# создаётся в облаке и его адрес нужен в ingress-хостах Grafana и vmselect.
# Terraform передаёт адрес в values чартов, поэтому установка воспроизводима
# одним `terraform apply`.
#
# Хранилище метрик — кластер VictoriaMetrics (VMCluster), а не VMSingle:
# одна реплика с зональным диском умирает вместе со своей зоной.
#
# Порядок: CRD Prometheus Operator → VictoriaMetrics K8s Stack → Traefik.
# Оператор VictoriaMetrics по умолчанию конвертирует объекты
# monitoring.coreos.com и падает при старте, если CRD нет.
#
# Values стека — в terraform/vmks-values.yaml.tftpl, а не в этом файле:
# инфраструктура и настройка чарта разведены, шаблон рендерится через
# templatefile. Правка мониторинга не требует держать в голове HCL.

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

# PriorityClass создаётся до Helm-релиза: поды мониторинга должны получить её
# при первом старте, иначе при MemoryPressure их вытеснит apps-нагрузка.
provider "kubernetes" {
  host                   = yandex_kubernetes_cluster.this.master[0].external_v4_endpoint
  cluster_ca_certificate = yandex_kubernetes_cluster.this.master[0].cluster_ca_certificate
  exec {
    api_version = "client.authentication.k8s.io/v1beta1"
    args        = ["k8s", "create-token"]
    command     = "yc"
  }
}

resource "kubernetes_priority_class_v1" "vmks_critical" {
  metadata {
    name = "vmks-critical"
  }
  value       = 1000000
  description = "Monitoring stack survives eviction before PostgreSQL lab workloads"

  depends_on = [
    yandex_kubernetes_cluster.this,
    yandex_kubernetes_node_group.workers,
  ]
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
  # Values чарта живут отдельным шаблоном: инфраструктура и настройка стека
  # не смешаны, diff с другими стендами читается, а правка мониторинга видна
  # до apply. Параметры — адрес балансировщика и retention кластера.
  vmks_values = templatefile("${path.module}/vmks-values.yaml.tftpl", {
    ingress_public_ip = local.ingress_public_ip
    vm_retention      = var.vm_retention_period
  })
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
  version          = "0.100.2"
  namespace        = "vmks"
  create_namespace = true
  timeout          = 900

  depends_on = [
    helm_release.prometheus_operator_crds,
  ]

  values = [local.vmks_values]
}

# Traefik ставится как OCI-чарт из ghcr.io — оттуда же приходит image.
resource "helm_release" "traefik" {
  name             = "traefik"
  chart            = "oci://ghcr.io/traefik/helm/traefik"
  version          = "43.2.0"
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
