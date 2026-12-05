#!/usr/bin/env bash
# Воспроизводимые отказы через Chaos Mesh для стенда k8s-postgresql-lab.
#
# Скрипт только создаёт CR-эксперименты: установку Chaos Mesh он не делает,
# команда установки — в README.md и chaos/README.md. Селекторы primary и
# реплик для каждого варианта зашиты здесь, чтобы сценарий не зависел от
# ручного копирования имён подов.
#
# Разрушительные команды запускаются только на одноразовом стенде: context
# должен заканчиваться на -e2e (имя кластера postgres-lab-e2e).

set -euo pipefail

NAMESPACE="${CHAOS_NAMESPACE:-postgresql-lab}"
CONTEXT_SUFFIX="${CHAOS_CONTEXT_SUFFIX:--e2e}"
DEFAULT_DURATION="${CHAOS_DEFAULT_DURATION:-120s}"

VARIANTS="postgres-cnpg postgres-zalando postgres-percona postgres-ha postgres-stackgres"

die() {
    echo "ошибка: $*" >&2
    exit 1
}

info() {
    echo "==> $*"
}

usage() {
    cat <<'EOF'
Использование: chaos/run.sh <сценарий> [аргументы]

Сценарии:
  pod-kill <вариант>                 убить под primary (PodChaos pod-kill)
  pod-failure <вариант> [длит.]      primary недоступен, под жив (pod-failure)
  primary-partition <вариант> [длит.] primary изолирован от реплик
  zone-partition <зона> [длит.]      сетевая изоляция подов зоны (не отказ зоны)
  delay <вариант> [задержка] [длит.] задержка сети на подах данных
  stress <вариант> [длит.]           давление CPU на primary
  status                             показать активные эксперименты
  cleanup                            удалить все эксперименты
  help                               эта справка

Аргументы:
  вариант   postgres-cnpg | postgres-zalando | postgres-percona | postgres-ha | postgres-stackgres
  длит.     длительность с единицей: 60s, 2m; без единицы — секунды
  задержка  latency для delay, по умолчанию 50ms

Переменные окружения:
  CHAOS_NAMESPACE         namespace стенда, по умолчанию postgresql-lab
  CHAOS_CONTEXT_SUFFIX    суффикс context, по умолчанию -e2e
  CHAOS_DEFAULT_DURATION  длительность по умолчанию, 120s
EOF
}

require_e2e_context() {
    local context
    context="$(kubectl config current-context 2>/dev/null || true)"
    [[ -n "$context" ]] || die "kubectl не видит текущий context"
    if [[ "$context" != *"$CONTEXT_SUFFIX" ]]; then
        die "context '$context' не заканчивается на '$CONTEXT_SUFFIX': эксперименты разрушительные, нужен одноразовый стенд"
    fi
}

require_chaos_mesh() {
    kubectl get crd podchaos.chaos-mesh.org >/dev/null 2>&1 ||
        die "Chaos Mesh не установлен: команда установки — в chaos/README.md"
}

check_variant() {
    local variant="$1"
    [[ " $VARIANTS " == *" $variant "* ]] ||
        die "неизвестный вариант '$variant', допустимы: $VARIANTS"
}

normalize_duration() {
    local value="$1"
    [[ "$value" =~ ^[0-9]+$ ]] && value="${value}s"
    [[ "$value" =~ ^[0-9]+(s|m|h)$ ]] ||
        die "длительность '$1' должна быть вида 60s, 2m или 1h"
    printf '%s' "$value"
}

duration_seconds() {
    local value="$1"
    case "$value" in
        *h) echo $(( ${value%h} * 3600 )) ;;
        *m) echo $(( ${value%m} * 60 )) ;;
        *s) echo "${value%s}" ;;
        *) echo "$value" ;;
    esac
}

unique_name() {
    printf '%s-%s-%s%s' "$1" "$2" "$(date +%s)" "$RANDOM"
}

