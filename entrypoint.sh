#!/bin/sh
set -e

# =============================================================================
# Entrypoint — Libra Pulse single container
# Variables soportadas (mismas que el .env del proyecto):
#   GRAFANA_ADMIN_USER      (obligatorio)
#   GRAFANA_ADMIN_PASSWORD  (obligatorio, no puede ser "admin")
#   GRAFANA_HMAC_SECRET     (obligatorio) — secreto compartido con
#     PK_GAL_TELEMETRY.GET_URL_PANEL para validar el token de un solo
#     minuto usado en el SSO desde Forms (sustituye el envío de la
#     contraseña real por la URL)
#   PULSE_URL_PUBLICA       (opcional) — URL con la que los asistentes de IA
#     llegan a Pulse (p. ej. https://pulse-cliente.libracloud.com). Activa el
#     login OAuth del MCP (pulse-oauth). Sin ella, /mcp solo admite token de
#     cuenta de servicio, como siempre.
#   PULSE_SECRETO_OAUTH     (opcional) — secreto de firma de los tokens OAuth.
#     Si falta, se genera uno en /data/pulse-oauth/secreto y se reutiliza.
#     Cambiarlo invalida todos los tokens emitidos.
#   PULSE_PROXY_CONFIABLE   (opcional) — IP o red (CIDR) del proxy externo,
#     varias separadas por comas. nginx toma la IP real de X-Forwarded-For y
#     activa los límites por IP del login OAuth (sin ella no hay límites por IP),
#     y cree su X-Forwarded-Proto: si dice https, la cookie de sesión de LIBRA
#     lleva Secure.
#   PULSE_SESION_INACTIVIDAD_MIN (opcional, 60) — minutos sin uso tras los que
#     caduca la sesión abierta con un enlace de LIBRA (cookie libra_pulse_auth).
#   PULSE_SESION_MAXIMA_HORAS    (opcional, 12) — horas tras las que caduca esa
#     sesión aunque se siga usando.
#   PULSE_OAUTH_REDIRECCIONES (opcional) — redirect_uri extra admitidas en el
#     registro OAuth, separadas por comas (las lee pulse-oauth).
#   PULSE_SONDAS            (opcional) — sondas de disponibilidad, separadas
#     por punto y coma: nombre|tipo|destino|código|timeout. Se suman a las de
#     /data/sondas/sondas.conf. Ver wiki/13-sondas.md.
# =============================================================================

# ── Validar credenciales obligatorias ─────────────────────────────────────────
if [ -z "${GRAFANA_ADMIN_USER:-}" ]; then
    echo "[entrypoint] ERROR: GRAFANA_ADMIN_USER no definida." >&2
    exit 1
fi
if [ -z "${GRAFANA_ADMIN_PASSWORD:-}" ] || [ "${GRAFANA_ADMIN_PASSWORD}" = "admin" ]; then
    echo "[entrypoint] ERROR: GRAFANA_ADMIN_PASSWORD no definida o usa el valor por defecto 'admin'." >&2
    exit 1
fi
if [ -z "${GRAFANA_HMAC_SECRET:-}" ]; then
    echo "[entrypoint] ERROR: GRAFANA_HMAC_SECRET no definida." >&2
    exit 1
fi

# ── Sesión del camino de LIBRA (cookie libra_pulse_auth) ─────────────────────
# Cada entrada con token HMAC abre una sesión propia (id aleatorio de 256 bits)
# que guarda nginx en memoria compartida (ver auth_token.js): caduca tras
# PULSE_SESION_INACTIVIDAD_MIN minutos sin uso o PULSE_SESION_MAXIMA_HORAS horas
# desde que se abrió, se renueva mientras se usa y /logout la borra. Reiniciar
# nginx o el contenedor las cierra todas.
leer_entero() { # nombre valor_por_defecto mínimo máximo
    eval "valor=\${$1:-}"
    if [ -z "$valor" ]; then
        echo "$2"
    # Sin ceros delante: la aritmética de sh lee 090 como octal (error con set -e)
    # y 060 como 48. Un valor no válido avisa y usa el de por defecto, nunca
    # tumba el arranque.
    elif printf '%s' "$valor" | grep -Eq '^[1-9][0-9]{0,5}$' && [ "$valor" -ge "$3" ] && [ "$valor" -le "$4" ]; then
        echo "$valor"
    else
        echo "[entrypoint] AVISO: $1 no válida (entero entre $3 y $4). Se usa $2." >&2
        echo "$2"
    fi
}
SESION_INACTIVIDAD_S=$(( $(leer_entero PULSE_SESION_INACTIVIDAD_MIN 60 2 10080) * 60 ))
SESION_MAXIMA_S=$(( $(leer_entero PULSE_SESION_MAXIMA_HORAS 12 1 720) * 3600 ))
if [ "$SESION_INACTIVIDAD_S" -gt "$SESION_MAXIMA_S" ]; then
    SESION_INACTIVIDAD_S="$SESION_MAXIMA_S"
fi

# ── MCP con login OAuth: activo solo con PULSE_URL_PUBLICA válida ─────────────
# Supervisor lee PULSE_OAUTH_ACTIVO para arrancar o no pulse-oauth. La URL va
# dentro de la configuración de nginx: solo se admiten caracteres seguros. Sin
# ruta: las rutas OAuth y los metadatos se sirven en la raíz del host. La URL
# normalizada se exporta para que pulse-oauth (issuer) y nginx (resource_metadata
# del 401) usen exactamente la misma.
URL_OAUTH="$(printf '%s' "${PULSE_URL_PUBLICA:-}" | tr -d '[:space:]' | sed 's#/*$##')"
PULSE_OAUTH_ACTIVO=false
if [ -n "$URL_OAUTH" ]; then
    if printf '%s' "$URL_OAUTH" | grep -Eq '^https?://([A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(:[0-9]+)?$'; then
        PULSE_OAUTH_ACTIVO=true
        export PULSE_URL_PUBLICA="$URL_OAUTH"
        echo "[entrypoint] Login OAuth del MCP activado para ${URL_OAUTH}."
    else
        echo "[entrypoint] AVISO: PULSE_URL_PUBLICA no válida (debe ser http(s)://host[:puerto], sin ruta). Login OAuth del MCP desactivado." >&2
        URL_OAUTH=""
        unset PULSE_URL_PUBLICA
    fi
fi
export PULSE_OAUTH_ACTIVO

# Proxy externo confiable. Si el valor no vale, se descarta entero: pulse-oauth
# tampoco lo recibe, porque con él bloquearía por IP a todos a la vez (todo
# llegaría con la IP del proxy). Cada entrada se valida con ipaddress de Python
# (IPv4 con máscara 0-32, IPv6 con máscara 0-128): un valor que nginx no
# entienda en set_real_ip_from o en geo impediría arrancar nginx y dejaría todo
# Pulse sin servicio.
# - Siempre: nginx cree el X-Forwarded-Proto que manda (NGINX_GEO_PROXY), para
#   poner Secure en la cookie de sesión de LIBRA si la petición llegó por HTTPS.
# - Con OAuth activo: IP real del cliente de X-Forwarded-For (NGINX_IP_REAL),
#   para el log y los límites por IP del login OAuth.
NGINX_IP_REAL=""
NGINX_GEO_PROXY=""
if [ -n "${PULSE_PROXY_CONFIABLE:-}" ]; then
    set -f
    for red in $(printf '%s' "$PULSE_PROXY_CONFIABLE" | tr ',' ' '); do
        if printf '%s' "$red" | grep -Eq '^[0-9A-Fa-f:.]+(/[0-9]{1,3})?$' && \
            python3 -c 'import ipaddress, sys; ipaddress.ip_network(sys.argv[1], strict=False)' "$red" 2>/dev/null; then
            NGINX_IP_REAL="${NGINX_IP_REAL}set_real_ip_from ${red};
    "
            NGINX_GEO_PROXY="${NGINX_GEO_PROXY}    ${red} 1;
"
        else
            NGINX_IP_REAL=""
            NGINX_GEO_PROXY=""
            break
        fi
    done
    set +f
    if [ -z "$NGINX_GEO_PROXY" ]; then
        echo "[entrypoint] AVISO: PULSE_PROXY_CONFIABLE no válida (IP o red CIDR, separadas por comas). Se ignora: sin límites por IP y sin X-Forwarded-Proto." >&2
        unset PULSE_PROXY_CONFIABLE
    elif [ "$PULSE_OAUTH_ACTIVO" = "true" ]; then
        echo "[entrypoint] Proxy confiable: ${PULSE_PROXY_CONFIABLE} (IP real de X-Forwarded-For, límites por IP y X-Forwarded-Proto)."
    else
        NGINX_IP_REAL=""
        echo "[entrypoint] Proxy confiable: ${PULSE_PROXY_CONFIABLE} (X-Forwarded-Proto para la cookie de sesión)."
    fi
