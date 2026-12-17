#!/usr/bin/env bash
# Pruebas e2e del MCP de Pulse con login OAuth (pulse-oauth + nginx + mcp-grafana).
#
# Uso:
#   bash tests/e2e/arrancar.sh -e PULSE_URL_PUBLICA=http://localhost:18080
#   bash tests/e2e/mcp_oauth.sh                 # todas las pruebas
#   bash tests/e2e/mcp_oauth.sh prueba_x ...    # solo las indicadas
#
# prueba_sin_url_publica va la última: vuelve a arrancar pulse-e2e con arrancar.sh
# SIN PULSE_URL_PUBLICA, así que al terminar el contenedor queda sin OAuth. Para
# repetir las demás, volver a arrancarlo con -e PULSE_URL_PUBLICA=... como arriba.
# prueba_usuario_borrado espera 61 s (caché de usuarios activos de pulse-oauth) y
# comprueba que un uxiop recreado (por el auth proxy o, si este no lo hace, por la
# API) no hereda el token del borrado.
# prueba_grafana_caido_no_tira_la_renovacion para Grafana un rato (supervisorctl) y
# lo vuelve a arrancar al terminar, también si la prueba se corta a medias.
# prueba_cambio_de_contrasena_corta_los_tokens espera 61 s (la misma caché): Grafana mueve
# updatedAt al cambiar la contraseña y pulse-oauth rechaza las sesiones anteriores.
# prueba_renovacion_gastada_tras_reinicio reinicia pulse-oauth (supervisorctl).
# prueba_admin_bloqueado_no_tira_el_mcp deja al admin bloqueado 5 minutos (contraseñas
# malas en /login): va justo antes de prueba_sin_url_publica, que rearranca el contenedor.
DIR="$(cd "$(dirname "$0")" && pwd)"
# E2E_CONTENEDOR y E2E_PUERTO como en arrancar.sh (para no pisar el banco de otra sesión)
CONTENEDOR="${E2E_CONTENEDOR:-pulse-e2e}"
BASE="http://localhost:${E2E_PUERTO:-18080}"
ADMIN_USER="admin"
ADMIN_PASS="e2e-Admin-1"
REDIRECT="http://127.0.0.1:9999/callback"
META_RECURSO="$BASE/.well-known/oauth-protected-resource/mcp"
LOG_MCP="/var/log/supervisor/grafana-mcp.err"
FALLOS=0
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
# shellcheck source=esperar_grafana.sh
. "$DIR/esperar_grafana.sh"

INIT='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"e2e-mcp-oauth","version":"1.0"}}}'
INICIALIZADO='{"jsonrpc":"2.0","method":"notifications/initialized"}'
BUSCAR='{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"search_dashboards","arguments":{"query":""}}}'

# Llamada a la API de Grafana como admin, desde dentro del contenedor.
api_admin() { # metodo ruta [json]
    local m="$1" r="$2" d="${3:-}"
    if [ -n "$d" ]; then
        docker exec "$CONTENEDOR" curl -s -X "$m" -u "${ADMIN_USER}:${ADMIN_PASS}" \
            -H 'Content-Type: application/json' -d "$d" "http://127.0.0.1:3000$r"
    else
        docker exec "$CONTENEDOR" curl -s -X "$m" -u "${ADMIN_USER}:${ADMIN_PASS}" "http://127.0.0.1:3000$r"
    fi
}

# crear_usuario <login> <password> <rol>: lo crea (o lo deja existente) con el rol en la org 1.
crear_usuario() {
    local login="$1" pass="$2" rol="$3"
    api_admin POST /api/admin/users \
        "{\"name\":\"$login\",\"login\":\"$login\",\"email\":\"$login@e2e.local\",\"password\":\"$pass\"}" >/dev/null
    local id
    id="$(api_admin GET "/api/users/lookup?loginOrEmail=$login" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')"
    api_admin PATCH "/api/orgs/1/users/$id" "{\"role\":\"$rol\"}" >/dev/null
}

# dexec <comando...>: docker exec en pulse-e2e sin que Git Bash (Windows) convierta las rutas /...
dexec() { MSYS_NO_PATHCONV=1 docker exec "$CONTENEDOR" "$@"; }

# codigo <curl args...>: código HTTP de la petición.
codigo() { curl -s -o /dev/null -w '%{http_code}' "$@"; }

# campo_json <nombre>: valor de una cadena JSON leída por stdin (sin escapes; basta para ids y tokens).
campo_json() { sed -n "s/.*\"$1\" *: *\"\([^\"]*\)\".*/\1/p" | head -1; }

