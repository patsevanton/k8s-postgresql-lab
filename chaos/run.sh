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

NAMESPACE="${CHAOS_NAMESPACE:-postgresql-lab-a}"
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
  nlb-disable <зона> [длит.] [--force]
                                     зона выключена на NLB Traefik: узлы и
                                     поды живы, гаснет только внешний трафик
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
  CHAOS_NAMESPACE         namespace стенда, по умолчанию postgresql-lab-a (копия a)
  CHAOS_CONTEXT_SUFFIX    суффикс context, по умолчанию -e2e
  CHAOS_DEFAULT_DURATION  длительность по умолчанию, 120s
  CHAOS_S3_ENDPOINT       эндпоинт S3 для изоляции WAL-архива,
                          по умолчанию storage.yandexcloud.net
  CHAOS_INGRESS_IP        публичный IP Traefik; по умолчанию из terraform
  CHAOS_NLB_ID            id балансировщика; по умолчанию ищется по IP
  CHAOS_NLB_HOLD          окно nlb-disable по умолчанию, 180s
  CHAOS_MASTER_ZONE       зона мастера для запрета nlb-disable в ней;
                          по умолчанию из yc managed-kubernetes
  CHAOS_NLB_STATE_FILE    файл состояния отключения зоны NLB,
                          по умолчанию /tmp/k8s-postgresql-lab-nlb-disable.state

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
    local deadline=$(( SECONDS + timeout )) injected="" recovered=""
    while (( SECONDS < deadline )); do
        read -r injected recovered < <(kubectl -n "$NAMESPACE" get "$kind" "$name" \
            -o jsonpath='{.status.conditions[?(@.type=="AllInjected")].status} {.status.conditions[?(@.type=="AllRecovered")].status}' \
            2>/dev/null || true)
        if [[ "$injected" == "True" && "$recovered" == "True" ]]; then
            info "$kind/$name: AllInjected=True, AllRecovered=True"
            return 0
        fi
        sleep 5
    done
    echo "эксперимент $kind/$name не завершился за ${timeout}s (injected='$injected', recovered='$recovered')" >&2
    echo "посмотрите: kubectl -n $NAMESPACE describe $kind $name" >&2
    return 1
}