fi

# ── Operaciones de root sobre rutas de telemetry ─────────────────────────────
# El entrypoint corre como root, pero /data, /etc/alloy, /etc/oracle-exporter,
# /run/oracle-exporter y otros son de telemetry, que pudo dejar enlaces
# simbólicos plantados en una ejecución anterior. Regla común:
# - lo que se escribe, copia, crea o cambia de permisos dentro de ellos se hace
#   como telemetry (como_telemetry, escribir_como_telemetry): un enlace solo le
#   da acceso a lo que ya podía tocar;
# - root solo hace rm, chown -h y chown -R (que no siguen enlaces);
# - lo poco que root tiene que hacer él mismo comprueba antes que la ruta no es
#   un enlace. Mientras corre el entrypoint no hay ningún proceso de telemetry
#   (supervisord aún no ha arrancado), así que nadie puede cambiar la ruta
#   entre la comprobación y el uso.
# Los directorios en los que root escribe (/etc/grafana, /var/log/supervisor,
# /etc/nginx) son de root.
como_telemetry() {
    setpriv --reuid=telemetry --regid=telemetry --init-groups -- "$@"
}
escribir_como_telemetry() {
    como_telemetry sh -c 'cat > "$1"' sh "$1"
}

# ── Directorios de datos (por si el volumen /data se monta vacío) ─────────────
mkdir -p \
  /data \
  /var/log/supervisor \
  /var/log/grafana \
  /var/log/galileo \
  /etc/grafana \
  /etc/nginx/njs

# supervisord (root) escribe en /var/log/supervisor sus logs y los de cada
# programa: debe ser de root y sin los enlaces que telemetry pudo dejar cuando
# el directorio era suyo (versiones anteriores). Grafana escribe sus propios
# logs en /var/log/grafana.
chown -R -h root:root /var/log/supervisor
chmod 755 /var/log/supervisor
find /var/log/supervisor -mindepth 1 -type l -exec rm -f {} +
# /etc/grafana es de root: root escribe grafana.ini en cada arranque. Las
# versiones anteriores lo dejaban de telemetry.
chown -R -h root:root /etc/grafana

chown -R telemetry:telemetry \
  /data \
  /var/log/grafana \
  /var/log/galileo \
  /apps/resources

# root lee y genera la configuración de Oracle desde /data/oracle-exporter: si
# telemetry lo cambió por un enlace, se quita y se crea de nuevo.
if [ -L /data/oracle-exporter ]; then
    echo "[entrypoint] AVISO: /data/oracle-exporter era un enlace simbólico; se ha quitado."
    rm -f /data/oracle-exporter
fi
como_telemetry mkdir -p \
  /data/grafana/plugins \
  /data/prometheus \
  /data/loki/chunks \
  /data/loki/rules \
  /data/loki/compactor \
  /data/tempo/blocks \
  /data/tempo/wal \
  /data/tempo/generator \
  /data/tempo/backend-scheduler \
  /data/alloy \
  /data/oracle-exporter/alert \
  /data/oracle-exporter/sqltext \
  || echo "[entrypoint] AVISO: no se pudieron crear todos los directorios de /data." >&2

