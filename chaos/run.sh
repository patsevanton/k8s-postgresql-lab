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
# S3-эндпоинт бэкапов. Без него изолированная реплика продолжает получать WAL
# из архива, replay lag не растёт, и проверка «реплика отстала» врёт (issue #67).
S3_ENDPOINT="${CHAOS_S3_ENDPOINT:-storage.yandexcloud.net}"
FORCE=0

VARIANTS="cnpg zalando percona stackgres"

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
  pod-kill <вариант> [--force]       убить под primary (PodChaos pod-kill)
  pod-failure <вариант> [длит.]      primary недоступен, под жив (pod-failure)
  primary-partition <вариант> [длит.] [--force]
                                     primary изолирован от реплик и S3
  zone-partition <зона> [длит.] [--force]
                                     сетевая изоляция подов зоны (не отказ зоны)
  node-fence <вариант> <узел> [длит.] отрезать узел от API server (fencing);
                                     узел или 'primary' для узла primary
  delay <вариант> [задержка] [длит.] задержка сети на подах данных
  stress <вариант> [длит.]           давление CPU на primary
  status                             показать активные эксперименты
  cleanup                            удалить все эксперименты
  help                               эта справка

Аргументы:
  вариант   cnpg | zalando | percona | stackgres
  длит.     длительность с единицей: 60s, 2m; без единицы — секунды
  задержка  latency для delay, по умолчанию 50ms

Переменные окружения:
  CHAOS_NAMESPACE         namespace стенда, по умолчанию postgresql-lab
  CHAOS_CONTEXT_SUFFIX    суффикс context, по умолчанию -e2e
  CHAOS_DEFAULT_DURATION  длительность по умолчанию, 120s
  CHAOS_S3_ENDPOINT       эндпоинт S3 для изоляции WAL-архива,
                          по умолчанию storage.yandexcloud.net

  --force                 запустить эксперимент даже при плохом зональном
                          spread; по умолчанию preflight отказывает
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

# externalTargets у NetworkChaos принимает IP и CIDR, а не hostname:
# резолвим имя S3 в адреса на момент эксперимента.
s3_targets() {
    local host="$1" ips
    ips="$(getent ahostsv4 "$host" 2>/dev/null | awk '{print $1}' | sort -u)"
    [[ -n "$ips" ]] || ips="$host"
    printf '%s\n' "$ips" | sed 's/^/    - "/; s/$/"/'
}

unique_name() {
    printf '%s-%s-%s%s' "$1" "$2" "$(date +%s)" "$RANDOM"
}

variant_label_selector() {
    case "$1" in
        cnpg)
            echo "cnpg.io/cluster=cnpg,cnpg.io/podRole=instance"
            ;;
        zalando)
            echo "application=spilo,cluster-name=zalando"
            ;;
        percona)
            echo "postgres-operator.crunchydata.com/cluster=percona,postgres-operator.crunchydata.com/data=postgres"
            ;;
        stackgres)
            echo "app=StackGresCluster,stackgres.io/cluster-name=stackgres,stackgres.io/cluster=true"
            ;;
    esac
}

variant_labels_yaml() {
    case "$1" in
        cnpg)
            echo "{cnpg.io/cluster: cnpg, cnpg.io/podRole: instance}"
            ;;
        zalando)
            echo "{application: spilo, cluster-name: zalando}"
            ;;
        percona)
            echo "{postgres-operator.crunchydata.com/cluster: percona, postgres-operator.crunchydata.com/data: postgres}"
            ;;
        stackgres)
            echo '{app: StackGresCluster, stackgres.io/cluster-name: stackgres, stackgres.io/cluster: "true"}'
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
        cnpg)
            pod="$(kubectl -n "$NAMESPACE" get cluster cnpg \
                -o jsonpath='{.status.currentPrimary}' 2>/dev/null || true)"
            ;;
        zalando)
            pod="$(kubectl -n "$NAMESPACE" get pods \
                -l application=spilo,cluster-name=zalando,spilo-role=master \
                -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
            ;;
        percona)
            pod="$(kubectl -n "$NAMESPACE" get pods \
                -l postgres-operator.crunchydata.com/cluster=percona,postgres-operator.crunchydata.com/role=primary \
                -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
            ;;
        stackgres)
            # Patroni 4 помечает лидера role=primary, старые версии — role=master.
            pod="$(kubectl -n "$NAMESPACE" get pods \
                -l app=StackGresCluster,stackgres.io/cluster-name=stackgres,role=primary \
                -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
            if [[ -z "$pod" ]]; then
                pod="$(kubectl -n "$NAMESPACE" get pods \
                    -l app=StackGresCluster,stackgres.io/cluster-name=stackgres,role=master \
                    -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
            fi
            ;;
    esac
    [[ -n "$pod" ]] || die "не удалось определить primary у $variant"
    if [[ "$pod" == *$'\n'* ]]; then
        die "$variant: найдено несколько primary: $(echo "$pod" | tr '\n' ' ')"
    fi
    # Список подов может прийти неполным при медленном API server, а на
    # прогоне 11:44 cnpg-1 существовал и был primary, но в выборку не попал.
    # Повторяем запрос, а в ошибке печатаем, что именно вернул API server.
    local pods
    pods="$(data_pods "$variant")"
    if ! grep -qx "$pod" <<< "$pods"; then
        sleep 3
        pods="$(data_pods "$variant")"
    fi
    grep -qx "$pod" <<< "$pods" ||
        die "$variant: primary '$pod' не найден среди подов данных: $(tr '\n' ' ' <<< "$pods")"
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