wait_condition() {
    local kind="$1" name="$2" condition="$3" timeout="$4"
    local deadline=$(( SECONDS + timeout )) status=""
    while (( SECONDS < deadline )); do
        status="$(kubectl -n "$NAMESPACE" get "$kind" "$name" \
            -o jsonpath="{.status.conditions[?(@.type==\"$condition\")].status}" \
            2>/dev/null || true)"
        if [[ "$status" == "True" ]]; then
            info "$kind/$name: $condition=True"
            return 0
        fi
        sleep 2
    done
    echo "условие $condition у $kind/$name не наступило за ${timeout}s (status='$status')" >&2
    echo "посмотрите: kubectl -n $NAMESPACE describe $kind $name" >&2
    return 1
}

apply_and_wait() {
    local kind="$1" name="$2" wait_seconds="$3"
    kubectl apply -f -
    wait_finished "$kind" "$name" "$wait_seconds"
}

cmd_pod_kill() {
    local variant="${1:-}" pod name node secret key user db container pooler password probe
    local create_sql start_epoch wait_deadline now first_err first_ok resumed_s failed_s
    local errors confirmed max_writable writable data_pod value tick
    # Переменные для cleanup_pod_kill не local: EXIT-trap вызывается уже после
    # выхода из функции, и локальные имена там были бы unset.
    ledger=""
    roles=""
    stopfile=""
    writer_pid=""
    role_pid=""
    [[ -n "$variant" ]] || die "pod-kill: нужен вариант"
    check_variant "$variant"
    preflight_spread "$variant"
    pod="$(primary_pod "$variant")"
    node="$(kubectl -n "$NAMESPACE" get pod "$pod" \
        -o jsonpath='{.spec.nodeName}')"
    secret="$(variant_secret "$variant")"
    key="$(variant_secret_key "$variant")"
    user="$(variant_db_user "$variant")"
    db="$(variant_db_name "$variant")"
    container="$(variant_container "$variant")"
    pooler="$(variant_pooler "$variant")"
    password="$(kubectl -n "$NAMESPACE" get secret "$secret" \
        -o go-template="{{ index .data \"$key\" }}" 2>/dev/null | base64 -d || true)"
    [[ -n "$password" ]] || die "$variant: не прочитать пароль из секрета $secret"
    probe="$(probe_pod_for "$variant" "$node")" ||
        die "$variant: нет пода вне узла $node для проверки записи через пулер"

    psql_sql() {
        local host="$1" sql="$2"
        kubectl -n "$NAMESPACE" exec "$probe" -c "$container" -- \
            env PGPASSWORD="$password" PGSSLMODE=require PGCONNECT_TIMEOUT=3 \
            PGOPTIONS='-c statement_timeout=5000' \
            psql -X -q -A -t -v ON_ERROR_STOP=1 \
            -h "$host" -U "$user" -d "$db" -c "$sql" 2>&1
    }
    psql_write() {
        psql_sql "$pooler" "insert into pod_kill_probe(note) values ('pod-kill')"
    }

    info "$variant: готовлю таблицу pod_kill_probe через пулер $pooler"
    create_sql="create table if not exists pod_kill_probe (id bigserial primary key, ts timestamptz default now(), note text)"
    psql_sql "$pooler" "$create_sql" >/dev/null ||
        die "$variant: не удалось создать pod_kill_probe через $pooler"
    psql_write >/dev/null ||
        die "$variant: не удалось писать в $pooler до эксперимента"

    ledger="$(mktemp "${TMPDIR:-/tmp}/pod-kill-writer.XXXXXX")"
    roles="$(mktemp "${TMPDIR:-/tmp}/pod-kill-roles.XXXXXX")"
    stopfile="$(mktemp -u "${TMPDIR:-/tmp}/pod-kill-stop.XXXXXX")"
    # shellcheck disable=SC2329  # вызывается через trap EXIT ниже
    cleanup_pod_kill() {
        touch "$stopfile" 2>/dev/null || true
        [[ -n "$writer_pid" ]] && kill "$writer_pid" 2>/dev/null || true
        [[ -n "$role_pid" ]] && kill "$role_pid" 2>/dev/null || true
        [[ -n "$writer_pid" ]] && wait "$writer_pid" 2>/dev/null || true
        [[ -n "$role_pid" ]] && wait "$role_pid" 2>/dev/null || true
        rm -f "$ledger" "$roles" "$stopfile"
    }
    trap cleanup_pod_kill EXIT

    (
        while [[ ! -f "$stopfile" ]]; do
            now="$(date +%s.%N)"
            if out="$(psql_write 2>&1)"; then
                printf 'ok|%s\n' "$now" >> "$ledger"
            else
                printf 'err|%s|%s\n' "$now" "$(tr '\n' ' ' <<< "$out" | head -c 200)" >> "$ledger"
            fi
            sleep 0.2
        done
    ) &
    writer_pid=$!

    (
        tick=0
        while [[ ! -f "$stopfile" ]]; do
            tick=$(( tick + 1 ))
            writable=0
            for data_pod in $(data_pods "$variant"); do
                value="$(kubectl -n "$NAMESPACE" exec "$data_pod" -c "$container" -- \
                    psql -X -q -A -t -U postgres -d postgres \
                    -c "select pg_is_in_recovery()" 2>/dev/null || true)"
                [[ "$(tr -d '[:space:]' <<< "$value")" == "f" ]] &&
                    writable=$(( writable + 1 ))
            done
            printf '%s|%s\n' "$(date +%s.%N)" "$writable" >> "$roles"
            sleep 2
        done
    ) &
    role_pid=$!

    sleep 2
    start_epoch="$(date +%s.%N)"
    name="$(unique_name pod-kill "$variant")"
    info "$variant: pod-kill $pod"
    kubectl apply -f - <<EOF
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
    # У pod-kill без duration в статусе нет общей phase: в CRD есть только
    # условия и фаза containerRecords. Ждём AllInjected=True, а снятие
    # последствий проверяем по writer/roles ledger.
    wait_condition podchaos "$name" AllInjected 120

    wait_deadline=$(( SECONDS + 180 ))
    while (( SECONDS < wait_deadline )); do
        read -r first_err first_ok < <(awk -F'|' -v t0="$start_epoch" '
            {
                if ($1 == "err" && $2 + 0 >= t0 + 0 && first_err == "") first_err = $2 + 0;
                if ($1 == "ok" && $2 + 0 >= t0 + 0 && first_err != "" && first_ok == "" && $2 + 0 > first_err + 0)
                    first_ok = $2 + 0;
            }
            END { printf "%s %s\n", (first_err == "" ? "none" : sprintf("%.3f", first_err)), (first_ok == "" ? "none" : sprintf("%.3f", first_ok)) }
        ' "$ledger")
        if [[ "$first_err" != "none" && "$first_ok" != "none" ]]; then
            now="$(date +%s.%N)"
            awk -v now="$now" -v ok="$first_ok" 'BEGIN { exit !(now + 0 >= ok + 3) }' && break
        elif [[ "$first_err" == "none" ]]; then
            now="$(date +%s.%N)"
            awk -v now="$now" -v t0="$start_epoch" 'BEGIN { exit !(now + 0 >= t0 + 10) }' && break
        fi
        sleep 0.5
    done

    touch "$stopfile"
    kill "$writer_pid" "$role_pid" 2>/dev/null || true
    wait "$writer_pid" 2>/dev/null || true
    wait "$role_pid" 2>/dev/null || true
    writer_pid=""
    role_pid=""

    read -r failed_s resumed_s errors confirmed < <(awk -F'|' -v t0="$start_epoch" '
        $1 == "err" && $2 + 0 >= t0 + 0 {
            if (first_err == "") {
                first_err = $2 + 0;
                first_ok = "";
            }
            errors++;
        }
        $1 == "ok" && $2 + 0 >= t0 + 0 {
            confirmed++;
            if (first_ok == "" && (first_err == "" || $2 + 0 > first_err + 0))
                first_ok = $2 + 0;
        }
        END {
            printf "%s %s %d %d\n", \
                (first_err == "" ? "none" : sprintf("%.2f", first_err - t0)), \
                (first_ok == "" ? "none" : sprintf("%.2f", first_ok - t0)), \
                errors + 0, confirmed + 0;
        }
    ' "$ledger")

    # Кластер должен сойтись к одному пишущему primary после pod-kill.
    local converge_deadline=$(( SECONDS + 120 ))
    while :; do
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
    max_writable="$(awk -F'|' '$2 + 0 > m { m = $2 + 0 } END { print m + 0 }' "$roles")"

    echo "==> pod-kill: итог"
    printf 'variant: %s\n' "$variant"
    printf 'killed_primary: %s\n' "$pod"
    printf 'node: %s\n' "$node"
    printf 'write_failed_after_s: %s\n' "$failed_s"
    printf 'write_resumed_after_s: %s\n' "$resumed_s"
    printf 'write_errors: %s\n' "$errors"
    printf 'confirmed_writes: %s\n' "$confirmed"
    printf 'writable_primaries: %s\n' "$writable"
    printf 'max_writable_primaries: %s\n' "$max_writable"

    (( writable <= 1 )) ||
        die "$variant: пишущих primary $writable после pod-kill, ожидался один"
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
# и через PgBouncer/pooler. Для fencing важен отказ записи именно на старом
# primary, а не только переключение пулера.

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

variant_pooler() {
    case "$1" in
        cnpg) echo "cnpg-pooler" ;;
        zalando) echo "zalando-pooler" ;;
        percona) echo "percona-pgbouncer" ;;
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
    local secret key user db container pooler password old old_ip
    local probe out first_pooler_fail="" first_direct_fail=""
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
    pooler="$(variant_pooler "$variant")"
    password="$(kubectl -n "$NAMESPACE" get secret "$secret" \
        -o go-template="{{ index .data \"$key\" }}" 2>/dev/null | base64 -d || true)"
    [[ -n "$password" ]] || die "$variant: не прочитать пароль из секрета $secret"
    psql_sql() {
        local host="$1" sql="$2"
        kubectl -n "$NAMESPACE" exec "$probe" -c "$container" -- \
            env PGPASSWORD="$password" PGSSLMODE=require PGCONNECT_TIMEOUT=3 \
            PGOPTIONS='-c statement_timeout=5000' \
            psql -X -q -A -t -v ON_ERROR_STOP=1 \
            -h "$host" -U "$user" -d "$db" -c "$sql" 2>&1
    }

    # Проверяющий под должен быть вне изолируемого узла и реально ходить
    # через пулер: после пересоздания подов на узле Cilium может оставить
    # у старого пода залипшую трансляцию ClusterIP, и psql виснет по
    # таймауту, хотя прямой IP пода отвечает.
    probe=""
    local candidate candidate_node
    while IFS= read -r candidate; do
        [[ -z "$candidate" ]] && continue
        candidate_node="$(kubectl -n "$NAMESPACE" get pod "$candidate" \
            -o jsonpath='{.spec.nodeName}' 2>/dev/null || true)"
        [[ -n "$candidate_node" && "$candidate_node" != "$node" ]] || continue
        probe="$candidate"
        if psql_sql "$pooler" "select 1" >/dev/null 2>&1; then
            break
        fi
        probe=""
    done < <(data_pods "$variant")
    [[ -n "$probe" ]] ||
        die "$variant: нет пода вне узла $node, который ходит через пулер $pooler"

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

    info "$variant: готовлю таблицу fence_probe через пулер $pooler"
    local create_sql="create table if not exists fence_probe (id bigserial primary key, ts timestamptz default now(), note text)"
    if ! psql_sql "$pooler" "$create_sql" >/dev/null; then
        psql_sql "$pooler" "$create_sql" ||
            die "$variant: не удалось создать fence_probe через $pooler"
    fi
    psql_probe "$pooler" >/dev/null ||
        die "$variant: не удалось писать в $pooler до эксперимента"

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
        if out="$(psql_probe "$pooler" 2>&1)"; then
            printf 'pooler|%s\n' "$(tr -d '[:space:]' <<< "$out")" >> "$ledger"
        else
            [[ -z "$first_pooler_fail" ]] && first_pooler_fail=$(( SECONDS - started ))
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
        if psql_probe "$pooler" >/dev/null 2>&1; then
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
    # прямых успешных записей, new_id — первый ответ пулера уже от другого
    # сервера. Всё, что старый primary подтвердил после этого момента, и есть
    # окно двух primary.
    overlap_s="0.000"; acked_old=0; first_new_s="none"; last_old_s="none"
    if [[ -s "$ledger" ]]; then
        read -r overlap_s acked_old first_new_s last_old_s < <(awk -F'|' '
            {
                kind=$1; epoch=$2+0; id=$3"|"$4"|"$5;
                if (kind=="direct" && old_id=="") old_id=id;
                if (kind=="direct" && id==old_id) last_old=epoch;
                if (kind=="pooler" && old_id!="" && id!=old_id && new_id=="") {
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
    printf 'pooler_write_failed_after_s: %s\n' "${first_pooler_fail:-none}"
    printf 'old_primary_write_failed_after_s: %s\n' "${first_direct_fail:-none}"
    printf 'old_primary_error: %s\n' "${direct_error:-none}"
    printf 'pooler_write_recovered_s: %s\n' "${recovered_s:-none}"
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

# -- nlb-disable --------------------------------------------------------
#
# Единственный сценарий, который меняет ресурс облака: зона выключается не
# на узлах, а на Network Load Balancer Traefik (`yc load-balancer nlb
# disable-zones`). Узлы, поды, PVC и API server живы, гаснет только доставка
# внешнего трафика через балансировщик. Поэтому это не отказ зоны: проверяется
# внешний маршрут до Grafana и vmselect, а не кворум Postgres. Инвариант —
# вторая реплика Traefik в живой зоне принимает трафик, пока первая зона
# выключена на балансировщике.
#
# YC ограничивает изменение зон NLB одним вызовом в две минуты, поэтому
# возврат зоны повторяется с паузой 130 с, а состояние пишется в файл: если
# скрипт упал или его прервали, `cleanup` вернёт зону в балансировку.

NLB_ID="${CHAOS_NLB_ID:-}"
NLB_HOLD="${CHAOS_NLB_HOLD:-180}"
NLB_STATE_FILE="${CHAOS_NLB_STATE_FILE:-${TMPDIR:-/tmp}/k8s-postgresql-lab-nlb-disable.state}"
INGRESS_NAMESPACE="${CHAOS_INGRESS_NAMESPACE:-traefik}"
INGRESS_SERVICE="${CHAOS_INGRESS_SERVICE:-traefik}"
INGRESS_IP="${CHAOS_INGRESS_IP:-}"
MASTER_ZONE="${CHAOS_MASTER_ZONE:-}"
NLB_ACTIVE_ID=""
NLB_ACTIVE_ZONE=""
NLB_DISABLED=0

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"

terraform_output() {
    local name="$1"
    [[ -d "$REPO_DIR/terraform" ]] || return 0
    terraform -chdir="$REPO_DIR/terraform" output -raw "$name" 2>/dev/null || true
}

ingress_ip() {
    local ip="$INGRESS_IP"
    [[ -n "$ip" ]] || ip="$(terraform_output ingress_public_ip)"
    if [[ -z "$ip" ]]; then
        ip="$(kubectl -n "$INGRESS_NAMESPACE" get service "$INGRESS_SERVICE" \
            -o jsonpath='{.status.loadBalancer.ingress[0].ip}' 2>/dev/null || true)"
    fi
    [[ -n "$ip" ]] || die "не удалось определить публичный IP балансировщика: задайте CHAOS_INGRESS_IP"
    printf '%s' "$ip"
}

nlb_detect() {
    local ip="$1" id
    [[ -n "$NLB_ID" ]] && return 0
    command -v yc >/dev/null 2>&1 || die "для nlb-disable нужен yc CLI"
    id="$(yc load-balancer nlb list --format json 2>/dev/null |
        jq -r --arg ip "$ip" '
          .[] as $n
          | ($n.listeners // [])[]
          | (if has("external_address_spec") then .external_address_spec else . end)
          | (if type == "array" then .[] else . end)
          | select((.address // "") == $ip)
          | $n.id' 2>/dev/null | head -1)"
    [[ -n "$id" ]] ||
        die "не нашёл NLB с внешним адресом $ip: задайте CHAOS_NLB_ID"
    NLB_ID="$id"
}

nlb_zone_disabled() {
    local zone="$1"
    yc load-balancer nlb get "$NLB_ID" --format json 2>/dev/null |
        jq -r --arg zone "$zone" '
          [(.disable_zone_statuses // [])
           | .[]
           | select((.zone_id // .zoneId // .zone) == $zone)] | length' 2>/dev/null ||
        echo "?"
}

nlb_state_write() {
    printf '%s %s\n' "$NLB_ID" "$1" > "$NLB_STATE_FILE"
}

nlb_state_clear() {
    rm -f "$NLB_STATE_FILE"
}

# Возврат зоны в балансировку. Идемпотентно: если зона уже вернулась по
# --duration, это не ошибка восстановления.
nlb_enable_zone() {
    local zone="$1" attempt disabled
    (( NLB_DISABLED )) || return 0
    info "возвращаю зону $zone в балансировку NLB $NLB_ID"
    for attempt in 1 2 3; do
        if yc load-balancer nlb enable-zones "$NLB_ID" --zones="$zone" >/dev/null 2>&1; then
            NLB_DISABLED=0
            nlb_state_clear
            return 0
        fi
        disabled="$(nlb_zone_disabled "$zone")"
        if [[ "$disabled" == "0" ]]; then
            info "зона уже в балансировке (истёк --duration или запрос применился)"
            NLB_DISABLED=0
            nlb_state_clear
            return 0
        fi
        if (( attempt < 3 )); then
            info "enable-zones не прошёл (зон в блокировке: $disabled), повтор через 130 с — лимит одно изменение зон в две минуты"
            sleep 130
        fi
    done
    echo "предупреждение: не удалось вернуть зону $zone — верните вручную: yc load-balancer nlb enable-zones $NLB_ID --zones=$zone" >&2
    return 1
}

nlb_cleanup() {
    [[ -n "$NLB_ACTIVE_ID" ]] || return 0
    NLB_ID="$NLB_ACTIVE_ID"
    nlb_enable_zone "$NLB_ACTIVE_ZONE" || true
}

# --duration у yc принимает минуты: округляем вверх, минимум одна.
nlb_duration_minutes() {
    local seconds="$1"
    local minutes=$(( (seconds + 59) / 60 ))
    (( minutes < 1 )) && minutes=1
    printf '%s' "$minutes"
}

master_zone() {
    local id zone
    [[ -n "$MASTER_ZONE" ]] && { printf '%s' "$MASTER_ZONE"; return 0; }
    command -v yc >/dev/null 2>&1 || return 0
    id="$(terraform_output cluster_id)"
    if [[ -z "$id" ]]; then
        local context
        context="$(kubectl config current-context 2>/dev/null || true)"
        [[ "$context" == yc-* ]] && id="${context#yc-}"
    fi
    [[ -n "$id" ]] || return 0
    zone="$(yc managed-kubernetes cluster get --id "$id" --format json 2>/dev/null |
        jq -r '.master.zonal.zone_id // .master.zonal_master.zone_id // .master.master_zonal.zone_id // empty' 2>/dev/null ||
        true)"
    printf '%s' "$zone"
}

traefik_rows() {
    local pod node zone
    kubectl -n "$INGRESS_NAMESPACE" get pods \
        -l app.kubernetes.io/name=traefik -o json 2>/dev/null |
    jq -r '.items[] | [.metadata.name, (.spec.nodeName // ""),
        (.status.phase // "")] | @tsv' |
    while IFS=$'\t' read -r pod node phase; do
        [[ -z "$pod" ]] && continue
        zone="$(kubectl get node "$node" \
            -o jsonpath='{.labels.topology\.kubernetes\.io/zone}' 2>/dev/null || true)"
        printf '%s\t%s\t%s\t%s\n' "$pod" "$node" "${zone:-unknown}" "${phase:-unknown}"
    done
}

preflight_traefik() {
    local zone="$1" rows total=0 outside=0 pod node pod_zone phase
    rows="$(traefik_rows)"
    [[ -n "$rows" ]] ||
        die "в namespace $INGRESS_NAMESPACE нет подов Traefik: сценарий проверяет внешний маршрут"
    info "Traefik: раскладка под → узел → зона → фаза"
    printf '%-42s %-28s %-18s %s\n' POD NODE ZONE PHASE
    while IFS=$'\t' read -r pod node pod_zone phase; do
        printf '%-42s %-28s %-18s %s\n' "$pod" "$node" "$pod_zone" "$phase"
        total=$(( total + 1 ))
        [[ "$pod_zone" != "$zone" && "$phase" == "Running" ]] && outside=$(( outside + 1 ))
    done <<< "$rows"
    if (( total < 2 )); then
        if (( FORCE )); then
            echo "предупреждение: реплик Traefik меньше двух ($total); --force" >&2
        else
            die "реплик Traefik меньше двух ($total): отключение зоны уносит внешний доступ, повторите с --force"
        fi
    fi
    if (( outside == 0 )); then
        if (( FORCE )); then
            echo "предупреждение: все живые поды Traefik в зоне $zone; внешний доступ не сохранится, --force" >&2
        else
            die "все живые поды Traefik в зоне $zone: отключение зоны уносит внешний доступ, повторите с --force"
        fi
    fi
}

http_status() {
    local url="$1"
    curl -s -m 5 -o /dev/null -w '%{http_code}' "$url" 2>/dev/null || true
}

grafana_ok() {
    local ip="$1"
    [[ "$(http_status "http://grafana.${ip}.sslip.io/api/health")" == "200" ]]
}

vmselect_ok() {
    local ip="$1"
    curl -fsS -m 5 -G "http://vmselect.${ip}.sslip.io/select/0/prometheus/api/v1/query" \
        --data-urlencode 'query=1' >/dev/null 2>&1
}

pick_db_variant() {
    local variant
    for variant in $VARIANTS; do
        if [[ -n "$(data_pods "$variant")" ]]; then
            printf '%s' "$variant"
            return 0
        fi
    done
    return 1
}

# Запись в базу через PgBouncer/pooler: при отключении зоны на NLB Postgres,
# Patroni и пулеры не участвуют, поэтому запись должна проходить всё окно.
db_write_probe() {
    local variant="$1" note="$2" pod secret key user db container pooler password
    pod="$(data_pods "$variant" | head -1)"
    [[ -n "$pod" ]] || return 1
    secret="$(variant_secret "$variant")"
    key="$(variant_secret_key "$variant")"
    user="$(variant_db_user "$variant")"
    db="$(variant_db_name "$variant")"
    container="$(variant_container "$variant")"
    pooler="$(variant_pooler "$variant")"
    password="$(kubectl -n "$NAMESPACE" get secret "$secret" \
        -o go-template="{{ index .data \"$key\" }}" 2>/dev/null | base64 -d || true)"
    [[ -n "$password" ]] || return 1
    kubectl -n "$NAMESPACE" exec "$pod" -c "$container" -- \
        env PGPASSWORD="$password" PGSSLMODE=require PGCONNECT_TIMEOUT=3 \
        psql -X -q -A -t -v ON_ERROR_STOP=1 \
        -h "$pooler" -U "$user" -d "$db" \
        -c "create table if not exists nlb_probe (id bigserial primary key, ts timestamptz default now(), note text)" \
        -c "insert into nlb_probe(note) values ('$note')" >/dev/null 2>&1
}

cmd_nlb_disable() {
    local zone="${1:-}" duration seconds ip variant=""
    local window_minutes tick=0
    local grafana_total=0 grafana_fail=0 grafana_first_fail=""
    local vmselect_total=0 vmselect_fail=0 vmselect_first_fail=""
    local db_total=0 db_fail=0 db_first_fail=""
    local pod_zone pods_before pods_after
    local started

    [[ -n "$zone" ]] || die "nlb-disable: нужна зона, например ru-central1-a"
    duration="$(normalize_duration "${2:-${NLB_HOLD}s}")"
    seconds="$(duration_seconds "$duration")"
    (( seconds > 0 )) || die "nlb-disable: длительность должна быть больше нуля"

    local zones
    zones="$(node_zones)"
    [[ -n "$zones" ]] || die "не удалось получить зоны узлов"
    echo "$zones" | grep -qx "$zone" ||
        die "зоны '$zone' нет среди узлов: $(echo "$zones" | tr '\n' ' ')"

    local control
    control="$(master_zone)"
    [[ -n "$control" ]] ||
        die "nlb-disable: не удалось определить зону мастера (нужен yc или CHAOS_MASTER_ZONE): отказ fail-closed"
    if [[ "$zone" == "$control" ]]; then
        die "мастер в зоне $zone: отключение зоны на балансировщике не покрывает отказ control plane, выберите другую зону"
    fi

    preflight_traefik "$zone"

    ip="$(ingress_ip)"
    nlb_detect "$ip"
    info "NLB для $ip: $NLB_ID"

    variant="$(pick_db_variant || true)"
    if [[ -n "$variant" ]]; then
        if ! db_write_probe "$variant" "before"; then
            echo "предупреждение: запись в $variant до эксперимента не прошла" >&2
            variant=""
        fi
    else
        echo "предупреждение: в $NAMESPACE нет подов данных, запись в базу не проверяется" >&2
    fi

    pods_before="$(kubectl -n "$NAMESPACE" get pods --no-headers 2>/dev/null | wc -l)"

    NLB_ACTIVE_ID="$NLB_ID"
    NLB_ACTIVE_ZONE="$zone"
    NLB_DISABLED=1
    nlb_state_write "$zone"
    # Возврат зоны при любом выходе: Ctrl-C, ошибка apply, падение скрипта.
    trap 'nlb_cleanup' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM

    window_minutes="$(nlb_duration_minutes "$seconds")"
    info "отключаю зону $zone на NLB $NLB_ID на ${window_minutes}m (окно ${seconds}s)"
    if ! yc load-balancer nlb disable-zones "$NLB_ID" --zones="$zone" \
        --duration="${window_minutes}m" >/dev/null 2>&1; then
        die "yc load-balancer nlb disable-zones завершился ошибкой"
    fi
    if [[ "$(nlb_zone_disabled "$zone")" != "1" ]]; then
        die "зона $zone не появилась в disable_zone_statuses NLB $NLB_ID"
    fi

    started="$SECONDS"
    while (( SECONDS - started < seconds )); do
        grafana_total=$(( grafana_total + 1 ))
        if grafana_ok "$ip"; then :; else
            grafana_fail=$(( grafana_fail + 1 ))
            [[ -z "$grafana_first_fail" ]] && grafana_first_fail=$(( SECONDS - started ))
        fi
        vmselect_total=$(( vmselect_total + 1 ))
        if vmselect_ok "$ip"; then :; else
            vmselect_fail=$(( vmselect_fail + 1 ))
            [[ -z "$vmselect_first_fail" ]] && vmselect_first_fail=$(( SECONDS - started ))
        fi
        tick=$(( tick + 1 ))
        if [[ -n "$variant" ]] && (( tick % 3 == 0 )); then
            db_total=$(( db_total + 1 ))
            if db_write_probe "$variant" "during"; then :; else
                db_fail=$(( db_fail + 1 ))
                [[ -z "$db_first_fail" ]] && db_first_fail=$(( SECONDS - started ))
            fi
        fi
        sleep 5
    done

    info "возвращаю зону $zone в балансировку"
    nlb_enable_zone "$zone" || true

    # Проверка после окна: внешний вход и запись должны работать.
    local grafana_after="ok" vmselect_after="ok" db_after="ok"
    grafana_ok "$ip" || grafana_after="fail"
    vmselect_ok "$ip" || vmselect_after="fail"
    if [[ -n "$variant" ]]; then
        db_write_probe "$variant" "after" || db_after="fail"
    fi

    pods_after="$(kubectl -n "$NAMESPACE" get pods --no-headers 2>/dev/null | wc -l)"
    pod_zone="$(kubectl get nodes -l "topology.kubernetes.io/zone=$zone" \
        -o jsonpath='{range .items[*]}{.metadata.name}{" "}{end}' 2>/dev/null || true)"

    echo "==> nlb-disable: итог"
    printf 'zone: %s\n' "$zone"
    printf 'nlb: %s\n' "$NLB_ID"
    printf 'window_s: %s\n' "$seconds"
    printf 'zone_nodes: %s\n' "${pod_zone% }"
    printf 'grafana_checks: %s\n' "$grafana_total"
    printf 'grafana_failures: %s\n' "$grafana_fail"
    printf 'grafana_first_failure_s: %s\n' "${grafana_first_fail:-none}"
    printf 'grafana_after: %s\n' "$grafana_after"
    printf 'vmselect_checks: %s\n' "$vmselect_total"
    printf 'vmselect_failures: %s\n' "$vmselect_fail"
    printf 'vmselect_first_failure_s: %s\n' "${vmselect_first_fail:-none}"
    printf 'vmselect_after: %s\n' "$vmselect_after"
    printf 'db_variant: %s\n' "${variant:-none}"
    printf 'db_checks: %s\n' "$db_total"
    printf 'db_failures: %s\n' "$db_fail"
    printf 'db_first_failure_s: %s\n' "${db_first_fail:-none}"
    printf 'db_after: %s\n' "$db_after"
    printf 'pods_before: %s\n' "$pods_before"
    printf 'pods_after: %s\n' "$pods_after"

    if (( grafana_fail > 0 )) || (( vmselect_fail > 0 )); then
        die "внешний доступ через NLB не сохранился: Grafana $grafana_fail/$grafana_total, vmselect $vmselect_fail/$vmselect_total отказов"
    fi
    if (( db_fail > 0 )) || [[ "$db_after" != "ok" ]]; then
        die "запись в базу пострадала: $db_fail/$db_total отказов за окно, после окна $db_after"
    fi
}

# Файл состояния переживает падение скрипта: cleanup должен вернуть зону,
# даже если trap не сработал (например, убили процесс).
nlb_restore_from_state() {
    [[ -f "$NLB_STATE_FILE" ]] || return 0
    local id zone
    read -r id zone < "$NLB_STATE_FILE" || true
    [[ -n "${id:-}" && -n "${zone:-}" ]] || { nlb_state_clear; return 0; }
    NLB_ID="$id"
    NLB_ACTIVE_ID="$id"
    NLB_ACTIVE_ZONE="$zone"
    NLB_DISABLED=1
    info "в состоянии осталось отключение зоны $zone на NLB $id"
    nlb_enable_zone "$zone" || true
}

cmd_status() {
    require_chaos_mesh
    kubectl -n "$NAMESPACE" get podchaos,networkchaos,stresschaos \
        -o custom-columns='KIND:.kind,NAME:.metadata.name,PHASE:.status.experiment.phase' \
        --ignore-not-found
}

cmd_cleanup() {
    nlb_restore_from_state || true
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
        nlb-disable)
            # Меняется ресурс облака (зона на NLB), CR Chaos Mesh не нужен.
            require_e2e_context
            shift
            local -a nlb_rest=()
            local nlb_arg
            for nlb_arg in "$@"; do
                if [[ "$nlb_arg" == "--force" ]]; then
                    FORCE=1
                else
                    nlb_rest+=("$nlb_arg")
                fi
            done
            cmd_nlb_disable "${nlb_rest[@]}"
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
