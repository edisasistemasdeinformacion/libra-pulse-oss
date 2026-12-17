# Servicio HTTP del wizard de BD Oracle de Pulse. Escucha solo en 127.0.0.1:9180;
# nginx lo publica en /config/oracle/ y es quien autentica (token HMAC, cookie de
# LIBRA o sesión de Grafana). Además, el servicio exige rol Admin: pregunta a
# Grafana quién es el usuario con la misma identidad que nginx le habría pasado.
# Esa identidad solo vale si la petición viene de nginx (secreto de cada
# arranque en X-Pulse-Interno): una petición que Grafana haga por su cuenta a
# 127.0.0.1:9180 (webhook de un Editor) recibe 403 sin preguntar a Grafana.
import errno
import hashlib
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import probar_conexion
from generar_config_oracle import leer_sin_enlaces
from aplicar_config import (URL_GRAFANA_INTERNA, Rutas, Sistema, aplicar, cabecera_interna,
                            omitir, viene_de_nginx, wizard_pendiente)
from config_bd import (FusionRechazada, codigo_desde_docker_name, fusionar, leer_entradas,
                       avisos_de_formato, para_navegador, valor_en_fichero,
                       error_variables_entrada)

PREFIJO = "/config/oracle/"
# Consulta interna de nginx (location = / con la bandera del wizard, #67): no
# cuelga de PREFIJO, así que desde fuera no se llega (nginx solo publica /config/).
RUTA_WIZARD_ADMIN = "/_wizard_admin"
# Consulta interna de nginx (auth_request de /statspack/): ¿puede este usuario ver
# los dashboards de Oracle? Con la misma rotación de sesión que el wizard.
RUTA_STATSPACK_PERMISO = "/_statspack_permiso"
DASHBOARD_STATSPACK = "oracle-resumen"
# Cookies de la sesión rotada hacia nginx, que las pone en la respuesta al navegador
# (auth_request no pasa Set-Cookie): como mucho dos (sesión y caducidad de Grafana)
CABECERAS_COOKIE_NGINX = ("X-Pulse-Set-Cookie-1", "X-Pulse-Set-Cookie-2")
MAX_CUERPO = 64 * 1024
URL_PROMETHEUS = "http://127.0.0.1:9090/api/v1/query?query=oracledb_up"
# Entrada interna de nginx: Grafana solo acepta X-WEBAUTH-USER por ella
URL_GRAFANA = URL_GRAFANA_INTERNA
# cabeceras de identidad que nginx reenvía (nunca las del navegador: nginx las
# sobrescribe) y que se pasan tal cual a Grafana para saber quién es el usuario
CABECERAS_IDENTIDAD = ("Cookie", "X-WEBAUTH-USER")
PAGINA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wizard-oracle.html")

# serializa guardar y omitir: ambos escriben los mismos ficheros
_cerrojo = threading.Lock()


class _Error(Exception):
    def __init__(self, estado, errores):
        super().__init__(errores)
        self.estado = estado
        self.errores = errores


def _validar_forma(cuerpo, con_bases=True):
    """Comprueba la forma del JSON antes de pasarlo a fusionar()."""
    if not isinstance(cuerpo, dict):
        raise _Error(400, ["El cuerpo debe ser un objeto JSON."])
    bases = cuerpo.get("bases") if con_bases else [cuerpo]
    if not isinstance(bases, list):
        raise _Error(400, ["'bases' debe ser una lista."])
    errores = []
    for i, b in enumerate(bases, 1):
        if not isinstance(b, dict):
            errores.append(f"La base {i} debe ser un objeto.")
            continue
        if not isinstance(b.get("nombre"), str) or not b["nombre"]:
            errores.append(f"La base {i} no tiene nombre.")
        for k, v in b.items():
            if v is not None and not isinstance(v, str):
                errores.append(f"La base {i}: el campo '{k}' debe ser texto.")
    if errores:
        raise _Error(400, errores)
    return bases