# token_oauth <usuario> <password> [prefijo]: flujo OAuth completo como lo haría un cliente MCP
# (registro dinámico, PKCE S256, formulario de login, canje del código). Imprime el
# token de acceso; si algo falla, imprime el paso en stderr y devuelve 1. Con prefijo,
# deja además el client_id en <prefijo>.cid y la respuesta de /token en <prefijo>.json.
token_oauth() {
    local usuario="$1" pass="$2" prefijo="${3:-}" resp client_id verifier challenge html peticion cab location code
    resp="$(curl -s -X POST -H 'Content-Type: application/json' \
        -d "{\"client_name\":\"e2e-mcp-oauth\",\"redirect_uris\":[\"$REDIRECT\"],\"token_endpoint_auth_method\":\"none\"}" \
        "$BASE/register")"
    client_id="$(printf '%s' "$resp" | campo_json client_id)"
    [ -n "$client_id" ] || { echo "      /register: $resp" >&2; return 1; }
    verifier="$(openssl rand -hex 32)"
    challenge="$(printf '%s' "$verifier" | openssl dgst -sha256 -binary | openssl base64 -A | tr '+/' '-_' | tr -d '=')"
    html="$(curl -s -G "$BASE/authorize" --data-urlencode response_type=code \
        --data-urlencode "client_id=$client_id" --data-urlencode "redirect_uri=$REDIRECT" \
        --data-urlencode "code_challenge=$challenge" --data-urlencode code_challenge_method=S256 \
        --data-urlencode state=e2e-estado)"
    peticion="$(printf '%s' "$html" | sed -n 's/.*name="peticion" value="\([^"]*\)".*/\1/p' | head -1)"
    [ -n "$peticion" ] || { echo "      GET /authorize sin formulario: $(printf '%s' "$html" | head -c 300)" >&2; return 1; }
    # Un 503 (Grafana no contestó a tiempo al comprobar el usuario, p. ej. en una máquina
    # cargada) es transitorio: el formulario vuelve con la petición y se reintenta, como
    # haría la persona. Hasta 5 veces, cada 10 s.
    for _ in 1 2 3 4 5 6; do
        cab="$(curl -s -o "$TMP/authorize.html" -D - -X POST "$BASE/authorize" --data-urlencode "peticion=$peticion" \
            --data-urlencode "usuario=$usuario" --data-urlencode "password=$pass" | tr -d '\r')"
        printf '%s\n' "$cab" | head -1 | grep -q ' 503' || break
        peticion="$(sed -n 's/.*name="peticion" value="\([^"]*\)".*/\1/p' "$TMP/authorize.html" | head -1)"
        [ -n "$peticion" ] || break
        sleep 10
    done
    location="$(printf '%s\n' "$cab" | sed -n 's/^[Ll]ocation: *//p')"
    code="$(printf '%s' "$location" | sed -n 's/.*[?&]code=\([^&]*\).*/\1/p')"
    case "$location" in
        "$REDIRECT"*state=e2e-estado*) ;;
        *) code="" ;;
    esac
    [ -n "$code" ] || { echo "      POST /authorize: $(printf '%s\n' "$cab" | head -1) Location='$location'" >&2; return 1; }
    resp="$(curl -s -X POST "$BASE/token" --data-urlencode grant_type=authorization_code \
        --data-urlencode "code=$code" --data-urlencode "code_verifier=$verifier" \
        --data-urlencode "client_id=$client_id" --data-urlencode "redirect_uri=$REDIRECT")"
    if [ -n "$prefijo" ]; then
        printf '%s' "$client_id" > "$prefijo.cid"
        printf '%s' "$resp" > "$prefijo.json"
    fi
    printf '%s' "$resp" | campo_json access_token | grep . || { echo "      /token: $resp" >&2; return 1; }
}

# mcp_post <fichero_cabeceras> <cuerpo> [args de curl...]: POST JSON-RPC a /mcp (Streamable HTTP).
mcp_post() {
    local cab="$1" cuerpo="$2"
    shift 2
    curl -s -D "$cab" -X POST -H 'Content-Type: application/json' \
        -H 'Accept: application/json, text/event-stream' "$@" -d "$cuerpo" "$BASE/mcp"
}

# mcp_buscar [args de curl con la credencial...]: initialize, notifications/initialized y
# tools/call de search_dashboards. Imprime la respuesta del tools/call (o el error de initialize).
mcp_buscar() {
    local ini sesion
    ini="$(mcp_post "$TMP/mcp_ini" "$INIT" "$@")"
    if ! printf '%s' "$ini" | grep -q '"result"'; then
        echo "initialize sin result: $(head -1 "$TMP/mcp_ini" | tr -d '\r') $ini"
        return 1
    fi
    sesion="$(tr -d '\r' < "$TMP/mcp_ini" | sed -n 's/^[Mm][Cc][Pp]-[Ss][Ee][Ss][Ss][Ii][Oo][Nn]-[Ii][Dd]: *//p')"
    if [ -n "$sesion" ]; then
        set -- "$@" -H "Mcp-Session-Id: $sesion"
    fi
    mcp_post "$TMP/mcp_ini2" "$INICIALIZADO" "$@" >/dev/null
    mcp_post "$TMP/mcp_buscar" "$BUSCAR" "$@"
}

# respuesta_ok <respuesta de tools/call>: resultado sin error de la herramienta.
respuesta_ok() {
    printf '%s' "$1" | grep -q '"result"' && ! printf '%s' "$1" | grep -q '"isError":true'
}

# lineas_log <patrón>: líneas del log de mcp-grafana que lo cumplen.
lineas_log() { dexec grep -c "$1" "$LOG_MCP" 2>/dev/null || true; }

# lineas_log_mas_de <patrón> <antes>: mcp-grafana escribe la línea de cada llamada
# («Tool call … duration=…») al terminarla, a veces después de que llegue la
# respuesta. Reintenta hasta 10 s a que haya más de <antes> líneas e imprime el
# último recuento.
lineas_log_mas_de() {
    local patron="$1" antes="${2:-0}" n _
    for _ in 1 2 3 4 5 6 7 8 9 10 11; do
        n="$(lineas_log "$patron")"
        [ "${n:-0}" -gt "${antes:-0}" ] && break
        sleep 1
    done
    printf '%s' "${n:-0}"
}

# token_uxiop: crea uxiop (Viewer) si falta y deja su token de acceso en $TMP/uxiop.token.
token_uxiop() {
    crear_usuario uxiop 'e2e-Uxiop-1' Viewer
    token_oauth uxiop 'e2e-Uxiop-1' > "$TMP/uxiop.token"
}

prueba_sin_credencial_401_con_challenge() {
    local cab
    cab="$(curl -s -o /dev/null -D - -X POST -H 'Content-Type: application/json' \
        -H 'Accept: application/json, text/event-stream' -d "$INIT" "$BASE/mcp" | tr -d '\r')"
    if printf '%s\n' "$cab" | grep -q '^HTTP/[0-9.]* 401' \
        && printf '%s\n' "$cab" | grep -qiF "www-authenticate: Bearer resource_metadata=\"$META_RECURSO\"" \
        && ! printf '%s\n' "$cab" | grep -qi '^www-authenticate:.*error='; then
        echo "OK prueba_sin_credencial_401_con_challenge"
    else
        echo "FALLO prueba_sin_credencial_401_con_challenge: cabeceras:"
        printf '%s\n' "$cab" | sed 's/^/      /'
        return 1
    fi
}

prueba_bearer_basura_invalid_token() {
    local cab
    cab="$(curl -s -o /dev/null -D - -X POST -H 'Content-Type: application/json' \
        -H 'Accept: application/json, text/event-stream' -H 'Authorization: Bearer basura.e2e' \
        -d "$INIT" "$BASE/mcp" | tr -d '\r')"
    if printf '%s\n' "$cab" | grep -q '^HTTP/[0-9.]* 401' \
        && printf '%s\n' "$cab" | grep -qiF "www-authenticate: Bearer resource_metadata=\"$META_RECURSO\", error=\"invalid_token\""; then
        echo "OK prueba_bearer_basura_invalid_token"
    else
        echo "FALLO prueba_bearer_basura_invalid_token: cabeceras:"
        printf '%s\n' "$cab" | sed 's/^/      /'
        return 1
    fi
}

prueba_verificar_no_publicada() {
    # /oauth/verificar es solo para el auth_request de nginx (internal)
    local c
    c="$(codigo -H "Authorization: Bearer basura.e2e" "$BASE/oauth/verificar")"
    if [ "$c" = "404" ]; then
        echo "OK prueba_verificar_no_publicada"
    else
        echo "FALLO prueba_verificar_no_publicada: se esperaba 404, código $c"
        return 1
    fi
}

prueba_flujo_oauth_y_llamada_mcp() {
    if ! token_uxiop; then
        echo "FALLO prueba_flujo_oauth_y_llamada_mcp: el flujo OAuth no dio token"
        return 1
    fi
    local antes resp despues
    antes="$(lineas_log 'grafana_user=uxiop ')"
    resp="$(mcp_buscar -H "Authorization: Bearer $(cat "$TMP/uxiop.token")")"
    despues="$(lineas_log_mas_de 'grafana_user=uxiop ' "$antes")"
    if respuesta_ok "$resp" && [ "${despues:-0}" -gt "${antes:-0}" ]; then
        echo "OK prueba_flujo_oauth_y_llamada_mcp"
    else
        echo "FALLO prueba_flujo_oauth_y_llamada_mcp: líneas de uxiop en el log antes=$antes después=$despues, respuesta: $(printf '%s' "$resp" | head -c 400)"
        dexec tail -3 "$LOG_MCP" | sed 's/^/      /'
        return 1
    fi
}

prueba_cabecera_falsa() {
    [ -s "$TMP/uxiop.token" ] || token_uxiop
    local antes_u antes_a resp despues_u despues_a
    antes_u="$(lineas_log 'grafana_user=uxiop ')"
    antes_a="$(lineas_log "grafana_user=$ADMIN_USER ")"
    resp="$(mcp_buscar -H "Authorization: Bearer $(cat "$TMP/uxiop.token")" -H "X-WEBAUTH-USER: $ADMIN_USER")"
    # Con la línea de uxiop ya escrita, la llamada terminó: una del admin ya estaría también
    despues_u="$(lineas_log_mas_de 'grafana_user=uxiop ' "$antes_u")"
    despues_a="$(lineas_log "grafana_user=$ADMIN_USER ")"
    if respuesta_ok "$resp" && [ "${despues_u:-0}" -gt "${antes_u:-0}" ] && [ "${despues_a:-0}" -eq "${antes_a:-0}" ]; then
        echo "OK prueba_cabecera_falsa"
    else
        echo "FALLO prueba_cabecera_falsa: uxiop antes=$antes_u después=$despues_u, admin antes=$antes_a después=$despues_a, respuesta: $(printf '%s' "$resp" | head -c 400)"
        return 1
    fi
}

# token_cuenta_servicio: crea una cuenta de servicio Viewer con un token y lo imprime.
token_cuenta_servicio() {
    local nombre="e2e-mcp-$(date +%s)" id
    id="$(api_admin POST /api/serviceaccounts "{\"name\":\"$nombre\",\"role\":\"Viewer\"}" | sed -n 's/^{"id":\([0-9]*\).*/\1/p')"
    [ -n "$id" ] || return 1
    api_admin POST "/api/serviceaccounts/$id/tokens" "{\"name\":\"$nombre\"}" | campo_json key
}

prueba_token_cuenta_servicio() {
    local sa resp_cab resp_bearer
    sa="$(token_cuenta_servicio)"
    case "$sa" in
        glsa_*) ;;
        *) echo "FALLO prueba_token_cuenta_servicio: no se pudo crear la cuenta de servicio ('$sa')"; return 1 ;;
    esac
    local antes_a despues_a resp_falsa
    antes_a="$(lineas_log "grafana_user=$ADMIN_USER ")"
    resp_cab="$(mcp_buscar -H "X-Grafana-Service-Account-Token: $sa")"
    resp_bearer="$(mcp_buscar -H "Authorization: Bearer $sa")"
    # Cuenta de servicio con X-WEBAUTH-USER falsificada: la cabecera no llega a Grafana
    resp_falsa="$(mcp_buscar -H "X-Grafana-Service-Account-Token: $sa" -H "X-WEBAUTH-USER: $ADMIN_USER")"
    despues_a="$(lineas_log "grafana_user=$ADMIN_USER ")"
    if respuesta_ok "$resp_cab" && respuesta_ok "$resp_bearer" && respuesta_ok "$resp_falsa" \
        && [ "${despues_a:-0}" -eq "${antes_a:-0}" ]; then
        echo "OK prueba_token_cuenta_servicio"
    else
        echo "FALLO prueba_token_cuenta_servicio: con X-Grafana-Service-Account-Token: $(printf '%s' "$resp_cab" | head -c 300)"
        echo "      con Authorization: Bearer glsa_: $(printf '%s' "$resp_bearer" | head -c 300)"
        echo "      con X-WEBAUTH-USER falsa: $(printf '%s' "$resp_falsa" | head -c 300); admin antes=$antes_a después=$despues_a"
        return 1
    fi
}

