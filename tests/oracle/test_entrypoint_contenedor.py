# Tests que EJECUTAN entrypoint.sh como root en un contenedor Linux desechable
# (python:3.12-slim, --rm) con enlaces simbólicos plantados por telemetry.
# El entrypoint corre como root y toca directorios de telemetry: ninguna de esas
# operaciones debe escribir, copiar, cambiar permisos ni propietario a través de
# un enlace. Se saltan si no hay Docker o no está la imagen.
# Ejecutar desde la raíz del repo:  python -m pytest tests/oracle -q
import os
import shutil
import subprocess
import uuid

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
IMAGEN = "python:3.12-slim"


def _docker_disponible():
    if not shutil.which("docker"):
        return False
    try:
        r = subprocess.run(["docker", "image", "inspect", IMAGEN],
                           capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


# En la CI (PULSE_EXIGIR_DOCKER=1) no se pueden saltar: sin Docker o sin la
# imagen, la recogida de tests falla en lugar de dar un skip que pasa en verde.
if os.environ.get("PULSE_EXIGIR_DOCKER") == "1" and not _docker_disponible():
    raise RuntimeError(f"PULSE_EXIGIR_DOCKER=1 pero no hay Docker o falta la imagen {IMAGEN}")

pytestmark = pytest.mark.skipif(not _docker_disponible(),
                                reason=f"sin Docker o sin la imagen {IMAGEN}")

# Prepara un contenedor parecido a la imagen de Pulse: usuario telemetry,
# directorios con los propietarios del Dockerfile y binarios simulados
# (supervisord, curl y openssl). arrancar ejecuta el entrypoint real.
PREPARAR = r"""
set -e
useradd -r -s /bin/false telemetry
mkdir -p /data /opt/oracle-exporter /etc/nginx/conf.d /etc/alloy /etc/oracle-exporter \
    /apps/resources /etc/grafana/provisioning/dashboards /etc/supervisor/conf.d \
    /etc/loki /etc/prometheus /var/log/supervisor
cp /repo/configs/oracle/*.py /repo/configs/oracle/*.yaml /repo/configs/oracle/*.toml \
    /opt/oracle-exporter/
tr -d '\r' < /repo/entrypoint.sh > /entrypoint.sh
printf '#!/bin/sh\nexit 0\n' > /usr/bin/supervisord
printf '#!/bin/sh\nexit 7\n' > /usr/local/bin/curl
printf '#!/bin/sh\nexec python3 -c "import secrets; print(secrets.token_hex(32))"\n' \
    > /usr/local/bin/openssl
chmod +x /usr/bin/supervisord /usr/local/bin/curl /usr/local/bin/openssl
chown -R telemetry:telemetry /data /etc/alloy /etc/loki /etc/prometheus \
    /etc/oracle-exporter /apps/resources /var/log/supervisor
como_t() { setpriv --reuid=telemetry --regid=telemetry --init-groups -- "$@"; }
# timeout: un arranque colgado (p. ej. leyendo un FIFO) también es un fallo
arrancar() {
    timeout 120 env GRAFANA_ADMIN_USER=admin GRAFANA_ADMIN_PASSWORD=secreta GRAFANA_HMAC_SECRET=h \
        PULSE_URL_PUBLICA=http://pulse.test sh /entrypoint.sh > /tmp/ep.log 2>&1 \
        || { echo "FALLO DEL ENTRYPOINT"; cat /tmp/ep.log; exit 1; }
}
fallo() { echo "FALLO: $*"; cat /tmp/ep.log; exit 1; }
# Fichero de root que nada debe tocar: contenido, permisos y propietario
victima() { printf 'ORIGINAL de root\n' > "$1"; chmod 644 "$1"; }
intacta() {
    [ "$(cat "$1")" = "ORIGINAL de root" ] || fallo "$1 cambió de contenido"
    [ "$(stat -c '%U:%G %a' "$1")" = "root:root 644" ] \
        || fallo "$1 cambió: $(stat -c '%U:%G %a' "$1")"
}
"""


def ejecutar(escenario):
    nombre = "pulse-entrypoint-test-" + uuid.uuid4().hex[:8]
    r = subprocess.run(
        ["docker", "run", "--rm", "--name", nombre, "--network", "none",
         "-v", f"{RAIZ}:/repo:ro", IMAGEN, "sh", "-c", PREPARAR + escenario + "\necho TODO_OK\n"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    salida = r.stdout + r.stderr
    assert r.returncode == 0 and "TODO_OK" in r.stdout, salida


def test_migracion_no_copia_el_destino_de_un_enlace():
    # Punto 1 de la revisión: enlace en el ORIGEN de la migración hacia un
    # fichero de root. No debe acabar copiado y legible por telemetry.
    ejecutar(r"""
printf 'databases:\n  secreto_de_root: x\n' > /root/secreto
chmod 600 /root/secreto
como_t ln -s /root/secreto /etc/oracle-exporter/oracle-databases.yaml
arrancar
if [ -e /data/oracle-exporter/oracle-databases.yaml ] \
        && grep -q secreto_de_root /data/oracle-exporter/oracle-databases.yaml; then
    fallo "la migración copió el destino del enlace"
fi
grep -q 'enlace' /tmp/ep.log || fallo "no avisa del enlace"
""")


def test_migracion_de_un_fichero_normal_sigue_funcionando():
    ejecutar(r"""
como_t sh -c 'printf "databases:\n  bd1:\n    url: h:1521/S\n" > /etc/oracle-exporter/oracle-databases.yaml'
arrancar
D=/data/oracle-exporter/oracle-databases.yaml
[ -f "$D" ] || fallo "no se migró"
cmp -s "$D" /etc/oracle-exporter/oracle-databases.yaml || fallo "contenido distinto"
[ "$(stat -c '%U %a' "$D")" = "telemetry 600" ] || fallo "permisos $(stat -c '%U %a' "$D")"
""")


def test_rearranque_no_escribe_a_traves_de_enlaces_de_telemetry():
    # Punto 2: tras un primer arranque, telemetry planta enlaces en todo lo que
    # puede; el segundo arranque (root) no debe tocar los ficheros de root.
    ejecutar(r"""
arrancar
for v in ini njs check nginx secreto targets alert dbs; do victima /root/v_$v; done
mkdir -p /root/vdir /root/vloki
chmod 755 /root/vdir /root/vloki
# lo que telemetry consiga plantar (si el directorio no es suyo, falla y vale)
como_t sh -c 'rm -f /etc/grafana/grafana.ini; ln -s /root/v_ini /etc/grafana/grafana.ini' || true
como_t sh -c 'rm -f /etc/nginx/njs/auth_token.js; ln -s /root/v_njs /etc/nginx/njs/auth_token.js' || true
como_t sh -c 'rm -f /etc/nginx/njs/check.js; ln -s /root/v_check /etc/nginx/njs/check.js' || true
como_t sh -c 'rm -f /etc/nginx/conf.d/grafana.conf; ln -s /root/v_nginx /etc/nginx/conf.d/grafana.conf' || true
como_t sh -c 'echo inyectado >> /etc/nginx/conf.d/grafana.conf' 2>/dev/null || true
como_t sh -c 'rm -f /data/pulse-oauth/secreto; ln -s /root/v_secreto /data/pulse-oauth/secreto'
como_t sh -c 'rm -f /etc/alloy/oracle-targets.json; ln -s /root/v_targets /etc/alloy/oracle-targets.json'
como_t sh -c 'rm -f /etc/alloy/oracle-alert-targets.json; ln -s /root/v_alert /etc/alloy/oracle-alert-targets.json'
como_t sh -c 'rm -rf /data/loki; ln -s /root/vloki /data/loki'
arrancar
for v in ini njs check nginx secreto targets alert; do intacta /root/v_$v; done
[ ! -e /root/vloki/chunks ] || fallo "mkdir como root a través de /data/loki"
# grafana.ini: de root, legible por telemetry (Grafana) y por nadie más
[ "$(stat -c '%U:%G %a' /etc/grafana/grafana.ini)" = "root:telemetry 640" ] \
    || fallo "grafana.ini $(stat -c '%U:%G %a' /etc/grafana/grafana.ini)"
como_t grep -q admin_password /etc/grafana/grafana.ini || fallo "Grafana no puede leer grafana.ini"
[ "$(stat -c %U /etc/grafana)" = root ] || fallo "/etc/grafana no es de root"
for f in /etc/nginx/conf.d/grafana.conf /etc/nginx/njs/auth_token.js /etc/nginx/njs/check.js; do
    [ ! -L "$f" ] && [ "$(stat -c %U "$f")" = root ] || fallo "$f no es de root"
    ! grep -q inyectado "$f" || fallo "$f conserva lo que escribió telemetry"
done
# con secretos (GRAFANA_HMAC_SECRET, PULSE_SECRETO_INTERNO): solo root
for f in /etc/nginx/conf.d/grafana.conf /etc/nginx/njs/auth_token.js; do
    [ "$(stat -c '%U:%G %a' "$f")" = "root:root 600" ] || fallo "$f $(stat -c '%U:%G %a' "$f")"
    ! como_t cat "$f" >/dev/null 2>&1 || fallo "telemetry puede leer $f"
done
# el secreto OAuth se regenera como telemetry y solo lo lee telemetry
S=/data/pulse-oauth/secreto
[ ! -L "$S" ] && [ "$(stat -c '%U %a' "$S")" = "telemetry 600" ] || fallo "secreto $(stat -c '%U %a' "$S")"
""")


def test_directorio_oauth_cambiado_por_un_enlace():
    ejecutar(r"""
arrancar
mkdir -p /root/vdir
victima /root/vdir/secreto
chmod 755 /root/vdir
como_t sh -c 'rm -rf /data/pulse-oauth; ln -s /root/vdir /data/pulse-oauth'
arrancar
intacta /root/vdir/secreto
[ "$(stat -c '%U %a' /root/vdir)" = "root 755" ] || fallo "vdir $(stat -c '%U %a' /root/vdir)"
""")


def test_directorio_de_oracle_cambiado_por_un_enlace():
    # Punto 3 en el entrypoint: /data/oracle-exporter cambiado por un enlace a un
    # directorio de root con un oracle-databases.yaml de root.
    ejecutar(r"""
arrancar
mkdir -p /root/vora
printf 'databases:\n  secreto_de_root:\n    url: h:1/S\n    username: u\n    password: p\n' \
    > /root/vora/oracle-databases.yaml
chmod 600 /root/vora/oracle-databases.yaml
como_t sh -c 'rm -rf /data/oracle-exporter; ln -s /root/vora /data/oracle-exporter'
arrancar
[ "$(stat -c '%U %a' /root/vora/oracle-databases.yaml)" = "root 600" ] \
    || fallo "cambió el propietario: $(stat -c '%U %a' /root/vora/oracle-databases.yaml)"
! grep -rqs secreto_de_root /run/oracle-exporter /etc/alloy || fallo "root leyó el fichero del enlace"
[ -d /data/oracle-exporter ] && [ ! -L /data/oracle-exporter ] || fallo "no se recreó el directorio"
""")


def test_logs_de_supervisord_no_siguen_enlaces():
    # supervisord corre como root y escribe sus logs en /var/log/supervisor: el
    # directorio debe ser de root y sin enlaces que quedaran de antes.
    ejecutar(r"""
victima /root/v_log
como_t ln -s /root/v_log /var/log/supervisor/loki.log
arrancar
intacta /root/v_log
[ ! -e /var/log/supervisor/loki.log ] || fallo "queda el enlace en /var/log/supervisor"
[ "$(stat -c '%U %a' /var/log/supervisor)" = "root 755" ] || fallo "/var/log/supervisor $(stat -c '%U %a' /var/log/supervisor)"
[ "$(stat -c %U /var/log/grafana)" = telemetry ] || fallo "/var/log/grafana no es de telemetry"
""")


def test_oracle_activado_con_el_generador_como_telemetry():
    ejecutar(r"""
python3 - <<'PY'
import sys
sys.path.insert(0, "/opt/oracle-exporter")
from config_bd import escribir_yaml
props = {"username": "PULSE_MON", "password": "secreto", "url": "h:1521/S"}
open("/tmp/dbs.yaml", "w").write(escribir_yaml([{"nombre": "libra", "props": props}]))
PY
como_t sh -c 'mkdir -p /data/oracle-exporter && cat /tmp/dbs.yaml > /data/oracle-exporter/oracle-databases.yaml'
arrancar
grep -q 'Exporter de Oracle activado' /tmp/ep.log || fallo "Oracle no se activa"
grep -q 9161 /etc/alloy/oracle-targets.json || fallo "targets sin el exporter"
C=/run/oracle-exporter/config.yaml
[ "$(stat -c '%U %a' "$C")" = "telemetry 600" ] || fallo "config.yaml $(stat -c '%U %a' "$C")"
grep -q "dashboards-inicio/pulse-inicio.json" /etc/grafana/grafana.ini \
    && ! grep -q oracle-resumen /etc/grafana/grafana.ini || fallo "con Oracle, la página de inicio no es pulse-inicio"
[ "$(stat -c '%U:%G %a' /etc/grafana/grafana.ini)" = "root:telemetry 640" ] \
    || fallo "grafana.ini $(stat -c '%U:%G %a' /etc/grafana/grafana.ini)"
""")


def test_migracion_rechaza_un_enlace_duro_y_lo_que_no_es_un_fichero():
    ejecutar(r"""
como_t sh -c 'printf "databases:\n  bd1:\n    url: h:1/S\n" > /etc/oracle-exporter/oracle-databases.yaml'
como_t ln /etc/oracle-exporter/oracle-databases.yaml /etc/oracle-exporter/otro-nombre
arrancar
[ ! -e /data/oracle-exporter/oracle-databases.yaml ] || fallo "migró un fichero con dos nombres"
grep -q 'no se migra' /tmp/ep.log || fallo "no avisa del enlace duro"
rm -f /etc/oracle-exporter/oracle-databases.yaml /etc/oracle-exporter/otro-nombre
como_t mkfifo /etc/oracle-exporter/oracle-databases.yaml
arrancar
[ ! -e /data/oracle-exporter/oracle-databases.yaml ] || fallo "migró un FIFO"
grep -q 'no se migra' /tmp/ep.log || fallo "no avisa del FIFO"
""")


def test_un_fifo_en_el_fichero_de_datos_no_cuelga_el_arranque():
    ejecutar(r"""
como_t mkdir -p /data/oracle-exporter
como_t mkfifo /data/oracle-exporter/oracle-databases.yaml
arrancar
grep -q 'Arrancando supervisord' /tmp/ep.log || fallo "el arranque no llegó al final"
""")


def test_el_bloque_de_oracle_no_aborta_el_arranque():
    # /etc/alloy sin escritura (telemetry le quita los permisos, o montado desde
    # el host): Oracle queda desactivado, pero Pulse arranca.
    ejecutar(r"""
como_t chmod 555 /etc/alloy
arrancar
grep -q 'Arrancando supervisord' /tmp/ep.log || fallo "el arranque no llegó al final"
grep -q 'AVISO: no se pudo escribir' /tmp/ep.log || fallo "no avisa de los targets"
""")


# GALUPDATE vuelve a copiar antes de cada arranque los «archivos» que se le
# subieron alguna vez: un dashboards.yaml de la 1.0.75, sin los providers nuevos.
_PROVIDERS = "/etc/grafana/provisioning/dashboards/dashboards.yaml"
_REFERENCIA = "mkdir -p /opt/pulse-grafana && tr -d '\\r' < /repo/configs/grafana/provisioning/dashboards/dashboards.yaml > /opt/pulse-grafana/dashboards.yaml\n"


def test_restaura_el_dashboards_yaml_antiguo_de_galupdate():
    ejecutar(_REFERENCIA + r"""
printf 'apiVersion: 1\nproviders:\n  - name: galileo\n    type: file\n    options:\n      path: /etc/grafana/provisioning/dashboards\n' > """ + _PROVIDERS + r"""
arrancar
cmp -s /opt/pulse-grafana/dashboards.yaml """ + _PROVIDERS + r""" || fallo "no restaura dashboards.yaml"
grep -q 'name: oracle' """ + _PROVIDERS + r""" || fallo "sin el provider oracle"
grep -q 'se restaura el de la imagen' /tmp/ep.log || fallo "no avisa de la restauración"
[ "$(stat -c '%U:%G %a' """ + _PROVIDERS + r""")" = "root:root 644" ] || fallo "permisos de dashboards.yaml"
""")


def test_dashboards_yaml_de_la_version_no_se_toca_ni_avisa():
    ejecutar(_REFERENCIA + "cp /opt/pulse-grafana/dashboards.yaml " + _PROVIDERS + r"""
arrancar
cmp -s /opt/pulse-grafana/dashboards.yaml """ + _PROVIDERS + r""" || fallo "cambió dashboards.yaml"
! grep -q 'dashboards.yaml' /tmp/ep.log || fallo "avisa sin motivo"
""")


def test_sin_dashboards_yaml_lo_crea_y_sin_referencia_no_falla():
    ejecutar(_REFERENCIA + r"""
arrancar
cmp -s /opt/pulse-grafana/dashboards.yaml """ + _PROVIDERS + r""" || fallo "no crea dashboards.yaml"
rm -rf /opt/pulse-grafana
arrancar
grep -q 'Arrancando supervisord' /tmp/ep.log || fallo "el arranque no llegó al final"
""")



def test_quita_las_copias_descargadas_de_los_plugins_de_la_imagen():
    # Grafana 13.2 bajaba prometheus, loki, tempo... a /data/grafana/plugins:
    # esas copias se quitan para usar las de la imagen; los demás plugins quedan.
    ejecutar(r"""
mkdir -p /usr/share/grafana/data/plugins-bundled/prometheus /usr/share/grafana/data/plugins-bundled/loki
como_t mkdir -p /data/grafana/plugins/prometheus /data/grafana/plugins/otro-plugin
como_t touch /data/grafana/plugins/prometheus/plugin.json
arrancar
[ ! -e /data/grafana/plugins/prometheus ] || fallo "no quita la copia descargada de prometheus"
[ -d /data/grafana/plugins/otro-plugin ] || fallo "quitó un plugin que no es de la imagen"
grep -q 'Plugin prometheus descargado' /tmp/ep.log || fallo "no avisa"
! grep -q 'Plugin loki' /tmp/ep.log || fallo "avisa de un plugin que no estaba"
grep -q '^preinstall_disabled = true$' /etc/grafana/grafana.ini || fallo "grafana.ini sin preinstall_disabled"
""")


def test_limpieza_de_plugins_no_sigue_enlaces():
    # telemetry no puede usar la limpieza (que corre en el entrypoint de root)
    # para borrar fuera de /data/grafana/plugins
    ejecutar(r"""
mkdir -p /usr/share/grafana/data/plugins-bundled/prometheus /root/victima
touch /root/victima/fichero
como_t mkdir -p /data/grafana/plugins
como_t ln -s /root/victima /data/grafana/plugins/prometheus
arrancar
[ -f /root/victima/fichero ] || fallo "borró a través del enlace"
[ ! -L /data/grafana/plugins/prometheus ] || fallo "no quita el enlace"
""")


def test_supervisord_no_hereda_secretos_y_cada_programa_solo_los_suyos():
    # Hallazgo 3 de la revisión de seguridad: supervisord (y con él Loki, Tempo,
    # Prometheus y Alloy) arranca sin GRAFANA_ADMIN_PASSWORD, GRAFANA_HMAC_SECRET,
    # PULSE_SECRETO_INTERNO ni PULSE_SECRETO_OAUTH. pulse-con-secretos da a cada
    # programa solo los que nombra, desde /run/pulse-secretos (700/600 root).
    ejecutar(r"""
printf '#!/bin/sh\nenv > /tmp/env_supervisord\nexit 0\n' > /usr/bin/supervisord
tr -d '\r' < /repo/configs/supervisor/con-secretos.sh > /usr/local/bin/pulse-con-secretos
chmod 755 /usr/local/bin/pulse-con-secretos
timeout 120 env GRAFANA_ADMIN_USER=admin GRAFANA_ADMIN_PASSWORD=secreta GRAFANA_HMAC_SECRET=h \
    PULSE_URL_PUBLICA=http://pulse.test PULSE_SECRETO_OAUTH=oauth-de-mas-de-16-bytes \
    sh /entrypoint.sh > /tmp/ep.log 2>&1 || fallo "entrypoint"
[ -s /tmp/env_supervisord ] || fallo "no se llegó a supervisord"
for s in GRAFANA_ADMIN_PASSWORD GRAFANA_HMAC_SECRET PULSE_SECRETO_INTERNO PULSE_SECRETO_OAUTH; do
    grep -q "^$s=" /tmp/env_supervisord && fallo "$s en el entorno de supervisord"
done
grep -q '^GRAFANA_ADMIN_USER=admin$' /tmp/env_supervisord || fallo "falta GRAFANA_ADMIN_USER"
[ "$(stat -c '%U:%G %a' /run/pulse-secretos)" = "root:root 700" ] || fallo "permisos del directorio"
for s in PULSE_SECRETO_INTERNO PULSE_SECRETO_OAUTH; do
    [ "$(stat -c '%U:%G %a' /run/pulse-secretos/$s)" = "root:root 600" ] || fallo "permisos de $s"
done
[ "$(cat /run/pulse-secretos/PULSE_SECRETO_OAUTH)" = oauth-de-mas-de-16-bytes ] || fallo "valor OAuth"
[ "$(wc -c < /run/pulse-secretos/PULSE_SECRETO_INTERNO)" = 64 ] || fallo "secreto interno"
# Como lo lanzaría Supervisor: root, y el programa corre como telemetry
env -i PATH="$PATH" /usr/local/bin/pulse-con-secretos telemetry PULSE_SECRETO_INTERNO \
    sh -c 'id -un; env' > /tmp/env_prog
[ "$(head -n 1 /tmp/env_prog)" = telemetry ] || fallo "no baja a telemetry"
grep -q "^PULSE_SECRETO_INTERNO=$(cat /run/pulse-secretos/PULSE_SECRETO_INTERNO)$" /tmp/env_prog \
    || fallo "no recibe su secreto"
grep -q '^PULSE_SECRETO_OAUTH=' /tmp/env_prog && fallo "recibe un secreto que no pide"
# telemetry no puede leer los ficheros por su cuenta
como_t cat /run/pulse-secretos/PULSE_SECRETO_INTERNO 2>/dev/null && fallo "telemetry lee el secreto"
# Como root (pulse-config) y con un nombre no válido
[ "$(env -i PATH="$PATH" /usr/local/bin/pulse-con-secretos root PULSE_SECRETO_INTERNO id -un)" = root ] \
    || fallo "root"
env -i PATH="$PATH" /usr/local/bin/pulse-con-secretos root 'X;id' true 2>/dev/null \
    && fallo "admite un nombre de variable no válido"
true
""")


def test_estado_de_tokens_cambiado_por_un_enlace():
    # estado.db de pulse-oauth: el entrypoint le pone 600 como telemetry y nunca a través de un enlace
    ejecutar(r"""
arrancar
victima /root/v_estado
como_t sh -c 'rm -f /data/pulse-oauth/estado.db; ln -s /root/v_estado /data/pulse-oauth/estado.db'
arrancar
intacta /root/v_estado
""")


def test_estado_de_tokens_queda_en_600():
    ejecutar(r"""
arrancar
como_t sh -c 'touch /data/pulse-oauth/estado.db; chmod 644 /data/pulse-oauth/estado.db'
arrancar
[ "$(stat -c '%U %a' /data/pulse-oauth/estado.db)" = "telemetry 600" ] \
    || fallo "estado.db $(stat -c '%U %a' /data/pulse-oauth/estado.db)"
""")


def test_directorio_oauth_tambien_con_secreto_propio():
    # Con PULSE_SECRETO_OAUTH no se genera secreto, pero el directorio del estado sí se prepara
    ejecutar(r"""
export PULSE_SECRETO_OAUTH=secreto-de-mas-de-16-bytes
arrancar
[ "$(stat -c '%U %a' /data/pulse-oauth)" = "telemetry 700" ] || fallo "dir $(stat -c '%U %a' /data/pulse-oauth)"
[ ! -e /data/pulse-oauth/secreto ] || fallo "generó el secreto aunque venía en el entorno"
""")


def test_sesion_de_libra_por_defecto_y_valores_no_validos():
    ejecutar(r"""
arrancar
grep -q '^var INACTIVIDAD_MS = 3600 \* 1000;$' /etc/nginx/njs/auth_token.js || fallo "inactividad por defecto"
grep -q '^var MAXIMA_MS = 43200 \* 1000;$' /etc/nginx/njs/auth_token.js || fallo "máxima por defecto"
grep -q 'js_shared_dict_zone zone=pulse_sesiones:1m timeout=43200s evict;' /etc/nginx/conf.d/grafana.conf \
    || fallo "zona de sesiones"
export PULSE_SESION_INACTIVIDAD_MIN='5; rm -rf /' PULSE_SESION_MAXIMA_HORAS=0
arrancar
grep -q 'PULSE_SESION_INACTIVIDAD_MIN no válida' /tmp/ep.log || fallo "no avisa de la inactividad"
grep -q 'PULSE_SESION_MAXIMA_HORAS no válida' /tmp/ep.log || fallo "no avisa de la máxima"
grep -q '^var INACTIVIDAD_MS = 3600 \* 1000;$' /etc/nginx/njs/auth_token.js || fallo "inactividad tras valor malo"
export PULSE_SESION_INACTIVIDAD_MIN=600 PULSE_SESION_MAXIMA_HORAS=2
arrancar
# La inactividad nunca supera la máxima
grep -q '^var INACTIVIDAD_MS = 7200 \* 1000;$' /etc/nginx/njs/auth_token.js || fallo "inactividad > máxima"
grep -q '^var MAXIMA_MS = 7200 \* 1000;$' /etc/nginx/njs/auth_token.js || fallo "máxima de 2 h"
""")


def test_proxy_confiable_sin_oauth_solo_para_x_forwarded_proto():
    ejecutar(r"""
export PULSE_PROXY_CONFIABLE=10.0.0.0/8,192.168.1.5
# Sin PULSE_URL_PUBLICA: OAuth desactivado
timeout 120 env GRAFANA_ADMIN_USER=admin GRAFANA_ADMIN_PASSWORD=secreta GRAFANA_HMAC_SECRET=h \
    sh /entrypoint.sh > /tmp/ep.log 2>&1 || fallo "entrypoint"
C=/etc/nginx/conf.d/grafana.conf
grep -q '^    10.0.0.0/8 1;$' $C && grep -q '^    192.168.1.5 1;$' $C || fallo "geo sin las redes del proxy"
! grep -rq set_real_ip_from /etc/nginx/pulse $C || fallo "sin OAuth no se toca la IP real"
grep -q 'X-Forwarded-Proto para la cookie' /tmp/ep.log || fallo "no informa del proxy"
export PULSE_PROXY_CONFIABLE='10.0.0.0/8;evil'
timeout 120 env GRAFANA_ADMIN_USER=admin GRAFANA_ADMIN_PASSWORD=secreta GRAFANA_HMAC_SECRET=h \
    sh /entrypoint.sh > /tmp/ep.log 2>&1 || fallo "entrypoint"
grep -q 'PULSE_PROXY_CONFIABLE no válida' /tmp/ep.log || fallo "no avisa del proxy no válido"
! sed -n '/^geo /,/^}/p' $C | grep -q ' 1;$' || fallo "geo con un valor no válido"
""")


def test_revocacion_de_sesiones_reintenta_si_grafana_falla_al_arrancar():
    # Con /api/health ya en 200, Grafana aún puede fallar por SQLITE_BUSY en una
    # máquina cargada. El lookup del admin, la lista de sesiones y cada revocación
    # se reintentan (hasta 10 veces, cada 5 s) y las sesiones acaban revocadas.
    # El curl falso falla las primeras llamadas de cada paso.
    ejecutar(r"""
cat > /usr/local/bin/curl <<'FIN'
#!/bin/sh
url=""
for a in "$@"; do case "$a" in http*) url="$a" ;; esac; done
# falla_veces <paso> <n>: cierto (hay que fallar) en las n primeras llamadas del paso
falla_veces() {
    f="/tmp/cuenta_$1"; n=$(cat "$f" 2>/dev/null || echo 0); echo $((n + 1)) > "$f"
    [ "$n" -lt "$2" ]
}
case "$url" in
    */api/health|http://127.0.0.1:3001/) exit 0 ;;
    */api/admin/provisioning/dashboards/reload) falla_veces recarga 2 && exit 22; exit 0 ;;
    */api/users/lookup) falla_veces lookup 2 && exit 22; echo '{"id":1,"login":"admin"}' ;;
    */api/admin/users/1/auth-tokens) falla_veces sesiones 2 && exit 22; echo '[{"id":7},{"id":8}]' ;;
    */api/admin/users/1/revoke-auth-token)
        falla_veces revocar 3 && exit 22
        for a in "$@"; do case "$a" in *authTokenId*) echo "$a" >> /tmp/revocadas ;; esac; done ;;
    *) exit 7 ;;
esac
FIN
chmod +x /usr/local/bin/curl
arrancar
# El bloque corre en segundo plano después del entrypoint: 9 fallos de 5 s
for _ in $(seq 1 120); do grep -q 'Sesiones de admin revocadas' /tmp/ep.log && break; sleep 1; done
grep -q 'Provisioning de dashboards recargado' /tmp/ep.log || fallo "no recargó el provisioning"
grep -q 'Sesiones de admin revocadas: 2\.' /tmp/ep.log || fallo "no revocó las dos sesiones"
grep -q '"authTokenId":7' /tmp/revocadas || fallo "no revocó la sesión 7"
grep -q '"authTokenId":8' /tmp/revocadas || fallo "no revocó la sesión 8"
! grep -q 'AVISO: no se pudieron revocar' /tmp/ep.log || fallo "avisa de que no pudo revocar"
""")
