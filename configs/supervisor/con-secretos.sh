#!/bin/sh
# =============================================================================
# Arranca un programa de Supervisor con solo los secretos que necesita.
#
#   pulse-con-secretos <usuario> <VAR>[,<VAR>...] <orden> [argumentos...]
#
# entrypoint.sh deja cada secreto en /run/pulse-secretos/<VAR> (600 root) y los
# quita del entorno antes de arrancar supervisord: así Loki, Tempo, Prometheus,
# Alloy y el resto de programas no los heredan. Este script lo lanza Supervisor
# como root, lee los secretos pedidos, los pone en el entorno y ejecuta la orden
# como <usuario> (con setpriv, como como_telemetry en entrypoint.sh). Un secreto
# sin fichero (p. ej. PULSE_SECRETO_OAUTH sin definir) no se exporta.
# =============================================================================
set -eu

DIR=/run/pulse-secretos

if [ "$#" -lt 3 ]; then
    echo "uso: pulse-con-secretos <usuario> <VAR>[,<VAR>...] <orden> [argumentos...]" >&2
    exit 2
fi
usuario=$1
variables=$2
shift 2

for v in $(printf '%s' "$variables" | tr ',' ' '); do
    case "$v" in
        *[!A-Za-z0-9_]* | [0-9]*)
            echo "pulse-con-secretos: nombre de variable no válido: $v" >&2
            exit 2
            ;;
    esac
    if [ -f "$DIR/$v" ]; then
        # printf sin salto de línea al guardar: el valor llega tal cual
        valor=$(cat "$DIR/$v")
        export "$v=$valor"
    fi
done

if [ "$usuario" = root ]; then
    exec "$@"
fi
exec setpriv --reuid="$usuario" --regid="$usuario" --init-groups -- "$@"