prueba_oauth_caido_503() {
    # pulse-oauth parado: /mcp por el camino OAuth responde 503, no 500
    local c_sin c_con
    dexec supervisorctl -c /etc/supervisor/conf.d/libra-pulse.conf stop pulse-oauth >/dev/null
    c_sin="$(codigo -X POST -H 'Content-Type: application/json' -d "$INIT" "$BASE/mcp")"
    c_con="$(codigo -X POST -H 'Content-Type: application/json' -H 'Authorization: Bearer basura.e2e' -d "$INIT" "$BASE/mcp")"
    dexec supervisorctl -c /etc/supervisor/conf.d/libra-pulse.conf start pulse-oauth >/dev/null
    if [ "$c_sin" = "503" ] && [ "$c_con" = "503" ]; then
        echo "OK prueba_oauth_caido_503"
    else
        echo "FALLO prueba_oauth_caido_503: sin credencial -> $c_sin, con Bearer -> $c_con (se esperaba 503)"
        return 1
    fi
}

# otlp <ruta> <json>: POST OTLP HTTP/JSON al receptor de Alloy, desde dentro del contenedor.
otlp() {
    dexec curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
        -d "$2" "http://127.0.0.1:4318$1"
}

# loki_buscar <consulta LogQL>: respuesta JSON de query_range (última hora) de Loki.
loki_buscar() {
    dexec curl -s -G --data-urlencode "query=$1" --data-urlencode limit=100 \
        http://127.0.0.1:3101/loki/api/v1/query_range
}

