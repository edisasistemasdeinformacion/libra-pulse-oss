# Sesión del camino de LIBRA (cookie libra_pulse_auth) y cabeceras del auth proxy en entrypoint.sh.
# Ejecutar desde la raíz del repo:  python -m pytest tests/estaticos -q
import os
import re
import shutil
import subprocess

import pytest

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _entrypoint():
    with open(os.path.join(RAIZ, "entrypoint.sh"), encoding="utf-8") as f:
        return f.read().replace("\r\n", "\n")


def _bloque(texto, inicio, fin):
    i = texto.index(inicio)
    return texto[i:texto.index(fin, i)]


def _grafana_ini():
    return _bloque(_entrypoint(), "cat > /etc/grafana/grafana.ini <<EOF", "\nEOF\n")


def _grafana_conf():
    return _bloque(_entrypoint(), "cat > /etc/nginx/conf.d/grafana.conf << EOF", "\nEOF\n")


def _auth_token_js():
    return _bloque(_entrypoint(), "cat > /etc/nginx/njs/auth_token.js << EOF", "\nEOF\n")


def test_sin_token_de_sesion_comun():
    # Antes, un único token por arranque valía como cookie para todos los usuarios
    assert "GAL_SESSION_TOKEN" not in _entrypoint()


def test_grafana_no_toma_el_rol_de_una_cabecera():
    # Sin headers = Role:... Grafana ignora cualquier cabecera de rol: no se manda ninguna
    proxy = _bloque(_grafana_ini(), "[auth.proxy]", "\n[")
    assert not re.search(r"^\s*headers\s*=", proxy, re.M)
    assert "X-WEBAUTH-ROLE" not in _entrypoint()
    assert "webauth_role" not in _entrypoint()


def test_sesiones_en_zona_compartida():
    conf = _grafana_conf()
    assert re.search(r"^js_shared_dict_zone zone=pulse_sesiones:\d+m timeout=\$\{SESION_MAXIMA_S\}s evict;$", conf, re.M)
    assert "js_set \\$pulse_sesion auth_token.sesion;" in conf
    assert "js_set \\$pulse_cerrar_sesion auth_token.cerrarSesion;" in conf
    # La cookie no se compara con un valor fijo
    assert "cookie_libra_pulse_auth" not in conf


def test_cookie_nueva_sin_caducidad_y_con_secure_condicional():
    conf = _grafana_conf()
    cookie = _bloque(conf, "map \\$pulse_sesion_nueva \\$set_auth_cookie {", "\n}")
    assert ('"libra_pulse_auth=\\$pulse_sesion_nueva; Path=/; HttpOnly; SameSite=Lax\\$pulse_cookie_secure"'
            in cookie)
    assert "Max-Age" not in cookie and "Expires" not in cookie
    assert "Secure" not in cookie.replace("pulse_cookie_secure", "")


def test_secure_solo_por_https_o_proxy_confiable():
    conf = _grafana_conf()
    geo = _bloque(conf, "geo \\$realip_remote_addr \\$pulse_proxy_confiable {", "\n}")
    assert "default 0;" in geo and "${NGINX_GEO_PROXY}" in geo
    secure = _bloque(conf, 'map "\\$scheme:\\$pulse_proxy_confiable:\\$http_x_forwarded_proto" \\$pulse_cookie_secure {',
                     "\n}")
    reglas = re.findall(r'^\s*("[^"]*"|default)\s+"([^"]*)";', secure, re.M)
    assert reglas == [("default", ""), ('"~^https:"', "; Secure"), ('"~*^http:1:https\\s*(,|\\$)"', "; Secure")]


def _regex_nginx(patron):
    # Patrón de la regla tal como lo verá nginx (sin el escape del heredoc ni las comillas)
    return patron.strip('"').replace("\\$", "$").lstrip("~").lstrip("*")


@pytest.mark.parametrize("valor, secure", [
    ("http:0:", False),
    ("http:0:https", False),          # X-Forwarded-Proto de quien no es el proxy: no se cree
    ("http:1:", False),
    ("http:1:http", False),
    ("http:1:https", True),
    ("http:1:HTTPS", True),
    ("http:1:https, http", True),     # varios proxies: manda el primero
    ("http:1:http, https", False),
    ("http:1:httpsx", False),
    ("https:0:", True),
])
def test_reglas_secure(valor, secure):
    conf = _grafana_conf()
    secure_map = _bloque(conf, 'map "\\$scheme:\\$pulse_proxy_confiable:\\$http_x_forwarded_proto"', "\n}")
    reglas = re.findall(r'^\s*("~[^"]*")\s+"; Secure";', secure_map, re.M)
    coincide = any(re.search(_regex_nginx(r), valor, re.I if r.startswith('"~*') else 0) for r in reglas)
    assert coincide is secure


def test_logout_borra_la_sesion():
    conf = _grafana_conf()
    logout = _bloque(conf, "    location /logout {", "\n    }")
    assert "set \\$pulse_sesion_cerrada \\$pulse_cerrar_sesion;" in logout
    assert ('add_header Set-Cookie "libra_pulse_auth=; Path=/; HttpOnly; SameSite=Lax\\$pulse_cookie_secure; '
            'Expires=Thu, 01 Jan 1970 00:00:00 GMT";') in logout


