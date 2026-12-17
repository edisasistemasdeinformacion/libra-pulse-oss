# Funciones comunes del banco e2e para esperar a Grafana. Se cargan con «.» desde
# arrancar.sh y mcp_oauth.sh.
#
# /api/health da 200 antes de que Grafana acabe de arrancar: durante el primer
# minuto aún carga el provisioning y SQLite se bloquea (SQLITE_BUSY); en una
# máquina cargada, durante varios minutos.
# En ese rato un /api/user puede tardar más de 5 s (pulse-oauth deja el login
# «sin comprobar»), /mcp da 503 y la búsqueda de mcp-grafana da 500 (issue #64).
# Por eso, además de /api/health, se espera a que las consultas autenticadas
# que fallaban (/api/user del login y la búsqueda de mcp-grafana) contesten
# rápido varias veces seguidas.

# Respuestas rápidas seguidas que se piden y umbral de «rápida» (segundos).
E2E_RAPIDAS_SEGUIDAS="${E2E_RAPIDAS_SEGUIDAS:-5}"
E2E_UMBRAL_RAPIDA="${E2E_UMBRAL_RAPIDA:-1}"

# esperar_grafana_estable <contenedor> <segundos> <usuario> <password>: espera a que
# /api/health dé 200 y después a que GET /api/user y GET /api/search (autenticados por
# Basic) contesten 200 en menos de E2E_UMBRAL_RAPIDA s cada una, E2E_RAPIDAS_SEGUIDAS
# veces seguidas. Imprime cuánto tardó cada fase. Devuelve 1 si se acaba el tiempo.
esperar_grafana_estable() {
    local contenedor="$1" espera="$2" usuario="$3" pass="$4"
    local inicio salud="" seguidas=0 r ruta rapida
    inicio=$(date +%s)
    while [ $(( $(date +%s) - inicio )) -lt "$espera" ]; do
        if [ -z "$salud" ]; then
            if [ "$(MSYS_NO_PATHCONV=1 docker exec "$contenedor" curl -s -o /dev/null -w '%{http_code}' \
                    --max-time 5 http://127.0.0.1:3000/api/health 2>/dev/null)" = "200" ]; then
                salud=$(( $(date +%s) - inicio ))
                echo "[e2e] /api/health en ${salud} s; esperando a que Grafana acabe de arrancar..."
            else
                sleep 2
            fi
            continue
        fi
        rapida=1
        for ruta in /api/user '/api/search?limit=1'; do
            r="$(MSYS_NO_PATHCONV=1 docker exec "$contenedor" curl -s -o /dev/null -w '%{http_code} %{time_total}' \
                --max-time 10 -u "${usuario}:${pass}" "http://127.0.0.1:3000${ruta}" 2>/dev/null)"
            # «200 0.0123»: código y segundos
            awk -v r="$r" -v u="$E2E_UMBRAL_RAPIDA" 'BEGIN { split(r, c, " "); exit !(c[1] == 200 && c[2] < u) }' \
                || rapida=""
        done
        if [ -n "$rapida" ]; then
            seguidas=$((seguidas + 1))
            if [ "$seguidas" -ge "$E2E_RAPIDAS_SEGUIDAS" ]; then
                echo "[e2e] Grafana estable en $(( $(date +%s) - inicio )) s"
                return 0
            fi
        else
            seguidas=0
        fi
        sleep 1
    done
    return 1
}
