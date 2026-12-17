#!/usr/bin/env bash
# Construye la imagen e2e de Pulse y arranca el contenedor pulse-e2e en
# http://localhost:18080. Argumentos extra (p. ej. -e VAR=valor) se pasan a docker run.
# E2E_CONTENEDOR, E2E_PUERTO y E2E_IMAGEN cambian nombre, puerto y etiqueta (para
# no pisar el banco de otra sesión que use los valores por defecto).
set -euo pipefail

RAIZ="$(cd "$(dirname "$0")/../.." && pwd)"
PUERTO="${E2E_PUERTO:-18080}"
CONTENEDOR="${E2E_CONTENEDOR:-pulse-e2e}"
IMAGEN="${E2E_IMAGEN:-libra-pulse:e2e}"
# Segundos de espera a Grafana. El primer arranque (migraciones de grafana.db)
# tardó hasta 15 minutos con otros bancos de Pulse arrancando a la vez (issue #64).
ESPERA="${E2E_ESPERA:-1200}"
# shellcheck source=esperar_grafana.sh
. "$RAIZ/tests/e2e/esperar_grafana.sh"

# Imagen base: se construye del Dockerfile del repo y se reutiliza si ya existe
# (E2E_REBUILD_BASE=1 fuerza la reconstrucción).
if [ "${E2E_REBUILD_BASE:-0}" = "1" ] || ! docker image inspect libra-pulse:base-e2e >/dev/null 2>&1; then
    echo "[e2e] Construyendo imagen base libra-pulse:base-e2e (tarda varios minutos)..."
    docker build -t libra-pulse:base-e2e -f "$RAIZ/Dockerfile" "$RAIZ"
fi

echo "[e2e] Construyendo capa ${IMAGEN}..."
docker build -t "$IMAGEN" -f "$RAIZ/tests/e2e/Dockerfile.e2e" "$RAIZ"

# E2E_SOLO_CONSTRUIR=1: solo deja la imagen construida, sin arrancar el contenedor
# (la usa la prueba de actualización, tests/actualizacion).
if [ "${E2E_SOLO_CONSTRUIR:-0}" = "1" ]; then
    exit 0
fi

docker rm -f "$CONTENEDOR" >/dev/null 2>&1 || true
docker run -d --name "$CONTENEDOR" -p "${PUERTO}:80" \
    -e GRAFANA_ADMIN_USER=admin \
    -e GRAFANA_ADMIN_PASSWORD='e2e-Admin-1' \
    -e GRAFANA_HMAC_SECRET='e2e-hmac' \
    "$@" "$IMAGEN" >/dev/null

echo "[e2e] Esperando a Grafana (hasta ${ESPERA} s)..."
# Directamente contra Grafana dentro del contenedor, sin pasar por nginx
if esperar_grafana_estable "$CONTENEDOR" "$ESPERA" admin 'e2e-Admin-1'; then
    echo "[e2e] Pulse listo en http://localhost:${PUERTO}"
    exit 0
fi
echo "[e2e] ERROR: Pulse no arrancó a tiempo" >&2
docker logs --tail 50 "$CONTENEDOR" >&2
exit 1