prueba_enmascarado() {
    # Credenciales ficticias por OTLP (logs de Galileo, logs de libra7 y trazas) y en
    # ficheros de log de Galileo: en Loki y Tempo solo deben quedar enmascaradas.
    local marca basic bearer glsa traza span ahora fin log_cuerpo log_attrs c_log c_log7 c_traza
    local dir_logs linea r_otlp r_otlp7 r_app r_req r_tempo i todo malos=""
    marca="e2eenmascarado$(date +%s)$RANDOM"
    basic="U1REX1RFU1Q6eHh4eHh4"
    bearer="abcdefghijkl"
    glsa="glsa_e2eFicticio0123456789_abcdef"
    traza="$(openssl rand -hex 16)"
    span="$(openssl rand -hex 8)"
    ahora="$(date +%s)000000000"
    fin="$(( $(date +%s) + 1 ))000000000"
    log_cuerpo="{\"stringValue\":\"<valor>Basic $basic</valor> $marca\"}"
    log_attrs="[{\"key\":\"cabecera\",\"value\":{\"stringValue\":\"Authorization: Bearer $bearer\"}},{\"key\":\"token_sa\",\"value\":{\"stringValue\":\"$glsa\"}}]"
    # log_otlp <service.name>: petición OTLP de logs con el cuerpo y los atributos de arriba.
    log_otlp() {
        printf '{"resourceLogs":[{"resource":{"attributes":[{"key":"service.name","value":{"stringValue":"%s"}}]},"scopeLogs":[{"logRecords":[{"timeUnixNano":"%s","severityText":"INFO","body":%s,"attributes":%s}]}]}]}' \
            "$1" "$ahora" "$log_cuerpo" "$log_attrs"
    }
    c_log="$(otlp /v1/logs "$(log_otlp e2e_enmascarado)")"
    c_log7="$(otlp /v1/logs "$(log_otlp libra7_e2e_enmascarado)")"
    c_traza="$(otlp /v1/traces "{\"resourceSpans\":[{\"resource\":{\"attributes\":[{\"key\":\"service.name\",\"value\":{\"stringValue\":\"e2e_enmascarado\"}}]},\"scopeSpans\":[{\"spans\":[{\"traceId\":\"$traza\",\"spanId\":\"$span\",\"name\":\"$marca\",\"kind\":2,\"startTimeUnixNano\":\"$ahora\",\"endTimeUnixNano\":\"$fin\",\"attributes\":[{\"key\":\"http.request.header.authorization\",\"value\":{\"stringValue\":\"Bearer $bearer\"}},{\"key\":\"http.request.header.x-grafana-service-account-token\",\"value\":{\"stringValue\":\"$glsa\"}}]}]}]}]}")"
    # Ficheros de Galileo (tail_from_end): Alloy solo lee lo que se escribe después de
    # descubrir el fichero (sync_period 5 s), y en una máquina cargada puede tardar
    # más. En lugar de una pausa fija, se repiten las líneas cada 2 s (hasta 60 s)
    # hasta que las dos llegan a Loki; las repetidas no cambian la comprobación.
    dir_logs="/apps/logs/e2e_enmascarado"
    dexec sh -c "mkdir -p $dir_logs && : > $dir_logs/gal_e2e.log && : > $dir_logs/gal_e2e_req.log && chmod -R a+rX /apps/logs"
    linea="2026-12-15 10:00:00,000 INFO  Authorization: Basic $basic token=$glsa $marca"
    for i in $(seq 1 30); do
        dexec sh -c "echo '$linea' >> $dir_logs/gal_e2e.log"
        dexec sh -c "echo '10.0.0.1 - - \"GET /galileo/e2e HTTP/1.1\" 200 Authorization: Bearer $bearer $marca' >> $dir_logs/gal_e2e_req.log"
        sleep 2
        r_app="$(loki_buscar "{job=\"galileo-app\", service=\"gal_e2e\"} |= \"$marca\"")"
        r_req="$(loki_buscar "{job=\"galileo-request\", service=\"gal_e2e\"} |= \"$marca\"")"
        printf '%s' "$r_app" | grep -q "$marca" && printf '%s' "$r_req" | grep -q "$marca" && break
    done
    for i in $(seq 1 30); do
        r_otlp="$(loki_buscar "{exporter=\"OTLP\"} |= \"$marca\"")"
        r_otlp7="$(loki_buscar "{service_name=\"libra7_e2e_enmascarado\"} |= \"$marca\"")"
        r_app="$(loki_buscar "{job=\"galileo-app\", service=\"gal_e2e\"} |= \"$marca\"")"
        r_req="$(loki_buscar "{job=\"galileo-request\", service=\"gal_e2e\"} |= \"$marca\"")"
        r_tempo="$(dexec curl -s -H 'Accept: application/json' "http://127.0.0.1:3200/api/traces/$traza")"
        todo=1
        for r in "$r_otlp" "$r_otlp7" "$r_app" "$r_req" "$r_tempo"; do
            printf '%s' "$r" | grep -q "$marca" || todo=0
        done
        [ "$todo" = 1 ] && break
        sleep 2
    done
    # Cada destino: llega (marca), con las credenciales enmascaradas y sin las originales.
    comprobar() { # nombre respuesta esperados...
        local nombre="$1" r="$2" e
        shift 2
        printf '%s' "$r" | grep -q "$marca" || { malos="$malos $nombre:no_llega"; return; }
        for e in "$@"; do
            printf '%s' "$r" | grep -qF "$e" || malos="$malos $nombre:falta[$e]"
        done
        for e in "$basic" "$bearer" "$glsa"; do
            printf '%s' "$r" | grep -qF "$e" && malos="$malos $nombre:en_claro[$e]"
        done
    }
    comprobar loki_otlp "$r_otlp" 'Basic ***' 'Bearer ***' 'glsa_***'
    comprobar loki_libra7 "$r_otlp7" 'Basic ***' 'Bearer ***' 'glsa_***'
    comprobar loki_fichero_app "$r_app" 'Basic ***' 'glsa_***'
    comprobar loki_fichero_req "$r_req" 'Bearer ***'
    comprobar tempo "$r_tempo" 'Bearer ***' 'glsa_***'
    if [ "$c_log" = "200" ] && [ "$c_log7" = "200" ] && [ "$c_traza" = "200" ] && [ -z "$malos" ]; then
        echo "OK prueba_enmascarado"
    else
        echo "FALLO prueba_enmascarado: OTLP logs -> $c_log, logs libra7 -> $c_log7, trazas -> $c_traza; problemas:$malos"
        return 1
    fi
}

