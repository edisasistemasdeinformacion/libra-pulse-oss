#!/usr/bin/env bash
# Calcula la versión y el tag de una build de Libra Pulse (lo usa release.yml).
#
# Uso: scripts/calcular_version.sh <beta|master>
#   Se ejecuta en la raíz del repo, con los tags ya descargados (git fetch --tags).
#   No crea ni sube ningún tag: eso lo hace release.yml cuando ya ha subido todo a S3.
#
# Salida (stdout, formato de $GITHUB_OUTPUT):
#   version=X.Y.Z
#   tag=vX.Y.Z-beta | vX.Y.Z
#   crear_tag=true | false   (false: el tag ya existe en HEAD; es un reintento)
# Si no se puede calcular, escribe ::error::<motivo> en stdout y sale con 1.
#
# Reglas:
#   - beta asigna el número: MAJOR.MINOR del fichero VERSION y el siguiente PATCH
#     libre de esa serie (cuenta vX.Y.Z y vX.Y.Z-beta). Serie nueva sin tags: X.Y.0.
#   - master reutiliza el número de la build de beta que se mergea. El HEAD de beta
#     mergeado (segundo padre del merge, o HEAD si no hay merge) debe tener su tag
#     vX.Y.Z-beta; solo se admite que vaya por delante del tag con cambios que no
#     lanzan la build de beta (PATHS_SIN_BUILD, igual que paths-ignore de release.yml).
set -euo pipefail

# Mismo criterio que paths-ignore de release.yml: un push a beta que solo toca
# esto no hace build ni crea tag. Un test comprueba que las dos listas coinciden.
PATHS_SIN_BUILD='^(README\.md|\.github/.*)$'

error() {
    echo "::error::$*"
    exit 1
}

RAMA="${1:-}"

es_version() { [[ "$1" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; }

calcular_beta() {
    local serie ultimo version tag_head
    [ -f VERSION ] || error "no existe el fichero VERSION"
    serie=$(tr -d ' \r\n' < VERSION)
    [[ "$serie" =~ ^[0-9]+\.[0-9]+$ ]] \
        || error "VERSION debe contener MAJOR.MINOR (p. ej. 1.1); contiene '${serie}'"

    # Reintento de una build que ya etiquetó HEAD: mismo número, sin tag nuevo.
    tag_head=$(git tag --points-at HEAD --list "v${serie}.*-beta" \
        | sed -E 's/^v//; s/-beta$//' | grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' \
        | sort -V | tail -1 || true)
    if [ -n "$tag_head" ]; then
        echo "version=${tag_head}"
        echo "tag=v${tag_head}-beta"
        echo "crear_tag=false"
        return
    fi

    ultimo=$(git tag --list "v${serie}.*" | sed -E 's/^v//; s/-beta$//' \
        | awk -F. -v s="$serie" 'NF == 3 && $1 "." $2 == s && $3 ~ /^[0-9]+$/' \
        | sort -V -u | tail -1)
    if [ -z "$ultimo" ]; then
        version="${serie}.0"
    else
        version="${serie}.$(( ${ultimo##*.} + 1 ))"
    fi
    echo "version=${version}"
    echo "tag=v${version}-beta"
    echo "crear_tag=true"
}

calcular_master() {
    local beta_head cand version cand_commit cambios publicado

    # Merge de la PR beta -> master: el segundo padre es el HEAD de beta mergeado.
    if beta_head=$(git rev-parse -q --verify 'HEAD^2' 2> /dev/null); then
        :
    else
        beta_head=$(git rev-parse HEAD)
    fi

    cand=$(git tag --merged "$beta_head" --list 'v*.*.*-beta' --sort=-version:refname \
        | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+-beta$' | head -1 || true)
    [ -n "$cand" ] || error "master no contiene ninguna build de beta (tag vX.Y.Z-beta): promover siempre desde beta"
    version="${cand#v}"; version="${version%-beta}"
    es_version "$version" || error "tag de beta no válido: ${cand}"

    cand_commit=$(git rev-parse "${cand}^{commit}")
    if [ "$cand_commit" != "$beta_head" ]; then
        cambios=$(git diff --name-only "$cand_commit" "$beta_head" | grep -Ev "$PATHS_SIN_BUILD" || true)
        if [ -n "$cambios" ]; then
            error "el HEAD de beta mergeado (${beta_head:0:12}) no tiene su tag vX.Y.Z-beta: el último es ${cand} y no incluye $(echo "$cambios" | wc -l) fichero(s). Espera a que la build de beta lo etiquete y relanza este job (Re-run jobs); si esa build no llegó a correr porque beta ya avanzó, vuelve a mergear beta en master."
        fi
    fi

    if publicado=$(git rev-parse -q --verify "refs/tags/v${version}^{commit}" 2> /dev/null); then
        if [ "$publicado" = "$(git rev-parse HEAD)" ]; then
            # Reintento: el tag de master ya está en este commit
            echo "version=${version}"
            echo "tag=v${version}"
            echo "crear_tag=false"
            return
        fi
        error "la build de beta ${version} ya está publicada como v${version}: no hay nada nuevo que promover desde beta"
    fi

    echo "version=${version}"
    echo "tag=v${version}"
    echo "crear_tag=true"
}

case "$RAMA" in
    beta)   calcular_beta ;;
    master) calcular_master ;;
    *)      error "uso: $0 <beta|master> (rama recibida: '${RAMA}')" ;;
esac
