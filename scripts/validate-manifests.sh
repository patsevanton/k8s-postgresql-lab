#!/usr/bin/env bash
# Проверка манифестов стенда без кластера.
#
# kubeconform сверяет operators/ и monitoring/
# со схемами Kubernetes 1.35 и CRD из datreeio/CRDs-catalog, yamllint ловит
# битую табуляцию, дубли ключей и кривые отступы. Ни kubectl, ни сети до
# кластера не нужно; нужна только сеть до схем CRD.
#
# Схем CRD в каталоге нет у части операторов (PerconaPGCluster, SGCluster,
# BackupConfig и остальные StackGres). Такие ресурсы kubeconform помечает
# skipped; гейт стоит на invalid = 0, а не на «все ресурсы проверены»: иначе
# проверка падала бы на каждом новом CRD.
#
# Манифесты восстановления содержат ${VAR}-подстановки и как есть не прошли бы
# схемы (например, timestamp в Zalando). Перед проверкой подстановки заменяются
# примерами значений: структура документа проверяется, реальные значения
# приходят из окружения при запуске.
#
# Использование:
#   scripts/validate-manifests.sh            # проверка
#   KUBECONFORM=... YAMLLINT=... scripts/validate-manifests.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

KUBECONFORM="${KUBECONFORM:-kubeconform}"
YAMLLINT="${YAMLLINT:-yamllint}"
KUBERNETES_VERSION="${KUBERNETES_VERSION:-1.35.0}"
# Значение по умолчанию задаём отдельной строкой: внутри ${VAR:-...} пара
# закрывающих скобок шаблона {{.Group}} обрывает подстановку bash.
CRD_CATALOG="${CRD_CATALOG:-}"
if [[ -z "$CRD_CATALOG" ]]; then
    CRD_CATALOG='https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'
fi

for tool in "$KUBECONFORM" "$YAMLLINT"; do
    command -v "$tool" >/dev/null 2>&1 ||
        { echo "не найдена утилита $tool" >&2; exit 2; }
done

# chaos/values.yaml — values чарта Chaos Mesh, а не манифест: kind у него нет.
mapfile -t MANIFESTS < <(
    find operators monitoring -type f \( -name '*.yaml' -o -name '*.yml' \) -print
)

(( ${#MANIFESTS[@]} > 0 )) || { echo "манифесты не найдены" >&2; exit 2; }

echo "==> yamllint: ${#MANIFESTS[@]} файлов"
if ! "$YAMLLINT" -f parsable -c .yamllint "${MANIFESTS[@]}"; then
    echo "yamllint нашёл ошибки" >&2
    exit 1
fi

# Подстановки в манифестах backup/restore: значения-примеры, удовлетворяющие
# схемам. ${RESTORE_TARGET_TIME} — единственное, у чего схема проверяет формат.
TMPDIR_RENDER="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_RENDER"' EXIT

copy_with_substitutions() {
    local file="$1" target="$TMPDIR_RENDER/$1"
    mkdir -p "$(dirname "$target")"
    # shellcheck disable=SC2016  # ${VAR} — шаблон sed, а не подстановка bash.
    sed \
        -e 's|\${RESTORE_TARGET_TIME}|2026-01-01T00:00:00+00:00|g' \
        -e 's|\${RESTORE_SIZE}|10Gi|g' \
        -e 's|\${BACKUP_NAME}|example-backup|g' \
        -e 's|\${S3_ACCESS_KEY}|example-access-key|g' \
        -e 's|\${S3_SECRET_KEY}|example-secret-key|g' \
        -e 's|\${S3_BUCKET}|example-bucket|g' \
        -e 's|\${S3_ENDPOINT}|https://storage.yandexcloud.net|g' \
        -e 's|\${S3_PREFIX}|backups|g' \
        -e 's|\${S3_REGION}|ru-central1|g' \
        "$file" > "$target"
}

for file in "${MANIFESTS[@]}"; do
    copy_with_substitutions "$file"
done

echo "==> kubeconform: Kubernetes $KUBERNETES_VERSION, CRD-схемы из datreeio/CRDs-catalog"
if ! (cd "$TMPDIR_RENDER" && "$KUBECONFORM" \
        -strict \
        -ignore-missing-schemas \
        -kubernetes-version "$KUBERNETES_VERSION" \
        -skip CustomResourceDefinition \
        -schema-location default \
        -schema-location "$CRD_CATALOG" \
        -summary \
        "${MANIFESTS[@]}"); then
    echo "kubeconform нашёл невалидные манифесты" >&2
    exit 1
fi