prueba_usuario_borrado() {
    if ! token_uxiop; then
        echo "FALLO prueba_usuario_borrado: el flujo OAuth no dio token"
        return 1
    fi
    local token resp_antes id resp_inmediata inmediata cab lookup id_nuevo recreado
    token="$(cat "$TMP/uxiop.token")"
    resp_antes="$(mcp_buscar -H "Authorization: Bearer $token")"
    id="$(api_admin GET "/api/users/lookup?loginOrEmail=uxiop" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')"
    api_admin DELETE "/api/admin/users/$id" >/dev/null
    # Justo después de borrarlo, con el positivo aún en la caché de pulse-oauth (60 s),
    # nginx manda X-WEBAUTH-USER y mcp-grafana llama a Grafana (tools/call). Con la caché
    # del auth proxy de Grafana fría, auto_sign_up vuelve a crear uxiop con otro id; con
    # ella caliente (login -> id, sync_ttl), Grafana responde "User not found".
    resp_inmediata="$(mcp_buscar -H "Authorization: Bearer $token")"
    if respuesta_ok "$resp_inmediata"; then
        inmediata="respondió (caché de 60 s de pulse-oauth)"
    else
        inmediata="sin resultado: $(printf '%s' "$resp_inmediata" | head -c 160)"
    fi
    id_nuevo="$(api_admin GET "/api/users/lookup?loginOrEmail=uxiop" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')"
    if [ -n "$id_nuevo" ]; then
        recreado="sí, por el auth proxy ($id -> $id_nuevo)"
    else
        # Se recrea como lo haría el auth proxy (mismo login, otro id) para comprobar
        # siempre que el Bearer del borrado no vale para el recreado
        crear_usuario uxiop 'e2e-Uxiop-2' Viewer
        id_nuevo="$(api_admin GET "/api/users/lookup?loginOrEmail=uxiop" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')"
        recreado="no por el auth proxy; recreado por la API ($id -> ${id_nuevo:-?})"
    fi
    sleep 61
    cab="$(curl -s -o /dev/null -D - -X POST -H 'Content-Type: application/json' \
        -H 'Accept: application/json, text/event-stream' -H "Authorization: Bearer $token" \
        -d "$INIT" "$BASE/mcp" | tr -d '\r')"
    # Tras la caché, el uxiop recreado (otro id) existe y está activo, pero el token del
    # borrado va atado al id anterior: 401
    lookup="$(api_admin GET "/api/users/lookup?loginOrEmail=uxiop" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')"
    echo "      llamada inmediata tras borrar: $inmediata"
    echo "      uxiop recreado: $recreado; lookup tras 61 s: id ${lookup:-ninguno}"
    # Se borra el recreado para no dejar un uxiop con otra contraseña a las pruebas siguientes
    [ -n "$lookup" ] && api_admin DELETE "/api/admin/users/$lookup" >/dev/null
    if respuesta_ok "$resp_antes" && printf '%s\n' "$cab" | grep -q '^HTTP/[0-9.]* 401' \
        && [ -n "$id_nuevo" ] && [ "$id_nuevo" != "$id" ] && [ "$lookup" = "$id_nuevo" ]; then
        echo "OK prueba_usuario_borrado"
    else
        echo "FALLO prueba_usuario_borrado: llamada previa ok=$(respuesta_ok "$resp_antes" && echo sí || echo no), uxiop recreado: $recreado, lookup tras 61 s: ${lookup:-ninguno}, cabeceras tras 61 s:"
        printf '%s\n' "$cab" | sed 's/^/      /'
        return 1
    fi
}

# renovar <client_id> <refresh_token>: respuesta de /token con grant_type=refresh_token.
renovar() {
    curl -s -X POST "$BASE/token" --data-urlencode grant_type=refresh_token \
        --data-urlencode "refresh_token=$2" --data-urlencode "client_id=$1"
}