variant_label_selector() {
    case "$1" in
        postgres-cnpg)
            echo "cnpg.io/cluster=postgres-cnpg,cnpg.io/podRole=instance"
            ;;
        postgres-zalando)
            echo "application=spilo,cluster-name=postgres-zalando"
            ;;
        postgres-percona)
            echo "postgres-operator.crunchydata.com/cluster=postgres-percona,postgres-operator.crunchydata.com/data=postgres"
            ;;
        postgres-ha)
            echo "app.kubernetes.io/name=postgres-ha,app.kubernetes.io/instance=postgres-ha"
            ;;
        postgres-stackgres)
            echo "app=StackGresCluster,stackgres.io/cluster-name=postgres-stackgres,stackgres.io/cluster=true"
            ;;
    esac
}

variant_labels_yaml() {
    case "$1" in
        postgres-cnpg)
            echo "{cnpg.io/cluster: postgres-cnpg, cnpg.io/podRole: instance}"
            ;;
        postgres-zalando)
            echo "{application: spilo, cluster-name: postgres-zalando}"
            ;;
        postgres-percona)
            echo "{postgres-operator.crunchydata.com/cluster: postgres-percona, postgres-operator.crunchydata.com/data: postgres}"
            ;;
        postgres-ha)
            echo "{app.kubernetes.io/name: postgres-ha, app.kubernetes.io/instance: postgres-ha}"
            ;;
        postgres-stackgres)
            echo '{app: StackGresCluster, stackgres.io/cluster-name: postgres-stackgres, stackgres.io/cluster: "true"}'
            ;;
    esac
}

data_pods() {
    kubectl -n "$NAMESPACE" get pods \
        -l "$(variant_label_selector "$1")" \
        -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}'
}

json_list() {
    local first=1 name
    printf '['
    while IFS= read -r name; do
        [[ -z "$name" ]] && continue
        (( first )) || printf ', '
        printf '"%s"' "$name"
        first=0
    done
    printf ']'
}

primary_pod() {
    local variant="$1" pod=""
    case "$variant" in
        postgres-cnpg)
            pod="$(kubectl -n "$NAMESPACE" get cluster postgres-cnpg \
                -o jsonpath='{.status.currentPrimary}' 2>/dev/null || true)"
            ;;
        postgres-zalando)
            pod="$(kubectl -n "$NAMESPACE" get pods \
                -l application=spilo,cluster-name=postgres-zalando,spilo-role=master \
                -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
            ;;
        postgres-percona)
            pod="$(kubectl -n "$NAMESPACE" get pods \
                -l postgres-operator.crunchydata.com/cluster=postgres-percona,postgres-operator.crunchydata.com/role=primary \
                -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
            ;;
        postgres-ha)
            pod="$(kubectl -n "$NAMESPACE" get lease postgres-ha \
                -o jsonpath='{.spec.holderIdentity}' 2>/dev/null || true)"
            ;;
        postgres-stackgres)
            # Patroni 4 помечает лидера role=primary, старые версии — role=master.
            pod="$(kubectl -n "$NAMESPACE" get pods \
                -l app=StackGresCluster,stackgres.io/cluster-name=postgres-stackgres,role=primary \
                -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
            if [[ -z "$pod" ]]; then
                pod="$(kubectl -n "$NAMESPACE" get pods \
                    -l app=StackGresCluster,stackgres.io/cluster-name=postgres-stackgres,role=master \
                    -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
            fi
            ;;
    esac
    [[ -n "$pod" ]] || die "не удалось определить primary у $variant"
    if [[ "$pod" == *$'\n'* ]]; then
        die "$variant: найдено несколько primary: $(echo "$pod" | tr '\n' ' ')"
    fi
    data_pods "$variant" | grep -qx "$pod" ||
        die "$variant: primary '$pod' не найден среди подов данных"
    printf '%s' "$pod"
}

replica_pods() {
    local variant="$1" primary="$2" pod
    while IFS= read -r pod; do
        [[ -z "$pod" || "$pod" == "$primary" ]] && continue
        printf '%s\n' "$pod"
    done < <(data_pods "$variant")
}

node_zones() {
    kubectl get nodes \
        -o jsonpath='{range .items[*]}{.metadata.labels.topology\.kubernetes\.io/zone}{"\n"}{end}' |
        sort -u | sed '/^$/d'
}