def _leer_fichero(rutas):
    """(entradas, versión) de oracle-databases.yaml. La versión es el sha256 del
    contenido ("" si no hay fichero): el navegador la recibe con la lista y la
    devuelve al guardar, y si el fichero ha cambiado entre medias (otra pestaña,
    otro administrador) se rechaza el guardado en vez de pisar lo que no ha visto."""
    # sin seguir enlaces (el servicio corre como root en un directorio de
    # telemetry): un enlace cuenta como si no hubiera configuración
    try:
        datos = leer_sin_enlaces(rutas.dbs)
    except FileNotFoundError:
        return [], ""
    except OSError as e:
        if e.errno == errno.ELOOP:
            return [], ""
        raise
    return leer_entradas(datos.decode("utf-8-sig")), hashlib.sha256(datos).hexdigest()


def _leer_existentes(rutas):
    return _leer_fichero(rutas)[0]


PAGINA_403 = """<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><title>Pulse - Acceso denegado</title></head>
<body style="font-family: sans-serif; margin: 3em;">
<h1>Acceso denegado</h1>
<p>Solo los administradores de Grafana pueden configurar las bases de datos Oracle de Pulse.</p>
<p><a href="/">Volver a Pulse</a></p>
</body></html>
""".encode("utf-8")

PAGINA_503 = """<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><title>Pulse - No disponible</title></head>
<body style="font-family: sans-serif; margin: 3em;">
<h1>No disponible</h1>
<p>No se ha podido comprobar el usuario con Grafana. Vuelve a intentarlo en unos segundos.</p>
<p><a href="/">Volver a Pulse</a></p>
</body></html>
""".encode("utf-8")


class Identidad:
    """Resultado de comprobar el usuario con Grafana."""
    ADMIN = "admin"
    NO_ADMIN = "no_admin"
    SIN_SESION = "sin_sesion"


def _pedir_grafana(url_grafana, metodo, ruta, cabeceras):
    """Llama a la API de Grafana; devuelve (json, cookies Set-Cookie)."""
    req = urllib.request.Request(url_grafana + ruta, method=metodo,
                                 headers={**cabeceras, **cabecera_interna()},
                                 data=b"" if metodo == "POST" else None)
    with urllib.request.urlopen(req, timeout=5) as r:
        cookies = r.headers.get_all("Set-Cookie") or []
        return json.loads(r.read().decode("utf-8") or "null"), cookies


def _cookie_de_sesion(cookies, nombre="libra_pulse_session"):
    """Valor de la cookie de sesión en una lista de Set-Cookie, o None."""
    for c in cookies:
        par = c.split(";", 1)[0].strip()
        if par.startswith(nombre + "="):
            valor = par[len(nombre) + 1:]
            return valor or None
    return None


def _sustituir_cookie(cabecera, nombre, valor):
    """Cabecera Cookie con la cookie 'nombre' cambiada a 'valor'."""
    partes = [p.strip() for p in (cabecera or "").split(";") if p.strip()]
    partes = [p for p in partes if not p.startswith(nombre + "=")]
    partes.append(f"{nombre}={valor}")
    return "; ".join(partes)


def _rotar_sesion(url_grafana, reenviar):
    """Rota la sesión de Grafana de la petición (POST /api/user/auth-tokens/rotate).

    Devuelve (cookies Set-Cookie para el navegador, cabeceras con la cookie nueva) o
    None si no se puede (sin cookie de sesión, o Grafana la rechaza). Otros errores
    de Grafana se lanzan."""
    if not _cookie_de_sesion([p.strip() for p in (reenviar.get("Cookie") or "").split(";")]):
        return None
    try:
        _, cookies = _pedir_grafana(url_grafana, "POST", "/api/user/auth-tokens/rotate", reenviar)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return None
        raise
    nueva = _cookie_de_sesion(cookies)
    if not nueva:
        return None
    return cookies, {**reenviar, "Cookie": _sustituir_cookie(reenviar.get("Cookie"), "libra_pulse_session", nueva)}