# mcp_401 <token>: 0 si /mcp responde 401 a ese Bearer.
mcp_401() {
    [ "$(codigo -X POST -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
        -H "Authorization: Bearer $1" -d "$INIT" "$BASE/mcp")" = "401" ]
}

prueba_revocar_corta_los_tokens() {
    crear_usuario revoca 'e2e-Revoca-1' Viewer
    local token refresh cid resp nuevo salida
    if ! token="$(token_oauth revoca 'e2e-Revoca-1' "$TMP/revoca")"; then
        echo "FALLO prueba_revocar_corta_los_tokens: el flujo OAuth no dio token"
        return 1
    fi
    refresh="$(campo_json refresh_token < "$TMP/revoca.json")"
    cid="$(cat "$TMP/revoca.cid")"
    resp="$(mcp_buscar -H "Authorization: Bearer $token")"
    # Como se documenta en la wiki: docker exec -u telemetry, desde /opt/pulse-oauth
    salida="$(MSYS_NO_PATHCONV=1 docker exec -u telemetry -w /opt/pulse-oauth "$CONTENEDOR" \
        python3 -m pulse_oauth revocar revoca 2>&1)"
    nuevo="$(token_oauth revoca 'e2e-Revoca-1')"
    if respuesta_ok "$resp" && mcp_401 "$token" && renovar "$cid" "$refresh" | grep -q '"invalid_grant"' \
        && [ -n "$nuevo" ] && respuesta_ok "$(mcp_buscar -H "Authorization: Bearer $nuevo")"; then
        echo "OK prueba_revocar_corta_los_tokens"
    else
        echo "FALLO prueba_revocar_corta_los_tokens: previa ok=$(respuesta_ok "$resp" && echo sí || echo no), revocar: $salida"
        return 1
    fi
}

prueba_cambio_de_contrasena_corta_los_tokens() {
    crear_usuario cambia 'e2e-Cambia-1' Viewer
    local token refresh cid resp id nuevo
    if ! token="$(token_oauth cambia 'e2e-Cambia-1' "$TMP/cambia")"; then
        echo "FALLO prueba_cambio_de_contrasena_corta_los_tokens: el flujo OAuth no dio token"
        return 1
    fi
    refresh="$(campo_json refresh_token < "$TMP/cambia.json")"
    cid="$(cat "$TMP/cambia.cid")"
    resp="$(mcp_buscar -H "Authorization: Bearer $token")"
    id="$(api_admin GET "/api/users/lookup?loginOrEmail=cambia" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')"
    sleep 1
    api_admin PUT "/api/admin/users/$id/password" '{"password":"e2e-Cambia-2"}' >/dev/null
    # Caché de usuarios de pulse-oauth (60 s)
    sleep 61
    nuevo="$(token_oauth cambia 'e2e-Cambia-2')"
    if respuesta_ok "$resp" && mcp_401 "$token" && renovar "$cid" "$refresh" | grep -q '"invalid_grant"' \
        && [ -n "$nuevo" ] && respuesta_ok "$(mcp_buscar -H "Authorization: Bearer $nuevo")"; then
        echo "OK prueba_cambio_de_contrasena_corta_los_tokens"
    else
        echo "FALLO prueba_cambio_de_contrasena_corta_los_tokens: previa ok=$(respuesta_ok "$resp" && echo sí || echo no), nuevo token: ${nuevo:+sí}"
        return 1
    fi
    api_admin DELETE "/api/admin/users/$id" >/dev/null
}

prueba_renovacion_gastada_tras_reinicio() {
    crear_usuario reinicia 'e2e-Reinicia-1' Viewer
    local refresh cid nuevos _
    if ! token_oauth reinicia 'e2e-Reinicia-1' "$TMP/reinicia" >/dev/null; then
        echo "FALLO prueba_renovacion_gastada_tras_reinicio: el flujo OAuth no dio token"
        return 1
    fi
    refresh="$(campo_json refresh_token < "$TMP/reinicia.json")"
    cid="$(cat "$TMP/reinicia.cid")"
    nuevos="$(renovar "$cid" "$refresh")"
    dexec supervisorctl -c /etc/supervisor/conf.d/libra-pulse.conf restart pulse-oauth >/dev/null
    for _ in $(seq 1 30); do
        [ "$(codigo "$BASE/.well-known/oauth-authorization-server")" = "200" ] && break
        sleep 1
    done
    if printf '%s' "$nuevos" | grep -q '"access_token"' && renovar "$cid" "$refresh" | grep -q '"invalid_grant"' \
        && renovar "$cid" "$(printf '%s' "$nuevos" | campo_json refresh_token)" | grep -q '"access_token"'; then
        echo "OK prueba_renovacion_gastada_tras_reinicio"
    else
        echo "FALLO prueba_renovacion_gastada_tras_reinicio: primera renovación: $(printf '%s' "$nuevos" | head -c 200)"
        return 1
    fi
}

# grafana_supervisor <stop|start>: para o arranca Grafana dentro de pulse-e2e.
grafana_supervisor() { dexec supervisorctl -c /etc/supervisor/conf.d/libra-pulse.conf "$1" grafana >/dev/null; }

# esperar_grafana: tras rearrancar Grafana, espera a /api/health y a que acabe de
# arrancar (ver esperar_grafana.sh), para no dejar a la prueba siguiente sin token.
esperar_grafana() { esperar_grafana_estable "$CONTENEDOR" 600 "$ADMIN_USER" "$ADMIN_PASS" >/dev/null; }