wait_finished() {
    local kind="$1" name="$2" timeout="$3"
    local deadline=$(( SECONDS + timeout )) phase=""
    while (( SECONDS < deadline )); do
        phase="$(kubectl -n "$NAMESPACE" get "$kind" "$name" \
            -o jsonpath='{.status.experiment.phase}' 2>/dev/null || true)"
        case "$phase" in
            Finished | Failed)
                info "$kind/$name: $phase"
                return 0
                ;;
        esac
        sleep 5
    done
    echo "эксперимент $kind/$name не завершился за ${timeout}s (phase='$phase')" >&2
    echo "посмотрите: kubectl -n $NAMESPACE describe $kind $name" >&2
    return 1
}

apply_and_wait() {
    local kind="$1" name="$2" wait_seconds="$3"
    kubectl apply -f -
    wait_finished "$kind" "$name" "$wait_seconds"
}

cmd_pod_kill() {
    local variant="${1:-}" pod name
    [[ -n "$variant" ]] || die "pod-kill: нужен вариант"
    check_variant "$variant"
    pod="$(primary_pod "$variant")"
    name="$(unique_name pod-kill "$variant")"
    info "$variant: pod-kill $pod"
    apply_and_wait podchaos "$name" 120 <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: PodChaos
metadata:
  name: $name
  namespace: $NAMESPACE
spec:
  action: pod-kill
  mode: one
  selector:
    namespaces: [$NAMESPACE]
    pods:
      $NAMESPACE: ["$pod"]
EOF
}

cmd_pod_failure() {
    local variant="${1:-}" duration pod name seconds
    [[ -n "$variant" ]] || die "pod-failure: нужен вариант"
    check_variant "$variant"
    duration="$(normalize_duration "${2:-$DEFAULT_DURATION}")"
    seconds="$(duration_seconds "$duration")"
    pod="$(primary_pod "$variant")"
    name="$(unique_name pod-failure "$variant")"
    info "$variant: pod-failure $pod на $duration"
    apply_and_wait podchaos "$name" $(( seconds + 120 )) <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: PodChaos
metadata:
  name: $name
  namespace: $NAMESPACE
spec:
  action: pod-failure
  mode: one
  duration: $duration
  selector:
    namespaces: [$NAMESPACE]
    pods:
      $NAMESPACE: ["$pod"]
EOF
}

cmd_primary_partition() {
    local variant="${1:-}" duration primary replicas name seconds
    [[ -n "$variant" ]] || die "primary-partition: нужен вариант"
    check_variant "$variant"
    duration="$(normalize_duration "${2:-$DEFAULT_DURATION}")"
    seconds="$(duration_seconds "$duration")"
    primary="$(primary_pod "$variant")"
    replicas="$(replica_pods "$variant" "$primary" | json_list)"
    [[ "$replicas" != "[]" ]] || die "$variant: не найдено реплик для изоляции primary"
    name="$(unique_name primary-partition "$variant")"
    info "$variant: primary $primary изолирован от $replicas на $duration"
    apply_and_wait networkchaos "$name" $(( seconds + 120 )) <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: $name
  namespace: $NAMESPACE
spec:
  action: partition
  mode: all
  duration: $duration
  direction: both
  selector:
    namespaces: [$NAMESPACE]
    pods:
      $NAMESPACE: ["$primary"]
  target:
    mode: all
    selector:
      namespaces: [$NAMESPACE]
      pods:
        $NAMESPACE: $replicas
EOF
}