# ── Plugins de orígenes de datos: siempre los de la imagen ───────────────────
# Las versiones anteriores dejaban que Grafana bajara del catálogo copias de
# prometheus, loki, tempo... a /data/grafana/plugins, que tienen prioridad
# sobre las de la imagen (y pueden estar a medias si se cortó la descarga). Se
# quitan, como telemetry, las que coinciden con un plugin de la imagen; los
# demás plugins de /data/grafana/plugins no se tocan.
PLUGINS_IMAGEN=/usr/share/grafana/data/plugins-bundled
if [ -d "$PLUGINS_IMAGEN" ] && [ ! -L /data/grafana/plugins ]; then
    for p in "$PLUGINS_IMAGEN"/*/; do
        [ -d "$p" ] || continue
        id=$(basename "$p")
        if [ -e "/data/grafana/plugins/$id" ] || [ -L "/data/grafana/plugins/$id" ]; then
            echo "[entrypoint] Plugin ${id} descargado en /data/grafana/plugins: se quita para usar el de la imagen."
            como_telemetry rm -rf "/data/grafana/plugins/$id" \
                || echo "[entrypoint] AVISO: no se pudo quitar /data/grafana/plugins/${id}." >&2
        fi
    done
fi

# ── Datos de pulse-oauth: secreto de firma y estado de los tokens ─────────────
# /data/pulse-oauth (700) guarda el estado de los tokens (estado.db, 600: jti de
# las renovaciones gastadas y «no válido antes de» de cada usuario) y, sin
# PULSE_SECRETO_OAUTH, el secreto de firma, que se genera una vez (32 bytes
# aleatorios en hexadecimal) y se reutiliza: un reinicio no invalida los tokens.
# Todo como telemetry: /data/pulse-oauth es suyo.
if [ "$PULSE_OAUTH_ACTIVO" = "true" ]; then
    if [ -L /data/pulse-oauth ]; then
        echo "[entrypoint] AVISO: /data/pulse-oauth era un enlace simbólico; se ha quitado."
        rm -f /data/pulse-oauth
    fi
    if [ -n "${PULSE_SECRETO_OAUTH:-}" ]; then GENERAR_SECRETO=no; else GENERAR_SECRETO=si; fi
    como_telemetry sh -c '
        set -e
        umask 077
        D=/data/pulse-oauth
        mkdir -p "$D"
        chmod 700 "$D"
        if [ -e "$D/estado.db" ] && [ ! -L "$D/estado.db" ]; then
            chmod 600 "$D/estado.db"
        fi
        if [ "$1" = si ]; then
            if [ ! -s "$D/secreto" ]; then
                rm -f "$D/secreto"
                openssl rand -hex 32 > "$D/secreto"
                echo "[entrypoint] Generado el secreto OAuth en $D/secreto."
            fi
            chmod 600 "$D/secreto"
        fi' sh "$GENERAR_SECRETO" \
        || echo "[entrypoint] AVISO: no se pudo preparar /data/pulse-oauth; pulse-oauth no arrancará." >&2
fi
# pulse-oauth exige al menos 16 bytes (MIN_SECRETO, sin espacios al principio ni
# al final): con menos no arranca. Se avisa aquí, sin mostrar el secreto. La
# longitud se mide con la misma regla que pulse-oauth (.strip() de Python y bytes
# UTF-8: un salto de línea final no cuenta). El secreto va por el entorno, no por
# la línea de órdenes, para que no aparezca en la lista de procesos.
if [ "$PULSE_OAUTH_ACTIVO" = "true" ] && [ -n "${PULSE_SECRETO_OAUTH:-}" ]; then
    LARGO_SECRETO="$(PULSE_SECRETO_OAUTH="$PULSE_SECRETO_OAUTH" python3 -c 'import os; print(len(os.environ["PULSE_SECRETO_OAUTH"].strip().encode("utf-8")))' 2>/dev/null || echo 0)"
    if [ "$LARGO_SECRETO" -lt 16 ]; then
        echo "[entrypoint] AVISO: PULSE_SECRETO_OAUTH tiene ${LARGO_SECRETO} bytes y debe tener al menos 16. pulse-oauth no arrancará y el login OAuth del MCP no funcionará." >&2
    fi
fi

# ── Providers de dashboards: siempre los de esta versión ─────────────────────
# GALUPDATE guarda en la BD de LIBRA los «archivos» que se subieron alguna vez
# y los vuelve a copiar en el contenedor antes de cada arranque
# (PK_DOCKERS.carga_archivos_en_container). dashboards.yaml dejó de ser archivo
# en la 2.0.0, pero una instalación que lo subiera con una versión antigua (p.
# ej. la 1.0.75) aún puede tenerlo guardado: sin esto, perdería los providers
# nuevos (Oracle, Inicio, Ayuda, Sondas, Forms...). Se restaura la copia de la
# imagen. Los dashboards propios van en /apps/resources (provider aparte).
PROVIDERS_IMAGEN=/opt/pulse-grafana/dashboards.yaml
PROVIDERS=/etc/grafana/provisioning/dashboards/dashboards.yaml
if [ -f "$PROVIDERS_IMAGEN" ]; then
    if ! cmp -s "$PROVIDERS_IMAGEN" "$PROVIDERS"; then
        echo "[entrypoint] AVISO: dashboards.yaml no es el de esta versión (¿copia antigua subida por GALUPDATE?); se restaura el de la imagen." >&2
        rm -f "$PROVIDERS"
        cp "$PROVIDERS_IMAGEN" "$PROVIDERS"
        chmod 644 "$PROVIDERS"
    fi
else
    echo "[entrypoint] AVISO: falta ${PROVIDERS_IMAGEN}; no se comprueba dashboards.yaml." >&2
fi

# ── Generar grafana.ini desde variables de entorno ────────────────────────────
# Lleva la contraseña del admin: de root y legible solo por telemetry (Grafana).
rm -f /etc/grafana/grafana.ini
cat > /etc/grafana/grafana.ini <<EOF
[server]
# Solo por loopback: hacia fuera se entra por nginx (80). Escuchando en 0.0.0.0,
# otro contenedor de la red Docker llegaría al 3000 sin pasar por nginx.
http_addr = 127.0.0.1
root_url = %(protocol)s://%(domain)s:%(http_port)s/
serve_from_sub_path = false

[live]
allowed_origins = *

[security]
admin_user     = ${GRAFANA_ADMIN_USER}
admin_password = ${GRAFANA_ADMIN_PASSWORD}
cookie_samesite = lax

[users]
allow_sign_up = false
default_theme = light

[date_formats]
use_browser_locale = true

[auth]
# Cookie propia: los navegadores no separan cookies por puerto y la de otro
# Grafana en el mismo servidor provoca un bucle de redirecciones en el login
login_cookie_name = libra_pulse_session

[auth.anonymous]
enabled = false

[auth.proxy]
enabled = true
header_name = X-WEBAUTH-USER
header_property = username
auto_sign_up = true
# Sin headers = Role:...: Grafana no toma el rol de ninguna cabecera. El camino de
# LIBRA entra como GRAFANA_ADMIN_USER, con el rol que ese usuario tenga en Grafana.
# Solo nginx, que sale hacia Grafana desde 127.0.0.2 (proxy_bind). Nunca
# 127.0.0.1: Grafana también hace peticiones desde ahí (webhooks de alertas) y
# un Editor podría mandarse la cabecera como admin (issue #68).
whitelist = 127.0.0.2
enable_login_token = false

[dashboards]
default_home_dashboard_path = /etc/grafana/provisioning/dashboards-inicio/pulse-inicio.json

# Sin salida a internet: los orígenes de datos (prometheus, loki, tempo...) son
# los que trae la imagen en /usr/share/grafana/data/plugins-bundled. Grafana
# 13.2 los descargaría del catálogo de grafana.com en cada arranque; sin red o
# con un proxy que corta la descarga, se quedaba sin orígenes de datos.
[plugins]
preinstall_disabled = true
preinstall_auto_update = false
public_key_retrieval_disabled = true

[analytics]
reporting_enabled = false
check_for_updates = false
check_for_plugin_updates = false
EOF
chown root:telemetry /etc/grafana/grafana.ini
chmod 640 /etc/grafana/grafana.ini

# ── Configuración extra de Nginx ──────────────────────────────────────────────
echo "map_hash_bucket_size 128;" > /etc/nginx/conf.d/00-map-hash.conf

# ── Script njs: verifica el token HMAC por ventana de un minuto (SSO desde Forms) ──
# Sustituye la comparación en claro de user:pass — el secreto compartido
# (GRAFANA_HMAC_SECRET) nunca viaja por la URL, solo un HMAC de la ventana
# de tiempo actual, calculado también por PK_GAL_TELEMETRY.GET_URL_PANEL.
# El token NO es de un solo uso: vale para cualquiera que lo tenga mientras
# dure su ventana (minuto actual y anterior, hasta ~2 min). No debe quedar en
# logs ni compartirse.
# Cada entrada con token válido abre una sesión propia: un id aleatorio que va
# en la cookie libra_pulse_auth y que nginx guarda en la zona compartida
# pulse_sesiones con su hora de apertura y de último uso. Caduca por inactividad
# o por tiempo máximo, se renueva mientras se usa y /logout la borra.
# El secreto se escribe como literal JSON (python3) para que comillas, barras
# o cualquier otro carácter no rompan el JS ni cambien su valor.
SECRET_JS=$(python3 -c 'import json, os; print(json.dumps(os.environ.get("GRAFANA_HMAC_SECRET", "")))')
# rm -f: las versiones anteriores dejaban este fichero y grafana.conf de
# telemetry; al crearlos de nuevo vuelven a ser de root.
# Llevan secretos (GRAFANA_HMAC_SECRET aquí; en grafana.conf
# PULSE_SECRETO_INTERNO): se crean vacíos con 600 root:root antes de escribirlos,
# sin ningún momento legibles por telemetry. Solo los lee el maestro de nginx,
# que corre como root (también al recargar).
rm -f /etc/nginx/njs/auth_token.js
install -m 600 -o root -g root /dev/null /etc/nginx/njs/auth_token.js
cat > /etc/nginx/njs/auth_token.js << EOF
// Comparación en tiempo constante: no revela por el tiempo de respuesta
// cuántos caracteres del token son correctos.
function iguales(a, b) {
    if (a.length !== b.length) {
        return false;
    }
    var diferencia = 0;
    for (var i = 0; i < a.length; i++) {
        diferencia |= a.charCodeAt(i) ^ b.charCodeAt(i);
    }
    return diferencia === 0;
}

var INACTIVIDAD_MS = ${SESION_INACTIVIDAD_S} * 1000;
var MAXIMA_MS = ${SESION_MAXIMA_S} * 1000;
// El último uso se apunta como mucho una vez por minuto: no se escribe en la
// zona compartida en cada petición (cada panel hace varias). Nunca más de la
// mitad de la inactividad, para que una sesión en uso no caduque.
var RENOVAR_MS = Math.min(60000, Math.floor(INACTIVIDAD_MS / 2));
var ID_SESION = /^[0-9a-f]{64}\$/;

function tokenValido(r) {
    var secret = ${SECRET_JS};
    var token = r.args.token || '';
    var crypto = require('crypto');
    var ventanaActual = Math.floor(Date.now() / 1000 / 60);

    // Tolerancia de un minuto (ventana actual y anterior) para cubrir el
    // desfase entre el cálculo en BD y la llegada de la petición a Nginx.
    for (var i = 0; i <= 1; i++) {
        var esperado = crypto.createHmac('sha256', secret)
                              .update(String(ventanaActual - i))
                              .digest('hex');
        if (token !== '' && iguales(token, esperado)) {
            return true;
        }
    }
    return false;
}

// Id de sesión de la cookie, solo si tiene la forma de uno nuestro
function idCookie(r) {
    var id = r.variables.cookie_libra_pulse_auth || '';
    return ID_SESION.test(id) ? id : '';
}

// \$pulse_sesion: "n:<id>" si el token HMAC es válido (sesión nueva, la cookie
// va en la respuesta), "c" si la cookie es de una sesión viva y "" si no hay
// sesión. nginx guarda el resultado de js_set para toda la petición.
function sesion(r) {
    var sesiones = ngx.shared.pulse_sesiones;
    var ahora = Date.now();
    if (tokenValido(r)) {
        var id = Buffer.from(crypto.getRandomValues(new Uint8Array(32))).toString('hex');
        sesiones.set(id, ahora + ':' + ahora);
        return 'n:' + id;
    }
    var cookie = idCookie(r);
    var valor = cookie ? sesiones.get(cookie) : undefined;
    if (!valor) {
        return '';
    }
    var partes = String(valor).split(':');
    var abierta = Number(partes[0]);
    var usada = Number(partes[1]);
    if (!(ahora - abierta < MAXIMA_MS && ahora - usada < INACTIVIDAD_MS)) {
        sesiones.delete(cookie);
        return '';
    }
    if (ahora - usada >= RENOVAR_MS) {
        sesiones.set(cookie, abierta + ':' + ahora);
    }
    return 'c';
}

// \$pulse_cerrar_sesion (location /logout): borra la sesión de la cookie
function cerrarSesion(r) {
    var cookie = idCookie(r);
    if (cookie) {
        ngx.shared.pulse_sesiones.delete(cookie);
    }
    return '';
}

export default { sesion, cerrarSesion };
EOF

# ── Script njs: check de servicio de GALUPDATE ──────────────────────────────
# PK_DOCKERS.check_servicio llama a GET /check sin credenciales: 204 = CHECKOK;
# cualquier otro código = CHECKERR, con /error/mensaje como detalle. La espera
# de GALUPDATE la marca el timeout HTTP de pk_galileo (DOCKER_TIMEOUT_DIALOGO
# de GAL_TELEMETRY; vacío = 180 s). p_espera_maxima (10 s en PK_ERP_GALILEO)
# solo limita los reintentos cuando el puerto aún no acepta conexiones.
# Cada consulta interna tiene 3 s de límite (js_fetch_timeout) y van en
# paralelo. En los primeros minutos de vida del contenedor GALUPDATE lanza el
# check nada más arrancar, cuando Grafana y Loki todavía no están listos: en
# esa ventana se reintentan solo los que fallan cada 5 s hasta 120 s (un primer
# arranque de Grafana pasa de 60 s; GALUPDATE espera 180 s) antes de dar 503.
# Las rondas también tienen tope (20): si el reloj salta hacia atrás (ajuste de
# NTP) y un servicio está colgado, cada ronda son 5 s de pausa más 3 s de
# consulta, y 3 + 20 x 8 = 163 s queda por debajo de los 180 s de GALUPDATE.
# Con servicios que rechazan la conexión al momento, el tope corta hacia los
# 100 s, antes que el presupuesto. Pasada la ventana, un servicio caído de
# verdad da 503 al momento, como antes. La hora de arranque se escribe en el
# propio script, que se regenera en cada arranque del contenedor. Como /check
# no lleva autenticación y retiene la petición, nginx limita las simultáneas
# (zona pulse_check): las que sobran reciben 429 al momento.
# No se comprueban el exporter de Oracle ni el MCP: son opcionales y sin
# ellos Pulse sigue funcionando.
# Lo lee nginx (root): de root, como auth_token.js; rm -f por las versiones
# que lo dejaban de telemetry.
rm -f /etc/nginx/njs/check.js
echo "var ARRANQUE_MS = $(date +%s)000;" > /etc/nginx/njs/check.js
cat >> /etc/nginx/njs/check.js << 'EOF'
var VENTANA_ARRANQUE_MS = 300000; // 5 min tras arrancar el contenedor
var PRESUPUESTO_MS = 120000;     // espera total máxima dentro de la ventana
var PAUSA_MS = 5000;             // entre reintentos de los que fallan
var MAX_RONDAS = 20;             // 3 + 20 x (5 + 3) = 163 s < 180 s aunque el reloj retroceda

var SERVICIOS = [
    ['grafana', 'http://127.0.0.1:3000/api/health'],
    ['loki', 'http://127.0.0.1:3101/ready'],
    ['prometheus', 'http://127.0.0.1:9090/-/ready'],
    ['tempo', 'http://127.0.0.1:3200/ready'],
    ['alloy', 'http://127.0.0.1:12345/-/ready']
];

// Devuelve los servicios de la lista que no responden 200
async function caidosDe(lista) {
    var resultados = await Promise.allSettled(lista.map(function (s) {
        return ngx.fetch(s[1]);
    }));
    return lista.filter(function (s, i) {
        var res = resultados[i];
        return res.status !== 'fulfilled' || res.value.status !== 200;
    });
}

function pausa(ms) {
    return new Promise(function (resolver) { setTimeout(resolver, ms); });
}

async function check(r) {
    if (r.method !== 'GET' && r.method !== 'HEAD') {
        r.headersOut['Allow'] = 'GET, HEAD';
        r.return(405);
        return;
    }
    var inicio = Date.now();
    var caidos = await caidosDe(SERVICIOS);
    if (caidos.length > 0 && inicio - ARRANQUE_MS < VENTANA_ARRANQUE_MS) {
        // Recién arrancado: reintentar solo los que fallan mientras quede presupuesto
        // para otra pausa y otra ronda (3 s de js_fetch_timeout como mucho).
        var rondas = 0;
        while (caidos.length > 0 && rondas < MAX_RONDAS
               && Date.now() - inicio + PAUSA_MS + 3000 <= PRESUPUESTO_MS) {
            await pausa(PAUSA_MS);
            caidos = await caidosDe(caidos);
            rondas++;
        }
    }
    if (caidos.length === 0) {
        r.return(204);
        return;
    }
    // Se nombran en el orden de SERVICIOS
    var nombres = SERVICIOS.filter(function (s) { return caidos.indexOf(s) >= 0; })
        .map(function (s) { return s[0]; });
    r.headersOut['Content-Type'] = 'application/xml';
    r.return(503, '<error><mensaje>No responde: ' + nombres.join(', ') + '</mensaje></error>');
}

export default { check };
EOF
# ── nginx: MCP y rutas del login OAuth ───────────────────────────────────────
# grafana.conf incluye estos dos ficheros: uno en el nivel http (map y zonas) y
# otro dentro del server (locations). Sin OAuth, /mcp queda exactamente como
# antes y las rutas OAuth no existen.
mkdir -p /etc/nginx/pulse
if [ "$PULSE_OAUTH_ACTIVO" = "true" ]; then
    LIMITE_ZONA=""
    LIMITE_OAUTH=""
    if [ -n "$NGINX_IP_REAL" ]; then
        LIMITE_ZONA="limit_req_zone \$binary_remote_addr zone=pulse_oauth:10m rate=30r/m;"
        LIMITE_OAUTH="limit_req zone=pulse_oauth burst=20 nodelay;
        limit_req_status 429;"
    fi
    cat > /etc/nginx/pulse/mcp-http.conf << EOF
# Camino de /mcp: token de cuenta de servicio (en X-Grafana-Service-Account-Token
# o en Authorization: Bearer glsa_...) -> camino de siempre, sin OAuth; en otro
# caso, token OAuth validado por pulse-oauth.
map \$http_authorization \$pulse_mcp_bearer_sa {
    "~*^bearer\s+(glsa_\S+)\s*\$"  \$1;
    default                        "";
}

map \$http_x_grafana_service_account_token \$pulse_mcp_token_sa {
    ""       \$pulse_mcp_bearer_sa;
    default  \$http_x_grafana_service_account_token;
}

map \$pulse_mcp_token_sa \$pulse_mcp_camino {
    ""       oauth;
    default  cuenta_servicio;
}

# Respuesta 401 del camino OAuth (RFC 9728): dónde están los metadatos del
# recurso y, si la petición traía credencial, que no vale.
map \$http_authorization \$pulse_mcp_challenge {
    ""       'Bearer resource_metadata="${URL_OAUTH}/.well-known/oauth-protected-resource/mcp"';
    default  'Bearer resource_metadata="${URL_OAUTH}/.well-known/oauth-protected-resource/mcp", error="invalid_token"';
}

${LIMITE_ZONA}
EOF
    cat > /etc/nginx/pulse/mcp-server.conf << EOF
    ${NGINX_IP_REAL}${NGINX_IP_REAL:+real_ip_header X-Forwarded-For;
    real_ip_recursive on;}

    # Rutas de pulse-oauth en la raíz, donde las busca un cliente MCP. Se
    # sobrescribe X-Real-IP: pulse-oauth la usa para el log y, con proxy
    # confiable, para el bloqueo por IP.
    location ~ ^/(authorize|token|register)\$ {
        ${LIMITE_OAUTH}
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header Cookie "";
        proxy_pass http://127.0.0.1:8687;
    }

    location ~ ^/\.well-known/oauth-(protected-resource|authorization-server)(/mcp)?\$ {
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header Cookie "";
        proxy_pass http://127.0.0.1:8687;
    }

    # Verificación del token OAuth, solo para auth_request (internal: desde
    # fuera da 404). Sin cuerpo: basta la cabecera Authorization.
    location = /oauth/verificar {
        internal;
        proxy_method GET;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        proxy_set_header Cookie "";
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_pass http://127.0.0.1:8687;
    }

    # MCP de Grafana. Con token de cuenta de servicio, camino de siempre
    # (/_mcp_sa). Si no, auth_request: pulse-oauth valida el token OAuth y
    # devuelve el login, que llega a Grafana por X-WEBAUTH-USER (auth proxy).
    # Esa cabecera la escribe siempre nginx; la del cliente nunca pasa. Se
    # borran Cookie y Authorization (el token OAuth no es de Grafana).
    location = /mcp {
        if (\$pulse_mcp_camino = "cuenta_servicio") {
            rewrite ^ /_mcp_sa last;
        }
        auth_request /oauth/verificar;
        auth_request_set \$pulse_usuario \$upstream_http_x_pulse_usuario;
        error_page 401 = @mcp_sin_autorizacion;
        # Si pulse-oauth no responde, auth_request convierte su 502 en 500: se
        # devuelve 503 (los 5xx que genere mcp-grafana pasan tal cual, sin
        # proxy_intercept_errors).
        error_page 500 502 503 504 = @mcp_no_disponible;
        proxy_set_header X-WEBAUTH-USER \$pulse_usuario;
        proxy_set_header X-Pulse-Interno \$pulse_secreto_interno;
        proxy_set_header X-Grafana-Service-Account-Token "";
        proxy_set_header Authorization "";
        proxy_set_header Cookie "";
        proxy_set_header X-Grafana-URL "";
        proxy_set_header Host 127.0.0.1:8686;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_read_timeout 300s;
        proxy_pass http://127.0.0.1:8686/mcp;
    }

    location @mcp_sin_autorizacion {
        add_header WWW-Authenticate \$pulse_mcp_challenge always;
        return 401;
    }

    location @mcp_no_disponible {
        default_type text/plain;
        add_header Retry-After 30 always;
        return 503 "MCP de Pulse no disponible temporalmente\n";
    }

    # Camino de la cuenta de servicio: la autenticación es su token, que valida
    # Grafana en cada llamada. Sin identidad del auth proxy. mcp-grafana no
    # reenvía Authorization, así que un Bearer glsa_ se pasa como
    # X-Grafana-Service-Account-Token.
    location = /_mcp_sa {
        internal;
        proxy_set_header X-WEBAUTH-USER "";
        proxy_set_header X-Grafana-Service-Account-Token \$pulse_mcp_token_sa;
        proxy_set_header X-Pulse-Interno \$pulse_secreto_interno;
        proxy_set_header Authorization "";
        proxy_set_header Cookie "";
        proxy_set_header X-Grafana-URL "";
        proxy_set_header Host 127.0.0.1:8686;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_read_timeout 300s;
        proxy_pass http://127.0.0.1:8686/mcp;
    }
EOF
else
    : > /etc/nginx/pulse/mcp-http.conf
    cat > /etc/nginx/pulse/mcp-server.conf << EOF
    # MCP de Grafana: la autenticación es el token de Grafana de cada persona,
    # que valida Grafana en cada llamada (sin token, 401 del propio MCP). Se
    # borran las cabeceras de identidad del proxy de Grafana: si llegaran desde
    # fuera, el MCP podría reenviarlas y Grafana confía en ellas cuando llegan
    # por la entrada interna (127.0.0.1:3001).
    location = /mcp {
        proxy_set_header X-WEBAUTH-USER "";
        proxy_set_header X-Pulse-Interno \$pulse_secreto_interno;
        proxy_set_header Cookie "";
        proxy_set_header X-Grafana-URL "";
        proxy_set_header Host 127.0.0.1:8686;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_read_timeout 300s;
        proxy_pass http://127.0.0.1:8686/mcp;
    }

    # Sin PULSE_URL_PUBLICA no hay login OAuth: sus rutas no existen.
    location ~ ^/(authorize|token|register|oauth/.*|\.well-known/oauth-.*)\$ {
        return 404;
    }
EOF
fi

# ── Entrada interna a Grafana con el auth proxy ──────────────────────────────
# Grafana solo acepta X-WEBAUTH-USER desde 127.0.0.2, la IP con la que sale
# nginx. Los procesos del contenedor que entran por el auth proxy (pulse-oauth,
# el wizard, la página de inicio y mcp-grafana) llaman a 127.0.0.1:3001, un
# listener interno de nginx que exige este secreto en X-Pulse-Interno. Se genera
# en cada arranque y no sale del contenedor: una petición que haga Grafana por
# su cuenta (webhook de alertas) no lo conoce y recibe 403. Solo lo reciben los
# programas que lo usan (pulse-con-secretos, ver «Secretos por programa»).
# Los servicios que reciben identidad de nginx (el wizard en 9180, mcp-grafana
# en 8686 y el informe Statspack en 8688) solo la aceptan con este secreto, que
# nginx les añade (\$pulse_secreto_interno): un webhook o una redirección hacia
# ellos no lo lleva. mcp-grafana no lo tiene en su configuración: lo reenvía
# desde la petición de nginx (GRAFANA_FORWARD_HEADERS), así que sin él tampoco
# entra por la entrada interna.
PULSE_SECRETO_INTERNO="$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
export PULSE_SECRETO_INTERNO

# ── Generar nginx.conf sustituyendo variables de entorno ─────────────────────
rm -f /etc/nginx/conf.d/grafana.conf
# 600 root:root, como auth_token.js: lleva PULSE_SECRETO_INTERNO
install -m 600 -o root -g root /dev/null /etc/nginx/conf.d/grafana.conf
cat > /etc/nginx/conf.d/grafana.conf << EOF
js_import auth_token from /etc/nginx/njs/auth_token.js;
js_import check from /etc/nginx/njs/check.js;
# /check sin autenticación retiene cada petición hasta 120 s en el arranque:
# como mucho 10 a la vez en todo el servidor.
limit_conn_zone \$server_port zone=pulse_check:1m;
# Sesiones del camino de LIBRA (ver auth_token.js). La zona las borra como muy
# tarde al cumplir el tiempo máximo; si se llena, quita las más antiguas.
js_shared_dict_zone zone=pulse_sesiones:1m timeout=${SESION_MAXIMA_S}s evict;
js_set \$pulse_sesion auth_token.sesion;
js_set \$pulse_cerrar_sesion auth_token.cerrarSesion;

map \$pulse_sesion \$allow {
    ""       0;
    default  1;
}

map \$pulse_sesion \$pulse_sesion_nueva {
    "~^n:(?<id_sesion>[0-9a-f]{64})\$"  \$id_sesion;
    default                           "";
}

# Secure solo si la petición llegó por HTTPS: directa o, tras un proxy de
# PULSE_PROXY_CONFIABLE, con X-Forwarded-Proto https (primer valor). Por HTTP
# una cookie Secure no volvería y el camino de LIBRA dejaría de funcionar.
geo \$realip_remote_addr \$pulse_proxy_confiable {
    default 0;
${NGINX_GEO_PROXY}}

map "\$scheme:\$pulse_proxy_confiable:\$http_x_forwarded_proto" \$pulse_cookie_secure {
    default                    "";
    "~^https:"                 "; Secure";
    "~*^http:1:https\s*(,|\$)"  "; Secure";
}

# Dos caminos de entrada, y nginx elige la identidad que ve Grafana:
# - libra: token HMAC válido o cookie libra_pulse_auth de una sesión viva
#   (enlaces de LIBRA y GALUPDATE). Se navega como GRAFANA_ADMIN_USER mediante el
#   auth proxy, con el rol que ese usuario tenga en Grafana (administrador).
# - usuario: sin lo anterior pero con la cookie libra_pulse_session de Grafana
#   (login en /login). Las cabeceras de identidad van vacías, para que no
#   lleguen desde fuera, y Grafana valida la sesión con el usuario y rol de cada uno.
# - ninguno: 302 a /login (páginas) o 401 (API).
map "\${allow}:\${cookie_libra_pulse_session}" \$pulse_camino {
    default  usuario;
    "0:"     ninguno;
    ~^1:     libra;
}

map \$pulse_camino \$pulse_webauth_user {
    libra    "${GRAFANA_ADMIN_USER}";
    default  "";
}

# Cookie de la sesión nueva, sin caducidad propia (se borra al cerrar el
# navegador): la caducidad la controla nginx.
map \$pulse_sesion_nueva \$set_auth_cookie {
    ""       "";
    default  "libra_pulse_auth=\$pulse_sesion_nueva; Path=/; HttpOnly; SameSite=Lax\$pulse_cookie_secure";
}

# Secreto que nginx añade a los servicios locales (ver PULSE_SECRETO_INTERNO).
# Aquí y no en mcp-server.conf: este fichero es el único 600 root:root.
map \$host \$pulse_secreto_interno {
    default "${PULSE_SECRETO_INTERNO}";
}

# MCP y login OAuth (generado más arriba según PULSE_URL_PUBLICA)
include /etc/nginx/pulse/mcp-http.conf;

# Entrada interna a Grafana (ver PULSE_SECRETO_INTERNO). Sin el secreto, 403.
# Con él, X-WEBAUTH-USER pasa tal cual: la pone el proceso local que llama.
server {
    listen 127.0.0.1:3001;
    proxy_bind 127.0.0.2;

    location / {
        if (\$http_x_pulse_interno != "${PULSE_SECRETO_INTERNO}") {
            return 403;
        }
        proxy_set_header X-Pulse-Interno "";
        proxy_read_timeout 300s;
        proxy_pass http://127.0.0.1:3000;
    }
}

server {
    listen 80;
    # Única IP en la que confía el auth proxy de Grafana ([auth.proxy] whitelist)
    proxy_bind 127.0.0.2;
    # Redirecciones relativas (Location: /config/oracle/): detrás de un proxy con
    # HTTPS o con otro puerto, \$scheme://\$http_host daría http:// o el puerto
    # interno, y las que hace nginx solo (/config -> /config/) perderían el puerto.
    absolute_redirect off;

    location /login {
        # Sin identidad del auth proxy: si llegara desde el navegador, Grafana la
        # aceptaría (confía en nginx) y emitiría una sesión de ese usuario.
        proxy_set_header X-WEBAUTH-USER "";
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        # Sin cookies hacia Grafana: con una sesión de Grafana viva pero sin
        # libra_pulse_auth válida, Grafana redirigía /login -> / y nginx / -> /login
        proxy_set_header Cookie "";
        proxy_pass http://127.0.0.1:3000;
    }

    location /logout {
        # Borra la sesión del camino de LIBRA en nginx: la cookie deja de valer
        # aunque alguien la hubiera copiado.
        set \$pulse_sesion_cerrada \$pulse_cerrar_sesion;
        proxy_set_header X-WEBAUTH-USER "";
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        add_header Set-Cookie "libra_pulse_auth=; Path=/; HttpOnly; SameSite=Lax\$pulse_cookie_secure; Expires=Thu, 01 Jan 1970 00:00:00 GMT";
        proxy_pass http://127.0.0.1:3000;
    }

    location /user/ {
        proxy_set_header X-WEBAUTH-USER "";
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_pass http://127.0.0.1:3000;
    }

    location /public/ {
        proxy_set_header X-WEBAUTH-USER \$pulse_webauth_user;
        proxy_set_header Host \$host;
        proxy_pass http://127.0.0.1:3000;
        proxy_hide_header Cache-Control;
        add_header Cache-Control "no-cache";
    }

    location /api/live/ws {
        if (\$pulse_camino = "ninguno") { return 401; }
        proxy_set_header X-WEBAUTH-USER \$pulse_webauth_user;
        proxy_set_header Host \$host;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_http_version 1.1;
        proxy_pass http://127.0.0.1:3000;
    }

    location /api/ {
        if (\$pulse_camino = "ninguno") { return 401; }
        proxy_set_header X-WEBAUTH-USER \$pulse_webauth_user;
        proxy_set_header Host \$host;
        proxy_pass http://127.0.0.1:3000;
    }

    location /apis/ {
        if (\$pulse_camino = "ninguno") { return 401; }
        proxy_set_header X-WEBAUTH-USER \$pulse_webauth_user;
        proxy_set_header Host \$host;
        proxy_pass http://127.0.0.1:3000;
    }

    location /avatar/ {
        proxy_set_header X-WEBAUTH-USER \$pulse_webauth_user;
        proxy_set_header Host \$host;
        proxy_pass http://127.0.0.1:3000;
    }

    # MCP de Grafana y rutas del login OAuth (generado más arriba)
    include /etc/nginx/pulse/mcp-server.conf;

    # Informe Statspack de U_BDINFO, enlazado desde los dashboards de Oracle.
    # Entra quien puede verlos: el camino de LIBRA, o una sesión de Grafana con
    # permiso sobre el dashboard de resumen de Oracle (lo pregunta pulse-config a
    # Grafana en /_statspack_permiso: una cookie inventada no basta). Si la
    # sesión de Grafana estaba por rotar (el navegador la rota cada 10 minutos
    # mientras usa la API), pulse-config la rota, como en el wizard, y nginx pasa
    # las cookies nuevas al navegador. Lo genera informe_statspack.py, que solo
    # escucha en 127.0.0.1 y no necesita las cookies. El tiempo de espera cubre
    # su peor caso: esperar a otro informe, listar los snapshots y generarlo.
    location /statspack/ {
        if (\$pulse_camino = "ninguno") {
            return 302 /login;
        }
        auth_request /_statspack_permiso;
        auth_request_set \$statspack_cookie_1 \$upstream_http_x_pulse_set_cookie_1;
        auth_request_set \$statspack_cookie_2 \$upstream_http_x_pulse_set_cookie_2;
        error_page 401 = @statspack_login;
        # Vacías (sin rotación) no se añaden
        add_header Set-Cookie \$statspack_cookie_1 always;
        add_header Set-Cookie \$statspack_cookie_2 always;
        proxy_set_header Host \$host;
        proxy_set_header Cookie "";
        proxy_set_header X-Pulse-Interno \$pulse_secreto_interno;
        proxy_read_timeout 700s;
        proxy_pass http://127.0.0.1:8688;
    }

    # Check de servicio de GALUPDATE: sin autenticación (ver check.js).
    location = /check {
        limit_conn pulse_check 10;
        limit_conn_status 429;
        js_fetch_timeout 3s;
        js_content check.check;
    }

    # Pregunta a pulse-config (sesión de Grafana, con rotación). Si pulse-config
    # no responde, auth_request da 500: se deniega.
    location = /_statspack_permiso {
        internal;
        if (\$pulse_camino = "libra") {
            return 204;
        }
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        proxy_set_header X-WEBAUTH-USER "";
        proxy_set_header X-Pulse-Interno \$pulse_secreto_interno;
        proxy_set_header Host \$host;
        proxy_connect_timeout 2s;
        proxy_read_timeout 12s;
        proxy_pass http://127.0.0.1:9180/_statspack_permiso;
    }

    location @statspack_login {
        return 302 /login;
    }

    # Wizard de BD Oracle (servicio pulse-config, solo en 127.0.0.1:9180). Entra
    # por los dos caminos, como location /, y el servicio exige rol Admin:
    # pregunta a Grafana (/api/user) con la misma identidad que vería Grafana,
    # X-WEBAUTH-USER (camino de LIBRA, el administrador) o la cookie de sesión
    # (camino usuario). Las cabeceras de identidad las fija siempre nginx.
    # Host con puerto (\$http_host): el servicio comprueba el origen de los POST
    # (Sec-Fetch-Site, o el Origin contra Host o PULSE_URL_PUBLICA: protección
    # CSRF). Tiempo de espera amplio: guardar reinicia el exporter de Oracle y el
    # informe Statspack.
    location /config/ {
        if (\$pulse_camino = "ninguno") {
            return 302 /login;
        }

        add_header Set-Cookie \$set_auth_cookie;

        proxy_set_header X-WEBAUTH-USER \$pulse_webauth_user;
        proxy_set_header X-Pulse-Interno \$pulse_secreto_interno;
        proxy_set_header Host \$http_host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_read_timeout 120s;
        proxy_pass http://127.0.0.1:9180;
    }

    # Raíz (entrada habitual, también desde LIBRA con ?token=): igual que
    # location /, pero mientras Oracle esté sin configurar (bandera que mantienen
    # el entrypoint y el servicio pulse-config) lleva al wizard. La cookie va en
    # el propio 302 para que la entrada con token no pierda la sesión.
    # Mantener sincronizado con location /.
    location = / {
        if (\$pulse_camino = "ninguno") {
            return 302 /login;
        }

        # El camino de LIBRA (siempre administrador) va al wizard directamente.
        set \$wizard "\$pulse_camino";
        if (-f /run/pulse-config/wizard-pendiente) {
            set \$wizard "\${wizard}1";
        }
        if (\$wizard = "libra1") {
            add_header Set-Cookie \$set_auth_cookie always;
            return 302 /config/oracle/;
        }
        # Quien entra por /login va al wizard solo si es Admin (#67): se lo
        # pregunta /_wizard_admin, que sin la bandera responde sin consultar a
        # nadie. A un Viewer, o si la consulta falla, se le deja seguir.
        auth_request /_wizard_admin;
        error_page 403 = @wizard_oracle;

        add_header Set-Cookie \$set_auth_cookie;

        proxy_set_header X-WEBAUTH-USER \$pulse_webauth_user;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_http_version 1.1;

        proxy_pass http://127.0.0.1:3000;
    }

    # ¿Llevar al wizard a quien entra por /login? Con la bandera y el camino
    # usuario pregunta a pulse-config, que comprueba el rol con Grafana usando
    # la cookie de sesión: 403 = Admin, al wizard; 204 = sigue a Grafana. Si
    # pulse-config falla o no contesta a tiempo, 204 (se sigue como siempre).
    location = /_wizard_admin {
        internal;
        set \$wizard_admin "\$pulse_camino";
        if (-f /run/pulse-config/wizard-pendiente) {
            set \$wizard_admin "\${wizard_admin}1";
        }
        if (\$wizard_admin != "usuario1") {
            return 204;
        }
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        proxy_set_header X-WEBAUTH-USER "";
        proxy_set_header X-Pulse-Interno \$pulse_secreto_interno;
        proxy_set_header Host \$host;
        proxy_connect_timeout 2s;
        proxy_read_timeout 12s;
        proxy_intercept_errors on;
        error_page 400 401 404 500 502 503 504 = @wizard_admin_sigue;
        proxy_pass http://127.0.0.1:9180;
    }

    location @wizard_admin_sigue {
        return 204;
    }

    location @wizard_oracle {
        return 302 /config/oracle/;
    }

    # Mantener sincronizado con location = /.
    location / {
        if (\$pulse_camino = "ninguno") {
            return 302 /login;
        }

        add_header Set-Cookie \$set_auth_cookie;

        proxy_set_header X-WEBAUTH-USER \$pulse_webauth_user;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_http_version 1.1;

        proxy_pass http://127.0.0.1:3000;
    }
}
EOF

# ── Deshabilitar el site default de nginx ─────────────────────────────────────
rm -f /etc/nginx/sites-enabled/default

# ── Exporter de Oracle: solo si hay BD configuradas ──────────────────────────
# Las BD se configuran desde el wizard (/config/oracle/, servicio pulse-config),
# que guarda /data/oracle-exporter/oracle-databases.yaml (solo la sección
# databases, con las claves opcionales cdb, tipo y codigo_instalacion_erp).
# generar_config_oracle.py le añade la parte fija de Pulse y genera en /run la
# config del exporter y conexiones.json para el informe Statspack (los dos con
# contraseñas, permisos 600), el catálogo de métricas repartido por CDB y la
# lista de alert.log que lee Alloy. Mientras
# el fichero no exista o tenga CAMBIAR fuera de comentarios, el exporter no
# arranca y Alloy no intenta leerlo (listas de destinos vacías).
ORA_DBS=/data/oracle-exporter/oracle-databases.yaml
# Ubicación anterior (archivo de GALUPDATE): solo para migrarla una vez.
ORA_DBS_ANTIGUO=/etc/oracle-exporter/oracle-databases.yaml
ORA_CFG=/run/oracle-exporter/config.yaml
ORA_TARGETS=/etc/alloy/oracle-targets.json
ORA_ALERT_TARGETS=/etc/alloy/oracle-alert-targets.json
ORA_SQLTEXT_TARGETS=/etc/alloy/oracle-sqltext-targets.json
# Función opcional: ningún fallo de este bloque puede impedir que arranque el
# resto de Pulse (el script corre con set -e). Ante cualquier problema, Oracle
# queda desactivado. El fichero con contraseñas se crea ya con permisos 600.
# /data/oracle-exporter ya no es un enlace (se comprueba al crear /data).
mkdir -p /run/oracle-exporter
chown -h telemetry:telemetry /run/oracle-exporter
rm -f "$ORA_CFG" /run/oracle-exporter/oracle-metrics.toml /run/oracle-exporter/conexiones.json
# Si el fichero de datos es un enlace simbólico, root no debe migrar a través
# de él ni cambiar el propietario de su destino. Se quita y Oracle queda sin
# configurar.
if [ -L "$ORA_DBS" ]; then
    echo "[entrypoint] AVISO: $ORA_DBS era un enlace simbólico; se ha quitado."
    rm -f "$ORA_DBS"
fi
# Migración: una instalación que conserve el archivo de GALUPDATE ya rellenado
# (sin CAMBIAR) y sin configuración en /data la copia una sola vez a /data.
# Con .wizard-omitido no se migra: el usuario quitó todas las BD (o eligió
# "Ahora no") y no deben reaparecer desde el archivo antiguo.
# La copia la hace root (el archivo de GALUPDATE puede no ser de telemetry),
# pero /etc/oracle-exporter es de telemetry: se rechaza un origen que sea un
# enlace, que no sea un fichero normal o que tenga más de un nombre (enlace
# duro). Si no, root copiaría a /data, legible por telemetry, un fichero de root.
if { [ -e "$ORA_DBS_ANTIGUO" ] || [ -L "$ORA_DBS_ANTIGUO" ]; } && [ ! -e "$ORA_DBS" ] && [ ! -e /data/oracle-exporter/.wizard-omitido ]; then
    if [ -L "$ORA_DBS_ANTIGUO" ] || [ ! -f "$ORA_DBS_ANTIGUO" ] || [ "$(stat -c %h "$ORA_DBS_ANTIGUO")" != 1 ]; then
        echo "[entrypoint] AVISO: $ORA_DBS_ANTIGUO es un enlace o no es un fichero normal; no se migra."
    elif ! sed 's/#.*//' "$ORA_DBS_ANTIGUO" | grep -q 'CAMBIAR'; then
        if install -m 600 -o telemetry -g telemetry "$ORA_DBS_ANTIGUO" "$ORA_DBS"; then
            echo "[entrypoint] Configuración Oracle migrada a $ORA_DBS"
        else
            echo "[entrypoint] AVISO: no se pudo migrar $ORA_DBS_ANTIGUO a $ORA_DBS."
        fi
    fi