prueba_grafana_caido_no_tira_la_renovacion() {
    # Grafana parado (reinicio, caída breve) no es un usuario borrado: /mcp responde 503 y la
    # renovación temporarily_unavailable sin gastar el token de renovación, que vuelve a valer
    # en cuanto Grafana responde. Así el cliente no tira sus credenciales ni repite el login.
    # Un login por el formulario en ese rato, a través de nginx, también da 503 con el aviso.
    local id acceso client_id refresh cab_mcp cab_ren cuerpo_ren resp acceso_nuevo resp_mcp="" linea_mcp linea_ren
    local html_form peticion cuerpo_login cab_login linea_login aviso_login
    # Usuario propio recién creado (id nuevo): ningún positivo suyo en la caché de 60 s de pulse-oauth
    id="$(api_admin GET "/api/users/lookup?loginOrEmail=e2ecaido" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')"
    [ -n "$id" ] && api_admin DELETE "/api/admin/users/$id" >/dev/null
    crear_usuario e2ecaido 'e2e-Caido-1' Viewer
    # 1. Tokens por el flujo OAuth, sin llamar todavía a /mcp
    if ! token_oauth e2ecaido 'e2e-Caido-1' "$TMP/caido" > "$TMP/caido.token"; then
        echo "FALLO prueba_grafana_caido_no_tira_la_renovacion: el flujo OAuth no dio token"
        return 1
    fi
    acceso="$(cat "$TMP/caido.token")"
    client_id="$(cat "$TMP/caido.cid")"
    refresh="$(campo_json refresh_token < "$TMP/caido.json")"
    # 2. Grafana parado; si la prueba se corta a medias, se vuelve a arrancar al salir
    trap 'grafana_supervisor start; rm -rf "$TMP"' EXIT
    grafana_supervisor stop
    # 3. /mcp con el Bearer: 503 con Retry-After (un 401 haría que el cliente intentara renovar)
    cab_mcp="$(curl -s -o /dev/null -D - -X POST -H 'Content-Type: application/json' \
        -H 'Accept: application/json, text/event-stream' -H "Authorization: Bearer $acceso" \
        -d "$INIT" "$BASE/mcp" | tr -d '\r')"
    # 4. Renovación: 503 temporarily_unavailable (un invalid_grant haría que el cliente tirara el token)
    cuerpo_ren="$(curl -s -D "$TMP/caido_ren.cab" -X POST "$BASE/token" --data-urlencode grant_type=refresh_token \
        --data-urlencode "refresh_token=$refresh" --data-urlencode "client_id=$client_id")"
    cab_ren="$(tr -d '\r' < "$TMP/caido_ren.cab")"
    # 4b. Login por el formulario a través de nginx: 503 con Retry-After y el formulario otra vez
    #     con el aviso de que no se puede comprobar el usuario, no «contraseña incorrecta»
    html_form="$(curl -s -G "$BASE/authorize" --data-urlencode response_type=code \
        --data-urlencode "client_id=$client_id" --data-urlencode "redirect_uri=$REDIRECT" \
        --data-urlencode "code_challenge=E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM" \
        --data-urlencode code_challenge_method=S256 --data-urlencode state=e2e-caido)"
    peticion="$(printf '%s' "$html_form" | sed -n 's/.*name="peticion" value="\([^"]*\)".*/\1/p' | head -1)"
    cuerpo_login="$(curl -s -D "$TMP/caido_login.cab" -X POST "$BASE/authorize" --data-urlencode "peticion=$peticion" \
        --data-urlencode "usuario=e2ecaido" --data-urlencode "password=e2e-Caido-1")"
    cab_login="$(tr -d '\r' < "$TMP/caido_login.cab")"
    # 5. Grafana de vuelta
    grafana_supervisor start
    trap 'rm -rf "$TMP"' EXIT
    if ! esperar_grafana; then
        echo "FALLO prueba_grafana_caido_no_tira_la_renovacion: Grafana no volvió a responder"
        return 1
    fi
    # 6. El MISMO token de renovación renueva y el acceso nuevo vale en /mcp
    resp="$(curl -s -X POST "$BASE/token" --data-urlencode grant_type=refresh_token \
        --data-urlencode "refresh_token=$refresh" --data-urlencode "client_id=$client_id")"
    acceso_nuevo="$(printf '%s' "$resp" | campo_json access_token)"
    [ -n "$acceso_nuevo" ] && resp_mcp="$(mcp_buscar -H "Authorization: Bearer $acceso_nuevo")"
    if printf '%s\n' "$cab_mcp" | grep -q '^HTTP/[0-9.]* 503' \
        && printf '%s\n' "$cab_mcp" | grep -qi '^retry-after: *30' \
        && printf '%s\n' "$cab_ren" | grep -q '^HTTP/[0-9.]* 503' \
        && printf '%s\n' "$cab_ren" | grep -qi '^retry-after: *30' \
        && [ "$(printf '%s' "$cuerpo_ren" | campo_json error)" = "temporarily_unavailable" ] \
        && printf '%s\n' "$cab_login" | grep -q '^HTTP/[0-9.]* 503' \
        && printf '%s\n' "$cab_login" | grep -qi '^retry-after: *30' \
        && printf '%s' "$cuerpo_login" | grep -q 'name="peticion"' \
        && printf '%s' "$cuerpo_login" | grep -q 'no puede comprobar tu usuario' \
        && [ -n "$acceso_nuevo" ] && [ -n "$(printf '%s' "$resp" | campo_json refresh_token)" ] \
        && respuesta_ok "$resp_mcp"; then
        echo "OK prueba_grafana_caido_no_tira_la_renovacion"
    else
        linea_mcp="$(printf '%s\n' "$cab_mcp" | grep -iE '^HTTP/|^retry-after:' | tr '\n' ' ')"
        linea_ren="$(printf '%s\n' "$cab_ren" | grep -iE '^HTTP/|^retry-after:' | tr '\n' ' ')"
        linea_login="$(printf '%s\n' "$cab_login" | grep -iE '^HTTP/|^retry-after:' | tr '\n' ' ')"
        aviso_login="sin el aviso"
        printf '%s' "$cuerpo_login" | grep -q 'no puede comprobar tu usuario' && aviso_login="con el aviso"
        echo "FALLO prueba_grafana_caido_no_tira_la_renovacion: con Grafana parado, /mcp: ${linea_mcp:-sin respuesta};" \
            "/token: ${linea_ren:-sin respuesta; }error=$(printf '%s' "$cuerpo_ren" | campo_json error);" \
            "POST /authorize: ${linea_login:-sin respuesta, }${aviso_login}"
        echo "      con Grafana de vuelta, /token con el mismo token: ${acceso_nuevo:+tokens nuevos}$(printf '%s' "$resp" | campo_json error);" \
            "/mcp con el acceso nuevo: $(printf '%s' "$resp_mcp" | head -c 300)"
        return 1
    fi
}

prueba_admin_bloqueado_no_tira_el_mcp() {
    # Cinco contraseñas malas del admin en /login, que nginx publica a cualquiera, bloquean al
    # admin 5 minutos. pulse-oauth comprueba los usuarios como el admin por el auth proxy, sin
    # contraseña, así que el MCP sigue funcionando para todos.
    local id acceso codigos="" lookup resp
    # Usuario propio recién creado (id nuevo): ningún positivo suyo en la caché de 60 s de pulse-oauth
    id="$(api_admin GET "/api/users/lookup?loginOrEmail=e2ebloqueo" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')"
    [ -n "$id" ] && api_admin DELETE "/api/admin/users/$id" >/dev/null
    crear_usuario e2ebloqueo 'e2e-Bloqueo-1' Viewer
    # El canje del código no consulta usuario_activo: la primera consulta será la de /mcp
    if ! acceso="$(token_oauth e2ebloqueo 'e2e-Bloqueo-1')"; then
        echo "FALLO prueba_admin_bloqueado_no_tira_el_mcp: el flujo OAuth no dio token"
        return 1
    fi
    # Desde fuera y sin credenciales, por nginx, como lo haría cualquiera
    for _ in 1 2 3 4 5 6; do
        codigos="$codigos$(codigo -X POST -H 'Content-Type: application/json' \
            -d "{\"user\":\"$ADMIN_USER\",\"password\":\"mala\"}" "$BASE/login") "
    done
    # El bloqueo es real: la contraseña buena del admin ya no vale por Basic
    lookup="$(dexec curl -s -o /dev/null -w '%{http_code}' -u "${ADMIN_USER}:${ADMIN_PASS}" \
        "http://127.0.0.1:3000/api/users/lookup?loginOrEmail=e2ebloqueo")"
    resp="$(mcp_buscar -H "Authorization: Bearer $acceso")"
    if [ "$lookup" = "401" ] && respuesta_ok "$resp"; then
        echo "OK prueba_admin_bloqueado_no_tira_el_mcp"
    else
        echo "FALLO prueba_admin_bloqueado_no_tira_el_mcp: /login con contraseña mala: ${codigos}lookup Basic del admin:" \
            "$lookup (401 = bloqueado); /mcp: $(printf '%s' "$resp" | head -c 300)"
        return 1
    fi
}

prueba_sin_url_publica() {
    # Sin PULSE_URL_PUBLICA: pulse-oauth no arranca, las rutas OAuth no existen y
    # /mcp funciona como antes (solo token de cuenta de servicio).
    echo "[e2e] prueba_sin_url_publica: rearrancando $CONTENEDOR sin PULSE_URL_PUBLICA..."
    if ! bash "$DIR/arrancar.sh" >"$TMP/arrancar.log" 2>&1; then
        echo "FALLO prueba_sin_url_publica: arrancar.sh falló"
        sed 's/^/      /' "$TMP/arrancar.log" | tail -20
        return 1
    fi
    local c_auth c_meta sa resp estado cab
    c_auth="$(codigo "$BASE/authorize")"
    c_meta="$(codigo "$BASE/.well-known/oauth-protected-resource/mcp")"
    estado="$(dexec supervisorctl -c /etc/supervisor/conf.d/libra-pulse.conf status pulse-oauth 2>&1 | awk '{print $2}')"
    # Sin credencial: el 401 lo da el propio mcp-grafana, sin el challenge de OAuth
    cab="$(curl -s -o /dev/null -D - -X POST -H 'Content-Type: application/json' \
        -H 'Accept: application/json, text/event-stream' -d "$INIT" "$BASE/mcp" | tr -d '\r')"
    sa="$(token_cuenta_servicio)"
    resp="$(mcp_buscar -H "X-Grafana-Service-Account-Token: $sa")"
    if [ "$c_auth" = "404" ] && [ "$c_meta" = "404" ] && [ "$estado" = "STOPPED" ] \
        && printf '%s\n' "$cab" | grep -q '^HTTP/[0-9.]* 401' \
        && ! printf '%s\n' "$cab" | grep -qi 'resource_metadata' \
        && respuesta_ok "$resp"; then
        echo "OK prueba_sin_url_publica"
    else
        echo "FALLO prueba_sin_url_publica: /authorize -> $c_auth, metadatos -> $c_meta, pulse-oauth '$estado', respuesta con cuenta de servicio: $(printf '%s' "$resp" | head -c 300)"
        echo "      cabeceras de /mcp sin credencial:"
        printf '%s\n' "$cab" | sed 's/^/      /'
        return 1
    fi
}

# Orden explícito: prueba_usuario_borrado borra uxiop; prueba_sin_url_publica
# rearranca el contenedor sin OAuth y va la última.
PRUEBAS="prueba_sin_credencial_401_con_challenge prueba_bearer_basura_invalid_token
prueba_verificar_no_publicada prueba_flujo_oauth_y_llamada_mcp prueba_cabecera_falsa
prueba_token_cuenta_servicio prueba_oauth_caido_503 prueba_enmascarado prueba_revocar_corta_los_tokens
prueba_cambio_de_contrasena_corta_los_tokens prueba_renovacion_gastada_tras_reinicio prueba_usuario_borrado
prueba_grafana_caido_no_tira_la_renovacion prueba_admin_bloqueado_no_tira_el_mcp prueba_sin_url_publica"
[ "$#" -gt 0 ] && PRUEBAS="$*"
for p in $PRUEBAS; do
    "$p" || FALLOS=$((FALLOS + 1))
done
[ "$FALLOS" -eq 0 ] || { echo "$FALLOS prueba(s) con FALLO"; exit 1; }
echo "Todas las pruebas OK"