# zone-partition изолирует только сеть подов: API server и kubelet остаются
# доступны, диски и узлы живы. Это проверка потери связи primary с репликами,
# а не отказ зоны. Отказ железа зоны — yc compute instance stop с выключенным
# auto_repair, см. README.
cmd_zone_partition() {
    local zone="${1:-}" duration seconds name other docs="" doc
    [[ -n "$zone" ]] || die "zone-partition: нужна зона, например ru-central1-a"
    duration="$(normalize_duration "${2:-$DEFAULT_DURATION}")"
    seconds="$(duration_seconds "$duration")"
    name="$(unique_name zone-partition "$zone")"

    local zones
    zones="$(node_zones)"
    [[ -n "$zones" ]] || die "не удалось получить зоны узлов"
    echo "$zones" | grep -qx "$zone" ||
        die "зоны '$zone' нет среди узлов: $(echo "$zones" | tr '\n' ' ')"

    for other in $zones; do
        [[ "$other" == "$zone" ]] && continue
        doc="$(cat <<EOF
---
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: $name-$other
  namespace: $NAMESPACE
spec:
  action: partition
  mode: all
  duration: $duration
  direction: both
  selector:
    namespaces: [$NAMESPACE]
    nodeSelectors:
      topology.kubernetes.io/zone: $zone
  target:
    mode: all
    selector:
      namespaces: [$NAMESPACE]
      nodeSelectors:
        topology.kubernetes.io/zone: $other
EOF
)"
        docs="${docs}${doc}"$'\n'
    done

    info "поды зоны $zone изолированы от подов других зон на $duration"
    info "это сетевая изоляция, а не отказ зоны: узлы, kubelet, API server и диски живы"
    echo "$docs" | kubectl apply -f -
    for other in $zones; do
        [[ "$other" == "$zone" ]] && continue
        wait_finished networkchaos "$name-$other" $(( seconds + 120 ))
    done
}

cmd_delay() {
    local variant="${1:-}" latency="${2:-50ms}" duration seconds name labels
    [[ -n "$variant" ]] || die "delay: нужен вариант"
    check_variant "$variant"
    duration="$(normalize_duration "${3:-$DEFAULT_DURATION}")"
    seconds="$(duration_seconds "$duration")"
    labels="$(variant_labels_yaml "$variant")"
    name="$(unique_name delay "$variant")"
    info "$variant: задержка $latency на всех подах данных, $duration"
    apply_and_wait networkchaos "$name" $(( seconds + 120 )) <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: $name
  namespace: $NAMESPACE
spec:
  action: delay
  mode: all
  duration: $duration
  direction: both
  selector:
    namespaces: [$NAMESPACE]
    labelSelectors: $labels
  delay:
    latency: "$latency"
    jitter: "10ms"
    correlation: "100"
EOF
}

cmd_stress() {
    local variant="${1:-}" duration seconds primary name
    [[ -n "$variant" ]] || die "stress: нужен вариант"
    check_variant "$variant"
    duration="$(normalize_duration "${2:-$DEFAULT_DURATION}")"
    seconds="$(duration_seconds "$duration")"
    primary="$(primary_pod "$variant")"
    name="$(unique_name stress "$variant")"
    info "$variant: давление CPU на primary $primary, $duration"
    apply_and_wait stresschaos "$name" $(( seconds + 120 )) <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: StressChaos
metadata:
  name: $name
  namespace: $NAMESPACE
spec:
  mode: one
  duration: $duration
  selector:
    namespaces: [$NAMESPACE]
    pods:
      $NAMESPACE: ["$primary"]
  stressors:
    cpu:
      workers: 2
      load: 80
EOF
}

cmd_status() {
    require_chaos_mesh
    kubectl -n "$NAMESPACE" get podchaos,networkchaos,stresschaos \
        -o custom-columns='KIND:.kind,NAME:.metadata.name,PHASE:.status.experiment.phase' \
        --ignore-not-found
}

cmd_cleanup() {
    require_chaos_mesh
    info "удаляю эксперименты в $NAMESPACE"
    kubectl -n "$NAMESPACE" delete \
        podchaos,networkchaos,stresschaos,iochaos,timechaos,dnschaos,httpchaos,blockchaos,jvmchaos \
        --all --ignore-not-found
}

main() {
    local command="${1:-help}"
    case "$command" in
        help | -h | --help)
            usage
            ;;
        status)
            cmd_status
            ;;
        cleanup)
            require_e2e_context
            cmd_cleanup
            ;;
        pod-kill | pod-failure | primary-partition | zone-partition | delay | stress)
            require_e2e_context
            require_chaos_mesh
            shift
            "cmd_${command//-/_}" "$@"
            ;;
        *)
            usage >&2
            die "неизвестный сценарий '$command'"
            ;;
    esac
}

main "$@"