fi
# Contiene contraseñas: solo para telemetry (el exporter corre con ese usuario).
if [ -f "$ORA_DBS" ]; then
    chown -h telemetry:telemetry "$ORA_DBS" && como_telemetry chmod 600 "$ORA_DBS" || true
fi
# Los targets de Alloy (/etc/alloy es de telemetry) los escribe telemetry.
# Con || en cada escritura: con set -e, un /etc/alloy sin escritura (montado
# desde el host o sin permisos) no debe impedir que arranque el resto de Pulse.
rm -f "$ORA_TARGETS" "$ORA_ALERT_TARGETS" "$ORA_SQLTEXT_TARGETS" || true
echo '[]' | escribir_como_telemetry "$ORA_TARGETS" \
    || echo "[entrypoint] AVISO: no se pudo escribir $ORA_TARGETS; Oracle queda sin targets." >&2
echo '[]' | escribir_como_telemetry "$ORA_ALERT_TARGETS" \
    || echo "[entrypoint] AVISO: no se pudo escribir $ORA_ALERT_TARGETS; Oracle queda sin targets." >&2
echo '[]' | escribir_como_telemetry "$ORA_SQLTEXT_TARGETS" \
    || echo "[entrypoint] AVISO: no se pudo escribir $ORA_SQLTEXT_TARGETS; Oracle queda sin targets." >&2
