#!/bin/sh
# =============================================================================
# Rotación de los ficheros alert-<bd>.log del exporter de Oracle.
# Si un fichero supera el tamaño máximo, se deja solo su última línea (el
# exporter reanuda desde la última entrada del fichero) conservando el mismo
# inode, para que Alloy siga leyéndolo sin perder la posición del resto.
# Los sqltext-<bd>.log no pasan por aquí: los rota sql_texto.py renombrándolos,
# porque recortarlos perdía lo escrito entre el tail y el truncado.
# =============================================================================
DIR=/data/oracle-exporter/alert
MAX_BYTES=$((50 * 1024 * 1024))

while true; do
    for f in "$DIR"/alert-*.log; do
        [ -f "$f" ] || continue
        if [ "$(stat -c %s "$f")" -gt "$MAX_BYTES" ]; then
            ultima=$(tail -n 1 "$f")
            printf '%s\n' "$ultima" > "$f"
            echo "[oracle-alert-rotate] Rotado $f"
        fi
    done
    sleep 600
done