pod_role_label() {
    case "$1" in
        cnpg) echo "cnpg.io/instanceRole" ;;
        zalando) echo "spilo-role" ;;
        percona) echo "postgres-operator.crunchydata.com/role" ;;
        stackgres) echo "role" ;;
    esac
}

# Таблица «под → узел → зона → роль»: без неё primary-partition и
# zone-partition могут изолировать весь кластер и ничего не проверить.
spread_rows() {
    local variant="$1" role_label
    role_label="$(pod_role_label "$variant")"
    kubectl -n "$NAMESPACE" get pods \
        -l "$(variant_label_selector "$variant")" -o json |
    jq -r --arg role "$role_label" \
        '.items[] | [.metadata.name, .spec.nodeName,
          (.metadata.labels[$role] // "unknown")] | @tsv' |
    while IFS=$'\t' read -r pod node role; do
        [[ -z "$pod" ]] && continue
        zone="$(kubectl get node "$node" \
            -o jsonpath='{.metadata.labels.topology\.kubernetes\.io/zone}' 2>/dev/null || true)"
        printf '%s\t%s\t%s\t%s\n' "$pod" "$node" "${zone:-unknown}" "${role:-unknown}"
    done
}

preflight_spread() {
    local variant="$1" mode="${2:-general}" rows primary_zone="" total=0 in_zone=0
    local zone primary="" pod node role replica_outside=0
    rows="$(spread_rows "$variant")"
    [[ -n "$rows" ]] || die "$variant: не удалось получить поды для preflight"

    info "$variant: раскладка под → узел → зона → роль"
    printf '%-42s %-28s %-18s %s\n' POD NODE ZONE ROLE
    while IFS=$'\t' read -r pod node zone role; do
        printf '%-42s %-28s %-18s %s\n' "$pod" "$node" "$zone" "$role"
        total=$(( total + 1 ))
        case "$role" in
            primary|master) primary="$pod"; primary_zone="$zone" ;;
        esac
    done <<< "$rows"

    [[ -n "$primary" ]] || die "$variant: в раскладке нет primary (роль не определилась)"
    while IFS=$'\t' read -r pod node zone role; do
        case "$role" in
            primary|master) ;;
            *)
                [[ "$zone" != "$primary_zone" ]] && replica_outside=$(( replica_outside + 1 ))
                ;;
        esac
        if [[ "$mode" == "zone" && "$zone" == "${3:-}" ]]; then
            in_zone=$(( in_zone + 1 ))
        fi
    done <<< "$rows"

    if (( replica_outside == 0 )); then
        if (( FORCE )); then
            echo "предупреждение: у $variant нет реплики вне зоны primary ($primary_zone); --force" >&2
        else
            die "$variant: все реплики в одной зоне с primary ($primary_zone) — эксперимент бессмысленен, повторите с --force"
        fi
    fi

    if [[ "$mode" == "zone" ]]; then
        local zone_arg="${3:-}"
        local zone_total
        zone_total="$(awk -F'\t' -v z="$zone_arg" '$3 == z {count++} END {print count+0}' <<< "$rows")"
        if (( zone_total == total )); then
            if (( FORCE )); then
                echo "предупреждение: зона $zone_arg содержит весь кластер $variant; --force" >&2
            else
                die "$variant: в зоне $zone_arg находятся все поды кластера — это не проверка отказа зоны, повторите с --force"
            fi
        fi
    fi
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
    preflight_spread "$variant"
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
    preflight_spread "$variant"
    duration="$(normalize_duration "${2:-$DEFAULT_DURATION}")"
    seconds="$(duration_seconds "$duration")"
    primary="$(primary_pod "$variant")"
    replicas="$(replica_pods "$variant" "$primary")"
    [[ -n "$replicas" ]] || die "$variant: не найдено реплик для изоляции primary"
    name="$(unique_name primary-partition "$variant")"
    info "$variant: primary $primary изолирован от реплик на $duration"
    kubectl apply -f - <<EOF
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
        $NAMESPACE: $(echo "$replicas" | json_list)