if [ -d "$ORA_DBS" ]; then
    echo "[entrypoint] AVISO: $ORA_DBS es un directorio (¿montaje de un fichero inexistente?). Oracle desactivado."
elif [ -f "$ORA_DBS" ] && [ -s "$ORA_DBS" ] && ! sed 's/#.*//' "$ORA_DBS" | grep -q 'CAMBIAR'; then
    # El generador corre como telemetry: solo lee y escribe ficheros suyos.
    if como_telemetry python3 /opt/oracle-exporter/generar_config_oracle.py "$ORA_DBS" \
            /opt/oracle-exporter/oracle-exporter-base.yaml \
            /opt/oracle-exporter/oracle-metrics.toml \
            /run/oracle-exporter "$ORA_ALERT_TARGETS" "$ORA_SQLTEXT_TARGETS"; then
        echo '[{"targets": ["127.0.0.1:9161"]}]' | escribir_como_telemetry "$ORA_TARGETS" \
            || echo "[entrypoint] AVISO: no se pudo escribir $ORA_TARGETS; Alloy no leerá el exporter." >&2
        echo "[entrypoint] Exporter de Oracle activado ($ORA_DBS)."
    else
        rm -f "$ORA_CFG" /run/oracle-exporter/oracle-metrics.toml /run/oracle-exporter/conexiones.json
        echo '[]' | escribir_como_telemetry "$ORA_ALERT_TARGETS" \
            || echo "[entrypoint] AVISO: no se pudo escribir $ORA_ALERT_TARGETS." >&2
        echo '[]' | escribir_como_telemetry "$ORA_SQLTEXT_TARGETS" \
            || echo "[entrypoint] AVISO: no se pudo escribir $ORA_SQLTEXT_TARGETS." >&2
        echo "[entrypoint] AVISO: no se pudo generar la configuración de Oracle (ver mensajes [oracle] anteriores). Oracle desactivado."
    fi