def test_auth_token_js_sesiones():
    js = _auth_token_js()
    assert "var INACTIVIDAD_MS = ${SESION_INACTIVIDAD_S} * 1000;" in js
    assert "var MAXIMA_MS = ${SESION_MAXIMA_S} * 1000;" in js
    # Id aleatorio de 256 bits, nunca derivado del secreto
    assert "crypto.getRandomValues(new Uint8Array(32))" in js
    assert "export default { sesion, cerrarSesion };" in js
    # Solo se aceptan ids con la forma de los nuestros
    assert "var ID_SESION = /^[0-9a-f]{64}\\$/;" in js


def _bash():
    git_bash = r"C:\Program Files\Git\bin\bash.exe"
    if os.name == "nt" and os.path.exists(git_bash):
        return git_bash
    return shutil.which("bash")


def _leer_entero(entorno, *argumentos):
    bash = _bash()
    if not bash:
        pytest.skip("sin bash")
    funcion = _bloque(_entrypoint(), "leer_entero() {", "\n}\n") + "\n}\n"
    r = subprocess.run([bash, "-c", funcion + 'leer_entero "$@"', "sh", *argumentos],
                       capture_output=True, text=True, env={**os.environ, **entorno})
    return r.stdout.strip(), r.stderr


@pytest.mark.parametrize("valor, esperado, aviso", [
    (None, "60", False),
    ("", "60", False),
    ("30", "30", False),
    ("2", "2", False),
    ("10080", "10080", False),
    ("1", "60", True),                # con 1 minuto la sesión caducaría aunque se use
    ("0", "60", True),
    ("090", "60", True),              # octal no válido en la aritmética de sh: tumbaba el arranque
    ("060", "60", True),              # octal: salían 48 minutos sin aviso
    ("00", "60", True),
    ("-5", "60", True),
    (" 30", "60", True),
    ("abc", "60", True),
    ("30; rm -rf /", "60", True),
    ("$(id)", "60", True),
    ("99999999", "60", True),
    ("10081", "60", True),
])
def test_leer_entero(valor, esperado, aviso):
    entorno = {} if valor is None else {"PULSE_SESION_INACTIVIDAD_MIN": valor}
    if valor is None:
        os.environ.pop("PULSE_SESION_INACTIVIDAD_MIN", None)
    salida, error = _leer_entero(entorno, "PULSE_SESION_INACTIVIDAD_MIN", "60", "2", "10080")
    assert salida == esperado
    assert ("AVISO" in error) is aviso


def test_minimo_de_inactividad_en_la_llamada():
    assert "leer_entero PULSE_SESION_INACTIVIDAD_MIN 60 2 10080" in _entrypoint()


def _shell_posix():
    # dash es el /bin/sh de la imagen; sin él, bash en modo POSIX (también falla con 090)
    dash = shutil.which("dash")
    if dash:
        return [dash]
    bash = _bash()
    if not bash:
        pytest.skip("sin shell POSIX")
    return [bash, "--posix"]


def _segundos_de_sesion(entorno):
    # Ejecuta con set -e el bloque real del entrypoint que calcula los segundos de sesión
    bloque = _bloque(_entrypoint(), "leer_entero() {", "\n# ── MCP con login OAuth")
    script = "set -e\n" + bloque + '\necho "$SESION_INACTIVIDAD_S $SESION_MAXIMA_S"\n'
    base = {k: v for k, v in os.environ.items() if not k.startswith("PULSE_SESION_")}
    r = subprocess.run(_shell_posix() + ["-c", script], capture_output=True, text=True, env={**base, **entorno})
    return r.returncode, r.stdout.strip(), r.stderr


@pytest.mark.parametrize("entorno, esperado, aviso", [
    ({}, "3600 43200", False),
    ({"PULSE_SESION_INACTIVIDAD_MIN": "090"}, "3600 43200", True),
    ({"PULSE_SESION_INACTIVIDAD_MIN": "060"}, "3600 43200", True),
    ({"PULSE_SESION_INACTIVIDAD_MIN": "90"}, "5400 43200", False),
    ({"PULSE_SESION_MAXIMA_HORAS": "08"}, "3600 43200", True),
    ({"PULSE_SESION_MAXIMA_HORAS": "1", "PULSE_SESION_INACTIVIDAD_MIN": "600"}, "3600 3600", False),
])
def test_valores_de_sesion_nunca_tumban_el_arranque(entorno, esperado, aviso):
    codigo, salida, error = _segundos_de_sesion(entorno)
    assert codigo == 0, error
    assert salida == esperado
    assert ("AVISO" in error) is aviso


def test_renovacion_nunca_mayor_que_media_inactividad():
    # Con 2 minutos de inactividad, renovar cada 60 s dejaría caducar una sesión en uso
    js = _auth_token_js()
    assert "var RENOVAR_MS = Math.min(60000, Math.floor(INACTIVIDAD_MS / 2));" in js
    assert "var RENOVAR_MS = 60000;" not in js


def test_proxy_confiable_se_valida_aunque_no_haya_oauth():
    # El X-Forwarded-Proto del proxy se usa también sin OAuth (cookie Secure)
    texto = _entrypoint()
    bloque = _bloque(texto, 'NGINX_GEO_PROXY=""', "# ── Operaciones de root")
    assert 'if [ -n "${PULSE_PROXY_CONFIABLE:-}" ]; then' in bloque
    assert 'PULSE_OAUTH_ACTIVO" = "true" ] && [ -n "${PULSE_PROXY_CONFIABLE' not in bloque
    # Sin OAuth no se toca la IP real (los límites por IP son del login OAuth)
    assert re.search(r'else\n\s*NGINX_IP_REAL=""', bloque)