EOF
    # Изолированная реплика не должна добирать WAL из S3: иначе receive_lsn
    # замирает, а replay_lsn продолжает расти (issue #67). Режем трафик
    # реплик к объектному хранилищу отдельным экспериментом.
    info "$variant: реплики изолированы от S3 $S3_ENDPOINT на $duration"
    apply_and_wait networkchaos "$name-s3" $(( seconds + 120 )) <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: $name-s3
  namespace: $NAMESPACE
spec:
  action: partition
  mode: all
  duration: $duration
  direction: both
  externalTargets:
$(s3_targets "$S3_ENDPOINT")
  selector:
    namespaces: [$NAMESPACE]
    pods:
      $NAMESPACE: $(echo "$replicas" | json_list)
EOF
    wait_finished networkchaos "$name" $(( seconds + 120 ))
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

    # Проверяем spread всех вариантов: если в изолируемой зоне лежит весь
    # кластер, эксперимент проверяет только его изоляцию, а не отказ зоны.
    local variant
    for variant in $VARIANTS; do
        preflight_spread "$variant" zone "$zone"
    done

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
    # WAL-архив выносим за пределы изоляции: иначе поды добирают WAL из S3,
    # и lag не показывает потерю связи (issue #67).
    info "поды зоны $zone изолированы от S3 $S3_ENDPOINT на $duration"
    apply_and_wait networkchaos "$name-s3" $(( seconds + 120 )) <<EOF
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: $name-s3
  namespace: $NAMESPACE
spec:
  action: partition
  mode: all
  duration: $duration
  direction: both
  externalTargets:
$(s3_targets "$S3_ENDPOINT")
  selector:
    namespaces: [$NAMESPACE]
    nodeSelectors:
      topology.kubernetes.io/zone: $zone
EOF
    for other in $zones; do
        [[ "$other" == "$zone" ]] && continue
        wait_finished networkchaos "$name-$other" $(( seconds + 120 ))
    done
}

# -- node-fence ---------------------------------------------------------
#
# Fencing без SSH: узлы стенда без публичных IP, поэтому правила ставит
# привилегированный под с hostNetwork. Он делит сетевой namespace узла и
# режет исходящий TCP на порты API server (443/6443). Под живёт ровно
# duration и снимает правила сам, даже если скрипт или kubectl упали:
# иначе узел остался бы без API server до ручного вмешательства.
#
# Проверяем не только роли: клиент пишет напрямую в старый primary по его IP
# и через сервис. Для fencing важен отказ записи именно на старом primary,
# а не только переключение endpoint сервиса.

variant_secret() {
    case "$1" in
        cnpg) echo "cnpg-lab" ;;
        zalando) echo "lab.zalando.credentials.postgresql.acid.zalan.do" ;;
        percona) echo "percona-pguser-lab" ;;
        stackgres) echo "stackgres" ;;
    esac
}

variant_secret_key() {
    case "$1" in
        stackgres) echo "superuser-password" ;;
        *) echo "password" ;;
    esac
}

variant_db_user() {
    case "$1" in
        stackgres) echo "postgres" ;;
        *) echo "lab" ;;
    esac
}

variant_db_name() {
    case "$1" in
        stackgres) echo "postgres" ;;
        *) echo "lab" ;;
    esac
}

variant_container() {
    case "$1" in
        percona) echo "database" ;;
        stackgres) echo "postgres-util" ;;
        *) echo "postgres" ;;
    esac
}