else
    echo "[entrypoint] Exporter de Oracle desactivado: sin $ORA_DBS o con valores CAMBIAR."
fi
chown -R telemetry:telemetry /run/oracle-exporter /data/oracle-exporter "$ORA_TARGETS" "$ORA_ALERT_TARGETS" "$ORA_SQLTEXT_TARGETS" || true

# ── Sondas de disponibilidad ─────────────────────────────────────────────────
# Destinos de la instalación: PULSE_SONDAS (parámetro de GAL_TELEMETRY en
# GALUPDATE, sondas separadas por ;) y /data/sondas/sondas.conf (una por
# línea). generar_sondas.py valida cada una, avisa en el log de las que no
# valen y escribe para Alloy los módulos del blackbox exporter y la lista de
# destinos. Sin destinos, lista vacía: Alloy no sondea nada. Corre como
# telemetry (/etc/alloy y /data son suyos). Opcional: ningún fallo aquí impide
# arrancar Pulse; ante un error, sondas desactivadas.
SONDAS_MODULOS=/etc/alloy/sondas-blackbox.yml
SONDAS_DESTINOS=/etc/alloy/sondas-targets.json
como_telemetry mkdir -p /data/sondas || true
rm -f "$SONDAS_MODULOS" "$SONDAS_DESTINOS" "$SONDAS_MODULOS.tmp" "$SONDAS_DESTINOS.tmp" || true
if ! como_telemetry python3 /opt/pulse-sondas/generar_sondas.py /data/sondas/sondas.conf \
        "$SONDAS_MODULOS" "$SONDAS_DESTINOS"; then
    echo "[entrypoint] AVISO: no se pudo generar la configuración de las sondas. Sondas desactivadas." >&2
    echo '{"modules": {"pulse_reserva": {"prober": "tcp", "timeout": "5s"}}}' \
        | escribir_como_telemetry "$SONDAS_MODULOS" || true
    echo '[]' | escribir_como_telemetry "$SONDAS_DESTINOS" || true
