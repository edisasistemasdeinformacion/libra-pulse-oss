# Login web de Pulse: camino de LIBRA/GALUPDATE (token HMAC, cookie libra_pulse_auth)
# y camino de usuario (sesión propia de Grafana), con sus protecciones.
import contextlib
import hashlib
import hmac
import re
import subprocess
import time

import requests

from conftest import ADMIN, BASE, CONTENEDOR, HMAC_SECRET, api_admin, docker_exec, esperar, esperar_salud

LOGIN_A_LOGIN = re.compile(r"^(https?://[^/]+)?/login", re.I)


def crear_usuario(login, password, rol):
    """Crea el usuario (o lo deja como esté si ya existe) con el rol en la org 1."""
    api_admin("POST", "/api/admin/users",
              {"name": login, "login": login, "email": f"{login}@e2e.local", "password": password})
    uid = api_admin("GET", f"/api/users/lookup?loginOrEmail={login}").json()["id"]
    api_admin("PATCH", f"/api/orgs/1/users/{uid}", {"role": rol})
    return uid


def token_hmac():
    # Mismo cálculo que auth_token.js y PK_GAL_TELEMETRY.GET_URL_PANEL
    ventana = str(int(time.time()) // 60).encode()
    return hmac.new(HMAC_SECRET.encode(), ventana, hashlib.sha256).hexdigest()


def sesion_de(login, password):
    s = requests.Session()
    s.post(f"{BASE}/login", json={"user": login, "password": password}, timeout=10)
    return s


def sesion_uxiop():
    crear_usuario("uxiop", "e2e-Uxiop-1", "Viewer")
    return sesion_de("uxiop", "e2e-Uxiop-1")


def sesion_libra():
    s = requests.Session()
    s.get(f"{BASE}/?token={token_hmac()}", timeout=10, allow_redirects=False)
    return s


def _usuario(r):
    return r.json().get("login") if r.status_code == 200 else None


def test_login_navega_como_su_usuario():
    s = sesion_uxiop()
    assert _usuario(s.get(f"{BASE}/api/user", timeout=10)) == "uxiop"


def test_viewer_no_edita():
    s = sesion_uxiop()
    r = s.post(f"{BASE}/api/dashboards/db", timeout=10,
               json={"dashboard": {"title": "e2e-viewer-no-edita", "panels": []}, "overwrite": True})
    assert r.status_code == 403


def test_galupdate_es_admin():
    s = sesion_libra()
    assert _usuario(s.get(f"{BASE}/api/user", timeout=10)) == ADMIN[0]
    assert s.cookies.get("libra_pulse_auth")


def test_galupdate_sin_cookie_propia_no_entra():
    # El enlace de LIBRA no debe dejar una sesión de Grafana del admin: sin
    # libra_pulse_auth, el resto de cookies no da acceso.
    s = sesion_libra()
    assert s.cookies.get("libra_pulse_auth")
    otras = "; ".join(f"{c.name}={c.value}" for c in s.cookies if c.name != "libra_pulse_auth")
    r = requests.get(f"{BASE}/api/user", headers={"Cookie": otras}, timeout=10)
    assert r.status_code == 401, otras


def test_dos_cookies_gana_libra():
    sesion = sesion_uxiop().cookies.get("libra_pulse_session")
    auth = sesion_libra().cookies.get("libra_pulse_auth")
    assert sesion and auth
    r = requests.get(f"{BASE}/api/user", timeout=10,
                     headers={"Cookie": f"libra_pulse_session={sesion}; libra_pulse_auth={auth}"})
    assert _usuario(r) == ADMIN[0]


def test_cabecera_falsa_ignorada():
    s = sesion_uxiop()
    r = s.get(f"{BASE}/api/user", headers={"X-WEBAUTH-USER": "admin"}, timeout=10)
    assert _usuario(r) == "uxiop"


def test_public_y_avatar():
    s = sesion_uxiop()
    fichero = docker_exec("sh", "-c", "cd /usr/share/grafana/public/build && ls *.js | head -1").stdout.strip()
    avatar = s.get(f"{BASE}/api/user", timeout=10).json().get("avatarUrl")
    assert avatar
    assert s.get(f"{BASE}/public/build/{fichero}", timeout=10).status_code == 200
    assert s.get(f"{BASE}/public/img/grafana_icon.svg", timeout=10).status_code == 200
    assert s.get(f"{BASE}{avatar}", timeout=20).status_code == 200


def test_live_ws():
    s = sesion_uxiop()
    # El websocket queda abierto tras el 101: se leen las cabeceras y se cierra.
    r = s.get(f"{BASE}/api/live/ws", stream=True, timeout=5, headers={
        "Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
    })
    r.close()
    assert r.status_code == 101


def test_api_sin_cookie():
    assert requests.get(f"{BASE}/api/user", timeout=10).status_code == 401


def test_logout():
    s = sesion_libra()
    r = s.get(f"{BASE}/logout", timeout=10, allow_redirects=False)
    assert r.status_code == 302
    assert LOGIN_A_LOGIN.match(r.headers.get("Location", ""))
    cookies = [c.lower() for c in r.raw.headers.getlist("Set-Cookie")]
    assert any(c.startswith("libra_pulse_auth=;") and "expires=thu, 01 jan 1970" in c for c in cookies), cookies


def test_cabecera_falsa_en_login():
    s = requests.Session()
    falsa = {"X-WEBAUTH-USER": "admin"}
    s.get(f"{BASE}/login", headers=falsa, timeout=10)
    s.post(f"{BASE}/login", headers=falsa, json={}, timeout=10)
    assert s.get(f"{BASE}/api/user", timeout=10).status_code == 401, [c.name for c in s.cookies]


def test_cabecera_falsa_en_user():
    # Sin sesión, Grafana manda /user/profile a /login. Con la cabecera aceptada
    # lo trataría como admin autenticado, y send-reset-email redirigiría a /.
    falsa = {"X-WEBAUTH-USER": "admin"}
    r = requests.get(f"{BASE}/user/profile", headers=falsa, timeout=10, allow_redirects=False)
    assert r.status_code == 302 and LOGIN_A_LOGIN.match(r.headers.get("Location", ""))
    r = requests.get(f"{BASE}/user/password/send-reset-email", headers=falsa, timeout=10, allow_redirects=False)
    assert r.status_code == 200


def test_usuario_borrado():
    uid = crear_usuario("borrame", "e2e-Borrame-1", "Viewer")
    s = sesion_de("borrame", "e2e-Borrame-1")
    assert _usuario(s.get(f"{BASE}/api/user", timeout=10)) == "borrame"
    api_admin("DELETE", f"/api/admin/users/{uid}")
    assert s.get(f"{BASE}/api/user", timeout=10).status_code == 401
    # Un solo salto, a /login, y /login responde 200 (sin bucle).
    r = s.get(f"{BASE}/", timeout=10, allow_redirects=False)
    assert r.status_code == 302 and LOGIN_A_LOGIN.match(r.headers.get("Location", ""))
    assert s.get(f"{BASE}/login", timeout=10, allow_redirects=False).status_code == 200


def test_sesiones_admin_revocadas_al_arrancar():
    s = sesion_de(*ADMIN)
    assert s.get(f"{BASE}/api/user", timeout=10).status_code == 200
    subprocess.run(["docker", "restart", CONTENEDOR], check=True, capture_output=True)
    esperar_salud()
    # La revocación va en segundo plano tras /api/health: se da un margen.
    esperar(lambda: s.get(f"{BASE}/api/user", timeout=10).status_code == 401, 60,
            "La sesión del admin sigue viva tras reiniciar")
    # Deja el contenedor listo para los tests siguientes.
    esperar(lambda: requests.get(f"{BASE}/check", timeout=10).status_code == 204, 180,
            "Pulse no vuelve a estar listo tras el reinicio")


# --- Sesión del camino de LIBRA: una por entrada, con caducidad y cierre --------------------

ID_SESION = re.compile(r"^[0-9a-f]{64}$")


def _set_cookie_auth(r):
    return [c for c in r.raw.headers.getlist("Set-Cookie") if c.lower().startswith("libra_pulse_auth=")]


def _con_cookie(cookie, ruta="/api/user"):
    return requests.get(f"{BASE}{ruta}", cookies={"libra_pulse_auth": cookie}, timeout=10)


def test_cada_entrada_abre_su_propia_sesion():
    a = sesion_libra().cookies.get("libra_pulse_auth")
    b = sesion_libra().cookies.get("libra_pulse_auth")
    assert ID_SESION.match(a) and ID_SESION.match(b) and a != b
    assert _usuario(_con_cookie(a)) == ADMIN[0] and _usuario(_con_cookie(b)) == ADMIN[0]


def test_cookie_inventada_no_entra():
    for falsa in ("a" * 64, "x", "", "0" * 63):
        assert _con_cookie(falsa).status_code == 401, falsa


def test_cookie_de_sesion_sin_caducidad_ni_secure_por_http():
    r = requests.get(f"{BASE}/?token={token_hmac()}", timeout=10, allow_redirects=False)
    cookies = _set_cookie_auth(r)
    assert len(cookies) == 1, cookies
    atributos = [a.strip().lower() for a in cookies[0].split(";")[1:]]
    assert atributos == ["path=/", "httponly", "samesite=lax"], cookies


def test_x_forwarded_proto_de_quien_no_es_el_proxy_no_pone_secure():
    r = requests.get(f"{BASE}/?token={token_hmac()}", timeout=10, allow_redirects=False,
                     headers={"X-Forwarded-Proto": "https"})
    assert "secure" not in _set_cookie_auth(r)[0].lower()


def test_logout_cierra_la_sesion_aunque_se_haya_copiado_la_cookie():
    s = sesion_libra()
    copia = s.cookies.get("libra_pulse_auth")
    otra = sesion_libra().cookies.get("libra_pulse_auth")
    assert _usuario(_con_cookie(copia)) == ADMIN[0]
    s.get(f"{BASE}/logout", timeout=10, allow_redirects=False)
    assert _con_cookie(copia).status_code == 401
    # Las demás sesiones siguen
    assert _usuario(_con_cookie(otra)) == ADMIN[0]


@contextlib.contextmanager
def _nginx_cambiado(fichero, *cambios):
    """Aplica sustituciones de sed a un fichero generado de nginx, recarga y lo deja como estaba al salir."""
    docker_exec("cp", "-p", fichero, fichero + ".e2e")
    try:
        for viejo, nuevo in cambios:
            docker_exec("sed", "-i", f"s#{viejo}#{nuevo}#", fichero)
            docker_exec("grep", "-q", nuevo, fichero)
        docker_exec("nginx", "-t")
        docker_exec("nginx", "-s", "reload")
        time.sleep(2)
        yield
    finally:
        docker_exec("mv", fichero + ".e2e", fichero)
        docker_exec("nginx", "-s", "reload")
        time.sleep(2)


def test_secure_con_x_forwarded_proto_del_proxy_confiable():
    # Se hace confiable a cualquiera (default 1 en el geo) en vez de arrancar con PULSE_PROXY_CONFIABLE
    with _nginx_cambiado("/etc/nginx/conf.d/grafana.conf", ("^    default 0;$", "    default 1;")):
        r = requests.get(f"{BASE}/?token={token_hmac()}", timeout=10, allow_redirects=False,
                         headers={"X-Forwarded-Proto": "https"})
        assert "; secure" in _set_cookie_auth(r)[0].lower()
        r = requests.get(f"{BASE}/?token={token_hmac()}", timeout=10, allow_redirects=False,
                         headers={"X-Forwarded-Proto": "http"})
        assert "secure" not in _set_cookie_auth(r)[0].lower()
        s = sesion_libra()
        r = s.get(f"{BASE}/logout", timeout=10, allow_redirects=False, headers={"X-Forwarded-Proto": "https"})
        borrado = [c.lower() for c in _set_cookie_auth(r)]
        assert borrado and "; secure" in borrado[0], borrado


def test_sesion_caduca_por_inactividad_y_se_renueva_con_el_uso():
    # Inactividad de 4 s, renovación cada segundo (en vez de 1 h y 1 min)
    with _nginx_cambiado("/etc/nginx/njs/auth_token.js",
                         ("^var INACTIVIDAD_MS = .*$", "var INACTIVIDAD_MS = 4000;"),
                         ("^var RENOVAR_MS = .*$", "var RENOVAR_MS = 1000;")):
        usada = sesion_libra().cookies.get("libra_pulse_auth")
        quieta = sesion_libra().cookies.get("libra_pulse_auth")
        for _ in range(4):
            time.sleep(2)
            assert _usuario(_con_cookie(usada)) == ADMIN[0]
        # 8 s de uso: sigue viva; la que nadie usó, caducada
        assert _con_cookie(quieta).status_code == 401
        time.sleep(5)
        assert _con_cookie(usada).status_code == 401


def test_sesion_caduca_por_tiempo_maximo_aunque_se_use():
    with _nginx_cambiado("/etc/nginx/njs/auth_token.js",
                         ("^var MAXIMA_MS = .*$", "var MAXIMA_MS = 5000;"),
                         ("^var RENOVAR_MS = .*$", "var RENOVAR_MS = 1000;")):
        cookie = sesion_libra().cookies.get("libra_pulse_auth")
        assert _usuario(_con_cookie(cookie)) == ADMIN[0]
        limite = time.monotonic() + 12
        while time.monotonic() < limite and _con_cookie(cookie).status_code == 200:
            time.sleep(1)
        assert _con_cookie(cookie).status_code == 401
