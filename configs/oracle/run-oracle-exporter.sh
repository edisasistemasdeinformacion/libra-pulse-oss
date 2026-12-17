#!/bin/sh
# =============================================================================
# Arranque del exporter de Oracle bajo Supervisor.
# Si el entrypoint no ha generado la configuración (no hay BD configuradas),
# queda en espera sin consumir recursos: así Supervisor puede tratar como fallo
# cualquier salida rápida del exporter (startsecs=10, startretries=3).
# =============================================================================
CONFIG=/run/oracle-exporter/config.yaml

if [ ! -s "$CONFIG" ]; then
    echo "[oracle-exporter] Sin bases de datos configuradas: no se arranca (en espera)."
    exec sleep infinity
fi

exec /opt/oracle-exporter/oracledb_exporter --config.file="$CONFIG"