fi

# ── Bandera del wizard de BD Oracle ──────────────────────────────────────────
# Mientras no haya BD configuradas y no se haya pulsado "Ahora no", nginx lleva
# la raíz a /config/oracle/. El servicio pulse-config la mantiene después.
# Ante cualquier error, sin bandera: el wizard nunca bloquea el acceso.
mkdir -p /run/pulse-config && chmod 755 /run/pulse-config || true
if python3 -c 'import sys; sys.path.insert(0, "/opt/oracle-exporter"); from aplicar_config import Rutas, wizard_pendiente; sys.exit(0 if wizard_pendiente(Rutas()) else 1)'; then
    touch /run/pulse-config/wizard-pendiente || true
    echo "[entrypoint] Oracle sin configurar: la raíz lleva al wizard (/config/oracle/)."
else
    rm -f /run/pulse-config/wizard-pendiente || true
fi

# ── Página de inicio: Inicio (pulse-inicio) ──────────────────────────────────
# Las versiones anteriores ponían oracle-resumen o galileo-overview como página
# de inicio de la organización (el wizard, en homeDashboardUID). Con Grafana ya
# levantado se pasa a pulse-inicio una sola vez, con la misma función que el
# wizard (aplicar_config.Sistema.dashboard_inicio, marca en
# /data/grafana/.inicio-pulse-migrado); después solo se rellena la preferencia
# vacía y una elegida por alguien se respeta. Por el auth proxy a través de la
# entrada interna de nginx (127.0.0.1:3001), que arranca después de Grafana. En
# segundo plano y sin hacer fallar el arranque.
(
  set +e
  intentos=0
  # curl sin -f: un 403 de la entrada interna ya dice que nginx escucha
  until curl -sf -o /dev/null --max-time 5 http://127.0.0.1:3000/api/health \
      && curl -s -o /dev/null --max-time 5 http://127.0.0.1:3001/; do
    intentos=$((intentos + 1))
    [ "$intentos" -ge 120 ] && break
    sleep 5
  done
  motivo=""
  for _ in 1 2 3 4 5; do
    if motivo="$(python3 -c 'import sys; sys.path.insert(0, "/opt/oracle-exporter"); from aplicar_config import Sistema; Sistema().dashboard_inicio()' 2>&1)"; then
      echo "[entrypoint] Página de inicio comprobada: Inicio (pulse-inicio) salvo preferencia propia."
      exit 0
    fi
    sleep 10
  done
  # Última línea del error de python (la excepción), sin la traza entera
  echo "[entrypoint] AVISO: no se pudo comprobar la página de inicio de Grafana: $(printf '%s\n' "$motivo" | tail -n 1)" >&2
) &