def comprobar_permiso_dashboard(cabeceras, uid=DASHBOARD_STATSPACK, url_grafana=URL_GRAFANA):
    """¿Puede el usuario de la petición ver el dashboard `uid`? Lo decide Grafana.

    Devuelve (Identidad.ADMIN si puede verlo, NO_ADMIN si tiene sesión pero no
    permiso, SIN_SESION si no hay sesión; cookies Set-Cookie para el navegador).
    Una sesión por rotar (Grafana responde 401 sin más) se rota aquí, como en
    comprobar_admin, y la cookie nueva se devuelve. Lanza excepción si Grafana no
    responde: el llamante deniega."""
    reenviar = {k: cabeceras.get(k) for k in CABECERAS_IDENTIDAD if cabeceras.get(k)}
    if not reenviar:
        return Identidad.SIN_SESION, []
    ruta = "/api/dashboards/uid/" + uid
    cookies = []
    for intento in range(2):
        try:
            _pedir_grafana(url_grafana, "GET", ruta, reenviar)
            return Identidad.ADMIN, cookies
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return Identidad.NO_ADMIN, cookies
            if e.code != 401:
                raise
        if intento == 1:
            return Identidad.SIN_SESION, cookies
        rotada = _rotar_sesion(url_grafana, reenviar)
        if rotada is None:
            return Identidad.SIN_SESION, []
        cookies, reenviar = rotada
    return Identidad.SIN_SESION, cookies


def comprobar_admin(cabeceras, url_grafana=URL_GRAFANA, rotar=True):
    """Pregunta a Grafana quién es el usuario de la petición y si es Admin.

    Admin = administrador del servidor de Grafana o rol Admin en su organización
    actual. Devuelve (Identidad, cookies Set-Cookie que hay que pasar al navegador).
    Lanza excepción si Grafana no responde: el llamante deniega (falla cerrado).

    Si la sesión de Grafana pide rotación (cada 10 minutos el navegador la rota
    con POST /api/user/auth-tokens/rotate y mientras tanto Grafana responde 401
    sin más detalle), ante un 401 con cookie de sesión se intenta rotar aquí y la
    cookie nueva se devuelve para el navegador; si no se puede, no hay sesión.
    Con rotar=False no se rota (quien llama no puede pasar la cookie nueva al
    navegador): una sesión por rotar cuenta como sin sesión."""
    reenviar = {k: cabeceras.get(k) for k in CABECERAS_IDENTIDAD if cabeceras.get(k)}
    if not reenviar:
        return Identidad.SIN_SESION, []
    cookies = []
    try:
        usuario, _ = _pedir_grafana(url_grafana, "GET", "/api/user", reenviar)
    except urllib.error.HTTPError as e:
        if e.code == 403 or (e.code == 401 and not _cookie_de_sesion(
                [p.strip() for p in (reenviar.get("Cookie") or "").split(";")])):
            return Identidad.SIN_SESION, []
        if e.code != 401:
            raise
        if not rotar:
            return Identidad.SIN_SESION, []
        try:
            _, cookies = _pedir_grafana(url_grafana, "POST", "/api/user/auth-tokens/rotate", reenviar)
        except urllib.error.HTTPError as e2:
            if e2.code in (401, 403):
                return Identidad.SIN_SESION, []
            raise
        nueva = _cookie_de_sesion(cookies)
        if not nueva:
            return Identidad.SIN_SESION, []
        reenviar["Cookie"] = _sustituir_cookie(reenviar.get("Cookie"), "libra_pulse_session", nueva)
        try:
            usuario, _ = _pedir_grafana(url_grafana, "GET", "/api/user", reenviar)
        except urllib.error.HTTPError as e3:
            if e3.code in (401, 403):
                return Identidad.SIN_SESION, []
            raise
    if not isinstance(usuario, dict):
        return Identidad.SIN_SESION, cookies
    if usuario.get("isGrafanaAdmin") is True:
        return Identidad.ADMIN, cookies
    orgs, _ = _pedir_grafana(url_grafana, "GET", "/api/user/orgs", reenviar)
    for org in orgs if isinstance(orgs, list) else []:
        if isinstance(org, dict) and org.get("orgId") == usuario.get("orgId") \
                and org.get("role") == "Admin":
            return Identidad.ADMIN, cookies
    return Identidad.NO_ADMIN, cookies


def _consultar_estado():
    """oracledb_up por BD desde Prometheus; {} si no hay datos."""
    try:
        with urllib.request.urlopen(URL_PROMETHEUS, timeout=3) as r:
            datos = json.loads(r.read().decode("utf-8"))
        estado = {}
        for serie in datos["data"]["result"]:
            nombre = serie["metric"].get("database")
            if nombre:
                estado[nombre] = int(float(serie["value"][1]))
        return estado
    except Exception:
        return {}