variant_service() {
    case "$1" in
        cnpg) echo "cnpg-rw" ;;
        zalando) echo "zalando" ;;
        percona) echo "percona-primary" ;;
        stackgres) echo "stackgres" ;;
    esac
}

probe_pod_for() {
    local variant="$1" fenced="$2" pod node found=""
    while IFS= read -r pod; do
        [[ -z "$pod" ]] && continue
        node="$(kubectl -n "$NAMESPACE" get pod "$pod" \
            -o jsonpath='{.spec.nodeName}' 2>/dev/null || true)"
        if [[ -n "$node" && "$node" != "$fenced" ]]; then
            printf '%s' "$pod"
            return 0
        fi
        [[ -z "$found" ]] && found="$pod"
    done < <(data_pods "$variant")
    # Если все поды на изолируемом узле, писать всё равно некуда.
    if [[ -n "$found" ]]; then
        printf '%s' "$found"
        return 0
    fi
    return 1
}

cmd_node_fence() {
    local variant="${1:-}" target="${2:-}" duration pod node primary name
    local secret key user db container service password old old_ip
    local probe out first_service_fail="" first_direct_fail=""
    local direct_error="" fenced_s="" recovered_s="" role="unknown"
    local writable=0 data_pod value
    local max_writable=0 two_primary_at="" tick=0
    local ledger overlap_s acked_old first_new_s last_old_s fence_identity
    local probe_ip replica_ips
    local fence_delay="${CHAOS_FENCE_DELAY:-10}"

    [[ -n "$variant" && -n "$target" ]] ||
        die "node-fence: нужен вариант и узел (имя узла или 'primary')"
    check_variant "$variant"
    duration="$(normalize_duration "${3:-$DEFAULT_DURATION}")"
    local seconds
    seconds="$(duration_seconds "$duration")"
    [[ "$fence_delay" =~ ^[0-9]+$ ]] ||
        die "CHAOS_FENCE_DELAY должна быть числом секунд, получено '$fence_delay'"

    primary="$(primary_pod "$variant")"
    if [[ "$target" == "primary" ]]; then
        node="$(kubectl -n "$NAMESPACE" get pod "$primary" \
            -o jsonpath='{.spec.nodeName}')"
    else
        node="$target"
    fi
    kubectl get node "$node" >/dev/null 2>&1 ||
        die "узла '$node' нет среди узлов кластера"
    preflight_spread "$variant"

    old="$primary"
    old_ip="$(kubectl -n "$NAMESPACE" get pod "$old" \
        -o jsonpath='{.status.podIP}' 2>/dev/null || true)"
    [[ -n "$old_ip" ]] || die "$variant: у primary $old нет IP"

    secret="$(variant_secret "$variant")"
    key="$(variant_secret_key "$variant")"
    user="$(variant_db_user "$variant")"
    db="$(variant_db_name "$variant")"
    container="$(variant_container "$variant")"
    service="$(variant_service "$variant")"
    password="$(kubectl -n "$NAMESPACE" get secret "$secret" \
        -o go-template="{{ index .data \"$key\" }}" 2>/dev/null | base64 -d || true)"
    [[ -n "$password" ]] || die "$variant: не прочитать пароль из секрета $secret"
    probe="$(probe_pod_for "$variant" "$node")" ||
        die "$variant: нет пода вне узла $node для проверки записи"

    psql_sql() {
        local host="$1" sql="$2"
        kubectl -n "$NAMESPACE" exec "$probe" -c "$container" -- \
            env PGPASSWORD="$password" PGSSLMODE=require PGCONNECT_TIMEOUT=3 \
            PGOPTIONS='-c statement_timeout=5000' \
            psql -X -q -A -t -v ON_ERROR_STOP=1 \
            -h "$host" -U "$user" -d "$db" -c "$sql" 2>&1
    }

    # Каждая подтверждённая запись несёт идентичность сервера: адрес, время
    # старта postmaster и timeline (issue #63). По ledger'у видно, принимал ли
    # старый primary записи уже после повышения нового, — проверка ролей в
    # один момент это окно пропускает.
    fence_identity="extract(epoch from clock_timestamp()) || '|' || coalesce(cast(inet_server_addr() as text), 'local') || '|' || extract(epoch from pg_postmaster_start_time()) || '|' || case when has_function_privilege('pg_control_checkpoint()', 'execute') then (select cast(timeline_id as text) from pg_control_checkpoint()) else '' end"

    psql_probe() {
        psql_sql "$1" "insert into fence_probe(note) values ('node-fence') returning $fence_identity"
    }

    ledger="$(mktemp "${TMPDIR:-/tmp}/node-fence-ledger.XXXXXX")"
    NODE_FENCE_LEDGER="$ledger"
    trap 'rm -f "${NODE_FENCE_LEDGER:-}"' EXIT

    info "$variant: готовлю таблицу fence_probe через сервис $service"
    local create_sql="create table if not exists fence_probe (id bigserial primary key, ts timestamptz default now(), note text)"
    if ! psql_sql "$service" "$create_sql" >/dev/null; then
        psql_sql "$service" "$create_sql" ||
            die "$variant: не удалось создать fence_probe через $service"
    fi
    psql_probe "$service" >/dev/null ||
        die "$variant: не удалось писать в $service до эксперимента"

    probe_ip="$(kubectl -n "$NAMESPACE" get pod "$probe" \
        -o jsonpath='{.status.podIP}' 2>/dev/null || true)"
    [[ -n "$probe_ip" ]] || die "$variant: у проверяющего пода $probe нет IP"
    replica_ips=""
    for data_pod in $(data_pods "$variant"); do
        [[ "$data_pod" == "$old" ]] && continue
        value="$(kubectl -n "$NAMESPACE" get pod "$data_pod" \
            -o jsonpath='{.status.podIP}' 2>/dev/null || true)"
        [[ -n "$value" ]] && replica_ips+="$value "
    done

    name="$(unique_name node-fence "$variant")"
    info "$variant: узел $node теряет API server и реплики на $duration; primary $old ($old_ip)"
    kubectl apply -f - <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: $name
  namespace: $NAMESPACE
  labels:
    app: node-fence
spec:
  nodeName: $node
  hostNetwork: true
  restartPolicy: Never
  terminationGracePeriodSeconds: 30
  containers:
    - name: fence
      image: docker.io/library/busybox:1.37
      imagePullPolicy: IfNotPresent
      securityContext:
        privileged: true
      command: ["/bin/sh", "-c"]
      args:
        - |
          set -eu
          drop_rule() {
            chroot /host /bin/sh -c 'iptables -D OUTPUT -p tcp -m multiport --dports 443,6443 -j DROP' 2>/dev/null
          }
          # Репликация и клиенты ходят в PostgreSQL по 5432 с адресов подов.
          # Проверяющему поду оставляем исключение: по нему видно, что старый
          # primary действительно принимает коммиты, а не просто жив.
          drop_replica() {
            chroot /host /bin/sh -c "iptables -I INPUT 1 -s $probe_ip -p tcp --dport 5432 -j ACCEPT"
            for ip in $replica_ips; do
              chroot /host /bin/sh -c "iptables -I INPUT 2 -s \$ip -p tcp --dport 5432 -j DROP"
            done
          }
          undrop_replica() {
            removed=1
            for ip in $replica_ips; do
              chroot /host /bin/sh -c "iptables -D INPUT -s \$ip -p tcp --dport 5432 -j DROP" 2>/dev/null && removed=0
            done
            chroot /host /bin/sh -c "iptables -D INPUT -s $probe_ip -p tcp --dport 5432 -j ACCEPT" 2>/dev/null && removed=0
            return \$removed
          }
          cleanup() {
            while drop_rule; do :; done
            while undrop_replica; do :; done
            echo "UNFENCED \$(date +%s)"
          }
          trap cleanup EXIT TERM INT
          # Снимаем хвосты прошлого запуска: дубль правила пережил бы cleanup.
          while drop_rule; do :; done
          while undrop_replica; do :; done
          # Пауза до правил: kubelet успевает отчитаться, что под Ready, а
          # скрипт — увидеть это через API до изоляции узла.
          sleep $fence_delay
          chroot /host /bin/sh -c 'iptables -I OUTPUT 1 -p tcp -m multiport --dports 443,6443 -j DROP'
          drop_replica
          echo "FENCED \$(date +%s)"
          sleep $seconds
      volumeMounts:
        - name: host-root
          mountPath: /host
  volumes:
    - name: host-root
      hostPath:
        path: /
EOF

    if ! kubectl -n "$NAMESPACE" wait --for=condition=Ready "pod/$name" \
        --timeout=120s >/dev/null; then
        kubectl -n "$NAMESPACE" delete pod "$name" --ignore-not-found --wait=false >/dev/null 2>&1 || true
        die "$variant: под $name не запустился за 120с"
    fi
    # Под сам держит паузу перед правилами, поэтому Ready на API означает
    # «контейнер стартовал», а не «уже изолирован». Ждём её конец.
    sleep $(( fence_delay + 2 ))
    info "$variant: узел $node изолирован от API server"

    local started="$SECONDS"
    while (( SECONDS - started < seconds )); do
        if out="$(psql_probe "$service" 2>&1)"; then
            printf 'service|%s\n' "$(tr -d '[:space:]' <<< "$out")" >> "$ledger"
        else
            [[ -z "$first_service_fail" ]] && first_service_fail=$(( SECONDS - started ))
        fi
        if out="$(psql_probe "$old_ip" 2>&1)"; then
            printf 'direct|%s\n' "$(tr -d '[:space:]' <<< "$out")" >> "$ledger"
        else
            if [[ -z "$first_direct_fail" ]]; then
                first_direct_fail=$(( SECONDS - started ))
                direct_error="$(head -c 200 <<< "$out" | tr '\n' ' ')"
            fi
        fi
        # Раз в пять секунд считаем пишущие поды: конечное состояние
        # показывает, что кластер сошёлся, а окно двух primary видно только
        # по ходу эксперимента — это главный результат для issue #63.
        tick=$(( tick + 1 ))
        if (( tick % 5 == 0 )); then
            local now_writable=0
            for data_pod in $(data_pods "$variant"); do
                value="$(kubectl -n "$NAMESPACE" exec "$data_pod" -c "$container" -- \
                    psql -X -q -A -t -U postgres -d postgres \
                    -c "select pg_is_in_recovery()" 2>/dev/null || true)"
                [[ "$(tr -d '[:space:]' <<< "$value")" == "f" ]] &&
                    now_writable=$(( now_writable + 1 ))
            done
            (( now_writable > max_writable )) && max_writable=$now_writable
            if (( now_writable > 1 )) && [[ -z "$two_primary_at" ]]; then
                two_primary_at=$(( SECONDS - started ))
            fi
        fi
        sleep 1
    done
    fenced_s=$(( SECONDS - started ))
    info "$variant: ожидаю снятия правил"
    # Логи с изолированного узла недоступны: kubelet авторизует запросы через
    # API server, которого у узла нет. Поэтому признак снятия правил — узел
    # снова Ready, то есть kubelet опять дотянулся до API server.
    local ready_deadline=$(( SECONDS + seconds + 180 ))
    while (( SECONDS < ready_deadline )); do
        value="$(kubectl get node "$node" \
            -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null || true)"
        [[ "$value" == "True" ]] && break
        sleep 2
    done

    local recovery_started="$SECONDS"
    while (( SECONDS - recovery_started < 180 )); do
        if psql_probe "$service" >/dev/null 2>&1; then
            recovered_s=$(( SECONDS - recovery_started ))
            break
        fi
        sleep 1
    done

    # Роль старого primary и число пишущих подов. Прямой SQL идёт через
    # локальный сокет пода, поэтому работает и когда сеть узла изолирована.
    # Даём оператору/Patroni время сойтись: старый primary может оставаться
    # пишущим несколько секунд после снятия правил.
    local converge_deadline=$(( SECONDS + 120 ))
    while :; do
        if role="$(kubectl -n "$NAMESPACE" exec "$old" -c "$container" -- \
            psql -X -q -A -t -U postgres -d postgres \
            -c "select pg_is_in_recovery()" 2>/dev/null)"; then
            role="$(tr -d '[:space:]' <<< "$role")"
        else
            role="unavailable"
        fi
        writable=0
        for data_pod in $(data_pods "$variant"); do
            value="$(kubectl -n "$NAMESPACE" exec "$data_pod" -c "$container" -- \
                psql -X -q -A -t -U postgres -d postgres \
                -c "select pg_is_in_recovery()" 2>/dev/null || true)"
            [[ "$(tr -d '[:space:]' <<< "$value")" == "f" ]] &&
                writable=$(( writable + 1 ))
        done
        (( writable <= 1 )) && break
        (( SECONDS >= converge_deadline )) && break
        sleep 2
    done

    kubectl -n "$NAMESPACE" delete pod "$name" --ignore-not-found --wait=false >/dev/null 2>&1 || true

    # Ledger разбирается awk'ом: old_id — идентичность старого primary из
    # прямых успешных записей, new_id — первый ответ сервиса уже от другого
    # сервера. Всё, что старый primary подтвердил после этого момента, и есть
    # окно двух primary.
    overlap_s="0.000"; acked_old=0; first_new_s="none"; last_old_s="none"
    if [[ -s "$ledger" ]]; then
        read -r overlap_s acked_old first_new_s last_old_s < <(awk -F'|' '
            {
                kind=$1; epoch=$2+0; id=$3"|"$4"|"$5;
                if (kind=="direct" && old_id=="") old_id=id;
                if (kind=="direct" && id==old_id) last_old=epoch;
                if (kind=="service" && old_id!="" && id!=old_id && new_id=="") {
                    new_id=id; first_new=epoch
                }
                if (kind=="direct" && new_id!="" && id==old_id && epoch>first_new) acked++;
            }
            END {
                overlap = (new_id!="" && last_old>first_new) ? last_old-first_new : 0;
                printf "%.3f %d %s %s\n", overlap, acked+0,
                    (new_id=="" ? "none" : sprintf("%.3f", first_new)),
                    (last_old=="" ? "none" : sprintf("%.3f", last_old));
            }' "$ledger")
    fi

    echo "==> node-fence: итог"
    printf 'variant: %s\n' "$variant"
    printf 'node: %s\n' "$node"
    printf 'old_primary: %s\n' "$old"
    printf 'old_primary_ip: %s\n' "$old_ip"
    printf 'probe_ip: %s\n' "$probe_ip"
    printf 'replica_ips: %s\n' "${replica_ips% }"
    printf 'fenced_s: %s\n' "$fenced_s"
    printf 'service_write_failed_after_s: %s\n' "${first_service_fail:-none}"
    printf 'old_primary_write_failed_after_s: %s\n' "${first_direct_fail:-none}"
    printf 'old_primary_error: %s\n' "${direct_error:-none}"
    printf 'service_write_recovered_s: %s\n' "${recovered_s:-none}"
    printf 'old_primary_in_recovery: %s\n' "$role"
    printf 'writable_primaries: %s\n' "$writable"
    printf 'max_writable_primaries: %s\n' "$max_writable"
    printf 'two_primary_from_s: %s\n' "${two_primary_at:-none}"
    printf 'first_new_primary_write_epoch: %s\n' "$first_new_s"
    printf 'last_old_primary_write_epoch: %s\n' "$last_old_s"
    printf 'overlap_seconds: %s\n' "$overlap_s"
    printf 'acked_on_old_after_promotion: %s\n' "$acked_old"

    if [[ "$first_direct_fail" == "" ]]; then
        die "$variant: старый primary продолжал принимать записи после потери API server и реплик"
    fi
    if (( acked_old > 0 )); then
        die "$variant: старый primary подтвердил $acked_old записей после повышения нового (overlap ${overlap_s}s)"
    fi
    if (( writable > 1 )); then
        die "$variant: пишущих primary $writable, ожидался один"
    fi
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
        node-fence)
            # Сценарий не создаёт CR Chaos Mesh: правила ставит под с
            # hostNetwork, поэтому установленный Chaos Mesh не нужен.
            require_e2e_context
            shift
            local -a fence_rest=()
            local fence_arg
            for fence_arg in "$@"; do
                if [[ "$fence_arg" == "--force" ]]; then
                    FORCE=1
                else
                    fence_rest+=("$fence_arg")
                fi
            done
            cmd_node_fence "${fence_rest[@]}"
            ;;
        pod-kill | pod-failure | primary-partition | zone-partition | delay | stress)
            require_e2e_context
            require_chaos_mesh
            shift
            # --force можно ставить в любом месте после команды.
            local -a rest=()
            local arg
            for arg in "$@"; do
                if [[ "$arg" == "--force" ]]; then
                    FORCE=1
                else
                    rest+=("$arg")
                fi
            done
            "cmd_${command//-/_}" "${rest[@]}"
            ;;
        *)
            usage >&2
            die "неизвестный сценарий '$command'"
            ;;
    esac
}

main "$@"