# ── Recargar el provisioning y revocar las sesiones del admin ────────────────
# Una vez por arranque, cuando Grafana ya responde. Por el auth proxy a través
# de la entrada interna de nginx (127.0.0.1:3001), como el admin y sin su
# contraseña: por Basic fallarían con el admin bloqueado por contraseñas malas
# en /login o con su contraseña cambiada en Grafana (issue #64).
# - Recarga del provisioning de dashboards: los cambios de los JSON se ven sin
#   esperar al sondeo de Grafana.
# - Revocación: el camino de LIBRA usa el auth proxy sin login token y no deja
#   sesión de Grafana. Una sesión del admin guardada en grafana.db (versiones
#   anteriores con enable_login_token, o un /login del admin) abriría el camino
#   "usuario" como admin, así que se revocan todas al arrancar.
# En segundo plano; nunca hace fallar el arranque.
(
  set +e
  grafana_admin() { # curl como el admin por el auth proxy: grafana_admin <args de curl...> <ruta>
    curl -sf --max-time 30 -H "X-Pulse-Interno: ${PULSE_SECRETO_INTERNO}" \
      -H "X-WEBAUTH-USER: ${GRAFANA_ADMIN_USER}" "$@"
  }
  # reintentar <comando...>: hasta 10 intentos, cada 5 s. Con /api/health ya en 200,
  # Grafana aún puede fallar unos minutos por SQLITE_BUSY en una máquina cargada.
  reintentar() {
    n=1
    until "$@"; do
      [ "$n" -ge 10 ] && return 1
      n=$((n + 1))
      sleep 5
    done
  }
  intentos=0
  # El primer arranque (migraciones de grafana.db) puede tardar más de 10 minutos
  # en una máquina cargada: se espera hasta unos 30.
  # curl sin -f: un 403 de la entrada interna ya dice que nginx escucha
  until curl -sf -o /dev/null --max-time 5 http://127.0.0.1:3000/api/health \
      && curl -s -o /dev/null --max-time 5 http://127.0.0.1:3001/; do
    intentos=$((intentos + 1))
    [ "$intentos" -ge 360 ] && break
    sleep 5
  done
  if reintentar grafana_admin -o /dev/null -X POST \
      http://127.0.0.1:3001/api/admin/provisioning/dashboards/reload; then
    echo "[entrypoint] Provisioning de dashboards recargado."
  else
    echo "[entrypoint] AVISO: no se pudo recargar el provisioning de dashboards." >&2
  fi
  # POST /api/admin/users/<id>/logout no sirve: Grafana responde "You cannot
  # logout yourself" cuando el admin se revoca a sí mismo. Se revoca cada sesión.
  ADMIN_URL="http://127.0.0.1:3001/api/admin/users"
  ADMIN_ID="$(reintentar grafana_admin --get --data-urlencode "loginOrEmail=${GRAFANA_ADMIN_USER}" \
    http://127.0.0.1:3001/api/users/lookup | sed -n 's/^{"id":\([0-9]*\).*/\1/p')"
  if [ -n "$ADMIN_ID" ] && SESIONES="$(reintentar grafana_admin "${ADMIN_URL}/${ADMIN_ID}/auth-tokens")"; then
    revocadas=0
    for t in $(printf '%s' "$SESIONES" | grep -o '"id":[0-9]*' | sed 's/"id"://'); do
      reintentar grafana_admin -o /dev/null -X POST -H 'Content-Type: application/json' \
        -d "{\"authTokenId\":${t}}" "${ADMIN_URL}/${ADMIN_ID}/revoke-auth-token" \
        && revocadas=$((revocadas + 1))
    done
    echo "[entrypoint] Sesiones de ${GRAFANA_ADMIN_USER} revocadas: ${revocadas}."
  else
    echo "[entrypoint] AVISO: no se pudieron revocar las sesiones de ${GRAFANA_ADMIN_USER}." >&2
  fi
) &

# ── Secretos por programa ────────────────────────────────────────────────────
# Lo que se exporta aquí lo heredan supervisord y todos sus programas (Loki,
# Tempo, Prometheus, Alloy...). Los secretos salen del entorno antes del exec:
# - GRAFANA_ADMIN_PASSWORD y GRAFANA_HMAC_SECRET ya están en grafana.ini y en
#   auth_token.js; ningún programa los lee del entorno.
# - PULSE_SECRETO_INTERNO y PULSE_SECRETO_OAUTH quedan en /run/pulse-secretos
#   (700 root, ficheros 600 root) y pulse-con-secretos se los da solo a los
#   programas que los nombran en supervisord.conf.
# Los procesos en segundo plano de arriba ya se han lanzado con su copia.
SECRETOS=/run/pulse-secretos
rm -rf "$SECRETOS"
install -d -m 700 -o root -g root "$SECRETOS"
guardar_secreto() {
    install -m 600 -o root -g root /dev/null "$SECRETOS/$1"
    printf '%s' "$2" > "$SECRETOS/$1"
}
guardar_secreto PULSE_SECRETO_INTERNO "$PULSE_SECRETO_INTERNO"
if [ -n "${PULSE_SECRETO_OAUTH:-}" ]; then
    guardar_secreto PULSE_SECRETO_OAUTH "$PULSE_SECRETO_OAUTH"
fi
unset GRAFANA_ADMIN_PASSWORD GRAFANA_HMAC_SECRET PULSE_SECRETO_INTERNO PULSE_SECRETO_OAUTH

echo "[entrypoint] Configuración lista. Arrancando supervisord..."
exec /usr/bin/supervisord -c /etc/supervisor/conf.d/libra-pulse.conf