def crear_servidor(puerto, rutas, sistema, probar=probar_conexion.probar,
                   url_grafana=URL_GRAFANA):

    class Manejador(BaseHTTPRequestHandler):
        server_version = "PulseConfig"

        def log_message(self, formato, *args):
            print("[oracle-config] " + formato % args, file=sys.stderr)

        # cookies que Grafana ha emitido al rotar la sesión (van al navegador)
        _cookies_nuevas = ()

        # --- respuestas ---
        def end_headers(self):
            for c in self._cookies_nuevas:
                self.send_header("Set-Cookie", c)
            super().end_headers()

        def _responder(self, estado, tipo, cuerpo):
            self.send_response(estado)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(cuerpo)

        def _json(self, estado, valor):
            self._responder(estado, "application/json; charset=utf-8",
                            json.dumps(valor).encode("utf-8"))

        def _error_interno(self, e):
            # el detalle va al log; al navegador solo un texto genérico
            print(f"[oracle-config] error interno: {e!r}", file=sys.stderr)
            self._json(500, {"ok": False, "errores": ["Error interno del servicio."]})

        # --- control de acceso: solo rol Admin de Grafana ---
        def _autorizado(self, ruta):
            """True si el usuario es Admin; si no, responde (401/403/503) y False."""
            es_api = ruta.startswith(PREFIJO + "api/")
            # si se deniega, el cuerpo de un POST queda sin leer: se cierra la conexión
            cerrar_antes, self.close_connection = self.close_connection, True
            if not viene_de_nginx(self.headers):
                print("[oracle-config] petición sin el secreto de nginx: denegada", file=sys.stderr)
                if es_api:
                    self._json(403, {"ok": False, "errores": ["Acceso solo a través de Pulse."]})
                else:
                    self._responder(403, "text/html; charset=utf-8", PAGINA_403)
                return False
            try:
                identidad, self._cookies_nuevas = comprobar_admin(self.headers, url_grafana)
            except Exception as e:
                print(f"[oracle-config] no se pudo comprobar el usuario con Grafana: {e!r}",
                      file=sys.stderr)
                if es_api:
                    self._json(503, {"ok": False, "errores": [
                        "No se ha podido comprobar el usuario con Grafana."]})
                else:
                    self._responder(503, "text/html; charset=utf-8", PAGINA_503)
                return False
            if identidad == Identidad.ADMIN:
                self.close_connection = cerrar_antes
                return True
            if identidad == Identidad.SIN_SESION:
                if es_api:
                    self._json(401, {"ok": False, "errores": [
                        "La sesión no es válida. Vuelve a entrar en Pulse."]})
                else:
                    self.send_response(302)
                    self.send_header("Location", "/login")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                return False
            if es_api:
                self._json(403, {"ok": False, "errores": [
                    "Solo los administradores de Grafana pueden configurar las bases de datos Oracle."]})
            else:
                self._responder(403, "text/html; charset=utf-8", PAGINA_403)
            return False

        # --- consulta interna de nginx: ¿llevar a este usuario al wizard? ---
        def _wizard_admin(self):
            """403 = es Admin y Oracle está sin configurar: nginx le lleva al
            wizard. 204 = que siga a Grafana (no es Admin, no hay sesión o hay
            cualquier problema). Sin rotar la sesión: la respuesta no llega al
            navegador, y una cookie rotada que no se le pasa le cerraría la sesión.
            Sin el secreto de nginx, 204 sin preguntar a Grafana."""
            try:
                if not viene_de_nginx(self.headers):
                    raise PermissionError("petición sin el secreto de nginx")
                identidad, _ = comprobar_admin(self.headers, url_grafana, rotar=False)
                al_wizard = identidad == Identidad.ADMIN and wizard_pendiente(rutas)
            except Exception as e:
                print(f"[oracle-config] wizard_admin: {e!r}", file=sys.stderr)
                al_wizard = False
            self.send_response(403 if al_wizard else 204)
            self.send_header("Cache-Control", "no-store")
            if al_wizard:
                self.send_header("Content-Length", "0")
            self.end_headers()

        # --- consulta interna de nginx: ¿puede abrir el informe Statspack? ---
        def _statspack_permiso(self):
            """204 = puede ver los dashboards de Oracle; 401 = sin sesión (nginx lleva
            a /login); 403 = sesión sin permiso; 503 = Grafana no responde. Si la
            sesión estaba por rotar, se rota y las cookies nuevas van en
            CABECERAS_COOKIE_NGINX para que nginx se las dé al navegador. Sin el
            secreto de nginx, 401 sin preguntar a Grafana."""
            cookies = []
            try:
                if not viene_de_nginx(self.headers):
                    print("[oracle-config] statspack_permiso sin el secreto de nginx: denegada",
                          file=sys.stderr)
                    identidad = Identidad.SIN_SESION
                else:
                    identidad, cookies = comprobar_permiso_dashboard(self.headers, url_grafana=url_grafana)
                estado = {Identidad.ADMIN: 204, Identidad.NO_ADMIN: 403}.get(identidad, 401)
            except Exception as e:
                print(f"[oracle-config] statspack_permiso: {e!r}", file=sys.stderr)
                estado = 503
            self.send_response(estado)
            self.send_header("Cache-Control", "no-store")
            for nombre, cookie in zip(CABECERAS_COOKIE_NGINX, cookies):
                self.send_header(nombre, cookie)
            self.send_header("Content-Length", "0")
            self.end_headers()

        # --- GET ---
        def do_GET(self):
            ruta = urlsplit(self.path).path
            if ruta == RUTA_WIZARD_ADMIN:
                self._wizard_admin()
                return
            if ruta == RUTA_STATSPACK_PERMISO:
                self._statspack_permiso()
                return
            try:
                if not self._autorizado(ruta):
                    return
                if ruta == PREFIJO.rstrip("/"):
                    self.send_response(301)
                    self.send_header("Location", PREFIJO)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif ruta == PREFIJO:
                    with open(PAGINA, "rb") as f:
                        self._responder(200, "text/html; charset=utf-8", f.read())
                elif ruta == PREFIJO + "api/bd":
                    entradas, version = _leer_fichero(rutas)
                    self._json(200, {
                        "bases": para_navegador(entradas),
                        "version": version,
                        "codigo_sugerido": codigo_desde_docker_name(os.environ.get("DOCKER_NAME", "")),
                        "pendiente": wizard_pendiente(rutas),
                    })
                elif ruta == PREFIJO + "api/estado":
                    self._json(200, _consultar_estado())
                else:
                    self._json(404, {"ok": False, "errores": ["No encontrado."]})
            except Exception as e:
                self._error_interno(e)

        # --- POST ---
        def _origen_valido(self):
            """Protección CSRF de los POST.

            Si el navegador manda Sec-Fetch-Site (todos los actuales; una página
            no puede falsificarla), solo vale same-origin: así funciona detrás de
            un proxy que cambia el Host. Si no la manda, Origin (o Referer si
            falta) debe tener el host:puerto de Host (nginx lo reenvía con el
            puerto original, $http_host) o ser el origen de PULSE_URL_PUBLICA."""
            sitio = self.headers.get("Sec-Fetch-Site")
            if sitio is not None:
                return sitio.strip().lower() == "same-origin"
            origen = self.headers.get("Origin") or self.headers.get("Referer")
            if not origen:
                return False
            partes = urlsplit(origen)
            host = self.headers.get("Host")
            if host and partes.netloc == host:
                return True
            publica = urlsplit((os.environ.get("PULSE_URL_PUBLICA") or "").strip())
            return bool(publica.netloc) and (partes.scheme.lower(), partes.netloc.lower()) == (
                publica.scheme.lower(), publica.netloc.lower())

        def _leer_json(self):
            try:
                largo = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise _Error(400, ["Content-Length no válido."])
            if largo < 0:
                raise _Error(400, ["Content-Length no válido."])
            if largo > MAX_CUERPO:
                # se vacía lo enviado (con tope) para que el cliente reciba el 413
                restante = min(largo, 1024 * 1024)
                while restante > 0:
                    trozo = self.rfile.read(min(restante, 65536))
                    if not trozo:
                        break
                    restante -= len(trozo)
                self.close_connection = True
                raise _Error(413, ["Cuerpo demasiado grande."])
            try:
                return json.loads(self.rfile.read(largo).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise _Error(400, ["JSON no válido."])

        def do_POST(self):
            ruta = urlsplit(self.path).path
            try:
                if not self._autorizado(ruta):
                    return
                if not self._origen_valido():
                    self._json(403, {"ok": False, "errores": ["Origen no permitido."]})
                    return
                if ruta not in (PREFIJO + "api/probar", PREFIJO + "api/guardar",
                                PREFIJO + "api/omitir"):
                    self._json(404, {"ok": False, "errores": ["No encontrado."]})
                    return
                cuerpo = self._leer_json()
                if ruta.endswith("/probar"):
                    self._json(200, self._probar(cuerpo))
                elif ruta.endswith("/guardar"):
                    self._json(200, self._guardar(cuerpo))
                else:
                    with _cerrojo:
                        omitir(rutas)
                    self._json(200, {"ok": True})
            except _Error as e:
                self._json(e.estado, {"ok": False, "errores": e.errores})
            except Exception as e:
                self._error_interno(e)

        def _guardar(self, cuerpo):
            bases = _validar_forma(cuerpo)
            version = cuerpo.get("version")
            if not isinstance(version, str):
                raise _Error(400, ["Falta la versión de la configuración ('version' de "
                                   "api/bd). Recarga la página."])
            vaciar = cuerpo.get("vaciar") is True
            if not bases and not vaciar:
                raise _Error(400, ["Para quitar todas las bases de datos hay que "
                                   "confirmarlo ('vaciar': true)."])
            with _cerrojo:
                existentes, actual = _leer_fichero(rutas)
                if version != actual:
                    raise _Error(409, ["La configuración ha cambiado desde que abriste la "
                                       "página (otra pestaña u otro administrador). Recarga "
                                       "la página y repite los cambios."])
                try:
                    entradas = fusionar(existentes, bases)
                except FusionRechazada as e:
                    raise _Error(400, e.errores)
                res = aplicar(entradas, rutas, sistema, vaciar=vaciar)
            avisos = res["avisos"] + (avisos_de_formato(entradas) if res["ok"] else [])
            return {"ok": res["ok"], "errores": res["errores"], "avisos": avisos}

        def _probar(self, cuerpo):
            _validar_forma(cuerpo, con_bases=False)
            password = cuerpo.get("password") or ""
            if password != "":
                # Escrita en el navegador: se prueba tal cual, sin expandir variables
                return probar(cuerpo.get("url") or "", cuerpo.get("username") or "", password,
                              tipo=cuerpo.get("tipo") or "")

            def fallo(error):
                return {"ok": False, "version": None, "contenedor": None, "faltan": [],
                        "error": error, "avisos": []}

            previa = {e["nombre"]: e for e in _leer_existentes(rutas)}.get(
                cuerpo.get("nombre_original") or cuerpo["nombre"])
            # tal como está en el fichero: _valor_completo ya convirtió $$ en $
            # y expandirla otra vez cambiaría la contraseña
            guardada = valor_en_fichero(previa, "password") if previa else ""
            if guardada == "":
                return fallo("Falta la contraseña.")
            # Con la contraseña guardada, también la url y el usuario guardados:
            # con los de la petición se podría mandar a otro usuario o a un
            # listener propio. Para probar otros, hay que escribir la contraseña.
            url, usuario = valor_en_fichero(previa, "url"), valor_en_fichero(previa, "username")
            error = error_variables_entrada(previa)
            if error:
                return fallo(error)
            expandidos = []
            for valor in (guardada, url, usuario):
                v = probar_conexion.expandir_password(valor, os.environ)
                if v is None:
                    # nunca trozos de la contraseña (ver mensaje_variables_que_faltan)
                    return fallo(probar_conexion.mensaje_variables_que_faltan(valor, os.environ))
                expandidos.append(v)
            password, url_guardada, usuario_guardado = expandidos
            r = probar(url_guardada, usuario_guardado, password, tipo=cuerpo.get("tipo") or "")
            if ((cuerpo.get("url") or "").strip(),
                    (cuerpo.get("username") or "").strip()) != (url, usuario):
                r.setdefault("avisos", []).insert(0, (
                    "Se ha probado con la url y el usuario guardados: la contraseña guardada solo "
                    "se usa con ellos. Para probar otros, escribe la contraseña."))
            return r

    # solo loopback: el servicio no se expone fuera del contenedor
    return ThreadingHTTPServer(("127.0.0.1", puerto), Manejador)


def main():
    servidor = crear_servidor(9180, Rutas(), Sistema())
    servidor.serve_forever()


if __name__ == "__main__":
    main()
